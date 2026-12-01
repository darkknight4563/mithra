"""Real miner fleet over the CGMiner / BTMiner (Whatsminer) TCP API.

Every ASIC firmware that matters speaks JSON over TCP port 4028:
stock Bitmain firmware, Braiins OS / BOSminer, LuxOS, and MicroBT Whatsminer
(BTMiner). Requests are a JSON object on a socket, replies are JSON (terminated
by a NUL byte on CGMiner derivatives). Reading is uniform (`summary`); *control*
is firmware-specific:

  * Braiins OS (bos)      — `pause` / `resume` stop and restart hashing while
                            the machine stays reachable.
  * LuxOS (luxos)         — `logon` for a session, then `curtail` with
                            `<session>,sleep` / `<session>,wakeup`.
  * Whatsminer (whatsminer) — `get_token` handshake, then `power_off` (with
                            `respbefore: "true"`) / `power_on`. An optional
                            ``whatsminer_cipher`` callback can encrypt write
                            payloads for AES-256-ECB v2 firmware without adding
                            external crypto dependencies; unverified on real
                            Whatsminer hardware.
  * Stock Bitmain (stock) — has no pause command; only `summary` is supported
                            and `set_power` is refused. Use a smart PDU.

Also provides:
  * Per-block shedding (`set_block_power`) issuing concurrent commands across
    every miner in a named container / PDU block.
  * `LatencyTracker` logging command-to-meter (and command-to-API) release
    latency per firmware (`bos`, `luxos`, `whatsminer`, `simulated`).

Transport is injectable so the whole adapter is unit-tested against canned
replies; nothing here needs a miner on the LAN to be exercised.
"""

from __future__ import annotations

import hashlib
import json
import logging
import socket
import statistics
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Deque, Literal, Optional

from app.models import FirmwareLatencyStats, Miner, ReleaseLatencyEvent

Firmware = Literal["bos", "luxos", "whatsminer", "stock"]
Transport = Callable[[str, int, bytes, float], bytes]
WhatsminerCipher = Callable[[dict, str, dict], dict]

_NUL = b"\x00"


def _utcnow() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


# ---- latency tracking ------------------------------------------------------


@dataclass
class _PendingCurtail:
    """An issued OFF/curtail command awaiting meter or API confirmation."""

    miner_id: int
    block: Optional[str]
    firmware: str
    command_kw: float
    commanded_at: float
    meter_kw_before: Optional[float]


