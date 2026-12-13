"""模块3：国内合规审查引擎 + 独立公众号内容定位门禁（与爆款评分完全解耦，全量审计留痕）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from zaocha2.config import AppConfig
from zaocha2.db import Database


@dataclass
class ComplianceHit:
    rule_id: str
    category: str
    severity: str       # BLOCK | REWRITE | WARN | OFF_POSITIONING
    matched_keyword: str
    description: str


@dataclass
class ComplianceResult:
    passed: bool
    action: str         # PASS | REWRITE | BLOCK | OFF_POSITIONING
    hits: list[ComplianceHit] = field(default_factory=list)
    rule_version: str = ""

    def summary(self) -> str:
        if self.passed:
            return f"COMPLIANCE_PASS (version={self.rule_version})"
        parts = [f"{h.rule_id}[{h.severity}]:{h.matched_keyword}" for h in self.hits]
        return f"COMPLIANCE_{self.action} ({'; '.join(parts)})"


class ComplianceEngine:
    """国内合规规则检查引擎，并独立执行公众号内容定位过滤，拒绝不合规及偏离定位选题。"""

    def __init__(self, config: AppConfig, db: Database) -> None:
        self.config = config
        self.db = db
        self.rule_version = str(config.compliance.get("version", "unknown"))
        self.rules: list[dict[str, Any]] = list(config.compliance.get("rules", []))
        self.positioning_rules: list[dict[str, Any]] = list(
            config.compliance.get("positioning_filter", {}).get("reject_rules", [])
        )
        self.ai_labeling: dict[str, Any] = dict(config.compliance.get("ai_labeling", {}))

    def check_text(self, run_id: str, stage: str, text: str) -> ComplianceResult:
        """对选题、标题、正文或视觉提示词执行国内法规红线扫描，并写入审计表。"""
        lower_text = text.lower()
        hits: list[ComplianceHit] = []

        for rule in self.rules:
            stages = rule.get("stages", [])
            if stage not in stages:
                continue
            for kw in rule.get("keywords", []):
                kw_s = str(kw).strip()
                if kw_s and kw_s.lower() in lower_text:
                    hit = ComplianceHit(
                        rule_id=str(rule["rule_id"]),
                        category=str(rule.get("category", "")),
                        severity=str(rule.get("severity", "BLOCK")).upper(),
                        matched_keyword=kw_s,
                        description=str(rule.get("description", "")),
                    )
                    hits.append(hit)
                    self.db.log_compliance(
                        run_id=run_id,
                        stage=stage,
                        rule_id=hit.rule_id,
                        action=hit.severity,
                        matched_snippet=kw_s,
                    )
                    break

        if any(h.severity == "BLOCK" for h in hits):
            return ComplianceResult(False, "BLOCK", hits, self.rule_version)
        if any(h.severity == "REWRITE" for h in hits):
            return ComplianceResult(False, "REWRITE", hits, self.rule_version)
        return ComplianceResult(True, "PASS", hits, self.rule_version)

    def check_positioning(
        self,
        run_id: str,
        text: str,
        source_tiers: set[str] | None = None,
    ) -> ComplianceResult:
        """
        独立于合规与评分的「内容定位门禁」：
        直接淘汰企业公关/安全公益合作/高管人事/无落地价值的纯理论论文等偏离本号定位的选题。
        """
        lower_text = text.lower()
        tiers = source_tiers or set()
        hits: list[ComplianceHit] = []

        for rule in self.positioning_rules:
            rule_id = str(rule["rule_id"])
            desc = str(rule.get("description", ""))

            # 1. 关键词直接淘汰（如企业公关、安全公益合作、人事变动）
            for kw in rule.get("keywords", []):
                kw_s = str(kw).strip()
                if kw_s and kw_s.lower() in lower_text:
                    hit = ComplianceHit(
                        rule_id=rule_id,
                        category="off_positioning",
                        severity="OFF_POSITIONING",
                        matched_keyword=kw_s,
                        description=desc,
                    )
                    hits.append(hit)
                    self.db.log_compliance(run_id, "positioning", rule_id, "OFF_POSITIONING", kw_s)
                    break

            # 2. 学术纯理论论文过滤（仅当全部来源为 academic 且缺少工程/开源/工具落地信号时淘汰）
            apply_tiers = set(rule.get("apply_to_tiers", []))
            if apply_tiers and tiers and tiers.issubset(apply_tiers):
                req_signals = [str(s).lower() for s in rule.get("require_any_practical_signal", [])]
                if req_signals and not any(sig in lower_text for sig in req_signals):
                    hit = ComplianceHit(
                        rule_id=rule_id,
                        category="off_positioning",
                        severity="OFF_POSITIONING",
                        matched_keyword="pure_academic_no_practical_signal",
                        description=desc,
                    )
                    hits.append(hit)
                    self.db.log_compliance(
                        run_id, "positioning", rule_id, "OFF_POSITIONING", hit.matched_keyword
                    )

        if hits:
            return ComplianceResult(False, "OFF_POSITIONING", hits, self.rule_version)
        return ComplianceResult(True, "PASS", [], self.rule_version)

    def verify_ai_labeling_requirements(
        self,
        run_id: str,
        media_assets: list[dict[str, Any]],
        article_html: str,
    ) -> ComplianceResult:
        """终审前校验 GB 45438-2025 AI 隐式元数据标识与文末说明是否完整。"""
        hits: list[ComplianceHit] = []
        require_badge = bool(self.ai_labeling.get("require_explicit_image_badge", False))
        for asset in media_assets:
            if asset.get("source_type") == "ai_generated":
                missing_implicit = not asset.get("implicit_meta_hash")
                missing_badge = require_badge and not asset.get("ai_labeled")
                if missing_implicit or missing_badge:
                    hit = ComplianceHit(
                        rule_id="CN-AIID-001",
                        category="ai_labeling",
                        severity="BLOCK",
                        matched_keyword=str(asset.get("local_path", "unknown_asset")),
                        description="AI生成图片缺少GB 45438-2025隐式元数据标识或必需显式标识",
                    )
                    hits.append(hit)
                    self.db.log_compliance(
                        run_id, "final", hit.rule_id, "BLOCK", hit.matched_keyword
                    )

        footer_notice = str(self.ai_labeling.get("article_footer_notice", ""))
        if footer_notice and "AI" not in article_html:
            hit = ComplianceHit(
                rule_id="CN-AIID-002",
                category="ai_labeling",
                severity="BLOCK",
                matched_keyword="missing_article_ai_notice",
                description="正文末尾缺少 AI 辅助创作说明条",
            )
            hits.append(hit)
            self.db.log_compliance(run_id, "final", hit.rule_id, "BLOCK", hit.matched_keyword)

        if hits:
            return ComplianceResult(False, "BLOCK", hits, self.rule_version)
        return ComplianceResult(True, "PASS", [], self.rule_version)
