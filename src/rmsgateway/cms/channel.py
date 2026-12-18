"""
CMS channel registration — reports gateway presence to Winlink's public directory
(`api.winlink.org/channel/add` and `/channel/delete`).

Supports multi-transport channel registration using Winlink's official `ModeMappings`
integer enum (verified against `api.winlink.org/json/metadata?op=ChannelAddMultiple`):

  - VHF/UHF Packet (`ax25`):
      300/1200 baud -> Mode=0 (Packet1200)
      2400 baud     -> Mode=1 (Packet2400)
      4800 baud     -> Mode=2 (Packet4800)
      9600 baud     -> Mode=3 (Packet9600)
      19200 baud    -> Mode=4 (Packet19200)
      38400 baud    -> Mode=5 (Packet38400)
      ServiceCode="PUBLIC", Baud=<baud_rate>
  - ARDOP (`ardop`):
      200 Hz  -> Mode=40 (ARDOP200)
      500 Hz  -> Mode=41 (ARDOP500)
      1000 Hz -> Mode=42 (ARDOP1000)
      2000 Hz -> Mode=43 (ARDOP2000)
      2000FM  -> Mode=44 (ARDOP2000FM)
      FMWide  -> Mode=45 (ARDOPFMWide)
      ServiceCode="PUBLIC", Baud=0
  - Rhizomatica Mercury (`mercury`):
      500 Hz  -> Mode=53 (VARA500)
      2300 Hz -> Mode=50 (VARA)
      2750 Hz -> Mode=54 (VARA2750)
      ServiceCode="MERCURY", Baud=0

All frequencies reported to Winlink are RF center frequencies in Hz
(for HF USB, `center = USB_dial_hz + 1500`).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import re
import threading
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import aiohttp
from opentelemetry.trace import Status, StatusCode

from rmsgateway import __version__
from rmsgateway.band_plan import BandPlanResult, validate_gateway_frequency
from rmsgateway.config import Config, is_ardop_config, is_mercury_config
from rmsgateway.event_log import EventLog
from rmsgateway.telemetry import trace_operation

log = logging.getLogger(__name__)

HEARTBEAT_INTERVAL = 30 * 60   # 30 minutes
_APP_NAME = "rmsgateway-next"
_CHANNEL_PATH = "/channel/add"
_CHANNEL_DELETE_PATH = "/channel/delete"
_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=15.0, connect=5.0, sock_read=10.0)

# Official Winlink ModeMappings integer enum
PACKET_BAUD_TO_MODE: dict[int, int] = {
    300: 0,
    1200: 0,
    2400: 1,
    4800: 2,
    9600: 3,
    19200: 4,
    38400: 5,
}

MERCURY_BW_TO_MODE: dict[int, int] = {
    500: 53,   # VARA500 + ServiceCode=MERCURY
    2300: 50,  # VARA    + ServiceCode=MERCURY
    2750: 54,  # VARA2750 + ServiceCode=MERCURY
}

ARDOP_BW_TO_MODE: dict[str, int] = {
    "200": 40,
    "500": 41,
    "1000": 42,
    "2000": 43,
    "2000FM": 44,
    "FMWIDE": 45,
}

MODE_CODE_LABELS: dict[int, str] = {
    0: "Packet 1200",
    1: "Packet 2400",
    2: "Packet 4800",
    3: "Packet 9600",
    4: "Packet 19200",
    5: "Packet 38400",
    40: "ARDOP 200",
    41: "ARDOP 500",
    42: "ARDOP 1000",
    43: "ARDOP 2000",
    44: "ARDOP 2000 FM",
    45: "ARDOP FM Wide",
    50: "VARA HF 2300",
    53: "VARA HF 500",
    54: "VARA HF 2750",
}

_KEY_QUERY_RE = re.compile(r"(Key=)[^&\s\"'<>]+", re.IGNORECASE)


def packet_mode_code(baud_rate: int) -> int:
    """Map AX.25 packet baud rate to Winlink's ModeMappings integer enum."""
    return PACKET_BAUD_TO_MODE.get(int(baud_rate), 0)


