"""
Persistent async dual-socket TCP client + `SENDID` RF beaconer for ARDOP (`ardopcf`).

Protocol invariants (verified against `pflarue/ardop` `TCPHostInterface.c`,
`HostInterface.c`, `ARQ.c`):
  1. Connect Command port FIRST, then Data port (e.g. `:8535` + `:8536`).
  2. Commands are bare-CR terminated (`<CMD>\\r`, no `\\n`); replies echo the
     command verb (`<CMD> now <VAL>`, `<CMD> <VAL>`, `<CMD>`) or `FAULT <msg>`.
  3. Data port TX frames use `[uint16 BE len][payload]` (max 1024 B/chunk);
     RX frames use `[uint16 BE total_len][3-byte ASCII tag][payload]` where tag is
     `ARQ`, `FEC`, `IDF`, or `ERR`.
  4. `CONNECTED <remote_call> <bw_hz>` has 2 arguments; pair with preceding
     `TARGET <our_call>` (fallback `self.callsign`).
  5. `ardopcf` has no `IAMALIVE` heartbeat — maintain OS TCP keepalive plus
     periodic active `STATE\\r` polling to detect half-open TCP drops.
  6. Periodic idle RF beacons issue `SENDID\\r` strictly when `state == "DISC"`,
     channel not busy, no active session, and shared-rig interlock is clear.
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

from rmsgateway.ardop import (
    DEFAULT_ARDOP_BEACON_INTERVAL_SECS,
    DEFAULT_ARDOP_PORT,
    MAX_ARDOP_BEACON_INTERVAL_SECS,
    MIN_ARDOP_BEACON_INTERVAL_SECS,
    VALID_ARDOP_BWS,
    VALID_ARDOP_CWID,
    ArdopDataDeframer,
    ArdopTelemetry,
    arq_bw_to_hz,
    command_reply_matches,
    encode_ardop_data_frames,
    is_ardop_unsolicited_line,
    is_valid_callsign,
    is_valid_grid_square,
    is_valid_host,
    is_valid_service_code,
    parse_ardop_buffer_line,
    parse_ardop_connected_line,
    parse_ardop_inputpeaks_line,
    parse_ardop_newstate_line,
    parse_ardop_target_line,
    parse_ardop_version_line,
    parse_aux_callsigns,
)
from rmsgateway.ardop.session import ArdopSession
from rmsgateway.band_plan import (
    VALID_BAND_PLAN_REGIONS,
    BandPlanViolationError,
    validate_gateway_frequency,
)
from rmsgateway.event_log import EventLog
from rmsgateway.interlock import SharedRigInterlock
from rmsgateway.telemetry import trace_operation
from rmsgateway.ultra.client import _configure_tcp_socket

log = logging.getLogger(__name__)

_BACKOFF_BASE = 1.0
_BACKOFF_MAX = 30.0
_CONNECT_TIMEOUT = 10.0
_CMD_TIMEOUT = 4.0
_LIVENESS_POLL_IDLE_SECS = 10.0
_LIVENESS_POLL_ACTIVE_SECS = 5.0
_LIVENESS_TIMEOUT_SECS = 35.0
_MAX_CMD_LINE_BUF = 256 * 1024
_RAPID_EVICT_WINDOW_SECS = 5.0


@dataclass
class _PendingCommand:
    cmd: str
    future: asyncio.Future[str]


class ArdopClient:
    """Persistent async TCP client + SENDID RF beaconer for `ardopcf`."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = DEFAULT_ARDOP_PORT,
        callsign: str = "N0CALL",
        *,
        data_port: int | None = None,
        aux_callsigns: tuple[str, ...] = (),
        grid_square: str = "AA00",
        arq_bw: str = "2000MAX",
        arq_timeout_secs: int = 90,
        cwid: str = "TRUE",
        busydet: int = 5,
        drivelevel: int | None = None,
        listen_enabled: bool = True,
        frequency_hz: int = 0,
        power_watts: int = 50,
        service_code: str = "PUBLIC",
        channel_report_enabled: bool = False,
        beacon_enabled: bool = False,
        beacon_interval_secs: int = DEFAULT_ARDOP_BEACON_INTERVAL_SECS,
        rig_group: str = "",
        enabled: bool = False,
        band_plan_region: str = "US",
        interlock: SharedRigInterlock | None = None,
        on_session: Callable[[ArdopSession], None] | None = None,
        event_log: EventLog | None = None,
        backoff_base: float = _BACKOFF_BASE,
        backoff_max: float = _BACKOFF_MAX,
        liveness_poll_secs: float = _LIVENESS_POLL_IDLE_SECS,
        liveness_timeout_secs: float = _LIVENESS_TIMEOUT_SECS,
        connect_timeout_secs: float = _CONNECT_TIMEOUT,
    ) -> None:
        self.host = host.strip()
        self.port = int(port)
        self._explicit_data_port: int | None = data_port
        self.callsign = callsign.strip().upper()
        self.aux_callsigns: tuple[str, ...] = tuple(
            c.strip().upper() for c in aux_callsigns if c.strip()
        )
        self.grid_square = grid_square.strip().upper() or "AA00"
        cleaned_bw = arq_bw.strip().upper()
        self.arq_bw = cleaned_bw if cleaned_bw in VALID_ARDOP_BWS else "2000MAX"
        self.arq_timeout_secs = max(30, min(240, int(arq_timeout_secs)))
        cleaned_cwid = cwid.strip().upper()
        self.cwid = cleaned_cwid if cleaned_cwid in VALID_ARDOP_CWID else "TRUE"
        self.busydet = max(0, min(10, int(busydet)))
        self.drivelevel: int | None = (
            max(0, min(100, int(drivelevel))) if drivelevel is not None else None
        )
        self.listen_enabled = bool(listen_enabled)
        self.frequency_hz = max(0, int(frequency_hz))
        self.power_watts = max(0, int(power_watts))
        self.service_code = service_code.strip().upper() or "PUBLIC"
        self.channel_report_enabled = bool(channel_report_enabled)
        self.beacon_enabled = bool(beacon_enabled)
        self.beacon_interval_secs = max(
            MIN_ARDOP_BEACON_INTERVAL_SECS,
            min(MAX_ARDOP_BEACON_INTERVAL_SECS, int(beacon_interval_secs)),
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
        self._liveness_poll_secs = max(1.0, float(liveness_poll_secs))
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
        self._active_session: ArdopSession | None = None
        self._pending_target_call: str = ""

        self._tnc_version: str = ""
        self._last_error: str | None = None
        self._last_rx_monotonic: float = 0.0
        self._connected_at_monotonic: float = 0.0
        self._rapid_disconnect_streak: int = 0

        self.telemetry = ArdopTelemetry(
            local_call=self.callsign,
            arq_bw=self.arq_bw,
            bw_hz=arq_bw_to_hz(self.arq_bw),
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
    def is_connected(self) -> bool:
        return self._connected.is_set()

    @property
    def active_session(self) -> ArdopSession | None:
        return self._active_session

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
            transport="ardop",
            arq_bw=self.arq_bw,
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
            "callsign": self.callsign,
            "aux_callsigns": list(self.aux_callsigns),
            "grid_square": self.grid_square,
            "arq_bw": self.arq_bw,
            "bw_hz": arq_bw_to_hz(self.arq_bw),
            "arq_timeout_secs": self.arq_timeout_secs,
            "cwid": self.cwid,
            "busydet": self.busydet,
            "drivelevel": self.drivelevel,
            "listen_enabled": self.listen_enabled,
            "frequency_hz": self.frequency_hz,
            "power_watts": self.power_watts,
            "service_code": self.service_code,
            "channel_report_enabled": self.channel_report_enabled,
            "beacon_enabled": self.beacon_enabled,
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

    def release_session(self, session: ArdopSession) -> None:
        if self._active_session is session:
            self._active_session = None
            self.interlock.release_session(self.rig_group, "ardop")

    async def send_data(self, data: bytes) -> None:
        """Write length-prefixed ARQ payload frames to `ardopcf`'s data socket."""
        if not data:
            return
        writer = self._data_writer
        if writer is None or writer.is_closing():
            raise ConnectionError("ARDOP data socket is not connected")
        frames = encode_ardop_data_frames(data)
        for frame in frames:
            writer.write(frame)
        await writer.drain()
        with self._lock:
            self.bytes_tx_total += len(data)

    async def send_command(
        self,
        cmd: str,
        *,
        timeout: float = _CMD_TIMEOUT,
    ) -> str:
        """Send one bare-CR command on `ardopcf`'s command socket and await its reply."""
        clean_cmd = cmd.replace("\r", "").replace("\n", "").strip()
        if not clean_cmd:
            raise ValueError("Command cannot be empty")

        async with self._cmd_lock:
            writer = self._cmd_writer
            if writer is None or writer.is_closing() or not self._cmd_connected:
                raise ConnectionError("ARDOP command socket is not connected")

            loop = asyncio.get_running_loop()
            fut: asyncio.Future[str] = loop.create_future()
            pending = _PendingCommand(cmd=clean_cmd, future=fut)
            self._active_cmd = pending
            try:
                log.debug("[ARDOP] host->tnc: %s", clean_cmd)
                writer.write(f"{clean_cmd}\r".encode("ascii"))
                await writer.drain()
                return await asyncio.wait_for(fut, timeout=timeout)
            finally:
                if self._active_cmd is pending:
                    self._active_cmd = None

    async def query_buffer(self) -> int | None:
        """Query current TX buffer bytes via ``BUFFER\\r``."""
        try:
            reply = await self.send_command("BUFFER", timeout=2.5)
        except Exception:
            return None
        return parse_ardop_buffer_line(reply)

    async def query_state(self) -> str | None:
        """Query current ARDOP protocol state via ``STATE\\r``."""
        reply = await self.send_command("STATE", timeout=3.0)
        state = parse_ardop_newstate_line(reply)
        if state:
            self.telemetry.state = state
        return state

    async def send_disconnect(self) -> bool:
        try:
            await self.send_command("DISCONNECT", timeout=3.0)
            return True
        except Exception as exc:
            log.debug("[ARDOP] DISCONNECT failed/ignored: %s", exc)
            return False

    async def send_abort(self) -> bool:
        try:
            await self.send_command("ABORT", timeout=3.0)
            return True
        except Exception as exc:
            log.debug("[ARDOP] ABORT failed/ignored: %s", exc)
            return False

    async def set_listen(self, enabled: bool) -> bool:
        """Enable or disable ``LISTEN TRUE`` / ``LISTEN FALSE``."""
        self.listen_enabled = bool(enabled)
        if not self.is_connected:
            return True
        if self._active_session is not None and not self._active_session.closed.is_set():
            raise RuntimeError("Cannot change ARDOP LISTEN state while an RF session is active")
        cmd = "LISTEN TRUE" if self.listen_enabled else "LISTEN FALSE"
        await self.send_command(cmd)
        self.telemetry.listen = self.listen_enabled
        if self.event_log is not None:
            self.event_log.record_ardop(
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

    # ── RF Beaconing (SENDID: 4FSK IDFrame + optional CWID) ───────────────────

    def _can_transmit_id(self) -> tuple[bool, str]:
        if not self.enabled or not self.is_connected:
            return False, "ARDOP TNC is not connected"
        if self._active_session is not None and not self._active_session.closed.is_set():
            return False, "ARDOP RF session is currently active"
        if self.telemetry.state != "DISC":
            return False, f"ARDOP state is {self.telemetry.state} (must be DISC)"
        if self.telemetry.ptt:
            return False, "ARDOP PTT is currently keyed"
        if self.telemetry.busy:
            return False, "RF channel is busy"
        if self.interlock.is_rig_busy(self.rig_group, exclude_transport="ardop"):
            return False, f"Shared rig group '{self.rig_group}' is busy"
        bp = validate_gateway_frequency(
            self.frequency_hz,
            transport="ardop",
            arq_bw=self.arq_bw,
            power_watts=self.power_watts,
            region=self.band_plan_region,
            require_frequency=True,
        )
        if not bp.valid:
            return False, bp.error or "Frequency violates FCC band plan"
        return True, ""

    async def send_id_now(self, *, trigger: str = "manual") -> tuple[bool, str]:
        """Transmit an on-RF ARDOP `SENDID` (4FSK IDFrame + CWID) if channel is clear."""
        can_tx, reason = self._can_transmit_id()
        if not can_tx:
            log.info("[ARDOP] Skipping %s SENDID (%s)", trigger, reason)
            return False, reason

        async with self._beacon_lock, self.interlock.tx_lock(self.rig_group):
            can_tx, reason = self._can_transmit_id()
            if not can_tx:
                return False, reason

            with trace_operation(
                "rmsgateway.ardop.sendid",
                {
                    "callsign": self.callsign,
                    "grid_square": self.grid_square,
                    "cwid": self.cwid,
                    "beacon.trigger": trigger,
                    "frequency_hz": self.frequency_hz,
                },
            ) as span:
                try:
                    await self.send_command("SENDID", timeout=5.0)
                    detail = (
                        f"SENDID {self.callsign} [{self.grid_square}] "
                        f"(CWID={self.cwid})"
                    )
                    with self._lock:
                        self.beacons_tx_total += 1
                    self.telemetry.last_beacon_ts = time.time()
                    log.info("[ARDOP] RF SENDID TX (%s): %s", trigger, detail)
                    if self.event_log is not None:
                        self.event_log.record_ardop(
                            f"{self.callsign} — SENDID ({trigger})",
                            status="ok",
                            detail=detail,
                        )
                    return True, detail
                except Exception as exc:
                    span.record_exception(exc)
                    span.set_status(Status(StatusCode.ERROR, str(exc)))
                    err = str(exc)[:140]
                    log.warning("[ARDOP] RF SENDID failed (%s): %s", trigger, err)
                    if self.event_log is not None:
                        self.event_log.record_ardop(
                            f"{self.callsign} — SENDID failed",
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
        callsign: str | None = None,
        aux_callsigns: tuple[str, ...] | list[str] | str | None = None,
        grid_square: str | None = None,
        arq_bw: str | None = None,
        arq_timeout_secs: int | None = None,
        cwid: str | None = None,
        busydet: int | None = None,
        drivelevel: int | None = None,
        clear_drivelevel: bool = False,
        listen_enabled: bool | None = None,
        frequency_hz: int | None = None,
        power_watts: int | None = None,
        service_code: str | None = None,
        channel_report_enabled: bool | None = None,
        beacon_enabled: bool | None = None,
        beacon_interval_secs: int | None = None,
        rig_group: str | None = None,
    ) -> dict[str, Any]:
        """Validate and apply runtime ARDOP configuration changes."""
        new_host = self.host
        if host is not None:
            cleaned_host = host.strip()
            if not is_valid_host(cleaned_host):
                raise ValueError("Invalid ARDOP host")
            new_host = cleaned_host

        new_port = self.port
        if port is not None:
            if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
                raise ValueError("ARDOP port must be between 1 and 65535")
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
                raise ValueError("ARDOP data_port must be between 1 and 65535")
            new_explicit_data_port = data_port

        new_callsign = self.callsign
        if callsign is not None:
            cleaned_call = callsign.strip().upper()
            if not is_valid_callsign(cleaned_call):
                raise ValueError(f"Invalid ARDOP callsign: {callsign!r}")
            new_callsign = cleaned_call

        new_aux = self.aux_callsigns
        if aux_callsigns is not None:
            new_aux = parse_aux_callsigns(aux_callsigns)

        new_grid = self.grid_square
        if grid_square is not None:
            cleaned_grid = grid_square.strip().upper()
            if not is_valid_grid_square(cleaned_grid):
                raise ValueError(f"Invalid ARDOP grid_square: {grid_square!r}")
            new_grid = cleaned_grid

        new_bw = self.arq_bw
        if arq_bw is not None:
            cleaned_bw = arq_bw.strip().upper()
            if cleaned_bw not in VALID_ARDOP_BWS:
                raise ValueError(f"ARDOP arq_bw must be one of {sorted(VALID_ARDOP_BWS)}")
            new_bw = cleaned_bw

        new_timeout = self.arq_timeout_secs
        if arq_timeout_secs is not None:
            if (
                isinstance(arq_timeout_secs, bool)
                or not isinstance(arq_timeout_secs, int)
                or not (30 <= arq_timeout_secs <= 240)
            ):
                raise ValueError("ARDOP arq_timeout_secs must be between 30 and 240")
            new_timeout = arq_timeout_secs

        new_cwid = self.cwid
        if cwid is not None:
            cleaned_cwid = cwid.strip().upper()
            if cleaned_cwid not in VALID_ARDOP_CWID:
                raise ValueError(f"ARDOP cwid must be one of {sorted(VALID_ARDOP_CWID)}")
            new_cwid = cleaned_cwid

        new_busydet = self.busydet
        if busydet is not None:
            if (
                isinstance(busydet, bool)
                or not isinstance(busydet, int)
                or not (0 <= busydet <= 10)
            ):
                raise ValueError("ARDOP busydet must be between 0 and 10")
            new_busydet = busydet

        new_drivelevel = self.drivelevel
        if clear_drivelevel:
            new_drivelevel = None
        elif drivelevel is not None:
            if (
                isinstance(drivelevel, bool)
                or not isinstance(drivelevel, int)
                or not (0 <= drivelevel <= 100)
            ):
                raise ValueError("ARDOP drivelevel must be between 0 and 100")
            new_drivelevel = drivelevel

        new_freq = self.frequency_hz
        if frequency_hz is not None:
            if (
                isinstance(frequency_hz, bool)
                or not isinstance(frequency_hz, int)
                or frequency_hz < 0
            ):
                raise ValueError("ARDOP frequency_hz must be a non-negative integer")
            new_freq = frequency_hz

        new_power = self.power_watts
        if power_watts is not None:
            if (
                isinstance(power_watts, bool)
                or not isinstance(power_watts, int)
                or not (0 <= power_watts <= 1500)
            ):
                raise ValueError("ARDOP power_watts must be between 0 and 1500")
            new_power = power_watts

        new_svc = self.service_code
        if service_code is not None:
            cleaned_svc = service_code.strip().upper()
            if not is_valid_service_code(cleaned_svc):
                raise ValueError(f"Invalid ARDOP service_code: {service_code!r}")
            new_svc = cleaned_svc

        new_beacon_interval = self.beacon_interval_secs
        if beacon_interval_secs is not None:
            if isinstance(beacon_interval_secs, bool) or not isinstance(beacon_interval_secs, int):
                raise ValueError("ARDOP beacon_interval_secs must be an integer")
            new_beacon_interval = max(
                MIN_ARDOP_BEACON_INTERVAL_SECS,
                min(MAX_ARDOP_BEACON_INTERVAL_SECS, beacon_interval_secs),
            )

        new_listen = self.listen_enabled if listen_enabled is None else bool(listen_enabled)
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
                transport="ardop",
                arq_bw=new_bw,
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
            or new_aux != self.aux_callsigns
            or new_grid != self.grid_square
            or new_bw != self.arq_bw
            or new_timeout != self.arq_timeout_secs
            or new_cwid != self.cwid
            or new_busydet != self.busydet
            or new_drivelevel != self.drivelevel
            or new_listen != self.listen_enabled
        )

        self.host = new_host
        self.port = new_port
        self._explicit_data_port = new_explicit_data_port
        self.callsign = new_callsign
        self.aux_callsigns = new_aux
        self.grid_square = new_grid
        self.arq_bw = new_bw
        self.arq_timeout_secs = new_timeout
        self.cwid = new_cwid
        self.busydet = new_busydet
        self.drivelevel = new_drivelevel
        self.listen_enabled = new_listen
        self.frequency_hz = new_freq
        self.power_watts = new_power
        self.service_code = new_svc
        self.channel_report_enabled = new_ch_report
        self.beacon_enabled = new_beacon_enabled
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
                    log.warning("[ARDOP] Live reconfigure failed (%s) — reconnecting", exc)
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
                    "[ARDOP] Connection lost (%s:%d): %s — reconnecting in %.0fs",
                    self.host,
                    self.port,
                    exc,
                    delay,
                )
                if self.event_log is not None:
                    self.event_log.record_ardop(
                        f"ARDOP disconnected ({self.host}:{self.port})",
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
        self._fail_active_cmd("ARDOP TCP socket closed")
        self.interlock.set_ptt(self.rig_group, "ardop", False)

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
            "[ARDOP] Connecting to ardopcf cmd=%s:%d data=%s:%d …",
            self.host,
            self.port,
            self.host,
            data_port,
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
        self._pending_target_call = ""
        self._last_rx_monotonic = time.monotonic()

        cmd_rx_task = asyncio.create_task(self._cmd_rx_pump(cmd_reader), name="ardop-cmd-rx")
        data_rx_task = asyncio.create_task(self._data_rx_pump(data_reader), name="ardop-data-rx")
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
                "[ARDOP] Connected to %s at %s:%d/%d (callsign=%s, grid=%s, bw=%s, listen=%s)",
                self._tnc_version or "ardopcf",
                self.host,
                self.port,
                data_port,
                self.callsign,
                self.grid_square,
                self.arq_bw,
                "TRUE" if self.listen_enabled else "FALSE",
            )
            if self.event_log is not None:
                self.event_log.record_ardop(
                    f"Connected to ARDOP {self.host}:{self.port} "
                    f"({self.callsign}, {self.arq_bw})",
                    status="ok",
                    detail=self._tnc_version,
                )

            liveness_task = asyncio.create_task(self._liveness_loop(), name="ardop-liveness")
            beacon_task = asyncio.create_task(self._beacon_loop(), name="ardop-beacon")
            config_task = asyncio.create_task(
                self._config_event.wait(), name="ardop-reconfig-wait"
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
                    log.info("[ARDOP] Reconfigure/stop requested — cycling connection")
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
                            "another TCP client may be contending for this ardopcf port"
                        )
                        self._last_error = msg
                        log.warning("[ARDOP] %s", msg)
                        if self.event_log is not None:
                            self.event_log.record_ardop(
                                "Possible ardopcf single-client port contention",
                                status="warning",
                                detail=msg[:120],
                            )
                else:
                    self._rapid_disconnect_streak = 0

            if self._active_session is not None:
                self._active_session.on_remote_disconnect()
                self._active_session = None
            self.interlock.release_session(self.rig_group, "ardop")
            self.telemetry.reset_for_disconnect()
            self.telemetry.listen = False
            await self._close_sockets()

    async def _bootstrap(self) -> None:
        """Run startup `ardopcf` handshake after both TCP sockets are open."""
        await self.send_command("INITIALIZE")

        ver_line = await self.send_command("VERSION")
        self._tnc_version = parse_ardop_version_line(ver_line) or ver_line
        self.telemetry.tnc_version = self._tnc_version

        await self.send_command("PROTOCOLMODE ARQ")
        await self._apply_tnc_settings()

        with contextlib.suppress(Exception):
            await self.query_state()

    async def _apply_tnc_settings(self) -> None:
        """Apply MYCALL, MYAUX, GRIDSQUARE, ARQBW, ARQTIMEOUT, CWID, BUSYDET, DRIVELEVEL, LISTEN."""
        await self.send_command(f"MYCALL {self.callsign}")
        self.telemetry.local_call = self.callsign

        if self.aux_callsigns:
            await self.send_command(f"MYAUX {','.join(self.aux_callsigns)}")

        await self.send_command(f"GRIDSQUARE {self.grid_square}")
        await self.send_command(f"ARQBW {self.arq_bw}")
        self.telemetry.arq_bw = self.arq_bw
        self.telemetry.bw_hz = arq_bw_to_hz(self.arq_bw)

        await self.send_command(f"ARQTIMEOUT {self.arq_timeout_secs}")
        await self.send_command(f"CWID {self.cwid}")
        self.telemetry.cwid = self.cwid

        await self.send_command(f"BUSYDET {self.busydet}")

        if self.drivelevel is not None:
            await self.send_command(f"DRIVELEVEL {self.drivelevel}")

        listen_cmd = "LISTEN TRUE" if self.listen_enabled else "LISTEN FALSE"
        await self.send_command(listen_cmd)
        self.telemetry.listen = self.listen_enabled

    async def _liveness_loop(self) -> None:
        """Actively poll `STATE` since `ardopcf` does not emit unsolicited IAMALIVE."""
        while self._connected.is_set() and not self._stopping:
            interval = (
                min(_LIVENESS_POLL_ACTIVE_SECS, self._liveness_poll_secs)
                if self._active_session is not None
                else self._liveness_poll_secs
            )
            await asyncio.sleep(interval)
            if not self._connected.is_set() or self._stopping:
                return

            try:
                await self.query_state()
            except Exception as exc:
                log.debug("[ARDOP] STATE liveness poll warning: %s", exc)

            silent_secs = time.monotonic() - self._last_rx_monotonic
            if silent_secs > self._liveness_timeout_secs:
                raise TimeoutError(
                    f"No command-port response from ARDOP {self.host}:{self.port} "
                    f"for {silent_secs:.0f}s"
                )

    async def _beacon_loop(self) -> None:
        """Periodically emit `SENDID` on RF with ±10% jitter when idle."""
        while self._connected.is_set() and not self._stopping:
            self._beacon_wake_event.clear()
            if not self.beacon_enabled:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._beacon_wake_event.wait(), timeout=60.0)
                continue

            jitter = 0.90 + secrets.randbelow(201) / 1000.0
            wait_secs = max(60.0, self.beacon_interval_secs * jitter)
            try:
                await asyncio.wait_for(self._beacon_wake_event.wait(), timeout=wait_secs)
                continue
            except TimeoutError:
                pass

            if self._connected.is_set() and not self._stopping and self.beacon_enabled:
                await self.send_id_now(trigger="periodic")

    async def _cmd_rx_pump(self, reader: asyncio.StreamReader) -> None:
        """Read CR-delimited ASCII lines from `ardopcf`'s command port."""
        buf = bytearray()
        while True:
            chunk = await reader.read(4096)
            if not chunk:
                log.info("[ARDOP] Command TCP stream EOF (%s:%d)", self.host, self.port)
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
        """Read length+tag-prefixed frames from `ardopcf`'s data port."""
        deframer = ArdopDataDeframer()
        while True:
            chunk = await reader.read(4096)
            if not chunk:
                log.info(
                    "[ARDOP] Data TCP stream EOF (%s:%d)",
                    self.host,
                    self.effective_data_port,
                )
                return
            for tag, payload in deframer.feed(chunk):
                if tag == "ARQ":
                    sess = self._active_session
                    if sess is not None and not sess.closed.is_set():
                        with self._lock:
                            self.bytes_rx_total += len(payload)
                        sess.feed_data(payload)
                    else:
                        log.debug(
                            "[ARDOP] Discarding %d stray ARQ bytes while disconnected",
                            len(payload),
                        )
                elif tag == "IDF":
                    id_text = payload.decode("ascii", errors="replace").strip()
                    if id_text:
                        self.telemetry.last_id_frame = id_text
                        log.info("[ARDOP] Decoded remote IDFrame: %s", id_text)
                        if self.event_log is not None:
                            self.event_log.record_ardop(
                                f"Decoded IDFrame: {id_text}",
                                status="ok",
                                detail=f"{self.host}:{self.port}",
                            )
                elif tag == "ERR":
                    err_text = payload.decode("ascii", errors="replace").strip()
                    log.warning("[ARDOP] Data port ERR frame: %s", err_text)
                else:
                    log.debug("[ARDOP] Ignoring %s data frame (%d B)", tag, len(payload))

    def _handle_cmd_line(self, line: str) -> None:
        if not line.startswith("INPUTPEAKS "):
            log.debug("[ARDOP] tnc->host: %s", line)

        # 1. Check if this line resolves an in-flight command
        active = self._active_cmd
        if active is not None and not active.future.done() and command_reply_matches(
            active.cmd, line
        ):
            self._active_cmd = None
            if line.upper().startswith("FAULT"):
                active.future.set_exception(
                    RuntimeError(f"ARDOP rejected command {active.cmd!r}: {line}")
                )
                return
            active.future.set_result(line)
            # Fall through for BUFFER/STATE so telemetry stays synced
            upper_line = line.upper()
            if not (upper_line.startswith("BUFFER ") or upper_line.startswith("STATE ")):
                return

        # 2. Process unsolicited asynchronous events
        upper = line.upper()
        if upper == "PTT TRUE":
            self.telemetry.ptt = True
            self.interlock.set_ptt(self.rig_group, "ardop", True)
            return
        if upper == "PTT FALSE":
            self.telemetry.ptt = False
            self.interlock.set_ptt(self.rig_group, "ardop", False)
            return
        if upper == "BUSY TRUE":
            self.telemetry.busy = True
            return
        if upper == "BUSY FALSE":
            self.telemetry.busy = False
            return
        if upper == "PENDING":
            log.info("[ARDOP] Incoming ARQ call detected (PENDING)")
            return
        if upper == "CANCELPENDING":
            self._pending_target_call = ""
            log.info("[ARDOP] Incoming ARQ call cancelled (CANCELPENDING)")
            return

        if upper.startswith("NEWSTATE ") or upper.startswith("STATE "):
            st = parse_ardop_newstate_line(line)
            if st:
                self.telemetry.state = st
            return

        if upper.startswith("TARGET "):
            target = parse_ardop_target_line(line)
            if target:
                self._pending_target_call = target
                self.telemetry.target_call = target
            return

        if upper.startswith("CONNECTED "):
            parsed_conn = parse_ardop_connected_line(line)
            if parsed_conn is not None:
                remote_call, bw_hz = parsed_conn
                local_call = self._pending_target_call or self.callsign
                self._pending_target_call = ""
                self._handle_connected(local_call, remote_call, bw_hz)
            return

        if upper == "DISCONNECTED":
            self._handle_disconnected()
            return

        if upper.startswith("BUFFER "):
            level = parse_ardop_buffer_line(line)
            if level is not None:
                self.telemetry.tx_backlog_bytes = level
                if self._active_session is not None:
                    self._active_session.on_buffer_level(level)
            return

        if upper.startswith("INPUTPEAKS "):
            peaks = parse_ardop_inputpeaks_line(line)
            if peaks is not None:
                self.telemetry.input_peak_min, self.telemetry.input_peak_max = peaks
            return

        if upper.startswith("STATUS "):
            self.telemetry.last_status = line[len("STATUS ") :].strip()
            return

        if upper.startswith("REJECTEDBUSY ") or upper.startswith("REJECTEDBW "):
            log.info("[ARDOP] %s", line)
            if self.event_log is not None:
                self.event_log.record_ardop(
                    line,
                    status="warning",
                    detail=f"{self.host}:{self.port}",
                )
            return

        if not is_ardop_unsolicited_line(line):
            log.debug("[ARDOP] Unmatched control line: %s", line)

    def _handle_connected(self, local_call: str, remote_call: str, bw_hz: int) -> None:
        if self._active_session is not None and not self._active_session.closed.is_set():
            log.warning(
                "[ARDOP] Replacing stale active session %s with new connection from %s",
                self._active_session.remote,
                remote_call,
            )
            self._active_session.on_remote_disconnect()

        self.interlock.acquire_session(self.rig_group, "ardop")
        self.telemetry.state = "IRS"
        self.telemetry.local_call = local_call
        self.telemetry.remote_call = remote_call
        self.telemetry.bw_hz = bw_hz

        session = ArdopSession(
            ardop_client=self,
            our_call=local_call,
            remote_call=remote_call,
            bandwidth_hz=bw_hz,
        )
        self._active_session = session
        with self._lock:
            self.sessions_total += 1

        log.info(
            "[ARDOP] Inbound session CONNECTED: %s <- %s (%d Hz)",
            local_call,
            remote_call,
            bw_hz,
        )
        if self.event_log is not None:
            self.event_log.record_ardop(
                f"Inbound call {remote_call} -> {local_call} ({bw_hz} Hz)",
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
        self.interlock.release_session(self.rig_group, "ardop")
        if prev_remote and self.event_log is not None:
            self.event_log.record_ardop(
                f"Session disconnected ({prev_remote})",
                status="ok",
                detail=f"{self.host}:{self.port}",
            )
