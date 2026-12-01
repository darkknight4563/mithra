"""SQLite time-series historian and supervisory alert engine (pure Python stdlib).

Persists one ``TelemetrySample`` per control-loop tick and tracks deduplicated
operational alerts (`BUS_FAULT`, `UNDER_FREQUENCY`, `DATA_STALE`,
`RELAY_52M_OPEN`, `BESS_LOW_SOC`, `BESS_DISCHARGE_DEFICIT`, `GPU_PRECAP_ACTIVE`).

Uses WAL mode when backed by an on-disk SQLite file and supports CSV export for
offline calibration in ``app/study/``. Defaults to ``:memory:`` so unit tests
create no files on disk.
"""

from __future__ import annotations

import csv
import io
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional

from app.config import settings as default_settings
from app.models import AlertItem, PlcReading, TelemetrySample

Severity = Literal["INFO", "WARN", "CRITICAL"]

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_iso TEXT NOT NULL,
    ts_epoch REAL NOT NULL,
    generator_kw REAL NOT NULL,
    frequency_hz REAL,
    capacity_kw REAL,
    priority_kw REAL,
    mining_load_kw REAL NOT NULL,
    target_kw REAL,
    bess_kw REAL,
    bess_soc_pct REAL,
    active_miners INTEGER NOT NULL,
    breaker_52m_closed INTEGER,
    relay_81u_trip INTEGER,
    data_stale INTEGER NOT NULL,
    decision TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples (ts_epoch);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_iso TEXT NOT NULL,
    ts_epoch REAL NOT NULL,
    severity TEXT NOT NULL,
    code TEXT NOT NULL,
    message TEXT NOT NULL,
    active INTEGER NOT NULL,
    acknowledged INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_alerts_active ON alerts (active, ts_epoch);
