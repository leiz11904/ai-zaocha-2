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
    """构建并落库可追溯证据包，支持真实抓取一手官方原文段落，校验文稿中数字是否忠实于证据包。"""

    def __init__(self, db: Database, min_distinct_sources: int = 2) -> None:
        self.db = db
        self.min_distinct_sources = min_distinct_sources

    @staticmethod
    def _fetch_official_excerpts(url: str, max_chars: int = 3200) -> list[str]:
        """零浏览器轻量抓取一手官方页面正文段落，提供可追溯原文依据。"""
        import httpx
        from bs4 import BeautifulSoup

        try:
            with httpx.Client(
                timeout=12.0,
                follow_redirects=True,
                headers={"User-Agent": "AI-Zaocha2-Bot/2.0 (+https://github.com/leiz11904/ai-zaocha-2)"},
            ) as client:
                resp = client.get(url)
                resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "lxml")
            for tag in soup(["script", "style", "nav", "footer", "header", "noscript"]):
                tag.decompose()
            excerpts: list[str] = []
            total = 0
            for p in soup.find_all(["p", "li", "h2", "h3"]):
                txt = " ".join(p.get_text(" ", strip=True).split())
                if len(txt) < 35:
                    continue
                excerpts.append(txt[:450])
                total += len(txt)
                if total >= max_chars:
                    break
            return excerpts
        except Exception:
            return []

    def build_evidence_pack(
        self,
        run_id: str,
        cluster: TopicCluster,
        *,
        fetch_live_sources: bool = False,
    ) -> EvidencePack:
        sources: list[dict[str, str]] = []
        verified_claims: list[dict[str, str]] = []
        verified_metrics: list[VerifiedMetric] = []
        seen_urls: set[str] = set()
        seen_source_names: set[str] = set()
        has_primary = False
        fetched_primary_paragraphs = 0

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
                        "source_class": getattr(item, "source_class", "official_release"),
                        "source_url": item.source_url,
                        "published_at": item.published_at,
                        "license_note": item.license_note,
                    }
                )

            base_text = f"{item.title}。{item.summary}".strip()
            verified_claims.append(
                {
                    "claim": base_text[:320],
                    "source_name": item.source_name,
                    "source_url": item.source_url,
                    "evidence_type": "rss_or_api_summary",
                }
            )

            # 实时生产时，对一手官方源抓取可追溯的真实原文段落
            full_chunks = [base_text]
            if fetch_live_sources and item.source_tier == "primary_official" and fetched_primary_paragraphs < 12:
                excerpts = self._fetch_official_excerpts(item.source_url)
                for ex in excerpts[:10]:
                    verified_claims.append(
                        {
                            "claim": ex,
                            "source_name": item.source_name,
                            "source_url": item.source_url,
                            "evidence_type": "fetched_official_verbatim_excerpt",
                        }
                    )
                    full_chunks.append(ex)
                    fetched_primary_paragraphs += 1

            for chunk in full_chunks:
                for match in METRIC_REGEX.finditer(chunk):
                    raw_val = match.group(1).strip()
                    num, unit = _extract_numeric_val(raw_val)
                    start = max(0, match.start() - 28)
                    end = min(len(chunk), match.end() + 28)
                    quote = chunk[start:end].strip()
                    verified_metrics.append(
                        VerifiedMetric(
                            label=quote[:28],
                            value=raw_val,
                            numeric_value=num,
                            unit=unit,
                            source_name=item.source_name,
                            source_url=item.source_url,
                            quote=quote,
                        )
                    )

        # 满足 >=2 个独立信源且含一手源，或在实时抓取中已拿到 >=4 段一手官方原文依据
        sufficient = has_primary and (
            len(seen_source_names) >= self.min_distinct_sources
            or (fetch_live_sources and fetched_primary_paragraphs >= 4)
        )
        reject_reason = ""
        if not has_primary:
            reject_reason = "缺少一手官方信源（primary_official），拒绝基于二手搬运写作"
        elif not sufficient:
            reject_reason = f"独立信源仅 {len(seen_source_names)} 个且未抓取到足够一手官方原文段落"

        pack = EvidencePack(
            topic_id=cluster.cluster_id or 0,
            topic_title=cluster.cluster_title,
            sources=sources,
            verified_claims=verified_claims[:18],
            verified_metrics=verified_metrics[:24],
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
