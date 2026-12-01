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
  * `DcgmGpuTier` — multi-host NVIDIA DCGM Exporter (/metrics) + ``dcgmi config``
    capping (preferred over ``nvidia-smi`` for cluster deployments).
  * `NvidiaSmiGpuTier` — `nvidia-smi` on one host (or through a command
    prefix such as ``ssh gpu01 nvidia-smi``). Setting a limit needs root.
  * `RedfishGpuTier` — BMC chassis power read and PATCH power capping over Redfish.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import shlex
import subprocess
import urllib.request
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Callable, Optional

from app.models import GpuTierReading

_EPOCH = datetime.fromtimestamp(0, timezone.utc)

# Matches Prometheus exposition lines emitted by NVIDIA dcgm-exporter, e.g.:
#   DCGM_FI_DEV_POWER_USAGE{gpu="0",UUID="GPU-abc"} 312.5
_PROM_LINE_RE = re.compile(
    r"^(DCGM_FI_DEV_[A-Z0-9_]+)\{([^}]*)\}\s+([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)$"
)
_GPU_LABEL_RE = re.compile(r'(?:^|,)\s*(?:gpu|UUID)="([^"]+)"')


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


def _http_get_text(url: str) -> str:  # pragma: no cover
    """GET a plain-text HTTP endpoint (e.g. DCGM Exporter /metrics)."""
    req = urllib.request.Request(url, headers={"Accept": "text/plain"})
    with urllib.request.urlopen(req, timeout=2) as resp:
        return resp.read().decode("utf-8", "replace")


