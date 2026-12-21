"""Offline editorial regression including the production review path with mocked I/O."""
from __future__ import annotations

import json

import pytest

from test_p2_p3_p4_p5_pipeline import _make_mock_image_bytes, _mock_text_handler
from zaocha2.analytics import AnalyticsReviewer
from zaocha2.collector import RawItem
from zaocha2.config import AppConfig
from zaocha2.db import Database
from zaocha2.fact_checker import EvidencePack, FactChecker
from zaocha2.llm_client import GeminiClient
from zaocha2.pipeline import ProductionPipeline
from zaocha2.topic_engine import TopicCluster


@pytest.fixture
def pipe(tmp_path):
    cfg = AppConfig.load(data_dir=tmp_path)
    db = Database(cfg.db_path)
    return ProductionPipeline(cfg, db, GeminiClient(cfg, db, allow_paid_calls=False))


def story(name, score, tier="primary_official"):
    item = RawItem(name, tier, "https://example.org/" + name, name + " AI product release",
                   "AI 办公文档问答工具开放文件核对功能，可在原文中定位条款，首批仅限企业用户，价格77元。",
                   "2026-12-17", "2026-12-18", name, category="product_release")
    return TopicCluster(None, item.title, name, [item], score, {})


def evidence():
    return EvidencePack(1, "DeepSeek V4", [{"source_url": "https://example.org/DeepSeek",
                         "source_name": "DeepSeek", "source_tier": "primary_official",
                         "published_at": "2026-12-17"}],
                        [{"claim": "DeepSeek V4 65% lower price $0.14, 82.4% SWE-bench, 3.2x faster",
                          "source_url": "https://example.org/DeepSeek", "source_name": "DeepSeek"}], [], True)


def test_no_fallback_below_floor(pipe, monkeypatch):
    monkeypatch.setattr(pipe.collector, "collect_live", lambda *a, **k: [])
    monkeypatch.setattr(pipe.topic_engine, "rank_and_dedup", lambda *a, **k: [story("Gemini", 79)])
    result = pipe.run(run_date="floor", run_env="test")
    assert result.status == "ABORTED_NO_TOPIC" and result.total_cost_usd == 0


@pytest.mark.parametrize("score,n,expected", [(85, 0, 0), (80, 1, 1), (89, 5, 3), (90, 4, 0)])
def test_variable_quota_and_source_isolation(pipe, monkeypatch, score, n, expected):
    lead = story("DeepSeek", score)
    duplicate = story("duplicate", 76)
    duplicate.items[0].source_url = lead.items[0].source_url + "?tracking=x"
    skipped = story("skipped", 91)
    skipped.dedup_status = "DUPLICATE_BLOCKED"
    pool = [lead, duplicate, skipped, story("weak", 69), story("news", 75, "cn_signal")]
    pool.extend(story(f"Qwen{i}", 71) for i in range(n))
    monkeypatch.setattr(pipe.fact_checker, "build_evidence_pack", lambda *a, **k: evidence())
    picked, pack, chosen, meta = pipe._select_briefing_bundle("selection", pool)
    assert picked is lead and len(chosen) == expected + 1
    assert meta["secondary_count"] == expected
    assert FactChecker.verify_article_numbers("77元", pack.for_story())
    if expected:
        assert not FactChecker.verify_article_numbers("77元", pack.for_story("brief_1"))
        assert not pack.for_story("brief_1").source_images


def test_no_combined_evidence_backdoor(pipe, monkeypatch):
    insufficient = evidence()
    insufficient.is_sufficient = False
    monkeypatch.setattr(pipe.fact_checker, "build_evidence_pack", lambda *a, **k: insufficient)
    lead, pack, _, _ = pipe._select_briefing_bundle("weak", [story(f"AI{i}", 86) for i in range(8)])
    assert lead is None and pack is None


