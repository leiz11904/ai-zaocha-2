"""模块8：真实数据图表生成模块（matplotlib Agg 无头渲染，科技杂志质感，低内存即时释放）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import font_manager

from zaocha2.config import AppConfig
from zaocha2.db import Database, utc_now_iso
from zaocha2.telemetry import release_memory
from zaocha2.visual_gen import VisualAsset

FONT_PATHS = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
]


def _configure_cjk_font() -> str:
    for fp in FONT_PATHS:
        if Path(fp).exists():
            font_manager.fontManager.addfont(fp)
            prop = font_manager.FontProperties(fname=fp)
            name = prop.get_name()
            plt.rcParams["font.sans-serif"] = [name, "DejaVu Sans"]
            plt.rcParams["axes.unicode_minus"] = False
            return name
    plt.rcParams["axes.unicode_minus"] = False
    return "DejaVu Sans"


class ChartGenerator:
    """严格基于 EvidencePack 真实数据渲染科技杂志风图表，严禁虚构平滑曲线。"""

    def __init__(self, config: AppConfig, db: Database) -> None:
        self.config = config
        self.db = db
        self.palette = config.editorial_style.get("visual_brand", {}).get("palette", {})
        self.footer_tpl = str(
            config.compliance.get("ai_labeling", {}).get(
                "chart_footer_template", "数据来源：{source}（{date}）| 热乎的AI早茶制图"
            )
        )
        _configure_cjk_font()

    def render_charts(
        self,
        run_id: str,
        output_dir: Path,
        chart_specs: list[dict[str, Any]],
    ) -> list[VisualAsset]:
        output_dir.mkdir(parents=True, exist_ok=True)
        assets: list[VisualAsset] = []

        bg_cream = self.palette.get("bg_cream", "#F7F5F0")
        ink_primary = self.palette.get("ink_primary", "#1F242B")
        ink_secondary = self.palette.get("ink_secondary", "#5B6472")
        accent_indigo = self.palette.get("accent_indigo", "#2646D6")
        accent_amber = self.palette.get("accent_amber", "#D97706")
        accent_teal = self.palette.get("accent_teal", "#0F766E")

        for idx, spec in enumerate(chart_specs):
            slot_id = str(spec.get("slot_id") or f"chart_{idx + 1}")
            labels = [str(x) for x in spec.get("labels", [])]
            raw_vals = spec.get("values", [])
            values: list[float] = []
            for rv in raw_vals:
                if isinstance(rv, (int, float)):
                    values.append(float(rv))
                else:
                    import re as _re
                    m_num = _re.search(r"-?\d+(?:\.\d+)?", str(rv))
                    if m_num:
                        values.append(float(m_num.group(0)))
            if not labels or len(labels) != len(values):
                continue

            title = str(spec.get("title", "核心指标实测对比"))
            subtitle = str(spec.get("subtitle", ""))
            unit = str(spec.get("unit", ""))
            source_name = str(spec.get("source_name", "官方技术报告"))
            source_date = str(spec.get("source_date", "2026"))
            chart_type = str(spec.get("chart_type", "horizontal_bar"))

            fig, ax = plt.subplots(figsize=(9.0, 5.2), dpi=120)
            fig.patch.set_facecolor(bg_cream)
            ax.set_facecolor(bg_cream)

            colors = [accent_indigo if i == 0 else (accent_amber if i == 1 else accent_teal) for i in range(len(values))]
            if chart_type == "line":
                ax.plot(labels, values, marker="o", linewidth=2.8, markersize=8, color=accent_indigo)
                for x_i, y_v in enumerate(values):
                    ax.annotate(
                        f"{y_v:g}{unit}",
                        (x_i, y_v),
                        textcoords="offset points",
                        xytext=(0, 10),
                        ha="center",
                        fontsize=10,
                        fontweight="bold",
                        color=ink_primary,
                    )
                ax.grid(axis="y", linestyle="--", alpha=0.35, color=ink_secondary)
            else:
                y_pos = list(range(len(labels)))
                bars = ax.barh(y_pos, values, height=0.55, color=colors, edgecolor="none")
                ax.set_yticks(y_pos)
                ax.set_yticklabels(labels, fontsize=11, color=ink_primary, fontweight="bold")
                ax.invert_yaxis()
                max_v = max(values) if values else 1.0
                ax.set_xlim(0, max_v * 1.24)
                for bar, val in zip(bars, values):
                    ax.text(
                        bar.get_width() + max_v * 0.025,
                        bar.get_y() + bar.get_height() / 2,
                        f"{val:g}{unit}",
                        va="center",
                        ha="left",
                        fontsize=11,
                        fontweight="bold",
                        color=ink_primary,
                    )
                ax.grid(axis="x", linestyle="--", alpha=0.3, color=ink_secondary)

            for spine in ("top", "right"):
                ax.spines[spine].set_visible(False)
            ax.spines["left"].set_color("#D1CFC7")
            ax.spines["bottom"].set_color("#D1CFC7")
            ax.tick_params(colors=ink_secondary, labelsize=10)

            # 顶部红色/靛蓝杂志风强调线
            fig.subplots_adjust(top=0.80, bottom=0.16, left=0.24, right=0.95)
            fig.text(0.05, 0.92, title, fontsize=15, fontweight="bold", color=ink_primary)
            if subtitle:
                fig.text(0.05, 0.86, subtitle, fontsize=10.5, color=ink_secondary)

            footer = self.footer_tpl.format(source=source_name, date=source_date)
            fig.text(0.05, 0.04, footer, fontsize=9, color=ink_secondary)

            out_path = output_dir / f"{slot_id}.png"
            fig.savefig(out_path, dpi=120, facecolor=bg_cream)
            plt.close(fig)
            plt.close("all")

            asset = VisualAsset(
                slot_id=slot_id,
                asset_role="inline_chart",
                local_path=str(out_path),
                source_type="local_chart",
                model_or_source=f"matplotlib:{source_name}",
                caption=f"{title}（{footer}）",
                prompt_or_spec=json.dumps(spec, ensure_ascii=False),
                ai_labeled=True,
                implicit_meta_hash="LOCAL_DATA_CHART",
            )
            assets.append(asset)
            with self.db.transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO media_assets
                    (run_id, asset_role, local_path, source_type, model_or_source,
                     prompt_or_spec, ai_labeled, implicit_meta_hash, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        asset.asset_role,
                        asset.local_path,
                        asset.source_type,
                        asset.model_or_source,
                        asset.prompt_or_spec,
                        1,
                        asset.implicit_meta_hash,
                        utc_now_iso(),
                    ),
                )
            release_memory()

        return assets
