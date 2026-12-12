"""专项测试：1.错别字与事实核查审校模块；2.严格去AI味硬门禁；3.官方原图优先复用（有原图零Google生图调用）。"""

from __future__ import annotations

import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from bs4 import BeautifulSoup
from PIL import Image, ImageDraw

from zaocha2.compliance import ComplianceEngine
from zaocha2.config import AppConfig
from zaocha2.db import Database
from zaocha2.fact_checker import EvidencePack
from zaocha2.llm_client import GeminiClient
from zaocha2.pipeline import ProductionPipeline
from zaocha2.proofreader import Proofreader
from zaocha2.qa_reviewer import QualityReviewer
from zaocha2.source_images import (
    download_and_validate_source_images,
    extract_raw_image_candidates_from_soup,
    is_copyright_safe_image_source,
)
from zaocha2.wechat_publisher import WeChatDraftPublisher
from zaocha2.writer import ArticleDraft, count_chinese_body_chars


def _make_distinct_official_png(idx: int, width: int = 1200, height: int = 720, rgba: bool = False) -> bytes:
    """生成具有显著不同几何空间梯度（不同 dHash）的模拟官方产品截图/基准图。"""
    mode = "RGBA" if rgba else "RGB"
    bg = (255, 255, 255, 0) if rgba else (246, 248, 252)
    im = Image.new(mode, (width, height), bg)
    draw = ImageDraw.Draw(im)
    # 按 idx 改变亮暗区块象限与条纹位置，保证每张图 dHash 明显不同
    step = 70 + idx * 17
    for x in range(0, width, step):
        col = ((idx * 53 + x) % 220, (idx * 97 + x // 2) % 200, (idx * 31 + 140) % 240)
        y0 = (idx * 45 + x // 3) % (height // 2)
        draw.rectangle([x, y0, min(x + step // 2, width - 1), min(y0 + height // 2, height - 1)], fill=col)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    im.close()
    return buf.getvalue()


def test_proofreader_fixes_typos_brands_superlatives_and_facts(tmp_path: Path) -> None:
    cfg = AppConfig.load(data_dir=tmp_path)
    db = Database(cfg.db_path)
    comp = ComplianceEngine(cfg, db)

    pack = EvidencePack(
        topic_id=1,
        topic_title="Google AI Ultra pilot",
        sources=[
            {
                "source_name": "Google Official Blog",
                "source_tier": "primary_official",
                "source_url": "https://blog.google/ai/ultra",
                "published_at": "2026-12-09T10:00:00+00:00",
            }
        ],
        verified_claims=[
            {
                "claim": "Google AI Ultra subscribers can connect Windsurf, OpenClaw and OpenCode for a 30-day pilot until January 9, 2027, plus $100 monthly credit.",
                "source_name": "Google Official Blog",
                "source_url": "https://blog.google/ai/ultra",
                "evidence_type": "fetched_official_verbatim_excerpt",
            }
        ],
        verified_metrics=[],
        is_sufficient=True,
    )

    # 构造含多处真实错别字（截止到/登陆帐号/密匙/流览器/大小写错误/残留**符号/极限词最强）的初稿
    raw_body = (
        "截止到2027年1月9日的30天试点期内，你在流览器扫码登陆帐号就能免配 **API密匙** 直连。"
        "Openclaw、Opencode 和 windsurf 都能直接挂上个人订阅，还会关联 Github 与 Huggingface 项目。。"
        "遇到复杂排错就切到推理能力最强的 Carbon 模型，每月还有 100 美元赠金可领。"
    )
    draft = ArticleDraft(
        title="扫码登陆帐号，Openclaw直连30天试点",
        digest="截止到明年1月9日，免密匙登陆帐号直连。",
        opening="截止到2027年1月9日的30天试点期内，你在流览器扫码登陆帐号就能免配 **API密匙** 直连。",
        sections=[
            {
                "heading": "Github项目怎么连",
                "paragraphs": [
                    "Openclaw、Opencode 和 windsurf 都能直接挂上个人订阅，还会关联 Github 与 Huggingface 项目。。",
                    "遇到复杂排错就切到推理能力最强的 Carbon 模型，每月还有 100 美元赠金可领。"
                ],
                "image_slot_ids": ["img_1"],
            }
        ],
        conclusion="如果你本来就有个人订阅，今天就能连上试试；没订阅的没必要专门去开。",
        body_markdown=raw_body,
        char_count=count_chinese_body_chars(raw_body),
    )

    llm = GeminiClient(cfg, db, allow_paid_calls=False)
    proof = Proofreader(cfg, comp, llm)
    cleaned, fixes, warns = proof.apply_deterministic(draft, pack)

    assert "截止到" not in cleaned.body_markdown and "截至2027年1月9日" in cleaned.body_markdown
    assert "登陆" not in cleaned.title and "登录账号" in cleaned.title
    assert "帐号" not in cleaned.body_markdown and "登录账号" in cleaned.body_markdown
    assert "密匙" not in cleaned.body_markdown and "密钥" in cleaned.body_markdown
    assert "流览器" not in cleaned.body_markdown and "浏览器" in cleaned.body_markdown
    assert "**" not in cleaned.body_markdown
    assert "。。" not in cleaned.body_markdown
    assert "推理能力最强的" not in cleaned.body_markdown and "主打深度推理的" in cleaned.body_markdown
    assert "OpenClaw" in cleaned.body_markdown
    assert "OpenCode" in cleaned.body_markdown
    assert "Windsurf" in cleaned.body_markdown
    assert "GitHub" in cleaned.body_markdown
    assert "Hugging Face" in cleaned.body_markdown
    assert len(fixes) >= 6
    assert warns == []


def test_strict_anti_ai_flavor_gate_rejects_brochure_slop(tmp_path: Path) -> None:
    cfg = AppConfig.load(data_dir=tmp_path)
    db = Database(cfg.db_path)
    comp = ComplianceEngine(cfg, db)
    qa = QualityReviewer(cfg, comp)

    pack = EvidencePack(
        topic_id=1,
        topic_title="Test Topic",
        sources=[{"source_name": "Official", "source_tier": "primary_official", "source_url": "https://openai.com/x", "published_at": "2026-12-10"}],
        verified_claims=[{"claim": "7 tools and 30 days with $100 credit.", "source_name": "Official", "source_url": "https://openai.com/x", "evidence_type": "official"}],
        verified_metrics=[],
        is_sufficient=True,
    )

    # 故意构造典型重度 AI 腔：公关翻译词(端到端交付/各司其职/单开小灶) + 2处不是…而是… + 对称小标题 + 6个顿号报菜名
    sections = [
        {
            "heading": "单开小灶，不扣额度",
            "paragraphs": [
                "谷歌在 30 天内支持 Amp、fx、Hermes、omp、OpenClaw、OpenCode、Pi 等 7 款工具直连。真正改变的不是价格，而是开发者的日常习惯。" + "平时写代码改脚本能省下不少来回切窗口的功夫。" * 5,
                "四款模型各司其职，兼顾深度推理与快速端到端交付。拼的不是单一跑分，而是生态整合效率。" + "不同复杂度的任务都能找到对应的型号去处理。" * 5,
            ],
            "image_slot_ids": ["img_1"],
        },
        {
            "heading": "一键直连，隐私隔离",
            "paragraphs": [
                "授权流程只开放纯推理接口，每月还附带 100 美元云赠金。" + "个人开发者在编辑器里绑定一次就能持续调用。" * 6
            ],
            "image_slot_ids": ["img_2"],
        },
    ]
    opening = "谷歌突然给会员开出独立通道，7 款外部工具都能直接挂上账号。"
    conclusion = "手里有个人订阅的值得去绑定试试，企业团队暂时还得走常规接口。"
    from zaocha2.publish_existing import serialize_body_markdown

    body_md = serialize_body_markdown(opening, sections, conclusion)
    ai_draft = ArticleDraft(
        title="谷歌开放7款编程工具独立额度",
        digest="30天试点开放。",
        opening=opening,
        sections=sections,
        conclusion=conclusion,
        body_markdown=body_md,
        char_count=count_chinese_body_chars(body_md),
    )

    rep = qa.review_text_only("run-anti-ai", ai_draft, pack)
    assert rep.passed is False
    joined_failures = " | ".join(rep.hard_failures)
    assert "AI 套话/翻译腔" in joined_failures
    assert "不是…而是…" in joined_failures
    assert "工整对偶的AI公关腔" in joined_failures
    assert "顿号报菜名" in joined_failures


def test_source_images_reused_directly_with_zero_google_image_api_calls(tmp_path: Path) -> None:
    """
    验证需求 3：当官方一手内容已有足够高清对应原图（封面 + 6 张产品/基准原图）时，
    直接复用官方原图（过滤小图标并执行 dHash 去重），Nano Banana 生图 API 调用次数必须严格为 0！
    """
    cfg = AppConfig.load(data_dir=tmp_path)
    db = Database(cfg.db_path)

    # 验证第三方国内媒体转载源禁止抓图（防商业图库侵权），一手官方与 GitHub 允许抓图
    assert is_copyright_safe_image_source("cn_signal", "https://www.jiqizhixin.com/articles/123") is False
    assert is_copyright_safe_image_source("primary_official", "https://blog.google/technology/ai/x") is True
    assert is_copyright_safe_image_source("community", "https://github.com/deepseek-ai/DeepSeek-V4") is True

    # 构造含 1 张 og:image + 1 张同图重编码副本(应被 dHash 去重) + 1 张小 logo(应被过滤) + 6 张不同官方产品图(含透明底架构图)的官方 HTML
    html_doc = """
    <html><head>
      <meta property="og:image" content="https://deepseek.com/assets/hero_banner.png" />
      <title>DeepSeek V4 Release</title>
    </head><body><article>
      <img src="https://deepseek.com/assets/site_logo.png" width="80" height="80" alt="logo" />
      <img src="https://deepseek.com/assets/hero_banner_dup.webp" alt="Duplicate hero" />
      <figure><img src="https://deepseek.com/assets/arch_diagram.png" alt="MoE Architecture" /><figcaption>V4 稀疏架构示意</figcaption></figure>
      <figure><img src="https://deepseek.com/assets/bench_swebench.png" alt="SWE-bench 82.4%" /><figcaption>SWE-bench 代码实测对比</figcaption></figure>
      <figure><img src="https://deepseek.com/assets/latency_chart.png" alt="3.2x Speedup" /><figcaption>推理吞吐提升 3.2 倍</figcaption></figure>
      <figure><img src="https://deepseek.com/assets/pricing_table.png" alt="$0.14 per 1M tokens" /><figcaption>API 最新定价表</figcaption></figure>
      <figure><img src="https://deepseek.com/assets/ide_plugin.png" alt="IDE Integration" /><figcaption>编辑器直连配置界面</figcaption></figure>
      <figure><img src="https://deepseek.com/assets/local_quant.png" alt="Local Quantization" /><figcaption>本地量化显存占用实测</figcaption></figure>
    </article></body></html>
    """
    soup = BeautifulSoup(html_doc, "lxml")
    raw_cands = extract_raw_image_candidates_from_soup(
        soup, "https://deepseek.com/news/v4", "DeepSeek Official"
    )
    # site_logo.png 必须在候选提取阶段即被过滤
    assert all("logo" not in c["image_url"] for c in raw_cands)

    hero_bytes = _make_distinct_official_png(1, 1440, 810)
    fake_files: dict[str, bytes] = {
        "https://deepseek.com/assets/hero_banner.png": hero_bytes,
        "https://deepseek.com/assets/hero_banner_dup.webp": hero_bytes,  # 同一张图，应被 dHash 去重
        "https://deepseek.com/assets/arch_diagram.png": _make_distinct_official_png(2, 1100, 720, rgba=True),
        "https://deepseek.com/assets/bench_swebench.png": _make_distinct_official_png(3, 1100, 700),
        "https://deepseek.com/assets/latency_chart.png": _make_distinct_official_png(4, 1100, 700),
        "https://deepseek.com/assets/pricing_table.png": _make_distinct_official_png(5, 1100, 700),
        "https://deepseek.com/assets/ide_plugin.png": _make_distinct_official_png(6, 1100, 700),
        "https://deepseek.com/assets/local_quant.png": _make_distinct_official_png(7, 1100, 700),
    }

    validated = download_and_validate_source_images(
        raw_cands, tmp_path / "dl_check", http_fetcher=lambda u: fake_files.get(u)
    )
    # 8 个 URL 中有 1 个重复副本，去重后应精确剩余 7 张独立高清原图（1 封面 + 6 正文）
    assert len(validated) == 7

    nano_banana_calls = 0

    def _forbid_image_api(stage: str, _prompt: str) -> bytes:
        nonlocal nano_banana_calls
        nano_banana_calls += 1
        raise AssertionError(f"已有足够官方原图时严禁再调用 Google Nano Banana API! (triggered at {stage})")

    def _human_text_mock(stage: str, _prompt: str, _tier: str) -> str:
        if stage == "editor_plan":
            return json.dumps(
                {
                    "candidate_titles": [
                        {"title": "DeepSeek V4把接口压到0.14美元，小团队算力账怎么重算", "style": "利益效率直击"},
                        {"title": "推理快了3.2倍、价格砍掉65%，V4开源权重值不值得切", "style": "数据对比"},
                    ],
                    "angle": "从独立开发者和小团队真实月度接口账单与迁移成本切入。",
                    "opening_hook": "每百万 Token 压到 0.14 美元，价格直接砍了 65%。DeepSeek V4 放出开源权重后，每天盯接口账单的小团队终于松了口气。",
                    "sections": [
                        {"heading": "账单直接少一大截", "key_point": "0.14美元定价的实际节省", "image_slot_id": "src_orig_1"},
                        {"heading": "快了3.2倍是什么体感", "key_point": "82.4%代码实测与延迟变化", "image_slot_id": "src_orig_2"},
                        {"heading": "别急着一把全切过去", "key_point": "本地显存与现有工具链兼容约束", "image_slot_id": "src_orig_3"},
                    ],
                    "takeaway": "先把代码初审和文档检索切过去试跑两周，看准错误率再动核心业务。",
                    "reuse_source_images": [
                        {"slot_id": "cover", "role": "cover", "image_id": "orig_7", "caption": "DeepSeek V4 官方发布题图"},
                        {"slot_id": "src_orig_1", "role": "inline_official", "image_id": "orig_1", "caption": "V4 稀疏混合专家架构图"},
                        {"slot_id": "src_orig_2", "role": "inline_official", "image_id": "orig_2", "caption": "SWE-bench 82.4% 代码实测原图"},
                        {"slot_id": "src_orig_3", "role": "inline_official", "image_id": "orig_3", "caption": "推理吞吐 3.2x 实测原图"},
                        {"slot_id": "src_orig_4", "role": "inline_official", "image_id": "orig_4", "caption": "官方 API 最新定价表"},
                        {"slot_id": "src_orig_5", "role": "inline_official", "image_id": "orig_5", "caption": "编辑器直连配置实景"},
                        {"slot_id": "src_orig_6", "role": "inline_official", "image_id": "orig_6", "caption": "本地量化显存实测截图"},
                    ],
                    "chart_specs": [],
                    # 即使模型误返回了 AI 生图提示词，程序也必须自动裁剪为 0 次调用！
                    "visual_prompts": [
                        {"slot_id": "img_unused", "role": "inline_ai", "caption": "不应被调用", "prompt_en": "unused"}
                    ],
                },
                ensure_ascii=False,
            )
        if stage == "proofread_verify":
            # 模拟审校模型确认无事实偏差并保持真人自然文风
            return json.dumps({"skipped_in_mock": True})
        return json.dumps(
            {
                "digest": "API 砍价 65% 至 0.14 美元，SWE-bench 达 82.4%，算清小团队迁移这笔账。",
                "opening": "每百万 Token 压到 0.14 美元，价格直接砍掉 65%。DeepSeek V4 放出开源权重后，每天盯接口账单的独立开发者终于能松口气了。",
                "sections": [
                    {
                        "heading": "账单直接少一大截",
                        "paragraphs": [
                            "以前做全仓库代码索引，百万级上下文跑一轮就得心疼半天预算。现在官方把输入价格压到 0.14 美元每百万 Token，日常高频跑单测和查日志总算不用抠着额度过了。",
                            "对十人以内的研发小团队来说，省下来的这笔接口费很实在。很多以前嫌调用太贵而砍掉的内部自动化小工具，现在都能重新挂回流水线上。"
                        ],
                        "image_slot_ids": ["src_orig_1", "src_orig_4"],
                    },
                    {
                        "heading": "快了3.2倍是什么体感",
                        "paragraphs": [
                            "光便宜但反应慢的模型，在生产环境里根本留不住人。官方技术报告与社区实测都验证了新权重在拿到 82.4% SWE-bench 解题率的同时，推理吞吐提速 3.2x。",
                            "最直观的变化就在编辑器里：以前让模型跨文件改段逻辑得干等十几秒，现在基本喝口水的工夫就能拿到补丁。平时写业务代码图的就是这份顺畅。"
                        ],
                        "image_slot_ids": ["src_orig_2", "src_orig_3"],
                    },
                    {
                        "heading": "别急着一把全切过去",
                        "paragraphs": [
                            "但这事也有硬约束，开源权重免费不代表自己搭服务器不用钱。真要在本地跑满 1M 上下文，显卡采购、并发调度和量化后的细微精度波动都是实打实的运维成本。",
                            "要是团队手头的业务逻辑已经深度绑死了别家的工具调用格式，硬着头皮全量替换反而容易出线上事故。先拿边缘任务做两周灰度对比，比盲目追新稳妥得多。"
                        ],
                        "image_slot_ids": ["src_orig_5", "src_orig_6"],
                    },
                ],
                "conclusion": "如果你们每月在长文档分析或代码初审上花不少 API 冤枉钱，今天就能拿 0.14 美元的新接口跑一轮账单对比；至于核心交易链路，等社区踩完前两周的坑再动也不迟。",
            },
            ensure_ascii=False,
        )

    llm = GeminiClient(
        cfg,
        db,
        allow_paid_calls=False,
        mock_text_handler=_human_text_mock,
        mock_image_handler=_forbid_image_api,
    )
    pipe = ProductionPipeline(cfg, db, llm, allow_live_upload=False, notify_dry_run=True)
    now = datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc)
    outcome = pipe.run(
        run_date="2026-12-11-src-img-test",
        now_utc=now,
        run_env="test",
        raw_image_candidates=raw_cands,
        image_http_fetcher=lambda u: fake_files.get(u),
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
                "title": "DeepSeek V4 open weights benchmarked: 65% cheaper and 3.2x faster",
                "summary": "Verified 82.4% SWE-bench and $0.14/1M token pricing.",
                "published_at": (now - timedelta(hours=1)).isoformat(),
            },
        ],
    )

    assert outcome.status == "DRY_RUN_PASSED", f"Failed outcome: {outcome}"
    assert nano_banana_calls == 0, "有可用官方原图时 Google Nano Banana API 调用次数必须为 0"

    run_dir = tmp_path / "runs" / outcome.run_id
    dr = json.loads((run_dir / "delivery_report.json").read_text(encoding="utf-8"))
    assert dr["reused_official_images_count"] == 7
    assert dr["ai_generated_images_count"] == 0
    assert all(a["source_type"] == "authorized_official" for a in dr["assets"])

    # 验证微信上传前质检对 authorized_official 原图同样 100% 放行且不误要求 AI 隐式块
    pub = WeChatDraftPublisher(cfg, db, allow_live_upload=False)
    from zaocha2.visual_gen import VisualAsset

    reconstructed = [
        VisualAsset(
            slot_id=a["slot_id"],
            asset_role=a["role"],
            local_path=a["path"],
            source_type=a["source_type"],
            model_or_source=a["model_or_source"],
            caption=a["caption"],
            prompt_or_spec="official",
            ai_labeled=False,
            implicit_meta_hash=a["gb45438_hash"],
        )
        for a in dr["assets"]
    ]
    _, audit = pub.audit_and_prepare_assets(outcome.run_id, reconstructed)
    assert audit["passed"] is True


def test_dec12_root_causes_open_source_release_hf_isolation_and_unicode_hyphen(tmp_path: Path) -> None:
    """
    回归验证 2026-12-12 08:00 未生成的三大根因修复：
    1. open_source_release（GitHub 官方 Release / Hugging Face 官方模型卡）作为一手发布源通过 FactChecker；
    2. 不同 Hugging Face <org>/<model> 仓库严禁因模板词合并成一个大杂烩簇；
    3. Unicode 不换行连字符 U+2011（如 Introducing GPT‑6.3 Astra）规范化后与 Codex Release 合并并跨过 72 分门槛。
    """
    from zaocha2.collector import RawItem
    from zaocha2.fact_checker import FactChecker
    from zaocha2.topic_engine import TopicEngine

    cfg = AppConfig.load(data_dir=tmp_path)
    db = Database(cfg.db_path)
    engine = TopicEngine(cfg, db)
    checker = FactChecker(db)
    now = datetime(2026, 12, 12, 0, 0, tzinfo=timezone.utc)

    items = [
        RawItem(
            source_name="Hugging Face Trending Models",
            source_tier="open_source_release",
            source_url="https://huggingface.co/Qwen/Qwen4-35B-A3B",
            title="Qwen/Qwen4-35B-A3B — Hugging Face Trending Open Model",
            summary="Hugging Face Trending Open Model; pipeline=image-text-to-text; likes=512; downloads=48000; trendingScore=320",
            published_at=(now - timedelta(hours=4)).isoformat(),
            fetched_at=now.isoformat(),
            content_hash="h1",
            category="open_source_model",
            engagement={"hf_trending_score": 320.0, "hf_likes": 512, "hf_downloads": 48000},
        ),
        RawItem(
            source_name="Hugging Face Trending Models",
            source_tier="open_source_release",
            source_url="https://huggingface.co/baidu/Unlimited-SVG",
            title="baidu/Unlimited-SVG — Hugging Face Trending Open Model",
            summary="Hugging Face Trending Open Model; pipeline=image-text-to-text; likes=210; downloads=15000; trendingScore=180",
            published_at=(now - timedelta(hours=5)).isoformat(),
            fetched_at=now.isoformat(),
            content_hash="h2",
            category="open_source_model",
            engagement={"hf_trending_score": 180.0, "hf_likes": 210, "hf_downloads": 15000},
        ),
        RawItem(
            source_name="OpenAI Official News",
            source_tier="primary_official",
            source_url="https://openai.com/index/introducing-gpt-6-3-astra",
            title="Introducing GPT\u20116.3 Astra",
            summary="GPT\u20116.3 Astra brings frontier coding, computer use, and cyber reasoning into one unified model.",
            published_at=(now - timedelta(hours=3)).isoformat(),
            fetched_at=now.isoformat(),
            content_hash="h3",
            category="product_release",
        ),
        RawItem(
            source_name="GitHub Release: openai/codex",
            source_tier="open_source_release",
            source_url="https://github.com/openai/codex/releases/tag/rust-v0.177.3",
            title="OpenAI Codex Release: rust-v0.177.3",
            summary="Adds native default support for GPT-6.3 Astra coding agent workflows, tool sandboxing, and reduced token cost.",
            published_at=(now - timedelta(hours=2)).isoformat(),
            fetched_at=now.isoformat(),
            content_hash="h4",
            category="coding_tool",
            engagement={"github_release": True},
        ),
    ]

    run_id = db.get_or_create_run("2026-12-12-reg-test")["run_id"]
    clusters = engine.rank_and_dedup(run_id, items, now_utc=now, run_env="test")

    # 1. Qwen/Qwen4-35B-A3B 与 baidu/Unlimited-SVG 必须严格拆分为两个独立簇
    hf_clusters = [
        c for c in clusters
        if any("huggingface.co" in it.source_url for it in c.items)
    ]
    assert len(hf_clusters) == 2

    # 2. Introducing GPT‑6.3 Astra (U+2011) 与 Codex GPT-6.3 Astra (ASCII '-') 必须合并且得分 >= 72.0
    gpt_clusters = [
        c for c in clusters
        if any("gpt" in it.title.lower() or "codex" in it.title.lower() for it in c.items)
    ]
    assert len(gpt_clusters) == 1
    assert len(gpt_clusters[0].items) == 2
    assert gpt_clusters[0].score_total >= 72.0

    # 3. open_source_release 单独成簇时 FactChecker 也必须认定具备一手官方发布源 (has_primary=True) 并拉取模型卡原文通过核查
    qwen_cluster = next(c for c in hf_clusters if "Qwen4" in c.cluster_title)
    orig_page_fetch = FactChecker._fetch_official_page
    orig_hf_fetch = FactChecker._fetch_hf_raw_readme
    try:
        FactChecker._fetch_official_page = classmethod(
            lambda _cls, *_a, **_kw: ([], [], [])
        )
        FactChecker._fetch_hf_raw_readme = classmethod(
            lambda _cls, _repo, _src="": (
                [
                    "Qwen4-35B-A3B is a native multimodal MoE open-weight model activating only 3B parameters per token.",
                    "Supports 256K context window and runs smoothly on a single 24GB consumer GPU via 4-bit quantization.",
                    "Achieves 84.1% on LiveCodeBench and 79.6% on MMMU-Pro while cutting local inference memory by 60%.",
                ],
                [],
            )
        )
        pack = checker.build_evidence_pack(run_id, qwen_cluster, fetch_live_sources=True)
    finally:
        FactChecker._fetch_official_page = orig_page_fetch
        FactChecker._fetch_hf_raw_readme = orig_hf_fetch

    assert pack.is_sufficient is True
    assert pack.reject_reason == ""


def test_plain_chinese_gate_blocks_technical_changelog_and_ranks_flagship_first(tmp_path: Path) -> None:
    """
    回归验证「大众可读性 + 去技术黑话 + 去AI八股框」：
    1. 像 Ollama v0.40.22 这种小版本更新日志不得压过 OpenAI 旗舰新模型 GPT-6.3 Astra；
    2. 含有 MLX/运行时/MoE/Go SDK/CUDA/prompt 及“一方面…另一方面…”“针对性调整/顺手补齐”的晦涩技术稿必须被 QualityReviewer 硬拦截；
    3. WeChatFormatter 排版不再渲染机械模板框（无“每日一题”、无“☕ 早茶结论”）。
    """
    from zaocha2.collector import RawItem
    from zaocha2.formatter import WeChatFormatter
    from zaocha2.publish_existing import serialize_body_markdown
    from zaocha2.topic_engine import TopicEngine

    cfg = AppConfig.load(data_dir=tmp_path)
    db = Database(cfg.db_path)
    comp = ComplianceEngine(cfg, db)
    qa = QualityReviewer(cfg, comp)
    engine = TopicEngine(cfg, db)
    now = datetime(2026, 12, 12, 1, 0, tzinfo=timezone.utc)

    # 1. 验证旗舰模型首发 + HN 真实高热讨论合并后得分远高于小版本软件补丁 v0.40.22
    items = [
        RawItem(
            source_name="GitHub Ollama Releases",
            source_tier="open_source_release",
            source_url="https://github.com/ollama/ollama/releases/tag/v0.40.22",
            title="Ollama Release v0.40.22",
            summary="MLX runtime pages inactive conversations to disk (10% max, 5% free) and supports 300GB VRAM model.",
            published_at=(now - timedelta(hours=2)).isoformat(),
            fetched_at=now.isoformat(),
            content_hash="o1",
            category="local_inference",
            engagement={"github_release": True},
        ),
        RawItem(
            source_name="OpenAI News",
            source_tier="primary_official",
            source_url="https://openai.com/index/introducing-gpt-6-3-astra",
            title="Introducing GPT-6.3 Astra",
            summary="We are introducing GPT-6.3 Astra, our new flagship model for everyday and professional work.",
            published_at=(now - timedelta(hours=3)).isoformat(),
            fetched_at=now.isoformat(),
            content_hash="g1",
            category="product_release",
        ),
        RawItem(
            source_name="Hacker News AI Real Heat",
            source_tier="community_real_heat",
            source_url="https://artificialanalysis.ai/articles/gpt-6-3-astra",
            title="GPT-6.3 Astra is 1 point behind Claude Fable 5.2 at ~4x lower cost per task",
            summary="Hacker News real community discussion (1058 points, 594 comments).",
            published_at=(now - timedelta(hours=2)).isoformat(),
            fetched_at=now.isoformat(),
            content_hash="g2",
            category="hands_on_review",
            engagement={"hn_points": 1058, "hn_comments": 594},
        ),
    ]
    rid = db.get_or_create_run("2026-12-12-rank-check")["run_id"]
    ranked = engine.rank_and_dedup(rid, items, now_utc=now, run_env="test")
    assert "GPT-6.3 Astra" in ranked[0].cluster_title
    assert len(ranked[0].items) == 2
    ollama_c = next(c for c in ranked if "Ollama" in c.cluster_title)
    assert ranked[0].score_total > ollama_c.score_total + 15.0

    # 2. 验证晦涩技术腔与 AI 更新日志八股腔被 QualityReviewer 硬拦截
    pack = EvidencePack(
        topic_id=1,
        topic_title="Ollama v0.40.22",
        sources=[{"source_name": "Official", "source_tier": "open_source_release", "source_url": "https://github.com/ollama/ollama", "published_at": "2026-12-12"}],
        verified_claims=[{"claim": "v0.40.22 300GB 512GB 24 hours 10% 5% B300 sm103 Qwen4", "source_name": "Official", "source_url": "https://github.com/ollama/ollama", "evidence_type": "official"}],
        verified_metrics=[],
        is_sufficient=True,
    )
    bad_opening = "这次核心改进做得很准：一方面帮用户省掉重启预热时间，另一方面把硬件胃口推到了 300GB 显存。"
    bad_sections = [
        {
            "heading": "长对话不用重算",
            "paragraphs": [
                "以前卸载模型往往得重新过一遍 prompt。现在 MLX 运行时上线了分页机制，闲置超过 24 小时失效，最多占 10% 空间且留出 5% 容量。" + "普通人根本看不明白这些底层词是什么意思。" * 4,
                "新版本支持多模态 MoE 模型，命令行也有针对性调整。几个毛病被顺手补齐，Go SDK 与 Windows CUDA 的底层依赖也同步拉齐。" + "这种更新日志堆砌完全不像公众号文章。" * 4,
            ],
            "image_slot_ids": ["img_1"],
        }
    ]
    bad_conc = "日常跑本地模型的开发者可以直接升级，300GB 大模型推荐 512GB 电脑。"
    bad_md = serialize_body_markdown(bad_opening, bad_sections, bad_conc)
    bad_draft = ArticleDraft(
        title="Ollama更新机制与300GB门槛",
        digest="技术更新摘要。",
        opening=bad_opening,
        sections=bad_sections,
        conclusion=bad_conc,
        body_markdown=bad_md,
        char_count=count_chinese_body_chars(bad_md),
    )
    rep = qa.review_text_only("run-jargon-gate", bad_draft, pack)
    assert rep.passed is False
    failures_txt = " | ".join(rep.hard_failures)
    assert "看不懂的技术黑话" in failures_txt
    assert "一方面…另一方面…" in failures_txt
    assert "AI 套话/翻译腔" in failures_txt

    # 3. 验证新版排版彻底去除“每日一题”与“早茶结论”八股框
    fmt = WeChatFormatter(cfg)
    rendered_html = fmt.render(bad_draft, [], pack)
    assert "早茶结论" not in rendered_html
    assert "每日一题" not in rendered_html


def test_click_title_scorer_and_reader_benefit_contrast_gate(tmp_path: Path) -> None:
    """
    验证：
    1. 标题竞争直接淘汰“ChatGPT大升级：…”平庸通稿腔，选出带看客职场痛点解脱与点击欲望的好标题；
    2. 正文若不写对看客的实际好处、无工作/生活场景或无“以前 vs 现在”对比，直接被 QualityReviewer 拦截打回。
    """
    from zaocha2.editor import ChiefEditor
    from zaocha2.publish_existing import serialize_body_markdown

    cfg = AppConfig.load(data_dir=tmp_path)
    db = Database(cfg.db_path)
    comp = ComplianceEngine(cfg, db)
    llm = GeminiClient(cfg, db, allow_paid_calls=False)
    editor = ChiefEditor(cfg, comp, llm)
    qa = QualityReviewer(cfg, comp)

    selected, _backups, evaluated = editor.score_and_select_titles(
        "run-click-title",
        [
            {"title": "ChatGPT大升级：能直接听懂视频里的微弱声音", "style": "场景痛点"},
            {"title": "OpenAI推出新旗舰GPT-6.3 Astra模型", "style": "行业变局"},
            {"title": "1小时会议录像不用硬啃了，ChatGPT连谁在敷衍都能听出来", "style": "场景痛点"},
            {"title": "不加一分钱额度直接翻3倍，ChatGPT替打工人省下大半天活", "style": "利益效率直击"},
        ],
    )
    pr_cand = next(c for c in evaluated if "大升级：" in c.title)
    assert pr_cand.passed_compliance is False
    assert selected in (
        "1小时会议录像不用硬啃了，ChatGPT连谁在敷衍都能听出来",
        "不加一分钱额度直接翻3倍，ChatGPT替打工人省下大半天活",
    )

    pack = EvidencePack(
        topic_id=1,
        topic_title="GPT-6.3 Astra",
        sources=[{"source_name": "OpenAI", "source_tier": "primary_official", "source_url": "https://openai.com/x", "published_at": "2026-12-12"}],
        verified_claims=[{"claim": "1 hour video and 3x quota", "source_name": "OpenAI", "source_url": "https://openai.com/x", "evidence_type": "official"}],
        verified_metrics=[],
        is_sufficient=True,
    )
    # 构造一篇只讲网球轨迹、没有生活工作好处也无前后对比的平淡稿件
    no_benefit_sections = [
        {
            "heading": "识别网球飞行弧线",
            "paragraphs": [
                "这段演示测试了一颗网球在球场空中的飞行弧线，通过球拍击球的声音配合画面计算落点轨迹。" * 6,
                "模型能够把声音波形和画面帧结合起来分析体育运动里的物理抛物线规律。" * 6,
            ],
            "image_slot_ids": ["img_1"],
        }
    ]
    nb_md = serialize_body_markdown(
        "新模型可以识别体育测试里的网球击球声。",
        no_benefit_sections,
        "这项声音画面识别技术已经对外展示。",
    )
    nb_draft = ArticleDraft(
        title="ChatGPT大升级：能直接听懂视频里的微弱声音",
        digest="网球轨迹识别。",
        opening="新模型可以识别体育测试里的网球击球声。",
        sections=no_benefit_sections,
        conclusion="这项声音画面识别技术已经对外展示。",
        body_markdown=nb_md,
        char_count=count_chinese_body_chars(nb_md),
    )
    rep = qa.review_text_only("run-no-benefit", nb_draft, pack)
    assert rep.passed is False
    jf = " | ".join(rep.hard_failures)
    assert "标题缺乏点击欲" in jf
    assert "对看客的实际好处" in jf
    assert "对比" in jf



