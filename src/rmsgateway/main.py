"""
rmsgateway — main entry point.

Startup sequence:
  1. Load config from .env
  2. Start KISS TCP client → Direwolf (with reconnect loop)
  3. Start FCC station ID background task (fires immediately)
  4. Start CMS channel registration heartbeat
  5. Start web dashboard
  6. Listen for incoming AX.25 SABM frames → spawn ProxySession tasks
  7. Graceful shutdown on SIGINT/SIGTERM

Run with:
  python -m rmsgateway.main
  # or after pip install -e .
  rmsgateway
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import logging.config
import signal
import time
from typing import Any

from rmsgateway.ardop import DEFAULT_ARDOP_PORT
from rmsgateway.ardop.client import ArdopClient
from rmsgateway.ardop.session import ArdopSession
from rmsgateway.ax25.session import (
    _DISC,
    _SABM,
    _SABME,
    AX25Session,
    _parse_frame,
    build_dm_frame,
)
from rmsgateway.cms.channel import ChannelReporter
from rmsgateway.config import Config, is_ardop_config, is_mercury_config, is_ultra_config
from rmsgateway.event_log import EventLog
from rmsgateway.frame_log import FrameLog
from rmsgateway.interlock import SharedRigInterlock
from rmsgateway.kiss.client import KissClient
from rmsgateway.mercury import DEFAULT_MERCURY_PORT
from rmsgateway.mercury.client import MercuryClient
from rmsgateway.mercury.session import MercurySession
from rmsgateway.proxy.session import ProxySession, SessionStats
from rmsgateway.station_id import StationID
from rmsgateway.telemetry import (
    attach_otel_log_handler,
    init_telemetry,
    shutdown_telemetry,
)
from rmsgateway.transport import RFSession
from rmsgateway.ultra import DEFAULT_ULTRA_PORT
from rmsgateway.ultra.client import UltraClient
from rmsgateway.ultra.session import UltraSession

log = logging.getLogger(__name__)


# ── Logging setup ─────────────────────────────────────────────────────────────

def _setup_logging(level: str = "DEBUG") -> None:
    logging.config.dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": {
                "default": {
                    "format": "%(asctime)s %(levelname)-8s %(name)s — %(message)s",
                    "datefmt": "%Y-%m-%dT%H:%M:%S",
                }
            },
            "handlers": {
                "console": {
                    "class": "logging.StreamHandler",
                    "formatter": "default",
                }
            },
            "root": {"handlers": ["console"], "level": level},
        }
    )
    attach_otel_log_handler()


# ── Frame dispatcher ──────────────────────────────────────────────────────────

class Gateway:
    """
    Top-level gateway controller.

    Owns the KISS (Direwolf AX.25), ProjectUltra (`ultra_tnc`), Rhizomatica
    Mercury (`mercuryv2`), and ARDOP (`ardopcf`) clients and dispatches inbound
    RF sessions to Winlink CMS via ProxySession.
    """

    def __init__(self, config: Config) -> None:
        self.cfg = config
        self.frame_log = FrameLog()
        self.event_log = EventLog()
        self.interlock = SharedRigInterlock()

        raw_kiss_enabled = getattr(config.direwolf, "enabled", True)
        self._kiss_enabled: bool = (
            raw_kiss_enabled if isinstance(raw_kiss_enabled, bool) else True
        )
        raw_ch_enabled = getattr(config.cms, "channel_report_enabled", True)
        self._channel_report_enabled: bool = (
            raw_ch_enabled if isinstance(raw_ch_enabled, bool) else True
        )

        self.kiss = KissClient(
            host=config.direwolf.host,
            port=config.direwolf.port,
            on_frame=self._on_frame_sync,
        )
        self.station_id = StationID(
            self.kiss,
            config.gateway.callsign,
            event_log=self.event_log,
        )

        ultra_cfg = getattr(config, "ultra", None)
        if is_ultra_config(ultra_cfg):
            self.ultra = UltraClient(
                host=ultra_cfg.host,
                port=ultra_cfg.port,
                data_port=ultra_cfg.data_port,
                callsign=ultra_cfg.callsign,
                secondary_callsigns=ultra_cfg.secondary_callsigns,
                bandwidth_hz=ultra_cfg.bandwidth_hz,
                compression=ultra_cfg.compression,
                listen_enabled=ultra_cfg.listen_enabled,
                enabled=ultra_cfg.enabled,
                telemetry_poll_secs=ultra_cfg.telemetry_poll_secs,
                on_session=self._on_ultra_session_sync,
                event_log=self.event_log,
            )
        else:
            self.ultra = UltraClient(
                host="127.0.0.1",
                port=DEFAULT_ULTRA_PORT,
                callsign=config.gateway.callsign,
                enabled=False,
                on_session=self._on_ultra_session_sync,
                event_log=self.event_log,
            )

        raw_region = getattr(config.gateway, "band_plan_region", "US")
        band_plan_region = (
            raw_region if isinstance(raw_region, str) and raw_region.strip() else "US"
        )

        mercury_cfg = getattr(config, "mercury", None)
        if is_mercury_config(mercury_cfg):
            self.mercury = MercuryClient(
                host=mercury_cfg.host,
                port=mercury_cfg.port,
                data_port=mercury_cfg.data_port,
                bcast_port=mercury_cfg.bcast_port,
                callsign=mercury_cfg.callsign,
                secondary_callsigns=mercury_cfg.secondary_callsigns,
                bandwidth_hz=mercury_cfg.bandwidth_hz,
                listen_enabled=mercury_cfg.listen_enabled,
                cwid=mercury_cfg.cwid,
                busy_detect=mercury_cfg.busy_detect,
                frequency_hz=mercury_cfg.frequency_hz,
                power_watts=mercury_cfg.power_watts,
                grid_square=config.gateway.grid_square,
                service_code=mercury_cfg.service_code,
                channel_report_enabled=mercury_cfg.channel_report_enabled,
                beacon_enabled=mercury_cfg.beacon_enabled,
                beacon_mode=mercury_cfg.beacon_mode,
                beacon_interval_secs=mercury_cfg.beacon_interval_secs,
                rig_group=mercury_cfg.rig_group,
                enabled=mercury_cfg.enabled,
                band_plan_region=band_plan_region,
                interlock=self.interlock,
                on_session=self._on_mercury_session_sync,
                event_log=self.event_log,
            )
        else:
            self.mercury = MercuryClient(
                host="127.0.0.1",
                port=DEFAULT_MERCURY_PORT,
                callsign=config.gateway.callsign,
                grid_square=config.gateway.grid_square,
                enabled=False,
                band_plan_region=band_plan_region,
                interlock=self.interlock,
                on_session=self._on_mercury_session_sync,
                event_log=self.event_log,
            )

        ardop_cfg = getattr(config, "ardop", None)
        if is_ardop_config(ardop_cfg):
            self.ardop = ArdopClient(
                host=ardop_cfg.host,
                port=ardop_cfg.port,
                data_port=ardop_cfg.data_port,
                callsign=ardop_cfg.callsign,
                aux_callsigns=ardop_cfg.aux_callsigns,
                grid_square=ardop_cfg.grid_square,
                arq_bw=ardop_cfg.arq_bw,
                arq_timeout_secs=ardop_cfg.arq_timeout_secs,
                cwid=ardop_cfg.cwid,
                busydet=ardop_cfg.busydet,
                drivelevel=ardop_cfg.drivelevel,
                listen_enabled=ardop_cfg.listen_enabled,
                frequency_hz=ardop_cfg.frequency_hz,
                power_watts=ardop_cfg.power_watts,
                service_code=ardop_cfg.service_code,
                channel_report_enabled=ardop_cfg.channel_report_enabled,
                beacon_enabled=ardop_cfg.beacon_enabled,
                beacon_interval_secs=ardop_cfg.beacon_interval_secs,
                rig_group=ardop_cfg.rig_group,
                enabled=ardop_cfg.enabled,
                band_plan_region=band_plan_region,
                interlock=self.interlock,
                on_session=self._on_ardop_session_sync,
                event_log=self.event_log,
            )
        else:
            self.ardop = ArdopClient(
                host="127.0.0.1",
                port=DEFAULT_ARDOP_PORT,
                callsign=config.gateway.callsign,
                grid_square=config.gateway.grid_square,
                enabled=False,
                band_plan_region=band_plan_region,
                interlock=self.interlock,
                on_session=self._on_ardop_session_sync,
                event_log=self.event_log,
            )

        self.channel_reporter = ChannelReporter(
            config,
            event_log=self.event_log,
            mercury=self.mercury,
            ardop=self.ardop,
        )
        self.channel_reporter.enabled = self._channel_report_enabled

        self._sessions: dict[str, AX25Session] = {}               # remote callsign → session
        self._session_tasks: dict[str, asyncio.Task[None]] = {}   # remote callsign → task
        self._ultra_sessions: dict[str, UltraSession] = {}        # ultra:<remote> → session
        self._ultra_session_tasks: dict[str, asyncio.Task[None]] = {}
        self._mercury_sessions: dict[str, MercurySession] = {}    # mercury:<remote> → session
        self._mercury_session_tasks: dict[str, asyncio.Task[None]] = {}
        self._ardop_sessions: dict[str, ArdopSession] = {}        # ardop:<remote> → session
        self._ardop_session_tasks: dict[str, asyncio.Task[None]] = {}
        self._frame_tasks: set[asyncio.Task[None]] = set()
        self._last_accept: dict[str, float] = {}                  # remote callsign → last accept
        self._session_stats: list[SessionStats] = []
        self._loop: asyncio.AbstractEventLoop | None = None

    # ── Frame dispatch ────────────────────────────────────────────────────

    def _on_frame_sync(self, port: int, raw: bytes) -> None:
        """Called from KISS RX pump (sync callback → schedule async handler)."""
        self.frame_log.record(port, raw)  # log every frame for the dashboard
        if self._loop and not self._loop.is_closed():
            try:
                self._loop.call_soon_threadsafe(self._schedule_frame, port, raw)
            except RuntimeError as exc:
                log.debug("[Gateway] Event loop closed before frame could be scheduled: %s", exc)

    def _schedule_frame(self, port: int, raw: bytes) -> None:
        """Create and track an async frame-dispatch task on the gateway event loop."""
        task = asyncio.create_task(self._on_frame(port, raw), name=f"frame-p{port}")
        self._frame_tasks.add(task)
        task.add_done_callback(self._on_frame_task_done)

    def _on_frame_task_done(self, task: asyncio.Task[None]) -> None:
        """Remove finished frame task and log any unhandled dispatch exception."""
        self._frame_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error(
                "[Gateway] Unhandled error dispatching AX.25 frame: %s: %s",
                type(exc).__name__,
                exc,
                exc_info=exc,
            )

    async def _on_frame(self, port: int, raw: bytes) -> None:
        """Dispatch a received AX.25 frame."""
        frame = _parse_frame(raw)
        if frame is None:
            return

        our_call_full = self.cfg.gateway.callsign.upper()
        our_call_parts = our_call_full.split("-")
        our_call_base = our_call_parts[0]
        our_ssid = int(our_call_parts[1]) if len(our_call_parts) > 1 else 0

        dest = frame["dest"].upper()
        dest_ssid = frame["dest_ssid"]
        
        if dest != our_call_base or dest_ssid != our_ssid:
            return  # Not addressed to us

        src = frame["src"].upper()
        src_ssid = frame["src_ssid"]
        remote_key = f"{src}-{src_ssid}" if src_ssid else src

        ctrl = frame["ctrl"]
        ctrl_base = ctrl & 0xEF  # Mask P/F bit

        # New connection request
        if ctrl_base == (_SABM & 0xEF):
            last_accept = self._last_accept.get(remote_key, 0.0)
            if time.monotonic() - last_accept < 0.5:
                # Direwolf can decode the same RF burst twice within milliseconds.
                log.debug("[Gateway] Ignoring duplicate SABM from %s (within 500ms)", remote_key)
                return

            if remote_key in self._sessions:
                # Genuine re-SABM — cancel old task and start completely fresh
                log.info("[Gateway] Re-SABM from %s — tearing down old session", remote_key)
                old_task = self._session_tasks.pop(remote_key, None)
                old_sess = self._sessions.pop(remote_key, None)
                if old_sess:
                    old_sess.suppress_end_id = True
                    if not old_sess.closed.is_set():
                        old_sess.closed.set()
                if old_task and not old_task.done():
                    old_task.cancel()
                    # Wait up to 300ms for the old task's current operation to finish
                    # so it can't queue new frames after we flush below.
                    with contextlib.suppress(
                        asyncio.CancelledError, asyncio.TimeoutError, Exception
                    ):
                        await asyncio.wait_for(asyncio.shield(old_task), timeout=0.3)
                # Flush stale frames the old session may have queued in KISS TX buffer
                self.kiss.flush_tx()

            log.info("[Gateway] Incoming SABM from %s", remote_key)
            sess = AX25Session(
                kiss_client=self.kiss,
                our_call=our_call_base,
                our_ssid=our_ssid,
                remote_call=src,
                remote_ssid=src_ssid,
            )
            self._sessions[remote_key] = sess
            self._last_accept[remote_key] = time.monotonic()
            await sess.accept()
            task = asyncio.create_task(
                self._run_session(remote_key, sess),
                name=f"session-{remote_key}",
            )
            self._session_tasks[remote_key] = task
            return

        # Route frame to existing session
        if remote_key in self._sessions:
            await self._sessions[remote_key].feed(raw)
        elif ctrl_base == (_SABME & 0xEF):
            # AX.25 v2.2: modulo-128 extended mode unsupported — reply DM(F=1) immediately
            log.info("[Gateway] Rejecting SABME (mod-128 unsupported) from %s with DM", remote_key)
            await self.kiss.send(
                build_dm_frame(our_call_base, our_ssid, src, src_ssid, final=True)
            )
        elif (
            ctrl_base == (_DISC & 0xEF)
            or frame["frame_type"] == "I"
            or (frame["frame_type"] == "S" and frame.get("is_command", False))
        ):
            # AX.25 v2.2 §6.2.1: disconnected station replies DM(F=1) to DISC/I/command-S
            # Never reply DM to DM/UA/UI/response-S frames to avoid RF ping-pong loops.
            log.info(
                "[Gateway] %s frame from disconnected station %s — sending DM",
                frame["frame_type"],
                remote_key,
            )
            await self.kiss.send(
                build_dm_frame(our_call_base, our_ssid, src, src_ssid, final=True)
            )
        else:
            log.debug("[Gateway] Frame from unknown station %s — ignoring", remote_key)

    async def _run_session(self, remote_key: str, sess: AX25Session) -> None:
        """Manage one complete proxy session lifecycle."""
        proxy = ProxySession(
            ax25_session=sess,
            cms_host=self.cfg.cms.host,
            cms_port=self.cfg.cms.port,
            gateway_callsign=self.cfg.gateway.callsign,
            stats_registry=self._session_stats,
        )
        try:
            async with asyncio.TaskGroup() as tg:
                tg.create_task(sess.run(), name=f"ax25-{remote_key}")
                tg.create_task(proxy.run(), name=f"proxy-{remote_key}")
        except* asyncio.CancelledError:
            log.debug("[Gateway] Session %s cancelled", remote_key)
        except* Exception as eg:
            for exc in eg.exceptions:
                log.error(
                    "[Gateway] Session %s error: %s: %s",
                    remote_key,
                    type(exc).__name__,
                    exc,
                    exc_info=exc,
                )
        finally:
            if self._sessions.get(remote_key) is sess:
                self._sessions.pop(remote_key, None)
                self._session_tasks.pop(remote_key, None)
            # FCC ID at end of session (suppressed when torn down by a re-SABM)
            if not sess.suppress_end_id:
                await self.station_id.identify_now(trigger="session-end")
            log.info("[Gateway] Session ended: %s", remote_key)

    # ── Network TNC session dispatch (ProjectUltra / Mercury / ARDOP) ────

    def _on_ultra_session_sync(self, session: UltraSession) -> None:
        """Called by UltraClient when an inbound ProjectUltra session connects."""
        self._dispatch_network_rf_session(
            "ultra", "ProjectUltra", session, self._ultra_sessions, self._ultra_session_tasks
        )

    def _on_mercury_session_sync(self, session: MercurySession) -> None:
        """Called by MercuryClient when an inbound Mercury session connects."""
        self._dispatch_network_rf_session(
            "mercury", "Mercury", session, self._mercury_sessions, self._mercury_session_tasks
        )

    def _on_ardop_session_sync(self, session: ArdopSession) -> None:
        """Called by ArdopClient when an inbound ARDOP session connects."""
        self._dispatch_network_rf_session(
            "ardop", "ARDOP", session, self._ardop_sessions, self._ardop_session_tasks
        )

    def _dispatch_network_rf_session(
        self,
        prefix: str,
        label: str,
        session: UltraSession | MercurySession | ArdopSession,
        sessions_map: dict[str, Any],
        tasks_map: dict[str, asyncio.Task[None]],
    ) -> None:
        loop = self._loop
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                log.warning(
                    "[Gateway] Cannot accept %s session from %s: event loop unavailable",
                    label,
                    session.remote,
                )
                session.on_remote_disconnect()
                return

        if loop.is_closed():
            log.warning(
                "[Gateway] Cannot accept %s session from %s: event loop closed",
                label,
                session.remote,
            )
            session.on_remote_disconnect()
            return

        try:
            loop.call_soon_threadsafe(
                self._schedule_network_rf_session,
                prefix,
                label,
                session,
                sessions_map,
                tasks_map,
            )
        except RuntimeError as exc:
            log.error(
                "[Gateway] Failed to schedule %s session from %s: %s",
                label,
                session.remote,
                exc,
            )
            session.on_remote_disconnect()

    def _schedule_network_rf_session(
        self,
        prefix: str,
        label: str,
        session: UltraSession | MercurySession | ArdopSession,
        sessions_map: dict[str, Any],
        tasks_map: dict[str, asyncio.Task[None]],
    ) -> None:
        """Spawn a ProxySession task for an inbound network-modem connection."""
        session_key = f"{prefix}:{session.remote}"
        old_task = tasks_map.pop(session_key, None)
        old_sess = sessions_map.pop(session_key, None)
        if old_sess is not None and old_sess is not session:
            old_sess.on_remote_disconnect()
        if old_task is not None and not old_task.done():
            old_task.cancel()

        sessions_map[session_key] = session
        task = asyncio.create_task(
            self._run_network_rf_session(
                prefix, label, session_key, session, sessions_map, tasks_map
            ),
            name=f"{prefix}-session-{session.remote}",
        )
        tasks_map[session_key] = task

    async def _run_ultra_session(self, session_key: str, sess: UltraSession) -> None:
        """Backward-compatible wrapper for running a ProjectUltra RF session."""
        await self._run_network_rf_session(
            "ultra",
            "ProjectUltra",
            session_key,
            sess,
            self._ultra_sessions,
            self._ultra_session_tasks,
        )

    async def _run_network_rf_session(
        self,
        prefix: str,
        label: str,
        session_key: str,
        sess: RFSession,
        sessions_map: dict[str, Any],
        tasks_map: dict[str, asyncio.Task[None]],
    ) -> None:
        """Manage one complete network-TNC -> Winlink CMS proxy session lifecycle."""
        proxy = ProxySession(
            ax25_session=sess,
            cms_host=self.cfg.cms.host,
            cms_port=self.cfg.cms.port,
            gateway_callsign=sess.our,
            stats_registry=self._session_stats,
        )
        try:
            async with asyncio.TaskGroup() as tg:
                tg.create_task(sess.run(), name=f"{prefix}-rf-{sess.remote}")
                tg.create_task(proxy.run(), name=f"{prefix}-proxy-{sess.remote}")
        except* asyncio.CancelledError:
            log.debug("[Gateway] %s session %s cancelled", label, session_key)
        except* Exception as eg:
            for exc in eg.exceptions:
                log.error(
                    "[Gateway] %s session %s error: %s: %s",
                    label,
                    session_key,
                    type(exc).__name__,
                    exc,
                    exc_info=exc,
                )
        finally:
            if sessions_map.get(session_key) is sess:
                sessions_map.pop(session_key, None)
                tasks_map.pop(session_key, None)
            log.info("[Gateway] %s session ended: %s", label, sess.remote)

    # ── Lifecycle ─────────────────────────────────────────────────────────

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()

        from rmsgateway.web.app import WebApp
        web = WebApp(
            self.cfg, self._session_stats,
            frame_log=self.frame_log,
            event_log=self.event_log,
            station_id=self.station_id,
            channel_reporter=self.channel_reporter,
            kiss=self.kiss,
            ultra=self.ultra,
            mercury=self.mercury,
            ardop=self.ardop,
        )

        start_ch_immediately = (
            (not self._kiss_enabled)
            or self.mercury.channel_report_enabled
            or self.ardop.channel_report_enabled
        )

        try:
            async with asyncio.TaskGroup() as tg:
                if self._kiss_enabled:
                    tg.create_task(self.kiss.run(), name="kiss")
                    if start_ch_immediately:
                        tg.create_task(
                            self._start_after_kiss(start_channel_reporter=False),
                            name="post-kiss-start",
                        )
                    else:
                        tg.create_task(self._start_after_kiss(), name="post-kiss-start")
                if start_ch_immediately:
                    tg.create_task(self.channel_reporter.run(), name="channel-reporter")
                # Always supervise network TNC clients (they idle on _config_event when
                # disabled) so runtime Web UI enablement connects without restarting the pod.
                tg.create_task(self.ultra.run(), name="ultra")
                tg.create_task(self.mercury.run(), name="mercury")
                tg.create_task(self.ardop.run(), name="ardop")
                tg.create_task(web.run(), name="web")
        except* asyncio.CancelledError:
            log.info("[Gateway] Main task group cancelled — shutting down")
        except* Exception as eg:
            for exc in eg.exceptions:
                log.error(
                    "[Gateway] Fatal error in main task group: %s: %s",
                    type(exc).__name__,
                    exc,
                    exc_info=exc,
                )
            raise

    async def _start_after_kiss(self, *, start_channel_reporter: bool = True) -> None:
        """Start tasks that depend on the KISS connection being up."""
        log.info("[Gateway] Waiting for KISS connection to Direwolf…")
        await self.kiss.wait_connected()
        log.info(
            "[Gateway] %s online — KISS connected to %s:%d",
            self.cfg.gateway.callsign,
            self.cfg.direwolf.host,
            self.cfg.direwolf.port,
        )
        async with asyncio.TaskGroup() as tg:
            tg.create_task(self.station_id.run(), name="station-id")
            if start_channel_reporter:
                tg.create_task(self.channel_reporter.run(), name="channel-reporter")

    async def stop(self) -> None:
        log.info("[Gateway] Shutting down…")
        for task in list(self._frame_tasks):
            if not task.done():
                task.cancel()
        # Close active AX.25 sessions gracefully (brief TX drain prevents dropped final B2F frames)
        for sess in list(self._sessions.values()):
            await sess.close(drain=True, drain_timeout=3.0)
        # Close active network-TNC sessions gracefully
        for ultra_sess in list(self._ultra_sessions.values()):
            await ultra_sess.close(drain=True, drain_timeout=3.0)
        for mercury_sess in list(self._mercury_sessions.values()):
            await mercury_sess.close(drain=True, drain_timeout=3.0)
        for ardop_sess in list(self._ardop_sessions.values()):
            await ardop_sess.close(drain=True, drain_timeout=3.0)
        await self.ultra.stop()
        await self.mercury.stop()
        await self.ardop.stop()
        await self.kiss.stop()
        await self.channel_reporter.stop()
        await self.station_id.stop()


# ── Entry point ───────────────────────────────────────────────────────────────

async def _async_main() -> None:
    config = Config.from_env()
    _setup_logging()
    init_telemetry("rmsgateway-next")

    ultra_cfg = getattr(config, "ultra", None)
    ultra_desc = (
        f"{ultra_cfg.host}:{ultra_cfg.port}/{ultra_cfg.effective_data_port}"
        if is_ultra_config(ultra_cfg) and ultra_cfg.enabled
        else "disabled"
    )
    mercury_cfg = getattr(config, "mercury", None)
    mercury_desc = (
        f"{mercury_cfg.host}:{mercury_cfg.port}/{mercury_cfg.effective_data_port}"
        if is_mercury_config(mercury_cfg) and mercury_cfg.enabled
        else "disabled"
    )
    ardop_cfg = getattr(config, "ardop", None)
    ardop_desc = (
        f"{ardop_cfg.host}:{ardop_cfg.port}/{ardop_cfg.effective_data_port}"
        if is_ardop_config(ardop_cfg) and ardop_cfg.enabled
        else "disabled"
    )
    kiss_enabled = getattr(config.direwolf, "enabled", True)
    kiss_desc = (
        f"{config.direwolf.host}:{config.direwolf.port}"
        if (kiss_enabled if isinstance(kiss_enabled, bool) else True)
        else "disabled"
    )
    log.info(
        "rmsgateway-next starting | callsign=%s | direwolf=%s | ultra=%s | "
        "mercury=%s | ardop=%s | cms=%s:%d",
        config.gateway.callsign,
        kiss_desc,
        ultra_desc,
        mercury_desc,
        ardop_desc,
        config.cms.host,
        config.cms.port,
    )

    gateway = Gateway(config)
    loop = asyncio.get_running_loop()

    # Register SIGINT/SIGTERM for graceful shutdown
    stop_event = asyncio.Event()

    def _handle_signal() -> None:
        log.info("[Gateway] Signal received — initiating shutdown")
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _handle_signal)

    gateway_task = asyncio.create_task(gateway.run(), name="gateway")
    stop_task = asyncio.create_task(stop_event.wait(), name="stop-signal")
    fatal_exc: BaseException | None = None

    try:
        done, pending = await asyncio.wait(
            {gateway_task, stop_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        for task in pending:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if gateway_task in done and not gateway_task.cancelled():
            fatal_exc = gateway_task.exception()
            if fatal_exc is not None:
                log.error(
                    "[Gateway] Gateway task exited unexpectedly: %s: %s",
                    type(fatal_exc).__name__,
                    fatal_exc,
                    exc_info=fatal_exc,
                )
    finally:
        for task in (gateway_task, stop_task):
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        cleanup_exc: Exception | None = None
        try:
            await gateway.stop()
        except Exception as exc:
            log.error(
                "[Gateway] Error during gateway.stop(): %s: %s",
                type(exc).__name__,
                exc,
                exc_info=exc,
            )
            cleanup_exc = exc

        try:
            shutdown_telemetry()
        except Exception as exc:
            log.error(
                "[Gateway] Error during shutdown_telemetry(): %s: %s",
                type(exc).__name__,
                exc,
                exc_info=exc,
            )
            if cleanup_exc is None:
                cleanup_exc = exc

        log.info("[Gateway] Shutdown complete.")
        if fatal_exc is None and cleanup_exc is not None:
            raise cleanup_exc

    if fatal_exc is not None:
        raise fatal_exc


def main() -> None:
    """Console script entry point."""
    asyncio.run(_async_main())


if __name__ == "__main__":
    main()
