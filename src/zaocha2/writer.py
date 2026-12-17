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

        meta = brief.metadata or {}
        is_briefing = bool(meta.get("briefing_mode", False))
        ctype_label = str(meta.get("content_type_label") or "行业动态")
        ctype_focus = str(meta.get("content_strategy_focus") or "突出事件或产品真正值得关注的核心变化、可靠数据及实际价值")
        structure_hint = str(meta.get("structure_hint") or "根据事件本身的信息密度自主安排 2～4 个自然小节，不机械套用统一结构")
        ending_hint = str(meta.get("ending_hint") or "根据实际内容自然结束，可提供官方模型地址、项目地址或发布页参考，不写空洞展望或关注引导")
        ref_links = meta.get("reference_links") or []
        ref_links_text = json.dumps(ref_links, ensure_ascii=False) if ref_links else "无额外链接"

        if is_briefing:
            prompt = (
                "你是「热乎的AI早茶」微信公众号资深 AI 科技媒体主编。今天生产【每日多热点 AI 早茶简报】，风格必须像顶级极简科技早报：**高信息密度、零废话、直给反差与干货、覆盖多条不重复的当日 AI 热点**。\n\n"
                "【严格按照以下结构输出 JSON（对齐“三条重点 + 其他值得看”）】：\n"
                "1. opening（<=70字）：一句话极简导读，点出今天最热的 2～3 条核心看点，不写“大家好/早安/今天带来”等套话。\n"
                "2. sections 必须且仅包含以下 2 个固定小节：\n"
                "   - **第 1 节：heading 固定为 `三条重点`**\n"
                "     · `paragraphs` 包含 **3 条独立段落**，分别对应证据包中的 `[重点1]`、`[重点2]`、`[重点3]`；\n"
                "     · 每条格式严格为：`1. **核心短标题（带具体主体+数字/反差）** 随后 2～4 句紧扣事实展开：先讲发生了什么与信源出处，再直白点出对普通人/企业/行业的影响或打破了什么立场，必要时附 1 句核心技术或数据要点`；\n"
                f"     · 将以下 {len(all_inline_ids)} 个配图 slot_id 合理分配到第 1 节（或第 2 节）的 `image_slot_ids`，图文穿插不连堆。\n"
                "   - **第 2 节：heading 固定为 `其他值得看`**\n"
                "     · `paragraphs` 包含 **4～6 条快讯段落**，分别对应证据包中的 `[快讯1]`..`[快讯N]`；\n"
                "     · 每条格式严格为：`• **核心主体与看点短标题**：1～2 句高密度硬核事实、关键数字或防混淆提醒（例如“⚠️ 这和之前某某事件是两件事，别混在一起”）`。\n"
                "3. 语言与事实红线（100% 忠于证据包）：\n"
                "   - 严禁编造数字、日期、发布方、实测成绩或个人体验；未在证据包出现的数字一律不写；\n"
                "   - 禁用空洞 AI 套话（开启全新篇章、赋能千行百业、重塑行业格局、总而言之）与过度低俗词（干翻、吊打、炸裂、封神、掀桌子、逆天）；\n"
                "   - 每条重点和快讯用 `**加粗**` 标出导语标题（仅加粗每条开头的短标题，正文保持清爽），不要使用反引号；\n"
                f"   - 总字数控制在 750～{brief.target_max_chars} 字，简洁利落，不为了凑字数重复废话。\n"
                "4. conclusion（<=80字）：极简自然收束（如一句话客观提示今日热点主线或参考资料方向，禁止空洞升华和机械关注引导）。\n"
                f"   - 可用配图清单：{json.dumps(inline_slots_info, ensure_ascii=False)}\n"
                "5. 输出 JSON 字段：digest(<=36字，概括今日最核心的2条热点), opening(<=70字), "
                "sections([{heading, paragraphs:[str], image_slot_ids:[str]}]), conclusion(<=80字)。\n"
                f"{feedback_block}\n"
                f"选定标题：{brief.selected_title}\n"
                f"主编切入点：{brief.angle}\n"
                f"大纲参考：{json.dumps(brief.sections, ensure_ascii=False)}\n"
                f"核验证据包：\n{pack.to_prompt_json()}"
            )
        else:
            prompt = (
                "你是「热乎的AI早茶」微信公众号资深 AI 科技媒体编辑（整体文风参考机器之心、量子位、智东西、新智元的专业采编质感，但不得机械模仿，不设个人IP、个人观察、编辑点评或小编手记栏目）。\n"
                f"本篇新闻类型：【{ctype_label}】\n"
                f"核心写作重点：{ctype_focus}\n"
                f"叙事结构指引：{structure_hint}\n"
                f"自然收尾指引：{ending_hint}\n\n"
                "【V3.1 通用正文创作规范（前半段大白话讲透影响，后半段再展开技术要点）】：\n"
                "1. 开篇前 100 字直入主题（opening <=100字）：\n"
                "   - 用最直白的话说清发生了什么、谁发布了什么、以及最抓人的反差变化，让外行一眼看懂这事跟自己有什么关系。\n"
                "   - 禁用模板开头："
                f"{'、'.join(self.banned_openings[:10])}。\n"
                "2. 严格采用「前半部分讲影响与生活例子 + 后半部分讲技术要点」的倒金字塔节奏（很多读者只看前半篇！）：\n"
                "   - **前半部分（第 1 节）必须简单直白，把这件事对「普通个人」和「企业」到底有什么实际影响讲透**：\n"
                "     · 说清楚普通人能用它解决什么日常问题、企业能省掉什么成本或打开什么新场景；\n"
                "     · **主动举 1～2 个贴近生活或日常工作的具体例子**（例如看无字幕外语课、跨国视频会议边听边译、跨境客服/直播降本等），把抽象技术翻译成人话；\n"
                "     · 注意：例子必须基于证据包确认的真实能力作客观场景举例，绝不编造“我昨天亲测”或虚构某公司案例。\n"
                "   - **后半部分（第 2～3 节）再展开硬核技术要点**：\n"
                "     · 讲清核心架构/原理、关键参数、实测表现及硬件/授权限制；\n"
                "     · 保留有价值的技术参数与测试条件，专业术语首次出现时用一句大白话顺带解释清楚。\n"
                "   - 短段落（每段 1～3 句，每段只说一个核心点），不使用连续重复的“以前很麻烦，现在很简单”句式；允许对全篇最核心的 3～6 处关键结论或数字用 `**重点加粗**`。\n"
                "3. 语言风格（自然、直白、有干货但不装腔）：\n"
                "   - 避免过度口语化低俗词（干翻、吊打、炸裂、封神、杀疯了、掀桌子、逆天、眼睛看酸了、把加班时间抢回来、钱包终于松了一口气）及空洞AI套话："
                f"{'、'.join(self.banned_cliches[:18])}。\n"
                "   - 有价值的行业判断自然融入正文段落，不单独设置点评栏目。\n"
                "4. 事实核查红线（100% 忠于核验证据包）：\n"
                "   - 严禁编造发布日期、参数、性能数据和功能；不得将推测写成已确认事实；不得将“支持某功能”等同于“实际效果已验证”；不得将理论性能等同于实测性能；不得将官方测试数据冒充自主实测；不得将不同测试条件的成绩直接排名；不得将开源或免费授权描述为“零成本使用”；不得把厂商宣传结论直接当作客观事实。\n"
                "   - 对不确定的信息使用准确限定表述，或直接删除。\n"
                "5. 篇幅与自然收尾：\n"
                f"   - 根据事件本身的信息量确定篇幅（建议 {brief.target_min_chars}～{brief.target_max_chars} 字），不为凑字数重复介绍。\n"
                "   - 结尾（conclusion <=120字）按实际内容自然结束，可客观附带官方模型/项目/产品名称或链接，严禁机械地添加行业展望、价值升华和关注引导。\n"
                f"   - 可供参考的官方地址：{ref_links_text}\n"
                f"   - 严格图文配合：将以下 {len(all_inline_ids)} 个配图 slot_id 全部且不重复地分配到最相关小节的 image_slot_ids：\n"
                f"     可用配图清单：{json.dumps(inline_slots_info, ensure_ascii=False)}\n"
                "6. 输出 JSON 字段：digest(<=36字，准确概括核心新闻与价值), opening(<=100字), "
                "sections([{heading, paragraphs:[str], image_slot_ids:[str]}]), conclusion(<=120字自然收束)。\n"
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
