"""模块2：事件聚类、6维爆款选题评分（拒绝转载数等同热度）与 30 天选题去重引擎。"""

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

ENTITY_PATTERN = re.compile(
    r"\b(openai|gpt-?[\d\.a-z]+|o[134]-?[a-z]*|anthropic|claude[\s\-]?[\d\.a-z]*|"
    r"google|deepmind|gemini[\s\-]?[\d\.a-z]*|google\s*ai\s*ultra|nano\s*banana[\s\d\.]*|"
    r"antigravity|notebooklm|perplexity|grok[\s\-]?[\d\.a-z]*|manus|"
    r"deepseek[\s\-]?[a-z\d\.]*|qwen[\s\-]?[\d\.a-z]*|kimi[\s\-]?[a-z\d\.]*|"
    r"llama[\s\-]?[\d\.a-z]*|mistral[\s\-]?[\d\.a-z]*|cursor|windsurf|devin|codex|cline|"
    r"sora|veo|midjourney|hugging\s*face|nvidia|gb10|dgx\s*spark|rtx\s*\d+[a-z]*|"
    r"blackwell|cuda|vllm|ollama|llama\.cpp|mcp|openclaw)\b"
    r"|(通义千问|深度求索|智谱|豆包|月之暗面|混元|文心|阶跃星辰|稀宇|可灵|即梦)",
    re.IGNORECASE,
)

# 维度1：产品发布 / 编程工具 / 开源权重 / AI硬件实测 / 会员权益 / 价格变动
PRODUCT_PRACTICAL_SIGNALS = [
    "open source", "open-source", "open weights", "开源", "release", "v0.", "v1.", "v2.",
    "coding agent", "claude code", "codex", "cursor", "antigravity", "cli", "sdk", "api", "plugin",
    "mobile app", "android", "ios", "iphone", "手机版", "客户端", "上线",
    "dgx spark", "gb10", "rtx", "blackwell", "apple silicon", "local", "本地部署", "实测",
    "hands-on", "benchmark", "throughput", "tok/s", "latency", "quantization", "fp8",
    "ultra", "pro plan", "subscription", "third-party", "credits", "quota", "权益", "会员",
    "price cut", "pricing", "降价", "免费", "free tier", "cost",
]

# 维度2：信息差与读者切身价值（今天就能用/省钱/拿到权益/工程避坑/C端交互大升级）
INFO_GAP_AND_VALUE_SIGNALS = [
    "third-party", "membership", "ultra", "free", "price", "cost", "save", "credits", "quota",
    "how to", "hands-on", "real-world", "tested", "实测", "对比", "省钱", "权益", "门槛",
    "workflow", "developer", "local", "consumer gpu", "single gpu", "gb10", "mac mini",
    "open weights", "self-host", "replace", "migration", "升级", "降本", "提速",
    "full-duplex", "real-time", "realtime", "voice", "video", "live", "multimodal",
    "rolling out", "available now", "agent", "browser", "assistant",
    "mobile app", "android", "ios", "iphone", "手机", "远程",
]

