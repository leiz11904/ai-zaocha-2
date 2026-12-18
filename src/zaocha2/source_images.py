"""官方一手原图提取、高清可用性筛选、感知哈希去重与微信配图复用模块（有可用原图时零 Google API 生图消耗）。"""

from __future__ import annotations

import io
import logging
import re
import shutil
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from PIL import Image, ImageStat

from zaocha2.db import Database, utc_now_iso
from zaocha2.telemetry import release_memory
from zaocha2.visual_gen import VisualAsset, _center_crop_resize

logger = logging.getLogger("zaocha2.source_images")

SAFE_OFFICIAL_IMAGE_HOSTS = (
    "blog.google",
    "storage.googleapis.com",
    "lh3.googleusercontent.com",
    "developers.google.com",
    "ai.google.dev",
    "openai.com",
    "images.ctfassets.net",
    "anthropic.com",
    "cdn.sanity.io",
    "deepseek.com",
    "qwenlm.github.io",
    "alicdn.com",
    "huggingface.co",
    "cdn-lfs.hf.co",
    "github.com",
    "raw.githubusercontent.com",
    "user-images.githubusercontent.com",
    "opengraph.githubassets.com",
    "modelscope.cn",
    "blogs.nvidia.com",
    "nvidia.com",
    "mistral.ai",
    "ai.meta.com",
    "minimaxi.com",
    "zhipuai.cn",
    "bigmodel.cn",
    "moonshot.cn",
    "kimi.com",
    "stepfun.com",
    "seed.bytedance.com",
    "hunyuan.tencent.com",
)

JUNK_IMAGE_PATTERNS = re.compile(
    r"(?:logo|icon|avatar|favicon|author|headshot|profile|portrait|badge|shields\.io|"
    r"star-history|sponsor|button|qrcode|wechat[_-]?qr|二维码|扫码|关注公众号|gravatar|"
    r"emoji|pixel|1x1|spinner|placeholder|ad-banner|social-share)",
    re.IGNORECASE,
)

DISALLOWED_EXTS = (".svg", ".ico", ".gif", ".avif")


def is_copyright_safe_image_source(source_tier: str, page_url: str) -> bool:
    """
    严格限制原图复用来源，杜绝第三方媒体转载文章中的视觉中国/商业图库版权风险：
    仅允许 primary_official 一手官方发布页，或官方开源仓库/模型卡域名（GitHub / Hugging Face / ModelScope）。
    """
    if source_tier == "primary_official":
        return True
    host = urlparse(page_url).netloc.lower()
    return any(
        host == d or host.endswith("." + d)
        for d in ("github.com", "githubusercontent.com", "huggingface.co", "modelscope.cn")
    )


def _normalize_image_url(raw_url: str, page_url: str) -> str:
    u = raw_url.strip()
    if not u or u.startswith(("data:", "javascript:", "mailto:", "#")):
        return ""
    full = urljoin(page_url, u)
    parsed = urlparse(full)
    if parsed.scheme not in ("http", "https"):
        return ""
    path_low = parsed.path.lower()
    if any(path_low.endswith(ext) for ext in DISALLOWED_EXTS):
        return ""
    # GitHub README 中的 blob 图片链接转换为 raw 二进制直链
    if parsed.netloc.lower() == "github.com" and "/blob/" in parsed.path:
        raw_path = parsed.path.replace("/blob/", "/", 1)
        return f"https://raw.githubusercontent.com{raw_path}"
    return full


def _pick_best_url_from_srcset(srcset: str, page_url: str) -> str:
    best_url = ""
    best_w = -1
    for part in srcset.split(","):
        tokens = part.strip().split()
        if not tokens:
            continue
        cand_url = _normalize_image_url(tokens[0], page_url)
        if not cand_url:
            continue
        w = 0
        if len(tokens) >= 2:
            m = re.match(r"(\d+)w", tokens[1].lower())
            if m:
                w = int(m.group(1))
            elif tokens[1].lower().endswith("x"):
                try:
                    w = int(float(tokens[1][:-1]) * 800)
                except ValueError:
                    w = 0
        if w >= best_w:
            best_w = w
            best_url = cand_url
    return best_url


