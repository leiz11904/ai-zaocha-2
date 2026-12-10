"""零成本中文爆款选题策划生成器（为每个候选输出中文传播角度、读者、价值、信息差、候选标题、插图策划与真实事实依据）。"""

from __future__ import annotations

import re
from typing import Any

from zaocha2.topic_engine import TopicCluster

DOMAIN_PROFILES = [
    (
        "membership_perk",
        ("ultra", "pro plan", "subscription", "third-party", "credits", "quota", "权益", "会员", "free tier"),
        {
            "label": "会员权益与成本红利",
            "angle": "拆解最新 AI 会员权益/第三方编程 Agent 额度变化，帮读者算清值不值得开、怎么把权益用回本",
            "audience": "AI 重度订阅用户、独立开发者、程序员",
            "practical_value": "直接省钱或解锁原本高价的第三方 Agent 额度，当天即可照着配置生效",
            "info_gap": "多数用户只知道会员基础对话功能，不知道官方已打通第三方编程 Agent 或新增免费/高性价比权益",
            "title_templates": [
                "{entity}新权益：编程Agent怎么用？",
                "别白交订阅费！{entity}藏着新权益",
                "实算{entity}新额度：每月能省多少？",
            ],
            "visual_plan": [
                "封面(900x383)：科技杂志风会员权益与算力额度杠杆插画",
                "真实数据图1：不同订阅档位/第三方Agent额度横向对比表",
                "真实数据图2：按月度开发消耗测算的成本对比柱状图",
                "正文插图3~7：配置接入流程图、权益避坑清单卡、适用人群场景对比图",
            ],
        },
    ),
    (
        "ai_hardware",
        ("gb10", "dgx spark", "rtx", "blackwell", "nvidia", "apple silicon", "gpu", "hardware", "显卡", "算力", "本地部署"),
        {
            "label": "AI 硬件与本地部署实测",
            "angle": "跳出纸面算力宣传，聚焦真实本地推理吞吐、显存瓶颈与桌面级 AI 硬件的实用边界",
            "audience": "AI 硬件玩家、本地模型部署开发者、中小团队技术负责人",
            "practical_value": "用真实实测表现判断硬件值不值得买、能跑多大参数模型、离生产可用还差什么",
            "info_gap": "官方发布会只谈峰值 TFLOPS，真实社区与工程实测才能暴露带宽、显存与量化落地真相",
            "title_templates": [
                "{entity}实测：桌面跑大模型实用吗？",
                "不看PPT看实测：{entity}本地推理真相",
                "给团队配{entity}值不值？算笔明白账",
            ],
            "visual_plan": [
                "封面(900x383)：极简工业杂志风桌面AI算力硬件结构图",
                "真实数据图1：基于原始来源披露的真实性能/吞吐/规格对比柱状图",
                "正文插图2~7：硬件架构信息图、本地vs云端成本对比卡、适用工作流场景图",
            ],
        },
    ),
    (
        "coding_tool",
        ("claude code", "codex", "cursor", "windsurf", "coding", "cline", "developer", "cli", "ide", "编程"),
        {
            "label": "AI 编程工具与 Agent 工作流",
            "angle": "拆解新版 AI 编程工具的核心改动，聚焦真实编码提效、上下文控制与工程踩坑点",
            "audience": "一线程序员、全栈/后端工程师、独立产品开发者",
            "practical_value": "快速掌握新版本最值得立刻升级的 2~3 个功能，避开无效尝鲜",
            "info_gap": "更新日志冗长且全是英文，提炼出真正改变日常写代码/改 Bug 节奏的关键特性",
            "title_templates": [
                "{entity}实拆：改写写代码节奏的新变化",
                "AI编程再进化：{entity}哪些真能省时间？",
                "开发者盯紧{entity}：提效的关键细节",
            ],
            "visual_plan": [
                "封面(900x383)：编辑部杂志风代码终端与智能体协作插画",
                "真实数据图1：新旧版本核心能力或实测指标对比卡片",
                "正文插图2~7：开发工作流前后对比图、命令/架构示意、团队落地建议卡",
            ],
        },
    ),
    (
        "open_source_model",
        ("hugging face", "open weights", "open source", "open-source", "ollama", "vllm", "llama.cpp", "deepseek", "qwen", "llama", "开源"),
        {
            "label": "开源模型与本地推理生态",
            "angle": "剥离榜单营销，分析新开源模型/推理引擎对个人部署和中小企业 API 成本的真实冲击",
            "audience": "AI 开发者、开源社区用户、关注降本增效的科技读者",
            "practical_value": "明确该开源模型适合什么任务、需要什么硬件、是否值得替换现有方案",
            "info_gap": "Hugging Face 趋势榜与 GitHub Release 更新极快，中文圈往往滞后 24~48 小时且缺少理性取舍分析",
            "title_templates": [
                "{entity}冲上热门：普通人怎么用？",
                "开源再卷：{entity}到底强在哪？",
                "实拆{entity}：部署成本与能力边界",
            ],
            "visual_plan": [
                "封面(900x383)：极简几何杂志风开源模型权重与算力棱镜插画",
                "真实数据图1：基于来源披露的真实点赞/趋势/基准或成本对比图",
                "正文插图2~7：模型定位象限图、部署方式对比卡、迁移风险提示图",
            ],
        },
    ),
]

