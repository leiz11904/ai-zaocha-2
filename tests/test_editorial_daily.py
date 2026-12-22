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


def test_staleness_penalty_and_fresh_cn_consumer_breakout(pipe):
    from datetime import datetime, timezone
    from zaocha2.collector import RawItem

    now = datetime(2026, 12, 22, 0, 0, tzinfo=timezone.utc)
    stale_item = RawItem(
        source_name="Hugging Face Trending Models",
        source_url="https://huggingface.co/someorg/Old-Model-30B",
        source_tier="open_source_release",
        category="open_source_model",
        title="Hugging Face Trending Open Model: someorg/Old-Model-30B",
        summary="Open weights model released 4 days ago.",
        published_at="2026-12-18T00:00:00Z",
        fetched_at="2026-12-22T00:00:00Z",
        content_hash="stale-hash",
        timestamp_kind="published",
        weight=0.85,
        engagement={"hf_trending_score": 500.0, "hf_likes": 1200},
    )
    stale_score, stale_bd = pipe.topic_engine._score_cluster([stale_item], now, [])
    assert stale_bd["staleness_penalty"] == -10.0
    assert stale_bd["recency_15"] == 2.0

    fresh_cn = RawItem(
        source_name="爱范儿 AI 科技",
        source_url="https://www.ifanr.com/1654321",
        source_tier="cn_signal",
        category="cn_consumer_ai",
        title="谷歌上线手机版 Antigravity，普通人也能躺床上用手机指挥 AI 写代码",
        summary="Google Antigravity 正式推出 Android 和 iOS 原生手机 App，支持远程审批任务。",
        published_at="2026-12-21T20:00:00Z",
        fetched_at="2026-12-22T00:00:00Z",
        content_hash="fresh-cn-hash",
        timestamp_kind="published",
        weight=0.95,
        engagement={},
    )
    cn_score, cn_bd = pipe.topic_engine._score_cluster([fresh_cn], now, [])
    assert cn_bd["heat_basis"] == "PROXY_SIGNAL(cn_fresh_consumer_breakout)"
    assert cn_bd["real_community_heat_20"] == 13.0
    assert cn_score > stale_score


def test_llm_topic_curation_reranks_mass_appeal_first(pipe):
    c0 = story("NicheKernel", 82)
    c1 = story("GoogleAntigravityApp", 78)
    pipe.llm.mock_text_handler = lambda stage, prompt, tier: json.dumps(
        {"ranked_indices": [1, 0], "top_reason": "大众手机端新品，24h内最新"}
    )
    ranked = pipe._rerank_candidates_with_llm("run-curate", [c0, c1])
    assert ranked[0] is c1 and ranked[1] is c0


