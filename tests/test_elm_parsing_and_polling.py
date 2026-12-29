"""ELM frame parsing, VAG calibration IDs, poller scheduling, log pane."""

from __future__ import annotations

import asyncio

import obd
import pytest

from Hudson.core.isotp import parse_elm_lines
from Hudson.core.poller import Poller, PollSpec
from Hudson.core.vin import is_vag_calibration_id
from tests.fixtures.fake_connection import FakeConnection


def test_parse_pending_then_multiframe_with_noise() -> None:
    lines = ["SEARCHING...", "7E8 03 7F 19 78", "7E8 10 0B 59 02 FF 04 20 00",
             "77D 02 7E 00", "7E8 21 08 01 71 00 08 00 00"]
    assert parse_elm_lines(lines) == [
        (0x7E8, bytes.fromhex("7F1978"), True),
        (0x77D, bytes.fromhex("7E00"), True),
        (0x7E8, bytes.fromhex("5902FF0420000801710008"), True),
    ]


def test_parse_reports_missing_frames() -> None:
    assert parse_elm_lines(["7E8100B5902FF042000"]) == [
        (0x7E8, bytes.fromhex("5902FF042000"), False)
    ]
    assert parse_elm_lines(["NO DATA", "CAN ERROR", "?", ""]) == []


@pytest.mark.parametrize("text, expected", [
    ("4F2910115B 0040", True), ("03L906022QK 1234", True), ("06F906056AB", True),
    ("30R93000", False), ("BK21-14C204-AB", False), ("391290123456", False),
])
def test_vag_calibration_id(text: str, expected: bool) -> None:
    assert is_vag_calibration_id(text) is expected


class _SlowConnection(FakeConnection):
    in_flight = peak = 0

    async def query(self, cmd, force=False):
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        try:
            return await super().query(cmd, force)
        finally:
            self.in_flight -= 1


@pytest.mark.asyncio
async def test_overloaded_poller_is_serial_fair_and_pausable() -> None:
    conn, queue = _SlowConnection(), asyncio.Queue()
    fast, slow = obd.commands.RPM, obd.commands.COOLANT_TEMP
    # 20 ms per request, so 100 Hz + 10 Hz cannot be met.
    poller = Poller(conn, [PollSpec(fast, 0.01), PollSpec(slow, 0.1)], queue)
    await poller.start()
    await asyncio.sleep(0.6)
    poller.pause()
    await asyncio.sleep(0.05)
    seen = [queue.get_nowait().command for _ in range(queue.qsize())]
    assert conn.peak == 1
    assert seen.count(fast) > seen.count(slow) >= 2
    await asyncio.sleep(0.1)
    assert queue.empty()
    poller.resume()
    await asyncio.sleep(0.1)
    assert not queue.empty()
    await poller.stop()


@pytest.mark.asyncio
async def test_log_pane_accepts_records_from_the_app_thread(capsys) -> None:
    import logging

    from textual.app import App

    from Hudson.tui.panes.log import LogPane

    class _App(App):
        def compose(self):
            yield LogPane()

    async with _App().run_test() as pilot:
        await pilot.pause()
        logging.getLogger("Hudson.test").warning("hello")
        await pilot.pause()
    assert "Logging error" not in capsys.readouterr().err
