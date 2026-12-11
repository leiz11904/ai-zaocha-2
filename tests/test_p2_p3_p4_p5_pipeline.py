"""P2-P5 与 P7 单元测试及完整离线端到端闭环测试（零付费、零外发、真实图表与内存实测）。"""

from __future__ import annotations

import io
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from zaocha2.analytics import AnalyticsReviewer
from zaocha2.config import AppConfig, SecretMaskingFilter
from zaocha2.db import Database
from zaocha2.llm_client import GeminiClient, PaidAPIUnauthorizedError
from zaocha2.pipeline import ProductionPipeline
from zaocha2.telemetry import BudgetExceededError, BudgetGuard
from zaocha2.wechat_publisher import LiveUploadUnauthorizedError, WeChatDraftPublisher


def _make_mock_image_bytes(seed_text: str) -> bytes:
    """生成非纯色、有几何纹理的本地测试 PNG（零外部 API 费用）。"""
    img = Image.new("RGB", (1024, 768), (247, 245, 240))
    draw = ImageDraw.Draw(img)
    color_idx = abs(hash(seed_text)) % 3
    accent = [(38, 70, 214), (217, 119, 6), (15, 118, 110)][color_idx]
    draw.rectangle([60, 80, 960, 680], outline=accent, width=8)
    draw.ellipse([180, 180, 520, 520], fill=accent)
    draw.rectangle([560, 220, 880, 540], fill=(31, 36, 43))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    img.close()
    return buf.getvalue()


