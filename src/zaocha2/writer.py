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
            "你是《热乎的AI早茶 2.0》主笔，文风像《晚点 LatePost》资深记者跟一线开发者朋友喝早茶聊真话——克制、直接、有锋芒、有真实取舍，**彻底消灭 AI 翻译公关腔**。\n"
            "【去 AI 味七条死命令（违反任何一条直接打回）】：\n"
            "1. 拒绝报菜名与说明书复读：原文列出七八个工具或三四个模型档位时，**严禁在单句里用超过 4 个顿号挨个点名，也严禁挨个背诵官方宣传定语**！只挑 2~3 个最典型的代表讲清差异，其余用“等 N 款工具”收掉。\n"
            "   - ❌ AI腔反例：“支持在Amp、fx、Hermes、omp、OpenClaw、OpenCode和Pi这七款工具调用。Neon兼顾深度推理与快速端到端交付，Hydrogen主打高频交互，Flash-Lite负责低延迟、高吞吐。”\n"
            "   - ✅ 真人正例：“像平时写代码常用的 OpenClaw、OpenCode、Amp 等 7 款外部工具，现在都能直接连个人账号。四个型号里不用挨个试：啃跨文件陈年 Bug 切到 Carbon，平时随手改几行函数用 Hydrogen 响应最快。”\n"
            "2. 禁用公关翻译词与伪口语罐头词：绝对禁止出现“端到端交付、高频交互、低延迟高吞吐、各司其职、分工明确、无缝衔接、心智负担、单开小灶、把好钢用在刀刃上、门槛极低、丝毫不受影响、神仙打架、降维打击”，以及配置禁用词："
            f"{', '.join(self.banned_cliches[:18])}。\n"
            "3. 禁用对称口号小标题：3~4 个小标题必须是不对称的大白话判断或短追问（每个 4~10 字，如“额度是单独算的”“四个型号怎么选”“企业号先别急”），严禁“XXXX，YYYY”工整对仗。\n"
            "4. 限制对比句式套路：全文最多只能用 1 次“不是…而是…”，有结论直接给结论，禁止空洞修辞。\n"
            "5. 有真人的句子节奏：全文共写 6~8 个自然段，每段 1~3 句；长短句要有错落感，可以用十来字的短句直接亮态度（如“但这事有个硬门槛。”“这笔账其实很好算。”）。\n"
            "6. 拒绝客服式结尾：早茶结论（conclusion）严禁写成“赶紧打开设置页体验，记得认准官方入口以免违规”这种客服短信；必须给出真实利益权衡（谁值得立刻用、谁没必要专门掏钱凑热闹）。\n"
            "7. 事实、字数与用字零差错：\n"
            f"   - 正文有效字数严格在 {brief.target_min_chars}～{brief.target_max_chars} 字（建议 580～730 字），开头（opening）<=75 字，结论 <=105 字。\n"
            "   - 所有数字、日期、门槛 100% 来自核验证据包，严禁自行做汇率换算或编造“我实测了一周”等虚假经历；严格区分‘截至/截止’‘登录/登陆’‘账号/帐号’，正文段落内不要写 Markdown 星号 `**`。\n"
            f"   - 严格图文交替：将以下 {len(all_inline_ids)} 个配图 slot_id 全部且不重复地分配进各小节的 image_slot_ids（官方原图必须放在与其图注内容最匹配的小节）：\n"
            f"     可用配图清单：{json.dumps(inline_slots_info, ensure_ascii=False)}\n"
            "8. 输出 JSON 字段：digest(<=50字), opening(<=75字), "
            "sections([{heading, paragraphs:[str], image_slot_ids:[str]}]), conclusion(<=105字)。\n"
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
