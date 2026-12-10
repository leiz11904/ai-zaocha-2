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
                "SELECT * FROM wechat_analytics ORDER BY stat_date DESC LIMIT ?",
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
            recs.append("平均完读率低于 55%，建议将正文进一步收紧至 550~680 字并前置核心数据图。")
        if avg_share_rate < 0.04:
            recs.append("平均转发率低于 4%，建议强化『早茶结论』卡片的实用对比表格与可转发金句。")

        return {
            "count": len(records),
            "avg_read": round(avg_read, 1),
            "avg_share_rate": round(avg_share_rate * 100, 2),
            "avg_completion_rate": round(avg_comp * 100, 2),
            "best_title_style": best_style,
            "recommendations": recs,
        }
