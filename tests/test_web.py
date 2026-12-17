"""Tests for web/app.py — status dashboard HTTP endpoints."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from rmsgateway.proxy.session import SessionStats
from rmsgateway.web.app import WebApp, _fmt_bytes, _render_dashboard, _session_row


def _make_config(callsign="W1AW-5", frequency_hz=144_930_000, grid_square="CN86rx", web_port=0):
    cfg = MagicMock()
    cfg.gateway.callsign = callsign
    cfg.gateway.frequency_hz = frequency_hz
    cfg.gateway.grid_square = grid_square.upper()
    cfg.gateway.power_watts = 10
    cfg.gateway.baud_rate = 1200
    cfg.web.host = "127.0.0.1"
    cfg.web.port = web_port
    return cfg


def _make_stats(callsign="W1AW", status="active", rf_bytes=100, cms_bytes=200) -> SessionStats:
    s = SessionStats(remote_callsign=callsign)
    s.status = status
    s.bytes_rf_to_cms = rf_bytes
    s.bytes_cms_to_rf = cms_bytes
    return s


@pytest.fixture
async def web_client(aiohttp_client):
    cfg = _make_config()
    stats = [_make_stats("W1AW", "active"), _make_stats("K7NGS", "closed")]
    app_obj = WebApp(cfg, stats)
    client = await aiohttp_client(app_obj._app)
    return client, stats


class TestHealthzEndpoint:
    @pytest.mark.asyncio
    async def test_health_and_healthz_return_200(self, web_client):
        client, _ = web_client
        resp_root = await client.get("/health")
        assert resp_root.status == 200
        resp = await client.get("/healthz")
        assert resp.status == 200

    @pytest.mark.asyncio
    async def test_healthz_returns_json_ok(self, web_client):
        client, _ = web_client
        resp = await client.get("/healthz")
        assert "application/json" in resp.headers["Content-Type"]
        data = await resp.json()
        assert data["status"] == "ok"
        assert "version" in data


class TestIndexEndpoint:
    @pytest.mark.asyncio
    async def test_index_returns_200(self, web_client):
        client, _ = web_client
        resp = await client.get("/")
        assert resp.status == 200

    @pytest.mark.asyncio
    async def test_index_content_type_html(self, web_client):
        client, _ = web_client
        resp = await client.get("/")
        assert "text/html" in resp.headers["Content-Type"]

    @pytest.mark.asyncio
    async def test_index_contains_callsign(self, web_client):
        client, _ = web_client
        resp = await client.get("/")
        text = await resp.text()
        assert "W1AW-5" in text

    @pytest.mark.asyncio
    async def test_index_contains_frequency(self, web_client):
        client, _ = web_client
        resp = await client.get("/")
        text = await resp.text()
        assert "144.9" in text or "144930" in text

    @pytest.mark.asyncio
    async def test_index_contains_faro_web_sdk(self, web_client):
        client, _ = web_client
        resp = await client.get("/")
        text = await resp.text()
        assert "@grafana/faro-web-sdk" in text
        assert "/static/faro-web-sdk.iife.js" in text
        assert "https://faro.microk8s.internal/collect" in text
        assert "name: 'rmsgateway-next-ui'" in text

        sdk_resp = await client.get("/static/faro-web-sdk.iife.js")
        assert sdk_resp.status == 200
        assert "application/javascript" in sdk_resp.headers["Content-Type"]
        sdk_js = await sdk_resp.text()
        assert "GrafanaFaroWebSdk" in sdk_js


class TestSessionsEndpoint:
    @pytest.mark.asyncio
    async def test_sessions_returns_200(self, web_client):
        client, _ = web_client
        resp = await client.get("/sessions")
        assert resp.status == 200

    @pytest.mark.asyncio
    async def test_sessions_content_type_json(self, web_client):
        client, _ = web_client
        resp = await client.get("/sessions")
        assert "application/json" in resp.headers["Content-Type"]

    @pytest.mark.asyncio
    async def test_sessions_returns_list(self, web_client):
        client, _ = web_client
        resp = await client.get("/sessions")
        data = await resp.json()
        assert isinstance(data, list)

    @pytest.mark.asyncio
    async def test_sessions_contains_callsigns(self, web_client):
        client, _ = web_client
        resp = await client.get("/sessions")
        data = await resp.json()
        callsigns = [s["callsign"] for s in data]
        assert "W1AW" in callsigns or "K7NGS" in callsigns

    @pytest.mark.asyncio
    async def test_sessions_has_required_fields(self, web_client):
        client, _ = web_client
        resp = await client.get("/sessions")
        data = await resp.json()
        if data:
            required = {"callsign", "status", "duration_secs", "bytes_rf_to_cms", "bytes_cms_to_rf"}
            assert required.issubset(data[0].keys())


class TestMetricsEndpoint:
    @pytest.mark.asyncio
    async def test_metrics_returns_200(self, web_client):
        client, _ = web_client
        resp = await client.get("/metrics")
        assert resp.status == 200

    @pytest.mark.asyncio
    async def test_metrics_content_type_text(self, web_client):
        client, _ = web_client
        resp = await client.get("/metrics")
        assert "text/plain" in resp.headers["Content-Type"]

    @pytest.mark.asyncio
    async def test_metrics_contains_uptime(self, web_client):
        client, _ = web_client
        resp = await client.get("/metrics")
        text = await resp.text()
        assert "rmsgateway_uptime_seconds" in text

    @pytest.mark.asyncio
    async def test_metrics_contains_active_sessions(self, web_client):
        client, _ = web_client
        resp = await client.get("/metrics")
        text = await resp.text()
        assert "rmsgateway_active_sessions" in text

    @pytest.mark.asyncio
    async def test_metrics_contains_byte_counters(self, web_client):
        client, _ = web_client
        resp = await client.get("/metrics")
        text = await resp.text()
        assert "rmsgateway_bytes_rf_to_cms_total" in text
        assert "rmsgateway_bytes_cms_to_rf_total" in text

    @pytest.mark.asyncio
    async def test_metrics_prometheus_format(self, web_client):
        client, _ = web_client
        resp = await client.get("/metrics")
        text = await resp.text()
        # Every metric should have a HELP and TYPE line
        assert "# HELP" in text
        assert "# TYPE" in text


# ── Unit tests for helper functions ───────────────────────────────────────────

class TestFmtBytes:
    def test_bytes(self):
        assert _fmt_bytes(500) == "500 B"

    def test_kilobytes(self):
        assert "KB" in _fmt_bytes(2048)

    def test_megabytes(self):
        assert "MB" in _fmt_bytes(2 * 1024 * 1024)

    def test_zero_bytes(self):
        assert _fmt_bytes(0) == "0 B"

    def test_exact_kb_boundary(self):
        assert "KB" in _fmt_bytes(1024)

    def test_just_under_kb(self):
        assert "B" in _fmt_bytes(1023)
        assert "KB" not in _fmt_bytes(1023)


class TestSessionRow:
    def test_active_row_contains_badge(self):
        s = _make_stats(status="active")
        row = _session_row(s, active=True)
        assert "badge-active" in row
        assert "ACTIVE" in row

    def test_closed_row_contains_badge(self):
        s = _make_stats(status="closed")
        row = _session_row(s, active=False)
        assert "badge-closed" in row
        assert "CLOSED" in row

    def test_row_contains_callsign(self):
        s = _make_stats(callsign="K7NGS")
        row = _session_row(s)
        assert "K7NGS" in row

    def test_row_is_tr_element(self):
        s = _make_stats()
        row = _session_row(s)
        assert row.startswith("<tr>")
        assert row.endswith("</tr>")


class TestRenderDashboard:
    def test_renders_callsign(self):
        html = _render_dashboard(
            callsign="W1AW-5",
            frequency_hz=144_930_000,
            grid_square="CN86RX",
            version="0.1.0",
            uptime="1h 0m 0s",
            active_sessions=[],
            recent_sessions=[],
        )
        assert "W1AW-5" in html

    def test_renders_no_sessions_message(self):
        html = _render_dashboard(
            callsign="W1AW",
            frequency_hz=144_900_000,
            grid_square="AA00",
            version="0.1.0",
            uptime="0h 0m 0s",
            active_sessions=[],
            recent_sessions=[],
        )
        assert "No active sessions" in html
        assert "No recent sessions" in html

    def test_renders_active_session(self):
        s = _make_stats(callsign="K1ABC", status="active")
        html = _render_dashboard(
            callsign="W1AW",
            frequency_hz=144_900_000,
            grid_square="AA00",
            version="0.1.0",
            uptime="0h 1m 0s",
            active_sessions=[s],
            recent_sessions=[],
        )
        assert "K1ABC" in html
        assert "ACTIVE" in html

    def test_renders_version(self):
        html = _render_dashboard(
            callsign="W1AW",
            frequency_hz=144_900_000,
            grid_square="AA00",
            version="1.2.3",
            uptime="0h 0m 0s",
            active_sessions=[],
            recent_sessions=[],
        )
        assert "1.2.3" in html


# ── SSE /events endpoint ────────────────────────────────────────────────────────

class TestSseEndpoint:
    @pytest.mark.asyncio
    async def test_sse_returns_event_stream(self, web_client):
        """GET /events should return text/event-stream and push at least one event."""
        client, _ = web_client
        # We just check the content type and first bytes; don't read indefinitely
        async with client.session.get(client.make_url("/events")) as resp:
            assert resp.status == 200
            assert "text/event-stream" in resp.headers.get("Content-Type", "")
            # Read first chunk (should contain "data:")
            chunk = await asyncio.wait_for(resp.content.read(256), timeout=2.0)
            assert b"data:" in chunk

    @pytest.mark.asyncio
    async def test_sse_queue_cleaned_up_after_cancel(self, web_client):
        """Cancelling a pending SSE request should not error subsequent requests."""
        client, _ = web_client
        task = asyncio.create_task(
            client.session.get(client.make_url("/events"))
        )
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        # Gateway should still respond to normal requests after the cancel
        resp = await client.get("/")
        assert resp.status == 200


# ── Frames endpoint ────────────────────────────────────────────────────────────

class TestFramesEndpoint:
    @pytest.mark.asyncio
    async def test_frames_returns_200(self):
        from aiohttp.test_utils import TestClient, TestServer

        from rmsgateway.frame_log import FrameLog

        fl = FrameLog()
        cfg = _make_config()
        app_obj = WebApp(cfg, [], frame_log=fl)
        async with TestClient(TestServer(app_obj._app)) as client:
            resp = await client.get("/frames")
            assert resp.status == 200

    @pytest.mark.asyncio
    async def test_frames_returns_list(self):
        from aiohttp.test_utils import TestClient, TestServer

        from rmsgateway.frame_log import FrameLog

        fl = FrameLog()
        cfg = _make_config()
        app_obj = WebApp(cfg, [], frame_log=fl)
        async with TestClient(TestServer(app_obj._app)) as client:
            resp = await client.get("/frames")
            data = await resp.json()
            assert isinstance(data, list)

    @pytest.mark.asyncio
    async def test_frames_with_entries(self):
        """GET /frames returns recorded frames when frame_log has content."""
        from aiohttp.test_utils import TestClient, TestServer

        from rmsgateway.ax25.session import _SABM, _encode_addr
        from rmsgateway.frame_log import FrameLog

        fl = FrameLog()
        # Build a minimal raw AX.25 frame and record it
        dest = _encode_addr("N0CALL", ssid=0, last=False)
        src = _encode_addr("W1AW", ssid=0, last=True)
        raw = dest + src + bytes([_SABM])
        fl.record(0, raw)

        cfg = _make_config()
        app_obj = WebApp(cfg, [], frame_log=fl)
        async with TestClient(TestServer(app_obj._app)) as client:
            resp = await client.get("/frames?limit=10")
            data = await resp.json()
            assert len(data) == 1
            assert data[0]["src"] == "W1AW"

    @pytest.mark.asyncio
    async def test_frames_returns_empty_when_no_frame_log(self):
        from aiohttp.test_utils import TestClient, TestServer

        cfg = _make_config()
        app_obj = WebApp(cfg, [], frame_log=None)
        async with TestClient(TestServer(app_obj._app)) as client:
            resp = await client.get("/frames")
            data = await resp.json()
            assert data == []


class TestControlPanelEndpoints:
    @pytest.mark.asyncio
    async def test_index_renders_beacon_checkbox_and_dialog(self, web_client):
        client, _ = web_client
        resp = await client.get("/")
        html = await resp.text()
        assert 'id="beacon-enabled-toggle"' in html
        assert 'id="control-panel-modal"' in html
        assert 'closedby="any"' in html

    @pytest.mark.asyncio
    async def test_get_and_post_settings(self):
        from unittest.mock import AsyncMock

        from aiohttp.test_utils import TestClient, TestServer

        from rmsgateway.cms.channel import ChannelReporter
        from rmsgateway.station_id import StationID

        cfg = _make_config()
        kiss = MagicMock()
        kiss.send = AsyncMock()
        sid = StationID(kiss, "W1AW-5")
        reporter = ChannelReporter(cfg)

        app_obj = WebApp(cfg, [], station_id=sid, channel_reporter=reporter)
        async with TestClient(TestServer(app_obj._app)) as client:
            resp = await client.get("/api/settings")
            assert resp.status == 200
            initial = await resp.json()
            assert initial["beacon_enabled"] is True

            update_resp = await client.post(
                "/api/settings",
                json={
                    "beacon_enabled": False,
                    "beacon_interval_secs": 300,
                    "beacon_on_session_end": False,
                    "beacon_message": "W1AW-5 Test Gateway",
                    "channel_report_enabled": False,
                    "channel_report_interval_secs": 600,
                    "frequency_hz": 145_050_000,
                    "grid_square": "cn87aa",
                    "power_watts": 25,
                },
            )
            assert update_resp.status == 200
            updated = (await update_resp.json())["settings"]
            assert updated["beacon_enabled"] is False
            assert updated["beacon_interval_secs"] == 300
            assert updated["beacon_on_session_end"] is False
            assert updated["beacon_message"] == "W1AW-5 Test Gateway"
            assert updated["channel_report_enabled"] is False
            assert updated["channel_report_interval_secs"] == 600
            assert updated["frequency_hz"] == 145_050_000
            assert updated["grid_square"] == "CN87AA"
            assert updated["power_watts"] == 25

    @pytest.mark.asyncio
    async def test_post_settings_validation_errors(self, web_client):
        client, _ = web_client
        # Invalid interval
        resp = await client.post("/api/settings", json={"beacon_interval_secs": 5})
        assert resp.status == 400
        # Invalid boolean
        resp2 = await client.post("/api/settings", json={"beacon_enabled": "nope"})
        assert resp2.status == 400
        # Invalid grid square
        resp3 = await client.post("/api/settings", json={"grid_square": "!"})
        assert resp3.status == 400

    @pytest.mark.asyncio
    async def test_send_beacon_and_report_channel_now(self):
        from unittest.mock import AsyncMock, patch

        from aiohttp.test_utils import TestClient, TestServer

        from rmsgateway.cms.channel import ChannelReporter
        from rmsgateway.station_id import StationID

        cfg = _make_config()
        kiss = MagicMock()
        kiss.send = AsyncMock()
        sid = StationID(kiss, "W1AW-5")
        sid.update_settings(enabled=False)  # disabled periodic, manual should still force send
        reporter = ChannelReporter(cfg)

        app_obj = WebApp(cfg, [], station_id=sid, channel_reporter=reporter)
        async with TestClient(TestServer(app_obj._app)) as client:
            b_resp = await client.post("/api/beacon/send")
            assert b_resp.status == 200
            kiss.send.assert_awaited_once()

            with patch.object(
                reporter, "report_now", new_callable=AsyncMock, return_value=True
            ) as mock_rep:
                c_resp = await client.post("/api/channel/report")
                assert c_resp.status == 200
                mock_rep.assert_awaited_once()

            with patch.object(
                reporter, "report_now", new_callable=AsyncMock, return_value=False
            ) as mock_rep_fail:
                c_fail = await client.post("/api/channel/report")
                assert c_fail.status == 500
                mock_rep_fail.assert_awaited_once()


class TestProjectUltraWebEndpoints:
    @pytest.mark.asyncio
    async def test_ultra_status_config_and_actions(self):
        from unittest.mock import AsyncMock

        from aiohttp.test_utils import TestClient, TestServer

        from rmsgateway.config import UltraConfig
        from rmsgateway.ultra.client import UltraClient

        cfg = _make_config()
        cfg.ultra = UltraConfig(
            enabled=False,
            host="shack.localdomain",
            port=8950,
            callsign="K7NGS-5",
        )
        ultra = UltraClient(
            host="shack.localdomain",
            port=8950,
            callsign="K7NGS-5",
            enabled=False,
        )
        ultra.set_listen = AsyncMock(return_value=True)
        ultra.disconnect_active = AsyncMock(return_value=True)
        ultra.abort_active = AsyncMock(return_value=True)

        stats = [
            SessionStats(
                remote_callsign="W1AW",
                transport="projectultra",
                bandwidth_hz=2300,
                snr_db=11.5,
                bitrate_bps=2400,
                waveform="OFDM",
            )
        ]
        app_obj = WebApp(cfg, stats, ultra=ultra)
        async with TestClient(TestServer(app_obj._app)) as client:
            # Dashboard renders ProjectUltra section and session badge
            idx = await client.get("/")
            html = await idx.text()
            assert 'id="ultra-section"' in html
            assert 'id="cp-ultra-host"' in html
            assert "ProjectUltra BW2300" in html

            # /sessions exposes transport metadata
            sess_resp = await client.get("/sessions")
            sess_data = await sess_resp.json()
            assert sess_data[0]["transport"] == "projectultra"
            assert sess_data[0]["bandwidth_hz"] == 2300
            assert sess_data[0]["waveform"] == "OFDM"

            # GET /api/ultra/status
            st_resp = await client.get("/api/ultra/status")
            assert st_resp.status == 200
            st = await st_resp.json()
            assert st["host"] == "shack.localdomain"
            assert st["port"] == 8950
            assert st["data_port"] == 8951

            # POST /api/ultra/config updates runtime settings & mirrors cfg.ultra
            upd = await client.post(
                "/api/ultra/config",
                json={
                    "enabled": True,
                    "host": "192.168.0.43",
                    "port": 8950,
                    "data_port": None,
                    "callsign": "k7ngs-5",
                    "secondary_callsigns": ["K7NGS-10"],
                    "bandwidth_hz": 2750,
                    "compression": False,
                    "listen_enabled": True,
                },
            )
            assert upd.status == 200
            u_out = (await upd.json())["ultra"]
            assert u_out["enabled"] is True
            assert u_out["host"] == "192.168.0.43"
            assert u_out["bandwidth_hz"] == 2750
            assert u_out["secondary_callsigns"] == ["K7NGS-10"]
            assert cfg.ultra.host == "192.168.0.43"

            # Validation errors -> 400
            assert (await client.post("/api/ultra/config", json={"bandwidth_hz": 999})).status == 400
            assert (await client.post("/api/ultra/config", json={"port": True})).status == 400
            assert (await client.post("/api/ultra/config", json={"enabled": "yes"})).status == 400
            assert (await client.post("/api/ultra/action", json={"action": "bogus"})).status == 400

            # Actions dispatch cleanly
            assert (await client.post("/api/ultra/action", json={"action": "reconnect"})).status == 200
            assert (await client.post("/api/ultra/action", json={"action": "listen_off"})).status == 200
            ultra.set_listen.assert_awaited_with(False)
            assert (await client.post("/api/ultra/action", json={"action": "disconnect"})).status == 200
            ultra.disconnect_active.assert_awaited_once()
            assert (await client.post("/api/ultra/action", json={"action": "abort"})).status == 200
            ultra.abort_active.assert_awaited_once()

            # RuntimeError from set_listen maps to 409 Conflict
            ultra.set_listen = AsyncMock(side_effect=RuntimeError("session active"))
            assert (await client.post("/api/ultra/action", json={"action": "listen_on"})).status == 409

    @pytest.mark.asyncio
    async def test_ultra_endpoints_return_503_when_unattached(self, web_client):
        client, _ = web_client
        # Status still succeeds with disabled defaults
        st = await client.get("/api/ultra/status")
        assert st.status == 200
        assert (await st.json())["enabled"] is False
        # Mutating endpoints return 503
        assert (await client.post("/api/ultra/config", json={"enabled": True})).status == 503
        assert (await client.post("/api/ultra/action", json={"action": "reconnect"})).status == 503
