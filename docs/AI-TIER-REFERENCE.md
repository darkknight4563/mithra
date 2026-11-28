# Adding a firm AI tier to an islanded Bitcoin site: reference architecture

For a Bitcoin host on an islanded gas-genset site that wants to add a priority
GPU tier. Figures come from the island-bus model (`model.mjs`, run on 28 Nov
2026) at its reference site: 2 × 1.5 MW lean-burn gensets at 60 Hz, 480 kW of
GPUs + 200 kW priority aux (680 kW firm), and 230 hydro ASICs (1.31 MW
interruptible). The model is synthetic. Calibrate it on site data before
reading any number below as a setting.

## Single line

```
 G1 1.5 MW ──52-G1──┐
 G2 1.5 MW ──52-G2──┤  islanded site bus, 60 Hz
 BESS, grid-forming ─52-B──┤  (≥ 400 kW with the 81U relay; ≈ 700 kW without it)
                    ├──52-AI──  PRIORITY AI FEEDER: GPU servers, their cooling, controls, comms
                    │           never opened by under-frequency load shedding
                    └──52-M───  MINER FEEDER: all ASICs, interruptible
                         ▲
                         81U relay, two stages, hard-wired trip to 52-M:
                           stage 1  59.3 Hz, 0.2 s total clearing (as modelled)
                           stage 2  higher pickup, long delay: backstop for a slow
                                    sag if the supervisory loop is down
                                    (not modelled; set it in the protection study)
```

Why each part is there (model results):
- **Genset trip, no battery, no relay:** the bus is lost **0.32 s** after one of
  the two sets trips. Software cannot save it at any loop latency from 0.25 s
  to 10 s.
- **Grid-forming battery alone** needs about **700 kW** (Hz nadir ≥ 57.0).
  **The 81U relay plus a battery** needs about **400 kW**. With the relay and no
  battery the bus survives, but it falls to 55.50 Hz and swings up to 61.70 Hz.
- **AI load swings** (30 % ↔ 100 %, 4 s period) with no battery reach
  59.01–60.59 Hz. That goes below the 59.3 Hz stage-1 pickup, so the relay opens
  the miner feeder on a normal training job. A 500 kW battery holds
  59.71–60.19 Hz.
- **Fuel-gas sag** (3.0 → 1.8 MW over 60 s): the legacy 10 s loop loses the bus
  58 s into the sag. Mithra's 1 s `target` policy holds 59.90–60.10 Hz with no
  battery. A battery under a frequency-only rule hides the deficit: in the model
  it discharges ≈ 186 kW for the whole sag and the miners never shed.

## Who owns what

| Layer | Speed | Owner | Devices | Mithra's role |
|---|---|---|---|---|
| Protection | ms | Host's electrical / protection engineer, from a protection study | Genset controller protections (81U/O, 32R, overcurrent), 81U relay on 52-M, BESS PCS grid-forming droop | **None.** Mithra reads these devices and never writes to them. It does not replace them, and it is not in their trip path. |
| Supervisory | 1 s and up | Mithra | Miner fleet (CGMiner API), GPU power limits | Sets the miner target from capacity, priority load and battery discharge. Restores at a bounded ramp. Pre-caps GPUs before a known job start and releases the cap in steps. |
| Workload | n/a | GPU tenant | GPU jobs and scheduler | Calls `POST /api/gpu/precap` from the job prolog. Mithra never pauses jobs. |

**GPU power caps are not protection.** A cap takes from hundreds of
milliseconds to seconds to apply, and the GPU enforces it as an average. The
bus collapses in 0.32 s. Mithra never caps GPUs in response to a fault, an
under-frequency event or a trip. If Mithra dies, protection still works,
because the miners stay at their last state and 81U stage 2 is the backstop.

## Signal list

