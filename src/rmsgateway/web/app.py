"""
aiohttp-based web status dashboard.

Routes:
  GET  /                   — Live status page (HTML, auto-refreshes via SSE + fetch)
  GET  /healthz            — Liveness / readiness probe endpoint
  GET  /sessions           — JSON list of recent sessions
  GET  /frames             — JSON list of recent AX.25 frames
  GET  /gateway-events     — JSON list of recent beacon & channel registration events
  GET  /api/settings       — JSON current runtime gateway & beacon settings
  POST /api/settings       — Update runtime gateway, beacon, and channel settings
  POST /api/beacon/send    — Immediately transmit an AX.25 UI station ID frame
  POST /api/channel/report — Immediately trigger Winlink CMS channel registration
  GET  /events             — Server-Sent Events stream for live updates
  GET  /metrics            — Prometheus-compatible plain-text metrics
"""

from __future__ import annotations

import asyncio
import html as html_lib
import json
import logging
import time
from pathlib import Path
from typing import Any

from aiohttp import web

from rmsgateway import __version__
from rmsgateway.cms.channel import HEARTBEAT_INTERVAL, ChannelReporter
from rmsgateway.config import Config
from rmsgateway.event_log import EventLog
from rmsgateway.frame_log import FrameLog
from rmsgateway.kiss.client import KissClient
from rmsgateway.proxy.session import SessionStats
from rmsgateway.station_id import ID_INTERVAL, StationID
from rmsgateway.telemetry import (
    create_otel_middleware,
    format_prometheus_metrics,
    register_gateway_metrics,
)

log = logging.getLogger(__name__)

_START_TIME = time.monotonic()
_STATIC_DIR = Path(__file__).resolve().parent / "static"


