"""Priority AI (GPU) tier: read power, set power caps.

The "target" policy reserves engine capacity for the AI tier. With a reading
here it reserves what the tier can actually draw (measured kW, never less than
the enforced power limits) instead of the static RESERVED_PRIORITY_KW, and it
can pre-cap the GPUs before a known load step and release the cap in bounded
steps (see `Controller.precap_gpus`).

**Power caps are not protection.** A cap is set through a driver call that
takes hundreds of milliseconds to seconds and is enforced by the GPU as an
average; it cannot stop the bus collapsing after a genset trip (0.32 s in the
island-bus model). Protection is the 81U relay on the miner feeder and the
grid-forming battery. The controller never caps GPUs in response to a fault,
an under-frequency event or a trip; it only pre-caps on request and releases.

Backends:
  * `SimulatedGpuTier` — in-process fake.
  * `NvidiaSmiGpuTier` — `nvidia-smi` on one host (or through a command
    prefix such as ``ssh gpu01 nvidia-smi``). Setting a limit needs root.
  * `RedfishGpuTier` — BMC chassis power over Redfish. Read-only stub.
"""

from __future__ import annotations

import base64
import json
import logging
import shlex
import subprocess
import urllib.request
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Callable, Optional

from app.models import GpuTierReading

_EPOCH = datetime.fromtimestamp(0, timezone.utc)


class GpuTierInterface(ABC):
    """Abstract GPU tier: a power reading and a per-GPU power limit."""

    @abstractmethod
    def read(self) -> GpuTierReading:
        """Return the latest tier reading."""
        raise NotImplementedError

    @abstractmethod
    def set_power_limit_w(self, watts: float) -> None:
        """Set every GPU's power limit to ``watts``. Raise on failure."""
        raise NotImplementedError


class SimulatedGpuTier(GpuTierInterface):
    """In-process fake: ``gpus`` GPUs each drawing min(demand, limit)."""

    def __init__(
        self,
        gpus: int = 8,
        demand_w: float = 300.0,
        min_limit_w: float = 200.0,
        default_limit_w: float = 700.0,
    ) -> None:
        """Start at the default limit with the given per-GPU demand."""
        self.gpus = gpus
        self.demand_w = demand_w
        self.min_limit_w = min_limit_w
        self.default_limit_w = default_limit_w
        self.limit_w = default_limit_w

    def read(self) -> GpuTierReading:
        """Return draw and limits for the simulated GPUs."""
        draw = min(self.demand_w, self.limit_w)
        return GpuTierReading(
            power_kw=round(self.gpus * draw / 1000.0, 3),
            limit_kw=round(self.gpus * self.limit_w / 1000.0, 3),
            gpus=self.gpus,
            min_limit_w=self.min_limit_w,
            default_limit_w=self.default_limit_w,
        )

    def set_power_limit_w(self, watts: float) -> None:
        """Set the simulated per-GPU limit."""
        self.limit_w = watts


def _run(cmd: list[str]) -> str:
    """Run a command and return stdout; raise on non-zero exit or timeout."""
    return subprocess.run(
        cmd, capture_output=True, text=True, check=True, timeout=2
    ).stdout


