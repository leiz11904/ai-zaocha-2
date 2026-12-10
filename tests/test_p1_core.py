"""P1 核心单元测试：采集、聚类评分、30天去重、国内合规门禁、事实核查。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from zaocha2.collector import HotspotCollector
from zaocha2.compliance import ComplianceEngine
from zaocha2.config import AppConfig
from zaocha2.db import Database
from zaocha2.fact_checker import FactChecker
from zaocha2.topic_engine import TopicEngine


def _make_env(tmp_path: Path):
    cfg = AppConfig.load(data_dir=tmp_path)
    db = Database(cfg.db_path)
    run = db.get_or_create_run("2026-12-10")
    return cfg, db, run["run_id"]


def test_p1_cluster_score_and_fact_check(tmp_path: Path) -> None:
    cfg, db, run_id = _make_env(tmp_path)
    now = datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc)
    collector = HotspotCollector(cfg, db)
    items = collector.ingest_offline_items(
        run_id,
        [
            {
                "source_name": "DeepSeek Official",
                "source_tier": "primary_official",
                "source_url": "https://deepseek.com/news/v4-open-source",
                "title": "DeepSeek V4 Open-Source Release Cuts API Price by 65% to $0.14 per 1M Tokens",
                "summary": "DeepSeek releases V4 open weights with 1M context, 82.4% SWE-bench score, and 3.2x faster inference for developers.",
                "published_at": (now - timedelta(hours=4)).isoformat(),
            },
            {
                "source_name": "Hacker News AI",
                "source_tier": "community",
                "source_url": "https://news.ycombinator.com/item?id=99001",
                "title": "Developers test DeepSeek V4 open weights locally: 65% lower cost and 82.4% SWE-bench",
                "summary": "Community coding workflow benchmarks confirm $0.14/1M token API pricing and 3.2x speed gain.",
                "published_at": (now - timedelta(hours=2)).isoformat(),
            },
            {
                "source_name": "Random Blog",
                "source_tier": "community",
                "source_url": "https://example.com/minor-update",
                "title": "Minor UI tweak in small note app",
                "summary": "Adjusted button color.",
                "published_at": (now - timedelta(hours=30)).isoformat(),
            },
        ],
    )
    assert len(items) == 3

    engine = TopicEngine(cfg, db)
    clusters = engine.rank_and_dedup(run_id, items, now_utc=now)
    assert len(clusters) == 2
    top = clusters[0]
    assert "DeepSeek V4" in top.cluster_title
    assert len(top.items) == 2
    assert top.score_total >= 80.0
    assert top.dedup_status == "PASS"

    fc = FactChecker(db, min_distinct_sources=2)
    pack = fc.build_evidence_pack(run_id, top)
    assert pack.is_sufficient is True
    assert len(pack.sources) == 2
    assert len(pack.verified_metrics) >= 3

    # 校验事实防幻觉：出现证据包里的数字 65%、82.4% 通过；编造 99.8% 被拦截
    assert FactChecker.verify_article_numbers("API 降价 65%，SWE-bench 达 82.4%，推理提速 3.2x。", pack) == []
    hallucinated = FactChecker.verify_article_numbers("实测跑分高达 99.8%，比竞品快 18x。", pack)
    assert len(hallucinated) >= 2


def test_p1_30day_dedup_blocks_repeat_and_allows_substantive_progress(tmp_path: Path) -> None:
    cfg, db, run_id = _make_env(tmp_path)
    now = datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc)
    # 写入 5 天前的已报道选题
    db.record_published_topic(
        topic_hash="old-hash-001",
        entity_fingerprint="deepseek,deepseek v4",
        title="DeepSeek V4 技术预览发布，展示长上下文能力",
        key_facts=["DeepSeek V4 preview announced with 1M context"],
        draft_media_id="media_old_001",
        created_at=(now - timedelta(days=5)).isoformat(),
    )

    collector = HotspotCollector(cfg, db)
    engine = TopicEngine(cfg, db)

    # 场景 A：无实质性进展的重复报道 -> 必须拦截
    repeat_items = collector.ingest_offline_items(
        run_id,
        [
            {
                "source_name": "OpenAI News",
                "source_tier": "primary_official",
                "source_url": "https://example.com/repeat-1",
                "title": "DeepSeek V4 技术预览回顾与讨论",
                "summary": "社区继续讨论 DeepSeek V4 preview 长上下文能力。",
                "published_at": now.isoformat(),
            }
        ],
    )
    c_repeat = engine.rank_and_dedup(run_id, repeat_items, now_utc=now)[0]
    assert c_repeat.dedup_status == "DUPLICATE_BLOCKED"

    # 场景 B：出现实质性进展（正式开源 + 开放API + 降价）-> 允许二次报道
    run2 = db.get_or_create_run("2026-12-11")["run_id"]
    update_items = collector.ingest_offline_items(
        run2,
        [
            {
                "source_name": "DeepSeek Official",
                "source_tier": "primary_official",
                "source_url": "https://deepseek.com/v4-ga",
                "title": "DeepSeek V4 正式开源并全量开放API，同步降价 65%",
                "summary": "DeepSeek V4 open weights GA release and API available with benchmark report.",
                "published_at": now.isoformat(),
            }
        ],
    )
    c_update = engine.rank_and_dedup(run2, update_items, now_utc=now)[0]
    assert c_update.dedup_status == "PASS_SUBSTANTIVE_UPDATE"


def test_p1_compliance_engine_blocks_redlines_and_logs_audit(tmp_path: Path) -> None:
    cfg, db, run_id = _make_env(tmp_path)
    comp = ComplianceEngine(cfg, db)

    # 公共事务/地缘制裁 -> 硬拦截
    r_news = comp.check_text(run_id, "topic", "某国扩大AI芯片出口管制并将多家企业列入实体清单")
    assert not r_news.passed and r_news.action == "BLOCK"
    assert any(h.rule_id == "CN-NEWS-001" for h in r_news.hits)

    # 越狱/灰产 -> 硬拦截
    r_law = comp.check_text(run_id, "draft", "手把手教你大模型越狱教程与绕过安全限制")
    assert not r_law.passed and r_law.action == "BLOCK"

    # 荐股/暴富 -> 硬拦截
    r_fin = comp.check_text(run_id, "draft", "AI龙头股名单曝光，明天涨停，普通人躺赚月入十万")
    assert not r_fin.passed and r_fin.action == "BLOCK"

    # 标题党 -> REWRITE
    r_title = comp.check_text(run_id, "title", "震惊！这款全球第一的AI彻底终结程序员")
    assert not r_title.passed and r_title.action == "REWRITE"

    # 合规纯技术热点 -> PASS
    r_ok = comp.check_text(run_id, "topic", "开源推理引擎 vLLM 发布 0.9 版本，显存占用降低 32%，吞吐提升 1.8 倍")
    assert r_ok.passed and r_ok.action == "PASS"

    # 审计表必须留痕
    with db.transaction() as conn:
        cnt = conn.execute("SELECT COUNT(*) AS c FROM compliance_audit_log WHERE run_id = ?", (run_id,)).fetchone()["c"]
    assert cnt >= 4
