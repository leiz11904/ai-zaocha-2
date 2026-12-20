"""模块10A：独立错别字校对、事实交叉核查与深度去 AI 味审校模块（规则硬纠错 + 独立校验模型交叉复核）。"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from zaocha2.compliance import ComplianceEngine
from zaocha2.config import AppConfig
from zaocha2.fact_checker import EvidencePack, FactChecker
from zaocha2.llm_client import GeminiClient
from zaocha2.publish_existing import serialize_body_markdown
from zaocha2.writer import ArticleDraft, count_chinese_body_chars, fit_wechat_digest

logger = logging.getLogger("zaocha2.proofreader")

# 高频中文出版错别字、病句搭配与广告法极限词自动纠错表
TYPO_REGEX_FIXES: list[tuple[re.Pattern[str], str, str]] = [
    (re.compile(r"截止(?:到|至)"), "截至", "出版规范：‘截止’后不直接带时间宾语，修正为‘截至’"),
    (re.compile(r"帐(号|单|户|本|目)"), r"账\1", "规范字形：‘帐号/帐单’修正为‘账号/账单’"),
    (
        re.compile(r"登陆(?=(?:账号|账户|页|界面|态|入口|系统|授权|使用|体验|即))"),
        "登录",
        "错别字修正：软件/账号‘登陆’修正为‘登录’",
    ),
    (
        re.compile(r"(扫码|点击|网页|应用|免|重新|自动)登陆"),
        r"\1登录",
        "错别字修正：‘扫码/自动登陆’修正为‘登录’",
    ),
    (re.compile(r"密匙"), "密钥", "错别字修正：‘密匙’修正为‘密钥’"),
    (re.compile(r"流览器"), "浏览器", "错别字修正：‘流览器’修正为‘浏览器’"),
    (re.compile(r"原代码"), "源代码", "错别字修正：‘原代码’修正为‘源代码’"),
    (re.compile(r"阀值"), "阈值", "科技规范字：‘阀值’修正为‘阈值’"),
    (re.compile(r"按步就班"), "按部就班", "成语错别字：‘按步就班’修正为‘按部就班’"),
    (re.compile(r"迫不急待"), "迫不及待", "成语错别字：‘迫不急待’修正为‘迫不及待’"),
    (re.compile(r"一如继往"), "一如既往", "成语错别字：‘一如继往’修正为‘一如既往’"),
    (re.compile(r"再接再励"), "再接再厉", "成语错别字：‘再接再励’修正为‘再接再厉’"),
    (re.compile(r"直接了当"), "直截了当", "成语错别字：‘直接了当’修正为‘直截了当’"),
    (re.compile(r"凭心而论"), "平心而论", "成语错别字：‘凭心而论’修正为‘平心而论’"),
    (re.compile(r"穿流不息"), "川流不息", "成语错别字：‘穿流不息’修正为‘川流不息’"),
    (re.compile(r"走头无路"), "走投无路", "成语错别字：‘走头无路’修正为‘走投无路’"),
    (re.compile(r"倍受"), "备受", "规范词形：‘倍受’修正为‘备受’"),
    (re.compile(r"即然"), "既然", "错别字修正：‘即然’修正为‘既然’"),
    (re.compile(r"既使"), "即便", "错别字修正：‘既使’修正为‘即便’"),
    # 广告法无依据绝对化极限词软化
    (re.compile(r"推理能力最强的"), "主打深度推理的", "规避无实测依据的绝对化极限词‘最强’"),
    (re.compile(r"(?:全球|地表|史上|宇宙)最(强|快|好|牛|顶尖)"), r"顶尖", "规避广告法绝对化极限词"),
    (re.compile(r"绝对(不会|碰不到|不碰|安全|零风险)"), r"\1", "去除过度绝对化副词"),
]

def _ascii_word_re(word: str) -> re.Pattern[str]:
    """在中文与英文紧邻（无空格）的场景下精准匹配完整英文词边界。"""
    return re.compile(rf"(?<![A-Za-z0-9\-]){word}(?![A-Za-z0-9\-])", re.IGNORECASE)


# 常见科技专有名词标准大小写表
CANONICAL_BRANDS: list[tuple[re.Pattern[str], str]] = [
    (_ascii_word_re(r"github"), "GitHub"),
    (_ascii_word_re(r"gitlab"), "GitLab"),
    (_ascii_word_re(r"huggingface"), "Hugging Face"),
    (_ascii_word_re(r"hugging\s+face"), "Hugging Face"),
    (_ascii_word_re(r"openai"), "OpenAI"),
    (_ascii_word_re(r"deepseek"), "DeepSeek"),
    (_ascii_word_re(r"chatgpt"), "ChatGPT"),
    (_ascii_word_re(r"openclaw"), "OpenClaw"),
    (_ascii_word_re(r"opencode"), "OpenCode"),
    (_ascii_word_re(r"windsurf"), "Windsurf"),
    (_ascii_word_re(r"cursor"), "Cursor"),
    (_ascii_word_re(r"pytorch"), "PyTorch"),
    (_ascii_word_re(r"tensorflow"), "TensorFlow"),
    (_ascii_word_re(r"javascript"), "JavaScript"),
    (_ascii_word_re(r"typescript"), "TypeScript"),
    (_ascii_word_re(r"youtube"), "YouTube"),
    (_ascii_word_re(r"vllm"), "vLLM"),
    (_ascii_word_re(r"modelscope"), "ModelScope"),
    (_ascii_word_re(r"minimax"), "MiniMax"),
    (_ascii_word_re(r"anthropic"), "Anthropic"),
    (_ascii_word_re(r"nvidia"), "NVIDIA"),
    (_ascii_word_re(r"antigravity"), "Antigravity"),
]


@dataclass
class ProofreadReport:
    deterministic_fixes: list[str] = field(default_factory=list)
    llm_typo_fixes: list[str] = field(default_factory=list)
    llm_fact_fixes: list[str] = field(default_factory=list)
    llm_de_ai_rewrites: list[str] = field(default_factory=list)
    unclosed_punctuation_warnings: list[str] = field(default_factory=list)
    llm_polish_applied: bool = False


def _strip_json_fences(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _clean_text_deterministic(
    text: str,
    evidence_entities: dict[str, str],
    fixes_log: list[str],
    *,
    is_heading: bool = False,
) -> str:
    if not text:
        return text
    s = text.strip()

    # 1. 清理行内代码反引号；标题/摘要剥离 **，正文保留适量短语级 **重点加粗**（由排版器转为 <strong>）
    no_md = re.sub(r"`([^`]+)`", r"\1", s)
    if is_heading:
        no_md = re.sub(r"\*\*([^*]+)\*\*", r"\1", no_md)
    else:
        # 仅剥离整句过长加粗（>28字）或未成对残留的 **
        no_md = re.sub(
            r"\*\*([^*]+)\*\*",
            lambda m: m.group(0) if 1 <= len(m.group(1).strip()) <= 28 else m.group(1),
            no_md,
        )
        if no_md.count("**") % 2 != 0:
            no_md = no_md.replace("**", "")
    if no_md != s:
        fixes_log.append("清理残留 Markdown 符号(** / `)")
        s = no_md

    # 2. 常见中文错别字与病句搭配修正
    for pat, repl, desc in TYPO_REGEX_FIXES:
        updated = pat.sub(repl, s)
        if updated != s:
            if desc not in fixes_log:
                fixes_log.append(desc)
            s = updated

    # 3. 专有名词标准大小写对齐（保护 URL 内部域名与路径不被改成带空格的 Hugging Face.co / GitHub.com）
    url_placeholders: dict[str, str] = {}

    def _stash_url(m: re.Match[str]) -> str:
        key = f"__URL_STASH_{len(url_placeholders)}__"
        url_placeholders[key] = m.group(0)
        return key

    s = re.sub(r"https?://[^\s）)】\]]+", _stash_url, s)

    for b_pat, canonical in CANONICAL_BRANDS:
        updated = b_pat.sub(canonical, s)
        if updated != s:
            note = f"专有名词大小写规范化 -> {canonical}"
            if note not in fixes_log:
                fixes_log.append(note)
            s = updated

    for low_tok, exact_tok in evidence_entities.items():
        if len(exact_tok) >= 4 and exact_tok not in s:
            t_pat = _ascii_word_re(re.escape(low_tok))
            updated = t_pat.sub(exact_tok, s)
            if updated != s:
                note = f"按一手证据包校准实体拼写 -> {exact_tok}"
                if note not in fixes_log:
                    fixes_log.append(note)
                s = updated

    for key, orig_url in url_placeholders.items():
        s = s.replace(key, orig_url)

    # 4. 重复标点与相邻叠字错误清理
    s_punct = re.sub(r"。{2,}", "。", s)
    s_punct = re.sub(r"，{2,}", "，", s_punct)
    s_punct = re.sub(r"、{2,}", "、", s_punct)
    s_punct = re.sub(r"[，、]。(?!\w)", "。", s_punct)
    s_punct = re.sub(r"(的|了|在|是)\1(?=[\u4e00-\u9fff])", r"\1", s_punct)
    if s_punct != s:
        if "清理重复标点或相邻误输入叠字" not in fixes_log:
            fixes_log.append("清理重复标点或相邻误输入叠字")
        s = s_punct

    if is_heading:
        s = s.rstrip("。；;")
    return s


COMMON_EN_MONTHS_DAYS = {
    "january", "february", "march", "april", "may", "june", "july", "august",
    "september", "october", "november", "december", "monday", "tuesday",
    "wednesday", "thursday", "friday", "saturday", "sunday",
}


def _extract_mixed_case_entities(pack: EvidencePack) -> dict[str, str]:
    """从证据包原文中提取驼峰词及句中首字母大写的产品/模型专有名词（如 Flash-Lite、Windsurf、Carbon）。"""
    mapping: dict[str, str] = {}
    corpus = " ".join(c.get("claim", "") for c in pack.verified_claims)
    for tok in re.findall(r"(?<![A-Za-z0-9\-])[A-Za-z][A-Za-z0-9\-]{3,24}(?![A-Za-z0-9\-])", corpus):
        if any(ch.isupper() for ch in tok[1:]) or ("-" in tok and tok[0].isupper()):
            mapping.setdefault(tok.lower(), tok)
    # 额外提取句中（小写单词空格后）首字母大写的专有名称
    for m_mid in re.finditer(r"(?<=[a-z,]\s)([A-Z][a-z]{3,18})(?![A-Za-z0-9\-])", corpus):
        cand = m_mid.group(1)
        if cand.lower() not in COMMON_EN_MONTHS_DAYS:
            mapping.setdefault(cand.lower(), cand)
    return mapping


def check_unpaired_cn_brackets(text: str) -> list[str]:
    warnings: list[str] = []
    pairs = [("“", "”", "中文双引号"), ("（", "）", "中文圆括号"), ("《", "》", "书名号"), ("【", "】", "方括号")]
    for left, right, label in pairs:
        if text.count(left) != text.count(right):
            warnings.append(f"{label}未成对闭合({left}={text.count(left)}, {right}={text.count(right)})")
    return warnings


class Proofreader:
    """
    双层公众号成稿校对与事实/去AI味审校器：
    1. 第一层（零成本确定性规则）：修正中文高频错别字、出版语病（如‘截止到’）、专有名词大小写、残留 Markdown 与重复标点；
    2. 第二层（独立 verification 模型交叉审校）：对照一手证据包逐句核查事实/时间口径、捕获同音错字，并改写残余 AI 腔句子。
    """

    def __init__(
        self,
        config: AppConfig,
        compliance: ComplianceEngine,
        llm: GeminiClient,
    ) -> None:
        self.config = config
        self.compliance = compliance
        self.llm = llm
        ed = config.editorial_style.get("editorial", {})
        self.min_chars = int(ed.get("normal_min_chars", 500))
        self.normal_max_chars = int(ed.get("normal_max_chars", 800))
        self.special_max_chars = int(ed.get("special_max_chars", 1200))

    def apply_deterministic(
        self,
        draft: ArticleDraft,
        pack: EvidencePack,
    ) -> tuple[ArticleDraft, list[str], list[str]]:
        fixes: list[str] = []
        entities = _extract_mixed_case_entities(pack)

        title = _clean_text_deterministic(draft.title, entities, fixes, is_heading=True)
        digest = fit_wechat_digest(_clean_text_deterministic(draft.digest, entities, fixes))
        opening = _clean_text_deterministic(draft.opening, entities, fixes)
        new_sections: list[dict[str, Any]] = []
        for sec in draft.sections:
            h = _clean_text_deterministic(
                str(sec.get("heading", "")), entities, fixes, is_heading=True
            )
            ps = [
                _clean_text_deterministic(str(p), entities, fixes)
                for p in sec.get("paragraphs", [])
                if str(p).strip()
            ]
            new_sections.append(
                {
                    "heading": h,
                    "paragraphs": ps,
                    "image_slot_ids": list(sec.get("image_slot_ids", [])),
                }
            )
        conclusion = _clean_text_deterministic(draft.conclusion, entities, fixes)
        body_md = serialize_body_markdown(opening, new_sections, conclusion)
        bracket_warnings = check_unpaired_cn_brackets(f"{title}\n{body_md}")

        cleaned = ArticleDraft(
            title=title,
            digest=digest,
            opening=opening,
            sections=new_sections,
            conclusion=conclusion,
            body_markdown=body_md,
            char_count=count_chinese_body_chars(body_md),
        )
        return cleaned, fixes, bracket_warnings

    def verify_and_humanize(
        self,
        run_id: str,
        draft: ArticleDraft,
        pack: EvidencePack,
        *,
        run_date: str = "",
        is_special_topic: bool = False,
    ) -> tuple[ArticleDraft, ProofreadReport]:
        cleaned, det_fixes, bracket_warns = self.apply_deterministic(draft, pack)
        report = ProofreadReport(
            deterministic_fixes=det_fixes,
            unclosed_punctuation_warnings=bracket_warns,
        )

        max_chars = self.special_max_chars if is_special_topic else self.normal_max_chars
        current_payload = {
            "title": cleaned.title,
            "digest": cleaned.digest,
            "opening": cleaned.opening,
            "sections": cleaned.sections,
            "conclusion": cleaned.conclusion,
        }

        prompt = (
            "你是「热乎的AI早茶」微信公众号终审校对编辑，请对照【一手核验证据包】对候选稿件执行 V3.0 上线前终审（错别字校对 + 事实与技术准确性核查 + 科技媒体语言自然度打磨）。\n"
            f"当前发稿日期：{run_date or '今日'}。\n\n"
            "请严格逐项执行：\n"
            "1. 错别字、标题与标点校对（typo_fixes）：\n"
            "   - 修正同音错字（的/地/得、登录/登陆、账号/帐号、截至/截止到）、漏字多字及标点未闭合；确保 digest 摘要在 36 字内语义完整；\n"
            "   - 检查标题是否准确对应正文且保留强烈的事实反差与点击吸引力（控制在 14～21 个汉字、<=63 UTF-8 字节防微信截断；只要符合事实且不夸张，严禁把有反差感的标题改平变成呆板通稿；不含未经证实的全球第一/史上最强/全面碾压或滥用感叹号）。\n"
            "2. V3.0 事实与技术准确性硬核查（fact_fixes）：\n"
            "   - 逐句核对发布日期、模型参数、性能数字、测试条件、适用人群与开源协议是否与证据包 100% 一致；\n"
            "   - 严格纠偏：不得将“支持某功能”等同于“实测效果已验证”，不得将理论性能等同于实际性能，不得将官方测试数据写成自主实测，不得将不同测试条件的成绩直接排名，不得将开源/免费授权写成“零成本使用”，不得将厂商宣传结论直接表述为客观事实。\n"
            "3. 语言自然度与倒金字塔结构保护（de_ai_rewrites）：\n"
            "   - 保留前半部分直白易懂的「个人与企业影响」及贴近生活/工作的合理举例（确保非技术读者看前半篇就能完全读懂），保留后半部分有价值的技术参数和专业术语（首次出现用大白话解释）；\n"
            "   - 删除空洞AI套话（开启全新篇章、赋能千行百业、重塑行业格局、总而言之）与过度低俗口语（干翻、吊打、炸裂、封神、杀疯了、掀桌子、逆天）；\n"
            "   - 消除模板化开篇（如“你是不是还在…”“以前我们不得不…”）、消除连续重复的“过去很麻烦，现在很简单”句式、消除任何个人观察/编辑点评/小编手记栏目与机械升华结尾。\n"
            f"   - 保持小节数、各段顺序、每节段落数及 image_slot_ids 原样不变。快讯段严格逐条对应各自story_id，不移入主稿，不添加结尾。，正文总字数保持在 {self.min_chars}~{max_chars} 字。\n\n"
            "请严格输出 JSON：\n"
            "{\n"
            '  "typo_fixes": ["修改点说明..."],\n'
            '  "fact_fixes": ["事实校准说明..."],\n'
            '  "de_ai_rewrites": ["去AI味改写说明..."],\n'
            '  "polished_draft": {\n'
            '    "title": "...", "digest": "...", "opening": "...",\n'
            '    "sections": [{"heading": "...", "paragraphs": ["..."], "image_slot_ids": ["..."]}],\n'
            '    "conclusion": "..."\n'
            "  }\n"
            "}\n\n"
            f"【候选稿件】：\n{json.dumps(current_payload, ensure_ascii=False, indent=2)}\n\n"
            f"【一手核验证据包】：\n{pack.to_prompt_json()}"
        )

        try:
            resp = self.llm.generate_text(
                run_id=run_id,
                stage="proofread_verify",
                prompt=prompt,
                tier="verification",
                response_mime_type="application/json",
                temperature=0.2,
            )
            data = json.loads(_strip_json_fences(resp.text))
        except Exception as exc:
            logger.warning("独立审校模型调用跳过，保留规则硬校对稿: %s", exc)
            return cleaned, report

        # 兼容未定制 proofread_verify 返回结构的旧离线测试桩
        if not isinstance(data, dict) or "polished_draft" not in data:
            return cleaned, report

        pd = data.get("polished_draft") or {}
        if not isinstance(pd, dict) or not pd.get("sections"):
            return cleaned, report

        # 对审校后稿件原样锁定配图槽位，防止审校模型误改 slot_id
        orig_slots_per_sec = [list(s.get("image_slot_ids", [])) for s in cleaned.sections]
        raw_sections = list(pd.get("sections", []))
        if len(raw_sections) != len(orig_slots_per_sec):
            return cleaned, report
        for original, revised, slots in zip(cleaned.sections, raw_sections, orig_slots_per_sec):
            if not isinstance(revised, dict) or not isinstance(revised.get("paragraphs"), list):
                return cleaned, report
            if len(original.get("paragraphs", [])) != len(revised["paragraphs"]):
                return cleaned, report
            revised["image_slot_ids"] = slots

        p_title = str(pd.get("title") or cleaned.title).strip()
        if len(p_title.encode("utf-8")) > 63 and len(cleaned.title.encode("utf-8")) <= 63:
            p_title = cleaned.title
        p_opening = str(pd.get("opening") or cleaned.opening).strip()
        p_conclusion = str(pd.get("conclusion") or cleaned.conclusion).strip()
        p_body = serialize_body_markdown(p_opening, raw_sections, p_conclusion)
        candidate = ArticleDraft(
            title=p_title,
            digest=fit_wechat_digest(str(pd.get("digest") or cleaned.digest).strip()),
            opening=p_opening,
            sections=raw_sections,
            conclusion=p_conclusion,
            body_markdown=p_body,
            char_count=count_chinese_body_chars(p_body),
        )

        # 再过一遍确定性硬校对与数字/字数/合规安全锁，绝不允许审校引入新幻觉数字
        candidate, extra_det, post_warns = self.apply_deterministic(candidate, pack)
        for df in extra_det:
            if df not in report.deterministic_fixes:
                report.deterministic_fixes.append(df)

        unverified_nums = FactChecker.verify_article_numbers(candidate.body_markdown, pack)
        comp_ok = self.compliance.check_text(
            run_id, "final", f"{candidate.title}\n{candidate.body_markdown}"
        ).passed
        len_ok = self.min_chars <= candidate.char_count <= max_chars

        if unverified_nums or not comp_ok or not len_ok:
            logger.warning(
                "审校改写稿未通过安全锁(unverified=%s, comp=%s, chars=%d)，回退采用确定性校对稿",
                unverified_nums,
                comp_ok,
                candidate.char_count,
            )
            return cleaned, report

        report.llm_typo_fixes = [str(x) for x in (data.get("typo_fixes") or [])][:10]
        report.llm_fact_fixes = [str(x) for x in (data.get("fact_fixes") or [])][:10]
        report.llm_de_ai_rewrites = [str(x) for x in (data.get("de_ai_rewrites") or [])][:10]
        report.unclosed_punctuation_warnings = post_warns
        report.llm_polish_applied = True
        return candidate, report
