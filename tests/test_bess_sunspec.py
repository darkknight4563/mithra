"""SunSpec Modbus battery reader — mocked pymodbus client, no network."""

from types import SimpleNamespace
from unittest.mock import create_autospec

import pytest
from pymodbus.client import ModbusTcpClient
from pymodbus.exceptions import ConnectionException

from app.config import Settings
from app.services.bess import SunSpecBess, _scaled, get_bess

BASE = 40000
# Model lengths (L) from the SunSpec model JSON: points after ID and L.
LENGTHS = {1: 66, 701: 153, 713: 7, 802: 62}


def _u16(value: int) -> int:
    """Two's-complement 16-bit register value."""
    return value & 0xFFFF


def _layout(blocks, base=BASE):
    """Register table for a SunSpec map: marker, models, end marker.

    ``blocks`` is a list of (model_id, {offset from model start: raw value}).
    """
    regs = [0x5375, 0x6E53]
    for model_id, points in blocks:
        body = [0] * (2 + LENGTHS[model_id])
        body[0], body[1] = model_id, LENGTHS[model_id]
        for offset, raw in points.items():
            body[offset] = raw
        regs += body
    regs += [0xFFFF, 0]
    return {base + i: v for i, v in enumerate(regs)}


def _client(table):
    """Autospec'd client: rejects wrong kwargs (e.g. pymodbus 2.x ``slave=``)."""
    client = create_autospec(ModbusTcpClient, instance=True)

    def read(address, *, count=1, device_id=1, no_response_expected=False):
        values = [table.get(address + i) for i in range(count)]
        missing = any(v is None for v in values)
        return SimpleNamespace(isError=lambda: missing, registers=values)

    client.read_holding_registers.side_effect = read
    return client


def _common(name="ACME"):
    """Model 1 points with a manufacturer string at offset 2."""
    raw = name.encode().ljust(32, b"\0")
    return {2 + i: int.from_bytes(raw[2 * i:2 * i + 2], "big") for i in range(16)}


def test_scale_factor_and_unimplemented_values():
    """raw x 10^SF, signed handling, and the SunSpec 'not implemented' codes."""
    assert _scaled(1234, _u16(-1), False) == pytest.approx(123.4)
    assert _scaled(_u16(-500), 2, True) == pytest.approx(-50000.0)
    assert _scaled(0x8000, 0, True) is None  # int16 not implemented
    assert _scaled(0xFFFF, 0, False) is None  # uint16 not implemented
    assert _scaled(100, 0x8000, False) is None  # scale factor not implemented


def test_reads_ac_power_from_701_and_soc_from_713():
    """701 W (+ = generation = discharge) and 713 SoC are the preferred points."""
    table = _layout([
        (1, _common()),
        (701, {10: 25000, 116: 1}),  # 250 000 W
        (713, {4: 655, 8: _u16(-1)}),  # 65.5 %
        (802, {11: 10, 56: 0, 47: 1, 63: 0}),  # must be ignored
    ])
    bess = SunSpecBess("h", client=_client(table))
    r = bess.read()
    assert r.power_kw == pytest.approx(250.0)
    assert r.soc_pct == pytest.approx(65.5)
    assert sorted(bess.models) == [1, 701, 713, 802]


def test_negative_ac_power_is_charging():
    """Absorption is negative in 701, i.e. the battery is charging."""
    table = _layout([(701, {10: _u16(-12000), 116: 0}), (713, {4: 50, 8: 0})])
    assert SunSpecBess("h", client=_client(table)).read().power_kw == pytest.approx(-12.0)


def test_falls_back_to_802_with_configured_dc_sign():
    """Without 701/713, model 802 W and SoC are used; W gets BESS_DC_POWER_SIGN."""
    table = _layout([(802, {11: 80, 56: 0, 47: 3000, 63: 0})])
    r = SunSpecBess("h", dc_power_sign=-1.0, client=_client(table)).read()
    assert r.power_kw == pytest.approx(-3.0)
    assert r.soc_pct == pytest.approx(80.0)


def test_unimplemented_701_power_falls_back_to_802():
    """A 701 W of 0x8000 (not implemented) is skipped, not read as -32768."""
    table = _layout([(701, {10: 0x8000, 116: 0}), (802, {11: 40, 56: 0, 47: 7, 63: 3})])
    assert SunSpecBess("h", client=_client(table)).read().power_kw == pytest.approx(7.0)


def test_no_marker_or_missing_points_reads_as_stale():
    """No SunS marker, or no power/SOC point: an epoch-stamped (stale) reading."""
    no_marker = {BASE: 0, BASE + 1: 0}
    r = SunSpecBess("h", client=_client(no_marker)).read()
    assert r.timestamp.year == 1970
    only_soc = _layout([(713, {4: 50, 8: 0})])
    assert SunSpecBess("h", client=_client(only_soc)).read().timestamp.year == 1970


def test_link_loss_returns_last_good_reading_and_rescans():
    """A dead link keeps the old timestamp, so the controller sees it as stale."""
    table = _layout([(701, {10: 1000, 116: 0}), (713, {4: 90, 8: 0})])
    client = _client(table)
    bess = SunSpecBess("h", client=client)
    good = bess.read()
    client.read_holding_registers.side_effect = ConnectionException("down")
    again = bess.read()
    assert again.timestamp == good.timestamp
    assert again.power_kw == good.power_kw
    assert bess.models is None  # rescan on the next read


def test_custom_base_address():
    """Maps at 50000 (or 0) are found when BESS_SUNSPEC_BASE says so."""
    table = _layout([(701, {10: 2000, 116: 0}), (713, {4: 70, 8: 0})], base=50000)
    bess = SunSpecBess("h", base=50000, client=_client(table))
    assert bess.read().power_kw == pytest.approx(2.0)


def test_get_bess_sunspec_backend():
    """BESS_BACKEND=SUNSPEC builds the SunSpec reader with the configured params."""
    bess = get_bess(Settings(bess_backend="SUNSPEC", bess_host="10.0.0.5", bess_unit_id=3))
    assert isinstance(bess, SunSpecBess)
    assert bess.unit_id == 3 and bess.base == 40000
    assert get_bess(Settings()) is None
