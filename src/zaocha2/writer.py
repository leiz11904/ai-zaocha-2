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
        inline_slots_info = [
            {"slot_id": vp["slot_id"], "caption": vp.get("caption", "")}
            for vp in brief.visual_prompts
            if vp.get("role") != "cover"
        ] + [
            {"slot_id": str(cs.get("slot_id")), "caption": str(cs.get("title", "真实数据对比图"))}
            for cs in brief.chart_specs
        ]
        all_inline_ids = [x["slot_id"] for x in inline_slots_info]

        prompt = (
            "你是《热乎的AI早茶 2.0》专栏作者，文风像《经济学人》科技版与资深朋友喝早茶聊天——口语化、犀利、有信息差，绝不写成枯燥的产品说明书。\n"
            "【硬性内容标准】：\n"
            f"1. 正文有效字数严格控制在 {brief.target_min_chars}～{brief.target_max_chars} 字（建议 600～740 字）。\n"
            "2. 开头（opening）<=75 字，用大白话直接抛反差或读者利益，一眼抓住注意力。\n"
            f"3. 共设 3～4 个短而有力的小标题（每个 <=12 字），全文合计写 {max(len(all_inline_ids), 6)}～8 个自然段；每段仅 1～3 句话，顺口好读，少用生僻英文缩写。\n"
            f"4. 严格图文交替：请将以下 {len(all_inline_ids)} 个正文配图 slot_id 全部且不重复地分配到各小节的 image_slot_ids 中（每个小节的段落数应 >= 该小节分配的配图数，使每段话后紧跟 1 张相关配图）：\n"
            f"   可用配图清单：{json.dumps(inline_slots_info, ensure_ascii=False)}\n"
            "5. 真实与克制：所有事实与数字必须 100% 来自核验证据包；**严禁自行做人民币汇率折算或估算新数字，严禁虚构“我亲自实测了一周”等虚假第一人称经历**。\n"
            f"6. 绝对禁止使用以下 AI 套话：{', '.join(self.banned_cliches[:12])}；"
            f"禁止套路开头：{', '.join(self.banned_openings[:6])}。\n"
            "7. 输出 JSON 字段：digest(<=54字), opening(<=75字), "
            "sections([{heading, paragraphs:[str], image_slot_ids:[str]}]), conclusion(<=110字明确可执行建议)。\n"
            f"{feedback_block}\n"
            f"选定标题：{brief.selected_title}\n"
            f"主编视角：{brief.angle}\n"
            f"大纲小节：{json.dumps(brief.sections, ensure_ascii=False)}\n"
            f"核验证据包：\n{pack.to_prompt_json()}"
        )

        resp = self.llm.generate_text(
            run_id=run_id,
            stage="writer_draft",
            prompt=prompt,
            tier="editorial",
            response_mime_type="application/json",
            temperature=0.45,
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
            md_parts.append("## 早茶结论")
            md_parts.append(conclusion)

        body_md = "\n".join(md_parts).strip()
        char_count = count_chinese_body_chars(body_md)
        return ArticleDraft(
            title=brief.selected_title,
            digest=digest or opening[:54],
            opening=opening,
            sections=sections,
            conclusion=conclusion,
            body_markdown=body_md,
            char_count=char_count,
        )
