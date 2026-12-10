"""模块9：微信移动端原生内联 HTML 排版模块（科技杂志风，无外部 CSS/JS 框架）。"""

from __future__ import annotations

import html
from typing import Any

from zaocha2.config import AppConfig
from zaocha2.fact_checker import EvidencePack
from zaocha2.visual_gen import VisualAsset
from zaocha2.writer import ArticleDraft


class WeChatFormatter:
    """将结构化短文与图文资产渲染为微信公众平台兼容的内联 CSS HTML。"""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.palette = config.editorial_style.get("visual_brand", {}).get("palette", {})
        self.ai_notice = str(
            config.compliance.get("ai_labeling", {}).get(
                "article_footer_notice",
                "本文由「热乎的AI早茶」基于公开官方资料整理并辅以 AI 工具协同创作与配图，仅供参考。",
            )
        )

    def render(
        self,
        draft: ArticleDraft,
        assets: list[VisualAsset],
        pack: EvidencePack,
        *,
        url_map: dict[str, str] | None = None,
    ) -> str:
        """
        渲染微信内联 HTML。
        url_map: {slot_id: wechat_mmbiz_url}；若未上传微信（离线预览），回退使用本地文件路径。
        """
        ink = self.palette.get("ink_primary", "#1F242B")
        muted = self.palette.get("ink_secondary", "#5B6472")
        indigo = self.palette.get("accent_indigo", "#2646D6")
        amber = self.palette.get("accent_amber", "#D97706")
        cream = self.palette.get("bg_cream", "#F7F5F0")
        border = self.palette.get("border_light", "#E5E2DC")

        asset_by_slot = {a.slot_id: a for a in assets if a.asset_role != "cover"}
        used_slots: set[str] = set()

        def _render_img_block(slot_id: str) -> str:
            asset = asset_by_slot.get(slot_id)
            if not asset:
                return ""
            used_slots.add(slot_id)
            src = (url_map or {}).get(slot_id) or asset.local_path
            caption = html.escape(asset.caption)
            return (
                '<section style="margin:18px 0;text-align:center;">'
                f'<img src="{html.escape(src)}" alt="{caption}" '
                'style="width:100%;height:auto;border-radius:8px;display:block;'
                f'border:1px solid {border};" />'
                f'<p style="margin:6px 0 0;font-size:12px;line-height:1.5;color:{muted};">'
                f"{caption}</p>"
                "</section>"
            )

        parts: list[str] = [
            f'<section style="font-family:-apple-system,BlinkMacSystemFont,\'PingFang SC\',\'Helvetica Neue\',sans-serif;'
            f'color:{ink};font-size:15px;line-height:1.78;letter-spacing:0.4px;padding:4px 2px;">',
            # 顶部杂志眉标
            f'<section style="border-left:4px solid {indigo};padding:8px 12px;'
            f'background-color:{cream};border-radius:0 6px 6px 0;margin:0 0 18px;">'
            f'<p style="margin:0;font-size:12px;color:{indigo};font-weight:700;letter-spacing:1px;">'
            '热乎的AI早茶 · 每日一题</p>'
            f'<p style="margin:6px 0 0;font-size:15px;font-weight:600;color:{ink};line-height:1.7;">'
            f"{html.escape(draft.opening)}</p>"
            "</section>",
        ]

        for idx, sec in enumerate(draft.sections, start=1):
            heading = html.escape(str(sec.get("heading", "")).strip())
            if heading:
                parts.append(
                    f'<section style="margin:24px 0 12px;display:flex;align-items:baseline;">'
                    f'<span style="display:inline-block;background-color:{indigo};color:#FFFFFF;'
                    f'font-size:12px;font-weight:700;padding:2px 7px;border-radius:4px;margin-right:8px;">'
                    f"0{idx}</span>"
                    f'<span style="font-size:17px;font-weight:700;color:{ink};">{heading}</span>'
                    "</section>"
                )
            paras = [str(p).strip() for p in sec.get("paragraphs", []) if str(p).strip()]
            slots = [str(s).strip() for s in sec.get("image_slot_ids", []) if str(s).strip()]
            # 严格图文交替：每段文字后最多穿插 1 张图，绝不连续堆砌多张图片
            for p_idx, p_raw in enumerate(paras):
                parts.append(
                    f'<p style="margin:0 0 14px;font-size:15px;line-height:1.78;color:{ink};">'
                    f"{html.escape(p_raw)}</p>"
                )
                if p_idx < len(slots):
                    img_html = _render_img_block(slots[p_idx])
                    if img_html:
                        parts.append(img_html)
            # 若该节仍有剩余配图槽位且无更多段落，仅在结论前由剩余段落承接，不连续堆叠
            if len(slots) > len(paras) and not paras:
                img_html = _render_img_block(slots[0])
                if img_html:
                    parts.append(img_html)

        # 早茶结论卡片
        if draft.conclusion:
            parts.append(
                f'<section style="margin:22px 0;padding:14px 16px;background-color:{cream};'
                f'border:1px solid {border};border-top:3px solid {amber};border-radius:6px;">'
                f'<p style="margin:0 0 6px;font-size:14px;font-weight:700;color:{amber};">☕ 早茶结论</p>'
                f'<p style="margin:0;font-size:15px;line-height:1.75;color:{ink};">'
                f"{html.escape(draft.conclusion)}</p>"
                "</section>"
            )

        # 信息来源与参考
        if pack.sources:
            src_items = "".join(
                f'<p style="margin:3px 0;font-size:12px;color:{muted};line-height:1.5;">'
                f"· {html.escape(s['source_name'])}（{html.escape(s['published_at'][:10])}）"
                f" — {html.escape(s['source_url'])}</p>"
                for s in pack.sources[:6]
            )
            parts.append(
                f'<section style="margin:18px 0 12px;padding-top:12px;border-top:1px dashed {border};">'
                f'<p style="margin:0 0 6px;font-size:12px;font-weight:700;color:{muted};">信息来源与核查参考</p>'
                f"{src_items}</section>"
            )

        # 合规 AI 辅助声明提示条
        parts.append(
            f'<section style="margin:12px 0 0;padding:10px 12px;background-color:#F1F3F5;'
            f'border-radius:6px;font-size:12px;line-height:1.6;color:{muted};">'
            f"{html.escape(self.ai_notice)}</section>"
        )
        parts.append("</section>")
        return "\n".join(parts)

    def render_standalone_mobile_html(
        self,
        draft: ArticleDraft,
        assets: list[VisualAsset],
        pack: EvidencePack,
        *,
        qa_summary: str = "",
    ) -> str:
        """生成自包含、可直接在任意浏览器打开的手机端高清图文预览 HTML（内嵌 Base64 原图）。"""
        import base64
        from pathlib import Path

        b64_map: dict[str, str] = {}
        cover_b64 = ""
        for a in assets:
            p = Path(a.local_path)
            if not p.exists():
                continue
            b64_uri = "data:image/png;base64," + base64.b64encode(p.read_bytes()).decode("ascii")
            if a.asset_role == "cover":
                cover_b64 = b64_uri
            else:
                b64_map[a.slot_id] = b64_uri

        body_html = self.render(draft, assets, pack, url_map=b64_map)
        cover_tag = (
            f'<img src="{cover_b64}" alt="封面图" style="width:100%;height:auto;display:block;" />'
            if cover_b64
            else ""
        )
        meta_line = f"热乎的AI早茶 · 正文 {draft.char_count} 字" + (f" · {qa_summary}" if qa_summary else "")
        return (
            "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'/>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'/>"
            f"<title>{html.escape(draft.title)}</title></head>"
            "<body style='margin:0;padding:24px 12px;background:#ECEAE4;"
            "font-family:-apple-system,BlinkMacSystemFont,PingFang SC,sans-serif;'>"
            "<div style='max-width:430px;margin:0 auto;background:#FFFFFF;border-radius:16px;"
            "box-shadow:0 12px 32px rgba(0,0,0,0.08);overflow:hidden;'>"
            f"{cover_tag}<div style='padding:18px 18px 24px;'>"
            f"<h1 style='margin:0 0 8px;font-size:21px;line-height:1.4;color:#1F242B;'>{html.escape(draft.title)}</h1>"
            f"<p style='margin:0 0 16px;font-size:12px;color:#5B6472;'>{html.escape(meta_line)}</p>"
            f"{body_html}</div></div></body></html>"
        )
