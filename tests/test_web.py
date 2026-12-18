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


class TestMercuryArdopAndChannelsWebEndpoints:
    @pytest.mark.asyncio
    async def test_mercury_ardop_channels_and_metrics(self):
        from unittest.mock import AsyncMock

        from aiohttp.test_utils import TestClient, TestServer

        from rmsgateway.ardop.client import ArdopClient
        from rmsgateway.cms.channel import ChannelReporter
        from rmsgateway.config import (
            ArdopConfig,
            CmsConfig,
            Config,
            DirewolfConfig,
            GatewayConfig,
            MercuryConfig,
            WebConfig,
        )
        from rmsgateway.mercury.client import MercuryClient

        cfg = Config(
            gateway=GatewayConfig(
                callsign="K7NGS-5",
                cms_password="pw",
                grid_square="CN86RX",
                frequency_hz=144_930_000,
                baud_rate=1200,
                power_watts=10,
                antenna_height_ft=20,
                antenna_gain_db=5,
                antenna_direction=0,
            ),
            direwolf=DirewolfConfig(host="direwolf.localdomain", port=8011, enabled=True),
            cms=CmsConfig(
                host="cms.winlink.org",
                port=8772,
                api_host="api.winlink.org",
                api_port=80,
                api_key="KEY123",
                cms_callsign="K7NGS",
                channel_report_enabled=True,
            ),
            web=WebConfig(host="127.0.0.1", port=0),
            mercury=MercuryConfig(
                enabled=False,
                host="shack.localdomain",
                port=8750,
                callsign="K7NGS-5",
                frequency_hz=7_103_500,
            ),
            ardop=ArdopConfig(
                enabled=False,
                host="shack.localdomain",
                port=8535,
                callsign="K7NGS-5",
                grid_square="CN86RX",
                frequency_hz=7_103_500,
            ),
        )
        mercury = MercuryClient(
            host="shack.localdomain",
            port=8750,
            callsign="K7NGS-5",
            frequency_hz=7_103_500,
            grid_square="CN86RX",
            enabled=False,
        )
        mercury.set_listen = AsyncMock(return_value=True)
        mercury.send_beacon_now = AsyncMock(return_value=(True, "STATION L2 sent"))
        mercury.disconnect_active = AsyncMock(return_value=True)
        mercury.abort_active = AsyncMock(return_value=True)

        ardop = ArdopClient(
            host="shack.localdomain",
            port=8535,
            callsign="K7NGS-5",
            grid_square="CN86RX",
            frequency_hz=7_103_500,
            enabled=False,
        )
        ardop.set_listen = AsyncMock(return_value=True)
        ardop.send_id_now = AsyncMock(return_value=(True, "SENDID sent"))
        ardop.disconnect_active = AsyncMock(return_value=True)
        ardop.abort_active = AsyncMock(return_value=True)

        reporter = ChannelReporter(cfg, mercury=mercury, ardop=ardop)
        reporter.report_now = AsyncMock(return_value=True)
        reporter.delete_channel = AsyncMock(return_value=(True, 200, "{}"))

        stats = [
            SessionStats(
                remote_callsign="W1AW",
                transport="mercury",
                bandwidth_hz=2300,
                status="active",
            ),
            SessionStats(
                remote_callsign="K1ABC",
                transport="ardop",
                bandwidth_hz=2000,
                status="closed",
            ),
        ]
        app_obj = WebApp(
            cfg,
            stats,
            channel_reporter=reporter,
            mercury=mercury,
            ardop=ardop,
        )
        async with TestClient(TestServer(app_obj._app)) as client:
            # Dashboard renders Mercury, ARDOP, and Channels sections + transport badges
            idx = await client.get("/")
            assert idx.status == 200
            html = await idx.text()
            assert "mercury-section" in html
            assert "ardop-section" in html
            assert "channels-section" in html
            assert "badge-mercury" in html
            assert "badge-ardop" in html

            # GET /api/mercury/status & POST /api/mercury/config
            assert (await client.get("/api/mercury/status")).status == 200
            m_upd = await client.post(
                "/api/mercury/config",
                json={
                    "enabled": True,
                    "host": "shack.localdomain",
                    "port": 8750,
                    "data_port": None,
                    "bcast_port": 8752,
                    "callsign": "K7NGS-5",
                    "secondary_callsigns": ["K7NGS-10"],
                    "bandwidth_hz": 500,
                    "frequency_hz": 7_103_500,
                    "power_watts": 25,
                    "service_code": "MERCURY",
                    "channel_report_enabled": True,
                    "beacon_enabled": True,
                    "beacon_mode": "station",
                    "beacon_interval_secs": 600,
                    "rig_group": "ft991",
                    "listen_enabled": True,
                    "cwid": True,
                    "busy_detect": False,
                },
            )
            assert m_upd.status == 200
            m_data = (await m_upd.json())["mercury"]
            assert m_data["enabled"] is True
            assert m_data["bandwidth_hz"] == 500
            assert cfg.mercury.bandwidth_hz == 500
            assert cfg.mercury.channel_report_enabled is True

            # Mercury actions & validation
            assert (await client.post("/api/mercury/config", json={"enabled": "yes"})).status == 400
            assert (await client.post("/api/mercury/config", json={"bandwidth_hz": 999})).status == 400
            assert (await client.post("/api/mercury/action", json={"action": "bogus"})).status == 400
            assert (await client.post("/api/mercury/action", json={"action": "reconnect"})).status == 200
            assert (await client.post("/api/mercury/action", json={"action": "listen_off"})).status == 200
            assert (await client.post("/api/mercury/action", json={"action": "beacon_now"})).status == 200
            assert (await client.post("/api/mercury/action", json={"action": "disconnect"})).status == 200
            assert (await client.post("/api/mercury/action", json={"action": "abort"})).status == 200
            mercury.send_beacon_now = AsyncMock(return_value=(False, "channel busy"))
            assert (await client.post("/api/mercury/action", json={"action": "beacon_now"})).status == 409

            # GET /api/ardop/status & POST /api/ardop/config
            assert (await client.get("/api/ardop/status")).status == 200
            a_upd = await client.post(
                "/api/ardop/config",
                json={
                    "enabled": True,
                    "host": "shack.localdomain",
                    "port": 8535,
                    "data_port": None,
                    "callsign": "K7NGS-5",
                    "aux_callsigns": "K7NGS-10",
                    "grid_square": "CN86rx",
                    "arq_bw": "2000MAX",
                    "arq_timeout_secs": 90,
                    "cwid": "TRUE",
                    "busydet": 5,
                    "drivelevel": 80,
                    "frequency_hz": 7_103_500,
                    "power_watts": 25,
                    "service_code": "PUBLIC",
                    "channel_report_enabled": True,
                    "beacon_enabled": True,
                    "beacon_interval_secs": 600,
                    "rig_group": "ft991",
                    "listen_enabled": True,
                },
            )
            assert a_upd.status == 200
            a_data = (await a_upd.json())["ardop"]
            assert a_data["enabled"] is True
            assert a_data["drivelevel"] == 80
            assert cfg.ardop.drivelevel == 80

            # ARDOP actions & validation
            assert (await client.post("/api/ardop/config", json={"arq_bw": "BAD"})).status == 400
            assert (await client.post("/api/ardop/config", json={"port": True})).status == 400
            assert (await client.post("/api/ardop/action", json={"action": "bogus"})).status == 400
            assert (await client.post("/api/ardop/action", json={"action": "reconnect"})).status == 200
            assert (await client.post("/api/ardop/action", json={"action": "listen_off"})).status == 200
            assert (await client.post("/api/ardop/action", json={"action": "send_id"})).status == 200
            assert (await client.post("/api/ardop/action", json={"action": "disconnect"})).status == 200
            assert (await client.post("/api/ardop/action", json={"action": "abort"})).status == 200
            ardop.send_id_now = AsyncMock(return_value=(False, "not DISC"))
            assert (await client.post("/api/ardop/action", json={"action": "send_id"})).status == 409

            # Channels endpoints
            ch_resp = await client.get("/api/channels")
            assert ch_resp.status == 200
            channels = (await ch_resp.json())["channels"]
            assert {c["transport"] for c in channels} == {"ax25", "mercury", "ardop"}

            rep_one = await client.post("/api/channel/report", json={"transport": "mercury"})
            assert rep_one.status == 200
            reporter.report_now.assert_awaited_with(transport="mercury")
            assert (await client.post("/api/channel/report", json={"transport": "bad"})).status == 400

            del_resp = await client.post(
                "/api/channel/delete",
                json={"callsign": "K7NGS-5", "frequency_hz": 144_930_000, "mode_code": 1200},
            )
            assert del_resp.status == 200
            reporter.delete_channel.assert_awaited_once_with(
                callsign="K7NGS-5", frequency_hz=144_930_000, mode_code=1200
            )
            assert (await client.post("/api/channel/delete", json={"callsign": ""})).status == 400

            # Prometheus metrics include mercury & ardop gauges and counters
            metrics_resp = await client.get("/metrics")
            assert metrics_resp.status == 200
            metrics_txt = await metrics_resp.text()
            assert "rmsgateway_mercury_enabled 1" in metrics_txt
            assert "rmsgateway_mercury_beacons_tx_total" in metrics_txt
            assert "rmsgateway_ardop_enabled 1" in metrics_txt
            assert "rmsgateway_ardop_beacons_tx_total" in metrics_txt

    @pytest.mark.asyncio
    async def test_mercury_ardop_and_delete_return_503_when_unattached(self, web_client):
        client, _ = web_client
        assert (await client.get("/api/mercury/status")).status == 200
        assert (await client.get("/api/ardop/status")).status == 200
        assert (await client.get("/api/channels")).status == 200
        assert (await client.post("/api/mercury/config", json={"enabled": True})).status == 503
        assert (await client.post("/api/mercury/action", json={"action": "reconnect"})).status == 503
        assert (await client.post("/api/ardop/config", json={"enabled": True})).status == 503
        assert (await client.post("/api/ardop/action", json={"action": "reconnect"})).status == 503
        assert (
            await client.post(
                "/api/channel/delete",
                json={"callsign": "K7NGS-5", "frequency_hz": 144930000, "mode_code": 1200},
            )
        ).status == 503