def mercury_mode_code(bandwidth_hz: int) -> int:
    """Map Mercury bandwidth (500/2300/2750 Hz) to Winlink ModeMappings enum."""
    return MERCURY_BW_TO_MODE.get(int(bandwidth_hz), 50)


def ardop_mode_code(arq_bw: str) -> int:
    """Map ARDOP ARQBW string (e.g. '2000MAX', '500FORCED') to Winlink ModeMappings enum."""
    cleaned = arq_bw.strip().upper()
    if cleaned in ARDOP_BW_TO_MODE:
        return ARDOP_BW_TO_MODE[cleaned]
    for prefix in ("2000FM", "FMWIDE", "2000", "1000", "500", "200"):
        if cleaned.startswith(prefix):
            return ARDOP_BW_TO_MODE[prefix]
    return 43


def mode_label(mode_code: int, service_code: str = "PUBLIC") -> str:
    """Return a concise human-readable label for a Winlink mode + service code."""
    svc = service_code.strip().upper()
    if svc == "MERCURY":
        bw_map = {53: "500", 50: "2300", 54: "2750"}
        bw = bw_map.get(mode_code, str(mode_code))
        return f"Mercury {bw}"
    return MODE_CODE_LABELS.get(mode_code, f"Mode {mode_code}")


def _redact_api_key(text: str, api_key: str) -> str:
    """Scrub Winlink API keys from URLs or HTML/JSON response bodies before logging."""
    redacted = _KEY_QUERY_RE.sub(r"\1REDACTED", text)
    if api_key:
        redacted = redacted.replace(api_key, "REDACTED")
    return redacted


def _password_hash(password: str) -> str:
    """
    Winlink uses a CRC-style hash of the password for channel registration.
    Based on analysis of open-source gateway implementations, the value
    passed is the SHA-256 hex digest of the password, truncated to 8 chars.
    """
    return hashlib.sha256(password.encode()).hexdigest()[:8].upper()


@dataclass(frozen=True)
class ChannelSpec:
    """Describes one Winlink public directory channel registration entry."""

    transport: str          # "ax25" | "mercury" | "ardop"
    callsign: str
    frequency_hz: int
    mode_code: int
    mode_label: str
    baud: int
    power_watts: int
    height_ft: int
    gain_db: int
    direction: int
    grid_square: str
    hours: str
    service_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "transport": self.transport,
            "callsign": self.callsign,
            "frequency_hz": self.frequency_hz,
            "mode_code": self.mode_code,
            "mode_label": self.mode_label,
            "baud": self.baud,
            "power_watts": self.power_watts,
            "height_ft": self.height_ft,
            "gain_db": self.gain_db,
            "direction": self.direction,
            "grid_square": self.grid_square,
            "hours": self.hours,
            "service_code": self.service_code,
        }


@dataclass
class ChannelStatus:
    """Latest registration result for a single transport channel."""

    transport: str
    spec: ChannelSpec
    last_attempt_ts: float | None = None
    last_success_ts: float | None = None
    last_http_status: int | None = None
    last_error: str = ""
    reports_total: int = 0
    failures_total: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "transport": self.transport,
            "spec": self.spec.to_dict(),
            "last_attempt_ts": self.last_attempt_ts,
            "last_success_ts": self.last_success_ts,
            "last_http_status": self.last_http_status,
            "last_error": self.last_error,
            "reports_total": self.reports_total,
            "failures_total": self.failures_total,
        }


