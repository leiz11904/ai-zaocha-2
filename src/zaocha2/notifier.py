"""模块12：OpenClaw 微信通知模块（零侵入复用宿主机已有 OpenClaw，不新增常驻服务）。"""

from __future__ import annotations

import logging
import shutil
import subprocess
from dataclasses import dataclass
from typing import Any

import httpx

from zaocha2.config import AppConfig

logger = logging.getLogger("zaocha2.notifier")


@dataclass
class NotifyResult:
    sent: bool
    channel: str
    message: str
    detail: str = ""


class OpenClawNotifier:
    """
    复用宿主机 OpenClaw 微信通知能力：
    - 优先通过 `openclaw message send` CLI 发送（运行前自动检测可用性，不改配置/不重启服务）
    - 可选通过 OPENCLAW_WEBHOOK_URL 发送
    - dry_run=True 时仅格式化并记录消息，不触达外部微信
    """

    def __init__(self, config: AppConfig, *, dry_run: bool = True) -> None:
        self.config = config
        self.dry_run = dry_run
        self.checklist: list[str] = list(
            config.compliance.get("ai_labeling", {}).get("publish_reminder_checklist", [])
        )

    def format_draft_ready_message(
        self,
        *,
        run_date: str,
        title: str,
        backup_titles: list[str],
        digest: str,
        char_count: int,
        inline_image_count: int,
        qa_score: float,
        draft_media_id: str,
        run_cost_usd: float,
        month_cost_usd: float,
        peak_rss_mb: float,
    ) -> str:
        backups = "\n".join(f"  - 备选：{t}" for t in backup_titles[:2]) or "  - 无"
        checks = "\n".join(f"  [ ] {c}" for c in self.checklist)
        return (
            f"☕【热乎的AI早茶 2.0】{run_date} 草稿已就绪\n"
            f"主标题：{title}\n"
            f"{backups}\n"
            f"摘要：{digest}\n"
            f"规格：{char_count}字 | 封面1张 + 正文配图{inline_image_count}张 | 终审分 {qa_score:.1f}\n"
            f"草稿ID：{draft_media_id}\n"
            f"成本与资源：本篇 ${run_cost_usd:.4f} | 本月累计 ${month_cost_usd:.4f}/$50 | 峰值内存 {peak_rss_mb:.1f}MB\n"
            f"\n⚠️ 发布前合规核对清单（系统已禁止自动发布与原创声明）：\n"
            f"{checks}"
        )

    def format_abort_message(
        self,
        *,
        run_date: str,
        reason: str,
        run_cost_usd: float,
        month_cost_usd: float,
        peak_rss_mb: float,
    ) -> str:
        return (
            f"🛑【热乎的AI早茶 2.0】{run_date} 今日未写入草稿（宁缺毋滥）\n"
            f"原因：{reason}\n"
            f"成本与资源：本次 ${run_cost_usd:.4f} | 本月累计 ${month_cost_usd:.4f}/$50 | 峰值内存 {peak_rss_mb:.1f}MB"
        )

    def send(self, text: str) -> NotifyResult:
        if self.dry_run:
            logger.info("[DRY-RUN] OpenClaw 微信通知已生成（%d字），未外发", len(text))
            return NotifyResult(sent=False, channel="dry_run", message=text, detail="dry_run enabled")

        # 1. 优先复用宿主机 OpenClaw 2026.12+ 官方 CLI (--target / --channel / --account)
        openclaw_bin = shutil.which("openclaw")
        target = self.config.secrets.openclaw_target
        if openclaw_bin and target:
            cmd = [openclaw_bin, "message", "send"]
            if self.config.secrets.openclaw_channel:
                cmd.extend(["--channel", self.config.secrets.openclaw_channel])
            if self.config.secrets.openclaw_account:
                cmd.extend(["--account", self.config.secrets.openclaw_account])
            cmd.extend(["--target", target, "--message", text])
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25, check=False)
            if proc.returncode == 0:
                return NotifyResult(sent=True, channel="openclaw_cli", message=text, detail=proc.stdout.strip())
            logger.warning("OpenClaw CLI 发送失败(rc=%d): %s", proc.returncode, proc.stderr.strip()[:200])

        # 2. 备用本地 Webhook
        webhook_url = self.config.secrets.openclaw_webhook_url
        if webhook_url:
            headers: dict[str, str] = {"Content-Type": "application/json"}
            if self.config.secrets.openclaw_webhook_token:
                headers["Authorization"] = f"Bearer {self.config.secrets.openclaw_webhook_token}"
            with httpx.Client(timeout=15.0) as client:
                resp = client.post(webhook_url, headers=headers, json={"text": text})
                resp.raise_for_status()
            return NotifyResult(sent=True, channel="openclaw_webhook", message=text, detail=f"HTTP {resp.status_code}")

        return NotifyResult(
            sent=False,
            channel="unconfigured",
            message=text,
            detail="未检测到可用的 openclaw CLI + OPENCLAW_WECHAT_TARGET 或 OPENCLAW_WEBHOOK_URL",
        )
