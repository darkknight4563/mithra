# Target control policy (opt-in)

## Why

The synthetic island-bus model (`/home/claude/mithra/model.mjs`, reference site:
2 × 1.5 MW gensets, 680 kW priority AI + aux, 1.31 MW miners) shows two
failures of the current loop (10 s, one miner per tick, mostly frequency):

- Fuel-gas sag (3.0 to 1.8 MW over 60 s): the bus is lost 58 s in (t = 68.2 s,
  event at 10 s). The model's `target` policy at 1 s holds 59.90–60.10 Hz with
  no battery. Re-run on 28 Nov 2026, same figures as the brief.
- With a grid-forming battery holding frequency up, a frequency-only rule never
  sheds, and the bus dies when the battery empties (about 61 min, per the brief).

## What changed

| File | Change |
|---|---|
| `app/config.py` | `CONTROL_POLICY` (`legacy` default, `target`), `GENSET_RATED_KW`, `GENSETS_INSTALLED`, `RESERVED_PRIORITY_KW`, `RESTORE_RAMP_KW`, `STALE_AFTER_S`, `STALE_TARGET_KW`, `BESS_BACKEND` (`NONE`/`SIMULATED`), `BESS_DISCHARGE_THRESHOLD_KW`, `BESS_DISCHARGE_SECONDS`, `BESS_MIN_SOC_PCT`. `LOOP_INTERVAL` now validated `>= 1`. |
| `app/models.py` | `PlcReading.units_online` / `fuel_limited_kw` (optional, excluded from the wire so `/api/plc/latest` is unchanged). New `BessReading` (power kW, + = discharge; SOC %). `ControllerState` gains `control_policy`, `target_kw`, `bess_kw`, `bess_soc_pct`, `data_stale`. |
| `app/services/bess.py` (new) | `BessInterface`, `SimulatedBess` (settable power/SOC), `get_bess()` → None when no battery. |
| `app/services/controller.py` | Pure `miner_target_kw()`; `Controller.available_capacity_kw()`; `_tick_target()`. `tick()` branches to it after the shared fault/TRIP failsafes; legacy path untouched. No post-change stagger under `target`. `build_controller` wires the new settings. |
| `app/schemas.py` | State DTO adds `controlPolicy`, `targetKw`, `bessKw`, `bessSocPct`, `dataStale`; `ConfigUpdate` loop interval `ge=1`. |
| `tests/test_target_policy.py` (new) | 12 tests (below). |
| `README.md` | "Control policies" section (supervisory vs hardware); `bess.py` in layout. |

### Target policy, per tick

1. `capacity = GENSET_RATED_KW × units_online` (all installed if not reported), capped by
   `fuel_limited_kw` if reported. No rating → measured generator kW (simulator only).
2. Battery deficit = discharge kW once it has stayed above the threshold for
   `BESS_DISCHARGE_SECONDS`; any dip below the threshold restarts the timer.
3. `target = BUFFER_FACTOR × capacity − RESERVED_PRIORITY_KW`; with a deficit,
   `target = min(target, current miner load) − deficit`; clamp to `[0, fleet max]`.
4. Stale (genset or battery reading older than `STALE_AFTER_S`): `target = STALE_TARGET_KW`, no restores.
5. Frequency LOW: target cut by one ramp step below current load (backup signal).
6. Shed lowest-priority ON/BOOTING miners until load ≤ target, all in one tick.
7. Otherwise restore in priority order, at most `RESTORE_RAMP_KW` per tick, staying
   ≤ `target × (1 − HYSTERESIS)`, only if not stale, frequency OK/N/A, battery not
   discharging and SOC ≥ `BESS_MIN_SOC_PCT`.

## Decisions to review

- **Headroom factor = existing `BUFFER_FACTOR`** (no new knob), so the dashboard slider
  drives both policies. The model uses 0.85; the default stays 0.90.
- **Battery correction is applied against current miner load, not rated headroom.** A
  literal `0.85 × rated − reserved − discharge` does not shed at the reference site
  (1870 − 300 kW is still above the 1310 kW fleet), because rated capacity hides a
  fuel sag that nobody reports. Cutting to `load − discharge` is what makes the
  battery-masking case shed.
- `STALE_TARGET_KW` defaults to 0 (shed everything; gas goes to flare), in line with
  the existing failsafe philosophy. Set it to an N−1 figure (595 kW at the reference
  site) if that is too blunt.

## Tests

`python3 -m pytest -q`: **104 passed, 1 failed** (was 92 passed, 1 failed). The failure
is the known `test_lab_film_supports_range_requests` (missing video asset).
`flake8 app tests`: clean. `pydocstyle app`: same 16 pre-existing findings as before, none new.

New tests: the target formula against the model's reference-site numbers; capacity
from rating/units/fuel limit; one-tick multi-miner shed, lowest priority first; bounded
restore stopping under target; restore blocked by HOLD frequency and by low SOC;
battery masking (20 kW sustained discharge at a steady 59.76 Hz on a 60 Hz bus: target
policy sheds ≥ 20 kW, while the legacy controller on the same frequency does not shed);
a short discharge does not shed; stale genset data sheds to the conservative target and
then holds; a stale battery reading counts as stale; the failsafe still fires; default
policy is legacy, and loop interval accepts 1 and rejects 0.

## Limitations

- **Supervisory only.** No loop speed saves the bus on a genset trip (0.32 s collapse in
  the model). That needs an 81U relay on the miner feeder and/or a grid-forming battery.
- **No hardware inputs for the new signals yet.** No genset driver fills `units_online`
  or `fuel_limited_kw`, and there is no real BESS driver (`SimulatedBess` only). In LIVE
  mode the target policy today runs on rating × installed units, which **will not see a
  tripped unit or a fuel sag** until those registers are mapped.
- Without `GENSET_RATED_KW`, capacity = measured generator kW. On real hardware that is
  load, not capacity, so the policy degenerates. Set the rating.
- Staleness only bites if a source returns an old timestamp. The current drivers stamp
  at read time and report link loss as FAULT (the failsafe).
- The battery-deficit rule and the SOC gate are not in `model.mjs` (its target policy has
  no battery term). They are unit-tested, not simulated against the swing model.
- `RESTORE_RAMP_KW` must be at least one miner's kW or nothing is ever restored.
- The dashboard does not display the new state fields yet; they are only in the API.
- README test counts ("89 tests") were already stale before this change and were left as is.
