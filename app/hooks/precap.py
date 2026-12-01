"""Pre-job GPU power-cap hooks for Slurm prologs and Kubernetes initContainers.

Calls Mithra's supervisory ``POST /api/gpu/precap`` endpoint *before* a GPU
training job starts so the controller can hold the tier at a safe initial cap,
shed interruptible miners if needed, and release the cap in bounded steps
(<= GPU_RELEASE_STEP_KW per tick).

**Supervisory load shaping only — never protection.** Hardware protection
(genset controllers, 81U relay, grid-forming BESS) handles sub-second faults.

Pure Python standard library only so the hook can run inside minimal Slurm
nodes or Kubernetes initContainers with zero extra packages.
"""

from __future__ import annotations

import argparse
import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable, Mapping, Optional


class PrecapHookError(RuntimeError):
    """Raised when Mithra rejects or cannot apply a pre-job GPU cap."""


@dataclass(frozen=True)
class HookResult:
    """Outcome of a Slurm or Kubernetes pre-cap hook invocation."""

    scheduler: str
    applied: bool
    cap_w: Optional[float]
    skipped_reason: Optional[str] = None
    job_ref: str = ""


JsonTransport = Callable[[str, str, Optional[dict], float], tuple[int, dict]]


def _urllib_transport(
    method: str,
    url: str,
    payload: Optional[dict],
    timeout_s: float,
    headers: Optional[dict[str, str]] = None,
) -> tuple[int, dict]:  # pragma: no cover
    """Perform an HTTP JSON request using Python's stdlib urllib."""
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = {"Accept": "application/json"}
    if data is not None:
        req_headers["Content-Type"] = "application/json"
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, method=method, headers=req_headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            body = json.loads(raw) if raw else {}
        except ValueError:
            body = {"detail": raw}
        return exc.code, body
    except OSError as exc:
        raise PrecapHookError(f"Cannot reach Mithra controller at {url}: {exc}") from exc


def _call_transport(
    transport: JsonTransport,
    method: str,
    url: str,
    payload: Optional[dict],
    timeout_s: float,
    token: Optional[str],
) -> tuple[int, dict]:
    """Invoke ``transport``, passing Bearer auth headers when supported."""
    headers = {"Authorization": f"Bearer {token}"} if token else None
    try:
        return transport(method, url, payload, timeout_s, headers)  # type: ignore[call-arg]
    except TypeError:
        return transport(method, url, payload, timeout_s)


def request_precap(
    controller_url: str,
    *,
    cap_w: Optional[float] = None,
    token: Optional[str] = None,
    timeout_s: float = 5.0,
    transport: JsonTransport = _urllib_transport,
) -> float:
    """Call ``POST /api/gpu/precap`` and return the enforced per-GPU cap (W)."""
    url = f"{controller_url.rstrip('/')}/api/gpu/precap"
    body: dict = {} if cap_w is None else {"capW": float(cap_w)}
    status, data = _call_transport(transport, "POST", url, body, timeout_s, token)
    if status != 200 or "capW" not in data:
        detail = data.get("detail", f"HTTP {status}")
        raise PrecapHookError(f"Pre-cap refused by {url}: {detail}")
    return float(data["capW"])


def wait_for_cap_release(
    controller_url: str,
    *,
    token: Optional[str] = None,
    poll_interval_s: float = 1.0,
    timeout_s: float = 120.0,
    transport: JsonTransport = _urllib_transport,
    sleep: Callable[[float], None] = time.sleep,
) -> list[Optional[float]]:
    """Poll ``GET /api/gpu`` until ``precapW`` clears to None; return observed caps."""
    url = f"{controller_url.rstrip('/')}/api/gpu"
    observed: list[Optional[float]] = []
    elapsed = 0.0
    while elapsed <= timeout_s:
        status, data = _call_transport(transport, "GET", url, None, 5.0, token)
        if status != 200:
            raise PrecapHookError(f"GET {url} failed with HTTP {status}")
        cap = data.get("precapW")
        observed.append(None if cap is None else float(cap))
        if cap is None:
            return observed
        sleep(poll_interval_s)
        elapsed += poll_interval_s
    raise PrecapHookError(f"GPU pre-cap did not release within {timeout_s:.1f} s")


def _parse_optional_cap(env: Mapping[str, str]) -> Optional[float]:
    raw = env.get("MITHRA_PRECAP_W", "").strip()
    return float(raw) if raw else None


def _is_truthy(val: str) -> bool:
    return val.strip().lower() in ("1", "true", "yes", "on")


