"""模块1：多来源热点采集引擎（零浏览器、低内存、可追溯来源）。"""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import feedparser
import httpx
from bs4 import BeautifulSoup

from zaocha2.config import AppConfig
from zaocha2.db import Database, utc_now_iso

logger = logging.getLogger("zaocha2.collector")


@dataclass
class RawItem:
    source_name: str
    source_tier: str
    source_url: str
    title: str
    summary: str
    published_at: str
    fetched_at: str
    content_hash: str
    license_note: str = ""
    weight: float = 0.8
    lang: str = "en"


def _strip_html(raw: str, max_len: int = 800) -> str:
    if not raw:
        return ""
    soup = BeautifulSoup(raw, "lxml")
    text = " ".join(soup.get_text(" ", strip=True).split())
    return text[:max_len]


def _parse_entry_time(entry: Any) -> datetime:
    for key in ("published_parsed", "updated_parsed"):
        val = getattr(entry, key, None) or (entry.get(key) if isinstance(entry, dict) else None)
        if val:
            return datetime(*val[:6], tzinfo=timezone.utc)
    for key in ("published", "updated"):
        raw = getattr(entry, key, None) or (entry.get(key) if isinstance(entry, dict) else None)
        if raw:
            try:
                dt = parsedate_to_datetime(raw)
                return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                try:
                    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
                except ValueError:
                    pass
    return datetime.now(timezone.utc)


def _content_hash(title: str, url: str) -> str:
    return hashlib.sha256(f"{title.strip().lower()}|{url.strip()}".encode("utf-8")).hexdigest()[:24]


class HotspotCollector:
    """多来源 RSS/Atom 采集器，严格控制单源超时、总条目上限与时效窗口。"""

    def __init__(self, config: AppConfig, db: Database) -> None:
        self.config = config
        self.db = db
        coll = config.sources.get("collection", {})
        self.lookback_hours = int(coll.get("lookback_hours", 36))
        self.max_items_per_source = int(coll.get("max_items_per_source", 25))
        self.max_total_items = int(coll.get("max_total_items", 200))
        self.timeout_sec = float(coll.get("request_timeout_sec", 10))
        self.max_retries = min(int(coll.get("max_retries", 2)), 2)
        self.user_agent = str(coll.get("user_agent", "AI-Zaocha2-Bot/2.0"))

    def _fetch_feed_xml(self, url: str) -> str:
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
                    return resp.text
            except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError) as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                break
        raise RuntimeError(f"采集源 {url} 失败: {last_exc}") from last_exc

    def collect_live(self, run_id: str, now_utc: datetime | None = None) -> list[RawItem]:
        """在线采集所有配置信源（不消耗任何付费 API）。"""
        now = now_utc or datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=self.lookback_hours)
        sources = self.config.sources.get("sources", [])
        items: list[RawItem] = []
        seen_urls: set[str] = set()

        for src in sources:
            if len(items) >= self.max_total_items:
                break
            try:
                xml_text = self._fetch_feed_xml(src["url"])
                parsed = feedparser.parse(xml_text)
                count = 0
                for entry in parsed.entries:
                    if count >= self.max_items_per_source or len(items) >= self.max_total_items:
                        break
                    link = (entry.get("link") or "").strip()
                    title = _strip_html(entry.get("title") or "", max_len=240)
                    if not link or not title or link in seen_urls:
                        continue
                    pub_dt = _parse_entry_time(entry)
                    if pub_dt < cutoff:
                        continue
                    summary = _strip_html(
                        entry.get("summary") or entry.get("description") or "",
                        max_len=800,
                    )
                    item = RawItem(
                        source_name=src["name"],
                        source_tier=src.get("tier", "community"),
                        source_url=link,
                        title=title,
                        summary=summary,
                        published_at=pub_dt.isoformat(timespec="seconds"),
                        fetched_at=utc_now_iso(),
                        content_hash=_content_hash(title, link),
                        license_note=src.get("license_note", ""),
                        weight=float(src.get("weight", 0.8)),
                        lang=src.get("lang", "en"),
                    )
                    seen_urls.add(link)
                    items.append(item)
                    count += 1
                logger.info("采集源 [%s] 获取 %d 条有效线索", src["name"], count)
            except Exception as exc:
                logger.warning("采集源 [%s] 跳过（%s）", src.get("name"), exc)

        self.save_items(run_id, items)
        return items

    def ingest_offline_items(self, run_id: str, raw_records: list[dict[str, Any]]) -> list[RawItem]:
        """离线回归与单元测试专用：注入历史热点线索并持久化到 SQLite。"""
        items: list[RawItem] = []
        seen: set[str] = set()
        now_iso = utc_now_iso()
        for rec in raw_records[: self.max_total_items]:
            url = str(rec["source_url"]).strip()
            title = str(rec["title"]).strip()
            if not url or not title or url in seen:
                continue
            seen.add(url)
            items.append(
                RawItem(
                    source_name=str(rec["source_name"]),
                    source_tier=str(rec.get("source_tier", "primary_official")),
                    source_url=url,
                    title=title,
                    summary=str(rec.get("summary", ""))[:800],
                    published_at=str(rec.get("published_at", now_iso)),
                    fetched_at=now_iso,
                    content_hash=_content_hash(title, url),
                    license_note=str(rec.get("license_note", "离线回归样本")),
                    weight=float(rec.get("weight", 0.9)),
                    lang=str(rec.get("lang", "en")),
                )
            )
        self.save_items(run_id, items)
        return items

    def save_items(self, run_id: str, items: list[RawItem]) -> None:
        with self.db.transaction() as conn:
            for it in items:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO raw_items
                    (run_id, source_name, source_tier, source_url, title, summary,
                     published_at, fetched_at, content_hash, license_note)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    ),
                )
