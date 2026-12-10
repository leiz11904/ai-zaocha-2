"""Gemini / Nano Banana 轻量 REST 客户端（内置有界重试、预算熔断与离线零费用模式）。"""

from __future__ import annotations

import base64
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable

import httpx

from zaocha2.config import AppConfig
from zaocha2.db import Database
from zaocha2.telemetry import BudgetGuard

logger = logging.getLogger("zaocha2.llm_client")


class PaidAPIUnauthorizedError(RuntimeError):
    """未开启付费调用授权时试图触发真实外部收费 API 时抛出。"""


@dataclass
class TextResponse:
    text: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    model: str
    latency_ms: int


@dataclass
class ImageResponse:
    image_bytes: bytes
    mime_type: str
    cost_usd: float
    model: str
    latency_ms: int


class GeminiClient:
    """
    通过原生 REST 调用 Gemini / Nano Banana API，零重型 SDK 依赖。
    默认 allow_paid_calls=False，防止未经授权触发任何付费调用。
    """

    def __init__(
        self,
        config: AppConfig,
        db: Database,
        *,
        allow_paid_calls: bool = False,
        mock_text_handler: Callable[[str, str, str], str] | None = None,
        mock_image_handler: Callable[[str, str], bytes] | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.guard = BudgetGuard(db, config.models)
        self.allow_paid_calls = allow_paid_calls
        self.mock_text_handler = mock_text_handler
        self.mock_image_handler = mock_image_handler

        api_cfg = config.models.get("api", {})
        self.base_url = api_cfg.get("gemini_base_url", "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
        self.timeout_sec = float(api_cfg.get("timeout_sec", 45))
        self.max_retries = min(int(api_cfg.get("max_retries", 2)), 2)

    def _model_id(self, tier: str) -> str:
        return str(self.config.models["models"][tier]["model_id"])

    def generate_text(
        self,
        run_id: str,
        stage: str,
        prompt: str,
        *,
        tier: str = "editorial",
        system_instruction: str = "",
        response_mime_type: str = "application/json",
        inline_images: list[tuple[bytes, str]] | None = None,
        temperature: float = 0.4,
    ) -> TextResponse:
        model_id = self._model_id(tier)
        est_in = max(len(prompt) // 2, 200) + (len(inline_images or []) * 258)
        est_out = 1200
        est_cost = self.guard.estimate_text_cost(tier, est_in, est_out)
        self.guard.check_before_call(run_id, est_cost, stage)

        t0 = time.monotonic()
        if self.mock_text_handler is not None:
            text = self.mock_text_handler(stage, prompt, tier)
            latency_ms = int((time.monotonic() - t0) * 1000)
            self.db.record_api_usage(
                run_id, "gemini_mock", model_id, stage,
                input_tokens=est_in, output_tokens=len(text) // 2,
                cost_usd=0.0, latency_ms=latency_ms, status="MOCK_OK",
            )
            return TextResponse(text, est_in, len(text) // 2, 0.0, f"mock:{model_id}", latency_ms)

        if not self.allow_paid_calls:
            raise PaidAPIUnauthorizedError(
                f"阶段 [{stage}] 试图调用收费 Gemini API ({model_id})，但尚未获得付费调用授权。"
            )
        api_key = self.config.secrets.gemini_api_key
        if not api_key:
            raise RuntimeError("缺少环境变量 GEMINI_API_KEY")

        parts: list[dict[str, Any]] = [{"text": prompt}]
        for img_bytes, mime in (inline_images or []):
            parts.append(
                {
                    "inline_data": {
                        "mime_type": mime,
                        "data": base64.b64encode(img_bytes).decode("ascii"),
                    }
                }
            )

        payload: dict[str, Any] = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": int(self.config.models["models"][tier].get("max_output_tokens", 4096)),
                "responseMimeType": response_mime_type,
            },
        }
        if system_instruction:
            payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}

        url = f"{self.base_url}/models/{model_id}:generateContent"
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                with httpx.Client(timeout=self.timeout_sec) as client:
                    resp = client.post(
                        url,
                        headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                        json=payload,
                    )
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                    time.sleep(2 * (attempt + 1))
                    continue
                resp.raise_for_status()
                data = resp.json()
                candidates = data.get("candidates") or []
                if not candidates:
                    raise RuntimeError(f"Gemini 返回空 candidates: {json.dumps(data, ensure_ascii=False)[:300]}")
                text = "".join(
                    p.get("text", "") for p in candidates[0].get("content", {}).get("parts", [])
                )
                usage = data.get("usageMetadata") or {}
                in_tok = int(usage.get("promptTokenCount", est_in))
                out_tok = int(usage.get("candidatesTokenCount", len(text) // 2))
                cost = self.guard.estimate_text_cost(tier, in_tok, out_tok)
                latency_ms = int((time.monotonic() - t0) * 1000)
                self.db.record_api_usage(
                    run_id, "gemini", model_id, stage,
                    input_tokens=in_tok, output_tokens=out_tok,
                    cost_usd=cost, latency_ms=latency_ms, status="OK",
                )
                return TextResponse(text, in_tok, out_tok, cost, model_id, latency_ms)
            except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError) as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    time.sleep(2 * (attempt + 1))
                    continue
                break

        latency_ms = int((time.monotonic() - t0) * 1000)
        self.db.record_api_usage(
            run_id, "gemini", model_id, stage, cost_usd=0.0, latency_ms=latency_ms, status="ERROR"
        )
        raise RuntimeError(f"Gemini 文本调用失败（已重试 {self.max_retries} 次）: {last_exc}") from last_exc

    def generate_image(
        self,
        run_id: str,
        stage: str,
        prompt: str,
        *,
        aspect_ratio: str = "16:9",
    ) -> ImageResponse:
        model_id = self._model_id("image")
        est_cost = self.guard.estimate_image_cost(image_count=1, prompt_tokens=max(len(prompt) // 3, 150))
        self.guard.check_before_call(run_id, est_cost, stage)

        t0 = time.monotonic()
        if self.mock_image_handler is not None:
            img_bytes = self.mock_image_handler(stage, prompt)
            latency_ms = int((time.monotonic() - t0) * 1000)
            self.db.record_api_usage(
                run_id, "nano_banana_mock", model_id, stage,
                image_count=1, cost_usd=0.0, latency_ms=latency_ms, status="MOCK_OK",
            )
            return ImageResponse(img_bytes, "image/png", 0.0, f"mock:{model_id}", latency_ms)

        if not self.allow_paid_calls:
            raise PaidAPIUnauthorizedError(
                f"阶段 [{stage}] 试图调用收费 Nano Banana 图像接口 ({model_id})，但尚未获得付费调用授权。"
            )
        api_key = self.config.secrets.gemini_api_key
        if not api_key:
            raise RuntimeError("缺少环境变量 GEMINI_API_KEY")

        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "responseModalities": ["IMAGE"],
                "imageConfig": {"aspectRatio": aspect_ratio},
            },
        }
        url = f"{self.base_url}/models/{model_id}:generateContent"
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                with httpx.Client(timeout=max(self.timeout_sec, 60.0)) as client:
                    resp = client.post(
                        url,
                        headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                        json=payload,
                    )
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                    time.sleep(2 * (attempt + 1))
                    continue
                resp.raise_for_status()
                data = resp.json()
                for cand in data.get("candidates", []):
                    for part in cand.get("content", {}).get("parts", []):
                        inline = part.get("inlineData") or part.get("inline_data")
                        if inline and inline.get("data"):
                            img_bytes = base64.b64decode(inline["data"])
                            mime = inline.get("mimeType") or inline.get("mime_type") or "image/png"
                            latency_ms = int((time.monotonic() - t0) * 1000)
                            self.db.record_api_usage(
                                run_id, "nano_banana", model_id, stage,
                                image_count=1, cost_usd=est_cost, latency_ms=latency_ms, status="OK",
                            )
                            return ImageResponse(img_bytes, mime, est_cost, model_id, latency_ms)
                raise RuntimeError("Nano Banana 响应中未包含图像数据")
            except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError) as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    time.sleep(2 * (attempt + 1))
                    continue
                break

        latency_ms = int((time.monotonic() - t0) * 1000)
        self.db.record_api_usage(
            run_id, "nano_banana", model_id, stage, cost_usd=0.0, latency_ms=latency_ms, status="ERROR"
        )
        raise RuntimeError(f"Nano Banana 图像生成失败（已重试 {self.max_retries} 次）: {last_exc}") from last_exc
