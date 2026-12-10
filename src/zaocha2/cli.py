"""命令行入口：支持离线巡检、状态查询、免费采集演练及需显式解锁的生产运行。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from zaocha2.collector import HotspotCollector
from zaocha2.compliance import ComplianceEngine
from zaocha2.config import AppConfig
from zaocha2.db import Database
from zaocha2.llm_client import GeminiClient
from zaocha2.pipeline import ProductionPipeline
from zaocha2.telemetry import get_memory_snapshot
from zaocha2.topic_engine import TopicEngine


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="zaocha2", description="热乎的AI早茶 2.0 生产系统 CLI")
    parser.add_argument("--config-dir", type=Path, default=None)
    parser.add_argument("--data-dir", type=Path, default=None)

    sub = parser.add_subparsers(dest="command", required=True)

    # 1. 仅零费用采集 + 聚类评分 + 合规前置演练
    p_collect = sub.add_parser("collect-score", help="执行零费用在线/离线热点采集、聚类评分、去重与合规筛选")
    p_collect.add_argument("--run-date", default=None)

    # 2. 完整生产流水线（默认严格关闭付费调用与微信上传，需显式开启）
    p_run = sub.add_parser("run", help="执行每日精品生产流水线")
    p_run.add_argument("--run-date", default=None)
    p_run.add_argument("--allow-paid-api", action="store_true", help="明确授权启用 Gemini / Nano Banana 付费调用")
    p_run.add_argument("--allow-live-upload", action="store_true", help="明确授权写入微信公众号真实草稿箱")
    p_run.add_argument("--send-notify", action="store_true", help="明确启用 OpenClaw 微信外发通知")

    # 3. 成本与资源状态查询
    sub.add_parser("status", help="查看本月 API 累计费用、最近运行状态与当前内存")

    args = parser.parse_args(argv)
    config = AppConfig.load(config_dir=args.config_dir, data_dir=args.data_dir)
    db = Database(config.db_path)

    if args.command == "status":
        mem = get_memory_snapshot()
        month_cost = db.get_month_cost_usd()
        with db.transaction() as conn:
            rows = conn.execute(
                "SELECT run_date, status, current_stage, total_cost_usd, peak_rss_mb, draft_media_id "
                "FROM pipeline_runs ORDER BY started_at DESC LIMIT 5"
            ).fetchall()
        print(
            json.dumps(
                {
                    "month_cost_usd": round(month_cost, 6),
                    "monthly_hard_limit_usd": config.models["budget"]["monthly_hard_limit_usd"],
                    "current_memory_mb": {"rss": mem.rss_mb, "hwm": mem.hwm_mb},
                    "recent_runs": [dict(r) for r in rows],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "collect-score":
        run_rec = db.get_or_create_run(args.run_date or "dry-collect")
        run_id = run_rec["run_id"]
        collector = HotspotCollector(config, db)
        items = collector.collect_live(run_id)
        engine = TopicEngine(config, db)
        clusters = engine.rank_and_dedup(run_id, items)
        comp = ComplianceEngine(config, db)
        summary = []
        for c in clusters[:10]:
            text = " ".join(f"{it.title} {it.summary}" for it in c.items)
            cres = comp.check_text(run_id, "topic", text)
            summary.append(
                {
                    "title": c.cluster_title,
                    "score": c.score_total,
                    "sources": len({it.source_name for it in c.items}),
                    "dedup": c.dedup_status,
                    "compliance": cres.action,
                }
            )
        print(json.dumps({"collected": len(items), "top_clusters": summary}, ensure_ascii=False, indent=2))
        return 0

    if args.command == "run":
        llm = GeminiClient(config, db, allow_paid_calls=args.allow_paid_api)
        pipeline = ProductionPipeline(
            config,
            db,
            llm,
            allow_live_upload=args.allow_live_upload,
            notify_dry_run=not args.send_notify,
        )
        outcome = pipeline.run(run_date=args.run_date)
        print(json.dumps(outcome.__dict__, ensure_ascii=False, indent=2))
        return 0 if outcome.status in ("DRAFT_READY", "DRY_RUN_PASSED", "ABORTED_NO_TOPIC") else 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
