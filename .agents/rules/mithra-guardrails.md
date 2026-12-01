# Mithra guardrails (workspace rule)

Mithra is supervisory control software for islanded gas-powered sites where Bitcoin miners act as the reserve for a firm AI (GPU) tier. Read `MITHRA-STATUS-AND-GAPS.md` and `docs/AI-TIER-REFERENCE.md` before planning any change.

## Safety boundaries (never cross)
- Mithra is supervisory only. Fast protection belongs to hardware (genset controllers, 81U relays, grid-forming battery). Never write code that presents Mithra as a protection function or bypasses a hardware trip.
- Never send commands to real equipment. LIVE mode, real Modbus hosts, real miners and real GPUs are out of scope; use the simulators and the emulated Modbus server.
- Never shed or power-cap GPUs as a substitute for protection. In a fault, miners are shed first; GPU power caps are used only before known load steps.
- Keep `legacy` as the default control policy. Changing the default, a safety threshold or a failsafe needs Ali's explicit approval, stated in the plan.
- Stale or missing data must lead to a conservative action (hold, then shed miners), never to adding load.

## Engineering rules
- Python 3, FastAPI, pytest. Keep `python -m pytest` fully green and `flake8 app tests` clean before declaring a task done.
- Minimal, surgical changes; no reformatting of untouched code; no new dependencies without stating why in the plan.
- Every new driver gets mock-based tests and a simulated backend behind the same interface.
- One plant model: once `app/sim/plant.py` exists, all simulations, replays and acceptance tests use it.
- Numbers shown on any page, report or README are labelled "synthetic model, indicative parameters" until they come from site data. Never invent customers, test results or metrics.

## Working method
- Start each task with a plan artifact that lists the files to change and the test that proves it.
- End each task with a walkthrough: what changed, test counts, what still needs real hardware.
- Use the browser agent only for local pages (dashboard, replay, site preview) and for mithracompute.com read-only checks.
