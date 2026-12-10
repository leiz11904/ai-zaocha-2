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
    score: float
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
            # 检查是否为纯色坏图（标准差接近 0）
            stat = ImageStat.Stat(img.convert("RGB"))
            if max(stat.stddev) < 2.0:
                return False, f"图片疑似纯色坏图(stddev={max(stat.stddev):.2f}): {p.name}"
    except Exception as exc:
        return False, f"图片损坏无法解析({p.name}): {exc}"
    return True, "OK"


class QualityReviewer:
    """
    图文质量终审门禁：
    1. 确定性硬指标（字数、开头长度、段落句数、重复度、AI套话、事实数字核验、图片数量与完整性、合规红线、GB 45438-2025标识）
    2. 综合分 <80 或任意硬指标失败直接判不通过，宁缺毋滥，绝不降级输出低质量草稿。
    """

    def __init__(self, config: AppConfig, compliance: ComplianceEngine) -> None:
        self.config = config
        self.compliance = compliance
        ed = config.editorial_style.get("editorial", {})
        self.normal_min_chars = int(ed.get("normal_min_chars", 500))
        self.normal_max_chars = int(ed.get("normal_max_chars", 800))
        self.special_max_chars = int(ed.get("special_max_chars", 1200))
        self.max_opening_chars = int(ed.get("max_opening_chars", 80))
        self.max_sentences_per_para = int(ed.get("max_sentences_per_paragraph", 3))
        self.title_hard_max = int(ed.get("title_hard_max_chars", 28))
        self.min_inline_images = int(ed.get("min_inline_images", 6))
        self.max_inline_images = int(ed.get("max_inline_images", 9))
        self.min_qa_score = float(ed.get("min_qa_score", 80.0))

        self.banned_cliches: list[str] = list(config.banned_cliches.get("banned_cliches", []))
        self.banned_openings: list[str] = list(config.banned_cliches.get("banned_openings", []))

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
        hard_failures: list[str] = []
        warnings: list[str] = []
        score = 100.0

        # 1. 标题长度与合规
        if len(draft.title.strip()) > self.title_hard_max:
            hard_failures.append(f"标题超长({len(draft.title)}字 > {self.title_hard_max}字)")
            score -= 15.0

        # 2. 正文字数区间
        max_allowed = self.special_max_chars if is_special_topic else self.normal_max_chars
        chars = count_chinese_body_chars(draft.body_markdown)
        if chars < self.normal_min_chars:
            hard_failures.append(f"正文字数不足({chars}字 < {self.normal_min_chars}字)")
            score -= 20.0
        elif chars > max_allowed:
            hard_failures.append(f"正文字数超标({chars}字 > {max_allowed}字)")
            score -= 15.0

        # 3. 开头 <=80 字 & 禁止套路开头
        opening_len = count_chinese_body_chars(draft.opening)
        if opening_len > self.max_opening_chars:
            hard_failures.append(f"开头过长({opening_len}字 > {self.max_opening_chars}字)")
            score -= 12.0
        for bo in self.banned_openings:
            if bo in draft.opening:
                hard_failures.append(f"开头命中禁止套话: {bo}")
                score -= 15.0

        # 4. 每段 1~3 句话 & 禁止观点重复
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

        # 5. AI 套话黑名单
        cliche_hits = [c for c in self.banned_cliches if c in draft.body_markdown]
        if cliche_hits:
            hard_failures.append(f"正文命中 AI 套话: {', '.join(cliche_hits)}")
            score -= 10.0 * len(cliche_hits)

        # 6. 事实数字防幻觉核验
        unverified_nums = FactChecker.verify_article_numbers(draft.body_markdown, pack)
        if unverified_nums:
            hard_failures.append(f"正文出现未在证据包核验的量化数字: {', '.join(unverified_nums[:5])}")
            score -= 20.0

        # 7. 图片数量、完整性与真实数据图要求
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
        if len(charts) < 1:
            warnings.append("未包含真实数据图表，建议至少附带 1 张实测数据图")
            score -= 5.0

        for asset in assets:
            ok, msg = _check_image_integrity(asset.local_path)
            if not ok:
                hard_failures.append(msg)
                score -= 15.0

        # 8. 国内合规终审 + GB 45438-2025 AI双标识终审
        comp_text = self.compliance.check_text(
            run_id, "final", f"{draft.title}\n{draft.body_markdown}"
        )
        if not comp_text.passed:
            hard_failures.append(f"文本合规终审未通过: {comp_text.summary()}")
            score -= 30.0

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
        return QAReport(
            passed=passed,
            score=final_score,
            hard_failures=hard_failures,
            warnings=warnings,
            metrics={
                "char_count": chars,
                "opening_chars": opening_len,
                "paragraph_count": len(all_paragraphs),
                "cover_count": len(covers),
                "inline_image_count": len(inlines),
                "chart_count": len(charts),
                "cliche_hits": len(cliche_hits),
                "unverified_numbers": len(unverified_nums),
            },
        )
