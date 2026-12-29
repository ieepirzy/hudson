"""Tiered async poller for live PIDs.

Different PIDs have different useful sampling rates:

  - RPM, throttle, speed: 10 Hz (fast-changing, drive feel)
  - Coolant, intake air, voltage: 1 Hz (slow physical processes)
  - Fuel level, ambient temp: 0.2 Hz (essentially static during a session)

An ELM327 over Bluetooth manages roughly 10-20 requests per second in total,
less than the catalogue asks for. One task therefore sends one request at a
time, always for the command that is furthest behind relative to its own period.
When the link is too slow every gauge slows down proportionally, and a DTC scan
never has to wait behind more than one queued poll.

Each command emits readings into an asyncio.Queue that the TUI consumes.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from obd import OBDCommand, OBDResponse

    from .core.connection import ObdConnection

log = logging.getLogger(__name__)

_MAX_BACKOFF_S = 30.0
_NULLS_BEFORE_BACKOFF = 3


@dataclass(frozen=True, slots=True)
class PollSpec:
    """How often to poll a single command."""

    command: OBDCommand
    period_s: float  # 0.1 = 10 Hz, 1.0 = 1 Hz, 5.0 = 0.2 Hz


@dataclass(frozen=True, slots=True)
class Reading:
    """A single sample emitted by the poller."""

    command: OBDCommand
    response: OBDResponse
    received_at: float  # monotonic seconds


@dataclass(slots=True)
class _Slot:
    spec: PollSpec
    due: float
    errors: int = 0  # consecutive exceptions
    nulls: int = 0  # consecutive empty replies


class Poller:
    """Drive a `ObdConnection` against a list of `PollSpec`s, emitting Readings."""

    def __init__(
        self,
        connection: ObdConnection,
        specs: list[PollSpec],
        out_queue: asyncio.Queue[Reading],
        *,
        on_reading: Callable[[Reading], None] | None = None,
    ) -> None:
        self._conn = connection
        self._specs = specs
        self._out = out_queue
        self._on_reading = on_reading
        self._task: asyncio.Task[None] | None = None
        self._running = asyncio.Event()
        self._running.set()

    async def start(self) -> None:
        if self._task is not None:
            raise RuntimeError("poller already started")
        self._task = asyncio.create_task(self._run())
        log.info("poller started with %d commands", len(self._specs))

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    def pause(self) -> None:
        """Stop sending requests, e.g. while a DTC scan needs the adapter."""
        self._running.clear()

    def resume(self) -> None:
        self._running.set()

    async def _run(self) -> None:
        now = monotonic()
        slots = [_Slot(spec, now) for spec in self._specs]
        while slots:
            await self._running.wait()
            now = monotonic()
            due = [s for s in slots if s.due <= now]
            if not due:
                await asyncio.sleep(min(s.due for s in slots) - now)
                continue
            await self._poll(max(due, key=lambda s: (now - s.due) / s.spec.period_s))

    async def _poll(self, slot: _Slot) -> None:
        command, period = slot.spec.command, slot.spec.period_s
        started = monotonic()
        try:
            response = await self._conn.query(command)
        except Exception as exc:
            slot.errors += 1
            # Log the first failure in a row only; a sick PID must not flood the log.
            level = logging.ERROR if slot.errors == 1 else logging.DEBUG
            log.log(level, "query failed for %s: %s", command.name, exc, exc_info=slot.errors == 1)
            slot.due = monotonic() + min(period * 5, _MAX_BACKOFF_S)
            return
        slot.errors = 0

        reading = Reading(command=command, response=response, received_at=monotonic())
        await self._out.put(reading)
        if self._on_reading is not None:
            try:
                self._on_reading(reading)
            except Exception:
                log.warning("on_reading callback raised for %s", command.name, exc_info=True)

        # An unanswered request costs a full adapter timeout, so ask less often.
        slot.nulls = slot.nulls + 1 if response.is_null() else 0
        if slot.nulls >= _NULLS_BEFORE_BACKOFF:
            slot.due = started + min(period * 10, _MAX_BACKOFF_S)
        else:
            # Keep the cadence; when behind, restart it rather than catching up.
            slot.due = max(slot.due + period, started)
