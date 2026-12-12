"""模块6：Gemini 精品短文创作模块（500-800字，拒绝流水账与AI套话）。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from zaocha2.config import AppConfig
from zaocha2.editor import EditorialBrief
from zaocha2.fact_checker import EvidencePack
from zaocha2.llm_client import GeminiClient


@dataclass
class ArticleDraft:
    title: str
    digest: str
    opening: str
    sections: list[dict[str, Any]]
    conclusion: str
    body_markdown: str
    char_count: int


def count_chinese_body_chars(text: str) -> int:
    """统计正文有效字数（中文汉字 + 英文单词/数字计为1词，剔除 Markdown 标记与空白）。"""
    clean = re.sub(r"\[IMAGE:[^\]]+\]", "", text)
    clean = re.sub(r"[#*_>`~\-\[\]()]", "", clean)
    zh_chars = re.findall(r"[\u4e00-\u9fff]", clean)
    en_tokens = re.findall(r"[A-Za-z0-9]+(?:\.[0-9]+)?%?", clean)
    return len(zh_chars) + len(en_tokens)


def fit_wechat_digest(text: str, max_utf8_bytes: int = 114) -> str:
    """按微信公众号草稿箱 digest 的 120 UTF-8 字节上限在完整分句处优雅收尾，彻底防止微信后台半截断字。"""
    s = " ".join((text or "").strip().split())
    if len(s.encode("utf-8")) <= max_utf8_bytes:
        return s
    clauses = re.split(r"([。！？；，])", s)
    acc = ""
    i = 0
    while i < len(clauses):
        piece = clauses[i] + (clauses[i + 1] if i + 1 < len(clauses) else "")
        cand = acc + piece
        if len(cand.encode("utf-8")) <= max_utf8_bytes - 3:
            acc = cand
            i += 2
        else:
            break
    if len(acc) >= 14:
        return acc.rstrip("，； ") + ("。" if not acc.endswith(("。", "！", "？")) else "")
    # 若单句本身超长，按字节安全回退到字符边界
    out = ""
    for ch in s:
        if len((out + ch).encode("utf-8")) > max_utf8_bytes - 3:
            break
        out += ch
    return out.rstrip("，、； ") + "…"


def _strip_json_fences(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


class ArticleWriter:
    """基于主编策划与核验证据包生成高密度、克制、有原创观点的公众号短文。"""

    def __init__(self, config: AppConfig, llm: GeminiClient) -> None:
        self.config = config
        self.llm = llm
        self.banned_cliches: list[str] = list(config.banned_cliches.get("banned_cliches", []))
        self.banned_openings: list[str] = list(config.banned_cliches.get("banned_openings", []))

    def write(
        self,
        run_id: str,
        brief: EditorialBrief,
        pack: EvidencePack,
        *,
        revision_feedback: str = "",
    ) -> ArticleDraft:
        feedback_block = (
            f"\n【返工修正意见（必须逐项修复）】：\n{revision_feedback}\n"
            if revision_feedback
            else ""
        )
        inline_slots_info = (
            [
                {
                    "slot_id": r["slot_id"],
                    "kind": "官方原图",
                    "caption": r.get("caption", ""),
                }
                for r in brief.reused_source_images
                if r.get("role") != "cover"
            ]
            + [
                {
                    "slot_id": vp["slot_id"],
                    "kind": "杂志场景插图",
                    "caption": vp.get("caption", ""),
                }
                for vp in brief.visual_prompts
                if vp.get("role") != "cover"
            ]
            + [
                {
                    "slot_id": str(cs.get("slot_id")),
                    "kind": "真实数据图",
                    "caption": str(cs.get("title", "真实数据对比图")),
                }
                for cs in brief.chart_specs
            ]
        )
        all_inline_ids = [x["slot_id"] for x in inline_slots_info]

        prompt = (
            "你是微信公众号《热乎的AI早茶》真人主笔。你的读者是**完全不懂编程、讨厌专业术语、也不想看新闻通稿的普通上班族、老板和大众读者**。\n"
            "写作唯一铁律：**像你在微信里跟不搞技术的老朋友喝茶聊天——说大白话、算明白账、讲清楚跟普通人有什么关系，彻底清零技术黑话与 AI 八股味！**\n\n"
            "【大白话与去 AI 味七条死命令（违反任何一条直接打回重写）】：\n"
            "1. 技术黑话彻底清零（必须翻成人话）：\n"
            "   - **绝对禁止出现**：SDK、CLI、CUDA、sm103、MLX、运行时、MoE、混合专家、稀疏激活、llama.cpp、vLLM、GraphQL、Prompt、分页机制、流式生成、鲁棒性、泛化能力、端侧推理、上下文规模，以及配置禁用词："
            f"{', '.join(self.banned_cliches[:22])}。\n"
            "   - **英文跑分榜单原名一律不准搬进正文**（如 AA Intelligence Index、Terminal-Bench、Vals Code Migration 等，直接翻成“第三方机构综合盲测”“实际干活测试”）；把抽象参数全翻成生活账本（例如不说“长上下文/多模态”，直接说“一次丢给它几百页合同或十几张设计图，它能自己看完干活”）。\n"
            "   - ❌ 看不懂的AI技术腔反例：“Ollama 更新到 v0.40.22，一方面 MLX 运行时上线了对话分页机制避免重过 prompt，另一方面支持百万 token 多模态 MoE 模型，此外 Go SDK 和 Windows CUDA 构建也同步拉齐。”\n"
            "   - ✅ 人人秒懂的真人正例：“平时拿 AI 干活的人，最近大概率都在纠结同一件事：聪明的太贵，便宜的又太笨。昨晚 OpenAI 放出的新王牌 GPT-6.3 Astra，总算把这笔账改写了——在第三方机构的综合盲测里，它只比目前最贵的对手差了 1 分，但办同样一件事花掉的钱，直接砍到了对方的四分之一。”\n"
            "2. 只讲透一件事，严禁写成更新日志流水账：\n"
            "   - 原文有十条技术细节时，**砍掉所有只有程序员修 Bug 才关心的边角料**，只围绕普通人最关心的 1 个核心突破（能帮人省多少钱？能替人干什么活？有什么使用门槛？）层层讲透。\n"
            "3. 彻底封杀 AI 八股连接词与对比套路：\n"
            "   - 全文 **0 次**“一方面…另一方面…”，**0 次**“不是…而是…”，**0 次**“此外，/与此同时，/值得一提的是/总而言之/针对性调整/顺手补齐/同步拉齐”！句子靠大白话逻辑自然往下接。\n"
            "4. 开头 70 字内直接抓人：用一句大实话、生活痛点或惊人的价格/能力反差开场，严禁公关播报腔。\n"
            "5. 只设 **2~3 个**大白话小标题（5~11字，不要 4 个！）：\n"
            "   - 像朋友随口追问或亮态度（如“花四分之一的钱办同样的事”“它到底能帮普通人干啥”“现在值得马上换吗”），严禁四字成语或逗号对称口号。\n"
            "6. 真人呼吸节奏与自然收尾：\n"
            "   - 全文 6~8 个短自然段，每段 1~3 句，拒绝绕口长定语（严禁写“这是一个具备……的模型”）。\n"
            "   - 最后一段（conclusion）自然收束，像朋友给句实在建议（谁现在就能用上省钱省心、谁没必要跟风折腾），不要写总结口号或客服提醒。\n"
            "7. 事实、字数与配图硬要求：\n"
            f"   - 正文有效字数严格控制在 {brief.target_min_chars}～{brief.target_max_chars} 字（建议 560～700 字），开头（opening）<=70 字，结尾段（conclusion）<=100 字。\n"
            "   - 所有数字、倍数、价格、日期 100% 来自核验证据包，严禁编造数字或虚构“我试了一周”；严格区分‘截至/截止’‘登录/登陆’‘账号/帐号’，正文不写 Markdown 星号 `**`。\n"
            f"   - 严格图文交替：将以下 {len(all_inline_ids)} 个配图 slot_id 全部且不重复地分配进各小节的 image_slot_ids：\n"
            f"     可用配图清单：{json.dumps(inline_slots_info, ensure_ascii=False)}\n"
            "8. 输出 JSON 字段：digest(<=48字大白话摘要), opening(<=70字), "
            "sections([{heading, paragraphs:[str], image_slot_ids:[str]}]), conclusion(<=100字自然结尾段)。\n"
            f"{feedback_block}\n"
            f"选定标题：{brief.selected_title}\n"
            f"主编切入点：{brief.angle}\n"
            f"大纲参考：{json.dumps(brief.sections, ensure_ascii=False)}\n"
            f"核验证据包：\n{pack.to_prompt_json()}"
        )

        resp = self.llm.generate_text(
            run_id=run_id,
            stage="writer_draft",
            prompt=prompt,
            tier="editorial",
            response_mime_type="application/json",
            temperature=0.5,
        )
        data = json.loads(_strip_json_fences(resp.text))
        opening = str(data.get("opening", "")).strip()
        sections = list(data.get("sections", []))
        conclusion = str(data.get("conclusion", "")).strip()
        digest = str(data.get("digest", "")).strip()[:54]

        # 归一化配图槽位分配：过滤无效ID，补齐遗漏的已规划 slot_id，确保不丢图、不连堆
        valid_set = set(all_inline_ids)
        assigned: set[str] = set()
        for sec in sections:
            cleaned_slots = []
            for sid in sec.get("image_slot_ids", []):
                s_str = str(sid).strip()
                if s_str in valid_set and s_str not in assigned:
                    cleaned_slots.append(s_str)
                    assigned.add(s_str)
            sec["image_slot_ids"] = cleaned_slots
        missing_slots = [sid for sid in all_inline_ids if sid not in assigned]
        if sections and missing_slots:
            for idx_m, m_sid in enumerate(missing_slots):
                target_sec = sections[idx_m % len(sections)]
                target_sec.setdefault("image_slot_ids", []).append(m_sid)

        md_parts = [opening, ""]
        for sec in sections:
            heading = str(sec.get("heading", "")).strip()
            if heading:
                md_parts.append(f"## {heading}")
            paras = [str(p).strip() for p in sec.get("paragraphs", []) if str(p).strip()]
            slots = [str(s).strip() for s in sec.get("image_slot_ids", []) if str(s).strip()]
            for p_i, p_clean in enumerate(paras):
                md_parts.append(p_clean)
                if p_i < len(slots):
                    md_parts.append(f"[IMAGE:{slots[p_i]}]")
            for extra_sid in slots[len(paras):]:
                md_parts.append(f"[IMAGE:{extra_sid}]")
            md_parts.append("")
        if conclusion:
            md_parts.append(conclusion)

        body_md = "\n".join(md_parts).strip()
        char_count = count_chinese_body_chars(body_md)
        return ArticleDraft(
            title=brief.selected_title,
            digest=fit_wechat_digest(digest or opening),
            opening=opening,
            sections=sections,
            conclusion=conclusion,
            body_markdown=body_md,
            char_count=char_count,
        )
