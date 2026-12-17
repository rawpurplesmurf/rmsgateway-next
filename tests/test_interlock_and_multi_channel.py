"""Unit tests for SharedRigInterlock, multi-transport ChannelReporter, and Gateway wiring."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from rmsgateway.ardop.client import ArdopClient
from rmsgateway.cms.channel import (
    ChannelReporter,
    ardop_mode_code,
    mercury_mode_code,
    mode_label,
    packet_mode_code,
)
from rmsgateway.config import (
    ArdopConfig,
    CmsConfig,
    Config,
    DirewolfConfig,
    GatewayConfig,
    MercuryConfig,
    WebConfig,
)
from rmsgateway.event_log import EventLog
from rmsgateway.interlock import SharedRigInterlock
from rmsgateway.main import Gateway
from rmsgateway.mercury.client import MercuryClient


def _build_full_config(
    *,
    kiss_enabled: bool = True,
    mercury_enabled: bool = True,
    mercury_ch: bool = True,
    ardop_enabled: bool = True,
    ardop_ch: bool = True,
    api_key: str = "SUPERSECRETKEY99",
) -> Config:
    return Config(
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
        direwolf=DirewolfConfig(host="direwolf.localdomain", port=8011, enabled=kiss_enabled),
        cms=CmsConfig(
            host="cms.winlink.org",
            port=8772,
            api_host="api.winlink.org",
            api_port=80,
            api_key=api_key,
            cms_callsign="K7NGS",
            channel_report_enabled=kiss_enabled,
        ),
        web=WebConfig(host="127.0.0.1", port=0),
        mercury=MercuryConfig(
            enabled=mercury_enabled,
            host="shack.localdomain",
            port=8750,
            callsign="K7NGS-5",
            bandwidth_hz=2300,
            frequency_hz=7_106_500,
            power_watts=25,
            service_code="MERCURY",
            channel_report_enabled=mercury_ch,
        ),
        ardop=ArdopConfig(
            enabled=ardop_enabled,
            host="shack.localdomain",
            port=8535,
            callsign="K7NGS-5",
            grid_square="CN86RX",
            arq_bw="2000MAX",
            frequency_hz=7_106_500,
            power_watts=25,
            service_code="PUBLIC",
            channel_report_enabled=ardop_ch,
        ),
    )


class TestSharedRigInterlock:
    def test_empty_group_is_noop(self) -> None:
        il = SharedRigInterlock()
        assert il.acquire_session("", "mercury") is True
        assert il.is_rig_busy("", exclude_transport="ardop") is False
        assert il.has_active_session("") is False
        il.set_ptt("", "mercury", True)
        assert il.is_rig_busy("", exclude_transport="ardop") is False
        il.release_session("", "mercury")
        assert il.snapshot() == {}

    def test_session_and_ptt_coordination(self) -> None:
        il = SharedRigInterlock()
        assert il.acquire_session("FT991", "mercury") is True
        assert il.acquire_session("ft991", "ardop") is False
        assert il.has_active_session("ft991", exclude_transport="ardop") is True
        assert il.has_active_session("ft991", exclude_transport="mercury") is False
        assert il.is_rig_busy("ft991", exclude_transport="ardop") is True
        assert il.is_rig_busy("ft991", exclude_transport="mercury") is False

        il.set_ptt("ft991", "mercury", True)
        snap = il.snapshot()
        assert snap["ft991"]["active_session_owner"] == "mercury"
        assert snap["ft991"]["ptt_owners"] == ["mercury"]

        il.release_session("ft991", "ardop")  # wrong owner -> ignored
        assert il.has_active_session("ft991") is True
        il.release_session("ft991", "mercury")
        assert il.has_active_session("ft991") is False
        assert il.is_rig_busy("ft991", exclude_transport="ardop") is True  # PTT still held

        il.set_ptt("ft991", "mercury", False)
        assert il.is_rig_busy("ft991", exclude_transport="ardop") is False

    @pytest.mark.asyncio
    async def test_tx_lock_is_asyncio_lock(self) -> None:
        il = SharedRigInterlock()
        lock_a = il.tx_lock("ft991")
        lock_b = il.tx_lock("FT991")
        assert lock_a is lock_b
        async with lock_a:
            assert lock_b.locked() is True
        assert lock_b.locked() is False
        async with il.tx_lock(""):
            assert True


class TestWinlinkModeMappingsAndMultiChannel:
    def test_mode_mappings(self) -> None:
        assert packet_mode_code(300) == 0
        assert packet_mode_code(1200) == 0
        assert packet_mode_code(2400) == 1
        assert packet_mode_code(4800) == 2
        assert packet_mode_code(9600) == 3
        assert packet_mode_code(19200) == 4
        assert packet_mode_code(38400) == 5

        assert mercury_mode_code(500) == 53
        assert mercury_mode_code(2300) == 50
        assert mercury_mode_code(2750) == 54

        assert ardop_mode_code("200MAX") == 40
        assert ardop_mode_code("500FORCED") == 41
        assert ardop_mode_code("1000MAX") == 42
        assert ardop_mode_code("2000MAX") == 43
        assert ardop_mode_code("2000FM") == 44
        assert ardop_mode_code("FMWIDE") == 45

        assert mode_label(0, "PUBLIC") == "Packet 1200"
        assert mode_label(50, "MERCURY") == "Mercury 2300"
        assert mode_label(53, "MERCURY") == "Mercury 500"
        assert mode_label(43, "PUBLIC") == "ARDOP 2000"

    @pytest.mark.asyncio
    async def test_multi_channel_report_and_key_redaction(self, caplog) -> None:
        cfg = _build_full_config()
        el = EventLog()
        reporter = ChannelReporter(cfg, event_log=el)
        specs = reporter.active_channels()
        assert [s.transport for s in specs] == ["ax25", "mercury", "ardop"]
        assert specs[0].mode_code == 0 and specs[0].baud == 1200 and specs[0].service_code == "PUBLIC"
        assert specs[1].mode_code == 50 and specs[1].baud == 0 and specs[1].service_code == "MERCURY"
        assert specs[2].mode_code == 43 and specs[2].baud == 0 and specs[2].service_code == "PUBLIC"

        captured_urls: list[str] = []
        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.text = AsyncMock(return_value='{"Key":"SUPERSECRETKEY99","ok":true}')
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(side_effect=lambda u, **kw: (captured_urls.append(u), mock_resp)[1])
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with (
            patch("rmsgateway.cms.channel.aiohttp.ClientSession", return_value=mock_session),
            caplog.at_level(logging.DEBUG, logger="rmsgateway.cms.channel"),
        ):
            ok = await reporter.report_now()

        assert ok is True
        assert len(captured_urls) == 3
        assert "Mode=0" in captured_urls[0] and "ServiceCode=PUBLIC" in captured_urls[0]
        assert "Mode=50" in captured_urls[1] and "ServiceCode=MERCURY" in captured_urls[1]
        assert "Mode=43" in captured_urls[2] and "ServiceCode=PUBLIC" in captured_urls[2]
        assert all("format=json" in u for u in captured_urls)
        # Ensure API key never leaks into any log record
        assert "SUPERSECRETKEY99" not in caplog.text

        statuses = reporter.get_channel_statuses()
        assert len(statuses) == 3
        assert all(st["reports_total"] == 1 for st in statuses)

    @pytest.mark.asyncio
    async def test_delete_channel_posts_json_without_leaking_key(self) -> None:
        cfg = _build_full_config()
        el = EventLog()
        reporter = ChannelReporter(cfg, event_log=el)

        captured_post: list[tuple[str, dict[str, object]]] = []
        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.text = AsyncMock(return_value="{}")
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()

        def _cap_post(url: str, **kwargs: object) -> AsyncMock:
            captured_post.append((url, kwargs))
            return mock_resp

        mock_session.post = MagicMock(side_effect=_cap_post)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch("rmsgateway.cms.channel.aiohttp.ClientSession", return_value=mock_session):
            ok, status, _ = await reporter.delete_channel("K7NGS-5", 144_930_000, 1200)

        assert ok is True
        assert status == 200
        assert captured_post[0][0].endswith("/channel/delete?format=json")
        body = captured_post[0][1]["json"]
        assert body == {
            "Callsign": "K7NGS-5",
            "Frequency": 144_930_000,
            "Mode": 1200,
            "Key": "SUPERSECRETKEY99",
        }
        assert len(el) == 1

    @pytest.mark.asyncio
    async def test_missing_api_key_reports_cleanly_without_http_call(self) -> None:
        cfg = _build_full_config(api_key="")
        el = EventLog()
        reporter = ChannelReporter(cfg, event_log=el)
        ok = await reporter.report_now(transport="ax25")
        assert ok is False
        assert reporter.get_counters()["report_failures_total"] == 1
        assert len(el) == 1

    @pytest.mark.asyncio
    async def test_gateway_attaches_mercury_and_ardop_and_stops_cleanly(self) -> None:
        cfg = _build_full_config()
        gw = Gateway(cfg)
        assert isinstance(gw.mercury, MercuryClient)
        assert isinstance(gw.ardop, ArdopClient)
        assert gw.mercury.enabled is True
        assert gw.ardop.enabled is True
        assert len(gw.channel_reporter.active_channels()) == 3

        gw.kiss.stop = AsyncMock()
        gw.ultra.stop = AsyncMock()
        gw.mercury.stop = AsyncMock()
        gw.ardop.stop = AsyncMock()
        gw.channel_reporter.stop = AsyncMock()
        gw.station_id.stop = AsyncMock()

        mock_m_sess = MagicMock()
        mock_m_sess.close = AsyncMock()
        gw._mercury_sessions["mercury:W1AW"] = mock_m_sess
        mock_a_sess = MagicMock()
        mock_a_sess.close = AsyncMock()
        gw._ardop_sessions["ardop:W1AW"] = mock_a_sess

        await gw.stop()
        mock_m_sess.close.assert_awaited_once()
        mock_a_sess.close.assert_awaited_once()
        gw.mercury.stop.assert_awaited_once()
        gw.ardop.stop.assert_awaited_once()
