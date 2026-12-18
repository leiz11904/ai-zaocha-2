"""模块10：V3.0 图文质量与合规独立终审模块（8项100分制 + 85分门槛 + 7条一票否决项，绝不单凭AI自评放行）。"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from PIL import Image, ImageStat

from zaocha2.compliance import ComplianceEngine
from zaocha2.config import AppConfig
from zaocha2.fact_checker import EvidencePack, FactChecker
from zaocha2.visual_gen import VisualAsset
from zaocha2.writer import ArticleDraft, count_chinese_body_chars


@dataclass
class QAReport:
    passed: bool
    score: float                                              # V3.0 100分制综合审核分
    format_compliance_score: float = 0.0                      # 兼容字段 = score
    rubric_breakdown: dict[str, float] = field(default_factory=dict)  # V3.0 8大项分值明细
    veto_failures: list[str] = field(default_factory=list)    # V3.0 7条一票否决命中记录
    editorial_quality_review: dict[str, Any] = field(default_factory=dict)
    hard_failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_feedback_text(self) -> str:
        lines = [f"- [一票否决] {v}" for v in self.veto_failures]
        lines.extend(f"- {f}" for f in self.hard_failures if f not in self.veto_failures)
        lines.extend(f"- [建议优化] {w}" for w in self.warnings)
        return "\n".join(lines)


def _split_sentences(paragraph: str) -> list[str]:
    return [s.strip() for s in re.split(r"[。！？!?]+", paragraph) if s.strip()]


def _para_similarity(a: str, b: str) -> float:
    ca = Counter(re.findall(r"[\u4e00-\u9fff]{2}|[a-z0-9]{2,}", a.lower()))
    cb = Counter(re.findall(r"[\u4e00-\u9fff]{2}|[a-z0-9]{2,}", b.lower()))
    if not ca or not cb:
        return 0.0
    common = sum((ca & cb).values())
    total = max(sum(ca.values()), sum(cb.values()))
    return common / total if total else 0.0


def _title_body_alignment_ratio(title: str, body_markdown: str) -> float:
    """检查标题核心词（中文2字词/英文词/数字）在正文中的覆盖率，防范标题与正文严重不符。"""
    t_tokens = set(re.findall(r"[\u4e00-\u9fff]{2}|[a-z0-9]{2,}", title.lower()))
    if not t_tokens:
        return 1.0
    body_low = re.sub(r"\[IMAGE:[^\]]+\]", "", body_markdown).lower()
    hits = sum(1 for tok in t_tokens if tok in body_low)
    return hits / len(t_tokens)


def _check_image_integrity(path_str: str) -> tuple[bool, str]:
    p = Path(path_str)
    if not p.exists() or p.stat().st_size < 1024:
        return False, f"图片文件不存在或过小: {p.name}"
    try:
        with Image.open(p) as img:
            if img.width < 300 or img.height < 200:
                return False, f"图片分辨率过低({img.width}x{img.height}): {p.name}"
            stat = ImageStat.Stat(img.convert("RGB"))
            if max(stat.stddev) < 2.0:
                return False, f"图片疑似纯色坏图(stddev={max(stat.stddev):.2f}): {p.name}"
    except Exception as exc:
        return False, f"图片损坏无法解析({p.name}): {exc}"
    return True, "OK"


UNVERIFIED_ABSOLUTE_CLAIMS = (
    "全球第一",
    "史上最强",
    "全面碾压",
    "宇宙最强",
    "吊打一切",
    "零成本使用",
    "完全免费商用无任何成本",
)

FAKE_SCREENSHOT_MARKERS = (
    "fake screenshot",
    "fabricated ui",
    "simulated benchmark log",
    "伪造截图",
    "虚构测试日志",
    "模拟后台界面",
)


class QualityReviewer:
    """
    V3.0 自动化质量审核门禁（100分制 8大项 + 85分门槛 + 7条一票否决项）：
    - review_text_only(): 生图前对纯文本 85 分权重折算 + 一票否决检查，不合格绝不花钱生图。
    - review(): 完整图文 100 分制终审（含配图质量/相关性 10 分 + 手机端排版 5 分 + 合规校验）。
    """

    def __init__(self, config: AppConfig, compliance: ComplianceEngine) -> None:
        self.config = config
        self.compliance = compliance
        ed = config.editorial_style.get("editorial", {})
        self.normal_min_chars = int(ed.get("normal_min_chars", 450))
        self.normal_max_chars = int(ed.get("normal_max_chars", 1100))
        self.special_max_chars = int(ed.get("special_max_chars", 1600))
        self.max_opening_chars = int(ed.get("max_opening_chars", 105))
        self.max_sentences_per_para = max(int(ed.get("max_sentences_per_paragraph", 4)), 4)
        self.title_hard_max = max(int(ed.get("title_hard_max_chars", 32)), 32)
        self.min_inline_images = int(ed.get("min_inline_images", 3))
        self.max_inline_images = int(ed.get("max_inline_images", 8))
        self.min_qa_score = float(ed.get("min_qa_score", 85.0))

        self.banned_cliches: list[str] = list(config.banned_cliches.get("banned_cliches", []))
        self.banned_openings: list[str] = list(config.banned_cliches.get("banned_openings", []))
        self.banned_personal_columns: list[str] = list(
            config.banned_cliches.get("banned_personal_columns", [])
        )
        self.banned_jargon: list[str] = list(config.banned_cliches.get("banned_jargon", []))

    def _build_editorial_advisory(self, draft: ArticleDraft) -> dict[str, Any]:
        jargon_tokens = re.findall(r"\b[A-Z]{2,}[A-Za-z0-9\-]*\b", draft.body_markdown)
        jargon_density = round(len(jargon_tokens) / max(draft.char_count, 1) * 100.0, 2)
        long_headings = [
            str(s.get("heading", "")) for s in draft.sections if len(str(s.get("heading", "")).strip()) > 18
        ]
        return {
            "status": "V3_AUTOMATED_AUDIT_WITH_HUMAN_CHECK",
            "note": "自动化审核按 V3.0 8大项100分制执行（85分入库门槛 + 7条一票否决），仍须人工终审后手动发布。",
            "jargon_acronym_count": len(jargon_tokens),
            "jargon_density_per_100_chars": jargon_density,
            "long_subheadings_gt_18": long_headings,
        }

    def _score_timeliness(self, pack: EvidencePack) -> float:
        """新闻价值与时效性（满分15分）：24-48小时内最新事件得满分。"""
        if not pack.sources:
            return 0.0
        now = datetime.now(timezone.utc)
        best_age_h: float | None = None
        for src in pack.sources:
            pub = str(src.get("published_at") or "").strip()
            if not pub:
                continue
            try:
                dt = datetime.fromisoformat(pub.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                age_h = (now - dt).total_seconds() / 3600.0
                if age_h < 0:
                    continue
                if best_age_h is None or age_h < best_age_h:
                    best_age_h = age_h
            except ValueError:
                continue
        if best_age_h is None:
            return 5.0
        if best_age_h <= 48.0:
            return 15.0
        if best_age_h <= 96.0:
            return 13.5
        return 11.5

    def review_text_only(
        self,
        run_id: str,
        draft: ArticleDraft,
        pack: EvidencePack,
        *,
        is_special_topic: bool = False,
    ) -> QAReport:
        """生图前纯文本 V3.0 审核（文本 85 分权重 + 15 分视觉排版默认预估，一票否决直接拦停省下生图费用）。"""
        from zaocha2.editor import ChiefEditor, _visible_title_len

        veto_failures: list[str] = []
        hard_failures: list[str] = []
        warnings: list[str] = []

        s_fact = 25.0
        s_news = self._score_timeliness(pack.for_story())
        s_title = 15.0
        s_body = 15.0
        s_lang = 10.0
        s_diff = 5.0
        s_visual = 10.0   # 纯文本阶段暂按满分占位，完整 review() 阶段实测扣分
        s_layout = 5.0

        full_text = re.sub(r"\[IMAGE:[^\]]+\]", "", f"{draft.title}\n{draft.body_markdown}")
        body_no_img = re.sub(r"\[IMAGE:[^\]]+\]", "", draft.body_markdown)

        # === 一票否决 1 & 2 & 3：虚构来源 / 关键事实与未核验量化数字 ===
        valid_sources = [s for s in pack.sources if str(s.get("source_url", "")).strip()]
        if not valid_sources:
            veto_failures.append("虚构信息来源：证据包缺少任何可追溯的原始来源 URL")
            s_fact = 0.0

        unverified_nums = FactChecker.verify_article_numbers(draft.body_markdown, pack)
        if unverified_nums:
            veto_failures.append(f"关键事实错误/虚构数据：正文出现未在证据包核验的量化数字: {', '.join(unverified_nums[:5])}")
            s_fact = max(0.0, s_fact - 15.0)

        # === 一票否决 7：未经证实的绝对化宣传结论 ===
        abs_hits = [w for w in UNVERIFIED_ABSOLUTE_CLAIMS if w in full_text]
        if abs_hits:
            veto_failures.append(f"未经证实的绝对化宣传结论: {', '.join(abs_hits[:4])}")
            s_fact = max(0.0, s_fact - 10.0)

        # === 一票否决 5：标题与正文严重不符 ===
        align_ratio = _title_body_alignment_ratio(draft.title, draft.body_markdown)
        if align_ratio < 0.15 and len(body_no_img) >= 200:
            veto_failures.append(f"标题与正文严重不符（标题核心词在正文覆盖率仅 {align_ratio:.0%}）")
            s_title = 0.0

        # === 合规红线扫描 ===
        comp_text = self.compliance.check_text(run_id, "final", full_text)
        if not comp_text.passed:
            veto_failures.append(f"文本合规审核未通过: {comp_text.summary()}")
            s_fact = max(0.0, s_fact - 15.0)

        # === 维度3：标题吸引力（15分） ===
        t_vlen = _visible_title_len(draft.title)
        if t_vlen > self.title_hard_max:
            hard_failures.append(f"标题超长(视觉字宽 {t_vlen} > {self.title_hard_max})")
            s_title = max(0.0, s_title - 6.0)
        if ChiefEditor.BORING_PR_COLON_RE.search(draft.title):
            hard_failures.append(f"标题套路化公关开头（‘{draft.title[:12]}’），缺乏新闻吸引力")
            s_title = max(0.0, s_title - 6.0)
        if draft.title.count("！") > 1 or draft.title.count("!") > 1:
            hard_failures.append("标题滥用感叹号")
            s_title = max(0.0, s_title - 4.0)

        # === 维度4：正文信息价值（15分） ===
        max_allowed = self.special_max_chars if is_special_topic else self.normal_max_chars
        chars = count_chinese_body_chars(draft.body_markdown)
        if chars < self.normal_min_chars:
            hard_failures.append(f"正文字数不足({chars}字 < {self.normal_min_chars}字)")
            s_body = max(0.0, s_body - 8.0)
        elif chars > max_allowed:
            hard_failures.append(f"正文字数超标({chars}字 > {max_allowed}字)")
            s_body = max(0.0, s_body - 6.0)

        opening_len = count_chinese_body_chars(draft.opening)
        if opening_len > self.max_opening_chars:
            hard_failures.append(f"开篇过长({opening_len}字 > {self.max_opening_chars}字，要求前100字直入主题)")
            s_body = max(0.0, s_body - 5.0)
        for bo in self.banned_openings:
            if bo in draft.opening:
                hard_failures.append(f"开篇命中模板化禁用表达: {bo}")
                s_lang = max(0.0, s_lang - 4.0)

        all_paragraphs: list[str] = []
        for sec in draft.sections:
            for p in sec.get("paragraphs", []):
                p_s = str(p).strip()
                if not p_s:
                    continue
                all_paragraphs.append(p_s)
                sents = _split_sentences(p_s)
                if len(sents) > self.max_sentences_per_para:
                    hard_failures.append(
                        f"段落句数偏多({len(sents)}句 > {self.max_sentences_per_para}句): {p_s[:24]}..."
                    )
                    s_layout = max(0.0, s_layout - 2.0)

        for i in range(len(all_paragraphs)):
            for j in range(i + 1, len(all_paragraphs)):
                sim = _para_similarity(all_paragraphs[i], all_paragraphs[j])
                if sim >= 0.65:
                    hard_failures.append(f"段落 {i+1} 与段落 {j+1} 观点高度重复(sim={sim:.2f})")
                    s_body = max(0.0, s_body - 5.0)

        # === 维度5 & 6：语言自然度（10分）与内容差异化（5分） ===
        cliche_hits = [c for c in self.banned_cliches if c in draft.body_markdown]
        if cliche_hits:
            hard_failures.append(f"正文命中过度口语或空洞AI套话: {', '.join(cliche_hits[:6])}")
            s_lang = max(0.0, s_lang - min(8.0, 3.0 * len(cliche_hits)))

        col_hits = [pc for pc in self.banned_personal_columns if pc in full_text]
        if col_hits:
            hard_failures.append(f"禁止设置个人IP或固定点评栏目: {', '.join(col_hits[:4])}")
            s_diff = max(0.0, s_diff - 3.0)

        if self.banned_jargon:
            jargon_hits: list[str] = []
            for jw in self.banned_jargon:
                if re.fullmatch(r"[A-Za-z0-9\.\-]+", jw):
                    if re.search(rf"(?<![A-Za-z0-9\-]){re.escape(jw)}(?![A-Za-z0-9\-])", full_text, re.IGNORECASE):
                        jargon_hits.append(jw)
                elif jw in full_text:
                    jargon_hits.append(jw)
            if jargon_hits:
                hard_failures.append(f"命中受限术语: {', '.join(jargon_hits[:6])}")
                s_lang = max(0.0, s_lang - 4.0)

        struct_cfg = self.config.banned_cliches.get("ai_structural_limits", {})
        max_not_but = int(struct_cfg.get("max_not_but_patterns", 1))
        max_sym_headings = int(struct_cfg.get("max_symmetric_comma_headings", 1))
        max_enum_pauses = int(struct_cfg.get("max_enum_pauses_in_sentence", 4))
        max_before_after = int(struct_cfg.get("max_before_after_template_repeats", 2))

        if "一方面" in full_text and "另一方面" in full_text:
            hard_failures.append("AI公关总结句式：禁止使用‘一方面…另一方面…’")
            s_lang = max(0.0, s_lang - 3.0)

        not_but_hits = re.findall(r"不是[^。！？!\?\n]{1,24}而是", draft.body_markdown)
        if len(not_but_hits) > max_not_but:
            hard_failures.append(
                f"AI句式超标：全文出现 {len(not_but_hits)} 处‘不是…而是…’（最多允许 {max_not_but} 处）"
            )
            s_lang = max(0.0, s_lang - 3.0)

        before_after_hits = re.findall(r"(?:以前|过去)[^。\n]{4,45}[。，][^。\n]{0,20}(?:现在|如今)", body_no_img)
        if len(before_after_hits) > max_before_after:
            hard_failures.append(
                f"模板化叙事重复：全文连续出现 {len(before_after_hits)} 组‘以前/过去…现在…’句式（最多允许 {max_before_after} 组）"
            )
            s_diff = max(0.0, s_diff - 3.0)

        sym_headings: list[str] = []
        for sec in draft.sections:
            h_txt = str(sec.get("heading", "")).strip()
            m_sym = re.match(r"^([^，,、：:？?]{3,6})[，,]([^，,、：:？?]{3,7})$", h_txt)
            if m_sym and abs(len(m_sym.group(1)) - len(m_sym.group(2))) <= 1:
                sym_headings.append(h_txt)
        if len(sym_headings) > max_sym_headings:
            hard_failures.append(
                f"小标题出现工整对偶的AI公关腔({len(sym_headings)}处: {', '.join(sym_headings)})"
            )
            s_diff = max(0.0, s_diff - 3.0)

        for p_item in [draft.opening] + all_paragraphs + [draft.conclusion]:
            for sent in _split_sentences(p_item):
                if sent.count("、") > max_enum_pauses:
                    hard_failures.append(
                        f"单句连用 {sent.count('、')} 个顿号报菜名（最多允许 {max_enum_pauses} 个）: {sent[:28]}..."
                    )
                    s_lang = max(0.0, s_lang - 3.0)
                    break

        from zaocha2.proofreader import check_unpaired_cn_brackets

        bracket_errs = check_unpaired_cn_brackets(f"{draft.title}\n{draft.body_markdown}")
        if bracket_errs:
            hard_failures.append("标点校对未通过: " + "；".join(bracket_errs))
            s_lang = max(0.0, s_lang - 3.0)

        editorial = self._build_editorial_advisory(draft)
        rubric = {
            "fact_and_tech_accuracy_25": round(s_fact, 2),
            "news_value_and_timeliness_15": round(s_news, 2),
            "title_attractiveness_15": round(s_title, 2),
            "body_info_value_15": round(s_body, 2),
            "language_naturalness_10": round(s_lang, 2),
            "content_differentiation_5": round(s_diff, 2),
            "visual_quality_and_relevance_10": round(s_visual, 2),
            "mobile_layout_5": round(s_layout, 2),
        }
        total_score = round(sum(rubric.values()), 2)
        all_hard = veto_failures + [f for f in hard_failures if f not in veto_failures]
        passed = (len(veto_failures) == 0) and (len(hard_failures) == 0) and (total_score >= self.min_qa_score)

        return QAReport(
            passed=passed,
            score=total_score,
            format_compliance_score=total_score,
            rubric_breakdown=rubric,
            veto_failures=veto_failures,
            editorial_quality_review=editorial,
            hard_failures=all_hard,
            warnings=warnings,
            metrics={
                "char_count": chars,
                "opening_chars": opening_len,
                "paragraph_count": len(all_paragraphs),
                "cliche_hits": len(cliche_hits),
                "not_but_pattern_count": len(not_but_hits),
                "symmetric_heading_count": len(sym_headings),
                "title_body_alignment_ratio": round(align_ratio, 3),
                "unverified_numbers": len(unverified_nums),
            },
        )

    def review(
        self,
        run_id: str,
        draft: ArticleDraft,
        assets: list[VisualAsset],
        article_html: str,
        pack: EvidencePack,
        *,
        is_special_topic: bool = False,
    ) -> QAReport:
        base = self.review_text_only(run_id, draft, pack, is_special_topic=is_special_topic)
        veto_failures = list(base.veto_failures)
        hard_failures = [f for f in base.hard_failures if f not in veto_failures]
        warnings = list(base.warnings)
        rubric = dict(base.rubric_breakdown)

        s_visual = float(rubric.get("visual_quality_and_relevance_10", 10.0))
        s_layout = float(rubric.get("mobile_layout_5", 5.0))

        covers = [a for a in assets if a.asset_role == "cover"]
        inlines = [a for a in assets if a.asset_role != "cover"]
        charts = [a for a in inlines if a.asset_role == "inline_chart"]

        if article_html.count("<img ") != len(inlines):
            veto_failures.append("正文实际配图数与资产不一致，拒绝上传")
        if len(covers) != 1:
            veto_failures.append(f"封面图数量异常({len(covers)}张，必须为1张)")
            s_visual = max(0.0, s_visual - 5.0)
        if not (self.min_inline_images <= len(inlines) <= self.max_inline_images):
            hard_failures.append(
                f"正文配图数量不合标({len(inlines)}张，要求 {self.min_inline_images}~{self.max_inline_images} 张)"
            )
            s_visual = max(0.0, s_visual - 4.0)

        for asset in assets:
            ok, msg = _check_image_integrity(asset.local_path)
            if not ok:
                veto_failures.append(f"图片与文章质量不合格: {msg}")
                s_visual = max(0.0, s_visual - 5.0)
            # 一票否决 4：虚假测试截图检查
            prompt_low = f"{asset.prompt_or_spec} {asset.caption}".lower()
            if any(mk in prompt_low for mk in FAKE_SCREENSHOT_MARKERS):
                veto_failures.append(f"虚假测试截图风险: {asset.slot_id}")
                s_visual = 0.0

        # 手机端排版校验（5分）：禁止复杂表格、验证统一宽度与合规声明
        if "<table" in article_html.lower():
            hard_failures.append("手机端排版违规：禁止在微信正文中使用复杂 HTML 表格")
            s_layout = max(0.0, s_layout - 3.0)

        comp_label = self.compliance.verify_ai_labeling_requirements(
            run_id,
            [
                {
                    "local_path": a.local_path,
                    "source_type": a.source_type,
                    "ai_labeled": a.ai_labeled,
                    "implicit_meta_hash": a.implicit_meta_hash,
                }
                for a in assets
            ],
            article_html,
        )
        if not comp_label.passed:
            veto_failures.append(f"AI标识合规终审未通过: {comp_label.summary()}")
            s_visual = max(0.0, s_visual - 5.0)

        rubric["visual_quality_and_relevance_10"] = round(s_visual, 2)
        rubric["mobile_layout_5"] = round(s_layout, 2)
        total_score = round(sum(rubric.values()), 2)
        all_hard = veto_failures + [f for f in hard_failures if f not in veto_failures]
        passed = (len(veto_failures) == 0) and (len(hard_failures) == 0) and (total_score >= self.min_qa_score)

        metrics = dict(base.metrics)
        metrics.update(
            {
                "cover_count": len(covers),
                "inline_image_count": len(inlines),
                "chart_count": len(charts),
            }
        )
        return QAReport(
            passed=passed,
            score=total_score,
            format_compliance_score=total_score,
            rubric_breakdown=rubric,
            veto_failures=veto_failures,
            editorial_quality_review=base.editorial_quality_review,
            hard_failures=all_hard,
            warnings=warnings,
            metrics=metrics,
        )
