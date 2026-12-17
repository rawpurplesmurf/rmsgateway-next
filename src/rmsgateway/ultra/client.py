"""
Persistent async dual-socket TCP client for ProjectUltra (`ultra_tnc`).

Connection & protocol invariants (verified against ProjectUltra `tnc_server.cpp`):
  1. Connect command port FIRST, then data port — `TNCServer::onCmdListenerReady`
     calls `evictCmdClient()` which closes both cmd and data sockets.
  2. Never send `LISTEN ON` until BOTH sockets are connected and `VERSION`,
     `MYCALL`, `BW<hz>`, and `COMPRESSION` succeed.
  3. Serialize all command-port transactions (`<CMD>\\r`) and separate unsolicited
     async events (`PTT`, `BUSY`, `PENDING`, `CONNECTED`, `DISCONNECTED`, `BUFFER`,
     `SN`, `BITRATE`, `IAMALIVE`, ...) from command replies (`OK`, `WRONG`,
     `VERSION`, `TELEMETRY`, `STATS`).
  4. Probe `TELEMETRY` (ProjectUltra-fork JSON) on connect and fall back cleanly
     to `STATS` (stock upstream ProjectUltra) if `WRONG` is returned.
  5. Keep OS TCP keepalive enabled plus a 95s liveness watchdog backed by
     `ultra_tnc`'s 60s `IAMALIVE` heartbeat so half-open sockets reconnect quickly.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from rmsgateway.event_log import EventLog
from rmsgateway.ultra import (
    DEFAULT_ULTRA_PORT,
    VALID_BANDWIDTHS,
    UltraTelemetry,
    is_unsolicited_line,
    is_valid_callsign,
    is_valid_host,
    parse_bitrate_line,
    parse_buffer_line,
    parse_connected_line,
    parse_secondary_callsigns,
    parse_sn_line,
    parse_stats_line,
    parse_telemetry_line,
    parse_version_line,
)
from rmsgateway.ultra.session import UltraSession

log = logging.getLogger(__name__)

_BACKOFF_BASE = 1.0
_BACKOFF_MAX = 30.0
_CONNECT_TIMEOUT = 10.0
_CMD_TIMEOUT = 4.0
_LIVENESS_TIMEOUT_SECS = 95.0
_MAX_CMD_LINE_BUF = 256 * 1024
_RAPID_EVICT_WINDOW_SECS = 5.0


def _configure_tcp_socket(writer: asyncio.StreamWriter) -> None:
    """Enable TCP_NODELAY and OS SO_KEEPALIVE on a StreamWriter socket."""
    sock = writer.get_extra_info("socket")
    if sock is None:
        return
    with contextlib.suppress(OSError):
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    with contextlib.suppress(OSError):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    if hasattr(socket, "TCP_KEEPIDLE"):
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 15)
    if hasattr(socket, "TCP_KEEPINTVL"):
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 5)
    if hasattr(socket, "TCP_KEEPCNT"):
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)


@dataclass
class _PendingCommand:
    cmd: str
    expect_prefix: str | None
    future: asyncio.Future[str]


class UltraClient:
    """Persistent async TCP client for a network ProjectUltra `ultra_tnc` instance."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = DEFAULT_ULTRA_PORT,
        callsign: str = "N0CALL",
        *,
        data_port: int | None = None,
        secondary_callsigns: tuple[str, ...] = (),
        bandwidth_hz: int = 2300,
        compression: bool = False,
        listen_enabled: bool = True,
        enabled: bool = False,
        telemetry_poll_secs: float = 5.0,
        on_session: Callable[[UltraSession], None] | None = None,
        event_log: EventLog | None = None,
        backoff_base: float = _BACKOFF_BASE,
        backoff_max: float = _BACKOFF_MAX,
        liveness_timeout_secs: float = _LIVENESS_TIMEOUT_SECS,
        connect_timeout_secs: float = _CONNECT_TIMEOUT,
    ) -> None:
        self.host = host.strip()
        self.port = int(port)
        self._explicit_data_port: int | None = data_port
        self.callsign = callsign.strip().upper()
        self.secondary_callsigns: tuple[str, ...] = tuple(
            c.strip().upper() for c in secondary_callsigns if c.strip()
        )
        self.bandwidth_hz = int(bandwidth_hz) if bandwidth_hz in VALID_BANDWIDTHS else 2300
        self.compression = bool(compression)
        self.listen_enabled = bool(listen_enabled)
        self.enabled = bool(enabled)
        self.telemetry_poll_secs = max(1.0, float(telemetry_poll_secs))
        self.on_session = on_session
        self.event_log = event_log

        self._backoff_base = backoff_base
        self._backoff_max = backoff_max
        self._liveness_timeout_secs = liveness_timeout_secs
        self._connect_timeout_secs = connect_timeout_secs

        self._cmd_writer: asyncio.StreamWriter | None = None
        self._data_writer: asyncio.StreamWriter | None = None
        self._cmd_connected = False
        self._data_connected = False
        self._connected = asyncio.Event()
        self._stopping = False
        self._config_event = asyncio.Event()
        self._reconnect_requested = False

        self._cmd_lock = asyncio.Lock()
        self._active_cmd: _PendingCommand | None = None
        self._active_session: UltraSession | None = None

        self._supports_telemetry: bool | None = None
        self._tnc_version: str = ""
        self._last_error: str | None = None
        self._last_rx_monotonic: float = 0.0
        self._connected_at_monotonic: float = 0.0
        self._rapid_disconnect_streak: int = 0
        self._rx_audio_stalled_logged: bool = False

        self.telemetry = UltraTelemetry(bw_hz=self.bandwidth_hz, local_call=self.callsign)

        self._lock = threading.Lock()
        self.sessions_total: int = 0
        self.bytes_rx_total: int = 0
        self.bytes_tx_total: int = 0

    # ── Properties & snapshots ────────────────────────────────────────────────

    @property
    def effective_data_port(self) -> int:
        return (
            self._explicit_data_port
            if self._explicit_data_port is not None
            else self.port + 1
        )

    @property
    def is_connected(self) -> bool:
        return self._connected.is_set()

    @property
    def active_session(self) -> UltraSession | None:
        return self._active_session

    def _all_local_callsigns(self) -> set[str]:
        calls = {self.callsign.upper(), *self.secondary_callsigns}
        if self.telemetry.local_call:
            calls.add(self.telemetry.local_call.upper())
        return {c for c in calls if c}

    def get_counters(self) -> dict[str, int]:
        with self._lock:
            return {
                "sessions_total": int(self.sessions_total),
                "bytes_rx_total": int(self.bytes_rx_total),
                "bytes_tx_total": int(self.bytes_tx_total),
            }

    def get_status(self) -> dict[str, Any]:
        """Return a thread-safe JSON-serializable status snapshot for Web UI & metrics."""
        counters = self.get_counters()
        t = self.telemetry.to_dict()
        return {
            "enabled": self.enabled,
            "connected": self.is_connected,
            "cmd_connected": self._cmd_connected,
            "data_connected": self._data_connected,
            "host": self.host,
            "port": self.port,
            "data_port": self.effective_data_port,
            "explicit_data_port": self._explicit_data_port,
            "callsign": self.callsign,
            "secondary_callsigns": list(self.secondary_callsigns),
            "bandwidth_hz": self.bandwidth_hz,
            "compression": self.compression,
            "listen_enabled": self.listen_enabled,
            "tnc_version": self._tnc_version,
            "supports_telemetry": self._supports_telemetry,
            "last_error": self._last_error,
            "active_remote": self._active_session.remote if self._active_session else None,
            "telemetry": t,
            "counters": counters,
        }

    # ── Public runtime controls ───────────────────────────────────────────────

    async def wait_connected(self) -> None:
        await self._connected.wait()

    def release_session(self, session: UltraSession) -> None:
        """Clear active session reference if *session* is still the active one."""
        if self._active_session is session:
            self._active_session = None

    async def send_data(self, data: bytes) -> None:
        """Write raw binary payload bytes to the connected ultra_tnc data socket."""
        if not data:
            return
        writer = self._data_writer
        if writer is None or writer.is_closing():
            raise ConnectionError("ProjectUltra data socket is not connected")
        writer.write(data)
        await writer.drain()
        with self._lock:
            self.bytes_tx_total += len(data)

    async def send_command(
        self,
        cmd: str,
        *,
        expect_prefix: str | None = None,
        timeout: float = _CMD_TIMEOUT,
    ) -> str:
        """Send one bare-CR command on the command socket and await its matching reply."""
        clean_cmd = cmd.replace("\r", "").replace("\n", "").strip()
        if not clean_cmd:
            raise ValueError("Command cannot be empty")

        async with self._cmd_lock:
            writer = self._cmd_writer
            if writer is None or writer.is_closing() or not self._cmd_connected:
                raise ConnectionError("ProjectUltra command socket is not connected")

            loop = asyncio.get_running_loop()
            fut: asyncio.Future[str] = loop.create_future()
            pending = _PendingCommand(
                cmd=clean_cmd,
                expect_prefix=expect_prefix,
                future=fut,
            )
            self._active_cmd = pending
            try:
                log.debug("[Ultra] host->tnc: %s", clean_cmd)
                writer.write(f"{clean_cmd}\r".encode("ascii"))
                await writer.drain()
                return await asyncio.wait_for(fut, timeout=timeout)
            finally:
                if self._active_cmd is pending:
                    self._active_cmd = None

    async def query_buffer(self) -> int | None:
        """Query current honest TX backlog from ultra_tnc via ``BUFFER\\r``."""
        try:
            reply = await self.send_command("BUFFER", expect_prefix="BUFFER ", timeout=2.5)
        except Exception:
            return None
        return parse_buffer_line(reply)

    async def send_disconnect(self) -> bool:
        """Issue graceful ``DISCONNECT\\r`` on the command socket."""
        try:
            await self.send_command("DISCONNECT", timeout=3.0)
            return True
        except Exception as exc:
            log.debug("[Ultra] DISCONNECT failed/ignored: %s", exc)
            return False

    async def send_abort(self) -> bool:
        """Issue immediate ``ABORT\\r`` on the command socket."""
        try:
            await self.send_command("ABORT", timeout=3.0)
            return True
        except Exception as exc:
            log.debug("[Ultra] ABORT failed/ignored: %s", exc)
            return False

    async def set_listen(self, enabled: bool) -> bool:
        """Enable or disable standing ``LISTEN ON`` / ``LISTEN OFF``."""
        self.listen_enabled = bool(enabled)
        if not self.is_connected:
            return True
        if self._active_session is not None and not self._active_session.closed.is_set():
            raise RuntimeError("Cannot change LISTEN state while an RF session is active")
        cmd = "LISTEN ON" if self.listen_enabled else "LISTEN OFF"
        await self.send_command(cmd)
        self.telemetry.listen = self.listen_enabled
        if self.event_log is not None:
            self.event_log.record_ultra(
                f"{self.callsign} — {cmd}",
                status="ok",
                detail=f"{self.host}:{self.port}",
            )
        return True

    async def disconnect_active(self) -> bool:
        """Gracefully disconnect the active ProjectUltra RF session if any."""
        sess = self._active_session
        if sess is not None and not sess.closed.is_set():
            await sess.close(drain=False, abort=False)
            return True
        return await self.send_disconnect()

    async def abort_active(self) -> bool:
        """Immediately abort the active ProjectUltra RF session / TX."""
        sess = self._active_session
        if sess is not None and not sess.closed.is_set():
            await sess.close(drain=False, abort=True)
            return True
        return await self.send_abort()

    def request_reconnect(self) -> None:
        """Trigger an immediate reconnect (or connect if enabled)."""
        self._reconnect_requested = True
        self._config_event.set()

    async def reconfigure(
        self,
        *,
        enabled: bool | None = None,
        host: str | None = None,
        port: int | None = None,
        data_port: int | None = None,
        clear_explicit_data_port: bool = False,
        callsign: str | None = None,
        secondary_callsigns: tuple[str, ...] | list[str] | str | None = None,
        bandwidth_hz: int | None = None,
        compression: bool | None = None,
        listen_enabled: bool | None = None,
    ) -> dict[str, Any]:
        """Validate and apply runtime ProjectUltra configuration changes."""
        new_host = self.host
        if host is not None:
            cleaned_host = host.strip()
            if not is_valid_host(cleaned_host):
                raise ValueError("Invalid ProjectUltra host")
            new_host = cleaned_host

        new_port = self.port
        if port is not None:
            if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
                raise ValueError("ProjectUltra port must be between 1 and 65535")
            new_port = port

        new_explicit_data_port = self._explicit_data_port
        if clear_explicit_data_port:
            new_explicit_data_port = None
        elif data_port is not None:
            if (
                isinstance(data_port, bool)
                or not isinstance(data_port, int)
                or not (1 <= data_port <= 65535)
            ):
                raise ValueError("ProjectUltra data_port must be between 1 and 65535")
            new_explicit_data_port = data_port

        new_callsign = self.callsign
        if callsign is not None:
            cleaned_call = callsign.strip().upper()
            if not is_valid_callsign(cleaned_call):
                raise ValueError(f"Invalid ProjectUltra callsign: {callsign!r}")
            new_callsign = cleaned_call

        new_secondaries = self.secondary_callsigns
        if secondary_callsigns is not None:
            new_secondaries = parse_secondary_callsigns(secondary_callsigns)

        new_bw = self.bandwidth_hz
        if bandwidth_hz is not None:
            if bandwidth_hz not in VALID_BANDWIDTHS:
                raise ValueError("ProjectUltra bandwidth_hz must be 500, 2300, or 2750")
            new_bw = bandwidth_hz

        new_compression = self.compression if compression is None else bool(compression)
        new_listen = self.listen_enabled if listen_enabled is None else bool(listen_enabled)
        new_enabled = self.enabled if enabled is None else bool(enabled)

        endpoint_changed = (
            new_enabled != self.enabled
            or new_host != self.host
            or new_port != self.port
            or new_explicit_data_port != self._explicit_data_port
        )
        live_settings_changed = (
            new_callsign != self.callsign
            or new_secondaries != self.secondary_callsigns
            or new_bw != self.bandwidth_hz
            or new_compression != self.compression
            or new_listen != self.listen_enabled
        )

        self.host = new_host
        self.port = new_port
        self._explicit_data_port = new_explicit_data_port
        self.callsign = new_callsign
        self.secondary_callsigns = new_secondaries
        self.bandwidth_hz = new_bw
        self.compression = new_compression
        self.listen_enabled = new_listen
        self.enabled = new_enabled

        if endpoint_changed:
            self._last_error = None
            self._rapid_disconnect_streak = 0
            self.request_reconnect()
        elif live_settings_changed and self.is_connected:
            if self._active_session is not None and not self._active_session.closed.is_set():
                # Defer live TNC changes until after active session or force reconnect
                self.request_reconnect()
            else:
                try:
                    await self._apply_tnc_settings()
                except Exception as exc:
                    log.warning("[Ultra] Live reconfigure failed (%s) — reconnecting", exc)
                    self.request_reconnect()

        return self.get_status()

    # ── Main supervisor loop ──────────────────────────────────────────────────

    async def run(self) -> None:
        """Supervisor loop: idle when disabled; maintain dual-socket link when enabled."""
        delay = self._backoff_base
        while not self._stopping:
            self._config_event.clear()
            self._reconnect_requested = False

            if not self.enabled:
                self._last_error = None
                try:
                    await self._config_event.wait()
                except asyncio.CancelledError:
                    break
                continue

            connected_ok = False
            try:
                connected_ok = await self._connect_and_pump()
                if connected_ok:
                    delay = self._backoff_base
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._last_error = str(exc)
                log.warning(
                    "[Ultra] Connection lost (%s:%d): %s — reconnecting in %.0fs",
                    self.host,
                    self.port,
                    exc,
                    delay,
                )
                if self.event_log is not None:
                    self.event_log.record_ultra(
                        f"ProjectUltra disconnected ({self.host}:{self.port})",
                        status="error",
                        detail=str(exc)[:120],
                    )

            if self._stopping:
                break

            if self._reconnect_requested:
                delay = self._backoff_base
                continue

            if not self.enabled:
                continue

            # Sleep with backoff, waking immediately on stop() or reconfigure()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._config_event.wait(), timeout=delay)
            if not self._config_event.is_set():
                delay = min(delay * 2, self._backoff_max)
            else:
                delay = self._backoff_base

    async def stop(self) -> None:
        """Stop supervisor loop, close active RF session cleanly, and close sockets."""
        self._stopping = True
        self._config_event.set()
        sess = self._active_session
        if sess is not None and not sess.closed.is_set():
            with contextlib.suppress(Exception):
                await sess.close(drain=True, drain_timeout=3.0)
        await self._close_sockets()

    # ── Connection lifecycle & I/O pumps ──────────────────────────────────────

    async def _close_sockets(self) -> None:
        self._connected.clear()
        self._cmd_connected = False
        self._data_connected = False
        self._fail_active_cmd("ProjectUltra TCP socket closed")

        for attr in ("_data_writer", "_cmd_writer"):
            writer: asyncio.StreamWriter | None = getattr(self, attr)
            setattr(self, attr, None)
            if writer is not None:
                with contextlib.suppress(OSError):
                    writer.close()
                    await writer.wait_closed()

    def _fail_active_cmd(self, reason: str) -> None:
        active = self._active_cmd
        self._active_cmd = None
        if active is not None and not active.future.done():
            active.future.set_exception(ConnectionError(reason))

    async def _connect_and_pump(self) -> bool:
        data_port = self.effective_data_port
        log.info(
            "[Ultra] Connecting to ProjectUltra TNC cmd=%s:%d data=%s:%d …",
            self.host,
            self.port,
            self.host,
            data_port,
        )

        # CRITICAL ORDER: connect cmd_port FIRST, then data_port!
        # TNCServer::onCmdListenerReady() calls evictCmdClient() which closes data_client_fd_.
        cmd_reader, cmd_writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port),
            timeout=self._connect_timeout_secs,
        )
        _configure_tcp_socket(cmd_writer)
        self._cmd_writer = cmd_writer
        self._cmd_connected = True

        try:
            data_reader, data_writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, data_port),
                timeout=self._connect_timeout_secs,
            )
        except BaseException:
            await self._close_sockets()
            raise

        _configure_tcp_socket(data_writer)
        self._data_writer = data_writer
        self._data_connected = True
        self._supports_telemetry = None
        self._rx_audio_stalled_logged = False
        self._last_rx_monotonic = time.monotonic()

        cmd_rx_task = asyncio.create_task(self._cmd_rx_pump(cmd_reader), name="ultra-cmd-rx")
        data_rx_task = asyncio.create_task(self._data_rx_pump(data_reader), name="ultra-data-rx")
        poll_task: asyncio.Task[None] | None = None
        config_task: asyncio.Task[bool] | None = None
        connected_cleanly = False

        try:
            await self._bootstrap()
            self._connected.set()
            self._last_error = None
            self._connected_at_monotonic = time.monotonic()
            connected_cleanly = True

            log.info(
                "[Ultra] Connected to ultra_tnc v%s at %s:%d/%d (callsign=%s, BW%d, listen=%s)",
                self._tnc_version or "?",
                self.host,
                self.port,
                data_port,
                self.callsign,
                self.bandwidth_hz,
                "ON" if self.listen_enabled else "OFF",
            )
            if self.event_log is not None:
                self.event_log.record_ultra(
                    f"Connected to ProjectUltra {self.host}:{self.port} "
                    f"({self.callsign}, BW{self.bandwidth_hz})",
                    status="ok",
                    detail=f"v{self._tnc_version}" if self._tnc_version else "",
                )

            poll_task = asyncio.create_task(
                self._telemetry_and_liveness_loop(), name="ultra-telemetry"
            )
            config_task = asyncio.create_task(
                self._config_event.wait(), name="ultra-reconfig-wait"
            )

            wait_tasks: set[asyncio.Task[Any]] = {
                cmd_rx_task,
                data_rx_task,
                poll_task,
                config_task,
            }
            done, pending = await asyncio.wait(
                wait_tasks,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

            for task in done:
                if task is config_task:
                    log.info("[Ultra] Reconfigure/stop requested — cycling connection")
                    continue
                if not task.cancelled():
                    exc = task.exception()
                    if exc is not None:
                        raise exc
            return connected_cleanly
        finally:
            for t in (cmd_rx_task, data_rx_task, poll_task, config_task):
                if t is not None and not t.done():
                    t.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await t

            # Track rapid unexpected evictions (single-client TNC collision detection)
            if (
                connected_cleanly
                and not self._stopping
                and not self._reconnect_requested
                and self.enabled
            ):
                lived = time.monotonic() - self._connected_at_monotonic
                if lived < _RAPID_EVICT_WINDOW_SECS:
                    self._rapid_disconnect_streak += 1
                    if self._rapid_disconnect_streak >= 2:
                        msg = (
                            f"Rapid disconnect ({lived:.1f}s) from {self.host}:{self.port} — "
                            "another TCP client (e.g. Grid Buster or Pat) may be connected "
                            "to this ultra_tnc port"
                        )
                        self._last_error = msg
                        log.warning("[Ultra] %s", msg)
                        if self.event_log is not None:
                            self.event_log.record_ultra(
                                "Possible ultra_tnc client eviction loop",
                                status="warning",
                                detail=msg[:120],
                            )
                else:
                    self._rapid_disconnect_streak = 0

            # Tear down any active RF session so ProxySession closes CMS cleanly
            if self._active_session is not None:
                self._active_session.on_remote_disconnect()
                self._active_session = None

            self.telemetry.reset_for_disconnect()
            self.telemetry.listen = False
            await self._close_sockets()

    async def _bootstrap(self) -> None:
        """Run startup TNC handshake after both cmd and data TCP sockets are open."""
        ver_line = await self.send_command("VERSION", expect_prefix="VERSION ")
        self._tnc_version = parse_version_line(ver_line) or ""
        if self._tnc_version:
            self.telemetry.build_version = self._tnc_version

        await self._apply_tnc_settings()

        # Feature-detect ProjectUltra-fork TELEMETRY vs stock upstream STATS
        try:
            telem_line = await self.send_command(
                "TELEMETRY", expect_prefix="TELEMETRY ", timeout=2.5
            )
            parsed = parse_telemetry_line(telem_line)
            if parsed is not None:
                self._supports_telemetry = True
                self.telemetry.update_from_telemetry_json(parsed)
        except Exception:
            self._supports_telemetry = False
            with contextlib.suppress(Exception):
                stats_line = await self.send_command("STATS", expect_prefix="STATS ", timeout=2.5)
                fields = parse_stats_line(stats_line)
                if fields:
                    self.telemetry.update_from_stats_fields(fields)

    async def _apply_tnc_settings(self) -> None:
        """Send MYCALL, BW<hz>, COMPRESSION, and LISTEN to ultra_tnc."""
        calls = [self.callsign, *self.secondary_callsigns]
        await self.send_command(f"MYCALL {' '.join(calls)}")
        self.telemetry.local_call = self.callsign

        await self.send_command(f"BW{self.bandwidth_hz}")
        self.telemetry.bw_hz = self.bandwidth_hz

        await self.send_command(f"COMPRESSION {'ON' if self.compression else 'OFF'}")

        listen_cmd = "LISTEN ON" if self.listen_enabled else "LISTEN OFF"
        await self.send_command(listen_cmd)
        self.telemetry.listen = self.listen_enabled

    async def _telemetry_and_liveness_loop(self) -> None:
        """Poll TELEMETRY/STATS periodically and enforce dead-socket liveness timeout."""
        while self._connected.is_set() and not self._stopping:
            interval = 2.0 if self._active_session is not None else self.telemetry_poll_secs
            await asyncio.sleep(interval)
            if not self._connected.is_set() or self._stopping:
                return

            try:
                if self._supports_telemetry is not False:
                    line = await self.send_command(
                        "TELEMETRY", expect_prefix="TELEMETRY ", timeout=2.5
                    )
                    parsed = parse_telemetry_line(line)
                    if parsed is not None:
                        self._supports_telemetry = True
                        self.telemetry.update_from_telemetry_json(parsed)
                        self._sync_session_metrics_and_alerts()
                else:
                    line = await self.send_command("STATS", expect_prefix="STATS ", timeout=2.5)
                    fields = parse_stats_line(line)
                    if fields:
                        self.telemetry.update_from_stats_fields(fields)
                        self._sync_session_metrics_and_alerts()
            except RuntimeError as exc:
                if "WRONG" in str(exc) and self._supports_telemetry is not False:
                    self._supports_telemetry = False
            except Exception as exc:
                log.debug("[Ultra] Telemetry poll warning: %s", exc)

            silent_secs = time.monotonic() - self._last_rx_monotonic
            if silent_secs > self._liveness_timeout_secs:
                raise TimeoutError(
                    f"No command-port response or IAMALIVE from {self.host}:{self.port} "
                    f"for {silent_secs:.0f}s"
                )

    def _sync_session_metrics_and_alerts(self) -> None:
        sess = self._active_session
        if sess is not None and not sess.closed.is_set():
            sess.on_link_metrics(
                snr_db=self.telemetry.snr_db if self.telemetry.snr_valid else None,
                bitrate_bps=self.telemetry.phy_bps or None,
                waveform=self.telemetry.waveform or None,
            )
        if self.telemetry.rx_audio_stalled and not self._rx_audio_stalled_logged:
            self._rx_audio_stalled_logged = True
            log.warning("[Ultra] Remote ultra_tnc reported RX audio capture stall")
            if self.event_log is not None:
                self.event_log.record_ultra(
                    f"ProjectUltra RX audio stalled ({self.host}:{self.port})",
                    status="warning",
                    detail=f"recoveries={self.telemetry.rx_stall_recoveries}",
                )
        elif not self.telemetry.rx_audio_stalled:
            self._rx_audio_stalled_logged = False

    async def _cmd_rx_pump(self, reader: asyncio.StreamReader) -> None:
        """Read CR-delimited command lines from ultra_tnc."""
        buf = bytearray()
        while True:
            chunk = await reader.read(4096)
            if not chunk:
                log.info("[Ultra] Command TCP stream EOF (%s:%d)", self.host, self.port)
                return
            self._last_rx_monotonic = time.monotonic()
            buf.extend(chunk)
            if len(buf) > _MAX_CMD_LINE_BUF:
                del buf[: len(buf) - 65536]

            # Split on CR/LF boundaries (\r\n, \r, or \n)
            while True:
                cr = buf.find(b"\r")
                lf = buf.find(b"\n")
                if cr == -1 and lf == -1:
                    break
                if cr != -1 and (lf == -1 or cr < lf):
                    idx = cr
                    consume = cr + 2 if (cr + 1 < len(buf) and buf[cr + 1] == 0x0A) else cr + 1
                else:
                    idx = lf
                    consume = lf + 1

                raw_line = bytes(buf[:idx])
                del buf[:consume]
                line = raw_line.decode("utf-8", errors="replace").strip()
                if line:
                    self._handle_cmd_line(line)

    async def _data_rx_pump(self, reader: asyncio.StreamReader) -> None:
        """Read raw binary bytes from ultra_tnc's data port and feed active UltraSession."""
        while True:
            chunk = await reader.read(4096)
            if not chunk:
                log.info(
                    "[Ultra] Data TCP stream EOF (%s:%d)",
                    self.host,
                    self.effective_data_port,
                )
                return
            sess = self._active_session
            if sess is not None and not sess.closed.is_set():
                with self._lock:
                    self.bytes_rx_total += len(chunk)
                sess.feed_data(chunk)
            else:
                log.debug("[Ultra] Discarding %d stray data bytes while disconnected", len(chunk))

    def _handle_cmd_line(self, line: str) -> None:
        if not line.startswith("TELEMETRY ") and line != "IAMALIVE":
            log.debug("[Ultra] tnc->host: %s", line)

        # 1. Check if this line resolves an in-flight command
        active = self._active_cmd
        if active is not None and not active.future.done():
            matches_expected = (
                line == "WRONG"
                or (
                    active.expect_prefix is not None
                    and line.startswith(active.expect_prefix)
                )
                or (active.expect_prefix is None and line == "OK")
            )
            if matches_expected and (
                not is_unsolicited_line(line)
                or (active.expect_prefix is not None and line.startswith(active.expect_prefix))
            ):
                self._active_cmd = None
                if line == "WRONG":
                    active.future.set_exception(
                        RuntimeError(f"TNC rejected command {active.cmd!r} with WRONG")
                    )
                else:
                    active.future.set_result(line)
                # For queried BUFFER/SN/BITRATE, fall through so state stays synced
                if not (
                    line.startswith("BUFFER ")
                    or line.startswith("SN ")
                    or line.startswith("BITRATE ")
                ):
                    return

        # 2. Process unsolicited asynchronous TNC events
        if line == "IAMALIVE":
            return
        if line == "PTT ON":
            self.telemetry.ptt = True
            return
        if line == "PTT OFF":
            self.telemetry.ptt = False
            return
        if line == "BUSY ON":
            self.telemetry.busy = True
            return
        if line == "BUSY OFF":
            self.telemetry.busy = False
            return
        if line == "PENDING":
            self.telemetry.state = "CONNECTING"
            log.info("[Ultra] Incoming call detected (PENDING)")
            return
        if line == "CANCELPENDING":
            if self._active_session is None:
                self.telemetry.state = "DISCONNECTED"
            log.info("[Ultra] Incoming call cancelled (CANCELPENDING)")
            return

        if line.startswith("CONNECTED "):
            parsed_conn = parse_connected_line(line)
            if parsed_conn is not None:
                src, dst, bw = parsed_conn
                local_calls = self._all_local_callsigns()
                if src in local_calls and dst not in local_calls:
                    local_used, remote_call = src, dst
                else:
                    remote_call = src
                    local_used = dst if dst in local_calls else self.callsign
                self._handle_connected(local_used, remote_call, bw)
            return

        if line == "DISCONNECTED":
            self._handle_disconnected()
            return

        if line.startswith("BUFFER "):
            level = parse_buffer_line(line)
            if level is not None:
                self.telemetry.tx_backlog_bytes = level
                if self._active_session is not None:
                    self._active_session.on_buffer_level(level)
            return

        if line.startswith("SN "):
            snr = parse_sn_line(line)
            if snr is not None:
                self.telemetry.snr_db = snr
                self.telemetry.snr_valid = True
                if self._active_session is not None:
                    self._active_session.on_link_metrics(snr_db=snr)
            return

        if line.startswith("BITRATE "):
            bps = parse_bitrate_line(line)
            if bps is not None:
                self.telemetry.phy_bps = bps
                if self._active_session is not None:
                    self._active_session.on_link_metrics(bitrate_bps=bps)
            return

    def _handle_connected(self, local_call: str, remote_call: str, bw_hz: int) -> None:
        if self._active_session is not None and not self._active_session.closed.is_set():
            log.warning(
                "[Ultra] Replacing stale active session %s with new connection from %s",
                self._active_session.remote,
                remote_call,
            )
            self._active_session.on_remote_disconnect()

        self.telemetry.state = "CONNECTED"
        self.telemetry.local_call = local_call
        self.telemetry.remote_call = remote_call
        self.telemetry.bw_hz = bw_hz

        session = UltraSession(
            ultra_client=self,
            our_call=local_call,
            remote_call=remote_call,
            bandwidth_hz=bw_hz,
        )
        self._active_session = session
        with self._lock:
            self.sessions_total += 1

        log.info(
            "[Ultra] Inbound session CONNECTED: %s <- %s (BW%d)",
            local_call,
            remote_call,
            bw_hz,
        )
        if self.event_log is not None:
            self.event_log.record_ultra(
                f"Inbound call {remote_call} -> {local_call} (BW{bw_hz})",
                status="ok",
                detail=f"{self.host}:{self.port}",
            )

        if self.on_session is not None:
            self.on_session(session)

    def _handle_disconnected(self) -> None:
        prev_remote = self.telemetry.remote_call
        self.telemetry.reset_for_disconnect()
        # Standing LISTEN ON resumes automatically in ultra_tnc after disconnect
        self.telemetry.listen = self.listen_enabled
        sess = self._active_session
        self._active_session = None
        if sess is not None:
            sess.on_remote_disconnect()
        if prev_remote and self.event_log is not None:
            self.event_log.record_ultra(
                f"Session disconnected ({prev_remote})",
                status="ok",
                detail=f"{self.host}:{self.port}",
            )
