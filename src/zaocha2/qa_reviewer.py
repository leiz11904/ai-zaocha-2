"""模块10：图文质量与合规终审模块（硬性程序校验为主，绝不单凭 AI 自评放行）。"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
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
    score: float                                              # 兼容字段 = format_compliance_score
    format_compliance_score: float = 0.0                      # 确定性格式与合规分（不代表爆款价值）
    editorial_quality_review: dict[str, Any] = field(default_factory=dict)  # 独立内容编辑质量评估（仅供参考，不可替代人工审阅）
    hard_failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_feedback_text(self) -> str:
        lines = [f"- {f}" for f in self.hard_failures]
        lines.extend(f"- [建议优化] {w}" for w in self.warnings)
        return "\n".join(lines)


def _split_sentences(paragraph: str) -> list[str]:
    parts = [s.strip() for s in re.split(r"[。！？!?]+", paragraph) if s.strip()]
    return parts


def _para_similarity(a: str, b: str) -> float:
    ca = Counter(re.findall(r"[\u4e00-\u9fff]{2}|[a-z0-9]{2,}", a.lower()))
    cb = Counter(re.findall(r"[\u4e00-\u9fff]{2}|[a-z0-9]{2,}", b.lower()))
    if not ca or not cb:
        return 0.0
    common = sum((ca & cb).values())
    total = max(sum(ca.values()), sum(cb.values()))
    return common / total if total else 0.0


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


class QualityReviewer:
    """
    图文质量终审门禁（彻底拆分「格式合规分」与「内容编辑质量评估」，绝不以AI自评代替人工审阅）：
    - review_text_only(): 生图前先做纯文本+合规+事实硬校验，文字不合格绝不花钱生图。
    - review(): 完整图文终审（含图片完整性、GB 45438-2025 双标识、图文交替节奏检查）。
    """

    def __init__(self, config: AppConfig, compliance: ComplianceEngine) -> None:
        self.config = config
        self.compliance = compliance
        ed = config.editorial_style.get("editorial", {})
        self.normal_min_chars = int(ed.get("normal_min_chars", 500))
        self.normal_max_chars = int(ed.get("normal_max_chars", 800))
        self.special_max_chars = int(ed.get("special_max_chars", 1200))
        self.max_opening_chars = int(ed.get("max_opening_chars", 80))
        self.max_sentences_per_para = max(int(ed.get("max_sentences_per_paragraph", 3)), 4)
        self.title_hard_max = max(int(ed.get("title_hard_max_chars", 32)), 32)
        self.min_inline_images = int(ed.get("min_inline_images", 6))
        self.max_inline_images = int(ed.get("max_inline_images", 9))
        self.min_qa_score = float(ed.get("min_qa_score", 80.0))

        self.banned_cliches: list[str] = list(config.banned_cliches.get("banned_cliches", []))
        self.banned_openings: list[str] = list(config.banned_cliches.get("banned_openings", []))
        self.banned_jargon: list[str] = list(config.banned_cliches.get("banned_jargon", []))

    def _build_editorial_advisory(self, draft: ArticleDraft) -> dict[str, Any]:
        """独立内容编辑质量检查清单（客观可测特征 + 人工审阅提示，绝不伪造爆款高分）。"""
        jargon_tokens = re.findall(r"\b[A-Z]{2,}[A-Za-z0-9\-]*\b", draft.body_markdown)
        jargon_density = round(len(jargon_tokens) / max(draft.char_count, 1) * 100.0, 2)
        long_headings = [
            str(s.get("heading", "")) for s in draft.sections if len(str(s.get("heading", "")).strip()) > 16
        ]
        return {
            "status": "ADVISORY_REQUIRES_HUMAN_REVIEW",
            "note": "格式合规分仅代表规则达标；标题吸引力、口语流畅度、信息差与视觉质感必须以人工审阅为准。",
            "jargon_acronym_count": len(jargon_tokens),
            "jargon_density_per_100_chars": jargon_density,
            "long_subheadings_gt_16": long_headings,
            "human_review_dimensions": [
                "标题吸引力与反差感（是否像产品说明书？）",
                "开头 80 字抓人程度（是否说人话？）",
                "阅读流畅性与口语化程度",
                "信息差与原创判断价值",
                "插图与正文相关性及杂志视觉质感",
            ],
        }

    def review_text_only(
        self,
        run_id: str,
        draft: ArticleDraft,
        pack: EvidencePack,
        *,
        is_special_topic: bool = False,
    ) -> QAReport:
        """生图前纯文本硬校验：文字未通过绝不触发 Nano Banana 付费生图。"""
        from zaocha2.editor import _visible_title_len

        hard_failures: list[str] = []
        warnings: list[str] = []
        score = 100.0

        t_vlen = _visible_title_len(draft.title)
        if t_vlen > self.title_hard_max:
            hard_failures.append(f"标题超长(视觉字宽 {t_vlen} > {self.title_hard_max})")
            score -= 15.0

        max_allowed = self.special_max_chars if is_special_topic else self.normal_max_chars
        chars = count_chinese_body_chars(draft.body_markdown)
        if chars < self.normal_min_chars:
            hard_failures.append(f"正文字数不足({chars}字 < {self.normal_min_chars}字)")
            score -= 20.0
        elif chars > max_allowed:
            hard_failures.append(f"正文字数超标({chars}字 > {max_allowed}字)")
            score -= 15.0

        opening_len = count_chinese_body_chars(draft.opening)
        if opening_len > self.max_opening_chars:
            hard_failures.append(f"开头过长({opening_len}字 > {self.max_opening_chars}字)")
            score -= 12.0
        for bo in self.banned_openings:
            if bo in draft.opening:
                hard_failures.append(f"开头命中禁止套话: {bo}")
                score -= 15.0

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
                        f"段落句数超标({len(sents)}句 > {self.max_sentences_per_para}句): {p_s[:24]}..."
                    )
                    score -= 8.0

        for i in range(len(all_paragraphs)):
            for j in range(i + 1, len(all_paragraphs)):
                sim = _para_similarity(all_paragraphs[i], all_paragraphs[j])
                if sim >= 0.65:
                    hard_failures.append(f"段落 {i+1} 与段落 {j+1} 观点高度重复(sim={sim:.2f})")
                    score -= 12.0

        cliche_hits = [c for c in self.banned_cliches if c in draft.body_markdown]
        if cliche_hits:
            hard_failures.append(f"正文命中 AI 套话/翻译腔: {', '.join(cliche_hits[:6])}")
            score -= 10.0 * len(cliche_hits)

        # 大众可读性硬门禁：拦截普通读者看不懂的程序员底层黑话
        full_check_txt = re.sub(r"\[IMAGE:[^\]]+\]", "", f"{draft.title}\n{draft.body_markdown}")
        jargon_hits: list[str] = []
        for jw in self.banned_jargon:
            if re.fullmatch(r"[A-Za-z0-9\.\-]+", jw):
                if re.search(rf"(?<![A-Za-z0-9\-]){re.escape(jw)}(?![A-Za-z0-9\-])", full_check_txt, re.IGNORECASE):
                    jargon_hits.append(jw)
            elif jw in full_check_txt:
                jargon_hits.append(jw)
        if jargon_hits:
            hard_failures.append(
                f"出现普通读者看不懂的技术黑话({', '.join(jargon_hits[:6])})，请彻底删掉底层开发细节或全部翻译成生活大白话"
            )
            score -= 15.0

        # 结构化去 AI 味硬门禁：拦截“不是…而是…”“一方面…另一方面…”泛滥、工整对偶小标题、单句报菜名
        struct_cfg = self.config.banned_cliches.get("ai_structural_limits", {})
        max_not_but = int(struct_cfg.get("max_not_but_patterns", 1))
        max_sym_headings = int(struct_cfg.get("max_symmetric_comma_headings", 1))
        max_enum_pauses = int(struct_cfg.get("max_enum_pauses_in_sentence", 4))

        if "一方面" in full_check_txt and "另一方面" in full_check_txt:
            hard_failures.append("AI公关总结句式：禁止使用‘一方面…另一方面…’，请直接用聊天口吻讲一件事")
            score -= 12.0

        not_but_hits = re.findall(r"不是[^。！？!\?\n]{1,24}而是", draft.body_markdown)
        if len(not_but_hits) > max_not_but:
            hard_failures.append(
                f"AI句式超标：全文出现 {len(not_but_hits)} 处‘不是…而是…’（最多允许 {max_not_but} 处），请直接给结论"
            )
            score -= 12.0

        sym_headings: list[str] = []
        for sec in draft.sections:
            h_txt = str(sec.get("heading", "")).strip()
            m_sym = re.match(r"^([^，,、：:？?]{3,6})[，,]([^，,、：:？?]{3,7})$", h_txt)
            if m_sym and abs(len(m_sym.group(1)) - len(m_sym.group(2))) <= 1:
                sym_headings.append(h_txt)
        if len(sym_headings) > max_sym_headings:
            hard_failures.append(
                f"小标题出现工整对偶的AI公关腔({len(sym_headings)}处: {', '.join(sym_headings)})，请改为自然长短句判断或追问"
            )
            score -= 12.0

        for p_item in [draft.opening] + all_paragraphs + [draft.conclusion]:
            for sent in _split_sentences(p_item):
                if sent.count("、") > max_enum_pauses:
                    hard_failures.append(
                        f"单句连用 {sent.count('、')} 个顿号报菜名（最多允许 {max_enum_pauses} 个），请只点名 2~3 个代表项并用‘等N款’概括: {sent[:28]}..."
                    )
                    score -= 12.0
                    break

        from zaocha2.editor import ChiefEditor

        if ChiefEditor.BORING_PR_COLON_RE.search(draft.title):
            hard_failures.append(
                f"标题缺乏点击欲（命中新闻通稿式开头‘{draft.title[:12]}’），请改为痛点解脱、省钱反差或好奇心钩子标题"
            )
            score -= 15.0

        # 看客好处、工作/生活场景与前后对比硬门禁
        body_no_img = re.sub(r"\[IMAGE:[^\]]+\]", "", draft.body_markdown)
        benefit_scene_words = (
            "省", "账单", "划算", "便宜", "不用", "不加钱", "免加钱", "一分钱", "额度",
            "开会", "会议", "视频", "录音", "方案", "汇报", "合同", "文档", "表格", "网页",
            "老板", "客户", "上班", "打工", "工作", "生活", "日常", "团队", "加班", "返工",
        )
        hit_benefit_scenes = [w for w in benefit_scene_words if w in body_no_img]
        if len(hit_benefit_scenes) < 2:
            hard_failures.append(
                "正文未写清对看客的实际好处或缺少真实工作/生活场景（如开会、写方案、省钱、日常办公），请结合生活工作场景重写"
            )
            score -= 15.0

        has_before_anchor = any(
            w in body_no_img for w in ("以前", "过去", "原来", "以往", "旧版", "上代", "上一代", "对手", "别家")
        )
        has_after_anchor = any(
            w in body_no_img for w in ("现在", "如今", "这次", "新版", "直接", "今天")
        )
        if not (has_before_anchor and has_after_anchor):
            hard_failures.append(
                "正文缺少鲜明的『以前 vs 现在 / 对手 vs 新版』对比，请把看客以前怎么受罪、现在怎么省事省钱对比讲透"
            )
            score -= 12.0

        from zaocha2.proofreader import check_unpaired_cn_brackets

        bracket_errs = check_unpaired_cn_brackets(f"{draft.title}\n{draft.body_markdown}")
        if bracket_errs:
            hard_failures.append("标点校对未通过: " + "；".join(bracket_errs))
            score -= 10.0

        unverified_nums = FactChecker.verify_article_numbers(draft.body_markdown, pack)
        if unverified_nums:
            hard_failures.append(f"正文出现未在证据包核验的量化数字: {', '.join(unverified_nums[:5])}")
            score -= 20.0

        comp_text = self.compliance.check_text(
            run_id, "final", f"{draft.title}\n{draft.body_markdown}"
        )
        if not comp_text.passed:
            hard_failures.append(f"文本合规审核未通过: {comp_text.summary()}")
            score -= 30.0

        editorial = self._build_editorial_advisory(draft)
        if editorial["jargon_density_per_100_chars"] > 3.5:
            warnings.append(f"英文术语缩写偏密({editorial['jargon_acronym_count']}个)，建议更口语化")

        final_score = max(0.0, round(score, 2))
        passed = (len(hard_failures) == 0) and (final_score >= self.min_qa_score)
        return QAReport(
            passed=passed,
            score=final_score,
            format_compliance_score=final_score,
            editorial_quality_review=editorial,
            hard_failures=hard_failures,
            warnings=warnings,
            metrics={
                "char_count": chars,
                "opening_chars": opening_len,
                "paragraph_count": len(all_paragraphs),
                "cliche_hits": len(cliche_hits),
                "not_but_pattern_count": len(not_but_hits),
                "symmetric_heading_count": len(sym_headings),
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
        hard_failures = list(base.hard_failures)
        warnings = list(base.warnings)
        score = base.format_compliance_score

        covers = [a for a in assets if a.asset_role == "cover"]
        inlines = [a for a in assets if a.asset_role != "cover"]
        charts = [a for a in inlines if a.asset_role == "inline_chart"]
        if len(covers) != 1:
            hard_failures.append(f"封面图数量异常({len(covers)}张，必须为1张)")
            score -= 15.0
        if not (self.min_inline_images <= len(inlines) <= self.max_inline_images):
            hard_failures.append(
                f"正文配图数量不合标({len(inlines)}张，要求 {self.min_inline_images}~{self.max_inline_images} 张)"
            )
            score -= 15.0

        for asset in assets:
            ok, msg = _check_image_integrity(asset.local_path)
            if not ok:
                hard_failures.append(msg)
                score -= 15.0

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
            hard_failures.append(f"AI标识合规终审未通过: {comp_label.summary()}")
            score -= 25.0

        final_score = max(0.0, round(score, 2))
        passed = (len(hard_failures) == 0) and (final_score >= self.min_qa_score)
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
            score=final_score,
            format_compliance_score=final_score,
            editorial_quality_review=base.editorial_quality_review,
            hard_failures=hard_failures,
            warnings=warnings,
            metrics=metrics,
        )
