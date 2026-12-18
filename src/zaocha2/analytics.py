"""模块13：运营数据复盘与选题策略权重优化建议模块（P7）。"""

from __future__ import annotations

import csv
from collections import defaultdict
from pathlib import Path
from typing import Any

from zaocha2.db import Database, utc_now_iso


class AnalyticsReviewer:
    """导入/拉取公众号阅读、分享、在看与完读率数据，生成周度复盘与可审阅调优建议。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    def import_csv(self, csv_path: Path) -> int:
        count = 0
        with csv_path.open("r", encoding="utf-8-sig") as fh, self.db.transaction() as conn:
            reader = csv.DictReader(fh)
            for row in reader:
                if not (row.get("draft_media_id") or "").strip() or not (row.get("stat_date") or "").strip():
                    raise ValueError("每行须提供 draft_media_id 和 stat_date，防止数据覆盖")
                conn.execute(
                    """
                    INSERT OR REPLACE INTO wechat_analytics
                    (draft_media_id, stat_date, title, topic_category, title_style,
                     char_count, read_count, share_count, like_count, wow_count,
                     completion_rate, new_followers, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row.get("draft_media_id", ""),
                        row.get("stat_date", ""),
                        row.get("title", ""),
                        row.get("topic_category", "综合"),
                        row.get("title_style", "综合"),
                        int(row.get("char_count", 0) or 0),
                        int(row.get("read_count", 0) or 0),
                        int(row.get("share_count", 0) or 0),
                        int(row.get("like_count", 0) or 0),
                        int(row.get("wow_count", 0) or 0),
                        float(row.get("completion_rate", 0.0) or 0.0),
                        int(row.get("new_followers", 0) or 0),
                        utc_now_iso(),
                    ),
                )
                count += 1
        return count

    def build_weekly_report(self, limit: int = 14) -> dict[str, Any]:
        with self.db.transaction() as conn:
            rows = conn.execute(
                """SELECT a.* FROM wechat_analytics a
                   JOIN (SELECT draft_media_id, MAX(stat_date) AS last_date FROM wechat_analytics
                         GROUP BY draft_media_id) b
                   ON a.draft_media_id=b.draft_media_id AND a.stat_date=b.last_date
                   ORDER BY a.stat_date DESC, a.id DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        records = [dict(r) for r in rows]
        if not records:
            return {"count": 0, "summary": "暂无运营复盘数据", "recommendations": []}

        avg_read = sum(r["read_count"] for r in records) / len(records)
        avg_share_rate = sum(
            (r["share_count"] / max(r["read_count"], 1)) for r in records
        ) / len(records)
        avg_comp = sum(r["completion_rate"] for r in records) / len(records)

        style_reads: dict[str, list[int]] = defaultdict(list)
        for r in records:
            style_reads[r["title_style"] or "综合"].append(r["read_count"])
        best_style = max(
            style_reads.items(),
            key=lambda kv: sum(kv[1]) / max(len(kv[1]), 1),
        )[0]

        recs = [
            f"近期表现最佳标题风格为「{best_style}」，建议在标题竞争中适当提高该风格候选比例。",
        ]
        if avg_comp < 0.55:
            recs.append("平均完读率低于 55%，检查读者流失位置，优先删除重复背景、前置有用结论。")
        if avg_share_rate < 0.04:
            recs.append("平均转发率低于 4%，尝试提供可复用的操作步骤或有依据的对比图。")

        if len(records) < 5:
            recs = ["有效文章不足5篇，暂不据此调整选题和标题。"]
        groups = defaultdict(list)
        for r in records:
            groups[r["topic_category"] or "综合"].append(r)
        return {
            "by_topic": {k: {"count": len(rows),
                             "avg_reads": round(sum(r["read_count"] for r in rows) / len(rows), 1),
                             "share_pct": round(100 * sum(r["share_count"] for r in rows)
                                                / max(1, sum(r["read_count"] for r in rows)), 2)}
                         for k, rows in groups.items()},
            "count": len(records),
            "avg_read": round(avg_read, 1),
            "avg_share_rate": round(avg_share_rate * 100, 2),
            "avg_completion_rate": round(avg_comp * 100, 2),
            "best_title_style": best_style,
            "recommendations": recs,
        }
