"""Emulated Modbus TCP server fed live by ``app.sim.plant.IslandPlant``.

Exposes three Modbus unit IDs on local loopback (``127.0.0.1``) so Mithra's
real ``ModbusGenset`` and ``SunSpecBess`` drivers can be tested over real
Modbus TCP without touching hardware:
  * Unit 1 — DSE GenComm (pages 4/6/8 + site capacity registers)
  * Unit 2 — ComAp InteliGen (configurable register overrides)
  * Unit 3 — SunSpec BESS (models 1, 701 AC power, 713 SOC at base 40000)

All values come from the synthetic ``IslandPlant`` model (synthetic model,
indicative parameters). Never binds to external interfaces by default.
"""

from __future__ import annotations

import asyncio
import threading
from typing import Optional

from pymodbus.server import ModbusTcpServer
from pymodbus.simulator import DataType, SimData, SimDevice

from app.services.genset import GENSET_MAPS, RegisterMap
from app.services.relay import RELAY_MAPS, RelayRegisterMap
from app.sim.plant import SITE, IslandPlant

# Default Modbus unit IDs hosted by EmulatedModbusSite.
UNIT_DSE = 1
UNIT_COMAP = 2
UNIT_SUNSPEC = 3
UNIT_RELAY = 4

# DSE GenComm site-specific capacity register offsets (emulator convention).
DSE_UNITS_ONLINE_REG = 2100
DSE_UNIT_AVAIL_START_REG = 2101

# ComAp InteliGen emulator register layout (passed as RegisterMap overrides).
COMAP_KW_REG = 0
COMAP_HZ_REG = 1
COMAP_ALARM_REG = 2
COMAP_UNITS_ONLINE_REG = 10
COMAP_UNIT_AVAIL_START_REG = 11

# SunSpec model layout at base 40000 (matches app/services/bess.py offsets).
SUNSPEC_BASE = 40000
_M1_START = SUNSPEC_BASE + 2  # 40002, L=66
_M1_LEN = 66
_M701_START = _M1_START + 2 + _M1_LEN  # 40070, L=153
_M701_LEN = 153
_M713_START = _M701_START + 2 + _M701_LEN  # 40225, L=7
_M713_LEN = 7
_END_START = _M713_START + 2 + _M713_LEN  # 40234
_SUNSPEC_COUNT = (_END_START + 2) - SUNSPEC_BASE  # 236 registers


def _u16(value: int) -> int:
    """Clamp an unsigned integer into 16-bit Modbus register range."""
    return max(0, min(0xFFFF, int(value)))


def _i16(value: int) -> int:
    """Encode a signed 16-bit integer as two's-complement uint16."""
    clamped = max(-32768, min(32767, int(value)))
    return clamped & 0xFFFF


def _i32_words(value: int) -> tuple[int, int]:
    """Encode a signed 32-bit integer as two big-endian uint16 words."""
    clamped = max(-2147483648, min(2147483647, int(value)))
    raw = clamped & 0xFFFFFFFF
    return (raw >> 16) & 0xFFFF, raw & 0xFFFF


def _encode_sunspec_str(text: str, regs: int) -> list[int]:
    """Encode ASCII text into ``regs`` big-endian uint16 SunSpec registers."""
    raw = text.encode("ascii", "replace")[: regs * 2].ljust(regs * 2, b"\x00")
    return [int.from_bytes(raw[i : i + 2], "big") for i in range(0, regs * 2, 2)]


def dse_register_map(gensets: int = 2) -> RegisterMap:
    """Return the DSE GenComm RegisterMap matching ``EmulatedModbusSite`` Unit 1."""
    avail_regs = tuple(DSE_UNIT_AVAIL_START_REG + i for i in range(gensets))
    return GENSET_MAPS["dse_gencomm"].with_overrides(
        units_online_register=DSE_UNITS_ONLINE_REG,
        unit_available_kw_registers=avail_regs,
        available_kw_scale=1.0,
    )


def comap_register_map(gensets: int = 2) -> RegisterMap:
    """Return the ComAp InteliGen RegisterMap matching ``EmulatedModbusSite`` Unit 2."""
    avail_regs = tuple(COMAP_UNIT_AVAIL_START_REG + i for i in range(gensets))
    return GENSET_MAPS["comap_intelig"].with_overrides(
        kw_register=COMAP_KW_REG,
        hz_register=COMAP_HZ_REG,
        alarm_register=COMAP_ALARM_REG,
        units_online_register=COMAP_UNITS_ONLINE_REG,
        unit_available_kw_registers=avail_regs,
        available_kw_scale=1.0,
    )


def relay_register_map() -> RelayRegisterMap:
    """Return the generic RelayRegisterMap matching ``EmulatedModbusSite`` Unit 4."""
    return RELAY_MAPS["generic"]


