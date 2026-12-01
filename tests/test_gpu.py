"""GPU tier backends — mocked subprocess and Redfish, no hardware."""

import subprocess

import pytest

from app.config import Settings
from app.services.gpu import (
    DcgmGpuTier,
    NvidiaSmiGpuTier,
    RedfishGpuTier,
    SimulatedGpuTier,
    get_gpu_tier,
)

SMI_OUT = "312.50, 700.00, 200.00, 700.00\n298.10, 700.00, 200.00, 700.00\n"


class FakeRun:
    """Records commands and returns canned stdout (or raises)."""

    def __init__(self, out=SMI_OUT):
        """Store the output to return."""
        self.out = out
        self.calls = []

    def __call__(self, cmd):
        """Record ``cmd``; raise if the output is an exception."""
        self.calls.append(cmd)
        if isinstance(self.out, Exception):
            raise self.out
        return self.out


def test_simulated_draw_is_capped_by_limit():
    """Simulated GPUs draw min(demand, limit)."""
    g = SimulatedGpuTier(gpus=8, demand_w=600.0)
    assert g.read().power_kw == pytest.approx(4.8)
    g.set_power_limit_w(300.0)
    r = g.read()
    assert r.power_kw == pytest.approx(2.4)
    assert r.limit_kw == pytest.approx(2.4)


def test_nvidia_smi_query_is_parsed_and_summed():
    """Per-GPU CSV rows sum to tier kW; min/default limits come through."""
    run = FakeRun()
    r = NvidiaSmiGpuTier(run=run).read()
    assert run.calls[0] == [
        "nvidia-smi",
        "--query-gpu=power.draw,power.limit,power.min_limit,power.default_limit",
        "--format=csv,noheader,nounits",
    ]
    assert r.power_kw == pytest.approx(0.6106, abs=1e-3)  # rounded to 1 W
    assert r.limit_kw == pytest.approx(1.4)
    assert r.gpus == 2
    assert (r.min_limit_w, r.default_limit_w) == (200.0, 700.0)


def test_nvidia_smi_mixed_gpus_use_safe_bounds():
    """Cap floor = highest minimum; release ceiling = lowest default."""
    run = FakeRun("100, 400, 150, 400\n100, 700, 200, 700\n")
    r = NvidiaSmiGpuTier(run=run).read()
    assert (r.min_limit_w, r.default_limit_w) == (200.0, 400.0)


def test_nvidia_smi_set_limit_and_command_prefix():
    """-pl gets whole watts; a command prefix (e.g. ssh) is kept in front."""
    run = FakeRun()
    g = NvidiaSmiGpuTier("ssh gpu01 nvidia-smi", run=run)
    g.set_power_limit_w(349.6)
    assert run.calls[-1] == ["ssh", "gpu01", "nvidia-smi", "-pl", "350"]


def test_nvidia_smi_failures_read_as_stale_or_last_good():
    """Errors and [N/A] output never raise; they return a stale reading."""
    run = FakeRun(subprocess.CalledProcessError(9, "nvidia-smi"))
    g = NvidiaSmiGpuTier(run=run)
    assert g.read().timestamp.year == 1970
    run.out = "[N/A], 700.00, 200.00, 700.00\n"
    assert g.read().timestamp.year == 1970
    run.out = SMI_OUT
    good = g.read()
    run.out = subprocess.TimeoutExpired("nvidia-smi", 10)
    assert g.read().timestamp == good.timestamp


def test_nvidia_smi_set_failure_raises():
    """A failed -pl (e.g. not root) raises so the caller can refuse or hold."""
    g = NvidiaSmiGpuTier(run=FakeRun(subprocess.CalledProcessError(4, "nvidia-smi")))
    with pytest.raises(subprocess.CalledProcessError):
        g.set_power_limit_w(300.0)


def _power(watts, limit=None):
    ctl = {"PowerConsumedWatts": watts}
    if limit is not None:
        ctl["PowerLimit"] = {"LimitInWatts": limit}
    return {"PowerControl": [ctl]}


