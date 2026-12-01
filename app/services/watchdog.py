"""Supervisory watchdog, defined safe state, and crash-restart supervisor.

**Safe-state contract (Mithra guardrails):**
  * If the supervisory control loop stalls past ``timeout_s`` or crashes with
    an unhandled exception, the watchdog enters **safe state**:
      1. **Miners are held** (`controller.hold_miners = True` — no load is ever
         added while the supervisory loop is unhealthy).
      2. **GPUs are NEVER shed or power-capped by software.** Hardware
         protection (genset governors/trips, 81U stage-1/2 backstop, grid-forming
         BESS) remains solely responsible for bus survival.
      3. Supervisory 52-M reclose permissive is blocked (`reclose_permitted=False`).
      4. A `WATCHDOG_SAFE_STATE` CRITICAL alert and audit entry are recorded.
  * `ControllerSupervisor` wraps `controller.run()` in an exponential-backoff
    restart loop up to ``max_restarts`` consecutive crashes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional


@dataclass(frozen=True)
class WatchdogStatus:
    """Point-in-time snapshot of the supervisory watchdog."""

    healthy: bool
    safe_state_active: bool
    safe_state_reason: Optional[str]
    last_beat_age_s: float
    timeout_s: float
    beat_count: int
    restart_count: int
    miners_held: bool
    gpu_untouched: bool = True


class ControllerWatchdog:
    """Monitors control-loop heartbeats and enforces the defined safe state."""

    def __init__(
        self,
        controller,
        *,
        timeout_s: float = 30.0,
        auto_recover: bool = True,
        heartbeat_path: str | Path = "",
        audit=None,
        store=None,
        clock: Callable[[], float] = time.monotonic,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        """Bind to ``controller`` with a heartbeat timeout and monotonic clock."""
        self.controller = controller
        self.timeout_s = max(1.0, float(timeout_s))
        self.auto_recover = auto_recover
        self._heartbeat_path: Optional[Path] = (
            Path(heartbeat_path) if str(heartbeat_path).strip() else None
        )
        self.audit = audit
        self.store = store
        self._clock = clock
        self._logger = logger or logging.getLogger(__name__)

        self._last_beat: float = clock()
        self.beat_count: int = 0
        self.restart_count: int = 0
        self.safe_state_active: bool = False
        self.safe_state_reason: Optional[str] = None
        self._running: bool = False

    def configure(
        self,
        *,
        timeout_s: Optional[float] = None,
        heartbeat_path: Optional[str | Path] = None,
    ) -> None:
        """Update runtime timeout and optional heartbeat file path."""
        if timeout_s is not None:
            self.timeout_s = max(1.0, float(timeout_s))
        if heartbeat_path is not None:
            self._heartbeat_path = (
                Path(heartbeat_path) if str(heartbeat_path).strip() else None
            )

    def beat(self) -> None:
        """Record a healthy control-loop heartbeat and clear safe state if allowed."""
        self._last_beat = self._clock()
        self.beat_count += 1
        if self.safe_state_active and self.auto_recover:
            self.clear_safe_state("control loop heartbeat resumed")
        if self._heartbeat_path is not None:
            self._write_heartbeat_file()

    def _write_heartbeat_file(self) -> None:
        assert self._heartbeat_path is not None
        payload = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "pid": os.getpid(),
            "beatCount": self.beat_count,
            "safeStateActive": self.safe_state_active,
        }
        try:
            self._heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
            self._heartbeat_path.write_text(json.dumps(payload), encoding="utf-8")
        except OSError as exc:  # pragma: no cover - disk error
            self._logger.warning("Watchdog heartbeat file write failed: %s", exc)

    def enter_safe_state(self, reason: str) -> None:
        """Enter defined safe state: hold miners, block reclose, NEVER shed GPUs."""
        already_active = self.safe_state_active and self.safe_state_reason == reason
        self.safe_state_active = True
        self.safe_state_reason = reason
        # Hold miners in place (never add load); never touch GPU limits.
        self.controller.hold_miners = True
        self.controller._reclose_permitted = False
        self.controller._reclose_blocked_reason = "watchdog safe state"
        if self.controller.state.reclose_permitted is not None:
            self.controller.state.reclose_permitted = False

        if not already_active:
            self._logger.critical(
                "WATCHDOG SAFE STATE: %s (miners held, GPUs untouched)", reason
            )
            self.controller.log(
                "CRITICAL",
                f"Watchdog safe state active: {reason} — miners held, GPUs untouched",
            )
            if self.audit is not None:
                self.audit.record(
                    actor="watchdog",
                    action="WATCHDOG_SAFE_STATE",
                    target="controller:loop",
                    outcome="EXECUTED",
                    detail=f"{reason} (miners held, GPUs untouched)",
                )
            if self.store is not None:
                self.store.raise_alert(
                    "CRITICAL",
                    "WATCHDOG_SAFE_STATE",
                    f"Controller watchdog safe state: {reason} (miners held, GPUs untouched)",
                )

    def clear_safe_state(self, reason: str = "recovered") -> None:
        """Exit safe state once healthy control-loop heartbeats resume."""
        if not self.safe_state_active:
            return
        self.safe_state_active = False
        self.safe_state_reason = None
        self.controller.hold_miners = False
        self._logger.info("Watchdog cleared safe state: %s", reason)
        self.controller.log("INFO", f"Watchdog cleared safe state ({reason})")
        if self.audit is not None:
            self.audit.record(
                actor="watchdog",
                action="WATCHDOG_RECOVER",
                target="controller:loop",
                outcome="EXECUTED",
                detail=reason,
            )
        if self.store is not None:
            self.store.resolve_alert("WATCHDOG_SAFE_STATE")

    def check(self) -> WatchdogStatus:
        """Evaluate heartbeat freshness and trip safe state if timed out."""
        age = max(0.0, self._clock() - self._last_beat)
        if age > self.timeout_s:
            self.enter_safe_state(
                f"control loop missed heartbeat for {age:.1f}s (limit {self.timeout_s:.1f}s)"
            )
        return self.status()

    def status(self) -> WatchdogStatus:
        """Return the current ``WatchdogStatus`` snapshot."""
        age = max(0.0, self._clock() - self._last_beat)
        return WatchdogStatus(
            healthy=not self.safe_state_active and age <= self.timeout_s,
            safe_state_active=self.safe_state_active,
            safe_state_reason=self.safe_state_reason,
            last_beat_age_s=round(age, 2),
            timeout_s=self.timeout_s,
            beat_count=self.beat_count,
            restart_count=self.restart_count,
            miners_held=bool(getattr(self.controller, "hold_miners", False)),
            gpu_untouched=True,
        )

    async def monitor(self, check_interval_s: float = 1.0) -> None:
        """Background monitor loop checking heartbeat freshness until ``stop()``."""
        self._running = True
        while self._running:
            self.check()
            await asyncio.sleep(check_interval_s)

    def stop(self) -> None:
        """Stop the background monitor loop."""
        self._running = False


class ControllerSupervisor:
    """Runs ``controller.run()`` with bounded exponential-backoff restarts."""

    def __init__(
        self,
        controller,
        watchdog: ControllerWatchdog,
        *,
        max_restarts: int = 5,
        backoff_initial_s: float = 1.0,
        backoff_max_s: float = 30.0,
        sleep: Callable[[float], object] = asyncio.sleep,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        """Bind supervisor to ``controller`` and ``watchdog``."""
        self.controller = controller
        self.watchdog = watchdog
        self.max_restarts = max(0, int(max_restarts))
        self.backoff_initial_s = max(0.01, float(backoff_initial_s))
        self.backoff_max_s = max(self.backoff_initial_s, float(backoff_max_s))
        self._sleep = sleep
        self._logger = logger or logging.getLogger(__name__)
        self._stopped = False
        self.exhausted = False

    async def run(self) -> None:
        """Run the controller loop, restarting with backoff on unexpected errors."""
        consecutive = 0
        self._stopped = False
        self.exhausted = False
        while not self._stopped:
            try:
                await self.controller.run()
                # Clean exit requested via controller.stop()
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                consecutive += 1
                self.watchdog.restart_count += 1
                self.watchdog.enter_safe_state(f"control loop crashed: {exc}")
                if consecutive > self.max_restarts:
                    self.exhausted = True
                    self._logger.error(
                        "Controller restart budget exhausted (%d crashes); staying in safe state",
                        consecutive,
                    )
                    return
                delay = min(self.backoff_max_s, self.backoff_initial_s * (2 ** (consecutive - 1)))
                self._logger.warning(
                    "Restarting control loop in %.1fs (attempt %d/%d)",
                    delay,
                    consecutive,
                    self.max_restarts,
                )
                await self._sleep(delay)  # type: ignore[misc]

    def stop(self) -> None:
        """Signal the supervisor and underlying controller to stop cleanly."""
        self._stopped = True
        self.controller.stop()