class TestDashboardActiveTransportClarity:
    def test_safe_inline_json_escapes_script_breakout(self):
        from rmsgateway.web.app import _safe_inline_json

        raw = _safe_inline_json({"msg": "</script><img src=x>&\x00\n\r\t\u2028\u2029", "flag": False})
        assert "</script>" not in raw
        assert "\\u003c/script\\u003e" in raw
        assert "\\u0026" in raw
        assert "\\u0000" in raw
        assert "\n" not in raw
        assert "\r" not in raw
        assert "\u2028" not in raw
        assert "\u2029" not in raw
        assert '"flag": false' in raw

    def test_active_transports_expanded_and_disabled_collapsed(self):
        html = _render_dashboard(
            callsign="K7NGS-5",
            frequency_hz=144_930_000,
            grid_square="CN86RX",
            version="0.1.0",
            uptime="0h 5m 0s",
            active_sessions=[],
            recent_sessions=[],
            kiss_enabled=True,
            kiss_connected=True,
            kiss_host="direwolf.localdomain",
            kiss_port=8011,
            mercury_status={
                "enabled": True,
                "connected": True,
                "host": "shack.localdomain",
                "port": 8750,
                "data_port": 8751,
                "bcast_port": 8752,
                "callsign": "K7NGS-5",
                "bandwidth_hz": 2300,
                "frequency_hz": 7_103_500,
                "dial_frequency_hz": 7_102_000,
                "power_watts": 25,
                "service_code": "MERCURY",
                "channel_report_enabled": True,
                "beacon_enabled": True,
                "beacon_mode": "station",
                "tnc_version": "MERCURY HF v4.9.0 (Mercury v1.9.28)",
            },
            ultra_status={"enabled": False, "connected": False, "host": "shack.localdomain", "port": 8950},
            ardop_status={"enabled": False, "connected": False, "host": "shack.localdomain", "port": 8535},
        )
        # Dynamic header subtitle and overview stat show both running transports
        assert "AX.25 144.9300 MHz (1200 bd) · Mercury 7.1020 MHz USB · CN86RX" in html
        assert "2 / 4" in html
        assert "AX.25 · Mercury" in html
        assert "Disabled Transports (2): ProjectUltra, ARDOP" in html

        # Active container holds AX.25 and Mercury; collapsed <details> holds ProjectUltra and ARDOP
        active_start = html.index('id="active-transports-container"')
        inactive_start = html.index('id="inactive-transports-details"')
        active_slice = html[active_start:inactive_start]
        inactive_slice = html[inactive_start:]
        assert 'id="ax25-section"' in active_slice
        assert 'id="mercury-section"' in active_slice
        assert 'id="ultra-section"' not in active_slice
        assert 'id="ardop-section"' not in active_slice
        assert 'id="ultra-section"' in inactive_slice
        assert 'id="ardop-section"' in inactive_slice

    @pytest.mark.asyncio
    async def test_settings_includes_kiss_connection_fields(self):
        from aiohttp.test_utils import TestClient, TestServer

        cfg = _make_config()
        cfg.direwolf.host = "direwolf.localdomain"
        cfg.direwolf.port = 8011
        kiss = MagicMock()
        kiss.is_connected = True
        app_obj = WebApp(cfg, [], kiss=kiss)
        async with TestClient(TestServer(app_obj._app)) as client:
            resp = await client.get("/api/settings")
            assert resp.status == 200
            data = await resp.json()
            assert data["kiss_enabled"] is True
            assert data["kiss_connected"] is True
            assert data["kiss_host"] == "direwolf.localdomain"
            assert data["kiss_port"] == 8011
