"""「热乎的AI早茶」V3.0 通用内容创作规范多类型历史选题回归测试。

验证覆盖：
1. 六大新闻类型自动识别（新模型发布 / 产品更新 / 行业新闻 / 技术突破 / 开源项目 / 应用案例）及每日 3+3 合集遴选；
2. V3.0 100 分制 8 大项质量审核、85 分入库门槛与全部一票否决项；
3. V3.0 视觉与移动端排版规范（禁止图片内重复角标、保留 GB 45438-2025 隐式元数据、支持适量重点加粗、无个人观察栏目）；
4. 多种不同类型历史选题的端到端完整流水线回归（含 30 天去重与禁止自动发布校验）。
"""

from __future__ import annotations

import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PIL import Image, ImageDraw

from zaocha2.collector import RawItem
from zaocha2.compliance import ComplianceEngine
from zaocha2.config import AppConfig
from zaocha2.content_strategy import classify_content_type, select_daily_digest_bundle
from zaocha2.db import Database
from zaocha2.fact_checker import EvidencePack
from zaocha2.formatter import WeChatFormatter
from zaocha2.llm_client import GeminiClient
from zaocha2.pipeline import ProductionPipeline
from zaocha2.publish_existing import serialize_body_markdown
from zaocha2.qa_reviewer import QualityReviewer
from zaocha2.topic_engine import TopicCluster
from zaocha2.visual_gen import VisualAsset, VisualProducer
from zaocha2.writer import ArticleDraft, count_chinese_body_chars


