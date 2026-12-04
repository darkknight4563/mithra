# Mithra — load control for compute behind constrained power

**Mithra keeps a fleet of miners (or any interruptible compute load) inside the
operating window of a power source that cannot simply deliver more:** a gas
genset burning flare gas at a wellhead, a stranded generator, or a grid
connection with curtailment terms. It is a deterministic controller — no model
in the loop — with a hard failsafe, real hardware drivers, a per-site
economics engine, and a live dashboard. MIT licensed.

```
 genset / PLC ──Modbus──▶ ┌──────────────────────┐ ──CGMiner API──▶ miner 1 (BOS)
   kW · Hz · alarms       │  controller (10 s)   │                  miner 2 (LuxOS)
                          │  smooth → buffer →   │                  …
                          │  hysteresis band →   │ ◀── hashrate ─── miner N
                          │  frequency governor  │
                          │  failsafe → flare    │ ──REST/WS──▶ dashboard · ROI
                          └──────────────────────┘
```

## What it does

* **Tracks available power.** Reads generator output every loop interval,
  smooths it over a short window, applies a buffer factor (default 90 %), and
  adds or sheds **one miner per tick** inside a hysteresis dead-band so the
  fleet follows the gas without flapping. Shedding is by priority.
* **Protects the engine on frequency, not just kW.** An islanded genset sags
  in Hz before any kW figure shows it is overloaded. Below nominal − 0.3 Hz
  no miner is added; below nominal − 1.0 Hz one miner is shed per tick
  regardless of headroom; below nominal − 2.5 Hz everything trips. Margins
  and nominal (50/60 Hz) are configuration.
* **Fails safe.** A generator fault or alarm word, a dead Modbus link, or a
  frequency collapse turns every miner off in one tick; the gas goes back to
  the flare, which is where it was going anyway.
* **Drives real hardware.**
  * Genset side: Modbus TCP via a `RegisterMap` — kW (16/32-bit, signed),
    bus frequency, alarm word. Presets for the single-register "generic"
    case and for DSE GenComm; ComAp via overrides. Presets that have not
    been verified on hardware say so at start-up.
  * Miner side: the CGMiner-family API on port 4028. `pause`/`resume` on
    Braiins OS, `logon` + `curtail` on LuxOS, read-only on stock Bitmain
    firmware (switch those with a smart PDU). A resumed miner is counted as
    committed load while it boots; one that never hashes is flagged.
* **Prices the site before you buy iron.** `economics.py` is a pure, tested
  engine for a dual-workload pad — firmed AI/GPU baseload plus interruptible
  Bitcoin — returning NPV, IRR, payback, CO₂e avoided and the uplift the
  controller adds over a static build. Every default cites its source.
  Region presets: Permian, Bakken, Vaca Muerta, Oman, and a pessimist case.
* **Shows it.** A single-file AI-tier host dashboard (served at `/`) showing
  the firm AI band, interruptible miner reserve and per-firmware release
  latency, grid-forming BESS state, 81U/52-M interlock status, active alerts,
  a live SQLite historian SVG chart with CSV export, and activity/audit logs.
  In `SIMULATION` mode the dashboard displays a provenance banner labelling
  all outputs as **synthetic model, indicative parameters**.

## Control policies

Mithra is **supervisory**. It works from seconds to minutes. It is not
protection and cannot be: on a two-genset island, losing one unit takes the
bus down in about a third of a second, faster than any software loop plus
miner API latency. Fast protection is **hardware**: an 81U under-frequency
relay on the miner feeder and/or a grid-forming battery, acting in
milliseconds. Size those first; Mithra then decides how much mining the site
can carry and brings it back safely.

`CONTROL_POLICY` selects the supervisory logic:

* **`legacy`** (default): the behaviour described above. Smoothed generator
  kW plus frequency bands, **one miner per tick**, 10 s loop. In the
  synthetic island-bus model it loses the bus about 58 s into a fuel-gas sag
  (3.0 to 1.8 MW over 60 s), and with a battery holding frequency up it never
  sheds at all.