def extract_raw_image_candidates_from_soup(
    soup: BeautifulSoup,
    page_url: str,
    source_name: str,
) -> list[dict[str, Any]]:
    """从一手官方 HTML 页面提取正文产品图、架构图、基准图与官方题图及上下文说明。"""
    candidates: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    def _push(raw_u: str, alt_txt: str, ctx_txt: str, is_og: bool) -> None:
        norm = _normalize_image_url(raw_u, page_url)
        if not norm or norm in seen_urls:
            return
        # GitHub / Hugging Face 自动生成的纯文字仓库分享卡片信息量低，跳过以免挤占封面或正文图
        low_norm = norm.lower()
        if "opengraph.githubassets.com" in low_norm or "cdn-thumbnails.huggingface.co/social-thumbnails" in low_norm:
            return
        check_blob = f"{norm} {alt_txt}"
        if JUNK_IMAGE_PATTERNS.search(check_blob):
            return
        seen_urls.add(norm)
        candidates.append(
            {
                "image_url": norm,
                "source_url": page_url,
                "source_name": source_name,
                "alt": " ".join(alt_txt.split())[:160],
                "context": " ".join(ctx_txt.split())[:200],
                "is_og_hero": is_og,
            }
        )

    # 1. 正文 <article>/<main> 中的真实配图优先（含 figure caption 与相邻段落语义）
    root = soup.find("article") or soup.find("main") or soup
    page_parsed = urlparse(page_url)
    page_norm_path = page_parsed.path.rstrip("/").lower()
    related_container_re = re.compile(
        r"(related|recommend|keep[-_]?reading|more[-_]?from|recent[-_]?posts|next[-_]?article|more[-_]?stories)",
        re.IGNORECASE,
    )
    other_cover_re = re.compile(r"(?:[—–\-]\s*cover\b|[-_]cover\.(?:png|jpe?g|webp))", re.IGNORECASE)

    for img in root.find_all("img"):
        # 跳过导航/页脚/侧栏及“相关推荐 / Keep reading”区块内的他文卡片缩略图
        if img.find_parent(["nav", "footer", "aside"]):
            continue
        in_related_block = False
        for parent in img.parents:
            if parent is root or getattr(parent, "name", None) in ("body", "html", "[document]"):
                break
            cls_id = " ".join(
                [
                    " ".join(parent.get("class") or []),
                    str(parent.get("id") or ""),
                    str(parent.get("aria-label") or ""),
                    str(parent.get("data-testid") or ""),
                ]
            )
            if cls_id and related_container_re.search(cls_id):
                in_related_block = True
                break
        if in_related_block:
            continue

        # 跳过被 <a href="/other-article"> 包裹的他文跳转卡片图（正文真实配图不会链接到另一篇文章）
        parent_a = img.find_parent("a", href=True)
        if parent_a:
            href_full = urljoin(page_url, str(parent_a.get("href") or "").strip())
            href_parsed = urlparse(href_full)
            href_path = href_parsed.path.rstrip("/").lower()
            is_img_file_link = any(href_path.endswith(ext) for ext in (".png", ".jpg", ".jpeg", ".webp", ".gif"))
            if (
                href_parsed.scheme in ("http", "https")
                and not is_img_file_link
                and href_path
                and href_path != page_norm_path
            ):
                continue

        # 跳过过小属性声明的图标
        w_attr = str(img.get("width") or "").strip()
        h_attr = str(img.get("height") or "").strip()
        if w_attr.isdigit() and int(w_attr) < 240:
            continue
        if h_attr.isdigit() and int(h_attr) < 150:
            continue

        best_u = ""
        parent_pic = img.find_parent("picture")
        if parent_pic:
            for src_tag in parent_pic.find_all("source"):
                ss = str(src_tag.get("srcset") or src_tag.get("data-srcset") or "").strip()
                if ss and "svg" not in ss.lower():
                    best_u = _pick_best_url_from_srcset(ss, page_url)
                    if best_u:
                        break
        if not best_u:
            ss_img = str(img.get("srcset") or img.get("data-srcset") or "").strip()
            if ss_img:
                best_u = _pick_best_url_from_srcset(ss_img, page_url)
        if not best_u:
            for attr in ("data-src", "data-original", "data-lazy-src", "src"):
                v = str(img.get(attr) or "").strip()
                if v and not v.startswith("data:"):
                    best_u = v
                    break

        if not best_u:
            continue

        alt = str(img.get("alt") or img.get("title") or "").strip()
        # 跳过正文内标明为其他文章封面的装饰底图（如 "... — Cover" / "...-cover.png"）
        if other_cover_re.search(f"{alt} {best_u}"):
            continue

        fig_cap = ""
        fig = img.find_parent("figure")
        if fig:
            fc = fig.find("figcaption")
            if fc:
                fig_cap = fc.get_text(" ", strip=True)

        near_text = fig_cap
        if not near_text:
            prev_p = img.find_previous(["h2", "h3", "p"])
            if prev_p:
                near_text = prev_p.get_text(" ", strip=True)

        _push(best_u, fig_cap or alt, near_text or alt, False)
        if len(candidates) >= 12:
            break

    # 2. 官方页面 og:image / twitter:image 作为题图或补充高清原图（后续通过 dHash 自动与正文首图去重）
    for meta_key, meta_attr in (("property", "og:image"), ("name", "twitter:image")):
        m_tag = soup.find("meta", attrs={meta_key: meta_attr})
        if m_tag and m_tag.get("content"):
            og_alt_tag = soup.find("meta", attrs={"property": "og:image:alt"})
            og_alt = str(og_alt_tag.get("content") or "").strip() if og_alt_tag else ""
            title_tag = soup.find("title")
            t_txt = title_tag.get_text(" ", strip=True) if title_tag else ""
            _push(str(m_tag["content"]), og_alt, t_txt, True)

    return candidates


