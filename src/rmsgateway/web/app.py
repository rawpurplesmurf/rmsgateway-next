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
  GET  /api/ultra/status   — JSON ProjectUltra (ultra_tnc) connection & RF telemetry
  POST /api/ultra/config   — Update runtime ProjectUltra endpoint, callsign & mode settings
  POST /api/ultra/action   — Trigger ProjectUltra action (reconnect, listen_on/off, disconnect, abort)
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
from rmsgateway.config import Config, is_ultra_config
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
from rmsgateway.ultra import DEFAULT_ULTRA_PORT, UltraTelemetry
from rmsgateway.ultra.client import UltraClient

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
        ultra: UltraClient | None = None,
    ) -> None:
        self.cfg = config
        self.stats = stats
        self.frame_log = frame_log
        self.event_log = event_log
        self.station_id = station_id
        self.channel_reporter = channel_reporter
        self.kiss = kiss
        self.ultra = ultra
        self._app = web.Application(middlewares=[create_otel_middleware()])
        self._app.router.add_get("/", self._index)
        self._app.router.add_get("/health", self._healthz)
        self._app.router.add_get("/healthz", self._healthz)
        self._app.router.add_get("/sessions", self._sessions_json)
        self._app.router.add_get("/frames", self._frames_json)
        self._app.router.add_get("/gateway-events", self._gateway_events_json)
        self._app.router.add_get("/api/settings", self._get_settings)
        self._app.router.add_post("/api/settings", self._update_settings)
        self._app.router.add_get("/api/ultra/status", self._get_ultra_status)
        self._app.router.add_post("/api/ultra/config", self._update_ultra_config)
        self._app.router.add_post("/api/ultra/action", self._ultra_action)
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
        raw_kiss_enabled = getattr(getattr(self.cfg, "direwolf", None), "enabled", True)
        kiss_enabled = raw_kiss_enabled if isinstance(raw_kiss_enabled, bool) else True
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
            "kiss_enabled": kiss_enabled,
            "ultra": self._ultra_status_dict(),
        }

    def _ultra_status_dict(self) -> dict[str, Any]:
        """Build a JSON-serializable ProjectUltra status snapshot (even if not attached)."""
        if self.ultra is not None:
            return self.ultra.get_status()
        ultra_cfg = getattr(self.cfg, "ultra", None)
        if is_ultra_config(ultra_cfg):
            telem = UltraTelemetry(bw_hz=ultra_cfg.bandwidth_hz, local_call=ultra_cfg.callsign)
            return {
                "enabled": ultra_cfg.enabled,
                "connected": False,
                "cmd_connected": False,
                "data_connected": False,
                "host": ultra_cfg.host,
                "port": ultra_cfg.port,
                "data_port": ultra_cfg.effective_data_port,
                "explicit_data_port": ultra_cfg.data_port,
                "callsign": ultra_cfg.callsign,
                "secondary_callsigns": list(ultra_cfg.secondary_callsigns),
                "bandwidth_hz": ultra_cfg.bandwidth_hz,
                "compression": ultra_cfg.compression,
                "listen_enabled": ultra_cfg.listen_enabled,
                "tnc_version": "",
                "supports_telemetry": None,
                "last_error": None,
                "active_remote": None,
                "telemetry": telem.to_dict(),
                "counters": {"sessions_total": 0, "bytes_rx_total": 0, "bytes_tx_total": 0},
            }
        default_call = str(self.cfg.gateway.callsign).upper()
        telem = UltraTelemetry(local_call=default_call)
        return {
            "enabled": False,
            "connected": False,
            "cmd_connected": False,
            "data_connected": False,
            "host": "127.0.0.1",
            "port": DEFAULT_ULTRA_PORT,
            "data_port": DEFAULT_ULTRA_PORT + 1,
            "explicit_data_port": None,
            "callsign": default_call,
            "secondary_callsigns": [],
            "bandwidth_hz": 2300,
            "compression": False,
            "listen_enabled": True,
            "tnc_version": "",
            "supports_telemetry": None,
            "last_error": None,
            "active_remote": None,
            "telemetry": telem.to_dict(),
            "counters": {"sessions_total": 0, "bytes_rx_total": 0, "bytes_tx_total": 0},
        }

    async def _get_ultra_status(self, request: web.Request) -> web.Response:
        """Return live ProjectUltra TNC connection, telemetry, and configuration state."""
        return web.json_response(self._ultra_status_dict())

    async def _update_ultra_config(self, request: web.Request) -> web.Response:
        """Validate and apply runtime ProjectUltra network modem configuration."""
        if self.ultra is None:
            return web.json_response(
                {"status": "error", "error": "ProjectUltra client not attached"},
                status=503,
            )
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON payload"}, status=400)

        if not isinstance(payload, dict):
            return web.json_response(
                {"error": "JSON body must be an object"}, status=400
            )

        enabled: bool | None = None
        if "enabled" in payload:
            if not isinstance(payload["enabled"], bool):
                return web.json_response({"error": "enabled must be a boolean"}, status=400)
            enabled = payload["enabled"]

        host: str | None = None
        if "host" in payload:
            if not isinstance(payload["host"], str):
                return web.json_response({"error": "host must be a string"}, status=400)
            host = payload["host"]

        port: int | None = None
        if "port" in payload:
            val_port = payload["port"]
            if isinstance(val_port, bool) or not isinstance(val_port, int):
                return web.json_response({"error": "port must be an integer"}, status=400)
            port = val_port

        data_port: int | None = None
        clear_explicit_data_port = False
        if "data_port" in payload:
            val_dp = payload["data_port"]
            if val_dp is None or val_dp == "":
                clear_explicit_data_port = True
            elif isinstance(val_dp, bool) or not isinstance(val_dp, int):
                return web.json_response(
                    {"error": "data_port must be an integer or null"}, status=400
                )
            else:
                data_port = val_dp

        callsign: str | None = None
        if "callsign" in payload:
            if not isinstance(payload["callsign"], str):
                return web.json_response({"error": "callsign must be a string"}, status=400)
            callsign = payload["callsign"]

        secondary_callsigns: list[str] | str | None = None
        if "secondary_callsigns" in payload:
            raw_sec = payload["secondary_callsigns"]
            if isinstance(raw_sec, str) or (
                isinstance(raw_sec, list) and all(isinstance(x, str) for x in raw_sec)
            ):
                secondary_callsigns = raw_sec
            else:
                return web.json_response(
                    {"error": "secondary_callsigns must be a list of strings or a string"},
                    status=400,
                )

        bandwidth_hz: int | None = None
        if "bandwidth_hz" in payload:
            val_bw = payload["bandwidth_hz"]
            if isinstance(val_bw, bool) or not isinstance(val_bw, int):
                return web.json_response(
                    {"error": "bandwidth_hz must be an integer (500, 2300, or 2750)"},
                    status=400,
                )
            bandwidth_hz = val_bw

        compression: bool | None = None
        if "compression" in payload:
            if not isinstance(payload["compression"], bool):
                return web.json_response({"error": "compression must be a boolean"}, status=400)
            compression = payload["compression"]

        listen_enabled: bool | None = None
        if "listen_enabled" in payload:
            if not isinstance(payload["listen_enabled"], bool):
                return web.json_response(
                    {"error": "listen_enabled must be a boolean"}, status=400
                )
            listen_enabled = payload["listen_enabled"]

        try:
            updated = await self.ultra.reconfigure(
                enabled=enabled,
                host=host,
                port=port,
                data_port=data_port,
                clear_explicit_data_port=clear_explicit_data_port,
                callsign=callsign,
                secondary_callsigns=secondary_callsigns,
                bandwidth_hz=bandwidth_hz,
                compression=compression,
                listen_enabled=listen_enabled,
            )
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        ultra_cfg = getattr(self.cfg, "ultra", None)
        if is_ultra_config(ultra_cfg):
            ultra_cfg.enabled = self.ultra.enabled
            ultra_cfg.host = self.ultra.host
            ultra_cfg.port = self.ultra.port
            ultra_cfg.data_port = updated["explicit_data_port"]
            ultra_cfg.callsign = self.ultra.callsign
            ultra_cfg.secondary_callsigns = self.ultra.secondary_callsigns
            ultra_cfg.bandwidth_hz = self.ultra.bandwidth_hz
            ultra_cfg.compression = self.ultra.compression
            ultra_cfg.listen_enabled = self.ultra.listen_enabled

        return web.json_response({"status": "ok", "ultra": updated})

    async def _ultra_action(self, request: web.Request) -> web.Response:
        """Execute an operator control action against the ProjectUltra TNC link."""
        if self.ultra is None:
            return web.json_response(
                {"status": "error", "error": "ProjectUltra client not attached"},
                status=503,
            )
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON payload"}, status=400)

        if not isinstance(payload, dict):
            return web.json_response({"error": "JSON body must be an object"}, status=400)

        action = payload.get("action")
        if action not in {"reconnect", "listen_on", "listen_off", "disconnect", "abort"}:
            return web.json_response(
                {
                    "error": (
                        "action must be one of reconnect, listen_on, listen_off, "
                        "disconnect, abort"
                    )
                },
                status=400,
            )

        try:
            if action == "reconnect":
                self.ultra.request_reconnect()
            elif action == "listen_on":
                await self.ultra.set_listen(True)
            elif action == "listen_off":
                await self.ultra.set_listen(False)
            elif action == "disconnect":
                await self.ultra.disconnect_active()
            elif action == "abort":
                await self.ultra.abort_active()
        except RuntimeError as exc:
            return web.json_response({"status": "error", "error": str(exc)}, status=409)
        except (ConnectionError, TimeoutError, OSError) as exc:
            return web.json_response({"status": "error", "error": str(exc)}, status=502)

        return web.json_response(
            {"status": "ok", "action": action, "ultra": self.ultra.get_status()}
        )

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
            ultra_status=settings["ultra"],
        )
        return web.Response(content_type="text/html", text=html)

    async def _sessions_json(self, request: web.Request) -> web.Response:
        data = [
            {
                "callsign": s.remote_callsign,
                "transport": s.transport,
                "bandwidth_hz": s.bandwidth_hz,
                "snr_db": s.snr_db,
                "bitrate_bps": s.bitrate_bps,
                "waveform": s.waveform,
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
                ultra_st = settings["ultra"]
                payload = json.dumps(
                    {
                        "active_sessions": active_count,
                        "beacon_enabled": settings["beacon_enabled"],
                        "beacon_interval_secs": settings["beacon_interval_secs"],
                        "kiss_connected": (
                            bool(self.kiss.is_connected) if self.kiss is not None else False
                        ),
                        "ultra_enabled": bool(ultra_st["enabled"]),
                        "ultra_connected": bool(ultra_st["connected"]),
                        "ultra_state": ultra_st["telemetry"]["state"],
                        "ultra_ptt": bool(ultra_st["telemetry"]["ptt"]),
                    }
                )
                await response.write(f"data: {payload}\n\n".encode())
                await asyncio.sleep(5)
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        finally:
            self._sse_queues.remove(q)
        return response

    def _metrics_snapshot(self) -> dict[str, int | float]:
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

        ultra_enabled = 0
        ultra_connected = 0
        ultra_listening = 0
        ultra_ptt = 0
        ultra_snr_db = 0.0
        ultra_bitrate_bps = 0
        ultra_tx_backlog_bytes = 0
        ultra_sessions_total = 0
        ultra_bytes_rx_total = 0
        ultra_bytes_tx_total = 0
        if self.ultra is not None:
            ultra_counters = self.ultra.get_counters()
            ultra_enabled = int(bool(self.ultra.enabled))
            ultra_connected = int(bool(self.ultra.is_connected))
            ultra_listening = int(
                bool(self.ultra.is_connected and self.ultra.telemetry.listen)
            )
            ultra_ptt = int(bool(self.ultra.telemetry.ptt))
            ultra_snr_db = (
                float(self.ultra.telemetry.snr_db)
                if self.ultra.telemetry.snr_valid
                and self.ultra.telemetry.snr_db is not None
                else 0.0
            )
            ultra_bitrate_bps = int(self.ultra.telemetry.phy_bps)
            ultra_tx_backlog_bytes = int(self.ultra.telemetry.tx_backlog_bytes)
            ultra_sessions_total = ultra_counters["sessions_total"]
            ultra_bytes_rx_total = ultra_counters["bytes_rx_total"]
            ultra_bytes_tx_total = ultra_counters["bytes_tx_total"]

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
            "ultra_enabled": ultra_enabled,
            "ultra_connected": ultra_connected,
            "ultra_listening": ultra_listening,
            "ultra_ptt": ultra_ptt,
            "ultra_snr_db": ultra_snr_db,
            "ultra_bitrate_bps": ultra_bitrate_bps,
            "ultra_tx_backlog_bytes": ultra_tx_backlog_bytes,
            "ultra_sessions_total": ultra_sessions_total,
            "ultra_bytes_rx_total": ultra_bytes_rx_total,
            "ultra_bytes_tx_total": ultra_bytes_tx_total,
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


def _transport_badge(s: SessionStats) -> str:
    if s.transport == "projectultra":
        bw_suffix = f" BW{s.bandwidth_hz}" if s.bandwidth_hz else ""
        return f'<span class="badge badge-ultra">ProjectUltra{bw_suffix}</span>'
    return '<span class="badge badge-ax25">AX.25</span>'


def _session_row(s: SessionStats, active: bool = False) -> str:
    badge = (
        '<span class="badge badge-active">ACTIVE</span>' if active
        else '<span class="badge badge-closed">CLOSED</span>'
    )
    dur = f"{s.duration_secs:.0f}s"
    rf_b = _fmt_bytes(s.bytes_rf_to_cms)
    cms_b = _fmt_bytes(s.bytes_cms_to_rf)
    call_escaped = html_lib.escape(s.remote_callsign)
    return (
        f"<tr>"
        f"<td class='call'>{call_escaped}</td>"
        f"<td>{_transport_badge(s)}</td>"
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
    ultra_status: dict[str, Any] | None = None,
) -> str:
    freq_mhz = frequency_hz / 1_000_000
    active_rows = "".join(_session_row(s, active=True) for s in active_sessions)
    recent_rows = "".join(_session_row(s, active=False) for s in recent_sessions)
    active_count = len(active_sessions)

    no_active = (
        "<tr><td colspan='6' class='empty'>No active sessions</td></tr>"
        if not active_sessions else ""
    )
    no_recent = (
        "<tr><td colspan='6' class='empty'>No recent sessions</td></tr>"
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

    u = ultra_status or {
        "enabled": False,
        "connected": False,
        "cmd_connected": False,
        "data_connected": False,
        "host": "127.0.0.1",
        "port": DEFAULT_ULTRA_PORT,
        "data_port": DEFAULT_ULTRA_PORT + 1,
        "explicit_data_port": None,
        "callsign": callsign.upper(),
        "secondary_callsigns": [],
        "bandwidth_hz": 2300,
        "compression": False,
        "listen_enabled": True,
        "tnc_version": "",
        "last_error": None,
        "telemetry": UltraTelemetry(local_call=callsign.upper()).to_dict(),
        "counters": {"sessions_total": 0, "bytes_rx_total": 0, "bytes_tx_total": 0},
    }
    ultra_enabled = bool(u.get("enabled", False))
    ultra_connected = bool(u.get("connected", False))
    ultra_host_esc = html_lib.escape(str(u.get("host", "127.0.0.1")))
    ultra_port = int(u.get("port", DEFAULT_ULTRA_PORT))
    ultra_data_port = int(u.get("data_port", ultra_port + 1))
    ultra_explicit_dp = u.get("explicit_data_port")
    ultra_explicit_dp_val = str(ultra_explicit_dp) if ultra_explicit_dp is not None else ""
    ultra_call_esc = html_lib.escape(str(u.get("callsign", callsign.upper())))
    ultra_sec_val = html_lib.escape(", ".join(u.get("secondary_callsigns") or []))
    ultra_bw = int(u.get("bandwidth_hz", 2300))
    ultra_comp = bool(u.get("compression", False))
    ultra_listen = bool(u.get("listen_enabled", True))
    ultra_ver_esc = html_lib.escape(str(u.get("tnc_version") or "—"))
    ultra_enabled_checked = "checked" if ultra_enabled else ""
    ultra_comp_checked = "checked" if ultra_comp else ""
    ultra_listen_checked = "checked" if ultra_listen else ""
    bw500_sel = "selected" if ultra_bw == 500 else ""
    bw2300_sel = "selected" if ultra_bw == 2300 else ""
    bw2750_sel = "selected" if ultra_bw == 2750 else ""
    if not ultra_enabled:
        ultra_conn_cls, ultra_conn_text = "badge-closed", "DISABLED"
    elif ultra_connected:
        ultra_conn_cls, ultra_conn_text = "badge-active", "CONNECTED"
    else:
        ultra_conn_cls, ultra_conn_text = "badge-dm", "DISCONNECTED"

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
      border-color: var(--accent);
    }}
    button:focus-visible,
    input:focus-visible,
    select:focus-visible,
    a:focus-visible {{
      outline: 2px solid var(--accent);
      outline-offset: 2px;
    }}
    select.cp-input option {{
      background: #0d1117;
      color: #e6edf3;
    }}
    .ultra-bar {{
      padding: 16px 20px;
      display: flex;
      flex-direction: column;
      gap: 14px;
    }}
    .ultra-meta-row {{
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 10px;
    }}
    .ultra-metrics-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
      gap: 10px;
    }}
    .ultra-metric {{
      background: rgba(13, 17, 23, 0.55);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 10px 12px;
    }}
    .ultra-metric .k {{
      font-size: 11px;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      color: var(--muted);
      margin-bottom: 4px;
    }}
    .ultra-metric .v {{
      font-family: 'JetBrains Mono', monospace;
      font-size: 14px;
      font-weight: 600;
      color: var(--text);
    }}
    .ultra-actions {{
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      margin-left: auto;
    }}
    .ultra-btn-danger {{
      background: rgba(248, 81, 73, 0.14);
      color: var(--red);
      border: 1px solid rgba(248, 81, 73, 0.35);
      border-radius: 6px;
      padding: 6px 12px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
    }}
    .ultra-btn-danger:hover {{
      background: rgba(248, 81, 73, 0.24);
    }}
    .ultra-error-banner {{
      display: none;
      padding: 10px 12px;
      border-radius: 6px;
      font-size: 12px;
      background: rgba(248, 81, 73, 0.14);
      color: var(--red);
      border: 1px solid rgba(248, 81, 73, 0.35);
    }}
    .ultra-error-banner.visible {{
      display: block;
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

    <section id="ultra-section" aria-label="ProjectUltra Network Modem Status">
      <h2>
        ⚡ ProjectUltra Network Modem
        <span id="ultra-conn-badge" class="badge {ultra_conn_cls}">{ultra_conn_text}</span>
        <span id="ultra-endpoint-label" class="mono muted" style="font-weight:400;text-transform:none;letter-spacing:0">{ultra_host_esc}:{ultra_port}/{ultra_data_port}</span>
        <span id="ultra-version-label" class="mono muted" style="margin-left:auto;font-size:11px;font-weight:400;text-transform:none;letter-spacing:0">v{ultra_ver_esc}</span>
      </h2>
      <div class="ultra-bar">
        <div class="ultra-meta-row">
          <span id="ultra-state-pill" class="badge badge-rr">STATE: DISCONNECTED</span>
          <span id="ultra-listen-pill" class="badge badge-rr">LISTEN: OFF</span>
          <span id="ultra-ptt-pill" class="badge badge-rr">PTT: RX</span>
          <span id="ultra-busy-pill" class="badge badge-rr">CHANNEL: CLEAR</span>
          <span id="ultra-call-pill" class="badge badge-i">{ultra_call_esc} · BW{ultra_bw}</span>
          <div class="ultra-actions">
            <button type="button" id="ultra-listen-toggle-btn" class="cp-action-btn">Listen ON</button>
            <button type="button" id="ultra-reconnect-btn" class="cp-action-btn">Reconnect</button>
            <button type="button" id="ultra-disconnect-btn" class="btn-secondary" style="padding:6px 12px;font-size:12px">Disconnect</button>
            <button type="button" id="ultra-abort-btn" class="ultra-btn-danger">Abort</button>
          </div>
        </div>
        <div id="ultra-error-banner" class="ultra-error-banner" role="alert"></div>
        <div class="ultra-metrics-grid">
          <div class="ultra-metric">
            <div class="k">Remote Peer</div>
            <div class="v" id="ultra-remote">—</div>
          </div>
          <div class="ultra-metric">
            <div class="k">Waveform / Mode</div>
            <div class="v" id="ultra-waveform">—</div>
          </div>
          <div class="ultra-metric">
            <div class="k">Link SNR</div>
            <div class="v" id="ultra-snr">—</div>
          </div>
          <div class="ultra-metric">
            <div class="k">PHY Bitrate</div>
            <div class="v" id="ultra-bitrate">—</div>
          </div>
          <div class="ultra-metric">
            <div class="k">TX Backlog</div>
            <div class="v" id="ultra-backlog">0 B</div>
          </div>
          <div class="ultra-metric">
            <div class="k">Ultra Sessions</div>
            <div class="v" id="ultra-sessions">0</div>
          </div>
        </div>
      </div>
    </section>

    <section>
      <h2>🔗 Active Sessions <span class="count-badge" id="active-badge">{active_count}</span></h2>
      <table>
        <thead>
          <tr>
            <th scope="col">Callsign</th><th scope="col">Transport</th><th scope="col">Status</th><th scope="col">Duration</th>
            <th scope="col">RF → CMS</th><th scope="col">CMS → RF</th>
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
            <th scope="col">Callsign</th><th scope="col">Transport</th><th scope="col">Status</th><th scope="col">Duration</th>
            <th scope="col">RF → CMS</th><th scope="col">CMS → RF</th>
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
              <input type="number" id="cp-frequency-mhz" name="frequency_mhz" class="cp-input" min="1.8" max="1300" step="0.0001" value="{freq_mhz:.4f}" required>
            </div>
            <div class="cp-field">
              <label for="cp-grid-square">Grid Square</label>
              <input type="text" id="cp-grid-square" name="grid_square" class="cp-input" minlength="4" maxlength="6" autocorrect="off" spellcheck="false" value="{grid_escaped}" required>
            </div>
            <div class="cp-field">
              <label for="cp-power-watts">TX Power (W)</label>
              <input type="number" id="cp-power-watts" name="power_watts" class="cp-input" min="1" max="1500" step="1" value="{power_watts}" required>
            </div>
          </div>
        </div>

        <div class="cp-group">
          <div class="cp-group-title">
            <span>⚡ ProjectUltra Network Modem (ultra_tnc)</span>
          </div>
          <div class="cp-row">
            <label class="cp-check-label" for="cp-ultra-enabled">
              <input type="checkbox" id="cp-ultra-enabled" name="ultra_enabled" {ultra_enabled_checked}>
              <span>Enable ProjectUltra network TNC transport</span>
            </label>
          </div>
          <div class="cp-row">
            <div class="cp-field">
              <label for="cp-ultra-host">TNC Host / IP</label>
              <input type="text" id="cp-ultra-host" name="ultra_host" class="cp-input" autocorrect="off" autocapitalize="off" spellcheck="false" placeholder="shack.localdomain" value="{ultra_host_esc}" required>
            </div>
            <div class="cp-field" style="max-width:120px">
              <label for="cp-ultra-port">Cmd Port</label>
              <input type="number" id="cp-ultra-port" name="ultra_port" class="cp-input" min="1" max="65535" step="1" value="{ultra_port}" required>
            </div>
            <div class="cp-field" style="max-width:130px">
              <label for="cp-ultra-data-port">Data Port (auto)</label>
              <input type="number" id="cp-ultra-data-port" name="ultra_data_port" class="cp-input" min="1" max="65535" step="1" placeholder="port+1" value="{ultra_explicit_dp_val}">
            </div>
          </div>
          <div class="cp-row">
            <div class="cp-field">
              <label for="cp-ultra-callsign">MYCALL Callsign</label>
              <input type="text" id="cp-ultra-callsign" name="ultra_callsign" class="cp-input" maxlength="12" autocorrect="off" spellcheck="false" value="{ultra_call_esc}" required>
            </div>
            <div class="cp-field">
              <label for="cp-ultra-bandwidth">Bandwidth</label>
              <select id="cp-ultra-bandwidth" name="ultra_bandwidth_hz" class="cp-input">
                <option value="500" {bw500_sel}>500 Hz (Narrowband)</option>
                <option value="2300" {bw2300_sel}>2300 Hz (Standard HF)</option>
                <option value="2750" {bw2750_sel}>2750 Hz (Wide HF)</option>
              </select>
            </div>
          </div>
          <div class="cp-field">
            <label for="cp-ultra-secondary-callsigns">Secondary Callsigns (optional, comma-separated, max 4)</label>
            <input type="text" id="cp-ultra-secondary-callsigns" name="ultra_secondary_callsigns" class="cp-input" autocorrect="off" spellcheck="false" placeholder="e.g. K7NGS-10" value="{ultra_sec_val}">
          </div>
          <div class="cp-row">
            <label class="cp-check-label" for="cp-ultra-listen">
              <input type="checkbox" id="cp-ultra-listen" name="ultra_listen" {ultra_listen_checked}>
              <span>Auto LISTEN ON after connect</span>
            </label>
            <label class="cp-check-label" for="cp-ultra-compression">
              <input type="checkbox" id="cp-ultra-compression" name="ultra_compression" {ultra_comp_checked}>
              <span>Modem zlib compression (leave OFF for B2F)</span>
            </label>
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
    <a href="/api/ultra/status" style="color: var(--muted);">/api/ultra/status (JSON)</a> ·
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

    function escapeHtml(str) {{
      return String(str ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
    }}

    function fmtTransportBadge(s) {{
      if (s.transport === 'projectultra') {{
        const bw = s.bandwidth_hz ? ` BW${{s.bandwidth_hz}}` : '';
        return `<span class="badge badge-ultra">ProjectUltra${{bw}}</span>`;
      }}
      return '<span class="badge badge-ax25">AX.25</span>';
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
    const cpUltraEnabled = document.getElementById('cp-ultra-enabled');
    const cpUltraHost = document.getElementById('cp-ultra-host');
    const cpUltraPort = document.getElementById('cp-ultra-port');
    const cpUltraDataPort = document.getElementById('cp-ultra-data-port');
    const cpUltraCallsign = document.getElementById('cp-ultra-callsign');
    const cpUltraBandwidth = document.getElementById('cp-ultra-bandwidth');
    const cpUltraSecondary = document.getElementById('cp-ultra-secondary-callsigns');
    const cpUltraListen = document.getElementById('cp-ultra-listen');
    const cpUltraCompression = document.getElementById('cp-ultra-compression');

    let latestUltraStatus = null;

    function applyUltraToForm(u) {{
      if (!u) return;
      cpUltraEnabled.checked = Boolean(u.enabled);
      if (u.host) cpUltraHost.value = u.host;
      if (u.port) cpUltraPort.value = u.port;
      cpUltraDataPort.value = u.explicit_data_port != null ? u.explicit_data_port : '';
      if (u.callsign) cpUltraCallsign.value = u.callsign;
      if (u.bandwidth_hz) cpUltraBandwidth.value = String(u.bandwidth_hz);
      cpUltraSecondary.value = Array.isArray(u.secondary_callsigns) ? u.secondary_callsigns.join(', ') : '';
      cpUltraListen.checked = Boolean(u.listen_enabled);
      cpUltraCompression.checked = Boolean(u.compression);
    }}

    function renderUltraStatus(u) {{
      if (!u) return;
      latestUltraStatus = u;
      const t = u.telemetry || {{}};
      const c = u.counters || {{}};
      const connBadge = document.getElementById('ultra-conn-badge');
      const epLabel = document.getElementById('ultra-endpoint-label');
      const verLabel = document.getElementById('ultra-version-label');
      const statePill = document.getElementById('ultra-state-pill');
      const listenPill = document.getElementById('ultra-listen-pill');
      const pttPill = document.getElementById('ultra-ptt-pill');
      const busyPill = document.getElementById('ultra-busy-pill');
      const callPill = document.getElementById('ultra-call-pill');
      const listenBtn = document.getElementById('ultra-listen-toggle-btn');
      const errBanner = document.getElementById('ultra-error-banner');

      if (connBadge) {{
        if (!u.enabled) {{
          connBadge.className = 'badge badge-closed';
          connBadge.textContent = 'DISABLED';
        }} else if (u.connected) {{
          connBadge.className = 'badge badge-active';
          connBadge.textContent = 'CONNECTED';
        }} else {{
          connBadge.className = 'badge badge-dm';
          connBadge.textContent = 'DISCONNECTED';
        }}
      }}
      if (epLabel) epLabel.textContent = `${{u.host}}:${{u.port}}/${{u.data_port}}`;
      if (verLabel) verLabel.textContent = u.tnc_version ? `v${{u.tnc_version}}` : 'v—';
      if (statePill) {{
        const st = t.state || 'DISCONNECTED';
        statePill.textContent = `STATE: ${{st}}`;
        statePill.className = `badge ${{st === 'CONNECTED' ? 'badge-active' : st === 'CONNECTING' ? 'badge-disc' : 'badge-rr'}}`;
      }}
      if (listenPill) {{
        const listening = Boolean(u.connected && t.listen);
        listenPill.textContent = listening ? 'LISTEN: ON' : 'LISTEN: OFF';
        listenPill.className = `badge ${{listening ? 'badge-sabm' : 'badge-rr'}}`;
      }}
      if (listenBtn) {{
        listenBtn.textContent = u.listen_enabled ? 'Listen OFF' : 'Listen ON';
      }}
      if (pttPill) {{
        pttPill.textContent = t.ptt ? 'PTT: TX' : 'PTT: RX';
        pttPill.className = `badge ${{t.ptt ? 'badge-dm' : 'badge-rr'}}`;
      }}
      if (busyPill) {{
        busyPill.textContent = t.busy ? 'CHANNEL: BUSY' : 'CHANNEL: CLEAR';
        busyPill.className = `badge ${{t.busy ? 'badge-disc' : 'badge-rr'}}`;
      }}
      if (callPill) {{
        callPill.textContent = `${{u.callsign}} · BW${{u.bandwidth_hz}}`;
      }}
      if (errBanner) {{
        if (u.last_error) {{
          errBanner.textContent = u.last_error;
          errBanner.className = 'ultra-error-banner visible';
        }} else {{
          errBanner.textContent = '';
          errBanner.className = 'ultra-error-banner';
        }}
      }}
      const remoteEl = document.getElementById('ultra-remote');
      if (remoteEl) remoteEl.textContent = u.active_remote || t.remote_call || '—';
      const wfEl = document.getElementById('ultra-waveform');
      if (wfEl) {{
        const parts = [t.waveform, t.modulation, t.code_rate].filter(Boolean);
        wfEl.textContent = parts.length ? parts.join(' / ') : '—';
      }}
      const snrEl = document.getElementById('ultra-snr');
      if (snrEl) snrEl.textContent = (t.snr_valid && typeof t.snr_db === 'number') ? `${{t.snr_db.toFixed(1)}} dB` : '—';
      const bpsEl = document.getElementById('ultra-bitrate');
      if (bpsEl) bpsEl.textContent = t.phy_bps ? `${{t.phy_bps}} bps` : '—';
      const backlogEl = document.getElementById('ultra-backlog');
      if (backlogEl) backlogEl.textContent = fmtBytes(t.tx_backlog_bytes || 0);
      const sessEl = document.getElementById('ultra-sessions');
      if (sessEl) sessEl.textContent = String(c.sessions_total || 0);
    }}

    async function refreshUltraStatus() {{
      try {{
        const resp = await fetchWithTimeout('/api/ultra/status');
        if (!resp.ok) return;
        const u = await resp.json();
        renderUltraStatus(u);
      }} catch (e) {{ /* skip transient */ }}
    }}

    async function triggerUltraAction(action) {{
      try {{
        const resp = await fetchWithTimeout('/api/ultra/action', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{ action }}),
        }});
        const data = await resp.json().catch(() => ({{}}));
        if (resp.ok && data.ultra) {{
          renderUltraStatus(data.ultra);
          refreshGwEvents();
        }} else if (data.error) {{
          const errBanner = document.getElementById('ultra-error-banner');
          if (errBanner) {{
            errBanner.textContent = data.error;
            errBanner.className = 'ultra-error-banner visible';
          }}
        }}
      }} catch (e) {{ /* skip transient */ }}
    }}

    document.getElementById('ultra-listen-toggle-btn').addEventListener('click', () => {{
      const next = (latestUltraStatus && latestUltraStatus.listen_enabled) ? 'listen_off' : 'listen_on';
      triggerUltraAction(next);
    }});
    document.getElementById('ultra-reconnect-btn').addEventListener('click', () => triggerUltraAction('reconnect'));
    document.getElementById('ultra-disconnect-btn').addEventListener('click', () => triggerUltraAction('disconnect'));
    document.getElementById('ultra-abort-btn').addEventListener('click', () => triggerUltraAction('abort'));

    refreshUltraStatus();
    setInterval(refreshUltraStatus, 3000);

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
      if (s.ultra) {{
        applyUltraToForm(s.ultra);
        renderUltraStatus(s.ultra);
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
      const ultraPayload = {{
        enabled: cpUltraEnabled.checked,
        host: cpUltraHost.value.trim(),
        port: Math.round(Number(cpUltraPort.value)),
        data_port: cpUltraDataPort.value.trim() ? Math.round(Number(cpUltraDataPort.value)) : null,
        callsign: cpUltraCallsign.value.trim().toUpperCase(),
        secondary_callsigns: cpUltraSecondary.value.trim(),
        bandwidth_hz: Math.round(Number(cpUltraBandwidth.value)),
        listen_enabled: cpUltraListen.checked,
        compression: cpUltraCompression.checked,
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

        const uResp = await fetchWithTimeout('/api/ultra/config', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify(ultraPayload),
        }});
        if (uResp.status !== 503) {{
          const uData = await uResp.json().catch(() => ({{}}));
          if (!uResp.ok) {{
            showFeedback(uData.error || 'Failed to save ProjectUltra settings.', true);
            return;
          }}
          if (uData.ultra) {{
            renderUltraStatus(uData.ultra);
          }}
        }}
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
            ? "<tr><td colspan='6' class='empty'>No active sessions</td></tr>"
            : active.map(s => `<tr>
                <td class='call'>${{escapeHtml(s.callsign)}}</td>
                <td>${{fmtTransportBadge(s)}}</td>
                <td><span class="badge badge-active">ACTIVE</span></td>
                <td>${{Math.round(s.duration_secs)}}s</td>
                <td>${{fmtBytes(s.bytes_rf_to_cms)}} ↑</td>
                <td>${{fmtBytes(s.bytes_cms_to_rf)}} ↓</td>
              </tr>`).join('');
        }}
        if (recentTbody) {{
          recentTbody.innerHTML = recent.length === 0
            ? "<tr><td colspan='6' class='empty'>No recent sessions</td></tr>"
            : recent.map(s => `<tr>
                <td class='call'>${{escapeHtml(s.callsign)}}</td>
                <td>${{fmtTransportBadge(s)}}</td>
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
      ultra:       '⚡ Ultra',
    }};
    const KIND_CLASSES = {{
      beacon:      'badge-ui',
      channel_reg: 'badge-ua',
      ultra:       'badge-ultra',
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
            const kindLabel  = KIND_LABELS[ev.kind] || escapeHtml(ev.kind);
            return `<tr>
              <td class="mono muted">${{escapeHtml(ev.time)}}</td>
              <td><span class="badge ${{kindCls}}">${{kindLabel}}</span></td>
              <td><span class="badge ${{statCls}}">${{escapeHtml(ev.status.toUpperCase())}}</span></td>
              <td>${{escapeHtml(ev.description)}}</td>
              <td class="mono muted" style="font-size:11px">${{escapeHtml(ev.detail || '—')}}</td>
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
    .badge-ultra {{ background: rgba(163,113,247,.20); color: #d2a8ff; border: 1px solid rgba(163,113,247,.42); }}
    .badge-ax25  {{ background: rgba(88,166,255,.14); color: #79c0ff; border: 1px solid rgba(88,166,255,.32); }}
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