def test_skip_if_today_ready_skips_when_draft_exists(tmp_path, capsys):
    from datetime import datetime, timedelta, timezone
    from zaocha2.cli import main
    from zaocha2.config import AppConfig
    from zaocha2.db import Database

    cfg = AppConfig.load(data_dir=tmp_path)
    db = Database(cfg.db_path)
    cst_today = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")
    rec = db.get_or_create_run(f"{cst_today}-v1")
    db.update_run_stage(rec["run_id"], "NOTIFIED", status="DRAFT_READY", draft_media_id="media_existing_123", finished=True)

    rc = main(["--data-dir", str(tmp_path), "run", "--skip-if-today-ready"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["status"] == "SKIPPED_ALREADY_READY"
    assert out["draft_media_id"] == "media_existing_123"


def test_hn_boilerplate_does_not_snowball_cluster_or_false_dedup(pipe):
    from zaocha2.collector import RawItem

    hn1 = RawItem(
        source_name="Hacker News AI Real Heat",
        source_url="https://kimi.moonshot.cn/k3.2-flash",
        source_tier="community_real_heat",
        category="community_discussion",
        title="Kimi K3.2 Flash",
        summary="Hacker News real community discussion (420 points, 180 comments): https://news.ycombinator.com/item?id=111",
        published_at="2026-12-22T00:00:00Z",
        fetched_at="2026-12-22T01:00:00Z",
        content_hash="hn1",
        engagement={"hn_points": 420, "hn_comments": 180},
    )
    hn2 = RawItem(
        source_name="Hacker News AI Real Heat",
        source_url="https://example.com/malicious-agent-skills",
        source_tier="community_real_heat",
        category="community_discussion",
        title="4k malicious agent skills found in registry",
        summary="Hacker News real community discussion (310 points, 95 comments): https://news.ycombinator.com/item?id=222",
        published_at="2026-12-22T00:10:00Z",
        fetched_at="2026-12-22T01:00:00Z",
        content_hash="hn2",
        engagement={"hn_points": 310, "hn_comments": 95},
    )
    groups = pipe.topic_engine.cluster_items([hn1, hn2])
    assert len(groups) == 2

    recent = [{
        "entity_fingerprint": "claude",
        "title": "I don't want your goddamn Claude output",
        "key_facts_json": json.dumps([
            "Hacker News real community discussion (500 points, 300 comments): https://news.ycombinator.com/item?id=999"
        ]),
    }]
    st, _ = pipe.topic_engine._check_30d_dedup(
        hn1.title, "kimi", f"{hn1.title} {hn1.summary}", recent, source_urls=[hn1.source_url]
    )
    assert st == "PASS"


def test_rival_model_comparison_does_not_block_new_flagship(pipe):
    recent = [{
        "entity_fingerprint": "gpt-6.3,openai",
        "title": "OpenAI Codex Release with GPT-6.3",
        "key_facts_json": json.dumps(["URL:https://openai.com/index/gpt-6-3"]),
    }]
    st, _ = pipe.topic_engine._check_30d_dedup(
        "刚刚，Claude Opus 5.6 掀桌反击！霸榜力压 GPT-6.3 Astra",
        "claude opus,gpt-6.3",
        "Anthropic 发布 Claude Opus 5.6 并在多项基准测试中超过 GPT-6.3",
        recent,
        source_urls=["https://www.ifanr.com/1659999"],
    )
    assert st == "PASS"


def test_merge_with_recent_pool_preserves_engagement_and_isolates_test_runs(pipe):
    from datetime import datetime, timezone
    from zaocha2.collector import RawItem

    now = datetime(2026, 12, 22, 0, 0, tzinfo=timezone.utc)
    prod_run = pipe.db.get_or_create_run("precollect-20261222-2330")
    test_run = pipe.db.get_or_create_run("2026-12-22-test")
    pipe.collector.save_items(prod_run["run_id"], [
        RawItem(
            source_name="Hacker News AI Real Heat",
            source_url="https://example.com/prod-story",
            source_tier="community_real_heat",
            category="community_discussion",
            title="Prod HN Breaking AI Story",
            summary="Fresh prod item",
            published_at="2026-12-21T23:00:00+00:00",
            fetched_at="2026-12-21T23:30:00+00:00",
            content_hash="prod1",
            engagement={"hn_points": 380, "hn_comments": 140},
        )
    ])
    pipe.collector.save_items(test_run["run_id"], [
        RawItem(
            source_name="Hacker News AI Real Heat",
            source_url="https://example.com/test-story",
            source_tier="community_real_heat",
            category="community_discussion",
            title="Test Isolated Story",
            summary="Should not leak into prod",
            published_at="2026-12-21T23:00:00+00:00",
            fetched_at="2026-12-21T23:30:00+00:00",
            content_hash="test1",
            engagement={"hn_points": 999},
        )
    ])
    merged = pipe.collector.merge_with_recent_pool([], lookback_hours=4, now_utc=now)
    urls = {it.source_url for it in merged}
    assert "https://example.com/prod-story" in urls
    assert "https://example.com/test-story" not in urls
    prod_item = next(it for it in merged if it.source_url == "https://example.com/prod-story")
    assert prod_item.engagement.get("hn_points") == 380


def test_flock_skips_when_live_run_holds_lock(tmp_path, capsys):
    import fcntl
    from zaocha2.cli import main

    lock_path = tmp_path / "run.lock"
    with open(lock_path, "a+", encoding="utf-8") as fp:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        rc = main(["--data-dir", str(tmp_path), "run", "--skip-if-today-ready"])
        fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["status"] == "SKIPPED_RUN_IN_PROGRESS"


def test_watchdog_skips_on_no_topic_and_daily_budget_guard(tmp_path, capsys):
    from datetime import datetime, timedelta, timezone
    from zaocha2.cli import main
    from zaocha2.config import AppConfig
    from zaocha2.db import Database

    cfg = AppConfig.load(data_dir=tmp_path)
    db = Database(cfg.db_path)
    cst_today = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")

    # 1. ABORTED_NO_TOPIC -> watchdog skips without duplicate abort spam
    rec = db.get_or_create_run(cst_today)
    db.update_run_stage(rec["run_id"], "SCORED", status="ABORTED_NO_TOPIC", finished=True)
    rc = main(["--data-dir", str(tmp_path), "run", "--skip-if-today-ready"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["status"] == "SKIPPED_NO_TOPIC_TODAY"

    # 2. REJECTED_QUALITY that already spent $0.85 of $1.00 -> watchdog skips on budget guard
    with db.transaction() as conn:
        conn.execute(
            "UPDATE pipeline_runs SET status = 'REJECTED_QUALITY', total_cost_usd = 0.85 WHERE run_id = ?",
            (rec["run_id"],),
        )
    rc2 = main(["--data-dir", str(tmp_path), "run", "--skip-if-today-ready", "--max-run-cost", "1.0"])
    out2 = json.loads(capsys.readouterr().out)
    assert rc2 == 0 and out2["status"] == "SKIPPED_DAILY_BUDGET_GUARD"




