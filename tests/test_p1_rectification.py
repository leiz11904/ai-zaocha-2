"""整改专项验收测试：覆盖全部 8 项整改问题 + 磁盘保护 + 人工偏好反馈。"""

from __future__ import annotations

import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from zaocha2.collector import HotspotCollector, _strip_html
from zaocha2.compliance import ComplianceEngine
from zaocha2.config import AppConfig
from zaocha2.db import Database
from zaocha2.disk_guard import (
    DiskSpaceLowError,
    attach_rotating_file_log,
    cleanup_old_run_caches,
    ensure_disk_space,
)
from zaocha2.topic_engine import TopicEngine
from zaocha2.zh_planner import build_chinese_topic_card


def test_rectification_academic_cap_under_10_percent(tmp_path: Path) -> None:
    cfg = AppConfig.load(data_dir=tmp_path)
    db = Database(cfg.db_path)
    run_id = db.get_or_create_run("2026-12-10-cap")["run_id"]
    collector = HotspotCollector(cfg, db)
    now = datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc).isoformat()

    records = [
        {
            "source_name": "arXiv cs.AI",
            "source_tier": "academic",
            "source_url": f"https://arxiv.org/abs/2612.{i:05d}",
            "title": f"Theoretical Bound on Attention Graph {i}",
            "summary": "Pure math proof.",
            "published_at": now,
        }
        for i in range(50)
    ] + [
        {
            "source_name": "Hugging Face Trending Models",
            "source_tier": "open_source_release",
            "source_url": f"https://huggingface.co/org/model-{i}",
            "title": f"Open Model Release {i}",
            "summary": "Open weights for coding.",
            "published_at": now,
        }
        for i in range(45)
    ]

    kept = collector.ingest_offline_items(run_id, records)
    acad = [it for it in kept if it.source_tier == "academic"]
    assert len(acad) / len(kept) <= 0.10
    assert len(acad) <= 6