class EmulatedModbusSite:
    """In-process pymodbus TCP server reflecting a live ``IslandPlant``.

    Runs ``ModbusTcpServer`` on a background thread with its own asyncio event
    loop. Every holding-register read invokes a live ``SimDevice`` action
    callback that serializes the current ``IslandPlant`` state onto the wire.
    """

    def __init__(
        self,
        plant: IslandPlant,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> None:
        """Bind the emulated Modbus devices to ``plant`` on ``host:port``."""
        self.plant = plant
        self.host = host
        self._requested_port = port
        self.port: int = port
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._server: Optional[ModbusTcpServer] = None
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._error: Optional[BaseException] = None

    def _build_devices(self) -> list[SimDevice]:
        """Construct DSE GenComm, ComAp InteliGen, and SunSpec BESS SimDevices."""
        n_gen = self.plant.site.gensets
        dse = GENSET_MAPS["dse_gencomm"]

        async def dse_action(
            _fc: int,
            start_address: int,
            _address: int,
            _count: int,
            regs: list[int],
            _set_values: object,
        ) -> None:
            p = self.plant
            alive = p.survived
            watts = int(round(p.total_gen_kw * 1000.0)) if alive else 0
            hi, lo = _i32_words(watts)
            regs[dse.kw_register - start_address] = hi
            regs[dse.kw_register + 1 - start_address] = lo
            hz_raw = _u16(round(p.f * dse.hz_scale)) if alive else 0
            regs[dse.hz_register - start_address] = hz_raw  # type: ignore[operator]
            regs[dse.alarm_register - start_address] = 0 if alive else 1  # type: ignore[operator]
            regs[DSE_UNITS_ONLINE_REG - start_address] = p.units_online if alive else 0
            for idx in range(n_gen):
                avail = round(p.avail_kw[idx]) if (alive and p.online[idx]) else 0
                regs[DSE_UNIT_AVAIL_START_REG + idx - start_address] = _u16(avail)

        async def comap_action(
            _fc: int,
            start_address: int,
            _address: int,
            _count: int,
            regs: list[int],
            _set_values: object,
        ) -> None:
            p = self.plant
            alive = p.survived
            regs[COMAP_KW_REG - start_address] = _i16(round(p.total_gen_kw)) if alive else 0
            regs[COMAP_HZ_REG - start_address] = _u16(round(p.f * 10.0)) if alive else 0
            regs[COMAP_ALARM_REG - start_address] = 0 if alive else 1
            regs[COMAP_UNITS_ONLINE_REG - start_address] = p.units_online if alive else 0
            for idx in range(n_gen):
                avail = round(p.avail_kw[idx]) if (alive and p.online[idx]) else 0
                regs[COMAP_UNIT_AVAIL_START_REG + idx - start_address] = _u16(avail)

        # Static SunSpec model header template at base 40000.
        sunspec_init = [0] * _SUNSPEC_COUNT
        sunspec_init[0] = 0x5375  # "Su"
        sunspec_init[1] = 0x6E53  # "nS"
        # Model 1: Common
        sunspec_init[_M1_START - SUNSPEC_BASE] = 1
        sunspec_init[_M1_START + 1 - SUNSPEC_BASE] = _M1_LEN
        mn_regs = _encode_sunspec_str("MithraSim", 16)
        md_regs = _encode_sunspec_str("SunSpec-BESS", 16)
        sunspec_init[_M1_START + 2 - SUNSPEC_BASE : _M1_START + 18 - SUNSPEC_BASE] = mn_regs
        sunspec_init[_M1_START + 18 - SUNSPEC_BASE : _M1_START + 34 - SUNSPEC_BASE] = md_regs
        # Model 701: DER AC Measurement (W at +10, W_SF at +116)
        sunspec_init[_M701_START - SUNSPEC_BASE] = 701
        sunspec_init[_M701_START + 1 - SUNSPEC_BASE] = _M701_LEN
        sunspec_init[_M701_START + 116 - SUNSPEC_BASE] = _i16(2)  # raw * 100 W = 0.1 kW steps
        # Model 713: DER Storage Capacity (SoC at +4, Pct_SF at +8)
        sunspec_init[_M713_START - SUNSPEC_BASE] = 713
        sunspec_init[_M713_START + 1 - SUNSPEC_BASE] = _M713_LEN
        sunspec_init[_M713_START + 8 - SUNSPEC_BASE] = _i16(-1)  # raw * 0.1 %
        # End marker
        sunspec_init[_END_START - SUNSPEC_BASE] = 0xFFFF
        sunspec_init[_END_START + 1 - SUNSPEC_BASE] = 0

        async def sunspec_action(
            _fc: int,
            start_address: int,
            _address: int,
            _count: int,
            regs: list[int],
            _set_values: object,
        ) -> None:
            p = self.plant
            # Model 701 W: positive = discharge; with W_SF = 2, raw = kW * 10.
            pb_raw = _i16(round(p.Pb * 10.0)) if p.survived else 0
            regs[_M701_START + 10 - start_address] = pb_raw
            regs[_M701_START + 116 - start_address] = _i16(2)
            # Model 713 SoC: with Pct_SF = -1, raw = soc_pct * 10.
            soc_raw = _u16(round(p.bess_soc_pct * 10.0))
            regs[_M713_START + 4 - start_address] = soc_raw
            regs[_M713_START + 8 - start_address] = _i16(-1)

        hz_reg = dse.hz_register
        alarm_reg = dse.alarm_register
        assert hz_reg is not None and alarm_reg is not None
        dse_dev = SimDevice(
            id=UNIT_DSE,
            simdata=[
                SimData(hz_reg, count=1, datatype=DataType.UINT16),
                SimData(dse.kw_register, count=2, datatype=DataType.UINT16),
                SimData(alarm_reg, count=1, datatype=DataType.UINT16),
                SimData(DSE_UNITS_ONLINE_REG, count=1 + n_gen, datatype=DataType.UINT16),
            ],
            action=dse_action,
        )
        comap_dev = SimDevice(
            id=UNIT_COMAP,
            simdata=[
                SimData(0, count=COMAP_UNIT_AVAIL_START_REG + n_gen, datatype=DataType.UINT16),
            ],
            action=comap_action,
        )
        relay_map = RELAY_MAPS["generic"]

        async def relay_action(
            _fc: int,
            start_address: int,
            _address: int,
            _count: int,
            regs: list[int],
            _set_values: object,
        ) -> None:
            p = self.plant
            pickup = p.survived and p.f < p.site.relay_pickup
            trip = p.relay_open and pickup
            closed = not p.relay_open
            word = 0
            if pickup:
                word |= relay_map.pickup_81u_mask
            if trip:
                word |= relay_map.trip_81u_mask
            if closed:
                word |= relay_map.breaker_closed_mask
            regs[relay_map.status_register - start_address] = word

        sunspec_dev = SimDevice(
            id=UNIT_SUNSPEC,
            simdata=[
                SimData(SUNSPEC_BASE, values=sunspec_init, datatype=DataType.UINT16),
            ],
            action=sunspec_action,
        )
        relay_dev = SimDevice(
            id=UNIT_RELAY,
            simdata=[
                SimData(relay_map.status_register, count=1, datatype=DataType.UINT16),
            ],
            action=relay_action,
        )
        return [dse_dev, comap_dev, sunspec_dev, relay_dev]

    def start(self) -> "EmulatedModbusSite":
        """Start the Modbus TCP server in a background thread and wait until ready."""
        if self._thread is not None:
            return self

        def _run() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop

            async def _start_server() -> None:
                server = ModbusTcpServer(
                    context=self._build_devices(),
                    address=(self.host, self._requested_port),
                )
                self._server = server
                await server.serve_forever(background=True)
                if server.transport is not None and server.transport.sockets:
                    self.port = int(server.transport.sockets[0].getsockname()[1])

            try:
                loop.run_until_complete(_start_server())
                self._ready.set()
                loop.run_forever()
            except BaseException as exc:  # pragma: no cover - startup failure
                self._error = exc
                self._ready.set()
            finally:
                loop.close()

        self._thread = threading.Thread(target=_run, name="mithra-modbus-sim", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=5.0):  # pragma: no cover - startup timeout
            raise RuntimeError("Emulated Modbus TCP server did not start within 5 s")
        if self._error is not None:  # pragma: no cover - startup error
            raise self._error
        return self

    def stop(self) -> None:
        """Gracefully shut down the Modbus TCP server and join its thread."""
        if self._loop is not None and self._server is not None:
            fut = asyncio.run_coroutine_threadsafe(self._server.shutdown(), self._loop)
            try:
                fut.result(timeout=5.0)
            except Exception:  # pragma: no cover - best effort
                pass
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        self._thread = None
        self._server = None
        self._loop = None

    def __enter__(self) -> "EmulatedModbusSite":
        """Start the emulated server when entering a context block."""
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        """Stop the emulated server when exiting a context block."""
        self.stop()


def main() -> int:  # pragma: no cover - manual bench runner
    """Run a standalone emulated Modbus TCP site on 127.0.0.1:5020."""
    import time

    plant = IslandPlant(SITE, bess_kw=500.0, relay_enabled=True)
    with EmulatedModbusSite(plant, host="127.0.0.1", port=5020) as srv:
        print(
            f"Emulated Modbus TCP site listening on {srv.host}:{srv.port} "
            f"(Unit {UNIT_DSE}=DSE, Unit {UNIT_COMAP}=ComAp, Unit {UNIT_SUNSPEC}=SunSpec)"
        )
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
