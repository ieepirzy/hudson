"""Async connection layer.

python-obd's API is synchronous and blocks on serial I/O. python-obd ships
its own `Async` class but it's threaded, not asyncio-based, and would fight
Textual's event loop. So we run python-obd's blocking `query()` calls in
a thread pool via `asyncio.to_thread`, exposing a clean async interface.

pyserial is not thread-safe, so every exchange with the adapter goes through
`ObdConnection._io`: one asyncio.Lock, held until the worker thread has really
finished (even if the caller is cancelled), and also held while reconnecting.
Methods that talk to the adapter directly are synchronous, start with an
underscore, and may only run inside `_io`.
"""

from __future__ import annotations

import asyncio
import logging
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any, AsyncIterator, Callable

import obd
from obd import OBDCommand, OBDStatus
from obd.protocols import ECU

from Hudson.core.isotp import parse_elm_lines

if TYPE_CHECKING:
    from obd import OBDResponse

log = logging.getLogger(__name__)


def _first_payload(messages: list) -> bytes | None:
    """python-obd decoder returning the raw payload of the first message."""
    return bytes(messages[0].data) if messages else None


@dataclass(frozen=True, slots=True)
class ConnectionConfig:
    """Settings for opening an ELM327 connection."""

    portstr: str | None = None  # None = auto-detect (e.g. /dev/rfcomm0)
    baudrate: int | None = None  # None = auto-detect
    protocol: str | None = None  # None = auto-detect; "6" = ISO 15765-4 (CAN 11/500)
    fast: bool = True  # python-obd's "fast" mode reuses the last response if cached
    timeout: float = 0.1
    check_voltage: bool = False


_VOLTAGE_RE = re.compile(r"^\d+\.?\d*\s*[Vv]?$")

# ── UDS response types ────────────────────────────────────────────────────────

_ATST_UNIT: float = 0.004  # ELM327 ATST step: 4 ms per unit
MODE22_TIMEOUT_S: float = 0.25  # normal reply timeout; generous for clone hardware
PROBE_TIMEOUT_S: float = 0.1  # "is anyone there" probes; UDS allows an ECU 50 ms


def _atst_for(seconds: float) -> str:
    """Format an ELM327 ATST command for the given timeout in seconds."""
    val = max(1, min(0xFF, int(seconds / _ATST_UNIT + 0.5)))
    return f"ATST {val:02X}"


_NRC_NAMES: dict[int, str] = {
    0x10: "generalReject",
    0x11: "serviceNotSupported",
    0x12: "subFunctionNotSupported",
    0x13: "incorrectMessageLengthOrInvalidFormat",
    0x14: "responseTooLong",
    0x21: "busyRepeatRequest",
    0x22: "conditionsNotCorrect",
    0x24: "requestSequenceError",
    0x25: "noResponseFromSubnetComponent",
    0x26: "failurePreventsExecutionOfRequestedAction",
    0x31: "requestOutOfRange",
    0x33: "securityAccessDenied",
    0x35: "invalidKey",
    0x36: "exceededNumberOfAttempts",
    0x37: "requiredTimeDelayNotExpired",
    0x70: "uploadDownloadNotAccepted",
    0x71: "transferDataSuspended",
    0x72: "generalProgrammingFailure",
    0x73: "wrongBlockSequenceCounter",
    0x78: "requestCorrectlyReceivedResponsePending",
    0x7E: "subFunctionNotSupportedInActiveSession",
    0x7F: "serviceNotSupportedInActiveSession",
}


class UdsResponseStatus(Enum):
    OK = "ok"
    NO_RESPONSE = "no_response"
    NEGATIVE_RESPONSE = "negative_response"
    TRUNCATED = "truncated"
    LIKELY_TRUNCATED_MULTIFRAME = "likely_truncated_multiframe"


@dataclass(frozen=True, slots=True)
class UdsResponse:
    """Typed result of a UDS query — callers check .status before using .data."""

    status: UdsResponseStatus
    data: bytes = b""
    nrc: int = 0


