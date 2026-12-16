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

from rmsgateway.ax25.session import (
    _DISC,
    _SABM,
    _SABME,
    AX25Session,
    _parse_frame,
    build_dm_frame,
)
from rmsgateway.cms.channel import ChannelReporter
from rmsgateway.config import Config
from rmsgateway.event_log import EventLog
from rmsgateway.frame_log import FrameLog
from rmsgateway.kiss.client import KissClient
from rmsgateway.proxy.session import ProxySession, SessionStats
from rmsgateway.station_id import StationID
from rmsgateway.telemetry import (
    attach_otel_log_handler,
    init_telemetry,
    shutdown_telemetry,
)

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

    Owns the KISS client and dispatches received AX.25 frames to the
    appropriate AX25Session (or creates one on SABM).
    """

    def __init__(self, config: Config) -> None:
        self.cfg = config
        self.frame_log = FrameLog()
        self.event_log = EventLog()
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
        self.channel_reporter = ChannelReporter(config, event_log=self.event_log)
        self._sessions: dict[str, AX25Session] = {}           # remote callsign → session
        self._session_tasks: dict[str, asyncio.Task[None]] = {}  # remote callsign → task
        self._frame_tasks: set[asyncio.Task[None]] = set()
        self._last_accept: dict[str, float] = {}              # remote callsign → last accept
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
        )

        try:
            async with asyncio.TaskGroup() as tg:
                tg.create_task(self.kiss.run(), name="kiss")
                # Wait for KISS to connect before starting ID
                tg.create_task(self._start_after_kiss(), name="post-kiss-start")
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

    async def _start_after_kiss(self) -> None:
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
            tg.create_task(self.channel_reporter.run(), name="channel-reporter")

    async def stop(self) -> None:
        log.info("[Gateway] Shutting down…")
        for task in list(self._frame_tasks):
            if not task.done():
                task.cancel()
        # Close active sessions gracefully (brief TX drain prevents dropped final B2F frames)
        for sess in list(self._sessions.values()):
            await sess.close(drain=True, drain_timeout=3.0)
        await self.kiss.stop()
        await self.channel_reporter.stop()
        await self.station_id.stop()


# ── Entry point ───────────────────────────────────────────────────────────────

async def _async_main() -> None:
    config = Config.from_env()
    _setup_logging()
    init_telemetry("rmsgateway-next")

    log.info(
        "rmsgateway-next starting | callsign=%s | direwolf=%s:%d | cms=%s:%d",
        config.gateway.callsign,
        config.direwolf.host,
        config.direwolf.port,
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
