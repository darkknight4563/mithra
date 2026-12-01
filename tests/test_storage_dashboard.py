"""Tests for SQLite historian, alert engine, history/alerts API, and AI-tier dashboard."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models import TelemetrySample
from app.services.controller import Controller
from app.services.miners import MinerService
from app.services.relay import SimulatedRelay
from app.services.storage import AlertEngine, TimeSeriesStore, historian_store

from .conftest import FakeClock
from .test_target_policy import T0, SitePlc


def test_sqlite_store_persists_to_disk_exports_csv_and_prunes(tmp_path):
    """TimeSeriesStore persists samples across reopens, exports CSV, and prunes old rows."""
    db_file = tmp_path / "historian.db"
    store = TimeSeriesStore(db_file)
    t_old = datetime(2026, 11, 1, 0, 0, 0, tzinfo=timezone.utc)
    t_new = datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)

    store.record_sample(
        TelemetrySample(
            timestamp=t_old,
            generator_kw=2100.0,
            frequency_hz=60.0,
            priority_kw=680.0,
            mining_load_kw=1200.0,
            decision="NONE",
        )
    )
    store.record_sample(
        TelemetrySample(
            timestamp=t_new,
            generator_kw=1850.0,
            frequency_hz=59.95,
            priority_kw=680.0,
            mining_load_kw=950.0,
            bess_kw=12.5,
            bess_soc_pct=52.0,
            decision="REMOVE",
        )
    )
    store.close()

    # Reopen from disk to prove persistence.
    reopened = TimeSeriesStore(db_file)
    try:
        items = reopened.query_samples(limit=10)
        assert len(items) == 2
        assert items[0].generator_kw == pytest.approx(2100.0)
        assert items[1].bess_kw == pytest.approx(12.5)
        assert items[1].decision == "REMOVE"

        csv_text = reopened.export_csv(limit=10)
        assert "timestamp,bus_hz,gen_kw,miner_feeder_kw" in csv_text
        assert "1850.00" in csv_text

        removed = reopened.prune_older_than(t_new.timestamp() - 60.0)
        assert removed == 1
        assert len(reopened.query_samples(limit=10)) == 1
    finally:
        reopened.close()


def test_alert_engine_raises_deduplicates_resolves_and_acknowledges():
    """AlertEngine raises alerts on faults/relay/underfreq, deduplicates, and resolves."""
    store = TimeSeriesStore(":memory:")
    engine = AlertEngine(store)
    clock = FakeClock()

    def now():
        return T0 + timedelta(seconds=clock())

    plc = SitePlc(now)
    relay = SimulatedRelay(breaker_52m_closed=True)
    ctrl = Controller(
        plc=plc,
        miners=MinerService(boot_seconds=0),
        buffer_factor=0.85,
        hysteresis=0.05,
        loop_interval=1,
        nominal_hz=60.0,
        control_policy="target",
        genset_rated_kw=60.0,
        gensets_installed=2,
        reserved_priority_kw=20.0,
        relay=relay,
        alerts=engine,
        now=now,
    )

    # Healthy tick -> sample persisted, no active alerts.
    ctrl.tick()
    assert len(store.query_samples()) == 1
    assert store.list_alerts(active_only=True) == []

    # 81U opens 52-M + low Hz -> RELAY_52M_OPEN + UNDER_FREQUENCY raised.
    plc.hz = 58.8
    relay.trip_81u = True
    relay.breaker_52m_closed = False
    clock.advance(1.0)
    ctrl.tick()
    active = store.list_alerts(active_only=True)
    codes = {a.code for a in active}
    assert "RELAY_52M_OPEN" in codes
    assert "UNDER_FREQUENCY" in codes

    # Second tick updates existing active alerts without duplicating them.
    clock.advance(1.0)
    ctrl.tick()
    assert len([a for a in store.list_alerts(active_only=True) if a.code == "RELAY_52M_OPEN"]) == 1

    # Acknowledge the relay alert.
    active_now = store.list_alerts(active_only=True)
    relay_alert = next(a for a in active_now if a.code == "RELAY_52M_OPEN")
    acked = store.acknowledge_alert(relay_alert.id)
    assert acked is not None and acked.acknowledged is True

    # Recover -> alerts resolve automatically.
    plc.hz = 60.0
    relay.trip_81u = False
    relay.breaker_52m_closed = True
    clock.advance(1.0)
    ctrl.tick()
    assert store.list_alerts(active_only=True) == []


def test_history_alerts_and_ai_tier_dashboard_endpoints():
    """REST endpoints serve history, CSV export, alerts/ack, and rebuilt AI-tier dashboard."""
    alert = historian_store.raise_alert("WARN", "TEST_ALERT", "Synthetic test alert")
    with TestClient(app) as client:
        # Dashboard serves AI-tier host view with mandatory synthetic provenance banner.
        page = client.get("/")
        assert page.status_code == 200
        html = page.text
        assert "AI-Tier Host View" in html
        assert "synthetic model, indicative parameters" in html
        assert "Firm AI Band" in html
        assert "81U Relay" in html

        # History endpoint + CSV download.
        hist = client.get("/api/history?limit=50")
        assert hist.status_code == 200
        assert "items" in hist.json()
        csv_resp = client.get("/api/history/export.csv")
        assert csv_resp.status_code == 200
        assert "text/csv" in csv_resp.headers["content-type"]

        # Alerts list + acknowledge + 404 on missing id.
        alerts_resp = client.get("/api/alerts")
        assert alerts_resp.status_code == 200
        assert alerts_resp.json()["activeCount"] >= 1

        ack_resp = client.post(f"/api/alerts/{alert.id}/ack")
        assert ack_resp.status_code == 200
        assert ack_resp.json()["alert"]["acknowledged"] is True

        assert client.post("/api/alerts/999999/ack").status_code == 404
    historian_store.resolve_alert("TEST_ALERT")
