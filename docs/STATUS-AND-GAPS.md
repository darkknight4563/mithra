# Mithra: status, caveats and gap-closing plan
*1 December 2026 · for Ali, and as the brief for coding agents (Google Antigravity)*

## 1. What Mithra is now
Mithra is the **engineering and control partner that lets Bitcoin hosts on islanded or behind-the-meter gas add a firm AI tier**. The miners become the reserve that absorbs every disturbance, so the GPUs get a steady supply. Mithra owns no sites and no GPUs. The host, an investor or the tenant owns the GPUs. Revenue comes in three steps: a readiness study (USD 38.5k), integration (USD 55k per site up to 1.5 MW of AI load, plus USD 20k per further MW) and a licence (USD 20k per MW of AI load per year).

How we got here (28 Nov 2026), and why the other routes were dropped:
1. **Software licence to flare-gas sites.** The serviceable market was about USD 4.7M a year and the best case about USD 0.55M ARR by year 3. Too small.
2. **Bootstrap with paid studies.** Kept as the first revenue step. SkatteFUNN turned out to be worth about NOK 30k net, because the hours of an ENK owner count for nothing.
3. **Develop and operate our own sites.** No basin is open to a newcomer. Owning GPUs gives about 5% IRR. Unblock already runs exactly this model in Patagonia.
4. **Control partner for Bitcoin hosts adding AI** (current). Almost no capital needed, and the only route the evidence supports.

## 2. What exists today

### Product: github.com/darkknight4563/mithra (public, MIT, `main` at b181dcc)
| Component | State |
|---|---|
| FastAPI controller, REST + WebSocket, dashboard, Docker/Render config | Working in SIMULATION mode |
| `legacy` policy (default): 10 s loop, one miner per tick, frequency classes | Unchanged; known to fail fuel sags and to go blind behind a battery |
| `target` policy (opt-in): 1 s loop, sheds to a target set by engine headroom, fuel-limited capacity and battery state in one tick; bounded restore; sheds on stale data and when a battery masks a deficit | Unit-tested against simulations |
| Genset driver: Modbus TCP, RegisterMap presets (generic; DSE GenComm *unverified*; ComAp via overrides), units online and available kW | Mock-tested; pymodbus 3.13 `device_id=` fix included |
| Battery driver: SunSpec Modbus (power, state of charge) | Mock-tested; sign convention unverified |
| GPU tier driver: `nvidia-smi` power read and caps, pre-job cap with stepped release; Redfish backend is a stub | Mock-tested; needs root on a real host |
| Miner fleet: cgminer API, Braiins OS pause/resume, LuxOS curtail, stock firmware read-only | Mock-tested |
| Read-only site endpoints (battery, GPU tier, capacity) | Done |
| ROI/economics engine (`economics.py`) and the Island Lab at `/lab` | From the earlier flare-gas positioning |
| Tests | **144 pass on `main`**, flake8 clean |
| `docs/AI-TIER-REFERENCE.md` | Reference architecture, signal list, who owns protection, three acceptance tests |

### Engineering evidence (Downloads\Mithra\output\Andrew-Webber-Package)
- **Island-bus model** (`model.mjs`): aggregate swing equation, isochronous PI governors (0.6 s lag, 25 %/s ramp on new load, turbo memory, anti-windup), grid-forming battery droop, 81U relay. Reference site: 2 × 1.5 MW gensets, 680 kW AI load, 1.31 MW miners.
- **Results:**
  - A genset trip loses the bus in **0.32 s**, so software alone can't save it. Survival needs about **700 kW of battery**, or an **81U relay plus about 400 kW**.
  - AI training swings push the bus between **59.1 and 60.6 Hz** without a battery.
  - In a fuel sag, the 10 s loop loses the bus at **58 s**; the 1 s loop holds **59.9–60.1 Hz**.
- **Deliverables:** an interactive replay (HTML) and a 3-page engineering note (PDF).

### Commercial
| Item | State |
|---|---|
| Offer, host economics, break-even (`launch\gtm\offer.md`, `economics.py`) | Done. Per MW of AI load the host nets about USD 294k a year; break-even is about **USD 95.6/kW-month** |
| Hosts list (`launch\gtm\hosts.md`) | New West Data, Aurora AZ, NYDIG, MARA/NGON, 360 Energy and others, with dated sources |
| Channels (`channels.md`) | Hydra Host (demand and GPU financing), Luxor |
| Outreach drafts (`outreach.md`) | Top hosts and channels, plus the 7 Dec follow-up to Andrew Webber |
| Sent | **1 email: Andrew Webber (DPO), 28 Nov, from Outlook.** No reply yet |
| Investors (`operate\investors.md`) | 43 rows; all but Antler and Entrepreneur First need an AS |
| Antler Nordics | **Submitted 28 Nov** |
| Pitch deck | 10 slides (claude.ai artifact) |
| Website | **Live at mithracompute.com** (Cloudflare Pages, project `mithra`): host calculator matching `economics.py`, replay, PDF without phone number |
| Weekly pipeline check | Runs Mondays 07:31. **First run (30 Nov) lasted 3 s and wrote no report** |

