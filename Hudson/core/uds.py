"""UDS discovery engine — read-only service 0x22 (ReadDataByIdentifier) only.

Safety contract:
  Only service 0x22 is ever sent.  Services 0x27 (security access), 0x2E
  (write data), 0x2F (I/O control), 0x31 (routine control), and 0x34–0x36
  (memory transfer) are intentionally absent from this module.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from time import monotonic

from Hudson.core.connection import ObdConnection, UdsResponseStatus
from Hudson.core.ecu_cache import EcuCache

log = logging.getLogger(__name__)

# ── Identifier ranges ─────────────────────────────────────────────────────────

# Default P1 range: ISO 14229 standardised vehicle-info block + common extended data.
PRIORITY1_RANGES: list[tuple[int, int]] = [
    (0xF100, 0xF1FF),  # standardised vehicle info (VIN, SW versions, …)
    (0x0600, 0x06FF),  # common UDS extended data
]

# VAG-specific P1 additions: Ross-Tech VCDS measuring-block identifiers for
# engine (0xF4xx) and transmission (0xF6xx) parameter groups.
# Source: VAG K+CAN sniffed protocol notes / vw_audi.py module header.
_PRIORITY1_RANGES_VAG: list[tuple[int, int]] = [
    (0xF100, 0xF1FF),
    (0xF400, 0xF4FF),  # VAG engine measuring blocks
    (0xF600, 0xF6FF),  # VAG transmission data
    (0x0600, 0x06FF),
]

# Maps InitResult.manufacturer_name (lowercased) → priority-1 ranges.
_PRIORITY1_RANGES_BY_MAKE: dict[str, list[tuple[int, int]]] = {
    "vw/audi": _PRIORITY1_RANGES_VAG,
}

PRIORITY2_RANGES: list[tuple[int, int]] = [
    (0x0000, 0xFFFF),  # full sweep — background only, 5 req/sec
]


def _priority1_ranges_for_make(make: str) -> list[tuple[int, int]]:
    return _PRIORITY1_RANGES_BY_MAKE.get(make.lower(), PRIORITY1_RANGES)

# Fake responding identifiers returned in --mock mode.
MOCK_UDS_IDENTIFIERS: list[int] = [0xF189, 0xF190, 0xF400, 0xF401, 0xF40B, 0xF40C]
_MOCK_IDENTIFIER_SET: frozenset[int] = frozenset(MOCK_UDS_IDENTIFIERS)

# Mock responses keyed by identifier — data bytes after stripping UDS header.
_MOCK_RESPONSES: dict[int, bytes] = {
    0xF189: b"0001\x00",                          # ECU SW version "0001"
    0xF190: b"WV2ZZZ7HZ8H123456",                 # VIN
    0xF400: bytes([0x00, 0x0F, 0x00, 0x00]),       # boost actual
    0xF401: bytes([0x00, 0x12, 0x00, 0x00]),       # boost setpoint
    0xF40B: bytes([0x01, 0x2C]),                   # boost pressure actual (kPa)
    0xF40C: bytes([0x01, 0x40]),                   # boost pressure specified (kPa)
}

_SAVE_BATCH_SIZE = 50
_PRIORITY2_RATE = 5.0          # max requests per second for background sweep
_KEEPALIVE_INTERVAL = 4.0      # seconds between TesterPresent keepalives

ProgressCallback = Callable[[int, int, int, bool], Awaitable[None]]


def _build_identifiers(ranges: list[tuple[int, int]]) -> list[int]:
    ids: list[int] = []
    for start, end in ranges:
        ids.extend(range(start, end + 1))
    return ids


class UdsDiscovery:
    """Discover which UDS identifiers an ECU responds to via service 0x22."""

    def __init__(
        self,
        connection: ObdConnection,
        cache: EcuCache,
        ecu_version: str,
        make: str = "",
        ecu_addr: int = 0x7E0,
    ) -> None:
        self._connection = connection
        self._cache = cache
        self.ecu_version = ecu_version
        self._make = make
        self._ecu_addr = ecu_addr
        self._p1_responding: list[int] = []

    @property
    def cache_key(self) -> str:
        """Cache key incorporating ECU address so per-address data is isolated."""
        return f"{self._ecu_addr:03X}:{self.ecu_version}"

    async def read_ecu_version(self) -> str | None:
        """Query identifier 0xF189 (SW version string) and return decoded text."""
        response = await self._connection.query_uds_at_addr(self._ecu_addr, 0xF189)
        if not response.data:
            return None
        return response.data.decode("ascii", errors="replace").strip("\x00 ")

    # ── Priority 1 ───────────────────────────────────────────────────────────

    async def run_priority1(self, on_progress: ProgressCallback) -> list[int]:
        """Probe PRIORITY1_RANGES.  Returns list of responding identifier ints."""
        if self._connection.is_mock:
            return await self._run_priority1_mock(on_progress)
        if await self._cache.priority1_complete(self.cache_key):
            self._p1_responding = await self._cached_responders()
            return self._p1_responding
        return await self._run_priority1_real(on_progress)

    async def _cached_responders(self) -> list[int]:
        rows = await self._cache.get_discovered_identifiers(self.cache_key)
        return [r["identifier"] for r in rows if r["responded"]]

    async def _run_priority1_real(self, on_progress: ProgressCallback) -> list[int]:
        identifiers = _build_identifiers(_priority1_ranges_for_make(self._make))
        total = len(identifiers)

        # Resume from a previous interrupted run if possible.
        start_idx = 0
        saved = await self._cache.get_progress(self.cache_key)
        if saved and saved[1] == "priority1":
            last = saved[0]
            for i, ident in enumerate(identifiers):
                if ident > last:
                    start_idx = i
                    break

        # When resuming, keep what the interrupted run already found.
        responding: list[int] = await self._cached_responders() if start_idx else []
        batch: list[tuple[int, bool, bytes | None]] = []
        last_keepalive = monotonic()

        for i, identifier in enumerate(identifiers[start_idx:], start=start_idx):
            responded, raw = await self._probe_identifier(identifier)
            if responded and identifier not in responding:
                responding.append(identifier)
            batch.append((identifier, responded, raw))

            if len(batch) >= _SAVE_BATCH_SIZE:
                await self._cache.save_identifiers_batch(self.cache_key, batch)
                await self._cache.save_progress(self.cache_key, identifier, "priority1")
                batch.clear()

            now = monotonic()
            if now - last_keepalive >= _KEEPALIVE_INTERVAL:
                await self._connection.send_tester_present()
                last_keepalive = now

            await on_progress(i + 1, total, identifier, responded)

        if batch:
            await self._cache.save_identifiers_batch(self.cache_key, batch)

        vin_prefix = self.ecu_version[:3] if len(self.ecu_version) >= 3 else self.ecu_version
        await self._cache.mark_priority1_complete(self.cache_key, vin_prefix)
        self._p1_responding = responding
        return responding

    async def _run_priority1_mock(self, on_progress: ProgressCallback) -> list[int]:
        """Fake priority-1 sweep with animated progress (~2 seconds)."""
        identifiers = _build_identifiers(_priority1_ranges_for_make(self._make))
        total = len(identifiers)
        responding: list[int] = []

        # Sleep every 32 iterations so the progress bar animates smoothly.
        # (total / 32) * 0.065 ≈ 2.08 s for 1024 identifiers.
        for i, identifier in enumerate(identifiers):
            responded = identifier in _MOCK_IDENTIFIER_SET
            if responded:
                responding.append(identifier)
            if i % 32 == 0:
                await asyncio.sleep(0.065)
            await on_progress(i + 1, total, identifier, responded)

        self._p1_responding = responding
        return responding

    # ── Priority 2 (background) ───────────────────────────────────────────────

    async def run_priority2_background(
        self,
        on_progress: ProgressCallback | None = None,
    ) -> None:
        """Full 0x0000–0xFFFF sweep at ≤5 req/sec.  Designed for asyncio.create_task()."""
        if self._connection.is_mock:
            return

        if not self._p1_responding:
            # ECU didn't respond to any priority-1 identifier; skip the full sweep.
            log.info("priority1 found no responses — skipping priority2 sweep")
            return
        info = await self._cache.get_ecu_version_info(self.cache_key)
        if info and info["priority2_complete"]:
            log.info("priority2 sweep already done for %s", self.cache_key)
            return

        identifiers = _build_identifiers(PRIORITY2_RANGES)
        total = len(identifiers)

        start_idx = 0
        saved = await self._cache.get_progress(self.cache_key)
        if saved and saved[1] == "priority2":
            last = saved[0]
            for i, ident in enumerate(identifiers):
                if ident > last:
                    start_idx = i
                    break

        batch: list[tuple[int, bool, bytes | None]] = []
        delay = 1.0 / _PRIORITY2_RATE
        last_keepalive = monotonic()

        for i, identifier in enumerate(identifiers[start_idx:], start=start_idx):
            responded, raw = await self._probe_identifier(identifier)
            batch.append((identifier, responded, raw))

            if len(batch) >= _SAVE_BATCH_SIZE:
                await self._cache.save_identifiers_batch(self.cache_key, batch)
                await self._cache.save_progress(self.cache_key, identifier, "priority2")
                batch.clear()

            if on_progress is not None:
                await on_progress(i + 1, total, identifier, responded)

            now = monotonic()
            if now - last_keepalive >= _KEEPALIVE_INTERVAL:
                await self._connection.send_tester_present()
                last_keepalive = now

            await asyncio.sleep(delay)

        if batch:
            await self._cache.save_identifiers_batch(self.cache_key, batch)

        await self._cache.mark_priority2_complete(self.cache_key)

    # ── Internal ──────────────────────────────────────────────────────────────

    async def _probe_identifier(self, identifier: int) -> tuple[bool, bytes | None]:
        # No asyncio timeout here: the adapter enforces its own (ATST), and one
        # Bluetooth round trip alone can exceed any useful value.
        try:
            response = await self._connection.query_uds_at_addr(self._ecu_addr, identifier)
            ok = response.status in (UdsResponseStatus.OK, UdsResponseStatus.TRUNCATED)
            return (ok, response.data if ok else None)
        except Exception as exc:
            # Something unexpected: CAN framing error, serial
            # fault, ELM327 in a bad state. Log at WARNING so it's visible in
            # the log file without a full traceback (which would be repeated
            # 1024+ times during a sweep and drown everything else).
            log.warning("UDS probe 0x%04X unexpected error: %s", identifier, exc)
            return (False, None)
