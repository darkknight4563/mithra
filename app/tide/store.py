"""SQLite store-and-forward queue for OpenAI-compatible batch inference.

Files and batch items are persisted to SQLite so queued jobs survive site link
drops (e.g. Starlink outages) and controller restarts. Any item left
``in_flight`` across a crash is automatically requeued to ``pending`` on boot.
Output JSONL files can be exported raw or gzip-compressed for low-bandwidth
uplinks (~1-1.5 bytes/token compressed).
"""

from __future__ import annotations

import gzip
import json
import os
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Optional


def _now_ts() -> int:
    """Return current Unix timestamp in integer seconds."""
    return int(time.time())


def _gen_id(prefix: str) -> str:
    """Generate an OpenAI-style prefixed identifier."""
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


@dataclass
class BatchFileRecord:
    """Stored OpenAI Batch file (JSONL input or output)."""

    id: str
    filename: str
    purpose: str
    bytes: int
    created_at: int
    content: bytes


@dataclass
class BatchItemRecord:
    """Single JSONL line inside a batch job."""

    id: int
    batch_id: str
    custom_id: str
    method: str
    url: str
    body: dict[str, Any]
    status: str  # pending | in_flight | completed | failed | cancelled
    response: Optional[dict[str, Any]] = None
    error: Optional[dict[str, Any]] = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    energy_wh: float = 0.0
    created_at: int = 0
    completed_at: Optional[int] = None


@dataclass
class BatchJobRecord:
    """OpenAI-compatible ``/v1/batches`` job record."""

    id: str
    input_file_id: str
    endpoint: str
    completion_window: str
    status: str  # validating | in_progress | finalizing | completed | failed | cancelled
    created_at: int
    expires_at: int
    completed_at: Optional[int]
    cancelled_at: Optional[int]
    output_file_id: Optional[str]
    error_file_id: Optional[str]
    metadata: dict[str, Any]
    request_counts: dict[str, int]
    total_tokens: int = 0
    total_energy_wh: float = 0.0

    def to_openai_dict(self) -> dict[str, Any]:
        """Serialize in OpenAI Batch API response shape."""
        return {
            "id": self.id,
            "object": "batch",
            "endpoint": self.endpoint,
            "errors": None,
            "input_file_id": self.input_file_id,
            "completion_window": self.completion_window,
            "status": self.status,
            "output_file_id": self.output_file_id,
            "error_file_id": self.error_file_id,
            "created_at": self.created_at,
            "in_progress_at": self.created_at,
            "expires_at": self.expires_at,
            "completed_at": self.completed_at,
            "cancelled_at": self.cancelled_at,
            "request_counts": self.request_counts,
            "metadata": self.metadata,
            "tide_metrics": {
                "total_tokens": self.total_tokens,
                "total_energy_wh": round(self.total_energy_wh, 4),
            },
        }


