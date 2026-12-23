"""端到端状态机流水线编排器（幂等、断点恢复、有界重试、宁缺毋滥、峰值内存监测）。"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, replace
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
from zaocha2.reader_review import check_structure, review_images, review_reader_value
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

    def _rerank_candidates_with_llm(
        self,
        run_id: str,
        eligible: list[TopicCluster],
    ) -> list[TopicCluster]:
        """用极低成本 Gemini 主编排序替代纯关键词排序，优先锁定 24h 内、大众强感知、C 端高传播价值热点。"""
        top_n = eligible[:15]
        if len(top_n) < 2:
            return eligible
        payload = []
        for idx, c in enumerate(top_n):
            lead_item = c.items[0]
            payload.append({
                "idx": idx,
                "title": c.cluster_title[:140],
                "source": lead_item.source_name,
                "category": lead_item.category,
                "age_hours": c.score_breakdown.get("newest_age_hours"),
                "rule_score": c.score_total,
                "summary": (lead_item.summary or "")[:180],
            })
        prompt = (
            "你是微信公众号「热乎的AI早茶」资深主编。本号核心定位是「AI 热点 × 各行各业普通人如何用 AI / Agent 变现与降本增效」，"
            "读者覆盖电商/跨境卖家、自媒体创作者、设计/营销运营、教培/咨询/财税、个体小老板及想做副业的普通职场人，绝不仅限于程序员。"
            "请从下方候选新闻中重新排序，挑出最适合今天头条主稿的顺序。\n"
            "排序硬标准（按重要性从高到低）：\n"
            "1. 跨行业普通人可落地的变现/降本价值：优先非程序员也能直接用上的 AI / Agent 新能力（如 AI 视频/生图/设计、语音/客服/营销/购物 Agent、金融/办公/文档/表格自动化、大众手机 App、模型降价或免费权益红利）。\n"
            "2. 极强时效性：优先 24 小时内刚刚发生的新闻，把超过 48 小时的旧闻往后排。\n"
            "3. 主动降权纯程序员向内容：纯写代码工具（IDE/CLI/代码补丁）、冷门开源微调权重和底层开发库更新，除非破圈影响大众，否则排在通用行业与 C 端应用之后。\n"
            '只返回JSON：{"ranked_indices":[0,2,1,...],"top_reason":"一句话说明第1名对各行各业普通人用AI变现或省钱的价值"}。\n'
            + json.dumps(payload, ensure_ascii=False)
        )
        try:
            from zaocha2.editor import _strip_json_fences
            resp = self.llm.generate_text(
                run_id=run_id,
                stage="topic_curation",
                tier="verification",
                temperature=0.1,
                response_mime_type="application/json",
                prompt=prompt,
            )
            data = json.loads(_strip_json_fences(resp.text))
            raw_idxs = data.get("ranked_indices", [])
            if not isinstance(raw_idxs, list):
                return eligible
            seen: set[int] = set()
            reordered: list[TopicCluster] = []
            for i in raw_idxs:
                if isinstance(i, int) and 0 <= i < len(top_n) and i not in seen:
                    seen.add(i)
                    reordered.append(top_n[i])
            for i, c in enumerate(top_n):
                if i not in seen:
                    reordered.append(c)
            reordered.extend(eligible[len(top_n):])
            if reordered:
                logger.info(
                    "AI主编大众选题重排完成：首选《%s》(理由: %s)",
                    reordered[0].cluster_title[:48],
                    str(data.get("top_reason", ""))[:80],
                )
            return reordered
        except Exception as exc:
            logger.warning("AI主编选题重排失败，回退规则排序: %s", exc)
            return eligible

    def _select_briefing_bundle(
        self,
        run_id: str,
        clusters: list[TopicCluster],
        *,
        fetch_live_sources: bool = False,
        image_cache_root: Path | None = None,
        exclude_topic_hashes: set[str] | None = None,
        curated_order_cache: list[str] | None = None,
    ) -> tuple[TopicCluster | None, EvidencePack | None, list[TopicCluster], dict[str, Any]]:
        """只从达到头条门槛且独立取证成功的候选中选主稿。快讯不得补足主稿证据。"""
        floor = max(self.min_topic_score, float(self.briefing_cfg.get("top_min_score", 74)))
        secondary_floor = float(self.briefing_cfg.get("secondary_min_score", 70))
        limit = max(0, min(3, int(self.briefing_cfg.get("secondary_stories_max", 3))))
        excluded = exclude_topic_hashes or set()

        def rank(c: TopicCluster) -> tuple[float, float]:
            # 加权只影响已达标候选的顺序。区分实际互动、C端大众属性与新鲜度。
            metrics = c.score_breakdown
            heat = str(metrics.get("heat_basis", "")).startswith("REAL_METRIC")
            audience = any(i.category in {"consumer_ai_product", "consumer_ai_news", "cn_consumer_ai"}
                           for i in c.items)
            age_h = metrics.get("newest_age_hours")
            fresh_bonus = 3.0 if (isinstance(age_h, (int, float)) and age_h <= 24.0) else 0.0
            return c.score_total + 4 * audience + 2 * heat + fresh_bonus, c.score_total

        ordered = sorted((c for c in clusters if c.items and c.dedup_status != "DUPLICATE_BLOCKED"
                          and c.topic_hash not in excluded
                          and not re.search(r"\b(?:goddamn|fuck|shit)\b", c.cluster_title, re.I)),
                         key=rank, reverse=True)
        eligible = [c for c in ordered if c.score_total >= floor]
        if curated_order_cache:
            pos = {h: idx for idx, h in enumerate(curated_order_cache)}
            eligible = sorted(eligible, key=lambda c: pos.get(c.topic_hash, 10_000))
        elif fetch_live_sources and self.llm.allow_paid_calls and len(eligible) >= 2 and not excluded:
            eligible = self._rerank_candidates_with_llm(run_id, eligible)
            if curated_order_cache is not None:
                curated_order_cache.extend(c.topic_hash for c in eligible)
        lead, pack, reason = self._select_best_qualified_topic(
            run_id, eligible, fetch_live_sources=fetch_live_sources,
            image_cache_dir=image_cache_root,
        )
        if not lead or not pack:
            return None, None, [], {"reason": reason if eligible else f"没有达到主稿门槛 {floor:g} 分的选题"}
        meta = {"top_count": 1, "secondary_count": 0, "secondary_titles": [],
                "lead_score": lead.score_total, "heat_basis": lead.score_breakdown.get("heat_basis", "UNKNOWN")}
        if lead.score_total >= self.editor.special_min_score or not limit:
            return lead, pack, [lead], meta

        used = {TopicEngine._normalize_url(i.source_url) for i in lead.items if i.source_url}
        selected = [lead]
        sources, claims = list(pack.sources), list(pack.verified_claims)
        for c in ordered:
            if len(selected) > limit:
                break
            if c is lead or c.score_total < secondary_floor or c.topic_hash in {x.topic_hash for x in selected}:
                continue
            urls = {TopicEngine._normalize_url(i.source_url) for i in c.items if i.source_url}
            if not urls or urls & used:
                continue
            # 快讯仅报道有明确一手出处、摘要实质内容的变化，不借用其他事件的数据。
            item = next((i for i in c.items if i.source_tier in {"primary_official", "open_source_release"}
                         and i.source_url.startswith(("https://", "http://"))
                         and len((i.summary or "").strip()) >= 24), None)
            if not item:
                continue
            text = " ".join(f"{i.title} {i.summary}" for i in c.items)
            if not self.compliance.check_text(run_id, "topic", text).passed:
                continue
            if not self.compliance.check_positioning(run_id, text, source_tiers={i.source_tier for i in c.items}).passed:
                continue
            key = f"brief_{len(selected)}"
            origin = {"source_name": item.source_name, "source_url": item.source_url, "story_id": key}
            sources.append(dict(origin, source_tier=item.source_tier, published_at=item.published_at))
            claims.append(dict(origin, claim=f"{item.title}。{item.summary[:380]}",
                               evidence_type="rss_or_api_summary"))
            used.update(urls)
            selected.append(c)
            meta["secondary_titles"].append(item.title)
        meta["secondary_count"] = len(selected) - 1
        # 只有主稿拥有数字指标与配图，避免跨事件错用图表。
        return lead, replace(pack, sources=sources, verified_claims=claims), selected, meta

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
            items = self.collector.merge_with_recent_pool(items, run_id=run_id, lookback_hours=4, now_utc=now_utc)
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
        brief: EditorialBrief | None = None
        draft: ArticleDraft | None = None
        text_qa: QAReport | None = None
        proof_report = ProofreadReport()
        reader_report: dict[str, Any] = {}
        no_topic_reason = ""
        last_reject_reason = ""

        can_fallback_candidate = (
            is_live
            and self.llm.allow_paid_calls
            and self.default_mode == "daily_briefing"
            and not topic_keyword
            and raw_image_candidates is None
        )
        max_cand_tries = 2 if can_fallback_candidate else 1
        excluded_hashes: set[str] = set()
        curated_order_cache: list[str] = []

        from zaocha2.publish_existing import revise_paid_perk_article
        self.db.reconcile_stale_running_runs(active_run_id=run_id, min_age_seconds=300)

        for cand_try in range(1, max_cand_tries + 1):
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
                    exclude_topic_hashes=excluded_hashes,
                    curated_order_cache=curated_order_cache,
                )
                selected_cluster, pack = b_lead, b_pack
                briefing_clusters, briefing_summary = b_clusters, b_meta
                no_topic_reason = b_meta.get("reason", "")
                briefing_mode = len(b_clusters) > 1
            else:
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
                if cand_try > 1 and last_reject_reason:
                    break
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
                    "[阶段 3/5] 已锁定 %d 条重点 + %d 条快讯（核验证据 %d 段，可用官方原图 %d 张），正在执行标题竞争与主编策划...",
                    briefing_summary.get("top_count", 1),
                    briefing_summary.get("secondary_count", 0),
                    len(pack.verified_claims),
                    len(pack.source_images),
                )
            else:
                logger.info(
                    "[阶段 3/5] 选题锁定《%s》(核验原文 %d 段，可用官方原图 %d 张)，正在执行 标题竞争与主编策划...",
                    selected_cluster.cluster_title[:48],
                    len(pack.verified_claims),
                    len(pack.source_images),
                )
            try:
                brief = self.editor.plan(
                    run_id,
                    selected_cluster,
                    pack,
                    briefing_mode=briefing_mode,
                    briefing_summary=briefing_summary,
                    review_titles=is_live,
                )
            except (ValueError, RuntimeError) as plan_exc:
                last_reject_reason = f"标题策划未通过: {plan_exc}"
                if cand_try < max_cand_tries:
                    logger.warning(
                        "主候选《%s》策划阶段失败(%s)，自动顺延尝试第 %d 候选选题...",
                        selected_cluster.cluster_title[:40], plan_exc, cand_try + 1,
                    )
                    excluded_hashes.add(selected_cluster.topic_hash)
                    continue
                if cand_try > 1:
                    break
                raise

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
            draft = None
            text_qa = None
            proof_report = ProofreadReport()
            feedback = ""
            reader_report = {}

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
                reader_report = {}
                if brief.metadata.get("strict_slots"):
                    text_qa.hard_failures.extend(check_structure(draft, brief, pack))
                    if text_qa.hard_failures:
                        text_qa.passed = False
                if text_qa.passed and is_live:
                    reader_report = review_reader_value(
                        self.llm, run_id, draft, brief, pack,
                        int(self.briefing_cfg.get("reader_review_min", 80)),
                    )
                    text_qa.editorial_quality_review["reader"] = reader_report
                    if not reader_report["passed"]:
                        text_qa.passed = False
                        text_qa.hard_failures.append(
                            f"读者复审未通过（{reader_report['score']}分）：{reader_report['feedback']}"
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
                            run_id, (cand_try - 1) * (self.max_qa_retries + 1) + attempt,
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

            if text_qa and text_qa.passed:
                break
            last_reject_reason = (
                f"连续 {self.max_qa_retries + 1} 次文字质检未达标(格式合规分={text_qa.format_compliance_score if text_qa else 0}，已拦截生图省去图片费用): "
                + "; ".join((text_qa.hard_failures if text_qa else ["未知原因"])[:3])
            )
            if cand_try < max_cand_tries:
                logger.warning(
                    "主候选《%s》文字质检未过(%s)，自动顺延尝试第 %d 候选选题...",
                    selected_cluster.cluster_title[:40], last_reject_reason[:100], cand_try + 1,
                )
                excluded_hashes.add(selected_cluster.topic_hash)
                continue

        mem = release_memory()
        if not text_qa or not text_qa.passed or draft is None or brief is None or selected_cluster is None or pack is None:
            reason = last_reject_reason or no_topic_reason or "文字质检未通过"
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
                selected_title=draft.title if draft else "",
                qa_score=text_qa.format_compliance_score if text_qa else 0.0,
                total_cost_usd=cost, peak_rss_mb=mem.hwm_mb,
                notification_text=msg, reason=reason,
            )

        self.db.update_run_stage(run_id, "DRAFTED", peak_rss_mb=mem.hwm_mb)
        self.notifier.send_stage_update(
            f"[2/4] 文字审校通过（格式{text_qa.format_compliance_score:.0f}分"
            + (f"，读者评审{reader_report['score']}分" if reader_report else "") + "）",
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
        if reader_report:
            qa_report.editorial_quality_review["reader"] = reader_report
        if qa_report.passed and is_live:
            visual_report = review_images(self.llm, run_id, draft, all_assets)
            if not visual_report["passed"] and self.llm.allow_paid_calls and visual_report.get("images"):
                failed_ai = {
                    str(r.get("slot", "")): str(r.get("reason", ""))
                    for r in visual_report["images"]
                    if r.get("ok") is not True
                }
                prompt_by_slot = {
                    str(spec.get("slot_id", "")): spec for spec in (brief.visual_prompts or [])
                }
                retry_specs = []
                for slot_id, fail_reason in failed_ai.items():
                    if slot_id in prompt_by_slot and len(retry_specs) < 2:
                        orig = dict(prompt_by_slot[slot_id])
                        orig["prompt"] = (
                            f"{orig.get('prompt', '')} "
                            f"Important fix: avoid {fail_reason[:120]}; keep clean editorial magazine style, zero text."
                        )
                        retry_specs.append(orig)
                if retry_specs:
                    logger.warning("视觉复审未通过，正在单图重绘 %d 张不合格 AI 配图: %s", len(retry_specs), [s["slot_id"] for s in retry_specs])
                    regen_assets = self.visuals.generate_assets(run_id, out_dir / "images", retry_specs)
                    regen_by_slot = {a.slot_id: a for a in regen_assets}
                    all_assets = [regen_by_slot.get(a.slot_id, a) for a in all_assets]
                    article_html = self.formatter.render(draft, all_assets, pack)
                    visual_report = review_images(self.llm, run_id, draft, all_assets)
            qa_report.editorial_quality_review["visual"] = visual_report
            if not visual_report["passed"]:
                qa_report.passed = False
                qa_report.hard_failures.extend(visual_report["issues"])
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
            f"[3/4] 配图与终审通过（格式{qa_report.score:.1f}分）",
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
        from zaocha2.analytics import AnalyticsReviewer
        performance = AnalyticsReviewer(self.db).build_weekly_report()
        delivery_report = {
            "recent_performance": performance,
            "spec_version": "3.0",
            "run_id": run_id,
            "run_env": run_env,
            "selection": briefing_summary,
            "treatment": brief.metadata.get("treatment", ""),
            "reader_review": reader_report,
            "paragraph_images": [
                {"story_id": "lead", "section": idx, "paragraph": pos, "slot_id": slot}
                for idx, section in enumerate(draft.sections, 1)
                for pos, slot in enumerate(section.get("image_slot_ids", []), 1)
            ],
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
