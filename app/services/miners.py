"""Miner fleet service.

In SIMULATION mode this holds the in-memory state of 10 mining units and fakes
realistic behaviour: turning a miner ON transitions ON via a brief BOOTING
state, ON miners report a plausible hashrate, and one unit is left in ERROR to
mirror the real dashboard.

The same method surface (`list_miners`, `set_power`) is what a real fleet
adapter would expose, so a hardware-backed implementation can drop in later.
"""

from __future__ import annotations

import random
import time
from datetime import datetime, timezone
from typing import Callable, Literal, Optional

from app.models import Miner
from app.services.fleet import LatencyTracker

# Fleet sized so load can track ~85-90% of a ~100-120 kW flare generator with
# ~3 kW ASIC-class miners (matches the deck economics; 33 x ~3.06 kW ~= 101 kW).
NUM_MINERS = 33
_IP_PREFIX = "192.168.1."
_POWER_MIN = 2.88
_POWER_MAX = 3.25
_HASHRATE_MIN = 50.0
_HASHRATE_MAX = 110.0
_BOOT_SECONDS = 3.0


def _seed_status(mid: int) -> str:
    """Realistic starting mix: most ON, a band OFF, one stuck in ERROR."""
    if mid == NUM_MINERS:
        return "ERROR"
    if mid > NUM_MINERS - 9:  # last 8 (before the ERROR unit) start OFF
        return "OFF"
    return "ON"


def _utcnow() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


class MinerService:
    """Holds and mutates the simulated miner fleet."""

    def __init__(
        self,
        boot_seconds: float = _BOOT_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        seed: int | None = 42,
        blocks: Optional[dict[int, str]] = None,
    ) -> None:
        """Create the service with a boot delay, clock, optional block map and RNG seed."""
        self.boot_seconds = boot_seconds
        self._clock = clock
        self._rng = random.Random(seed)
        self._blocks = blocks or {}
        self.latency_tracker = LatencyTracker()
        self._miners: dict[int, Miner] = {}
        self._boot_eta: dict[int, float] = {}
        self._seed_fleet()

    def _seed_fleet(self) -> None:
        """Populate the fleet with the initial miners and their state."""
        for i in range(NUM_MINERS):
            mid = i + 1
            # Vary nominal power linearly across the configured band.
            power = round(_POWER_MIN + i * (_POWER_MAX - _POWER_MIN) / (NUM_MINERS - 1), 2)
            status = _seed_status(mid)
            hashrate = (
                round(self._rng.uniform(_HASHRATE_MIN, _HASHRATE_MAX), 1)
                if status == "ON"
                else None
            )
            self._miners[mid] = Miner(
                id=mid,
                ip=f"{_IP_PREFIX}{100 + mid}",
                priority=mid,  # priority 1..33 (lower = higher priority)
                status=status,  # type: ignore[arg-type]
                power_kw=power,
                hashrate_mhs=hashrate,
                last_seen=_utcnow(),
                block=self._blocks.get(mid),
                firmware="simulated",
            )

    def _refresh(self) -> None:
        """Promote any BOOTING miners whose boot delay has elapsed to ON."""
        now = self._clock()
        for mid, eta in list(self._boot_eta.items()):
            if now >= eta:
                miner = self._miners[mid]
                miner.status = "ON"
                miner.hashrate_mhs = round(
                    self._rng.uniform(_HASHRATE_MIN, _HASHRATE_MAX), 1
                )
                miner.last_seen = _utcnow()
                del self._boot_eta[mid]

    def list_miners(self) -> list[Miner]:
        """Return all miners (sorted by id), after applying boot transitions."""
        self._refresh()
        return [self._miners[mid] for mid in sorted(self._miners)]

    def get(self, miner_id: int) -> Miner:
        """Return a single miner by id, after applying boot transitions."""
        self._refresh()
        return self._miners[miner_id]

    def set_power(
        self,
        miner_id: int,
        power: Literal["ON", "OFF"],
        *,
        meter_kw_before: Optional[float] = None,
    ) -> Miner:
        """Turn a miner ON (via BOOTING) or OFF."""
        miner = self._miners[miner_id]
        now = self._clock()
        if power == "ON":
            miner.status = "BOOTING"
            miner.hashrate_mhs = None
            self._boot_eta[miner_id] = now + self.boot_seconds
        elif power == "OFF":
            was_active = miner.status in ("ON", "BOOTING")
            miner.status = "OFF"
            miner.hashrate_mhs = None
            self._boot_eta.pop(miner_id, None)
            if was_active:
                self.latency_tracker.record_command(
                    miner.id,
                    firmware=miner.firmware or "simulated",
                    kw=miner.power_kw,
                    t=now,
                    block=miner.block,
                    meter_kw_before=meter_kw_before,
                )
        else:  # pragma: no cover - guarded by typing
            raise ValueError(f"Unsupported power command: {power!r}")
        miner.last_seen = _utcnow()
        # If boot_seconds is 0 the miner should already read as ON.
        self._refresh()
        return self._miners[miner_id]

    def set_block_power(
        self,
        block: str,
        power: Literal["ON", "OFF"],
        *,
        meter_kw_before: Optional[float] = None,
    ) -> list[Miner]:
        """Turn every non-ERROR miner in ``block`` ON or OFF together."""
        targets = [
            mid
            for mid, m in sorted(self._miners.items())
            if m.block == block and m.status != "ERROR"
        ]
        if not targets:
            raise KeyError(f"Unknown or empty miner block: {block!r}")
        return [self.set_power(mid, power, meter_kw_before=meter_kw_before) for mid in targets]