def _compute_dhash_64(rgb_img: Image.Image) -> int:
    """纯 Pillow 计算 64 位水平梯度感知哈希，用于过滤同一官方图的不同尺寸/格式重编码副本。"""
    small = rgb_img.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    pixels = small.tobytes()
    small.close()
    bits = 0
    for row in range(8):
        offset = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if pixels[offset + col] > pixels[offset + col + 1] else 0)
    return bits


def _hamming_distance(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def _composite_to_clean_rgb(im: Image.Image) -> Image.Image:
    """将含透明通道的 PNG/WebP 架构图合成到纯白底色上，防止透明底在转 RGB 后变成黑块导致黑字不可读。"""
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        rgba = im.convert("RGBA")
        white_bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        merged = Image.alpha_composite(white_bg, rgba).convert("RGB")
        rgba.close()
        white_bg.close()
        return merged
    return im.convert("RGB")


def _default_http_image_fetcher(url: str) -> bytes | None:
    try:
        with httpx.Client(
            timeout=10.0,
            follow_redirects=True,
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; AI-Zaocha2/2.0)",
                "Accept": "image/png,image/webp,image/jpeg,image/*;q=0.8",
            },
        ) as client:
            resp = client.get(url)
            resp.raise_for_status()
            ctype = resp.headers.get("content-type", "").lower()
            if "svg" in ctype or "text/html" in ctype:
                return None
            if len(resp.content) < 6_000 or len(resp.content) > 8_500_000:
                return None
            return resp.content
    except Exception:
        return None


def download_and_validate_source_images(
    raw_candidates: list[dict[str, Any]],
    cache_dir: Path,
    *,
    max_images: int = 8,
    http_fetcher: Callable[[str], bytes | None] | None = None,
) -> list[dict[str, Any]]:
    """
    下载并严选高质量官方原图：
    - 分辨率 >= 520x260，长宽比 0.45~3.3，非纯色占位图(stddev >= 7.5)；
    - 64位 dHash 感知去重（同一张图的 WebP 与 og:image PNG 仅保留更高清版本）；
    - 统一转为干净 RGB PNG（最大宽度 1080px，保持原始比例绝不裁切图表细节）。
    """
    if not raw_candidates:
        return []
    cache_dir.mkdir(parents=True, exist_ok=True)
    fetcher = http_fetcher or _default_http_image_fetcher

    accepted: list[dict[str, Any]] = []
    for cand in raw_candidates[: max_images + 6]:
        raw_bytes = fetcher(str(cand["image_url"]))
        if not raw_bytes:
            continue
        try:
            with Image.open(io.BytesIO(raw_bytes)) as im:
                im.load()
                orig_w, orig_h = im.size
                if orig_w < 520 or orig_h < 260:
                    continue
                ratio = orig_w / max(orig_h, 1)
                if ratio > 3.3 or ratio < 0.45:
                    continue
                rgb = _composite_to_clean_rgb(im)
        except Exception:
            continue

        stddev_max = max(ImageStat.Stat(rgb).stddev)
        if stddev_max < 7.5:
            rgb.close()
            continue

        # 过滤纯渐变/模糊抽象背景图（如 OpenAI 推荐卡片纯紫蓝渐变底图）：裁剪 2px 边缘后检测内部边缘细节能量
        from PIL import ImageFilter

        gray_small = rgb.convert("L").resize((256, 256), Image.Resampling.BILINEAR)
        edge_inner = gray_small.filter(ImageFilter.FIND_EDGES).crop((2, 2, 254, 254))
        edge_mean = float(ImageStat.Stat(edge_inner).mean[0])
        edge_bytes = edge_inner.tobytes()
        strong_edge_ratio = sum(1 for b in edge_bytes if b >= 28) / max(len(edge_bytes), 1)
        gray_small.close()
        edge_inner.close()
        if edge_mean < 4.0 and strong_edge_ratio < 0.015:
            logger.info("过滤无有效细节的纯渐变/抽象底图: %s (edge_mean=%.2f, strong=%.4f)", cand["image_url"][:80], edge_mean, strong_edge_ratio)
            rgb.close()
            continue

        dhash = _compute_dhash_64(rgb)
        pixel_area = orig_w * orig_h

        # 感知去重：若与已入选图片高度相似(hamming <= 8)，仅保留像素更高的一张
        dup_idx = -1
        for idx_e, existing in enumerate(accepted):
            if _hamming_distance(dhash, int(existing["_dhash"])) <= 8:
                dup_idx = idx_e
                break

        if dup_idx >= 0:
            if pixel_area <= int(accepted[dup_idx]["_area"]):
                rgb.close()
                continue
            out_file = Path(accepted[dup_idx]["local_path"])
            image_id = str(accepted[dup_idx]["image_id"])
        else:
            if len(accepted) >= max_images:
                rgb.close()
                break
            image_id = f"orig_{len(accepted) + 1}"
            out_file = cache_dir / f"{image_id}.png"

        if rgb.width > 1080:
            target_w = 1080
            target_h = max(1, int(rgb.height * (target_w / rgb.width)))
            resized = rgb.resize((target_w, target_h), Image.Resampling.LANCZOS)
            rgb.close()
            rgb = resized

        final_w, final_h = rgb.size
        rgb.save(out_file, format="PNG", optimize=True)
        rgb.close()

        record = {
            "image_id": image_id,
            "local_path": str(out_file),
            "image_url": str(cand["image_url"]),
            "source_url": str(cand["source_url"]),
            "source_name": str(cand["source_name"]),
            "width": final_w,
            "height": final_h,
            "alt": str(cand.get("alt") or ""),
            "context": str(cand.get("context") or ""),
            "is_og_hero": bool(cand.get("is_og_hero", False)),
            "_dhash": dhash,
            "_area": pixel_area,
        }
        if dup_idx >= 0:
            accepted[dup_idx] = record
        else:
            accepted.append(record)

    release_memory()
    # 移除内部临时哈希字段，保持 JSON 干净
    clean_records: list[dict[str, Any]] = []
    for rec in accepted:
        clean_records.append({k: v for k, v in rec.items() if not k.startswith("_")})
    if clean_records:
        logger.info("已从官方信源提取并核验 %d 张可直接复用的高清原图", len(clean_records))
    return clean_records