def _mock_text_handler(stage: str, _prompt: str, _tier: str) -> str:
    if stage == "editor_plan":
        return json.dumps(
            {
                "candidate_titles": [
                    {"title": "DeepSeek V4开源降价65%：个人开发者的算力门槛变了", "style": "数据对比"},
                    {"title": "API每百万Token只要0.14美元，长文本应用怎么重算账？", "style": "利益效率直击"},
                    {"title": "别只看82.4%跑分：DeepSeek V4真正改写的是本地部署", "style": "反常识洞察"},
                    {"title": "代码助手月费太贵？V4开源权重把推理速度拉高3.2倍", "style": "场景痛点"},
                    {"title": "百万上下文进入平价时代，闭源模型还剩哪些护城河？", "style": "行业变局"},
                    {"title": "实测DeepSeek V4开源版：成本降65%背后的取舍", "style": "数据对比"},
                    {"title": "开源大模型再进一步：V4用0.14美元重构API定价", "style": "行业变局"},
                    {"title": "震惊！全球第一大模型彻底终结闭源生态", "style": "反常识洞察"},
                    {"title": "把1M上下文塞进日常工作流，V4这次真的能用吗？", "style": "场景痛点"},
                    {"title": "速度提升3.2倍、价格砍掉65%，V4值得现在迁移吗？", "style": "利益效率直击"},
                ],
                "angle": "跳出单纯跑分狂欢，从开发者真实 API 账单、长上下文延迟与迁移成本切入。",
                "opening_hook": "API 价格直接砍掉 65%，每百万 Token 降到 0.14 美元，开源模型把长文本的账本彻底翻新了。",
                "sections": [
                    {"heading": "账单先于跑分：65%降幅意味着什么", "key_point": "对比 0.14 美元定价对中小团队的影响", "image_slot_id": "chart_price"},
                    {"heading": "3.2倍提速与82.4%代码实测", "key_point": "解析代码任务 SWE-bench 82.4% 表现", "image_slot_id": "chart_bench"},
                    {"heading": "别急着全量迁移：三个容易忽略的现实约束", "key_point": "理性分析私有化显存、工具链生态与长尾稳定性", "image_slot_id": "ai_3"},
                ],
                "takeaway": "中小团队可先将文档检索、代码初审等高频任务切至新 API 验证成本，再决定核心链路是否迁移。",
                "chart_specs": [
                    {
                        "slot_id": "chart_price",
                        "chart_type": "horizontal_bar",
                        "title": "DeepSeek V4 发布前后 API 定价对比",
                        "subtitle": "每百万输入 Token 费用（美元，越低越省）",
                        "labels": ["DeepSeek V4", "上代同级基准"],
                        "values": [0.14, 0.40],
                        "unit": " 美元",
                        "source_name": "DeepSeek Official",
                        "source_date": "2026-12-10",
                    },
                    {
                        "slot_id": "chart_bench",
                        "chart_type": "horizontal_bar",
                        "title": "核心推理吞吐倍率实测",
                        "subtitle": "同硬件条件下相对上代开源权重加速比",
                        "labels": ["DeepSeek V4", "上代开源基线"],
                        "values": [3.2, 1.0],
                        "unit": "x",
                        "source_name": "Hacker News 社区实测",
                        "source_date": "2026-12-10",
                    },
                ],
                "visual_prompts": [
                    {"slot_id": "cover", "role": "cover", "caption": "封面：算力账本重构", "prompt_en": "Abstract tech magazine cover showing glowing compute pricing prism"},
                    {"slot_id": "ai_1", "role": "inline_ai", "caption": "AI生成示意：开源权重与 API 成本杠杆", "prompt_en": "Minimalist editorial illustration of cost lever balancing tokens and coins"},
                    {"slot_id": "ai_2", "role": "inline_ai", "caption": "AI生成示意：百万上下文文档管道", "prompt_en": "Geometric diagram of long context stream entering sleek processor"},
                    {"slot_id": "ai_3", "role": "inline_ai", "caption": "AI生成示意：开发者代码审查工作台", "prompt_en": "Clean editorial illustration of automated code review pipeline"},
                    {"slot_id": "ai_4", "role": "inline_ai", "caption": "AI生成示意：本地部署与云端接口权衡", "prompt_en": "Split visual contrasting local server rack and cloud API node"},
                    {"slot_id": "ai_5", "role": "inline_ai", "caption": "AI生成示意：渐进式模型迁移路线", "prompt_en": "Stepping stones diagram for engineering migration strategy"},
                ],
            },
            ensure_ascii=False,
        )

    # writer_draft: 严格符合 500-800字、开头<=80字、每段1-3句、零AI套话、全部数字来自证据包
    return json.dumps(
        {
            "digest": "API 降价 65% 至 0.14 美元，SWE-bench 达 82.4%，拆解开源新权重对开发者账单的真实影响。",
            "opening": "API 价格直接砍掉 65%，每百万 Token 降到 0.14 美元。DeepSeek V4 开源权重放出后，最先坐不住的不是学术圈，而是每天盯账单的独立开发者。",
            "sections": [
                {
                    "heading": "账单先于跑分：65%降幅怎么改写工作流",
                    "paragraphs": [
                        "过去做代码库全量索引，百万级上下文往往只敢在演示里跑一次。这次官方将价格压到 0.14 美元每百万 Token，高频调用开始具备商业可行性。",
                        "对于十人以内的研发团队，过去每月花在辅助排错上的接口费，现在可以省出一大半拿去补自动化测试。算力账单一降下来，很多以前嫌贵砍掉的内部小工具都能重新跑起来。"
                    ],
                    "image_slot_ids": ["chart_price", "ai_1"],
                },
                {
                    "heading": "3.2倍提速与82.4%代码实测",
                    "paragraphs": [
                        "便宜但慢的模型很难进生产链路。官方披露及社区实测显示，新权重在保持 82.4% SWE-bench 代码解题率的同时，推理速度较上代提升 3.2x。",
                        "这意味着交互式补全和批量单测生成不再长时间卡顿，本地工作站也能跑出接近云端的响应手感。对习惯在编辑器里实时改代码的工程师来说，延迟下降往往比榜单多出两分更有感知。"
                    ],
                    "image_slot_ids": ["chart_bench", "ai_2", "ai_3"],
                },
                {
                    "heading": "冷静看待：三个容易被忽略的迁移约束",
                    "paragraphs": [
                        "开源权重免费不等于零运维成本。私有化部署依然要面对显存采购、并发调度和量化后精度轻微波动等工程开销。",
                        "如果团队现有提示词深度绑定某家闭源工具调用协议，盲目一次性切换反而会拖慢交付节奏。更稳妥的做法是先在日志摘要、文档问答等边缘任务上做双轨对比，拿到真实错误率报表再决定去留。"
                    ],
                    "image_slot_ids": ["ai_4", "ai_5"],
                },
            ],
            "conclusion": "如果你们的业务重度依赖长文本分析或代码初审，今天就可以拿 0.14 美元的接口跑一轮灰度账单测算；核心生产链路则建议观察两周社区稳定性反馈后再决定是否切换。",
        },
        ensure_ascii=False,
    )


