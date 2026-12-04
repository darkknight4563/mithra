"""Power-following batch-inference governor for Mithra (1 s+ supervisory band).

``TideGovernor`` subscribes to Mithra's 1 s site headroom signal and translates
available AI-tier headroom (kW) + engine ramp capability (kW/s) into:
  1. Admission pause/resume (conservative pause on stale data, safe state, or
     52-M breaker trip — never adding load when telemetry is missing).
  2. Maximum concurrent sequences on the inference worker (vLLM, SGLang,
     llama.cpp, Colibri, or simulated).
  3. Chunked-prefill token cap tuned to the genset's ramp limit so incoming
     request bursts do not impose hard sub-second steps on lean-burn engines.
  4. Optional slow supervisory GPU power envelope via ``GpuTierInterface``
     (``nvidia-smi`` / ``DCGM`` / ``Redfish`` / ``SimulatedGpuTier``).

**Safety boundary (guardrails):** Tide is strictly slow-band supervisory load
shaping (seconds to minutes). Fast protection belongs to hardware (81U relay,
grid-forming BESS, genset OEM controllers), and miners remain the fast
interruptible reserve. Tide NEVER claims to protect the bus in milliseconds and
NEVER caps GPUs as a substitute for hardware protection during a fault.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from app.services.gpu import GpuTierInterface
from app.tide.dispatcher import DispatchDecision, MeritOrderDispatcher
from app.tide.store import BatchItemRecord, TideStore
from app.tide.workers import InferenceWorker

logger = logging.getLogger(__name__)


@dataclass
class HeadroomSignal:
    """1 s supervisory headroom snapshot published by Mithra."""

    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    available_headroom_kw: float = 0.0  # total dispatchable site headroom (AI + miners)
    genset_ramp_kw_s: float = 375.0  # online lean-burn loading limit (kW/s)
    bus_hz: Optional[float] = 60.0
    nominal_hz: float = 60.0
    bess_kw: float = 0.0  # + discharge / - charge
    bess_soc_pct: Optional[float] = None
    safe_state: bool = False
    breaker_52m_open: bool = False


@dataclass
class GovernorDecision:
    """Output of a single 1 s governor evaluation."""

    admitting: bool
    reason: str
    target_ai_kw: float
    ramped_ai_kw: float
    max_concurrency: int
    chunked_prefill_tokens: int
    gpu_limit_w: Optional[float]
    dispatch: DispatchDecision
    stale: bool


class TideGovernor:
    """1 s power-following batch-inference governor backed by ``TideStore``."""

    def __init__(
        self,
        store: TideStore,
        worker: InferenceWorker,
        dispatcher: Optional[MeritOrderDispatcher] = None,
        gpu_tier: Optional[GpuTierInterface] = None,
        *,
        stale_after_s: float = 5.0,
        max_concurrency_ceiling: int = 64,
        kw_per_concurrent_seq: float = 7.5,  # ~480 kW / 64 concurrent batch seqs
        ramp_safety_factor: float = 0.25,  # AI ramp <= 25% of online genset ramp limit
        hz_hold_margin: float = 0.3,
        min_prefill_tokens: int = 256,
        max_prefill_tokens: int = 4096,
    ) -> None:
        """Configure governor limits and connected services."""
        self.store = store
        self.worker = worker
        self.dispatcher = dispatcher or MeritOrderDispatcher()
        self.gpu_tier = gpu_tier
        self.stale_after_s = max(1.0, float(stale_after_s))
        self.max_concurrency_ceiling = max(1, int(max_concurrency_ceiling))
        self.kw_per_concurrent_seq = max(0.1, float(kw_per_concurrent_seq))
        self.ramp_safety_factor = max(0.05, min(1.0, float(ramp_safety_factor)))
        self.hz_hold_margin = max(0.05, float(hz_hold_margin))
        self.min_prefill_tokens = max(128, int(min_prefill_tokens))
        self.max_prefill_tokens = max(self.min_prefill_tokens, int(max_prefill_tokens))

        self.last_signal: Optional[HeadroomSignal] = None
        self.last_decision: Optional[GovernorDecision] = None
        self._ramped_ai_kw: float = 0.0
        self._in_flight: int = 0
        self._stop = False

    def is_stale(self, signal: Optional[HeadroomSignal], now: Optional[datetime] = None) -> bool:
        """Return True if ``signal`` is missing or older than ``stale_after_s``."""
        if signal is None:
            return True
        ref = now or datetime.now(timezone.utc)
        age = (ref - signal.timestamp).total_seconds()
        return age > self.stale_after_s

    def evaluate(
        self,
        signal: Optional[HeadroomSignal],
        *,
        dt_s: float = 1.0,
        now: Optional[datetime] = None,
    ) -> GovernorDecision:
        """Compute concurrency, chunked-prefill cap, and optional slow GPU limit."""
        self.last_signal = signal
        depth = self.store.queue_depth()
        has_work = (depth["pending"] + depth["in_flight"]) > 0
        measured_toks = self.store.measured_tokens_per_kwh()
        stale = self.is_stale(signal, now=now)

        # Conservative safety gate: missing/stale telemetry -> pause new admission.
        if stale or signal is None:
            dispatch = self.dispatcher.allocate(
                0.0, queue_has_work=has_work, measured_tokens_per_kwh=measured_toks
            )
            self._ramped_ai_kw = 0.0
            self.worker.set_concurrency(0)
            self.worker.set_chunked_prefill_tokens(self.min_prefill_tokens)
            dec = GovernorDecision(
                admitting=False,
                reason="Stale or missing Mithra headroom signal — batch admission paused",
                target_ai_kw=0.0,
                ramped_ai_kw=0.0,
                max_concurrency=0,
                chunked_prefill_tokens=self.min_prefill_tokens,
                gpu_limit_w=None,
                dispatch=dispatch,
                stale=True,
            )
            self.last_decision = dec
            return dec

        dispatch = self.dispatcher.allocate(
            signal.available_headroom_kw,
            queue_has_work=has_work,
            measured_tokens_per_kwh=measured_toks,
        )

        # Pause new batch admission during watchdog safe state, 52-M open, or
        # under-frequency hold band. Never issue GPU power-cap commands during
        # a fault (guardrail: power caps are never a substitute for protection).
        hz_low = (
            signal.bus_hz is not None
            and signal.bus_hz < (signal.nominal_hz - self.hz_hold_margin)
        )
        if signal.safe_state or signal.breaker_52m_open or hz_low:
            reason_parts: list[str] = []
            if signal.safe_state:
                reason_parts.append("controller safe state")
            if signal.breaker_52m_open:
                reason_parts.append("52-M breaker open")
            if hz_low and signal.bus_hz is not None:
                reason_parts.append(f"bus Hz {signal.bus_hz:.2f} below hold band")
            self.worker.set_concurrency(0)
            self.worker.set_chunked_prefill_tokens(self.min_prefill_tokens)
            dec = GovernorDecision(
                admitting=False,
                reason=(
                    "Paused new batch admission (" + ", ".join(reason_parts) + "); "
                    "in-flight drains safely without fault power-capping"
                ),
                target_ai_kw=dispatch.ai_target_kw,
                ramped_ai_kw=round(self._ramped_ai_kw, 2),
                max_concurrency=0,
                chunked_prefill_tokens=self.min_prefill_tokens,
                gpu_limit_w=None,
                dispatch=dispatch,
                stale=False,
            )
            self.last_decision = dec
            return dec

        # Bounded ramp-up so incoming batch bursts respect lean-burn genset ramp.
        max_step_up = max(10.0, signal.genset_ramp_kw_s * self.ramp_safety_factor * max(0.1, dt_s))
        target_kw = dispatch.ai_target_kw
        if target_kw > self._ramped_ai_kw:
            self._ramped_ai_kw = min(target_kw, self._ramped_ai_kw + max_step_up)
        else:
            # Stepping down admission rate is immediate (only stops admitting new seqs)
            self._ramped_ai_kw = target_kw

        if self._ramped_ai_kw <= 0.0:
            max_conc = 0
        else:
            max_conc = max(
                1,
                min(
                    self.max_concurrency_ceiling,
                    int(self._ramped_ai_kw / self.kw_per_concurrent_seq),
                ),
            )

        # Scale chunked-prefill token budget smoothly with available genset ramp.
        ramp_ratio = max(0.0, min(1.0, signal.genset_ramp_kw_s / 375.0))
        prefill_tokens = int(
            self.min_prefill_tokens
            + ramp_ratio * (self.max_prefill_tokens - self.min_prefill_tokens)
        )
        prefill_tokens = max(self.min_prefill_tokens, (prefill_tokens // 64) * 64)

        self.worker.set_concurrency(max_conc)
        self.worker.set_chunked_prefill_tokens(prefill_tokens)

        # Optional slow-band GPU power envelope (ONLY outside faults).
        applied_w: Optional[float] = None
        if self.gpu_tier is not None and self._ramped_ai_kw > 0:
            try:
                reading = self.gpu_tier.read()
                if reading.gpus > 0:
                    raw_w = (self._ramped_ai_kw * 1000.0) / reading.gpus
                    clamped_w = max(
                        reading.min_limit_w,
                        min(reading.default_limit_w, round(raw_w, 1)),
                    )
                    self.gpu_tier.set_power_limit_w(clamped_w)
                    applied_w = clamped_w
            except Exception as exc:  # pragma: no cover - defensive log
                logger.warning("Tide slow GPU envelope update skipped: %s", exc)

        admitting = max_conc > 0
        dec = GovernorDecision(
            admitting=admitting,
            reason=dispatch.reason if admitting else "AI target 0 kW — batch admission paused",
            target_ai_kw=round(target_kw, 2),
            ramped_ai_kw=round(self._ramped_ai_kw, 2),
            max_concurrency=max_conc,
            chunked_prefill_tokens=prefill_tokens,
            gpu_limit_w=applied_w,
            dispatch=dispatch,
            stale=False,
        )
        self.last_decision = dec
        return dec

    async def _run_item(self, item: BatchItemRecord, allocated_kw: float) -> None:
        self._in_flight += 1
        try:
            res = await self.worker.infer(item.body, allocated_kw=allocated_kw)
            self.store.complete_item(
                item.id,
                response_body=res.response_body,
                prompt_tokens=res.prompt_tokens,
                completion_tokens=res.completion_tokens,
                energy_wh=res.energy_wh,
            )
        except Exception as exc:
            self.store.fail_item(item.id, str(exc))
        finally:
            self._in_flight = max(0, self._in_flight - 1)

    async def drain_once(self) -> int:
        """Claim and execute up to available concurrency slots from ``TideStore``."""
        dec = self.last_decision
        if dec is None or not dec.admitting or dec.max_concurrency <= 0:
            return 0
        # Respect worker's own ceiling (e.g. Colibri's 16 KV-slot cap)
        effective_cap = min(dec.max_concurrency, self.worker.max_concurrency)
        slots = max(0, effective_cap - self._in_flight)
        if slots <= 0:
            return 0
        items = self.store.claim_pending_items(slots)
        if not items:
            return 0
        await asyncio.gather(*(self._run_item(it, dec.ramped_ai_kw) for it in items))
        return len(items)

    def stop(self) -> None:
        """Signal the background governor loop to stop."""
        self._stop = True

    def status_dict(self) -> dict[str, Any]:
        """Return JSON-serializable telemetry snapshot for ``GET /api/tide/status``."""
        dec = self.last_decision
        depth = self.store.queue_depth()
        measured = self.store.measured_tokens_per_kwh()
        return {
            "provenance": "synthetic model, indicative parameters",
            "worker": {
                "name": self.worker.name,
                "backend": self.worker.backend,
                "maxConcurrency": self.worker.max_concurrency,
                "chunkedPrefillTokens": self.worker.chunked_prefill_tokens,
            },
            "queue": depth,
            "measuredTokensPerKwh": round(measured, 1) if measured is not None else None,
            "decision": (
                {
                    "admitting": dec.admitting,
                    "stale": dec.stale,
                    "reason": dec.reason,
                    "targetAiKw": dec.target_ai_kw,
                    "rampedAiKw": dec.ramped_ai_kw,
                    "maxConcurrency": dec.max_concurrency,
                    "chunkedPrefillTokens": dec.chunked_prefill_tokens,
                    "gpuLimitW": dec.gpu_limit_w,
                    "dispatch": {
                        "winner": dec.dispatch.winner,
                        "miningUsdPerKwh": dec.dispatch.mining_rev_usd_per_kwh,
                        "inferenceUsdPerKwh": dec.dispatch.inference_rev_usd_per_kwh,
                        "aiTargetKw": dec.dispatch.ai_target_kw,
                        "minerTargetKw": dec.dispatch.miner_target_kw,
                        "availableHeadroomKw": dec.dispatch.available_headroom_kw,
                        "tokensPerKwhBasis": dec.dispatch.tokens_per_kwh_basis,
                        "tokensPerKwhMeasured": dec.dispatch.tokens_per_kwh_measured,
                    },
                }
                if dec is not None
                else None
            ),
        }
