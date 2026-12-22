"""SQLite 3 (WAL 模式) 持久化、幂等状态机与 30 天去重存储。"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

STAGES = [
    "INIT",
    "COLLECTED",
    "SCORED",
    "COMPLIANCE_OK",
    "FACT_CHECKED",
    "PLANNED",
    "DRAFTED",
    "VISUALS_READY",
    "FORMATTED",
    "QA_PASSED",
    "UPLOADED",
    "NOTIFIED",
]

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS pipeline_runs (
    run_id TEXT PRIMARY KEY,
    run_date TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'RUNNING',
    current_stage TEXT NOT NULL DEFAULT 'INIT',
    selected_topic_id INTEGER,
    draft_media_id TEXT,
    total_cost_usd REAL NOT NULL DEFAULT 0.0,
    peak_rss_mb REAL NOT NULL DEFAULT 0.0,
    checkpoint_json TEXT NOT NULL DEFAULT '{}',
    started_at TEXT NOT NULL,
    finished_at TEXT,
    error_summary TEXT
);

CREATE TABLE IF NOT EXISTS raw_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    source_name TEXT NOT NULL,
    source_tier TEXT NOT NULL,
    source_url TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    published_at TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    license_note TEXT NOT NULL DEFAULT '',
    engagement_json TEXT NOT NULL DEFAULT '{}',
    timestamp_kind TEXT NOT NULL DEFAULT 'published',
    UNIQUE(run_id, source_url),
    FOREIGN KEY(run_id) REFERENCES pipeline_runs(run_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS topic_clusters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    cluster_title TEXT NOT NULL,
    entity_fingerprint TEXT NOT NULL,
    score_total REAL NOT NULL,
    score_breakdown_json TEXT NOT NULL,
    compliance_status TEXT NOT NULL DEFAULT 'PENDING',
    dedup_status TEXT NOT NULL DEFAULT 'PENDING',
    dedup_reason TEXT NOT NULL DEFAULT '',
    item_ids_json TEXT NOT NULL DEFAULT '[]',
    FOREIGN KEY(run_id) REFERENCES pipeline_runs(run_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS published_topics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_env TEXT NOT NULL DEFAULT 'prod',
    topic_hash TEXT NOT NULL,
    entity_fingerprint TEXT NOT NULL,
    title TEXT NOT NULL,
    key_facts_json TEXT NOT NULL DEFAULT '[]',
    draft_media_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(run_env, topic_hash)
);
CREATE INDEX IF NOT EXISTS idx_published_topics_env_created ON published_topics(run_env, created_at);

CREATE TABLE IF NOT EXISTS evidence_packs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    topic_id INTEGER NOT NULL,
    sources_json TEXT NOT NULL,
    verified_claims_json TEXT NOT NULL,
    verified_metrics_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(run_id) REFERENCES pipeline_runs(run_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS articles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    attempt_no INTEGER NOT NULL DEFAULT 1,
    candidate_titles_json TEXT NOT NULL,
    selected_title TEXT NOT NULL,
    digest TEXT NOT NULL,
    body_markdown TEXT NOT NULL,
    body_html TEXT NOT NULL DEFAULT '',
    char_count INTEGER NOT NULL DEFAULT 0,
    qa_score REAL NOT NULL DEFAULT 0.0,
    qa_report_json TEXT NOT NULL DEFAULT '{}',
    compliance_report_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY(run_id) REFERENCES pipeline_runs(run_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS media_assets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    article_id INTEGER,
    asset_role TEXT NOT NULL,
    local_path TEXT NOT NULL,
    source_type TEXT NOT NULL,
    model_or_source TEXT NOT NULL,
    prompt_or_spec TEXT NOT NULL DEFAULT '',
    ai_labeled INTEGER NOT NULL DEFAULT 0,
    implicit_meta_hash TEXT NOT NULL DEFAULT '',
    wechat_url TEXT NOT NULL DEFAULT '',
    wechat_media_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY(run_id) REFERENCES pipeline_runs(run_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS api_usage_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    stage TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    image_count INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'OK',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_api_usage_created ON api_usage_log(created_at);

CREATE TABLE IF NOT EXISTS compliance_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    rule_id TEXT NOT NULL,
    action TEXT NOT NULL,
    matched_snippet TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS wechat_analytics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_media_id TEXT NOT NULL,
    stat_date TEXT NOT NULL,
    title TEXT NOT NULL,
    topic_category TEXT NOT NULL DEFAULT '',
    title_style TEXT NOT NULL DEFAULT '',
    char_count INTEGER NOT NULL DEFAULT 0,
    read_count INTEGER NOT NULL DEFAULT 0,
    share_count INTEGER NOT NULL DEFAULT 0,
    like_count INTEGER NOT NULL DEFAULT 0,
    wow_count INTEGER NOT NULL DEFAULT 0,
    completion_rate REAL NOT NULL DEFAULT 0.0,
    new_followers INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE(draft_media_id, stat_date)
);

CREATE TABLE IF NOT EXISTS editorial_feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_keyword TEXT NOT NULL,
    vote TEXT NOT NULL CHECK(vote IN ('like', 'reject')),
    weight_delta REAL NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_editorial_feedback_kw ON editorial_feedback(target_keyword);

CREATE TABLE IF NOT EXISTS source_fetch_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    source_name TEXT NOT NULL,
    source_tier TEXT NOT NULL,
    status TEXT NOT NULL,
    http_status INTEGER NOT NULL DEFAULT 0,
    raw_entries INTEGER NOT NULL DEFAULT 0,
    kept_entries INTEGER NOT NULL DEFAULT 0,
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    """轻量 SQLite 数据库管理器，无常驻服务，支持 WAL、幂等和断点恢复。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(published_topics)").fetchall()}
            if "run_env" not in cols:
                conn.execute("ALTER TABLE published_topics ADD COLUMN run_env TEXT NOT NULL DEFAULT 'prod'")
            raw_cols = {r["name"] for r in conn.execute("PRAGMA table_info(raw_items)").fetchall()}
            if "engagement_json" not in raw_cols:
                conn.execute("ALTER TABLE raw_items ADD COLUMN engagement_json TEXT NOT NULL DEFAULT '{}'")
            if "timestamp_kind" not in raw_cols:
                conn.execute("ALTER TABLE raw_items ADD COLUMN timestamp_kind TEXT NOT NULL DEFAULT 'published'")
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def get_or_create_run(self, run_date: str) -> dict[str, Any]:
        """按北京日期幂等获取或创建运行记录，支撑断点恢复。"""
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM pipeline_runs WHERE run_date = ?", (run_date,)
            ).fetchone()
            if row:
                return dict(row)
            run_id = f"run-{run_date}"
            conn.execute(
                """
                INSERT INTO pipeline_runs (run_id, run_date, status, current_stage, started_at)
                VALUES (?, ?, 'RUNNING', 'INIT', ?)
                """,
                (run_id, run_date, utc_now_iso()),
            )
            created = conn.execute(
                "SELECT * FROM pipeline_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            return dict(created)

    def update_run_stage(
        self,
        run_id: str,
        stage: str,
        *,
        status: str | None = None,
        selected_topic_id: int | None = None,
        draft_media_id: str | None = None,
        peak_rss_mb: float | None = None,
        checkpoint_update: dict[str, Any] | None = None,
        error_summary: str | None = None,
        finished: bool = False,
    ) -> None:
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT checkpoint_json, peak_rss_mb FROM pipeline_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            cp = json.loads(existing["checkpoint_json"]) if existing else {}
            if checkpoint_update:
                cp.update(checkpoint_update)
            new_peak = existing["peak_rss_mb"] if existing else 0.0
            if peak_rss_mb is not None and peak_rss_mb > new_peak:
                new_peak = peak_rss_mb

            fields = ["current_stage = ?", "checkpoint_json = ?", "peak_rss_mb = ?"]
            values: list[Any] = [stage, json.dumps(cp, ensure_ascii=False), new_peak]
            if status is not None:
                fields.append("status = ?")
                values.append(status)
            if selected_topic_id is not None:
                fields.append("selected_topic_id = ?")
                values.append(selected_topic_id)
            if draft_media_id is not None:
                fields.append("draft_media_id = ?")
                values.append(draft_media_id)
            if error_summary is not None:
                fields.append("error_summary = ?")
                values.append(error_summary)
            if finished:
                fields.append("finished_at = ?")
                values.append(utc_now_iso())

            values.append(run_id)
            conn.execute(
                f"UPDATE pipeline_runs SET {', '.join(fields)} WHERE run_id = ?",
                values,
            )

    def reconcile_stale_running_runs(
        self,
        *,
        active_run_id: str | None = None,
        min_age_seconds: int = 0,
    ) -> list[dict[str, Any]]:
        """
        清理异常中断遗留的 RUNNING 状态记录：
        - 若已有真实 draft_media_id（非空且非 DRY_RUN_NO_UPLOAD），收敛为 DRAFT_READY；
        - 否则收敛为 FAILED 并补齐 finished_at 与 error_summary。
        """
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat(timespec="seconds")
        reconciled: list[dict[str, Any]] = []
        with self.transaction() as conn:
            rows = conn.execute(
                "SELECT run_id, run_date, status, current_stage, draft_media_id, started_at, error_summary "
                "FROM pipeline_runs WHERE status = 'RUNNING' ORDER BY started_at ASC"
            ).fetchall()
            for r in rows:
                rid = str(r["run_id"])
                if active_run_id and rid == active_run_id:
                    continue
                if min_age_seconds > 0:
                    try:
                        started_dt = datetime.fromisoformat(str(r["started_at"]))
                        if started_dt.tzinfo is None:
                            started_dt = started_dt.replace(tzinfo=timezone.utc)
                        if (now - started_dt).total_seconds() < min_age_seconds:
                            continue
                    except ValueError:
                        pass

                d_mid = str(r["draft_media_id"] or "").strip()
                if d_mid and d_mid != "DRY_RUN_NO_UPLOAD":
                    new_status = "DRAFT_READY"
                    err_msg = str(r["error_summary"] or "")
                else:
                    new_status = "FAILED"
                    existing_err = str(r["error_summary"] or "").strip()
                    err_msg = (
                        existing_err
                        if existing_err
                        else f"历史任务在阶段 {r['current_stage']} 异常中断，状态已从 RUNNING 自动收敛为 FAILED"
                    )

                conn.execute(
                    """
                    UPDATE pipeline_runs
                    SET status = ?, finished_at = COALESCE(finished_at, ?), error_summary = ?
                    WHERE run_id = ?
                    """,
                    (new_status, now_iso, err_msg, rid),
                )
                reconciled.append(
                    {
                        "run_id": rid,
                        "run_date": str(r["run_date"]),
                        "previous_status": "RUNNING",
                        "previous_stage": str(r["current_stage"]),
                        "new_status": new_status,
                        "error_summary": err_msg,
                    }
                )
        return reconciled

    def record_api_usage(
        self,
        run_id: str,
        provider: str,
        model: str,
        stage: str,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        image_count: int = 0,
        cost_usd: float = 0.0,
        latency_ms: int = 0,
        status: str = "OK",
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO api_usage_log
                (run_id, provider, model, stage, input_tokens, output_tokens,
                 image_count, cost_usd, latency_ms, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    provider,
                    model,
                    stage,
                    input_tokens,
                    output_tokens,
                    image_count,
                    cost_usd,
                    latency_ms,
                    status,
                    utc_now_iso(),
                ),
            )
            conn.execute(
                """
                UPDATE pipeline_runs
                SET total_cost_usd = total_cost_usd + ?
                WHERE run_id = ?
                """,
                (cost_usd, run_id),
            )

    def get_run_cost_usd(self, run_id: str) -> float:
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0.0) AS total FROM api_usage_log WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            return float(row["total"]) if row else 0.0

    def get_month_cost_usd(self, year_month: str | None = None) -> float:
        """查询自然月（UTC YYYY-MM）累计 API 费用。"""
        ym = year_month or datetime.now(timezone.utc).strftime("%Y-%m")
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0.0) AS total FROM api_usage_log WHERE created_at LIKE ?",
                (f"{ym}%",),
            ).fetchone()
            return float(row["total"]) if row else 0.0

    def log_compliance(
        self,
        run_id: str,
        stage: str,
        rule_id: str,
        action: str,
        matched_snippet: str = "",
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO compliance_audit_log
                (run_id, stage, rule_id, action, matched_snippet, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (run_id, stage, rule_id, action, matched_snippet[:300], utc_now_iso()),
            )

    def get_recent_published_topics(self, days: int = 30, run_env: str = "prod") -> list[dict[str, Any]]:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        with self.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM published_topics WHERE run_env = ? AND created_at >= ? ORDER BY created_at DESC",
                (run_env, cutoff),
            ).fetchall()
            return [dict(r) for r in rows]

    def record_published_topic(
        self,
        topic_hash: str,
        entity_fingerprint: str,
        title: str,
        key_facts: list[str],
        draft_media_id: str = "",
        created_at: str | None = None,
        run_env: str = "prod",
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO published_topics
                (run_env, topic_hash, entity_fingerprint, title, key_facts_json, draft_media_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_env,
                    topic_hash,
                    entity_fingerprint,
                    title,
                    json.dumps(key_facts, ensure_ascii=False),
                    draft_media_id,
                    created_at or utc_now_iso(),
                ),
            )

    def add_editorial_feedback(
        self,
        target_keyword: str,
        vote: str,
        *,
        weight_delta: float | None = None,
        reason: str = "",
    ) -> None:
        if vote not in ("like", "reject"):
            raise ValueError("vote 必须为 'like' 或 'reject'")
        delta = weight_delta if weight_delta is not None else (6.0 if vote == "like" else -10.0)
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO editorial_feedback (target_keyword, vote, weight_delta, reason, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (target_keyword.strip().lower(), vote, float(delta), reason.strip(), utc_now_iso()),
            )

    def get_editorial_feedback(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM editorial_feedback ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def log_source_fetch(
        self,
        run_id: str,
        source_name: str,
        source_tier: str,
        status: str,
        *,
        http_status: int = 0,
        raw_entries: int = 0,
        kept_entries: int = 0,
        detail: str = "",
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO source_fetch_log
                (run_id, source_name, source_tier, status, http_status, raw_entries, kept_entries, detail, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    source_name,
                    source_tier,
                    status,
                    http_status,
                    raw_entries,
                    kept_entries,
                    detail[:300],
                    utc_now_iso(),
                ),
            )