## 3. Caveats (be honest about these everywhere)
1. **Every number is synthetic.** No real site data has been seen. The model's inertia (H = 1.0 s) is generous, so real sites are likely worse.
2. **No customer, letter of intent or reply yet.** One email sent.
3. **The price gap is the biggest commercial risk.** Grid-connected miner-grade GPU hosting sells at about USD 51–55/kW-month. An AI tier on an island needs about USD 96 to beat mining. We have to sell firmness and power that's available now, not price.
4. **No public evidence that NYDIG or MARA plan AI at gas sites.** Luxor publishes no GPU-financing product, only financing against hashrate.
5. **Company:** ENK only (no AS), solo founder, no protection engineer, no co-founder.
6. **Patents:** Upstream Data holds granted patents on mining at oil and gas sites. Freedom-to-operate is unchecked.
7. **Software not yet proven on hardware:**
   - register maps (DSE/ComAp/engine derate), battery sign and scaling, and `nvidia-smi -pl` access are all unverified;
   - no relay or breaker-status driver, and Redfish capping is unbuilt;
   - no data logging or historian, and no calibration pipeline (the study product itself doesn't exist as code yet);
   - **the API has no authentication**;
   - single process, and a log buffer of 200 entries truncates the demo history;
   - the dashboard and ROI page still reflect the old flare-gas pitch.
8. **Operations:** Outlook-to-Gmail forwarding isn't set up, so the weekly check can't see replies; that check produced nothing on 30 Nov; www.mithracompute.com doesn't exist.

## 4. Where competitors are ahead
| Competitor type | Examples | What they have that Mithra lacks |
|---|---|---|
| Owner-operators | Unblock (25 MW, 4 sites, 4-year record), Crusoe/NYDIG | Operating history, GPU customers, proof that interruptible load firms AI |
| Modular builders | Giga, Torus Foundry, Upstream Data | Hardware, factories, hundreds of deployments; Torus's storage smoothing is in the field |
| GPU-side flexibility | Emerald AI | Integration with GPU schedulers and NVIDIA, live demos on real clusters |
| Miner fleet software | Luxor Commander, Foreman, Braiins | Fleet management at scale across many firmware types, measured curtailment |
| OEM controls | Wärtsilä GEMS, Caterpillar, ComAp | Certified, field-proven, sold together with the engines |
| GPU channels | Hydra Host | Demand and financing |

**Mithra's open slot:** no one sells a vendor-neutral, miner-aware supervisory layer for *existing* Bitcoin islands adding AI, with the engineering shown openly. To defend that slot, Mithra needs to (a) turn the study into a product, (b) prove the loop on real Modbus and a real cluster, and (c) get one site's data.

## 5. Plan to close the gaps
### A. Engineering (Antigravity tasks, in order; each must keep all tests green)
1. **Study engine: calibration from site data.** Import CSV or historian exports (bus Hz and per-genset kW at 20–100 ms, feeder kW, curtail command timestamps, battery power and charge, GPU power at ≥10 Hz, fuel pressure). Fit H, governor lag, load acceptance and miner release latency. Re-run the three events. Output an HTML/PDF study report.
   *Done when:* it recovers the parameters of synthetic data generated by the plant model to within 10%, and produces a report from a sample dataset.
2. **One plant model in Python.** Port `model.mjs` to `app/sim/plant.py` (the same equations and defaults), as the single source of truth for the study, the replay and the controller tests.
   *Done when:* it matches `model.mjs` outputs to within 0.05 Hz on all events.
3. **Closed-loop tests in CI.** Run the controller (`target` policy) against the plant model at 1 s, and the fast layer at 2 ms.
   *Done when:* CI asserts the three acceptance tests (trip, AI step, fuel sag) with the pass criteria in `docs/AI-TIER-REFERENCE.md`.
4. **Real Modbus in the loop.** A pymodbus server that emulates DSE GenComm, ComAp and SunSpec registers, fed by the plant model. The controller talks real Modbus TCP to it.
   *Done when:* the same acceptance tests pass over the wire.
5. **Relay and breaker driver.** Read 81U and feeder breaker status (Modbus first, DNP3 later). Block reclose until the miners are confirmed asleep.
6. **GPU side.** Use DCGM instead of `nvidia-smi`; build the Redfish caps; add pre-job cap hooks for Kubernetes and Slurm.
   *Done when:* a demo shows a training job held at its cap and released in steps against a simulated headroom signal.
7. **Miner side.** Per-block shedding. Log command-to-meter release latency per firmware (this answers the question put to Andrew Webber). Add the Whatsminer API.
8. **Security.** API tokens with separate read-only and control roles, an audit log of every control action, outbound-only telemetry, configuration validation at startup.
9. **Storage and host dashboard.** A time-series store (SQLite to start), a dashboard rebuilt for the AI-tier host view (firm band, reserve, battery, events) that replaces the old flare-gas ROI hero, and alerts.
10. **Reliability.** A watchdog with a defined safe state if the controller dies (miners held, never GPUs shed by software), a restart policy, and the log buffer fixed.
11. **Commissioning tool.** A CLI that runs the site acceptance tests with a human holding the stop, and writes a signed test report.

### B. Founder (not code)
1. Set up Outlook-to-Gmail forwarding, and check the Monday task with your computer on.
2. Send the first emails: Hydra Host and New West Data. Follow up with Andrew Webber from 7 Dec, from Outlook.
3. Find a protection or power-systems engineer as advisor. It's the biggest credibility gap.
4. Run a freedom-to-operate check against the Upstream Data patents before the first integration.
5. Register the AS when the first study or Antler says yes.
6. Get one GPU tenant's indicative price for firm remote capacity. This settles the price gap.

## 6. Rules for coding agents working on this repo
See `.agents/rules/mithra-guardrails.md`. In short: Mithra is supervisory only; never weaken protection or make `target` the default without Ali's approval; never touch real hardware; tests and flake8 must stay green; every number on a page or report is labelled "synthetic model" until site data exists.
