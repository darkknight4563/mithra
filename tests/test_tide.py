"""Tests for Tide — Mithra's power-following batch-inference governor.

Covers:
  1. SQLite store-and-forward durability, crash recovery, and gzip transport.
  2. Mocked HTTP adapters for vLLM, SGLang, llama.cpp, and Colibri (+ Simulated).
  3. Merit-order economic dispatcher (tokens vs hash vs idle spill).
  4. 1 s headroom governor safety boundaries (stale pause, fault pause without
     GPU fault-capping, bounded ramp, chunked-prefill cap, async drain).
  5. OpenAI Batch-compatible REST endpoints + Mithra RBAC enforcement.
  6. Closed-loop ``app/sim/plant.py`` replay proof and CLI report generation.
"""

from __future__ import annotations

import gzip
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.routers import tide as tide_router
from app.services.gpu import SimulatedGpuTier
from app.tide import (
    ColibriWorker,
    DispatchConfig,
    HeadroomSignal,
    LlamaCppWorker,
    MeritOrderDispatcher,
    SglangWorker,
    SimulatedInferenceWorker,
    TideGovernor,
    TideStore,
    VllmWorker,
    build_worker,
    inference_usd_per_kwh,
    mining_usd_per_kwh,
)
from app.tide.cli import main as tide_cli_main
from app.tide.replay import PROVENANCE, run_tide_replay


def _sample_jsonl(n: int = 3) -> bytes:
    lines = []
    for i in range(1, n + 1):
        lines.append(
            json.dumps(
                {
                    "custom_id": f"req-{i}",
                    "method": "POST",
                    "url": "/v1/chat/completions",
                    "body": {
                        "model": "qwen3-coder-30b-a3b",
                        "messages": [{"role": "user", "content": f"Summarize batch item {i}"}],
                        "max_tokens": 64,
                    },
                }
            )
        )
    return ("\n".join(lines) + "\n").encode("utf-8")


def test_store_durability_crash_recovery_and_gzip(tmp_path):
    """Queued batch items survive restart and recover cleanly from in_flight."""
    db = tmp_path / "tide.db"
    store = TideStore(str(db))

    # Upload gzip-compressed JSONL (Starlink uplink mode)
    gz_in = gzip.compress(_sample_jsonl(3))
    frec = store.save_file("jobs.jsonl.gz", gz_in, purpose="batch")
    assert frec.id.startswith("file_")
    assert frec.bytes == len(_sample_jsonl(3))

    job = store.create_batch(frec.id, completion_window="24h")
    assert job.request_counts == {"total": 3, "completed": 0, "failed": 0}

    claimed = store.claim_pending_items(2)
    assert len(claimed) == 2
    assert store.queue_depth()["in_flight"] == 2
    store.close()

    # Reopen store simulating process restart after site power/link outage
    store2 = TideStore(str(db))
    assert store2.queue_depth()["in_flight"] == 0
    assert store2.queue_depth()["pending"] == 3

    # Complete all 3 items and verify output JSONL + gzip export
    items = store2.claim_pending_items(5)
    assert len(items) == 3
    for it in items:
        store2.complete_item(
            it.id,
            response_body={"choices": [{"message": {"content": "ok"}}]},
            prompt_tokens=100,
            completion_tokens=200,
            energy_wh=0.01,
        )
    done = store2.get_batch(job.id)
    assert done is not None
    assert done.status == "completed"
    assert done.output_file_id is not None
    assert done.request_counts == {"total": 3, "completed": 3, "failed": 0}

    gz_out = store2.get_file_content(done.output_file_id, compress=True)
    assert gz_out is not None
    raw_out = gzip.decompress(gz_out).decode("utf-8").strip().splitlines()
    assert len(raw_out) == 3
    assert json.loads(raw_out[0])["custom_id"] == "req-1"
    assert store2.measured_tokens_per_kwh() == pytest.approx(30_000_000.0, rel=0.01)
    store2.close()


