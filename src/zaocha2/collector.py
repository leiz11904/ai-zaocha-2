"""模块1：高价值热点采集引擎（支持 RSS/Atom、HF Trending API、HN Algolia 真实热度 API；学术占比硬限 <=10%；零 BS4 警告）。"""

from __future__ import annotations

import hashlib
import html
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
from bs4 import BeautifulSoup

from zaocha2.config import AppConfig
from zaocha2.db import Database, utc_now_iso

logger = logging.getLogger("zaocha2.collector")

AI_RELEVANCE_PATTERN = re.compile(
    r"\b(ai|llm|gpt|claude|claude\s*code|gemini|antigravity|notebooklm|jules|perplexity|grok|manus|openclaw|"
    r"deepseek|qwen|kimi|llama|mistral|openai|anthropic|"
    r"deepmind|hugging\s*face|nvidia|gb10|dgx|blackwell|cuda|gpu|npu|vllm|ollama|llama\.cpp|"
    r"agent|coding\s*agent|vibe\s*coding|copilot|cursor|windsurf|codex|mcp|rag|inference|quantization|"
    r"fine-?tun|open\s*weights?|benchmark|swe-bench|multimodal|diffusion|sora|veo|nano\s*banana)\b"
    r"|(人工智能|大模型|开源模型|智能体|算力|显卡|推理|微调|编程助手|具身智能|多模态|通义千问|深度求索|智谱|豆包|月之暗面)",
    re.IGNORECASE,
)


@dataclass
class RawItem:
    source_name: str
    source_tier: str
    source_url: str
    title: str
    summary: str
    published_at: str                 # 供时效排序使用的有效时间（优先原始发布时间）
    fetched_at: str                   # 采集时间（绝不伪装为发布时间）
    content_hash: str
    license_note: str = ""
    weight: float = 0.8
    lang: str = "en"
    category: str = "general"
    source_class: str = "official_release"   # official_release | hands_on_review | community_discussion | reprint_signal
    original_published_at: str = ""          # 原始发布时间（若源站未提供则为空）
    updated_at: str = ""                     # 最近更新时间
    timestamp_kind: str = "published"        # published | updated_only | unknown
    engagement: dict[str, int | float] = field(default_factory=dict)


VARIANT_MODEL_PATTERN = re.compile(
    r"(-gguf|-awq|-gptq|-exl2|-mlx|-fp8-dynamic|-int4|-int8|-bnb-|lora|test-|debug-|preview-merge)",
    re.IGNORECASE,
)


@dataclass
class SourceDiagnostic:
    source_name: str
    source_tier: str
    source_class: str
    status: str           # OK | NO_NEW_IN_WINDOW | EMPTY_FEED | ERROR
    http_status: int
    raw_entries: int
    kept_entries: int
    detail: str = ""


def _strip_html(raw: str, max_len: int = 800) -> str:
    """安全清洗 HTML 摘要并统一 Unicode 连字符（如 GPT‑6.3 -> GPT-6.3），对纯文本跳过 BeautifulSoup。"""
    if not raw:
        return ""
    s = re.sub(r"[\u2010-\u2015\u2212]", "-", str(raw).strip())
    if "<" not in s and ">" not in s:
        cleaned = html.unescape(s)
        return " ".join(cleaned.split())[:max_len]
    soup = BeautifulSoup(s, "lxml")
    text = " ".join(soup.get_text(" ", strip=True).split())
    return re.sub(r"[\u2010-\u2015\u2212]", "-", text)[:max_len]


