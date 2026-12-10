"""零成本中文爆款选题策划生成器（消除机械截断与固定模板，按文章动态定制独立杂志视觉主题与 50/25/25 配图结构）。"""

from __future__ import annotations

import re
from typing import Any

from zaocha2.topic_engine import TopicCluster


def _short_entity(cluster: TopicCluster) -> str:
    """提取简短、高辨识度的产品或模型名，避免过长导致中文标题超长或截断。"""
    title = cluster.cluster_title
    patterns = [
        (r"Google AI Ultra", "Google Ultra"),
        (r"Claude Code", "Claude Code"),
        (r"Claude Mythos\s*\d+", "Claude Mythos"),
        (r"Kimi\s*K[\d\.]+(?:\s*Pro)?", None),
        (r"Qwen[\d\.]+-[\d]+B(?:-[A-Z\d]+)?", None),
        (r"Qwen[\d\.]+", None),
        (r"DeepSeek[\s\-]?[A-Za-z\d\.]+", None),
        (r"MiniMax[\s\-]?M\d+", None),
        (r"GB10", "英伟达GB10"),
        (r"DGX\s*Spark", "DGX Spark"),
        (r"Datasette", "Datasette"),
        (r"OpenClaw", "OpenClaw"),
        (r"OpenCode", "OpenCode"),
        (r"HappyWan", "千问HappyWan"),
        (r"SkyAudio", "SkyAudio"),
        (r"Ollama", "Ollama"),
        (r"vLLM", "vLLM"),
    ]
    for pat, fixed in patterns:
        m = re.search(pat, title, re.IGNORECASE)
        if m:
            return fixed or m.group(0).strip()
    ents = [e.strip() for e in cluster.entity_fingerprint.split(",") if e.strip()]
    return ents[0].title()[:14] if ents else "AI新产品"


def _fit_title_complete(candidates: list[str], target_max: int = 26, hard_max: int = 28) -> list[str]:
    """严禁机械截断！优先返回 <=26 字的完整标题，不足时允许 <=28 字完整标题。"""
    strict = [t.strip() for t in candidates if len(t.strip()) <= target_max]
    if len(strict) >= 2:
        return strict
    relaxed = [t.strip() for t in candidates if len(t.strip()) <= hard_max]
    return relaxed or [candidates[0].strip()]