def test_redfish_sums_chassis_power_and_limits():
    """Consumed watts sum over chassis; limits only if every chassis has one."""
    pages = {
        "https://bmc/redfish/v1/Chassis/1/Power": _power(5200, 10000),
        "https://bmc/redfish/v1/Chassis/2/Power": _power(4800, 10000),
    }
    g = RedfishGpuTier("https://bmc/", ["1", "2"], get_json=pages.__getitem__)
    r = g.read()
    assert r.power_kw == pytest.approx(10.0)
    assert r.limit_kw == pytest.approx(20.0)
    pages["https://bmc/redfish/v1/Chassis/2/Power"] = _power(4800)
    assert g.read().limit_kw is None


def test_redfish_errors_and_capping():
    """Bad payload reads as stale; set_power_limit_w PATCHes chassis LimitInWatts."""
    g_bad = RedfishGpuTier("https://bmc", ["1"], get_json=lambda url: {"PowerControl": []})
    assert g_bad.read().timestamp.year == 1970

    patches: list[tuple[str, dict]] = []
    pages = {
        "https://bmc/redfish/v1/Chassis/1/Power": _power(5200, 10000),
        "https://bmc/redfish/v1/Chassis/2/Power": _power(4800, 10000),
    }

    def fake_patch(url: str, payload: dict) -> dict:
        patches.append((url, payload))
        return {}

    g = RedfishGpuTier(
        "https://bmc/",
        ["1", "2"],
        get_json=pages.__getitem__,
        patch_json=fake_patch,
        gpus_per_chassis=8,
        chassis_base_w=600.0,
        min_limit_w=200.0,
        default_limit_w=700.0,
    )
    r = g.read()
    assert r.gpus == 16
    assert (r.min_limit_w, r.default_limit_w) == (200.0, 700.0)

    g.set_power_limit_w(350.0)
    # 600 W chassis base + 8 GPUs * 350 W = 3400 W per chassis.
    expected_body = {
        "PowerControl": [{"PowerLimit": {"LimitInWatts": 3400, "LimitException": "NoAction"}}]
    }
    assert patches == [
        ("https://bmc/redfish/v1/Chassis/1/Power", expected_body),
        ("https://bmc/redfish/v1/Chassis/2/Power", expected_body),
    ]

    # A failing PATCH propagates so the controller refuses/holds the cap.
    def failing_patch(_url: str, _payload: dict) -> dict:
        raise OSError("BMC unreachable")

    g_err = RedfishGpuTier("https://bmc", ["1"], get_json=pages.__getitem__,
                           patch_json=failing_patch)
    with pytest.raises(OSError):
        g_err.set_power_limit_w(300.0)


DCGM_HOST1 = """
# HELP DCGM_FI_DEV_POWER_USAGE Power draw (in W).
DCGM_FI_DEV_POWER_USAGE{gpu="0",UUID="GPU-1",Hostname="gpu01"} 310.5
DCGM_FI_DEV_POWER_USAGE{gpu="1",UUID="GPU-2",Hostname="gpu01"} 289.5
DCGM_FI_DEV_ENFORCED_POWER_LIMIT{gpu="0",UUID="GPU-1"} 700.0
DCGM_FI_DEV_ENFORCED_POWER_LIMIT{gpu="1",UUID="GPU-2"} 700.0
DCGM_FI_DEV_POWER_MGMT_LIMIT_MIN{gpu="0",UUID="GPU-1"} 200.0
DCGM_FI_DEV_POWER_MGMT_LIMIT_MIN{gpu="1",UUID="GPU-2"} 200.0
DCGM_FI_DEV_POWER_MGMT_LIMIT_MAX{gpu="0",UUID="GPU-1"} 700.0
DCGM_FI_DEV_POWER_MGMT_LIMIT_MAX{gpu="1",UUID="GPU-2"} 700.0
"""

