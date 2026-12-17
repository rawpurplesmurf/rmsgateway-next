"""Tests for telemetry.py — OpenTelemetry, Pyroscope, and health trace filtering."""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Generator
from unittest.mock import MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from rmsgateway import telemetry


@pytest.fixture(autouse=True)
def _isolate_telemetry_state() -> Generator[None, None, None]:
    """Ensure global telemetry state is cleanly reset before and after every test."""
    telemetry.shutdown_telemetry()
    yield
    telemetry.shutdown_telemetry()


class TestShouldIgnoreHealthPath:
    def test_ignores_health_healthz_and_metrics(self) -> None:
        assert telemetry.should_ignore_health_path("/health") is True
        assert telemetry.should_ignore_health_path("/healthz") is True
        assert telemetry.should_ignore_health_path("/api/health") is True
        assert telemetry.should_ignore_health_path("/metrics") is True
        assert telemetry.should_ignore_health_path("/health/live") is True
        assert telemetry.should_ignore_health_path("/health?probe=1") is True

    def test_allows_application_routes(self) -> None:
        assert telemetry.should_ignore_health_path("/") is False
        assert telemetry.should_ignore_health_path("/sessions") is False
        assert telemetry.should_ignore_health_path("/api/settings") is False
        assert telemetry.should_ignore_health_path("") is False


class TestInitAndShutdownTelemetry:
    def test_skips_when_in_pytest_unless_forced(self) -> None:
        assert telemetry.init_telemetry() is False

    def test_init_and_shutdown_telemetry_with_mocks(self) -> None:
        with (
            patch("rmsgateway.telemetry.pyroscope.configure") as mock_pyroscope,
            patch("rmsgateway.telemetry.OTLPSpanExporter") as mock_span_exp,
            patch("rmsgateway.telemetry.OTLPMetricExporter") as mock_metric_exp,
            patch("rmsgateway.telemetry.OTLPLogExporter") as mock_log_exp,
            patch("rmsgateway.telemetry.BatchSpanProcessor") as mock_bsp,
            patch("rmsgateway.telemetry.PeriodicExportingMetricReader") as mock_mr,
            patch("rmsgateway.telemetry.BatchLogRecordProcessor") as mock_blp,
        ):
            mock_mr.return_value = MagicMock()
            mock_bsp.return_value = MagicMock()
            mock_blp.return_value = MagicMock()

            ok = telemetry.init_telemetry("rmsgateway-next", force=True)
            assert ok is True

            # Idempotent when already initialized without force
            assert telemetry.init_telemetry("rmsgateway-next") is True

            mock_pyroscope.assert_called_once_with(
                application_name="rmsgateway-next",
                server_address="http://pyroscope-ingest.microk8s.internal:4040",
            )
            mock_span_exp.assert_called_once_with(
                endpoint="http://otel.microk8s.internal:4317",
                insecure=True,
                timeout=5.0,
            )
            mock_metric_exp.assert_called_once_with(
                endpoint="http://otel.microk8s.internal:4317",
                insecure=True,
                timeout=5.0,
            )
            mock_log_exp.assert_called_once_with(
                endpoint="http://otel.microk8s.internal:4317",
                insecure=True,
                timeout=5.0,
            )

            root_logger = logging.getLogger()
            assert telemetry._otel_log_handler in root_logger.handlers

            telemetry.shutdown_telemetry()
            assert telemetry._otel_log_handler is None