* **`target`** (opt-in): each tick computes a miner power target,
  `clamp(BUFFER_FACTOR × capacity − RESERVED_PRIORITY_KW − battery deficit, 0, fleet max)`,
  where capacity is `GENSET_RATED_KW × units online` (all `GENSETS_INSTALLED`
  if the source does not report it), capped by a fuel-limited figure if one
  is reported. It sheds as many miners as needed **in one tick**, lowest
  priority first. It restores at most `RESTORE_RAMP_KW` per tick, and only
  when frequency is inside the add margin, the battery is not discharging
  and its state of charge is at least `BESS_MIN_SOC_PCT`. A battery
  discharging above `BESS_DISCHARGE_THRESHOLD_KW` for `BESS_DISCHARGE_SECONDS`
  is treated as a deficit and shed, so a battery that hides the deficit
  behind a steady frequency does not blind the loop. Readings older than
  `STALE_AFTER_S` mean no restores and a shed to `STALE_TARGET_KW`. The
  under-frequency trip and generator-fault failsafe are unchanged. In the
  model a 1 s loop on this policy holds 59.90–60.10 Hz through the same sag
  with no battery.

`LOOP_INTERVAL` goes down to 1 s; the target policy is meant to run there.
Without `GENSET_RATED_KW` the measured generator kW stands in for capacity,
which is only meaningful in the simulator.

Site drivers and operational layers for the target policy (all opt-in / off by
default; see `docs/AI-TIER-REFERENCE.md` and `CHANGES-ai-tier.md`):

* **Capacity:** `PLC_UNITS_ONLINE_REGISTER` and
  `PLC_UNIT_AVAILABLE_KW_REGISTERS` add units online and per-unit available
  kW to the genset `RegisterMap` (addresses verify-on-site).
* **Battery:** `BESS_BACKEND=SUNSPEC` reads SunSpec Modbus (701 `W`, 713
  `SoC`, fallback 802). `SIMULATED` is available for local testing.
* **AI tier (GPU):** `GPU_BACKEND=DCGM` (multi-host NVIDIA DCGM Exporter
  `/metrics` + `dcgmi config --set -P`), `NVIDIA_SMI`, `REDFISH` (BMC chassis
  power read + `PATCH .../Power` capping), or `SIMULATED`. The priority
  reserve becomes the measured GPU kW, never less than the enforced power
  limits, plus `AUX_PRIORITY_KW`. `POST /api/gpu/precap` caps the GPUs before
  a known load step (via Slurm prolog or Kubernetes `initContainer` hooks in
  `app/hooks/precap.py` and `scripts/hooks/`), and Mithra releases the cap by
  at most `GPU_RELEASE_STEP_KW` per tick when the bus has room. **GPU caps
  are never protection.**
* **81U relay & 52-M breaker (read-only):** `RELAY_BACKEND=MODBUS` (presets:
  `generic`, unverified `sel_751` and `abb_ref615`) or `SIMULATED`. Mithra
  never writes to protection devices; when 52-M is open or 81U trips, Mithra
  holds miners asleep and blocks its supervisory `reclosePermitted` permissive
  until all miners are confirmed asleep and bus Hz has been healthy for
  `RECLOSE_HEALTHY_SECONDS` (5.0 s).
* **Miner fleet:** CGMiner/BTMiner API on port 4028 (`bos`, `luxos`,
  `whatsminer`, read-only `stock`), atomic per-block shedding (`block` field
  in `fleet.json`), and command-to-meter release latency logging per firmware
  (`GET /api/miners/latency`).
* **Security & outbound telemetry:** Role-based API tokens
  (`API_READONLY_TOKENS` for `GET` + `/ws`, `API_CONTROL_TOKENS` for control
  mutations; required in `MODE=LIVE` by startup validation), append-only
  control `AuditLog` (`GET /api/audit`, optional `AUDIT_LOG_PATH` JSONL), and
  one-way outbound HTTPS telemetry (`TELEMETRY_URL`).
* **Storage, alerts & reliability:** SQLite time-series historian and alert
  engine (`HISTORIAN_DB_PATH`, `GET /api/history`, `/api/history/export.csv`,
  `/api/alerts`), supervisory watchdog with defined safe state (holds miners,
  **never** sheds GPUs, `GET /api/watchdog`, `GET /health/ready`),
  exponential-backoff crash supervisor (`scripts/systemd/mithra.service`), and
  configurable non-truncating log buffer (`MAX_LOGS=2000`).
* **Tide (opt-in power-following batch-inference governor, `app/tide/`):**
  OpenAI-Batch-compatible API (`/v1/files`, `/v1/batches`, SQLite
  store-and-forward queue with optional gzip transfer for Starlink/weak-fibre
  links), OpenAI-compatible adapters for `vLLM`, `SGLang`, `llama.cpp`, and
  `Colibri` (`coli serve`) plus a `SimulatedInferenceWorker`, a 1 s headroom
  governor (concurrency, chunked-prefill ramp cap, conservative stale/fault
  admission pause — **never** a substitute for hardware protection), and a
  merit-order dispatcher comparing live hash revenue (`hashprice × J/TH`)
  against measured `tokens/kWh × token_price` (`GET /api/tide/status`,
  `POST /api/tide/dispatch-config`, enabled via `TIDE_ENABLED=true`).

