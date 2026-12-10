"""模块4：事实核查及来源追溯引擎（强制证据包制度，防止模型编造数字与事实）。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from zaocha2.db import Database, utc_now_iso
from zaocha2.topic_engine import TopicCluster

METRIC_REGEX = re.compile(
    r"(\$\d+(?:\.\d+)?(?:\s*/\s*(?:1M|M|1K|K|image|张|百万tokens?))?|"
    r"\d+(?:\.\d+)?%|"
    r"\d+(?:\.\d+)?[xX倍]|"
    r"\d+(?:\.\d+)?\s*(?:ms|秒|s|GB|MB|K|M|B|亿|万|美元|元|tokens?))",
    re.IGNORECASE,
)


@dataclass
class VerifiedMetric:
    label: str
    value: str
    numeric_value: float
    unit: str
    source_name: str
    source_url: str
    quote: str


@dataclass
class EvidencePack:
    topic_id: int
    topic_title: str
    sources: list[dict[str, str]]
    verified_claims: list[dict[str, str]]
    verified_metrics: list[VerifiedMetric]
    is_sufficient: bool
    reject_reason: str = ""

    def allowed_numbers(self) -> set[str]:
        nums: set[str] = set()
        for m in self.verified_metrics:
            nums.add(str(m.numeric_value).rstrip("0").rstrip("."))
            for tok in re.findall(r"\d+(?:\.\d+)?", m.value):
                nums.add(tok)
        for c in self.verified_claims:
            for tok in re.findall(r"\d+(?:\.\d+)?", c.get("claim", "")):
                nums.add(tok)
        return nums

    def to_prompt_json(self) -> str:
        return json.dumps(
            {
                "topic_title": self.topic_title,
                "sources": self.sources,
                "verified_claims": self.verified_claims,
                "verified_metrics": [
                    {
                        "label": m.label,
                        "value": m.value,
                        "numeric_value": m.numeric_value,
                        "unit": m.unit,
                        "source_name": m.source_name,
                        "source_url": m.source_url,
                    }
                    for m in self.verified_metrics
                ],
            },
            ensure_ascii=False,
            indent=2,
        )


def _extract_numeric_val(raw_val: str) -> tuple[float, str]:
    m = re.search(r"(\d+(?:\.\d+)?)", raw_val)
    if not m:
        return 0.0, ""
    num = float(m.group(1))
    unit = raw_val.replace(m.group(1), "").strip()
    return num, unit


class FactChecker:
    """构建并落库可追溯证据包，校验文稿中数字是否忠实于证据包。"""

    def __init__(self, db: Database, min_distinct_sources: int = 2) -> None:
        self.db = db
        self.min_distinct_sources = min_distinct_sources

    def build_evidence_pack(self, run_id: str, cluster: TopicCluster) -> EvidencePack:
        sources: list[dict[str, str]] = []
        verified_claims: list[dict[str, str]] = []
        verified_metrics: list[VerifiedMetric] = []
        seen_urls: set[str] = set()
        seen_source_names: set[str] = set()
        has_primary = False

        for item in cluster.items:
            if item.source_url not in seen_urls:
                seen_urls.add(item.source_url)
                seen_source_names.add(item.source_name)
                if item.source_tier == "primary_official":
                    has_primary = True
                sources.append(
                    {
                        "source_name": item.source_name,
                        "source_tier": item.source_tier,
                        "source_url": item.source_url,
                        "published_at": item.published_at,
                        "license_note": item.license_note,
                    }
                )

            text = f"{item.title}。{item.summary}".strip()
            verified_claims.append(
                {
                    "claim": text[:280],
                    "source_name": item.source_name,
                    "source_url": item.source_url,
                }
            )

            for match in METRIC_REGEX.finditer(text):
                raw_val = match.group(1).strip()
                num, unit = _extract_numeric_val(raw_val)
                start = max(0, match.start() - 28)
                end = min(len(text), match.end() + 28)
                quote = text[start:end].strip()
                label = quote[:24]
                verified_metrics.append(
                    VerifiedMetric(
                        label=label,
                        value=raw_val,
                        numeric_value=num,
                        unit=unit,
                        source_name=item.source_name,
                        source_url=item.source_url,
                        quote=quote,
                    )
                )

        sufficient = len(seen_source_names) >= self.min_distinct_sources and has_primary
        reject_reason = ""
        if not has_primary:
            reject_reason = "缺少一手官方信源（primary_official），拒绝基于二手搬运写作"
        elif len(seen_source_names) < self.min_distinct_sources:
            reject_reason = f"独立信源仅 {len(seen_source_names)} 个，低于最低要求 {self.min_distinct_sources} 个"

        pack = EvidencePack(
            topic_id=cluster.cluster_id or 0,
            topic_title=cluster.cluster_title,
            sources=sources,
            verified_claims=verified_claims,
            verified_metrics=verified_metrics[:20],
            is_sufficient=sufficient,
            reject_reason=reject_reason,
        )

        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO evidence_packs
                (run_id, topic_id, sources_json, verified_claims_json, verified_metrics_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    pack.topic_id,
                    json.dumps(pack.sources, ensure_ascii=False),
                    json.dumps(pack.verified_claims, ensure_ascii=False),
                    json.dumps(
                        [
                            {
                                "label": m.label,
                                "value": m.value,
                                "numeric_value": m.numeric_value,
                                "unit": m.unit,
                                "source_name": m.source_name,
                                "source_url": m.source_url,
                                "quote": m.quote,
                            }
                            for m in pack.verified_metrics
                        ],
                        ensure_ascii=False,
                    ),
                    utc_now_iso(),
                ),
            )
        return pack

    @staticmethod
    def verify_article_numbers(article_text: str, pack: EvidencePack) -> list[str]:
        """
        检查正文中的量化指标数字是否均存在于证据包中，防止模型编造虚假跑分或价格。
        忽略常见序号/年份/自然小整数（1-10、2024-2027）。
        """
        allowed = pack.allowed_numbers()
        benign = {str(i) for i in range(0, 11)} | {"2024", "2025", "2026", "2027", "24", "30", "100"}
        unverified: list[str] = []

        for m in METRIC_REGEX.finditer(article_text):
            raw = m.group(1)
            for num in re.findall(r"\d+(?:\.\d+)?", raw):
                norm = num.rstrip("0").rstrip(".") if "." in num else num
                if norm not in allowed and num not in allowed and norm not in benign:
                    unverified.append(raw)
                    break
        return unverified