class TideStore:
    """Thread-safe SQLite store-and-forward backend for Tide batch jobs."""

    def __init__(self, db_path: str = ":memory:") -> None:
        """Initialize the SQLite schema and recover any stale in-flight items."""
        self._lock = threading.RLock()
        self.db_path = db_path
        self._conn = self._open(db_path)
        self._init_schema()
        self.recover_in_flight()

    @staticmethod
    def _open(db_path: str) -> sqlite3.Connection:
        if db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(db_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def reconfigure(self, db_path: str) -> None:
        """Point the store at a different SQLite database file."""
        with self._lock:
            if db_path == self.db_path:
                return
            self._conn.close()
            self.db_path = db_path
            self._conn = self._open(db_path)
            self._init_schema()
            self.recover_in_flight()

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tide_files (
                    id TEXT PRIMARY KEY,
                    filename TEXT NOT NULL,
                    purpose TEXT NOT NULL,
                    bytes INTEGER NOT NULL,
                    created_at INTEGER NOT NULL,
                    content BLOB NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tide_batches (
                    id TEXT PRIMARY KEY,
                    input_file_id TEXT NOT NULL,
                    endpoint TEXT NOT NULL,
                    completion_window TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    completed_at INTEGER,
                    cancelled_at INTEGER,
                    output_file_id TEXT,
                    error_file_id TEXT,
                    metadata_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tide_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    batch_id TEXT NOT NULL,
                    custom_id TEXT NOT NULL,
                    method TEXT NOT NULL,
                    url TEXT NOT NULL,
                    body_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    response_json TEXT,
                    error_json TEXT,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    energy_wh REAL NOT NULL DEFAULT 0.0,
                    created_at INTEGER NOT NULL,
                    completed_at INTEGER,
                    FOREIGN KEY (batch_id) REFERENCES tide_batches(id)
                );

                CREATE INDEX IF NOT EXISTS idx_tide_items_batch_status
                    ON tide_items(batch_id, status);
                """
            )
            self._conn.commit()

    def recover_in_flight(self) -> int:
        """Return items left ``in_flight`` after a crash back to ``pending``."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE tide_items SET status = 'pending' WHERE status = 'in_flight'"
            )
            self._conn.commit()
            return int(cur.rowcount)

    # ---- Files (/v1/files) ----

    def save_file(
        self,
        filename: str,
        raw_content: bytes,
        purpose: str = "batch",
    ) -> BatchFileRecord:
        """Persist a raw or gzip-compressed JSONL file."""
        content = raw_content
        if raw_content[:2] == b"\x1f\x8b":
            content = gzip.decompress(raw_content)
        file_id = _gen_id("file")
        created_at = _now_ts()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO tide_files (id, filename, purpose, bytes, created_at, content)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (file_id, filename, purpose, len(content), created_at, content),
            )
            self._conn.commit()
        return BatchFileRecord(
            id=file_id,
            filename=filename,
            purpose=purpose,
            bytes=len(content),
            created_at=created_at,
            content=content,
        )

    def get_file(self, file_id: str) -> Optional[BatchFileRecord]:
        """Fetch a stored file by ID, or None if not found."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tide_files WHERE id = ?", (file_id,)
            ).fetchone()
        if row is None:
            return None
        return BatchFileRecord(
            id=row["id"],
            filename=row["filename"],
            purpose=row["purpose"],
            bytes=int(row["bytes"]),
            created_at=int(row["created_at"]),
            content=bytes(row["content"]),
        )

    def get_file_content(self, file_id: str, compress: bool = False) -> Optional[bytes]:
        """Return file bytes, optionally gzip-compressed for low-bandwidth links."""
        rec = self.get_file(file_id)
        if rec is None:
            return None
        return gzip.compress(rec.content) if compress else rec.content

    # ---- Batches (/v1/batches) ----

    def create_batch(
        self,
        input_file_id: str,
        endpoint: str = "/v1/chat/completions",
        completion_window: str = "24h",
        metadata: Optional[dict[str, Any]] = None,
    ) -> BatchJobRecord:
        """Parse the uploaded JSONL file and enqueue all requests durably."""
        f = self.get_file(input_file_id)
        if f is None:
            raise KeyError(f"input_file_id {input_file_id!r} not found")
        lines = [ln.strip() for ln in f.content.decode("utf-8").splitlines() if ln.strip()]
        if not lines:
            raise ValueError("Batch input file is empty")

        parsed_items: list[tuple[str, str, str, dict[str, Any]]] = []
        for idx, raw_line in enumerate(lines, start=1):
            try:
                obj = json.loads(raw_line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON on line {idx}: {exc}") from exc
            if not isinstance(obj, dict) or "body" not in obj:
                raise ValueError(f"Line {idx} must be a JSON object containing 'body'")
            custom_id = str(obj.get("custom_id") or f"req-{idx}")
            method = str(obj.get("method") or "POST")
            url = str(obj.get("url") or endpoint)
            body = obj["body"]
            if not isinstance(body, dict):
                raise ValueError(f"Line {idx} 'body' must be a JSON object")
            parsed_items.append((custom_id, method, url, body))

        batch_id = _gen_id("batch")
        created_at = _now_ts()
        window_s = 86400 if completion_window == "24h" else 86400
        expires_at = created_at + window_s
        meta_json = json.dumps(metadata or {})

        with self._lock:
            self._conn.execute(
                """
                INSERT INTO tide_batches (
                    id, input_file_id, endpoint, completion_window, status,
                    created_at, expires_at, metadata_json
                ) VALUES (?, ?, ?, ?, 'in_progress', ?, ?, ?)
                """,
                (
                    batch_id,
                    input_file_id,
                    endpoint,
                    completion_window,
                    created_at,
                    expires_at,
                    meta_json,
                ),
            )
            self._conn.executemany(
                """
                INSERT INTO tide_items (
                    batch_id, custom_id, method, url, body_json, status, created_at
                ) VALUES (?, ?, ?, ?, ?, 'pending', ?)
                """,
                [
                    (batch_id, cid, m, u, json.dumps(b), created_at)
                    for cid, m, u, b in parsed_items
                ],
            )
            self._conn.commit()
        rec = self.get_batch(batch_id)
        assert rec is not None
        return rec

    def _hydrate_batch(self, row: sqlite3.Row) -> BatchJobRecord:
        counts_row = self._conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed,
                SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed,
                COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS tokens,
                COALESCE(SUM(energy_wh), 0.0) AS energy_wh
            FROM tide_items WHERE batch_id = ?
            """,
            (row["id"],),
        ).fetchone()
        return BatchJobRecord(
            id=row["id"],
            input_file_id=row["input_file_id"],
            endpoint=row["endpoint"],
            completion_window=row["completion_window"],
            status=row["status"],
            created_at=int(row["created_at"]),
            expires_at=int(row["expires_at"]),
            completed_at=row["completed_at"],
            cancelled_at=row["cancelled_at"],
            output_file_id=row["output_file_id"],
            error_file_id=row["error_file_id"],
            metadata=json.loads(row["metadata_json"] or "{}"),
            request_counts={
                "total": int(counts_row["total"] or 0),
                "completed": int(counts_row["completed"] or 0),
                "failed": int(counts_row["failed"] or 0),
            },
            total_tokens=int(counts_row["tokens"] or 0),
            total_energy_wh=float(counts_row["energy_wh"] or 0.0),
        )

    def get_batch(self, batch_id: str) -> Optional[BatchJobRecord]:
        """Fetch a batch job with live request counts."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tide_batches WHERE id = ?", (batch_id,)
            ).fetchone()
            if row is None:
                return None
            return self._hydrate_batch(row)

    def list_batches(self, limit: int = 20) -> list[BatchJobRecord]:
        """List recent batch jobs newest-first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tide_batches ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [self._hydrate_batch(r) for r in rows]

    def cancel_batch(self, batch_id: str) -> Optional[BatchJobRecord]:
        """Cancel pending items in a batch job and mark the batch cancelled."""
        now = _now_ts()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tide_batches WHERE id = ?", (batch_id,)
            ).fetchone()
            if row is None:
                return None
            self._conn.execute(
                """
                UPDATE tide_items SET status = 'cancelled'
                WHERE batch_id = ? AND status = 'pending'
                """,
                (batch_id,),
            )
            self._conn.execute(
                """
                UPDATE tide_batches SET status = 'cancelled', cancelled_at = ?
                WHERE id = ? AND status NOT IN ('completed', 'failed')
                """,
                (now, batch_id),
            )
            self._conn.commit()
            return self.get_batch(batch_id)

    def claim_pending_items(self, limit: int) -> list[BatchItemRecord]:
        """Atomically claim up to ``limit`` pending items for execution."""
        if limit <= 0:
            return []
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT i.* FROM tide_items i
                JOIN tide_batches b ON b.id = i.batch_id
                WHERE i.status = 'pending' AND b.status = 'in_progress'
                ORDER BY i.id ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            if not rows:
                return []
            ids = [int(r["id"]) for r in rows]
            placeholders = ",".join("?" for _ in ids)
            self._conn.execute(
                f"UPDATE tide_items SET status = 'in_flight' WHERE id IN ({placeholders})",
                ids,
            )
            self._conn.commit()
            return [
                BatchItemRecord(
                    id=int(r["id"]),
                    batch_id=r["batch_id"],
                    custom_id=r["custom_id"],
                    method=r["method"],
                    url=r["url"],
                    body=json.loads(r["body_json"]),
                    status="in_flight",
                    created_at=int(r["created_at"]),
                )
                for r in rows
            ]

    def complete_item(
        self,
        item_id: int,
        response_body: dict[str, Any],
        prompt_tokens: int,
        completion_tokens: int,
        energy_wh: float = 0.0,
    ) -> None:
        """Mark an item completed and finalize its batch if all items are done."""
        now = _now_ts()
        with self._lock:
            row = self._conn.execute(
                "SELECT batch_id FROM tide_items WHERE id = ?", (item_id,)
            ).fetchone()
            if row is None:
                return
            batch_id = row["batch_id"]
            self._conn.execute(
                """
                UPDATE tide_items
                SET status = 'completed',
                    response_json = ?,
                    prompt_tokens = ?,
                    completion_tokens = ?,
                    energy_wh = ?,
                    completed_at = ?
                WHERE id = ?
                """,
                (
                    json.dumps(response_body),
                    int(prompt_tokens),
                    int(completion_tokens),
                    float(energy_wh),
                    now,
                    item_id,
                ),
            )
            self._conn.commit()
            self._maybe_finalize_batch(batch_id)

    def fail_item(self, item_id: int, message: str, code: str = "worker_error") -> None:
        """Mark an item failed and finalize its batch if no pending items remain."""
        now = _now_ts()
        with self._lock:
            row = self._conn.execute(
                "SELECT batch_id FROM tide_items WHERE id = ?", (item_id,)
            ).fetchone()
            if row is None:
                return
            batch_id = row["batch_id"]
            self._conn.execute(
                """
                UPDATE tide_items
                SET status = 'failed',
                    error_json = ?,
                    completed_at = ?
                WHERE id = ?
                """,
                (json.dumps({"code": code, "message": message}), now, item_id),
            )
            self._conn.commit()
            self._maybe_finalize_batch(batch_id)

    def _maybe_finalize_batch(self, batch_id: str) -> None:
        rem = self._conn.execute(
            """
            SELECT COUNT(*) AS n FROM tide_items
            WHERE batch_id = ? AND status IN ('pending', 'in_flight')
            """,
            (batch_id,),
        ).fetchone()
        if int(rem["n"]) > 0:
            return
        batch = self._conn.execute(
            "SELECT status FROM tide_batches WHERE id = ?", (batch_id,)
        ).fetchone()
        if batch is None or batch["status"] in ("completed", "cancelled", "failed"):
            return

        items = self._conn.execute(
            "SELECT * FROM tide_items WHERE batch_id = ? ORDER BY id ASC", (batch_id,)
        ).fetchall()
        out_lines: list[str] = []
        err_lines: list[str] = []
        for it in items:
            if it["status"] == "completed":
                out_lines.append(
                    json.dumps(
                        {
                            "id": f"batch_req_{it['id']}",
                            "custom_id": it["custom_id"],
                            "response": {
                                "status_code": 200,
                                "body": json.loads(it["response_json"] or "{}"),
                            },
                            "error": None,
                        }
                    )
                )
            elif it["status"] == "failed":
                err_lines.append(
                    json.dumps(
                        {
                            "id": f"batch_req_{it['id']}",
                            "custom_id": it["custom_id"],
                            "response": None,
                            "error": json.loads(it["error_json"] or "{}"),
                        }
                    )
                )

        out_file_id: Optional[str] = None
        err_file_id: Optional[str] = None
        if out_lines:
            out_rec = self.save_file(
                filename=f"{batch_id}_output.jsonl",
                raw_content=("\n".join(out_lines) + "\n").encode("utf-8"),
                purpose="batch_output",
            )
            out_file_id = out_rec.id
        if err_lines:
            err_rec = self.save_file(
                filename=f"{batch_id}_errors.jsonl",
                raw_content=("\n".join(err_lines) + "\n").encode("utf-8"),
                purpose="batch_error",
            )
            err_file_id = err_rec.id

        final_status = "completed" if out_lines or not err_lines else "failed"
        self._conn.execute(
            """
            UPDATE tide_batches
            SET status = ?, completed_at = ?, output_file_id = ?, error_file_id = ?
            WHERE id = ?
            """,
            (final_status, _now_ts(), out_file_id, err_file_id, batch_id),
        )
        self._conn.commit()

    def queue_depth(self) -> dict[str, int]:
        """Return aggregate pending and in-flight item counts across active batches."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    SUM(CASE WHEN i.status = 'pending' THEN 1 ELSE 0 END) AS pending,
                    SUM(CASE WHEN i.status = 'in_flight' THEN 1 ELSE 0 END) AS in_flight,
                    SUM(CASE WHEN i.status = 'completed' THEN 1 ELSE 0 END) AS completed,
                    SUM(CASE WHEN i.status = 'failed' THEN 1 ELSE 0 END) AS failed
                FROM tide_items i
                """
            ).fetchone()
        return {
            "pending": int(row["pending"] or 0),
            "in_flight": int(row["in_flight"] or 0),
            "completed": int(row["completed"] or 0),
            "failed": int(row["failed"] or 0),
        }

    def measured_tokens_per_kwh(self, recent_limit: int = 200) -> Optional[float]:
        """Return rolling measured tokens/kWh across recently completed items."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT SUM(prompt_tokens + completion_tokens) AS toks,
                       SUM(energy_wh) AS wh
                FROM (
                    SELECT prompt_tokens, completion_tokens, energy_wh
                    FROM tide_items
                    WHERE status = 'completed' AND energy_wh > 0
                    ORDER BY completed_at DESC, id DESC
                    LIMIT ?
                )
                """,
                (recent_limit,),
            ).fetchone()
        wh = float(row["wh"] or 0.0)
        toks = int(row["toks"] or 0)
        if wh <= 0 or toks <= 0:
            return None
        return toks / (wh / 1000.0)