def test_worker_adapters_with_mock_http_transport():
    """vLLM, SGLang, llama.cpp, and Colibri adapters speak OpenAI HTTP offline."""
    seen_paths: list[str] = []
    seen_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        if request.method == "GET":
            return httpx.Response(200, json={"status": "ok", "data": []})
        body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(body)
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-test",
                "choices": [{"message": {"role": "assistant", "content": "done"}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 150},
            },
        )

    transport = httpx.MockTransport(handler)
    req_body = {"model": "qwen3-coder-30b-a3b", "messages": [{"role": "user", "content": "hi"}]}

    async def _run():
        async with httpx.AsyncClient(transport=transport) as client:
            for kind, cls in [
                ("VLLM", VllmWorker),
                ("SGLANG", SglangWorker),
                ("LLAMACPP", LlamaCppWorker),
                ("COLIBRI", ColibriWorker),
            ]:
                w = build_worker(kind, base_url="http://mock-worker:8000", client=client)
                assert isinstance(w, cls)
                assert await w.health() is True
                res = await w.infer(req_body, allocated_kw=100.0)
                assert res.prompt_tokens == 50
                assert res.completion_tokens == 150
                assert res.energy_wh > 0

            # Colibri clamps concurrency to 16 KV-slots
            col = build_worker("COLIBRI", base_url="http://mock-worker:8000", client=client)
            col.set_concurrency(64)
            assert col.max_concurrency == 16

    import asyncio

    asyncio.run(_run())
    assert "/v1/models" in seen_paths  # Colibri health probe
    assert "/health" in seen_paths  # vLLM / SGLang / llama.cpp health probe
    # vLLM adds priority hint in extra_body
    assert seen_payloads[0]["extra_body"]["priority"] == 1


def test_merit_order_dispatcher_tokens_vs_hash_and_idle_spill():
    """Dispatcher routes kW to higher-paying load and spills idle AI to miners."""
    # Sanity-check mining USD/kWh at $25.57/PH/day (29 Nov 2026)
    rev_s21 = mining_usd_per_kwh(25.57, 13.5, pool_fee=0.025)
    rev_s19 = mining_usd_per_kwh(25.57, 30.0, pool_fee=0.025)
    assert 0.070 < rev_s21 < 0.082
    assert 0.030 < rev_s19 < 0.038

    # Batched H100 tokens at 45M tok/kWh * $0.135/M ~= $6.075/kWh
    rev_tok = inference_usd_per_kwh(45_000_000.0, 0.135)
    assert rev_tok == pytest.approx(6.075, rel=0.01)

    disp = MeritOrderDispatcher(DispatchConfig(ai_max_kw=480.0, miner_max_kw=1300.0))

    # 1. Queue has work and tokens beat hash -> AI filled first, miners get residual
    d_tok = disp.allocate(1000.0, queue_has_work=True)
    assert d_tok.winner == "tokens"
    assert d_tok.ai_target_kw == 480.0
    assert d_tok.miner_target_kw == 520.0

    # 2. Queue empty -> AI drops to floor (0 kW), miners get all 1000 kW
    d_idle = disp.allocate(1000.0, queue_has_work=False)
    assert d_idle.winner == "idle_ai_to_hash"
    assert d_idle.ai_target_kw == 0.0
    assert d_idle.miner_target_kw == 1000.0

    # 3. High GPU amortisation flips merit order to hash
    disp.update_config(gpu_amortisation_usd_per_kwh=7.0)
    d_hash = disp.allocate(1000.0, queue_has_work=True)
    assert d_hash.winner == "hash"
    assert d_hash.miner_target_kw == 1000.0
    assert d_hash.ai_target_kw == 0.0


def test_governor_safety_boundaries_and_drain():
    """Governor pauses on stale/fault without fault-capping GPUs, ramps cleanly."""
    store = TideStore(":memory:")
    frec = store.save_file("q.jsonl", _sample_jsonl(4))
    job = store.create_batch(frec.id)

    worker = SimulatedInferenceWorker(joules_per_token=0.08)
    gpu = SimulatedGpuTier(gpus=8, demand_w=500.0, min_limit_w=200.0, default_limit_w=700.0)
    gov = TideGovernor(store, worker, gpu_tier=gpu, stale_after_s=5.0, ramp_safety_factor=0.2)

    # 1. Stale signal -> conservative pause, never adds load
    old_ts = datetime.now(timezone.utc) - timedelta(seconds=15)
    dec_stale = gov.evaluate(HeadroomSignal(timestamp=old_ts, available_headroom_kw=1000.0))
    assert dec_stale.stale is True
    assert dec_stale.admitting is False
    assert dec_stale.max_concurrency == 0

    # 2. Fault / 52-M open -> pauses admission AND does NOT cap GPU as protection
    gpu.set_power_limit_w(700.0)
    dec_fault = gov.evaluate(
        HeadroomSignal(available_headroom_kw=1000.0, breaker_52m_open=True, bus_hz=58.2)
    )
    assert dec_fault.admitting is False
    assert dec_fault.gpu_limit_w is None
    assert gpu.limit_w == 700.0  # untouched during fault!

    # 3. Healthy signal -> bounded ramp-up and drains queue to completion
    dec_ok = gov.evaluate(
        HeadroomSignal(available_headroom_kw=1200.0, genset_ramp_kw_s=375.0, bus_hz=60.0)
    )
    assert dec_ok.admitting is True
    assert 0 < dec_ok.ramped_ai_kw <= 75.0  # 375 * 0.2 = 75 kW max 1s step
    assert dec_ok.max_concurrency >= 1

    import asyncio

    drained = asyncio.run(gov.drain_once())
    assert drained == 4
    done = store.get_batch(job.id)
    assert done is not None
    assert done.status == "completed"
    assert store.measured_tokens_per_kwh() is not None
    store.close()