class TestOtelMiddlewareAndMetrics:
    @pytest.mark.asyncio
    async def test_middleware_excludes_health_and_traces_normal_routes(self) -> None:
        app = web.Application(middlewares=[telemetry.create_otel_middleware()])

        async def handle_health(_req: web.Request) -> web.Response:
            return web.json_response({"status": "ok"})

        async def handle_ok(_req: web.Request) -> web.Response:
            return web.json_response({"data": 123})

        async def handle_server_error(_req: web.Request) -> web.Response:
            return web.Response(status=503, text="unavailable")

        async def handle_http_exc(_req: web.Request) -> web.Response:
            raise web.HTTPInternalServerError(text="boom")

        app.router.add_get("/health", handle_health)
        app.router.add_get("/healthz", handle_health)
        app.router.add_get("/sessions", handle_ok)
        app.router.add_get("/err503", handle_server_error)
        app.router.add_get("/exc500", handle_http_exc)

        async with TestClient(TestServer(app)) as client:
            r1 = await client.get("/health")
            assert r1.status == 200

            r2 = await client.get("/healthz")
            assert r2.status == 200

            r3 = await client.get("/sessions")
            assert r3.status == 200

            r4 = await client.get("/err503")
            assert r4.status == 503

            r5 = await client.get("/exc500")
            assert r5.status == 500

    def test_register_gateway_metrics_callbacks(self) -> None:
        fake_meter = MagicMock()
        captured_callbacks = []

        def _capture_gauge(**kwargs):  # type: ignore[no-untyped-def]
            captured_callbacks.extend(kwargs.get("callbacks", []))

        fake_meter.create_observable_gauge.side_effect = _capture_gauge
        fake_meter.create_observable_counter.side_effect = _capture_gauge

        snap_data = {
            "up": 1,
            "uptime_seconds": 42,
            "kiss_connected": 1,
            "active_sessions": 1,
            "total_sessions": 5,
            "bytes_rf_to_cms": 100,
            "bytes_cms_to_rf": 200,
            "frames_rx_total": 12,
            "frames_tx_total": 9,
            "beacons_tx_total": 2,
            "channel_reports_total": 1,
            "channel_report_failures_total": 0,
        }
        with patch("rmsgateway.telemetry.metrics.get_meter", return_value=fake_meter):
            telemetry.register_gateway_metrics(lambda: snap_data)

        expected_count = len(telemetry.GATEWAY_GAUGE_SPECS) + len(
            telemetry.GATEWAY_COUNTER_SPECS
        )
        assert len(captured_callbacks) == expected_count
        obs_up = captured_callbacks[0](MagicMock())
        assert len(obs_up) == 1
        assert obs_up[0].value == 1
        obs_uptime = captured_callbacks[1](MagicMock())
        assert len(obs_uptime) == 1
        assert obs_uptime[0].value == 42

        prom_text = telemetry.format_prometheus_metrics(snap_data)
        assert "rmsgateway_up 1" in prom_text
        assert "rmsgateway_kiss_connected 1" in prom_text
        assert "rmsgateway_frames_rx_total 12" in prom_text
        assert "rmsgateway_beacons_tx_total 2" in prom_text
        assert "rmsgateway_channel_reports_total 1" in prom_text

    def test_trace_operation_context_manager(self) -> None:
        with telemetry.trace_operation(
            "rmsgateway.test.op", {"callsign": "K7NGS-5", "empty": None}
        ) as span:
            assert span is not None

        with (
            pytest.raises(RuntimeError, match="test boom"),
            telemetry.trace_operation("rmsgateway.test.err"),
        ):
            raise RuntimeError("test boom")

    def test_update_session_accumulators(self) -> None:
        from rmsgateway.proxy.session import SessionStats
        from rmsgateway.web.app import WebApp

        cfg = MagicMock()
        cfg.gateway.callsign = "K7NGS-5"
        cfg.gateway.frequency_hz = 144_930_000
        cfg.gateway.grid_square = "CN86RX"
        cfg.gateway.power_watts = 10
        cfg.gateway.baud_rate = 1200

        s1 = SessionStats(remote_callsign="W1AW")
        s1.status = "active"
        s1.bytes_rf_to_cms = 120
        s1.bytes_cms_to_rf = 240

        s2 = SessionStats(remote_callsign="K7NGS")
        s2.status = "closed"
        s2.bytes_rf_to_cms = 80
        s2.bytes_cms_to_rf = 160

        stats = [s1, s2]
        app_obj = WebApp(cfg, stats)

        snap1 = app_obj._metrics_snapshot()
        assert snap1["active_sessions"] == 1
        assert snap1["total_sessions"] == 2
        assert snap1["bytes_rf_to_cms"] == 200
        assert snap1["bytes_cms_to_rf"] == 400

        # Transition active session to closed and verify incremental roll-up
        s1.bytes_rf_to_cms = 150
        s1.status = "closed"
        snap2 = app_obj._metrics_snapshot()
        assert snap2["active_sessions"] == 0
        assert snap2["bytes_rf_to_cms"] == 230
        assert snap2["bytes_cms_to_rf"] == 400

        # Verify reset when stats list is cleared and repopulated
        stats.clear()
        snap3 = app_obj._metrics_snapshot()
        assert snap3["active_sessions"] == 0
        assert snap3["total_sessions"] == 0
        assert snap3["bytes_rf_to_cms"] == 0

        s3 = SessionStats(remote_callsign="VE7DIE")
        s3.status = "active"
        s3.bytes_rf_to_cms = 64
        s3.bytes_cms_to_rf = 128
        stats.append(s3)
        snap4 = app_obj._metrics_snapshot()
        assert snap4["active_sessions"] == 1
        assert snap4["total_sessions"] == 1
        assert snap4["bytes_rf_to_cms"] == 64
        assert snap4["bytes_cms_to_rf"] == 128

        # Verify locked counter acquisition across kiss, station_id, and channel_reporter
        from rmsgateway.cms.channel import ChannelReporter
        from rmsgateway.kiss.client import KissClient
        from rmsgateway.station_id import StationID

        cfg.cms.api_key = "test-key"
        cfg.cms.api_host = "api.winlink.org"
        cfg.cms.api_port = 80
        kiss = KissClient("127.0.0.1", 8011)
        kiss._connected.set()
        kiss.frames_rx_total = 17
        kiss.frames_tx_total = 11
        sid = StationID(kiss, "K7NGS-5")
        sid.beacons_tx_total = 4
        reporter = ChannelReporter(cfg)
        reporter.reports_total = 3
        reporter.report_failures_total = 1

        app_with_components = WebApp(
            cfg, stats, kiss=kiss, station_id=sid, channel_reporter=reporter
        )
        snap5 = app_with_components._metrics_snapshot()
        assert snap5["kiss_connected"] == 1
        assert snap5["frames_rx_total"] == 17
        assert snap5["frames_tx_total"] == 11
        assert snap5["beacons_tx_total"] == 4
        assert snap5["channel_reports_total"] == 3
        assert snap5["channel_report_failures_total"] == 1

    @pytest.mark.asyncio
    async def test_channel_reporter_counters_and_spans(self) -> None:
        from unittest.mock import AsyncMock

        import aiohttp

        from rmsgateway.cms.channel import ChannelReporter

        cfg = MagicMock()
        cfg.gateway.callsign = "K7NGS-5"
        cfg.gateway.grid_square = "CN86RX"
        cfg.gateway.frequency_hz = 144_930_000
        cfg.gateway.baud_rate = 1200
        cfg.gateway.power_watts = 10
        cfg.gateway.antenna_height_ft = 20
        cfg.gateway.antenna_gain_db = 5
        cfg.gateway.antenna_direction = 0
        cfg.cms.api_key = "test-key"
        cfg.cms.api_host = "api.winlink.org"
        cfg.cms.api_port = 80

        reporter = ChannelReporter(cfg)
        assert reporter.reports_total == 0
        assert reporter.report_failures_total == 0

        # 1. HTTP 200 success path increments reports_total
        mock_resp_ok = MagicMock()
        mock_resp_ok.status = 200
        mock_resp_ok.text = AsyncMock(return_value="OK")
        mock_ctx_ok = MagicMock()
        mock_ctx_ok.__aenter__ = AsyncMock(return_value=mock_resp_ok)
        mock_ctx_ok.__aexit__ = AsyncMock(return_value=None)

        mock_sess = MagicMock()
        mock_sess.get.return_value = mock_ctx_ok
        mock_sess_ctx = MagicMock()
        mock_sess_ctx.__aenter__ = AsyncMock(return_value=mock_sess)
        mock_sess_ctx.__aexit__ = AsyncMock(return_value=None)

        with patch(
            "rmsgateway.cms.channel.aiohttp.ClientSession", return_value=mock_sess_ctx
        ):
            assert await reporter.report_now() is True
            assert reporter.reports_total == 1
            assert reporter.report_failures_total == 0

        # 2. HTTP 500 error path increments report_failures_total
        mock_resp_ok.status = 500
        mock_resp_ok.text = AsyncMock(return_value="Server Error")
        with patch(
            "rmsgateway.cms.channel.aiohttp.ClientSession", return_value=mock_sess_ctx
        ):
            assert await reporter.report_now() is False
            assert reporter.reports_total == 1
            assert reporter.report_failures_total == 1

        # 3. ClientError exception path increments report_failures_total and marks span ERROR
        mock_sess.get.side_effect = aiohttp.ClientError("network unreachable")
        mock_span = MagicMock()

        @contextlib.contextmanager
        def _fake_trace_op(*_args, **_kwargs):  # type: ignore[no-untyped-def]
            yield mock_span

        with (
            patch(
                "rmsgateway.cms.channel.aiohttp.ClientSession",
                return_value=mock_sess_ctx,
            ),
            patch("rmsgateway.cms.channel.trace_operation", side_effect=_fake_trace_op),
        ):
            assert await reporter.report_now() is False
            assert reporter.reports_total == 1
            assert reporter.report_failures_total == 2
            mock_span.set_status.assert_called_once()

        # 4. StationID failure path marks span ERROR
        from rmsgateway.station_id import StationID

        mock_kiss = MagicMock()
        mock_kiss.send = AsyncMock(side_effect=RuntimeError("kiss write failed"))
        sid = StationID(mock_kiss, "K7NGS-5")
        mock_sid_span = MagicMock()

        @contextlib.contextmanager
        def _fake_sid_trace(*_args, **_kwargs):  # type: ignore[no-untyped-def]
            yield mock_sid_span

        with patch(
            "rmsgateway.station_id.trace_operation", side_effect=_fake_sid_trace
        ):
            assert await sid.identify_now(force=True) is False
            mock_sid_span.set_status.assert_called_once()

    def test_format_prometheus_metrics_new_fields(self) -> None:
        snap = {
            "up": 1,
            "uptime_seconds": 100,
            "kiss_connected": 1,
            "active_sessions": 5,
            "total_sessions": 10,
            "bytes_rf_to_cms": 1000,
            "bytes_cms_to_rf": 2000,
            "frames_rx_total": 50,
            "frames_tx_total": 40,
            "beacons_tx_total": 3,
            "channel_reports_total": 2,
            "channel_report_failures_total": 1,
        }
        prom_text = telemetry.format_prometheus_metrics(snap)
        assert "rmsgateway_up 1" in prom_text
        assert "rmsgateway_uptime_seconds 100" in prom_text
        assert "rmsgateway_kiss_connected 1" in prom_text
        assert "rmsgateway_active_sessions 5" in prom_text
        assert "rmsgateway_total_sessions_total 10" in prom_text
        assert "rmsgateway_bytes_rf_to_cms_total 1000" in prom_text
        assert "rmsgateway_bytes_cms_to_rf_total 2000" in prom_text
        assert "rmsgateway_frames_rx_total 50" in prom_text
        assert "rmsgateway_frames_tx_total 40" in prom_text
        assert "rmsgateway_beacons_tx_total 3" in prom_text
        assert "rmsgateway_channel_reports_total 2" in prom_text
        assert "rmsgateway_channel_report_failures_total 1" in prom_text
        assert "rmsgateway_ultra_enabled 0" in prom_text
        assert "rmsgateway_ultra_sessions_total 0" in prom_text

    def test_metrics_snapshot_includes_projectultra(self) -> None:
        from rmsgateway.ultra.client import UltraClient
        from rmsgateway.web.app import WebApp

        cfg = MagicMock()
        cfg.gateway.callsign = "K7NGS-5"
        cfg.gateway.frequency_hz = 144_930_000
        cfg.gateway.grid_square = "CN86RX"
        cfg.gateway.power_watts = 10
        cfg.gateway.baud_rate = 1200

        ultra = UltraClient(host="shack.localdomain", port=8950, callsign="K7NGS-5", enabled=True)
        ultra._connected.set()
        ultra.telemetry.listen = True
        ultra.telemetry.ptt = True
        ultra.telemetry.snr_valid = True
        ultra.telemetry.snr_db = 14.5
        ultra.telemetry.phy_bps = 3100
        ultra.telemetry.tx_backlog_bytes = 256
        ultra.sessions_total = 3
        ultra.bytes_rx_total = 1024
        ultra.bytes_tx_total = 2048

        app_obj = WebApp(cfg, [], ultra=ultra)
        snap = app_obj._metrics_snapshot()
        assert snap["ultra_enabled"] == 1
        assert snap["ultra_connected"] == 1
        assert snap["ultra_listening"] == 1
        assert snap["ultra_ptt"] == 1
        assert snap["ultra_snr_db"] == pytest.approx(14.5)
        assert snap["ultra_bitrate_bps"] == 3100
        assert snap["ultra_tx_backlog_bytes"] == 256
        assert snap["ultra_sessions_total"] == 3
        assert snap["ultra_bytes_rx_total"] == 1024
        assert snap["ultra_bytes_tx_total"] == 2048

        prom = telemetry.format_prometheus_metrics(snap)
        assert "rmsgateway_ultra_connected 1" in prom
        assert "rmsgateway_ultra_snr_db 14.5" in prom
        assert "rmsgateway_ultra_bitrate_bps 3100" in prom
        assert "rmsgateway_ultra_bytes_tx_total 2048" in prom
