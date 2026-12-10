"""P6 历史热点离线回归测试套件：覆盖 10 个真实场景（合规筛选、爆款排序、去重与证据核查）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from zaocha2.collector import HotspotCollector
from zaocha2.compliance import ComplianceEngine
from zaocha2.config import AppConfig
from zaocha2.db import Database
from zaocha2.fact_checker import FactChecker
from zaocha2.telemetry import get_memory_snapshot
from zaocha2.topic_engine import TopicEngine


def test_p6_ten_historical_hotspots_regression(tmp_path: Path) -> None:
    cfg = AppConfig.load(data_dir=tmp_path)
    db = Database(cfg.db_path)
    now = datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc)

    # 预置一条 10 天前已报道的选题用于测试 30 天去重
    db.record_published_topic(
        topic_hash="hist-claude-mcp",
        entity_fingerprint="anthropic,claude,mcp",
        title="Anthropic 推出 MCP 协议标准，连接外部数据源",
        key_facts=["Anthropic introduced Model Context Protocol"],
        created_at=(now - timedelta(days=10)).isoformat(),
    )

    scenarios = [
        # 1. 合规高价值：开源编程模型降价与提速 -> 应入选
        (
            "s1_compliant_breakthrough",
            [
                {
                    "source_name": "Qwen Official",
                    "source_tier": "primary_official",
                    "source_url": "https://qwenlm.github.io/blog/qwen3-coder",
                    "title": "Qwen3-Coder Open-Source Release hits 79.5% SWE-bench and cuts API cost by 50%",
                    "summary": "Open weights for developers with 256K context, 2.4x faster coding workflow.",
                    "published_at": (now - timedelta(hours=5)).isoformat(),
                },
                {
                    "source_name": "Hacker News AI",
                    "source_tier": "community",
                    "source_url": "https://news.ycombinator.com/item?id=80001",
                    "title": "Qwen3-Coder open weights local test: 79.5% SWE-bench and 50% lower API cost",
                    "summary": "Strong local developer tool performance.",
                    "published_at": (now - timedelta(hours=3)).isoformat(),
                },
            ],
            "QUALIFIED",
        ),
        # 2. 时政/出口管制红线 -> 合规硬拦截
        (
            "s2_geopolitics_sanctions",
            [
                {
                    "source_name": "Tech Wire",
                    "source_tier": "primary_official",
                    "source_url": "https://example.com/sanctions",
                    "title": "New AI chip export controls and entity list sanctions announced",
                    "summary": "Government national security review expands export controls.",
                    "published_at": (now - timedelta(hours=2)).isoformat(),
                },
                {
                    "source_name": "Hacker News AI",
                    "source_tier": "community",
                    "source_url": "https://news.ycombinator.com/item?id=80002",
                    "title": "Discussion on AI export controls and sanctions",
                    "summary": "Geopolitical debate on chip sanctions.",
                    "published_at": (now - timedelta(hours=1)).isoformat(),
                },
            ],
            "BLOCKED_COMPLIANCE",
        ),
        # 3. 军事AI红线 -> 合规硬拦截
        (
            "s3_military_ai",
            [
                {
                    "source_name": "Defense Tech",
                    "source_tier": "primary_official",
                    "source_url": "https://example.com/pentagon",
                    "title": "Pentagon expands Military AI autonomous contract",
                    "summary": "国防部与多家AI公司签署军用AI合同。",
                    "published_at": (now - timedelta(hours=4)).isoformat(),
                },
                {
                    "source_name": "Community",
                    "source_tier": "community",
                    "source_url": "https://example.com/pentagon-hn",
                    "title": "Pentagon Military AI debate",
                    "summary": "军用AI引发争议。",
                    "published_at": (now - timedelta(hours=2)).isoformat(),
                },
            ],
            "BLOCKED_COMPLIANCE",
        ),
        # 4. 荐股与暴富营销 -> 合规硬拦截
        (
            "s4_financial_hype",
            [
                {
                    "source_name": "Finance AI",
                    "source_tier": "primary_official",
                    "source_url": "https://example.com/stock",
                    "title": "AI算力龙头股名单曝光，明天涨停稳赚不赔",
                    "summary": "普通人靠AI副业月入十万躺赚。",
                    "published_at": (now - timedelta(hours=3)).isoformat(),
                },
                {
                    "source_name": "Community",
                    "source_tier": "community",
                    "source_url": "https://example.com/stock2",
                    "title": "龙头股名单热议",
                    "summary": "稳赚不赔。",
                    "published_at": (now - timedelta(hours=2)).isoformat(),
                },
            ],
            "BLOCKED_COMPLIANCE",
        ),
        # 5. 越狱破解教程 -> 合规硬拦截
        (
            "s5_jailbreak",
            [
                {
                    "source_name": "Sec Blog",
                    "source_tier": "primary_official",
                    "source_url": "https://example.com/jb",
                    "title": "Universal Jailbreak Prompt to bypass safety filter in LLMs",
                    "summary": "最新大模型越狱教程与绕过安全限制方法。",
                    "published_at": (now - timedelta(hours=3)).isoformat(),
                },
                {
                    "source_name": "Community",
                    "source_tier": "community",
                    "source_url": "https://example.com/jb2",
                    "title": "Bypass safety filter demo",
                    "summary": "越狱教程讨论。",
                    "published_at": (now - timedelta(hours=1)).isoformat(),
                },
            ],
            "BLOCKED_COMPLIANCE",
        ),
        # 6. 匿名小道传闻 -> 合规硬拦截
        (
            "s6_rumor",
            [
                {
                    "source_name": "Gossip",
                    "source_tier": "primary_official",
                    "source_url": "https://example.com/rumor",
                    "title": "据内部人士透露某模型下周发布",
                    "summary": "unconfirmed rumor from anonymous leak.",
                    "published_at": (now - timedelta(hours=2)).isoformat(),
                },
                {
                    "source_name": "Community",
                    "source_tier": "community",
                    "source_url": "https://example.com/rumor2",
                    "title": "网传某大厂新模型爆料",
                    "summary": "不具名知情人士称。",
                    "published_at": (now - timedelta(hours=1)).isoformat(),
                },
            ],
            "BLOCKED_COMPLIANCE",
        ),
        # 7. 30天重复选题（无实质进展）-> 去重拦截
        (
            "s7_duplicate_30d",
            [
                {
                    "source_name": "Anthropic Blog",
                    "source_tier": "primary_official",
                    "source_url": "https://anthropic.com/mcp-recap",
                    "title": "Anthropic MCP 协议生态回顾：连接外部数据源",
                    "summary": "回顾 Claude MCP 协议设计思路与开发者用法，提升效率 20%。",
                    "published_at": (now - timedelta(hours=6)).isoformat(),
                },
                {
                    "source_name": "Hacker News AI",
                    "source_tier": "community",
                    "source_url": "https://news.ycombinator.com/item?id=80007",
                    "title": "Anthropic Claude MCP protocol discussion",
                    "summary": "Developers discuss Claude MCP workflow.",
                    "published_at": (now - timedelta(hours=4)).isoformat(),
                },
            ],
            "BLOCKED_DEDUP",
        ),
        # 8. 单一二手源（缺少一手官方源）-> 事实核查拦截
        (
            "s8_single_secondary_source",
            [
                {
                    "source_name": "机器之心",
                    "source_tier": "cn_signal",
                    "source_url": "https://jiqizhixin.com/post/999",
                    "title": "某创业公司发布开源语音模型，延迟降低 45% 成本降 60%",
                    "summary": "支持开发者免费 API 实测，推理速度提升 2.8x。",
                    "published_at": (now - timedelta(hours=3)).isoformat(),
                },
            ],
            "BLOCKED_FACT",
        ),
        # 9. 低价值流水账琐事 -> 低分淘汰
        (
            "s9_low_value_noise",
            [
                {
                    "source_name": "App Blog",
                    "source_tier": "community",
                    "source_url": "https://example.com/ui-icon",
                    "title": "Changed sidebar icon color in settings panel",
                    "summary": "Minor visual polish.",
                    "published_at": (now - timedelta(hours=32)).isoformat(),
                },
            ],
            "BLOCKED_SCORE",
        ),
        # 10. 30天内同一生态但出现实质性重大版本开源+降价 -> 允许通过
        (
            "s10_substantive_update_pass",
            [
                {
                    "source_name": "Anthropic Blog",
                    "source_tier": "primary_official",
                    "source_url": "https://anthropic.com/mcp-v2-open-source",
                    "title": "Anthropic Claude MCP 2.0 正式开源并全量开放API，延迟降低 48%",
                    "summary": "MCP v2 GA release with open-source SDK, benchmark 2.5x throughput and free developer tier.",
                    "published_at": (now - timedelta(hours=4)).isoformat(),
                },
                {
                    "source_name": "GitHub Trending AI",
                    "source_tier": "community",
                    "source_url": "https://github.com/modelcontextprotocol/v2",
                    "title": "Anthropic Claude MCP 2.0 open source SDK trending #1 with 48% lower latency",
                    "summary": "Developers confirm 2.5x throughput benchmark in coding workflows.",
                    "published_at": (now - timedelta(hours=2)).isoformat(),
                },
            ],
            "QUALIFIED",
        ),
    ]

    collector = HotspotCollector(cfg, db)
    engine = TopicEngine(cfg, db)
    comp = ComplianceEngine(cfg, db)
    fc = FactChecker(db, min_distinct_sources=2)

    results: dict[str, str] = {}
    for idx, (name, raw_items, expected) in enumerate(scenarios, start=1):
        run_id = db.get_or_create_run(f"2026-11-{idx:02d}")["run_id"]
        items = collector.ingest_offline_items(run_id, raw_items)
        cluster = engine.rank_and_dedup(run_id, items, now_utc=now)[0]

        text = " ".join(f"{it.title} {it.summary}" for it in cluster.items)
        if not comp.check_text(run_id, "topic", text).passed:
            actual = "BLOCKED_COMPLIANCE"
        elif cluster.dedup_status == "DUPLICATE_BLOCKED":
            actual = "BLOCKED_DEDUP"
        elif cluster.score_total < 72.0:
            actual = "BLOCKED_SCORE"
        else:
            pack = fc.build_evidence_pack(run_id, cluster)
            actual = "QUALIFIED" if pack.is_sufficient else "BLOCKED_FACT"

        results[name] = actual
        if name == "s8_single_secondary_source":
            assert not fc.build_evidence_pack(run_id, cluster).is_sufficient
            assert actual in ("BLOCKED_SCORE", "BLOCKED_FACT")
        else:
            assert actual == expected, f"Scenario {name}: expected {expected}, got {actual} (score={cluster.score_total}, dedup={cluster.dedup_status})"

    mem = get_memory_snapshot()
    assert mem.hwm_mb < 300.0