DATA_VISUAL_PATTERN = re.compile(
    r"(\$\d+(?:\.\d+)?|\d+(?:\.\d+)?%|\d+(?:\.\d+)?[xX倍]|\d+(?:\.\d+)?\s*(?:tok/s|tokens?/s|ms|GB|TB|K|M|B)\b|"
    r"benchmark|swe-bench|mmlu|gpqa|aime|价格|降幅|速度|吞吐|延迟|跑分|对比|实测)",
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
    positioning_status: str = "PENDING"
    topic_hash: str = field(default="")

    def __post_init__(self) -> None:
        if not self.topic_hash:
            base = f"{self.entity_fingerprint}|{self.cluster_title.lower()[:80]}"
            self.topic_hash = hashlib.sha256(base.encode("utf-8")).hexdigest()[:24]


BOILERPLATE_STOPWORDS = {
    "hugging", "face", "trending", "open", "model", "weights", "trendingscore",
    "likes", "downloads", "tags", "transformers", "safetensors", "official",
    "release", "text-generation", "image-text-to-text",
    # HN 统一摘要模板词：严禁把不同 HN 讨论帖粘成雪球簇或误命中 30 天去重
    "hacker", "news", "real", "community", "discussion", "points", "comments",
    "https", "http", "news.ycombinator.com", "ycombinator", "item", "url",
}

# 宽泛的平台名或大厂名：不能仅凭单个平台/厂商词在文本毫无相似度的情况下误杀不同模型或不同事件
BROAD_PLATFORM_OR_VENDOR_ENTS = {
    "hugging face", "google", "openai", "anthropic", "meta", "microsoft",
    "apple", "nvidia", "deepmind", "mistralai", "deepseek-ai", "github",
}

FLAGSHIP_LAUNCH_PATTERN = re.compile(
    r"\b(introducing\s+(?:google\s+|openai\s+|anthropic\s+)?(?:gpt|claude|gemini|antigravity|voyager|o\d|sora|veo|codex|deepseek|qwen)|"
    r"antigravity\s+(?:on\s+android|mobile|app|2\.0)|"
    r"gpt-[567](?:\.\d+)?|gpt-(?:ada|live|omni)(?:-[\d\.]+)?|"
    r"claude[\s\-]?(?:4|4\.5|5|5\.5|5\.6|opus|sonnet|duet)|"
    r"gemini[\s\-]?[345](?:\.\d+)?|deepseek[\s\-]?(?:v3|v4|r2|r3)|"
    r"qwen[\s\-]?[34](?:\.\d+)?|kimi[\s\-]?k\d|minimax|step-[23])\b",
    re.IGNORECASE,
)


def _norm_hyphens(text: str) -> str:
    return re.sub(r"[\u2010-\u2015\u2212]", "-", text)


def _extract_entities(text: str) -> list[str]:
    matches = ENTITY_PATTERN.findall(_norm_hyphens(text))
    entities: set[str] = set()
    for m in matches:
        token = (m[0] or m[1]).strip().lower()
        token = re.sub(r"\s+", " ", token)
        if token:
            entities.add(token)
    return sorted(entities)


def _hf_repo_model_stem(url: str) -> str:
    m = re.match(r"^https?://huggingface\.co/([^/]+)/([^/?#]+)$", url.strip(), re.IGNORECASE)
    if not m or m.group(1).lower() in ("blog", "spaces", "datasets", "docs", "papers"):
        return ""
    # 取主模型家族词根，如 Qwen4-35B-A3B-Strata -> qwen4-35b
    parts = _norm_hyphens(m.group(2).lower()).split("-")
    return "-".join(parts[:2]) if len(parts) >= 2 else parts[0]


def _tokenize(text: str) -> Counter[str]:
    text_l = _norm_hyphens(text.lower())
    en_words = [
        w for w in re.findall(r"[a-z0-9][a-z0-9\-\.]{1,}", text_l)
        if w not in BOILERPLATE_STOPWORDS
    ]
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
    """事件聚类、6维爆款选题评分（真实热度 + 实测/权益/硬件价值 + 人工反馈）与 30 天去重引擎。"""

    def __init__(self, config: AppConfig, db: Database) -> None:
        self.config = config
        self.db = db
        ed = config.editorial_style.get("editorial", {})
        self.min_topic_score = float(ed.get("min_topic_score", 72.0))
        self.dedup_window_days = int(ed.get("dedup_window_days", 30))

    def cluster_items(self, items: list[RawItem], sim_threshold: float = 0.42) -> list[list[RawItem]]:
        """防雪球聚类：隔离不同 Hugging Face 模型仓库，同时允许共享带版本号核心模型实体（如 gpt-6.3）的官方发布与工具更新合并。"""
        clusters: list[list[RawItem]] = []
        seed_vecs: list[Counter[str]] = []
        seed_ents: list[set[str]] = []
        seed_hf_stems: list[str] = []

        for item in items:
            text = _norm_hyphens(f"{item.title} {item.summary}")
            vec = _tokenize(text)
            ents = set(_extract_entities(text))
            hf_stem = _hf_repo_model_stem(item.source_url)

            best_idx = -1
            best_score = 0.0
            for idx, s_vec in enumerate(seed_vecs):
                # 严禁将两个毫无关系的 Hugging Face 模型仓库仅因模板词合并到同一簇
                if hf_stem and seed_hf_stems[idx] and hf_stem != seed_hf_stems[idx]:
                    continue
                sim = _cosine_sim(vec, s_vec)
                shared_ents = ents & seed_ents[idx]
                ent_overlap = len(shared_ents)
                has_versioned_model_ent = any(
                    len(e) >= 4 and bool(re.search(r"\d", e)) for e in shared_ents
                )

                if sim < 0.22 and not (has_versioned_model_ent and sim >= 0.03):
                    continue
                bonus = (
                    0.40
                    if has_versioned_model_ent
                    else (0.18 if ent_overlap >= 2 else (0.06 if ent_overlap == 1 else 0.0))
                )
                combined = sim + bonus
                if combined > best_score:
                    best_score = combined
                    best_idx = idx

            if best_idx >= 0 and best_score >= sim_threshold:
                clusters[best_idx].append(item)
            else:
                clusters.append([item])
                seed_vecs.append(vec)
                seed_ents.append(ents)
                seed_hf_stems.append(hf_stem)

        return clusters

    def _compute_feedback_adjustment(
        self, lower_text: str, feedbacks: list[dict[str, Any]]
    ) -> float:
        """根据数据库中的真实人工偏好反馈调整分数（范围 -15 ~ +10，无反馈时严格为 0）。"""
        if not feedbacks:
            return 0.0
        delta = 0.0
        seen_kw: set[str] = set()
        for fb in feedbacks:
            kw = str(fb.get("target_keyword", "")).strip().lower()
            if not kw or kw in seen_kw:
                continue
            if kw in lower_text:
                seen_kw.add(kw)
                delta += float(fb.get("weight_delta", 0.0))
        return round(max(-15.0, min(10.0, delta)), 2)

    def _score_cluster(
        self,
        group: list[RawItem],
        now_utc: datetime,
        feedbacks: list[dict[str, Any]],
    ) -> tuple[float, dict[str, float]]:
        combined_text = _norm_hyphens(" ".join(f"{it.title} {it.summary}" for it in group))
        lower_text = combined_text.lower()
        tiers = {it.source_tier for it in group}
        categories = {it.category for it in group}
        is_flagship_launch = bool(
            (tiers & {"primary_official", "open_source_release"})
            and FLAGSHIP_LAUNCH_PATTERN.search(combined_text)
        )

        # 1. 产品/工程实测与工具落地价值 (25分)
        prod_hits = sum(1 for kw in PRODUCT_PRACTICAL_SIGNALS if kw in lower_text)
        if is_flagship_launch:
            prod_hits += 1
        high_value_cat_bonus = 7.0 if (
            categories & {"product_release", "coding_tool", "ai_hardware", "open_source_model", "local_inference", "hands_on_review"}
        ) else 0.0
        primary_or_release_bonus = 5.0 if (tiers & {"primary_official", "open_source_release"}) else 0.0
        score_practical = min(25.0, 7.0 + prod_hits * 3.5 + high_value_cat_bonus + primary_or_release_bonus)

        # 2. 信息差与读者切身利益 (25分)：旗舰新模型首发、会员权益、硬件实测、省钱/免费、编程工作流
        gap_hits = sum(1 for kw in INFO_GAP_AND_VALUE_SIGNALS if kw in lower_text)
        perk_or_hw_bonus = 0.0
        if is_flagship_launch:
            perk_or_hw_bonus += 7.0
        if any(k in lower_text for k in ("ultra", "third-party", "eligible coding agents", "credits", "权益", "会员", "free", "免费", "price", "降价", "1分钱", "2毛")):
            perk_or_hw_bonus += 8.0
        if any(k in lower_text for k in ("gb10", "dgx spark", "rtx", "hands-on", "24 hours", "small language models", "实测", "tok/s", "running local", "on your device")):
            perk_or_hw_bonus += 8.0
        if any(k in lower_text for k in ("app store", "artifacts", "coding agent", "open weights", "swe-bench", "performs comparably", "评测")):
            perk_or_hw_bonus += 6.0
        score_info_gap = min(25.0, 6.0 + gap_hits * 3.5 + perk_or_hw_bonus)

        # 提前计算最新时效（供热度保底与陈旧扣分共用）
        newest_age_h = math.inf
        for it in group:
            if not it.published_at or it.timestamp_kind == "unknown":
                continue
            try:
                dt = datetime.fromisoformat(it.published_at.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                age_h = (now_utc - dt).total_seconds() / 3600.0
                if age_h < 0:
                    continue
                newest_age_h = min(newest_age_h, age_h)
            except ValueError:
                pass

        # 3. 真实社区热度与讨论深度 (20分)：严禁把媒体转载数直接等同于热度
        max_hn_pts = max((int(it.engagement.get("hn_points", 0)) for it in group), default=0)
        max_hn_cmts = max((int(it.engagement.get("hn_comments", 0)) for it in group), default=0)
        max_hf_trend = max((float(it.engagement.get("hf_trending_score", 0.0)) for it in group), default=0.0)
        max_hf_likes = max((int(it.engagement.get("hf_likes", 0)) for it in group), default=0.0)
        has_gh_release = any(it.engagement.get("github_release") for it in group)

        heat_pts = 0.0
        heat_basis = "UNKNOWN"
        if max_hn_pts > 0:
            heat_pts = max(heat_pts, min(20.0, 9.0 + math.log10(max_hn_pts + 1) * 4.0 + math.log10(max_hn_cmts + 1) * 2.5))
            heat_basis = f"REAL_METRIC(hn_points={max_hn_pts},hn_comments={max_hn_cmts})"
        if max_hf_trend > 0 or max_hf_likes > 0:
            hf_pts = min(20.0, 10.0 + min(6.0, max_hf_trend / 5.0) + math.log10(max_hf_likes + 1) * 2.0)
            if hf_pts >= heat_pts:
                heat_pts = hf_pts
                heat_basis = f"REAL_METRIC(hf_trending={max_hf_trend},hf_likes={max_hf_likes})"
        if has_gh_release and heat_pts == 0.0:
            heat_pts = 13.0
            heat_basis = "PROXY_SIGNAL(github_official_release)"
        if heat_pts == 0.0:
            distinct_tiers = len(tiers)
            if "primary_official" in tiers and is_flagship_launch:
                heat_pts = 16.0
                heat_basis = "PROXY_SIGNAL(official_flagship_release)"
            elif "primary_official" in tiers and distinct_tiers >= 2:
                heat_pts = 15.0
                heat_basis = "PROXY_SIGNAL(official_plus_community)"
            elif "primary_official" in tiers:
                heat_pts = 13.5
                heat_basis = "PROXY_SIGNAL(official_first_party_release)"
            elif "community_real_heat" in tiers:
                heat_pts = 12.5
                heat_basis = "PROXY_SIGNAL(independent_engineer_review)"
            elif "cn_signal" in tiers:
                is_fresh_cn_consumer = (
                    newest_age_h <= 24
                    and bool(categories & {"cn_consumer_ai", "cn_product_signal"})
                    and bool(_extract_entities(combined_text))
                )
                if is_fresh_cn_consumer:
                    heat_pts = 13.0
                    heat_basis = "PROXY_SIGNAL(cn_fresh_consumer_breakout)"
                else:
                    heat_pts = 8.0
                    heat_basis = "PROXY_SIGNAL(cn_reprint_signal_only)"
            else:
                heat_pts = 4.0
                heat_basis = "UNKNOWN(no_engagement_data)"
        score_real_heat = round(min(20.0, heat_pts), 2)

        # 4. 视觉化与真实对比潜力 (15分)
        data_hits = len(DATA_VISUAL_PATTERN.findall(combined_text))
        visual_topic_bonus = 4.0 if (
            is_flagship_launch
            or any(
                k in lower_text for k in ("ultra", "coding agent", "app store", "gb10", "local", "small language", "performs comparably", "free", "免费", "对比", "评测", "1分钱")
            )
        ) else 0.0
        score_visual = min(15.0, 5.5 + data_hits * 3.0 + visual_topic_bonus)

        # 5. 时效窗口 (15分 -> 与前四项 25+25+20+15 严格构成统一 100 分制；超过 48 小时施加强陈旧扣分防止旧模型霸榜)
        if newest_age_h <= 12:
            score_recency = 15.0
        elif newest_age_h <= 24:
            score_recency = 14.0
        elif newest_age_h <= 36:
            score_recency = 10.5
        elif newest_age_h <= 48:
            score_recency = 7.5
        else:
            score_recency = 2.0
        staleness_penalty = -10.0 if (newest_age_h > 48 and newest_age_h < math.inf) else 0.0

        # 6. 纯学术来源抑制 & 晦涩小版本补丁/后端底层库降权（避免 v0.40.22 更新日志或 GraphQL 插件挤压大众关心的重磅热点）
        academic_penalty = -18.0 if tiers == {"academic"} else 0.0
        lead_title = _norm_hyphens(group[0].title)
        is_minor_patch_release = bool(
            re.search(r"\b(?:v|rust-v)?\d+\.\d+\.\d+[a-z0-9\-]*\b", lead_title, re.IGNORECASE)
        )
        is_niche_dev_plumbing = bool(
            re.search(r"\b(graphql|datasette|orjson|protobuf|grpc|cmake|glibc)\b", lead_title, re.IGNORECASE)
        )
        dev_changelog_penalty = (
            -22.0
            if (is_minor_patch_release or is_niche_dev_plumbing)
            and not ("primary_official" in tiers and is_flagship_launch)
            else 0.0
        )

        # 7. 真实人工偏好反馈加成
        feedback_adj = self._compute_feedback_adjustment(lower_text, feedbacks)

        breakdown = {
            "practical_value_25": round(score_practical, 2),
            "info_gap_value_25": round(score_info_gap, 2),
            "real_community_heat_20": round(score_real_heat, 2),
            "visual_data_15": round(score_visual, 2),
            "recency_15": round(score_recency, 2),
            "staleness_penalty": staleness_penalty,
            "academic_penalty": academic_penalty,
            "dev_changelog_penalty": dev_changelog_penalty,
            "human_feedback_adj": feedback_adj,
            "heat_basis": heat_basis,
            "newest_age_hours": round(newest_age_h, 1) if newest_age_h < math.inf else None,
        }
        numeric_sum = (
            breakdown["practical_value_25"]
            + breakdown["info_gap_value_25"]
            + breakdown["real_community_heat_20"]
            + breakdown["visual_data_15"]
            + breakdown["recency_15"]
            + breakdown["staleness_penalty"]
            + breakdown["academic_penalty"]
            + breakdown["dev_changelog_penalty"]
            + breakdown["human_feedback_adj"]
        )
        total = max(0.0, min(100.0, round(numeric_sum, 2)))
        return total, breakdown

    @staticmethod
    def _normalize_url(url: str) -> str:
        u = (url or "").strip().lower()
        u = re.sub(r"^https?://", "", u)
        u = re.sub(r"[?#].*$", "", u)
        return u.rstrip("/")

    @staticmethod
    def _extract_versioned_model_ids(text: str) -> set[str]:
        """提取带版本号/规格或命名旗舰的具体模型标识（如 qwen4-35b-a3b、claude-opus-5.6、gpt-6.3、gpt-ada），防止跨天换标题或混聚重复报道。"""
        low = (text or "").lower()
        pat = re.compile(
            r"(?:^|[^a-z0-9])"
            r"((?:qwen|deepseek|gpt|claude|gemini|llama|glm|minimax|kimi|mistral|gemma|phi|hunyuan|step|internvl|grok|sora|veo|wan|flux|ollama)"
            r"(?:[\s\-_]+(?:opus|sonnet|haiku|pro|flash|ultra|nano|mini|live|omni|max|coder|turbo|preview))?"
            r"[\s\-_]*[a-z]?\d+(?:\.\d+)?(?:-[a-z0-9]+)*"
            r"|gpt[\s\-_]+(?:ada|live|omni|voyager)(?:[\s\-_]*\d+(?:\.\d+)?)?)"
            r"(?=$|[^a-z0-9])"
        )
        found: set[str] = set()
        for m in pat.finditer(low):
            norm = re.sub(r"[\s_]+", "-", m.group(1).strip())
            if len(norm) >= 4:
                found.add(norm)
        return found

    def _check_30d_dedup(
        self,
        title: str,
        entity_fingerprint: str,
        combined_text: str,
        recent_topics: list[dict[str, Any]],
        *,
        source_urls: list[str] | None = None,
    ) -> tuple[str, str]:
        cand_ents = set(e for e in entity_fingerprint.split(",") if e)
        cand_vec = _tokenize(f"{title} {combined_text[:300]}")
        lower_text = f"{title} {combined_text}".lower()
        cand_urls = {self._normalize_url(u) for u in (source_urls or []) if u}
        primary_url = self._normalize_url(source_urls[0]) if source_urls else ""
        cand_primary_models = self._extract_versioned_model_ids(f"{title} {primary_url}")

        for old in recent_topics:
            old_ents = set(e for e in str(old.get("entity_fingerprint", "")).split(",") if e)
            old_title = str(old.get("title", ""))
            old_facts_list = json.loads(old.get("key_facts_json") or "[]")
            old_facts = " ".join(str(x) for x in old_facts_list)
            old_lower = f"{old_title} {old_facts}".lower()
            old_vec = _tokenize(f"{old_title} {old_facts}")

            # 1. 精确 URL 去重：同一官方页 / Hugging Face 模型页 / GitHub 仓库 30 天内严禁重复报道
            old_urls: set[str] = set()
            for item in old_facts_list:
                s_item = str(item).strip()
                if s_item.startswith("URL:"):
                    old_urls.add(self._normalize_url(s_item[4:]))
                for u_hit in re.findall(r"https?://[^\s\"'<>]+", s_item):
                    old_urls.add(self._normalize_url(u_hit))
            if primary_url and primary_url in old_urls:
                return (
                    "DUPLICATE_BLOCKED",
                    f"命中30天精确信源去重：主链接({primary_url})已在历史选题《{old_title[:24]}》报道过",
                )

            # 2. 精确模型/版本标识去重（如 Qwen4-35B-A3B、GPT-6.3）：即使聚类混入其他条目稀释了 entity_fingerprint 也能精准拦截
            # 但若新标题同时包含「未报道过的全新模型版本」（如 Claude Opus 5.6 对比力压 GPT-6.3），不应因提及竞品基线模型而误杀
            old_models = self._extract_versioned_model_ids(f"{old_title} {old_facts}")
            shared_models = cand_primary_models & old_models
            title_models = self._extract_versioned_model_ids(title)
            shared_families = {re.split(r"[\-\d]", m, maxsplit=1)[0] for m in shared_models}
            has_brand_new_rival_model = any(
                m not in old_models and re.split(r"[\-\d]", m, maxsplit=1)[0] not in shared_families
                for m in title_models
            )
            if shared_models and not has_brand_new_rival_model:
                same_any_url = bool(cand_urls & old_urls)
                is_hf_trending = "huggingface.co/" in primary_url
                title_lower = title.lower()
                # 只有当主链接明确不是已报道链接、不是重复挂榜的 HF 模型页、且主标题本身包含 >=2 个实质性进展关键词时才允许二次报道
                title_progress_signals = [
                    kw
                    for kw in SUBSTANTIVE_PROGRESS_KEYWORDS
                    if kw in title_lower and kw not in old_lower
                ]
                if (
                    not same_any_url
                    and not is_hf_trending
                    and len(title_progress_signals) >= 2
                ):
                    return (
                        "PASS_SUBSTANTIVE_UPDATE",
                        f"与近30天历史选题《{old_title[:24]}》涉及同一模型({', '.join(sorted(shared_models)[:2])})，但有全新信源与主标题实质性进展: {', '.join(title_progress_signals[:3])}",
                    )
                return (
                    "DUPLICATE_BLOCKED",
                    f"命中30天同模型去重：核心模型({', '.join(sorted(shared_models)[:2])})已在历史选题《{old_title[:24]}》报道过",
                )

            # 3. 实体指纹 Jaccard + 文本余弦相似度去重
            # 若双方均为不同模型词根的 Hugging Face 模型页，禁止因共享 "hugging face" 平台词而误杀
            cand_hf_stem = _hf_repo_model_stem(source_urls[0]) if source_urls else ""
            old_hf_stems = {
                _hf_repo_model_stem(f"https://{u}")
                for u in old_urls
                if "huggingface.co/" in u
            }
            old_hf_stems.discard("")

            shared_ents = cand_ents & old_ents
            shared_specific = shared_ents - BROAD_PLATFORM_OR_VENDOR_ENTS
            ent_overlap = len(shared_ents)
            ent_jaccard = (
                ent_overlap / len(cand_ents | old_ents)
                if (cand_ents and old_ents)
                else 0.0
            )
            text_sim = _cosine_sim(cand_vec, old_vec)

            if cand_hf_stem and old_hf_stems and cand_hf_stem not in old_hf_stems and text_sim < 0.45:
                continue

            is_entity_dup = (
                (bool(shared_specific) and (
                    ent_jaccard >= 0.5
                    or (min(len(cand_ents), len(old_ents)) == 1 and text_sim >= 0.15)
                ))
                or (ent_jaccard >= 0.5 and text_sim >= 0.28)
            )
            if is_entity_dup or text_sim >= 0.45:
                new_progress_signals = [
                    kw
                    for kw in SUBSTANTIVE_PROGRESS_KEYWORDS
                    if kw in lower_text and kw not in old_lower
                ]
                if len(new_progress_signals) >= 2:
                    return (
                        "PASS_SUBSTANTIVE_UPDATE",
                        f"与近30天历史选题《{old_title[:24]}》相关，但检测到实质性新进展: {', '.join(new_progress_signals[:3])}",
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
        *,
        run_env: str = "prod",
    ) -> list[TopicCluster]:
        now = now_utc or datetime.now(timezone.utc)
        groups = self.cluster_items(items)
        recent_topics = self.db.get_recent_published_topics(days=self.dedup_window_days, run_env=run_env)
        feedbacks = self.db.get_editorial_feedback()

        tier_rank = {
            "primary_official": 0,
            "open_source_release": 1,
            "community_real_heat": 2,
            "cn_signal": 3,
            "academic": 4,
        }
        ranked: list[TopicCluster] = []
        for group in groups:
            group_sorted = sorted(
                group,
                key=lambda x: (tier_rank.get(x.source_tier, 5), -x.weight),
            )
            rep_title = group_sorted[0].title
            combined_text = " ".join(f"{it.title} {it.summary}" for it in group_sorted)
            entities = _extract_entities(combined_text)
            entity_fp = ",".join(entities[:6]) if entities else rep_title.lower()[:32]

            score_total, breakdown = self._score_cluster(group_sorted, now, feedbacks)
            dedup_status, dedup_reason = self._check_30d_dedup(
                rep_title,
                entity_fp,
                combined_text,
                recent_topics,
                source_urls=[it.source_url for it in group_sorted if it.source_url],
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