def run_slurm_prolog(
    env: Optional[Mapping[str, str]] = None,
    *,
    controller_url: Optional[str] = None,
    cap_w: Optional[float] = None,
    timeout_s: float = 5.0,
    transport: JsonTransport = _urllib_transport,
) -> HookResult:
    """Slurm ``Prolog=`` hook: pre-cap GPUs before a GPU Slurm job starts.

    Skips cleanly for CPU-only Slurm jobs (when neither ``SLURM_JOB_GPUS`` nor
    ``SLURM_GPUS_ON_NODE`` indicates allocated GPUs).
    """
    e = os.environ if env is None else env
    job_id = e.get("SLURM_JOB_ID", "unknown")
    gpu_alloc = (e.get("SLURM_JOB_GPUS") or e.get("SLURM_GPUS_ON_NODE") or "").strip()
    if not gpu_alloc or gpu_alloc == "0":
        return HookResult(
            scheduler="slurm",
            applied=False,
            cap_w=None,
            skipped_reason="no GPUs allocated to Slurm job",
            job_ref=f"slurm:{job_id}",
        )

    url = (controller_url or e.get("MITHRA_CONTROLLER_URL", "")).strip()
    if not url:
        raise PrecapHookError("MITHRA_CONTROLLER_URL is required for Slurm pre-cap hook")
    req_cap = cap_w if cap_w is not None else _parse_optional_cap(e)
    token = (e.get("MITHRA_API_TOKEN") or "").strip() or None
    try:
        applied_w = request_precap(
            url, cap_w=req_cap, token=token, timeout_s=timeout_s, transport=transport
        )
        return HookResult(
            scheduler="slurm",
            applied=True,
            cap_w=applied_w,
            job_ref=f"slurm:{job_id}",
        )
    except PrecapHookError as exc:
        if _is_truthy(e.get("MITHRA_FAIL_OPEN", "")):
            return HookResult(
                scheduler="slurm",
                applied=False,
                cap_w=None,
                skipped_reason=f"fail-open: {exc}",
                job_ref=f"slurm:{job_id}",
            )
        raise


def run_k8s_init_hook(
    env: Optional[Mapping[str, str]] = None,
    *,
    controller_url: Optional[str] = None,
    cap_w: Optional[float] = None,
    timeout_s: float = 5.0,
    transport: JsonTransport = _urllib_transport,
) -> HookResult:
    """Kubernetes ``initContainer`` hook: pre-cap GPUs before training pod launch."""
    e = os.environ if env is None else env
    ns = e.get("K8S_NAMESPACE", "default")
    pod = e.get("K8S_POD_NAME", "unknown")
    url = (controller_url or e.get("MITHRA_CONTROLLER_URL", "")).strip()
    if not url:
        raise PrecapHookError("MITHRA_CONTROLLER_URL is required for Kubernetes pre-cap hook")
    req_cap = cap_w if cap_w is not None else _parse_optional_cap(e)
    token = (e.get("MITHRA_API_TOKEN") or "").strip() or None
    applied_w = request_precap(
        url, cap_w=req_cap, token=token, timeout_s=timeout_s, transport=transport
    )
    return HookResult(
        scheduler="kubernetes",
        applied=True,
        cap_w=applied_w,
        job_ref=f"k8s:{ns}/{pod}",
    )


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for scheduler pre-cap hooks."""
    parser = argparse.ArgumentParser(
        description="Mithra pre-job GPU cap hook for Slurm prologs and Kubernetes initContainers."
    )
    parser.add_argument("--mode", choices=("slurm", "k8s"), required=True)
    parser.add_argument(
        "--url", default=None, help="Mithra controller URL (or MITHRA_CONTROLLER_URL)"
    )
    parser.add_argument("--cap-w", type=float, default=None, help="Optional per-GPU cap in watts")
    parser.add_argument("--timeout", type=float, default=5.0, help="HTTP timeout in seconds")
    parser.add_argument(
        "--wait",
        action="store_true",
        help="Wait and print stepped release progression until cap clears.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for Slurm and Kubernetes pre-job cap hooks."""
    args = build_parser().parse_args(argv)
    if args.mode == "slurm":
        res = run_slurm_prolog(controller_url=args.url, cap_w=args.cap_w, timeout_s=args.timeout)
    else:
        res = run_k8s_init_hook(controller_url=args.url, cap_w=args.cap_w, timeout_s=args.timeout)

    if res.applied:
        print(f"[mithra-precap] {res.job_ref}: GPU tier pre-capped at {res.cap_w:.0f} W/GPU")
        if args.wait:
            url = args.url or os.environ.get("MITHRA_CONTROLLER_URL", "")
            steps = wait_for_cap_release(url)
            print(f"[mithra-precap] release steps observed: {steps}")
    else:
        print(f"[mithra-precap] {res.job_ref}: skipped ({res.skipped_reason})")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