class DcgmGpuTier(GpuTierInterface):
    """Multi-host NVIDIA GPU tier via DCGM Exporter + ``dcgmi config``.

    Reads per-GPU draw and power limits from one or more DCGM Exporter
    Prometheus ``/metrics`` endpoints (``DCGM_FI_DEV_POWER_USAGE``,
    ``DCGM_FI_DEV_ENFORCED_POWER_LIMIT`` / ``DCGM_FI_DEV_POWER_MGMT_LIMIT``,
    ``DCGM_FI_DEV_POWER_MGMT_LIMIT_MIN``, ``DCGM_FI_DEV_POWER_MGMT_LIMIT_MAX``).
    Sets per-GPU limits across all configured DCGM hostengines via
    ``dcgmi config --host <host> --set -P <W>``.

    On a failed read the last good reading is returned with its original
    timestamp (stale), so the controller falls back to the static reserve.
    """

    def __init__(
        self,
        exporter_urls: list[str],
        hosts: Optional[list[str]] = None,
        *,
        dcgmi_command: str = "dcgmi",
        min_limit_w: float = 200.0,
        default_limit_w: float = 700.0,
        get_text: Optional[Callable[[str], str]] = None,
        run: Callable[[list[str]], str] = _run,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        """Store exporter URLs, DCGM hostengine targets, and injectable I/O."""
        self.exporter_urls = [u.strip() for u in exporter_urls if u.strip()]
        self.hosts = [h.strip() for h in (hosts or []) if h.strip()]
        self.dcgmi_command = shlex.split(dcgmi_command)
        self.min_limit_w = float(min_limit_w)
        self.default_limit_w = float(default_limit_w)
        self._get_text = get_text or _http_get_text
        self._run = run
        self._logger = logger or logging.getLogger(__name__)
        self._last_good: Optional[GpuTierReading] = None

    @staticmethod
    def _parse_exporter(text: str) -> dict[str, dict[str, float]]:
        """Parse DCGM Exporter Prometheus text into ``{gpu_key: {metric: val}}``."""
        per_gpu: dict[str, dict[str, float]] = {}
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            match = _PROM_LINE_RE.match(line)
            if not match:
                continue
            metric, labels, val_str = match.groups()
            gpu_match = _GPU_LABEL_RE.search(labels)
            if not gpu_match:
                continue
            gpu_key = gpu_match.group(1)
            per_gpu.setdefault(gpu_key, {})[metric] = float(val_str)
        return per_gpu

    def read(self) -> GpuTierReading:
        """Aggregate power and enforced limits across all DCGM exporters."""
        try:
            if not self.exporter_urls:
                raise ValueError("No DCGM exporter URLs configured")
            power_vals: list[float] = []
            limit_vals: list[Optional[float]] = []
            min_vals: list[float] = []
            max_vals: list[float] = []
            for url in self.exporter_urls:
                parsed = self._parse_exporter(self._get_text(url))
                if not parsed:
                    raise ValueError(f"No DCGM GPU metrics found at {url}")
                for metrics in parsed.values():
                    if "DCGM_FI_DEV_POWER_USAGE" not in metrics:
                        raise ValueError(f"Missing DCGM_FI_DEV_POWER_USAGE at {url}")
                    power_vals.append(metrics["DCGM_FI_DEV_POWER_USAGE"])
                    lim = metrics.get("DCGM_FI_DEV_ENFORCED_POWER_LIMIT")
                    if lim is None:
                        lim = metrics.get("DCGM_FI_DEV_POWER_MGMT_LIMIT")
                    limit_vals.append(lim)
                    if "DCGM_FI_DEV_POWER_MGMT_LIMIT_MIN" in metrics:
                        min_vals.append(metrics["DCGM_FI_DEV_POWER_MGMT_LIMIT_MIN"])
                    if "DCGM_FI_DEV_POWER_MGMT_LIMIT_MAX" in metrics:
                        max_vals.append(metrics["DCGM_FI_DEV_POWER_MGMT_LIMIT_MAX"])

            limit_kw = (
                round(sum(limit_vals) / 1000.0, 3)  # type: ignore[arg-type]
                if limit_vals and all(v is not None for v in limit_vals)
                else None
            )
            min_w = max(min_vals) if len(min_vals) == len(power_vals) else self.min_limit_w
            def_w = min(max_vals) if len(max_vals) == len(power_vals) else self.default_limit_w
            self._last_good = GpuTierReading(
                power_kw=round(sum(power_vals) / 1000.0, 3),
                limit_kw=limit_kw,
                gpus=len(power_vals),
                min_limit_w=min_w,
                default_limit_w=def_w,
            )
            return self._last_good
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self._logger.error("DCGM read failed: %s", exc)
        if self._last_good is not None:
            return self._last_good
        return GpuTierReading(timestamp=_EPOCH, power_kw=0.0)

    def set_power_limit_w(self, watts: float) -> None:
        """Apply ``watts`` across every DCGM hostengine via ``dcgmi config --set -P``."""
        if not self.hosts:
            raise ValueError("No DCGM hostengine targets configured (GPU_DCGM_HOSTS)")
        target_w = str(int(round(watts)))
        for host in self.hosts:
            self._run(self.dcgmi_command + ["config", "--host", host, "--set", "-P", target_w])


def _https_get_json(url: str, user: str, password: str) -> dict:  # pragma: no cover
    """GET a Redfish resource with basic auth (TLS verified by default)."""
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    if user:
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        req.add_header("Authorization", f"Basic {token}")
    with urllib.request.urlopen(req, timeout=2) as resp:
        return json.load(resp)


def _https_patch_json(
    url: str, payload: dict, user: str, password: str
) -> dict:  # pragma: no cover
    """PATCH a Redfish resource with a JSON body and basic auth."""
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="PATCH",
        headers={"Accept": "application/json", "Content-Type": "application/json"},
    )
    if user:
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        req.add_header("Authorization", f"Basic {token}")
    with urllib.request.urlopen(req, timeout=2) as resp:
        raw = resp.read()
        return json.loads(raw.decode("utf-8")) if raw else {}


