"""Tide — open-source power-following batch-inference governor for Mithra.

Tide pairs an OpenAI-Batch-compatible SQLite store-and-forward queue with
Mithra's 1 s headroom signal and merit-order economic dispatcher. Hardware
(81U relay, grid-forming BESS, genset OEM controllers) owns milliseconds;
Bitcoin miners absorb fast transients; Tide drains latency-tolerant batch
inference against the slower island-bus headroom band.
"""

from app.tide.dispatcher import (
    DispatchConfig,
    DispatchDecision,
    MeritOrderDispatcher,
    inference_usd_per_kwh,
    mining_usd_per_kwh,
)
from app.tide.governor import GovernorDecision, HeadroomSignal, TideGovernor
from app.tide.store import BatchFileRecord, BatchItemRecord, BatchJobRecord, TideStore
from app.tide.workers import (
    ColibriWorker,
    InferenceWorker,
    LlamaCppWorker,
    OpenAICompatibleWorker,
    SglangWorker,
    SimulatedInferenceWorker,
    VllmWorker,
    WorkerResult,
    build_worker,
)

__all__ = [
    "BatchFileRecord",
    "BatchItemRecord",
    "BatchJobRecord",
    "ColibriWorker",
    "DispatchConfig",
    "DispatchDecision",
    "GovernorDecision",
    "HeadroomSignal",
    "InferenceWorker",
    "LlamaCppWorker",
    "MeritOrderDispatcher",
    "OpenAICompatibleWorker",
    "SglangWorker",
    "SimulatedInferenceWorker",
    "TideGovernor",
    "TideStore",
    "VllmWorker",
    "WorkerResult",
    "build_worker",
    "inference_usd_per_kwh",
    "mining_usd_per_kwh",
]