DCGM_HOST2 = """
DCGM_FI_DEV_POWER_USAGE{gpu="0",UUID="GPU-3",Hostname="gpu02"} 400.0
DCGM_FI_DEV_POWER_MGMT_LIMIT{gpu="0",UUID="GPU-3"} 650.0
DCGM_FI_DEV_POWER_MGMT_LIMIT_MIN{gpu="0",UUID="GPU-3"} 220.0
DCGM_FI_DEV_POWER_MGMT_LIMIT_MAX{gpu="0",UUID="GPU-3"} 650.0
"""


def test_dcgm_aggregates_multi_host_metrics_and_sets_caps():
    """DcgmGpuTier sums Prometheus /metrics across hosts and runs dcgmi config --set -P."""
    pages = {
        "http://gpu01:9400/metrics": DCGM_HOST1,
        "http://gpu02:9400/metrics": DCGM_HOST2,
    }
    run = FakeRun("")
    g = DcgmGpuTier(
        list(pages),
        hosts=["gpu01:5555", "gpu02:5555"],
        get_text=pages.__getitem__,
        run=run,
    )
    r = g.read()
    assert r.gpus == 3
    assert r.power_kw == pytest.approx(1.0)  # 310.5 + 289.5 + 400.0 W
    assert r.limit_kw == pytest.approx(2.05)  # 700 + 700 + 650 W
    assert (r.min_limit_w, r.default_limit_w) == (220.0, 650.0)

    g.set_power_limit_w(349.6)
    assert run.calls == [
        ["dcgmi", "config", "--host", "gpu01:5555", "--set", "-P", "350"],
        ["dcgmi", "config", "--host", "gpu02:5555", "--set", "-P", "350"],
    ]


def test_dcgm_failures_read_as_stale_and_missing_hosts_refuses_cap():
    """HTTP or parse errors return stale/last-good; missing DCGM hosts raises on cap."""
    state = {"text": ""}

    def fetch(_url: str) -> str:
        if state["text"] == "ERR":
            raise OSError("connection refused")
        return state["text"]

    g = DcgmGpuTier(["http://gpu01:9400/metrics"], hosts=[], get_text=fetch)
    assert g.read().timestamp.year == 1970

    state["text"] = DCGM_HOST1
    good = g.read()
    assert good.gpus == 2
    assert good.power_kw == pytest.approx(0.6)

    state["text"] = "ERR"
    assert g.read().timestamp == good.timestamp

    with pytest.raises(ValueError):
        g.set_power_limit_w(300.0)


def test_get_gpu_tier_backends():
    """GPU_BACKEND selects the backend; default is none."""
    assert get_gpu_tier(Settings()) is None
    assert isinstance(get_gpu_tier(Settings(gpu_backend="SIMULATED")), SimulatedGpuTier)
    smi = get_gpu_tier(Settings(gpu_backend="NVIDIA_SMI", gpu_smi_command="sudo nvidia-smi"))
    assert isinstance(smi, NvidiaSmiGpuTier) and smi.command == ["sudo", "nvidia-smi"]
    dcgm = get_gpu_tier(
        Settings(
            gpu_backend="DCGM",
            gpu_dcgm_exporter_urls="http://gpu01:9400/metrics, http://gpu02:9400/metrics",
            gpu_dcgm_hosts="gpu01:5555, gpu02:5555",
        )
    )
    assert isinstance(dcgm, DcgmGpuTier)
    assert dcgm.exporter_urls == ["http://gpu01:9400/metrics", "http://gpu02:9400/metrics"]
    assert dcgm.hosts == ["gpu01:5555", "gpu02:5555"]
    rf = get_gpu_tier(
        Settings(gpu_backend="REDFISH", gpu_redfish_url="https://b", gpu_redfish_chassis="a, b")
    )
    assert isinstance(rf, RedfishGpuTier) and rf.chassis == ["a", "b"]
