"""端到端状态机流水线编排器（幂等、断点恢复、有界重试、宁缺毋滥、峰值内存监测）。"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from zaocha2.chart_gen import ChartGenerator
from zaocha2.collector import HotspotCollector, RawItem
from zaocha2.compliance import ComplianceEngine
from zaocha2.config import AppConfig
from zaocha2.db import Database, utc_now_iso
from zaocha2.editor import ChiefEditor, EditorialBrief
from zaocha2.fact_checker import EvidencePack, FactChecker
from zaocha2.formatter import WeChatFormatter
from zaocha2.llm_client import GeminiClient
from zaocha2.notifier import OpenClawNotifier
from zaocha2.proofreader import ProofreadReport, Proofreader
from zaocha2.qa_reviewer import QAReport, QualityReviewer
from zaocha2.source_images import materialize_reused_source_assets
from zaocha2.telemetry import get_memory_snapshot, release_memory
from zaocha2.topic_engine import TopicCluster, TopicEngine
from zaocha2.visual_gen import VisualAsset, VisualProducer
from zaocha2.wechat_publisher import WeChatDraftPublisher
from zaocha2.writer import ArticleDraft, ArticleWriter

logger = logging.getLogger("zaocha2.pipeline")
CST = timezone(timedelta(hours=8))


@dataclass
class PipelineOutcome:
    run_id: str
    run_date: str
    status: str                  # DRAFT_READY | DRY_RUN_PASSED | ABORTED_NO_TOPIC | REJECTED_QUALITY | FAILED
    selected_title: str = ""
    draft_media_id: str = ""
    qa_score: float = 0.0
    total_cost_usd: float = 0.0
    peak_rss_mb: float = 0.0
    output_html_path: str = ""
    notification_text: str = ""
    reason: str = ""


class ProductionPipeline:
    """串联 14 个核心模块的主控流水线。"""

    def __init__(
        self,
        config: AppConfig,
        db: Database,
        llm: GeminiClient,
        *,
        allow_live_upload: bool = False,
        notify_dry_run: bool = True,
    ) -> None:
        self.config = config
        self.db = db
        self.llm = llm
        self.collector = HotspotCollector(config, db)
        self.topic_engine = TopicEngine(config, db)
        self.compliance = ComplianceEngine(config, db)
        self.fact_checker = FactChecker(db, min_distinct_sources=2)
        self.editor = ChiefEditor(config, self.compliance, llm)
        self.writer = ArticleWriter(config, llm)
        self.proofreader = Proofreader(config, self.compliance, llm)
        self.visuals = VisualProducer(config, db, llm)
        self.charts = ChartGenerator(config, db)
        self.formatter = WeChatFormatter(config)
        self.qa = QualityReviewer(config, self.compliance)
        self.publisher = WeChatDraftPublisher(config, db, allow_live_upload=allow_live_upload)
        self.notifier = OpenClawNotifier(config, dry_run=notify_dry_run)
        self.allow_live_upload = allow_live_upload

        ed = config.editorial_style.get("editorial", {})
        self.min_topic_score = float(ed.get("min_topic_score", 72.0))
        self.max_qa_retries = min(int(ed.get("max_qa_retries", 2)), 2)
        self.default_mode = str(ed.get("default_mode", "daily_briefing"))
        self.briefing_cfg: dict[str, Any] = dict(ed.get("daily_briefing", {}))

    def _select_briefing_bundle(
        self,
        run_id: str,
        clusters: list[TopicCluster],
        *,
        fetch_live_sources: bool = False,
        image_cache_root: Path | None = None,
    ) -> tuple[TopicCluster | None, EvidencePack | None, list[TopicCluster], dict[str, Any]]:
        """
        多热点每日简报选材（三条重点 + 4~6条其他值得看）：
        全部候选均经过独立合规红线、内容定位与 30 天去重门禁；
        仅当合格独立选题数 >= min_candidates_for_briefing 时启用多热点简报模式。
        """
        top_target = int(self.briefing_cfg.get("top_stories_count", 3))
        sec_max = int(self.briefing_cfg.get("secondary_stories_max", 6))
        min_needed = int(self.briefing_cfg.get("min_candidates_for_briefing", 5))
        top_min_score = float(self.briefing_cfg.get("top_min_score", 55.0))
        sec_min_score = float(self.briefing_cfg.get("secondary_min_score", 42.0))

        qualified: list[TopicCluster] = []
        seen_primary_urls: set[str] = set()
        for cluster in clusters:
            if cluster.dedup_status == "DUPLICATE_BLOCKED":
                continue
            if cluster.score_total < sec_min_score:
                continue
            topic_text = " ".join(f"{it.title} {it.summary}" for it in cluster.items)
            comp = self.compliance.check_text(run_id, "topic", topic_text)
            if not comp.passed:
                cluster.compliance_status = comp.action
                continue
            cluster.compliance_status = "PASS"
            pos = self.compliance.check_positioning(
                run_id, topic_text, source_tiers={it.source_tier for it in cluster.items}
            )
            if not pos.passed:
                cluster.positioning_status = pos.action
                continue
            cluster.positioning_status = "PASS"
            p_url = (cluster.items[0].source_url or "").strip().lower() if cluster.items else ""
            if p_url and p_url in seen_primary_urls:
                continue
            if p_url:
                seen_primary_urls.add(p_url)
            qualified.append(cluster)

        if len(qualified) < min_needed:
            return None, None, [], {}

        # C端大众相关性重排：优先消费级 AI 产品/功能/Agent/手机/搜索/语音/视频/大厂重磅动态，
        # 降权/剔除抽象政策随笔、开发者情绪吐槽及常规 CLI 小版本补丁
        c_end_boost_re = re.compile(
            r"(gemini\s*agent|gemini\s*live|chatgpt|skydive|muse|photoshop|lightroom|adobe|"
            r"claude|copilot|apple\s*intelligence|siri|sora|veo|midjourney|perplexity|grok|"
            r"doubao|豆包|千问|kimi|元宝|deepseek|qwen|mac\b|iphone|ios|android|chrome|"
            r"agent|app|search|browser|voice|video|image|music|photo|shopping|translate|"
            r"call|meeting|free|subscription|price|ipo|chip|robot|car|"
            r"手机|电脑|浏览器|语音|视频|生图|同传|免费|会员|上线|发布|开放|调用量|芯片|自研)",
            re.IGNORECASE,
        )
        non_c_end_penalty_re = re.compile(
            r"(release\s+v?0\.\d+|goddamn|fuck|shit|is\s+insurance\s+the\s+answer|"
            r"judgement\s+bubble|judgment\s+bubble|pull\s+request|kernel|compiler|rfc\b|"
            r"cyber\s+defense|cybersecurity\s+startup|cyber\s+acquisition|security\s+reviews|"
            r"acquires|acquisition|raises\s+\$|valuation|fintech|vulnerability|cve-\d+|kubernetes|docker|sdk\s+v?\d)",
            re.IGNORECASE,
        )

        def _c_end_rank_score(c: TopicCluster) -> float:
            text_blob = f"{c.cluster_title} " + " ".join(it.summary[:160] for it in c.items[:2])
            bonus = 0.0
            cats = {it.category for it in c.items}
            if cats & {"consumer_ai_product", "consumer_ai_news", "cn_consumer_ai", "product_release"}:
                bonus += 18.0
            hits = len(set(m.group(0).lower() for m in c_end_boost_re.finditer(text_blob)))
            bonus += min(hits * 6.0, 24.0)
            if non_c_end_penalty_re.search(text_blob):
                bonus -= 30.0
            return c.score_total + bonus

        ranked_for_c_end = sorted(qualified, key=_c_end_rank_score, reverse=True)
        # 过滤掉明显带脏话吐槽或纯抽象随笔的条目，避免污染 C 端早茶
        clean_ranked = [
            c for c in ranked_for_c_end
            if not re.search(r"(goddamn|fuck|shit|is\s+insurance\s+the\s+answer|judgement\s+bubble)", c.cluster_title, re.IGNORECASE)
        ]
        if len(clean_ranked) >= min_needed:
            ranked_for_c_end = clean_ranked

        top_clusters = ranked_for_c_end[:top_target]
        top_ids = {id(c) for c in top_clusters}
        secondary_clusters = [c for c in ranked_for_c_end if id(c) not in top_ids][:sec_max]

        all_sources: list[dict[str, Any]] = []
        all_claims: list[dict[str, Any]] = []
        all_metrics: list[dict[str, Any]] = []
        all_source_images: list[dict[str, Any]] = []

        # 重点 1~3：抓取一手原文并提取过滤后的高清官方原图
        for idx, c in enumerate(top_clusters, 1):
            sub_img_dir = (image_cache_root / f"top_{idx}") if image_cache_root else None
            sub_pack = self.fact_checker.build_evidence_pack(
                run_id,
                c,
                fetch_live_sources=fetch_live_sources,
                image_cache_dir=sub_img_dir,
            )
            all_sources.extend(sub_pack.sources[:2])
            for cl in sub_pack.verified_claims[:6]:
                cl_copy = dict(cl)
                cl_copy["claim"] = f"[重点{idx} | {c.cluster_title[:56]}] {cl_copy['claim']}"
                all_claims.append(cl_copy)
            all_metrics.extend(sub_pack.verified_metrics[:3])
            for im in sub_pack.source_images[:2]:
                im_copy = dict(im)
                im_copy["image_id"] = f"orig_{len(all_source_images) + 1}"
                im_copy["alt"] = f"[重点{idx}] {im_copy.get('alt') or c.cluster_title[:40]}"
                all_source_images.append(im_copy)

        # 其他值得看（快讯 1~N）：写入已核验的标题、摘要与原始信源 URL
        for idx, c in enumerate(secondary_clusters, 1):
            lead = c.items[0]
            all_sources.append(
                {
                    "source_name": lead.source_name,
                    "source_tier": lead.source_tier,
                    "source_url": lead.source_url,
                    "published_at": lead.published_at,
                }
            )
            summary_clean = " ".join((lead.summary or "").split())[:260]
            all_claims.append(
                {
                    "claim": f"[快讯{idx}] {lead.title}。{summary_clean}",
                    "source_name": lead.source_name,
                    "source_url": lead.source_url,
                    "evidence_type": "verified_rss_or_api_summary",
                }
            )

        lead_cluster = top_clusters[0]
        combined_pack = EvidencePack(
            topic_id=lead_cluster.cluster_id or 0,
            topic_title=" / ".join(c.cluster_title[:36] for c in top_clusters),
            sources=all_sources,
            verified_claims=all_claims,
            verified_metrics=all_metrics,
            source_images=all_source_images,
            is_sufficient=(len(all_claims) >= 6 and len(all_sources) >= 3),
        )
        summary_meta = {
            "top_count": len(top_clusters),
            "secondary_count": len(secondary_clusters),
            "top_titles": [c.cluster_title for c in top_clusters],
            "secondary_titles": [c.cluster_title for c in secondary_clusters],
        }
        return lead_cluster, combined_pack, (top_clusters + secondary_clusters), summary_meta

    def _select_best_qualified_topic(
        self,
        run_id: str,
        clusters: list[TopicCluster],
        *,
        topic_keyword: str = "",
        fetch_live_sources: bool = False,
        image_cache_dir: Path | None = None,
        raw_image_candidates: list[dict[str, Any]] | None = None,
        image_http_fetcher: Any = None,
    ) -> tuple[TopicCluster | None, EvidencePack | None, str]:
        """独立顺序门禁：1.国内合规红线 -> 2.公众号内容定位 -> 3.30天去重 -> 4.爆款评分阈值 -> 5.真实原文事实证据包(含官方原图抓取)。"""
        ordered = list(clusters)
        if topic_keyword:
            kw = topic_keyword.strip().lower()
            matched = [c for c in ordered if kw in (c.cluster_title + " " + c.entity_fingerprint).lower()]
            others = [c for c in ordered if c not in matched]
            ordered = matched + others

        reject_reasons: list[str] = []
        for cluster in ordered:
            topic_text = " ".join(f"{it.title} {it.summary}" for it in cluster.items)
            comp = self.compliance.check_text(run_id, "topic", topic_text)
            if not comp.passed:
                cluster.compliance_status = comp.action
                reject_reasons.append(f"《{cluster.cluster_title[:24]}》合规拦截: {comp.summary()}")
                continue
            cluster.compliance_status = "PASS"

            pos = self.compliance.check_positioning(
                run_id, topic_text, source_tiers={it.source_tier for it in cluster.items}
            )
            if not pos.passed:
                cluster.positioning_status = pos.action
                reject_reasons.append(f"《{cluster.cluster_title[:24]}》内容定位淘汰: {pos.summary()}")
                continue
            cluster.positioning_status = "PASS"

            if cluster.dedup_status == "DUPLICATE_BLOCKED":
                reject_reasons.append(f"《{cluster.cluster_title[:24]}》{cluster.dedup_reason}")
                continue
            if cluster.score_total < self.min_topic_score:
                reject_reasons.append(f"《{cluster.cluster_title[:24]}》得分 {cluster.score_total} < {self.min_topic_score}")
                continue
            pack = self.fact_checker.build_evidence_pack(
                run_id,
                cluster,
                fetch_live_sources=fetch_live_sources,
                image_cache_dir=image_cache_dir,
                raw_image_candidates=raw_image_candidates,
                image_http_fetcher=image_http_fetcher,
            )
            if not pack.is_sufficient:
                reject_reasons.append(f"《{cluster.cluster_title[:24]}》事实核查不足: {pack.reject_reason}")
                continue
            return cluster, pack, ""
        return None, None, "；".join(reject_reasons[:4]) or "当日无达标候选热点"

    def run(
        self,
        *,
        run_date: str | None = None,
        offline_items: list[dict[str, Any]] | None = None,
        now_utc: datetime | None = None,
        topic_keyword: str = "",
        run_env: str = "prod",
        raw_image_candidates: list[dict[str, Any]] | None = None,
        image_http_fetcher: Any = None,
    ) -> PipelineOutcome:
        r_date = run_date or datetime.now(CST).strftime("%Y-%m-%d")
        run_rec = self.db.get_or_create_run(r_date)
        run_id = run_rec["run_id"]

        if run_rec.get("status") == "DRAFT_READY" and run_rec.get("draft_media_id"):
            logger.info("当日任务 %s 已完成草稿写入(%s)，幂等跳过", run_id, run_rec["draft_media_id"])
            return PipelineOutcome(
                run_id=run_id,
                run_date=r_date,
                status="DRAFT_READY",
                draft_media_id=str(run_rec["draft_media_id"]),
                total_cost_usd=float(run_rec.get("total_cost_usd", 0.0)),
                peak_rss_mb=float(run_rec.get("peak_rss_mb", 0.0)),
                reason="幂等跳过：当日草稿已存在",
            )

        try:
            return self._run_inner(
                run_id=run_id,
                r_date=r_date,
                offline_items=offline_items,
                now_utc=now_utc,
                topic_keyword=topic_keyword,
                run_env=run_env,
                raw_image_candidates=raw_image_candidates,
                image_http_fetcher=image_http_fetcher,
            )
        except Exception as exc:
            mem_err = get_memory_snapshot()
            cur_stage = "INIT"
            with self.db.transaction() as conn:
                cur_row = conn.execute(
                    "SELECT current_stage FROM pipeline_runs WHERE run_id = ?", (run_id,)
                ).fetchone()
                if cur_row and cur_row["current_stage"]:
                    cur_stage = str(cur_row["current_stage"])
            self.db.update_run_stage(
                run_id,
                cur_stage,
                status="FAILED",
                peak_rss_mb=mem_err.hwm_mb,
                error_summary=f"{type(exc).__name__}: {str(exc)[:260]}",
                finished=True,
            )
            raise

    def _run_inner(
        self,
        *,
        run_id: str,
        r_date: str,
        offline_items: list[dict[str, Any]] | None,
        now_utc: datetime | None,
        topic_keyword: str,
        run_env: str,
        raw_image_candidates: list[dict[str, Any]] | None = None,
        image_http_fetcher: Any = None,
    ) -> PipelineOutcome:
        out_dir = self.config.data_dir / "runs" / run_id
        out_dir.mkdir(parents=True, exist_ok=True)
        is_live = offline_items is None

        # Stage 1: 采集
        logger.info("[阶段 1/5] 开始多来源热点采集 (run_id=%s, env=%s)...", run_id, run_env)
        if offline_items is not None:
            items: list[RawItem] = self.collector.ingest_offline_items(run_id, offline_items)
        else:
            items = self.collector.collect_live(run_id, now_utc=now_utc)
        mem = get_memory_snapshot()
        self.db.update_run_stage(run_id, "COLLECTED", peak_rss_mb=mem.hwm_mb)

        # Stage 2-4: 聚类评分 + 按 run_env 隔离的 30 天去重 + 合规/定位双门禁 + 一手原文事实核查与官方原图抓取
        logger.info("[阶段 2/5] 已采集 %d 条线索，正在执行合规/定位审核、一手官方原文核查与原图提取...", len(items))
        clusters = self.topic_engine.rank_and_dedup(run_id, items, now_utc=now_utc, run_env=run_env)

        briefing_mode = False
        briefing_clusters: list[TopicCluster] = []
        briefing_summary: dict[str, Any] = {}
        selected_cluster: TopicCluster | None = None
        pack: EvidencePack | None = None
        no_topic_reason = ""

        if (
            self.default_mode == "daily_briefing"
            and not topic_keyword
            and raw_image_candidates is None
        ):
            b_lead, b_pack, b_clusters, b_meta = self._select_briefing_bundle(
                run_id,
                clusters,
                fetch_live_sources=is_live,
                image_cache_root=out_dir / "source_images_raw",
            )
            if b_lead and b_pack and b_pack.is_sufficient:
                briefing_mode = True
                selected_cluster = b_lead
                pack = b_pack
                briefing_clusters = b_clusters
                briefing_summary = b_meta

        if not briefing_mode:
            selected_cluster, pack, no_topic_reason = self._select_best_qualified_topic(
                run_id,
                clusters,
                topic_keyword=topic_keyword,
                fetch_live_sources=is_live,
                image_cache_dir=out_dir / "source_images_raw",
                raw_image_candidates=raw_image_candidates,
                image_http_fetcher=image_http_fetcher,
            )
        mem = release_memory()
        if not selected_cluster or not pack:
            cost = self.db.get_run_cost_usd(run_id)
            m_cost = self.db.get_month_cost_usd()
            msg = self.notifier.format_abort_message(
                run_date=r_date,
                reason=no_topic_reason,
                run_cost_usd=cost,
                month_cost_usd=m_cost,
                peak_rss_mb=mem.hwm_mb,
            )
            self.notifier.send(msg)
            self.db.update_run_stage(
                run_id, "SCORED", status="ABORTED_NO_TOPIC",
                peak_rss_mb=mem.hwm_mb, error_summary=no_topic_reason, finished=True,
            )
            return PipelineOutcome(
                run_id=run_id, run_date=r_date, status="ABORTED_NO_TOPIC",
                total_cost_usd=cost, peak_rss_mb=mem.hwm_mb,
                notification_text=msg, reason=no_topic_reason,
            )

        self.db.update_run_stage(
            run_id, "FACT_CHECKED", selected_topic_id=selected_cluster.cluster_id, peak_rss_mb=mem.hwm_mb
        )

        # Stage 5: 标题竞争与主编策划（优先复用官方原图，有原图绝不多调生图 API）
        if briefing_mode:
            logger.info(
                "[阶段 3/5] 多热点简报已锁定 %d 条重点 + %d 条快讯（核验证据 %d 段，可用官方原图 %d 张），正在执行标题竞争与主编策划...",
                briefing_summary.get("top_count", 3),
                briefing_summary.get("secondary_count", 0),
                len(pack.verified_claims),
                len(pack.source_images),
            )
        else:
            logger.info(
                "[阶段 3/5] 选题锁定《%s》(核验原文 %d 段，可用官方原图 %d 张)，正在执行 10选1 标题竞争与主编策划...",
                selected_cluster.cluster_title[:48],
                len(pack.verified_claims),
                len(pack.source_images),
            )
        brief: EditorialBrief = self.editor.plan(
            run_id,
            selected_cluster,
            pack,
            briefing_mode=briefing_mode,
            briefing_summary=briefing_summary,
        )
        self.db.update_run_stage(
            run_id, "PLANNED", peak_rss_mb=get_memory_snapshot().hwm_mb,
            checkpoint_update={"selected_title": brief.selected_title},
        )
        self.notifier.send_stage_update(
            f"[1/4] 选题锁定：{brief.selected_title[:24]}",
            (
                f"### ☕ 热乎的AI早茶（{r_date}）实时进度 1/4\n"
                f"- **内容类型**：{brief.metadata.get('content_type_label', '科技资讯')}\n"
                f"- **拟定主标题**：{brief.selected_title}\n"
                f"- **一手证据**：核验原文 `{len(pack.verified_claims)}` 段 | 可复用官方原图 `{len(pack.source_images)}` 张\n"
                f"- **下一步**：正在执行 V3.0 写作、错别字与事实审校..."
            ),
        )

        # Stage 6 (先文字后生图！): 短文创作 + 独立错别字/事实/去AI味审校 + 纯文本硬质检
        logger.info("[阶段 4/5] 主标题选定《%s》，正在创作真人质感短文并执行错别字/事实/去AI味审校...", brief.selected_title)
        draft: ArticleDraft | None = None
        text_qa: QAReport | None = None
        proof_report = ProofreadReport()
        feedback = ""

        from zaocha2.publish_existing import revise_paid_perk_article

        self.db.reconcile_stale_running_runs(active_run_id=run_id, min_age_seconds=300)
        for attempt in range(1, self.max_qa_retries + 2):
            draft = self.writer.write(run_id, brief, pack, revision_feedback=feedback)
            rev = revise_paid_perk_article(
                run_id,
                draft,
                backup_titles=brief.backup_titles,
                compliance=self.compliance,
            )
            brief.selected_title = draft.title
            brief.backup_titles = rev.revised_backup_titles

            # 独立错别字校对 + 事实口径交叉核查 + 深度去 AI 味润色
            draft, proof_report = self.proofreader.verify_and_humanize(
                run_id,
                draft,
                pack,
                run_date=r_date,
                is_special_topic=brief.is_special_topic,
            )
            rev_after = revise_paid_perk_article(
                run_id,
                draft,
                backup_titles=brief.backup_titles,
                compliance=self.compliance,
            )
            brief.selected_title = draft.title
            brief.backup_titles = rev_after.revised_backup_titles

            text_qa = self.qa.review_text_only(
                run_id, draft, pack, is_special_topic=brief.is_special_topic
            )
            with self.db.transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO articles
                    (run_id, attempt_no, candidate_titles_json, selected_title, digest,
                     body_markdown, body_html, char_count, qa_score, qa_report_json,
                     compliance_report_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id, attempt,
                        json.dumps([c.title for c in brief.all_candidates], ensure_ascii=False),
                        draft.title, draft.digest, draft.body_markdown, "",
                        draft.char_count, text_qa.format_compliance_score,
                        json.dumps(
                            {
                                "passed": text_qa.passed,
                                "format_compliance_score": text_qa.format_compliance_score,
                                "editorial_quality_review": text_qa.editorial_quality_review,
                                "hard_failures": text_qa.hard_failures,
                                "warnings": text_qa.warnings,
                                "metrics": text_qa.metrics,
                                "proofread": proof_report.__dict__,
                            },
                            ensure_ascii=False,
                        ),
                        "{}", utc_now_iso(),
                    ),
                )
            if text_qa.passed:
                break
            feedback = text_qa.to_feedback_text()
            logger.warning("第 %d 次文字质检未通过(格式合规分=%.1f，未触发付费生图): %s", attempt, text_qa.format_compliance_score, feedback)

        mem = release_memory()
        assert draft is not None and text_qa is not None
        if not text_qa.passed:
            reason = f"连续 {self.max_qa_retries + 1} 次文字质检未达标(格式合规分={text_qa.format_compliance_score}，已拦截生图省去图片费用): " + "; ".join(
                text_qa.hard_failures[:3]
            )
            cost = self.db.get_run_cost_usd(run_id)
            m_cost = self.db.get_month_cost_usd()
            msg = self.notifier.format_abort_message(
                run_date=r_date, reason=reason, run_cost_usd=cost, month_cost_usd=m_cost, peak_rss_mb=mem.hwm_mb
            )
            self.notifier.send(msg)
            self.db.update_run_stage(
                run_id, "DRAFTED", status="REJECTED_QUALITY",
                peak_rss_mb=mem.hwm_mb, error_summary=reason, finished=True,
            )
            return PipelineOutcome(
                run_id=run_id, run_date=r_date, status="REJECTED_QUALITY",
                selected_title=draft.title, qa_score=text_qa.format_compliance_score,
                total_cost_usd=cost, peak_rss_mb=mem.hwm_mb,
                notification_text=msg, reason=reason,
            )

        self.db.update_run_stage(run_id, "DRAFTED", peak_rss_mb=mem.hwm_mb)
        self.notifier.send_stage_update(
            f"[2/4] 文字审校通过（{text_qa.format_compliance_score:.0f}分）",
            (
                f"### ✍️ 热乎的AI早茶（{r_date}）实时进度 2/4\n"
                f"- **定稿标题**：{draft.title}\n"
                f"- **正文字数**：`{draft.char_count}` 字 | **V3.0 文字审核分**：`{text_qa.format_compliance_score:.1f}`\n"
                f"- **下一步**：正在生成配图（复用官方原图 `{len(brief.reused_source_images)}` 张 + AI 补图 `{len(brief.visual_prompts)}` 张）..."
            ),
        )

        # Stage 7-8 (优先直接复用对应官方原图，仅对剩余缺口调用 Nano Banana + 真实数据图表)
        official_assets: list[VisualAsset] = materialize_reused_source_assets(
            run_id,
            self.db,
            out_dir / "images",
            brief.reused_source_images,
            pack.source_images,
            cover_width=self.visuals.cover_w,
            cover_height=self.visuals.cover_h,
        )
        ai_assets: list[VisualAsset] = (
            self.visuals.generate_assets(run_id, out_dir / "images", brief.visual_prompts)
            if brief.visual_prompts
            else []
        )
        chart_assets: list[VisualAsset] = (
            self.charts.render_charts(run_id, out_dir / "charts", brief.chart_specs)
            if brief.chart_specs
            else []
        )
        combined_raw = official_assets + ai_assets + chart_assets
        all_assets = (
            [a for a in combined_raw if a.asset_role == "cover"]
            + [a for a in combined_raw if a.asset_role != "cover"]
        )
        self.db.update_run_stage(run_id, "VISUALS_READY", peak_rss_mb=get_memory_snapshot().hwm_mb)

        # Stage 9-10: 严格图文交替排版 + 完整图文终审（格式合规分 + 独立编辑质量提示）
        article_html = self.formatter.render(draft, all_assets, pack)
        qa_report = self.qa.review(
            run_id, draft, all_assets, article_html, pack, is_special_topic=brief.is_special_topic
        )
        mem = release_memory()
        if not qa_report.passed:
            reason = f"图文终审未通过(格式合规分={qa_report.format_compliance_score}): " + "; ".join(qa_report.hard_failures[:3])
            cost = self.db.get_run_cost_usd(run_id)
            m_cost = self.db.get_month_cost_usd()
            msg = self.notifier.format_abort_message(
                run_date=r_date, reason=reason, run_cost_usd=cost, month_cost_usd=m_cost, peak_rss_mb=mem.hwm_mb
            )
            self.notifier.send(msg)
            self.db.update_run_stage(
                run_id, "FORMATTED", status="REJECTED_QUALITY",
                peak_rss_mb=mem.hwm_mb, error_summary=reason, finished=True,
            )
            return PipelineOutcome(
                run_id=run_id, run_date=r_date, status="REJECTED_QUALITY",
                selected_title=draft.title, qa_score=qa_report.format_compliance_score,
                total_cost_usd=cost, peak_rss_mb=mem.hwm_mb,
                notification_text=msg, reason=reason,
            )

        # 保存自包含高清手机端预览 HTML + 高清手机端长截图 PNG + 完整多页 PDF + 交付报告包
        inline_cnt = sum(1 for a in all_assets if a.asset_role != "cover")
        self.notifier.send_stage_update(
            f"[3/4] 配图与终审通过（{qa_report.score:.1f}分）",
            (
                f"### 🎨 热乎的AI早茶（{r_date}）实时进度 3/4\n"
                f"- **标题**：{draft.title}\n"
                f"- **规格**：`{draft.char_count}` 字 | 封面 1 张 + 正文配图 `{inline_cnt}` 张\n"
                f"- **V3.0 终审总分**：`{qa_report.score:.1f} / 100`\n"
                f"- **下一步**：正在上传微信公众号素材并写入草稿箱..."
            ),
        )
        import resource
        from zaocha2.disk_guard import collect_resource_report

        html_path = out_dir / "mobile_preview_standalone.html"
        long_png_path = out_dir / "mobile_preview_long.png"
        pdf_path = out_dir / "mobile_preview.pdf"
        html_path.write_text(
            self.formatter.render_standalone_mobile_html(
                draft, all_assets, pack,
                qa_summary=f"格式合规分 {qa_report.format_compliance_score:.0f}（需人工复核内容质量）",
            ),
            encoding="utf-8",
        )
        self.formatter.render_mobile_long_image_and_pdf(
            draft, all_assets, pack, png_path=long_png_path, pdf_path=pdf_path
        )
        (out_dir / "article.md").write_text(f"# {draft.title}\n\n{draft.body_markdown}\n", encoding="utf-8")

        mem = release_memory()
        ru = resource.getrusage(resource.RUSAGE_SELF)
        res_stats = collect_resource_report(self.config.data_dir)
        res_stats["cpu_user_sec"] = round(ru.ru_utime, 3)
        res_stats["cpu_sys_sec"] = round(ru.ru_stime, 3)

        with self.db.transaction() as conn:
            api_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT provider, model, stage, input_tokens, output_tokens, image_count, cost_usd, latency_ms, status "
                    "FROM api_usage_log WHERE run_id = ? ORDER BY id ASC",
                    (run_id,),
                ).fetchall()
            ]
        delivery_report = {
            "spec_version": "3.0",
            "run_id": run_id,
            "run_env": run_env,
            "content_type": brief.metadata.get("content_type", ""),
            "content_type_label": brief.metadata.get("content_type_label", ""),
            "selected_title": draft.title,
            "backup_titles": brief.backup_titles,
            "all_candidate_titles": [
                {"title": c.title, "style": c.style, "score": c.score, "passed": c.passed_compliance, "reject_reason": c.reject_reason}
                for c in brief.all_candidates
            ],
            "visual_theme": brief.metadata.get("visual_theme", ""),
            "reused_official_images_count": len(official_assets),
            "ai_generated_images_count": len(ai_assets),
            "proofread_report": proof_report.__dict__,
            "qa_score_v3": qa_report.score,
            "qa_rubric_breakdown": qa_report.rubric_breakdown,
            "qa_veto_failures": qa_report.veto_failures,
            "format_compliance_score": qa_report.format_compliance_score,
            "editorial_quality_review": qa_report.editorial_quality_review,
            "qa_metrics": qa_report.metrics,
            "qa_warnings": qa_report.warnings,
            "fact_check_sources": pack.sources,
            "fact_check_verbatim_claims": pack.verified_claims,
            "assets": [
                {"slot_id": a.slot_id, "role": a.asset_role, "path": a.local_path, "source_type": a.source_type, "model_or_source": a.model_or_source, "caption": a.caption, "gb45438_hash": a.implicit_meta_hash}
                for a in all_assets
            ],
            "api_calls_count": len(api_rows),
            "api_calls": api_rows,
            "total_cost_usd": round(self.db.get_run_cost_usd(run_id), 6),
            "system_resources": res_stats,
            "peak_rss_mb": mem.hwm_mb,
            "standalone_mobile_html": str(html_path),
            "mobile_long_screenshot_png": str(long_png_path),
            "mobile_preview_pdf": str(pdf_path),
        }
        (out_dir / "delivery_report.json").write_text(
            json.dumps(delivery_report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self.db.update_run_stage(run_id, "QA_PASSED", peak_rss_mb=mem.hwm_mb)

        # Stage 11: 公众号上传（仅在明确授权 allow_live_upload=True 时调用真实接口）
        draft_media_id = "DRY_RUN_NO_UPLOAD"
        final_status = "DRY_RUN_PASSED"
        rb_summary = ""
        if self.allow_live_upload:
            prepared_assets, _asset_audit = self.publisher.audit_and_prepare_assets(
                run_id,
                all_assets,
                upload_cache_dir=out_dir / "wechat_upload_ready",
                article_html_preview=article_html,
            )
            upload_res = self.publisher.publish_draft_idempotent(
                run_id=run_id,
                title=draft.title,
                digest=draft.digest,
                author="AI早茶",
                html_renderer=lambda umap: self.formatter.render(draft, prepared_assets, pack, url_map=umap),
                assets=prepared_assets,
            )
            draft_media_id = upload_res.draft_media_id
            final_status = "DRAFT_READY"
            rb = upload_res.readback_verification
            if rb.get("verified"):
                rb_summary = (
                    f"通过（标题一致 | 封面 {str(rb.get('readback_thumb_media_id', ''))[:16]}... | "
                    f"正文微信图 {rb.get('readback_mmbiz_image_count', 0)} 张）"
                )

        # 按 run_env 隔离写入 30 天去重表（同时记录一手信源 URL 与核心事实；多热点简报模式下逐条写入防止明天重复）
        if briefing_mode and briefing_clusters:
            for bc in briefing_clusters:
                bc_urls = [
                    f"URL:{it.source_url}"
                    for it in bc.items[:3]
                    if it.source_url
                ]
                bc_facts = [f"{it.title[:80]} {(it.summary or '')[:60]}".strip() for it in bc.items[:2]]
                self.db.record_published_topic(
                    topic_hash=bc.topic_hash,
                    entity_fingerprint=bc.entity_fingerprint,
                    title=bc.cluster_title[:80],
                    key_facts=bc_urls + bc_facts,
                    draft_media_id=draft_media_id,
                    run_env=run_env,
                )
        else:
            saved_urls = [
                f"URL:{s['source_url']}"
                for s in pack.sources[:5]
                if isinstance(s, dict) and s.get("source_url")
            ]
            self.db.record_published_topic(
                topic_hash=selected_cluster.topic_hash,
                entity_fingerprint=selected_cluster.entity_fingerprint,
                title=draft.title,
                key_facts=saved_urls + [c["claim"][:100] for c in pack.verified_claims[:3]],
                draft_media_id=draft_media_id,
                run_env=run_env,
            )

        # Stage 12: OpenClaw 通知
        cost = self.db.get_run_cost_usd(run_id)
        m_cost = self.db.get_month_cost_usd()
        mem = release_memory()
        inline_cnt = sum(1 for a in all_assets if a.asset_role != "cover")
        notify_msg = self.notifier.format_draft_ready_message(
            run_date=r_date,
            title=draft.title,
            backup_titles=brief.backup_titles,
            digest=draft.digest,
            char_count=draft.char_count,
            inline_image_count=inline_cnt,
            qa_score=qa_report.format_compliance_score,
            draft_media_id=draft_media_id,
            run_cost_usd=cost,
            month_cost_usd=m_cost,
            peak_rss_mb=mem.hwm_mb,
            readback_summary=rb_summary,
        )
        self.notifier.send(notify_msg)
        self.db.update_run_stage(
            run_id, "NOTIFIED", status=final_status,
            draft_media_id=draft_media_id if self.allow_live_upload else None,
            peak_rss_mb=mem.hwm_mb, finished=True,
        )
        return PipelineOutcome(
            run_id=run_id,
            run_date=r_date,
            status=final_status,
            selected_title=draft.title,
            draft_media_id=draft_media_id,
            qa_score=qa_report.format_compliance_score,
            total_cost_usd=cost,
            peak_rss_mb=mem.hwm_mb,
            output_html_path=str(html_path),
            notification_text=notify_msg,
        )
