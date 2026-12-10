"""模块11：微信公众号素材及草稿箱上传模块（物理禁用自动发布与原创声明，严格幂等）。"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from zaocha2.config import AppConfig
from zaocha2.db import Database
from zaocha2.visual_gen import VisualAsset

logger = logging.getLogger("zaocha2.wechat")


class LiveUploadUnauthorizedError(RuntimeError):
    """未获得真实微信素材上传/草稿箱写入授权时阻止执行。"""


@dataclass
class DraftUploadResult:
    draft_media_id: str
    thumb_media_id: str
    uploaded_inline_urls: dict[str, str]
    reused_existing: bool = False


class WeChatDraftPublisher:
    """
    微信公众号官方服务端 API 客户端：
    - 仅支持 stable_token / material/add_material / media/uploadimg / draft/add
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

    def _ensure_authorized(self, action: str) -> None:
        if not self.allow_live_upload:
            raise LiveUploadUnauthorizedError(
                f"操作 [{action}] 涉及微信公众号真实接口调用，需先获得明确授权（allow_live_upload=True）。"
            )

    def get_stable_token(self) -> str:
        self._ensure_authorized("stable_token")
        now = time.time()
        if self._token and now < self._token_expires_at - 300:
            return self._token

        appid = self.config.secrets.wechat_appid
        secret = self.config.secrets.wechat_appsecret
        if not appid or not secret:
            raise RuntimeError("缺少环境变量 WECHAT_APPID 或 WECHAT_APPSECRET")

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
        token = self.get_stable_token()
        url = f"{self.BASE_URL}/cgi-bin/material/add_material?access_token={token}&type=image"
        for attempt in range(self.max_retries + 1):
            try:
                with image_path.open("rb") as fh, httpx.Client(timeout=30.0) as client:
                    resp = client.post(url, files={"media": (image_path.name, fh, "image/png")})
                    resp.raise_for_status()
                    data = resp.json()
                if "media_id" in data:
                    return str(data["media_id"])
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
        token = self.get_stable_token()
        url = f"{self.BASE_URL}/cgi-bin/media/uploadimg?access_token={token}"
        for attempt in range(self.max_retries + 1):
            try:
                with image_path.open("rb") as fh, httpx.Client(timeout=30.0) as client:
                    resp = client.post(url, files={"media": (image_path.name, fh, "image/png")})
                    resp.raise_for_status()
                    data = resp.json()
                if "url" in data:
                    return str(data["url"])
                raise RuntimeError(f"上传正文图失败: errcode={data.get('errcode')} errmsg={data.get('errmsg')}")
            except Exception:
                if attempt < self.max_retries:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise
        raise RuntimeError("上传正文图超出最大重试次数")

    def publish_draft_idempotent(
        self,
        run_id: str,
        title: str,
        digest: str,
        author: str,
        html_renderer: Any,
        assets: list[VisualAsset],
    ) -> DraftUploadResult:
        """
        幂等写入草稿箱：
        1. 若本 run_id 已存在 draft_media_id，直接复用不重复写入；
        2. 禁止传任何原创声明字段；禁止调用自动发布。
        """
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT draft_media_id FROM pipeline_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row and row["draft_media_id"]:
                logger.info("检测到 run_id=%s 已写入草稿(%s)，幂等跳过重复写入", run_id, row["draft_media_id"])
                return DraftUploadResult(
                    draft_media_id=str(row["draft_media_id"]),
                    thumb_media_id="",
                    uploaded_inline_urls={},
                    reused_existing=True,
                )

        self._ensure_authorized("draft/add")
        cover = next((a for a in assets if a.asset_role == "cover"), None)
        if not cover:
            raise RuntimeError("缺少封面图资产，禁止写入草稿箱")

        thumb_media_id = self.upload_cover_material(Path(cover.local_path))
        url_map: dict[str, str] = {}
        for asset in assets:
            if asset.asset_role == "cover":
                continue
            mmbiz_url = self.upload_inline_image(Path(asset.local_path))
            url_map[asset.slot_id] = mmbiz_url
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE media_assets SET wechat_url = ? WHERE run_id = ? AND local_path = ?",
                    (mmbiz_url, run_id, asset.local_path),
                )

        final_html = html_renderer(url_map)
        token = self.get_stable_token()
        # 严格构造 draft/add 负载：不设置任何原创字段，不调用自动发布
        payload = {
            "articles": [
                {
                    "title": title[:64],
                    "author": author[:8],
                    "digest": digest[:120],
                    "content": final_html,
                    "thumb_media_id": thumb_media_id,
                    "need_open_comment": 1,
                    "only_fans_can_comment": 0,
                }
            ]
        }
        with httpx.Client(timeout=30.0) as client:
            resp = client.post(
                f"{self.BASE_URL}/cgi-bin/draft/add?access_token={token}",
                content=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json; charset=utf-8"},
            )
            resp.raise_for_status()
            data = resp.json()

        if "media_id" not in data:
            raise RuntimeError(f"写入草稿箱失败: errcode={data.get('errcode')} errmsg={data.get('errmsg')}")
        draft_media_id = str(data["media_id"])
        self.db.update_run_stage(run_id, "UPLOADED", draft_media_id=draft_media_id)
        return DraftUploadResult(
            draft_media_id=draft_media_id,
            thumb_media_id=thumb_media_id,
            uploaded_inline_urls=url_map,
            reused_existing=False,
        )