class ChannelReporter:
    """
    Posts heartbeat channel updates to the Winlink public gateway directory
    for all enabled transports (AX.25 Packet, Rhizomatica Mercury, ARDOP).
    """

    def __init__(
        self,
        config: Config,
        event_log: EventLog | None = None,
        *,
        mercury: Any = None,
        ardop: Any = None,
    ) -> None:
        self.cfg = config
        self.event_log = event_log
        self._mercury = mercury
        self._ardop = ardop
        self.enabled: bool = True
        self.interval_secs: int = HEARTBEAT_INTERVAL
        self._stopping = False
        self._wake_event: asyncio.Event = asyncio.Event()
        self._counter_lock: threading.Lock = threading.Lock()
        self.reports_total: int = 0
        self.report_failures_total: int = 0
        self._channel_statuses: dict[str, ChannelStatus] = {}

    def attach_transports(self, *, mercury: Any = None, ardop: Any = None) -> None:
        """Attach live Mercury/ARDOP clients so runtime Web UI edits propagate automatically."""
        if mercury is not None:
            self._mercury = mercury
        if ardop is not None:
            self._ardop = ardop

    def get_counters(self) -> dict[str, int]:
        """Return a thread-safe snapshot of CMS channel registration counters."""
        with self._counter_lock:
            return {
                "reports_total": int(self.reports_total),
                "report_failures_total": int(self.report_failures_total),
            }

    def get_channel_statuses(self) -> list[dict[str, Any]]:
        """Return configured + recently reported Winlink channel specs & statuses."""
        active = {spec.transport: spec for spec in self.active_channels()}
        with self._counter_lock:
            out: list[dict[str, Any]] = []
            seen: set[str] = set()
            for transport, spec in active.items():
                seen.add(transport)
                st = self._channel_statuses.get(transport)
                if st is not None:
                    d = st.to_dict()
                    d["spec"] = spec.to_dict()
                    d["active"] = True
                    out.append(d)
                else:
                    out.append(
                        {
                            "transport": transport,
                            "spec": spec.to_dict(),
                            "active": True,
                            "last_attempt_ts": None,
                            "last_success_ts": None,
                            "last_http_status": None,
                            "last_error": "",
                            "reports_total": 0,
                            "failures_total": 0,
                        }
                    )
            for transport, st in self._channel_statuses.items():
                if transport not in seen:
                    d = st.to_dict()
                    d["active"] = False
                    out.append(d)
            return out

    def update_settings(
        self,
        *,
        enabled: bool | None = None,
        interval_secs: int | None = None,
    ) -> None:
        """Update runtime channel reporting settings and wake the loop."""
        if enabled is not None:
            self.enabled = bool(enabled)
        if interval_secs is not None:
            self.interval_secs = max(300, min(7200, int(interval_secs)))
        self._wake_event.set()

    def wake(self) -> None:
        """Wake the background heartbeat loop (e.g. after transport config change)."""
        self._wake_event.set()

    def _build_ax25_spec(self) -> ChannelSpec | None:
        gw = self.cfg.gateway
        raw_kiss_enabled = getattr(self.cfg.direwolf, "enabled", True)
        if raw_kiss_enabled is False:
            return None
        raw_call = getattr(gw, "callsign", None)
        if not isinstance(raw_call, str) or not raw_call.strip():
            return None
        callsign = raw_call.strip().upper()
        freq_hz = int(gw.frequency_hz)
        if freq_hz <= 0:
            return None
        baud = int(gw.baud_rate)
        m_code = packet_mode_code(baud)
        raw_svc = getattr(gw, "service_code", "PUBLIC")
        svc = raw_svc.strip().upper() if isinstance(raw_svc, str) and raw_svc.strip() else "PUBLIC"
        raw_hours = getattr(gw, "hours", "00-23")
        hours = raw_hours.strip() if isinstance(raw_hours, str) and raw_hours.strip() else "00-23"
        return ChannelSpec(
            transport="ax25",
            callsign=callsign,
            frequency_hz=freq_hz,
            mode_code=m_code,
            mode_label=mode_label(m_code, svc),
            baud=baud,
            power_watts=int(gw.power_watts),
            height_ft=int(gw.antenna_height_ft),
            gain_db=int(gw.antenna_gain_db),
            direction=int(gw.antenna_direction),
            grid_square=str(gw.grid_square).upper(),
            hours=hours,
            service_code=svc,
        )

    def _build_mercury_spec(self) -> ChannelSpec | None:
        gw = self.cfg.gateway
        src: Any = self._mercury
        if src is None:
            cand = getattr(self.cfg, "mercury", None)
            if is_mercury_config(cand):
                src = cand
        if src is None:
            return None
        if not bool(getattr(src, "enabled", False)):
            return None
        if not bool(getattr(src, "channel_report_enabled", False)):
            return None
        freq_hz = int(getattr(src, "frequency_hz", 0) or 0)
        if freq_hz <= 0:
            return None
        bw_hz = int(getattr(src, "bandwidth_hz", 2300) or 2300)
        m_code = mercury_mode_code(bw_hz)
        svc = str(getattr(src, "service_code", "MERCURY") or "MERCURY").strip().upper()
        raw_call = getattr(src, "callsign", None) or getattr(gw, "callsign", None)
        if not isinstance(raw_call, str) or not raw_call.strip():
            return None
        callsign = raw_call.strip().upper()
        power = int(getattr(src, "power_watts", gw.power_watts) or 0)
        raw_hours = getattr(gw, "hours", "00-23")
        hours = raw_hours.strip() if isinstance(raw_hours, str) and raw_hours.strip() else "00-23"
        return ChannelSpec(
            transport="mercury",
            callsign=callsign,
            frequency_hz=freq_hz,
            mode_code=m_code,
            mode_label=mode_label(m_code, svc),
            baud=0,
            power_watts=power,
            height_ft=int(gw.antenna_height_ft),
            gain_db=int(gw.antenna_gain_db),
            direction=int(gw.antenna_direction),
            grid_square=str(gw.grid_square).upper(),
            hours=hours,
            service_code=svc,
        )

    def _build_ardop_spec(self) -> ChannelSpec | None:
        gw = self.cfg.gateway
        src: Any = self._ardop
        if src is None:
            cand = getattr(self.cfg, "ardop", None)
            if is_ardop_config(cand):
                src = cand
        if src is None:
            return None
        if not bool(getattr(src, "enabled", False)):
            return None
        if not bool(getattr(src, "channel_report_enabled", False)):
            return None
        freq_hz = int(getattr(src, "frequency_hz", 0) or 0)
        if freq_hz <= 0:
            return None
        arq_bw = str(getattr(src, "arq_bw", "2000MAX") or "2000MAX").strip().upper()
        m_code = ardop_mode_code(arq_bw)
        svc = str(getattr(src, "service_code", "PUBLIC") or "PUBLIC").strip().upper()
        raw_call = getattr(src, "callsign", None) or getattr(gw, "callsign", None)
        if not isinstance(raw_call, str) or not raw_call.strip():
            return None
        callsign = raw_call.strip().upper()
        grid = str(getattr(src, "grid_square", gw.grid_square) or gw.grid_square).strip().upper()
        power = int(getattr(src, "power_watts", gw.power_watts) or 0)
        raw_hours = getattr(gw, "hours", "00-23")
        hours = raw_hours.strip() if isinstance(raw_hours, str) and raw_hours.strip() else "00-23"
        return ChannelSpec(
            transport="ardop",
            callsign=callsign,
            frequency_hz=freq_hz,
            mode_code=m_code,
            mode_label=mode_label(m_code, svc),
            baud=0,
            power_watts=power,
            height_ft=int(gw.antenna_height_ft),
            gain_db=int(gw.antenna_gain_db),
            direction=int(gw.antenna_direction),
            grid_square=grid,
            hours=hours,
            service_code=svc,
        )

    def active_channels(self, transport: str | None = None) -> list[ChannelSpec]:
        """Return all currently eligible Winlink channel registration specs."""
        specs: list[ChannelSpec] = []
        target = (
            transport.strip().lower()
            if isinstance(transport, str) and transport.strip()
            else None
        )

        if target in (None, "ax25") and (self.enabled or target == "ax25"):
            ax_spec = self._build_ax25_spec()
            if ax_spec is not None:
                specs.append(ax_spec)

        if target in (None, "mercury"):
            m_spec = self._build_mercury_spec()
            if m_spec is not None:
                specs.append(m_spec)

        if target in (None, "ardop"):
            a_spec = self._build_ardop_spec()
            if a_spec is not None:
                specs.append(a_spec)

        return specs

    def has_any_enabled_channel(self) -> bool:
        """Return True if at least one transport has online channel reporting active."""
        return bool(self.active_channels())

    async def report_now(self, transport: str | None = None) -> bool:
        """Trigger immediate channel registration for all active channels (or one transport)."""
        return await self._report(transport=transport)

    async def run(self) -> None:
        """Send initial reports then repeat every interval_secs seconds."""
        while not self._stopping:
            self._wake_event.clear()
            if self.has_any_enabled_channel():
                await self._report()
            try:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        self._wake_event.wait(),
                        timeout=self.interval_secs,
                    )
            except asyncio.CancelledError:
                break

    async def stop(self) -> None:
        self._stopping = True
        self._wake_event.set()

    async def _report(self, transport: str | None = None) -> bool:
        """Report all active channels (or one requested transport). Returns True if all succeed."""
        specs = self.active_channels(transport=transport)
        if not specs:
            log.debug(
                "[Channel] No active channels eligible for reporting (transport=%s)",
                transport,
            )
            return False

        all_ok = True
        for spec in specs:
            ok = await self._report_spec(spec)
            if not ok:
                all_ok = False
        return all_ok

    def _record_status(
        self,
        spec: ChannelSpec,
        *,
        success: bool,
        http_status: int | None = None,
        error: str = "",
    ) -> None:
        now = time.time()
        with self._counter_lock:
            if success:
                self.reports_total += 1
            else:
                self.report_failures_total += 1
            st = self._channel_statuses.get(spec.transport)
            if st is None:
                st = ChannelStatus(transport=spec.transport, spec=spec)
                self._channel_statuses[spec.transport] = st
            else:
                st.spec = spec
            st.last_attempt_ts = now
            st.last_http_status = http_status
            if success:
                st.last_success_ts = now
                st.last_error = ""
                st.reports_total += 1
            else:
                st.last_error = error
                st.failures_total += 1

    def _validate_spec_band_plan(self, spec: ChannelSpec) -> BandPlanResult:
        raw_region = getattr(self.cfg.gateway, "band_plan_region", "US")
        region = raw_region if isinstance(raw_region, str) and raw_region.strip() else "US"
        bw_hz: int | None = None
        arq_bw: str | None = None
        if spec.transport == "mercury":
            bw_map = {53: 500, 50: 2300, 54: 2750}
            bw_hz = bw_map.get(spec.mode_code, 2300)
        elif spec.transport == "ardop":
            arq_map = {
                40: "200MAX",
                41: "500MAX",
                42: "1000MAX",
                43: "2000MAX",
                44: "2000FM",
                45: "FMWIDE",
            }
            arq_bw = arq_map.get(spec.mode_code, "2000MAX")
        return validate_gateway_frequency(
            spec.frequency_hz,
            transport=spec.transport,
            bandwidth_hz=bw_hz,
            arq_bw=arq_bw,
            baud_rate=spec.baud if spec.transport == "ax25" else None,
            power_watts=spec.power_watts,
            region=region,
            require_frequency=True,
        )

    async def _report_spec(self, spec: ChannelSpec) -> bool:
        bp = self._validate_spec_band_plan(spec)
        if not bp.valid:
            msg = bp.error or "Frequency violates active band plan"
            self._record_status(spec, success=False, error=msg)
            log.warning(
                "[Channel] Blocked %s (%s) registration on %d Hz: %s",
                spec.callsign,
                spec.mode_label,
                spec.frequency_hz,
                msg,
            )
            if self.event_log is not None:
                self.event_log.record_channel_reg(
                    spec.callsign,
                    spec.frequency_hz,
                    self.cfg.cms.api_host,
                    success=False,
                    error=msg,
                    mode_label=spec.mode_label,
                    service_code=spec.service_code,
                )
            return False

        api_key = str(getattr(self.cfg.cms, "api_key", "") or "")
        if not api_key:
            msg = "CMS_API_KEY is not configured"
            self._record_status(spec, success=False, error=msg)
            log.warning(
                "[Channel] Skipping %s (%s) registration: %s",
                spec.callsign,
                spec.mode_label,
                msg,
            )
            if self.event_log is not None:
                self.event_log.record_channel_reg(
                    spec.callsign,
                    spec.frequency_hz,
                    self.cfg.cms.api_host,
                    success=False,
                    error=msg,
                    mode_label=spec.mode_label,
                    service_code=spec.service_code,
                )
            return False

        base = spec.callsign.split("-")[0]
        params = {
            "Key": api_key,
            "Callsign": spec.callsign,
            "BaseCallsign": base,
            "GridSquare": spec.grid_square,
            "Frequency": str(spec.frequency_hz),
            "Mode": str(spec.mode_code),
            "Baud": str(spec.baud),
            "Power": str(spec.power_watts),
            "Height": str(spec.height_ft),
            "Gain": str(spec.gain_db),
            "Direction": str(spec.direction),
            "Hours": spec.hours,
            "ServiceCode": spec.service_code,
            "sw_version": __version__,
            "sw_app": _APP_NAME,
            "format": "json",
        }

        url = (
            f"http://{self.cfg.cms.api_host}:{self.cfg.cms.api_port}"
            f"{_CHANNEL_PATH}?{urlencode(params)}"
        )

        with trace_operation(
            "rmsgateway.cms.channel_report",
            {
                "callsign": spec.callsign,
                "frequency_hz": spec.frequency_hz,
                "mode_code": spec.mode_code,
                "mode_label": spec.mode_label,
                "service_code": spec.service_code,
                "rf.transport": spec.transport,
                "api_host": self.cfg.cms.api_host,
            },
        ) as span:
            try:
                async with (
                    aiohttp.ClientSession(timeout=_HTTP_TIMEOUT) as session,
                    session.get(url, timeout=_HTTP_TIMEOUT) as resp,
                ):
                    body = _redact_api_key(await resp.text(), api_key)
                    span.set_attribute("http.response.status_code", resp.status)
                    if resp.status == 200:
                        self._record_status(spec, success=True, http_status=resp.status)
                        log.info(
                            "[Channel] Registered %s [%s / %s] on %d Hz "
                            "(Mode=%d, Baud=%d) \u2192 %s",
                            spec.callsign,
                            spec.mode_label,
                            spec.service_code,
                            spec.frequency_hz,
                            spec.mode_code,
                            spec.baud,
                            self.cfg.cms.api_host,
                        )
                        log.debug("[Channel] Response: %s", body.strip()[:200])
                        if self.event_log is not None:
                            self.event_log.record_channel_reg(
                                spec.callsign,
                                spec.frequency_hz,
                                self.cfg.cms.api_host,
                                http_status=resp.status,
                                success=True,
                                mode_label=spec.mode_label,
                                service_code=spec.service_code,
                            )
                        return True

                    span.set_status(Status(StatusCode.ERROR, f"HTTP {resp.status}"))
                    err_summary = body.strip()[:120]
                    self._record_status(
                        spec,
                        success=False,
                        http_status=resp.status,
                        error=err_summary or f"HTTP {resp.status}",
                    )
                    log.warning(
                        "[Channel] Registration for %s [%s] returned HTTP %d: %s",
                        spec.callsign,
                        spec.mode_label,
                        resp.status,
                        body.strip()[:200],
                    )
                    if self.event_log is not None:
                        self.event_log.record_channel_reg(
                            spec.callsign,
                            spec.frequency_hz,
                            self.cfg.cms.api_host,
                            http_status=resp.status,
                            success=False,
                            error=err_summary,
                            mode_label=spec.mode_label,
                            service_code=spec.service_code,
                        )
                    return False
            except (aiohttp.ClientError, TimeoutError) as exc:
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, str(exc)))
                safe_err = _redact_api_key(str(exc), api_key)[:120]
                self._record_status(spec, success=False, error=safe_err)
                log.warning(
                    "[Channel] Registration failed for %s [%s] (will retry in %dm): %s",
                    spec.callsign,
                    spec.mode_label,
                    self.interval_secs // 60,
                    safe_err,
                )
                if self.event_log is not None:
                    self.event_log.record_channel_reg(
                        spec.callsign,
                        spec.frequency_hz,
                        self.cfg.cms.api_host,
                        success=False,
                        error=safe_err,
                        mode_label=spec.mode_label,
                        service_code=spec.service_code,
                    )
                return False
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, str(exc)))
                safe_err = _redact_api_key(str(exc), api_key)[:120]
                self._record_status(spec, success=False, error=safe_err)
                log.error(
                    "[Channel] Unexpected error during registration: %s",
                    safe_err,
                    exc_info=True,
                )
                return False

    async def delete_channel(
        self,
        callsign: str,
        frequency_hz: int,
        mode_code: int,
    ) -> tuple[bool, int | None, str]:
        """Deregister a Winlink public directory channel via POST /channel/delete?format=json."""
        api_key = str(getattr(self.cfg.cms, "api_key", "") or "")
        if not api_key:
            return False, None, "CMS_API_KEY is not configured"

        clean_call = callsign.strip().upper()
        freq = int(frequency_hz)
        mode = int(mode_code)
        url = (
            f"http://{self.cfg.cms.api_host}:{self.cfg.cms.api_port}"
            f"{_CHANNEL_DELETE_PATH}?format=json"
        )
        payload = {
            "Callsign": clean_call,
            "Frequency": freq,
            "Mode": mode,
            "Key": api_key,
        }

        with trace_operation(
            "rmsgateway.cms.channel_delete",
            {
                "callsign": clean_call,
                "frequency_hz": freq,
                "mode_code": mode,
                "api_host": self.cfg.cms.api_host,
            },
        ) as span:
            try:
                async with (
                    aiohttp.ClientSession(timeout=_HTTP_TIMEOUT) as session,
                    session.post(
                        url,
                        json=payload,
                        timeout=_HTTP_TIMEOUT,
                    ) as resp,
                ):
                    body = _redact_api_key(await resp.text(), api_key).strip()
                    span.set_attribute("http.response.status_code", resp.status)
                    ok = resp.status == 200
                    if ok:
                        log.info(
                            "[Channel] Deleted %s on %d Hz (Mode=%d) \u2192 %s",
                            clean_call,
                            freq,
                            mode,
                            self.cfg.cms.api_host,
                        )
                    else:
                        span.set_status(Status(StatusCode.ERROR, f"HTTP {resp.status}"))
                        log.warning(
                            "[Channel] Delete %s on %d Hz (Mode=%d) returned HTTP %d: %s",
                            clean_call,
                            freq,
                            mode,
                            resp.status,
                            body[:200],
                        )
                    if self.event_log is not None:
                        self.event_log.record_channel_reg(
                            clean_call,
                            freq,
                            self.cfg.cms.api_host,
                            http_status=resp.status,
                            success=ok,
                            error="" if ok else body[:120],
                            mode_label=f"DELETE Mode {mode}",
                        )
                    return ok, resp.status, body[:200]
            except (aiohttp.ClientError, TimeoutError) as exc:
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, str(exc)))
                safe_err = _redact_api_key(str(exc), api_key)[:120]
                log.warning("[Channel] Delete failed for %s: %s", clean_call, safe_err)
                return False, None, safe_err
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, str(exc)))
                safe_err = _redact_api_key(str(exc), api_key)[:120]
                log.error("[Channel] Unexpected error during channel delete: %s", safe_err)
                return False, None, safe_err
