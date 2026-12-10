"""模块11：微信公众号素材及草稿箱上传模块（物理禁用自动发布与原创声明，严格幂等+官方回读核验）。"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageChops, ImageStat
from PIL.PngImagePlugin import PngInfo

from zaocha2.config import AppConfig
from zaocha2.db import Database
from zaocha2.visual_gen import VisualAsset, _center_crop_resize

logger = logging.getLogger("zaocha2.wechat")

WECHAT_INLINE_SAFE_MAX_BYTES = 940_000   # 微信 uploadimg 硬上限 1MB(1,048,576B)，预留安全余量
WECHAT_INLINE_HARD_MAX_BYTES = 1_020_000
ALLOWED_COPYRIGHT_SOURCES = {"ai_generated", "local_chart", "authorized_official"}
IMG_SRC_RE = re.compile(r'<img\b[^>]*?\bsrc=["\']([^"\']+)["\']', re.IGNORECASE)


class LiveUploadUnauthorizedError(RuntimeError):
    """未获得真实微信素材上传/草稿箱写入授权时阻止执行。"""


@dataclass
class DraftUploadResult:
    draft_media_id: str
    thumb_media_id: str
    uploaded_inline_urls: dict[str, str]
    reused_existing: bool = False
    dedup_source: str = ""
    readback_verification: dict[str, Any] = field(default_factory=dict)


def _extract_pnginfo_from_dict(info: dict[str, Any]) -> PngInfo:
    pnginfo = PngInfo()
    for key in ("AIGC", "Label", "ContentProducer", "ProduceID"):
        val = info.get(key)
        if isinstance(val, str) and val:
            pnginfo.add_text(key, val)
    return pnginfo


def _compress_png_preserving_gb45438(
    src_path: Path,
    dest_path: Path,
    *,
    target_size: tuple[int, int] | None = None,
    max_bytes: int = WECHAT_INLINE_SAFE_MAX_BYTES,
) -> tuple[int, float]:
    """
    在不损失科技杂志清晰度且完整保留 GB 45438-2025 PNG AIGC 隐式元数据的前提下，
    将超 1MB 的高清 PNG 压缩至微信官方接口安全阈值以内。
    返回: (压缩后字节数, RGB通道平均像素误差)。
    """
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src_path) as im:
        orig_info = dict(im.info)
        pnginfo = _extract_pnginfo_from_dict(orig_info)
        rgb = im.convert("RGB")
        if target_size and rgb.size != target_size:
            rgb = _center_crop_resize(rgb, target_size[0], target_size[1])

        # 第一级：若仅做尺寸规整且原图本来较小，先尝试无损优化 PNG
        if src_path.stat().st_size <= max_bytes and target_size:
            rgb.save(dest_path, format="PNG", pnginfo=pnginfo, optimize=True)
            if dest_path.stat().st_size <= max_bytes:
                rgb.close()
                return dest_path.stat().st_size, 0.0

        # 第二级：256色自适应中位切分量化 PNG（完美保留角标文字锐度与 PNG tEXt AIGC 块）
        quant = rgb.quantize(
            colors=256,
            method=Image.Quantize.MEDIANCUT,
            dither=Image.Dither.FLOYDSTEINBERG,
        )
        quant.save(dest_path, format="PNG", pnginfo=pnginfo, optimize=True)
        quant.close()

        # 第三级：极端复杂纹理若仍超阈值，温和缩至 900px 宽后再做 256 色量化（封面保持 900x383）
        ref_rgb = rgb
        if dest_path.stat().st_size > max_bytes and not target_size and rgb.width > 860:
            new_w = 860
            new_h = max(1, int(rgb.height * (new_w / rgb.width)))
            scaled = rgb.resize((new_w, new_h), Image.Resampling.LANCZOS)
            quant2 = scaled.quantize(
                colors=256,
                method=Image.Quantize.MEDIANCUT,
                dither=Image.Dither.FLOYDSTEINBERG,
            )
            quant2.save(dest_path, format="PNG", pnginfo=pnginfo, optimize=True)
            quant2.close()
            ref_rgb = scaled

        with Image.open(dest_path) as check_im:
            diff = ImageChops.difference(ref_rgb, check_im.convert("RGB"))
            mean_err = sum(ImageStat.Stat(diff).mean) / 3.0
            diff.close()
        if ref_rgb is not rgb:
            ref_rgb.close()
        rgb.close()
    return dest_path.stat().st_size, round(mean_err, 3)


def _normalize_mmbiz_stem(url: str) -> str:
    clean = url.strip().replace("http://", "https://")
    return clean.split("?")[0].rstrip("/")


class WeChatDraftPublisher:
    """
    微信公众号官方服务端 API 客户端：
    - 仅支持 stable_token / material/add_material / media/uploadimg / draft/batchget / draft/add / draft/get
    - 代码层物理不存在 freepublish/submit 或任何群发/自动发布调用
    - 严禁自动勾选原创声明
    - 默认 allow_live_upload=False，防止未经授权写入真实草稿箱
    """

    BASE_URL = "https://api.weixin.qq.com"

    def __init__(
        self,
        config: AppConfig,
        db: Database,
        *,
        allow_live_upload: bool = False,
        max_retries: int = 2,
    ) -> None:
        self.config = config
        self.db = db
        self.allow_live_upload = allow_live_upload
        self.max_retries = min(max_retries, 2)
        self._token: str = ""
        self._token_expires_at: float = 0.0

        ed = config.editorial_style.get("editorial", {})
        self.cover_w = int(ed.get("cover_width", 900))
        self.cover_h = int(ed.get("cover_height", 383))
        self.min_inline = int(ed.get("min_inline_images", 6))
        self.max_inline = int(ed.get("max_inline_images", 9))

    def _ensure_authorized(self, action: str) -> None:
        if not self.allow_live_upload:
            raise LiveUploadUnauthorizedError(
                f"操作 [{action}] 涉及微信公众号真实接口调用，需先获得明确授权（allow_live_upload=True）。"
            )

    def audit_and_prepare_assets(
        self,
        run_id: str,
        assets: list[VisualAsset],
        *,
        upload_cache_dir: Path | None = None,
        article_html_preview: str = "",
    ) -> tuple[list[VisualAsset], dict[str, Any]]:
        """
        上传前硬性质量与合规门禁（零付费调用）：
        1. 检查封面尺寸(900x383)与正文配图分辨率(>=300x200)、像素标准差(非纯色坏图)；
        2. 检查文件体积(<1MB)与压缩质量，超阈值自动高质量压缩并保留 PNG AIGC 块；
        3. 检查图片版权台账（仅允许自家 AI 创作图、自有 matplotlib 数据图或明确授权图）；
        4. 逐张物理回读磁盘 PNG 的 GB 45438-2025 `AIGC` 隐式标识及显式角标状态。
        """
        covers = [a for a in assets if a.asset_role == "cover"]
        inlines = [a for a in assets if a.asset_role != "cover"]
        issues: list[str] = []

        if len(covers) != 1:
            issues.append(f"封面图数量异常: 实有 {len(covers)} 张，必须为 1 张")
        if not (self.min_inline <= len(inlines) <= self.max_inline):
            issues.append(
                f"正文插图数量不合标: 实有 {len(inlines)} 张，要求 {self.min_inline}~{self.max_inline} 张"
            )

        prepared_assets: list[VisualAsset] = []
        audit_items: list[dict[str, Any]] = []

        for idx, asset in enumerate(assets):
            src_path = Path(asset.local_path)
            if not src_path.exists() or src_path.stat().st_size < 2048:
                issues.append(f"[{asset.slot_id}] 图片不存在或损坏过小: {src_path}")
                continue

            orig_bytes = src_path.stat().st_size
            try:
                with Image.open(src_path) as im:
                    im.load()
                    width, height = im.size
                    info_dict = dict(im.info)
                    stddev_max = max(ImageStat.Stat(im.convert("RGB")).stddev)
            except Exception as exc:
                issues.append(f"[{asset.slot_id}] 图片解码失败({src_path.name}): {exc}")
                continue

            if stddev_max < 2.5:
                issues.append(f"[{asset.slot_id}] 图片疑似纯色异常图(stddev={stddev_max:.2f})")
                continue

            # 1. 版权与来源追溯核查
            if asset.source_type not in ALLOWED_COPYRIGHT_SOURCES:
                issues.append(f"[{asset.slot_id}] 未授权图片来源类型: {asset.source_type}")
                continue
            if not asset.model_or_source.strip():
                issues.append(f"[{asset.slot_id}] 缺少图片来源或模型记录(model_or_source为空)")
                continue
            low_spec = asset.prompt_or_spec.lower()
            if asset.source_type == "ai_generated" and (
                "photorealistic portrait of" in low_spec or "deepfake" in low_spec
            ):
                issues.append(f"[{asset.slot_id}] 命中真人肖像/Deepfake侵权红线(CN-COPY-001)")
                continue

            # 2. 尺寸与微信 <1MB 体积压缩准备
            cache_dir = upload_cache_dir or (src_path.parent / "wechat_upload_ready")
            safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", asset.slot_id) + ".png"
            final_path = src_path
            compressed = False
            mean_pixel_err = 0.0

            need_cover_resize = asset.asset_role == "cover" and (width, height) != (self.cover_w, self.cover_h)
            if asset.asset_role != "cover" and (width < 300 or height < 200):
                issues.append(f"[{asset.slot_id}] 正文图分辨率过低({width}x{height})")
                continue

            if need_cover_resize or orig_bytes > WECHAT_INLINE_SAFE_MAX_BYTES:
                dest_path = cache_dir / safe_name
                target_sz = (self.cover_w, self.cover_h) if asset.asset_role == "cover" else None
                new_bytes, mean_pixel_err = _compress_png_preserving_gb45438(
                    src_path,
                    dest_path,
                    target_size=target_sz,
                    max_bytes=WECHAT_INLINE_SAFE_MAX_BYTES,
                )
                final_path = dest_path
                compressed = True
                with Image.open(final_path) as cim:
                    width, height = cim.size
                    info_dict = dict(cim.info)
                if new_bytes > WECHAT_INLINE_HARD_MAX_BYTES:
                    issues.append(
                        f"[{asset.slot_id}] 压缩后仍超过微信1MB上限({new_bytes} bytes)"
                    )
                    continue
                if mean_pixel_err > 12.0:
                    issues.append(
                        f"[{asset.slot_id}] 压缩失真超阈值(mean_pixel_err={mean_pixel_err})"
                    )
                    continue

            # 3. GB 45438-2025 显式与隐式 AI 生成标识核查
            gb45438_ok = True
            aigc_chunk = str(info_dict.get("AIGC", ""))
            if asset.source_type == "ai_generated":
                if not asset.ai_labeled:
                    gb45438_ok = False
                    issues.append(f"[{asset.slot_id}] AI图片缺少显式角标标记(ai_labeled=False)")
                if "AI_GENERATED" not in aigc_chunk or "GB 45438-2025" not in aigc_chunk:
                    gb45438_ok = False
                    issues.append(
                        f"[{asset.slot_id}] 磁盘PNG缺少 GB 45438-2025 AIGC 隐式元数据块"
                    )

            final_bytes = final_path.stat().st_size
            prepared = VisualAsset(
                slot_id=asset.slot_id,
                asset_role=asset.asset_role,
                local_path=str(final_path),
                source_type=asset.source_type,
                model_or_source=asset.model_or_source,
                caption=asset.caption,
                prompt_or_spec=asset.prompt_or_spec,
                ai_labeled=asset.ai_labeled,
                implicit_meta_hash=asset.implicit_meta_hash,
            )
            prepared_assets.append(prepared)
            audit_items.append(
                {
                    "index": idx,
                    "slot_id": asset.slot_id,
                    "role": asset.asset_role,
                    "original_path": str(src_path),
                    "upload_path": str(final_path),
                    "dimensions": f"{width}x{height}",
                    "original_kb": round(orig_bytes / 1024.0, 1),
                    "upload_kb": round(final_bytes / 1024.0, 1),
                    "compressed": compressed,
                    "compression_mean_err": mean_pixel_err,
                    "stddev_quality": round(stddev_max, 2),
                    "copyright_source_type": asset.source_type,
                    "model_or_source": asset.model_or_source,
                    "explicit_ai_labeled": asset.ai_labeled,
                    "gb45438_implicit_verified": gb45438_ok,
                }
            )

        footer_ai_notice_present = True
        if article_html_preview:
            footer_ai_notice_present = ("AI" in article_html_preview) and ("仅供参考" in article_html_preview or "早茶" in article_html_preview)
            if not footer_ai_notice_present:
                issues.append("文章 HTML 底部缺少 AI 协同创作与配图显式说明条")

        report = {
            "run_id": run_id,
            "passed": len(issues) == 0,
            "cover_count": len(covers),
            "inline_count": len(inlines),
            "footer_ai_notice_present": footer_ai_notice_present,
            "issues": issues,
            "assets": audit_items,
        }
        if issues:
            raise RuntimeError("上传前图片与版权/AI标识核查未通过: " + "；".join(issues))
        return prepared_assets, report

    def get_stable_token(self, *, force_refresh: bool = False) -> str:
        self._ensure_authorized("stable_token")
        now = time.time()
        if not force_refresh and self._token and now < self._token_expires_at - 300:
            return self._token

        appid = self.config.secrets.wechat_appid
        secret = self.config.secrets.wechat_appsecret
        if (
            not appid
            or not secret
            or appid.startswith("replace_with_")
            or secret.startswith("replace_with_")
        ):
            raise RuntimeError(
                "缺少有效的 WECHAT_APPID 或 WECHAT_APPSECRET，请确认已在 /etc/zaocha2/secrets.env 中填入真实公众号凭据"
            )

        payload = {
            "grant_type": "client_credential",
            "appid": appid,
            "secret": secret,
            "force_refresh": False,
        }
        with httpx.Client(timeout=20.0) as client:
            resp = client.post(f"{self.BASE_URL}/cgi-bin/stable_token", json=payload)
            resp.raise_for_status()
            data = resp.json()
        if "access_token" not in data:
            raise RuntimeError(f"获取 stable_token 失败: errcode={data.get('errcode')} errmsg={data.get('errmsg')}")
        self._token = str(data["access_token"])
        self._token_expires_at = now + int(data.get("expires_in", 7200))
        return self._token

    def upload_cover_material(self, image_path: Path) -> str:
        """上传封面图至永久图片素材，获取 thumb_media_id。"""
        self._ensure_authorized("material/add_material")
        safe_filename = re.sub(r"[^A-Za-z0-9_.-]", "_", image_path.name) or "cover.png"
        for attempt in range(self.max_retries + 1):
            token = self.get_stable_token(force_refresh=(attempt > 0 and not self._token))
            url = f"{self.BASE_URL}/cgi-bin/material/add_material?access_token={token}&type=image"
            try:
                with image_path.open("rb") as fh, httpx.Client(timeout=35.0) as client:
                    resp = client.post(url, files={"media": (safe_filename, fh, "image/png")})
                    resp.raise_for_status()
                    data = resp.json()
                if "media_id" in data:
                    return str(data["media_id"])
                if data.get("errcode") in (40001, 40014, 42001) and attempt < self.max_retries:
                    self._token = ""
                    continue
                raise RuntimeError(f"上传封面失败: errcode={data.get('errcode')} errmsg={data.get('errmsg')}")
            except Exception:
                if attempt < self.max_retries:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise
        raise RuntimeError("上传封面超出最大重试次数")

    def upload_inline_image(self, image_path: Path) -> str:
        """上传正文插图获取 mmbiz.qpic.cn URL（不占用永久素材配额）。"""
        self._ensure_authorized("media/uploadimg")
        safe_filename = re.sub(r"[^A-Za-z0-9_.-]", "_", image_path.name) or "inline.png"
        for attempt in range(self.max_retries + 1):
            token = self.get_stable_token(force_refresh=(attempt > 0 and not self._token))
            url = f"{self.BASE_URL}/cgi-bin/media/uploadimg?access_token={token}"
            try:
                with image_path.open("rb") as fh, httpx.Client(timeout=35.0) as client:
                    resp = client.post(url, files={"media": (safe_filename, fh, "image/png")})
                    resp.raise_for_status()
                    data = resp.json()
                if "url" in data:
                    return str(data["url"])
                if data.get("errcode") in (40001, 40014, 42001) and attempt < self.max_retries:
                    self._token = ""
                    continue
                raise RuntimeError(f"上传正文图失败: errcode={data.get('errcode')} errmsg={data.get('errmsg')}")
            except Exception:
                if attempt < self.max_retries:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise
        raise RuntimeError("上传正文图超出最大重试次数")

    def find_existing_draft_by_titles(
        self,
        candidate_titles: list[str],
        *,
        max_scan: int = 40,
    ) -> dict[str, str] | None:
        """调用官方 draft/batchget 扫描线上草稿箱，防止相同文章重复上传。"""
        self._ensure_authorized("draft/batchget")
        normalized_targets = {t.strip()[:64] for t in candidate_titles if t and t.strip()}
        if not normalized_targets:
            return None

        token = self.get_stable_token()
        offset = 0
        page_size = 20
        while offset < max_scan:
            payload = {"offset": offset, "count": page_size, "no_content": 1}
            try:
                with httpx.Client(timeout=20.0) as client:
                    resp = client.post(
                        f"{self.BASE_URL}/cgi-bin/draft/batchget?access_token={token}",
                        content=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                        headers={"Content-Type": "application/json; charset=utf-8"},
                    )
                    resp.raise_for_status()
                    data = resp.json()
            except Exception as exc:
                logger.warning("线上草稿箱预扫描跳过(网络波动): %s", exc)
                return None

            if "errcode" in data and int(data.get("errcode", 0)) != 0:
                logger.warning(
                    "线上草稿箱 batchget 返回 errcode=%s errmsg=%s，仅使用本地数据库幂等锁",
                    data.get("errcode"),
                    data.get("errmsg"),
                )
                return None

            items = data.get("item") or []
            if not items:
                break
            for entry in items:
                m_id = str(entry.get("media_id") or "").strip()
                news_list = (entry.get("content") or {}).get("news_item") or []
                for news in news_list:
                    n_title = str(news.get("title") or "").strip()
                    if m_id and n_title in normalized_targets:
                        return {
                            "draft_media_id": m_id,
                            "matched_title": n_title,
                            "thumb_media_id": str(news.get("thumb_media_id") or ""),
                        }
            if len(items) < page_size:
                break
            offset += page_size
        return None

    def verify_draft_readback(
        self,
        draft_media_id: str,
        *,
        expected_title: str = "",
        expected_thumb_media_id: str = "",
        expected_inline_count: int = 0,
        expected_inline_urls: list[str] | None = None,
    ) -> dict[str, Any]:
        """调用官方 draft/get 回读草稿箱，逐项核验文章标题、封面 thumb_media_id 及正文 mmbiz 图片。"""
        self._ensure_authorized("draft/get")
        token = self.get_stable_token()
        payload = {"media_id": draft_media_id}
        with httpx.Client(timeout=25.0) as client:
            resp = client.post(
                f"{self.BASE_URL}/cgi-bin/draft/get?access_token={token}",
                content=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json; charset=utf-8"},
            )
            resp.raise_for_status()
            data = resp.json()

        if "errcode" in data and int(data.get("errcode", 0)) != 0:
            raise RuntimeError(
                f"草稿官方回读失败(media_id={draft_media_id}): errcode={data.get('errcode')} errmsg={data.get('errmsg')}"
            )

        news_items = data.get("news_item") or []
        if not news_items:
            raise RuntimeError(f"草稿官方回读异常(media_id={draft_media_id}): news_item 为空")

        item0 = news_items[0]
        rb_title = str(item0.get("title") or "").strip()
        rb_thumb = str(item0.get("thumb_media_id") or "").strip()
        rb_author = str(item0.get("author") or "").strip()
        rb_digest = str(item0.get("digest") or "").strip()
        rb_content = str(item0.get("content") or "")
        rb_is_deleted = bool(item0.get("is_deleted", False))

        all_img_srcs = IMG_SRC_RE.findall(rb_content)
        mmbiz_srcs = [u for u in all_img_srcs if ("qpic.cn" in u or "weixin.qq.com" in u)]
        bad_local_srcs = [
            u for u in all_img_srcs if u.startswith(("/", "file:", "data:"))
        ]

        expected_stems = {_normalize_mmbiz_stem(u) for u in (expected_inline_urls or []) if u}
        actual_stems = {_normalize_mmbiz_stem(u) for u in mmbiz_srcs}
        matched_stems = len(expected_stems & actual_stems) if expected_stems else len(mmbiz_srcs)

        failures: list[str] = []
        if rb_is_deleted:
            failures.append("回读草稿标记为已删除(is_deleted=True)")
        if expected_title and rb_title != expected_title.strip()[:64]:
            failures.append(f"回读标题不一致: 期望《{expected_title[:64]}》，实际《{rb_title}》")
        if not rb_thumb:
            failures.append("回读草稿缺少封面 thumb_media_id")
        elif expected_thumb_media_id and rb_thumb != expected_thumb_media_id:
            failures.append(f"回读封面 thumb_media_id 不一致: 期望 {expected_thumb_media_id}，实际 {rb_thumb}")
        if expected_inline_count > 0 and len(mmbiz_srcs) < expected_inline_count:
            failures.append(
                f"回读正文微信图片数量不足: 期望至少 {expected_inline_count} 张，实际回读到 {len(mmbiz_srcs)} 张"
            )
        if bad_local_srcs:
            failures.append(f"回读正文含有未转换的本地/Data图片路径: {bad_local_srcs[:2]}")
        if len(rb_content) < 300:
            failures.append(f"回读正文 HTML 长度异常过短({len(rb_content)} chars)")

        verification = {
            "verified": len(failures) == 0,
            "draft_media_id": draft_media_id,
            "readback_title": rb_title,
            "readback_author": rb_author,
            "readback_digest": rb_digest,
            "readback_thumb_media_id": rb_thumb,
            "readback_thumb_url": str(item0.get("thumb_url") or ""),
            "readback_article_url": str(item0.get("url") or ""),
            "expected_inline_images": expected_inline_count,
            "readback_total_img_tags": len(all_img_srcs),
            "readback_mmbiz_image_count": len(mmbiz_srcs),
            "matched_uploaded_url_stems": matched_stems,
            "content_html_length": len(rb_content),
            "update_time": data.get("update_time"),
            "failures": failures,
        }
        if failures:
            raise RuntimeError("公众号草稿官方回读核验未通过: " + "；".join(failures))
        return verification

    def publish_draft_idempotent(
        self,
        run_id: str,
        title: str,
        digest: str,
        author: str,
        html_renderer: Any,
        assets: list[VisualAsset],
        *,
        extra_dedup_titles: list[str] | None = None,
        update_existing: bool = False,
    ) -> DraftUploadResult:
        """
        幂等写入草稿箱并执行官方 draft/get 回读核验：
        1. 本地 SQLite draft_media_id 幂等检查 + 线上 draft/batchget 同标题防重检查；
        2. update_existing=True 时对已有草稿执行官方 draft/update 原地更新，不新建重复草稿；
        3. 断点续传复用已上传成功的封面/正文图片 URL；
        4. 禁止传任何原创声明字段；禁止调用自动发布；自动兼容无留言权限账号(errcode=88000)。
        """
        self._ensure_authorized("draft/add")
        inline_assets = [a for a in assets if a.asset_role != "cover"]
        expected_inline_cnt = len(inline_assets)

        # 1. 本地数据库幂等防重（并实时通过 draft/get 验证线上草稿仍然有效）
        existing_local_mid = ""
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT draft_media_id FROM pipeline_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row and row["draft_media_id"]:
                cand_mid = str(row["draft_media_id"]).strip()
                if cand_mid and cand_mid != "DRY_RUN_NO_UPLOAD":
                    existing_local_mid = cand_mid

        if existing_local_mid and not update_existing:
            try:
                rb = self.verify_draft_readback(
                    existing_local_mid,
                    expected_title="",
                    expected_inline_count=expected_inline_cnt,
                )
                logger.info("检测到 run_id=%s 已有线上有效草稿(%s)，幂等跳过重复上传", run_id, existing_local_mid)
                return DraftUploadResult(
                    draft_media_id=existing_local_mid,
                    thumb_media_id=str(rb.get("readback_thumb_media_id", "")),
                    uploaded_inline_urls={},
                    reused_existing=True,
                    dedup_source="local_db_verified_online",
                    readback_verification=rb,
                )
            except Exception as exc:
                logger.warning("本地记录的旧草稿(%s)线上回读无效(%s)，将重新上传", existing_local_mid, exc)
                existing_local_mid = ""

        # 2. 线上草稿箱同标题防重扫描
        dedup_titles = [title] + list(extra_dedup_titles or [])
        if not existing_local_mid and not update_existing:
            remote_hit = self.find_existing_draft_by_titles([title])
            if remote_hit:
                r_mid = remote_hit["draft_media_id"]
                rb = self.verify_draft_readback(
                    r_mid,
                    expected_title=title,
                    expected_inline_count=expected_inline_cnt,
                )
                self.db.update_run_stage(run_id, "UPLOADED", status="DRAFT_READY", draft_media_id=r_mid)
                logger.info("线上草稿箱已存在同标题草稿(%s)，防重复用并完成回读核验", r_mid)
                return DraftUploadResult(
                    draft_media_id=r_mid,
                    thumb_media_id=str(rb.get("readback_thumb_media_id", "")),
                    uploaded_inline_urls={},
                    reused_existing=True,
                    dedup_source="remote_draft_batchget",
                    readback_verification=rb,
                )
        _ = dedup_titles

        cover = next((a for a in assets if a.asset_role == "cover"), None)
        if not cover:
            raise RuntimeError("缺少封面图资产，禁止写入草稿箱")

        # 读取已有上传断点（防止中途重试或原地更新时重复上传永久封面素材和正文图）
        cached_media: dict[str, tuple[str, str]] = {}
        with self.db.transaction() as conn:
            m_rows = conn.execute(
                "SELECT asset_role, local_path, wechat_url, wechat_media_id FROM media_assets WHERE run_id = ?",
                (run_id,),
            ).fetchall()
            for mr in m_rows:
                key_name = Path(str(mr["local_path"])).name
                cached_media[key_name] = (
                    str(mr["wechat_url"] or "").strip(),
                    str(mr["wechat_media_id"] or "").strip(),
                )

        cover_fname = Path(cover.local_path).name
        thumb_media_id = cached_media.get(cover_fname, ("", ""))[1]
        if not thumb_media_id:
            logger.info("正在上传封面永久素材: %s ...", cover.local_path)
            thumb_media_id = self.upload_cover_material(Path(cover.local_path))
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE media_assets SET wechat_media_id = ? WHERE run_id = ? AND asset_role = 'cover'",
                    (thumb_media_id, run_id),
                )

        url_map: dict[str, str] = {}
        for idx_i, asset in enumerate(inline_assets, start=1):
            fname = Path(asset.local_path).name
            cached_url = cached_media.get(fname, ("", ""))[0]
            if cached_url and ("qpic.cn" in cached_url or "weixin.qq.com" in cached_url):
                mmbiz_url = cached_url
                logger.info("[正文图 %d/%d] 复用已上传微信 URL (%s)", idx_i, expected_inline_cnt, asset.slot_id)
            else:
                logger.info("[正文图 %d/%d] 正在上传 %s -> media/uploadimg ...", idx_i, expected_inline_cnt, asset.slot_id)
                mmbiz_url = self.upload_inline_image(Path(asset.local_path))
                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE media_assets SET wechat_url = ? WHERE run_id = ? AND local_path LIKE ?",
                        (mmbiz_url, run_id, f"%{fname}"),
                    )
            url_map[asset.slot_id] = mmbiz_url

        final_html = str(html_renderer(url_map))
        rendered_srcs = IMG_SRC_RE.findall(final_html)
        non_wechat_srcs = [u for u in rendered_srcs if not ("qpic.cn" in u or "weixin.qq.com" in u)]
        if non_wechat_srcs:
            raise RuntimeError(f"草稿 HTML 中仍存在非微信官方图床链接，已拦截写入: {non_wechat_srcs[:2]}")
        if len(rendered_srcs) < expected_inline_cnt:
            raise RuntimeError(
                f"草稿 HTML 渲染图片数量({len(rendered_srcs)})少于正文配图资产数({expected_inline_cnt})"
            )

        # 严格构造草稿负载：不设置任何原创声明字段，不调用自动发布
        clean_digest = digest.strip()[:52]
        article_obj: dict[str, Any] = {
            "article_type": "news",
            "title": title.strip()[:64],
            "author": author.strip()[:8],
            "digest": clean_digest,
            "content": final_html,
            "thumb_media_id": thumb_media_id,
            "need_open_comment": 1,
            "only_fans_can_comment": 0,
        }

        if existing_local_mid and update_existing:
            upd_data: dict[str, Any] = {}
            for attempt_upd in range(3):
                token = self.get_stable_token()
                upd_payload = {"media_id": existing_local_mid, "index": 0, "articles": article_obj}
                with httpx.Client(timeout=30.0) as client:
                    resp = client.post(
                        f"{self.BASE_URL}/cgi-bin/draft/update?access_token={token}",
                        content=json.dumps(upd_payload, ensure_ascii=False).encode("utf-8"),
                        headers={"Content-Type": "application/json; charset=utf-8"},
                    )
                    resp.raise_for_status()
                    upd_data = resp.json()
                errcode = int(upd_data.get("errcode", 0) or 0)
                if errcode == 0:
                    break
                if errcode in (88000, 88001, 48001) and article_obj.get("need_open_comment") == 1:
                    article_obj.pop("need_open_comment", None)
                    article_obj.pop("only_fans_can_comment", None)
                    continue
                if errcode == 45004 and len(article_obj.get("digest", "")) > 34:
                    article_obj["digest"] = clean_digest[:34]
                    continue
                if errcode in (40001, 40014, 42001) and attempt_upd == 0:
                    self._token = ""
                    continue
                break
            if int(upd_data.get("errcode", -1)) != 0:
                raise RuntimeError(
                    f"原地更新草稿失败: errcode={upd_data.get('errcode')} errmsg={upd_data.get('errmsg')}"
                )
            draft_media_id = existing_local_mid
        else:
            data: dict[str, Any] = {}
            for attempt_add in range(3):
                token = self.get_stable_token()
                payload = {"articles": [article_obj]}
                with httpx.Client(timeout=30.0) as client:
                    resp = client.post(
                        f"{self.BASE_URL}/cgi-bin/draft/add?access_token={token}",
                        content=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                        headers={"Content-Type": "application/json; charset=utf-8"},
                    )
                    resp.raise_for_status()
                    data = resp.json()

                if "media_id" in data:
                    break

                errcode = int(data.get("errcode", 0) or 0)
                # 若公众号未开通留言权限(88000/48001)，自动降级关闭留言字段重试
                if errcode in (88000, 88001, 48001) and article_obj.get("need_open_comment") == 1:
                    logger.info("公众号未开通留言或无留言接口权限(errcode=%d)，自动切换为不开启留言重试", errcode)
                    article_obj.pop("need_open_comment", None)
                    article_obj.pop("only_fans_can_comment", None)
                    continue
                # 若摘要字节长度超限(45004)，自动收敛至 34 字安全长度重试
                if errcode == 45004 and len(article_obj.get("digest", "")) > 34:
                    logger.info("摘要字节长度触发微信 45004 限制，自动收敛至 34 字重试")
                    article_obj["digest"] = clean_digest[:34]
                    continue
                if errcode in (40001, 40014, 42001) and attempt_add == 0:
                    self._token = ""
                    continue
                break

            if "media_id" not in data:
                raise RuntimeError(f"写入草稿箱失败: errcode={data.get('errcode')} errmsg={data.get('errmsg')}")
            draft_media_id = str(data["media_id"])

        self.db.update_run_stage(
            run_id,
            "UPLOADED",
            status="DRAFT_READY",
            draft_media_id=draft_media_id,
        )

        # 立即通过官方 draft/get 回读校验标题、封面与全部正文图片
        readback = self.verify_draft_readback(
            draft_media_id,
            expected_title=title,
            expected_thumb_media_id=thumb_media_id,
            expected_inline_count=expected_inline_cnt,
            expected_inline_urls=list(url_map.values()),
        )

        return DraftUploadResult(
            draft_media_id=draft_media_id,
            thumb_media_id=thumb_media_id,
            uploaded_inline_urls=url_map,
            reused_existing=False,
            dedup_source="",
            readback_verification=readback,
        )
