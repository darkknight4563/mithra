"""Outbound-only telemetry publisher (read-only push, zero inbound ports).

Periodically serializes a read-only telemetry snapshot from ``Controller`` and
POSTs it outbound over HTTPS to ``TELEMETRY_URL`` with a bearer token.

**Strictly one-way:** response bodies are discarded and never parsed as
commands. Network failures are logged and counted without affecting the local
supervisory control loop.
"""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.request
from datetime import datetime, timezone
from typing import Callable, Optional
from urllib.parse import urlparse

from app.schemas import ControllerStateOut

Sender = Callable[[str, bytes, dict[str, str], float], int]


def _default_sender(
    url: str, body: bytes, headers: dict[str, str], timeout_s: float
) -> int:  # pragma: no cover
    """POST JSON payload outbound and discard the response body."""
    req = urllib.request.Request(url, data=body, method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        resp.read(0)  # strictly ignore remote body (one-way telemetry)
        return int(resp.status)


def _validate_telemetry_url(url: str, *, allow_insecure_http: bool) -> str:
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        raise ValueError(f"Invalid telemetry URL: {url!r}")
    is_local = (parsed.hostname or "").lower() in ("127.0.0.1", "localhost", "::1")
    if parsed.scheme == "http" and not is_local and not allow_insecure_http:
        raise ValueError("Remote telemetry URL must use https://")
    return url.strip()


class OutboundTelemetryPublisher:
    """One-way outbound telemetry pusher for NAT-isolated islanded sites."""

    def __init__(
        self,
        controller,
        url: str,
        *,
        token: str = "",
        interval_s: float = 10.0,
        timeout_s: float = 5.0,
        allow_insecure_http: bool = False,
        sender: Sender = _default_sender,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        """Bind to a controller and validated outbound HTTPS endpoint."""
        self.controller = controller
        self.url = _validate_telemetry_url(url, allow_insecure_http=allow_insecure_http)
        self.token = token
        self.interval_s = max(1.0, float(interval_s))
        self.timeout_s = float(timeout_s)
        self._sender = sender
        self._logger = logger or logging.getLogger(__name__)
        self._running = False
        self.sent_count = 0
        self.error_count = 0
        self.last_sent_at: Optional[datetime] = None
        self.last_error: Optional[str] = None

    def build_payload(self) -> dict:
        """Construct a read-only JSON-serializable snapshot (no secrets)."""
        readings = self.controller.recent_readings()
        latest_plc = readings[-1] if readings else None
        tracker = getattr(self.controller.miners, "latency_tracker", None)
        latency_summary = (
            {
                fw: st.model_dump(by_alias=True, mode="json")
                for fw, st in tracker.summary_by_firmware().items()
            }
            if tracker is not None
            else {}
        )
        return {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "direction": "outbound-only",
            "state": ControllerStateOut.from_state(self.controller.state).model_dump(mode="json"),
            "plc": (
                latest_plc.model_dump(by_alias=True, mode="json")
                if latest_plc is not None
                else None
            ),
            "bess": (
                self.controller.last_bess.model_dump(by_alias=True, mode="json")
                if self.controller.last_bess is not None
                else None
            ),
            "gpu": (
                self.controller.last_gpu.model_dump(by_alias=True, mode="json")
                if self.controller.last_gpu is not None
                else None
            ),
            "relay": (
                self.controller.last_relay.model_dump(by_alias=True, mode="json")
                if self.controller.last_relay is not None
                else None
            ),
            "latencyByFirmware": latency_summary,
        }

    def push_once(self) -> bool:
        """Push one telemetry snapshot outbound; return True on 2xx response."""
        body = json.dumps(self.build_payload()).encode("utf-8")
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            status = self._sender(self.url, body, headers, self.timeout_s)
            if 200 <= status < 300:
                self.sent_count += 1
                self.last_sent_at = datetime.now(timezone.utc)
                self.last_error = None
                return True
            raise OSError(f"Telemetry endpoint returned HTTP {status}")
        except Exception as exc:
            self.error_count += 1
            self.last_error = str(exc)
            self._logger.warning("Outbound telemetry push failed: %s", exc)
            return False

    async def run(self) -> None:
        """Periodically push snapshots in the background until ``stop()``."""
        self._running = True
        while self._running:
            await asyncio.to_thread(self.push_once)
            slept = 0.0
            while slept < self.interval_s and self._running:
                await asyncio.sleep(0.25)
                slept += 0.25

    def stop(self) -> None:
        """Signal the telemetry background task to stop."""
        self._running = False