def _make_sample_png(seed: int, w: int = 1024, h: int = 768) -> bytes:
    im = Image.new("RGB", (w, h), (242, 245, 248))
    draw = ImageDraw.Draw(im)
    for x in range(0, w, 64):
        c = ((seed * 37 + x) % 210, (seed * 73 + x // 2) % 190, (seed * 19 + 110) % 230)
        draw.rectangle([x, (seed * 40 + x // 3) % (h // 2), min(x + 42, w - 1), h - 40], fill=c)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    im.close()
    return buf.getvalue()


def _cluster_of(
    title: str,
    summary: str,
    url: str,
    *,
    tier: str = "primary_official",
    category: str = "product_release",
    score: float = 85.0,
) -> TopicCluster:
    now = datetime(2026, 12, 13, 0, 0, tzinfo=timezone.utc).isoformat()
    it = RawItem(
        source_name="Official",
        source_tier=tier,
        source_url=url,
        title=title,
        summary=summary,
        published_at=now,
        fetched_at=now,
        content_hash=title[:12],
        category=category,
    )
    return TopicCluster(
        cluster_id=1,
        cluster_title=title,
        entity_fingerprint=title.lower()[:20],
        items=[it],
        score_total=score,
        score_breakdown={},
    )


def test_v3_six_content_types_and_daily_3_plus_3_bundle(tmp_path: Path) -> None:
    cfg = AppConfig.load(data_dir=tmp_path)

    cases = [
        (
            "model_release",
            _cluster_of(
                "Introducing GPT-6.3 Astra",
                "We are introducing GPT-6.3 Astra, our new flagship model with native audio-video understanding.",
                "https://openai.com/index/introducing-gpt-6-3-astra",
            ),
        ),
        (
            "product_update",
            _cluster_of(
                "Claude Code Release v2.1.346",
                "New features: resume failed workflows and macOS sandbox repository support.",
                "https://github.com/anthropics/claude-code/releases/tag/v2.1.346",
                tier="open_source_release",
                category="coding_tool",
            ),
        ),
        (
            "tech_breakthrough",
            _cluster_of(
                "AlphaFold Kinome: Mapping the internal wiring of the cell",
                "DeepMind reports a scientific breakthrough in predicting human protein kinase structures.",
                "https://deepmind.google/blog/alphafold-kinome/",
                category="research",
            ),
        ),
        (
            "open_source_project",
            _cluster_of(
                "vLLM open-source inference engine adds FP8 KV-cache support",
                "Apache-2.0 open source framework improves long-context serving throughput.",
                "https://github.com/vllm-project/vllm/releases/tag/v0.10.0",
                tier="open_source_release",
                category="local_inference",
            ),
        ),
        (
            "application_case",
            _cluster_of(
                "How Mozilla used GPT-6 Cyber to find 146 Firefox bugs",
                "Mozilla deployed GPT-6 Cyber in production security triage and identified 146 vulnerabilities.",
                "https://openai.com/index/mozilla-firefox-case-study",
                category="hands_on_review",
            ),
        ),
        (
            "industry_news",
            _cluster_of(
                "Anthropic and AWS expand multi-year compute partnership",
                "The two companies announced expanded cloud availability for enterprise teams.",
                "https://anthropic.com/news/aws-partnership",
                category="industry",
            ),
        ),
    ]

    for expected_type, cluster in cases:
        strat = classify_content_type(cluster, cfg)
        assert strat.content_type == expected_type, f"{cluster.cluster_title} -> got {strat.content_type}"

    # 验证每日 3 个热门开源模型 + 3 条 AI 行业动态合集遴选（并自动排除 DUPLICATE_BLOCKED）
    dup_model = _cluster_of(
        "Qwen/Qwen4-35B-A3B",
        "Open weights model on Hugging Face",
        "https://huggingface.co/Qwen/Qwen4-35B-A3B",
        tier="open_source_release",
        category="open_source_model",
    )
    dup_model.dedup_status = "DUPLICATE_BLOCKED"

    pool = [
        dup_model,
        _cluster_of("DeepSeek-V4", "Open weights model", "https://huggingface.co/deepseek-ai/DeepSeek-V4", tier="open_source_release", category="open_source_model"),
        _cluster_of("Ideogram-4.6-dev", "Open weights image model", "https://huggingface.co/ideogram-ai/Ideogram-4.6-dev", tier="open_source_release", category="open_source_model"),
        _cluster_of("LTX-2.5", "Open weights video model", "https://huggingface.co/Lightricks/LTX-2.5", tier="open_source_release", category="open_source_model"),
        _cluster_of("OpenAI expands Tokyo office", "Industry expansion update", "https://openai.com/index/tokyo", category="industry"),
        _cluster_of("DeepMind AlphaFold Kinome", "Scientific breakthrough in biology", "https://deepmind.google/blog/kinome", category="research"),
        _cluster_of("Mozilla Firefox GPT-6 security case", "How Mozilla found 146 bugs", "https://openai.com/index/mozilla", category="hands_on_review"),
    ]
    bundle = select_daily_digest_bundle(pool, open_source_quota=3, industry_news_quota=3)
    assert len(bundle["open_source_models"]) == 3
    assert len(bundle["industry_news"]) == 3
    assert all(c.dedup_status != "DUPLICATE_BLOCKED" for c in bundle["open_source_models"])


def test_v3_100pt_rubric_veto_gates_and_clean_layout(tmp_path: Path) -> None:
    cfg = AppConfig.load(data_dir=tmp_path)
    db = Database(cfg.db_path)
    comp = ComplianceEngine(cfg, db)
    qa = QualityReviewer(cfg, comp)

    now_iso = datetime.now(timezone.utc).isoformat()
    pack = EvidencePack(
        topic_id=1,
        topic_title="AlphaFold Kinome",
        sources=[{"source_name": "Google DeepMind", "source_tier": "primary_official", "source_url": "https://deepmind.google/blog/alphafold-kinome/", "published_at": now_iso}],
        verified_claims=[
            {
                "claim": "Google DeepMind published AlphaFold Kinome mapping 500 human protein kinases with 92.4% structural accuracy and open weights for academic research.",
                "source_name": "Google DeepMind",
                "source_url": "https://deepmind.google/blog/alphafold-kinome/",
                "evidence_type": "fetched_official_verbatim_excerpt",
            }
        ],
        verified_metrics=[],
        is_sufficient=True,
    )

    # 1. 正向：专业科技媒体文风（保留合理技术术语 + 重点加粗 + 无个人观察栏目）须达到 >= 85 分通过
    good_opening = "Google DeepMind 正式公开 AlphaFold Kinome，首次系统绘制了人类 500 种蛋白激酶的动态构象图谱，结构预测准确率达到 92.4%。"
    good_sections = [
        {
            "heading": "从静态结构走向动态构象预测",
            "paragraphs": [
                "蛋白激酶（负责调控细胞内信号传递的关键酶类）长期是抗肿瘤与免疫药物研发的核心靶点。此前版本主要预测单一静态构象，难以完整呈现药物结合时的状态切换。",
                "AlphaFold Kinome 通过引入多状态构象采样机制，能够在**不依赖昂贵冷冻电镜实验**的前提下输出多个活性与非活性状态的结构分布，帮助科研团队更快筛查候选分子。"
            ],
            "image_slot_ids": ["img_1"],
        },
        {
            "heading": "开放范围与实验验证边界",
            "paragraphs": [
                "按照官方技术报告，本次公布的模型权重与预测图谱面向学术研究开放，覆盖 500 种人类激酶家族成员。在内部测试集上，关键结合口袋的预测准确率达到 92.4%。",
                "研究团队同时明确指出，**算法预测结果仍需通过湿实验验证**，不能直接替代临床前药理测试，但可将前期靶点筛选周期显著缩短。"
            ],
            "image_slot_ids": ["img_2"],
        },
        {
            "heading": "对药物筛选管线的实际意义",
            "paragraphs": [
                "对于计算化学与结构生物学团队而言，动态构象数据集的开放降低了跨实验室重复建模的门槛，使研究人员能够直接在统一基准上对比候选化合物的结合偏好。",
                "接下来，学术界仍需在更多临床相关突变体上检验预测泛化能力，并将构象预测结果与分子动力学模拟和真实生化测定结合起来，逐步完善靶点发现流程。"
            ],
            "image_slot_ids": ["img_3"],
        },
    ]
    good_conc = "AlphaFold Kinome 的完整论文与模型预测数据已上线 Google DeepMind 官方研究页面，科研人员可直接按许可协议检索下载。"
    good_md = serialize_body_markdown(good_opening, good_sections, good_conc)
    good_draft = ArticleDraft(
        title="DeepMind发布AlphaFold Kinome，绘制500种人类激酶动态图谱",
        digest="DeepMind公开AlphaFold Kinome，覆盖500种人类激酶，结构准确率92.4%。",
        opening=good_opening,
        sections=good_sections,
        conclusion=good_conc,
        body_markdown=good_md,
        char_count=count_chinese_body_chars(good_md),
    )

    rep_ok = qa.review_text_only("run-v3-good", good_draft, pack)
    assert rep_ok.passed is True, f"Expected pass, got failures={rep_ok.hard_failures}, score={rep_ok.score}"
    assert rep_ok.score >= 85.0
    assert len(rep_ok.rubric_breakdown) == 8
    assert sum(rep_ok.rubric_breakdown.values()) == rep_ok.score

    # 2. 验证 V3.0 排版：支持安全 <strong> 加粗、不重复显示与标题相同图注、不输出个人栏目框
    fmt = WeChatFormatter(cfg)
    html_out = fmt.render(good_draft, [], pack)
    assert "<strong " in html_out and "不依赖昂贵冷冻电镜实验</strong>" in html_out
    assert "早茶结论" not in html_out
    assert "小编手记" not in html_out

    # 3. 验证 V3.0 一票否决项：虚构来源 / 未经证实的绝对化宣传 / 模板化开篇 / 个人观察栏目
    empty_pack = EvidencePack(topic_id=2, topic_title="Fake", sources=[], verified_claims=[], verified_metrics=[], is_sufficient=False)
    rep_no_src = qa.review_text_only("run-v3-nosrc", good_draft, empty_pack)
    assert rep_no_src.passed is False
    assert any("虚构信息来源" in v for v in rep_no_src.veto_failures)

    bad_abs_draft = ArticleDraft(
        title="DeepMind发布史上最强模型，全面碾压所有对手",
        digest="夸张标题测试。",
        opening="你是不是还在为科研实验发愁？DeepMind 刚发布的 AlphaFold Kinome 简直炸裂，开启全新篇章。",
        sections=[
            {
                "heading": "小编手记：零成本使用不是梦",
                "paragraphs": [
                    "这款开源模型零成本使用，在 500 种人类激酶测试里直接干翻所有同行，准确率达到 92.4%。" * 2
                ],
                "image_slot_ids": ["img_1"],
            }
        ],
        conclusion="欢迎关注我们，一起迎来无限可能。",
        body_markdown="你是不是还在为科研实验发愁？AlphaFold Kinome 炸裂，开启全新篇章。小编手记：零成本使用，干翻同行，500 种激酶 92.4%。",
        char_count=500,
    )
    rep_veto = qa.review_text_only("run-v3-veto", bad_abs_draft, pack)
    assert rep_veto.passed is False
    assert any("未经证实的绝对化宣传结论" in v for v in rep_veto.veto_failures)
    assert any("模板化禁用表达" in f for f in rep_veto.hard_failures)
    assert any("个人IP或固定点评栏目" in f for f in rep_veto.hard_failures)

    # 4. 验证 VisualProducer 不再强制打“AI生成示意”角标，但依然保留 GB 45438-2025 PNG 隐式元数据
    llm = GeminiClient(
        cfg,
        db,
        allow_paid_calls=False,
        mock_image_handler=lambda _s, _p: _make_sample_png(7),
    )
    vp = VisualProducer(cfg, db, llm)
    assert vp.require_explicit_badge is False
    assert vp.badge_text == ""
    run_id = db.get_or_create_run("2026-12-13-img-check")["run_id"]
    assets = vp.generate_assets(
        run_id,
        tmp_path / "imgs",
        [{"slot_id": "img_1", "role": "inline_ai", "caption": "激酶构象变化示意", "prompt_en": "Clean scientific illustration"}],
    )
    assert len(assets) == 1
    assert assets[0].implicit_meta_hash
    with Image.open(assets[0].local_path) as im_chk:
        assert "AI_GENERATED" in im_chk.info.get("AIGC", "")


def test_v3_multi_topic_end_to_end_pipeline_regression(tmp_path: Path) -> None:
    """
    使用 3 类不同题材的历史选题（新模型发布 + 应用案例 + 开源项目）跑通端到端流水线，
    验证 V3.0 规范通用性、85 分以上审核通过、30 天去重与禁止自动发布锁。
    """
    cfg = AppConfig.load(data_dir=tmp_path)
    db = Database(cfg.db_path)
    now = datetime.now(timezone.utc)

    scenarios = [
        (
            "2026-12-13-case-model",
            "model_release",
            [
                {
                    "source_name": "DeepSeek Official",
                    "source_tier": "primary_official",
                    "source_url": "https://deepseek.com/news/v4",
                    "title": "DeepSeek V4 Open-Weight Model Release with 1M Context and 82.4% SWE-bench",
                    "summary": "DeepSeek releases V4 open weights supporting 1M context, 82.4% SWE-bench, and $0.14 per 1M input tokens.",
                    "published_at": (now - timedelta(hours=4)).isoformat(),
                    "category": "open_source_model",
                },
                {
                    "source_name": "Hacker News AI",
                    "source_tier": "community_real_heat",
                    "source_url": "https://news.ycombinator.com/item?id=509001",
                    "title": "DeepSeek V4 open weights benchmark discussion",
                    "summary": "Community confirms 82.4% SWE-bench and $0.14 pricing.",
                    "published_at": (now - timedelta(hours=2)).isoformat(),
                    "category": "hands_on_review",
                    "engagement": {"hn_points": 620, "hn_comments": 210},
                },
            ],
            "DeepSeek发布V4开源模型，1M上下文API压至0.14美元",
            "DeepSeek 正式发布开源权重模型 DeepSeek V4，原生支持 1M 上下文窗口，在 SWE-bench 编程评测中取得 82.4% 的成绩，并将输入 API 定价定为每百万 Token 0.14 美元。",
            [
                {
                    "heading": "长上下文与代码评测表现",
                    "paragraphs": [
                        "根据官方发布信息，DeepSeek V4 将上下文长度扩展至 **1M Token**（即单次可处理超长代码仓库或整本技术文档），并在 SWE-bench 基准中录得 82.4% 解题率。",
                        "在保持较高代码任务准确率的同时，模型针对长序列注意力计算做了架构优化，缓解了超长输入下的显存膨胀问题，使长上下文推理在工程环境中具备更高可用性。"
                    ],
                    "image_slot_ids": ["img_1"],
                },
                {
                    "heading": "API 定价与私有化部署条件",
                    "paragraphs": [
                        "托管接口方面，官方将输入费用定为每百万 Token 0.14 美元，为高频文档检索、跨文件代码审查与自动化测试脚本生成提供了更低门槛的调用选项。",
                        "需要注意的是，开源权重免费下载并不等于零成本运行，私有化部署仍需综合评估多卡显存容量、并发调度开销以及企业内部安全合规维护成本。"
                    ],
                    "image_slot_ids": ["img_2"],
                },
                {
                    "heading": "对开发团队选型的实际参考",
                    "paragraphs": [
                        "从技术报告与社区实测反馈来看，DeepSeek V4 的核心竞争力在于长上下文处理与推理成本之间的平衡，而非单一维度的参数堆砌。",
                        "对已有模型路由体系的研发团队而言，可以先在代码库检索与批量文档解析等非核心链路开展灰度验证，结合真实延迟与错误率再决定是否扩大调用比例。"
                    ],
                    "image_slot_ids": ["img_3"],
                },
            ],
            "DeepSeek V4 模型权重与技术说明已同步上线 DeepSeek 官方发布页，开发者可按需选择官方 API 或本地部署方案。",
        ),
        (
            "2026-12-13-case-app",
            "application_case",
            [
                {
                    "source_name": "OpenAI Official",
                    "source_tier": "primary_official",
                    "source_url": "https://openai.com/index/mozilla-firefox-gpt6",
                    "title": "How Mozilla used GPT-6 Cyber to find 146 Firefox bugs",
                    "summary": "Mozilla integrated GPT-6 Cyber into Firefox security auditing and uncovered 146 confirmed bugs in 30 days.",
                    "published_at": (now - timedelta(hours=5)).isoformat(),
                    "category": "hands_on_review",
                },
                {
                    "source_name": "Hacker News AI",
                    "source_tier": "community_real_heat",
                    "source_url": "https://news.ycombinator.com/item?id=509002",
                    "title": "Mozilla Firefox security team shares GPT-6 Cyber audit results: 146 bugs",
                    "summary": "Discussion on 146 confirmed Firefox vulnerabilities discovered in 30 days.",
                    "published_at": (now - timedelta(hours=3)).isoformat(),
                    "category": "hands_on_review",
                    "engagement": {"hn_points": 540, "hn_comments": 180},
                },
            ],
            "Mozilla披露Firefox安全实战：30天查出146个漏洞",
            "Mozilla 公开了与 OpenAI 的安全审计合作成果：在 30 天测试周期内，安全团队借助 GPT-6 Cyber 在 Firefox 浏览器代码库中定位并确认了 146 个软件漏洞。",
            [
                {
                    "heading": "大型代码库中的自动化漏洞定位",
                    "paragraphs": [
                        "浏览器内核代码体量庞大，人工逐模块排查内存安全与边界条件耗时极长。Mozilla 将 GPT-6 Cyber 接入静态分析与代码审查流程，用于筛选高风险代码路径。",
                        "在 30 天的实际运行中，系统协助安全工程师发现并复现了 **146 个经确认的漏洞**，覆盖解析器与内存管理等多个核心子系统，显著提升了高危隐患的初筛效率。"
                    ],
                    "image_slot_ids": ["img_1"],
                },
                {
                    "heading": "人机协同边界与复现流程",
                    "paragraphs": [
                        "Mozilla 团队在公开说明中强调，模型输出并非直接等价于最终补丁，所有疑似问题均需经过自动化测试用例与安全工程师的人工复核，以排除误报并验证修复效果。",
                        "这一案例展示了专用安全模型在成熟开源软件维护中的可行路径，也说明高质量的测试基准和复现环境，仍然是 AI 安全审计发挥价值的前提条件。"
                    ],
                    "image_slot_ids": ["img_2"],
                },
                {
                    "heading": "对开源基础设施维护的启示",
                    "paragraphs": [
                        "相较于传统规则扫描工具，大语言模型更擅长理解跨函数调用逻辑和隐蔽状态转换，能够在既有模糊测试之外补足语义层面的缺陷发现能力。",
                        "对于维护大型基础软件的工程团队，将安全模型作为持续集成流程中的辅助审查节点，与人工评审形成互补，正在成为更务实的落地方向。"
                    ],
                    "image_slot_ids": ["img_3"],
                },
            ],
            "本次安全审计的完整技术细节与漏洞修复记录已发布于 OpenAI 与 Mozilla 官方说明页面。",
        ),
        (
            "2026-12-13-case-oss",
            "open_source_project",
            [
                {
                    "source_name": "GitHub Official",
                    "source_tier": "open_source_release",
                    "source_url": "https://github.com/vllm-project/vllm/releases/tag/v1.0.0",
                    "title": "vLLM 1.0 Open-Source Release: Inference Engine Cuts GPU Memory by 42% for Qwen and DeepSeek",
                    "summary": "GitHub repository vllm-project/vllm released v1.0.0 with FP8 KV cache reducing GPU memory footprint by 42% and doubling throughput.",
                    "published_at": (now - timedelta(hours=3)).isoformat(),
                    "category": "open_source_model",
                    "engagement": {"github_stars": 52000},
                },
                {
                    "source_name": "Hacker News AI",
                    "source_tier": "community_real_heat",
                    "source_url": "https://news.ycombinator.com/item?id=509003",
                    "title": "vLLM 1.0 FP8 KV cache benchmark discussion on GitHub",
                    "summary": "Developers test 42% KV cache memory reduction on NVIDIA GPUs.",
                    "published_at": (now - timedelta(hours=1)).isoformat(),
                    "category": "hands_on_review",
                    "engagement": {"hn_points": 610, "hn_comments": 205},
                },
            ],
            "开源推理引擎vLLM发布1.0，FP8缓存省42%显存",
            "开源大模型推理项目 vLLM 在 GitHub 发布 1.0 正式版，引入 FP8 KV 缓存压缩特性，可将长上下文推理阶段的显存占用降低 42%。",
            [
                {
                    "heading": "项目定位与核心更新内容",
                    "paragraphs": [
                        "vLLM 是目前开源社区广泛使用的高吞吐大模型推理服务引擎，核心解决多并发请求下的显存碎片与吞吐瓶颈。本次 1.0 版本重点优化了 **FP8 KV 缓存**（用于保存推理中间状态的低精度缓存机制）。",
                        "根据官方发布说明，在开启 FP8 缓存后，长文本并发场景下的显存开销下降约 42%，使相同规格的显卡集群能够承载更高并发请求或更长上下文窗口。"
                    ],
                    "image_slot_ids": ["img_1"],
                },
                {
                    "heading": "适用条件与部署注意事项",
                    "paragraphs": [
                        "从项目文档看，FP8 KV 缓存的完整加速收益依赖支持原生 FP8 计算的硬件架构，在较旧型号显卡上需要回退至兼容路径，实际吞吐表现会因硬件与模型规模而异。",
                        "此外，低精度缓存在极端长上下文检索任务中可能带来细微精度波动，开发团队在生产环境切换前仍需结合自身业务样本完成回归校验。"
                    ],
                    "image_slot_ids": ["img_2"],
                },
                {
                    "heading": "开源推理生态的演进趋势",
                    "paragraphs": [
                        "随着开源大模型上下文长度普遍迈向数十万甚至百万级，推理阶段的显存效率已经成为比单纯算力更直接的成本瓶颈。",
                        "vLLM 通过持续更新内存管理与低精度缓存特性，正在进一步降低中小团队自建推理服务的硬件门槛，也让开源模型在生产环境中的运维更具性价比。"
                    ],
                    "image_slot_ids": ["img_3"],
                },
            ],
            "vLLM 1.0 的完整更新日志、配置参数与源码均已公开于 GitHub 官方仓库 vllm-project/vllm。",
        ),
    ]

    for run_date, expected_ctype, items, title, opening, sections, conclusion in scenarios:
        def _make_mock(t=title, op=opening, secs=sections, conc=conclusion):
            def _handler(stage: str, _prompt: str, _tier: str) -> str:
                if stage == "editor_plan":
                    return json.dumps(
                        {
                            "candidate_titles": [
                                {"title": t, "style": "成果型"},
                                {"title": f"{t[:14]}背后有哪些技术细节？", "style": "悬念型"},
                            ],
                            "best_click_title": t,
                            "angle": "客观拆解一手发布数据与工程落地边界。",
                            "visual_theme": "editorial_clean_tech",
                            "opening_hook": op,
                            "sections": [
                                {"heading": s["heading"], "key_point": s["heading"], "image_slot_id": s["image_slot_ids"][0]}
                                for s in secs
                            ],
                            "takeaway": conc,
                            "reuse_source_images": [],
                            "chart_specs": [],
                            "visual_prompts": [
                                {"slot_id": "cover", "role": "cover", "caption": "", "prompt_en": "Editorial cover artwork"},
                                {"slot_id": "img_1", "role": "inline_ai", "caption": "核心技术机制图解", "prompt_en": "Architectural diagram illustration 1"},
                                {"slot_id": "img_2", "role": "inline_ai", "caption": "评测与验证流程示意", "prompt_en": "Distinct technical editorial illustration 2"},
                                {"slot_id": "img_3", "role": "inline_ai", "caption": "部署与协同边界示意", "prompt_en": "Distinct technical editorial illustration 3"},
                            ],
                        },
                        ensure_ascii=False,
                    )
                if stage == "proofread_verify":
                    return json.dumps({"skipped_in_mock": True})
                return json.dumps(
                    {
                        "digest": t[:36],
                        "opening": op,
                        "sections": secs,
                        "conclusion": conc,
                    },
                    ensure_ascii=False,
                )
            return _handler

        llm = GeminiClient(
            cfg,
            db,
            allow_paid_calls=False,
            mock_text_handler=_make_mock(),
            mock_image_handler=lambda s, _p: _make_sample_png(abs(hash(s)) % 97 + 1),
        )
        pipe = ProductionPipeline(cfg, db, llm, allow_live_upload=False, notify_dry_run=True)
        outcome = pipe.run(run_date=run_date, now_utc=now, run_env="test", offline_items=items)

        assert outcome.status == "DRY_RUN_PASSED", f"{run_date} failed: {outcome}"
        assert outcome.qa_score >= 85.0
        dr = json.loads((tmp_path / "runs" / outcome.run_id / "delivery_report.json").read_text(encoding="utf-8"))
        assert dr["spec_version"] == "3.0"
        assert dr["content_type"] == expected_ctype
        assert dr["qa_veto_failures"] == []
        assert sum(dr["qa_rubric_breakdown"].values()) >= 85.0


def test_pushplus_priority_stage_push_and_secret_masking(tmp_path: Path, monkeypatch) -> None:
    """验证 PushPlus 秒级微信推送优先于 OpenClaw、支持分阶段进度推送且 Token 严格脱敏。"""
    import httpx
    from zaocha2.config import SecretMaskingFilter
    from zaocha2.notifier import OpenClawNotifier

    fake_tok = "fake_pushplus_token_9876543210abcdef"
    monkeypatch.setenv("PUSHPLUS_TOKEN", fake_tok)
    cfg = AppConfig.load(data_dir=tmp_path)
    assert cfg.secrets.pushplus_token == fake_tok
    assert fake_tok in cfg.secrets.non_empty_values()

    filt = SecretMaskingFilter(extra_secrets=cfg.secrets.non_empty_values())
    assert fake_tok not in filt._mask(f"sending with {fake_tok}")

    sent_payloads: list[dict] = []

    class _FakeResp:
        status_code = 200
        def raise_for_status(self) -> None:
            return None
        def json(self) -> dict:
            return {"code": 200, "msg": "请求成功"}

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def post(self, url: str, json: dict):
            sent_payloads.append({"url": url, "json": json})
            return _FakeResp()

    monkeypatch.setattr(httpx, "Client", _FakeClient)

    notifier = OpenClawNotifier(cfg, dry_run=False)
    r_stage = notifier.send_stage_update("[1/4] 选题锁定", "### 进度 1/4")
    assert r_stage.sent is True and r_stage.channel == "pushplus"

    r_final = notifier.send("☕【热乎的AI早茶】草稿已入库\n主标题：测试标题")
    assert r_final.sent is True and r_final.channel == "pushplus"
    assert len(sent_payloads) == 2
    assert sent_payloads[0]["url"] == "https://www.pushplus.plus/send"
    assert sent_payloads[0]["json"]["template"] == "markdown"
    assert sent_payloads[1]["json"]["template"] == "txt"

    # 验证 Server酱（Turbo 与 SC3）优先级高于 PushPlus 且 SendKey 严格脱敏
    sc_calls: list[dict] = []

    class _FakeSCResp:
        status_code = 200
        def raise_for_status(self) -> None:
            return None
        def json(self) -> dict:
            return {"code": 0, "message": "success"}

    class _FakeSCClient:
        def __init__(self, *args, **kwargs):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def post(self, url: str, data: dict | None = None, json: dict | None = None):
            sc_calls.append({"url": url, "data": data, "json": json})
            return _FakeSCResp()

    monkeypatch.setattr(httpx, "Client", _FakeSCClient)
    fake_sc_key = "SCT999888testsendkey"
    monkeypatch.setenv("SERVERCHAN_SENDKEY", fake_sc_key)
    cfg2 = AppConfig.load(data_dir=tmp_path)
    assert fake_sc_key in cfg2.secrets.non_empty_values()
    filt2 = SecretMaskingFilter(extra_secrets=cfg2.secrets.non_empty_values())
    assert fake_sc_key not in filt2._mask(f"url={fake_sc_key}")

    notifier2 = OpenClawNotifier(cfg2, dry_run=False)
    r_sc = notifier2.send_stage_update("[1/4] 选题锁定", "### 进度 1/4")
    assert r_sc.sent is True and r_sc.channel == "serverchan"
    assert sc_calls[0]["url"] == f"https://sctapi.ftqq.com/{fake_sc_key}.send"

    # 验证 Server酱³ (sctp{uid}t...) 路由
    fake_sc3_key = "sctp12345tABCDE"
    monkeypatch.setenv("SERVERCHAN_SENDKEY", fake_sc3_key)
    cfg3 = AppConfig.load(data_dir=tmp_path)
    r_sc3 = OpenClawNotifier(cfg3, dry_run=False).send("☕【热乎的AI早茶】草稿已入库")
    assert r_sc3.sent is True and r_sc3.channel == "serverchan"
    assert sc_calls[1]["url"] == f"https://12345.push.ft07.com/send/{fake_sc3_key}.send"


def test_30d_dedup_blocks_same_model_or_url_even_when_diluted_by_cluster(tmp_path: Path) -> None:
    """复现 12-13 与 12-15 重复报道 Qwen4-35B-A3B 的缺陷，验证同模型标识与同信源 URL 必须被 30 天去重拦截。"""
    from zaocha2.collector import RawItem
    from zaocha2.topic_engine import TopicEngine

    cfg = AppConfig.load(data_dir=tmp_path)
    db = Database(cfg.db_path)
    now = datetime.now(timezone.utc)

    # 模拟 12-13 已发布 Qwen4-35B-A3B（中文标题 + 仅 3 个实体）
    db.record_published_topic(
        topic_hash="old_qwen4_hash",
        entity_fingerprint="hugging face,qwen,qwen4",
        title="Qwen4-35B-A3B开源：百万上下文与低显存部署",
        key_facts=[
            "URL:https://huggingface.co/Qwen/Qwen4-35B-A3B",
            "Qwen4-35B-A3B supports 1M context and 3B active parameters.",
        ],
        draft_media_id="draft_dec13",
        run_env="prod",
    )

    engine = TopicEngine(cfg, db)
    # 模拟 12-15 同一个 Hugging Face 模型页与 Ollama 混聚，稀释了 entity_fingerprint
    status, reason = engine._check_30d_dedup(
        title="Hugging Face Trending Open Model: Qwen/Qwen4-35B-A3B",
        entity_fingerprint="hugging face,llama-server,llama.cpp,ollama,qwen,qwen moe",
        combined_text="Qwen/Qwen4-35B-A3B trending on Hugging Face alongside Ollama v0.40.23-rc0.",
        recent_topics=db.get_recent_published_topics(days=30, run_env="prod"),
        source_urls=[
            "https://huggingface.co/Qwen/Qwen4-35B-A3B",
            "https://github.com/ollama/ollama/releases/tag/v0.40.23-rc0",
        ],
    )
    assert status == "DUPLICATE_BLOCKED", f"Expected DUPLICATE_BLOCKED, got {status}: {reason}"

    # 即使旧记录里没有存 URL（兼容历史老记录），仅靠模型标识 Qwen4-35B-A3B 也必须精准拦截
    status_no_url, reason_no_url = engine._check_30d_dedup(
        title="Hugging Face Trending Open Model: Qwen/Qwen4-35B-A3B",
        entity_fingerprint="hugging face,llama-server,llama.cpp,ollama,qwen,qwen moe",
        combined_text="Qwen4-35B-A3B model weights and Ollama release.",
        recent_topics=[
            {
                "entity_fingerprint": "hugging face,qwen,qwen4",
                "title": "Qwen4-35B-A3B开源：百万上下文与低显存部署",
                "key_facts_json": '["Qwen4-35B-A3B open weights"]',
            }
        ],
        source_urls=["https://example.com/qwen4-mirror"],
    )
    assert status_no_url == "DUPLICATE_BLOCKED", f"Expected DUPLICATE_BLOCKED, got {status_no_url}: {reason_no_url}"


def test_source_images_reject_related_article_cards_and_blank_gradients(tmp_path: Path) -> None:
    """复现 2026-12-16 OpenAI 文章串入“Keep reading”纯色渐变推荐卡片图的缺陷，验证三层过滤生效。"""
    import io
    from bs4 import BeautifulSoup
    from PIL import Image, ImageDraw
    from zaocha2.source_images import (
        download_and_validate_source_images,
        extract_raw_image_candidates_from_soup,
    )

    html = """
    <html><body><main>
      <figure><img src="https://cdn.example.com/DWMP-01-diagram.png" alt="Role comparison diagram" /></figure>
      <section class="related-articles">
        <a href="/index/other-article">
          <img src="https://cdn.example.com/reconstructing-molecular-structures-cover.png" alt="Reconstructing molecular structures — Cover" />
        </a>
      </section>
      <a href="/index/another-article">
        <img src="https://cdn.example.com/some-card.png" alt="Another unrelated post" />
      </a>
      <img src="https://cdn.example.com/joint-statement-cover.png" alt="Joint statement — Cover" />
    </main></body></html>
    """
    soup = BeautifulSoup(html, "lxml")
    cands = extract_raw_image_candidates_from_soup(
        soup, "https://openai.com/index/dynamic-weird-machine-programming", "OpenAI News"
    )
    urls = [c["image_url"] for c in cands]
    assert urls == ["https://cdn.example.com/DWMP-01-diagram.png"]

    # 验证纯渐变底图被边缘细节滤波器拦截，而含真实线条/文字的架构图正常通过
    grad_im = Image.new("RGB", (800, 800))
    px = grad_im.load()
    for y in range(800):
        for x in range(800):
            px[x, y] = (140 + x // 10, 100 + y // 12, 230)
    buf_grad = io.BytesIO()
    grad_im.save(buf_grad, format="PNG")

    diag_im = Image.new("RGB", (900, 600), (248, 250, 252))
    draw = ImageDraw.Draw(diag_im)
    for i in range(6):
        draw.rectangle([40 + i * 130, 80, 140 + i * 130, 500], fill=(30 + i * 25, 90, 180), outline=(10, 20, 40), width=4)
        draw.line([40, 120 + i * 65, 860, 120 + i * 65], fill=(220, 60, 40), width=3)
    buf_diag = io.BytesIO()
    diag_im.save(buf_diag, format="PNG")

    fake_files = {
        "https://cdn.example.com/blank-gradient.png": buf_grad.getvalue(),
        "https://cdn.example.com/DWMP-01-diagram.png": buf_diag.getvalue(),
    }
    validated = download_and_validate_source_images(
        [
            {"image_url": "https://cdn.example.com/blank-gradient.png", "source_url": "https://openai.com/x", "source_name": "OpenAI News", "alt": "gradient", "context": "", "is_og_hero": False},
            {"image_url": "https://cdn.example.com/DWMP-01-diagram.png", "source_url": "https://openai.com/x", "source_name": "OpenAI News", "alt": "diagram", "context": "", "is_og_hero": False},
        ],
        tmp_path / "img_filter",
        http_fetcher=lambda u: fake_files.get(u),
    )
    assert len(validated) == 1
    assert validated[0]["image_url"] == "https://cdn.example.com/DWMP-01-diagram.png"



