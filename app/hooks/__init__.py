"""Scheduler pre-job cap hooks (Kubernetes and Slurm)."""

from app.hooks.precap import (
    HookResult,
    PrecapHookError,
    request_precap,
    run_k8s_init_hook,
    run_slurm_prolog,
    wait_for_cap_release,
)

__all__ = [
    "HookResult",
    "PrecapHookError",
    "request_precap",
    "run_k8s_init_hook",
    "run_slurm_prolog",
    "wait_for_cap_release",
]
