"""配置加载与日志密钥脱敏模块。"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


DEFAULT_CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"

SECRET_PATTERNS = [
    re.compile(r"AIza[0-9A-Za-z\-_]{20,}"),
    re.compile(r"(?i)(access_token|appsecret|secret|api_key|authorization|bearer)([\"'=:\s]+)([^\s\"',}&]+)"),
]


class SecretMaskingFilter(logging.Filter):
    """强制脱敏日志中的 API Key、AppSecret 与 access_token，防止密钥泄露。"""

    def __init__(self, extra_secrets: list[str] | None = None) -> None:
        super().__init__()
        self._extra_secrets = [s for s in (extra_secrets or []) if s and len(s) >= 6]

    def _mask(self, text: str) -> str:
        masked = text
        for secret in self._extra_secrets:
            if secret in masked:
                masked = masked.replace(secret, "***REDACTED***")
        masked = SECRET_PATTERNS[0].sub("AIza***REDACTED***", masked)
        masked = SECRET_PATTERNS[1].sub(r"\1\2***REDACTED***", masked)
        return masked

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self._mask(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    self._mask(a) if isinstance(a, str) else a for a in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: (self._mask(v) if isinstance(v, str) else v)
                    for k, v in record.args.items()
                }
        return True


def setup_logging(level: int = logging.INFO, extra_secrets: list[str] | None = None) -> logging.Logger:
    """初始化脱敏日志器。"""
    logger = logging.getLogger("zaocha2")
    logger.setLevel(level)
    if not logger.handlers:
        handler = logging.StreamHandler()
        formatter = logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    # 始终附加脱敏过滤器
    for handler in logger.handlers:
        handler.filters = [f for f in handler.filters if not isinstance(f, SecretMaskingFilter)]
        handler.addFilter(SecretMaskingFilter(extra_secrets=extra_secrets))
    return logger


def _load_yaml(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    return data if isinstance(data, dict) else {}


@dataclass(frozen=True)
class SecretsConfig:
    """运行期从环境变量读取的敏感凭据，严禁硬编码或写入日志。"""

    gemini_api_key: str = ""
    wechat_appid: str = ""
    wechat_appsecret: str = ""
    openclaw_channel: str = ""
    openclaw_account: str = ""
    openclaw_target: str = ""
    openclaw_webhook_url: str = ""
    openclaw_webhook_token: str = ""
    pushplus_token: str = ""
    serverchan_sendkey: str = ""

    @classmethod
    def from_env(cls) -> "SecretsConfig":
        return cls(
            gemini_api_key=os.environ.get("GEMINI_API_KEY", "").strip(),
            wechat_appid=os.environ.get("WECHAT_APPID", "").strip(),
            wechat_appsecret=os.environ.get("WECHAT_APPSECRET", "").strip(),
            openclaw_channel=os.environ.get("OPENCLAW_CHANNEL", "").strip(),
            openclaw_account=os.environ.get("OPENCLAW_ACCOUNT", "").strip(),
            openclaw_target=os.environ.get("OPENCLAW_WECHAT_TARGET", "").strip(),
            openclaw_webhook_url=os.environ.get("OPENCLAW_WEBHOOK_URL", "").strip(),
            openclaw_webhook_token=os.environ.get("OPENCLAW_WEBHOOK_TOKEN", "").strip(),
            pushplus_token=os.environ.get("PUSHPLUS_TOKEN", "").strip(),
            serverchan_sendkey=os.environ.get("SERVERCHAN_SENDKEY", "").strip(),
        )

    def non_empty_values(self) -> list[str]:
        return [
            v
            for v in (
                self.gemini_api_key,
                self.wechat_appsecret,
                self.openclaw_webhook_token,
                self.pushplus_token,
                self.serverchan_sendkey,
            )
            if v
        ]


@dataclass
class AppConfig:
    """系统统一配置容器。"""

    config_dir: Path
    data_dir: Path
    db_path: Path
    sources: dict[str, Any]
    models: dict[str, Any]
    compliance: dict[str, Any]
    banned_cliches: dict[str, Any]
    editorial_style: dict[str, Any]
    secrets: SecretsConfig

    @classmethod
    def load(
        cls,
        config_dir: Path | None = None,
        data_dir: Path | None = None,
    ) -> "AppConfig":
        cfg_dir = Path(config_dir or os.environ.get("ZAOCHA2_CONFIG_DIR") or DEFAULT_CONFIG_DIR)
        d_dir = Path(data_dir or os.environ.get("ZAOCHA2_DATA_DIR") or (cfg_dir.parent / "data"))
        d_dir.mkdir(parents=True, exist_ok=True)
        db_path = d_dir / "zaocha2.db"
        secrets = SecretsConfig.from_env()
        setup_logging(extra_secrets=secrets.non_empty_values())
        return cls(
            config_dir=cfg_dir,
            data_dir=d_dir,
            db_path=db_path,
            sources=_load_yaml(cfg_dir / "sources.yaml"),
            models=_load_yaml(cfg_dir / "models.yaml"),
            compliance=_load_yaml(cfg_dir / "compliance_rules.yaml"),
            banned_cliches=_load_yaml(cfg_dir / "banned_cliches.yaml"),
            editorial_style=_load_yaml(cfg_dir / "editorial_style.yaml"),
            secrets=secrets,
        )