## CLIs & Engineering Tools

All simulation, calibration, demo, and commissioning outputs below are
labelled **synthetic model, indicative parameters** until calibrated on real
site recordings:

```bash
# 1. Study calibration engine: fit H, Te, ramp_up, and miner latency from CSV
#    (or --synthetic to generate a sample trace from app/sim/plant.py) and write HTML + PDF
python -m app.study.cli --synthetic --out-dir ./study-out
python -m app.study.cli --csv site_trace.csv --out-dir ./study-out --site-data

# 2. Local emulated Modbus TCP site (DSE Unit 1, ComAp Unit 2, SunSpec Unit 3, 81U Relay Unit 4)
python -m app.sim.modbus_server

# 3. GPU pre-cap & stepped-release demo on app/sim/plant.py
python -m app.sim.gpu_demo

# 4. Scheduler pre-job GPU cap hook (Slurm prolog / Kubernetes initContainer)
python -m app.hooks.precap --mode slurm --url http://127.0.0.1:8000 --cap-w 250
python -m app.hooks.precap --mode k8s   --url http://127.0.0.1:8000 --cap-w 250

# 5. Staged commissioning CLI (human-in-the-loop stop + signed JSON/HTML/PDF report)
python -m app.commissioning.cli run --site-name "Demo" --operator "Ali" \
    --mode sim --stage both --signing-key "$MITHRA_SIGNING_KEY" --out-dir ./comm-out
python -m app.commissioning.cli verify ./comm-out/commissioning-report.json \
    --signing-key "$MITHRA_SIGNING_KEY"

# 6. Tide power-following batch-inference replay proof on app/sim/plant.py (JSON + HTML)
python -m app.tide.cli replay --out-dir ./tide-replay-out
```

## What it is not (yet)

* **Every model and test number is synthetic.** All drivers (`ModbusGenset`,
  `SunSpecBess`, `ModbusRelay`, `DcgmGpuTier`, `NvidiaSmiGpuTier`,
  `RedfishGpuTier`, `CgminerFleetService` including Whatsminer) have run only
  against mocks, simulators, and the local loopback Modbus TCP emulator —
  none has yet run on a real wellhead or GPU cluster.
* Unverified hardware maps (`dse_gencomm`, `comap_intelig`, `sel_751`,
  `abb_ref615`, SunSpec power sign/scale, Whatsminer v2 AES-256-ECB write
  encryption, and vendor Redfish `Power` schemas) must be confirmed on site
  with the host's protection engineer before LIVE deployment.
* Single controller per process by design (`--workers 1`); it is a site
  controller, not a multi-site cloud platform. Deploy behind reverse-proxy TLS
  or a site VPN when passing bearer tokens over a LAN.

