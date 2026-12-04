"""Inference worker adapters for Tide (vLLM, SGLang, llama.cpp, Colibri, Simulated).

Every real worker speaks an OpenAI-compatible ``/v1/chat/completions`` HTTP
endpoint so Tide can drain a batch queue across data-centre GPUs (vLLM /
SGLang — highest tokens/kW) as well as edge/demo nodes (llama.cpp and Colibri
``coli serve`` on CUDA/Vulkan/AMD/Intel). All external HTTP calls accept an
injectable ``httpx.AsyncClient`` / transport so unit tests stay 100% offline.
"""

from __future__ import annotations

import asyncio
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Optional

import httpx


@dataclass
class WorkerResult:
    """Result of executing a single queued chat-completion request."""

    response_body: dict[str, Any]
    prompt_tokens: int
    completion_tokens: int
    latency_s: float
    energy_wh: float = 0.0


class InferenceWorker(ABC):
    """Abstract inference engine backend controlled by ``TideGovernor``."""

    backend: str = "unknown"

    def __init__(self, name: str, max_concurrency: int = 16) -> None:
        """Configure worker identity and initial concurrency/prefill caps."""
        self.name = name
        self.max_concurrency = max(1, int(max_concurrency))
        self.chunked_prefill_tokens: int = 4096
        self._active_requests: int = 0

    def set_concurrency(self, max_seqs: int) -> None:
        """Update the worker's soft admission concurrency limit."""
        self.max_concurrency = max(0, int(max_seqs))

    def set_chunked_prefill_tokens(self, tokens: int) -> None:
        """Set max prefill chunk size to bound request-start power ramp rate."""
        self.chunked_prefill_tokens = max(128, int(tokens))

    @abstractmethod
    async def infer(self, body: dict[str, Any], allocated_kw: float = 0.0) -> WorkerResult:
        """Execute one OpenAI chat-completions request body."""
        raise NotImplementedError

    @abstractmethod
    async def health(self) -> bool:
        """Return True if the inference worker endpoint is reachable."""
        raise NotImplementedError


class SimulatedInferenceWorker(InferenceWorker):
    """In-process simulated worker for offline tests and demos.

    Models either H100-class batched vLLM (~0.08 J/token -> ~45M tokens/kWh)
    or consumer single-stream Colibri (~1.6 J/token -> ~2.25M tokens/kWh).
    All figures are synthetic, indicative model parameters.
    """

    backend = "simulated"

    def __init__(
        self,
        name: str = "sim-vllm-h100",
        joules_per_token: float = 0.08,
        tokens_per_sec_per_kw: float = 12_500.0,
        simulated_delay_s: float = 0.0,
        max_concurrency: int = 64,
    ) -> None:
        """Configure synthetic energy-per-token and throughput parameters."""
        super().__init__(name=name, max_concurrency=max_concurrency)
        self.joules_per_token = max(0.001, float(joules_per_token))
        self.tokens_per_sec_per_kw = max(1.0, float(tokens_per_sec_per_kw))
        self.simulated_delay_s = max(0.0, float(simulated_delay_s))

    async def infer(self, body: dict[str, Any], allocated_kw: float = 0.0) -> WorkerResult:
        """Simulate executing a batch item and return deterministic token + energy stats."""
        t0 = time.monotonic()
        if self.simulated_delay_s > 0:
            await asyncio.sleep(self.simulated_delay_s)

        model = str(body.get("model") or "qwen3-coder-30b-a3b")
        messages = body.get("messages") or []
        prompt_chars = sum(len(str(m.get("content", ""))) for m in messages if isinstance(m, dict))
        prompt_tokens = max(16, prompt_chars // 4)
        max_tokens = int(body.get("max_tokens") or 128)
        completion_tokens = max(16, min(max_tokens, 256))
        total_tokens = prompt_tokens + completion_tokens

        # Energy = tokens * J/token converted to Wh (1 Wh = 3600 J)
        energy_wh = (total_tokens * self.joules_per_token) / 3600.0
        latency_s = max(time.monotonic() - t0, 0.001)
        response = {
            "id": f"chatcmpl-sim-{int(time.time() * 1000)}",
            "object": "chat.completion",
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": f"[synthetic tide response for {model}]",
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total_tokens,
            },
        }
        return WorkerResult(
            response_body=response,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_s=latency_s,
            energy_wh=energy_wh,
        )

    async def health(self) -> bool:
        """Return True for the in-process simulated worker."""
        return True