def test_security_guards_and_budget_breaker(tmp_path: Path) -> None:
    cfg = AppConfig.load(data_dir=tmp_path)
    db = Database(cfg.db_path)
    run_id = db.get_or_create_run("2026-12-10")["run_id"]

    # 1. 未授权付费调用必须立即报错拦截
    llm = GeminiClient(cfg, db, allow_paid_calls=False)
    with pytest.raises(PaidAPIUnauthorizedError):
        llm.generate_text(run_id, "test", "hello")
    with pytest.raises(PaidAPIUnauthorizedError):
        llm.generate_image(run_id, "test", "a cat")

    # 2. 未授权微信草稿写入必须立即报错拦截，且代码物理不存在 freepublish
    pub = WeChatDraftPublisher(cfg, db, allow_live_upload=False)
    with pytest.raises(LiveUploadUnauthorizedError):
        pub.get_stable_token()
    pub_source = Path(WeChatDraftPublisher.__module__.replace(".", "/") + ".py")
    assert not hasattr(pub, "freepublish")
    assert not hasattr(pub, "publish_article")

    # 3. 三级预算硬熔断校验
    guard = BudgetGuard(db, cfg.models)
    with pytest.raises(BudgetExceededError):
        guard.check_before_call(run_id, 0.50, "single_call_over")  # > $0.35

    db.record_api_usage(run_id, "gemini", "test", "s1", cost_usd=1.40)
    with pytest.raises(BudgetExceededError):
        guard.check_before_call(run_id, 0.20, "article_over")  # > $1.50

    run2 = db.get_or_create_run("2026-12-11")["run_id"]
    db.record_api_usage(run2, "gemini", "test", "s2", cost_usd=46.20)
    with pytest.raises(BudgetExceededError):
        guard.check_before_call(run2, 0.10, "month_over")  # 47.60 > 47.50 circuit breaker

    # 4. 日志密钥脱敏校验
    filt = SecretMaskingFilter(extra_secrets=["my_super_secret_12345"])
    rec = logging.LogRecord("test", logging.INFO, "", 0, "key=AIzaSyD12345678901234567890123 secret=my_super_secret_12345", (), None)
    filt.filter(rec)
    assert "AIzaSyD12345678901234567890123" not in rec.msg
    assert "my_super_secret_12345" not in rec.msg


def test_end_to_end_offline_pipeline_and_memory(tmp_path: Path) -> None:
    cfg = AppConfig.load(data_dir=tmp_path)
    db = Database(cfg.db_path)
    llm = GeminiClient(
        cfg,
        db,
        allow_paid_calls=False,
        mock_text_handler=_mock_text_handler,
        mock_image_handler=lambda stage, prompt: _make_mock_image_bytes(f"{stage}:{prompt}"),
    )
    pipe = ProductionPipeline(cfg, db, llm, allow_live_upload=False, notify_dry_run=True)

    now = datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc)
    outcome = pipe.run(
        run_date="2026-12-10",
        now_utc=now,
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
                "title": "DeepSeek V4 open weights benchmarked by developers: 65% cheaper and 3.2x faster",
                "summary": "Verified 82.4% SWE-bench and $0.14/1M token pricing.",
                "published_at": (now - timedelta(hours=1)).isoformat(),
            },
        ],
    )

    assert outcome.status == "DRY_RUN_PASSED", f"Unexpected outcome: {outcome}"
    assert outcome.qa_score >= 85.0
    assert outcome.total_cost_usd == 0.0
    assert outcome.peak_rss_mb < 300.0
    assert "AI生成内容声明" in outcome.notification_text
    assert Path(outcome.output_html_path).exists()

    # 校验封面图尺寸 900x383 与 GB 45438-2025 隐式元数据
    cover_path = tmp_path / "runs" / "run-2026-12-10" / "images" / "cover.png"
    with Image.open(cover_path) as cimg:
        assert cimg.size == (900, 383)
        assert "AI_GENERATED" in cimg.info.get("AIGC", "")
        assert "GB 45438-2025" in cimg.info.get("AIGC", "")

    # 校验 matplotlib 真实数据图存在且非空
    chart_path = tmp_path / "runs" / "run-2026-12-10" / "charts" / "chart_price.png"
    assert chart_path.exists() and chart_path.stat().st_size > 10_000