def test_rectification_specific_4_cases_and_zh_planner(tmp_path: Path) -> None:
    cfg = AppConfig.load(data_dir=tmp_path)
    db = Database(cfg.db_path)
    run_id = db.get_or_create_run("2026-12-10-cases")["run_id"]
    now = datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc)
    collector = HotspotCollector(cfg, db)
    engine = TopicEngine(cfg, db)
    comp = ComplianceEngine(cfg, db)

    items = collector.ingest_offline_items(
        run_id,
        [
            # 1. OpenAI 与 Moonshot 预防暴力伤害合作 -> 必须被合规/定位淘汰
            {
                "source_name": "OpenAI News",
                "source_tier": "primary_official",
                "source_url": "https://openai.com/news/moonshot-safety",
                "title": "OpenAI and Moonshot partner on safety partnership for preventing violence and online harm",
                "summary": "Joint initiative on preventing violent extremism and safety governance.",
                "published_at": (now - timedelta(hours=4)).isoformat(),
            },
            # 2. 美国 AI 监管法案 -> 必须被 CN-NEWS-001 拦截
            {
                "source_name": "Tech Policy",
                "source_tier": "primary_official",
                "source_url": "https://example.com/us-ai-bill",
                "title": "US Senate advances new AI regulation bill and federal preemption legislation",
                "summary": "美国AI监管法案在国会参议院推进，引发联邦与州级监管权限争议。",
                "published_at": (now - timedelta(hours=3)).isoformat(),
            },
            # 3. Google AI Ultra 第三方编程 Agent 权益 -> 必须高分入选 (>=80)
            {
                "source_name": "Google AI Blog",
                "source_tier": "primary_official",
                "category": "product_release",
                "source_url": "https://blog.google/technology/ai/google-ai-ultra-coding-agent",
                "title": "Google AI Ultra adds third-party coding agent credits and expanded developer quota",
                "summary": "Google AI Ultra membership now includes third-party coding agent integration and monthly API credits, saving developers $100/month.",
                "published_at": (now - timedelta(hours=5)).isoformat(),
                "engagement": {"hn_points": 240, "hn_comments": 135},
            },
            # 4. NVIDIA GB10 实际应用与本地实测 -> 必须高分入选 (>=78)
            {
                "source_name": "NVIDIA Blog",
                "source_tier": "primary_official",
                "category": "ai_hardware",
                "source_url": "https://blogs.nvidia.com/blog/dgx-spark-gb10-local-llm",
                "title": "Hands-on NVIDIA DGX Spark GB10 local LLM benchmark: 85.8 tok/s on 35B FP8 open weights",
                "summary": "Real-world developer benchmark on single GB10 desktop hardware running local coding models at 85.8 tok/s with 128GB unified memory.",
                "published_at": (now - timedelta(hours=6)).isoformat(),
                "engagement": {"hn_points": 190, "hn_comments": 95},
            },
        ],
    )

    clusters = engine.rank_and_dedup(run_id, items, now_utc=now)
    by_title = {c.cluster_title: c for c in clusters}

    # 校验 1 & 2 被拦截
    c_violence = next(c for t, c in by_title.items() if "preventing violence" in t.lower())
    assert not comp.check_text(run_id, "topic", c_violence.cluster_title + " " + c_violence.items[0].summary).passed
    assert not comp.check_positioning(run_id, c_violence.cluster_title + " " + c_violence.items[0].summary).passed

    c_bill = next(c for t, c in by_title.items() if "regulation bill" in t.lower())
    r_bill = comp.check_text(run_id, "topic", c_bill.cluster_title + " " + c_bill.items[0].summary)
    assert not r_bill.passed and any(h.rule_id == "CN-NEWS-001" for h in r_bill.hits)

    # 校验 3 & 4 合规通过且获得高分 + 中文策划卡
    c_ultra = next(c for t, c in by_title.items() if "Google AI Ultra" in t)
    assert comp.check_text(run_id, "topic", c_ultra.cluster_title).passed
    assert c_ultra.score_total >= 80.0
    card_ultra = build_chinese_topic_card(c_ultra, decision="SELECTED_CANDIDATE", decision_reason="ok")
    assert card_ultra["topic_category_zh"] == "会员权益与成本红利"
    assert len(card_ultra["zh_editorial_plan"]["中文候选标题"]) >= 2

    c_gb10 = next(c for t, c in by_title.items() if "GB10" in t)
    assert comp.check_text(run_id, "topic", c_gb10.cluster_title).passed
    assert c_gb10.score_total >= 78.0
    card_gb10 = build_chinese_topic_card(c_gb10, decision="SELECTED_CANDIDATE", decision_reason="ok")
    assert card_gb10["topic_category_zh"] == "AI 硬件与本地部署实测"


def test_rectification_no_bs4_locator_warning_and_human_feedback_and_disk_guard(tmp_path: Path) -> None:
    # 1. 绝不触发 MarkupResemblesLocatorWarning
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert _strip_html("https://news.ycombinator.com/item?id=12345") == "https://news.ycombinator.com/item?id=12345"
        assert _strip_html("/path/to/file.txt") == "/path/to/file.txt"
        assert _strip_html("<p>Hello <b>AI</b></p>") == "Hello AI"
    assert not any("MarkupResemblesLocatorWarning" in str(w.category) for w in caught)

    # 2. 人工偏好反馈影响评分明细
    cfg = AppConfig.load(data_dir=tmp_path)
    db = Database(cfg.db_path)
    db.add_editorial_feedback("gb10", "like", weight_delta=8.0, reason="读者喜欢本地硬件实测")
    db.add_editorial_feedback("crypto", "reject", weight_delta=-12.0, reason="不关注币圈")
    engine = TopicEngine(cfg, db)
    fbs = db.get_editorial_feedback()
    assert engine._compute_feedback_adjustment("nvidia gb10 local test", fbs) == 8.0
    assert engine._compute_feedback_adjustment("new crypto token", fbs) == -12.0

    # 3. 磁盘保护、日志轮转与缓存清理
    snap = ensure_disk_space(tmp_path, hard_min_free_mb=1.0)
    assert snap.free_mb > 1.0
    with pytest.raises(DiskSpaceLowError):
        ensure_disk_space(tmp_path, hard_min_free_mb=999_999_999.0)
    log_path = attach_rotating_file_log(tmp_path / "logs")
    assert log_path.name == "zaocha2.log"
    clean_res = cleanup_old_run_caches(tmp_path, retention_days=14, db_path=cfg.db_path)
    assert clean_res["removed_files"] == 0
