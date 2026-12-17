"""Tests for cms/channel.py — channel registration heartbeat."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from rmsgateway.cms.channel import _CHANNEL_PATH, HEARTBEAT_INTERVAL, ChannelReporter


def _make_config(
    callsign="W1AW-5",
    frequency_hz=144_930_000,
    baud_rate=1200,
    power=10,
    height=20,
    gain=5,
    direction=0,
    grid_square="CN86rx",
    api_host="api.winlink.org",
    api_port=80,
    api_key="TESTKEY",
    cms_callsign="W1AW",
):
    cfg = MagicMock()
    cfg.gateway.callsign = callsign
    cfg.gateway.frequency_hz = frequency_hz
    cfg.gateway.baud_rate = baud_rate
    cfg.gateway.power_watts = power
    cfg.gateway.antenna_height_ft = height
    cfg.gateway.antenna_gain_db = gain
    cfg.gateway.antenna_direction = direction
    cfg.gateway.grid_square = grid_square.upper()
    cfg.cms.api_host = api_host
    cfg.cms.api_port = api_port
    cfg.cms.api_key = api_key
    cfg.cms.cms_callsign = cms_callsign
    return cfg


class TestChannelReporter:
    @pytest.mark.asyncio
    async def test_report_success_logs_info(self, caplog):
        cfg = _make_config()
        reporter = ChannelReporter(cfg)

        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.text = AsyncMock(return_value="OK")
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=mock_resp)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch("rmsgateway.cms.channel.aiohttp.ClientSession", return_value=mock_session):
            import logging
            with caplog.at_level(logging.INFO, logger="rmsgateway.cms.channel"):
                await reporter._report()

        assert any("Registered" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_report_http_400_logs_warning(self, caplog):
        cfg = _make_config()
        reporter = ChannelReporter(cfg)

        mock_resp = AsyncMock()
        mock_resp.status = 400
        mock_resp.text = AsyncMock(return_value="Bad Request")
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=mock_resp)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch("rmsgateway.cms.channel.aiohttp.ClientSession", return_value=mock_session):
            import logging
            with caplog.at_level(logging.WARNING, logger="rmsgateway.cms.channel"):
                await reporter._report()

        assert any("HTTP 400" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_report_connection_error_logs_warning(self, caplog):
        cfg = _make_config()
        reporter = ChannelReporter(cfg)

        with patch(
            "rmsgateway.cms.channel.aiohttp.ClientSession",
            side_effect=aiohttp.ClientConnectionError("refused"),
        ):
            import logging
            with caplog.at_level(logging.WARNING, logger="rmsgateway.cms.channel"):
                await reporter._report()

        assert any("failed" in r.message.lower() for r in caplog.records)

    @pytest.mark.asyncio
    async def test_report_timeout_logs_warning(self, caplog):
        cfg = _make_config()
        reporter = ChannelReporter(cfg)

        with patch(
            "rmsgateway.cms.channel.aiohttp.ClientSession",
            side_effect=TimeoutError("timeout"),
        ):
            import logging
            with caplog.at_level(logging.WARNING, logger="rmsgateway.cms.channel"):
                await reporter._report()

        assert any("failed" in r.message.lower() or "retry" in r.message.lower()
                   for r in caplog.records)

    @pytest.mark.asyncio
    async def test_report_includes_key_in_params(self):
        cfg = _make_config(api_key="MYAPIKEY123")
        reporter = ChannelReporter(cfg)

        captured_url = []

        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.text = AsyncMock(return_value="OK")
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()

        def capture_get(url, **kwargs):
            captured_url.append(url)
            return mock_resp

        mock_session.get = MagicMock(side_effect=capture_get)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch("rmsgateway.cms.channel.aiohttp.ClientSession", return_value=mock_session):
            await reporter._report()

        assert captured_url
        assert "MYAPIKEY123" in captured_url[0]

    @pytest.mark.asyncio
    async def test_report_uses_winlink_mode_mapping_for_packet_baud(self):
        cfg = _make_config(baud_rate=9600)
        reporter = ChannelReporter(cfg)

        captured_url = []

        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.text = AsyncMock(return_value="{}")
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()

        def capture_get(url, **kwargs):
            captured_url.append(url)
            return mock_resp

        mock_session.get = MagicMock(side_effect=capture_get)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch("rmsgateway.cms.channel.aiohttp.ClientSession", return_value=mock_session):
            await reporter._report()

        # Winlink ModeMappings enum: Packet9600 = 3, Baud = 9600, format = json
        assert "Mode=3" in captured_url[0]
        assert "Baud=9600" in captured_url[0]
        assert "format=json" in captured_url[0]

    @pytest.mark.asyncio
    async def test_stop_prevents_further_runs(self):
        cfg = _make_config()
        reporter = ChannelReporter(cfg)
        await reporter.stop()
        assert reporter._stopping is True

    @pytest.mark.asyncio
    async def test_run_stops_on_cancellation(self):
        cfg = _make_config()
        reporter = ChannelReporter(cfg)

        with patch.object(reporter, "_report", new_callable=AsyncMock):
            task = asyncio.create_task(reporter.run())
            await asyncio.sleep(0.01)
            task.cancel()
            # run() catches CancelledError internally and breaks cleanly
            await task  # should complete without raising

    def test_heartbeat_interval_is_reasonable(self):
        """Channel must be reported at least every 6 hours."""
        assert HEARTBEAT_INTERVAL <= 6 * 3600

    def test_channel_path_constant(self):
        assert _CHANNEL_PATH == "/channel/add"

    def test_update_settings_mutates_and_clamps(self):
        cfg = _make_config()
        reporter = ChannelReporter(cfg)
        reporter.update_settings(enabled=False, interval_secs=60)
        assert reporter.enabled is False
        assert reporter.interval_secs == 300
        reporter.update_settings(enabled=True, interval_secs=99999)
        assert reporter.enabled is True
        assert reporter.interval_secs == 7200

    @pytest.mark.asyncio
    async def test_report_now_calls_report(self):
        cfg = _make_config()
        reporter = ChannelReporter(cfg)
        with patch.object(
            reporter, "_report", new_callable=AsyncMock, return_value=True
        ) as mock_rep:
            ok = await reporter.report_now()
            assert ok is True
            mock_rep.assert_awaited_once()


# ── Password hash ──────────────────────────────────────────────────────────────

class TestPasswordHash:
    def test_returns_8_chars(self):
        from rmsgateway.cms.channel import _password_hash
        result = _password_hash("mysecretpassword")
        assert len(result) == 8

    def test_returns_uppercase_hex(self):
        from rmsgateway.cms.channel import _password_hash
        result = _password_hash("abc")
        assert result == result.upper()
        assert all(c in "0123456789ABCDEF" for c in result)

    def test_is_deterministic(self):
        from rmsgateway.cms.channel import _password_hash
        assert _password_hash("abc") == _password_hash("abc")

    def test_different_passwords_differ(self):
        from rmsgateway.cms.channel import _password_hash
        assert _password_hash("abc") != _password_hash("xyz")


# ── EventLog wiring ────────────────────────────────────────────────────────────

class TestChannelReporterEventLog:
    """Cover the event_log recording paths in ChannelReporter._report()."""

    def _make_mock_http(self, status: int = 200, body: str = "OK"):
        """Return a fully-mocked aiohttp session that returns the given status."""
        from unittest.mock import AsyncMock, MagicMock
        mock_resp = AsyncMock()
        mock_resp.status = status
        mock_resp.text = AsyncMock(return_value=body)
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=mock_resp)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)
        return mock_session

    @pytest.mark.asyncio
    async def test_success_records_ok_event(self):
        from unittest.mock import patch

        from rmsgateway.event_log import EventLog
        cfg = _make_config()
        el = EventLog()
        reporter = ChannelReporter(cfg, event_log=el)

        with patch("rmsgateway.cms.channel.aiohttp.ClientSession",
                   return_value=self._make_mock_http(200)):
            await reporter._report()

        assert len(el) == 1
        assert el.to_list()[0]["status"] == "ok"
        assert el.to_list()[0]["kind"] == "channel_reg"

    @pytest.mark.asyncio
    async def test_http_error_records_warning_event(self):
        from unittest.mock import patch

        from rmsgateway.event_log import EventLog
        cfg = _make_config()
        el = EventLog()
        reporter = ChannelReporter(cfg, event_log=el)

        with patch("rmsgateway.cms.channel.aiohttp.ClientSession",
                   return_value=self._make_mock_http(400, "Bad Request")):
            await reporter._report()

        assert len(el) == 1
        assert el.to_list()[0]["status"] == "warning"

    @pytest.mark.asyncio
    async def test_network_error_records_error_event(self):
        from unittest.mock import patch

        from rmsgateway.event_log import EventLog
        cfg = _make_config()
        el = EventLog()
        reporter = ChannelReporter(cfg, event_log=el)

        with patch("rmsgateway.cms.channel.aiohttp.ClientSession",
                   side_effect=aiohttp.ClientConnectionError("refused")):
            await reporter._report()

        assert len(el) == 1
        assert el.to_list()[0]["status"] == "error"
        assert "refused" in el.to_list()[0]["detail"]

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates(self):
        from unittest.mock import patch
        cfg = _make_config()
        reporter = ChannelReporter(cfg)

        with patch("rmsgateway.cms.channel.aiohttp.ClientSession",
                   side_effect=asyncio.CancelledError()), pytest.raises(asyncio.CancelledError):
            await reporter._report()

    @pytest.mark.asyncio
    async def test_unexpected_exception_logged(self, caplog):
        import logging
        from unittest.mock import patch
        cfg = _make_config()
        reporter = ChannelReporter(cfg)

        with (
            patch("rmsgateway.cms.channel.aiohttp.ClientSession",
                  side_effect=RuntimeError("boom")),
            caplog.at_level(logging.ERROR, logger="rmsgateway.cms.channel"),
        ):
            await reporter._report()

        assert any("Unexpected" in r.message or "boom" in r.message
                   for r in caplog.records)