class ObdConnection:
    """Async-friendly wrapper around `obd.OBD`."""

    def __init__(self, config: ConnectionConfig | None = None) -> None:
        self._config = config or ConnectionConfig()
        self._conn: obd.OBD | None = None
        self._opened = False  # True between connect() and close(), even while reconnecting
        self._lock = asyncio.Lock()
        # Address requested through send_at("ATSH ..."); None = adapter default.
        self._active_ecu_addr: int | None = None
        self._forget_adapter_state()

    def _forget_adapter_state(self) -> None:
        # What the adapter is set to right now, so unchanged settings are not resent.
        self._header: int | None = None
        self._wide_rx = False
        self._atst: str | None = None

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    async def connect(self) -> None:
        """Open the underlying serial connection in a worker thread."""
        async with self._lock:
            await self._in_thread(self._open)
            self._opened = True

    def _open(self) -> None:
        conn = obd.OBD(
            portstr=self._config.portstr,
            baudrate=self._config.baudrate,
            protocol=self._config.protocol,
            fast=self._config.fast,
            timeout=self._config.timeout,
            check_voltage=self._config.check_voltage,
        )
        status = conn.status()
        # Accept OBD_CONNECTED (protocol found) as well as CAR_CONNECTED (mode 01 works).
        # Hudson uses UDS/manufacturer protocols — mode 01 responsiveness is not required.
        if status in (OBDStatus.NOT_CONNECTED, OBDStatus.ELM_CONNECTED):
            conn.close()
            if status == OBDStatus.ELM_CONNECTED:
                raise ConnectionError(
                    "adapter found, but the car did not answer — is the ignition on?"
                )
            raise ConnectionError(
                f"no ELM327 adapter answered on {self._config.portstr or 'any serial port'} — "
                "is it plugged in and paired, and is another program using it?"
            )
        self._conn = conn
        self._forget_adapter_state()  # python-obd resets the adapter (ATZ) on open
        log.info("connected: protocol=%s port=%s", conn.protocol_name(), conn.port_name())
        self._log_adapter_state()
        self._set_timeout(MODE22_TIMEOUT_S)

    def _log_adapter_state(self) -> None:
        """Log firmware, protocol and voltage so misconfiguration can be diagnosed later."""
        firmware, protocol, voltage = (self._at(c).strip() for c in ("ATI", "ATDP", "ATRV"))
        log.info(
            "ELM327 state after init — firmware: %r  protocol: %r  voltage: %r",
            firmware, protocol, voltage,
        )
        if not _VOLTAGE_RE.match(voltage):
            log.warning(
                "ELM327: voltage read returned %r — adapter may not be seeing ignition power",
                voltage,
            )

    async def close(self) -> None:
        async with self._lock:
            self._opened = False
            conn, self._conn = self._conn, None
            if conn is not None:
                await self._in_thread(conn.close)

    async def _reconnect(self) -> None:
        """Reopen the port with exponential backoff. Call with self._lock held.

        Other callers wait on the lock meanwhile, so none of them can see a
        half-closed connection or start a second attempt.
        """
        delay = 1.0
        attempt = 0
        while True:
            attempt += 1
            log.warning("connection lost — reconnecting (attempt %d)…", attempt)
            old, self._conn = self._conn, None
            if old is not None:
                try:
                    await self._in_thread(old.close)
                except Exception as exc:
                    log.debug("closing the dead connection failed: %s", exc)
            try:
                await self._in_thread(self._open)
                log.info("reconnected after %d attempt(s)", attempt)
                return
            except Exception as exc:
                log.warning("reconnect attempt %d failed: %s — retrying in %.0fs", attempt, exc, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60.0)

    # ── Exclusive access ──────────────────────────────────────────────────────

    @staticmethod
    async def _in_thread(fn: Callable[..., Any], *args: Any) -> Any:
        """Run *fn* in a worker thread; if cancelled, wait for it before returning.

        A thread cannot be interrupted. Returning early would release the lock
        while it still reads the port, and the next request would then get a
        mixture of both replies.
        """
        task = asyncio.ensure_future(asyncio.to_thread(fn, *args))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await asyncio.wait([task])
                except asyncio.CancelledError:
                    continue
            if not task.cancelled():
                task.exception()  # mark as retrieved
            raise

    async def _io(self, fn: Callable[..., Any], *args: Any) -> Any:
        """Run one adapter exchange exclusively, reconnecting if the link dropped."""
        async with self._lock:
            if not self._opened:
                raise RuntimeError("not connected")
            if not self.is_connected:
                await self._reconnect()
            result = await self._in_thread(fn, *args)
            if not self.is_connected:
                await self._reconnect()
                result = await self._in_thread(fn, *args)
            return result

    # ── Adapter access (only inside _io) ──────────────────────────────────────

    def _send_line(self, text: str) -> list[str]:
        """Write one line to the adapter and return its reply lines."""
        conn = self._conn
        iface = getattr(conn, "interface", None)
        if iface is None:
            raise RuntimeError("no ELM327 interface available")
        # send_and_parse would push AT replies ("OK", "13.2V") through the OBD
        # parser, so use the private __send. It writes verbatim and needs bytes.
        lines = iface._ELM327__send(text.encode("ascii"))
        # python-obd sends a bare CR ("repeat last command") when a request equals
        # its previous one. The adapter would now repeat *this* line instead.
        conn._OBD__last_command = b""
        return lines or []

    def _at(self, cmd: str) -> str:
        return "\n".join(self._send_line(cmd))

    def _set_timeout(self, seconds: float) -> None:
        cmd = _atst_for(seconds)
        if cmd != self._atst:
            self._at(cmd)
            self._atst = cmd

    def _select_header(self, addr: int) -> None:
        """Address *addr* (11-bit CAN) and accept its replies.

        By default the ELM327 only receives 0x7E8-0x7EF and only sends flow
        control there. Other modules reply on manufacturer-specific IDs (request
        +8 on Ford, +0x6A on VAG), so accept all of 0x7xx for those and send flow
        control to the address being queried.
        """
        if addr == self._header:
            return
        if not self.supports_11bit_addressing:
            raise RuntimeError(f"cannot address 0x{addr:03X} on {self.protocol_name}")
        wide = not (0x7E0 <= addr <= 0x7E7 or addr == 0x7DF)
        self._header = None  # unknown until every command below has been sent
        cmds = [f"ATSH {addr:03X}"]
        if wide:
            cmds.append(f"ATFCSH {addr:03X}")
            if not self._wide_rx:
                cmds += ["ATFCSD 300000", "ATFCSM 1", "ATCF 700", "ATCM 700"]
        elif self._wide_rx:
            cmds += ["ATFCSM 0", "ATAR"]
        for cmd in cmds:
            reply = self._at(cmd)
            if "OK" not in reply:
                # Clones may lack the filter commands; without the header we would
                # be talking to the wrong module.
                if cmd.startswith("ATSH"):
                    raise RuntimeError(f"adapter rejected {cmd!r}: {reply!r}")
                log.warning("adapter rejected %r: %r", cmd, reply)
        self._wide_rx = wide
        self._header = addr

    def _reset_defaults(self, cmd: str) -> str:
        """Run ATD/ATZ, then restore the settings python-obd's parser relies on."""
        reply = self._at(cmd)
        self._active_ecu_addr = None
        self._forget_adapter_state()
        restore = ["ATE0", "ATH1", "ATL0"]
        protocol = self._conn.protocol_id()
        if protocol:
            # ATD falls back to the protocol stored in the adapter's memory.
            restore.append(f"ATTP{protocol}")
        for at in restore:
            self._at(at)
        self._set_timeout(MODE22_TIMEOUT_S)
        return reply

    def _query_standard(self, cmd: OBDCommand, force: bool) -> OBDResponse:
        """Send a standard OBD request, never to a module left over from a scan."""
        if self._header not in (None, 0x7E0, 0x7DF):
            self._select_header(0x7E0)
        self._set_timeout(MODE22_TIMEOUT_S)
        return self._conn.query(cmd, force=force)

    def _request(
        self,
        payload: bytes,
        addr: int | None = None,
        timeout: float = MODE22_TIMEOUT_S,
    ) -> tuple[bytes, bool]:
        """Send a raw service request; return (reply, complete), b"" if no reply.

        *addr* defaults to the address chosen with send_at("ATSH ...").
        """
        if addr is None and self._active_ecu_addr is not None and self._active_ecu_addr <= 0x7FF:
            addr = self._active_ecu_addr
        if addr is not None:
            self._select_header(addr)
        self._set_timeout(timeout)

        if not self.supports_11bit_addressing:
            # K-line / 29-bit: let python-obd's protocol parser handle the framing.
            # The ELM327 takes requests as ASCII hex, which python-obd sends verbatim.
            cmd = OBDCommand(
                "RAW", "raw service request", payload.hex().upper().encode("ascii"),
                0, _first_payload, ECU.ALL, False,
            )
            resp = self._conn.query(cmd, force=True)
            return (b"" if resp.is_null() or resp.value is None else resp.value), True

        negative: tuple[bytes, bool] = (b"", True)
        for _can_id, data, complete in parse_elm_lines(self._send_line(payload.hex().upper())):
            if data[:1] == bytes([payload[0] + 0x40]):
                return data, complete
            # 0x78 = "still working on it"; the real answer follows.
            if data[:2] == bytes([0x7F, payload[0]]) and data[2:3] != b"\x78":
                negative = (data, complete)
        return negative

    # ── Public queries ────────────────────────────────────────────────────────

    async def query(self, cmd: OBDCommand, force: bool = False) -> OBDResponse:
        """Send a single standard OBD command, awaiting the response.

        If the adapter disconnects mid-session, callers block until it is back
        online and the command is repeated once.
        """
        return await self._io(self._query_standard, cmd, force)

    async def supported_commands(self) -> set[OBDCommand]:
        """Return the set of commands the connected vehicle reports as supported."""
        if self._conn is None:
            raise RuntimeError("not connected")
        # `supported_commands` is a property that reads pre-probed state, no I/O.
        return set(self._conn.supported_commands)

    @property
    def is_mock(self) -> bool:
        return False

    async def query_uds(self, service: int, identifier: int, timeout: float = MODE22_TIMEOUT_S) -> bytes | None:
        """Send a UDS ReadDataByIdentifier (0x22) request to the active address.

        Only service 0x22 is permitted. Returns the data bytes on a positive
        response (0x62), or None on negative response (0x7F) or no reply.
        """
        if service != 0x22:
            raise ValueError(f"only UDS service 0x22 is permitted; got {service:#04x}")
        ident = identifier.to_bytes(2, "big")
        raw, _ = await self._io(self._request, b"\x22" + ident, None, timeout)
        return raw[3:] if raw[:3] == b"\x62" + ident else None

    async def query_uds_at_addr(
        self,
        ecu_addr: int,
        identifier: int,
        timeout: float = MODE22_TIMEOUT_S,
    ) -> UdsResponse:
        """Send UDS 0x22 ReadDataByIdentifier to a specific ECU address.

        Returns a UdsResponse; callers should check .status before using .data.
        """
        ident = identifier.to_bytes(2, "big")
        raw, complete = await self._io(self._request, b"\x22" + ident, ecu_addr, timeout)
        if raw[:1] == b"\x7F":
            return self._negative(raw, f"0x22 0x{identifier:04X}", ecu_addr)
        if raw[:3] != b"\x62" + ident:
            return UdsResponse(UdsResponseStatus.NO_RESPONSE)
        status = UdsResponseStatus.OK if complete else UdsResponseStatus.TRUNCATED
        return UdsResponse(status, data=raw[3:])

    @staticmethod
    def _negative(raw: bytes, what: str, ecu_addr: int) -> UdsResponse:
        nrc = raw[2] if len(raw) > 2 else 0
        # DEBUG: a sweep gets one of these for nearly every identifier.
        log.debug(
            "UDS %s @ 0x%03X: NRC 0x%02X (%s)",
            what, ecu_addr, nrc, _NRC_NAMES.get(nrc, "unknown"),
        )
        return UdsResponse(UdsResponseStatus.NEGATIVE_RESPONSE, nrc=nrc)

    async def query_uds_dtc_at_addr(
        self,
        ecu_addr: int,
        sub_fn: int,
        params: bytes = b"",
    ) -> UdsResponse:
        """Send a UDS 0x19 (ReadDTCInformation) request to a specific ECU address.

        LIKELY_TRUNCATED_MULTIFRAME means frames are missing (ELM327 clones often
        fail to send flow control); .data still holds what arrived so the caller
        can decode the complete 4-byte records.
        """
        request = bytes([0x19, sub_fn]) + params
        raw, complete = await self._io(self._request, request, ecu_addr)
        if raw[:1] == b"\x7F":
            return self._negative(raw, f"0x19 sub_fn=0x{sub_fn:02X}", ecu_addr)
        # Response layout: [0x59, sub_fn, DTCStatusAvailabilityMask, record…]
        # ISO 14229-1: mask byte always present for sub_fn 0x02 and 0x0A.
        if len(raw) < 3 or raw[1] != sub_fn:
            return UdsResponse(UdsResponseStatus.NO_RESPONSE)
        records = raw[3:]
        if not complete or len(records) % 4 != 0:
            log.warning(
                "UDS 0x19 @ 0x%03X: reply cut short; %d complete record(s) decodable",
                ecu_addr, len(records) // 4,
            )
            return UdsResponse(UdsResponseStatus.LIKELY_TRUNCATED_MULTIFRAME, data=records)
        return UdsResponse(UdsResponseStatus.OK, data=records)

    async def query_enhanced_local(self, local_id: int, timeout: float = MODE22_TIMEOUT_S) -> bytes | None:
        """Send a mode 0x21 ReadDataByLocalIdentifier request.

        Used for Toyota enhanced data streams over CAN/ISO-TP. Returns the data
        bytes following the positive-response header (0x61 + local_id), or None
        on a negative response or no reply.

        Not to be confused with KWP2000 query_block — that uses K-line transport.
        """
        raw, _ = await self._io(self._request, bytes([0x21, local_id]), None, timeout)
        return raw[2:] if raw[:2] == bytes([0x61, local_id]) else None

    async def send_at(self, cmd: str) -> str:
        """Send an ELM327 AT command; returns response string best-effort."""
        upper = cmd.strip().upper().replace(" ", "")

        def _send() -> str:
            try:
                if upper in ("ATD", "ATZ"):
                    return self._reset_defaults(cmd)
                if upper.startswith("ATSH"):
                    addr = int(upper[4:], 16)
                    self._active_ecu_addr = addr
                    if addr <= 0x7FF:
                        self._select_header(addr)
                        return "OK"
                    self._header = None  # K-line or 29-bit header
                return self._at(cmd)
            except Exception as exc:
                log.warning("AT command %r failed: %s", cmd, exc)
                return ""

        return await self._io(_send)

    async def query_kwp_service(
        self,
        service: int,
        payload: bytes = b"",
        timeout: float = 0.3,
    ) -> bytes | None:
        """Send a KWP2000 service request over the active transport.

        Returns the response bytes (positive-response byte stripped), or None
        on negative response or no reply.  For K-line, only call after
        send_at("ATSP3").
        """
        raw, _ = await self._io(self._request, bytes([service]) + payload, None, timeout)
        return raw[1:] if raw[:1] == bytes([service + 0x40]) else None

    async def query_functional_mode01(self, pid: int = 0x00) -> list[int]:
        """Broadcast Mode 01 PID to the J1979 functional address (0x7DF).

        Returns the CAN IDs the replies came from (e.g. 0x7E8 for the ECM).
        Only call this on a CAN protocol; see ``is_can_protocol``.
        """
        def _send() -> list[int]:
            self._select_header(0x7DF)
            self._set_timeout(MODE22_TIMEOUT_S)
            replies = parse_elm_lines(self._send_line(f"01{pid:02X}"))
            return sorted({can_id for can_id, data, _ in replies if data[:1] == b"\x41"})

        return await self._io(_send)

    async def probe_ecu_tester_present(self, addr: int) -> bool:
        """Send TesterPresent (0x3E 0x00) to *addr*; True if a module is there.

        A refusal (``0x7F 0x3E …``) counts: something had to be there to send it.
        Only call this on a CAN protocol; see ``is_can_protocol``.
        """
        raw, _ = await self._io(self._request, b"\x3E\x00", addr, PROBE_TIMEOUT_S)
        return bool(raw)

    async def send_tester_present(self) -> None:
        """Send UDS TesterPresent (0x3E 0x00) keepalive — best-effort, never raises."""
        try:
            await self._io(self._request, b"\x3E\x00")
        except Exception as exc:
            log.warning("TesterPresent keepalive failed: %s", exc)

    @property
    def is_connected(self) -> bool:
        if self._conn is None:
            return False
        return self._conn.status() not in (OBDStatus.NOT_CONNECTED, OBDStatus.ELM_CONNECTED)

    @property
    def protocol_name(self) -> str:
        return self._conn.protocol_name() if self._conn else ""

    @property
    def active_ecu_addr(self) -> int | None:
        """The address the adapter is set to, or the one selected with ATSH."""
        return self._header if self._header is not None else self._active_ecu_addr

    @property
    def is_can_protocol(self) -> bool:
        """True only when the active ELM327 protocol is a CAN variant (ISO 15765 / SAE J1939).

        Transmitting CAN frames at the wrong bit rate can cause bus errors on the
        vehicle network.  Always verify this before issuing any CAN-layer request.
        """
        return "CAN" in self.protocol_name

    @property
    def supports_11bit_addressing(self) -> bool:
        """True when modules can be addressed by 11-bit CAN ID (0x7xx)."""
        return self._conn is not None and self._conn.protocol_id() in ("6", "8")

    @property
    def transport_label(self) -> str:
        return "CAN" if self.is_can_protocol else "K-line"

    @asynccontextmanager
    async def session(self) -> AsyncIterator[ObdConnection]:
        await self.connect()
        try:
            yield self
        finally:
            await self.close()
