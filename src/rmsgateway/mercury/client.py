"""
Persistent async dual-socket TCP client + Broadcast KISS RF beaconer for
Rhizomatica Mercury (`mercuryv2`, compatible with both 1.9.24 and 1.9.28+).

Protocol invariants (verified against `codewizard/mercury` `data_interfaces/net.c`,
`modem/gw_beacon.c`, `datalink_broadcast/kiss.c`):
  1. Connect Control port FIRST, then Data port (e.g. `:8750` + `:8751`).
  2. Never send `LISTEN ON` until both sockets are connected and `VERSION`,
     `MYCALL`, `BW<hz>`, `COMPRESSION OFF`, `CWID`, and `BUSYDETECT` complete.
  3. Handle Mercury 1.9.28+'s 2-line `VERSION` reply (`VARA version ...` followed
     by `VERSION MERCURY HF ...`) cleanly without desynchronizing command futures.
  4. Support host-driven 14-byte `STATION LAYOUT=2` (`SVC=RMS`) RF beacons sent
     over Mercury's Broadcast KISS port (`0xC0 0x03 <escaped 14B> 0xC0`), plus
     `CQFRAME`, `native` (`mercury.ini [beacon]`), and `off` modes.
  5. Keep OS TCP keepalive enabled plus a 95s liveness watchdog backed by
     Mercury's 60s `IAMALIVE` heartbeat.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from opentelemetry.trace import Status, StatusCode

from rmsgateway.band_plan import (
    VALID_BAND_PLAN_REGIONS,
    BandPlanViolationError,
    validate_gateway_frequency,
)
from rmsgateway.event_log import EventLog
from rmsgateway.interlock import SharedRigInterlock
from rmsgateway.mercury import (
    DEFAULT_MERCURY_BCAST_PORT,
    DEFAULT_MERCURY_BEACON_INTERVAL_SECS,
    DEFAULT_MERCURY_PORT,
    GW_BEACON_SVC_RMS,
    MAX_MERCURY_BEACON_INTERVAL_SECS,
    MIN_MERCURY_BEACON_INTERVAL_SECS,
    VALID_MERCURY_BANDWIDTHS,
    VALID_MERCURY_BEACON_MODES,
    MercuryTelemetry,
    center_to_usb_dial_hz,
    encode_gateway_beacon_frame,
    encode_mercury_kiss_modem_frame,
    is_mercury_unsolicited_line,
    is_valid_callsign,
    is_valid_host,
    is_valid_service_code,
    parse_mercury_bitrate_line,
    parse_mercury_buffer_line,
    parse_mercury_connected_line,
    parse_mercury_cwid_line,
    parse_mercury_sn_line,
    parse_mercury_version_line,
    parse_secondary_callsigns,
)
from rmsgateway.mercury.session import MercurySession
from rmsgateway.telemetry import trace_operation
from rmsgateway.ultra.client import _configure_tcp_socket

log = logging.getLogger(__name__)

_BACKOFF_BASE = 1.0
_BACKOFF_MAX = 30.0
_CONNECT_TIMEOUT = 10.0
_CMD_TIMEOUT = 4.0
_LIVENESS_TIMEOUT_SECS = 95.0
_MAX_CMD_LINE_BUF = 256 * 1024
_RAPID_EVICT_WINDOW_SECS = 5.0


@dataclass
class _PendingCommand:
    cmd: str
    expect_prefix: str | None
    future: asyncio.Future[str]


class MercuryClient:
    """Persistent async TCP client + RF beaconer for Rhizomatica Mercury."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = DEFAULT_MERCURY_PORT,
        callsign: str = "N0CALL",
        *,
        data_port: int | None = None,
        bcast_port: int | None = None,
        secondary_callsigns: tuple[str, ...] = (),
        bandwidth_hz: int = 2300,
        listen_enabled: bool = True,
        cwid: bool = True,
        busy_detect: bool = False,
        frequency_hz: int = 0,
        power_watts: int = 50,
        grid_square: str = "AA00",
        service_code: str = "MERCURY",
        channel_report_enabled: bool = False,
        beacon_enabled: bool = False,
        beacon_mode: str = "station",
        beacon_interval_secs: int = DEFAULT_MERCURY_BEACON_INTERVAL_SECS,
        rig_group: str = "",
        enabled: bool = False,
        band_plan_region: str = "US",
        interlock: SharedRigInterlock | None = None,
        on_session: Callable[[MercurySession], None] | None = None,
        event_log: EventLog | None = None,
        backoff_base: float = _BACKOFF_BASE,
        backoff_max: float = _BACKOFF_MAX,
        liveness_timeout_secs: float = _LIVENESS_TIMEOUT_SECS,
        connect_timeout_secs: float = _CONNECT_TIMEOUT,
    ) -> None:
        self.host = host.strip()
        self.port = int(port)
        self._explicit_data_port: int | None = data_port
        self._explicit_bcast_port: int | None = bcast_port
        self.callsign = callsign.strip().upper()
        self.secondary_callsigns: tuple[str, ...] = tuple(
            c.strip().upper() for c in secondary_callsigns if c.strip()
        )
        self.bandwidth_hz = int(bandwidth_hz) if bandwidth_hz in VALID_MERCURY_BANDWIDTHS else 2300
        self.listen_enabled = bool(listen_enabled)
        self.cwid = bool(cwid)
        self.busy_detect = bool(busy_detect)
        self.frequency_hz = max(0, int(frequency_hz))
        self.power_watts = max(0, int(power_watts))
        self.grid_square = grid_square.strip().upper() or "AA00"
        self.service_code = service_code.strip().upper() or "MERCURY"
        self.channel_report_enabled = bool(channel_report_enabled)
        self.beacon_enabled = bool(beacon_enabled)
        self.beacon_mode = (
            beacon_mode.strip().lower()
            if beacon_mode.strip().lower() in VALID_MERCURY_BEACON_MODES
            else "station"
        )
        self.beacon_interval_secs = max(
            MIN_MERCURY_BEACON_INTERVAL_SECS,
            min(MAX_MERCURY_BEACON_INTERVAL_SECS, int(beacon_interval_secs)),
        )
        self.rig_group = rig_group.strip()
        self.enabled = bool(enabled)
        norm_region = str(band_plan_region or "US").strip().upper()
        self.band_plan_region = norm_region if norm_region in VALID_BAND_PLAN_REGIONS else "US"

        self.interlock = interlock or SharedRigInterlock()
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
        self._beacon_wake_event = asyncio.Event()
        self._reconnect_requested = False

        self._cmd_lock = asyncio.Lock()
        self._beacon_lock = asyncio.Lock()
        self._active_cmd: _PendingCommand | None = None
        self._active_session: MercurySession | None = None

        self._supports_cwid: bool | None = None
        self._tnc_version: str = ""
        self._last_error: str | None = None
        self._last_rx_monotonic: float = 0.0
        self._connected_at_monotonic: float = 0.0
        self._rapid_disconnect_streak: int = 0

        self.telemetry = MercuryTelemetry(
            bw_hz=self.bandwidth_hz,
            local_call=self.callsign,
            cwid=self.cwid,
        )

        self._lock = threading.Lock()
        self.sessions_total: int = 0
        self.bytes_rx_total: int = 0
        self.bytes_tx_total: int = 0
        self.beacons_tx_total: int = 0

    # ── Properties & snapshots ────────────────────────────────────────────────

    @property
    def effective_data_port(self) -> int:
        return (
            self._explicit_data_port
            if self._explicit_data_port is not None
            else self.port + 1
        )

    @property
    def effective_bcast_port(self) -> int:
        if self._explicit_bcast_port is not None:
            return self._explicit_bcast_port
        if self.port == DEFAULT_MERCURY_PORT:
            return DEFAULT_MERCURY_BCAST_PORT
        return self.port + 2

    @property
    def is_connected(self) -> bool:
        return self._connected.is_set()

    @property
    def active_session(self) -> MercurySession | None:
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
                "beacons_tx_total": int(self.beacons_tx_total),
            }

    def get_status(self) -> dict[str, Any]:
        """Return a thread-safe JSON-serializable status snapshot for Web UI & metrics."""
        counters = self.get_counters()
        bp = validate_gateway_frequency(
            self.frequency_hz,
            transport="mercury",
            bandwidth_hz=self.bandwidth_hz,
            power_watts=self.power_watts,
            region=self.band_plan_region,
            require_frequency=bool(
                self.enabled and (self.channel_report_enabled or self.beacon_enabled)
            ),
        )
        return {
            "enabled": self.enabled,
            "connected": self.is_connected,
            "cmd_connected": self._cmd_connected,
            "data_connected": self._data_connected,
            "host": self.host,
            "port": self.port,
            "data_port": self.effective_data_port,
            "explicit_data_port": self._explicit_data_port,
            "bcast_port": self.effective_bcast_port,
            "explicit_bcast_port": self._explicit_bcast_port,
            "callsign": self.callsign,
            "secondary_callsigns": list(self.secondary_callsigns),
            "bandwidth_hz": self.bandwidth_hz,
            "listen_enabled": self.listen_enabled,
            "cwid": self.cwid,
            "supports_cwid": self._supports_cwid,
            "busy_detect": self.busy_detect,
            "frequency_hz": self.frequency_hz,
            "dial_frequency_hz": center_to_usb_dial_hz(self.frequency_hz),
            "power_watts": self.power_watts,
            "grid_square": self.grid_square,
            "service_code": self.service_code,
            "channel_report_enabled": self.channel_report_enabled,
            "beacon_enabled": self.beacon_enabled,
            "beacon_mode": self.beacon_mode,
            "beacon_interval_secs": self.beacon_interval_secs,
            "rig_group": self.rig_group,
            "band_plan_region": self.band_plan_region,
            "band_plan": bp.to_dict(),
            "tnc_version": self._tnc_version,
            "last_error": self._last_error,
            "active_remote": self._active_session.remote if self._active_session else None,
            "telemetry": self.telemetry.to_dict(),
            "counters": counters,
        }

    # ── Public runtime controls ───────────────────────────────────────────────

    async def wait_connected(self) -> None:
        await self._connected.wait()

    def release_session(self, session: MercurySession) -> None:
        if self._active_session is session:
            self._active_session = None
            self.interlock.release_session(self.rig_group, "mercury")

    async def send_data(self, data: bytes) -> None:
        """Write raw binary payload bytes to Mercury's data socket."""
        if not data:
            return
        writer = self._data_writer
        if writer is None or writer.is_closing():
            raise ConnectionError("Mercury data socket is not connected")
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
        """Send one bare-CR command on Mercury's control socket and await its reply."""
        clean_cmd = cmd.replace("\r", "").replace("\n", "").strip()
        if not clean_cmd:
            raise ValueError("Command cannot be empty")

        async with self._cmd_lock:
            writer = self._cmd_writer
            if writer is None or writer.is_closing() or not self._cmd_connected:
                raise ConnectionError("Mercury control socket is not connected")

            loop = asyncio.get_running_loop()
            fut: asyncio.Future[str] = loop.create_future()
            pending = _PendingCommand(
                cmd=clean_cmd,
                expect_prefix=expect_prefix,
                future=fut,
            )
            self._active_cmd = pending
            try:
                log.debug("[Mercury] host->tnc: %s", clean_cmd)
                writer.write(f"{clean_cmd}\r".encode("ascii"))
                await writer.drain()
                return await asyncio.wait_for(fut, timeout=timeout)
            finally:
                if self._active_cmd is pending:
                    self._active_cmd = None

    async def send_disconnect(self) -> bool:
        try:
            await self.send_command("DISCONNECT", timeout=3.0)
            return True
        except Exception as exc:
            log.debug("[Mercury] DISCONNECT failed/ignored: %s", exc)
            return False

    async def send_abort(self) -> bool:
        try:
            await self.send_command("ABORT", timeout=3.0)
            return True
        except Exception as exc:
            log.debug("[Mercury] ABORT failed/ignored: %s", exc)
            return False

    async def set_listen(self, enabled: bool) -> bool:
        """Enable or disable standing ``LISTEN ON`` / ``LISTEN OFF``."""
        self.listen_enabled = bool(enabled)
        if not self.is_connected:
            return True
        if self._active_session is not None and not self._active_session.closed.is_set():
            raise RuntimeError("Cannot change Mercury LISTEN state while an RF session is active")
        cmd = "LISTEN ON" if self.listen_enabled else "LISTEN OFF"
        await self.send_command(cmd)
        self.telemetry.listen = self.listen_enabled
        if self.event_log is not None:
            self.event_log.record_mercury(
                f"{self.callsign} — {cmd}",
                status="ok",
                detail=f"{self.host}:{self.port}",
            )
        return True

    async def disconnect_active(self) -> bool:
        sess = self._active_session
        if sess is not None and not sess.closed.is_set():
            await sess.close(drain=False, abort=False)
            return True
        return await self.send_disconnect()

    async def abort_active(self) -> bool:
        sess = self._active_session
        if sess is not None and not sess.closed.is_set():
            await sess.close(drain=False, abort=True)
            return True
        return await self.send_abort()

    def request_reconnect(self) -> None:
        self._reconnect_requested = True
        self._config_event.set()
        self._beacon_wake_event.set()

    # ── RF Beaconing (STATION LAYOUT=2 over Broadcast KISS or CQFRAME) ────────

    def _can_transmit_beacon(self) -> tuple[bool, str]:
        if not self.enabled or not self.is_connected:
            return False, "Mercury TNC is not connected"
        if self._active_session is not None and not self._active_session.closed.is_set():
            return False, "RF session is currently active"
        if self.telemetry.state != "DISCONNECTED":
            return False, f"Mercury link state is {self.telemetry.state}"
        if self.telemetry.ptt:
            return False, "Mercury PTT is currently keyed"
        if self.telemetry.busy:
            return False, "RF channel is busy"
        if self.interlock.is_rig_busy(self.rig_group, exclude_transport="mercury"):
            return False, f"Shared rig group '{self.rig_group}' is busy"
        bp = validate_gateway_frequency(
            self.frequency_hz,
            transport="mercury",
            bandwidth_hz=self.bandwidth_hz,
            power_watts=self.power_watts,
            region=self.band_plan_region,
            require_frequency=True,
        )
        if not bp.valid:
            return False, bp.error or "Frequency violates FCC band plan"
        return True, ""

    async def _send_bcast_kiss_frame(self, kiss_frame: bytes) -> None:
        """Deliver a single KISS 0x03 modem frame to Mercury's Broadcast KISS port."""
        bcast_port = self.effective_bcast_port
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, bcast_port),
            timeout=5.0,
        )
        try:
            _configure_tcp_socket(writer)
            writer.write(kiss_frame)
            await writer.drain()
            with contextlib.suppress(OSError, NotImplementedError):
                writer.write_eof()
            # Brief pause lets Mercury's KISS read loop enqueue the 17-byte frame before EOF
            await asyncio.sleep(0.1)
        finally:
            with contextlib.suppress(OSError):
                writer.close()
                await writer.wait_closed()

    async def send_beacon_now(
        self,
        *,
        trigger: str = "manual",
        mode_override: str | None = None,
    ) -> tuple[bool, str]:
        """Transmit an on-RF Mercury gateway beacon immediately if channel is clear."""
        mode = (mode_override or self.beacon_mode).strip().lower()
        if mode == "off":
            return False, "Mercury RF beacon mode is set to 'off'"
        if mode == "native":
            return False, "Mercury RF beacon is delegated to mercury.ini [beacon] (native mode)"
        if mode not in ("station", "cqframe"):
            return False, f"Unsupported Mercury beacon mode: {mode!r}"

        can_tx, reason = self._can_transmit_beacon()
        if not can_tx:
            log.info("[Mercury] Skipping %s RF beacon (%s)", trigger, reason)
            return False, reason

        async with self._beacon_lock, self.interlock.tx_lock(self.rig_group):
            can_tx, reason = self._can_transmit_beacon()
            if not can_tx:
                return False, reason

            dial_hz = center_to_usb_dial_hz(self.frequency_hz)
            with trace_operation(
                "rmsgateway.mercury.beacon",
                {
                    "callsign": self.callsign,
                    "beacon.mode": mode,
                    "beacon.trigger": trigger,
                    "frequency_hz": self.frequency_hz,
                    "dial_frequency_hz": dial_hz,
                    "bandwidth_hz": self.bandwidth_hz,
                },
            ) as span:
                try:
                    if mode == "station":
                        raw_14 = encode_gateway_beacon_frame(
                            self.callsign,
                            dial_freq_hz=dial_hz,
                            grid_square=self.grid_square,
                            bandwidth_hz=self.bandwidth_hz,
                            service_code=GW_BEACON_SVC_RMS,
                        )
                        kiss_frame = encode_mercury_kiss_modem_frame(raw_14)
                        await self._send_bcast_kiss_frame(kiss_frame)
                        detail = (
                            f"STATION L2 SVC=RMS dial={dial_hz}Hz "
                            f"grid={self.grid_square[:4]} BW{self.bandwidth_hz} "
                            f"-> {self.host}:{self.effective_bcast_port}"
                        )
                    else:
                        await self.send_command(
                            f"CQFRAME {self.callsign} {self.bandwidth_hz}",
                            timeout=5.0,
                        )
                        detail = f"CQFRAME {self.callsign} {self.bandwidth_hz}"

                    with self._lock:
                        self.beacons_tx_total += 1
                    self.telemetry.last_beacon_ts = time.time()
                    self.telemetry.last_beacon_mode = mode
                    log.info("[Mercury] RF beacon TX (%s/%s): %s", mode, trigger, detail)
                    if self.event_log is not None:
                        self.event_log.record_mercury(
                            f"{self.callsign} — RF beacon ({mode}/{trigger})",
                            status="ok",
                            detail=detail,
                        )
                    return True, detail
                except Exception as exc:
                    span.record_exception(exc)
                    span.set_status(Status(StatusCode.ERROR, str(exc)))
                    err = str(exc)[:140]
                    log.warning(
                        "[Mercury] RF beacon TX failed (%s/%s): %s",
                        mode,
                        trigger,
                        err,
                    )
                    if self.event_log is not None:
                        self.event_log.record_mercury(
                            f"{self.callsign} — RF beacon failed ({mode})",
                            status="error",
                            detail=err,
                        )
                    return False, err

    async def reconfigure(
        self,
        *,
        enabled: bool | None = None,
        host: str | None = None,
        port: int | None = None,
        data_port: int | None = None,
        clear_explicit_data_port: bool = False,
        bcast_port: int | None = None,
        clear_explicit_bcast_port: bool = False,
        callsign: str | None = None,
        secondary_callsigns: tuple[str, ...] | list[str] | str | None = None,
        bandwidth_hz: int | None = None,
        listen_enabled: bool | None = None,
        cwid: bool | None = None,
        busy_detect: bool | None = None,
        frequency_hz: int | None = None,
        power_watts: int | None = None,
        grid_square: str | None = None,
        service_code: str | None = None,
        channel_report_enabled: bool | None = None,
        beacon_enabled: bool | None = None,
        beacon_mode: str | None = None,
        beacon_interval_secs: int | None = None,
        rig_group: str | None = None,
    ) -> dict[str, Any]:
        """Validate and apply runtime Mercury configuration changes."""
        new_host = self.host
        if host is not None:
            cleaned_host = host.strip()
            if not is_valid_host(cleaned_host):
                raise ValueError("Invalid Mercury host")
            new_host = cleaned_host

        new_port = self.port
        if port is not None:
            if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
                raise ValueError("Mercury port must be between 1 and 65535")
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
                raise ValueError("Mercury data_port must be between 1 and 65535")
            new_explicit_data_port = data_port

        new_explicit_bcast_port = self._explicit_bcast_port
        if clear_explicit_bcast_port:
            new_explicit_bcast_port = None
        elif bcast_port is not None:
            if (
                isinstance(bcast_port, bool)
                or not isinstance(bcast_port, int)
                or not (1 <= bcast_port <= 65535)
            ):
                raise ValueError("Mercury bcast_port must be between 1 and 65535")
            new_explicit_bcast_port = bcast_port

        new_callsign = self.callsign
        if callsign is not None:
            cleaned_call = callsign.strip().upper()
            if not is_valid_callsign(cleaned_call):
                raise ValueError(f"Invalid Mercury callsign: {callsign!r}")
            new_callsign = cleaned_call

        new_secondaries = self.secondary_callsigns
        if secondary_callsigns is not None:
            new_secondaries = parse_secondary_callsigns(secondary_callsigns)

        new_bw = self.bandwidth_hz
        if bandwidth_hz is not None:
            if isinstance(bandwidth_hz, bool) or bandwidth_hz not in VALID_MERCURY_BANDWIDTHS:
                raise ValueError("Mercury bandwidth_hz must be 500, 2300, or 2750")
            new_bw = bandwidth_hz

        new_freq = self.frequency_hz
        if frequency_hz is not None:
            if (
                isinstance(frequency_hz, bool)
                or not isinstance(frequency_hz, int)
                or frequency_hz < 0
            ):
                raise ValueError("Mercury frequency_hz must be a non-negative integer")
            new_freq = frequency_hz

        new_power = self.power_watts
        if power_watts is not None:
            if (
                isinstance(power_watts, bool)
                or not isinstance(power_watts, int)
                or not (0 <= power_watts <= 1500)
            ):
                raise ValueError("Mercury power_watts must be between 0 and 1500")
            new_power = power_watts

        new_svc = self.service_code
        if service_code is not None:
            cleaned_svc = service_code.strip().upper()
            if not is_valid_service_code(cleaned_svc):
                raise ValueError(f"Invalid Mercury service_code: {service_code!r}")
            new_svc = cleaned_svc

        new_beacon_mode = self.beacon_mode
        if beacon_mode is not None:
            cleaned_bm = beacon_mode.strip().lower()
            if cleaned_bm not in VALID_MERCURY_BEACON_MODES:
                raise ValueError(
                    f"Mercury beacon_mode must be one of {sorted(VALID_MERCURY_BEACON_MODES)}"
                )
            new_beacon_mode = cleaned_bm

        new_beacon_interval = self.beacon_interval_secs
        if beacon_interval_secs is not None:
            if isinstance(beacon_interval_secs, bool) or not isinstance(beacon_interval_secs, int):
                raise ValueError("Mercury beacon_interval_secs must be an integer")
            new_beacon_interval = max(
                MIN_MERCURY_BEACON_INTERVAL_SECS,
                min(MAX_MERCURY_BEACON_INTERVAL_SECS, beacon_interval_secs),
            )

        new_grid = (
            self.grid_square
            if grid_square is None
            else (grid_square.strip().upper() or "AA00")
        )
        new_listen = self.listen_enabled if listen_enabled is None else bool(listen_enabled)
        new_cwid = self.cwid if cwid is None else bool(cwid)
        new_busy = self.busy_detect if busy_detect is None else bool(busy_detect)
        new_ch_report = (
            self.channel_report_enabled
            if channel_report_enabled is None
            else bool(channel_report_enabled)
        )
        new_beacon_enabled = self.beacon_enabled if beacon_enabled is None else bool(beacon_enabled)
        new_rig_group = self.rig_group if rig_group is None else rig_group.strip()
        new_enabled = self.enabled if enabled is None else bool(enabled)

        require_freq = bool(new_enabled and (new_ch_report or new_beacon_enabled))
        if (
            new_enabled
            or new_ch_report
            or new_beacon_enabled
            or (frequency_hz is not None and new_freq > 0)
        ):
            bp = validate_gateway_frequency(
                new_freq,
                transport="mercury",
                bandwidth_hz=new_bw,
                power_watts=new_power,
                region=self.band_plan_region,
                require_frequency=require_freq,
            )
            if not bp.valid:
                raise BandPlanViolationError(bp)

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
            or new_listen != self.listen_enabled
            or new_cwid != self.cwid
            or new_busy != self.busy_detect
        )

        self.host = new_host
        self.port = new_port
        self._explicit_data_port = new_explicit_data_port
        self._explicit_bcast_port = new_explicit_bcast_port
        self.callsign = new_callsign
        self.secondary_callsigns = new_secondaries
        self.bandwidth_hz = new_bw
        self.listen_enabled = new_listen
        self.cwid = new_cwid
        self.busy_detect = new_busy
        self.frequency_hz = new_freq
        self.power_watts = new_power
        self.grid_square = new_grid
        self.service_code = new_svc
        self.channel_report_enabled = new_ch_report
        self.beacon_enabled = new_beacon_enabled
        self.beacon_mode = new_beacon_mode
        self.beacon_interval_secs = new_beacon_interval
        self.rig_group = new_rig_group
        self.enabled = new_enabled

        self._beacon_wake_event.set()

        if endpoint_changed:
            self._last_error = None
            self._rapid_disconnect_streak = 0
            self.request_reconnect()
        elif live_settings_changed and self.is_connected:
            if self._active_session is not None and not self._active_session.closed.is_set():
                self.request_reconnect()
            else:
                try:
                    await self._apply_tnc_settings()
                except Exception as exc:
                    log.warning("[Mercury] Live reconfigure failed (%s) — reconnecting", exc)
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

            try:
                connected_ok = await self._connect_and_pump()
                if connected_ok:
                    delay = self._backoff_base
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._last_error = str(exc)
                log.warning(
                    "[Mercury] Connection lost (%s:%d): %s — reconnecting in %.0fs",
                    self.host,
                    self.port,
                    exc,
                    delay,
                )
                if self.event_log is not None:
                    self.event_log.record_mercury(
                        f"Mercury disconnected ({self.host}:{self.port})",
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
        self._beacon_wake_event.set()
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
        self._fail_active_cmd("Mercury TCP socket closed")
        self.interlock.set_ptt(self.rig_group, "mercury", False)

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
            "[Mercury] Connecting to Mercury TNC cmd=%s:%d data=%s:%d bcast=%s:%d …",
            self.host,
            self.port,
            self.host,
            data_port,
            self.host,
            self.effective_bcast_port,
        )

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
        self._last_rx_monotonic = time.monotonic()

        cmd_rx_task = asyncio.create_task(self._cmd_rx_pump(cmd_reader), name="mercury-cmd-rx")
        data_rx_task = asyncio.create_task(self._data_rx_pump(data_reader), name="mercury-data-rx")
        liveness_task: asyncio.Task[None] | None = None
        beacon_task: asyncio.Task[None] | None = None
        config_task: asyncio.Task[bool] | None = None
        connected_cleanly = False

        try:
            await self._bootstrap()
            self._connected.set()
            self._last_error = None
            self._connected_at_monotonic = time.monotonic()
            connected_cleanly = True

            log.info(
                "[Mercury] Connected to Mercury %s at %s:%d/%d "
                "(callsign=%s, BW%d, listen=%s, cwid=%s)",
                self._tnc_version or "?",
                self.host,
                self.port,
                data_port,
                self.callsign,
                self.bandwidth_hz,
                "ON" if self.listen_enabled else "OFF",
                "ON" if self.cwid else "OFF",
            )
            if self.event_log is not None:
                self.event_log.record_mercury(
                    f"Connected to Mercury {self.host}:{self.port} "
                    f"({self.callsign}, BW{self.bandwidth_hz})",
                    status="ok",
                    detail=self._tnc_version,
                )

            liveness_task = asyncio.create_task(self._liveness_loop(), name="mercury-liveness")
            beacon_task = asyncio.create_task(self._beacon_loop(), name="mercury-beacon")
            config_task = asyncio.create_task(
                self._config_event.wait(), name="mercury-reconfig-wait"
            )

            wait_tasks: set[asyncio.Task[Any]] = {
                cmd_rx_task,
                data_rx_task,
                liveness_task,
                beacon_task,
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
                    log.info("[Mercury] Reconfigure/stop requested — cycling connection")
                    continue
                if not task.cancelled():
                    exc = task.exception()
                    if exc is not None:
                        raise exc
            return connected_cleanly
        finally:
            for t in (cmd_rx_task, data_rx_task, liveness_task, beacon_task, config_task):
                if t is not None and not t.done():
                    t.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await t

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
                            "another TCP client may be occupying this Mercury control port"
                        )
                        self._last_error = msg
                        log.warning("[Mercury] %s", msg)
                        if self.event_log is not None:
                            self.event_log.record_mercury(
                                "Possible Mercury single-client port contention",
                                status="warning",
                                detail=msg[:120],
                            )
                else:
                    self._rapid_disconnect_streak = 0

            if self._active_session is not None:
                self._active_session.on_remote_disconnect()
                self._active_session = None
            self.interlock.release_session(self.rig_group, "mercury")
            self.telemetry.reset_for_disconnect()
            self.telemetry.listen = False
            await self._close_sockets()

    async def _bootstrap(self) -> None:
        """Run startup TNC handshake after both control and data sockets are open."""
        self.telemetry.vara_compat_version = ""
        try:
            ver_line = await self.send_command("VERSION", expect_prefix="VERSION ", timeout=2.0)
            self._tnc_version = parse_mercury_version_line(ver_line) or ver_line
        except TimeoutError:
            # Older Mercury builds that emit only "VARA version ..."
            self._tnc_version = self.telemetry.vara_compat_version or ""
        if self._tnc_version:
            self.telemetry.tnc_version = self._tnc_version

        await self._apply_tnc_settings()

    async def _apply_tnc_settings(self) -> None:
        """Send MYCALL, BW<hz>, COMPRESSION OFF, CWID, BUSYDETECT, BEACONMODE, and LISTEN."""
        calls = [self.callsign, *self.secondary_callsigns]
        await self.send_command(f"MYCALL {' '.join(calls)}")
        self.telemetry.local_call = self.callsign

        await self.send_command(f"BW{self.bandwidth_hz}")
        self.telemetry.bw_hz = self.bandwidth_hz

        with contextlib.suppress(RuntimeError, TimeoutError):
            await self.send_command("COMPRESSION OFF", timeout=2.0)

        try:
            await self.send_command(f"CWID {'ON' if self.cwid else 'OFF'}", timeout=2.0)
            self._supports_cwid = True
            self.telemetry.cwid = self.cwid
        except RuntimeError:
            self._supports_cwid = False

        with contextlib.suppress(RuntimeError, TimeoutError):
            await self.send_command(
                f"BUSYDETECT {'ON' if self.busy_detect else 'OFF'}",
                timeout=2.0,
            )

        # Ensure DATAC16 (mode 8) for 14-byte gateway beacons if supported
        with contextlib.suppress(RuntimeError, TimeoutError):
            await self.send_command("BEACONMODE 8", timeout=2.0)

        listen_cmd = "LISTEN ON" if self.listen_enabled else "LISTEN OFF"
        await self.send_command(listen_cmd)
        self.telemetry.listen = self.listen_enabled

    async def _liveness_loop(self) -> None:
        """Enforce dead-socket liveness timeout backed by Mercury's 60s IAMALIVE."""
        while self._connected.is_set() and not self._stopping:
            await asyncio.sleep(5.0)
            if not self._connected.is_set() or self._stopping:
                return
            silent_secs = time.monotonic() - self._last_rx_monotonic
            if silent_secs > self._liveness_timeout_secs:
                raise TimeoutError(
                    f"No command-port activity or IAMALIVE from Mercury {self.host}:{self.port} "
                    f"for {silent_secs:.0f}s"
                )

    async def _beacon_loop(self) -> None:
        """Periodically emit host-driven RF gateway beacons with ±10% jitter."""
        while self._connected.is_set() and not self._stopping:
            self._beacon_wake_event.clear()
            if not self.beacon_enabled or self.beacon_mode in ("off", "native"):
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._beacon_wake_event.wait(), timeout=60.0)
                continue

            # ±10% jitter using secrets (no B311 insecure PRNG)
            jitter = 0.90 + secrets.randbelow(201) / 1000.0
            wait_secs = max(60.0, self.beacon_interval_secs * jitter)
            try:
                await asyncio.wait_for(self._beacon_wake_event.wait(), timeout=wait_secs)
                # Woken by config change — loop around to re-evaluate settings
                continue
            except TimeoutError:
                pass

            if (
                self._connected.is_set()
                and not self._stopping
                and self.beacon_enabled
                and self.beacon_mode in ("station", "cqframe")
            ):
                await self.send_beacon_now(trigger="periodic")

    async def _cmd_rx_pump(self, reader: asyncio.StreamReader) -> None:
        """Read CR-delimited command lines from Mercury."""
        buf = bytearray()
        while True:
            chunk = await reader.read(4096)
            if not chunk:
                log.info("[Mercury] Control TCP stream EOF (%s:%d)", self.host, self.port)
                return
            self._last_rx_monotonic = time.monotonic()
            buf.extend(chunk)
            if len(buf) > _MAX_CMD_LINE_BUF:
                del buf[: len(buf) - 65536]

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
        """Read raw binary bytes from Mercury's data port and feed active MercurySession."""
        while True:
            chunk = await reader.read(4096)
            if not chunk:
                log.info(
                    "[Mercury] Data TCP stream EOF (%s:%d)",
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
                log.debug(
                    "[Mercury] Discarding %d stray data bytes while disconnected",
                    len(chunk),
                )

    def _handle_cmd_line(self, line: str) -> None:
        if line != "IAMALIVE":
            log.debug("[Mercury] tnc->host: %s", line)

        # Capture Mercury 1.9.28+ first line of VERSION ("VARA version 4.9.0 registered")
        if line.lower().startswith("vara version "):
            self.telemetry.vara_compat_version = line
            return

        # 1. Check if this line resolves an in-flight command
        active = self._active_cmd
        if active is not None and not active.future.done():
            cwid_val = parse_mercury_cwid_line(line)
            matches_expected = (
                line == "WRONG"
                or (
                    active.expect_prefix is not None
                    and line.startswith(active.expect_prefix)
                )
                or (active.expect_prefix is None and line == "OK")
                or (active.cmd.upper() == "CWID" and cwid_val is not None)
            )
            if matches_expected and (
                not is_mercury_unsolicited_line(line)
                or (active.expect_prefix is not None and line.startswith(active.expect_prefix))
            ):
                self._active_cmd = None
                if line == "WRONG":
                    active.future.set_exception(
                        RuntimeError(f"Mercury rejected command {active.cmd!r} with WRONG")
                    )
                else:
                    active.future.set_result(line)
                return

        # 2. Process unsolicited asynchronous Mercury events
        if line == "IAMALIVE":
            return
        if line == "PTT ON":
            self.telemetry.ptt = True
            self.interlock.set_ptt(self.rig_group, "mercury", True)
            return
        if line == "PTT OFF":
            self.telemetry.ptt = False
            self.interlock.set_ptt(self.rig_group, "mercury", False)
            return
        if line == "BUSY ON":
            self.telemetry.busy = True
            return
        if line == "BUSY OFF":
            self.telemetry.busy = False
            return
        if line == "PENDING":
            self.telemetry.state = "CONNECTING"
            log.info("[Mercury] Incoming call detected (PENDING)")
            return
        if line == "CANCELPENDING":
            if self._active_session is None:
                self.telemetry.state = "DISCONNECTED"
            log.info("[Mercury] Incoming call cancelled (CANCELPENDING)")
            return
        if line == "ENCRYPTED LINK":
            self.telemetry.encrypted = True
            return
        if line == "UNENCRYPTED LINK":
            self.telemetry.encrypted = False
            return

        if line.startswith("IDSENT "):
            sent_call = line[len("IDSENT ") :].strip().upper()
            self.telemetry.last_id_sent = sent_call
            if self.event_log is not None:
                self.event_log.record_mercury(
                    f"{sent_call} — Station ID sent (IDSENT)",
                    status="ok",
                    detail=f"{self.host}:{self.port}",
                )
            return

        if line.startswith("IDHEARD "):
            self.telemetry.last_id_heard = line[len("IDHEARD ") :].strip()
            return

        if line.startswith("CONNECTED "):
            parsed_conn = parse_mercury_connected_line(line)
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
            level = parse_mercury_buffer_line(line)
            if level is not None:
                self.telemetry.tx_backlog_bytes = level
                if self._active_session is not None:
                    self._active_session.on_buffer_level(level)
            return

        if line.startswith("SN "):
            snr = parse_mercury_sn_line(line)
            if snr is not None:
                self.telemetry.snr_db = snr
                self.telemetry.snr_valid = True
                if self._active_session is not None:
                    self._active_session.on_link_metrics(snr_db=snr)
            return

        if line.startswith("BITRATE "):
            parsed_br = parse_mercury_bitrate_line(line)
            if parsed_br is not None:
                mode_code, mode_name, bps = parsed_br
                self.telemetry.mode_code = mode_code
                if mode_name:
                    self.telemetry.waveform = mode_name
                self.telemetry.bitrate_bps = bps
                if self._active_session is not None:
                    self._active_session.on_link_metrics(
                        bitrate_bps=bps,
                        waveform=mode_name or None,
                    )
            return

    def _handle_connected(self, local_call: str, remote_call: str, bw_hz: int) -> None:
        if self._active_session is not None and not self._active_session.closed.is_set():
            log.warning(
                "[Mercury] Replacing stale active session %s with new connection from %s",
                self._active_session.remote,
                remote_call,
            )
            self._active_session.on_remote_disconnect()

        self.interlock.acquire_session(self.rig_group, "mercury")
        self.telemetry.state = "CONNECTED"
        self.telemetry.local_call = local_call
        self.telemetry.remote_call = remote_call
        self.telemetry.bw_hz = bw_hz

        session = MercurySession(
            mercury_client=self,
            our_call=local_call,
            remote_call=remote_call,
            bandwidth_hz=bw_hz,
        )
        self._active_session = session
        with self._lock:
            self.sessions_total += 1

        log.info(
            "[Mercury] Inbound session CONNECTED: %s <- %s (BW%d)",
            local_call,
            remote_call,
            bw_hz,
        )
        if self.event_log is not None:
            self.event_log.record_mercury(
                f"Inbound call {remote_call} -> {local_call} (BW{bw_hz})",
                status="ok",
                detail=f"{self.host}:{self.port}",
            )

        if self.on_session is not None:
            self.on_session(session)

    def _handle_disconnected(self) -> None:
        prev_remote = self.telemetry.remote_call
        self.telemetry.reset_for_disconnect()
        self.telemetry.listen = self.listen_enabled
        sess = self._active_session
        self._active_session = None
        if sess is not None:
            sess.on_remote_disconnect()
        self.interlock.release_session(self.rig_group, "mercury")
        if prev_remote and self.event_log is not None:
            self.event_log.record_mercury(
                f"Session disconnected ({prev_remote})",
                status="ok",
                detail=f"{self.host}:{self.port}",
            )