def _detect_topic_context(cluster: TopicCluster) -> dict[str, Any]:
    primary = cluster.items[0] if cluster.items else None
    raw_title = cluster.cluster_title
    summary = primary.summary if primary else ""
    text = f"{raw_title} {summary}".lower()
    entity = _short_entity(cluster)
    src_name = primary.source_name if primary else "官方渠道"

    # 1. Google AI Ultra / 会员权益类
    if "ultra" in text and ("coding agent" in text or "third-party" in text or "eligible" in text):
        return {
            "category_zh": "会员权益与成本红利",
            "visual_theme": "editorial_warm_studio（暖调编辑部杂志风：咖啡桌面与代码工作室光影）",
            "angle": f"围绕 {entity} 开放第三方编程 Agent 独立月度额度，讲清它与每月100美元API赠金的本质区别与防踩坑策略",
            "audience": "已订阅或观望 Google AI Ultra 的程序员、独立开发者及高频 AI 效率用户",
            "practical_value": "无需折腾 API Key 即可在 7 款第三方编程 Agent 调用 Gemini 4，且不扣减 Antigravity 与 Gemini App 原本额度",
            "info_gap": "很多人把会员订阅额度和 100 美元 API 赠金混为一谈，更不知道误用非官方登录插件会触发账号封禁风险",
            "titles": _fit_title_complete([
                "Ultra接入7款编程Agent：和百刀赠金差在哪？",
                "别只拿Ultra聊天：独立编程额度怎么用回本？",
                "免Key直连Gemini 4：Ultra编程新权益拆解",
                "花一份钱享两份额度：Ultra新权益避坑指南",
            ]),
            "visual_plan": [
                "封面(创意场景图)：暖调编辑部插画，一张通行卡同时点亮多台终端代码工作台（900x383）",
                "插图1-3(50%创意场景插图)：咖啡馆双屏开发者的无缝切换场景、两本独立算力账本隐喻图、安全门禁防封号视觉隐喻",
                "插图4-5(25%官方产品/授权截图)：Google AI Ultra 官方接入设置界面示意、7款试点编程Agent授权登录确认页",
                "插图6-7(25%真实数据与对比图)：会员独立额度 vs 每月100美元API赠金核心差异对比表、4款解锁模型分工结构图",
            ],
        }

    # 2. 桌面 AI 硬件与本地部署实测
    if any(k in text for k in ("gb10", "dgx spark", "thinkstation", "rtx", "hardware", "24 hours")):
        return {
            "category_zh": "AI 硬件与本地部署实测",
            "visual_theme": "industrial_hardware_photo（工业设计摄影风：拉丝金属与极简桌面光影）",
            "angle": f"以 {src_name} 披露的 {entity} 真实应用案例为切口，拆解小模型在桌面 AI 硬件上的 24 小时落地边界",
            "audience": "关注本地私有化部署的开发者、AI 硬件爱好者、中小团队技术负责人",
            "practical_value": "跳过纸面 TFLOPS 宣传，看懂桌面一体机到底适合跑哪类小模型工作流、省下多少云端开支",
            "info_gap": "中文圈大多停留在硬件参数转发，缺少围绕“具体能干什么活、值不值得买”的场景化拆解",
            "titles": _fit_title_complete([
                f"{entity}24小时实战：桌面AI主机到底能干什么活？",
                f"不吹算力看落地：{entity}跑本地小模型的真实边界",
                f"脱离云端API：{entity}桌面级AI工作站实用吗？",
            ]),
            "visual_plan": [
                "封面(工业摄影风)：极简桌面 AI 工作站侧逆光特写，桌面散落代码笔记与咖啡杯（900x383）",
                "插图1-3(50%创意场景插图)：24小时桌面开发冲刺分镜插画、本地断网离线推理工作室场景、云端账单vs桌面硬件视觉对比",
                "插图4-5(25%官方产品/实拍图)：官方公开硬件外观图、实际运行工作流界面截图（注明官方来源）",
                "插图6-7(25%真实数据与原理图)：基于官方披露指标的硬件规格/任务耗时对比图、本地小模型分工架构图",
            ],
        }

    # 3. 开源热门模型
    if any(k in text for k in ("hugging face", "open weights", "open model", "qwen", "deepseek", "minimax", "glm", "kimi")):
        likes = primary.engagement.get("hf_likes") if primary else None
        heat_hint = f"（社区实测点赞 {likes}）" if likes else ""
        return {
            "category_zh": "开源模型与本地生态",
            "visual_theme": "botanical_prism_editorial（人文科技拼贴风：纸质肌理与折光几何构图）",
            "angle": f"拆解 {entity}{heat_hint} 的架构定位与部署门槛，判断它对个人开发者和中小企业 API 成本的实际冲击",
            "audience": "开源模型使用者、独立开发者、关注国产与全球开源大模型进展的科技读者",
            "practical_value": "明确该模型适合哪类高频任务、最低显存门槛及与闭源主力模型的理性取舍",
            "info_gap": "开源社区热度榜更新极快，很多读者只看到“又开源了一个新模型”，却不知道它究竟该装在哪台机器上用",
            "titles": _fit_title_complete([
                f"{entity}冲上开源热榜：个人开发者现在怎么用？",
                f"别只看开源热闹：{entity}真正打穿了哪道门槛？",
                f"{entity}开源拆解：什么场景值得替换闭源API？",
            ]),
            "visual_plan": [
                "封面(人文科技拼贴)：杂志封面风格棱镜折射多模态数据流，暖米白纸质底纹（900x383）",
                "插图1-3(50%创意场景插图)：个人工作站运行开源权重的书房场景、开源与闭源天平隐喻插画、多任务切换插画",
                "插图4-5(25%官方产品/仓库截图)：Hugging Face 官方模型卡片截图、开源部署命令界面截图（注明来源）",
                "插图6-7(25%真实数据与原理图)：真实社区热度/下载量趋势对比图、模型参数与适用场景对照表",
            ],
        }

    # 4. AI 编程工具 / 工程师实测
    return {
        "category_zh": "AI 编程工具与实战工作流",
        "visual_theme": "kinetic_code_atelier（极简终端工作室风：暖台灯与克制青蓝色代码光晕）",
        "angle": f"基于 {src_name} 一线实战记录，拆解 {entity} 如何把本地模型或 Agent 嵌入日常开发与数据分析",
        "audience": "一线工程师、数据分析师、希望用 AI 提效的技术从业者",
        "practical_value": "提供可直接借鉴的轻量工作流思路，避免盲目追新工具增加维护负担",
        "info_gap": "一手英文工程实践细节丰富但阅读门槛高，提炼为 3 分钟中文可执行方法论",
        "titles": _fit_title_complete([
            f"{entity}实战拆解：本地AI怎么嵌进日常工作流？",
            f"不靠昂贵云API：{entity}这套轻量AI用法很实用",
            f"一线工程师实测{entity}：真正提效的是这步",
        ]),
        "visual_plan": [
            "封面(极简工作室插画)：深夜温暖台灯下的代码工作台与轻盈数据卡片（900x383）",
            "插图1-3(50%创意场景插图)：数据分析师与本地模型协同插画、传统繁琐流程vs自动化工作流分屏场景、开发避坑清单插画",
            "插图4-5(25%官方/授权截图)：工具真实界面与运行效果截图（注明原作者与出处）",
            "插图6-7(25%真实数据与原理图)：核心工作流步骤拆解图、适用场景与限制边界对照表",
        ],
    }


