"""Tests for event_log.py — rolling gateway event buffer."""

from __future__ import annotations

import pytest

from rmsgateway.event_log import EVENT_LOG_MAX, EventEntry, EventLog


class TestEventEntry:
    def test_to_dict_has_required_keys(self):
        import time
        e = EventEntry(
            ts=time.time(),
            kind="beacon",
            status="ok",
            description="K7NGS-5 — beacon TX (startup)",
        )
        d = e.to_dict()
        assert "ts" in d
        assert "time" in d
        assert "kind" in d
        assert "status" in d
        assert "description" in d
        assert "detail" in d

    def test_time_format(self):
        import time
        e = EventEntry(ts=time.time(), kind="beacon", status="ok", description="x")
        parts = e.to_dict()["time"].split(":")
        assert len(parts) == 3

    def test_detail_defaults_empty(self):
        import time
        e = EventEntry(ts=time.time(), kind="beacon", status="ok", description="x")
        assert e.detail == ""


class TestEventLog:
    def test_empty_on_init(self):
        el = EventLog()
        assert len(el) == 0

    def test_record_beacon_success(self):
        el = EventLog()
        el.record_beacon("K7NGS-5", "startup", success=True)
        assert len(el) == 1
        entry = el.to_list()[0]
        assert entry["kind"] == "beacon"
        assert entry["status"] == "ok"
        assert "startup" in entry["description"]

    def test_record_beacon_failure(self):
        el = EventLog()
        el.record_beacon("K7NGS-5", "periodic", success=False, error="TX error")
        entry = el.to_list()[0]
        assert entry["status"] == "error"
        assert entry["detail"] == "TX error"

    def test_record_beacon_trigger_in_description(self):
        el = EventLog()
        for trigger in ("startup", "periodic", "session-end"):
            el.record_beacon("K7NGS-5", trigger)
        descs = [e["description"] for e in el.to_list()]
        assert any("session-end" in d for d in descs)
        assert any("periodic" in d for d in descs)
        assert any("startup" in d for d in descs)

    def test_record_channel_reg_success(self):
        el = EventLog()
        el.record_channel_reg(
            "K7NGS-5", 144930000, "api.winlink.org",
            http_status=200, success=True,
        )
        entry = el.to_list()[0]
        assert entry["kind"] == "channel_reg"
        assert entry["status"] == "ok"
        assert "144.9300" in entry["description"]
        assert "HTTP 200" in entry["detail"]

    def test_record_channel_reg_http_failure(self):
        el = EventLog()
        el.record_channel_reg(
            "K7NGS-5", 144930000, "api.winlink.org",
            http_status=503, success=False, error="Service unavailable",
        )
        entry = el.to_list()[0]
        assert entry["status"] == "warning"  # HTTP error → warning
        assert "registration failed" in entry["description"]

    def test_record_channel_reg_network_error(self):
        el = EventLog()
        el.record_channel_reg(
            "K7NGS-5", 144930000, "api.winlink.org",
            success=False, error="Connection refused",
        )
        entry = el.to_list()[0]
        assert entry["status"] == "error"
        assert "Connection refused" in entry["detail"]

    def test_to_list_newest_first(self):
        el = EventLog()
        el.record_beacon("K7NGS-5", "startup")
        el.record_channel_reg("K7NGS-5", 144930000, "api.winlink.org", success=True)
        entries = el.to_list()
        assert entries[0]["kind"] == "channel_reg"
        assert entries[1]["kind"] == "beacon"

    def test_to_list_respects_limit(self):
        el = EventLog()
        for _i in range(20):
            el.record_beacon("K7NGS-5", "periodic")
        assert len(el.to_list(limit=5)) == 5

    def test_rolling_window(self):
        el = EventLog(maxlen=3)
        for _ in range(10):
            el.record_beacon("K7NGS-5", "periodic")
        assert len(el) == 3

    def test_default_maxlen(self):
        assert EVENT_LOG_MAX == 100

    def test_record_never_raises(self):
        el = EventLog()
        # Should silently suppress any internal error
        el.record_beacon("", "")   # empty strings
        el.record_channel_reg("", -1, "", success=True)

    def test_all_fields_in_to_dict(self):
        el = EventLog()
        el.record_channel_reg("K7NGS-5", 144930000, "api.winlink.org",
                               http_status=200, success=True)
        d = el.to_list()[0]
        for key in ("ts", "time", "kind", "status", "description", "detail"):
            assert key in d, f"Missing key: {key}"

    def test_record_ultra_event(self):
        el = EventLog()
        el.record_ultra("Connected to ProjectUltra shack.localdomain:8950", status="ok", detail="v0.3")
        entry = el.to_list()[0]
        assert entry["kind"] == "ultra"
        assert entry["status"] == "ok"
        assert "ProjectUltra" in entry["description"]
        assert entry["detail"] == "v0.3"

    def test_record_mercury_and_ardop_entries(self):
        el = EventLog()
        el.record_mercury("K7NGS-5 — RF beacon (station/manual)", status="ok", detail="dial=7105000")
        el.record_ardop("K7NGS-5 — SENDID (manual)", status="warning", detail="busy")
        entries = el.to_list()
        assert entries[0]["kind"] == "ardop"
        assert entries[0]["status"] == "warning"
        assert entries[1]["kind"] == "mercury"
        assert entries[1]["status"] == "ok"

    def test_empty_log_is_still_truthy(self):
        """An empty EventLog must be truthy.

        Python's default __bool__ delegates to __len__, which returns 0 for an
        empty collection — making `if event_log:` silently skip recording at
        startup before any events have been written.
        """
        el = EventLog()
        assert len(el) == 0          # confirms it IS empty
        assert bool(el) is True      # but must still be truthy
        assert el                    # pythonic guard must pass


