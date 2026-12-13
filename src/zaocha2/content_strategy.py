"""V3.0 通用内容策略引擎：六大新闻类型自动识别、差异化叙事/视觉策略及每日3+3资讯合集编排。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from zaocha2.config import AppConfig
from zaocha2.topic_engine import TopicCluster


@dataclass(frozen=True)
class ContentStrategy:
    content_type: str       # model_release | product_update | industry_news | tech_breakthrough | open_source_project | application_case
    label: str
    focus: str
    visual_guidance: str
    structure_hint: str
    ending_hint: str


DEFAULT_STRATEGIES: dict[str, ContentStrategy] = {
    "model_release": ContentStrategy(
        content_type="model_release",
        label="新模型发布",
        focus="重点介绍模型核心能力、技术架构特点、关键基准数据与测试条件、部署条件及实际应用价值",
        visual_guidance="优先复用官方发布视觉、真实基准对比图表或模型能力概念图；禁止发光芯片、机器人或重复办公场景",
        structure_hint="自主安排 2～4 个贴合信息密度的自然小节（如核心能力与定位、技术架构与性能数据、部署门槛与适用范围），避免机械套用统一模板",
        ending_hint="自然收尾，可客观列出官方模型名称、模型卡或 API 文档入口，不写空洞展望",
    ),
    "product_update": ContentStrategy(
        content_type="product_update",
        label="产品更新",
        focus="重点介绍新增核心功能、版本关键变化、适用边界及实际使用价值",
        visual_guidance="优先复用官方产品界面截图或功能展示原图；禁止AI伪造软件UI界面，补充插图需体现具体产品功能差异",
        structure_hint="按功能优先级组织 2～3 个清晰小节，先交代最值得关注的更新变化，再讲适用版本、限制条件与实际价值",
        ending_hint="自然结束，可说明当前开放范围、版本要求或官方更新页面，不写成客服提示",
    ),
    "industry_news": ContentStrategy(
        content_type="industry_news",
        label="行业新闻",
        focus="重点介绍事件本身关键事实、发生背景、各方动作及可能产生的行业影响",
        visual_guidance="围绕新闻主体、企业、硬件设备或行业格局变化配图；严禁使用AI生成图片冒充真实新闻现场",
        structure_hint="采用新闻倒金字塔结构：开篇直给事件事实，随后交代来龙去脉与核心细节，最后自然融入客观行业影响分析（不设独立点评栏目）",
        ending_hint="依据事实自然收束，不做空洞价值升华或情绪化预测",
    ),
    "tech_breakthrough": ContentStrategy(
        content_type="tech_breakthrough",
        label="技术突破",
        focus="重点介绍要解决的核心技术瓶颈、实现方法与突破成果、实验边界及技术意义",
        visual_guidance="优先使用基于真实实验数据绘制的图表，或清晰表达技术原理与成果的建筑/结构类创意插图，避免泛科技背景",
        structure_hint="按『技术痛点与背景 -> 核心方法创新 -> 真实实验结果与边界』自然展开，保留有价值的技术参数并用简短自然语言解释首次出现的术语",
        ending_hint="自然交代技术局限性或论文/技术报告来源，不将理论性能等同于实际部署性能",
    ),
    "open_source_project": ContentStrategy(
        content_type="open_source_project",
        label="开源项目",
        focus="重点介绍项目核心用途、与现有方案的差异化特点、许可协议与运行条件及项目地址",
        visual_guidance="优先复用官方仓库架构图、运行效果原图或真实性能对比图；补充插图需体现具体工程能力而非通用电脑办公",
        structure_hint="先说明项目解决什么问题，再讲核心机制与同类对比差异，最后给出硬件/环境使用条件与开源协议",
        ending_hint="文末自然提供官方 GitHub / Hugging Face 项目名称或地址，不得将开源或免费授权描述为零成本使用",
    ),
    "application_case": ContentStrategy(
        content_type="application_case",
        label="应用案例",
        focus="重点介绍真实落地场景、实施过程与技术路线、可验证的实际效果与约束条件",
        visual_guidance="围绕该案例对应的真实行业场景（如科研、制造、设计、医疗等）和量化成果绘制或复用原图，严禁编造测试日志或客户反馈",
        structure_hint="先交代真实应用主体与具体业务问题，再拆解落地方式与可核验效果，最后说明可复用边界",
        ending_hint="自然收束，标注公开案例来源，不强行推广到无关行业",
    ),
}


def classify_content_type(cluster: TopicCluster, config: AppConfig | None = None) -> ContentStrategy:
    """根据聚类来源层级、类别与文本特征自动匹配 V3.0 六大新闻类型策略。"""
    text = " ".join(f"{it.title} {it.summary}" for it in cluster.items).lower()
    urls = " ".join(it.source_url.lower() for it in cluster.items)
    tiers = {it.source_tier for it in cluster.items}
    categories = {it.category for it in cluster.items}

    ctype = "industry_news"

    # 1. 应用案例优先识别（明确企业/机构落地案例）
    if any(
        k in text
        for k in (
            "how ", "case study", "rethinking ", "deployed at", "in production",
            "应用案例", "落地案例", "中标", "工厂", "临床", "汽车设计", "automotive design",
            "used gpt", "used claude", "found 146", "bugs in firefox",
        )
    ):
        ctype = "application_case"
    # 2. 新模型发布（旗舰或开源大模型首发）
    elif (
        any(
            k in text
            for k in (
                "introducing gpt", "introducing claude", "introducing gemini",
                "new flagship model", "open weights", "open-weight", "model card",
                "huggingface.co/", "大模型发布", "开源模型", "多模态模型", "语音模型", "视频模型",
            )
        )
        and not any(k in text for k in ("release v", "changelog", "plugin", "extension", "cli "))
    ) or "open_source_model" in categories:
        # Hugging Face 模型仓库归为新模型发布或开源项目：若带框架/工具词则归开源项目，否则归新模型发布
        if any(k in text for k in ("framework", "engine", "runtime", "library", "cli", "server", "toolkit")):
            ctype = "open_source_project"
        else:
            ctype = "model_release"
    # 3. 开源项目（GitHub 仓库/工具/框架）
    elif "github.com/" in urls or "open_source_release" in tiers or any(
        k in text for k in ("open-source", "open source", "github", "apache-2.0", "mit license", "开源项目", "开源工具")
    ):
        if any(k in text for k in ("release ", "changelog", "new features", "版本更新")) and any(
            k in text for k in ("claude code", "codex", "cursor", "windsurf", "ollama", "copilot")
        ):
            ctype = "product_update"
        else:
            ctype = "open_source_project"
    # 4. 技术突破（推理、训练、量化、架构、芯片硬件、科研突破）
    elif (
        tiers == {"academic"}
        or "ai_hardware" in categories
        or any(
            k in text
            for k in (
                "breakthrough", "architecture", "quantization", "inference speedup",
                "training method", "attention", "fp8", "fp4", "cuda", "blackwell",
                "alphafold", "molecular", "evolution strategies", "技术突破", "算力", "芯片",
            )
        )
    ):
        ctype = "tech_breakthrough"
    # 5. 产品更新（工具/会员/平台功能升级）
    elif "product_release" in categories or "coding_tool" in categories or any(
        k in text
        for k in (
            "update", "plan", "subscription", "feature", "launch", "workspace",
            "全量上线", "新功能", "权益", "升级", "上线", "支持",
        )
    ):
        ctype = "product_update"
    else:
        ctype = "industry_news"

    base = DEFAULT_STRATEGIES[ctype]
    if config is not None:
        cfg_ct = config.editorial_style.get("content_types", {}).get(ctype)
        if isinstance(cfg_ct, dict):
            return ContentStrategy(
                content_type=ctype,
                label=str(cfg_ct.get("label") or base.label),
                focus=str(cfg_ct.get("focus") or base.focus),
                visual_guidance=str(cfg_ct.get("visual_guidance") or base.visual_guidance),
                structure_hint=base.structure_hint,
                ending_hint=base.ending_hint,
            )
    return base


def select_daily_digest_bundle(
    clusters: list[TopicCluster],
    *,
    open_source_quota: int = 3,
    industry_news_quota: int = 3,
) -> dict[str, list[TopicCluster]]:
    """
    保留 V3.0 03 要求的「每日3个热门开源模型 + 3条AI行业动态」合集遴选能力（同样严格执行30天去重）。
    """
    open_models: list[TopicCluster] = []
    industry_items: list[TopicCluster] = []

    for c in clusters:
        if c.dedup_status == "DUPLICATE_BLOCKED":
            continue
        if c.compliance_status not in ("PASS", "PENDING"):
            continue
        strat = classify_content_type(c)
        urls = " ".join(it.source_url.lower() for it in c.items)
        is_os_model = (
            strat.content_type in ("model_release", "open_source_project")
            and (
                "huggingface.co/" in urls
                or "github.com/" in urls
                or any(it.source_tier == "open_source_release" for it in c.items)
            )
        )
        if is_os_model and len(open_models) < open_source_quota:
            open_models.append(c)
        elif not is_os_model and len(industry_items) < industry_news_quota:
            industry_items.append(c)

        if len(open_models) >= open_source_quota and len(industry_items) >= industry_news_quota:
            break

    return {
        "open_source_models": open_models,
        "industry_news": industry_items,
    }


def extract_reference_links(cluster: TopicCluster, limit: int = 3) -> list[dict[str, str]]:
    """提取可供结尾自然引用的官方模型地址、项目地址或发布页链接。"""
    refs: list[dict[str, str]] = []
    seen: set[str] = set()
    for it in cluster.items:
        u = (it.source_url or "").strip()
        if not u or u in seen:
            continue
        if it.source_tier in ("primary_official", "open_source_release") or re.search(
            r"(github\.com|huggingface\.co|openai\.com|anthropic\.com|blog\.google|deepmind\.google|deepseek\.com)",
            u,
            re.IGNORECASE,
        ):
            seen.add(u)
            refs.append({"source_name": it.source_name, "url": u})
        if len(refs) >= limit:
            break
    return refs