def test_qa_fail_closed_never_degrades(tmp_path: Path) -> None:
    """验证质量不达标时最多返工2次后坚决熔断（REJECTED_QUALITY），绝不降级输出低质量草稿。"""
    cfg = AppConfig.load(data_dir=tmp_path)
    db = Database(cfg.db_path)

    def _bad_writer(stage: str, prompt: str, tier: str) -> str:
        if stage == "editor_plan":
            return _mock_text_handler(stage, prompt, tier)
        # 故意输出 AI 套话 + 过短字数 + 编造数字
        return json.dumps(
            {
                "digest": "低质量测试",
                "opening": "随着人工智能的快速发展，今天我们来聊聊一个重塑行业格局的新模型。",
                "sections": [
                    {
                        "heading": "流水账",
                        "paragraphs": ["总而言之，值得注意的是，它开启了新纪元，跑分达到 99.9%。"],
                        "image_slot_ids": ["chart_price"],
                    }
                ],
                "conclusion": "令人拭目以待。",
            },
            ensure_ascii=False,
        )

    image_calls = 0

    def _counting_image(_s: str, _p: str) -> bytes:
        nonlocal image_calls
        image_calls += 1
        return _make_mock_image_bytes(_s)

    llm = GeminiClient(
        cfg,
        db,
        allow_paid_calls=False,
        mock_text_handler=_bad_writer,
        mock_image_handler=_counting_image,
    )
    pipe = ProductionPipeline(cfg, db, llm, allow_live_upload=False, notify_dry_run=True)
    now = datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc)
    outcome = pipe.run(
        run_date="2026-12-12",
        now_utc=now,
        run_env="test",
        offline_items=[
            {
                "source_name": "DeepSeek Official",
                "source_tier": "primary_official",
                "source_url": "https://deepseek.com/news/v4",
                "title": "DeepSeek V4 Open-Source Release Cuts API Price by 65% to $0.14 per 1M Tokens",
                "summary": "DeepSeek releases V4 open weights with 1M context, 82.4% SWE-bench score, and 3.2x faster inference.",
                "published_at": (now - timedelta(hours=2)).isoformat(),
            },
            {
                "source_name": "Hacker News AI",
                "source_tier": "community",
                "source_url": "https://news.ycombinator.com/item?id=99002",
                "title": "DeepSeek V4 open weights 65% cheaper",
                "summary": "82.4% SWE-bench confirmed.",
                "published_at": (now - timedelta(hours=1)).isoformat(),
            },
        ],
    )
    assert outcome.status == "REJECTED_QUALITY"
    assert outcome.draft_media_id == ""
    assert image_calls == 0, "文字未通过质检时禁止触发任何图片生成，避免浪费API费用"
    assert "宁缺毋滥" in outcome.notification_text

    # 验证 test 与 prod 去重表严格隔离
    db.record_published_topic("h-iso", "deepseek", "测试标题", ["fact"], run_env="test")
    assert len(db.get_recent_published_topics(days=30, run_env="test")) >= 1
    assert len(db.get_recent_published_topics(days=30, run_env="prod")) == 0


def test_p7_analytics_weekly_report(tmp_path: Path) -> None:
    cfg = AppConfig.load(data_dir=tmp_path)
    db = Database(cfg.db_path)
    csv_file = tmp_path / "stats.csv"
    csv_file.write_text(
        "draft_media_id,stat_date,title,topic_category,title_style,char_count,read_count,share_count,like_count,wow_count,completion_rate,new_followers\n"
        "m1,2026-12-08,测试标题1,开源模型,数据对比,680,4200,260,180,95,0.68,140\n"
        "m2,2026-12-09,测试标题2,开发工具,场景痛点,720,2100,60,70,30,0.48,45\n",
        encoding="utf-8",
    )
    reviewer = AnalyticsReviewer(db)
    assert reviewer.import_csv(csv_file) == 2
    report = reviewer.build_weekly_report()
    assert report["count"] == 2
    assert report["best_title_style"] == "数据对比"
    assert report["avg_read"] == 3150.0
