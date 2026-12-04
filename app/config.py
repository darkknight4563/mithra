"""Application configuration loaded from environment / .env via pydantic-settings."""

from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings. Values can be overridden via environment or a .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Mithra — Flare Control System"
    version: str = "0.1.0"

    # Server
    host: str = "0.0.0.0"
    port: int = 8000

    # CORS — dev convenience only. The production dashboard is bundled and served
    # same-origin from this app (app/main.py serves app/static/index.html), so it
    # needs no cross-origin grant at all. Scope stays localhost: a standing
    # wildcard for a third-party preview host, combined with allow_credentials,
    # is dead config that reads like live config.
    allowed_origins: str = (
        "http://localhost:5173,http://localhost:3000,http://localhost:8080,"
        "http://127.0.0.1:5173,http://127.0.0.1:3000,http://127.0.0.1:8080"
    )
    allowed_origin_regex: str = r"https?://(localhost|127\.0\.0\.1)(:\d+)?"

    # Operating mode. SIMULATION uses the in-process fake PLC; LIVE talks to real hardware.
    mode: Literal["SIMULATION", "LIVE"] = "SIMULATION"

    # PLC / Modbus connection (used when MODE=LIVE).
    plc_host: str = "127.0.0.1"
    plc_port: int = 502
    plc_unit_id: int = 1
    plc_kw_register: int = 100
    # Genset controller register map (see app/services/genset.py). "generic"
    # reads only PLC_KW_REGISTER (kW x10) and reports no frequency; named maps
    # (dse_gencomm, comap_intelig) add frequency and alarm words. Any field can
    # be overridden with PLC_HZ_REGISTER / PLC_ALARM_REGISTER etc.
    genset_map: str = "generic"
    plc_hz_register: int | None = None
    plc_hz_scale: float | None = None
    plc_alarm_register: int | None = None
    plc_alarm_mask: int | None = None
    plc_kw_scale: float | None = None
    plc_kw_words: int | None = None  # 1 (16-bit) or 2 (32-bit)
    # Optional capacity registers for the "target" policy (see genset.py for
    # which DSE/ComAp fields usually carry them; verify on site).
    plc_units_online_register: int | None = None  # count of sets on the bus
    plc_unit_available_kw_registers: str = ""  # comma list, one per genset
    plc_available_kw_scale: float | None = None  # raw / scale -> kW

    # Frequency governor (islanded bus protection). A loaded genset is protected
    # by frequency, not kW: under-frequency means the engine is overloaded.
    nominal_hz: float = 50.0  # 60.0 in the Americas
    hz_add_margin: float = 0.3  # no ADD while Hz < nominal - this
    hz_shed_margin: float = 1.0  # shed one miner per tick while Hz < nominal - this
    hz_trip_margin: float = 2.5  # failsafe (all OFF) while Hz < nominal - this

    # Miner fleet adapter. SIMULATED = in-process fake fleet. CGMINER = real
    # ASICs over the CGMiner/BOSminer/LuxOS TCP API (port 4028 by default),
    # inventory read from FLEET_CONFIG (see fleet.example.json).
    fleet_backend: Literal["SIMULATED", "CGMINER"] = "SIMULATED"
    fleet_config: str = "fleet.json"
    miner_api_port: int = 4028
    miner_api_timeout: float = 3.0
    fleet_poll_interval: float = 5.0  # seconds between real-fleet API polls

    # Control-loop tuning.
    buffer_factor: float = 0.90  # only schedule load up to this fraction of available power
    hysteresis: float = 0.05  # dead-band to avoid flapping miners on/off
    # Seconds between control-loop iterations (minimum 1). Mithra is supervisory:
    # sub-second protection is the 81U relay and the grid-forming battery.
    loop_interval: int = Field(10, ge=1)

    # Control policy. "legacy" = one miner per tick on smoothed kW + Hz bands.
    # "target" = shed to a computed miner-power target in one tick, restore at
    # a bounded ramp (see README "Control policies"). BUFFER_FACTOR is the
    # headroom factor in both.
    control_policy: Literal["legacy", "target"] = "legacy"
    genset_rated_kw: float = 0.0  # per unit; 0 = use measured generator kW as capacity
    gensets_installed: int = 1
    reserved_priority_kw: float = 0.0  # max AI + aux load the miners must leave room for
    restore_ramp_kw: float = 10.0  # max miner kW added per tick
    stale_after_s: float = 30.0  # readings older than this are stale
    stale_target_kw: float = 0.0  # conservative miner target while data is stale
    # Battery (BESS) reading. NONE = no battery; SIMULATED = in-process fake;
    # SUNSPEC = SunSpec Modbus TCP (models 1, 701, 713, 802; see bess.py).
    bess_backend: Literal["NONE", "SIMULATED", "SUNSPEC"] = "NONE"
    bess_discharge_threshold_kw: float = 5.0  # above this the battery counts as discharging
    bess_discharge_seconds: float = 5.0  # sustained discharge this long = deficit, shed
    bess_min_soc_pct: float = 20.0  # no restores below this state of charge
    bess_host: str = "127.0.0.1"
    bess_port: int = 502
    bess_unit_id: int = 1
    bess_sunspec_base: int = 40000  # SunSpec map start (0, 40000 or 50000)
    # Model 802 W (DC) has no sign convention in the spec: +1 if the vendor
    # reports discharge positive, -1 if negative. Only used without model 701.
    bess_dc_power_sign: float = 1.0

    # Priority AI (GPU) tier. NONE = no reading (RESERVED_PRIORITY_KW is used);
    # SIMULATED = in-process fake; NVIDIA_SMI = nvidia-smi on GPU_SMI_COMMAND;
    # DCGM = NVIDIA DCGM Exporter /metrics + dcgmi config --set -P;
    # REDFISH = BMC chassis power + PATCH power capping. See app/services/gpu.py.
    gpu_backend: Literal["NONE", "SIMULATED", "NVIDIA_SMI", "DCGM", "REDFISH"] = "NONE"
    gpu_smi_command: str = "nvidia-smi"  # e.g. "ssh gpu01 nvidia-smi"
    gpu_dcgm_exporter_urls: str = ""  # comma list, e.g. "http://gpu01:9400/metrics"
    gpu_dcgm_hosts: str = ""  # comma list of nv-hostengine endpoints, e.g. "gpu01:5555"
    gpu_dcgm_command: str = "dcgmi"  # dcgmi binary or prefix
    gpu_dcgm_min_limit_w: float = 200.0  # fallback per-GPU min limit when not exported
    gpu_dcgm_default_limit_w: float = 700.0  # fallback per-GPU default limit
    gpu_redfish_url: str = ""  # https://bmc-host
    gpu_redfish_chassis: str = ""  # comma list of Chassis ids
    gpu_redfish_user: str = ""
    gpu_redfish_password: str = ""
    gpu_redfish_gpus_per_chassis: int = 8
    gpu_redfish_chassis_base_w: float = 0.0
    gpu_redfish_min_limit_w: float | None = None
    gpu_redfish_default_limit_w: float | None = None
    aux_priority_kw: float = 0.0  # cooling/controls added to measured GPU kW
    gpu_precap_w: float = 0.0  # per-GPU pre-cap; 0 = the GPU's minimum limit
    gpu_release_step_kw: float = 50.0  # max tier kW released per tick after a pre-cap

    # 81U relay & 52-M miner-feeder breaker (read-only; see app/services/relay.py).
    # NONE = not read; SIMULATED = in-process fake; MODBUS = Modbus TCP reader.
    relay_backend: Literal["NONE", "SIMULATED", "MODBUS"] = "NONE"
    relay_host: str = "127.0.0.1"
    relay_port: int = 502
    relay_unit_id: int = 1
    relay_map: str = "generic"
    relay_status_register: int | None = None
    relay_breaker_register: int | None = None
    relay_pickup_mask: int | None = None
    relay_trip_mask: int | None = None
    relay_breaker_closed_mask: int | None = None
    # Seconds of healthy bus Hz required (with all miners confirmed asleep)
    # before Mithra grants supervisory 52-M reclose permissive.
    reclose_healthy_seconds: float = 5.0

    # Security: API tokens (read-only vs control), audit log, outbound telemetry.
    # Auth is off by default in SIMULATION; startup validation requires it in
    # MODE=LIVE unless ALLOW_INSECURE_LIVE=true is set explicitly.
    api_auth_enabled: bool = False
    api_readonly_tokens: str = ""  # comma-separated bearer tokens (GET + /ws)
    api_control_tokens: str = ""  # comma-separated bearer tokens (read + control)
    allow_insecure_live: bool = False
    audit_log_path: str = ""  # optional append-only JSONL audit file path

    # Outbound-only telemetry push (disabled when empty). Strictly one-way:
    # Mithra posts read-only snapshots and never executes commands from replies.
    telemetry_url: str = ""
    telemetry_token: str = ""
    telemetry_interval_s: float = 10.0
    telemetry_allow_insecure_http: bool = False

    # SQLite time-series historian & alerts store. ":memory:" keeps tests clean;
    # set to a file path (e.g. "data/mithra-historian.db") in deployments.
    historian_db_path: str = ":memory:"
    historian_retention_days: float = 30.0

    # Reliability: rolling buffers, watchdog safe state, and restart policy.
    max_logs: int = 2000  # prevents truncating scripted demo / disturbance history
    max_readings: int = 3600  # 1 hour of 1 s readings in memory
    watchdog_timeout_s: float = 30.0  # enter safe state if loop misses heartbeats
    watchdog_max_restarts: int = 5  # consecutive loop crash restarts before latching
    watchdog_backoff_initial_s: float = 1.0
    watchdog_backoff_max_s: float = 30.0
    watchdog_heartbeat_path: str = ""  # optional file touched per tick for host monitor

    # Tide: opt-in power-following batch-inference governor (see app/tide/).
    # Disabled by default; hardware owns fast protection and miners stay the
    # fast reserve. Tide governs slow-band batch admission and ramp rate only.
    tide_enabled: bool = False
    tide_db_path: str = ":memory:"
    tide_worker_backend: Literal["SIMULATED", "VLLM", "SGLANG", "LLAMACPP", "COLIBRI"] = (
        "SIMULATED"
    )
    tide_worker_url: str = ""
    tide_worker_api_key: str = ""
    tide_max_concurrency: int = 64
    tide_stale_after_s: float = 5.0
    tide_hashprice_usd_ph_day: float = 25.57  # Luxor Hashrate Index, 29 Nov 2026
    tide_fleet_j_per_th: float = 13.5
    tide_token_price_usd_per_m: float = 0.135
    tide_gpu_amortisation_usd_per_kwh: float = 0.0
    tide_ai_min_kw: float = 0.0
    tide_ai_max_kw: float = 480.0

    @property
    def cors_origins_list(self) -> list[str]:
        """Parse ALLOWED_ORIGINS into a clean list of exact origins."""
        return [o.strip() for o in self.allowed_origins.split(",") if o.strip()]


settings = Settings()
