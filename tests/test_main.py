"""Tests for main.py — Gateway frame dispatch and lifecycle."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from rmsgateway.ax25.session import _DISC, _DM, _DM_F, _RR, _SABM, _SABME, _UA_F, _encode_addr
from rmsgateway.main import Gateway, _setup_logging


def _make_config(callsign: str = "K7NGS-5") -> MagicMock:
    cfg = MagicMock()
    cfg.gateway.callsign = callsign
    cfg.gateway.frequency_hz = 144_930_000
    cfg.gateway.grid_square = "CN86RX"
    cfg.direwolf.host = "127.0.0.1"
    cfg.direwolf.port = 8011
    cfg.cms.host = "cms.winlink.org"
    cfg.cms.port = 8772
    cfg.web.host = "127.0.0.1"
    cfg.web.port = 0
    return cfg


def _make_sabm(dest: str = "K7NGS", dest_ssid: int = 5, src: str = "W1AW", src_ssid: int = 0) -> bytes:
    d = _encode_addr(dest, ssid=dest_ssid, last=False, c_bit=True)
    s = _encode_addr(src, ssid=src_ssid, last=True, c_bit=False)
    return d + s + bytes([_SABM])


class TestSetupLogging:
    def test_setup_logging_runs(self):
        _setup_logging("INFO")


class TestGatewayDispatch:
    @pytest.mark.asyncio
    async def test_ignore_malformed_and_other_dest(self):
        gw = Gateway(_make_config("K7NGS-5"))
        gw.kiss.send = AsyncMock()

        # Too short frame
        await gw._on_frame(0, b"\x00\x01")
        assert len(gw._sessions) == 0

        # Addressed to someone else
        other = _make_sabm(dest="N0CALL", dest_ssid=1, src="W1AW", src_ssid=0)
        await gw._on_frame(0, other)
        assert len(gw._sessions) == 0

    @pytest.mark.asyncio
    async def test_sabm_creates_session_and_deduplicates(self):
        gw = Gateway(_make_config("K7NGS-5"))
        gw.kiss.send = AsyncMock()
        gw.kiss.flush_tx = MagicMock()

        with patch.object(gw, "_run_session", new_callable=AsyncMock) as mock_run:
            raw = _make_sabm(dest="K7NGS", dest_ssid=5, src="W1AW", src_ssid=0)
            await gw._on_frame(0, raw)
            assert "W1AW" in gw._sessions
            assert mock_run.call_count == 1

            # Immediate duplicate within 500ms is ignored
            await gw._on_frame(0, raw)
            assert mock_run.call_count == 1

            # Re-SABM after 500ms tears down old session and flushes TX
            gw._last_accept["W1AW"] = time.monotonic() - 1.0
            await gw._on_frame(0, raw)
            gw.kiss.flush_tx.assert_called_once()
            assert mock_run.call_count == 2

    @pytest.mark.asyncio
    async def test_non_sabm_routes_to_session_or_replies_dm(self):
        gw = Gateway(_make_config("K7NGS-5"))
        gw.kiss.send = AsyncMock()
        # Build a DISC U-frame (0x43)
        disc_raw = (
            _encode_addr("K7NGS", ssid=5, last=False, c_bit=True)
            + _encode_addr("W1AW", ssid=0, last=True, c_bit=False)
            + bytes([_DISC | 0x10])
        )
        # Unknown station DISC -> replies DM(F=1) per AX.25 v2.2 §6.2.1
        await gw._on_frame(0, disc_raw)
        gw.kiss.send.assert_awaited_once()
        assert gw.kiss.send.call_args.args[0][14] == _DM_F

        # Known station -> routed to sess.feed()
        gw.kiss.send.reset_mock()
        mock_sess = MagicMock()
        mock_sess.feed = AsyncMock()
        gw._sessions["W1AW"] = mock_sess
        await gw._on_frame(0, disc_raw)
        mock_sess.feed.assert_awaited_once_with(disc_raw)
        gw.kiss.send.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_sabme_and_unknown_command_frames_reply_dm_without_loop(self):
        gw = Gateway(_make_config("K7NGS-5"))
        gw.kiss.send = AsyncMock()

        def _frame(ctrl: int, command: bool = True, info: bytes = b"") -> bytes:
            return (
                _encode_addr("K7NGS", ssid=5, last=False, c_bit=command)
                + _encode_addr("W1AW", ssid=0, last=True, c_bit=not command)
                + bytes([ctrl])
                + info
            )

        # SABME -> DM(F=1)
        await gw._on_frame(0, _frame(_SABME | 0x10, command=True))
        assert gw.kiss.send.await_count == 1
        assert gw.kiss.send.call_args.args[0][14] == _DM_F

        # Disconnected I-frame -> DM(F=1)
        await gw._on_frame(0, _frame(0x00, command=True, info=b"\xf0FF\r"))
        assert gw.kiss.send.await_count == 2
        assert gw.kiss.send.call_args.args[0][14] == _DM_F

        # Disconnected command RR(P=1) -> DM(F=1)
        await gw._on_frame(0, _frame(_RR | 0x10, command=True))
        assert gw.kiss.send.await_count == 3

        # Never reply DM to UI, DM, UA, or response-only S-frames (prevents RF loops)
        gw.kiss.send.reset_mock()
        await gw._on_frame(0, _frame(0x03, command=True, info=b"\xf0BEACON"))  # UI
        await gw._on_frame(0, _frame(_DM, command=False))                      # DM
        await gw._on_frame(0, _frame(_UA_F, command=False))                    # UA
        await gw._on_frame(0, _frame(_RR, command=False))                      # RR response
        gw.kiss.send.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_resabm_suppresses_session_end_id_and_preserves_new_session(self):
        gw = Gateway(_make_config("K7NGS-5"))
        gw.station_id.identify_now = AsyncMock()

        from rmsgateway.ax25.session import AX25Session

        old_sess = AX25Session(
            kiss_client=gw.kiss,
            our_call="K7NGS",
            our_ssid=5,
            remote_call="W1AW",
            remote_ssid=0,
        )
        old_sess.suppress_end_id = True
        old_sess.run = AsyncMock()

        new_sess = AX25Session(
            kiss_client=gw.kiss,
            our_call="K7NGS",
            our_ssid=5,
            remote_call="W1AW",
            remote_ssid=0,
        )
        # Simulate new_sess already installed in _sessions while old_sess exits
        gw._sessions["W1AW"] = new_sess

        with patch("rmsgateway.main.ProxySession") as mock_proxy_cls:
            mock_proxy = MagicMock()
            mock_proxy.run = AsyncMock()
            mock_proxy_cls.return_value = mock_proxy
            await gw._run_session("W1AW", old_sess)

        gw.station_id.identify_now.assert_not_awaited()
        assert gw._sessions.get("W1AW") is new_sess

    @pytest.mark.asyncio
    async def test_on_frame_sync_records_frame_log(self):
        gw = Gateway(_make_config("K7NGS-5"))
        raw = _make_sabm()
        gw._on_frame_sync(0, raw)
        assert len(gw.frame_log) == 1

    @pytest.mark.asyncio
    async def test_run_session_identifies_on_end(self):
        gw = Gateway(_make_config("K7NGS-5"))
        gw.station_id.identify_now = AsyncMock()

        from rmsgateway.ax25.session import AX25Session

        sess = AX25Session(
            kiss_client=gw.kiss,
            our_call="K7NGS",
            our_ssid=5,
            remote_call="W1AW",
            remote_ssid=0,
        )
        sess.run = AsyncMock()
        with patch("rmsgateway.main.ProxySession") as mock_proxy_cls:
            mock_proxy = MagicMock()
            mock_proxy.run = AsyncMock()
            mock_proxy_cls.return_value = mock_proxy
            await gw._run_session("W1AW", sess)

        gw.station_id.identify_now.assert_awaited_once_with(trigger="session-end")

    @pytest.mark.asyncio
    async def test_stop_closes_components(self):
        gw = Gateway(_make_config("K7NGS-5"))
        mock_sess = MagicMock()
        mock_sess.close = AsyncMock()
        gw._sessions["W1AW"] = mock_sess
        gw.kiss.stop = AsyncMock()
        gw.channel_reporter.stop = AsyncMock()
        gw.station_id.stop = AsyncMock()

        await gw.stop()
        mock_sess.close.assert_awaited_once()
        gw.kiss.stop.assert_awaited_once()
        gw.channel_reporter.stop.assert_awaited_once()
        gw.station_id.stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_run_session_logs_subtask_error_and_cleans_up(self, caplog):
        import logging

        gw = Gateway(_make_config("K7NGS-5"))
        gw.station_id.identify_now = AsyncMock()

        from rmsgateway.ax25.session import AX25Session

        sess = AX25Session(
            kiss_client=gw.kiss,
            our_call="K7NGS",
            our_ssid=5,
            remote_call="W1AW",
            remote_ssid=0,
        )
        sess.run = AsyncMock()
        gw._sessions["W1AW"] = sess

        with (
            caplog.at_level(logging.ERROR, logger="rmsgateway.main"),
            patch("rmsgateway.main.ProxySession") as mock_proxy_cls,
        ):
            mock_proxy = MagicMock()
            mock_proxy.run = AsyncMock(side_effect=RuntimeError("cms crash"))
            mock_proxy_cls.return_value = mock_proxy
            await gw._run_session("W1AW", sess)

        assert "W1AW" not in gw._sessions
        assert "Session W1AW error: RuntimeError: cms crash" in caplog.text
        gw.station_id.identify_now.assert_awaited_once_with(trigger="session-end")

    @pytest.mark.asyncio
    async def test_on_frame_sync_tracks_task_and_logs_dispatch_error(self, caplog):
        import asyncio
        import logging

        gw = Gateway(_make_config("K7NGS-5"))
        gw._loop = asyncio.get_running_loop()
        gw._on_frame = AsyncMock(side_effect=RuntimeError("dispatch fault"))  # type: ignore[method-assign]

        with caplog.at_level(logging.ERROR, logger="rmsgateway.main"):
            gw._on_frame_sync(0, _make_sabm())
            await asyncio.sleep(0.05)

        assert len(gw._frame_tasks) == 0
        assert "Unhandled error dispatching AX.25 frame: RuntimeError: dispatch fault" in caplog.text


class TestGatewayLifecycle:
    @pytest.mark.asyncio
    async def test_gateway_run_logs_and_reraises_fatal_subtask_error(self, caplog):
        import asyncio
        import logging

        gw = Gateway(_make_config("K7NGS-5"))
        gw.kiss.run = AsyncMock(side_effect=RuntimeError("kiss fatal"))
        gw._start_after_kiss = AsyncMock(side_effect=asyncio.Event().wait)  # type: ignore[method-assign]

        with (
            caplog.at_level(logging.ERROR, logger="rmsgateway.main"),
            patch("rmsgateway.web.app.WebApp") as mock_web_cls,
        ):
            mock_web = MagicMock()
            mock_web.run = AsyncMock(side_effect=asyncio.Event().wait)
            mock_web_cls.return_value = mock_web

            with pytest.raises(ExceptionGroup) as exc_info:
                await gw.run()

        assert any(isinstance(e, RuntimeError) and "kiss fatal" in str(e) for e in exc_info.value.exceptions)
        assert "Fatal error in main task group: RuntimeError: kiss fatal" in caplog.text

    @pytest.mark.asyncio
    async def test_gateway_run_handles_cancellation_gracefully(self, caplog):
        import asyncio
        import logging

        gw = Gateway(_make_config("K7NGS-5"))
        never = asyncio.Event()
        gw.kiss.run = AsyncMock(side_effect=never.wait)
        gw._start_after_kiss = AsyncMock(side_effect=never.wait)  # type: ignore[method-assign]

        with (
            caplog.at_level(logging.INFO, logger="rmsgateway.main"),
            patch("rmsgateway.web.app.WebApp") as mock_web_cls,
        ):
            mock_web = MagicMock()
            mock_web.run = AsyncMock(side_effect=never.wait)
            mock_web_cls.return_value = mock_web

            task = asyncio.create_task(gw.run())
            await asyncio.sleep(0.05)
            task.cancel()
            await asyncio.wait_for(task, timeout=1.0)

        assert "Main task group cancelled" in caplog.text

    @pytest.mark.asyncio
    async def test_async_main_propagates_fatal_gateway_crash_without_hanging(self, caplog):
        import asyncio
        import logging

        from rmsgateway.main import _async_main

        cfg = _make_config("K7NGS-5")
        mock_gw = MagicMock()
        mock_gw.run = AsyncMock(side_effect=RuntimeError("web port in use"))
        mock_gw.stop = AsyncMock()

        loop = asyncio.get_running_loop()
        with (
            caplog.at_level(logging.ERROR, logger="rmsgateway.main"),
            patch("rmsgateway.main.Config.from_env", return_value=cfg),
            patch("rmsgateway.main._setup_logging"),
            patch("rmsgateway.main.init_telemetry"),
            patch("rmsgateway.main.shutdown_telemetry") as mock_shutdown,
            patch("rmsgateway.main.Gateway", return_value=mock_gw),
            patch.object(loop, "add_signal_handler"),
            pytest.raises(RuntimeError, match="web port in use"),
        ):
            await asyncio.wait_for(_async_main(), timeout=2.0)

        mock_gw.stop.assert_awaited_once()
        mock_shutdown.assert_called_once()
        assert "Gateway task exited unexpectedly" in caplog.text

    @pytest.mark.asyncio
    async def test_async_main_preserves_fatal_exc_when_stop_fails(self, caplog):
        import asyncio
        import logging

        from rmsgateway.main import _async_main

        cfg = _make_config("K7NGS-5")
        mock_gw = MagicMock()
        mock_gw.run = AsyncMock(side_effect=RuntimeError("original root cause"))
        mock_gw.stop = AsyncMock(side_effect=ValueError("cleanup failed"))

        loop = asyncio.get_running_loop()
        with (
            caplog.at_level(logging.ERROR, logger="rmsgateway.main"),
            patch("rmsgateway.main.Config.from_env", return_value=cfg),
            patch("rmsgateway.main._setup_logging"),
            patch("rmsgateway.main.init_telemetry"),
            patch("rmsgateway.main.shutdown_telemetry") as mock_shutdown,
            patch("rmsgateway.main.Gateway", return_value=mock_gw),
            patch.object(loop, "add_signal_handler"),
            pytest.raises(RuntimeError, match="original root cause"),
        ):
            await asyncio.wait_for(_async_main(), timeout=2.0)

        mock_gw.stop.assert_awaited_once()
        mock_shutdown.assert_called_once()
        assert "Error during gateway.stop(): ValueError: cleanup failed" in caplog.text

    @pytest.mark.asyncio
    async def test_async_main_clean_shutdown_on_signal(self):
        import asyncio
        import signal

        from rmsgateway.main import _async_main

        cfg = _make_config("K7NGS-5")
        started = asyncio.Event()

        async def _fake_run() -> None:
            started.set()
            await asyncio.Event().wait()

        mock_gw = MagicMock()
        mock_gw.run = AsyncMock(side_effect=_fake_run)
        mock_gw.stop = AsyncMock()

        handlers: dict[int, object] = {}
        loop = asyncio.get_running_loop()

        def _capture_handler(sig, cb):
            handlers[sig] = cb

        with (
            patch("rmsgateway.main.Config.from_env", return_value=cfg),
            patch("rmsgateway.main._setup_logging"),
            patch("rmsgateway.main.init_telemetry"),
            patch("rmsgateway.main.shutdown_telemetry") as mock_shutdown,
            patch("rmsgateway.main.Gateway", return_value=mock_gw),
            patch.object(loop, "add_signal_handler", side_effect=_capture_handler),
        ):
            main_task = asyncio.create_task(_async_main())
            await asyncio.wait_for(started.wait(), timeout=1.0)
            sigterm_cb = handlers[signal.SIGTERM]
            assert callable(sigterm_cb)
            sigterm_cb()
            await asyncio.wait_for(main_task, timeout=2.0)

        mock_gw.stop.assert_awaited_once()
        mock_shutdown.assert_called_once()