DEFAULT_PROFILE = {
    "label": "AI 产品与行业实效动态",
    "angle": "提炼一手发布背后的核心产品变化，讲清对普通用户与开发者的直接影响",
    "audience": "关注 AI 效率工具的职场人、产品经理与开发者",
    "practical_value": "3 分钟看懂核心变化、使用门槛与理性结论，拒绝新闻流水账",
    "info_gap": "将海外一手发布转化为中文可执行判断，补齐“对我有什么用”的缺失视角",
    "title_templates": [
        "{entity}最新动作拆解：真正影响日常用的是这三点",
        "别只看热闹：{entity}这次更新对普通用户意味着什么？",
        "{entity}新发布值不值得马上上手？一文理清核心变化",
    ],
    "visual_plan": [
        "封面(900x383)：科技杂志风主题概念插画",
        "真实数据图1：基于一手信源的关键变化/规格对比卡",
        "正文插图2~7：核心场景对比图、使用门槛解析图、早茶结论卡片",
    ],
}


def _display_entity(cluster: TopicCluster) -> str:
    title = cluster.cluster_title
    # 优先从主标题直接提取具体模型/产品名
    for pat in (
        r"(Google AI Ultra|Claude Code|Claude Mythos \d+|Kimi K[\d\.]+(?: Pro)?|Qwen[\d\.A-Za-z\-]+|"
        r"DeepSeek[\s\-]?[A-Za-z\d\.]+|MiniMax\s*M\d+|NVIDIA\s*DGX\s*Spark|GB10|HappyWan|SkyAudio|"
        r"Anthropic Explore|Ollama|vLLM|llama\.cpp|OpenAI Codex|Datasette)",
    ):
        m = re.search(pat, title, re.IGNORECASE)
        if m:
            return m.group(1)
    ents = [e.strip() for e in cluster.entity_fingerprint.split(",") if e.strip()]
    if ents:
        return ents[0].title()
    return "AI新产品"


def _match_profile(cluster: TopicCluster) -> dict[str, Any]:
    primary = cluster.items[0] if cluster.items else None
    text = f"{cluster.cluster_title} {primary.summary if primary else ''}".lower()
    for _key, keywords, profile in DOMAIN_PROFILES:
        if any(kw in text for kw in keywords):
            return profile
    return DEFAULT_PROFILE


def _format_real_engagement(cluster: TopicCluster) -> dict[str, Any]:
    """仅如实汇总真实抓取到的社区指标，绝不编造任何热度或阅读量。"""
    metrics: dict[str, Any] = {}
    for it in cluster.items:
        for k, v in (it.engagement or {}).items():
            if v:
                metrics[k] = max(metrics.get(k, 0), v) if isinstance(v, (int, float)) else v
    return metrics


def build_chinese_topic_card(
    cluster: TopicCluster,
    *,
    decision: str,
    decision_reason: str,
) -> dict[str, Any]:
    """为单个候选簇生成结构化中文选题策划卡（零外部付费调用）。"""
    profile = _match_profile(cluster)
    entity = _display_entity(cluster)
    titles = [t.format(entity=entity)[:26] for t in profile["title_templates"]]
    real_engagement = _format_real_engagement(cluster)

    fact_basis = [
        {
            "source_name": it.source_name,
            "source_tier": it.source_tier,
            "published_at": it.published_at,
            "url": it.source_url,
            "raw_title": it.title,
        }
        for it in cluster.items[:4]
    ]

    return {
        "decision": decision,                     # SELECTED_CANDIDATE | ELIMINATED
        "decision_reason": decision_reason,
        "score_total": cluster.score_total,
        "score_breakdown": cluster.score_breakdown,
        "topic_category_zh": profile["label"],
        "raw_title": cluster.cluster_title,
        "entity_fingerprint": cluster.entity_fingerprint,
        "real_engagement_metrics": real_engagement or {"note": "该信源未提供公开量化互动数（不编造）"},
        "zh_editorial_plan": {
            "中文传播角度": profile["angle"],
            "目标读者": profile["audience"],
            "实际价值": profile["practical_value"],
            "信息差": profile["info_gap"],
            "中文候选标题": titles,
            "插图策划": profile["visual_plan"],
        },
        "fact_basis": fact_basis,
    }
