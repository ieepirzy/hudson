"""ObdConnection and python-obd against a strict ELM327 on a real tty."""

from __future__ import annotations

import asyncio

import obd
import pytest
import pytest_asyncio

from Hudson.core.connection import ConnectionConfig, ObdConnection
from Hudson.core.dtc import decode_dtc_list
from Hudson.core.uds_dtc import discover_ecus, scan_ecus_for_dtcs
from Hudson.tui.panes.dtcs import GET_PENDING_DTC
from tests.fixtures.strict_elm import StrictElm


@pytest.fixture
def link(tmp_path) -> str:
    return str(tmp_path / "elm")


@pytest_asyncio.fixture
async def rig(link):
    elm = StrictElm(link)
    conn = ObdConnection(ConnectionConfig(portstr=link, baudrate=38400, protocol="6"))
    await conn.connect()
    yield elm, conn
    await conn.close()


async def _rpm(conn) -> float | None:
    resp = await conn.query(obd.commands.RPM, force=True)
    return None if resp.is_null() else resp.value.magnitude


@pytest.mark.asyncio
async def test_at_commands_reach_the_adapter(rig) -> None:
    _, conn = rig
    assert await conn.send_at("ATRV") == "13.2V"


@pytest.mark.asyncio
async def test_obd_still_parses_after_atd(rig) -> None:
    _, conn = rig
    await conn.send_at("ATD")
    assert await _rpm(conn) == 960.5


@pytest.mark.asyncio
async def test_dtc_scan_reaches_every_module(rig) -> None:
    """Covers hex encoding, header switching, receive filters and flow control."""
    elm, conn = rig
    answered: set[int] = set()
    found = await scan_ecus_for_dtcs(conn, addresses=[0x7E0, 0x712, 0x713], answered=answered)
    codes = {addr: [r.dtc.code for r in recs] for addr, recs in found.items()}
    assert codes == {0x7E0: ["P0420"], 0x713: ["U0100", "C10AB", "C10AC"]}
    assert answered == {0x7E0, 0x713}
    assert "BINARY" not in elm.log


@pytest.mark.asyncio
async def test_polling_during_a_scan_goes_to_the_engine(rig) -> None:
    _, conn = rig
    assert await conn.probe_ecu_tester_present(0x713)
    assert await _rpm(conn) == 960.5
    assert await conn.probe_ecu_tester_present(0x713)


@pytest.mark.asyncio
async def test_pending_codes(rig) -> None:
    _, conn = rig
    resp = await conn.query(GET_PENDING_DTC, force=True)
    assert [d.code for d in decode_dtc_list(resp.value)] == ["P0420"]


@pytest.mark.asyncio
async def test_discovery_with_known_table(rig) -> None:
    _, conn = rig
    result = await discover_ecus(conn, "VW/Audi")
    assert {a: e.label for a, e in result.found.items()} == {0x7E0: "Engine", 0x713: "ABS / ESC"}


@pytest.mark.asyncio
async def test_cancelled_requests_do_not_overlap(rig) -> None:
    elm, conn = rig
    elm.delay = 0.05
    for _ in range(10):
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(conn.query_uds_at_addr(0x7E0, 0xF190), 0.02)
    assert await _rpm(conn) == 960.5
    assert elm.collisions == 0


@pytest.mark.asyncio
async def test_concurrent_queries_survive_a_reconnect(rig, link) -> None:
    elm, conn = rig
    elm.unplug()
    new = StrictElm(link)
    results = await asyncio.wait_for(asyncio.gather(*(_rpm(conn) for _ in range(5))), 15)
    assert results == [960.5] * 5
    assert new.log.count("ATZ") == 1


@pytest.mark.asyncio
async def test_init_recognises_an_audi_without_vin(rig, tmp_path, monkeypatch) -> None:
    from Hudson.core import init
    from Hudson.core.ecu_cache import EcuCache

    _, conn = rig
    monkeypatch.setattr(init, "EcuCache", lambda: EcuCache(tmp_path / "cache.db"))
    result = await asyncio.wait_for(init.run_init(conn, asyncio.Queue()), 30)
    assert result.vin is None
    assert result.manufacturer_name == "VW/Audi"
    assert set(result.discovered_ecus.found) == {0x7E0, 0x713}
