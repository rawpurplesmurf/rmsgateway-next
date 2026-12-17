"""
Transparent Winlink CMS Proxy Session.

Bridges a connected-mode AX.25 radio client (Pat, WoAD, Winlink Express) to the
Winlink Common Message Server (``cms.winlink.org:8772``):

  1. Open a TCP connection to ``cms_host:cms_port`` (with connect timeout).
  2. Complete the Winlink CMS Telnet login transparently on the radio client's
     behalf (``Callsign :`` → client base callsign, ``Password :`` → ``CMSTelnet``)
     and coalesce the CMS B2F greeting (``[WL2K-...]``, ``;PQ:``, ``CMS>``) with
     ``*** <gateway_callsign> Connected to CMS`` into a single RF transmission.
  3. Pump raw B2F text and binary LZHUF frames transparently byte-for-byte in
     both directions while honoring half-duplex 1200-baud RF constraints:
       - Coalesce tiny back-to-back CMS TCP segments (up to ``PACLEN``)
       - Filter standalone CMS keepalive lines (``;;;;;;``)
       - Pause AX.25 T1 retransmits during active multi-frame client uploads
         following CMS ``FS +`` and resume T1 on the next CMS response
       - Drain outbound AX.25 frames and wait briefly for client ``DISC`` when
         CMS closes TCP (e.g. immediately after sending ``FQ\\r``)
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from opentelemetry.trace import Status, StatusCode

from rmsgateway.ax25.session import PACLEN
from rmsgateway.telemetry import trace_operation
from rmsgateway.transport import RFSession

if TYPE_CHECKING:
    pass

log = logging.getLogger(__name__)

CMS_CONNECT_TIMEOUT = 15.0     # seconds to open TCP connection to CMS
CMS_LOGIN_TIMEOUT = 15.0       # seconds for Callsign/Password/banner handshake
# Public Winlink CMS Telnet protocol access token (not a secret)
CMS_TELNET_PASSWORD = "CMSTelnet"  # nosec B105
CMS_COALESCE_SECS = 0.15       # coalesce adjacent CMS TCP writes (e.g. FC + F>) into one RF frame
INACTIVITY_TIMEOUT = 300.0     # seconds of total silence before closing session
FQ_CLOSE_WAIT_SECS = 15.0      # seconds to drain final CMS bytes (e.g. FQ\r) on EOF
READ_CHUNK = 4096
MAX_LOGIN_BUF = 8192           # cap login/banner buffer against malformed servers


def _log_preview(data: bytes) -> str:
    """Return a concise ASCII preview for text frames, or a compact summary for binary data."""
    if all(b in (0x09, 0x0A, 0x0D) or 0x20 <= b <= 0x7E for b in data[:64]):
        return repr(data[:80])
    return f"<binary {len(data)} B>"


def _b2f_crc(text: str) -> str:
    """Compute the B2F proposal block checksum: (-sum(bytes)) & 0xFF.

    Per Winlink B2F / wl2k-go (fbb/b2f.go): the checksum byte satisfies
    ``(sum(proposal_bytes) + crc) & 0xFF == 0``.
    Verified against WoAD and Pat: 'FC EM BML7MRDVDYD3 140 135 0\\r' -> 0x7B.
    """
    total = sum(text.encode("ascii", errors="replace"))
    return f"{(-total) & 0xFF:02X}"


def _cms_accepted_upload(data: bytes) -> bool:
    """Return True if *data* contains a B2F ``FS`` line accepting >=1 proposal."""
    for raw_line in data.replace(b"\n", b"\r").split(b"\r"):
        stripped = raw_line.strip()
        if stripped.startswith(b"FS "):
            decisions = stripped[3:].upper()
            if b"+" in decisions or b"Y" in decisions:
                return True
    return False


@dataclass
class SessionStats:
    """Counters for the web dashboard and Prometheus metrics."""

    remote_callsign: str
    transport: str = "ax25"
    started_at: float = field(default_factory=time.monotonic)
    ended_at: float | None = None
    bytes_rf_to_cms: int = 0
    bytes_cms_to_rf: int = 0
    status: str = "active"
    bandwidth_hz: int | None = None
    snr_db: float | None = None
    bitrate_bps: int | None = None
    waveform: str | None = None

    @property
    def duration_secs(self) -> float:
        end = self.ended_at or time.monotonic()
        return end - self.started_at

    def snapshot_counters(self) -> tuple[bool, int, int]:
        """Return an atomic point-in-time tuple of (is_active, bytes_rf_to_cms, bytes_cms_to_rf)."""
        return (
            self.status == "active",
            int(self.bytes_rf_to_cms),
            int(self.bytes_cms_to_rf),
        )


class ProxySession:
    """Transparent B2F proxy bridging an RF client (AX.25, ProjectUltra, Mercury, ARDOP) to CMS."""

    def __init__(
        self,
        ax25_session: RFSession,
        cms_host: str,
        cms_port: int,
        gateway_callsign: str,
        stats_registry: list[SessionStats] | None = None,
    ) -> None:
        if not isinstance(ax25_session, RFSession):
            raise TypeError(
                f"ax25_session must be AX25Session or compatible RFSession, "
                f"got {type(ax25_session).__name__}"
            )

        self.ax25 = ax25_session
        self.cms_host = cms_host
        self.cms_port = cms_port
        self.gateway_callsign = gateway_callsign
        transport = str(getattr(ax25_session, "transport_name", "ax25"))
        raw_bw = getattr(ax25_session, "bandwidth_hz", None)
        self.stats = SessionStats(
            remote_callsign=ax25_session.remote,
            transport=transport,
            bandwidth_hz=raw_bw if isinstance(raw_bw, int) else None,
        )
        self._client_callsign: str | None = None
        self._last_activity: float = time.monotonic()
        self._awaiting_client_upload: bool = False
        self._t1_paused: bool = False
        if stats_registry is not None:
            stats_registry.append(self.stats)

    def _sync_rf_metadata(self) -> None:
        """Mirror latest transport link metrics (SNR, bitrate, waveform) onto SessionStats."""
        snr = getattr(self.ax25, "snr_db", None)
        if isinstance(snr, (int, float)) and not isinstance(snr, bool):
            self.stats.snr_db = float(snr)
        bps = getattr(self.ax25, "bitrate_bps", None)
        if isinstance(bps, int) and not isinstance(bps, bool):
            self.stats.bitrate_bps = bps
        wf = getattr(self.ax25, "waveform", None)
        if isinstance(wf, str) and wf:
            self.stats.waveform = wf

    async def run(self) -> None:
        log.info(
            "[Proxy] Session start (%s): %s <- %s -> %s:%d",
            self.stats.transport,
            self.gateway_callsign,
            self.ax25.remote,
            self.cms_host,
            self.cms_port,
        )
        span_attrs: dict[str, str | int] = {
            "gateway.callsign": self.gateway_callsign,
            "remote.callsign": self.ax25.remote,
            "rf.transport": self.stats.transport,
            "cms.host": self.cms_host,
            "cms.port": self.cms_port,
        }
        if self.stats.bandwidth_hz is not None:
            span_attrs["rf.bandwidth_hz"] = self.stats.bandwidth_hz
            if self.stats.transport == "projectultra":
                span_attrs["ultra.bandwidth_hz"] = self.stats.bandwidth_hz
        with trace_operation(
            "rmsgateway.b2f.session",
            span_attrs,
        ) as span:
            try:
                await self._run_proxy()
            except Exception as exc:
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, str(exc)))
                log.error("[Proxy] Error for %s: %s", self.ax25.remote, exc, exc_info=True)
            finally:
                self._sync_rf_metadata()
                span.set_attribute(
                    "client.callsign", self._client_callsign or self.ax25.remote
                )
                span.set_attribute("b2f.bytes_rf_to_cms", self.stats.bytes_rf_to_cms)
                span.set_attribute("b2f.bytes_cms_to_rf", self.stats.bytes_cms_to_rf)
                if self.stats.snr_db is not None:
                    span.set_attribute("rf.snr_db", self.stats.snr_db)
                    if self.stats.transport == "projectultra":
                        span.set_attribute("ultra.snr_db", self.stats.snr_db)
                if self.stats.bitrate_bps is not None:
                    span.set_attribute("rf.bitrate_bps", self.stats.bitrate_bps)
                if self.stats.waveform is not None:
                    span.set_attribute("rf.waveform", self.stats.waveform)
                    if self.stats.transport == "projectultra":
                        span.set_attribute("ultra.waveform", self.stats.waveform)
                await self._teardown()

    # ── Internal Helpers ─────────────────────────────────────────────────────

    def _touch_activity(self) -> None:
        self._last_activity = time.monotonic()

    def _pause_t1(self) -> None:
        pause_fn = getattr(self.ax25, "pause_t1", None)
        if callable(pause_fn):
            pause_fn()
            self._t1_paused = True

    def _resume_t1(self) -> None:
        if not self._t1_paused:
            return
        resume_fn = getattr(self.ax25, "resume_t1", None)
        if callable(resume_fn):
            resume_fn()
        self._t1_paused = False

    async def _send_to_rf(self, data: bytes) -> None:
        if not data:
            return
        log.debug("[Proxy] CMS->RF (%d B): %s", len(data), _log_preview(data))
        await self.ax25.send(data)
        self.stats.bytes_cms_to_rf += len(data)

    async def _wait_for_clean_disconnect(self, timeout: float | None = None) -> None:
        """Drain outbound TX frames and give the client a moment to disconnect cleanly."""
        drain_timeout = (
            float(getattr(self.ax25, "drain_timeout_secs", FQ_CLOSE_WAIT_SECS))
            if timeout is None
            else timeout
        )
        disc_wait = float(getattr(self.ax25, "peer_disc_wait_secs", 3.0))
        drain_fn = getattr(self.ax25, "drain", None)
        if callable(drain_fn):
            await drain_fn(timeout=drain_timeout)
        if not self.ax25.closed.is_set():
            # After receiving FQ\r or an error banner, B2F clients (Pat, WoAD,
            # Winlink Express) close the link. Wait briefly so the peer's
            # disconnect arrives cleanly before teardown initiates disconnect.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self.ax25.closed.wait(), timeout=min(drain_timeout, disc_wait)
                )

    def _sniff_client_metadata(self, chunk: bytes) -> None:
        """Passively extract client callsign from ``;FW:`` for logs/telemetry."""
        if self._client_callsign is not None or b";FW:" not in chunk:
            return
        text = chunk.decode("ascii", errors="replace")
        for line in text.replace("\n", "\r").split("\r"):
            stripped = line.strip()
            if stripped.startswith(";FW:"):
                tokens = stripped[4:].strip().split()
                if tokens:
                    self._client_callsign = tokens[0].split("|", 1)[0].upper()
                    log.info("[Proxy] Client ;FW: %s", self._client_callsign)
                    return

    # ── CMS Connection, Login & Transparent Relay ────────────────────────────

    async def _run_proxy(self) -> None:
        self._touch_activity()

        # 1. Connect TCP to Winlink CMS
        try:
            cms_reader, cms_writer = await asyncio.wait_for(
                asyncio.open_connection(self.cms_host, self.cms_port),
                timeout=CMS_CONNECT_TIMEOUT,
            )
        except (TimeoutError, OSError) as exc:
            log.warning(
                "[Proxy] Failed to connect to CMS %s:%d for %s: %s",
                self.cms_host,
                self.cms_port,
                self.ax25.remote,
                exc,
            )
            self.stats.status = "cms_error"
            await self._send_to_rf(
                f"*** {self.gateway_callsign} Unable to connect to CMS\r".encode("ascii")
            )
            await self._wait_for_clean_disconnect()
            return

        log.info(
            "[Proxy] Connected to CMS %s:%d for %s",
            self.cms_host,
            self.cms_port,
            self.ax25.remote,
        )

        try:
            # 2. Complete CMS Telnet login (Callsign / Password) & coalesce B2F banner
            try:
                banner, leftover, banner_complete = await asyncio.wait_for(
                    self._cms_login_and_banner(cms_reader, cms_writer),
                    timeout=CMS_LOGIN_TIMEOUT,
                )
            except (TimeoutError, ConnectionError, OSError) as exc:
                log.warning("[Proxy] CMS login failed for %s: %s", self.ax25.remote, exc)
                self.stats.status = "cms_login_failed"
                await self._send_to_rf(
                    f"*** {self.gateway_callsign} CMS login failed\r".encode("ascii")
                )
                await self._wait_for_clean_disconnect()
                return

            if banner:
                await self._send_to_rf(banner)
            if leftover:
                await self._forward_cms_bytes(leftover)

            if not banner_complete:
                log.info(
                    "[Proxy] CMS ended session before prompt for %s",
                    self.ax25.remote,
                )
                await self._wait_for_clean_disconnect()
                return

            # 3. Run transparent bidirectional byte pumps + inactivity watchdog
            await self._pump_bidirectional(cms_reader, cms_writer)
        finally:
            self._resume_t1()
            with contextlib.suppress(OSError):
                cms_writer.close()
                await cms_writer.wait_closed()

    async def _read_cms_prompt(
        self,
        reader: asyncio.StreamReader,
        buf: bytearray,
        expected: bytes,
        deadline: float,
    ) -> None:
        """Read from CMS until *expected* (lowercase ASCII) + delimiter appears."""
        while True:
            lower = bytes(buf).lower()
            idx = lower.find(expected)
            if idx != -1:
                after = idx + len(expected)
                # Consume through the end of the prompt line (\r and optional \n),
                # or through ':' + trailing whitespace if server omits trailing \r.
                cr_idx = buf.find(b"\r", after)
                if cr_idx != -1:
                    consume = cr_idx + 1
                    if consume < len(buf) and buf[consume] == 0x0A:
                        consume += 1
                    del buf[:consume]
                    return
                colon_idx = buf.find(b":", after)
                if colon_idx != -1:
                    consume = colon_idx + 1
                    while consume < len(buf) and buf[consume] in b" \t\r\n":
                        consume += 1
                    del buf[:consume]
                    return
                # Prompt token arrived without ':' or '\r' yet (split TCP packet) — read more

            if len(buf) > MAX_LOGIN_BUF:
                raise ConnectionError(
                    f"CMS login buffer exceeded {MAX_LOGIN_BUF} bytes waiting for "
                    f"{expected.decode('ascii')} prompt"
                )

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"Timed out waiting for {expected.decode('ascii')} prompt"
                )

            chunk = await asyncio.wait_for(reader.read(READ_CHUNK), timeout=remaining)
            if not chunk:
                raise ConnectionError(
                    f"CMS closed connection waiting for {expected.decode('ascii')} prompt"
                )
            self._touch_activity()
            buf.extend(chunk)

    async def _cms_login_and_banner(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> tuple[bytes, bytes, bool]:
        """Authenticate on CMS port 8772 and read the initial B2F banner through ``>``.

        Returns ``(banner_bytes, leftover_bytes, banner_complete)``.
        """
        buf = bytearray()
        deadline = time.monotonic() + CMS_LOGIN_TIMEOUT
        client_call = self.ax25.remote_call.upper()

        # CMS prompt 1: Callsign :
        await self._read_cms_prompt(reader, buf, b"callsign", deadline)
        writer.write(f"{client_call}\r".encode("ascii"))
        await writer.drain()
        log.debug("[Proxy] Sent CMS login callsign: %s", client_call)

        # CMS prompt 2: Password :
        await self._read_cms_prompt(reader, buf, b"password", deadline)
        writer.write(f"{CMS_TELNET_PASSWORD}\r".encode("ascii"))
        await writer.drain()
        log.debug("[Proxy] Sent CMS telnet access token")

        # Read CMS B2F banner lines ([WL2K-...], ;PQ:, CMS>)
        banner_lines = bytearray()
        banner_complete = False
        while True:
            while b"\r" in buf:
                cr_idx = buf.find(b"\r")
                raw_line = bytes(buf[: cr_idx + 1])
                consume = cr_idx + 1
                if consume < len(buf) and buf[consume] == 0x0A:
                    consume += 1
                del buf[:consume]

                stripped = raw_line.strip()
                if not stripped:
                    continue
                banner_lines.extend(stripped + b"\r")
                if stripped.endswith(b">"):
                    banner_complete = True
                    break

            if banner_complete:
                break

            if len(buf) + len(banner_lines) > MAX_LOGIN_BUF:
                raise ConnectionError(
                    f"CMS banner exceeded {MAX_LOGIN_BUF} bytes without prompt"
                )

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for CMS B2F banner prompt")

            chunk = await asyncio.wait_for(reader.read(READ_CHUNK), timeout=remaining)
            if not chunk:
                if buf.strip():
                    banner_lines.extend(bytes(buf).strip() + b"\r")
                    buf.clear()
                break
            self._touch_activity()
            buf.extend(chunk)

        if banner_complete and b"*** " not in banner_lines:
            greeting = f"*** {self.gateway_callsign} Connected to CMS\r".encode("ascii")
            banner_bytes = greeting + bytes(banner_lines)
        else:
            banner_bytes = bytes(banner_lines)

        return banner_bytes, bytes(buf), banner_complete

    async def _pump_bidirectional(
        self,
        cms_reader: asyncio.StreamReader,
        cms_writer: asyncio.StreamWriter,
    ) -> None:
        rf_task = asyncio.create_task(
            self._rf_to_cms(cms_writer), name=f"rf-to-cms-{self.ax25.remote}"
        )
        cms_task = asyncio.create_task(
            self._cms_to_rf(cms_reader), name=f"cms-to-rf-{self.ax25.remote}"
        )
        watchdog_task = asyncio.create_task(
            self._inactivity_watchdog(), name=f"watchdog-{self.ax25.remote}"
        )
        all_tasks = {rf_task, cms_task, watchdog_task}
        try:
            done, pending = await asyncio.wait(
                all_tasks,
                return_when=asyncio.FIRST_COMPLETED,
            )
            # If CMS closed cleanly (e.g. immediately after sending FQ\r), cancel
            # the watchdog, drain all queued outbound RF frames, and wait briefly
            # for the client's DISC before stopping the RF reader.
            cms_clean_eof = (
                cms_task in done
                and not cms_task.cancelled()
                and cms_task.exception() is None
            )
            if cms_clean_eof:
                if watchdog_task in pending:
                    watchdog_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await watchdog_task
                    pending.discard(watchdog_task)
                await self._wait_for_clean_disconnect()

            for task in pending:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

            for task in done:
                if task.cancelled():
                    continue
                exc = task.exception()
                if exc is None:
                    continue
                if isinstance(exc, (ConnectionResetError, BrokenPipeError, EOFError, OSError)):
                    log.info("[Proxy] Connection closed for %s: %s", self.ax25.remote, exc)
                else:
                    raise exc
        except BaseException:
            for task in all_tasks:
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            raise

    async def _forward_cms_bytes(self, data: bytes) -> None:
        """Forward a CMS chunk to RF, filtering keepalives and tracking upload state."""
        if not data:
            return
        if data.strip() == b";;;;;;":
            log.debug("[Proxy] Filtered CMS keepalive for %s", self.ax25.remote)
            return
        while True:
            if data.startswith(b";;;;;;\r\n"):
                log.debug("[Proxy] Stripped leading CMS keepalive for %s", self.ax25.remote)
                data = data.removeprefix(b";;;;;;\r\n")
            elif data.startswith(b";;;;;;\r"):
                log.debug("[Proxy] Stripped leading CMS keepalive for %s", self.ax25.remote)
                data = data.removeprefix(b";;;;;;\r")
            else:
                break
        if not data:
            return

        # CMS responded — any client multi-frame upload has finished; resume T1
        self._awaiting_client_upload = False
        self._resume_t1()

        if _cms_accepted_upload(data):
            self._awaiting_client_upload = True

        await self._send_to_rf(data)

    async def _cms_to_rf(self, cms_reader: asyncio.StreamReader) -> None:
        """Pump raw bytes from Winlink CMS TCP socket to the RF radio client."""
        coalesce_limit = max(1, int(getattr(self.ax25, "coalesce_bytes", PACLEN)))
        while not self.ax25.closed.is_set():
            chunk = await cms_reader.read(READ_CHUNK)
            if not chunk:
                log.info("[Proxy] CMS closed connection (EOF) for %s", self.ax25.remote)
                return

            self._touch_activity()
            self._sync_rf_metadata()
            buf = bytearray(chunk)

            # Coalesce tiny adjacent CMS writes (e.g. FC + F>) up to transport chunk size
            while len(buf) < coalesce_limit:
                try:
                    more = await asyncio.wait_for(
                        cms_reader.read(READ_CHUNK),
                        timeout=CMS_COALESCE_SECS,
                    )
                except TimeoutError:
                    break
                if not more:
                    await self._forward_cms_bytes(bytes(buf))
                    log.info("[Proxy] CMS closed connection (EOF) for %s", self.ax25.remote)
                    return
                self._touch_activity()
                buf.extend(more)

            await self._forward_cms_bytes(bytes(buf))

    async def _rf_to_cms(self, cms_writer: asyncio.StreamWriter) -> None:
        """Pump raw AX.25 I-frame payloads from the radio client to Winlink CMS."""
        async for chunk in self.ax25:
            if not chunk:
                continue
            self._touch_activity()
            self._sniff_client_metadata(chunk)

            # Half-duplex protection: once the client starts streaming binary
            # upload frames after CMS sent FS +, pause T1 retransmits until CMS replies.
            if self._awaiting_client_upload and not self._t1_paused:
                self._pause_t1()

            log.debug("[Proxy] RF->CMS (%d B): %s", len(chunk), _log_preview(chunk))
            cms_writer.write(chunk)
            await cms_writer.drain()
            self.stats.bytes_rf_to_cms += len(chunk)

    async def _inactivity_watchdog(self) -> None:
        """Exit if no bytes flow in either direction for INACTIVITY_TIMEOUT seconds."""
        while not self.ax25.closed.is_set():
            elapsed = time.monotonic() - self._last_activity
            remaining = INACTIVITY_TIMEOUT - elapsed
            if remaining <= 0:
                log.warning(
                    "[Proxy] Inactivity timeout (%.0fs) for %s",
                    INACTIVITY_TIMEOUT,
                    self.ax25.remote,
                )
                return
            await asyncio.sleep(min(remaining, 1.0))

    async def _teardown(self) -> None:
        self.stats.ended_at = time.monotonic()
        if self.stats.status == "active":
            self.stats.status = "closed"
        log.info(
            "[Proxy] Session end: %s | status=%s | RF->CMS %d B | CMS->RF %d B | %.1fs",
            self._client_callsign or self.ax25.remote,
            self.stats.status,
            self.stats.bytes_rf_to_cms,
            self.stats.bytes_cms_to_rf,
            self.stats.duration_secs,
        )
        if not self.ax25.closed.is_set():
            await self.ax25.close()