def test_no_question_mark_or_self_nomination_bonus(pipe):
    a = "千问能从两版合同里找出改动"
    b = a + "？"
    _, _, candidates = pipe.editor.score_and_select_titles(
        "titles", [a, {"title": b, "style": "反差型"}], editor_pick=b)
    assert candidates[0].score == candidates[1].score > 0


@pytest.mark.parametrize("fault", ["none", "bad_quote", "low", "wrong_picture", "wrong_number", "missing_slot"])
def test_review_stages_with_mocked_live_inputs(pipe, monkeypatch, tmp_path, fault):
    stages = []
    lead, second = story("DeepSeek", 85), story("Qwen", 76)
    monkeypatch.setattr(pipe.collector, "collect_live", lambda *a, **k: [])
    monkeypatch.setattr(pipe.topic_engine, "rank_and_dedup", lambda *a, **k: [lead, second])
    monkeypatch.setattr(pipe.fact_checker, "build_evidence_pack", lambda *a, **k: evidence())

    def reply(stage, prompt, tier):
        stages.append(stage)
        if stage == "title_review":
            assert "77元" not in prompt and tier == "verification"
            return '{"ranked":[0]}'
        if stage == "proofread_verify":
            return "{}"
        if stage == "reader_review":
            return json.dumps({"scores": [12 if fault == "low" else 18] * 5,
                               "accurate": True, "images_match": True,
                               "useful_quote": "无中生有的句子" if fault == "bad_quote" else "日志摘要、文档问答",
                               "limit_quote": "私有化部署依然要面对显存采购"})
        if stage == "visual_review":
            return json.dumps({"images": [{"slot": slot, "ok": fault != "wrong_picture"}
                                           for slot in ["cover", "ai_1", "ai_2", "ai_3"]]})
        obj = json.loads(_mock_text_handler(stage, prompt, tier))
        if stage == "editor_plan":
            obj["candidate_titles"] = ["DeepSeek降价65%后怎么选"]
            obj["chart_specs"] = []
            obj["visual_prompts"] = obj["visual_prompts"][:4]
        else:
            assert stage == "writer_draft" and "brief_1" in prompt
            for i, sec in enumerate(obj["sections"], 1):
                sec["image_slot_ids"] = [f"ai_{i}"]
            obj["sections"][2]["paragraphs"].append(
                "测试时可以选取同一批去标识的历史工单，分别记录两种方案的输出、复核时长和失败原因。"
                "把人工返工的时间也折算到单次成本里，才能看出更换工具是否值得。")
            if fault == "missing_slot":
                obj["sections"][1]["image_slot_ids"] = []
            price = "83元" if fault == "wrong_number" else "77元"
            obj["sections"].append({"heading": "另外值得看", "image_slot_ids": [],
                                    "paragraphs": [f"千问文档问答增加原文条款定位，首批向企业用户开放，价格为{price}。"]})
            obj["conclusion"] = ""
        return json.dumps(obj, ensure_ascii=False)

    pipe.llm.mock_text_handler = reply
    pipe.llm.mock_image_handler = lambda stage, prompt: _make_mock_image_bytes(stage)
    result = pipe.run(run_date="review", run_env="test")
    assert result.draft_media_id in ("", "DRY_RUN_NO_UPLOAD") and result.total_cost_usd == 0
    if fault == "none":
        assert result.status == "DRY_RUN_PASSED", result.reason
        report = json.loads((tmp_path / "runs" / result.run_id / "delivery_report.json").read_text())
        assert report["reader_review"]["score"] == 90 and len(report["paragraph_images"]) == 3
        assert report["editorial_quality_review"]["visual"]["passed"]
        assert report["selection"]["secondary_count"] == 1
        assert len(pipe.db.get_recent_published_topics(days=30, run_env="test")) == 2
    else:
        assert result.status == "REJECTED_QUALITY", result.reason
        assert not pipe.db.get_recent_published_topics(days=30, run_env="test")
        if fault == "wrong_picture":
            assert "visual_review" in stages
        else:
            assert stages.count("writer_draft") == 3
            with pipe.db.transaction() as conn:
                assert not conn.execute("SELECT 1 FROM api_usage_log WHERE image_count>0").fetchone()
            assert stages.count("reader_review") == (0 if fault in ("missing_slot", "wrong_number") else 3)


