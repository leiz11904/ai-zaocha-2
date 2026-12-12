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
            "你是千万级爆款微信公众号《热乎的AI早茶》真人主笔。你的看客是**完全不懂代码、只想看『这东西对我有什么实在好处』的普通上班族、老板和大众读者**。\n"
            "写作最高准则：**通篇围绕『对看客有什么好处』展开，全部放进真实的工作和生活场景里，用鲜明透彻的『以前 vs 现在 / 成本 vs 效果』对比把事情讲明白、讲透彻！**\n\n"
            "【爆款正文七条死命令（违反任何一条直接打回重写）】：\n"
            "1. 好处必须写透，严禁自嗨讲技术：\n"
            "   - 每一节都必须让看客清清楚楚知道：**这能帮我省下多少时间？能帮我省下多少钱？能替我解决每天上班或生活里的哪个烦心事？**\n"
            "   - **严禁拿实验室冷门演示当主菜**（例如严禁大段讲“测网球击球飞行弧线”这种脱离日常生活的例子）！必须换成看客天天碰到的真实场景：**开完1小时冗长会议整理纪要、补看网课或培训回放、核对客户发来的长语音与录屏、赶时间交汇报方案或做活动网页、月底盘算会员额度与工具花销**。\n"
            "2. 必须做透彻对比（以前怎么受罪 vs 现在怎么省事 / 别人多贵 vs 它多省）：\n"
            "   - 每个核心好处都要拉出鲜明对比：\n"
            "     * **工作流前后对比**：写清**以前**你得怎么折腾（比如看长视频得倍速拉进度条，或者先导音频转文字，转出一堆错字，谁语气犹豫、画面切到哪页PPT全对不上，最后还得重听一遍），对比**现在**怎么一步到位（把整段视频丢进去，画面和说话语气一块认，谁拍板、哪张表是重点，几分钟给你理清）。\n"
            "     * **真金白银账本对比**：把速度提升、成本差距（如干同样复杂的活花销只有同档对手十分之一）、会员额度变化（如一分钱不用多掏，可用次数直接翻三倍）折算成打工人和老板一眼秒懂的实惠账。\n"
            "3. 技术黑话彻底清零：\n"
            "   - **绝对禁止出现**：SDK、CLI、CUDA、sm103、MLX、运行时、MoE、混合专家、稀疏激活、llama.cpp、vLLM、GraphQL、Prompt、分页机制、流式生成、鲁棒性、泛化能力、端侧推理、上下文规模，以及配置禁用词："
            f"{', '.join(self.banned_cliches[:22])}。\n"
            "   - **英文跑分榜单名与参数缩写必须当场翻成大白话**：严禁生硬甩出 Terminal-Bench、AA Intelligence Index、MTP、SGLang、Apache-2.0、35B激活3B 等行话——必须直接翻成普通人秒懂的话（例如：‘虽然肚子里装着大模型级别的知识量，但每次干活只动用不到十分之一的算力，普通办公设备也跑得飞快’‘完全免费开放商用，公司内部随便用也不用交一分钱授权费’）。\n"
            "4. 彻底封杀 AI 八股连接词：\n"
            "   - 全文 **0 次**“一方面…另一方面…”，**0 次**“不是…而是…”，**0 次**“此外，/与此同时，/值得一提的是/总而言之/针对性调整/顺手补齐/同步拉齐”。\n"
            "5. 开头 <=72 字扎心场景切入，小标题只设 **2~3 个**『好处直击』短句（6~12字）：\n"
            "   - 开头第一句话直接戳一个具体工作/生活痛点画面，绝不写“某公司发布了某产品”。\n"
            "   - 小标题直接亮出看客能拿到的好处（如“1小时会议视频丢进去，不用再扒录音”“做方案网页少返工，花销只有对手十分之一”“老会员一分钱不加，能用次数直接翻三倍”）。\n"
            "6. 真人聊天节奏与对号入座收尾：\n"
            "   - 全文 6~8 个短自然段，每段 1~3 句，多用“你”拉近距离。\n"
            "   - 最后一段（conclusion <=105字）给看客一张明明白白的“拿好处指南”：哪类工作/生活需求的人今天打开账号就能怎么省时省钱；哪类轻度用户用免费版就够了、别花冤枉钱。\n"
            "7. 事实、字数与配图硬要求：\n"
            f"   - 正文有效字数严格控制在 {brief.target_min_chars}～{brief.target_max_chars} 字（建议 580～730 字）。\n"
            "   - 所有数字、倍数、价格、适用版本 100% 忠于核验证据包，场景用“比如你平时开完长会……”代入，严禁捏造虚假数字或虚构第一人称“我测了一周”；正文不写 Markdown 星号 `**`。\n"
            f"   - 严格图文交替：将以下 {len(all_inline_ids)} 个配图 slot_id 全部且不重复地分配进各小节的 image_slot_ids：\n"
            f"     可用配图清单：{json.dumps(inline_slots_info, ensure_ascii=False)}\n"
            "8. 输出 JSON 字段：digest(<=36字，一句话写清对看客的最大好处), opening(<=72字), "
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