@pytest.mark.asyncio
async def test_web_gateway_events_endpoint():
    """GET /gateway-events returns JSON with event entries."""
    from aiohttp.test_utils import TestClient, TestServer

    from rmsgateway.event_log import EventLog
    from rmsgateway.web.app import WebApp

    def _cfg():
        from unittest.mock import MagicMock
        cfg = MagicMock()
        cfg.gateway.callsign = "K7NGS-5"
        cfg.gateway.frequency_hz = 144930000
        cfg.gateway.grid_square = "CN86RX"
        cfg.web.host = "127.0.0.1"
        cfg.web.port = 0
        return cfg

    el = EventLog()
    el.record_beacon("K7NGS-5", "startup")
    el.record_channel_reg("K7NGS-5", 144930000, "api.winlink.org",
                           http_status=200, success=True)

    app_obj = WebApp(_cfg(), [], event_log=el)
    async with TestClient(TestServer(app_obj._app)) as client:
        resp = await client.get("/gateway-events")
        assert resp.status == 200
        data = await resp.json()
        assert isinstance(data, list)
        assert len(data) == 2
        kinds = {e["kind"] for e in data}
        assert "beacon" in kinds
        assert "channel_reg" in kinds


@pytest.mark.asyncio
async def test_web_gateway_events_empty():
    """GET /gateway-events returns empty list when no event_log provided."""
    from aiohttp.test_utils import TestClient, TestServer

    from rmsgateway.web.app import WebApp

    def _cfg():
        from unittest.mock import MagicMock
        cfg = MagicMock()
        cfg.gateway.callsign = "K7NGS-5"
        cfg.gateway.frequency_hz = 144930000
        cfg.gateway.grid_square = "CN86RX"
        cfg.web.host = "127.0.0.1"
        cfg.web.port = 0
        return cfg

    app_obj = WebApp(_cfg(), [], event_log=None)
    async with TestClient(TestServer(app_obj._app)) as client:
        resp = await client.get("/gateway-events")
        assert resp.status == 200
        data = await resp.json()
        assert data == []
