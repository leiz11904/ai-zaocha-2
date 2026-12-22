"""命令行入口：支持零费用采集与中文爆款选题评估、人工偏好反馈、磁盘清理、状态监控及需显式授权的生产运行。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from zaocha2.collector import HotspotCollector
from zaocha2.compliance import ComplianceEngine
from zaocha2.config import AppConfig
from zaocha2.db import Database
from zaocha2.disk_guard import (
    attach_rotating_file_log,
    cleanup_old_run_caches,
    collect_resource_report,
    ensure_disk_space,
)
from zaocha2.llm_client import GeminiClient
from zaocha2.pipeline import ProductionPipeline
from zaocha2.topic_engine import TopicEngine
from zaocha2.zh_planner import build_chinese_topic_card


def _evaluate_clusters(
    run_id: str,
    clusters: list[Any],
    comp: ComplianceEngine,
    min_score: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """独立执行 合规门禁 -> 内容定位门禁 -> 30天去重 -> 评分阈值，输出前10中文入选候选与淘汰明细。"""
    qualified_cards: list[dict[str, Any]] = []
    eliminated_cards: list[dict[str, Any]] = []

    for c in clusters:
        text = " ".join(f"{it.title} {it.summary}" for it in c.items)
        tiers = {it.source_tier for it in c.items}

        comp_res = comp.check_text(run_id, "topic", text)
        if not comp_res.passed:
            eliminated_cards.append(
                {
                    "raw_title": c.cluster_title,
                    "score_total": c.score_total,
                    "eliminated_by": "COMPLIANCE_BLOCK",
                    "reason": comp_res.summary(),
                    "sources": [it.source_name for it in c.items[:3]],
                }
            )
            continue

        pos_res = comp.check_positioning(run_id, text, source_tiers=tiers)
        if not pos_res.passed:
            eliminated_cards.append(
                {
                    "raw_title": c.cluster_title,
                    "score_total": c.score_total,
                    "eliminated_by": "OFF_POSITIONING",
                    "reason": pos_res.summary(),
                    "sources": [it.source_name for it in c.items[:3]],
                }
            )
            continue

        if c.dedup_status == "DUPLICATE_BLOCKED":
            eliminated_cards.append(
                {
                    "raw_title": c.cluster_title,
                    "score_total": c.score_total,
                    "eliminated_by": "DEDUP_30D",
                    "reason": c.dedup_reason,
                    "sources": [it.source_name for it in c.items[:3]],
                }
            )
            continue

        if c.score_total < min_score:
            eliminated_cards.append(
                {
                    "raw_title": c.cluster_title,
                    "score_total": c.score_total,
                    "eliminated_by": "SCORE_BELOW_THRESHOLD",
                    "reason": f"综合评分 {c.score_total} 低于严选阈值 {min_score}（禁止降低阈值凑数）",
                    "sources": [it.source_name for it in c.items[:3]],
                }
            )
            continue

        reason = (
            f"通过国内合规与内容定位双门禁，综合得分 {c.score_total}（≥{min_score}），"
            f"覆盖 {', '.join(sorted({it.source_name for it in c.items}))}"
        )
        qualified_cards.append(
            build_chinese_topic_card(c, decision="SELECTED_CANDIDATE", decision_reason=reason)
        )

    return qualified_cards[:10], eliminated_cards


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="zaocha2", description="热乎的AI早茶 2.0 生产系统 CLI")
    parser.add_argument("--config-dir", type=Path, default=None)
    parser.add_argument("--data-dir", type=Path, default=None)

    sub = parser.add_subparsers(dest="command", required=True)

    # 1. 零费用在线热点采集 + 合规/定位/去重/6维评分 + 前10中文爆款选题策划
    p_collect = sub.add_parser(
        "collect-score",
        help="零费用执行热点采集、合规与定位双门禁、6维爆款评分及前10中文选题策划",
    )
    p_collect.add_argument("--run-date", default=None)

    # 2. 人工选题偏好反馈
    p_fb = sub.add_parser("feedback", help="记录真实人工选题偏好反馈（like/reject），透明参与后续选题加减分")
    p_fb.add_argument("--target", required=True, help="关键词或实体名，如 'gb10'、'google ai ultra'、'arxiv'")
    p_fb.add_argument("--vote", required=True, choices=["like", "reject"], help="like(偏好加分) 或 reject(降权)")
    p_fb.add_argument("--delta", type=float, default=None, help="自定义分值调整（默认 like=+6.0, reject=-10.0）")
    p_fb.add_argument("--reason", default="", help="人工偏好原因备注")

    # 3. 磁盘缓存清理与 SQLite WAL 压缩
    p_clean = sub.add_parser("cleanup", help="清理过期图片/图表缓存并压缩 SQLite WAL，保护 10GB 磁盘空间")
    p_clean.add_argument("--retention-days", type=int, default=14)

    # 4. 完整生产流水线（默认严格关闭付费调用与微信上传，需显式开启）
    p_run = sub.add_parser("run", help="执行每日精品生产流水线（先文字质检合格后再生成图片）")
    p_run.add_argument("--run-date", default=None)
    p_run.add_argument("--topic-keyword", default="", help="优先匹配指定主题关键词（如 'Google AI Ultra'），仍走完整真实采集与核查")
    p_run.add_argument("--env", choices=["test", "prod"], default="prod", help="运行环境隔离：test 不污染 prod 的 30 天去重记录")
    p_run.add_argument("--max-run-cost", type=float, default=None, help="覆盖本次运行硬费用上限（美元，例如 1.0）")
    p_run.add_argument("--allow-paid-api", action="store_true", help="明确授权启用 Gemini / Nano Banana 付费调用")
    p_run.add_argument("--allow-live-upload", action="store_true", help="明确授权写入微信公众号真实草稿箱")
    p_run.add_argument("--send-notify", action="store_true", help="明确启用 OpenClaw 微信外发通知")
    p_run.add_argument("--skip-if-today-ready", action="store_true", help="若今日(北京时间)已有 DRAFT_READY 草稿或仍有任务运行中，则零费用直接跳过；否则触发一次自动补救")

    # 5. 零新增AI费用：直接复用已有成品目录修订标题、质检素材、写入公众号草稿箱、官方回读校验并通知个人微信
    p_pub = sub.add_parser(
        "publish-existing",
        help="零新增AI费用复用既有成品目录上传公众号草稿箱、官方回读核验并通过 OpenClaw 通知",
    )
    p_pub.add_argument("--run-id", default="", help="既有成品 run_id，如 run-2026-12-10-live-prod-v3")
    p_pub.add_argument("--run-dir", type=Path, default=None, help="既有成品目录路径，如 /var/lib/zaocha2/runs/run-2026-12-10-live-prod-v3")
    p_pub.add_argument("--title", default="", help="可选手动覆盖标题（默认自动修订免费用/白嫖等易误解付费权益表述）")
    p_pub.add_argument("--allow-live-upload", action="store_true", help="明确授权上传微信公众号素材与写入草稿箱")
    p_pub.add_argument("--update-existing", action="store_true", help="若线上草稿已存在，通过官方 draft/update 原地更新排版而不新建草稿")
    p_pub.add_argument("--send-notify", action="store_true", help="明确启用 OpenClaw 个人微信完成通知")

    # 6. 成本与资源（内存+磁盘）状态查询
    sub.add_parser("status", help="查看本月 API 累计费用、最近运行状态、内存峰值与磁盘剩余空间")

    analytics = sub.add_parser("analytics", help="使用已有阅读数据复盘，不调用付费接口")
    analytics.add_argument("--csv", type=Path, help="公众号运营指标 CSV，可省略")
    args = parser.parse_args(argv)
    config = AppConfig.load(config_dir=args.config_dir, data_dir=args.data_dir)
    attach_rotating_file_log(config.data_dir / "logs")
    db = Database(config.db_path)

    if args.command == "analytics":
        from zaocha2.analytics import AnalyticsReviewer
        reviewer = AnalyticsReviewer(db)
        if args.csv:
            reviewer.import_csv(args.csv)
        print(json.dumps(reviewer.build_weekly_report(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "cleanup":
        result = cleanup_old_run_caches(
            config.data_dir, retention_days=args.retention_days, db_path=config.db_path
        )
        print(
            json.dumps(
                {"cleanup": result, "resources": collect_resource_report(config.data_dir)},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "feedback":
        db.add_editorial_feedback(args.target, args.vote, weight_delta=args.delta, reason=args.reason)
        print(
            json.dumps(
                {"saved": True, "recent_feedback": db.get_editorial_feedback(limit=10)},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "status":
        reconciled = db.reconcile_stale_running_runs(min_age_seconds=300)
        month_cost = db.get_month_cost_usd()
        with db.transaction() as conn:
            rows = conn.execute(
                "SELECT run_id, run_date, status, current_stage, total_cost_usd, peak_rss_mb, "
                "draft_media_id, finished_at, error_summary "
                "FROM pipeline_runs ORDER BY started_at DESC LIMIT 10"
            ).fetchall()
        print(
            json.dumps(
                {
                    "month_cost_usd": round(month_cost, 6),
                    "monthly_hard_limit_usd": config.models["budget"]["monthly_hard_limit_usd"],
                    "reconciled_stale_runs": reconciled,
                    "resources": collect_resource_report(config.data_dir),
                    "human_feedback_rules": len(db.get_editorial_feedback()),
                    "recent_runs": [dict(r) for r in rows],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "collect-score":
        ensure_disk_space(config.data_dir)
        from datetime import datetime, timezone
        default_rd = f"precollect-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M')}"
        run_rec = db.get_or_create_run(args.run_date or default_rd)
        run_id = run_rec["run_id"]
        collector = HotspotCollector(config, db)
        items = collector.collect_live(run_id)
        engine = TopicEngine(config, db)
        clusters = engine.rank_and_dedup(run_id, items)
        comp = ComplianceEngine(config, db)

        ed = config.editorial_style.get("editorial", {})
        min_score = float(ed.get("min_topic_score", 72.0))
        if ed.get("default_mode") == "daily_briefing":
            min_score = max(min_score, float(ed.get("daily_briefing", {}).get("top_min_score", 80)))
        top10_zh, eliminated = _evaluate_clusters(run_id, clusters, comp, min_score)

        acad_cnt = sum(1 for it in items if it.source_tier == "academic")
        acad_ratio = round((acad_cnt / len(items) * 100.0), 2) if items else 0.0
        res_report = collect_resource_report(config.data_dir)
        db.update_run_stage(
            run_id,
            "SCORED",
            status="COLLECT_SCORED",
            peak_rss_mb=float(res_report["memory_peak_hwm_mb"]),
            finished=True,
        )

        report = {
            "collected_total": len(items),
            "academic_items": acad_cnt,
            "academic_ratio_pct": acad_ratio,
            "clusters_total": len(clusters),
            "qualified_top10_count": len(top10_zh),
            "eliminated_total": len(eliminated),
            "resources": res_report,
            "source_diagnostics": [d.__dict__ for d in collector.last_diagnostics],
            "top10_zh_candidates": top10_zh,
            "eliminated_summary": eliminated[:15],
        }
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    if args.command == "run":
        import fcntl
        from datetime import datetime, timedelta, timezone

        config.data_dir.mkdir(parents=True, exist_ok=True)
        lock_path = config.data_dir / "run.lock"
        lock_fp = open(lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_fp.close()
            cst_today = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")
            print(json.dumps({
                "status": "SKIPPED_RUN_IN_PROGRESS",
                "cst_date": cst_today,
                "lock_file": str(lock_path),
            }, ensure_ascii=False, indent=2))
            return 0 if args.skip_if_today_ready else 1

        try:
            if args.skip_if_today_ready:
                cst_today = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")
                with db.transaction() as conn:
                    ready_row = conn.execute(
                        "SELECT run_id, draft_media_id FROM pipeline_runs "
                        "WHERE run_date LIKE ? AND status = 'DRAFT_READY' LIMIT 1",
                        (f"{cst_today}%",),
                    ).fetchone()
                    no_topic_row = conn.execute(
                        "SELECT run_id FROM pipeline_runs "
                        "WHERE run_date LIKE ? AND status = 'ABORTED_NO_TOPIC' LIMIT 1",
                        (f"{cst_today}%",),
                    ).fetchone()
                    today_cost_row = conn.execute(
                        "SELECT COALESCE(SUM(total_cost_usd), 0.0) AS c FROM pipeline_runs "
                        "WHERE run_date LIKE ?",
                        (f"{cst_today}%",),
                    ).fetchone()
                if ready_row:
                    print(json.dumps({
                        "status": "SKIPPED_ALREADY_READY",
                        "cst_date": cst_today,
                        "existing_run_id": ready_row["run_id"],
                        "draft_media_id": ready_row["draft_media_id"],
                    }, ensure_ascii=False, indent=2))
                    return 0
                if no_topic_row:
                    print(json.dumps({
                        "status": "SKIPPED_NO_TOPIC_TODAY",
                        "cst_date": cst_today,
                        "existing_run_id": no_topic_row["run_id"],
                    }, ensure_ascii=False, indent=2))
                    return 0
                per_limit = float(
                    args.max_run_cost
                    if args.max_run_cost is not None
                    else config.models.get("budget", {}).get("per_article_limit_usd", 1.0)
                )
                today_cost = float(today_cost_row["c"]) if today_cost_row else 0.0
                remaining = round(per_limit - today_cost, 4)
                if remaining < 0.25:
                    print(json.dumps({
                        "status": "SKIPPED_DAILY_BUDGET_GUARD",
                        "cst_date": cst_today,
                        "today_cost_usd": round(today_cost, 4),
                        "per_article_limit_usd": per_limit,
                    }, ensure_ascii=False, indent=2))
                    return 0
                config.models.setdefault("budget", {})["per_article_limit_usd"] = remaining
                if not args.run_date:
                    args.run_date = f"{cst_today}-watchdog"

            ensure_disk_space(config.data_dir)
            cleanup_old_run_caches(config.data_dir, retention_days=14, db_path=config.db_path)
            if args.max_run_cost is not None and not args.skip_if_today_ready:
                config.models.setdefault("budget", {})["per_article_limit_usd"] = float(args.max_run_cost)
            llm = GeminiClient(config, db, allow_paid_calls=args.allow_paid_api)
            pipeline = ProductionPipeline(
                config,
                db,
                llm,
                allow_live_upload=args.allow_live_upload,
                notify_dry_run=not args.send_notify,
            )
            outcome = pipeline.run(
                run_date=args.run_date,
                topic_keyword=args.topic_keyword,
                run_env=args.env,
            )
            print(json.dumps(outcome.__dict__, ensure_ascii=False, indent=2))
            return 0 if outcome.status in ("DRAFT_READY", "DRY_RUN_PASSED", "ABORTED_NO_TOPIC") else 1
        finally:
            try:
                fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
            finally:
                lock_fp.close()

    if args.command == "publish-existing":
        from zaocha2.publish_existing import publish_existing_run

        ensure_disk_space(config.data_dir)
        report = publish_existing_run(
            config,
            db,
            run_id=args.run_id,
            run_dir=args.run_dir,
            title_override=args.title,
            allow_live_upload=args.allow_live_upload,
            send_notify=args.send_notify,
            update_existing=args.update_existing,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report.get("status") == "DRAFT_READY" else 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
