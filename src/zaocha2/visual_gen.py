"""模块7：Nano Banana 视觉生产与 GB 45438-2025 双标识后处理模块（串行低内存）。"""

from __future__ import annotations

import hashlib
import io
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont
from PIL.PngImagePlugin import PngInfo

from zaocha2.config import AppConfig
from zaocha2.db import Database, utc_now_iso
from zaocha2.llm_client import GeminiClient
from zaocha2.telemetry import release_memory

CJK_FONT_CANDIDATES = [
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]


@dataclass
class VisualAsset:
    slot_id: str
    asset_role: str            # cover | inline_ai | inline_chart
    local_path: str
    source_type: str           # ai_generated | local_chart
    model_or_source: str
    caption: str
    prompt_or_spec: str
    ai_labeled: bool
    implicit_meta_hash: str


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in CJK_FONT_CANDIDATES:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _center_crop_resize(img: Image.Image, target_w: int, target_h: int) -> Image.Image:
    src_w, src_h = img.size
    target_ratio = target_w / target_h
    src_ratio = src_w / src_h
    if src_ratio > target_ratio:
        new_w = int(src_h * target_ratio)
        left = (src_w - new_w) // 2
        box = (left, 0, left + new_w, src_h)
    else:
        new_h = int(src_w / target_ratio)
        top = (src_h - new_h) // 2
        box = (0, top, src_w, top + new_h)
    return img.crop(box).resize((target_w, target_h), Image.Resampling.LANCZOS)


def _apply_explicit_badge(img: Image.Image, badge_text: str) -> Image.Image:
    """在图片右下角叠加克制、清晰可见的显式 AI 标识角标。"""
    rgba = img.convert("RGBA")
    overlay = Image.new("RGBA", rgba.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font_size = max(14, int(rgba.width * 0.018))
    font = _load_font(font_size)
    bbox = draw.textbbox((0, 0), badge_text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    pad_x, pad_y = 10, 5
    margin = 14
    x1 = rgba.width - margin
    y1 = rgba.height - margin
    x0 = x1 - tw - pad_x * 2
    y0 = y1 - th - pad_y * 2
    draw.rounded_rectangle([x0, y0, x1, y1], radius=6, fill=(20, 24, 32, 165))
    draw.text((x0 + pad_x, y0 + pad_y - 1), badge_text, font=font, fill=(245, 245, 245, 235))
    merged = Image.alpha_composite(rgba, overlay).convert("RGB")
    rgba.close()
    overlay.close()
    return merged


def save_png_with_gb45438_metadata(
    img: Image.Image,
    out_path: Path,
    *,
    produce_id: str,
    model_id: str,
    badge_text: str | None = None,
) -> str:
    """保存 PNG 并写入符合 GB 45438-2025 的隐式元数据字段，同时回读校验并返回哈希。"""
    processed = _apply_explicit_badge(img, badge_text) if badge_text else img.convert("RGB")
    meta_payload = {
        "Label": "AI_GENERATED",
        "Standard": "GB 45438-2025",
        "ContentProducer": "zaocha2-system",
        "ProduceID": produce_id,
        "Model": model_id,
        "GeneratedAt": utc_now_iso(),
    }
    meta_json = json.dumps(meta_payload, ensure_ascii=False, separators=(",", ":"))
    pnginfo = PngInfo()
    pnginfo.add_text("AIGC", meta_json)
    pnginfo.add_text("Label", "AI_GENERATED")
    pnginfo.add_text("ContentProducer", "zaocha2-system")
    pnginfo.add_text("ProduceID", produce_id)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    processed.save(out_path, format="PNG", pnginfo=pnginfo, optimize=True)
    processed.close()

    # 回读校验隐式标识确实落盘未被剥离
    with Image.open(out_path) as verify_img:
        aigc_read = verify_img.info.get("AIGC", "")
        if "AI_GENERATED" not in aigc_read:
            raise RuntimeError(f"GB 45438-2025 隐式元数据写入校验失败: {out_path}")
    return hashlib.sha256(meta_json.encode("utf-8")).hexdigest()[:24]


class VisualProducer:
    """Nano Banana 视觉资产生成器（严格串行、单张生成后立即释放内存）。"""

    def __init__(self, config: AppConfig, db: Database, llm: GeminiClient) -> None:
        self.config = config
        self.db = db
        self.llm = llm
        self.brand_prefix = str(
            config.editorial_style.get("visual_brand", {}).get("magazine_prompt_prefix", "")
        ).strip()
        ed = config.editorial_style.get("editorial", {})
        self.cover_w = int(ed.get("cover_width", 900))
        self.cover_h = int(ed.get("cover_height", 383))
        ai_lbl = config.compliance.get("ai_labeling", {})
        self.require_explicit_badge = bool(ai_lbl.get("require_explicit_image_badge", False))
        self.badge_text = (
            str(ai_lbl.get("explicit_badge_text", "")).strip()
            if self.require_explicit_badge
            else ""
        )

    def generate_assets(
        self,
        run_id: str,
        output_dir: Path,
        visual_prompts: list[dict[str, str]],
    ) -> list[VisualAsset]:
        output_dir.mkdir(parents=True, exist_ok=True)
        assets: list[VisualAsset] = []

        for idx, spec in enumerate(visual_prompts):
            slot_id = str(spec.get("slot_id") or f"img_{idx}")
            role = str(spec.get("role") or ("cover" if idx == 0 else "inline_ai"))
            caption = str(spec.get("caption") or "").strip()
            raw_prompt = str(spec.get("prompt_en") or spec.get("prompt") or "").strip()
            full_prompt = f"{self.brand_prefix}\nScene: {raw_prompt}".strip()

            aspect = "16:9" if role == "cover" else "4:5"
            logging.getLogger("zaocha2.visual_gen").info(
                "[视觉生产 %d/%d] 正在生成 %s (%s)...", idx + 1, len(visual_prompts), slot_id, role
            )
            resp = self.llm.generate_image(
                run_id=run_id,
                stage=f"visual_{role}_{slot_id}",
                prompt=full_prompt,
                aspect_ratio=aspect,
            )

            with Image.open(io.BytesIO(resp.image_bytes)) as src_img:
                if role == "cover":
                    resized = _center_crop_resize(src_img, self.cover_w, self.cover_h)
                else:
                    target_w = min(src_img.width, 1080)
                    target_h = int(src_img.height * (target_w / max(src_img.width, 1)))
                    resized = src_img.resize((target_w, max(target_h, 1)), Image.Resampling.LANCZOS)

            out_path = output_dir / f"{slot_id}.png"
            produce_id = f"{run_id}-{slot_id}"
            meta_hash = save_png_with_gb45438_metadata(
                resized,
                out_path,
                produce_id=produce_id,
                model_id=resp.model,
                badge_text=(self.badge_text or None),
            )
            resized.close()

            asset = VisualAsset(
                slot_id=slot_id,
                asset_role=role,
                local_path=str(out_path),
                source_type="ai_generated",
                model_or_source=resp.model,
                caption=caption,
                prompt_or_spec=full_prompt,
                ai_labeled=True,
                implicit_meta_hash=meta_hash,
            )
            assets.append(asset)
            self._persist_asset(run_id, asset)
            release_memory()

        return assets

    def _persist_asset(self, run_id: str, asset: VisualAsset) -> None:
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
                    1 if asset.ai_labeled else 0,
                    asset.implicit_meta_hash,
                    utc_now_iso(),
                ),
            )