class LatencyTracker:
    """Tracks command-to-meter and command-to-API release latency per firmware."""

    def __init__(
        self,
        *,
        max_events: int = 500,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        """Initialise bounded event history and pending-command registry."""
        self._pending: dict[int, _PendingCurtail] = {}
        self._events: Deque[ReleaseLatencyEvent] = deque(maxlen=max_events)
        self._logger = logger or logging.getLogger(__name__)

    def record_command(
        self,
        miner_id: int,
        *,
        firmware: str,
        kw: float,
        t: float,
        block: Optional[str] = None,
        meter_kw_before: Optional[float] = None,
    ) -> None:
        """Record the timestamp when a shed/curtail command was sent."""
        if kw <= 0:
            return
        self._pending[miner_id] = _PendingCurtail(
            miner_id=miner_id,
            block=block,
            firmware=firmware,
            command_kw=kw,
            commanded_at=t,
            meter_kw_before=meter_kw_before,
        )

    def observe_meter(self, meter_kw: float, t: float) -> list[ReleaseLatencyEvent]:
        """Close pending commands once the bus/feeder meter drops >= 50% of commanded kW."""
        if not self._pending:
            return []
        closed: list[ReleaseLatencyEvent] = []
        # Group pending commands sharing a pre-command meter baseline so batch
        # sheds are checked against their combined drop.
        with_baseline = [p for p in self._pending.values() if p.meter_kw_before is not None]
        if not with_baseline:
            return []
        baseline = max(p.meter_kw_before for p in with_baseline if p.meter_kw_before is not None)
        total_cmd_kw = sum(p.command_kw for p in with_baseline)
        if meter_kw <= baseline - 0.5 * total_cmd_kw:
            for p in with_baseline:
                lat = max(0.0, round(t - p.commanded_at, 4))
                ev = ReleaseLatencyEvent(
                    miner_id=p.miner_id,
                    block=p.block,
                    firmware=p.firmware,
                    command_kw=round(p.command_kw, 3),
                    latency_s=lat,
                    source="meter",
                )
                self._events.append(ev)
                closed.append(ev)
                self._pending.pop(p.miner_id, None)
                self._logger.info(
                    "Curtail release latency (meter): miner=%s block=%s fw=%s %.3fs (-%.1f kW)",
                    p.miner_id,
                    p.block or "-",
                    p.firmware,
                    lat,
                    p.command_kw,
                )
        return closed

    def observe_miner_asleep(self, miner_id: int, t: float) -> Optional[ReleaseLatencyEvent]:
        """Close a pending command when miner API telemetry confirms zero hashrate/power."""
        p = self._pending.pop(miner_id, None)
        if p is None:
            return None
        lat = max(0.0, round(t - p.commanded_at, 4))
        ev = ReleaseLatencyEvent(
            miner_id=p.miner_id,
            block=p.block,
            firmware=p.firmware,
            command_kw=round(p.command_kw, 3),
            latency_s=lat,
            source="api",
        )
        self._events.append(ev)
        self._logger.info(
            "Curtail release latency (api): miner=%s block=%s fw=%s %.3fs (-%.1f kW)",
            p.miner_id,
            p.block or "-",
            p.firmware,
            lat,
            p.command_kw,
        )
        return ev

    def recent_events(self, limit: int = 50) -> list[ReleaseLatencyEvent]:
        """Return up to ``limit`` most recent latency events."""
        items = list(self._events)
        return items[-limit:] if limit > 0 else []

    def summary_by_firmware(self) -> dict[str, FirmwareLatencyStats]:
        """Aggregate min, median, p95, max, and last latency per firmware."""
        grouped: dict[str, list[float]] = {}
        for ev in self._events:
            grouped.setdefault(ev.firmware, []).append(ev.latency_s)
        stats: dict[str, FirmwareLatencyStats] = {}
        for fw, vals in sorted(grouped.items()):
            ordered = sorted(vals)
            p95_idx = min(len(ordered) - 1, int(0.95 * (len(ordered) - 1) + 0.5))
            stats[fw] = FirmwareLatencyStats(
                firmware=fw,
                count=len(vals),
                min_s=round(ordered[0], 4),
                median_s=round(statistics.median(ordered), 4),
                p95_s=round(ordered[p95_idx], 4),
                max_s=round(ordered[-1], 4),
                last_s=round(vals[-1], 4),
            )
        return stats


# ---- inventory -------------------------------------------------------------


@dataclass
class MinerHost:
    """One physical miner as declared in fleet.json."""

    id: int
    ip: str
    priority: int
    nominal_kw: float
    firmware: Firmware = "bos"
    port: Optional[int] = None  # None -> service default
    label: str = ""
    block: Optional[str] = None  # optional PDU / container block name
    password: str = ""  # optional Whatsminer API password


def load_fleet_config(path: str | Path) -> list[MinerHost]:
    """Parse fleet.json into MinerHost records (ids must be unique)."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    hosts_raw = data["miners"] if isinstance(data, dict) else data
    hosts: list[MinerHost] = []
    for raw in hosts_raw:
        hosts.append(
            MinerHost(
                id=int(raw["id"]),
                ip=str(raw["ip"]),
                priority=int(raw.get("priority", raw["id"])),
                nominal_kw=float(raw["nominal_kw"]),
                firmware=raw.get("firmware", "bos"),
                port=raw.get("port"),
                label=raw.get("label", ""),
                block=raw.get("block") or None,
                password=str(raw.get("password", "")),
            )
        )
    ids = [h.id for h in hosts]
    if len(set(ids)) != len(ids):
        raise ValueError("fleet config: miner ids must be unique")
    return hosts


# ---- wire protocol ---------------------------------------------------------


def tcp_transport(host: str, port: int, payload: bytes, timeout: float) -> bytes:
    """Send one request and read one reply over a fresh TCP connection."""
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.sendall(payload)
        chunks: list[bytes] = []
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            chunks.append(chunk)
            if chunk.endswith(_NUL):
                break
    return b"".join(chunks)


def parse_reply(raw: bytes) -> dict:
    """Decode a CGMiner / Whatsminer JSON reply, tolerating Bitmain `}{` bug."""
    text = raw.rstrip(_NUL).decode("utf-8", errors="replace").strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Stock Bitmain firmware emits "}{" between objects in some replies.
        return json.loads(text.replace("}{", "},{"))


def _status_ok(reply: dict) -> tuple[bool, str]:
    """Return (ok, message) from CGMiner list-STATUS or Whatsminer string-STATUS."""
    status = reply.get("STATUS")
    if isinstance(status, str):
        msg = reply.get("Msg", "")
        return status in ("S", "I"), msg if isinstance(msg, str) else ""
    if isinstance(status, list) and status:
        status = status[0]
    if not isinstance(status, dict):
        return True, ""
    return status.get("STATUS", "S") in ("S", "I"), str(status.get("Msg", ""))


def _summary_block(reply: dict) -> Optional[dict]:
    """Extract the summary dict from either CGMiner SUMMARY or Whatsminer Msg."""
    block = reply.get("SUMMARY")
    if isinstance(block, list) and block:
        block = block[0]
    if isinstance(block, dict):
        return block
    msg = reply.get("Msg")
    if isinstance(msg, dict):
        return msg
    return None


def summary_hashrate_mhs(reply: dict) -> Optional[float]:
    """Extract a hashrate in MH/s from a `summary` reply, whatever the units."""
    block = _summary_block(reply)
    if block is None:
        return None
    for key, factor in (
        ("MHS 5s", 1.0),
        ("MHS av", 1.0),
        ("HS RT", 1.0),  # Whatsminer real-time MH/s
        ("GHS 5s", 1e3),
        ("GHS av", 1e3),
        ("THS 5s", 1e6),
        ("THS av", 1e6),
    ):
        if key in block:
            try:
                return float(block[key]) * factor
            except (TypeError, ValueError):
                continue
    return None


def summary_power_kw(reply: dict) -> Optional[float]:
    """Extract measured power in kW from a `summary` reply when reported (e.g. Whatsminer)."""
    block = _summary_block(reply)
    if block is None:
        return None
    for key in ("Power", "Watt", "Power_RT"):
        if key in block:
            try:
                return round(float(block[key]) / 1000.0, 3)
            except (TypeError, ValueError):
                continue
    return None


def _derive_whatsminer_token(password: str, token_info: dict) -> str:
    """Derive a deterministic SHA-256 session token from Whatsminer `get_token` fields."""
    salt = str(token_info.get("salt", ""))
    newsalt = str(token_info.get("newsalt", ""))
    ts = str(token_info.get("time", ""))
    step1 = hashlib.sha256(f"{password}{salt}".encode("utf-8")).hexdigest()
    return hashlib.sha256(f"{step1}{ts}{newsalt}".encode("utf-8")).hexdigest()[:16]


class CgminerClient:
    """Minimal CGMiner / Whatsminer TCP API client bound to one miner."""

    def __init__(
        self,
        host: MinerHost,
        port: int,
        timeout: float,
        transport: Transport = tcp_transport,
        whatsminer_cipher: Optional[WhatsminerCipher] = None,
    ) -> None:
        """Bind to a miner host with a port, timeout and injectable transport."""
        self.host = host
        self.port = host.port or port
        self.timeout = timeout
        self._transport = transport
        self._whatsminer_cipher = whatsminer_cipher
        self._session: Optional[str] = None  # LuxOS session id

    def _send_json(self, payload: dict) -> dict:
        """Serialize ``payload`` over transport and decode JSON reply."""
        raw = self._transport(
            self.host.ip, self.port, json.dumps(payload).encode("utf-8"), self.timeout
        )
        return parse_reply(raw)

    def command(self, command: str, parameter: str = "") -> dict:
        """Send one CGMiner command and return the decoded reply."""
        payload: dict = {"command": command}
        if parameter:
            payload["parameter"] = parameter
        return self._send_json(payload)

    def summary(self) -> dict:
        """Return the `summary` block: hashrate, power (if reported), uptime."""
        if self.host.firmware == "whatsminer":
            return self._send_json({"cmd": "summary"})
        return self.command("summary")

    # ---- control ---------------------------------------------------------

    def _luxos_session(self) -> str:
        """Log on to LuxOS and cache the session id."""
        if self._session is None:
            reply = self.command("logon")
            session = reply.get("SESSION")
            if isinstance(session, list) and session:
                session = session[0]
            if not isinstance(session, dict) or "SessionID" not in session:
                raise RuntimeError("LuxOS logon did not return a SessionID")
            self._session = str(session["SessionID"])
        return self._session

    def _whatsminer_write(self, cmd: str, **extra: str) -> dict:
        """Fetch a fresh Whatsminer token and send a write command."""
        tok_reply = self._send_json({"cmd": "get_token"})
        ok, msg = _status_ok(tok_reply)
        if not ok:
            raise RuntimeError(f"Whatsminer get_token failed: {msg}")
        tok_info = tok_reply.get("Msg")
        if not isinstance(tok_info, dict) or "time" not in tok_info:
            raise RuntimeError("Whatsminer get_token did not return token fields")
        token = _derive_whatsminer_token(self.host.password or "admin", tok_info)
        body: dict = {"cmd": cmd, "token": token, **extra}
        if self._whatsminer_cipher is not None:
            body = self._whatsminer_cipher(body, self.host.password or "admin", tok_info)
        return self._send_json(body)

    def pause(self) -> None:
        """Stop hashing (keeps the control board up and reachable)."""
        fw = self.host.firmware
        if fw == "bos":
            reply = self.command("pause")
        elif fw == "luxos":
            reply = self.command("curtail", f"{self._luxos_session()},sleep")
        elif fw == "whatsminer":
            reply = self._whatsminer_write("power_off", respbefore="true")
        else:
            raise RuntimeError(
                f"firmware {fw!r} has no pause command — use a smart PDU"
            )
        ok, msg = _status_ok(reply)
        if not ok:
            raise RuntimeError(f"pause refused: {msg}")

    def resume(self) -> None:
        """Restart hashing after a pause."""
        fw = self.host.firmware
        if fw == "bos":
            reply = self.command("resume")
        elif fw == "luxos":
            reply = self.command("curtail", f"{self._luxos_session()},wakeup")
        elif fw == "whatsminer":
            reply = self._whatsminer_write("power_on")
        else:
            raise RuntimeError(
                f"firmware {fw!r} has no resume command — use a smart PDU"
            )
        ok, msg = _status_ok(reply)
        if not ok:
            raise RuntimeError(f"resume refused: {msg}")


# ---- fleet service ---------------------------------------------------------


@dataclass
class _Slot:
    """Cached view of one miner between polls."""

    host: MinerHost
    client: CgminerClient
    miner: Miner
    # What we last told it to do; drives ON/BOOTING/OFF classification.
    commanded: Literal["ON", "OFF"] = "ON"
    commanded_at: float = field(default_factory=time.monotonic)


class CgminerFleetService:
    """Real fleet adapter with the MinerService surface + block shedding & latency."""

    # A resumed miner that still shows zero hashrate is BOOTING; after this
    # many seconds with no hashrate we call it ERROR instead.
    BOOT_GRACE_SECONDS = 180.0

    def __init__(
        self,
        hosts: list[MinerHost],
        *,
        port: int = 4028,
        timeout: float = 3.0,
        poll_interval: float = 5.0,
        transport: Transport = tcp_transport,
        whatsminer_cipher: Optional[WhatsminerCipher] = None,
        clock: Callable[[], float] = time.monotonic,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        """Build clients for every host; nothing is contacted until first poll."""
        self._clock = clock
        self._poll_interval = poll_interval
        self._last_poll: Optional[float] = None
        self._logger = logger or logging.getLogger(__name__)
        self.latency_tracker = LatencyTracker(logger=self._logger)
        self._slots: dict[int, _Slot] = {}
        for h in hosts:
            client = CgminerClient(
                h,
                port=port,
                timeout=timeout,
                transport=transport,
                whatsminer_cipher=whatsminer_cipher,
            )
            miner = Miner(
                id=h.id,
                ip=h.ip,
                priority=h.priority,
                status="OFF",
                power_kw=h.nominal_kw,
                hashrate_mhs=None,
                block=h.block,
                firmware=h.firmware,
            )
            self._slots[h.id] = _Slot(
                host=h, client=client, miner=miner, commanded_at=clock()
            )

    # ---- polling -----------------------------------------------------

    def _poll_one(self, slot: _Slot) -> None:
        """Refresh one miner's status from its `summary` reply."""
        m = slot.miner
        try:
            reply = slot.client.summary()
        except Exception as exc:  # unreachable / timeout / bad JSON
            self._logger.warning("miner %s (%s) unreachable: %s", m.id, m.ip, exc)
            m.status = "ERROR"
            m.hashrate_mhs = None
            return
        ok, msg = _status_ok(reply)
        if not ok:
            self._logger.warning("miner %s summary error: %s", m.id, msg)
            m.status = "ERROR"
            m.hashrate_mhs = None
            return
        hashrate = summary_hashrate_mhs(reply)
        live_kw = summary_power_kw(reply)
        if live_kw is not None and live_kw > 0:
            m.power_kw = live_kw
        m.last_seen = _utcnow()
        if slot.commanded == "OFF":
            # Paused (or asleep): reachable, not hashing.
            m.status = "OFF"
            m.hashrate_mhs = None
            if (hashrate is None or hashrate <= 0) and (live_kw is None or live_kw < 0.3):
                self.latency_tracker.observe_miner_asleep(m.id, self._clock())
            return
        if hashrate and hashrate > 0:
            m.status = "ON"
            m.hashrate_mhs = round(hashrate, 1)
        elif self._clock() - slot.commanded_at <= self.BOOT_GRACE_SECONDS:
            m.status = "BOOTING"
            m.hashrate_mhs = None
        else:
            m.status = "ERROR"
            m.hashrate_mhs = None

    def refresh(self, force: bool = False) -> None:
        """Poll every miner if the cache is older than ``poll_interval``."""
        now = self._clock()
        if (
            not force
            and self._last_poll is not None
            and now - self._last_poll < self._poll_interval
        ):
            return
        # Poll concurrently: an unreachable miner costs one timeout, not one
        # timeout per miner, so the control loop is never stalled for minutes.
        slots = list(self._slots.values())
        if len(slots) <= 1:
            for slot in slots:
                self._poll_one(slot)
        else:
            with ThreadPoolExecutor(max_workers=min(16, len(slots))) as pool:
                list(pool.map(self._poll_one, slots))
        self._last_poll = now

    # ---- MinerService surface ----------------------------------------

    def list_miners(self) -> list[Miner]:
        """Return all miners (sorted by id) from the cache, polling if stale."""
        self.refresh()
        return [self._slots[i].miner for i in sorted(self._slots)]

    def get(self, miner_id: int) -> Miner:
        """Return a single miner by id, polling if stale."""
        self.refresh()
        return self._slots[miner_id].miner

    def set_power(
        self,
        miner_id: int,
        power: Literal["ON", "OFF"],
        *,
        meter_kw_before: Optional[float] = None,
    ) -> Miner:
        """Pause or resume a miner; record curtail timestamp for latency tracking."""
        slot = self._slots[miner_id]
        m = slot.miner
        now = self._clock()
        try:
            if power == "ON":
                slot.client.resume()
                slot.commanded = "ON"
                slot.commanded_at = now
                m.status = "BOOTING"
                m.hashrate_mhs = None
            elif power == "OFF":
                was_active = m.status in ("ON", "BOOTING")
                slot.client.pause()
                slot.commanded = "OFF"
                slot.commanded_at = now
                m.status = "OFF"
                m.hashrate_mhs = None
                if was_active:
                    self.latency_tracker.record_command(
                        m.id,
                        firmware=slot.host.firmware,
                        kw=m.power_kw,
                        t=now,
                        block=slot.host.block,
                        meter_kw_before=meter_kw_before,
                    )
            else:  # pragma: no cover - guarded by typing
                raise ValueError(f"Unsupported power command: {power!r}")
        except Exception as exc:
            # A miner that will not obey is a miner we cannot count on.
            self._logger.error("miner %s (%s) %s failed: %s", m.id, m.ip, power, exc)
            m.status = "ERROR"
            m.hashrate_mhs = None
        m.last_seen = _utcnow()
        return m

    def set_block_power(
        self,
        block: str,
        power: Literal["ON", "OFF"],
        *,
        meter_kw_before: Optional[float] = None,
    ) -> list[Miner]:
        """Concurrently pause or resume every miner belonging to ``block``."""
        targets = [
            slot.host.id
            for slot in self._slots.values()
            if slot.host.block == block and slot.miner.status != "ERROR"
        ]
        if not targets:
            raise KeyError(f"Unknown or empty miner block: {block!r}")
        if len(targets) == 1:
            return [self.set_power(targets[0], power, meter_kw_before=meter_kw_before)]
        with ThreadPoolExecutor(max_workers=min(16, len(targets))) as pool:
            return list(
                pool.map(
                    lambda mid: self.set_power(mid, power, meter_kw_before=meter_kw_before),
                    targets,
                )
            )