"""


def _opt_bool_to_int(val: Optional[bool]) -> Optional[int]:
    if val is None:
        return None
    return 1 if val else 0


def _int_to_opt_bool(val: Optional[int]) -> Optional[bool]:
    if val is None:
        return None
    return bool(val)


class TimeSeriesStore:
    """Thread-safe SQLite time-series and alert store."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        """Open (and initialise schema on) the SQLite database at ``db_path``."""
        self.db_path = str(db_path)
        self._lock = threading.Lock()
        self._conn = self._open(self.db_path)

    @staticmethod
    def _open(path_str: str) -> sqlite3.Connection:
        if path_str != ":memory:":
            Path(path_str).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path_str, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        if path_str != ":memory:":
            conn.execute("PRAGMA journal_mode=WAL;")
        conn.executescript(_SCHEMA_SQL)
        conn.commit()
        return conn

    def reconfigure(self, db_path: str | Path) -> None:
        """Switch backing SQLite database path (closing any prior connection)."""
        new_path = str(db_path)
        with self._lock:
            if new_path == self.db_path:
                return
            self._conn.close()
            self.db_path = new_path
            self._conn = self._open(new_path)

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._conn.close()

    # ---- telemetry samples ---------------------------------------------------

    def record_sample(self, sample: TelemetrySample) -> None:
        """Insert one ``TelemetrySample`` row."""
        ts_iso = sample.timestamp.isoformat()
        ts_epoch = sample.timestamp.timestamp()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO samples (
                    ts_iso, ts_epoch, generator_kw, frequency_hz, capacity_kw,
                    priority_kw, mining_load_kw, target_kw, bess_kw, bess_soc_pct,
                    active_miners, breaker_52m_closed, relay_81u_trip, data_stale, decision
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts_iso,
                    ts_epoch,
                    sample.generator_kw,
                    sample.frequency_hz,
                    sample.capacity_kw,
                    sample.priority_kw,
                    sample.mining_load_kw,
                    sample.target_kw,
                    sample.bess_kw,
                    sample.bess_soc_pct,
                    sample.active_miners,
                    _opt_bool_to_int(sample.breaker_52m_closed),
                    _opt_bool_to_int(sample.relay_81u_trip),
                    1 if sample.data_stale else 0,
                    sample.decision,
                ),
            )
            self._conn.commit()

    def query_samples(
        self,
        *,
        since_epoch: Optional[float] = None,
        limit: int = 300,
    ) -> list[TelemetrySample]:
        """Return up to ``limit`` samples ordered oldest-to-newest."""
        with self._lock:
            if since_epoch is not None:
                rows = self._conn.execute(
                    "SELECT * FROM samples WHERE ts_epoch >= ? ORDER BY ts_epoch DESC LIMIT ?",
                    (since_epoch, max(1, limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM samples ORDER BY id DESC LIMIT ?",
                    (max(1, limit),),
                ).fetchall()
        rows.reverse()
        return [
            TelemetrySample(
                timestamp=datetime.fromisoformat(r["ts_iso"]),
                generator_kw=r["generator_kw"],
                frequency_hz=r["frequency_hz"],
                capacity_kw=r["capacity_kw"],
                priority_kw=r["priority_kw"],
                mining_load_kw=r["mining_load_kw"],
                target_kw=r["target_kw"],
                bess_kw=r["bess_kw"],
                bess_soc_pct=r["bess_soc_pct"],
                active_miners=r["active_miners"],
                breaker_52m_closed=_int_to_opt_bool(r["breaker_52m_closed"]),
                relay_81u_trip=_int_to_opt_bool(r["relay_81u_trip"]),
                data_stale=bool(r["data_stale"]),
                decision=r["decision"],
            )
            for r in rows
        ]

    def export_csv(self, *, limit: int = 1000) -> str:
        """Export stored samples as CSV compatible with ``app/study/ingest.py``."""
        samples = self.query_samples(limit=limit)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "timestamp",
                "bus_hz",
                "gen_kw",
                "miner_feeder_kw",
                "bess_kw",
                "bess_soc_pct",
                "priority_kw",
                "capacity_kw",
                "target_kw",
                "decision",
            ]
        )
        for s in samples:
            writer.writerow(
                [
                    s.timestamp.isoformat(),
                    "" if s.frequency_hz is None else f"{s.frequency_hz:.3f}",
                    f"{s.generator_kw:.2f}",
                    f"{s.mining_load_kw:.2f}",
                    "" if s.bess_kw is None else f"{s.bess_kw:.2f}",
                    "" if s.bess_soc_pct is None else f"{s.bess_soc_pct:.1f}",
                    "" if s.priority_kw is None else f"{s.priority_kw:.2f}",
                    "" if s.capacity_kw is None else f"{s.capacity_kw:.2f}",
                    "" if s.target_kw is None else f"{s.target_kw:.2f}",
                    s.decision,
                ]
            )
        return buf.getvalue()

    def prune_older_than(self, cutoff_epoch: float) -> int:
        """Delete samples older than ``cutoff_epoch``; return rows removed."""
        with self._lock:
            cur = self._conn.execute("DELETE FROM samples WHERE ts_epoch < ?", (cutoff_epoch,))
            self._conn.commit()
            return int(cur.rowcount)

    # ---- alerts --------------------------------------------------------------

    @staticmethod
    def _row_to_alert(r: sqlite3.Row) -> AlertItem:
        return AlertItem(
            id=int(r["id"]),
            timestamp=datetime.fromisoformat(r["ts_iso"]),
            severity=r["severity"],
            code=r["code"],
            message=r["message"],
            active=bool(r["active"]),
            acknowledged=bool(r["acknowledged"]),
        )

    def raise_alert(
        self,
        severity: Severity,
        code: str,
        message: str,
        *,
        now: Optional[datetime] = None,
    ) -> AlertItem:
        """Create an active alert for ``code``, or update the existing active one."""
        ts = now or datetime.now(timezone.utc)
        ts_iso = ts.isoformat()
        ts_epoch = ts.timestamp()
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM alerts WHERE code = ? AND active = 1 ORDER BY id DESC LIMIT 1",
                (code,),
            ).fetchone()
            if existing is not None:
                self._conn.execute(
                    "UPDATE alerts SET severity = ?, message = ?, ts_iso = ?, ts_epoch = ? "
                    "WHERE id = ?",
                    (severity, message, ts_iso, ts_epoch, existing["id"]),
                )
                self._conn.commit()
                row = self._conn.execute(
                    "SELECT * FROM alerts WHERE id = ?", (existing["id"],)
                ).fetchone()
                return self._row_to_alert(row)
            cur = self._conn.execute(
                "INSERT INTO alerts "
                "(ts_iso, ts_epoch, severity, code, message, active, acknowledged) "
                "VALUES (?, ?, ?, ?, ?, 1, 0)",
                (ts_iso, ts_epoch, severity, code, message),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM alerts WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            return self._row_to_alert(row)

    def resolve_alert(self, code: str) -> bool:
        """Mark any active alert for ``code`` inactive; return True if any changed."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE alerts SET active = 0 WHERE code = ? AND active = 1", (code,)
            )
            self._conn.commit()
            return cur.rowcount > 0

    def acknowledge_alert(self, alert_id: int) -> Optional[AlertItem]:
        """Mark ``alert_id`` acknowledged; return updated alert or None."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE alerts SET acknowledged = 1 WHERE id = ?", (alert_id,)
            )
            self._conn.commit()
            if cur.rowcount == 0:
                return None
            row = self._conn.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone()
            return self._row_to_alert(row)

    def list_alerts(
        self, *, active_only: bool = False, limit: int = 100
    ) -> list[AlertItem]:
        """Return recent alerts (newest first), optionally active-only."""
        with self._lock:
            if active_only:
                rows = self._conn.execute(
                    "SELECT * FROM alerts WHERE active = 1 ORDER BY id DESC LIMIT ?",
                    (max(1, limit),),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM alerts ORDER BY id DESC LIMIT ?",
                    (max(1, limit),),
                ).fetchall()
        return [self._row_to_alert(r) for r in rows]


class AlertEngine:
    """Evaluates live controller state each tick and updates alerts in ``TimeSeriesStore``."""

    def __init__(self, store: TimeSeriesStore) -> None:
        """Bind to a ``TimeSeriesStore``."""
        self.store = store

    def evaluate(
        self,
        controller,
        reading: PlcReading,
        decision: str,
        *,
        now: Optional[datetime] = None,
    ) -> None:
        """Record the tick's telemetry sample and raise/resolve operational alerts."""
        ts = now or datetime.now(timezone.utc)
        st = controller.state

        self.store.record_sample(
            TelemetrySample(
                timestamp=ts,
                generator_kw=reading.generator_kw,
                frequency_hz=reading.frequency_hz,
                capacity_kw=st.capacity_kw,
                priority_kw=st.priority_kw,
                mining_load_kw=st.mining_load_kw,
                target_kw=st.target_kw,
                bess_kw=st.bess_kw,
                bess_soc_pct=st.bess_soc_pct,
                active_miners=st.active_miners,
                breaker_52m_closed=st.breaker_52m_closed,
                relay_81u_trip=st.relay_81u_trip,
                data_stale=st.data_stale,
                decision=decision,
            )
        )

        # 1. Generator fault / failsafe
        if decision == "FAILSAFE" or reading.status == "FAULT":
            self.store.raise_alert(
                "CRITICAL",
                "BUS_FAULT",
                f"Generator failsafe active (kW={reading.generator_kw}, "
                f"Hz={reading.frequency_hz})",
                now=ts,
            )
        else:
            self.store.resolve_alert("BUS_FAULT")

        # 2. Under-frequency band
        if st.frequency_status in ("TRIP", "LOW"):
            self.store.raise_alert(
                "CRITICAL",
                "UNDER_FREQUENCY",
                f"Bus under-frequency ({reading.frequency_hz} Hz, status={st.frequency_status})",
                now=ts,
            )
        elif st.frequency_status == "HOLD":
            self.store.raise_alert(
                "WARN",
                "UNDER_FREQUENCY",
                f"Bus frequency in HOLD band ({reading.frequency_hz} Hz)",
                now=ts,
            )
        else:
            self.store.resolve_alert("UNDER_FREQUENCY")

        # 3. Stale telemetry
        if st.data_stale:
            self.store.raise_alert(
                "WARN",
                "DATA_STALE",
                "Site telemetry stale — holding miners at conservative target",
                now=ts,
            )
        else:
            self.store.resolve_alert("DATA_STALE")

        # 4. 81U / 52-M miner feeder breaker open
        if st.breaker_52m_closed is False or st.relay_81u_trip is True:
            self.store.raise_alert(
                "CRITICAL",
                "RELAY_52M_OPEN",
                "Miner feeder breaker 52-M open or 81U trip active — holding miners asleep",
                now=ts,
            )
        else:
            self.store.resolve_alert("RELAY_52M_OPEN")

        # 5. Battery low SOC & sustained discharge
        if st.bess_soc_pct is not None and st.bess_soc_pct < controller.bess_min_soc_pct:
            self.store.raise_alert(
                "WARN",
                "BESS_LOW_SOC",
                f"BESS SOC low ({st.bess_soc_pct:.1f}% < {controller.bess_min_soc_pct:.1f}%)",
                now=ts,
            )
        else:
            self.store.resolve_alert("BESS_LOW_SOC")

        if st.bess_kw is not None and st.bess_kw > controller.bess_discharge_threshold_kw:
            self.store.raise_alert(
                "WARN",
                "BESS_DISCHARGE_DEFICIT",
                f"Grid-forming BESS discharging {st.bess_kw:.1f} kW into bus",
                now=ts,
            )
        else:
            self.store.resolve_alert("BESS_DISCHARGE_DEFICIT")

        # 6. GPU pre-cap active
        if st.gpu_precap_w is not None:
            self.store.raise_alert(
                "INFO",
                "GPU_PRECAP_ACTIVE",
                f"GPU tier held at supervisory pre-cap ({round(st.gpu_precap_w)} W/GPU)",
                now=ts,
            )
        else:
            self.store.resolve_alert("GPU_PRECAP_ACTIVE")


# Shared application historian store.
historian_store = TimeSeriesStore(default_settings.historian_db_path)
alert_engine = AlertEngine(historian_store)
