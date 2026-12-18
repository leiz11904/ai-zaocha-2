"""模块14：API 费用三级硬熔断、调用量记账及服务器内存实时监测。"""

from __future__ import annotations

import gc
import logging
import resource
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from zaocha2.db import Database

logger = logging.getLogger("zaocha2.telemetry")


class BudgetExceededError(RuntimeError):
    """触发单次/单篇/月度预算硬熔断时抛出，禁止继续产生费用。"""


@dataclass(frozen=True)
class MemorySnapshot:
    rss_mb: float
    hwm_mb: float


def get_memory_snapshot() -> MemorySnapshot:
    """读取 Linux /proc/self/status 的当前 RSS 与历史峰值 VmHWM（MB）。"""
    rss_kb = 0.0
    hwm_kb = 0.0
    status_path = Path("/proc/self/status")
    if status_path.exists():
        for line in status_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("VmRSS:"):
                rss_kb = float(line.split()[1])
            elif line.startswith("VmHWM:"):
                hwm_kb = float(line.split()[1])
    if hwm_kb == 0.0:
        # 兜底使用 getrusage（Linux 下单位为 KB）
        hwm_kb = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        if sys.platform == 'darwin':  # macOS reports bytes
            hwm_kb /= 1024.0
        rss_kb = rss_kb or hwm_kb
    return MemorySnapshot(rss_mb=round(rss_kb / 1024.0, 2), hwm_mb=round(hwm_kb / 1024.0, 2))


def release_memory() -> MemorySnapshot:
    """主动触发垃圾回收并采样最新内存峰值。"""
    gc.collect()
    return get_memory_snapshot()


class BudgetGuard:
    """三级预算硬熔断守卫：单次调用 <= $0.35，单篇 <= $1.50，月度硬熔断 <= $47.50（上限 $50）。"""

    def __init__(self, db: Database, models_cfg: dict[str, Any]) -> None:
        self.db = db
        budget = models_cfg.get("budget", {})
        self.single_call_limit = float(budget.get("single_call_limit_usd", 0.35))
        self.per_article_limit = float(budget.get("per_article_limit_usd", 1.50))
        self.monthly_warn = float(budget.get("monthly_warn_usd", 40.00))
        self.monthly_circuit_breaker = float(budget.get("monthly_circuit_breaker_usd", 47.50))
        self.monthly_hard_limit = float(budget.get("monthly_hard_limit_usd", 50.00))
        self.models = models_cfg.get("models", {})

    def estimate_text_cost(self, tier: str, input_tokens: int, output_tokens: int) -> float:
        m = self.models.get(tier, self.models.get("light", {}))
        in_price = float(m.get("input_per_1m_usd", 0.30))
        out_price = float(m.get("output_per_1m_usd", 2.50))
        return round((input_tokens / 1_000_000.0) * in_price + (output_tokens / 1_000_000.0) * out_price, 6)

    def estimate_image_cost(self, image_count: int = 1, prompt_tokens: int = 200) -> float:
        m = self.models.get("image", {})
        per_img = float(m.get("price_per_image_usd", 0.039))
        in_price = float(m.get("text_input_per_1m_usd", 0.30))
        return round(image_count * per_img + (prompt_tokens / 1_000_000.0) * in_price, 6)

    def check_before_call(self, run_id: str, estimated_cost_usd: float, stage: str) -> dict[str, Any]:
        """调用付费 API 前的硬性预算检查，超限立即抛出 BudgetExceededError。"""
        if estimated_cost_usd > self.single_call_limit:
            raise BudgetExceededError(
                f"[{stage}] 预估单次调用费用 ${estimated_cost_usd:.4f} 超过单次上限 ${self.single_call_limit:.2f}"
            )
        run_cost = self.db.get_run_cost_usd(run_id)
        if run_cost + estimated_cost_usd > self.per_article_limit:
            raise BudgetExceededError(
                f"[{stage}] 本篇累计费用 ${run_cost:.4f} + 预估 ${estimated_cost_usd:.4f} "
                f"超过单篇上限 ${self.per_article_limit:.2f}"
            )
        month_cost = self.db.get_month_cost_usd()
        if month_cost + estimated_cost_usd > self.monthly_circuit_breaker:
            raise BudgetExceededError(
                f"[{stage}] 本月累计费用 ${month_cost:.4f} + 预估 ${estimated_cost_usd:.4f} "
                f"触发月度硬熔断线 ${self.monthly_circuit_breaker:.2f}（硬上限 ${self.monthly_hard_limit:.2f}）"
            )
        warn = (month_cost + estimated_cost_usd) >= self.monthly_warn
        if warn:
            logger.warning(
                "月度预算预警：当前累计 $%.4f，已达预警线 $%.2f（硬熔断 $%.2f）",
                month_cost,
                self.monthly_warn,
                self.monthly_circuit_breaker,
            )
        return {
            "run_cost_usd": round(run_cost, 6),
            "month_cost_usd": round(month_cost, 6),
            "monthly_warn_triggered": warn,
        }
