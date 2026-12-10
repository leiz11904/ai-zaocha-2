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
        after_opening_insert_idx = len(parts)

        # 收集正文小节中超出段落数的溢出槽位，以及任何未被分配到段落的正文配图，确保不丢图且绝不两图连堆
        referenced_slots: list[str] = []
        for sec in draft.sections:
            for s in sec.get("image_slot_ids", []):
                s_clean = str(s).strip()
                if s_clean in asset_by_slot and s_clean not in referenced_slots:
                    referenced_slots.append(s_clean)
        unreferenced_slots = [sid for sid in asset_by_slot if sid not in referenced_slots]
        overflow_queue: list[str] = []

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
            slots = [
                str(s).strip()
                for s in sec.get("image_slot_ids", [])
                if str(s).strip() in asset_by_slot
            ]
            # 严格图文交替：每段文字后最多穿插 1 张图，多余槽位进入 overflow_queue 由无图文本块承接
            for p_idx, p_raw in enumerate(paras):
                parts.append(
                    f'<p style="margin:0 0 14px;font-size:15px;line-height:1.78;color:{ink};">'
                    f"{html.escape(p_raw)}</p>"
                )
                chosen_slot = ""
                if p_idx < len(slots) and slots[p_idx] not in used_slots:
                    chosen_slot = slots[p_idx]
                elif overflow_queue:
                    chosen_slot = overflow_queue.pop(0)
                elif unreferenced_slots:
                    chosen_slot = unreferenced_slots.pop(0)
                if chosen_slot:
                    img_html = _render_img_block(chosen_slot)
                    if img_html:
                        parts.append(img_html)

            for extra_slot in slots[len(paras):]:
                if extra_slot not in used_slots and extra_slot not in overflow_queue:
                    overflow_queue.append(extra_slot)

        remaining_slots = [s for s in (overflow_queue + unreferenced_slots) if s not in used_slots]
        # 优先在黄金开头卡片之后（01 小标题之前）承接 1 张溢出图，天然有文字隔开
        if remaining_slots:
            first_rem_html = _render_img_block(remaining_slots.pop(0))
            if first_rem_html:
                parts.insert(after_opening_insert_idx, first_rem_html)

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

        # 若仍有 1 张剩余图（如第7或第8张图），置于早茶结论卡片之后、信息来源之前
        while remaining_slots:
            rem_html = _render_img_block(remaining_slots.pop(0))
            if rem_html:
                parts.append(rem_html)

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

    def render_mobile_long_image_and_pdf(
        self,
        draft: ArticleDraft,
        assets: list[VisualAsset],
        pack: EvidencePack,
        *,
        png_path: Any,
        pdf_path: Any,
    ) -> None:
        """零常驻浏览器、纯 Pillow 原生渲染 2x 高清手机端长截图 PNG 与完整多页 PDF 预览。"""
        from pathlib import Path
        from PIL import Image, ImageDraw, ImageFont

        font_candidates = [
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
        bold_candidates = [
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
        ] + font_candidates

        def _font(cands: list[str], size: int) -> Any:
            for fp in cands:
                if Path(fp).exists():
                    try:
                        return ImageFont.truetype(fp, size=size)
                    except OSError:
                        continue
            return ImageFont.load_default()

        f_title = _font(bold_candidates, 40)
        f_h2 = _font(bold_candidates, 33)
        f_body = _font(font_candidates, 28)
        f_small = _font(font_candidates, 22)
        f_badge = _font(bold_candidates, 22)

        canvas_w = 860
        card_x = 30
        card_w = 800
        pad_x = 40
        content_w = card_w - pad_x * 2

        dummy = Image.new("RGB", (64, 64), "#FFFFFF")
        ddraw = ImageDraw.Draw(dummy)

        def _wrap(text: str, font: Any, max_w: int) -> list[str]:
            lines: list[str] = []
            for raw_line in text.splitlines():
                cur = ""
                for ch in raw_line:
                    trial = cur + ch
                    if ddraw.textlength(trial, font=font) <= max_w:
                        cur = trial
                    else:
                        if cur:
                            lines.append(cur)
                        cur = ch
                if cur:
                    lines.append(cur)
            return lines or [""]

        # 先构建绘制指令流计算精确总高度
        ops: list[tuple[str, Any]] = []
        y = 30

        cover_asset = next((a for a in assets if a.asset_role == "cover"), None)
        if cover_asset and Path(cover_asset.local_path).exists():
            with Image.open(cover_asset.local_path) as cim:
                ch = int(card_w * (cim.height / max(cim.width, 1)))
            ops.append(("cover", (cover_asset.local_path, y, ch)))
            y += ch + 32
        else:
            y += 28

        for tl in _wrap(draft.title, f_title, content_w):
            ops.append(("text", (card_x + pad_x, y, tl, f_title, "#1F242B")))
            y += 54
        y += 8
        ops.append(("text", (card_x + pad_x, y, f"热乎的AI早茶 · 正文 {draft.char_count} 字", f_small, "#5B6472")))
        y += 46

        # 黄金开头卡片
        open_lines = _wrap(draft.opening, f_body, content_w - 36)
        box_h = 44 + len(open_lines) * 44 + 24
        ops.append(("box", (card_x + pad_x, y, content_w, box_h, "#F7F5F0", "#2646D6")))
        ops.append(("text", (card_x + pad_x + 22, y + 14, "热乎的AI早茶 · 每日一题", f_badge, "#2646D6")))
        oy = y + 48
        for ol in open_lines:
            ops.append(("text", (card_x + pad_x + 22, oy, ol, f_body, "#1F242B")))
            oy += 44
        y += box_h + 28

        asset_by_slot = {a.slot_id: a for a in assets if a.asset_role != "cover"}

        def _schedule_inline_img(slot_id: str) -> None:
            nonlocal y
            ast = asset_by_slot.get(slot_id)
            if not ast or not Path(ast.local_path).exists():
                return
            with Image.open(ast.local_path) as iim:
                ih = int(content_w * (iim.height / max(iim.width, 1)))
            ops.append(("inline_img", (ast.local_path, card_x + pad_x, y, content_w, ih)))
            y += ih + 10
            for cl in _wrap(ast.caption, f_small, content_w):
                ops.append(("text", (card_x + pad_x, y, cl, f_small, "#5B6472")))
                y += 32
            y += 22

        for idx, sec in enumerate(draft.sections, start=1):
            heading = str(sec.get("heading", "")).strip()
            if heading:
                y += 12
                ops.append(("heading", (card_x + pad_x, y, f"0{idx}  {heading}")))
                y += 54
            paras = [str(p).strip() for p in sec.get("paragraphs", []) if str(p).strip()]
            slots = [str(s).strip() for s in sec.get("image_slot_ids", []) if str(s).strip()]
            for p_i, p_txt in enumerate(paras):
                for pl in _wrap(p_txt, f_body, content_w):
                    ops.append(("text", (card_x + pad_x, y, pl, f_body, "#1F242B")))
                    y += 46
                y += 16
                if p_i < len(slots):
                    _schedule_inline_img(slots[p_i])
            if len(slots) > len(paras) and not paras:
                _schedule_inline_img(slots[0])

        if draft.conclusion:
            y += 10
            conc_lines = _wrap(draft.conclusion, f_body, content_w - 36)
            c_h = 52 + len(conc_lines) * 44 + 22
            ops.append(("box", (card_x + pad_x, y, content_w, c_h, "#F7F5F0", "#D97706")))
            ops.append(("text", (card_x + pad_x + 20, y + 16, "早茶结论", f_badge, "#D97706")))
            cy = y + 52
            for cl in conc_lines:
                ops.append(("text", (card_x + pad_x + 20, cy, cl, f_body, "#1F242B")))
                cy += 44
            y += c_h + 26

        if pack.sources:
            ops.append(("text", (card_x + pad_x, y, "信息来源与核查参考", f_badge, "#5B6472")))
            y += 36
            for s in pack.sources[:5]:
                s_txt = f"· {s['source_name']} ({s['published_at'][:10]}) {s['source_url']}"
                for sl in _wrap(s_txt, f_small, content_w):
                    ops.append(("text", (card_x + pad_x, y, sl, f_small, "#5B6472")))
                    y += 30
                y += 6

        y += 14
        for nl in _wrap(self.ai_notice, f_small, content_w):
            ops.append(("text", (card_x + pad_x, y, nl, f_small, "#5B6472")))
            y += 30
        total_h = y + 50
        dummy.close()

        canvas = Image.new("RGB", (canvas_w, total_h), "#ECEAE4")
        draw = ImageDraw.Draw(canvas)
        draw.rounded_rectangle([card_x, 30, card_x + card_w, total_h - 30], radius=24, fill="#FFFFFF")

        for kind, payload in ops:
            if kind == "cover":
                p_str, py, ch = payload
                with Image.open(p_str) as im:
                    resized = im.convert("RGB").resize((card_w, ch), Image.Resampling.LANCZOS)
                canvas.paste(resized, (card_x, py))
                resized.close()
            elif kind == "inline_img":
                p_str, px, py, iw, ih = payload
                with Image.open(p_str) as im:
                    resized = im.convert("RGB").resize((iw, ih), Image.Resampling.LANCZOS)
                canvas.paste(resized, (px, py))
                resized.close()
            elif kind == "box":
                bx, by, bw, bh, bg_col, bar_col = payload
                draw.rounded_rectangle([bx, by, bx + bw, by + bh], radius=10, fill=bg_col)
                draw.rectangle([bx, by, bx + 8, by + bh], fill=bar_col)
            elif kind == "heading":
                hx, hy, htxt = payload
                draw.text((hx, hy), htxt, font=f_h2, fill="#2646D6")
            elif kind == "text":
                tx, ty, txt, fnt, col = payload
                draw.text((tx, ty), txt, font=fnt, fill=col)

        png_out = Path(png_path)
        pdf_out = Path(pdf_path)
        png_out.parent.mkdir(parents=True, exist_ok=True)
        canvas.save(png_out, format="PNG", optimize=True)

        # 切片生成多页高清 PDF，方便直接审阅打印
        page_h = 1800
        pages: list[Image.Image] = []
        for top in range(0, total_h, page_h):
            bottom = min(top + page_h, total_h)
            crop = canvas.crop((0, top, canvas_w, bottom))
            if crop.height < page_h and top > 0:
                padded = Image.new("RGB", (canvas_w, page_h), "#ECEAE4")
                padded.paste(crop, (0, 0))
                crop.close()
                pages.append(padded)
            else:
                pages.append(crop)
        if pages:
            pages[0].save(pdf_out, "PDF", resolution=144.0, save_all=True, append_images=pages[1:])
            for pg in pages:
                pg.close()
        canvas.close()