class OpenAICompatibleWorker(InferenceWorker):
    """Base HTTP adapter for OpenAI-compatible inference servers."""

    backend = "openai_compat"
    health_path = "/health"

    def __init__(
        self,
        name: str,
        base_url: str,
        api_key: str = "",
        timeout_s: float = 120.0,
        max_concurrency: int = 32,
        client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        """Store endpoint URL, optional bearer key, and injectable HTTP client."""
        super().__init__(name=name, max_concurrency=max_concurrency)
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout_s = timeout_s
        self._client = client

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _augment_body(self, body: dict[str, Any]) -> dict[str, Any]:
        """Allow backend-specific request shaping without mutating caller input."""
        return dict(body)

    async def infer(self, body: dict[str, Any], allocated_kw: float = 0.0) -> WorkerResult:
        """POST ``/v1/chat/completions`` and attribute energy from wall latency + kW."""
        payload = self._augment_body(body)
        t0 = time.monotonic()
        self._active_requests += 1
        try:
            if self._client is not None:
                resp = await self._client.post(
                    f"{self.base_url}/v1/chat/completions",
                    json=payload,
                    headers=self._headers(),
                    timeout=self.timeout_s,
                )
            else:
                async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                    resp = await client.post(
                        f"{self.base_url}/v1/chat/completions",
                        json=payload,
                        headers=self._headers(),
                    )
            resp.raise_for_status()
            data = resp.json()
        finally:
            self._active_requests = max(0, self._active_requests - 1)

        latency_s = max(time.monotonic() - t0, 0.001)
        usage = data.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        share_kw = allocated_kw / max(1, self._active_requests + 1)
        energy_wh = (share_kw * 1000.0) * (latency_s / 3600.0) if share_kw > 0 else 0.0
        return WorkerResult(
            response_body=data,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_s=latency_s,
            energy_wh=energy_wh,
        )

    async def health(self) -> bool:
        """Probe the worker's health endpoint."""
        try:
            if self._client is not None:
                resp = await self._client.get(f"{self.base_url}{self.health_path}", timeout=3.0)
            else:
                async with httpx.AsyncClient(timeout=3.0) as client:
                    resp = await client.get(f"{self.base_url}{self.health_path}")
            return resp.status_code < 400
        except Exception:
            return False


class VllmWorker(OpenAICompatibleWorker):
    """Adapter for vLLM OpenAI-compatible server (batched data-centre GPUs)."""

    backend = "vllm"
    health_path = "/health"

    def _augment_body(self, body: dict[str, Any]) -> dict[str, Any]:
        """Pass chunked-prefill / priority hint when configured."""
        out = dict(body)
        extra = dict(out.get("extra_body") or {})
        extra.setdefault("priority", 1)
        out["extra_body"] = extra
        return out


class SglangWorker(OpenAICompatibleWorker):
    """Adapter for SGLang server (radix-attention batched inference)."""

    backend = "sglang"
    health_path = "/health"


class LlamaCppWorker(OpenAICompatibleWorker):
    """Adapter for ``llama-server`` (llama.cpp OpenAI-compatible server)."""

    backend = "llamacpp"
    health_path = "/health"


class ColibriWorker(OpenAICompatibleWorker):
    """Adapter for Colibri ``coli serve`` (edge/demo CUDA, Vulkan, AMD, Intel).

    Colibri supports up to 16 concurrent slots (``--kv-slots``); Tide clamps
    concurrency accordingly so edge demo hardware is never oversubscribed.
    """

    backend = "colibri"
    health_path = "/v1/models"

    def set_concurrency(self, max_seqs: int) -> None:
        """Clamp Colibri concurrency to its documented 16 KV-slot ceiling."""
        super().set_concurrency(min(max(0, int(max_seqs)), 16))


def build_worker(
    backend: str,
    base_url: str = "",
    api_key: str = "",
    max_concurrency: int = 32,
    client: Optional[httpx.AsyncClient] = None,
) -> InferenceWorker:
    """Instantiate a Tide inference worker from configuration."""
    kind = (backend or "SIMULATED").strip().upper()
    if kind == "SIMULATED":
        return SimulatedInferenceWorker(max_concurrency=max_concurrency)
    if not base_url:
        raise ValueError(f"Worker backend {kind!r} requires a non-empty base_url")
    if kind == "VLLM":
        return VllmWorker(
            "vllm", base_url, api_key, max_concurrency=max_concurrency, client=client
        )
    if kind == "SGLANG":
        return SglangWorker(
            "sglang", base_url, api_key, max_concurrency=max_concurrency, client=client
        )
    if kind in ("LLAMACPP", "LLAMA.CPP"):
        return LlamaCppWorker(
            "llamacpp", base_url, api_key, max_concurrency=max_concurrency, client=client
        )
    if kind == "COLIBRI":
        return ColibriWorker(
            "colibri", base_url, api_key, max_concurrency=min(max_concurrency, 16), client=client
        )
    raise ValueError(f"Unsupported Tide worker backend: {backend!r}")
