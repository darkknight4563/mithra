# AI-tier drivers (battery, capacity, GPU tier)

## Why

The `target` policy (see `CHANGES-target-policy.md`) could not see a real AI
tier in LIVE mode. No driver reported units online, fuel-limited capacity,
battery state or GPU load. This change adds those drivers. Every one is off
by default (`BESS_BACKEND=NONE`, `GPU_BACKEND=NONE`, no capacity registers),
and `MODE` still defaults to `SIMULATION`.

## What changed

| File | Change |
|---|---|
| `app/services/genset.py` | `RegisterMap` gains `units_online_register`, `unit_available_kw_registers` (summed into `fuel_limited_kw`) and `available_kw_scale`. `resolve_map` reads `PLC_UNITS_ONLINE_REGISTER`, `PLC_UNIT_AVAILABLE_KW_REGISTERS` (comma list) and `PLC_AVAILABLE_KW_SCALE`. No preset fills them. The comments say where DSE and ComAp usually carry these values, marked verify on site. **Bug fix:** reads now pass `device_id=`, not `slave=`. pymodbus 3.13 (pinned) rejects `slave=` with a TypeError that the driver did not catch, so every LIVE genset read would have crashed the loop. The mocked tests hid this. |
| `app/services/bess.py` | `SunSpecBess`: finds the SunSpec map at `BESS_SUNSPEC_BASE`, walks the model chain and logs model 1 (Mn/Md). Power comes from 701 `W` (spec sign: + generation = discharge) and SOC from 713 `SoC`. Both fall back to 802 (`W` × `BESS_DC_POWER_SIGN`, since 802 defines no sign, and `SoC`). Offsets are cited from the `sunspec/models` JSON. Handles the "not implemented" values. If a read fails it returns the last good reading with its old timestamp, which the existing staleness rule turns into "no restores, shed to `STALE_TARGET_KW`". `get_bess` gains `SUNSPEC`. |
| `app/services/gpu.py` (new) | `GpuTierInterface` (read; set per-GPU limit). `SimulatedGpuTier`. `NvidiaSmiGpuTier` runs `--query-gpu=power.draw,power.limit,power.min_limit,power.default_limit --format=csv,noheader,nounits` and `-pl <W>`, with an optional command prefix such as `ssh host nvidia-smi` and a 2 s timeout. `RedfishGpuTier` is a read-only stub that reads `Chassis/{id}/Power` `PowerConsumedWatts` / `LimitInWatts`. pynvml is not used. |
| `app/services/controller.py` | `priority_kw()`: with a fresh GPU reading the reserve is `max(measured, enforced limits) + AUX_PRIORITY_KW` (basis `measured`). If no limits are reported it is `max(RESERVED_PRIORITY_KW, measured + aux)`. Without a fresh reading it is the static `RESERVED_PRIORITY_KW`. `precap_gpus(cap_w)` works under the target policy only. It clamps to [GPU min, default] and raises if the cap cannot be applied. While a pre-cap is active, miners are not restored. The reserve also includes the next release step, so miners are shed first and the cap goes up one step, at most `GPU_RELEASE_STEP_KW`, on a later tick. That only happens when there was no shed in that tick, the data is not stale, Hz is OK/N/A, the battery is not discharging, SOC is at least the minimum, and `miners + aux + new limit ≤ BUFFER_FACTOR × capacity`. A failed release holds the cap. The failsafe never touches GPUs. State gains `capacity_kw`, `priority_kw`, `priority_basis` and `gpu_precap_w`. |
| `app/routers/site.py` (new), `app/schemas.py`, `app/main.py` | Read-only `GET /api/bess`, `GET /api/gpu` and `GET /api/capacity`, plus `POST /api/gpu/precap` (409 when refused). |
| `app/config.py`, `app/models.py` | Settings for the above. New `GpuTierReading`. |
| `docs/AI-TIER-REFERENCE.md` (new) | Single line, ownership, signal list, and commissioning tests with pass criteria from `model.mjs`. |
| `README.md` | Driver paragraph, layout and API list. |
| `tests/test_genset.py` | The mock uses `device_id=` (needed by the fix). 4 new tests, one of them an autospec'd pymodbus signature check. |

## Decisions to review

- **The reserve is not just the measured draw.** Measured GPU kW alone is
  unsafe: an idle tier would hand its headroom to miners, and the next job
  start would step past it in milliseconds. Measurement raises the reserve
  above the limits (a GPU can overshoot its averaged cap). It lowers the
  reserve only when the limits are actually lowered, by a pre-cap.
- **Miners are frozen while a pre-cap releases.** Otherwise they would restore
  into the capped space and then be shed again at every step.
- **Default `GPU_RELEASE_STEP_KW` = 50 kW.** The model's one-genset step test
  dips to 59.16 Hz on a step of 10 % of rating and to 56.02 Hz on 25 %. Keep
  the step at or below 10 % of one set.
- Battery link loss is treated as stale data (a conservative shed), not as a
  FAULT trip.

## Tests

`python3 -m pytest`: **143 passed, 1 failed** (was 104 passed, 1 failed). The
failure is the known `test_lab_film_supports_range_requests` (missing video).
New: SunSpec 9, GPU backends 9, genset capacity 4, AI-tier controller/API 17
= 39. `flake8 app tests`: clean. `pydocstyle app`: no new findings.

## Limitations

- **All mocked.** No driver has run against a real DSE/ComAp panel, SunSpec
  PCS, `nvidia-smi` on a GPU host, or a BMC. The capacity register addresses
  are site-specific and unverified. The SunSpec power sign and scale on the
  real PCS must be checked with a known charge/discharge.
- `nvidia-smi -pl` needs root. It is reset on reboot or driver reload, and its
  latency is unmeasured. A failed GPU read leaves the cap where it is, which
  holds the tenant's job capped until the reading is fresh again.
- One `nvidia-smi` host per controller. A multi-server tier needs aggregation
  or Redfish capping, and neither is built.
- GPU and battery reads are blocking, inside the 1 s loop, with 2 s timeouts
  for the GPU reads. A hung read delays that tick.
- No driver reads the 81U relay or the miner-feeder breaker. After a stage-1
  trip, Mithra does not know to hold the miners asleep until reclose.
- `POST /api/gpu/precap` is unauthenticated, like the rest of the API. Anyone
  on the network can cap the tenant's GPUs. Keep it behind the VPN.
- The pre-cap ramp and the measured-reserve rule are unit-tested. They are not
  simulated in `model.mjs`.
- The pre-existing `RealPlc` (bench driver, not used in LIVE) still passes
  `slave=` and will fail the same way on pymodbus 3.13. It is left as is.
