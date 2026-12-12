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

    # 1. 剥离误混入正文的 Markdown 粗体/行内代码符号（防止微信公众号原样渲染出 **）
    no_md = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
    no_md = re.sub(r"`([^`]+)`", r"\1", no_md)
    if no_md != s:
        fixes_log.append("清理正文残留 Markdown 符号(** / `)")
        s = no_md

    # 2. 常见中文错别字与病句搭配修正
    for pat, repl, desc in TYPO_REGEX_FIXES:
        updated = pat.sub(repl, s)
        if updated != s:
            if desc not in fixes_log:
                fixes_log.append(desc)
            s = updated

    # 3. 专有名词标准大小写对齐（内置表 + 证据包原文专有词表）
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
            "你是一位千万级爆款微信公众号终审主编，专门对稿件做上线前最后一道『错别字校对 + 事实核查 + 看客好处与生活工作场景对比强化』手术。\n"
            f"当前发稿日期：{run_date or '今日'}。\n\n"
            "请对照【一手核验证据包】逐项严格执行：\n"
            "1. 标题点击欲把关与错别字校对（typo_fixes）：\n"
            "   - 若标题仍是“XX大升级：…”“XX发布：…”这种平庸公关通稿腔，必须改成让人一看就忍不住想点进去、带痛点解脱或省钱反差的好标题；**且标题必须精炼在 15~20 个汉字以内（<=63 UTF-8 字节），防止微信公众号后台 64 字节上限截断最后一个字**！\n"
            "   - 修正同音错字（的/地/得、登录/登陆、账号/帐号、截至/截止到）、漏字多字及标点未闭合；确保 digest 摘要在 36 字内完整写出对看客的最大好处。\n"
            "2. 事实与时间口径交叉核查（fact_fixes）：\n"
            "   - 逐句核对模型名称、适用人群、限制条件、数字金额是否与证据包 100% 一致，删除无依据的臆测或绝对化极限词。\n"
            "3. 看客好处、真实工作生活场景与前后对比强化（de_ai_rewrites）：\n"
            "   - **检查每一节是否把『对看客有什么实在好处』写透了**！若文中还在大段讲脱离普通人生活的冷门实验（如测网球轨迹），立刻替换成上班族/普通人天天碰到的场景（开长会写纪要、回看培训网课、核对客户语音录屏、改方案做网页、省会员费），并用鲜明的『以前怎么折腾受罪 vs 现在怎么省事省钱』对比讲透彻！\n"
            "   - **技术黑话与 AI 八股词彻底清零**：严禁保留 SDK/CLI/CUDA/MLX/运行时/MoE/混合专家/Prompt/分页机制/流式生成，严禁出现‘一方面…另一方面…’‘不是…而是…’‘此外，’‘与此同时，’‘针对性调整’‘顺手补齐’‘同步拉齐’。\n"
            "   - 小标题保持 6~12 字直接点明看客好处，绝不工整对仗；结尾按不同需求人群给一句实在的拿好处建议。\n"
            f"   - 保持各小节的 image_slot_ids 原样不变，正文总字数保持在 {self.min_chars}~{max_chars} 字。\n\n"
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
        if len(raw_sections) == len(orig_slots_per_sec):
            for idx_s, sec_item in enumerate(raw_sections):
                sec_item["image_slot_ids"] = orig_slots_per_sec[idx_s]
        else:
            # 若小节数变化，回收所有原始 slot_id 均匀绑定，确保一张图不丢
            flat_slots = [sid for sub in orig_slots_per_sec for sid in sub]
            for sec_item in raw_sections:
                sec_item["image_slot_ids"] = []
            for idx_f, sid in enumerate(flat_slots):
                raw_sections[idx_f % len(raw_sections)]["image_slot_ids"].append(sid)

        p_opening = str(pd.get("opening") or cleaned.opening).strip()
        p_conclusion = str(pd.get("conclusion") or cleaned.conclusion).strip()
        p_body = serialize_body_markdown(p_opening, raw_sections, p_conclusion)
        candidate = ArticleDraft(
            title=str(pd.get("title") or cleaned.title).strip(),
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