## Run it

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt   # Windows: .venv\Scripts\pip
cp .env.example .env                                                 # optional
./run.sh          # or: make dev   |   ./run.ps1 on Windows
```

Open <http://localhost:8000> for the dashboard, `/docs` for the API. Click
**Run Investor Demo** for the scripted story: steady → gas rising → sudden
drop → recovery → generator fault → recovery.

### Live mode

```ini
MODE=LIVE
PLC_HOST=10.0.0.10   PLC_PORT=502   PLC_UNIT_ID=1
GENSET_MAP=dse_gencomm         # or generic + PLC_KW_REGISTER, or overrides
NOMINAL_HZ=60.0                # Americas
FLEET_BACKEND=CGMINER
FLEET_CONFIG=fleet.json        # copy fleet.example.json and edit
```

## Test

```bash
python -m pytest             # 222 tests (unit, study, closed-loop, real loopback Modbus TCP, Tide)
flake8 app tests && pydocstyle app
python scripts/verify_live.py https://your-deployment   # behavioural check against a running instance
```

GitHub Actions (`.github/workflows/ci.yml`) runs `flake8 app tests` and the
full `pytest` suite (including the three `AI-TIER-REFERENCE.md` disturbance
acceptance tests against `app/sim/plant.py` and over real local Modbus TCP) on
every push and pull request.

## Layout

```
app/
  main.py                 FastAPI app, supervised control loop, watchdog, dashboard
  config.py               settings (.env) — mode, Modbus, governor, fleet, auth, historian
  models.py / schemas.py  domain models and the camelCase wire contract
  routers/                plc · miners · controller · logs · history · scenario · demo · economics · site · tide · ws
  services/
    controller.py         supervisory loop (legacy + target), block shedding, 52-M interlock, failsafe
    plc.py                PlcInterface, SimulatedPlc, single-register RealPlc
    bess.py               BessInterface, SimulatedBess, SunSpecBess (battery power + SOC)
    gpu.py                GPU tier: simulated, DCGM, nvidia-smi, Redfish power & capping
    relay.py              read-only 81U relay & 52-M breaker driver (simulated + Modbus TCP)
    genset.py             ModbusGenset + RegisterMap presets (kW · Hz · alarms · capacity)
    miners.py             simulated fleet (with block shedding + LatencyTracker)
    fleet.py              real fleet over CGMiner/BTMiner (BOS, LuxOS, Whatsminer, stock) + LatencyTracker
    security.py           role-based API tokens, AuditLog, startup config validation
    telemetry.py          outbound-only one-way HTTPS telemetry publisher
    storage.py            SQLite time-series historian and supervisory AlertEngine
    watchdog.py           ControllerWatchdog (safe state: hold miners, never shed GPUs) + restart supervisor
    economics.py          dual-workload ROI engine
  sim/
    plant.py              single Python island-bus plant model (ported from model.mjs)
    harness.py            closed-loop Controller (1 s) vs IslandPlant (2 ms) test harness
    modbus_server.py      pymodbus 3.13 local emulator (DSE, ComAp, SunSpec, 81U relay)
    gpu_demo.py           training-job GPU pre-cap & stepped-release CLI demo
  study/                  CSV/historian ingest, H/Te/ramp_up/latency calibration, HTML + PDF study reports
  hooks/                  Slurm prolog & Kubernetes initContainer GPU pre-cap hooks
  commissioning/          staged HITL commissioning CLI + HMAC-SHA256 signed JSON/HTML/PDF reports
  tide/                   power-following batch-inference governor (OpenAI Batch SQLite queue, vLLM/SGLang/llama.cpp/Colibri adapters, merit-order dispatcher, plant.py replay CLI)
  static/index.html       AI-tier host control dashboard
scripts/
  hooks/                  slurm-prolog.sh · k8s-precap-job.yaml
  systemd/                mithra.service (Restart=always, WatchdogSec=30, --workers 1)
  verify_live.py          single-controller and demo checks against a live URL
tests/                    216 tests covering unit, parity, study, closed-loop, Modbus TCP, security, reliability, commissioning
```

## API

* **Read-only (`require_read`):** `GET /api/plc/latest` · `GET /api/miners` ·
  `GET /api/miners/latency` · `GET /api/controller/state` · `GET /api/logs` ·
  `GET /api/audit` · `GET /api/history` · `GET /api/history/export.csv` ·
  `GET /api/alerts` · `GET /api/bess` · `GET /api/gpu` · `GET /api/capacity` ·
  `GET /api/relay` · `GET /api/watchdog` · `GET /api/roi/defaults` ·
  `POST /api/roi/calculate` · `WS /ws` (snapshots every tick).
* **Control (`require_control`, audited):** `POST /api/miners/{id}/power` ·
  `POST /api/miners/blocks/{block}/power` · `PUT /api/controller/config` ·
  `POST /api/gpu/precap` · `POST /api/alerts/{id}/ack` · `POST /api/scenario` ·
  `POST /api/sim/*` · `POST /api/demo/run` · `POST /api/demo/failsafe`.
* **Health (public):** `GET /health` (liveness) · `GET /health/ready`
  (readiness: `503` if watchdog safe state is active). Full schema at `/docs`.

## Deploy

`Dockerfile` + `render.yaml` are set for a one-click Render deploy; see
`DEPLOY.md`. WebSockets need a paid instance (the free tier sleeps).

## Roadmap

1. Replay of public flare-gas datasets (NDIC monthly flaring, VIIRS) so the
   ROI numbers are anchored to a real pad's profile rather than a synthetic ramp.
2. Hardware verification of the DSE and ComAp register maps; a Bitaxe on a
   bench genset as the smallest honest field test.
3. Curtailment-signal input (grid operator / aggregator API) so the same
   governor runs a grid-connected site under an interruptible connection.
4. Multi-site: one controller per site, one view across sites.

## Author

Shahan Emadi — process engineer (Aker Solutions, FEED on gas processing; Baker
Hughes, real-time North Sea operations) turned applied AI engineer. Oslo.
