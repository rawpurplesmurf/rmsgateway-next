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
  GET  /api/mercury/status — JSON Rhizomatica Mercury connection, telemetry & beacon status
  POST /api/mercury/config — Update runtime Mercury endpoint, mode, online & RF beacon settings
  POST /api/mercury/action — Trigger Mercury action (reconnect, listen_on/off, beacon_now, disconnect, abort)
  GET  /api/ardop/status   — JSON ARDOP (ardopcf) connection, telemetry & beacon status
  POST /api/ardop/config   — Update runtime ARDOP endpoint, mode, online & RF beacon settings
  POST /api/ardop/action   — Trigger ARDOP action (reconnect, listen_on/off, send_id, disconnect, abort)
  GET  /api/channels       — JSON list of active/recent Winlink public directory channels
  POST /api/beacon/send    — Immediately transmit an AX.25 UI station ID frame
  POST /api/channel/report — Immediately trigger Winlink CMS channel registration
  POST /api/channel/delete — Deregister a Winlink public directory channel entry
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
from rmsgateway.ardop import DEFAULT_ARDOP_PORT, ArdopTelemetry
from rmsgateway.ardop.client import ArdopClient
from rmsgateway.band_plan import BandPlanViolationError, validate_gateway_frequency
from rmsgateway.cms.channel import HEARTBEAT_INTERVAL, ChannelReporter
from rmsgateway.config import Config, is_ardop_config, is_mercury_config, is_ultra_config
from rmsgateway.event_log import EventLog
from rmsgateway.frame_log import FrameLog
from rmsgateway.kiss.client import KissClient
from rmsgateway.mercury import (
    DEFAULT_MERCURY_BCAST_PORT,
    DEFAULT_MERCURY_PORT,
    MercuryTelemetry,
    center_to_usb_dial_hz,
)
from rmsgateway.mercury.client import MercuryClient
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
        mercury: MercuryClient | None = None,
        ardop: ArdopClient | None = None,
    ) -> None:
        self.cfg = config
        self.stats = stats
        self.frame_log = frame_log
        self.event_log = event_log
        self.station_id = station_id
        self.channel_reporter = channel_reporter
        self.kiss = kiss
        self.ultra = ultra
        self.mercury = mercury
        self.ardop = ardop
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
        self._app.router.add_get("/api/mercury/status", self._get_mercury_status)
        self._app.router.add_post("/api/mercury/config", self._update_mercury_config)
        self._app.router.add_post("/api/mercury/action", self._mercury_action)
        self._app.router.add_get("/api/ardop/status", self._get_ardop_status)
        self._app.router.add_post("/api/ardop/config", self._update_ardop_config)
        self._app.router.add_post("/api/ardop/action", self._ardop_action)
        self._app.router.add_get("/api/channels", self._get_channels)
        self._app.router.add_post("/api/beacon/send", self._send_beacon_now)
        self._app.router.add_post("/api/channel/report", self._report_channel_now)
        self._app.router.add_post("/api/channel/delete", self._delete_channel)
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
        raw_kiss_connected = (
            getattr(self.kiss, "is_connected", False) if self.kiss is not None else False
        )
        kiss_connected = raw_kiss_connected if isinstance(raw_kiss_connected, bool) else False
        raw_kiss_host = getattr(getattr(self.cfg, "direwolf", None), "host", "127.0.0.1")
        kiss_host = raw_kiss_host if isinstance(raw_kiss_host, str) else "127.0.0.1"
        raw_kiss_port = getattr(getattr(self.cfg, "direwolf", None), "port", 8011)
        kiss_port = (
            raw_kiss_port
            if isinstance(raw_kiss_port, int) and not isinstance(raw_kiss_port, bool)
            else 8011
        )
        raw_region = getattr(self.cfg.gateway, "band_plan_region", "US")
        band_plan_region = (
            raw_region if isinstance(raw_region, str) and raw_region.strip() else "US"
        )
        gw_bp = validate_gateway_frequency(
            self.cfg.gateway.frequency_hz,
            transport="ax25",
            baud_rate=self.cfg.gateway.baud_rate,
            power_watts=self.cfg.gateway.power_watts,
            region=band_plan_region,
            require_frequency=kiss_enabled,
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
            "band_plan_region": band_plan_region,
            "band_plan": gw_bp.to_dict(),
            "kiss_enabled": kiss_enabled,
            "kiss_connected": kiss_connected,
            "kiss_host": kiss_host,
            "kiss_port": kiss_port,
            "ultra": self._ultra_status_dict(),
            "mercury": self._mercury_status_dict(),
            "ardop": self._ardop_status_dict(),
            "channels": (
                self.channel_reporter.get_channel_statuses()
                if self.channel_reporter is not None
                else []
            ),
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

    # ── Mercury endpoints ─────────────────────────────────────────────────

    def _mercury_status_dict(self) -> dict[str, Any]:
        """Build a JSON-serializable Mercury status snapshot (even if not attached)."""
        if self.mercury is not None:
            return self.mercury.get_status()
        m_cfg = getattr(self.cfg, "mercury", None)
        if is_mercury_config(m_cfg):
            telem = MercuryTelemetry(
                bw_hz=m_cfg.bandwidth_hz,
                local_call=m_cfg.callsign,
                cwid=m_cfg.cwid,
            )
            return {
                "enabled": m_cfg.enabled,
                "connected": False,
                "cmd_connected": False,
                "data_connected": False,
                "host": m_cfg.host,
                "port": m_cfg.port,
                "data_port": m_cfg.effective_data_port,
                "explicit_data_port": m_cfg.data_port,
                "bcast_port": m_cfg.effective_bcast_port,
                "explicit_bcast_port": m_cfg.bcast_port,
                "callsign": m_cfg.callsign,
                "secondary_callsigns": list(m_cfg.secondary_callsigns),
                "bandwidth_hz": m_cfg.bandwidth_hz,
                "listen_enabled": m_cfg.listen_enabled,
                "cwid": m_cfg.cwid,
                "supports_cwid": None,
                "busy_detect": m_cfg.busy_detect,
                "frequency_hz": m_cfg.frequency_hz,
                "dial_frequency_hz": center_to_usb_dial_hz(m_cfg.frequency_hz),
                "power_watts": m_cfg.power_watts,
                "grid_square": str(self.cfg.gateway.grid_square).upper(),
                "service_code": m_cfg.service_code,
                "channel_report_enabled": m_cfg.channel_report_enabled,
                "beacon_enabled": m_cfg.beacon_enabled,
                "beacon_mode": m_cfg.beacon_mode,
                "beacon_interval_secs": m_cfg.beacon_interval_secs,
                "rig_group": m_cfg.rig_group,
                "tnc_version": "",
                "last_error": None,
                "active_remote": None,
                "telemetry": telem.to_dict(),
                "counters": {
                    "sessions_total": 0,
                    "bytes_rx_total": 0,
                    "bytes_tx_total": 0,
                    "beacons_tx_total": 0,
                },
            }
        default_call = str(self.cfg.gateway.callsign).upper()
        telem = MercuryTelemetry(local_call=default_call)
        return {
            "enabled": False,
            "connected": False,
            "cmd_connected": False,
            "data_connected": False,
            "host": "127.0.0.1",
            "port": DEFAULT_MERCURY_PORT,
            "data_port": DEFAULT_MERCURY_PORT + 1,
            "explicit_data_port": None,
            "bcast_port": DEFAULT_MERCURY_BCAST_PORT,
            "explicit_bcast_port": None,
            "callsign": default_call,
            "secondary_callsigns": [],
            "bandwidth_hz": 2300,
            "listen_enabled": True,
            "cwid": True,
            "supports_cwid": None,
            "busy_detect": False,
            "frequency_hz": 0,
            "dial_frequency_hz": 0,
            "power_watts": int(self.cfg.gateway.power_watts),
            "grid_square": str(self.cfg.gateway.grid_square).upper(),
            "service_code": "MERCURY",
            "channel_report_enabled": False,
            "beacon_enabled": False,
            "beacon_mode": "station",
            "beacon_interval_secs": 900,
            "rig_group": "",
            "tnc_version": "",
            "last_error": None,
            "active_remote": None,
            "telemetry": telem.to_dict(),
            "counters": {
                "sessions_total": 0,
                "bytes_rx_total": 0,
                "bytes_tx_total": 0,
                "beacons_tx_total": 0,
            },
        }

    async def _get_mercury_status(self, request: web.Request) -> web.Response:
        """Return live Rhizomatica Mercury TNC connection, telemetry, and beacon state."""
        return web.json_response(self._mercury_status_dict())

    async def _update_mercury_config(self, request: web.Request) -> web.Response:
        """Validate and apply runtime Mercury network modem & beacon configuration."""
        if self.mercury is None:
            return web.json_response(
                {"status": "error", "error": "Mercury client not attached"},
                status=503,
            )
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON payload"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "JSON body must be an object"}, status=400)

        kwargs: dict[str, Any] = {}
        for bool_key in (
            "enabled",
            "listen_enabled",
            "cwid",
            "busy_detect",
            "channel_report_enabled",
            "beacon_enabled",
        ):
            if bool_key in payload:
                if not isinstance(payload[bool_key], bool):
                    return web.json_response(
                        {"error": f"{bool_key} must be a boolean"}, status=400
                    )
                kwargs[bool_key] = payload[bool_key]

        for str_key in ("host", "callsign", "service_code", "beacon_mode", "rig_group"):
            if str_key in payload:
                if not isinstance(payload[str_key], str):
                    return web.json_response(
                        {"error": f"{str_key} must be a string"}, status=400
                    )
                kwargs[str_key] = payload[str_key]

        for int_key in (
            "port",
            "bandwidth_hz",
            "frequency_hz",
            "power_watts",
            "beacon_interval_secs",
        ):
            if int_key in payload:
                val = payload[int_key]
                if isinstance(val, bool) or not isinstance(val, int):
                    return web.json_response(
                        {"error": f"{int_key} must be an integer"}, status=400
                    )
                kwargs[int_key] = val

        for opt_port_key, clear_key in (
            ("data_port", "clear_explicit_data_port"),
            ("bcast_port", "clear_explicit_bcast_port"),
        ):
            if opt_port_key in payload:
                val = payload[opt_port_key]
                if val is None or val == "":
                    kwargs[clear_key] = True
                elif isinstance(val, bool) or not isinstance(val, int):
                    return web.json_response(
                        {"error": f"{opt_port_key} must be an integer or null"}, status=400
                    )
                else:
                    kwargs[opt_port_key] = val

        if "secondary_callsigns" in payload:
            raw_sec = payload["secondary_callsigns"]
            if isinstance(raw_sec, str) or (
                isinstance(raw_sec, list) and all(isinstance(x, str) for x in raw_sec)
            ):
                kwargs["secondary_callsigns"] = raw_sec
            else:
                return web.json_response(
                    {"error": "secondary_callsigns must be a list of strings or a string"},
                    status=400,
                )

        try:
            updated = await self.mercury.reconfigure(**kwargs)
        except BandPlanViolationError as exc:
            return web.json_response(
                {
                    "error": str(exc),
                    "code": "fcc-band-plan-violation",
                    "band_plan": exc.result.to_dict(),
                },
                status=400,
            )
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        m_cfg = getattr(self.cfg, "mercury", None)
        if is_mercury_config(m_cfg):
            m_cfg.enabled = self.mercury.enabled
            m_cfg.host = self.mercury.host
            m_cfg.port = self.mercury.port
            m_cfg.data_port = updated["explicit_data_port"]
            m_cfg.bcast_port = updated["explicit_bcast_port"]
            m_cfg.callsign = self.mercury.callsign
            m_cfg.secondary_callsigns = self.mercury.secondary_callsigns
            m_cfg.bandwidth_hz = self.mercury.bandwidth_hz
            m_cfg.listen_enabled = self.mercury.listen_enabled
            m_cfg.cwid = self.mercury.cwid
            m_cfg.busy_detect = self.mercury.busy_detect
            m_cfg.frequency_hz = self.mercury.frequency_hz
            m_cfg.power_watts = self.mercury.power_watts
            m_cfg.service_code = self.mercury.service_code
            m_cfg.channel_report_enabled = self.mercury.channel_report_enabled
            m_cfg.beacon_enabled = self.mercury.beacon_enabled
            m_cfg.beacon_mode = self.mercury.beacon_mode
            m_cfg.beacon_interval_secs = self.mercury.beacon_interval_secs
            m_cfg.rig_group = self.mercury.rig_group

        if self.channel_reporter is not None:
            self.channel_reporter.wake()

        return web.json_response({"status": "ok", "mercury": updated})

    async def _mercury_action(self, request: web.Request) -> web.Response:
        """Execute an operator control action against the Mercury TNC link."""
        if self.mercury is None:
            return web.json_response(
                {"status": "error", "error": "Mercury client not attached"},
                status=503,
            )
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON payload"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "JSON body must be an object"}, status=400)

        action = payload.get("action")
        if action not in {
            "reconnect",
            "listen_on",
            "listen_off",
            "beacon_now",
            "disconnect",
            "abort",
        }:
            return web.json_response(
                {
                    "error": (
                        "action must be one of reconnect, listen_on, listen_off, "
                        "beacon_now, disconnect, abort"
                    )
                },
                status=400,
            )

        detail = ""
        try:
            if action == "reconnect":
                self.mercury.request_reconnect()
            elif action == "listen_on":
                await self.mercury.set_listen(True)
            elif action == "listen_off":
                await self.mercury.set_listen(False)
            elif action == "beacon_now":
                mode_override = payload.get("mode")
                if mode_override is not None and not isinstance(mode_override, str):
                    return web.json_response({"error": "mode must be a string"}, status=400)
                ok, detail = await self.mercury.send_beacon_now(
                    trigger="manual", mode_override=mode_override
                )
                if not ok:
                    return web.json_response(
                        {
                            "status": "error",
                            "error": detail,
                            "mercury": self.mercury.get_status(),
                        },
                        status=409,
                    )
            elif action == "disconnect":
                await self.mercury.disconnect_active()
            elif action == "abort":
                await self.mercury.abort_active()
        except RuntimeError as exc:
            return web.json_response({"status": "error", "error": str(exc)}, status=409)
        except (ConnectionError, TimeoutError, OSError) as exc:
            return web.json_response({"status": "error", "error": str(exc)}, status=502)

        return web.json_response(
            {
                "status": "ok",
                "action": action,
                "detail": detail,
                "mercury": self.mercury.get_status(),
            }
        )

    # ── ARDOP endpoints ───────────────────────────────────────────────────

    def _ardop_status_dict(self) -> dict[str, Any]:
        """Build a JSON-serializable ARDOP status snapshot (even if not attached)."""
        if self.ardop is not None:
            return self.ardop.get_status()
        a_cfg = getattr(self.cfg, "ardop", None)
        if is_ardop_config(a_cfg):
            telem = ArdopTelemetry(
                local_call=a_cfg.callsign,
                arq_bw=a_cfg.arq_bw,
                cwid=a_cfg.cwid,
            )
            return {
                "enabled": a_cfg.enabled,
                "connected": False,
                "cmd_connected": False,
                "data_connected": False,
                "host": a_cfg.host,
                "port": a_cfg.port,
                "data_port": a_cfg.effective_data_port,
                "explicit_data_port": a_cfg.data_port,
                "callsign": a_cfg.callsign,
                "aux_callsigns": list(a_cfg.aux_callsigns),
                "grid_square": a_cfg.grid_square,
                "arq_bw": a_cfg.arq_bw,
                "bw_hz": telem.bw_hz,
                "arq_timeout_secs": a_cfg.arq_timeout_secs,
                "cwid": a_cfg.cwid,
                "busydet": a_cfg.busydet,
                "drivelevel": a_cfg.drivelevel,
                "listen_enabled": a_cfg.listen_enabled,
                "frequency_hz": a_cfg.frequency_hz,
                "power_watts": a_cfg.power_watts,
                "service_code": a_cfg.service_code,
                "channel_report_enabled": a_cfg.channel_report_enabled,
                "beacon_enabled": a_cfg.beacon_enabled,
                "beacon_interval_secs": a_cfg.beacon_interval_secs,
                "rig_group": a_cfg.rig_group,
                "tnc_version": "",
                "last_error": None,
                "active_remote": None,
                "telemetry": telem.to_dict(),
                "counters": {
                    "sessions_total": 0,
                    "bytes_rx_total": 0,
                    "bytes_tx_total": 0,
                    "beacons_tx_total": 0,
                },
            }
        default_call = str(self.cfg.gateway.callsign).upper()
        default_grid = str(self.cfg.gateway.grid_square).upper()
        telem = ArdopTelemetry(local_call=default_call)
        return {
            "enabled": False,
            "connected": False,
            "cmd_connected": False,
            "data_connected": False,
            "host": "127.0.0.1",
            "port": DEFAULT_ARDOP_PORT,
            "data_port": DEFAULT_ARDOP_PORT + 1,
            "explicit_data_port": None,
            "callsign": default_call,
            "aux_callsigns": [],
            "grid_square": default_grid,
            "arq_bw": "2000MAX",
            "bw_hz": 2000,
            "arq_timeout_secs": 90,
            "cwid": "TRUE",
            "busydet": 5,
            "drivelevel": None,
            "listen_enabled": True,
            "frequency_hz": 0,
            "power_watts": int(self.cfg.gateway.power_watts),
            "service_code": "PUBLIC",
            "channel_report_enabled": False,
            "beacon_enabled": False,
            "beacon_interval_secs": 900,
            "rig_group": "",
            "tnc_version": "",
            "last_error": None,
            "active_remote": None,
            "telemetry": telem.to_dict(),
            "counters": {
                "sessions_total": 0,
                "bytes_rx_total": 0,
                "bytes_tx_total": 0,
                "beacons_tx_total": 0,
            },
        }

    async def _get_ardop_status(self, request: web.Request) -> web.Response:
        """Return live ARDOP (ardopcf) connection, telemetry, and beacon state."""
        return web.json_response(self._ardop_status_dict())

    async def _update_ardop_config(self, request: web.Request) -> web.Response:
        """Validate and apply runtime ARDOP network modem & beacon configuration."""
        if self.ardop is None:
            return web.json_response(
                {"status": "error", "error": "ARDOP client not attached"},
                status=503,
            )
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON payload"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "JSON body must be an object"}, status=400)

        kwargs: dict[str, Any] = {}
        for bool_key in (
            "enabled",
            "listen_enabled",
            "channel_report_enabled",
            "beacon_enabled",
        ):
            if bool_key in payload:
                if not isinstance(payload[bool_key], bool):
                    return web.json_response(
                        {"error": f"{bool_key} must be a boolean"}, status=400
                    )
                kwargs[bool_key] = payload[bool_key]

        for str_key in (
            "host",
            "callsign",
            "grid_square",
            "arq_bw",
            "cwid",
            "service_code",
            "rig_group",
        ):
            if str_key in payload:
                if not isinstance(payload[str_key], str):
                    return web.json_response(
                        {"error": f"{str_key} must be a string"}, status=400
                    )
                kwargs[str_key] = payload[str_key]

        for int_key in (
            "port",
            "arq_timeout_secs",
            "busydet",
            "frequency_hz",
            "power_watts",
            "beacon_interval_secs",
        ):
            if int_key in payload:
                val = payload[int_key]
                if isinstance(val, bool) or not isinstance(val, int):
                    return web.json_response(
                        {"error": f"{int_key} must be an integer"}, status=400
                    )
                kwargs[int_key] = val

        if "data_port" in payload:
            val_dp = payload["data_port"]
            if val_dp is None or val_dp == "":
                kwargs["clear_explicit_data_port"] = True
            elif isinstance(val_dp, bool) or not isinstance(val_dp, int):
                return web.json_response(
                    {"error": "data_port must be an integer or null"}, status=400
                )
            else:
                kwargs["data_port"] = val_dp

        if "drivelevel" in payload:
            val_dl = payload["drivelevel"]
            if val_dl is None or val_dl == "":
                kwargs["clear_drivelevel"] = True
            elif isinstance(val_dl, bool) or not isinstance(val_dl, int):
                return web.json_response(
                    {"error": "drivelevel must be an integer or null"}, status=400
                )
            else:
                kwargs["drivelevel"] = val_dl

        if "aux_callsigns" in payload:
            raw_aux = payload["aux_callsigns"]
            if isinstance(raw_aux, str) or (
                isinstance(raw_aux, list) and all(isinstance(x, str) for x in raw_aux)
            ):
                kwargs["aux_callsigns"] = raw_aux
            else:
                return web.json_response(
                    {"error": "aux_callsigns must be a list of strings or a string"},
                    status=400,
                )

        try:
            updated = await self.ardop.reconfigure(**kwargs)
        except BandPlanViolationError as exc:
            return web.json_response(
                {
                    "error": str(exc),
                    "code": "fcc-band-plan-violation",
                    "band_plan": exc.result.to_dict(),
                },
                status=400,
            )
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        a_cfg = getattr(self.cfg, "ardop", None)
        if is_ardop_config(a_cfg):
            a_cfg.enabled = self.ardop.enabled
            a_cfg.host = self.ardop.host
            a_cfg.port = self.ardop.port
            a_cfg.data_port = updated["explicit_data_port"]
            a_cfg.callsign = self.ardop.callsign
            a_cfg.aux_callsigns = self.ardop.aux_callsigns
            a_cfg.grid_square = self.ardop.grid_square
            a_cfg.arq_bw = self.ardop.arq_bw
            a_cfg.arq_timeout_secs = self.ardop.arq_timeout_secs
            a_cfg.cwid = self.ardop.cwid
            a_cfg.busydet = self.ardop.busydet
            a_cfg.drivelevel = self.ardop.drivelevel
            a_cfg.listen_enabled = self.ardop.listen_enabled
            a_cfg.frequency_hz = self.ardop.frequency_hz
            a_cfg.power_watts = self.ardop.power_watts
            a_cfg.service_code = self.ardop.service_code
            a_cfg.channel_report_enabled = self.ardop.channel_report_enabled
            a_cfg.beacon_enabled = self.ardop.beacon_enabled
            a_cfg.beacon_interval_secs = self.ardop.beacon_interval_secs
            a_cfg.rig_group = self.ardop.rig_group

        if self.channel_reporter is not None:
            self.channel_reporter.wake()

        return web.json_response({"status": "ok", "ardop": updated})

    async def _ardop_action(self, request: web.Request) -> web.Response:
        """Execute an operator control action against the ARDOP TNC link."""
        if self.ardop is None:
            return web.json_response(
                {"status": "error", "error": "ARDOP client not attached"},
                status=503,
            )
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON payload"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "JSON body must be an object"}, status=400)

        action = payload.get("action")
        if action not in {
            "reconnect",
            "listen_on",
            "listen_off",
            "send_id",
            "disconnect",
            "abort",
        }:
            return web.json_response(
                {
                    "error": (
                        "action must be one of reconnect, listen_on, listen_off, "
                        "send_id, disconnect, abort"
                    )
                },
                status=400,
            )

        detail = ""
        try:
            if action == "reconnect":
                self.ardop.request_reconnect()
            elif action == "listen_on":
                await self.ardop.set_listen(True)
            elif action == "listen_off":
                await self.ardop.set_listen(False)
            elif action == "send_id":
                ok, detail = await self.ardop.send_id_now(trigger="manual")
                if not ok:
                    return web.json_response(
                        {
                            "status": "error",
                            "error": detail,
                            "ardop": self.ardop.get_status(),
                        },
                        status=409,
                    )
            elif action == "disconnect":
                await self.ardop.disconnect_active()
            elif action == "abort":
                await self.ardop.abort_active()
        except RuntimeError as exc:
            return web.json_response({"status": "error", "error": str(exc)}, status=409)
        except (ConnectionError, TimeoutError, OSError) as exc:
            return web.json_response({"status": "error", "error": str(exc)}, status=502)

        return web.json_response(
            {
                "status": "ok",
                "action": action,
                "detail": detail,
                "ardop": self.ardop.get_status(),
            }
        )

    async def _get_channels(self, request: web.Request) -> web.Response:
        """Return configured and recently reported Winlink public directory channels."""
        channels = (
            self.channel_reporter.get_channel_statuses()
            if self.channel_reporter is not None
            else []
        )
        return web.json_response({"channels": channels})

    async def _get_settings(self, request: web.Request) -> web.Response:
        """Return current runtime settings as JSON."""
        return web.json_response(self._settings_dict())

    async def _update_settings(self, request: web.Request) -> web.Response:
        """Validate and apply runtime AX.25/Direwolf gateway, beacon, and channel settings.

        Note: This endpoint governs the primary AX.25/Direwolf gateway frequency
        (``GATEWAY_FREQUENCY_HZ``). HF transport frequencies for Mercury and ARDOP
        are validated and updated via ``POST /api/mercury/config`` and
        ``POST /api/ardop/config`` respectively.
        """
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

        if frequency_hz is not None or power_watts is not None:
            raw_region = getattr(self.cfg.gateway, "band_plan_region", "US")
            region = raw_region if isinstance(raw_region, str) and raw_region.strip() else "US"
            effective_freq = (
                frequency_hz if frequency_hz is not None else self.cfg.gateway.frequency_hz
            )
            effective_power = (
                power_watts if power_watts is not None else self.cfg.gateway.power_watts
            )
            bp = validate_gateway_frequency(
                effective_freq,
                transport="ax25",
                baud_rate=self.cfg.gateway.baud_rate,
                power_watts=effective_power,
                region=region,
                require_frequency=True,
            )
            if not bp.valid:
                return web.json_response(
                    {
                        "error": bp.error or "Frequency violates active band plan",
                        "code": "fcc-band-plan-violation",
                        "band_plan": bp.to_dict(),
                    },
                    status=400,
                )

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
            if self.mercury is not None:
                self.mercury.grid_square = grid_square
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
        """Immediately trigger Winlink CMS channel registration (all or one transport)."""
        if self.channel_reporter is None:
            return web.json_response(
                {"status": "error", "error": "ChannelReporter service not attached"},
                status=503,
            )
        transport: str | None = None
        if request.can_read_body:
            raw_body = await request.read()
            if raw_body.strip():
                try:
                    payload = json.loads(raw_body.decode("utf-8"))
                except Exception:
                    return web.json_response({"error": "Invalid JSON payload"}, status=400)
                if not isinstance(payload, dict):
                    return web.json_response(
                        {"error": "JSON body must be an object"}, status=400
                    )
                raw_t = payload.get("transport")
                if raw_t is not None:
                    if not isinstance(raw_t, str) or raw_t.lower() not in {
                        "ax25",
                        "mercury",
                        "ardop",
                    }:
                        return web.json_response(
                            {"error": "transport must be one of ax25, mercury, ardop"},
                            status=400,
                        )
                    transport = raw_t.lower()

        ok = await self.channel_reporter.report_now(transport=transport)
        if not ok:
            return web.json_response(
                {
                    "status": "error",
                    "reported": False,
                    "error": "Channel registration report failed",
                    "channels": self.channel_reporter.get_channel_statuses(),
                },
                status=500,
            )
        return web.json_response(
            {
                "status": "ok",
                "reported": True,
                "channels": self.channel_reporter.get_channel_statuses(),
            }
        )

    async def _delete_channel(self, request: web.Request) -> web.Response:
        """Deregister a Winlink public directory channel via /channel/delete."""
        if self.channel_reporter is None:
            return web.json_response(
                {"status": "error", "error": "ChannelReporter service not attached"},
                status=503,
            )
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON payload"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "JSON body must be an object"}, status=400)

        callsign = payload.get("callsign")
        frequency_hz = payload.get("frequency_hz")
        mode_code = payload.get("mode_code")
        if not isinstance(callsign, str) or not callsign.strip():
            return web.json_response({"error": "callsign must be a non-empty string"}, status=400)
        if isinstance(frequency_hz, bool) or not isinstance(frequency_hz, int) or frequency_hz <= 0:
            return web.json_response(
                {"error": "frequency_hz must be a positive integer"}, status=400
            )
        if isinstance(mode_code, bool) or not isinstance(mode_code, int) or mode_code < 0:
            return web.json_response(
                {"error": "mode_code must be a non-negative integer"}, status=400
            )

        ok, http_status, detail = await self.channel_reporter.delete_channel(
            callsign=callsign,
            frequency_hz=frequency_hz,
            mode_code=mode_code,
        )
        return web.json_response(
            {
                "status": "ok" if ok else "error",
                "deleted": ok,
                "http_status": http_status,
                "detail": detail,
            },
            status=200 if ok else 502,
        )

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
            baud_rate=settings["baud_rate"],
            kiss_enabled=settings["kiss_enabled"],
            kiss_connected=settings["kiss_connected"],
            kiss_host=settings["kiss_host"],
            kiss_port=settings["kiss_port"],
            ultra_status=settings["ultra"],
            mercury_status=settings["mercury"],
            ardop_status=settings["ardop"],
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
                mercury_st = settings["mercury"]
                ardop_st = settings["ardop"]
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
                        "mercury_enabled": bool(mercury_st["enabled"]),
                        "mercury_connected": bool(mercury_st["connected"]),
                        "mercury_state": mercury_st["telemetry"]["state"],
                        "mercury_ptt": bool(mercury_st["telemetry"]["ptt"]),
                        "ardop_enabled": bool(ardop_st["enabled"]),
                        "ardop_connected": bool(ardop_st["connected"]),
                        "ardop_state": ardop_st["telemetry"]["state"],
                        "ardop_ptt": bool(ardop_st["telemetry"]["ptt"]),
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

        mercury_enabled = 0
        mercury_connected = 0
        mercury_listening = 0
        mercury_ptt = 0
        mercury_busy = 0
        mercury_snr_db = 0.0
        mercury_bitrate_bps = 0
        mercury_tx_backlog_bytes = 0
        mercury_sessions_total = 0
        mercury_bytes_rx_total = 0
        mercury_bytes_tx_total = 0
        mercury_beacons_tx_total = 0
        if self.mercury is not None:
            m_counters = self.mercury.get_counters()
            mercury_enabled = int(bool(self.mercury.enabled))
            mercury_connected = int(bool(self.mercury.is_connected))
            mercury_listening = int(
                bool(self.mercury.is_connected and self.mercury.telemetry.listen)
            )
            mercury_ptt = int(bool(self.mercury.telemetry.ptt))
            mercury_busy = int(bool(self.mercury.telemetry.busy))
            mercury_snr_db = (
                float(self.mercury.telemetry.snr_db)
                if self.mercury.telemetry.snr_valid
                and self.mercury.telemetry.snr_db is not None
                else 0.0
            )
            mercury_bitrate_bps = int(self.mercury.telemetry.bitrate_bps)
            mercury_tx_backlog_bytes = int(self.mercury.telemetry.tx_backlog_bytes)
            mercury_sessions_total = m_counters["sessions_total"]
            mercury_bytes_rx_total = m_counters["bytes_rx_total"]
            mercury_bytes_tx_total = m_counters["bytes_tx_total"]
            mercury_beacons_tx_total = m_counters["beacons_tx_total"]

        ardop_enabled = 0
        ardop_connected = 0
        ardop_listening = 0
        ardop_ptt = 0
        ardop_busy = 0
        ardop_tx_backlog_bytes = 0
        ardop_sessions_total = 0
        ardop_bytes_rx_total = 0
        ardop_bytes_tx_total = 0
        ardop_beacons_tx_total = 0
        if self.ardop is not None:
            a_counters = self.ardop.get_counters()
            ardop_enabled = int(bool(self.ardop.enabled))
            ardop_connected = int(bool(self.ardop.is_connected))
            ardop_listening = int(
                bool(self.ardop.is_connected and self.ardop.telemetry.listen)
            )
            ardop_ptt = int(bool(self.ardop.telemetry.ptt))
            ardop_busy = int(bool(self.ardop.telemetry.busy))
            ardop_tx_backlog_bytes = int(self.ardop.telemetry.tx_backlog_bytes)
            ardop_sessions_total = a_counters["sessions_total"]
            ardop_bytes_rx_total = a_counters["bytes_rx_total"]
            ardop_bytes_tx_total = a_counters["bytes_tx_total"]
            ardop_beacons_tx_total = a_counters["beacons_tx_total"]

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
            "mercury_enabled": mercury_enabled,
            "mercury_connected": mercury_connected,
            "mercury_listening": mercury_listening,
            "mercury_ptt": mercury_ptt,
            "mercury_busy": mercury_busy,
            "mercury_snr_db": mercury_snr_db,
            "mercury_bitrate_bps": mercury_bitrate_bps,
            "mercury_tx_backlog_bytes": mercury_tx_backlog_bytes,
            "mercury_sessions_total": mercury_sessions_total,
            "mercury_bytes_rx_total": mercury_bytes_rx_total,
            "mercury_bytes_tx_total": mercury_bytes_tx_total,
            "mercury_beacons_tx_total": mercury_beacons_tx_total,
            "ardop_enabled": ardop_enabled,
            "ardop_connected": ardop_connected,
            "ardop_listening": ardop_listening,
            "ardop_ptt": ardop_ptt,
            "ardop_busy": ardop_busy,
            "ardop_tx_backlog_bytes": ardop_tx_backlog_bytes,
            "ardop_sessions_total": ardop_sessions_total,
            "ardop_bytes_rx_total": ardop_bytes_rx_total,
            "ardop_bytes_tx_total": ardop_bytes_tx_total,
            "ardop_beacons_tx_total": ardop_beacons_tx_total,
        }

    async def _metrics(self, request: web.Request) -> web.Response:
        snap = self._metrics_snapshot()
        return web.Response(
            content_type="text/plain",
            text=format_prometheus_metrics(snap),
        )


