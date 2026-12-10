"""Gemini / Nano Banana 轻量 REST 客户端（支持 Thinking token 精确计费、自动模型回退、有界重试与预算熔断）。"""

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
        self.timeout_sec = float(api_cfg.get("timeout_sec", 75))
        self.max_retries = min(int(api_cfg.get("max_retries", 2)), 2)

    def _model_candidates(self, tier: str) -> list[str]:
        m_cfg = self.config.models["models"][tier]
        primary = str(m_cfg["model_id"]).replace("models/", "")
        fallback = str(m_cfg.get("fallback_model_id", "")).replace("models/", "").strip()
        out = [primary]
        if fallback and fallback != primary:
            out.append(fallback)
        return out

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
        temperature: float = 0.45,
    ) -> TextResponse:
        candidates_models = self._model_candidates(tier)
        primary_model = candidates_models[0]
        est_in = max(len(prompt) // 2, 200) + (len(inline_images or []) * 258)
        est_out = 2500
        est_cost = self.guard.estimate_text_cost(tier, est_in, est_out)
        self.guard.check_before_call(run_id, est_cost, stage)

        t0 = time.monotonic()
        if self.mock_text_handler is not None:
            text = self.mock_text_handler(stage, prompt, tier)
            latency_ms = int((time.monotonic() - t0) * 1000)
            self.db.record_api_usage(
                run_id, "gemini_mock", primary_model, stage,
                input_tokens=est_in, output_tokens=len(text) // 2,
                cost_usd=0.0, latency_ms=latency_ms, status="MOCK_OK",
            )
            return TextResponse(text, est_in, len(text) // 2, 0.0, f"mock:{primary_model}", latency_ms)

        if not self.allow_paid_calls:
            raise PaidAPIUnauthorizedError(
                f"阶段 [{stage}] 试图调用收费 Gemini API ({primary_model})，但尚未获得付费调用授权。"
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

        m_cfg = self.config.models["models"][tier]
        max_out = int(m_cfg.get("max_output_tokens", 32768))
        thinking_level = str(m_cfg.get("thinking_level", "")).strip().upper()

        last_exc: Exception | None = None
        for model_id in candidates_models:
            url = f"{self.base_url}/models/{model_id}:generateContent"
            is_modern_thinking = any(k in model_id for k in ("gemini-4", "gemini-3.8", "gemini-3.7", "gemini-3.6", "gemini-3.5"))
            gen_cfg: dict[str, Any] = {
                "maxOutputTokens": max_out,
                "responseMimeType": response_mime_type,
            }
            if is_modern_thinking:
                if thinking_level:
                    gen_cfg["thinkingConfig"] = {"thinkingLevel": thinking_level}
            else:
                gen_cfg["temperature"] = temperature

            payload: dict[str, Any] = {
                "contents": [{"role": "user", "parts": parts}],
                "generationConfig": gen_cfg,
            }
            if system_instruction:
                payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}

            for attempt in range(self.max_retries + 1):
                try:
                    with httpx.Client(timeout=self.timeout_sec) as client:
                        resp = client.post(
                            url,
                            headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                            json=payload,
                        )
                    if resp.status_code == 400 and "thinkingConfig" in payload["generationConfig"]:
                        # 兼容不识别 thinkingLevel 的回退模型
                        payload["generationConfig"].pop("thinkingConfig", None)
                        continue
                    if resp.status_code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                        time.sleep(2 * (attempt + 1))
                        continue
                    resp.raise_for_status()
                    data = resp.json()
                    cands = data.get("candidates") or []
                    if not cands:
                        raise RuntimeError(f"Gemini 返回空 candidates: {json.dumps(data, ensure_ascii=False)[:300]}")
                    finish_reason = str(cands[0].get("finishReason", ""))
                    # 排除内部 thought 分块，仅拼接真正输出文本
                    text = "".join(
                        p.get("text", "")
                        for p in cands[0].get("content", {}).get("parts", [])
                        if "text" in p and not p.get("thought")
                    )
                    usage = data.get("usageMetadata") or {}
                    in_tok = int(usage.get("promptTokenCount", est_in))
                    cand_tok = int(usage.get("candidatesTokenCount", 0))
                    thought_tok = int(usage.get("thoughtsTokenCount", 0))
                    out_tok = (cand_tok + thought_tok) or max(len(text) // 2, 1)
                    cost = self.guard.estimate_text_cost(tier, in_tok, out_tok)
                    latency_ms = int((time.monotonic() - t0) * 1000)

                    # 若请求 JSON，确保返回未被 MAX_TOKENS 截断；若截断也如实记账并自动重试/回退
                    if response_mime_type == "application/json":
                        clean_txt = text.strip()
                        if clean_txt.startswith("```"):
                            clean_txt = clean_txt.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
                        try:
                            json.loads(clean_txt)
                        except json.JSONDecodeError as jexc:
                            self.db.record_api_usage(
                                run_id, "gemini", model_id, stage,
                                input_tokens=in_tok, output_tokens=out_tok,
                                cost_usd=cost, latency_ms=latency_ms, status=f"TRUNCATED_{finish_reason}",
                            )
                            raise RuntimeError(f"JSON 截断或不完整(finishReason={finish_reason}): {jexc}") from jexc

                    self.db.record_api_usage(
                        run_id, "gemini", model_id, stage,
                        input_tokens=in_tok, output_tokens=out_tok,
                        cost_usd=cost, latency_ms=latency_ms, status="OK",
                    )
                    return TextResponse(text, in_tok, out_tok, cost, model_id, latency_ms)
                except Exception as exc:
                    last_exc = exc
                    logger.warning("文本模型 %s 调用异常(attempt=%d): %s", model_id, attempt + 1, str(exc)[:180])
                    if attempt < self.max_retries:
                        time.sleep(2 * (attempt + 1))
                        continue
                    break

        latency_ms = int((time.monotonic() - t0) * 1000)
        self.db.record_api_usage(
            run_id, "gemini", primary_model, stage, cost_usd=0.0, latency_ms=latency_ms, status="ERROR"
        )
        raise RuntimeError(f"Gemini 文本调用失败: {last_exc}") from last_exc

    def generate_image(
        self,
        run_id: str,
        stage: str,
        prompt: str,
        *,
        aspect_ratio: str = "16:9",
    ) -> ImageResponse:
        candidates_models = self._model_candidates("image")
        primary_model = candidates_models[0]
        img_cfg = self.config.models["models"]["image"]
        think_rate = float(img_cfg.get("thinking_output_per_1m_usd", 7.50))

        est_cost = self.guard.estimate_image_cost(image_count=1, prompt_tokens=max(len(prompt) // 3, 180))
        self.guard.check_before_call(run_id, est_cost, stage)

        t0 = time.monotonic()
        if self.mock_image_handler is not None:
            img_bytes = self.mock_image_handler(stage, prompt)
            latency_ms = int((time.monotonic() - t0) * 1000)
            self.db.record_api_usage(
                run_id, "nano_banana_mock", primary_model, stage,
                image_count=1, cost_usd=0.0, latency_ms=latency_ms, status="MOCK_OK",
            )
            return ImageResponse(img_bytes, "image/png", 0.0, f"mock:{primary_model}", latency_ms)

        if not self.allow_paid_calls:
            raise PaidAPIUnauthorizedError(
                f"阶段 [{stage}] 试图调用收费 Nano Banana 图像接口 ({primary_model})，但尚未获得付费调用授权。"
            )
        api_key = self.config.secrets.gemini_api_key
        if not api_key:
            raise RuntimeError("缺少环境变量 GEMINI_API_KEY")

        payload_variants = [
            {
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {
                    "responseModalities": ["IMAGE"],
                    "imageConfig": {"aspectRatio": aspect_ratio},
                },
            },
            {
                "contents": [{"role": "user", "parts": [{"text": f"{prompt} (Aspect ratio {aspect_ratio})"}]}],
                "generationConfig": {
                    "responseModalities": ["TEXT", "IMAGE"],
                },
            },
        ]

        last_exc: Exception | None = None
        for model_id in candidates_models:
            url = f"{self.base_url}/models/{model_id}:generateContent"
            for p_idx, payload in enumerate(payload_variants):
                try:
                    with httpx.Client(timeout=max(self.timeout_sec, 120.0)) as client:
                        resp = client.post(
                            url,
                            headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                            json=payload,
                        )
                    if resp.status_code == 400 and p_idx == 0:
                        continue
                    resp.raise_for_status()
                    data = resp.json()
                    for cand in data.get("candidates", []):
                        for part in cand.get("content", {}).get("parts", []):
                            inline = part.get("inlineData") or part.get("inline_data")
                            if inline and inline.get("data"):
                                img_bytes = base64.b64decode(inline["data"])
                                mime = inline.get("mimeType") or inline.get("mime_type") or "image/png"
                                usage = data.get("usageMetadata") or {}
                                in_tok = int(usage.get("promptTokenCount", max(len(prompt) // 3, 150)))
                                thought_tok = int(usage.get("thoughtsTokenCount", 0))
                                base_img_cost = (
                                    0.039 if "2.5-flash-image" in model_id else float(img_cfg.get("price_per_image_usd", 0.0336))
                                )
                                in_rate = float(img_cfg.get("text_input_per_1m_usd", 1.50))
                                actual_cost = round(
                                    base_img_cost + (in_tok / 1_000_000.0) * in_rate + (thought_tok / 1_000_000.0) * think_rate,
                                    6,
                                )
                                latency_ms = int((time.monotonic() - t0) * 1000)
                                self.db.record_api_usage(
                                    run_id, "nano_banana", model_id, stage,
                                    input_tokens=in_tok, output_tokens=thought_tok,
                                    image_count=1, cost_usd=actual_cost, latency_ms=latency_ms, status="OK",
                                )
                                return ImageResponse(img_bytes, mime, actual_cost, model_id, latency_ms)
                    raise RuntimeError("Nano Banana 响应中未包含图像数据")
                except Exception as exc:
                    last_exc = exc
                    logger.warning("图像模型 %s (variant=%d) 异常: %s", model_id, p_idx + 1, str(exc)[:180])
                    continue

        latency_ms = int((time.monotonic() - t0) * 1000)
        self.db.record_api_usage(
            run_id, "nano_banana", primary_model, stage, cost_usd=0.0, latency_ms=latency_ms, status="ERROR"
        )
        raise RuntimeError(f"Nano Banana 图像生成失败: {last_exc}") from last_exc