| Device | Signal | Interface (Mithra setting) | Used for |
|---|---|---|---|
| Genset controller(s) | total kW, bus Hz, shutdown-alarm word | Modbus TCP `RegisterMap` (`GENSET_MAP`, `PLC_*_REGISTER`) | failsafe, frequency backup |
| | units online, per-unit available kW | `PLC_UNITS_ONLINE_REGISTER`, `PLC_UNIT_AVAILABLE_KW_REGISTERS` (**verify on site**: DSE MSC / ComAp "Pwr management" / engine-control derate) | capacity |
| BESS | AC power (+ discharge), SOC | SunSpec 701 `W`, 713 `SoC` (fallback 802) (`BESS_BACKEND=SUNSPEC`) | deficit shed, restore gate |
| GPU tier | power draw, power limit, min/default limit | `nvidia-smi` (`GPU_BACKEND=NVIDIA_SMI`); Redfish BMC power (read-only stub) | priority reserve, pre-cap |
| Job scheduler | job about to start | `POST /api/gpu/precap` | pre-cap |
| Miners | status, hashrate; pause/resume or curtail | CGMiner API :4028 (`FLEET_BACKEND=CGMINER`) | shed / restore |
| 81U relay, 52-M | pickup/trip flag, breaker open/closed | **not read yet** (gap, see below) | hold miners asleep until reclose |
| Fuel train | gas pressure / flow | site PLC, mapped into the available-kW registers | capacity |
| Study only | bus Hz and per-set kW at 20–100 ms, GPU power ≥ 10 Hz | site recorder | model calibration |

## Commissioning tests

Stage each test at about 50 % load first, then at full load, with the host's
protection engineer present. Every test has hard pass limits. Each also
records the model's prediction, so the model can be calibrated.

| Test | How | Pass (hard) | Model prediction (reference site) |
|---|---|---|---|
| **1. Genset trip** | Open 52-G2 at load | AI feeder never loses power. Hz nadir **≥ 57.0 Hz** and no 81O trip (66 Hz). 52-M opens on stage 1. Miners held asleep until the bus is back, then restored at `RESTORE_RAMP_KW`. Hz back inside ±0.3 Hz within 5 s. | Relay + 400 kW: nadir 57.01 Hz, peak 60.55 Hz, inside ±0.3 Hz 0.7 s after the trip, feeder reclosed at +5.5 s. Relay + 500 kW: 57.39 / 60.49 Hz. Battery only, 700 kW: 57.05 / 60.22 Hz. |
| **2. AI step** | Run a training job (30 % ↔ 100 % swing), then a cold job start with `POST /api/gpu/precap` | Hz stays **> 59.3 Hz** (stage 1 never picks up) and inside 59.7–60.3 Hz (no miner hold). During the release, each step ≤ `GPU_RELEASE_STEP_KW` and Hz > 59.3 Hz. | 500 kW battery: 59.71–60.19 Hz. No battery: 59.01–60.59 Hz (**fails**). One-genset step test: a step of 10 % of rating dips to 59.16 Hz, 25 % dips to 56.02 Hz. So keep `GPU_RELEASE_STEP_KW` ≤ 10 % of one set (150 kW). |
| **3. Fuel sag** | First emulate it by writing the available-kW register (3.0 → 1.8 MW over 60 s). Then reduce gas pressure for real where the host allows it. | No AI-feeder loss. Hz inside ±0.3 Hz. Miners shed to target within 2 loop intervals of the capacity change. Battery not left discharging for longer than `BESS_DISCHARGE_SECONDS` + 1 tick. | 1 s target policy, no battery: 59.90–60.10 Hz, miners down to ≈ 846 kW. Legacy 10 s loop: bus lost 58 s into the sag. |

The ±0.3 Hz band and the 5 s recovery are this document's acceptance choices.
They are not model outputs.

## Known gaps (need a real site)

- No driver reads the 81U relay or the 52-M breaker status yet. After a stage-1
  trip, Mithra sees a dead miner fleet and has to be told to hold the miners
  asleep. In the model it waits 5 s of healthy Hz before the feeder recloses.
- The capacity registers, SunSpec sign and scale on the actual PCS, and
  `nvidia-smi -pl` permissions and latency are unverified on hardware.
- `nvidia-smi` runs on one host (or through a command prefix). A multi-server
  tier needs one command prefix per server, or the Redfish backend with capping
  added.
