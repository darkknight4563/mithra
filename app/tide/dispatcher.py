"""Merit-order economic dispatcher for stranded-gas hybrid sites (hash vs tokens).

Compares live Bitcoin mining gross revenue per kWh (from hashprice and fleet
efficiency) against measured batch-inference net revenue per kWh (from measured
tokens/kWh, contracted batch token price, and optional GPU capex amortisation)
to split dispatchable island-bus headroom between miners and batch GPUs.

All default economic parameters are indicative synthetic figures until replaced
with live site measurements and signed buyer pricing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


def mining_usd_per_kwh(
    hashprice_usd_ph_day: float,
    fleet_j_per_th: float,
    pool_fee: float = 0.025,
) -> float:
    """Compute Bitcoin mining gross revenue in USD per kWh consumed.

    1 PH/s at ``fleet_j_per_th`` J/TH draws ``fleet_j_per_th`` kW, so over
    24 hours it consumes ``fleet_j_per_th * 24`` kWh.
    """
    if hashprice_usd_ph_day <= 0 or fleet_j_per_th <= 0:
        return 0.0
    kwh_per_ph_day = fleet_j_per_th * 24.0
    return (hashprice_usd_ph_day * (1.0 - max(0.0, min(1.0, pool_fee)))) / kwh_per_ph_day


def inference_usd_per_kwh(
    tokens_per_kwh: float,
    token_price_usd_per_m: float,
    gpu_amortisation_usd_per_kwh: float = 0.0,
) -> float:
    """Compute batch-inference net revenue in USD per kWh consumed."""
    if tokens_per_kwh <= 0 or token_price_usd_per_m <= 0:
        return -max(0.0, gpu_amortisation_usd_per_kwh)
    gross = (tokens_per_kwh / 1_000_000.0) * token_price_usd_per_m
    return gross - max(0.0, gpu_amortisation_usd_per_kwh)


@dataclass
class DispatchConfig:
    """Live economic parameters for merit-order kW allocation."""

    hashprice_usd_ph_day: float = 25.57  # Luxor Hashrate Index, 29 Nov 2026
    fleet_j_per_th: float = 13.5  # S21 XP class
    pool_fee: float = 0.025
    token_price_usd_per_m: float = 0.135  # 50% batch discount off $0.27/M
    default_tokens_per_kwh: float = 45_000_000.0  # ~0.08 J/tok batched H100 (indicative)
    gpu_amortisation_usd_per_kwh: float = 0.0
    ai_min_kw: float = 0.0  # minimum firm contracted AI floor (kW)
    ai_max_kw: float = 480.0  # GPU cluster nameplate (kW)
    miner_max_kw: float = 1305.5  # interruptible miner fleet nameplate (kW)


@dataclass(frozen=True)
class DispatchDecision:
    """Result of one merit-order kW allocation tick."""

    winner: str  # "tokens" | "hash" | "idle_ai_to_hash"
    mining_rev_usd_per_kwh: float
    inference_rev_usd_per_kwh: float
    tokens_per_kwh_basis: float
    tokens_per_kwh_measured: bool
    ai_target_kw: float
    miner_target_kw: float
    available_headroom_kw: float
    reason: str


class MeritOrderDispatcher:
    """Allocate island-bus headroom between batch inference and Bitcoin miners."""

    def __init__(self, config: Optional[DispatchConfig] = None) -> None:
        """Initialize dispatcher with economic config."""
        self.config = config or DispatchConfig()

    def update_config(self, **kwargs: float) -> DispatchConfig:
        """Update selected economic parameters in place."""
        for key, value in kwargs.items():
            if hasattr(self.config, key) and value is not None:
                setattr(self.config, key, float(value))
        return self.config

    def allocate(
        self,
        available_headroom_kw: float,
        queue_has_work: bool,
        measured_tokens_per_kwh: Optional[float] = None,
    ) -> DispatchDecision:
        """Split ``available_headroom_kw`` between AI batch tier and miners.

        Rules:
        1. Total allocated kW never exceeds ``available_headroom_kw`` (clamped >= 0).
        2. If the batch queue is empty, allocate only ``ai_min_kw`` (capped by
           headroom) and spill all remaining headroom to miners so no gas is wasted.
        3. When the queue has pending work, rank tokens vs hash by net USD/kWh
           and fill the higher-paying load first, then fill the secondary load
           with leftover headroom.
        """
        cfg = self.config
        headroom = max(0.0, float(available_headroom_kw))
        toks_kwh = (
            float(measured_tokens_per_kwh)
            if measured_tokens_per_kwh is not None and measured_tokens_per_kwh > 0
            else cfg.default_tokens_per_kwh
        )
        measured = measured_tokens_per_kwh is not None and measured_tokens_per_kwh > 0

        hash_usd = mining_usd_per_kwh(cfg.hashprice_usd_ph_day, cfg.fleet_j_per_th, cfg.pool_fee)
        token_usd = inference_usd_per_kwh(
            toks_kwh, cfg.token_price_usd_per_m, cfg.gpu_amortisation_usd_per_kwh
        )

        if not queue_has_work:
            ai_kw = min(headroom, max(0.0, min(cfg.ai_min_kw, cfg.ai_max_kw)))
            miner_kw = min(max(0.0, headroom - ai_kw), cfg.miner_max_kw)
            return DispatchDecision(
                winner="idle_ai_to_hash",
                mining_rev_usd_per_kwh=round(hash_usd, 5),
                inference_rev_usd_per_kwh=round(token_usd, 5),
                tokens_per_kwh_basis=round(toks_kwh, 1),
                tokens_per_kwh_measured=measured,
                ai_target_kw=round(ai_kw, 2),
                miner_target_kw=round(miner_kw, 2),
                available_headroom_kw=round(headroom, 2),
                reason="Batch queue empty; spilling spare headroom to miners",
            )

        if token_usd >= hash_usd:
            ai_kw = min(headroom, cfg.ai_max_kw)
            miner_kw = min(max(0.0, headroom - ai_kw), cfg.miner_max_kw)
            return DispatchDecision(
                winner="tokens",
                mining_rev_usd_per_kwh=round(hash_usd, 5),
                inference_rev_usd_per_kwh=round(token_usd, 5),
                tokens_per_kwh_basis=round(toks_kwh, 1),
                tokens_per_kwh_measured=measured,
                ai_target_kw=round(ai_kw, 2),
                miner_target_kw=round(miner_kw, 2),
                available_headroom_kw=round(headroom, 2),
                reason=(
                    f"Tokens (${token_usd:.3f}/kWh) beat hash (${hash_usd:.3f}/kWh); "
                    "filling AI batch tier first, miners take residual"
                ),
            )

        # Hash pays more than net token revenue: keep only contracted AI floor
        ai_floor = min(headroom, max(0.0, min(cfg.ai_min_kw, cfg.ai_max_kw)))
        miner_kw = min(max(0.0, headroom - ai_floor), cfg.miner_max_kw)
        ai_kw = min(cfg.ai_max_kw, ai_floor + max(0.0, headroom - ai_floor - miner_kw))
        return DispatchDecision(
            winner="hash",
            mining_rev_usd_per_kwh=round(hash_usd, 5),
            inference_rev_usd_per_kwh=round(token_usd, 5),
            tokens_per_kwh_basis=round(toks_kwh, 1),
            tokens_per_kwh_measured=measured,
            ai_target_kw=round(ai_kw, 2),
            miner_target_kw=round(miner_kw, 2),
            available_headroom_kw=round(headroom, 2),
            reason=(
                f"Hash (${hash_usd:.3f}/kWh) beats net tokens (${token_usd:.3f}/kWh); "
                "prioritizing miners, batch tier takes residual"
            ),
        )