# ── HTML renderer ─────────────────────────────────────────────────────────────

def _safe_inline_json(obj: Any) -> str:
    """Serialize *obj* to ASCII-only JSON safe for embedding inside ``<script>``.

    ``ensure_ascii=True`` escapes all control characters (U+0000-U+001F) and
    non-ASCII characters including U+2028/U+2029 as ``\\uXXXX`` sequences, while
    explicitly replacing ``&``, ``<``, and ``>`` prevents HTML/``</script>``
    breakout in inline script contexts.
    """
    return (
        json.dumps(obj, ensure_ascii=True)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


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
    if s.transport == "mercury":
        bw_suffix = f" BW{s.bandwidth_hz}" if s.bandwidth_hz else ""
        return f'<span class="badge badge-mercury">Mercury{bw_suffix}</span>'
    if s.transport == "ardop":
        bw_suffix = f" {s.bandwidth_hz}Hz" if s.bandwidth_hz else ""
        return f'<span class="badge badge-ardop">ARDOP{bw_suffix}</span>'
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
    baud_rate: int = 1200,
    kiss_enabled: bool = True,
    kiss_connected: bool = False,
    kiss_host: str = "127.0.0.1",
    kiss_port: int = 8011,
    ultra_status: dict[str, Any] | None = None,
    mercury_status: dict[str, Any] | None = None,
    ardop_status: dict[str, Any] | None = None,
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

    m = mercury_status or {
        "enabled": False,
        "connected": False,
        "host": "127.0.0.1",
        "port": DEFAULT_MERCURY_PORT,
        "data_port": DEFAULT_MERCURY_PORT + 1,
        "bcast_port": DEFAULT_MERCURY_BCAST_PORT,
        "explicit_data_port": None,
        "explicit_bcast_port": None,
        "callsign": callsign.upper(),
        "secondary_callsigns": [],
        "bandwidth_hz": 2300,
        "listen_enabled": True,
        "cwid": True,
        "busy_detect": False,
        "frequency_hz": 0,
        "power_watts": power_watts,
        "service_code": "MERCURY",
        "channel_report_enabled": False,
        "beacon_enabled": False,
        "beacon_mode": "station",
        "beacon_interval_secs": 900,
        "rig_group": "",
        "tnc_version": "",
    }
    m_enabled = bool(m.get("enabled", False))
    m_connected = bool(m.get("connected", False))
    m_host_esc = html_lib.escape(str(m.get("host", "127.0.0.1")))
    m_port = int(m.get("port", DEFAULT_MERCURY_PORT))
    m_data_port = int(m.get("data_port", m_port + 1))
    m_bcast_port = int(m.get("bcast_port", DEFAULT_MERCURY_BCAST_PORT))
    m_exp_dp_val = str(m["explicit_data_port"]) if m.get("explicit_data_port") is not None else ""
    m_exp_bp_val = str(m["explicit_bcast_port"]) if m.get("explicit_bcast_port") is not None else ""
    m_call_esc = html_lib.escape(str(m.get("callsign", callsign.upper())))
    m_sec_val = html_lib.escape(", ".join(m.get("secondary_callsigns") or []))
    m_bw = int(m.get("bandwidth_hz", 2300))
    m_freq_mhz = int(m.get("frequency_hz", 0)) / 1_000_000
    m_power = int(m.get("power_watts", power_watts))
    m_svc_esc = html_lib.escape(str(m.get("service_code", "MERCURY")))
    m_bmode = str(m.get("beacon_mode", "station")).lower()
    m_bmins = max(5, round(int(m.get("beacon_interval_secs", 900)) / 60))
    m_rig_esc = html_lib.escape(str(m.get("rig_group", "")))
    m_ver_esc = html_lib.escape(str(m.get("tnc_version") or "—"))
    m_en_chk = "checked" if m_enabled else ""
    m_ls_chk = "checked" if m.get("listen_enabled", True) else ""
    m_cw_chk = "checked" if m.get("cwid", True) else ""
    m_bd_chk = "checked" if m.get("busy_detect", False) else ""
    m_ch_chk = "checked" if m.get("channel_report_enabled", False) else ""
    m_bn_chk = "checked" if m.get("beacon_enabled", False) else ""
    mbw500 = "selected" if m_bw == 500 else ""
    mbw2300 = "selected" if m_bw == 2300 else ""
    mbw2750 = "selected" if m_bw == 2750 else ""
    mbm_st = "selected" if m_bmode == "station" else ""
    mbm_cq = "selected" if m_bmode == "cqframe" else ""
    mbm_na = "selected" if m_bmode == "native" else ""
    mbm_of = "selected" if m_bmode == "off" else ""
    if not m_enabled:
        m_conn_cls, m_conn_text = "badge-closed", "DISABLED"
    elif m_connected:
        m_conn_cls, m_conn_text = "badge-active", "CONNECTED"
    else:
        m_conn_cls, m_conn_text = "badge-dm", "DISCONNECTED"

    a = ardop_status or {
        "enabled": False,
        "connected": False,
        "host": "127.0.0.1",
        "port": DEFAULT_ARDOP_PORT,
        "data_port": DEFAULT_ARDOP_PORT + 1,
        "explicit_data_port": None,
        "callsign": callsign.upper(),
        "aux_callsigns": [],
        "grid_square": grid_square,
        "arq_bw": "2000MAX",
        "arq_timeout_secs": 90,
        "cwid": "TRUE",
        "busydet": 5,
        "drivelevel": None,
        "listen_enabled": True,
        "frequency_hz": 0,
        "power_watts": power_watts,
        "service_code": "PUBLIC",
        "channel_report_enabled": False,
        "beacon_enabled": False,
        "beacon_interval_secs": 900,
        "rig_group": "",
        "tnc_version": "",
    }
    a_enabled = bool(a.get("enabled", False))
    a_connected = bool(a.get("connected", False))
    a_host_esc = html_lib.escape(str(a.get("host", "127.0.0.1")))
    a_port = int(a.get("port", DEFAULT_ARDOP_PORT))
    a_data_port = int(a.get("data_port", a_port + 1))
    a_exp_dp_val = str(a["explicit_data_port"]) if a.get("explicit_data_port") is not None else ""
    a_call_esc = html_lib.escape(str(a.get("callsign", callsign.upper())))
    a_aux_val = html_lib.escape(", ".join(a.get("aux_callsigns") or []))
    a_grid_esc = html_lib.escape(str(a.get("grid_square", grid_square)))
    a_bw = str(a.get("arq_bw", "2000MAX")).upper()
    a_timeout = int(a.get("arq_timeout_secs", 90))
    a_cwid = str(a.get("cwid", "TRUE")).upper()
    a_busydet = int(a.get("busydet", 5))
    a_drive_val = str(a["drivelevel"]) if a.get("drivelevel") is not None else ""
    a_freq_mhz = int(a.get("frequency_hz", 0)) / 1_000_000
    a_power = int(a.get("power_watts", power_watts))
    a_svc_esc = html_lib.escape(str(a.get("service_code", "PUBLIC")))
    a_bmins = max(5, round(int(a.get("beacon_interval_secs", 900)) / 60))
    a_rig_esc = html_lib.escape(str(a.get("rig_group", "")))
    a_ver_esc = html_lib.escape(str(a.get("tnc_version") or "—"))
    a_en_chk = "checked" if a_enabled else ""
    a_ls_chk = "checked" if a.get("listen_enabled", True) else ""
    a_ch_chk = "checked" if a.get("channel_report_enabled", False) else ""
    a_bn_chk = "checked" if a.get("beacon_enabled", False) else ""
    if not a_enabled:
        a_conn_cls, a_conn_text = "badge-closed", "DISABLED"
    elif a_connected:
        a_conn_cls, a_conn_text = "badge-active", "CONNECTED"
    else:
        a_conn_cls, a_conn_text = "badge-dm", "DISCONNECTED"

    kiss_host_esc = html_lib.escape(str(kiss_host))
    if not kiss_enabled:
        ax25_conn_cls, ax25_conn_text = "badge-closed", "DISABLED"
    elif kiss_connected:
        ax25_conn_cls, ax25_conn_text = "badge-active", "CONNECTED"
    else:
        ax25_conn_cls, ax25_conn_text = "badge-dm", "DISCONNECTED"

    m_freq_hz = int(m.get("frequency_hz", 0))
    m_dial_hz = int(m.get("dial_frequency_hz") or (center_to_usb_dial_hz(m_freq_hz) if m_freq_hz else 0))
    m_freq_label = (
        f"{m_dial_hz / 1_000_000:.4f} MHz USB ({m_freq_hz / 1_000_000:.4f} ctr)"
        if m_freq_hz
        else "—"
    )
    a_freq_hz = int(a.get("frequency_hz", 0))
    a_dial_hz = max(0, a_freq_hz - 1500) if a_freq_hz >= 1500 else 0
    a_freq_label = (
        f"{a_dial_hz / 1_000_000:.4f} MHz USB ({a_freq_hz / 1_000_000:.4f} ctr)"
        if a_freq_hz
        else "—"
    )

    def _ov_state(enabled_flag: bool, connected_flag: bool) -> tuple[str, str, str]:
        if not enabled_flag:
            return "ov-off", "badge-closed", "○ OFF"
        if connected_flag:
            return "ov-live", "badge-active", "● LIVE"
        return "ov-warn", "badge-dm", "▲ RECONNECTING"

    ax25_ov_cls, ax25_ov_badge, ax25_ov_txt = _ov_state(kiss_enabled, kiss_connected)
    m_ov_cls, m_ov_badge, m_ov_txt = _ov_state(m_enabled, m_connected)
    u_ov_cls, u_ov_badge, u_ov_txt = _ov_state(ultra_enabled, ultra_connected)
    a_ov_cls, a_ov_badge, a_ov_txt = _ov_state(a_enabled, a_connected)

    active_names: list[str] = []
    inactive_names: list[str] = []
    header_parts: list[str] = []
    if kiss_enabled:
        active_names.append("AX.25")
        header_parts.append(f"AX.25 {freq_mhz:.4f} MHz ({baud_rate} bd)")
    else:
        inactive_names.append("AX.25")
    if m_enabled:
        active_names.append("Mercury")
        m_hdr = f"{m_dial_hz / 1_000_000:.4f} MHz USB" if m_dial_hz else f"BW{m_bw}"
        header_parts.append(f"Mercury {m_hdr}")
    else:
        inactive_names.append("Mercury")
    if ultra_enabled:
        active_names.append("ProjectUltra")
        header_parts.append(f"ProjectUltra BW{ultra_bw}")
    else:
        inactive_names.append("ProjectUltra")
    if a_enabled:
        active_names.append("ARDOP")
        a_hdr = f"{a_dial_hz / 1_000_000:.4f} MHz USB" if a_dial_hz else a_bw
        header_parts.append(f"ARDOP {a_hdr}")
    else:
        inactive_names.append("ARDOP")

    header_sub_text = (
        " · ".join([*header_parts, grid_escaped])
        if header_parts
        else f"No active transports · {grid_escaped}"
    )
    active_transports_count = f"{len(active_names)} / 4"
    active_transports_sub = " · ".join(active_names) if active_names else "All transports disabled"
    inactive_summary_text = (
        f"Disabled Transports ({len(inactive_names)}): {', '.join(inactive_names)}"
        if inactive_names
        else "Disabled Transports (0)"
    )
    inactive_hidden_attr = "" if inactive_names else "hidden"
    active_empty_hidden_attr = "hidden" if active_names else ""

    ax25_btn_dis = "" if kiss_enabled else "disabled"
    m_btn_dis = "" if m_enabled else "disabled"
    u_btn_dis = "" if ultra_enabled else "disabled"
    a_btn_dis = "" if a_enabled else "disabled"

    ax25_card_cls = "transport-section transport-live" if (kiss_enabled and kiss_connected) else ("transport-section transport-warn" if kiss_enabled else "transport-section transport-disabled")
    m_card_cls = "transport-section transport-live" if (m_enabled and m_connected) else ("transport-section transport-warn" if m_enabled else "transport-section transport-disabled")
    u_card_cls = "transport-section transport-live" if (ultra_enabled and ultra_connected) else ("transport-section transport-warn" if ultra_enabled else "transport-section transport-disabled")
    a_card_cls = "transport-section transport-live" if (a_enabled and a_connected) else ("transport-section transport-warn" if a_enabled else "transport-section transport-disabled")

    ax25_beacon_cls = "badge-ui" if beacon_enabled else "badge-rr"
    ax25_beacon_txt = f"RF ID: ON · {beacon_mins}m" if beacon_enabled else "RF ID: OFF"
    ax25_winlink_cls = "badge-sabm" if channel_report_enabled else "badge-rr"
    ax25_winlink_txt = "WINLINK: ON" if channel_report_enabled else "WINLINK: OFF"
    m_winlink_cls = "badge-sabm" if m.get("channel_report_enabled", False) else "badge-rr"
    m_winlink_txt = f"WINLINK: {m_svc_esc}" if m.get("channel_report_enabled", False) else "WINLINK: OFF"
    a_winlink_cls = "badge-sabm" if a.get("channel_report_enabled", False) else "badge-rr"
    a_winlink_txt = f"WINLINK: {a_svc_esc}" if a.get("channel_report_enabled", False) else "WINLINK: OFF"

    ax25_section_html = f"""    <section id="ax25-section" class="{ax25_card_cls}" data-transport="ax25" aria-label="Direwolf AX.25 Packet TNC Status">
      <h2>
        📻 Direwolf AX.25 Packet TNC
        <span id="ax25-conn-badge" class="badge {ax25_conn_cls}">{ax25_conn_text}</span>
        <span id="ax25-endpoint-label" class="mono muted" style="font-weight:400;text-transform:none;letter-spacing:0">{kiss_host_esc}:{kiss_port}</span>
        <span id="ax25-freq-header" class="mono muted" style="margin-left:auto;font-size:11px;font-weight:400;text-transform:none;letter-spacing:0">{freq_mhz:.4f} MHz · {baud_rate} bd</span>
      </h2>
      <div class="ultra-bar">
        <div class="ultra-meta-row">
          <span id="ax25-call-pill" class="badge badge-ax25">{call_escaped} · PKT{baud_rate}</span>
          <span id="ax25-beacon-pill" class="badge {ax25_beacon_cls}">{ax25_beacon_txt}</span>
          <span id="ax25-winlink-pill" class="badge {ax25_winlink_cls}">{ax25_winlink_txt}</span>
          <div class="ultra-actions">
            <button type="button" id="ax25-send-id-btn" class="cp-action-btn" {ax25_btn_dis}>Send Station ID</button>
          </div>
        </div>
        <div class="ultra-metrics-grid">
          <div class="ultra-metric">
            <div class="k">Frequency</div>
            <div class="v" id="ax25-freq-val">{freq_mhz:.4f} MHz</div>
          </div>
          <div class="ultra-metric">
            <div class="k">Modulation</div>
            <div class="v" id="ax25-baud-val">AFSK {baud_rate} bd</div>
          </div>
          <div class="ultra-metric">
            <div class="k">KISS Endpoint</div>
            <div class="v" id="ax25-kiss-val">{kiss_host_esc}:{kiss_port}</div>
          </div>
          <div class="ultra-metric">
            <div class="k">Power</div>
            <div class="v" id="ax25-power-val">{power_watts} W</div>
          </div>
        </div>
      </div>
    </section>"""

    mercury_section_html = f"""    <section id="mercury-section" class="{m_card_cls}" data-transport="mercury" aria-label="Rhizomatica Mercury Network Modem Status">
      <h2>
        🪐 Mercury Network Modem
        <span id="mercury-conn-badge" class="badge {m_conn_cls}">{m_conn_text}</span>
        <span id="mercury-endpoint-label" class="mono muted" style="font-weight:400;text-transform:none;letter-spacing:0">{m_host_esc}:{m_port}/{m_data_port} (bcast :{m_bcast_port})</span>
        <span id="mercury-version-label" class="mono muted" style="margin-left:auto;font-size:11px;font-weight:400;text-transform:none;letter-spacing:0">{m_ver_esc if m_enabled else "—"}</span>
      </h2>
      <div class="ultra-bar">
        <div class="ultra-meta-row">
          <span id="mercury-state-pill" class="badge badge-rr">STATE: DISCONNECTED</span>
          <span id="mercury-listen-pill" class="badge badge-rr">LISTEN: OFF</span>
          <span id="mercury-ptt-pill" class="badge badge-rr">PTT: RX</span>
          <span id="mercury-busy-pill" class="badge badge-rr">CHANNEL: CLEAR</span>
          <span id="mercury-call-pill" class="badge badge-mercury">{m_call_esc} · BW{m_bw}</span>
          <span id="mercury-beacon-pill" class="badge badge-rr">RF BEACON: {m_bmode.upper()}</span>
          <span id="mercury-winlink-pill" class="badge {m_winlink_cls}">{m_winlink_txt}</span>
          <div class="ultra-actions">
            <button type="button" id="mercury-listen-toggle-btn" class="cp-action-btn" {m_btn_dis}>Listen ON</button>
            <button type="button" id="mercury-beacon-now-btn" class="cp-action-btn" {m_btn_dis}>Beacon Now</button>
            <button type="button" id="mercury-reconnect-btn" class="cp-action-btn" {m_btn_dis}>Reconnect</button>
            <button type="button" id="mercury-disconnect-btn" class="btn-secondary" style="padding:6px 12px;font-size:12px" {m_btn_dis}>Disconnect</button>
            <button type="button" id="mercury-abort-btn" class="ultra-btn-danger" {m_btn_dis}>Abort</button>
          </div>
        </div>
        <div id="mercury-error-banner" class="ultra-error-banner" role="alert"></div>
        <div class="ultra-metrics-grid">
          <div class="ultra-metric">
            <div class="k">Frequency</div>
            <div class="v" id="mercury-freq" style="font-size:12px">{m_freq_label}</div>
          </div>
          <div class="ultra-metric">
            <div class="k">Remote Peer</div>
            <div class="v" id="mercury-remote">—</div>
          </div>
          <div class="ultra-metric">
            <div class="k">Mode / Waveform</div>
            <div class="v" id="mercury-waveform">—</div>
          </div>
          <div class="ultra-metric">
            <div class="k">Link SNR</div>
            <div class="v" id="mercury-snr">—</div>
          </div>
          <div class="ultra-metric">
            <div class="k">Bitrate</div>
            <div class="v" id="mercury-bitrate">—</div>
          </div>
          <div class="ultra-metric">
            <div class="k">TX Backlog</div>
            <div class="v" id="mercury-backlog">0 B</div>
          </div>
          <div class="ultra-metric">
            <div class="k">Beacons / Sessions</div>
            <div class="v" id="mercury-counts">0 / 0</div>
          </div>
        </div>
      </div>
    </section>"""

    ultra_section_html = f"""    <section id="ultra-section" class="{u_card_cls}" data-transport="ultra" aria-label="ProjectUltra Network Modem Status">
      <h2>
        ⚡ ProjectUltra Network Modem
        <span id="ultra-conn-badge" class="badge {ultra_conn_cls}">{ultra_conn_text}</span>
        <span id="ultra-endpoint-label" class="mono muted" style="font-weight:400;text-transform:none;letter-spacing:0">{ultra_host_esc}:{ultra_port}/{ultra_data_port}</span>
        <span id="ultra-version-label" class="mono muted" style="margin-left:auto;font-size:11px;font-weight:400;text-transform:none;letter-spacing:0">{f"v{ultra_ver_esc}" if ultra_enabled else "—"}</span>
      </h2>
      <div class="ultra-bar">
        <div class="ultra-meta-row">
          <span id="ultra-state-pill" class="badge badge-rr">STATE: DISCONNECTED</span>
          <span id="ultra-listen-pill" class="badge badge-rr">LISTEN: OFF</span>
          <span id="ultra-ptt-pill" class="badge badge-rr">PTT: RX</span>
          <span id="ultra-busy-pill" class="badge badge-rr">CHANNEL: CLEAR</span>
          <span id="ultra-call-pill" class="badge badge-i">{ultra_call_esc} · BW{ultra_bw}</span>
          <div class="ultra-actions">
            <button type="button" id="ultra-listen-toggle-btn" class="cp-action-btn" {u_btn_dis}>Listen ON</button>
            <button type="button" id="ultra-reconnect-btn" class="cp-action-btn" {u_btn_dis}>Reconnect</button>
            <button type="button" id="ultra-disconnect-btn" class="btn-secondary" style="padding:6px 12px;font-size:12px" {u_btn_dis}>Disconnect</button>
            <button type="button" id="ultra-abort-btn" class="ultra-btn-danger" {u_btn_dis}>Abort</button>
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
    </section>"""

    ardop_section_html = f"""    <section id="ardop-section" class="{a_card_cls}" data-transport="ardop" aria-label="ARDOP Network Modem Status">
      <h2>
        📶 ARDOP Network Modem (ardopcf)
        <span id="ardop-conn-badge" class="badge {a_conn_cls}">{a_conn_text}</span>
        <span id="ardop-endpoint-label" class="mono muted" style="font-weight:400;text-transform:none;letter-spacing:0">{a_host_esc}:{a_port}/{a_data_port}</span>
        <span id="ardop-version-label" class="mono muted" style="margin-left:auto;font-size:11px;font-weight:400;text-transform:none;letter-spacing:0">{a_ver_esc if a_enabled else "—"}</span>
      </h2>
      <div class="ultra-bar">
        <div class="ultra-meta-row">
          <span id="ardop-state-pill" class="badge badge-rr">STATE: DISC</span>
          <span id="ardop-listen-pill" class="badge badge-rr">LISTEN: OFF</span>
          <span id="ardop-ptt-pill" class="badge badge-rr">PTT: RX</span>
          <span id="ardop-busy-pill" class="badge badge-rr">CHANNEL: CLEAR</span>
          <span id="ardop-call-pill" class="badge badge-ardop">{a_call_esc} · {a_bw}</span>
          <span id="ardop-cwid-pill" class="badge badge-rr">CWID: {a_cwid}</span>
          <span id="ardop-winlink-pill" class="badge {a_winlink_cls}">{a_winlink_txt}</span>
          <div class="ultra-actions">
            <button type="button" id="ardop-listen-toggle-btn" class="cp-action-btn" {a_btn_dis}>Listen ON</button>
            <button type="button" id="ardop-sendid-btn" class="cp-action-btn" {a_btn_dis}>Send ID Now</button>
            <button type="button" id="ardop-reconnect-btn" class="cp-action-btn" {a_btn_dis}>Reconnect</button>
            <button type="button" id="ardop-disconnect-btn" class="btn-secondary" style="padding:6px 12px;font-size:12px" {a_btn_dis}>Disconnect</button>
            <button type="button" id="ardop-abort-btn" class="ultra-btn-danger" {a_btn_dis}>Abort</button>
          </div>
        </div>
        <div id="ardop-error-banner" class="ultra-error-banner" role="alert"></div>
        <div class="ultra-metrics-grid">
          <div class="ultra-metric">
            <div class="k">Frequency</div>
            <div class="v" id="ardop-freq" style="font-size:12px">{a_freq_label}</div>
          </div>
          <div class="ultra-metric">
            <div class="k">Remote Peer</div>
            <div class="v" id="ardop-remote">—</div>
          </div>
          <div class="ultra-metric">
            <div class="k">Grid Square</div>
            <div class="v" id="ardop-grid">{a_grid_esc}</div>
          </div>
          <div class="ultra-metric">
            <div class="k">Input Peaks</div>
            <div class="v" id="ardop-peaks">—</div>
          </div>
          <div class="ultra-metric">
            <div class="k">TX Backlog</div>
            <div class="v" id="ardop-backlog">0 B</div>
          </div>
          <div class="ultra-metric">
            <div class="k">Last Status</div>
            <div class="v" id="ardop-last-status" style="font-size:12px">—</div>
          </div>
          <div class="ultra-metric">
            <div class="k">SENDID / Sessions</div>
            <div class="v" id="ardop-counts">0 / 0</div>
          </div>
        </div>
      </div>
    </section>"""

    active_sections_html = "\n".join(
        html_part
        for is_on, html_part in (
            (kiss_enabled, ax25_section_html),
            (m_enabled, mercury_section_html),
            (ultra_enabled, ultra_section_html),
            (a_enabled, ardop_section_html),
        )
        if is_on
    )
    inactive_sections_html = "\n".join(
        html_part
        for is_on, html_part in (
            (kiss_enabled, ax25_section_html),
            (m_enabled, mercury_section_html),
            (ultra_enabled, ultra_section_html),
            (a_enabled, ardop_section_html),
        )
        if not is_on
    )

    ax25_ov_detail = f"{freq_mhz:.4f} MHz · PKT{baud_rate} · {kiss_host_esc}:{kiss_port}" if kiss_enabled else "Disabled — not listening"
    m_ov_detail = (
        f"{m_dial_hz / 1_000_000:.4f} MHz USB · BW{m_bw}"
        if (m_enabled and m_dial_hz)
        else (f"BW{m_bw} · {m_host_esc}:{m_port}" if m_enabled else "Disabled — not listening")
    )
    u_ov_detail = f"BW{ultra_bw} · {ultra_host_esc}:{ultra_port}" if ultra_enabled else "Disabled — not listening"
    a_ov_detail = (
        f"{a_dial_hz / 1_000_000:.4f} MHz USB · {a_bw}"
        if (a_enabled and a_dial_hz)
        else (f"{a_bw} · {a_host_esc}:{a_port}" if a_enabled else "Disabled — not listening")
    )
    initial_gateway_state = {
        "kiss_enabled": bool(kiss_enabled),
        "kiss_connected": bool(kiss_connected),
        "kiss_host": str(kiss_host),
        "kiss_port": int(kiss_port),
        "frequency_hz": int(frequency_hz),
        "baud_rate": int(baud_rate),
        "grid_square": str(grid_square),
        "power_watts": int(power_watts),
        "beacon_enabled": bool(beacon_enabled),
        "beacon_interval_secs": int(beacon_interval_secs),
        "channel_report_enabled": bool(channel_report_enabled),
    }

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
      color-scheme: dark;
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

    /* Active vs. Disabled Transport Clarity */
    .transport-overview-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      gap: 12px;
      padding: 16px 20px;
    }}
    .ov-card {{
      background: rgba(13, 17, 23, 0.65);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 12px 14px;
      display: flex;
      flex-direction: column;
      gap: 6px;
      transition: border-color 0.2s, opacity 0.2s;
    }}
    .ov-card.ov-live {{
      border-color: rgba(63, 185, 80, 0.5);
      border-left: 4px solid var(--green);
      background: rgba(63, 185, 80, 0.06);
    }}
    .ov-card.ov-warn {{
      border-color: rgba(248, 81, 73, 0.5);
      border-left: 4px solid var(--red);
      background: rgba(248, 81, 73, 0.06);
    }}
    .ov-card.ov-off {{
      border-style: dashed;
      opacity: 0.68;
    }}
    .ov-card-head {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }}
    .ov-card-title {{
      font-weight: 600;
      font-size: 13px;
      color: var(--text);
    }}
    .ov-card-detail {{
      font-family: 'JetBrains Mono', monospace;
      font-size: 11px;
      color: var(--muted);
      line-height: 1.4;
    }}
    .ov-card-foot {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      margin-top: 2px;
    }}
    .ov-config-btn {{
      background: transparent;
      color: var(--accent);
      border: 1px solid var(--border);
      border-radius: 5px;
      padding: 3px 8px;
      font-size: 11px;
      font-weight: 500;
      cursor: pointer;
    }}
    .ov-config-btn:hover {{
      border-color: var(--accent);
      background: rgba(88, 166, 255, 0.12);
    }}
    section.transport-live {{
      border-left: 4px solid var(--green);
    }}
    section.transport-warn {{
      border-left: 4px solid var(--red);
    }}
    section.transport-disabled {{
      border-style: dashed;
      opacity: 0.8;
    }}
    button:disabled {{
      opacity: 0.42;
      cursor: not-allowed;
      pointer-events: none;
    }}
    details#inactive-transports-details {{
      background: var(--surface);
      border: 1px dashed var(--border);
      border-radius: var(--radius);
      margin-bottom: 20px;
      overflow: hidden;
    }}
    details#inactive-transports-details > summary {{
      list-style: none;
      display: flex;
      align-items: center;
      gap: 8px;
      padding: 14px 20px;
      font-size: 13px;
      font-weight: 600;
      color: var(--muted);
      cursor: pointer;
      user-select: none;
    }}
    details#inactive-transports-details > summary::-webkit-details-marker {{
      display: none;
    }}
    details#inactive-transports-details > summary::before {{
      content: "▾";
      display: inline-block;
      font-size: 13px;
      line-height: 1;
      transform: rotate(-90deg);
    }}
    details#inactive-transports-details[open] > summary::before {{
      transform: rotate(0deg);
    }}
    details#inactive-transports-details > summary:hover {{
      color: var(--text);
      background: var(--surface2);
    }}
    details#inactive-transports-details > summary:focus-visible {{
      outline: 2px solid var(--accent);
      outline-offset: -2px;
    }}
    @media (prefers-reduced-motion: no-preference) {{
      details#inactive-transports-details > summary::before {{
        transition: transform 0.2s ease;
      }}
    }}
    .inactive-transports-list {{
      padding: 16px 20px 4px;
      border-top: 1px solid var(--border);
    }}
    .channels-footnote {{
      padding: 10px 20px;
      font-size: 12px;
      color: var(--muted);
      border-top: 1px solid var(--border);
    }}
    @media (forced-colors: active) {{
      .ov-card.ov-live,
      section.transport-live {{
        border: 2px solid Highlight;
      }}
      .ov-card.ov-off,
      section.transport-disabled {{
        border: 1px dashed GrayText;
      }}
    }}
  </style>
