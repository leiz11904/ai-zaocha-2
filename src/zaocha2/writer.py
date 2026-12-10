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
        prompt = (
            "你是《热乎的AI早茶 2.0》专栏作者，文风像《经济学人》科技版与资深朋友喝早茶聊天——口语化、犀利、有信息差，绝不写成产品说明书。\n"
            "【硬性内容标准】：\n"
            f"1. 正文有效字数严格控制在 {brief.target_min_chars}～{brief.target_max_chars} 字。\n"
            "2. 开头（opening）<=80 字，用大白话直接抛反差或读者利益，一眼抓住注意力。\n"
            "3. 小标题短而有力（<=14 字）；每段仅 1～3 句话，读起来轻松顺口，禁止堆砌生僻技术缩写（必须提到专业词时用大白话一句话解释）。\n"
            "4. 严格图文交替：每个小节的 paragraphs 与 image_slot_ids 交替穿插，禁止连续堆积多张图片或出现大段无图文字。\n"
            "5. 真实与克制：所有事实与数字必须 100% 来自证据包；**严禁虚构“我亲自实测了一周”等虚假第一人称测试经历**。\n"
            f"6. 绝对禁止使用以下 AI 套话：{', '.join(self.banned_cliches[:12])}；"
            f"禁止套路开头：{', '.join(self.banned_openings[:6])}。\n"
            "7. 输出 JSON 字段：digest(<=54字), opening(<=80字), "
            "sections([{heading, paragraphs:[str], image_slot_ids:[str]}]), conclusion(<=110字明确建议)。\n"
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

        md_parts = [opening, ""]
        for sec in sections:
            heading = str(sec.get("heading", "")).strip()
            if heading:
                md_parts.append(f"## {heading}")
            for p in sec.get("paragraphs", []):
                p_clean = str(p).strip()
                if p_clean:
                    md_parts.append(p_clean)
            for slot_id in sec.get("image_slot_ids", []):
                md_parts.append(f"[IMAGE:{slot_id}]")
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