def materialize_reused_source_assets(
    run_id: str,
    db: Database,
    output_dir: Path,
    reused_specs: list[dict[str, Any]],
    source_images: list[dict[str, Any]],
    *,
    cover_width: int = 900,
    cover_height: int = 383,
) -> list[VisualAsset]:
    """
    将主编选定复用的官方原图落盘为正式公众号视觉资产（0 次 Google API 调用）：
    - 正文原图保持完整原始构图（不加虚假“AI生成示意”角标，图注规范标注官方图源）；
    - 封面原图适配 900x383 比例；
    - 完整记录版权与原始 URL 至 media_assets 台账。
    """
    if not reused_specs or not source_images:
        return []

    output_dir.mkdir(parents=True, exist_ok=True)
    by_id = {str(x["image_id"]): x for x in source_images if x.get("image_id")}
    assets: list[VisualAsset] = []

    for spec in reused_specs:
        img_id = str(spec.get("image_id") or "").strip()
        src_meta = by_id.get(img_id)
        if not src_meta:
            continue
        src_file = Path(str(src_meta.get("local_path") or ""))
        if not src_file.exists():
            continue

        role = str(spec.get("role") or "inline_official").strip()
        slot_id = "cover" if role == "cover" else str(spec.get("slot_id") or img_id).strip()
        dest_file = output_dir / f"{slot_id}.png"

        if role == "cover":
            with Image.open(src_file) as im:
                cropped = _center_crop_resize(im.convert("RGB"), cover_width, cover_height)
                cropped.save(dest_file, format="PNG", optimize=True)
                cropped.close()
        else:
            if src_file.resolve() != dest_file.resolve():
                shutil.copy2(src_file, dest_file)

        src_name = str(src_meta.get("source_name") or "官方发布").strip()
        raw_cap = str(spec.get("caption") or src_meta.get("alt") or "官方原图").strip()
        if "图源" not in raw_cap and "来源" not in raw_cap:
            caption = f"{raw_cap}（图源：{src_name}）"
        else:
            caption = raw_cap

        img_url = str(src_meta.get("image_url") or src_meta.get("source_url") or "")
        asset = VisualAsset(
            slot_id=slot_id,
            asset_role="cover" if role == "cover" else "inline_official",
            local_path=str(dest_file),
            source_type="authorized_official",
            model_or_source=f"{src_name} ({img_url[:160]})",
            caption=caption,
            prompt_or_spec=f"reused_official_image:{img_id}:{img_url}",
            ai_labeled=False,
            implicit_meta_hash="OFFICIAL_ORIGINAL_IMAGE",
        )
        assets.append(asset)
        with db.transaction() as conn:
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
                    0,
                    asset.implicit_meta_hash,
                    utc_now_iso(),
                ),
            )

    return assets
