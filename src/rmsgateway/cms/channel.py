"""
CMS channel registration — reports gateway presence to www.winlink.org.

This implements the same reporting mechanism used by LinBPQ's WL2KREPORT
configuration statement. No API key is needed.

Equivalent LinBPQ config line:
  WL2KREPORT PUBLIC, www.winlink.org, 8778, K7NGS-5, CN86rx, 00-23, 144930000, PKT1200, 10, 20, 5, 0

The report is sent on startup and then every HEARTBEAT_INTERVAL seconds.
The Winlink system removes a gateway from the public listing if it has not
reported for approximately 6 hours.

Endpoints (try in order — use whichever is reachable on your network):
  GET http://api.winlink.org:80/channel/add?...params...    ← default, widely reachable
  GET http://www.winlink.org:8778/channel/add?...params...  ← older LinBPQ default

Parameters (all query string):
  Callsign     — Gateway callsign (with SSID if applicable)
  BaseCallsign — Gateway callsign without SSID
  GridSquare   — 6-char Maidenhead locator
  Frequency    — Centre frequency in Hz (integer)
  Mode         — Mode string, e.g. PKT1200
  Baud         — Baud rate (1200 for VHF packet)
  Power        — TX power in watts
  Height       — Antenna height in feet
  Gain         — Antenna gain in dB
  Direction    — Antenna direction in degrees (0 = omni)
  Hours        — Active hours, e.g. "00-23"
  ServiceCode  — Usually "PUBLIC"
  sw_version   — Software version string
  sw_app       — Application name string
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import threading
from urllib.parse import urlencode

import aiohttp
from opentelemetry.trace import Status, StatusCode

from rmsgateway import __version__
from rmsgateway.config import Config
from rmsgateway.event_log import EventLog
from rmsgateway.telemetry import trace_operation

log = logging.getLogger(__name__)

HEARTBEAT_INTERVAL = 30 * 60   # 30 minutes
_APP_NAME = "rmsgateway-next"
_CHANNEL_PATH = "/channel/add"  # same path on both old and new Winlink servers


def _password_hash(password: str) -> str:
    """
    Winlink uses a CRC-style hash of the password for channel registration.
    Based on analysis of open-source gateway implementations, the value
    passed is the SHA-256 hex digest of the password, truncated to 8 chars.
    If Winlink rejects this in testing, fall back to plain password — the
    channel update API appears to do minimal auth validation compared to CMS.
    """
    return hashlib.sha256(password.encode()).hexdigest()[:8].upper()


class ChannelReporter:
    """
    Posts heartbeat channel updates to the Winlink database.

    Usage::

        reporter = ChannelReporter(config)
        asyncio.create_task(reporter.run())
    """

    def __init__(self, config: Config, event_log: EventLog | None = None) -> None:
        self.cfg = config
        self.event_log = event_log
        self.enabled: bool = True
        self.interval_secs: int = HEARTBEAT_INTERVAL
        self._stopping = False
        self._wake_event: asyncio.Event = asyncio.Event()
        self._counter_lock: threading.Lock = threading.Lock()
        self.reports_total: int = 0
        self.report_failures_total: int = 0

    def get_counters(self) -> dict[str, int]:
        """Return a thread-safe snapshot of CMS channel registration counters."""
        with self._counter_lock:
            return {
                "reports_total": int(self.reports_total),
                "report_failures_total": int(self.report_failures_total),
            }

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

    async def report_now(self) -> bool:
        """Trigger an immediate channel registration heartbeat. Returns True on HTTP 200."""
        return await self._report()

    async def run(self) -> None:
        """Send initial report then repeat every interval_secs seconds."""
        while not self._stopping:
            self._wake_event.clear()
            if self.enabled:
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

    async def _report(self) -> bool:
        gw = self.cfg.gateway
        call = gw.callsign
        # Strip SSID for BaseCallsign
        base = call.split("-")[0]

        params = {
            "Key": self.cfg.cms.api_key,
            "Callsign": call,
            "BaseCallsign": base,
            "GridSquare": gw.grid_square,
            "Frequency": str(gw.frequency_hz),
            "Mode": str(gw.baud_rate),   # API takes baud rate as plain int string: 1200, 9600, 300
            "Baud": str(gw.baud_rate),
            "Power": str(gw.power_watts),
            "Height": str(gw.antenna_height_ft),
            "Gain": str(gw.antenna_gain_db),
            "Direction": str(gw.antenna_direction),
            "Hours": "00-23",
            "ServiceCode": "PUBLIC",
            "sw_version": __version__,
            "sw_app": _APP_NAME,
        }

        url = (
            f"http://{self.cfg.cms.api_host}:{self.cfg.cms.api_port}"
            f"{_CHANNEL_PATH}?{urlencode(params)}"
        )

        with trace_operation(
            "rmsgateway.cms.channel_report",
            {
                "callsign": call,
                "frequency_hz": gw.frequency_hz,
                "api_host": self.cfg.cms.api_host,
            },
        ) as span:
            try:
                async with (
                    aiohttp.ClientSession() as session,
                    session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp,
                ):
                    body = await resp.text()
                    span.set_attribute("http.response.status_code", resp.status)
                    if resp.status == 200:
                        with self._counter_lock:
                            self.reports_total += 1
                        log.info(
                            "[Channel] Registered %s on %d Hz \u2192 %s",
                            call, gw.frequency_hz, self.cfg.cms.api_host,
                        )
                        log.debug("[Channel] Response: %s", body.strip())
                        if self.event_log is not None:
                            self.event_log.record_channel_reg(
                                call, gw.frequency_hz, self.cfg.cms.api_host,
                                http_status=resp.status, success=True,
                            )
                        return True
                    else:
                        span.set_status(
                            Status(StatusCode.ERROR, f"HTTP {resp.status}")
                        )
                        with self._counter_lock:
                            self.report_failures_total += 1
                        log.warning(
                            "[Channel] Registration returned HTTP %d: %s",
                            resp.status, body.strip(),
                        )
                        if self.event_log is not None:
                            self.event_log.record_channel_reg(
                                call, gw.frequency_hz, self.cfg.cms.api_host,
                                http_status=resp.status, success=False,
                                error=body.strip()[:120],
                            )
                        return False
            except (aiohttp.ClientError, TimeoutError) as exc:
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, str(exc)))
                with self._counter_lock:
                    self.report_failures_total += 1
                log.warning("[Channel] Registration failed (will retry in %dm): %s",
                            self.interval_secs // 60, exc)
                if self.event_log is not None:
                    self.event_log.record_channel_reg(
                        call, gw.frequency_hz, self.cfg.cms.api_host,
                        success=False, error=str(exc)[:120],
                    )
                return False
            except asyncio.CancelledError:
                raise  # Don't swallow cancellation
            except Exception as exc:
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, str(exc)))
                with self._counter_lock:
                    self.report_failures_total += 1
                log.error("[Channel] Unexpected error during registration: %s", exc, exc_info=True)
                return False