def _parse_iso_or_rfc(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        dt = parsedate_to_datetime(str(raw))
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        try:
            dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None


def _parse_entry_time(entry: Any) -> datetime:
    for key in ("published_parsed", "updated_parsed"):
        val = getattr(entry, key, None) or (entry.get(key) if isinstance(entry, dict) else None)
        if val:
            return datetime(*val[:6], tzinfo=timezone.utc)
    for key in ("published", "createdAt", "created_at", "updated", "lastModified"):
        raw = getattr(entry, key, None) or (entry.get(key) if isinstance(entry, dict) else None)
        dt = _parse_iso_or_rfc(raw)
        if dt:
            return dt
    return datetime.now(timezone.utc)


def _content_hash(title: str, url: str) -> str:
    return hashlib.sha256(f"{title.strip().lower()}|{url.strip()}".encode("utf-8")).hexdigest()[:24]


class HotspotCollector:
    """多来源热点采集器：支持 RSS/Atom、HF Trending/Author API、HN Algolia API，严格区分时间口径与信源分类，学术占比 <=10%。"""

    def __init__(self, config: AppConfig, db: Database) -> None:
        self.config = config
        self.db = db
        coll = config.sources.get("collection", {})
        self.lookback_hours = int(coll.get("lookback_hours", 72))
        self.cn_lookback_hours = int(coll.get("cn_lookback_hours", 72))
        self.max_items_per_source = int(coll.get("max_items_per_source", 12))
        self.max_total_items = int(coll.get("max_total_items", 140))
        self.max_academic_ratio = float(coll.get("max_academic_ratio", 0.10))
        self.max_academic_items = int(coll.get("max_academic_items", 6))
        self.timeout_sec = max(float(coll.get("request_timeout_sec", 15)), 15.0)
        self.max_retries = min(int(coll.get("max_retries", 2)), 2)
        self.user_agent = str(coll.get("user_agent", "AI-Zaocha2-Bot/2.0"))
        self.last_diagnostics: list[SourceDiagnostic] = []

    def _http_get(self, url: str) -> httpx.Response:
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                with httpx.Client(
                    timeout=self.timeout_sec,
                    follow_redirects=True,
                    headers={"User-Agent": self.user_agent},
                ) as client:
                    resp = client.get(url)
                    resp.raise_for_status()
                    return resp
            except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError) as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                break
        raise RuntimeError(f"请求失败: {last_exc}") from last_exc

    def _collect_hf_models(
        self,
        src: dict[str, Any],
        resp: httpx.Response,
        cutoff: datetime,
        seen_urls: set[str],
        *,
        is_author_feed: bool = False,
    ) -> tuple[list[RawItem], int]:
        models = resp.json()
        if not isinstance(models, list):
            return [], 0
        out: list[RawItem] = []
        limit = int(src.get("max_items", self.max_items_per_source))
        for m in models:
            if len(out) >= limit:
                break
            model_id = str(m.get("id") or m.get("modelId") or "").strip()
            if not model_id or VARIANT_MODEL_PATTERN.search(model_id):
                continue
            url = f"https://huggingface.co/{model_id}"
            if url in seen_urls:
                continue

            created_dt = _parse_iso_or_rfc(m.get("createdAt"))
            updated_dt = _parse_iso_or_rfc(m.get("lastModified"))
            eff_dt = created_dt or updated_dt
            if is_author_feed and eff_dt and eff_dt < cutoff:
                continue

            likes = int(m.get("likes") or 0)
            downloads = int(m.get("downloads") or 0)
            trending = float(m.get("trendingScore") or 0.0)
            pipe_tag = str(m.get("pipeline_tag") or "model")
            tags = [str(t) for t in (m.get("tags") or [])[:5]]
            prefix = "Official Open Model" if is_author_feed else "Hugging Face Trending Open Model"
            title = f"{prefix}: {model_id} ({pipe_tag})"
            summary = (
                f"Open weights model {model_id} "
                f"(trendingScore={trending:.1f}, likes={likes}, downloads={downloads}, tags={', '.join(tags)})."
            )
            seen_urls.add(url)
            out.append(
                RawItem(
                    source_name=src["name"],
                    source_tier=src.get("tier", "open_source_release"),
                    source_url=url,
                    title=title,
                    summary=summary,
                    published_at=(eff_dt.isoformat(timespec="seconds") if eff_dt else ""),
                    fetched_at=utc_now_iso(),
                    content_hash=_content_hash(title, url),
                    license_note=src.get("license_note", ""),
                    weight=float(src.get("weight", 1.0)),
                    lang="en",
                    category=src.get("category", "open_source_model"),
                    source_class=str(src.get("source_class", "official_release")),
                    original_published_at=(created_dt.isoformat(timespec="seconds") if created_dt else ""),
                    updated_at=(updated_dt.isoformat(timespec="seconds") if updated_dt else ""),
                    timestamp_kind=("published" if created_dt else ("updated_only" if updated_dt else "unknown")),
                    engagement={
                        "hf_trending_score": round(trending, 2),
                        "hf_likes": likes,
                        "hf_downloads": downloads,
                    },
                )
            )
        return out, len(models)

    def _collect_hn_algolia(
        self, src: dict[str, Any], resp: httpx.Response, cutoff: datetime, seen_urls: set[str]
    ) -> tuple[list[RawItem], int]:
        hits = resp.json().get("hits", [])
        out: list[RawItem] = []
        limit = int(src.get("max_items", self.max_items_per_source))
        require_ai = bool(src.get("require_ai_filter", True))
        for h in hits:
            if len(out) >= limit:
                break
            title = _strip_html(h.get("title") or "", max_len=240)
            obj_id = str(h.get("objectID") or "")
            url = (h.get("url") or f"https://news.ycombinator.com/item?id={obj_id}").strip()
            if not title or not url or url in seen_urls:
                continue
            pub_dt = _parse_entry_time(h)
            if pub_dt < cutoff:
                continue
            if require_ai and not AI_RELEVANCE_PATTERN.search(title):
                continue
            points = int(h.get("points") or 0)
            comments = int(h.get("num_comments") or 0)
            hn_link = f"https://news.ycombinator.com/item?id={obj_id}"
            summary = f"Hacker News real community discussion ({points} points, {comments} comments). Discussion: {hn_link}"
            seen_urls.add(url)
            out.append(
                RawItem(
                    source_name=src["name"],
                    source_tier=src.get("tier", "community_real_heat"),
                    source_url=url,
                    title=title,
                    summary=summary,
                    published_at=pub_dt.isoformat(timespec="seconds"),
                    fetched_at=utc_now_iso(),
                    content_hash=_content_hash(title, url),
                    license_note=src.get("license_note", ""),
                    weight=float(src.get("weight", 1.0)),
                    lang="en",
                    category=src.get("category", "community_discussion"),
                    source_class=str(src.get("source_class", "community_discussion")),
                    original_published_at=pub_dt.isoformat(timespec="seconds"),
                    updated_at="",
                    timestamp_kind="published",
                    engagement={"hn_points": points, "hn_comments": comments},
                )
            )
        return out, len(hits)

    def _enforce_academic_cap(self, items: list[RawItem]) -> list[RawItem]:
        """硬性保证学术论文在候选池中的占比 <= max_academic_ratio (默认 10%) 且 <= max_academic_items。"""
        non_academic = [it for it in items if it.source_tier != "academic"]
        academic = [it for it in items if it.source_tier == "academic"]
        if not academic:
            return non_academic[: self.max_total_items]
        ratio_cap = int(len(non_academic) * self.max_academic_ratio / max(1.0 - self.max_academic_ratio, 0.01))
        allowed_academic = min(self.max_academic_items, max(ratio_cap, 0))
        kept = non_academic + academic[:allowed_academic]
        return kept[: self.max_total_items]

    def collect_live(self, run_id: str, now_utc: datetime | None = None) -> list[RawItem]:
        """在线采集所有配置信源（纯零费用 HTTP GET），记录每个信源的完整诊断信息与信源分类。"""
        now = now_utc or datetime.now(timezone.utc)
        sources = self.config.sources.get("sources", [])
        items: list[RawItem] = []
        seen_urls: set[str] = set()
        diagnostics: list[SourceDiagnostic] = []

        for src in sources:
            name = str(src["name"])
            tier = str(src.get("tier", "community_real_heat"))
            source_class = str(src.get("source_class", "official_release"))
            src_type = str(src.get("type", "rss"))
            win_h = self.cn_lookback_hours if tier == "cn_signal" else self.lookback_hours
            cutoff = now - timedelta(hours=win_h)
            limit = int(src.get("max_items", self.max_items_per_source))
            require_ai = bool(src.get("require_ai_filter", False))

            try:
                resp = self._http_get(src["url"])
                if src_type == "hf_trending_api":
                    fetched, raw_cnt = self._collect_hf_models(src, resp, cutoff, seen_urls, is_author_feed=False)
                elif src_type == "hf_author_api":
                    fetched, raw_cnt = self._collect_hf_models(src, resp, cutoff, seen_urls, is_author_feed=True)
                elif src_type == "hn_algolia_api":
                    fetched, raw_cnt = self._collect_hn_algolia(src, resp, cutoff, seen_urls)
                else:
                    import feedparser
                    parsed = feedparser.parse(resp.text)
                    raw_cnt = len(parsed.entries)
                    fetched = []
                    for entry in parsed.entries:
                        if len(fetched) >= limit:
                            break
                        link = (entry.get("link") or "").strip()
                        title = _strip_html(entry.get("title") or "", max_len=240)
                        if not link or not title or link in seen_urls:
                            continue
                        orig_dt = _parse_iso_or_rfc(entry.get("published"))
                        upd_dt = _parse_iso_or_rfc(entry.get("updated"))
                        pub_dt = orig_dt or upd_dt or _parse_entry_time(entry)
                        if pub_dt < cutoff:
                            continue
                        summary = _strip_html(
                            entry.get("summary") or entry.get("description") or "",
                            max_len=800,
                        )
                        if require_ai and not AI_RELEVANCE_PATTERN.search(f"{title} {summary}"):
                            continue
                        eng: dict[str, int | float] = {}
                        if tier == "open_source_release":
                            if re.search(r"\b(alpha|beta|rc\d*|nightly|dev)\b|^b\d{4,}", title, re.IGNORECASE):
                                continue
                            repo_label = name.replace("GitHub ", "").replace(" Releases", "").strip()
                            if repo_label.lower() not in title.lower():
                                title = f"{repo_label} Release {title}"
                            eng["github_release"] = 1
                        seen_urls.add(link)
                        fetched.append(
                            RawItem(
                                source_name=name,
                                source_tier=tier,
                                source_url=link,
                                title=title,
                                summary=summary,
                                published_at=pub_dt.isoformat(timespec="seconds"),
                                fetched_at=utc_now_iso(),
                                content_hash=_content_hash(title, link),
                                license_note=src.get("license_note", ""),
                                weight=float(src.get("weight", 0.85)),
                                lang=src.get("lang", "en"),
                                category=src.get("category", "general"),
                                source_class=source_class,
                                original_published_at=(orig_dt.isoformat(timespec="seconds") if orig_dt else ""),
                                updated_at=(upd_dt.isoformat(timespec="seconds") if upd_dt else ""),
                                timestamp_kind=("published" if orig_dt else ("updated_only" if upd_dt else "unknown")),
                                engagement=eng,
                            )
                        )

                items.extend(fetched)
                if raw_cnt == 0:
                    st, detail = "EMPTY_FEED", "HTTP 200 但 RSS/API 返回 0 条目（源站可能失效或反爬）"
                elif len(fetched) == 0:
                    st, detail = "NO_NEW_IN_WINDOW", f"近 {win_h}h 内无新增符合条件条目（原始共 {raw_cnt} 条）"
                else:
                    st, detail = "OK", f"获取 {len(fetched)} 条有效线索（原始 {raw_cnt} 条）"
                diag = SourceDiagnostic(name, tier, source_class, st, resp.status_code, raw_cnt, len(fetched), detail)
                diagnostics.append(diag)
                self.db.log_source_fetch(
                    run_id, name, tier, st,
                    http_status=resp.status_code, raw_entries=raw_cnt, kept_entries=len(fetched), detail=detail
                )
            except Exception as exc:
                diag = SourceDiagnostic(name, tier, source_class, "ERROR", 0, 0, 0, str(exc)[:200])
                diagnostics.append(diag)
                self.db.log_source_fetch(run_id, name, tier, "ERROR", detail=str(exc)[:200])
                logger.warning("采集源 [%s] 失败: %s", name, exc)

        final_items = self._enforce_academic_cap(items)
        self.last_diagnostics = diagnostics
        self.save_items(run_id, final_items)
        return final_items

    def ingest_offline_items(self, run_id: str, raw_records: list[dict[str, Any]]) -> list[RawItem]:
        """离线回归与单元测试专用：注入历史热点线索并执行学术占比控制与持久化。"""
        items: list[RawItem] = []
        seen: set[str] = set()
        now_iso = utc_now_iso()
        for rec in raw_records:
            url = str(rec["source_url"]).strip()
            title = str(rec["title"]).strip()
            if not url or not title or url in seen:
                continue
            seen.add(url)
            pub_str = str(rec.get("published_at", now_iso))
            items.append(
                RawItem(
                    source_name=str(rec["source_name"]),
                    source_tier=str(rec.get("source_tier", "primary_official")),
                    source_url=url,
                    title=_strip_html(title, max_len=240),
                    summary=_strip_html(str(rec.get("summary", "")), max_len=800),
                    published_at=pub_str,
                    fetched_at=now_iso,
                    content_hash=_content_hash(title, url),
                    license_note=str(rec.get("license_note", "离线回归样本")),
                    weight=float(rec.get("weight", 0.9)),
                    lang=str(rec.get("lang", "en")),
                    category=str(rec.get("category", "general")),
                    source_class=str(rec.get("source_class", "official_release")),
                    original_published_at=str(rec.get("original_published_at", pub_str)),
                    updated_at=str(rec.get("updated_at", "")),
                    timestamp_kind=str(rec.get("timestamp_kind", "published")),
                    engagement=dict(rec.get("engagement") or {}),
                )
            )
        final_items = self._enforce_academic_cap(items)
        self.save_items(run_id, final_items)
        return final_items

    def save_items(self, run_id: str, items: list[RawItem]) -> None:
        import json as _json
        with self.db.transaction() as conn:
            for it in items:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO raw_items
                    (run_id, source_name, source_tier, source_url, title, summary,
                     published_at, fetched_at, content_hash, license_note,
                     engagement_json, timestamp_kind)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        it.source_name,
                        it.source_tier,
                        it.source_url,
                        it.title,
                        it.summary,
                        it.published_at,
                        it.fetched_at,
                        it.content_hash,
                        it.license_note,
                        _json.dumps(it.engagement or {}, ensure_ascii=False),
                        it.timestamp_kind or "published",
                    ),
                )

    def merge_with_recent_pool(
        self,
        current_items: list[RawItem],
        *,
        run_id: str = "",
        lookback_hours: int = 4,
        now_utc: datetime | None = None,
    ) -> list[RawItem]:
        """合并近几小时预采集池（如 06:00/06:30/07:00/07:30 预采集）中的线索，还原真实互动指标并隔离测试运行。"""
        import json as _json
        now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        cutoff_iso = (now - timedelta(hours=lookback_hours)).isoformat(timespec="seconds")
        src_meta = {str(s.get("name", "")): s for s in self.config.sources.get("sources", [])}

        merged: list[RawItem] = list(current_items)
        seen_urls = {it.source_url.strip().rstrip("/").lower() for it in current_items if it.source_url}

        with self.db.transaction() as conn:
            rows = conn.execute(
                """
                SELECT run_id, source_name, source_tier, source_url, title, summary,
                       published_at, fetched_at, content_hash, license_note,
                       engagement_json, timestamp_kind
                FROM raw_items
                WHERE fetched_at >= ?
                  AND lower(run_id) NOT LIKE '%test%'
                  AND lower(run_id) NOT LIKE '%offline%'
                  AND lower(run_id) NOT LIKE '%dry%'
                  AND lower(run_id) NOT LIKE '%verify%'
                ORDER BY fetched_at DESC
                """,
                (cutoff_iso,),
            ).fetchall()

        newly_added: list[RawItem] = []
        for row in rows:
            url = str(row["source_url"] or "").strip()
            norm_url = url.rstrip("/").lower()
            if not norm_url or norm_url in seen_urls:
                continue
            seen_urls.add(norm_url)
            meta = src_meta.get(str(row["source_name"]), {})
            pub_str = str(row["published_at"] or row["fetched_at"] or "")
            try:
                eng = _json.loads(row["engagement_json"] or "{}")
                if not isinstance(eng, dict):
                    eng = {}
            except Exception:
                eng = {}
            ts_kind = str(row["timestamp_kind"] or ("published" if row["published_at"] else "unknown"))
            item = RawItem(
                source_name=str(row["source_name"]),
                source_tier=str(row["source_tier"] or meta.get("tier", "community_real_heat")),
                source_url=url,
                title=str(row["title"] or ""),
                summary=str(row["summary"] or ""),
                published_at=pub_str,
                fetched_at=str(row["fetched_at"] or ""),
                content_hash=str(row["content_hash"] or ""),
                license_note=str(row["license_note"] or meta.get("license_note", "")),
                weight=float(meta.get("weight", 0.85)),
                lang=str(meta.get("lang", "en")),
                category=str(meta.get("category", "general")),
                source_class=str(meta.get("source_class", "official_release")),
                original_published_at=pub_str,
                timestamp_kind=ts_kind,
                engagement=eng,
            )
            merged.append(item)
            newly_added.append(item)

        final_items = self._enforce_academic_cap(merged)
        if newly_added:
            if run_id:
                final_urls = {it.source_url for it in final_items}
                self.save_items(run_id, [it for it in newly_added if it.source_url in final_urls])
            logger.info("已合并近 %d 小时预采集池中的 %d 条补充线索（总池 %d 条）", lookback_hours, len(newly_added), len(final_items))
        return final_items