class WebApp:
    """aiohttp web application for the gateway status dashboard."""

    def __init__(
        self,
        config: Config,
        stats: list[SessionStats],
        frame_log: FrameLog | None = None,
        event_log: EventLog | None = None,
        station_id: StationID | None = None,
        channel_reporter: ChannelReporter | None = None,
        kiss: KissClient | None = None,
    ) -> None:
        self.cfg = config
        self.stats = stats
        self.frame_log = frame_log
        self.event_log = event_log
        self.station_id = station_id
        self.channel_reporter = channel_reporter
        self.kiss = kiss
        self._app = web.Application(middlewares=[create_otel_middleware()])
        self._app.router.add_get("/", self._index)
        self._app.router.add_get("/health", self._healthz)
        self._app.router.add_get("/healthz", self._healthz)
        self._app.router.add_get("/sessions", self._sessions_json)
        self._app.router.add_get("/frames", self._frames_json)
        self._app.router.add_get("/gateway-events", self._gateway_events_json)
        self._app.router.add_get("/api/settings", self._get_settings)
        self._app.router.add_post("/api/settings", self._update_settings)
        self._app.router.add_post("/api/beacon/send", self._send_beacon_now)
        self._app.router.add_post("/api/channel/report", self._report_channel_now)
        self._app.router.add_get("/events", self._sse_events)
        self._app.router.add_get("/metrics", self._metrics)
        self._app.router.add_get("/static/faro-web-sdk.iife.js", self._faro_sdk_js)
        self._sse_queues: list[asyncio.Queue[Any]] = []
        register_gateway_metrics(self._metrics_snapshot)

    async def run(self) -> None:
        runner = web.AppRunner(self._app)
        await runner.setup()
        site = web.TCPSite(runner, self.cfg.web.host, self.cfg.web.port)
        await site.start()
        log.info(
            "[Web] Dashboard at http://%s:%d",
            self.cfg.web.host if self.cfg.web.host != "0.0.0.0" else "localhost",  # nosec B104
            self.cfg.web.port,
        )
        # Run until cancelled
        try:
            await asyncio.Event().wait()
        finally:
            await runner.cleanup()

    # ── Handlers ─────────────────────────────────────────────────────────

    async def _healthz(self, request: web.Request) -> web.Response:
        """Kubernetes liveness and readiness probe endpoint."""
        return web.json_response({"status": "ok", "version": __version__})

    async def _faro_sdk_js(self, request: web.Request) -> web.Response:
        """Serve the locally vendored @grafana/faro-web-sdk bundle."""
        sdk_path = _STATIC_DIR / "faro-web-sdk.iife.js"
        return web.Response(
            content_type="application/javascript",
            text=sdk_path.read_text(encoding="utf-8"),
        )

    def _settings_dict(self) -> dict[str, Any]:
        """Build the current runtime settings snapshot."""
        beacon_enabled = (
            self.station_id.enabled if self.station_id is not None else True
        )
        beacon_interval_secs = (
            self.station_id.interval_secs
            if self.station_id is not None
            else ID_INTERVAL
        )
        beacon_on_session_end = (
            self.station_id.beacon_on_session_end
            if self.station_id is not None
            else True
        )
        beacon_message = (
            self.station_id.message
            if self.station_id is not None
            else f"{self.cfg.gateway.callsign.upper()} Winlink RMS Gateway"
        )
        channel_report_enabled = (
            self.channel_reporter.enabled
            if self.channel_reporter is not None
            else True
        )
        channel_report_interval_secs = (
            self.channel_reporter.interval_secs
            if self.channel_reporter is not None
            else HEARTBEAT_INTERVAL
        )
        return {
            "beacon_enabled": beacon_enabled,
            "beacon_interval_secs": beacon_interval_secs,
            "beacon_on_session_end": beacon_on_session_end,
            "beacon_message": beacon_message,
            "channel_report_enabled": channel_report_enabled,
            "channel_report_interval_secs": channel_report_interval_secs,
            "frequency_hz": self.cfg.gateway.frequency_hz,
            "grid_square": self.cfg.gateway.grid_square,
            "power_watts": self.cfg.gateway.power_watts,
            "baud_rate": self.cfg.gateway.baud_rate,
        }

    async def _get_settings(self, request: web.Request) -> web.Response:
        """Return current runtime settings as JSON."""
        return web.json_response(self._settings_dict())

    async def _update_settings(self, request: web.Request) -> web.Response:
        """Validate and apply runtime gateway, beacon, and channel settings."""
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON payload"}, status=400)

        if not isinstance(payload, dict):
            return web.json_response(
                {"error": "JSON body must be an object"}, status=400
            )

        # Validate fields before mutating state
        beacon_enabled: bool | None = None
        if "beacon_enabled" in payload:
            if not isinstance(payload["beacon_enabled"], bool):
                return web.json_response(
                    {"error": "beacon_enabled must be a boolean"}, status=400
                )
            beacon_enabled = payload["beacon_enabled"]

        beacon_on_session_end: bool | None = None
        if "beacon_on_session_end" in payload:
            if not isinstance(payload["beacon_on_session_end"], bool):
                return web.json_response(
                    {"error": "beacon_on_session_end must be a boolean"}, status=400
                )
            beacon_on_session_end = payload["beacon_on_session_end"]

        beacon_interval_secs: int | None = None
        if "beacon_interval_secs" in payload:
            val = payload["beacon_interval_secs"]
            if isinstance(val, bool) or not isinstance(val, int):
                return web.json_response(
                    {"error": "beacon_interval_secs must be an integer"}, status=400
                )
            if not (30 <= val <= 3600):
                return web.json_response(
                    {"error": "beacon_interval_secs must be between 30 and 3600"},
                    status=400,
                )
            beacon_interval_secs = val

        beacon_message: str | None = None
        if "beacon_message" in payload:
            val_msg = payload["beacon_message"]
            if not isinstance(val_msg, str) or not (1 <= len(val_msg.strip()) <= 80):
                return web.json_response(
                    {"error": "beacon_message must be 1 to 80 characters"}, status=400
                )
            beacon_message = val_msg.strip()

        channel_report_enabled: bool | None = None
        if "channel_report_enabled" in payload:
            if not isinstance(payload["channel_report_enabled"], bool):
                return web.json_response(
                    {"error": "channel_report_enabled must be a boolean"}, status=400
                )
            channel_report_enabled = payload["channel_report_enabled"]

        channel_report_interval_secs: int | None = None
        if "channel_report_interval_secs" in payload:
            val_ch = payload["channel_report_interval_secs"]
            if isinstance(val_ch, bool) or not isinstance(val_ch, int):
                return web.json_response(
                    {"error": "channel_report_interval_secs must be an integer"},
                    status=400,
                )
            if not (300 <= val_ch <= 7200):
                return web.json_response(
                    {
                        "error": (
                            "channel_report_interval_secs must be between 300 and 7200"
                        )
                    },
                    status=400,
                )
            channel_report_interval_secs = val_ch

        frequency_hz: int | None = None
        if "frequency_hz" in payload:
            val_freq = payload["frequency_hz"]
            if isinstance(val_freq, bool) or not isinstance(val_freq, int):
                return web.json_response(
                    {"error": "frequency_hz must be an integer"}, status=400
                )
            if not (1_800_000 <= val_freq <= 1_300_000_000):
                return web.json_response(
                    {
                        "error": (
                            "frequency_hz must be between 1800000 and 1300000000"
                        )
                    },
                    status=400,
                )
            frequency_hz = val_freq

        grid_square: str | None = None
        if "grid_square" in payload:
            val_grid = payload["grid_square"]
            if (
                not isinstance(val_grid, str)
                or not (4 <= len(val_grid.strip()) <= 6)
                or not val_grid.strip().isalnum()
            ):
                return web.json_response(
                    {
                        "error": (
                            "grid_square must be a 4 to 6 character alphanumeric locator"
                        )
                    },
                    status=400,
                )
            grid_square = val_grid.strip().upper()

        power_watts: int | None = None
        if "power_watts" in payload:
            val_pwr = payload["power_watts"]
            if isinstance(val_pwr, bool) or not isinstance(val_pwr, int):
                return web.json_response(
                    {"error": "power_watts must be an integer"}, status=400
                )
            if not (1 <= val_pwr <= 1500):
                return web.json_response(
                    {"error": "power_watts must be between 1 and 1500"}, status=400
                )
            power_watts = val_pwr

        # Apply validated mutations
        if self.station_id is not None and any(
            x is not None
            for x in (
                beacon_enabled,
                beacon_interval_secs,
                beacon_on_session_end,
                beacon_message,
            )
        ):
            self.station_id.update_settings(
                enabled=beacon_enabled,
                interval_secs=beacon_interval_secs,
                beacon_on_session_end=beacon_on_session_end,
                message=beacon_message,
            )

        if self.channel_reporter is not None and any(
            x is not None
            for x in (channel_report_enabled, channel_report_interval_secs)
        ):
            self.channel_reporter.update_settings(
                enabled=channel_report_enabled,
                interval_secs=channel_report_interval_secs,
            )

        if frequency_hz is not None:
            self.cfg.gateway.frequency_hz = frequency_hz
        if grid_square is not None:
            self.cfg.gateway.grid_square = grid_square
        if power_watts is not None:
            self.cfg.gateway.power_watts = power_watts

        return web.json_response({"status": "ok", "settings": self._settings_dict()})

    async def _send_beacon_now(self, request: web.Request) -> web.Response:
        """Immediately transmit an AX.25 UI station ID frame on RF."""
        if self.station_id is None:
            return web.json_response(
                {"status": "error", "error": "StationID service not attached"},
                status=503,
            )
        ok = await self.station_id.identify_now(trigger="manual", force=True)
        return web.json_response(
            {"status": "ok" if ok else "error", "transmitted": ok},
            status=200 if ok else 500,
        )

    async def _report_channel_now(self, request: web.Request) -> web.Response:
        """Immediately trigger a Winlink CMS channel registration report."""
        if self.channel_reporter is None:
            return web.json_response(
                {"status": "error", "error": "ChannelReporter service not attached"},
                status=503,
            )
        ok = await self.channel_reporter.report_now()
        if not ok:
            return web.json_response(
                {
                    "status": "error",
                    "reported": False,
                    "error": "Channel registration report failed",
                },
                status=500,
            )
        return web.json_response({"status": "ok", "reported": True})

    async def _index(self, request: web.Request) -> web.Response:
        active = [s for s in self.stats if s.status == "active"]
        recent = sorted(
            [s for s in self.stats if s.status != "active"],
            key=lambda s: s.ended_at or 0,
            reverse=True,
        )[:20]
        uptime = int(time.monotonic() - _START_TIME)
        hours, rem = divmod(uptime, 3600)
        mins, secs = divmod(rem, 60)
        uptime_str = f"{hours}h {mins}m {secs}s"
        settings = self._settings_dict()

        html = _render_dashboard(
            callsign=self.cfg.gateway.callsign,
            frequency_hz=self.cfg.gateway.frequency_hz,
            grid_square=self.cfg.gateway.grid_square,
            version=__version__,
            uptime=uptime_str,
            active_sessions=active,
            recent_sessions=recent,
            frame_count=len(self.frame_log) if self.frame_log is not None else 0,
            event_count=len(self.event_log) if self.event_log is not None else 0,
            beacon_enabled=settings["beacon_enabled"],
            beacon_interval_secs=settings["beacon_interval_secs"],
            beacon_on_session_end=settings["beacon_on_session_end"],
            beacon_message=settings["beacon_message"],
            channel_report_enabled=settings["channel_report_enabled"],
            channel_report_interval_secs=settings["channel_report_interval_secs"],
            power_watts=settings["power_watts"],
        )
        return web.Response(content_type="text/html", text=html)

    async def _sessions_json(self, request: web.Request) -> web.Response:
        data = [
            {
                "callsign": s.remote_callsign,
                "status": s.status,
                "started_at": s.started_at,
                "ended_at": s.ended_at,
                "duration_secs": round(s.duration_secs, 1),
                "bytes_rf_to_cms": s.bytes_rf_to_cms,
                "bytes_cms_to_rf": s.bytes_cms_to_rf,
            }
            for s in reversed(self.stats[-50:])
        ]
        return web.Response(
            content_type="application/json",
            text=json.dumps(data, indent=2),
        )

    async def _frames_json(self, request: web.Request) -> web.Response:
        """Return up to 50 recent raw frames as JSON (newest first)."""
        limit = min(int(request.rel_url.query.get("limit", 50)), 200)
        frames = self.frame_log.to_list(limit) if self.frame_log is not None else []
        return web.Response(
            content_type="application/json",
            text=json.dumps(frames),
        )

    async def _gateway_events_json(self, request: web.Request) -> web.Response:
        """Return up to 50 recent gateway events (beacons + API calls) as JSON."""
        limit = min(int(request.rel_url.query.get("limit", 50)), 100)
        events = self.event_log.to_list(limit) if self.event_log is not None else []
        return web.Response(
            content_type="application/json",
            text=json.dumps(events),
        )

    async def _sse_events(self, request: web.Request) -> web.StreamResponse:
        """Server-Sent Events stream — pushes session stats every 5 seconds."""
        response = web.StreamResponse(
            headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"}
        )
        await response.prepare(request)
        q: asyncio.Queue[Any] = asyncio.Queue()
        self._sse_queues.append(q)
        try:
            while True:
                active_count = sum(1 for s in self.stats if s.status == "active")
                settings = self._settings_dict()
                payload = json.dumps(
                    {
                        "active_sessions": active_count,
                        "beacon_enabled": settings["beacon_enabled"],
                        "beacon_interval_secs": settings["beacon_interval_secs"],
                    }
                )
                await response.write(f"data: {payload}\n\n".encode())
                await asyncio.sleep(5)
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        finally:
            self._sse_queues.remove(q)
        return response

    def _metrics_snapshot(self) -> dict[str, int]:
        """Return an immutable, stateless point-in-time gateway metric snapshot."""
        stats_snapshot = tuple(self.stats)
        active_sessions = 0
        bytes_rf_to_cms = 0
        bytes_cms_to_rf = 0
        for s in stats_snapshot:
            is_active, rf_bytes, cms_bytes = s.snapshot_counters()
            if is_active:
                active_sessions += 1
            bytes_rf_to_cms += rf_bytes
            bytes_cms_to_rf += cms_bytes

        kiss_connected = 0
        kiss_counters: dict[str, int] = {}
        if self.kiss is not None:
            kiss_counters = self.kiss.get_counters()
            kiss_connected = int(bool(self.kiss.is_connected))

        beacons_tx_total = 0
        if self.station_id is not None:
            beacons_tx_total = self.station_id.get_counters()["beacons_tx_total"]

        channel_reports_total = 0
        channel_report_failures_total = 0
        if self.channel_reporter is not None:
            ch_counters = self.channel_reporter.get_counters()
            channel_reports_total = ch_counters["reports_total"]
            channel_report_failures_total = ch_counters["report_failures_total"]

        return {
            "up": 1,
            "uptime_seconds": int(time.monotonic() - _START_TIME),
            "kiss_connected": kiss_connected,
            "active_sessions": active_sessions,
            "total_sessions": len(stats_snapshot),
            "bytes_rf_to_cms": bytes_rf_to_cms,
            "bytes_cms_to_rf": bytes_cms_to_rf,
            "frames_rx_total": kiss_counters.get("frames_rx_total", 0),
            "frames_tx_total": kiss_counters.get("frames_tx_total", 0),
            "beacons_tx_total": beacons_tx_total,
            "channel_reports_total": channel_reports_total,
            "channel_report_failures_total": channel_report_failures_total,
        }

    async def _metrics(self, request: web.Request) -> web.Response:
        snap = self._metrics_snapshot()
        return web.Response(
            content_type="text/plain",
            text=format_prometheus_metrics(snap),
        )


