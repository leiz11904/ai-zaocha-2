"""模块3：国内合规审查引擎（基于独立规则库 compliance_rules.yaml，支持全量审计留痕）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from zaocha2.config import AppConfig
from zaocha2.db import Database


@dataclass
class ComplianceHit:
    rule_id: str
    category: str
    severity: str       # BLOCK | REWRITE | WARN
    matched_keyword: str
    description: str


@dataclass
class ComplianceResult:
    passed: bool
    action: str         # PASS | REWRITE | BLOCK
    hits: list[ComplianceHit] = field(default_factory=list)
    rule_version: str = ""

    def summary(self) -> str:
        if self.passed:
            return f"COMPLIANCE_PASS (version={self.rule_version})"
        parts = [f"{h.rule_id}[{h.severity}]:{h.matched_keyword}" for h in self.hits]
        return f"COMPLIANCE_{self.action} ({'; '.join(parts)})"


class ComplianceEngine:
    """国内合规规则检查引擎，严格执行公共事务许可规避、反标题党、反虚假营销及AI双标识校验。"""

    def __init__(self, config: AppConfig, db: Database) -> None:
        self.config = config
        self.db = db
        self.rule_version = str(config.compliance.get("version", "unknown"))
        self.rules: list[dict[str, Any]] = list(config.compliance.get("rules", []))
        self.ai_labeling: dict[str, Any] = dict(config.compliance.get("ai_labeling", {}))

    def check_text(self, run_id: str, stage: str, text: str) -> ComplianceResult:
        """对选题、标题、正文或视觉提示词执行规则库扫描，并写入审计表。"""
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
                    break  # 同规则命中一次即记录

        if any(h.severity == "BLOCK" for h in hits):
            return ComplianceResult(False, "BLOCK", hits, self.rule_version)
        if any(h.severity == "REWRITE" for h in hits):
            return ComplianceResult(False, "REWRITE", hits, self.rule_version)
        return ComplianceResult(True, "PASS", hits, self.rule_version)

    def verify_ai_labeling_requirements(
        self,
        run_id: str,
        media_assets: list[dict[str, Any]],
        article_html: str,
    ) -> ComplianceResult:
        """终审前校验 GB 45438-2025 AI 双标识与文末说明是否完整。"""
        hits: list[ComplianceHit] = []
        for asset in media_assets:
            if asset.get("source_type") == "ai_generated":
                if not asset.get("ai_labeled") or not asset.get("implicit_meta_hash"):
                    hit = ComplianceHit(
                        rule_id="CN-AIID-001",
                        category="ai_labeling",
                        severity="BLOCK",
                        matched_keyword=str(asset.get("local_path", "unknown_asset")),
                        description="AI生成图片缺少显式角标或GB 45438-2025隐式元数据标识",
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