def test_openai_batch_api_endpoints_and_rbac(monkeypatch):
    """OpenAI /v1/files, /v1/batches, and /api/tide endpoints obey Mithra RBAC."""
    tide_router.tide_store.reconfigure(":memory:")
    monkeypatch.setattr(settings, "api_auth_enabled", True)
    monkeypatch.setattr(settings, "api_readonly_tokens", "ro-tok")
    monkeypatch.setattr(settings, "api_control_tokens", "ctrl-tok")

    with TestClient(app) as client:
        # Read-only token cannot upload files
        r_deny = client.post(
            "/v1/files",
            content=_sample_jsonl(2),
            headers={"Authorization": "Bearer ro-tok"},
        )
        assert r_deny.status_code == 403

        # Control token uploads multipart JSONL without python-multipart
        r_up = client.post(
            "/v1/files",
            files={"file": ("batch.jsonl", _sample_jsonl(2), "application/jsonl")},
            data={"purpose": "batch"},
            headers={"Authorization": "Bearer ctrl-tok"},
        )
        assert r_up.status_code == 200
        file_id = r_up.json()["id"]

        # Read-only token can fetch compressed content
        r_gz = client.get(
            f"/v1/files/{file_id}/content?compress=gzip",
            headers={"Authorization": "Bearer ro-tok"},
        )
        assert r_gz.status_code == 200
        assert len(r_gz.content) > 0

        # Control token creates batch
        r_batch = client.post(
            "/v1/batches",
            json={"input_file_id": file_id, "completion_window": "24h"},
            headers={"Authorization": "Bearer ctrl-tok"},
        )
        assert r_batch.status_code == 200
        batch_id = r_batch.json()["id"]
        assert r_batch.json()["request_counts"]["total"] == 2

        # Read-only token reads batch + tide status
        r_get = client.get(
            f"/v1/batches/{batch_id}",
            headers={"Authorization": "Bearer ro-tok"},
        )
        assert r_get.status_code == 200
        r_st = client.get("/api/tide/status", headers={"Authorization": "Bearer ro-tok"})
        assert r_st.status_code == 200
        assert r_st.json()["provenance"] == PROVENANCE

        # Control token updates merit-order dispatch config and cancels batch
        r_cfg = client.post(
            "/api/tide/dispatch-config",
            json={"hashprice_usd_ph_day": 24.0, "token_price_usd_per_m": 0.14},
            headers={"Authorization": "Bearer ctrl-tok"},
        )
        assert r_cfg.status_code == 200
        assert r_cfg.json()["config"]["hashprice_usd_ph_day"] == 24.0

        r_cancel = client.post(
            f"/v1/batches/{batch_id}/cancel",
            headers={"Authorization": "Bearer ctrl-tok"},
        )
        assert r_cancel.status_code == 200
        assert r_cancel.json()["status"] == "cancelled"


def test_plant_replay_proof_and_cli(tmp_path):
    """Tide replay on app/sim/plant.py reduces burst excursions and rides out sag/trip."""
    report = run_tide_replay()
    assert report.provenance == PROVENANCE
    assert len(report.scenarios) == 4
    s_unreg, s_tide_burst, s_sag, s_trip = report.scenarios

    # Tide ramp-governed bursty arrivals cut bus frequency excursion vs unregulated
    assert s_tide_burst.survived is True
    assert s_tide_burst.max_freq_excursion_hz < s_unreg.max_freq_excursion_hz
    assert s_tide_burst.batch_completion_pct == 100.0
    assert s_tide_burst.tokens_per_kwh > 10_000_000.0

    # Fuel-gas sag survives cleanly and hybrid beats hash-only baseline
    assert s_sag.survived is True
    assert s_sag.freq_nadir_hz >= 59.5
    assert s_sag.total_revenue_usd > s_sag.mining_only_baseline_usd

    # Genset trip with 81U + 500 kW BESS + Tide pause/resume survives above 57 Hz
    assert s_trip.survived is True
    assert s_trip.freq_nadir_hz >= 57.0

    # CLI writes both JSON and HTML with synthetic provenance notice
    rc = tide_cli_main(["replay", "--out-dir", str(tmp_path)])
    assert rc == 0
    html_text = (tmp_path / "tide-replay-report.html").read_text(encoding="utf-8")
    assert PROVENANCE.upper() in html_text
    json_data = json.loads((tmp_path / "tide-replay-report.json").read_text(encoding="utf-8"))
    assert json_data["provenance"] == PROVENANCE
