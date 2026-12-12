"""既有成品目录零新增AI费用上传草稿箱、标题准确性修订、GB45438压缩保真、官方回读核验、防重与OpenClaw路由发现测试。"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image, ImageDraw

from zaocha2.cli import main as cli_main
from zaocha2.config import AppConfig, SecretsConfig
from zaocha2.db import Database
from zaocha2.llm_client import GeminiClient
from zaocha2.notifier import OpenClawNotifier, discover_openclaw_wechat_routes
from zaocha2.pipeline import ProductionPipeline
from zaocha2.publish_existing import publish_existing_run, sanitize_paid_perk_text
from zaocha2.visual_gen import VisualAsset, save_png_with_gb45438_metadata
from zaocha2.wechat_publisher import WeChatDraftPublisher
from test_p2_p3_p4_p5_pipeline import _make_mock_image_bytes, _mock_text_handler


def test_paid_perk_phrasing_sanitizer() -> None:
    t1, c1 = sanitize_paid_perk_text(
        "Google AI Ultra能白嫖7款编程工具了？别和100刀赠金搞混",
        is_title=True,
        paid_context=True,
    )
    assert "白嫖" not in t1
    assert "免费" not in t1
    assert "免加钱用7款编程工具" in t1
    assert len(c1) >= 1

    t2, _ = sanitize_paid_perk_text(
        "订了Google AI Ultra，Cursor和Windsurf直接免费用",
        is_title=True,
        paid_context=True,
    )
    assert "免费用" not in t2
    assert "直接免加钱用" in t2

    t3, _ = sanitize_paid_perk_text(
        "不是白嫖！相比免费版，Ultra会员在7款工具里免费开放",
        is_title=True,
        paid_context=True,
    )
    assert "白嫖" not in t3
    assert "并非完全免费" in t3 or "不是完全免费" in t3
    assert "免费版" in t3
    assert "免额外扣费开放" in t3


def test_stale_running_reconciliation_and_crash_safety(tmp_path: Path) -> None:
    cfg = AppConfig.load(data_dir=tmp_path)
    db = Database(cfg.db_path)

    # 模拟前两次异常中断遗留的 RUNNING 记录
    r1 = db.get_or_create_run("2026-12-10-live-prod-test")
    db.update_run_stage(r1["run_id"], "FACT_CHECKED")
    r2 = db.get_or_create_run("2026-12-10-live-prod-v2")
    db.update_run_stage(r2["run_id"], "FACT_CHECKED")

    fixed = db.reconcile_stale_running_runs(active_run_id="run-2026-12-10-live-prod-v3")
    assert len(fixed) == 2
    with db.transaction() as conn:
        rows = {
            r["run_id"]: dict(r)
            for r in conn.execute("SELECT * FROM pipeline_runs").fetchall()
        }
    assert rows["run-2026-12-10-live-prod-test"]["status"] == "FAILED"
    assert rows["run-2026-12-10-live-prod-test"]["finished_at"] is not None
    assert rows["run-2026-12-10-live-prod-v2"]["status"] == "FAILED"

    # 验证 ProductionPipeline.run 发生未捕获异常时自动将状态置为 FAILED 而非停留 RUNNING
    def _crashing_editor(_stage: str, _prompt: str, _tier: str) -> str:
        raise RuntimeError("模拟JSON截断异常")

    llm = GeminiClient(
        cfg,
        db,
        allow_paid_calls=False,
        mock_text_handler=_crashing_editor,
        mock_image_handler=lambda s, p: _make_mock_image_bytes(s),
    )
    pipe = ProductionPipeline(cfg, db, llm, allow_live_upload=False, notify_dry_run=True)
    now = datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc)
    with pytest.raises(RuntimeError, match="模拟JSON截断异常"):
        pipe.run(
            run_date="2026-12-10-crash-check",
            now_utc=now,
            offline_items=[
                {
                    "source_name": "Google Official Blog",
                    "source_tier": "primary_official",
                    "source_url": "https://blog.google/ultra",
                    "title": "Google AI Ultra coding agents release cuts API cost by 50%",
                    "summary": "Open developer workflow speedup 2.5x and $100 monthly credit.",
                    "published_at": (now - timedelta(hours=2)).isoformat(),
                },
                {
                    "source_name": "Hacker News AI",
                    "source_tier": "community",
                    "source_url": "https://news.ycombinator.com/item?id=12345",
                    "title": "Google AI Ultra coding agents $100 monthly credit",
                    "summary": "Developers test 2.5x coding workflow.",
                    "published_at": (now - timedelta(hours=1)).isoformat(),
                },
            ],
        )

    with db.transaction() as conn:
        crashed_row = conn.execute(
            "SELECT status, finished_at, error_summary FROM pipeline_runs WHERE run_id = 'run-2026-12-10-crash-check'"
        ).fetchone()
    assert crashed_row["status"] == "FAILED"
    assert crashed_row["finished_at"] is not None
    assert "模拟JSON截断异常" in crashed_row["error_summary"]


def test_oversized_png_compression_preserves_gb45438_and_copyright_guard(tmp_path: Path) -> None:
    cfg = AppConfig.load(data_dir=tmp_path)
    db = Database(cfg.db_path)
    pub = WeChatDraftPublisher(cfg, db, allow_live_upload=False)

    # 构造一张 >1.1MB 的高熵 RGB 大图并写入 GB 45438-2025 标识
    noisy_bytes = os.urandom(1080 * 810 * 3)
    big_img = Image.frombytes("RGB", (1080, 810), noisy_bytes)
    big_path = tmp_path / "big_inline.png"
    meta_hash = save_png_with_gb45438_metadata(
        big_img,
        big_path,
        produce_id="test-big-1",
        model_id="gemini-nano-banana-2.1",
        badge_text="AI生成示意",
    )
    big_img.close()
    assert big_path.stat().st_size > 1_000_000

    cover_img = Image.new("RGB", (900, 383), (245, 242, 235))
    d = ImageDraw.Draw(cover_img)
    d.rectangle([40, 40, 860, 340], fill=(38, 70, 214))
    cover_path = tmp_path / "cover.png"
    c_hash = save_png_with_gb45438_metadata(
        cover_img, cover_path, produce_id="test-cover", model_id="gemini-nano-banana-2.1", badge_text="AI生成示意"
    )
    cover_img.close()

    assets = [
        VisualAsset("cover", "cover", str(cover_path), "ai_generated", "gemini-nano-banana-2.1", "封面", "editorial cover", True, c_hash),
    ] + [
        VisualAsset(f"img_{i}", "inline_ai", str(big_path if i == 1 else cover_path), "ai_generated", "gemini-nano-banana-2.1", f"图{i}", "editorial scene", True, meta_hash)
        for i in range(1, 7)
    ]

    prepared, audit = pub.audit_and_prepare_assets(
        "run-audit-test",
        assets,
        upload_cache_dir=tmp_path / "ready",
        article_html_preview="<section>本文辅以 AI 工具协同创作，仅供参考。</section>",
    )
    assert audit["passed"] is True
    comp_item = next(a for a in audit["assets"] if a["slot_id"] == "img_1")
    assert comp_item["compressed"] is True
    assert comp_item["upload_kb"] < 940.0
    assert comp_item["gb45438_implicit_verified"] is True

    with Image.open(prepared[1].local_path) as pim:
        assert "GB 45438-2025" in pim.info.get("AIGC", "")

    # 验证未授权版权来源图片会被立即阻断
    bad_assets = list(assets)
    bad_assets[2] = VisualAsset(
        "img_2", "inline_ai", str(cover_path), "unlicensed_web_scrape", "unknown", "侵权图", "", False, ""
    )
    with pytest.raises(RuntimeError, match="未授权图片来源类型"):
        pub.audit_and_prepare_assets("run-audit-bad", bad_assets)


def test_openclaw_readonly_route_discovery(tmp_path: Path) -> None:
    oc_dir = tmp_path / ".openclaw"
    sess_dir = oc_dir / "agents" / "main" / "sessions"
    sess_dir.mkdir(parents=True)

    (oc_dir / "openclaw.json").write_text(
        '// JSON5 comment allowed\n{\n  "channels": {\n    "openclaw-weixin": {\n      "enabled": true,\n      "accounts": {"bot99-im-bot": {}},\n    }\n  }\n}\n',
        encoding="utf-8",
    )
    (sess_dir / "sessions.json").write_text(
        json.dumps(
            {
                "agent:main:openclaw-weixin:direct:o9cq_andy_123@im.wechat": {
                    "updatedAt": 1765368000000,
                    "deliveryContext": {
                        "channel": "openclaw-weixin",
                        "to": "openclaw-weixin:o9cq_andy_123@im.wechat",
                        "accountId": "bot99-im-bot",
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    secrets = SecretsConfig(openclaw_target="replace_with_openclaw_target")
    routes = discover_openclaw_wechat_routes(secrets, openclaw_dir=oc_dir)
    assert len(routes) >= 1
    assert routes[0]["channel"] == "openclaw-weixin"
    assert routes[0]["target"] == "o9cq_andy_123@im.wechat"
    assert routes[0]["account"] == "bot99-im-bot"


def test_end_to_end_publish_existing_zero_ai_cost_and_readback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    完整模拟现有 /var/lib/zaocha2/runs/run-2026-12-10-live-prod-v3 成品上传全流程：
    1. 零 Gemini / Nano Banana 调用（新增 AI 费用严格 $0.00）；
    2. 自动清理前两次 RUNNING 残留状态；
    3. 自动将标题中的“白嫖/免费用”修改为准确吸引人的“免加钱用”；
    4. 微信官方接口上传封面+7张正文图、处理 88000 无留言权限降级、写入草稿箱、官方 draft/get 回读核验全部 7 张图；
    5. 第二次重跑严格幂等防重，绝不重复创建草稿；
    6. OpenClaw 自动只读发现个人微信路由并发送完成通知。
    """
    monkeypatch.setenv("WECHAT_APPID", "wx_real_appid_123")
    monkeypatch.setenv("WECHAT_APPSECRET", "wx_real_secret_456")
    monkeypatch.setenv("OPENCLAW_WECHAT_TARGET", "replace_with_openclaw_target")

    oc_dir = tmp_path / "fake_openclaw"
    sess_dir = oc_dir / "agents" / "main" / "sessions"
    sess_dir.mkdir(parents=True)
    (sess_dir / "sessions.json").write_text(
        json.dumps(
            {
                "agent:main:openclaw-weixin:direct:andy_personal@im.wechat": {
                    "updatedAt": 1765369000000,
                    "deliveryContext": {
                        "channel": "openclaw-weixin",
                        "to": "andy_personal@im.wechat",
                        "accountId": "clawbot-im-bot",
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(oc_dir))

    cfg = AppConfig.load(data_dir=tmp_path)
    db = Database(cfg.db_path)

    # 先预置两条残留 RUNNING 的前序失败测试任务
    stale1 = db.get_or_create_run("2026-12-10-live-prod-test")
    db.update_run_stage(stale1["run_id"], "FACT_CHECKED")
    stale2 = db.get_or_create_run("2026-12-10-live-prod-v2")
    db.update_run_stage(stale2["run_id"], "FACT_CHECKED")

    # 生成既有 v3 成品目录（模拟历史已花费 $0.2612 生成完毕）
    def _ultra_plan_and_draft(stage: str, prompt: str, tier: str) -> str:
        raw = json.loads(_mock_text_handler(stage, prompt, tier))
        if stage == "editor_plan":
            # 模拟 v3 生成时带有“免费用”的候选标题（注意 CN-TITLE-002 会拦截“白嫖”，因此历史成稿若含“免费用”或旧规则下的“白嫖”都需被 publish-existing 修正）
            raw["candidate_titles"][0]["title"] = "订了DeepSeek会员，这3.2倍提速接口直接免费用"
        else:
            raw["digest"] = "65%降幅至0.14美元，会员额度直接免费用。"
        return json.dumps(raw, ensure_ascii=False)

    llm = GeminiClient(
        cfg,
        db,
        allow_paid_calls=False,
        mock_text_handler=_ultra_plan_and_draft,
        mock_image_handler=lambda s, p: _make_mock_image_bytes(f"{s}:{p}"),
    )
    pipe = ProductionPipeline(cfg, db, llm, allow_live_upload=False, notify_dry_run=True)
    now = datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc)
    outcome = pipe.run(
        run_date="2026-12-10-live-prod-v3",
        now_utc=now,
        run_env="test",
        offline_items=[
            {
                "source_name": "DeepSeek Official",
                "source_tier": "primary_official",
                "source_url": "https://deepseek.com/news/v4",
                "title": "DeepSeek V4 Open-Source Release Cuts API Price by 65% to $0.14 per 1M Tokens",
                "summary": "DeepSeek releases V4 open weights with 1M context, 82.4% SWE-bench score, and 3.2x faster inference.",
                "published_at": (now - timedelta(hours=3)).isoformat(),
            },
            {
                "source_name": "Hacker News AI",
                "source_tier": "community",
                "source_url": "https://news.ycombinator.com/item?id=99001",
                "title": "DeepSeek V4 benchmarked by developers: 65% cheaper and 3.2x faster",
                "summary": "Verified 82.4% SWE-bench and $0.14/1M token pricing.",
                "published_at": (now - timedelta(hours=1)).isoformat(),
            },
        ],
    )
    assert outcome.status == "DRY_RUN_PASSED"
    run_id = outcome.run_id
    run_dir = tmp_path / "runs" / run_id

    # 进一步模拟旧规则下磁盘 article.md 标题同时含有“白嫖”和“免费用”，并写入一条历史 AI 成本记录 $0.2612
    md_orig = (run_dir / "article.md").read_text(encoding="utf-8")
    md_lines = md_orig.splitlines()
    md_lines[0] = "# Google AI Ultra能白嫖7款编程工具？会员还能免费用"
    (run_dir / "article.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    db.record_api_usage(run_id, "google", "gemini-nano-banana-2.1", "historical_gen", image_count=7, cost_usd=0.2612)

    # Mock 微信公众号官方 HTTP 接口（含 batchget, add_material, uploadimg, draft/add 88000 降级, draft/get 回读）
    wechat_state: dict[str, Any] = {
        "drafts": {},
        "upload_cover_calls": 0,
        "upload_inline_calls": 0,
        "draft_add_calls": 0,
        "comment_88000_triggered": False,
    }

    class _FakeResponse:
        def __init__(self, payload: dict[str, Any], status_code: int = 200) -> None:
            self._payload = payload
            self.status_code = status_code

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise httpx.HTTPStatusError("err", request=None, response=None)  # type: ignore[arg-type]

        def json(self) -> dict[str, Any]:
            return self._payload

    class _FakeHttpxClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> "_FakeHttpxClient":
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def post(self, url: str, **kwargs: Any) -> _FakeResponse:
            assert "freepublish" not in url, "严禁调用任何自动发布接口"
            if "/cgi-bin/stable_token" in url:
                return _FakeResponse({"access_token": "FAKE_WX_TOKEN_7200", "expires_in": 7200})
            if "/cgi-bin/draft/batchget" in url:
                items = [
                    {
                        "media_id": mid,
                        "content": {"news_item": [art]},
                        "update_time": 1765369100,
                    }
                    for mid, art in wechat_state["drafts"].items()
                ]
                return _FakeResponse({"total_count": len(items), "item_count": len(items), "item": items})
            if "/cgi-bin/material/add_material" in url:
                wechat_state["upload_cover_calls"] += 1
                return _FakeResponse({"media_id": "WX_THUMB_COVER_001", "url": "https://mmbiz.qpic.cn/cover_001/0"})
            if "/cgi-bin/media/uploadimg" in url:
                wechat_state["upload_inline_calls"] += 1
                idx = wechat_state["upload_inline_calls"]
                return _FakeResponse({"url": f"http://mmbiz.qpic.cn/mmbiz_png/zaocha_inline_{idx}/0?wx_fmt=png"})
            if "/cgi-bin/draft/add" in url:
                wechat_state["draft_add_calls"] += 1
                body = json.loads(kwargs["content"].decode("utf-8"))
                art = body["articles"][0]
                # 校验禁止自动勾选原创声明
                assert "is_original" not in art
                assert "original_type" not in art
                # 首次模拟公众号无留言权限(88000)，验证自动降级重试成功
                if art.get("need_open_comment") == 1 and not wechat_state["comment_88000_triggered"]:
                    wechat_state["comment_88000_triggered"] = True
                    return _FakeResponse({"errcode": 88000, "errmsg": "without comment privilege"})
                mid = "WX_REAL_DRAFT_MEDIA_ID_20261210"
                wechat_state["drafts"][mid] = art
                return _FakeResponse({"media_id": mid})
            if "/cgi-bin/draft/update" in url:
                body = json.loads(kwargs["content"].decode("utf-8"))
                mid = body["media_id"]
                wechat_state["drafts"][mid] = body["articles"]
                return _FakeResponse({"errcode": 0, "errmsg": "ok"})
            if "/cgi-bin/draft/get" in url:
                body = json.loads(kwargs["content"].decode("utf-8"))
                mid = body["media_id"]
                art = wechat_state["drafts"][mid]
                return _FakeResponse({"news_item": [art], "update_time": 1765369200})
            raise AssertionError(f"Unexpected URL called: {url}")

    monkeypatch.setattr("zaocha2.wechat_publisher.httpx.Client", _FakeHttpxClient)

    # Mock openclaw CLI 调用并验证自动发现的参数
    openclaw_calls: list[list[str]] = []
    monkeypatch.setattr("zaocha2.notifier._find_openclaw_binary", lambda: "/usr/bin/openclaw")

    def _fake_subprocess_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        openclaw_calls.append(cmd)
        return subprocess.CompletedProcess(
            cmd, 0, stdout="✅ Sent via openclaw-weixin. Message ID: openclaw-weixin:1001", stderr=""
        )

    monkeypatch.setattr("zaocha2.notifier.subprocess.run", _fake_subprocess_run)

    # 通过正式 CLI 执行 publish-existing
    rc = cli_main(
        [
            "--data-dir",
            str(tmp_path),
            "publish-existing",
            "--run-dir",
            str(run_dir),
            "--allow-live-upload",
            "--send-notify",
        ]
    )
    assert rc == 0

    uploaded_html = (run_dir / "wechat_uploaded_content.html").read_text(encoding="utf-8")
    assert "信息来源与核查参考" not in uploaded_html

    report = json.loads((run_dir / "wechat_upload_report.json").read_text(encoding="utf-8"))
    assert report["status"] == "DRAFT_READY"
    assert report["cost_and_resources"]["incremental_ai_cost_usd"] == 0.0
    assert report["cost_and_resources"]["incremental_gemini_calls"] == 0
    assert report["cost_and_resources"]["incremental_nano_banana_calls"] == 0
    assert report["cost_and_resources"]["historical_generation_cost_usd"] == 0.2612

    # 校验标题修订结果：不含“白嫖”“免费用”
    rev_title = report["title_and_text_revision"]["revised_title"]
    assert "白嫖" not in rev_title
    assert "免费用" not in rev_title
    assert "免加钱用" in rev_title

    # 校验前两次残留 RUNNING 已全部修复为 FAILED
    reconciled_ids = {r["run_id"] for r in report["reconciled_stale_running_runs"]}
    assert "run-2026-12-10-live-prod-test" in reconciled_ids
    assert "run-2026-12-10-live-prod-v2" in reconciled_ids

    # 校验草稿上传与官方 draft/get 回读核验（封面 + 全部 7 张正文图均在 HTML 中且匹配）
    assert report["wechat_draft_upload"]["draft_media_id"] == "WX_REAL_DRAFT_MEDIA_ID_20261210"
    assert wechat_state["upload_cover_calls"] == 1
    assert wechat_state["upload_inline_calls"] == 7
    assert report["official_readback_verification"]["verified"] is True
    assert report["official_readback_verification"]["readback_title"] == rev_title
    assert report["official_readback_verification"]["readback_thumb_media_id"] == "WX_THUMB_COVER_001"
    assert report["official_readback_verification"]["readback_mmbiz_image_count"] == 7

    # 校验 OpenClaw 个人微信通知自动发现并成功送达
    assert report["openclaw_wechat_notification"]["sent"] is True
    assert len(openclaw_calls) == 1
    assert openclaw_calls[0][1:4] == ["gateway", "call", "send"]
    gw_payload = json.loads(openclaw_calls[0][openclaw_calls[0].index("--params") + 1])
    assert gw_payload["channel"] == "openclaw-weixin"
    assert gw_payload["accountId"] == "clawbot-im-bot"
    assert gw_payload["to"] == "andy_personal@im.wechat"
    assert "WX_REAL_DRAFT_MEDIA_ID_20261210" in report["openclaw_wechat_notification"]["message"]

    # 第二次重复执行同一命令：验证幂等防重，绝不重复上传素材或重复创建草稿
    calls_before_retry = wechat_state["draft_add_calls"]
    report2 = publish_existing_run(
        AppConfig.load(data_dir=tmp_path),
        db,
        run_id=run_id,
        allow_live_upload=True,
        send_notify=False,
    )
    assert report2["wechat_draft_upload"]["reused_existing_draft"] is True
    assert wechat_state["draft_add_calls"] == calls_before_retry
    assert report2["official_readback_verification"]["verified"] is True

    # 测试原地更新 (--update-existing -> draft/update)：复用已有图片缓存，0 新增图片上传，0 新建草稿
    report3 = publish_existing_run(
        AppConfig.load(data_dir=tmp_path),
        db,
        run_id=run_id,
        allow_live_upload=True,
        send_notify=False,
        update_existing=True,
    )
    assert report3["wechat_draft_upload"]["draft_media_id"] == "WX_REAL_DRAFT_MEDIA_ID_20261210"
    assert wechat_state["upload_cover_calls"] == 1
    assert wechat_state["upload_inline_calls"] == 7
    assert wechat_state["draft_add_calls"] == calls_before_retry
    assert report3["official_readback_verification"]["verified"] is True