class NvidiaSmiGpuTier(GpuTierInterface):
    """GPU power via ``nvidia-smi``.

    Read:  ``nvidia-smi --query-gpu=power.draw,power.limit,power.min_limit,
    power.default_limit --format=csv,noheader,nounits`` (one line per GPU, W).
    min_limit bounds a cap; default_limit is what a release goes back to.
    Set:   ``nvidia-smi -pl <W>`` (all GPUs; needs root; lasts until reboot or
    driver reload unless re-applied).

    On a failed read the last good reading is returned with its original
    timestamp (stale), so the controller falls back to the static reserve.
    """

    QUERY = "power.draw,power.limit,power.min_limit,power.default_limit"

    def __init__(
        self,
        command: str = "nvidia-smi",
        *,
        run: Callable[[list[str]], str] = _run,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        """Store the command prefix and an injectable runner."""
        self.command = shlex.split(command)
        self._run = run
        self._logger = logger or logging.getLogger(__name__)
        self._last_good: Optional[GpuTierReading] = None

    def _parse(self, out: str) -> GpuTierReading:
        """Parse the CSV query output into a summed tier reading."""
        rows = [[float(v) for v in line.split(",")] for line in out.splitlines() if line.strip()]
        if not rows or any(len(r) != 4 for r in rows):
            raise ValueError(f"Unexpected nvidia-smi output: {out!r}")
        return GpuTierReading(
            power_kw=round(sum(r[0] for r in rows) / 1000.0, 3),
            limit_kw=round(sum(r[1] for r in rows) / 1000.0, 3),
            gpus=len(rows),
            # Heterogeneous GPUs: the cap must be settable on all of them and
            # the release must not exceed any one's default.
            min_limit_w=max(r[2] for r in rows),
            default_limit_w=min(r[3] for r in rows),
        )

    def read(self) -> GpuTierReading:
        """Query draw and limits; return the last good reading on failure."""
        cmd = self.command + [f"--query-gpu={self.QUERY}", "--format=csv,noheader,nounits"]
        try:
            self._last_good = self._parse(self._run(cmd))
            return self._last_good
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            # "[N/A]" fields (unsupported GPU) also land here via float().
            self._logger.error("nvidia-smi read failed: %s", exc)
        if self._last_good is not None:
            return self._last_good
        return GpuTierReading(timestamp=_EPOCH, power_kw=0.0)

    def set_power_limit_w(self, watts: float) -> None:
        """Apply ``watts`` to every GPU with ``nvidia-smi -pl``."""
        self._run(self.command + ["-pl", str(int(round(watts)))])


def _https_get_json(url: str, user: str, password: str) -> dict:  # pragma: no cover
    """GET a Redfish resource with basic auth (TLS verified by default)."""
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    if user:
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        req.add_header("Authorization", f"Basic {token}")
    with urllib.request.urlopen(req, timeout=2) as resp:
        return json.load(resp)


class RedfishGpuTier(GpuTierInterface):
    """Server power from BMCs over Redfish (stub: read-only, untested on hardware).

    Reads ``/redfish/v1/Chassis/{id}/Power`` -> ``PowerControl[0].PowerConsumedWatts``
    and, if present, ``PowerControl[0].PowerLimit.LimitInWatts`` (DMTF Power
    schema). Newer BMCs move this to ``PowerSubsystem`` / ``EnvironmentMetrics``;
    verify per vendor. This is whole-server power (CPUs, fans, NICs included),
    so set AUX_PRIORITY_KW to exclude it. Capping is not implemented: BMC power
    limits act on the whole server, slowly, and differ by vendor.
    """

    def __init__(
        self,
        base_url: str,
        chassis: list[str],
        *,
        get_json: Optional[Callable[[str], dict]] = None,
        user: str = "",
        password: str = "",
        logger: Optional[logging.Logger] = None,
    ) -> None:
        """Store the BMC URL, chassis ids and an injectable JSON getter."""
        self.base_url = base_url.rstrip("/")
        self.chassis = chassis
        self._get = get_json or (lambda url: _https_get_json(url, user, password))
        self._logger = logger or logging.getLogger(__name__)
        self._last_good: Optional[GpuTierReading] = None

    def read(self) -> GpuTierReading:
        """Sum consumed watts (and limits, if every chassis reports one)."""
        try:
            watts, limits = 0.0, []
            for cid in self.chassis:
                ctl = self._get(f"{self.base_url}/redfish/v1/Chassis/{cid}/Power")[
                    "PowerControl"
                ][0]
                watts += float(ctl["PowerConsumedWatts"])
                limits.append((ctl.get("PowerLimit") or {}).get("LimitInWatts"))
            limit_kw = None
            if limits and all(v is not None for v in limits):
                limit_kw = round(sum(limits) / 1000.0, 3)
            self._last_good = GpuTierReading(power_kw=round(watts / 1000.0, 3), limit_kw=limit_kw)
            return self._last_good
        except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
            self._logger.error("Redfish read failed: %s", exc)
        if self._last_good is not None:
            return self._last_good
        return GpuTierReading(timestamp=_EPOCH, power_kw=0.0)

    def set_power_limit_w(self, watts: float) -> None:
        """Not implemented for Redfish (see class docstring)."""
        raise NotImplementedError("Redfish GPU capping is not implemented")


def get_gpu_tier(settings) -> Optional[GpuTierInterface]:
    """Return the configured GPU tier source, or None."""
    if settings.gpu_backend == "SIMULATED":
        return SimulatedGpuTier()
    if settings.gpu_backend == "NVIDIA_SMI":
        return NvidiaSmiGpuTier(settings.gpu_smi_command)
    if settings.gpu_backend == "REDFISH":
        chassis = [c.strip() for c in settings.gpu_redfish_chassis.split(",") if c.strip()]
        return RedfishGpuTier(
            settings.gpu_redfish_url,
            chassis,
            user=settings.gpu_redfish_user,
            password=settings.gpu_redfish_password,
        )
    return None