def test_latest_snapshot_per_article(pipe, tmp_path):
    csv = tmp_path / "stats.csv"
    csv.write_text("draft_media_id,stat_date,read_count,share_count,topic_category\n"
                   "a,2026-12-14,100,2,办公\na,2026-12-15,150,3,办公\n")
    reviewer = AnalyticsReviewer(pipe.db)
    reviewer.import_csv(csv)
    out = reviewer.build_weekly_report()
    assert out["count"] == 1 and out["by_topic"]["办公"]["share_pct"] == 2.0
    assert out["avg_read"] == 150


def test_dedup_does_not_block_unrelated_hf_models_or_broad_vendor(pipe):
    recent = [
        {
            "entity_fingerprint": "hugging face",
            "title": "Hugging Face Trending Open Model: meta-models/Muse-Glimmer-1.5-30B",
            "key_facts_json": json.dumps(["URL:https://huggingface.co/meta-models/Muse-Glimmer-1.5-30B"]),
        },
        {
            "entity_fingerprint": "google",
            "title": "3 things we learned from Google AI summit",
            "key_facts_json": json.dumps(["URL:https://blog.google/ai/3-things-we-learned"]),
        },
    ]
    st_hf, _ = pipe.topic_engine._check_30d_dedup(
        "Hugging Face Trending Open Model: deepseek-ai/DeepSeek-V4.1-Flash-1214 (image-text-to-text)",
        "deepseek-ai,deepseek-v4.1,hugging face",
        "DeepSeek-V4.1-Flash-1214 open weights multimodal model",
        recent,
        source_urls=["https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1214"],
    )
    assert st_hf == "PASS"

    st_same_hf, _ = pipe.topic_engine._check_30d_dedup(
        "Hugging Face Trending Open Model: meta-models/Muse-Glimmer-1.5-30B",
        "hugging face",
        "Muse-Glimmer-1.5-30B trending",
        recent,
        source_urls=["https://huggingface.co/meta-models/Muse-Glimmer-1.5-30B"],
    )
    assert st_same_hf == "DUPLICATE_BLOCKED"

    st_google, _ = pipe.topic_engine._check_30d_dedup(
        "EFF calls on Google to let everyone turn off AI in Search",
        "google",
        "EFF launches an AI-removing browser extension for Google Search",
        recent,
        source_urls=["https://techcrunch.com/2026/12/18/eff-google-search-ai"],
    )
    assert st_google == "PASS"


def test_flagship_consumer_launch_scores_above_lead_threshold(pipe):
    from datetime import datetime, timezone
    from zaocha2.collector import RawItem

    now = datetime(2026, 12, 21, 0, 0, tzinfo=timezone.utc)
    item = RawItem(
        source_name="OpenAI Blog",
        source_url="https://openai.com/index/introducing-gpt-live-1-2",
        source_tier="primary_official",
        category="product_release",
        title="Introducing GPT-Live-1.2 with full-duplex video",
        summary="OpenAI is rolling out GPT-Live-1.2 with real-time full-duplex video and voice interaction.",
        published_at="2026-12-19T16:00:00Z",
        fetched_at="2026-12-21T00:00:00Z",
        content_hash="gpt-live-1-2-hash",
        timestamp_kind="published",
        weight=1.0,
        engagement={},
    )
    score, breakdown = pipe.topic_engine._score_cluster([item], now, [])
    assert score >= 80.0, (score, breakdown)
    assert breakdown["heat_basis"] == "PROXY_SIGNAL(official_flagship_release)"