</head>
<body>
  <header>
    <div class="logo">📡</div>
    <div>
      <h1>{call_escaped} — Winlink RMS Gateway</h1>
      <p id="header-sub">{header_sub_text}</p>
    </div>
    <div class="header-controls">
      <label class="beacon-toggle" for="beacon-enabled-toggle" title="Check or uncheck to start or stop VHF AX.25 RF station ID beacons">
        <input type="checkbox" id="beacon-enabled-toggle" {beacon_checked}>
        <span>AX.25 RF ID</span>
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
        <div class="label">Running Transports</div>
        <div class="value" id="stat-active-transports">{active_transports_count}</div>
        <div class="sub" id="stat-active-transports-sub">{active_transports_sub}</div>
      </div>
      <div class="stat-card">
        <div class="label">Active Sessions</div>
        <div class="value" id="active-count">{active_count}</div>
        <div class="sub">concurrent connections</div>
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

    <section id="transport-overview-section" aria-labelledby="transport-overview-heading">
      <h2 id="transport-overview-heading">
        🧭 Gateway Transports Overview
        <span class="mono muted" style="margin-left:auto;font-size:11px;font-weight:400;text-transform:none;letter-spacing:0">Active transports expand below · disabled transports are collapsed</span>
      </h2>
      <div class="transport-overview-grid">
        <div id="ov-card-ax25" class="ov-card {ax25_ov_cls}">
          <div class="ov-card-head">
            <span class="ov-card-title">📻 Direwolf AX.25</span>
            <span id="ov-badge-ax25" class="badge {ax25_ov_badge}">{ax25_ov_txt}</span>
          </div>
          <div id="ov-detail-ax25" class="ov-card-detail">{ax25_ov_detail}</div>
          <div class="ov-card-foot">
            <span id="ov-meta-ax25" class="mono muted" style="font-size:11px">{ax25_winlink_txt}</span>
            <button type="button" class="ov-config-btn" data-open-cp="ax25">Configure</button>
          </div>
        </div>
        <div id="ov-card-mercury" class="ov-card {m_ov_cls}">
          <div class="ov-card-head">
            <span class="ov-card-title">🪐 Mercury</span>
            <span id="ov-badge-mercury" class="badge {m_ov_badge}">{m_ov_txt}</span>
          </div>
          <div id="ov-detail-mercury" class="ov-card-detail">{m_ov_detail}</div>
          <div class="ov-card-foot">
            <span id="ov-meta-mercury" class="mono muted" style="font-size:11px">{m_winlink_txt}</span>
            <button type="button" class="ov-config-btn" data-open-cp="mercury">Configure</button>
          </div>
        </div>
        <div id="ov-card-ultra" class="ov-card {u_ov_cls}">
          <div class="ov-card-head">
            <span class="ov-card-title">⚡ ProjectUltra</span>
            <span id="ov-badge-ultra" class="badge {u_ov_badge}">{u_ov_txt}</span>
          </div>
          <div id="ov-detail-ultra" class="ov-card-detail">{u_ov_detail}</div>
          <div class="ov-card-foot">
            <span id="ov-meta-ultra" class="mono muted" style="font-size:11px">HF/VHF ARQ</span>
            <button type="button" class="ov-config-btn" data-open-cp="ultra">Configure</button>
          </div>
        </div>
        <div id="ov-card-ardop" class="ov-card {a_ov_cls}">
          <div class="ov-card-head">
            <span class="ov-card-title">📶 ARDOP</span>
            <span id="ov-badge-ardop" class="badge {a_ov_badge}">{a_ov_txt}</span>
          </div>
          <div id="ov-detail-ardop" class="ov-card-detail">{a_ov_detail}</div>
          <div class="ov-card-foot">
            <span id="ov-meta-ardop" class="mono muted" style="font-size:11px">{a_winlink_txt}</span>
            <button type="button" class="ov-config-btn" data-open-cp="ardop">Configure</button>
          </div>
        </div>
      </div>
    </section>

    <div id="active-transports-container">
{active_sections_html}
    </div>
    <section id="active-transports-empty" {active_empty_hidden_attr}>
      <div class="empty">No transports are currently enabled. Open <strong>Control Panel</strong> to enable a transport.</div>
    </section>

    <details id="inactive-transports-details" {inactive_hidden_attr}>
      <summary id="inactive-transports-summary">{inactive_summary_text}</summary>
      <div id="inactive-transports-list" class="inactive-transports-list">
{inactive_sections_html}
      </div>
    </details>

    <section id="channels-section" aria-labelledby="channels-heading">
      <h2 id="channels-heading">
        🌐 Online Winlink Channels
        <span class="count-badge" id="channels-count-badge">0</span>
        <button type="button" id="report-all-channels-btn" class="cp-action-btn" style="margin-left:auto">Report All Now</button>
      </h2>
      <div tabindex="0" role="region" aria-labelledby="channels-heading" class="table-wrapper">
        <table id="channels-table">
          <thead>
            <tr>
              <th scope="col">Transport</th>
              <th scope="col">Callsign</th>
              <th scope="col">Frequency</th>
              <th scope="col">Mode / Service</th>
              <th scope="col">Status</th>
              <th scope="col">Action</th>
            </tr>
          </thead>
          <tbody id="channels-tbody">
            <tr><td colspan="6" class="empty">Loading channels…</td></tr>
          </tbody>
        </table>
      </div>
      <div id="channels-footnote" class="channels-footnote" hidden></div>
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
        <span id="frame-updated" style="margin-left:auto;font-size:11px;font-weight:400;color:var(--muted);text-transform:none;letter-spacing:0"></span>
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

        <div class="cp-group">
          <div class="cp-group-title">
            <span>🪐 Rhizomatica Mercury (mercuryv2)</span>
          </div>
          <div class="cp-row">
            <label class="cp-check-label" for="cp-mercury-enabled">
              <input type="checkbox" id="cp-mercury-enabled" name="mercury_enabled" {m_en_chk}>
              <span>Enable Mercury network TNC transport</span>
            </label>
          </div>
          <div class="cp-row">
            <div class="cp-field">
              <label for="cp-mercury-host">TNC Host / IP</label>
              <input type="text" id="cp-mercury-host" name="mercury_host" class="cp-input" autocorrect="off" autocapitalize="off" spellcheck="false" value="{m_host_esc}" required>
            </div>
            <div class="cp-field" style="max-width:105px">
              <label for="cp-mercury-port">Ctrl Port</label>
              <input type="number" id="cp-mercury-port" name="mercury_port" class="cp-input" min="1" max="65535" step="1" value="{m_port}" required>
            </div>
            <div class="cp-field" style="max-width:110px">
              <label for="cp-mercury-data-port">Data Port</label>
              <input type="number" id="cp-mercury-data-port" name="mercury_data_port" class="cp-input" min="1" max="65535" step="1" placeholder="port+1" value="{m_exp_dp_val}">
            </div>
            <div class="cp-field" style="max-width:110px">
              <label for="cp-mercury-bcast-port">Bcast KISS</label>
              <input type="number" id="cp-mercury-bcast-port" name="mercury_bcast_port" class="cp-input" min="1" max="65535" step="1" placeholder="auto" value="{m_exp_bp_val}">
            </div>
          </div>
          <div class="cp-row">
            <div class="cp-field">
              <label for="cp-mercury-callsign">MYCALL Callsign</label>
              <input type="text" id="cp-mercury-callsign" name="mercury_callsign" class="cp-input" maxlength="12" autocorrect="off" spellcheck="false" value="{m_call_esc}" required>
            </div>
            <div class="cp-field">
              <label for="cp-mercury-bandwidth">Bandwidth</label>
              <select id="cp-mercury-bandwidth" name="mercury_bandwidth_hz" class="cp-input">
                <option value="500" {mbw500}>500 Hz (Mode 53)</option>
                <option value="2300" {mbw2300}>2300 Hz (Mode 50)</option>
                <option value="2750" {mbw2750}>2750 Hz (Mode 54)</option>
              </select>
            </div>
            <div class="cp-field">
              <label for="cp-mercury-frequency-mhz">Center Freq (MHz)</label>
              <input type="number" id="cp-mercury-frequency-mhz" name="mercury_frequency_mhz" class="cp-input" min="0" max="1300" step="0.0001" value="{m_freq_mhz:.4f}">
            </div>
          </div>
          <div class="cp-row">
            <div class="cp-field">
              <label for="cp-mercury-secondary-callsigns">Secondary Callsigns</label>
              <input type="text" id="cp-mercury-secondary-callsigns" name="mercury_secondary_callsigns" class="cp-input" autocorrect="off" spellcheck="false" value="{m_sec_val}">
            </div>
            <div class="cp-field" style="max-width:120px">
              <label for="cp-mercury-service-code">ServiceCode</label>
              <input type="text" id="cp-mercury-service-code" name="mercury_service_code" class="cp-input" maxlength="16" value="{m_svc_esc}">
            </div>
            <div class="cp-field" style="max-width:95px">
              <label for="cp-mercury-power-watts">Power (W)</label>
              <input type="number" id="cp-mercury-power-watts" name="mercury_power_watts" class="cp-input" min="0" max="1500" value="{m_power}">
            </div>
          </div>
          <div class="cp-row">
            <div class="cp-field">
              <label for="cp-mercury-beacon-mode">RF Beacon Mode</label>
              <select id="cp-mercury-beacon-mode" name="mercury_beacon_mode" class="cp-input">
                <option value="station" {mbm_st}>STATION L2 (Bcast KISS)</option>
                <option value="cqframe" {mbm_cq}>CQFRAME (Control Port)</option>
                <option value="native" {mbm_na}>Native (mercury.ini)</option>
                <option value="off" {mbm_of}>Off</option>
              </select>
            </div>
            <div class="cp-field" style="max-width:130px">
              <label for="cp-mercury-beacon-mins">RF Interval (m)</label>
              <input type="number" id="cp-mercury-beacon-mins" name="mercury_beacon_mins" class="cp-input" min="5" max="120" value="{m_bmins}">
            </div>
            <div class="cp-field" style="max-width:120px">
              <label for="cp-mercury-rig-group">Rig Group</label>
              <input type="text" id="cp-mercury-rig-group" name="mercury_rig_group" class="cp-input" placeholder="e.g. ft991" value="{m_rig_esc}">
            </div>
          </div>
          <div class="cp-row">
            <label class="cp-check-label" for="cp-mercury-listen">
              <input type="checkbox" id="cp-mercury-listen" {m_ls_chk}>
              <span>Auto LISTEN ON</span>
            </label>
            <label class="cp-check-label" for="cp-mercury-cwid">
              <input type="checkbox" id="cp-mercury-cwid" {m_cw_chk}>
              <span>CWID (Station ID)</span>
            </label>
            <label class="cp-check-label" for="cp-mercury-busydet">
              <input type="checkbox" id="cp-mercury-busydet" {m_bd_chk}>
              <span>Busy Detect</span>
            </label>
            <label class="cp-check-label" for="cp-mercury-channel-report">
              <input type="checkbox" id="cp-mercury-channel-report" {m_ch_chk}>
              <span>Winlink Online Directory</span>
            </label>
            <label class="cp-check-label" for="cp-mercury-beacon-enabled">
              <input type="checkbox" id="cp-mercury-beacon-enabled" {m_bn_chk}>
              <span>Periodic RF Beacon</span>
            </label>
          </div>
        </div>

        <div class="cp-group">
          <div class="cp-group-title">
            <span>📶 ARDOP Network Modem (ardopcf)</span>
          </div>
          <div class="cp-row">
            <label class="cp-check-label" for="cp-ardop-enabled">
              <input type="checkbox" id="cp-ardop-enabled" name="ardop_enabled" {a_en_chk}>
              <span>Enable ARDOP network TNC transport</span>
            </label>
          </div>
          <div class="cp-row">
            <div class="cp-field">
              <label for="cp-ardop-host">TNC Host / IP</label>
              <input type="text" id="cp-ardop-host" name="ardop_host" class="cp-input" autocorrect="off" autocapitalize="off" spellcheck="false" value="{a_host_esc}" required>
            </div>
            <div class="cp-field" style="max-width:115px">
              <label for="cp-ardop-port">Cmd Port</label>
              <input type="number" id="cp-ardop-port" name="ardop_port" class="cp-input" min="1" max="65535" step="1" value="{a_port}" required>
            </div>
            <div class="cp-field" style="max-width:120px">
              <label for="cp-ardop-data-port">Data Port</label>
              <input type="number" id="cp-ardop-data-port" name="ardop_data_port" class="cp-input" min="1" max="65535" step="1" placeholder="port+1" value="{a_exp_dp_val}">
            </div>
          </div>
          <div class="cp-row">
            <div class="cp-field">
              <label for="cp-ardop-callsign">MYCALL Callsign</label>
              <input type="text" id="cp-ardop-callsign" name="ardop_callsign" class="cp-input" maxlength="12" autocorrect="off" spellcheck="false" value="{a_call_esc}" required>
            </div>
            <div class="cp-field" style="max-width:115px">
              <label for="cp-ardop-grid">Grid Square</label>
              <input type="text" id="cp-ardop-grid" name="ardop_grid" class="cp-input" maxlength="8" autocorrect="off" spellcheck="false" value="{a_grid_esc}" required>
            </div>
            <div class="cp-field">
              <label for="cp-ardop-bw">ARQBW</label>
              <select id="cp-ardop-bw" name="ardop_arq_bw" class="cp-input">
                <option value="200MAX" {"selected" if a_bw == "200MAX" else ""}>200MAX (Mode 40)</option>
                <option value="500MAX" {"selected" if a_bw == "500MAX" else ""}>500MAX (Mode 41)</option>
                <option value="1000MAX" {"selected" if a_bw == "1000MAX" else ""}>1000MAX (Mode 42)</option>
                <option value="2000MAX" {"selected" if a_bw == "2000MAX" else ""}>2000MAX (Mode 43)</option>
                <option value="200FORCED" {"selected" if a_bw == "200FORCED" else ""}>200FORCED</option>
                <option value="500FORCED" {"selected" if a_bw == "500FORCED" else ""}>500FORCED</option>
                <option value="1000FORCED" {"selected" if a_bw == "1000FORCED" else ""}>1000FORCED</option>
                <option value="2000FORCED" {"selected" if a_bw == "2000FORCED" else ""}>2000FORCED</option>
              </select>
            </div>
          </div>
          <div class="cp-row">
            <div class="cp-field">
              <label for="cp-ardop-frequency-mhz">Center Freq (MHz)</label>
              <input type="number" id="cp-ardop-frequency-mhz" name="ardop_frequency_mhz" class="cp-input" min="0" max="1300" step="0.0001" value="{a_freq_mhz:.4f}">
            </div>
            <div class="cp-field" style="max-width:115px">
              <label for="cp-ardop-cwid">CWID</label>
              <select id="cp-ardop-cwid" name="ardop_cwid" class="cp-input">
                <option value="TRUE" {"selected" if a_cwid == "TRUE" else ""}>TRUE (FSK)</option>
                <option value="ONOFF" {"selected" if a_cwid == "ONOFF" else ""}>ONOFF</option>
                <option value="FALSE" {"selected" if a_cwid == "FALSE" else ""}>FALSE</option>
              </select>
            </div>
            <div class="cp-field" style="max-width:100px">
              <label for="cp-ardop-busydet">BusyDet</label>
              <input type="number" id="cp-ardop-busydet" name="ardop_busydet" class="cp-input" min="0" max="10" value="{a_busydet}">
            </div>
            <div class="cp-field" style="max-width:105px">
              <label for="cp-ardop-drivelevel">Drive (opt)</label>
              <input type="number" id="cp-ardop-drivelevel" name="ardop_drivelevel" class="cp-input" min="0" max="100" placeholder="default" value="{a_drive_val}">
            </div>
          </div>
          <div class="cp-row">
            <div class="cp-field">
              <label for="cp-ardop-aux-callsigns">MYAUX Callsigns</label>
              <input type="text" id="cp-ardop-aux-callsigns" name="ardop_aux_callsigns" class="cp-input" autocorrect="off" spellcheck="false" value="{a_aux_val}">
            </div>
            <div class="cp-field" style="max-width:110px">
              <label for="cp-ardop-timeout">ARQ Timeout</label>
              <input type="number" id="cp-ardop-timeout" name="ardop_arq_timeout_secs" class="cp-input" min="30" max="240" value="{a_timeout}">
            </div>
            <div class="cp-field" style="max-width:105px">
              <label for="cp-ardop-service-code">ServiceCode</label>
              <input type="text" id="cp-ardop-service-code" name="ardop_service_code" class="cp-input" maxlength="16" value="{a_svc_esc}">
            </div>
          </div>
          <div class="cp-row">
            <div class="cp-field" style="max-width:105px">
              <label for="cp-ardop-power-watts">Power (W)</label>
              <input type="number" id="cp-ardop-power-watts" name="ardop_power_watts" class="cp-input" min="0" max="1500" value="{a_power}">
            </div>
            <div class="cp-field" style="max-width:130px">
              <label for="cp-ardop-beacon-mins">SENDID Int (m)</label>
              <input type="number" id="cp-ardop-beacon-mins" name="ardop_beacon_mins" class="cp-input" min="5" max="120" value="{a_bmins}">
            </div>
            <div class="cp-field">
              <label for="cp-ardop-rig-group">Rig Group</label>
              <input type="text" id="cp-ardop-rig-group" name="ardop_rig_group" class="cp-input" placeholder="e.g. ft991" value="{a_rig_esc}">
            </div>
          </div>
          <div class="cp-row">
            <label class="cp-check-label" for="cp-ardop-listen">
              <input type="checkbox" id="cp-ardop-listen" {a_ls_chk}>
              <span>Auto LISTEN TRUE</span>
            </label>
            <label class="cp-check-label" for="cp-ardop-channel-report">
              <input type="checkbox" id="cp-ardop-channel-report" {a_ch_chk}>
              <span>Winlink Online Directory</span>
            </label>
            <label class="cp-check-label" for="cp-ardop-beacon-enabled">
              <input type="checkbox" id="cp-ardop-beacon-enabled" {a_bn_chk}>
              <span>Periodic SENDID Beacon</span>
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
    <a href="/api/channels" style="color: var(--muted);">/api/channels (JSON)</a> ·
    <a href="/api/ultra/status" style="color: var(--muted);">/api/ultra/status</a> ·
    <a href="/api/mercury/status" style="color: var(--muted);">/api/mercury/status</a> ·
    <a href="/api/ardop/status" style="color: var(--muted);">/api/ardop/status</a> ·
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
      if (s.transport === 'mercury') {{
        const bw = s.bandwidth_hz ? ` BW${{s.bandwidth_hz}}` : '';
        return `<span class="badge badge-mercury">Mercury${{bw}}</span>`;
      }}
      if (s.transport === 'ardop') {{
        const bw = s.bandwidth_hz ? ` ${{s.bandwidth_hz}}Hz` : '';
        return `<span class="badge badge-ardop">ARDOP${{bw}}</span>`;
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

    const cpMercuryEnabled = document.getElementById('cp-mercury-enabled');
    const cpMercuryHost = document.getElementById('cp-mercury-host');
    const cpMercuryPort = document.getElementById('cp-mercury-port');
    const cpMercuryDataPort = document.getElementById('cp-mercury-data-port');
    const cpMercuryBcastPort = document.getElementById('cp-mercury-bcast-port');
    const cpMercuryCallsign = document.getElementById('cp-mercury-callsign');
    const cpMercuryBandwidth = document.getElementById('cp-mercury-bandwidth');
    const cpMercuryFreqMhz = document.getElementById('cp-mercury-frequency-mhz');
    const cpMercurySecondary = document.getElementById('cp-mercury-secondary-callsigns');
    const cpMercuryServiceCode = document.getElementById('cp-mercury-service-code');
    const cpMercuryPowerWatts = document.getElementById('cp-mercury-power-watts');
    const cpMercuryBeaconMode = document.getElementById('cp-mercury-beacon-mode');
    const cpMercuryBeaconMins = document.getElementById('cp-mercury-beacon-mins');
    const cpMercuryRigGroup = document.getElementById('cp-mercury-rig-group');
    const cpMercuryListen = document.getElementById('cp-mercury-listen');
    const cpMercuryCwid = document.getElementById('cp-mercury-cwid');
    const cpMercuryBusydet = document.getElementById('cp-mercury-busydet');
    const cpMercuryChanReport = document.getElementById('cp-mercury-channel-report');
    const cpMercuryBeaconEnabled = document.getElementById('cp-mercury-beacon-enabled');

    const cpArdopEnabled = document.getElementById('cp-ardop-enabled');
    const cpArdopHost = document.getElementById('cp-ardop-host');
    const cpArdopPort = document.getElementById('cp-ardop-port');
    const cpArdopDataPort = document.getElementById('cp-ardop-data-port');
    const cpArdopCallsign = document.getElementById('cp-ardop-callsign');
    const cpArdopGrid = document.getElementById('cp-ardop-grid');
    const cpArdopBw = document.getElementById('cp-ardop-bw');
    const cpArdopFreqMhz = document.getElementById('cp-ardop-frequency-mhz');
    const cpArdopCwid = document.getElementById('cp-ardop-cwid');
    const cpArdopBusydet = document.getElementById('cp-ardop-busydet');
    const cpArdopDrivelevel = document.getElementById('cp-ardop-drivelevel');
    const cpArdopAux = document.getElementById('cp-ardop-aux-callsigns');
    const cpArdopTimeout = document.getElementById('cp-ardop-timeout');
    const cpArdopServiceCode = document.getElementById('cp-ardop-service-code');
    const cpArdopPowerWatts = document.getElementById('cp-ardop-power-watts');
    const cpArdopBeaconMins = document.getElementById('cp-ardop-beacon-mins');
    const cpArdopRigGroup = document.getElementById('cp-ardop-rig-group');
    const cpArdopListen = document.getElementById('cp-ardop-listen');
    const cpArdopChanReport = document.getElementById('cp-ardop-channel-report');
    const cpArdopBeaconEnabled = document.getElementById('cp-ardop-beacon-enabled');

    let latestGatewayState = {_safe_inline_json(initial_gateway_state)};
    let latestUltraStatus = {_safe_inline_json(u)};
    let latestMercuryStatus = {_safe_inline_json(m)};
    let latestArdopStatus = {_safe_inline_json(a)};
    let lastLayoutSignature = '';

    function setSectionButtonsDisabled(sectionEl, disabled) {{
      if (!sectionEl) return;
      sectionEl.querySelectorAll('.ultra-actions button').forEach((btn) => {{
        btn.disabled = Boolean(disabled);
      }});
    }}

    function fmtHfFreqPair(centerHz, dialHz) {{
      if (!centerHz) return '—';
      const ctr = (centerHz / 1000000).toFixed(4);
      const d = dialHz || (centerHz >= 1500 ? centerHz - 1500 : 0);
      return d ? `${{(d / 1000000).toFixed(4)}} MHz USB (${{ctr}} ctr)` : `${{ctr}} MHz`;
    }}

    function updateOverviewCard(key, enabled, connected, detailText, metaText) {{
      const card = document.getElementById(`ov-card-${{key}}`);
      const badge = document.getElementById(`ov-badge-${{key}}`);
      const detail = document.getElementById(`ov-detail-${{key}}`);
      const meta = document.getElementById(`ov-meta-${{key}}`);
      if (card) {{
        card.className = `ov-card ${{!enabled ? 'ov-off' : connected ? 'ov-live' : 'ov-warn'}}`;
      }}
      if (badge) {{
        if (!enabled) {{
          badge.className = 'badge badge-closed';
          badge.textContent = '○ OFF';
        }} else if (connected) {{
          badge.className = 'badge badge-active';
          badge.textContent = '● LIVE';
        }} else {{
          badge.className = 'badge badge-dm';
          badge.textContent = '▲ RECONNECTING';
        }}
      }}
      if (detail) detail.textContent = detailText;
      if (meta && metaText !== undefined) meta.textContent = metaText;
    }}

    function renderAx25Card() {{
      const g = latestGatewayState;
      const connBadge = document.getElementById('ax25-conn-badge');
      const epLabel = document.getElementById('ax25-endpoint-label');
      const freqHdr = document.getElementById('ax25-freq-header');
      const callPill = document.getElementById('ax25-call-pill');
      const beaconPill = document.getElementById('ax25-beacon-pill');
      const winlinkPill = document.getElementById('ax25-winlink-pill');
      const freqVal = document.getElementById('ax25-freq-val');
      const baudVal = document.getElementById('ax25-baud-val');
      const kissVal = document.getElementById('ax25-kiss-val');
      const pwrVal = document.getElementById('ax25-power-val');
      const mhz = ((g.frequency_hz || 0) / 1000000).toFixed(4);
      const mins = Math.max(1, Math.round((g.beacon_interval_secs || 540) / 60));

      if (connBadge) {{
        if (!g.kiss_enabled) {{ connBadge.className = 'badge badge-closed'; connBadge.textContent = 'DISABLED'; }}
        else if (g.kiss_connected) {{ connBadge.className = 'badge badge-active'; connBadge.textContent = 'CONNECTED'; }}
        else {{ connBadge.className = 'badge badge-dm'; connBadge.textContent = 'DISCONNECTED'; }}
      }}
      if (epLabel) epLabel.textContent = `${{g.kiss_host}}:${{g.kiss_port}}`;
      if (freqHdr) freqHdr.textContent = `${{mhz}} MHz · ${{g.baud_rate || 1200}} bd`;
      if (callPill) callPill.textContent = `${{{_safe_inline_json(callsign.upper())}}} · PKT${{g.baud_rate || 1200}}`;
      if (beaconPill) {{
        beaconPill.textContent = g.beacon_enabled ? `RF ID: ON · ${{mins}}m` : 'RF ID: OFF';
        beaconPill.className = `badge ${{g.beacon_enabled ? 'badge-ui' : 'badge-rr'}}`;
      }}
      if (winlinkPill) {{
        winlinkPill.textContent = g.channel_report_enabled ? 'WINLINK: ON' : 'WINLINK: OFF';
        winlinkPill.className = `badge ${{g.channel_report_enabled ? 'badge-sabm' : 'badge-rr'}}`;
      }}
      if (freqVal) freqVal.textContent = `${{mhz}} MHz`;
      if (baudVal) baudVal.textContent = `AFSK ${{g.baud_rate || 1200}} bd`;
      if (kissVal) kissVal.textContent = `${{g.kiss_host}}:${{g.kiss_port}}`;
      if (pwrVal) pwrVal.textContent = `${{g.power_watts || 10}} W`;
    }}

    function syncTransportLayout() {{
      renderAx25Card();
      const g = latestGatewayState;
      const m = latestMercuryStatus || {{}};
      const u = latestUltraStatus || {{}};
      const a = latestArdopStatus || {{}};

      const ax25On = Boolean(g.kiss_enabled);
      const ax25Conn = Boolean(ax25On && g.kiss_connected);
      const mOn = Boolean(m.enabled);
      const mConn = Boolean(mOn && m.connected);
      const uOn = Boolean(u.enabled);
      const uConn = Boolean(uOn && u.connected);
      const aOn = Boolean(a.enabled);
      const aConn = Boolean(aOn && a.connected);

      const ax25Mhz = ((g.frequency_hz || 0) / 1000000).toFixed(4);
      const mDialHz = m.dial_frequency_hz || (m.frequency_hz >= 1500 ? m.frequency_hz - 1500 : 0);
      const aDialHz = a.frequency_hz >= 1500 ? a.frequency_hz - 1500 : 0;

      updateOverviewCard(
        'ax25',
        ax25On,
        ax25Conn,
        ax25On ? `${{ax25Mhz}} MHz · PKT${{g.baud_rate || 1200}} · ${{g.kiss_host}}:${{g.kiss_port}}` : 'Disabled — not listening',
        g.channel_report_enabled ? 'WINLINK: ON' : 'WINLINK: OFF',
      );
      updateOverviewCard(
        'mercury',
        mOn,
        mConn,
        mOn
          ? (mDialHz ? `${{(mDialHz / 1000000).toFixed(4)}} MHz USB · BW${{m.bandwidth_hz || 2300}}` : `BW${{m.bandwidth_hz || 2300}} · ${{m.host}}:${{m.port}}`)
          : 'Disabled — not listening',
        m.channel_report_enabled ? `WINLINK: ${{m.service_code || 'MERCURY'}}` : 'WINLINK: OFF',
      );
      updateOverviewCard(
        'ultra',
        uOn,
        uConn,
        uOn ? `BW${{u.bandwidth_hz || 2300}} · ${{u.host}}:${{u.port}}` : 'Disabled — not listening',
        'HF/VHF ARQ',
      );
      updateOverviewCard(
        'ardop',
        aOn,
        aConn,
        aOn
          ? (aDialHz ? `${{(aDialHz / 1000000).toFixed(4)}} MHz USB · ${{a.arq_bw || '2000MAX'}}` : `${{a.arq_bw || '2000MAX'}} · ${{a.host}}:${{a.port}}`)
          : 'Disabled — not listening',
        a.channel_report_enabled ? `WINLINK: ${{a.service_code || 'PUBLIC'}}` : 'WINLINK: OFF',
      );

      const items = [
        {{ id: 'ax25-section', label: 'AX.25', on: ax25On, conn: ax25Conn }},
        {{ id: 'mercury-section', label: 'Mercury', on: mOn, conn: mConn }},
        {{ id: 'ultra-section', label: 'ProjectUltra', on: uOn, conn: uConn }},
        {{ id: 'ardop-section', label: 'ARDOP', on: aOn, conn: aConn }},
      ];

      const layoutSig = items.map(it => `${{it.id}}:${{it.on ? 1 : 0}}:${{it.conn ? 1 : 0}}`).join('|');
      const activeNames = [];
      const inactiveNames = [];
      items.forEach((it) => {{
        if (it.on) activeNames.push(it.label);
        else inactiveNames.push(it.label);
      }});

      if (layoutSig !== lastLayoutSignature) {{
        lastLayoutSignature = layoutSig;
        const activeBox = document.getElementById('active-transports-container');
        const inactiveDetails = document.getElementById('inactive-transports-details');
        const inactiveList = document.getElementById('inactive-transports-list');
        const inactiveSummary = document.getElementById('inactive-transports-summary');
        const emptyBox = document.getElementById('active-transports-empty');

        items.forEach((it) => {{
          const sec = document.getElementById(it.id);
          if (!sec) return;
          sec.className = `transport-section ${{!it.on ? 'transport-disabled' : it.conn ? 'transport-live' : 'transport-warn'}}`;
          setSectionButtonsDisabled(sec, !it.on);
          const targetParent = it.on ? activeBox : inactiveList;
          if (targetParent && sec.parentElement !== targetParent) {{
            targetParent.appendChild(sec);
          }}
        }});

        if (emptyBox) emptyBox.hidden = activeNames.length > 0;
        if (inactiveDetails) inactiveDetails.hidden = inactiveNames.length === 0;
        if (inactiveSummary) {{
          inactiveSummary.textContent = inactiveNames.length
            ? `Disabled Transports (${{inactiveNames.length}}): ${{inactiveNames.join(', ')}}`
            : 'Disabled Transports (0)';
        }}
      }}

      const statVal = document.getElementById('stat-active-transports');
      const statSub = document.getElementById('stat-active-transports-sub');
      if (statVal) statVal.textContent = `${{activeNames.length}} / 4`;
      if (statSub) statSub.textContent = activeNames.length ? activeNames.join(' · ') : 'All transports disabled';

      const hdrParts = [];
      if (ax25On) hdrParts.push(`AX.25 ${{ax25Mhz}} MHz (${{g.baud_rate || 1200}} bd)`);
      if (mOn) hdrParts.push(`Mercury ${{mDialHz ? `${{(mDialHz / 1000000).toFixed(4)}} MHz USB` : `BW${{m.bandwidth_hz || 2300}}`}}`);
      if (uOn) hdrParts.push(`ProjectUltra BW${{u.bandwidth_hz || 2300}}`);
      if (aOn) hdrParts.push(`ARDOP ${{aDialHz ? `${{(aDialHz / 1000000).toFixed(4)}} MHz USB` : (a.arq_bw || '2000MAX')}}`);
      const subEl = document.getElementById('header-sub');
      if (subEl) {{
        subEl.textContent = hdrParts.length
          ? `${{hdrParts.join(' · ')}} · ${{g.grid_square || ''}}`
          : `No active transports · ${{g.grid_square || ''}}`;
      }}
    }}

    document.getElementById('ax25-send-id-btn')?.addEventListener('click', async () => {{
      try {{
        await fetchWithTimeout('/api/beacon/send', {{ method: 'POST' }});
        refreshGwEvents();
      }} catch (e) {{ /* skip transient */ }}
    }});

    document.querySelectorAll('.ov-config-btn').forEach((btn) => {{
      btn.addEventListener('click', async () => {{
        clearFeedback();
        try {{
          const resp = await fetchWithTimeout('/api/settings');
          if (resp.ok) applySettingsToUI(await resp.json());
        }} catch (e) {{ /* use current values */ }}
        modal.showModal();
        const targetKey = btn.dataset.openCp;
        const focusMap = {{
          ax25: 'cp-beacon-enabled',
          mercury: 'cp-mercury-enabled',
          ultra: 'cp-ultra-enabled',
          ardop: 'cp-ardop-enabled',
        }};
        const focusEl = document.getElementById(focusMap[targetKey] || 'cp-beacon-enabled');
        if (focusEl) {{
          focusEl.scrollIntoView({{ block: 'center' }});
          focusEl.focus();
        }}
      }});
    }});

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
      if (verLabel) verLabel.textContent = (u.enabled && u.tnc_version) ? `v${{u.tnc_version}}` : '—';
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
      syncTransportLayout();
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

    // ── Mercury UI helpers & actions ──────────────────────────────────────────
    function applyMercuryToForm(m) {{
      if (!m) return;
      cpMercuryEnabled.checked = Boolean(m.enabled);
      if (m.host) cpMercuryHost.value = m.host;
      if (m.port) cpMercuryPort.value = m.port;
      cpMercuryDataPort.value = m.explicit_data_port != null ? m.explicit_data_port : '';
      cpMercuryBcastPort.value = m.explicit_bcast_port != null ? m.explicit_bcast_port : '';
      if (m.callsign) cpMercuryCallsign.value = m.callsign;
      if (m.bandwidth_hz) cpMercuryBandwidth.value = String(m.bandwidth_hz);
      cpMercuryFreqMhz.value = ((m.frequency_hz || 0) / 1000000).toFixed(4);
      cpMercurySecondary.value = Array.isArray(m.secondary_callsigns) ? m.secondary_callsigns.join(', ') : '';
      if (m.service_code) cpMercuryServiceCode.value = m.service_code;
      if (typeof m.power_watts === 'number') cpMercuryPowerWatts.value = m.power_watts;
      if (m.beacon_mode) cpMercuryBeaconMode.value = m.beacon_mode;
      if (m.beacon_interval_secs) cpMercuryBeaconMins.value = Math.max(5, Math.round(m.beacon_interval_secs / 60));
      cpMercuryRigGroup.value = m.rig_group || '';
      cpMercuryListen.checked = Boolean(m.listen_enabled);
      cpMercuryCwid.checked = Boolean(m.cwid);
      cpMercuryBusydet.checked = Boolean(m.busy_detect);
      cpMercuryChanReport.checked = Boolean(m.channel_report_enabled);
      cpMercuryBeaconEnabled.checked = Boolean(m.beacon_enabled);
    }}

    function renderMercuryStatus(m) {{
      if (!m) return;
      latestMercuryStatus = m;
      const t = m.telemetry || {{}};
      const c = m.counters || {{}};
      const connBadge = document.getElementById('mercury-conn-badge');
      const epLabel = document.getElementById('mercury-endpoint-label');
      const verLabel = document.getElementById('mercury-version-label');
      const statePill = document.getElementById('mercury-state-pill');
      const listenPill = document.getElementById('mercury-listen-pill');
      const pttPill = document.getElementById('mercury-ptt-pill');
      const busyPill = document.getElementById('mercury-busy-pill');
      const callPill = document.getElementById('mercury-call-pill');
      const beaconPill = document.getElementById('mercury-beacon-pill');
      const listenBtn = document.getElementById('mercury-listen-toggle-btn');
      const errBanner = document.getElementById('mercury-error-banner');

      if (connBadge) {{
        if (!m.enabled) {{ connBadge.className = 'badge badge-closed'; connBadge.textContent = 'DISABLED'; }}
        else if (m.connected) {{ connBadge.className = 'badge badge-active'; connBadge.textContent = 'CONNECTED'; }}
        else {{ connBadge.className = 'badge badge-dm'; connBadge.textContent = 'DISCONNECTED'; }}
      }}
      if (epLabel) epLabel.textContent = `${{m.host}}:${{m.port}}/${{m.data_port}} (bcast :${{m.bcast_port}})`;
      if (verLabel) verLabel.textContent = (m.enabled && m.tnc_version) ? m.tnc_version : '—';
      if (statePill) {{
        const st = t.state || 'DISCONNECTED';
        statePill.textContent = `STATE: ${{st}}`;
        statePill.className = `badge ${{st === 'CONNECTED' ? 'badge-active' : st === 'CONNECTING' ? 'badge-disc' : 'badge-rr'}}`;
      }}
      if (listenPill) {{
        const listening = Boolean(m.connected && t.listen);
        listenPill.textContent = listening ? 'LISTEN: ON' : 'LISTEN: OFF';
        listenPill.className = `badge ${{listening ? 'badge-sabm' : 'badge-rr'}}`;
      }}
      if (listenBtn) listenBtn.textContent = m.listen_enabled ? 'Listen OFF' : 'Listen ON';
      if (pttPill) {{
        pttPill.textContent = t.ptt ? 'PTT: TX' : 'PTT: RX';
        pttPill.className = `badge ${{t.ptt ? 'badge-dm' : 'badge-rr'}}`;
      }}
      if (busyPill) {{
        busyPill.textContent = t.busy ? 'CHANNEL: BUSY' : 'CHANNEL: CLEAR';
        busyPill.className = `badge ${{t.busy ? 'badge-disc' : 'badge-rr'}}`;
      }}
      if (callPill) callPill.textContent = `${{m.callsign}} · BW${{m.bandwidth_hz}}`;
      if (beaconPill) {{
        const bm = (m.beacon_mode || 'station').toUpperCase();
        beaconPill.textContent = m.beacon_enabled ? `RF BEACON: ${{bm}} ON` : `RF BEACON: ${{bm}}`;
        beaconPill.className = `badge ${{m.beacon_enabled ? 'badge-ui' : 'badge-rr'}}`;
      }}
      if (errBanner) {{
        if (m.last_error) {{ errBanner.textContent = m.last_error; errBanner.className = 'ultra-error-banner visible'; }}
        else {{ errBanner.textContent = ''; errBanner.className = 'ultra-error-banner'; }}
      }}
      const remoteEl = document.getElementById('mercury-remote');
      if (remoteEl) remoteEl.textContent = m.active_remote || t.remote_call || '—';
      const wfEl = document.getElementById('mercury-waveform');
      if (wfEl) wfEl.textContent = t.waveform || '—';
      const snrEl = document.getElementById('mercury-snr');
      if (snrEl) snrEl.textContent = (t.snr_valid && typeof t.snr_db === 'number') ? `${{t.snr_db.toFixed(1)}} dB` : '—';
      const bpsEl = document.getElementById('mercury-bitrate');
      if (bpsEl) bpsEl.textContent = t.bitrate_bps ? `${{t.bitrate_bps}} bps` : '—';
      const backlogEl = document.getElementById('mercury-backlog');
      if (backlogEl) backlogEl.textContent = fmtBytes(t.tx_backlog_bytes || 0);
      const cntEl = document.getElementById('mercury-counts');
      if (cntEl) cntEl.textContent = `${{c.beacons_tx_total || 0}} / ${{c.sessions_total || 0}}`;
      const freqEl = document.getElementById('mercury-freq');
      if (freqEl) freqEl.textContent = fmtHfFreqPair(m.frequency_hz, m.dial_frequency_hz);
      const wlPill = document.getElementById('mercury-winlink-pill');
      if (wlPill) {{
        wlPill.textContent = m.channel_report_enabled ? `WINLINK: ${{m.service_code || 'MERCURY'}}` : 'WINLINK: OFF';
        wlPill.className = `badge ${{m.channel_report_enabled ? 'badge-sabm' : 'badge-rr'}}`;
      }}
      syncTransportLayout();
    }}

    async function refreshMercuryStatus() {{
      try {{
        const resp = await fetchWithTimeout('/api/mercury/status');
        if (!resp.ok) return;
        renderMercuryStatus(await resp.json());
      }} catch (e) {{ /* skip transient */ }}
    }}

    async function triggerMercuryAction(action) {{
      try {{
        const resp = await fetchWithTimeout('/api/mercury/action', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{ action }}),
        }}, 12000);
        const data = await resp.json().catch(() => ({{}}));
        if (data.mercury) renderMercuryStatus(data.mercury);
        if (resp.ok) {{
          refreshGwEvents();
        }} else if (data.error) {{
          const errBanner = document.getElementById('mercury-error-banner');
          if (errBanner) {{ errBanner.textContent = data.error; errBanner.className = 'ultra-error-banner visible'; }}
        }}
      }} catch (e) {{ /* skip transient */ }}
    }}

    document.getElementById('mercury-listen-toggle-btn').addEventListener('click', () => {{
      const next = (latestMercuryStatus && latestMercuryStatus.listen_enabled) ? 'listen_off' : 'listen_on';
      triggerMercuryAction(next);
    }});
    document.getElementById('mercury-beacon-now-btn').addEventListener('click', () => triggerMercuryAction('beacon_now'));
    document.getElementById('mercury-reconnect-btn').addEventListener('click', () => triggerMercuryAction('reconnect'));
    document.getElementById('mercury-disconnect-btn').addEventListener('click', () => triggerMercuryAction('disconnect'));
    document.getElementById('mercury-abort-btn').addEventListener('click', () => triggerMercuryAction('abort'));
    refreshMercuryStatus();
    setInterval(refreshMercuryStatus, 3000);

    // ── ARDOP UI helpers & actions ────────────────────────────────────────────
    function applyArdopToForm(a) {{
      if (!a) return;
      cpArdopEnabled.checked = Boolean(a.enabled);
      if (a.host) cpArdopHost.value = a.host;
      if (a.port) cpArdopPort.value = a.port;
      cpArdopDataPort.value = a.explicit_data_port != null ? a.explicit_data_port : '';
      if (a.callsign) cpArdopCallsign.value = a.callsign;
      if (a.grid_square) cpArdopGrid.value = a.grid_square;
      if (a.arq_bw) cpArdopBw.value = a.arq_bw;
      cpArdopFreqMhz.value = ((a.frequency_hz || 0) / 1000000).toFixed(4);
      if (a.cwid) cpArdopCwid.value = a.cwid;
      if (typeof a.busydet === 'number') cpArdopBusydet.value = a.busydet;
      cpArdopDrivelevel.value = a.drivelevel != null ? a.drivelevel : '';
      cpArdopAux.value = Array.isArray(a.aux_callsigns) ? a.aux_callsigns.join(', ') : '';
      if (a.arq_timeout_secs) cpArdopTimeout.value = a.arq_timeout_secs;
      if (a.service_code) cpArdopServiceCode.value = a.service_code;
      if (typeof a.power_watts === 'number') cpArdopPowerWatts.value = a.power_watts;
      if (a.beacon_interval_secs) cpArdopBeaconMins.value = Math.max(5, Math.round(a.beacon_interval_secs / 60));
      cpArdopRigGroup.value = a.rig_group || '';
      cpArdopListen.checked = Boolean(a.listen_enabled);
      cpArdopChanReport.checked = Boolean(a.channel_report_enabled);
      cpArdopBeaconEnabled.checked = Boolean(a.beacon_enabled);
    }}

    function renderArdopStatus(a) {{
      if (!a) return;
      latestArdopStatus = a;
      const t = a.telemetry || {{}};
      const c = a.counters || {{}};
      const connBadge = document.getElementById('ardop-conn-badge');
      const epLabel = document.getElementById('ardop-endpoint-label');
      const verLabel = document.getElementById('ardop-version-label');
      const statePill = document.getElementById('ardop-state-pill');
      const listenPill = document.getElementById('ardop-listen-pill');
      const pttPill = document.getElementById('ardop-ptt-pill');
      const busyPill = document.getElementById('ardop-busy-pill');
      const callPill = document.getElementById('ardop-call-pill');
      const cwidPill = document.getElementById('ardop-cwid-pill');
      const listenBtn = document.getElementById('ardop-listen-toggle-btn');
      const errBanner = document.getElementById('ardop-error-banner');

      if (connBadge) {{
        if (!a.enabled) {{ connBadge.className = 'badge badge-closed'; connBadge.textContent = 'DISABLED'; }}
        else if (a.connected) {{ connBadge.className = 'badge badge-active'; connBadge.textContent = 'CONNECTED'; }}
        else {{ connBadge.className = 'badge badge-dm'; connBadge.textContent = 'DISCONNECTED'; }}
      }}
      if (epLabel) epLabel.textContent = `${{a.host}}:${{a.port}}/${{a.data_port}}`;
      if (verLabel) verLabel.textContent = (a.enabled && a.tnc_version) ? a.tnc_version : '—';
      if (statePill) {{
        const st = t.state || 'DISC';
        statePill.textContent = `STATE: ${{st}}`;
        statePill.className = `badge ${{st === 'ISS' || st === 'IRS' ? 'badge-active' : st === 'DISC' ? 'badge-rr' : 'badge-disc'}}`;
      }}
      if (listenPill) {{
        const listening = Boolean(a.connected && t.listen);
        listenPill.textContent = listening ? 'LISTEN: TRUE' : 'LISTEN: FALSE';
        listenPill.className = `badge ${{listening ? 'badge-sabm' : 'badge-rr'}}`;
      }}
      if (listenBtn) listenBtn.textContent = a.listen_enabled ? 'Listen OFF' : 'Listen ON';
      if (pttPill) {{
        pttPill.textContent = t.ptt ? 'PTT: TX' : 'PTT: RX';
        pttPill.className = `badge ${{t.ptt ? 'badge-dm' : 'badge-rr'}}`;
      }}
      if (busyPill) {{
        busyPill.textContent = t.busy ? 'CHANNEL: BUSY' : 'CHANNEL: CLEAR';
        busyPill.className = `badge ${{t.busy ? 'badge-disc' : 'badge-rr'}}`;
      }}
      if (callPill) callPill.textContent = `${{a.callsign}} · ${{a.arq_bw}}`;
      if (cwidPill) cwidPill.textContent = `CWID: ${{a.cwid}}`;
      if (errBanner) {{
        if (a.last_error) {{ errBanner.textContent = a.last_error; errBanner.className = 'ultra-error-banner visible'; }}
        else {{ errBanner.textContent = ''; errBanner.className = 'ultra-error-banner'; }}
      }}
      const remoteEl = document.getElementById('ardop-remote');
      if (remoteEl) remoteEl.textContent = a.active_remote || t.remote_call || '—';
      const gridEl = document.getElementById('ardop-grid');
      if (gridEl) gridEl.textContent = a.grid_square || '—';
      const peaksEl = document.getElementById('ardop-peaks');
      if (peaksEl) peaksEl.textContent = (t.input_peak_min != null && t.input_peak_max != null) ? `${{t.input_peak_min}} / ${{t.input_peak_max}}` : '—';
      const backlogEl = document.getElementById('ardop-backlog');
      if (backlogEl) backlogEl.textContent = fmtBytes(t.tx_backlog_bytes || 0);
      const stEl = document.getElementById('ardop-last-status');
      if (stEl) stEl.textContent = t.last_status || t.last_id_frame || '—';
      const cntEl = document.getElementById('ardop-counts');
      if (cntEl) cntEl.textContent = `${{c.beacons_tx_total || 0}} / ${{c.sessions_total || 0}}`;
      const freqEl = document.getElementById('ardop-freq');
      if (freqEl) freqEl.textContent = fmtHfFreqPair(a.frequency_hz, 0);
      const wlPill = document.getElementById('ardop-winlink-pill');
      if (wlPill) {{
        wlPill.textContent = a.channel_report_enabled ? `WINLINK: ${{a.service_code || 'PUBLIC'}}` : 'WINLINK: OFF';
        wlPill.className = `badge ${{a.channel_report_enabled ? 'badge-sabm' : 'badge-rr'}}`;
      }}
      syncTransportLayout();
    }}

    async function refreshArdopStatus() {{
      try {{
        const resp = await fetchWithTimeout('/api/ardop/status');
        if (!resp.ok) return;
        renderArdopStatus(await resp.json());
      }} catch (e) {{ /* skip transient */ }}
    }}

    async function triggerArdopAction(action) {{
      try {{
        const resp = await fetchWithTimeout('/api/ardop/action', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{ action }}),
        }}, 12000);
        const data = await resp.json().catch(() => ({{}}));
        if (data.ardop) renderArdopStatus(data.ardop);
        if (resp.ok) {{
          refreshGwEvents();
        }} else if (data.error) {{
          const errBanner = document.getElementById('ardop-error-banner');
          if (errBanner) {{ errBanner.textContent = data.error; errBanner.className = 'ultra-error-banner visible'; }}
        }}
      }} catch (e) {{ /* skip transient */ }}
    }}

    document.getElementById('ardop-listen-toggle-btn').addEventListener('click', () => {{
      const next = (latestArdopStatus && latestArdopStatus.listen_enabled) ? 'listen_off' : 'listen_on';
      triggerArdopAction(next);
    }});
    document.getElementById('ardop-sendid-btn').addEventListener('click', () => triggerArdopAction('send_id'));
    document.getElementById('ardop-reconnect-btn').addEventListener('click', () => triggerArdopAction('reconnect'));
    document.getElementById('ardop-disconnect-btn').addEventListener('click', () => triggerArdopAction('disconnect'));
    document.getElementById('ardop-abort-btn').addEventListener('click', () => triggerArdopAction('abort'));
    refreshArdopStatus();
    setInterval(refreshArdopStatus, 3000);

    // ── Online Winlink Channels table ─────────────────────────────────────────
    function renderChannels(channels) {{
      const tbody = document.getElementById('channels-tbody');
      const badge = document.getElementById('channels-count-badge');
      const footnote = document.getElementById('channels-footnote');
      const allList = Array.isArray(channels) ? channels : [];
      const activeList = allList.filter(ch => ch.active !== false);
      const inactiveCount = allList.length - activeList.length;
      if (badge) badge.textContent = String(activeList.length);
      if (footnote) {{
        if (inactiveCount > 0) {{
          footnote.textContent = `${{inactiveCount}} inactive/disabled transport channel${{inactiveCount === 1 ? '' : 's'}} not shown in active listings.`;
          footnote.hidden = false;
        }} else {{
          footnote.textContent = '';
          footnote.hidden = true;
        }}
      }}
      if (!tbody) return;
      if (activeList.length === 0) {{
        tbody.innerHTML = '<tr><td colspan="6" class="empty">No online Winlink channels currently announced</td></tr>';
        return;
      }}
      tbody.innerHTML = activeList.map(ch => {{
        const sp = ch.spec || {{}};
        let freq = '—';
        if (sp.frequency_hz) {{
          const ctrMhz = (sp.frequency_hz / 1000000).toFixed(4);
          if ((ch.transport === 'mercury' || ch.transport === 'ardop') && sp.frequency_hz >= 1500) {{
            const usbMhz = ((sp.frequency_hz - 1500) / 1000000).toFixed(4);
            freq = `${{ctrMhz}} MHz ctr · ${{usbMhz}} USB`;
          }} else {{
            freq = `${{ctrMhz}} MHz`;
          }}
        }}
        const modeTxt = `${{escapeHtml(sp.mode_label || ('Mode ' + sp.mode_code))}} (${{escapeHtml(sp.service_code || 'PUBLIC')}})`;
        let statBadge = '<span class="badge badge-rr">PENDING</span>';
        if (ch.last_error) {{
          statBadge = `<span class="badge badge-dm" title="${{escapeHtml(ch.last_error)}}">▲ ERROR</span>`;
        }} else if (ch.last_success_ts) {{
          const tStr = new Date(ch.last_success_ts * 1000).toLocaleTimeString();
          statBadge = `<span class="badge badge-sabm">● LIVE · ${{escapeHtml(tStr)}}</span>`;
        }}
        const tBadge = fmtTransportBadge({{ transport: ch.transport, bandwidth_hz: null }});
        return `<tr>
          <th scope="row">${{tBadge}}</th>
          <td class="call">${{escapeHtml(sp.callsign || '')}}</td>
          <td class="mono">${{freq}}</td>
          <td class="mono">${{modeTxt}}</td>
          <td>${{statBadge}}</td>
          <td><button type="button" class="cp-action-btn ch-report-one-btn" data-transport="${{escapeHtml(ch.transport)}}">Report</button></td>
        </tr>`;
      }}).join('');
      tbody.querySelectorAll('.ch-report-one-btn').forEach(btn => {{
        btn.addEventListener('click', async () => {{
          try {{
            await fetchWithTimeout('/api/channel/report', {{
              method: 'POST',
              headers: {{ 'Content-Type': 'application/json' }},
              body: JSON.stringify({{ transport: btn.dataset.transport }}),
            }}, 15000);
            refreshChannels();
            refreshGwEvents();
          }} catch (e) {{ /* skip */ }}
        }});
      }});
    }}

    async function refreshChannels() {{
      try {{
        const resp = await fetchWithTimeout('/api/channels');
        if (!resp.ok) return;
        const data = await resp.json();
        renderChannels(data.channels || []);
      }} catch (e) {{ /* skip transient */ }}
    }}

    document.getElementById('report-all-channels-btn').addEventListener('click', async () => {{
      try {{
        await fetchWithTimeout('/api/channel/report', {{ method: 'POST' }}, 15000);
        refreshChannels();
        refreshGwEvents();
      }} catch (e) {{ /* skip */ }}
    }});
    refreshChannels();
    setInterval(refreshChannels, 10000);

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
      if (typeof s.kiss_enabled === 'boolean') latestGatewayState.kiss_enabled = s.kiss_enabled;
      if (typeof s.kiss_connected === 'boolean') latestGatewayState.kiss_connected = s.kiss_connected;
      if (s.kiss_host) latestGatewayState.kiss_host = s.kiss_host;
      if (s.kiss_port) latestGatewayState.kiss_port = s.kiss_port;
      if (typeof s.beacon_enabled === 'boolean') latestGatewayState.beacon_enabled = s.beacon_enabled;
      if (s.beacon_interval_secs) latestGatewayState.beacon_interval_secs = s.beacon_interval_secs;
      if (typeof s.channel_report_enabled === 'boolean') latestGatewayState.channel_report_enabled = s.channel_report_enabled;
      if (s.frequency_hz) latestGatewayState.frequency_hz = s.frequency_hz;
      if (s.baud_rate) latestGatewayState.baud_rate = s.baud_rate;
      if (s.grid_square) latestGatewayState.grid_square = s.grid_square;
      if (s.power_watts) latestGatewayState.power_watts = s.power_watts;
      if (s.frequency_hz) {{
        const mhz = s.frequency_hz / 1000000;
        cpFrequencyMhz.value = mhz.toFixed(4);
      }}
      if (s.grid_square) {{
        cpGridSquare.value = s.grid_square;
        const statGrid = document.getElementById('stat-grid-square');
        if (statGrid) statGrid.textContent = s.grid_square;
      }}
      if (s.power_watts) {{
        cpPowerWatts.value = s.power_watts;
      }}
      if (s.ultra) {{
        applyUltraToForm(s.ultra);
        renderUltraStatus(s.ultra);
      }}
      if (s.mercury) {{
        applyMercuryToForm(s.mercury);
        renderMercuryStatus(s.mercury);
      }}
      if (s.ardop) {{
        applyArdopToForm(s.ardop);
        renderArdopStatus(s.ardop);
      }}
      if (Array.isArray(s.channels)) {{
        renderChannels(s.channels);
      }}
      syncTransportLayout();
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
      const mercuryPayload = {{
        enabled: cpMercuryEnabled.checked,
        host: cpMercuryHost.value.trim(),
        port: Math.round(Number(cpMercuryPort.value)),
        data_port: cpMercuryDataPort.value.trim() ? Math.round(Number(cpMercuryDataPort.value)) : null,
        bcast_port: cpMercuryBcastPort.value.trim() ? Math.round(Number(cpMercuryBcastPort.value)) : null,
        callsign: cpMercuryCallsign.value.trim().toUpperCase(),
        secondary_callsigns: cpMercurySecondary.value.trim(),
        bandwidth_hz: Math.round(Number(cpMercuryBandwidth.value)),
        frequency_hz: Math.max(0, Math.round(Number(cpMercuryFreqMhz.value || 0) * 1000000)),
        power_watts: Math.round(Number(cpMercuryPowerWatts.value || 0)),
        service_code: cpMercuryServiceCode.value.trim().toUpperCase() || 'MERCURY',
        beacon_mode: cpMercuryBeaconMode.value,
        beacon_interval_secs: Math.round(Number(cpMercuryBeaconMins.value || 15) * 60),
        rig_group: cpMercuryRigGroup.value.trim(),
        listen_enabled: cpMercuryListen.checked,
        cwid: cpMercuryCwid.checked,
        busy_detect: cpMercuryBusydet.checked,
        channel_report_enabled: cpMercuryChanReport.checked,
        beacon_enabled: cpMercuryBeaconEnabled.checked,
      }};
      const ardopPayload = {{
        enabled: cpArdopEnabled.checked,
        host: cpArdopHost.value.trim(),
        port: Math.round(Number(cpArdopPort.value)),
        data_port: cpArdopDataPort.value.trim() ? Math.round(Number(cpArdopDataPort.value)) : null,
        callsign: cpArdopCallsign.value.trim().toUpperCase(),
        aux_callsigns: cpArdopAux.value.trim(),
        grid_square: cpArdopGrid.value.trim().toUpperCase(),
        arq_bw: cpArdopBw.value,
        arq_timeout_secs: Math.round(Number(cpArdopTimeout.value || 90)),
        cwid: cpArdopCwid.value,
        busydet: Math.round(Number(cpArdopBusydet.value || 5)),
        drivelevel: cpArdopDrivelevel.value.trim() ? Math.round(Number(cpArdopDrivelevel.value)) : null,
        frequency_hz: Math.max(0, Math.round(Number(cpArdopFreqMhz.value || 0) * 1000000)),
        power_watts: Math.round(Number(cpArdopPowerWatts.value || 0)),
        service_code: cpArdopServiceCode.value.trim().toUpperCase() || 'PUBLIC',
        beacon_interval_secs: Math.round(Number(cpArdopBeaconMins.value || 15) * 60),
        rig_group: cpArdopRigGroup.value.trim(),
        listen_enabled: cpArdopListen.checked,
        channel_report_enabled: cpArdopChanReport.checked,
        beacon_enabled: cpArdopBeaconEnabled.checked,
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

        const mResp = await fetchWithTimeout('/api/mercury/config', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify(mercuryPayload),
        }});
        if (mResp.status !== 503) {{
          const mData = await mResp.json().catch(() => ({{}}));
          if (!mResp.ok) {{
            showFeedback(mData.error || 'Failed to save Mercury settings.', true);
            return;
          }}
          if (mData.mercury) {{
            renderMercuryStatus(mData.mercury);
          }}
        }}

        const aResp = await fetchWithTimeout('/api/ardop/config', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify(ardopPayload),
        }});
        if (aResp.status !== 503) {{
          const aData = await aResp.json().catch(() => ({{}}));
          if (!aResp.ok) {{
            showFeedback(aData.error || 'Failed to save ARDOP settings.', true);
            return;
          }}
          if (aData.ardop) {{
            renderArdopStatus(aData.ardop);
          }}
        }}
        refreshChannels();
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
      mercury:     '🪐 Mercury',
      ardop:       '📶 ARDOP',
    }};
    const KIND_CLASSES = {{
      beacon:      'badge-ui',
      channel_reg: 'badge-ua',
      ultra:       'badge-ultra',
      mercury:     'badge-mercury',
      ardop:       'badge-ardop',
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
        latestGatewayState.beacon_enabled = data.beacon_enabled;
        latestGatewayState.beacon_interval_secs = data.beacon_interval_secs || 540;
      }}
      if (typeof data.kiss_connected === 'boolean') {{
        latestGatewayState.kiss_connected = data.kiss_connected;
        syncTransportLayout();
      }}
    }};
    syncTransportLayout();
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
    .badge-mercury {{ background: rgba(45,212,191,.18); color: #5eead4; border: 1px solid rgba(45,212,191,.38); }}
    .badge-ardop {{ background: rgba(245,158,11,.18); color: #fbbf24; border: 1px solid rgba(245,158,11,.40); }}
    .badge-ax25  {{ background: rgba(88,166,255,.14); color: #79c0ff; border: 1px solid rgba(88,166,255,.32); }}
    .table-wrapper {{ overflow: auto; max-inline-size: 100%; max-block-size: min(420px, 70vh); container-type: inline-size; }}
    .table-wrapper thead {{ position: sticky; inset-block-start: 0; z-index: 1; }}
    .table-wrapper tbody th {{ position: sticky; inset-inline-start: 0; background: var(--surface); font-weight: 500; text-align: left; padding: 12px 20px; border-bottom: 1px solid var(--border); }}
    @container (width < 560px) {{
      #channels-table, #channels-table thead, #channels-table tbody, #channels-table tr, #channels-table th, #channels-table td {{ display: block; }}
      #channels-table thead {{ display: none; }}
      #channels-table tr {{ border-bottom: 1px solid var(--border); padding: 8px 0; }}
      #channels-table td {{ border-bottom: none; padding: 4px 16px; }}
      #channels-table td:nth-child(2)::before {{ content: "Callsign: "; color: var(--muted); }}
      #channels-table td:nth-child(3)::before {{ content: "Center Freq: "; color: var(--muted); }}
      #channels-table td:nth-child(4)::before {{ content: "Mode: "; color: var(--muted); }}
      #channels-table td:nth-child(5)::before {{ content: "Status: "; color: var(--muted); }}
    }}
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