class RedfishGpuTier(GpuTierInterface):
    """Server power read and BMC power capping over Redfish (untested on hardware).

    Reads ``/redfish/v1/Chassis/{id}/Power`` -> ``PowerControl[0].PowerConsumedWatts``
    and ``PowerControl[0].PowerLimit.LimitInWatts`` (DMTF Power schema).
    Applies pre-job caps via ``PATCH /redfish/v1/Chassis/{id}/Power`` setting
    ``PowerControl[0].PowerLimit.LimitInWatts`` to
    ``chassis_base_w + gpus_per_chassis * watts``.
    """

    def __init__(
        self,
        base_url: str,
        chassis: list[str],
        *,
        get_json: Optional[Callable[[str], dict]] = None,
        patch_json: Optional[Callable[[str, dict], dict]] = None,
        user: str = "",
        password: str = "",
        gpus_per_chassis: int = 8,
        chassis_base_w: float = 0.0,
        min_limit_w: Optional[float] = None,
        default_limit_w: Optional[float] = None,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        """Store BMC URL, chassis ids, cap-mapping params, and injectable HTTP."""
        self.base_url = base_url.rstrip("/")
        self.chassis = chassis
        self.gpus_per_chassis = gpus_per_chassis
        self.chassis_base_w = chassis_base_w
        self.min_limit_w = min_limit_w
        self.default_limit_w = default_limit_w
        self._get = get_json or (lambda url: _https_get_json(url, user, password))
        self._patch = patch_json or (
            lambda url, payload: _https_patch_json(url, payload, user, password)
        )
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
            gpus = len(self.chassis) * self.gpus_per_chassis if self.gpus_per_chassis > 0 else 0
            self._last_good = GpuTierReading(
                power_kw=round(watts / 1000.0, 3),
                limit_kw=limit_kw,
                gpus=gpus,
                min_limit_w=self.min_limit_w,
                default_limit_w=self.default_limit_w,
            )
            return self._last_good
        except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
            self._logger.error("Redfish read failed: %s", exc)
        if self._last_good is not None:
            return self._last_good
        return GpuTierReading(timestamp=_EPOCH, power_kw=0.0)

    def set_power_limit_w(self, watts: float) -> None:
        """PATCH chassis ``LimitInWatts`` across all configured BMCs."""
        if not self.chassis or self.gpus_per_chassis <= 0:
            raise ValueError("Redfish capping requires chassis ids and gpus_per_chassis > 0")
        chassis_watts = int(round(self.chassis_base_w + self.gpus_per_chassis * watts))
        payload = {
            "PowerControl": [
                {"PowerLimit": {"LimitInWatts": chassis_watts, "LimitException": "NoAction"}}
            ]
        }
        for cid in self.chassis:
            self._patch(f"{self.base_url}/redfish/v1/Chassis/{cid}/Power", payload)


def get_gpu_tier(settings) -> Optional[GpuTierInterface]:
    """Return the configured GPU tier source, or None."""
    if settings.gpu_backend == "SIMULATED":
        return SimulatedGpuTier()
    if settings.gpu_backend == "NVIDIA_SMI":
        return NvidiaSmiGpuTier(settings.gpu_smi_command)
    if settings.gpu_backend == "DCGM":
        urls = [u.strip() for u in settings.gpu_dcgm_exporter_urls.split(",") if u.strip()]
        hosts = [h.strip() for h in settings.gpu_dcgm_hosts.split(",") if h.strip()]
        return DcgmGpuTier(
            urls,
            hosts,
            dcgmi_command=settings.gpu_dcgm_command,
            min_limit_w=settings.gpu_dcgm_min_limit_w,
            default_limit_w=settings.gpu_dcgm_default_limit_w,
        )
    if settings.gpu_backend == "REDFISH":
        chassis = [c.strip() for c in settings.gpu_redfish_chassis.split(",") if c.strip()]
        return RedfishGpuTier(
            settings.gpu_redfish_url,
            chassis,
            user=settings.gpu_redfish_user,
            password=settings.gpu_redfish_password,
            gpus_per_chassis=settings.gpu_redfish_gpus_per_chassis,
            chassis_base_w=settings.gpu_redfish_chassis_base_w,
            min_limit_w=settings.gpu_redfish_min_limit_w,
            default_limit_w=settings.gpu_redfish_default_limit_w,
        )
    return None
