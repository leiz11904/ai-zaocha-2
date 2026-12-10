"""磁盘保护、图片缓存自动清理、日志轮转与资源监控模块（面向 4GB RAM / 10GB 磁盘服务器）。"""

from __future__ import annotations

import logging
import shutil
import sqlite3
import time
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path

from zaocha2.telemetry import get_memory_snapshot

logger = logging.getLogger("zaocha2.disk_guard")


class DiskSpaceLowError(RuntimeError):
    """磁盘剩余空间跌破硬保护阈值时抛出，防止写满宿主机磁盘影响 OpenClaw。"""


@dataclass(frozen=True)
class DiskSnapshot:
    path: str
    total_gb: float
    used_gb: float
    free_gb: float
    free_mb: float
    warn_triggered: bool
    hard_blocked: bool


def get_disk_snapshot(
    target_path: Path,
    *,
    warn_free_mb: float = 1536.0,   # < 1.5 GB 发出预警
    hard_min_free_mb: float = 800.0,  # < 800 MB 硬拦截，防止影响 OpenClaw
) -> DiskSnapshot:
    check_path = target_path if target_path.exists() else target_path.parent
    usage = shutil.disk_usage(check_path)
    free_mb = usage.free / (1024 * 1024)
    return DiskSnapshot(
        path=str(check_path),
        total_gb=round(usage.total / (1024 ** 3), 2),
        used_gb=round(usage.used / (1024 ** 3), 2),
        free_gb=round(usage.free / (1024 ** 3), 2),
        free_mb=round(free_mb, 1),
        warn_triggered=free_mb < warn_free_mb,
        hard_blocked=free_mb < hard_min_free_mb,
    )


def ensure_disk_space(
    target_path: Path,
    *,
    warn_free_mb: float = 1536.0,
    hard_min_free_mb: float = 800.0,
) -> DiskSnapshot:
    snap = get_disk_snapshot(
        target_path, warn_free_mb=warn_free_mb, hard_min_free_mb=hard_min_free_mb
    )
    if snap.hard_blocked:
        raise DiskSpaceLowError(
            f"磁盘剩余空间仅 {snap.free_mb:.1f} MB（低于硬保护线 {hard_min_free_mb:.0f} MB），"
            "已中止运行以保护宿主机与 OpenClaw 服务！"
        )
    if snap.warn_triggered:
        logger.warning(
            "磁盘空间预警：%s 剩余 %.2f GB（低于 %.2f GB），建议清理旧缓存",
            snap.path,
            snap.free_gb,
            warn_free_mb / 1024.0,
        )
    return snap


def cleanup_old_run_caches(
    data_dir: Path,
    *,
    retention_days: int = 14,
    keep_latest_runs: int = 5,
    db_path: Path | None = None,
) -> dict[str, int | float]:
    """
    清理超过 retention_days 天的图片与图表临时缓存（保留 SQLite 审计与溯源台账），
    并对 SQLite 执行 WAL 截断检查点以回收磁盘空间。
    """
    runs_dir = data_dir / "runs"
    removed_files = 0
    reclaimed_bytes = 0
    cutoff_ts = time.time() - retention_days * 86400

    if runs_dir.exists():
        run_folders = sorted(
            [p for p in runs_dir.iterdir() if p.is_dir()],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for folder in run_folders[keep_latest_runs:]:
            if folder.stat().st_mtime >= cutoff_ts:
                continue
            for sub_name in ("images", "charts"):
                sub = folder / sub_name
                if sub.exists() and sub.is_dir():
                    for f in sub.rglob("*"):
                        if f.is_file():
                            reclaimed_bytes += f.stat().st_size
                            f.unlink(missing_ok=True)
                            removed_files += 1
                    shutil.rmtree(sub, ignore_errors=True)

    # SQLite WAL 截断，防止 -wal 文件无限增长
    if db_path and db_path.exists():
        try:
            conn = sqlite3.connect(str(db_path), timeout=10.0)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            if db_path.stat().st_size > 50 * 1024 * 1024:
                conn.execute("VACUUM;")
            conn.close()
        except sqlite3.Error as exc:
            logger.warning("SQLite WAL 截断跳过: %s", exc)

    return {
        "removed_files": removed_files,
        "reclaimed_mb": round(reclaimed_bytes / (1024 * 1024), 2),
    }


def attach_rotating_file_log(
    log_dir: Path,
    *,
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 3,
) -> Path:
    """附加轮转日志文件（单文件最大 5MB，最多保留 3 份，总占用 <= 20MB）。"""
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "zaocha2.log"
    root_logger = logging.getLogger("zaocha2")
    for h in root_logger.handlers:
        if isinstance(h, RotatingFileHandler) and Path(h.baseFilename) == log_file:
            return log_file
    handler = RotatingFileHandler(
        log_file, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8"
    )
    handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    )
    # 复用已挂载的密钥脱敏过滤器
    for existing in root_logger.handlers:
        for flt in existing.filters:
            handler.addFilter(flt)
    root_logger.addHandler(handler)
    return log_file


def collect_resource_report(data_dir: Path) -> dict[str, float | str | bool]:
    mem = get_memory_snapshot()
    disk = get_disk_snapshot(data_dir)
    return {
        "memory_rss_mb": mem.rss_mb,
        "memory_peak_hwm_mb": mem.hwm_mb,
        "memory_limit_mb": 300.0,
        "disk_free_gb": disk.free_gb,
        "disk_total_gb": disk.total_gb,
        "disk_warn": disk.warn_triggered,
    }