# ── HTML renderer ─────────────────────────────────────────────────────────────

def _fmt_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 ** 2:
        return f"{n/1024:.1f} KB"
    return f"{n/1024**2:.1f} MB"


def _session_row(s: SessionStats, active: bool = False) -> str:
    badge = (
        '<span class="badge badge-active">ACTIVE</span>' if active
        else '<span class="badge badge-closed">CLOSED</span>'
    )
    dur = f"{s.duration_secs:.0f}s"
    rf_b = _fmt_bytes(s.bytes_rf_to_cms)
    cms_b = _fmt_bytes(s.bytes_cms_to_rf)
    return (
        f"<tr>"
        f"<td class='call'>{s.remote_callsign}</td>"
        f"<td>{badge}</td>"
        f"<td>{dur}</td>"
        f"<td>{rf_b} ↑</td>"
        f"<td>{cms_b} ↓</td>"
        f"</tr>"
    )


def _render_dashboard(
    *,
    callsign: str,
    frequency_hz: int,
    grid_square: str,
    version: str,
    uptime: str,
    active_sessions: list[SessionStats],
    recent_sessions: list[SessionStats],
    frame_count: int = 0,
    event_count: int = 0,
    beacon_enabled: bool = True,
    beacon_interval_secs: int = ID_INTERVAL,
    beacon_on_session_end: bool = True,
    beacon_message: str = "",
    channel_report_enabled: bool = True,
    channel_report_interval_secs: int = HEARTBEAT_INTERVAL,
    power_watts: int = 10,
) -> str:
    freq_mhz = frequency_hz / 1_000_000
    active_rows = "".join(_session_row(s, active=True) for s in active_sessions)
    recent_rows = "".join(_session_row(s, active=False) for s in recent_sessions)
    active_count = len(active_sessions)

    no_active = (
        "<tr><td colspan='5' class='empty'>No active sessions</td></tr>"
        if not active_sessions else ""
    )
    no_recent = (
        "<tr><td colspan='5' class='empty'>No recent sessions</td></tr>"
        if not recent_sessions else ""
    )

    beacon_checked = "checked" if beacon_enabled else ""
    beacon_session_checked = "checked" if beacon_on_session_end else ""
    channel_checked = "checked" if channel_report_enabled else ""
    beacon_mins = max(1, round(beacon_interval_secs / 60))
    channel_mins = max(5, round(channel_report_interval_secs / 60))
    beacon_msg_val = html_lib.escape(
        beacon_message or f"{callsign.upper()} Winlink RMS Gateway"
    )
    grid_escaped = html_lib.escape(grid_square)
    call_escaped = html_lib.escape(callsign)
    pill_cls = "badge-sabm" if beacon_enabled else "badge-dm"
    pill_text = f"ON · {beacon_mins}m" if beacon_enabled else "STOPPED"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{call_escaped} — Winlink RMS Gateway</title>
  <meta name="description" content="Status dashboard for {call_escaped} Winlink RMS packet gateway">
  <!-- Grafana Faro RUM Instrumentation (@grafana/faro-web-sdk) -->
  <script src="/static/faro-web-sdk.iife.js" data-package="@grafana/faro-web-sdk" crossorigin="anonymous"></script>
  <script>
    (function () {{
      if (window.GrafanaFaroWebSdk) {{
        window.GrafanaFaroWebSdk.initializeFaro({{
          url: 'https://faro.microk8s.internal/collect',
          app: {{
            name: 'rmsgateway-next-ui',
            version: '{version}',
            environment: 'production'
          }}
        }});
      }}
    }})();
  </script>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link href="https://fonts.googleapis.com/css2?"
        "family=Inter:wght@300;400;500;600;700"
        "&family=JetBrains+Mono:wght@400;600&display=swap" rel="stylesheet">
  <style>
    :root {{
      --bg: #0d1117;
      --surface: #161b22;
      --surface2: #21262d;
      --border: #30363d;
      --text: #e6edf3;
      --muted: #8b949e;
      --accent: #58a6ff;
      --green: #3fb950;
      --red: #f85149;
      --amber: #d29922;
      --radius: 10px;
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      background: var(--bg);
      color: var(--text);
      font-family: 'Inter', system-ui, sans-serif;
      font-size: 14px;
      min-height: 100vh;
    }}
    header {{
      background: var(--surface);
      border-bottom: 1px solid var(--border);
      padding: 20px 32px;
      display: flex;
      align-items: center;
      gap: 16px;
      flex-wrap: wrap;
    }}
    .logo {{
      width: 40px; height: 40px;
      background: linear-gradient(135deg, #58a6ff, #1f6feb);
      border-radius: 10px;
      display: flex; align-items: center; justify-content: center;
      font-size: 20px;
    }}
    header h1 {{
      font-size: 20px; font-weight: 600;
      color: var(--text);
    }}
    header p {{ color: var(--muted); font-size: 13px; margin-top: 2px; }}
    .header-controls {{
      margin-left: auto;
      display: flex;
      align-items: center;
      gap: 12px;
    }}
    .beacon-toggle {{
      display: inline-flex;
      align-items: center;
      gap: 8px;
      background: var(--surface2);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 7px 12px;
      cursor: pointer;
      user-select: none;
      font-size: 13px;
      font-weight: 500;
      transition: border-color 0.2s, background 0.2s;
    }}
    .beacon-toggle:hover {{
      border-color: var(--accent);
    }}
    .beacon-toggle input[type="checkbox"] {{
      width: 16px;
      height: 16px;
      accent-color: var(--green);
      cursor: pointer;
    }}
    .btn-control-panel {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      background: var(--surface2);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 8px 14px;
      font-family: inherit;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
      transition: border-color 0.2s, background 0.2s;
    }}
    .btn-control-panel:hover {{
      border-color: var(--accent);
      background: rgba(88, 166, 255, 0.12);
    }}
    .status-dot {{
      width: 10px; height: 10px; border-radius: 50%;
      background: var(--green);
      box-shadow: 0 0 8px var(--green);
      animation: pulse 2s infinite;
    }}
    @keyframes pulse {{
      0%, 100% {{ opacity: 1; }} 50% {{ opacity: 0.4; }}
    }}
    main {{
      max-width: 1100px;
      margin: 0 auto;
      padding: 28px 32px;
    }}
    .stat-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
      gap: 16px;
      margin-bottom: 28px;
    }}
    .stat-card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 20px;
    }}
    .stat-card .label {{
      font-size: 11px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.08em;
      color: var(--muted);
      margin-bottom: 8px;
    }}
    .stat-card .value {{
      font-size: 26px;
      font-weight: 700;
      font-family: 'JetBrains Mono', monospace;
      color: var(--accent);
    }}
    .stat-card .sub {{
      font-size: 12px;
      color: var(--muted);
      margin-top: 4px;
    }}
    section {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      margin-bottom: 20px;
      overflow: hidden;
    }}
    section h2 {{
      padding: 16px 20px;
      font-size: 13px;
      font-weight: 600;
      color: var(--muted);
      text-transform: uppercase;
      letter-spacing: 0.06em;
      border-bottom: 1px solid var(--border);
      display: flex;
      align-items: center;
      gap: 8px;
    }}
    .count-badge {{
      background: var(--surface2);
      color: var(--accent);
      border-radius: 12px;
      padding: 2px 8px;
      font-size: 12px;
      font-weight: 600;
    }}
    table {{
      width: 100%;
      border-collapse: collapse;
    }}
    th {{
      padding: 10px 20px;
      text-align: left;
      font-size: 11px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      color: var(--muted);
      background: var(--surface2);
      border-bottom: 1px solid var(--border);
    }}
    td {{
      padding: 12px 20px;
      border-bottom: 1px solid var(--border);
      vertical-align: middle;
    }}
    tr:last-child td {{ border-bottom: none; }}
    tr:hover td {{ background: var(--surface2); }}
    .call {{
      font-family: 'JetBrains Mono', monospace;
      font-weight: 600;
      color: var(--accent);
      font-size: 15px;
    }}
    .badge {{
      display: inline-block;
      padding: 3px 8px;
      border-radius: 6px;
      font-size: 11px;
      font-weight: 600;
    }}
    .badge-active {{
      background: rgba(63,185,80,0.15);
      color: var(--green);
      border: 1px solid rgba(63,185,80,0.3);
    }}
    .badge-closed {{
      background: var(--surface2);
      color: var(--muted);
      border: 1px solid var(--border);
    }}
    .empty {{
      text-align: center;
      color: var(--muted);
      padding: 32px;
      font-style: italic;
    }}
    footer {{
      text-align: center;
      color: var(--muted);
      font-size: 12px;
      padding: 24px;
    }}
    #active-count {{ transition: color 0.3s; }}

    /* Control Panel Modal Dialog */
    dialog#control-panel-modal {{
      margin: auto;
      width: min(600px, calc(100vw - 32px));
      max-height: calc(100vh - 48px);
      background: var(--surface);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 12px;
      box-shadow: 0 20px 50px rgba(0, 0, 0, 0.65);
      padding: 0;
    }}
    dialog:modal {{
      overscroll-behavior: contain;
    }}
    dialog::backdrop {{
      overflow: hidden;
      overscroll-behavior: contain;
      background: rgba(1, 4, 9, 0.75);
      backdrop-filter: blur(3px);
    }}
    .modal-header {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 18px 24px;
      border-bottom: 1px solid var(--border);
      background: var(--surface2);
    }}
    .modal-header h2 {{
      font-size: 16px;
      font-weight: 600;
      color: var(--text);
    }}
    .modal-close-btn {{
      background: transparent;
      border: 1px solid transparent;
      color: var(--muted);
      font-size: 18px;
      width: 32px;
      height: 32px;
      border-radius: 6px;
      cursor: pointer;
    }}
    .modal-close-btn:hover {{
      color: var(--text);
      background: var(--surface);
      border-color: var(--border);
    }}
    .modal-body {{
      padding: 20px 24px;
      overflow-y: auto;
      max-height: calc(100vh - 180px);
      display: flex;
      flex-direction: column;
      gap: 20px;
    }}
    .cp-group {{
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 16px;
      background: rgba(13, 17, 23, 0.45);
      display: flex;
      flex-direction: column;
      gap: 12px;
    }}
    .cp-group-title {{
      font-size: 12px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      color: var(--accent);
      display: flex;
      align-items: center;
      justify-content: space-between;
    }}
    .cp-row {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
    }}
    .cp-check-label {{
      display: inline-flex;
      align-items: center;
      gap: 8px;
      cursor: pointer;
      font-size: 13px;
    }}
    .cp-check-label input[type="checkbox"] {{
      width: 16px;
      height: 16px;
      accent-color: var(--accent);
    }}
    .cp-field {{
      display: flex;
      flex-direction: column;
      gap: 6px;
      flex: 1;
      min-width: 150px;
    }}
    .cp-field label {{
      font-size: 12px;
      color: var(--muted);
      font-weight: 500;
    }}
    .cp-input {{
      background: var(--bg);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 8px 10px;
      font-family: 'JetBrains Mono', monospace;
      font-size: 13px;
    }}
    .cp-input:focus {{
      outline: none;
      border-color: var(--accent);
    }}
    .cp-presets {{
      display: flex;
      gap: 6px;
      flex-wrap: wrap;
    }}
    .cp-preset-btn {{
      background: var(--surface2);
      color: var(--muted);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 4px 8px;
      font-size: 11px;
      font-family: 'JetBrains Mono', monospace;
      cursor: pointer;
    }}
    .cp-preset-btn:hover {{
      color: var(--text);
      border-color: var(--accent);
    }}
    .cp-action-btn {{
      background: rgba(88, 166, 255, 0.14);
      color: var(--accent);
      border: 1px solid rgba(88, 166, 255, 0.35);
      border-radius: 6px;
      padding: 6px 12px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
    }}
    .cp-action-btn:hover {{
      background: rgba(88, 166, 255, 0.24);
    }}
    .cp-feedback {{
      display: none;
      padding: 10px 12px;
      border-radius: 6px;
      font-size: 12px;
      font-weight: 500;
    }}
    .cp-feedback.ok {{
      display: block;
      background: rgba(63, 185, 80, 0.15);
      color: var(--green);
      border: 1px solid rgba(63, 185, 80, 0.35);
    }}
    .cp-feedback.error {{
      display: block;
      background: rgba(248, 81, 73, 0.15);
      color: var(--red);
      border: 1px solid rgba(248, 81, 73, 0.35);
    }}
    .modal-footer {{
      display: flex;
      justify-content: flex-end;
      gap: 10px;
      padding: 16px 24px;
      border-top: 1px solid var(--border);
      background: var(--surface2);
    }}
    .btn-secondary {{
      background: var(--surface);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 8px 16px;
      font-size: 13px;
      font-weight: 500;
      cursor: pointer;
    }}
    .btn-primary {{
      background: #238636;
      color: #ffffff;
      border: 1px solid rgba(240, 246, 252, 0.1);
      border-radius: 6px;
      padding: 8px 16px;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
    }}
    .btn-primary:hover {{ background: #2ea043; }}
  </style>
</head>
<body>
  <header>
    <div class="logo">📡</div>
    <div>
      <h1>{call_escaped} — Winlink RMS Gateway</h1>
      <p id="header-sub">{freq_mhz:.4f} MHz · 1200 baud Packet · {grid_escaped}</p>
    </div>
    <div class="header-controls">
      <label class="beacon-toggle" for="beacon-enabled-toggle" title="Check or uncheck to start or stop RF station ID beacons">
        <input type="checkbox" id="beacon-enabled-toggle" {beacon_checked}>
        <span>RF Beacons</span>
        <span id="beacon-status-pill" class="badge {pill_cls}">{pill_text}</span>
      </label>
      <button type="button" id="open-control-panel-btn" class="btn-control-panel" aria-haspopup="dialog" aria-controls="control-panel-modal">
        ⚙️ Control Panel
      </button>
      <div class="status-dot" title="Gateway online"></div>
    </div>
  </header>

  <main>
    <div class="stat-grid">
      <div class="stat-card">
        <div class="label">Active Sessions</div>
        <div class="value" id="active-count">{active_count}</div>
        <div class="sub">concurrent connections</div>
      </div>
      <div class="stat-card">
        <div class="label">Frequency</div>
        <div class="value" id="stat-freq-mhz">{freq_mhz:.3f}</div>
        <div class="sub">MHz · PKT1200</div>
      </div>
      <div class="stat-card">
        <div class="label">Grid Square</div>
        <div class="value" id="stat-grid-square">{grid_escaped}</div>
        <div class="sub">Maidenhead locator</div>
      </div>
      <div class="stat-card">
        <div class="label">Uptime</div>
        <div class="value" style="font-size:18px">{uptime}</div>
        <div class="sub">rmsgateway-next v{version}</div>
      </div>
    </div>

    <section>
      <h2>🔗 Active Sessions <span class="count-badge" id="active-badge">{active_count}</span></h2>
      <table>
        <thead>
          <tr>
            <th>Callsign</th><th>Status</th><th>Duration</th>
            <th>RF → CMS</th><th>CMS → RF</th>
          </tr>
        </thead>
        <tbody id="active-tbody">
          {active_rows}{no_active}
        </tbody>
      </table>
    </section>

    <section>
      <h2>📋 Recent Sessions</h2>
      <table>
        <thead>
          <tr>
            <th>Callsign</th><th>Status</th><th>Duration</th>
            <th>RF → CMS</th><th>CMS → RF</th>
          </tr>
        </thead>
        <tbody id="recent-tbody">
          {recent_rows}{no_recent}
        </tbody>
      </table>
    </section>

    <section id="gw-events-section">
      <h2>
        🛰 Gateway Events
        <span class="count-badge" id="gw-events-badge">{event_count}</span>
        <span id="gw-events-updated" style="margin-left:auto;font-size:11px;font-weight:400;color:var(--muted);letter-spacing:0"></span>
      </h2>
      <div style="overflow-x:auto">
        <table id="gw-events-table">
          <thead>
            <tr>
              <th>Time</th>
              <th>Type</th>
              <th>Status</th>
              <th>Description</th>
              <th>Detail</th>
            </tr>
          </thead>
          <tbody id="gw-events-tbody">
            <tr><td colspan='5' class='empty'>No events yet…</td></tr>
          </tbody>
        </table>
      </div>
    </section>

    <section id="frame-log-section">
      <h2>
        📻 Frame Log
        <span class="count-badge" id="frame-count-badge">{frame_count}</span>
        <span id="frame-updated" style="margin-left:auto;font-size:11px;font-weight:400;color:var(--muted);font-transform:none;letter-spacing:0"></span>
      </h2>
      <div style="overflow-x:auto">
        <table id="frame-table">
          <thead>
            <tr>
              <th>Time</th>
              <th>From</th>
              <th>To</th>
              <th>Type</th>
              <th>Len</th>
              <th>Info (hex)</th>
            </tr>
          </thead>
          <tbody id="frame-tbody">
            <tr><td colspan='6' class='empty'>Waiting for frames…</td></tr>
          </tbody>
        </table>
      </div>
    </section>
  </main>

  <dialog id="control-panel-modal" closedby="any" aria-labelledby="control-panel-title">
    <form id="control-panel-form" method="dialog">
      <div class="modal-header">
        <h2 id="control-panel-title">⚙️ Gateway Control Panel</h2>
        <button type="button" id="close-control-panel-btn" class="modal-close-btn" aria-label="Close control panel">✕</button>
      </div>
      <div class="modal-body">
        <div id="cp-feedback" class="cp-feedback" role="status" aria-live="polite"></div>

        <div class="cp-group">
          <div class="cp-group-title">
            <span>📡 RF Station ID Beacons (FCC §97.119)</span>
            <button type="button" id="transmit-beacon-now-btn" class="cp-action-btn">Transmit Beacon Now</button>
          </div>
          <div class="cp-row">
            <label class="cp-check-label" for="cp-beacon-enabled">
              <input type="checkbox" id="cp-beacon-enabled" {beacon_checked}>
              <span>Enable periodic RF station ID beacons</span>
            </label>
          </div>
          <div class="cp-row">
            <label class="cp-check-label" for="cp-beacon-session-end">
              <input type="checkbox" id="cp-beacon-session-end" {beacon_session_checked}>
              <span>Transmit ID beacon at the end of each client session</span>
            </label>
          </div>
          <div class="cp-row">
            <div class="cp-field">
              <label for="cp-beacon-interval-mins">Beacon Interval (minutes, 1–60)</label>
              <input type="number" id="cp-beacon-interval-mins" class="cp-input" min="1" max="60" step="1" value="{beacon_mins}" required>
            </div>
            <div class="cp-field">
              <label>Quick Presets</label>
              <div class="cp-presets">
                <button type="button" class="cp-preset-btn" data-beacon-mins="5">5m</button>
                <button type="button" class="cp-preset-btn" data-beacon-mins="9">9m (FCC)</button>
                <button type="button" class="cp-preset-btn" data-beacon-mins="15">15m</button>
                <button type="button" class="cp-preset-btn" data-beacon-mins="30">30m</button>
              </div>
            </div>
          </div>
          <div class="cp-field">
            <label for="cp-beacon-message">AX.25 UI Beacon Text (max 80 chars)</label>
            <input type="text" id="cp-beacon-message" class="cp-input" maxlength="80" value="{beacon_msg_val}" required>
          </div>
        </div>

        <div class="cp-group">
          <div class="cp-group-title">
            <span>🌐 Winlink CMS Channel Registration</span>
            <button type="button" id="report-channel-now-btn" class="cp-action-btn">Report Channel Now</button>
          </div>
          <div class="cp-row">
            <label class="cp-check-label" for="cp-channel-enabled">
              <input type="checkbox" id="cp-channel-enabled" {channel_checked}>
              <span>Enable periodic Winlink public directory heartbeat</span>
            </label>
          </div>
          <div class="cp-field">
            <label for="cp-channel-interval-mins">Heartbeat Interval (minutes, 5–120)</label>
            <input type="number" id="cp-channel-interval-mins" class="cp-input" min="5" max="120" step="1" value="{channel_mins}" required>
          </div>
        </div>

        <div class="cp-group">
          <div class="cp-group-title">
            <span>📻 Station &amp; RF Parameters</span>
          </div>
          <div class="cp-row">
            <div class="cp-field">
              <label for="cp-frequency-mhz">Frequency (MHz)</label>
              <input type="number" id="cp-frequency-mhz" class="cp-input" min="1.8" max="1300" step="0.0001" value="{freq_mhz:.4f}" required>
            </div>
            <div class="cp-field">
              <label for="cp-grid-square">Grid Square</label>
              <input type="text" id="cp-grid-square" class="cp-input" minlength="4" maxlength="6" value="{grid_escaped}" required>
            </div>
            <div class="cp-field">
              <label for="cp-power-watts">TX Power (W)</label>
              <input type="number" id="cp-power-watts" class="cp-input" min="1" max="1500" step="1" value="{power_watts}" required>
            </div>
          </div>
        </div>
      </div>
      <div class="modal-footer">
        <button type="button" id="cancel-control-panel-btn" class="btn-secondary">Cancel</button>
        <button type="submit" id="save-control-panel-btn" class="btn-primary">Save Changes</button>
      </div>
    </form>
  </dialog>

  <footer>
    <a href="/metrics" style="color: var(--muted);">/metrics</a> ·
    <a href="/sessions" style="color: var(--muted);">/sessions (JSON)</a> ·
    <a href="/frames" style="color: var(--muted);">/frames (JSON)</a> ·
    <a href="/api/settings" style="color: var(--muted);">/api/settings (JSON)</a> ·
    rmsgateway-next v{version}
  </footer>

  <script>
    // ── Frame type badge colours ──────────────────────────────────────────────
    const FRAME_COLOURS = {{
      SABM:  'badge-sabm',
      SABME: 'badge-sabm',
      UA:    'badge-ua',
      DISC:  'badge-disc',
      DM:    'badge-dm',
      I:     'badge-i',
      RR:    'badge-rr',
      RNR:   'badge-rr',
      REJ:   'badge-rr',
      UI:    'badge-ui',
    }};

    function fmtBadge(ft) {{
      const cls = FRAME_COLOURS[ft] || 'badge-unknown';
      return `<span class="badge ${{cls}}">${{ft}}</span>`;
    }}

    function fmtHex(h) {{
      if (!h) return '<span style="color:var(--muted)">—</span>';
      return `<span class="hex">${{h}}</span>`;
    }}

    function fmtBytes(n) {{
      if (n < 1024) return `${{n}} B`;
      if (n < 1024 * 1024) return `${{(n / 1024).toFixed(1)}} KB`;
      return `${{(n / (1024 * 1024)).toFixed(1)}} MB`;
    }}

    async function fetchWithTimeout(url, options = {{}}, timeoutMs = 8000) {{
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), timeoutMs);
      try {{
        return await fetch(url, {{ ...options, signal: controller.signal }});
      }} finally {{
        clearTimeout(timer);
      }}
    }}

    // ── Header Beacon Checkbox & Control Panel Modal ──────────────────────────
    const headerBeaconToggle = document.getElementById('beacon-enabled-toggle');
    const beaconStatusPill = document.getElementById('beacon-status-pill');
    const modal = document.getElementById('control-panel-modal');
    const openBtn = document.getElementById('open-control-panel-btn');
    const closeBtn = document.getElementById('close-control-panel-btn');
    const cancelBtn = document.getElementById('cancel-control-panel-btn');
    const form = document.getElementById('control-panel-form');
    const feedback = document.getElementById('cp-feedback');

    const cpBeaconEnabled = document.getElementById('cp-beacon-enabled');
    const cpBeaconSessionEnd = document.getElementById('cp-beacon-session-end');
    const cpBeaconIntervalMins = document.getElementById('cp-beacon-interval-mins');
    const cpBeaconMessage = document.getElementById('cp-beacon-message');
    const cpChannelEnabled = document.getElementById('cp-channel-enabled');
    const cpChannelIntervalMins = document.getElementById('cp-channel-interval-mins');
    const cpFrequencyMhz = document.getElementById('cp-frequency-mhz');
    const cpGridSquare = document.getElementById('cp-grid-square');
    const cpPowerWatts = document.getElementById('cp-power-watts');

    function showFeedback(msg, isError = false) {{
      feedback.textContent = msg;
      feedback.className = `cp-feedback ${{isError ? 'error' : 'ok'}}`;
    }}

    function clearFeedback() {{
      feedback.textContent = '';
      feedback.className = 'cp-feedback';
    }}

    function applySettingsToUI(s) {{
      const enabled = Boolean(s.beacon_enabled);
      const mins = Math.max(1, Math.round((s.beacon_interval_secs || 540) / 60));
      headerBeaconToggle.checked = enabled;
      cpBeaconEnabled.checked = enabled;
      beaconStatusPill.className = `badge ${{enabled ? 'badge-sabm' : 'badge-dm'}}`;
      beaconStatusPill.textContent = enabled ? `ON · ${{mins}}m` : 'STOPPED';

      if (typeof s.beacon_on_session_end === 'boolean') {{
        cpBeaconSessionEnd.checked = s.beacon_on_session_end;
      }}
      if (s.beacon_interval_secs) {{
        cpBeaconIntervalMins.value = mins;
      }}
      if (s.beacon_message) {{
        cpBeaconMessage.value = s.beacon_message;
      }}
      if (typeof s.channel_report_enabled === 'boolean') {{
        cpChannelEnabled.checked = s.channel_report_enabled;
      }}
      if (s.channel_report_interval_secs) {{
        cpChannelIntervalMins.value = Math.max(5, Math.round(s.channel_report_interval_secs / 60));
      }}
      if (s.frequency_hz) {{
        const mhz = s.frequency_hz / 1000000;
        cpFrequencyMhz.value = mhz.toFixed(4);
        const statFreq = document.getElementById('stat-freq-mhz');
        if (statFreq) statFreq.textContent = mhz.toFixed(3);
      }}
      if (s.grid_square) {{
        cpGridSquare.value = s.grid_square;
        const statGrid = document.getElementById('stat-grid-square');
        if (statGrid) statGrid.textContent = s.grid_square;
      }}
      if (s.power_watts) {{
        cpPowerWatts.value = s.power_watts;
      }}
      if (s.frequency_hz && s.grid_square) {{
        const sub = document.getElementById('header-sub');
        const mhz = (s.frequency_hz / 1000000).toFixed(4);
        if (sub) sub.textContent = `${{mhz}} MHz · ${{s.baud_rate || 1200}} baud Packet · ${{s.grid_square}}`;
      }}
    }}

    headerBeaconToggle.addEventListener('change', async () => {{
      const enabled = headerBeaconToggle.checked;
      try {{
        const resp = await fetchWithTimeout('/api/settings', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{ beacon_enabled: enabled }}),
        }});
        if (resp.ok) {{
          const data = await resp.json();
          applySettingsToUI(data.settings);
          refreshGwEvents();
        }} else {{
          headerBeaconToggle.checked = !enabled;
        }}
      }} catch (e) {{
        headerBeaconToggle.checked = !enabled;
      }}
    }});

    openBtn.addEventListener('click', async () => {{
      clearFeedback();
      try {{
        const resp = await fetchWithTimeout('/api/settings');
        if (resp.ok) {{
          const s = await resp.json();
          applySettingsToUI(s);
        }}
      }} catch (e) {{ /* use current values */ }}
      modal.showModal();
    }});

    closeBtn.addEventListener('click', () => modal.close());
    cancelBtn.addEventListener('click', () => modal.close());

    if (!('closedBy' in HTMLDialogElement.prototype)) {{
      modal.addEventListener('click', (event) => {{
        const rect = modal.getBoundingClientRect();
        const isInDialog =
          rect.top <= event.clientY &&
          event.clientY <= rect.top + rect.height &&
          rect.left <= event.clientX &&
          event.clientX <= rect.left + rect.width;
        if (!isInDialog) {{
          modal.close();
        }}
      }});
    }}

    document.querySelectorAll('.cp-preset-btn').forEach((btn) => {{
      btn.addEventListener('click', () => {{
        cpBeaconIntervalMins.value = btn.dataset.beaconMins;
      }});
    }});

    document.getElementById('transmit-beacon-now-btn').addEventListener('click', async () => {{
      clearFeedback();
      try {{
        const resp = await fetchWithTimeout('/api/beacon/send', {{ method: 'POST' }});
        if (resp.ok) {{
          showFeedback('RF Station ID beacon transmitted over KISS TNC.');
          refreshGwEvents();
        }} else {{
          const err = await resp.json().catch(() => ({{}}));
          showFeedback(err.error || 'Failed to transmit RF beacon.', true);
        }}
      }} catch (e) {{
        showFeedback('Network error transmitting RF beacon.', true);
      }}
    }});

    document.getElementById('report-channel-now-btn').addEventListener('click', async () => {{
      clearFeedback();
      try {{
        const resp = await fetchWithTimeout('/api/channel/report', {{ method: 'POST' }}, 15000);
        if (resp.ok) {{
          showFeedback('Winlink CMS channel registration report triggered.');
          refreshGwEvents();
        }} else {{
          const err = await resp.json().catch(() => ({{}}));
          showFeedback(err.error || 'Failed to report channel.', true);
        }}
      }} catch (e) {{
        showFeedback('Network error triggering channel report.', true);
      }}
    }});

    form.addEventListener('submit', async (event) => {{
      event.preventDefault();
      clearFeedback();
      const payload = {{
        beacon_enabled: cpBeaconEnabled.checked,
        beacon_on_session_end: cpBeaconSessionEnd.checked,
        beacon_interval_secs: Math.round(Number(cpBeaconIntervalMins.value) * 60),
        beacon_message: cpBeaconMessage.value.trim(),
        channel_report_enabled: cpChannelEnabled.checked,
        channel_report_interval_secs: Math.round(Number(cpChannelIntervalMins.value) * 60),
        frequency_hz: Math.round(Number(cpFrequencyMhz.value) * 1000000),
        grid_square: cpGridSquare.value.trim().toUpperCase(),
        power_watts: Math.round(Number(cpPowerWatts.value)),
      }};
      try {{
        const resp = await fetchWithTimeout('/api/settings', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify(payload),
        }});
        const data = await resp.json().catch(() => ({{}}));
        if (!resp.ok) {{
          showFeedback(data.error || 'Failed to save settings.', true);
          return;
        }}
        applySettingsToUI(data.settings);
        refreshGwEvents();
        modal.close();
      }} catch (e) {{
        showFeedback('Network error saving settings.', true);
      }}
    }});

    // ── Sessions polling (replaces jarring full-page reload) ──────────────────
    async function refreshSessions() {{
      try {{
        const resp = await fetchWithTimeout('/sessions');
        if (!resp.ok) return;
        const sessions = await resp.json();
        const active = sessions.filter(s => s.status === 'active');
        const recent = sessions.filter(s => s.status !== 'active').slice(0, 20);

        const activeTbody = document.getElementById('active-tbody');
        const recentTbody = document.getElementById('recent-tbody');
        const activeCountEl = document.getElementById('active-count');
        const activeBadgeEl = document.getElementById('active-badge');

        if (activeCountEl) activeCountEl.textContent = active.length;
        if (activeBadgeEl) activeBadgeEl.textContent = active.length;

        if (activeTbody) {{
          activeTbody.innerHTML = active.length === 0
            ? "<tr><td colspan='5' class='empty'>No active sessions</td></tr>"
            : active.map(s => `<tr>
                <td class='call'>${{s.callsign}}</td>
                <td><span class="badge badge-active">ACTIVE</span></td>
                <td>${{Math.round(s.duration_secs)}}s</td>
                <td>${{fmtBytes(s.bytes_rf_to_cms)}} ↑</td>
                <td>${{fmtBytes(s.bytes_cms_to_rf)}} ↓</td>
              </tr>`).join('');
        }}
        if (recentTbody) {{
          recentTbody.innerHTML = recent.length === 0
            ? "<tr><td colspan='5' class='empty'>No recent sessions</td></tr>"
            : recent.map(s => `<tr>
                <td class='call'>${{s.callsign}}</td>
                <td><span class="badge badge-closed">CLOSED</span></td>
                <td>${{Math.round(s.duration_secs)}}s</td>
                <td>${{fmtBytes(s.bytes_rf_to_cms)}} ↑</td>
                <td>${{fmtBytes(s.bytes_cms_to_rf)}} ↓</td>
              </tr>`).join('');
        }}
      }} catch (e) {{ /* skip on transient error */ }}
    }}

    setInterval(refreshSessions, 5000);

    // ── Frame log polling ─────────────────────────────────────────────────────
    async function refreshFrames() {{
      try {{
        const resp = await fetchWithTimeout('/frames?limit=50');
        if (!resp.ok) return;
        const frames = await resp.json();

        const tbody = document.getElementById('frame-tbody');
        const badge = document.getElementById('frame-count-badge');
        const updated = document.getElementById('frame-updated');

        if (frames.length === 0) {{
          tbody.innerHTML = "<tr><td colspan='6' class='empty'>No frames received yet</td></tr>";
        }} else {{
          tbody.innerHTML = frames.map(f =>
            `<tr>
              <td class="mono muted">${{f.time}}</td>
              <td class="call">${{f.src}}</td>
              <td class="call-dest">${{f.dest}}</td>
              <td>${{fmtBadge(f.frame_type)}}</td>
              <td class="mono muted">${{f.length}}</td>
              <td>${{fmtHex(f.info_hex)}}</td>
            </tr>`
          ).join('');
        }}

        badge.textContent = frames.length;
        const now = new Date();
        updated.textContent = `updated ${{now.toLocaleTimeString()}}`;
      }} catch (e) {{
        // silently skip on transient network error
      }}
    }}

    refreshFrames();
    setInterval(refreshFrames, 2000);

    // ── Gateway events polling ────────────────────────────────────────────────
    const KIND_LABELS = {{
      beacon:      '📡 Beacon',
      channel_reg: '🌐 Chan Reg',
    }};
    const KIND_CLASSES = {{
      beacon:      'badge-ui',
      channel_reg: 'badge-ua',
    }};
    const STATUS_CLASSES = {{
      ok:      'badge-sabm',
      warning: 'badge-disc',
      error:   'badge-dm',
    }};

    async function refreshGwEvents() {{
      try {{
        const resp = await fetchWithTimeout('/gateway-events?limit=50');
        if (!resp.ok) return;
        const events = await resp.json();

        const tbody = document.getElementById('gw-events-tbody');
        const badge = document.getElementById('gw-events-badge');
        const updated = document.getElementById('gw-events-updated');

        if (events.length === 0) {{
          tbody.innerHTML = "<tr><td colspan='5' class='empty'>No events recorded yet</td></tr>";
        }} else {{
          tbody.innerHTML = events.map(ev => {{
            const kindCls  = KIND_CLASSES[ev.kind]  || 'badge-rr';
            const statCls  = STATUS_CLASSES[ev.status] || 'badge-rr';
            const kindLabel  = KIND_LABELS[ev.kind] || ev.kind;
            return `<tr>
              <td class="mono muted">${{ev.time}}</td>
              <td><span class="badge ${{kindCls}}">${{kindLabel}}</span></td>
              <td><span class="badge ${{statCls}}">${{ev.status.toUpperCase()}}</span></td>
              <td>${{ev.description}}</td>
              <td class="mono muted" style="font-size:11px">${{ev.detail || '—'}}</td>
            </tr>`;
          }}).join('');
        }}

        badge.textContent = events.length;
        updated.textContent = `updated ${{new Date().toLocaleTimeString()}}`;
      }} catch (e) {{ /* skip on transient error */ }}
    }}

    refreshGwEvents();
    setInterval(refreshGwEvents, 5000);

    // ── Live session count & beacon status via SSE ────────────────────────────
    const es = new EventSource('/events');
    es.onmessage = (e) => {{
      const data = JSON.parse(e.data);
      const el = document.getElementById('active-count');
      const badge = document.getElementById('active-badge');
      if (el) el.textContent = data.active_sessions;
      if (badge) badge.textContent = data.active_sessions;
      if (typeof data.beacon_enabled === 'boolean' && !modal.open) {{
        const mins = Math.max(1, Math.round((data.beacon_interval_secs || 540) / 60));
        headerBeaconToggle.checked = data.beacon_enabled;
        beaconStatusPill.className = `badge ${{data.beacon_enabled ? 'badge-sabm' : 'badge-dm'}}`;
        beaconStatusPill.textContent = data.beacon_enabled ? `ON · ${{mins}}m` : 'STOPPED';
      }}
    }};
  </script>

  <style>
    /* Frame type badge colours */
    .badge-sabm  {{ background: rgba(63,185,80,.18); color: #3fb950; border: 1px solid rgba(63,185,80,.35); }}
    .badge-ua    {{ background: rgba(163,113,247,.18); color: #c9a0ff; border: 1px solid rgba(163,113,247,.35); }}
    .badge-disc  {{ background: rgba(210,153,34,.18); color: #d29922; border: 1px solid rgba(210,153,34,.35); }}
    .badge-dm    {{ background: rgba(248,81,73,.18); color: #f85149; border: 1px solid rgba(248,81,73,.35); }}
    .badge-i     {{ background: rgba(88,166,255,.18); color: #58a6ff; border: 1px solid rgba(88,166,255,.35); }}
    .badge-rr    {{ background: var(--surface2); color: var(--muted); border: 1px solid var(--border); }}
    .badge-ui    {{ background: rgba(56,211,203,.18); color: #38d3cb; border: 1px solid rgba(56,211,203,.35); }}
    .badge-unknown {{ background: rgba(248,81,73,.18); color: #f85149; border: 1px solid rgba(248,81,73,.35); }}
    /* Monospace helpers */
    .mono  {{ font-family: 'JetBrains Mono', monospace; font-size: 12px; }}
    .muted {{ color: var(--muted); }}
    .call-dest {{ font-family: 'JetBrains Mono', monospace; font-size: 13px; color: var(--muted); }}
    .hex   {{ font-family: 'JetBrains Mono', monospace; font-size: 11px; color: var(--muted); word-break: break-all; }}
    #frame-log-section td {{ padding: 8px 20px; font-size: 13px; }}
    #active-count {{ transition: color 0.3s; }}
  </style>
</body>
</html>"""
