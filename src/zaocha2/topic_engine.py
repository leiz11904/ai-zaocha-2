"""模块2：事件聚类、爆款选题评分与 30 天选题去重引擎（低内存纯 Python 实现）。"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from zaocha2.collector import RawItem
from zaocha2.config import AppConfig
from zaocha2.db import Database

# 关键 AI 实体与事件动作词表（用于精准聚类与实质性进展判定）
ENTITY_PATTERN = re.compile(
    r"\b(openai|gpt-?[\d\.a-z]+|o[134]-?[a-z]*|anthropic|claude[\s\-]?[\d\.a-z]*|"
    r"google|deepmind|gemini[\s\-]?[\d\.a-z]*|nano\s*banana[\s\d\.]*|"
    r"deepseek[\s\-]?[a-z\d\.]*|qwen[\s\-]?[\d\.a-z]*|kimi[\s\-]?[a-z\d\.]*|"
    r"llama[\s\-]?[\d\.a-z]*|mistral[\s\-]?[\d\.a-z]*|cursor|windsurf|devin|"
    r"sora|veo|midjourney|hugging\s*face|nvidia|cuda|vllm|ollama|mcp|openclaw)\b"
    r"|(通义千问|深度求索|智谱|豆包|月之暗面|混元|文心|阶跃星辰|稀宇|可灵|即梦)",
    re.IGNORECASE,
)

BREAKTHROUGH_KEYWORDS = [
    "open source", "open-source", "open weights", "开源", "发布", "release", "launch",
    "price cut", "降价", "腰斩", "免费", "free", "api", "benchmark", "sota",
    "reasoning", "agent", "coding", "multimodal", "context", "1m", "real-time", "突破",
]

READER_VALUE_KEYWORDS = [
    "developer", "coding", "workflow", "local", "free", "price", "cost", "api",
    "browser", "excel", "office", "video", "image", "cli", "plugin", "工具",
    "效率", "实用", "实测", "开发者", "职场", "成本", "本地部署", "免费用",
]

DATA_VISUAL_PATTERN = re.compile(
    r"(\$\d+(?:\.\d+)?|\d+(?:\.\d+)?%|\d+(?:\.\d+)?x|\d+[KMB]\b|\d+\s*tokens?|"
    r"benchmark|swe-bench|mmlu|gpqa|aime|价格|降幅|速度|吞吐|延迟|跑分|对比)",
    re.IGNORECASE,
)

SUBSTANTIVE_PROGRESS_KEYWORDS = [
    "open source", "open-source", "open weights", "api available", "generally available",
    "ga release", "price cut", "正式开源", "正式发布", "开放api", "全量开放", "降价",
    "实测", "benchmark", "v2", "v3", "2.0", "2.1", "3.0", "4.0",
]


@dataclass
class TopicCluster:
    cluster_id: int | None
    cluster_title: str
    entity_fingerprint: str
    items: list[RawItem]
    score_total: float
    score_breakdown: dict[str, float]
    dedup_status: str = "PASS"          # PASS | PASS_SUBSTANTIVE_UPDATE | DUPLICATE_BLOCKED
    dedup_reason: str = ""
    compliance_status: str = "PENDING"
    topic_hash: str = field(default="")

    def __post_init__(self) -> None:
        if not self.topic_hash:
            base = f"{self.entity_fingerprint}|{self.cluster_title.lower()[:80]}"
            self.topic_hash = hashlib.sha256(base.encode("utf-8")).hexdigest()[:24]


def _extract_entities(text: str) -> list[str]:
    matches = ENTITY_PATTERN.findall(text)
    entities: set[str] = set()
    for m in matches:
        token = (m[0] or m[1]).strip().lower()
        token = re.sub(r"\s+", " ", token)
        if token:
            entities.add(token)
    return sorted(entities)


def _tokenize(text: str) -> Counter[str]:
    text_l = text.lower()
    en_words = re.findall(r"[a-z0-9][a-z0-9\-\.]{1,}", text_l)
    zh_chars = re.findall(r"[\u4e00-\u9fff]", text_l)
    zh_bigrams = [zh_chars[i] + zh_chars[i + 1] for i in range(len(zh_chars) - 1)]
    return Counter(en_words + zh_bigrams)


def _cosine_sim(a: Counter[str], b: Counter[str]) -> float:
    if not a or not b:
        return 0.0
    common = set(a.keys()) & set(b.keys())
    dot = sum(a[k] * b[k] for k in common)
    norm_a = math.sqrt(sum(v * v for v in a.values()))
    norm_b = math.sqrt(sum(v * v for v in b.values()))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


class TopicEngine:
    """事件聚类、爆款选题评分与 30 天去重引擎。"""

    def __init__(self, config: AppConfig, db: Database) -> None:
        self.config = config
        self.db = db
        ed = config.editorial_style.get("editorial", {})
        self.min_topic_score = float(ed.get("min_topic_score", 72.0))
        self.dedup_window_days = int(ed.get("dedup_window_days", 30))

    def cluster_items(self, items: list[RawItem], sim_threshold: float = 0.28) -> list[list[RawItem]]:
        """轻量贪心聚类：实体重叠 + 词袋余弦相似度，零额外内存开销。"""
        clusters: list[list[RawItem]] = []
        cluster_vecs: list[Counter[str]] = []
        cluster_ents: list[set[str]] = []

        for item in items:
            text = f"{item.title} {item.summary}"
            vec = _tokenize(text)
            ents = set(_extract_entities(text))

            best_idx = -1
            best_score = 0.0
            for idx, c_vec in enumerate(cluster_vecs):
                sim = _cosine_sim(vec, c_vec)
                ent_overlap = len(ents & cluster_ents[idx])
                combined = sim + (0.22 if ent_overlap >= 2 else (0.12 if ent_overlap == 1 else 0.0))
                if combined > best_score:
                    best_score = combined
                    best_idx = idx

            if best_idx >= 0 and best_score >= sim_threshold:
                clusters[best_idx].append(item)
                cluster_vecs[best_idx].update(vec)
                cluster_ents[best_idx].update(ents)
            else:
                clusters.append([item])
                cluster_vecs.append(vec)
                cluster_ents.append(ents)

        return clusters

    def _score_cluster(
        self,
        group: list[RawItem],
        now_utc: datetime,
    ) -> tuple[float, dict[str, float]]:
        combined_text = " ".join(f"{it.title} {it.summary}" for it in group)
        lower_text = combined_text.lower()

        # 1. 信息增量与突破性 (30分)
        bt_hits = sum(1 for kw in BREAKTHROUGH_KEYWORDS if kw in lower_text)
        has_primary = any(it.source_tier == "primary_official" for it in group)
        score_delta = min(30.0, 10.0 + bt_hits * 4.5 + (6.0 if has_primary else 0.0))

        # 2. 读者切身相关性 (25分)
        rv_hits = sum(1 for kw in READER_VALUE_KEYWORDS if kw in lower_text)
        score_reader = min(25.0, 7.0 + rv_hits * 3.8)

        # 3. 多源共振热度 (20分)
        distinct_sources = len({it.source_name for it in group})
        distinct_tiers = len({it.source_tier for it in group})
        score_resonance = min(20.0, distinct_sources * 5.5 + (distinct_tiers - 1) * 4.5)

        # 4. 视觉化与真实数据对比潜力 (15分)
        data_hits = len(DATA_VISUAL_PATTERN.findall(combined_text))
        score_visual = min(15.0, 4.0 + data_hits * 3.2)

        # 5. 时效窗口 (10分)
        newest_age_h = 36.0
        for it in group:
            try:
                dt = datetime.fromisoformat(it.published_at.replace("Z", "+00:00"))
                age_h = max(0.0, (now_utc - dt).total_seconds() / 3600.0)
                newest_age_h = min(newest_age_h, age_h)
            except ValueError:
                pass
        if newest_age_h <= 12:
            score_recency = 10.0
        elif newest_age_h <= 24:
            score_recency = 8.5
        elif newest_age_h <= 36:
            score_recency = 6.5
        else:
            score_recency = 3.0

        breakdown = {
            "info_delta_30": round(score_delta, 2),
            "reader_value_25": round(score_reader, 2),
            "multi_source_20": round(score_resonance, 2),
            "visual_data_15": round(score_visual, 2),
            "recency_10": round(score_recency, 2),
        }
        return round(sum(breakdown.values()), 2), breakdown

    def _check_30d_dedup(
        self,
        title: str,
        entity_fingerprint: str,
        combined_text: str,
        recent_topics: list[dict[str, Any]],
    ) -> tuple[str, str]:
        """30天选题去重：实体或语义高度重合时默认拦截，仅当存在实质性进展时放行。"""
        cand_ents = set(e for e in entity_fingerprint.split(",") if e)
        cand_vec = _tokenize(f"{title} {combined_text[:300]}")
        lower_text = f"{title} {combined_text}".lower()

        for old in recent_topics:
            old_ents = set(e for e in str(old.get("entity_fingerprint", "")).split(",") if e)
            old_title = str(old.get("title", ""))
            old_facts = " ".join(json.loads(old.get("key_facts_json") or "[]"))
            old_vec = _tokenize(f"{old_title} {old_facts}")

            ent_overlap = len(cand_ents & old_ents)
            ent_jaccard = (
                ent_overlap / len(cand_ents | old_ents)
                if (cand_ents and old_ents)
                else 0.0
            )
            text_sim = _cosine_sim(cand_vec, old_vec)

            if ent_jaccard >= 0.5 or (ent_overlap >= 1 and min(len(cand_ents), len(old_ents)) == 1) or text_sim >= 0.45:
                # 检查是否存在相对旧报道的实质性新进展
                old_lower = f"{old_title} {old_facts}".lower()
                new_progress_signals = [
                    kw
                    for kw in SUBSTANTIVE_PROGRESS_KEYWORDS
                    if kw in lower_text and kw not in old_lower
                ]
                if len(new_progress_signals) >= 2:
                    return (
                        "PASS_SUBSTANTIVE_UPDATE",
                        f"与近30天历史选题《{old_title[:24]}》相关，但检测到实质性新进展信号: {', '.join(new_progress_signals[:3])}",
                    )
                return (
                    "DUPLICATE_BLOCKED",
                    f"命中30天去重：与历史选题《{old_title[:24]}》高度重合(ent={ent_jaccard:.2f}, sim={text_sim:.2f})且无充分实质性进展",
                )

        return "PASS", "30天内无重复选题"

    def rank_and_dedup(
        self,
        run_id: str,
        items: list[RawItem],
        now_utc: datetime | None = None,
    ) -> list[TopicCluster]:
        now = now_utc or datetime.now(timezone.utc)
        groups = self.cluster_items(items)
        recent_topics = self.db.get_recent_published_topics(days=self.dedup_window_days)

        ranked: list[TopicCluster] = []
        for group in groups:
            # 优先选择一级官方源标题作为簇代表标题
            group_sorted = sorted(
                group,
                key=lambda x: (0 if x.source_tier == "primary_official" else 1, -x.weight),
            )
            rep_title = group_sorted[0].title
            combined_text = " ".join(f"{it.title} {it.summary}" for it in group_sorted)
            entities = _extract_entities(combined_text)
            entity_fp = ",".join(entities[:6]) if entities else rep_title.lower()[:32]

            score_total, breakdown = self._score_cluster(group_sorted, now)
            dedup_status, dedup_reason = self._check_30d_dedup(
                rep_title, entity_fp, combined_text, recent_topics
            )
            ranked.append(
                TopicCluster(
                    cluster_id=None,
                    cluster_title=rep_title,
                    entity_fingerprint=entity_fp,
                    items=group_sorted,
                    score_total=score_total,
                    score_breakdown=breakdown,
                    dedup_status=dedup_status,
                    dedup_reason=dedup_reason,
                )
            )

        ranked.sort(key=lambda c: c.score_total, reverse=True)

        with self.db.transaction() as conn:
            for c in ranked:
                cur = conn.execute(
                    """
                    INSERT INTO topic_clusters
                    (run_id, cluster_title, entity_fingerprint, score_total,
                     score_breakdown_json, compliance_status, dedup_status, dedup_reason, item_ids_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        c.cluster_title,
                        c.entity_fingerprint,
                        c.score_total,
                        json.dumps(c.score_breakdown, ensure_ascii=False),
                        c.compliance_status,
                        c.dedup_status,
                        c.dedup_reason,
                        json.dumps([it.source_url for it in c.items], ensure_ascii=False),
                    ),
                )
                c.cluster_id = int(cur.lastrowid)

        return ranked