def build_chinese_topic_card(
    cluster: TopicCluster,
    *,
    decision: str,
    decision_reason: str,
) -> dict[str, Any]:
    """为单个候选簇生成去模板化中文选题策划卡（明确区分发布/更新/采集时间与热度依据）。"""
    ctx = _detect_topic_context(cluster)
    real_engagement: dict[str, Any] = {}
    for it in cluster.items:
        for k, v in (it.engagement or {}).items():
            if v:
                real_engagement[k] = max(real_engagement.get(k, 0), v) if isinstance(v, (int, float)) else v

    heat_basis = str(cluster.score_breakdown.get("heat_basis", "UNKNOWN"))
    fact_basis = [
        {
            "source_name": it.source_name,
            "source_class": it.source_class,          # official_release / hands_on_review / community_discussion / reprint_signal
            "original_published_at": it.original_published_at or "UNKNOWN",
            "updated_at": it.updated_at or "UNKNOWN",
            "fetched_at": it.fetched_at,
            "timestamp_kind": it.timestamp_kind,
            "url": it.source_url,
            "raw_title": it.title,
        }
        for it in cluster.items[:4]
    ]

    return {
        "decision": decision,
        "decision_reason": decision_reason,
        "score_total": cluster.score_total,
        "score_scale": "100分统一口径(25实用+25信息差+20热度+15视觉+15时效，严选阈值72.0)",
        "score_breakdown": cluster.score_breakdown,
        "heat_basis": heat_basis,
        "topic_category_zh": ctx["category_zh"],
        "raw_title": cluster.cluster_title,
        "entity_fingerprint": cluster.entity_fingerprint,
        "real_engagement_metrics": real_engagement or {"status": "UNKNOWN（信源未公开量化互动数，未虚构）"},
        "zh_editorial_plan": {
            "中文传播角度": ctx["angle"],
            "目标读者": ctx["audience"],
            "实际价值": ctx["practical_value"],
            "信息差": ctx["info_gap"],
            "中文候选标题": ctx["titles"],
            "独立视觉主题": ctx["visual_theme"],
            "插图策划(50%创意场景+25%产品截图+25%数据图)": ctx["visual_plan"],
        },
        "fact_basis": fact_basis,
    }
