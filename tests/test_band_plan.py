"""Comprehensive unit tests for FCC Part 97 ACDS cross-band guardrails."""

from __future__ import annotations

import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp.test_utils import TestClient, TestServer

from rmsgateway.ardop.client import ArdopClient
from rmsgateway.band_plan import (
    BandPlanViolationError,
    frequency_to_band,
    resolve_occupied_bandwidth_hz,
    validate_gateway_frequency,
)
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
from rmsgateway.event_log import EventLog
from rmsgateway.mercury.client import MercuryClient
from rmsgateway.web.app import WebApp


class TestBandPlanValidator:
    @pytest.mark.parametrize(
        ("freq_hz", "expected_band"),
        [
            (1_850_000, "160m"),
            (3_596_500, "80m"),
            (5_358_500, "60m"),
            (7_103_500, "40m"),
            (10_143_500, "30m"),
            (14_106_500, "20m"),
            (18_107_500, "17m"),
            (21_096_500, "15m"),
            (24_927_500, "12m"),
            (28_131_500, "10m"),
            (50_335_000, "6m"),
            (144_930_000, "2m"),
            (223_540_000, "1.25m"),
            (441_050_000, "70cm"),
            (15_000_000, "out-of-band"),
        ],
    )
    def test_frequency_to_band(self, freq_hz: int, expected_band: str) -> None:
        assert frequency_to_band(freq_hz) == expected_band

    def test_resolve_occupied_bandwidth_hz(self) -> None:
        assert resolve_occupied_bandwidth_hz(
            transport="ax25", baud_rate=1200, frequency_hz=144_930_000
        ) == (12_500, True)
        assert resolve_occupied_bandwidth_hz(
            transport="ax25", baud_rate=9600, frequency_hz=441_050_000
        ) == (20_000, True)
        assert resolve_occupied_bandwidth_hz(
            transport="ax25", baud_rate=300, frequency_hz=7_103_500
        ) == (500, False)
        assert resolve_occupied_bandwidth_hz(
            transport="ax25", baud_rate=1200, frequency_hz=10_143_500
        ) == (2300, False)
        assert resolve_occupied_bandwidth_hz(
            transport="ax25", baud_rate=9600, frequency_hz=7_103_500
        ) == (20_000, False)
        assert resolve_occupied_bandwidth_hz(transport="mercury", bandwidth_hz=2300) == (
            2300,
            False,
        )
        assert resolve_occupied_bandwidth_hz(transport="mercury", bandwidth_hz=500) == (500, False)
        assert resolve_occupied_bandwidth_hz(transport="ardop", arq_bw="2000MAX") == (2000, False)
        assert resolve_occupied_bandwidth_hz(transport="ardop", arq_bw="500FORCED") == (500, False)
        assert resolve_occupied_bandwidth_hz(transport="ardop", arq_bw="2000FM") == (12_500, True)
        assert resolve_occupied_bandwidth_hz(transport="ardop", arq_bw="FMWIDE") == (12_500, True)
        assert resolve_occupied_bandwidth_hz(transport="ardop", arq_bw="UNKNOWN") == (2000, False)

    @pytest.mark.parametrize(
        ("band", "center_hz", "transport", "bw", "arq_bw", "baud"),
        [
            ("80m", 3_596_500, "mercury", 2300, None, None),
            ("40m", 7_103_500, "mercury", 2300, None, None),
            (
                "40m",
                7_103_800,
                "mercury",
                2300,
                None,
                None,
            ),  # 7.1023 dial -> 7.10495 high edge <= 7.1050
            ("30m", 10_143_500, "mercury", 500, None, None),
            ("30m", 10_143_500, "ardop", None, "500MAX", None),
            ("30m", 10_143_500, "ax25", None, None, 300),
            ("20m", 14_106_500, "mercury", 2300, None, None),
            (
                "20m",
                14_098_500,
                "mercury",
                500,
                None,
                None,
            ),  # lower segment safely below 14.100 IBP
            ("17m", 18_107_500, "mercury", 2300, None, None),
            ("15m", 21_096_500, "mercury", 2300, None, None),
            ("12m", 24_927_500, "mercury", 2300, None, None),
            ("10m", 28_131_500, "mercury", 2300, None, None),
            ("6m", 50_335_000, "mercury", 2300, None, None),
            ("6m", 51_500_000, "ax25", None, None, 1200),
            ("2m", 144_930_000, "ax25", None, None, 1200),
            ("2m", 144_250_000, "mercury", 2300, None, None),
            ("2m", 144_930_000, "ardop", None, "2000FM", None),
            ("1.25m", 223_540_000, "ax25", None, None, 1200),
            ("70cm", 441_050_000, "ax25", None, None, 9600),
            ("70cm", 432_300_000, "mercury", 2300, None, None),
        ],
    )
    def test_legal_frequencies_pass_across_all_bands(
        self,
        band: str,
        center_hz: int,
        transport: str,
        bw: int | None,
        arq_bw: str | None,
        baud: int | None,
    ) -> None:
        res = validate_gateway_frequency(
            center_hz,
            transport=transport,
            bandwidth_hz=bw,
            arq_bw=arq_bw,
            baud_rate=baud,
            power_watts=50,
            region="US",
        )
        assert res.valid is True, f"Expected legal on {band}: {res.error}"
        assert res.band == band
        assert res.segment_id is not None
        assert res.to_dict()["valid"] is True

    @pytest.mark.parametrize(
        ("desc", "center_hz", "transport", "bw", "arq_bw", "baud", "power", "err_substr"),
        [
            ("160m blocked", 1_809_500, "mercury", 2300, None, None, 50, "160m"),
            ("60m blocked", 5_358_500, "mercury", 2300, None, None, 50, "60m"),
            ("80m below ACDS", 3_583_500, "mercury", 2300, None, None, 50, "97.221"),
            ("80m FT8 hole", 3_574_500, "mercury", 2300, None, None, 50, "FT8"),
            (
                "40m legacy 7.1050 dial / 7.1065 ctr",
                7_106_500,
                "mercury",
                2300,
                None,
                None,
                50,
                "97.221",
            ),
            (
                "40m upper occupied overhang 7.1024 dial",
                7_103_900,
                "mercury",
                2300,
                None,
                None,
                50,
                "97.221",
            ),
            ("40m FT8 hole", 7_075_500, "mercury", 2300, None, None, 50, "FT8"),
            ("40m Phone band", 7_200_000, "mercury", 2300, None, None, 50, "Phone"),
            ("30m 2300 Hz wideband", 10_143_500, "mercury", 2300, None, None, 50, "500 Hz"),
            (
                "30m ARDOP 2000MAX wideband",
                10_143_500,
                "ardop",
                None,
                "2000MAX",
                None,
                50,
                "500 Hz",
            ),
            ("30m 1200bd AFSK wideband", 10_143_500, "ax25", None, None, 1200, 50, "500 Hz"),
            ("30m >200W power cap", 10_143_500, "mercury", 500, None, None, 250, "200 W"),
            ("30m FT8 hole", 10_137_500, "mercury", 500, None, None, 50, "FT8"),
            (
                "20m 14.100 IBP beacon overlap",
                14_100_500,
                "mercury",
                2300,
                None,
                None,
                50,
                "Beacon",
            ),
            ("20m Phone/non-ACDS", 14_115_000, "mercury", 2300, None, None, 50, "14.112"),
            ("17m FT8 hole", 18_101_500, "mercury", 2300, None, None, 50, "FT8"),
            ("17m Phone band", 18_120_000, "mercury", 2300, None, None, 50, "Phone"),
            ("15m above 21.100 ACDS", 21_106_500, "mercury", 2300, None, None, 50, "97.221"),
            ("12m below 24.925 ACDS", 24_924_500, "mercury", 2300, None, None, 50, "97.221"),
            ("10m below 28.120 ACDS", 28_106_500, "mercury", 2300, None, None, 50, "97.221"),
            ("10m FT4 hole", 28_180_500, "mercury", 500, None, None, 50, "FT4"),
            ("10m beacons", 28_200_000, "mercury", 2300, None, None, 50, "Beacon"),
            ("6m 52.525 simplex", 52_525_000, "ax25", None, None, 1200, 50, "52.525"),
            ("2m APRS 144.390", 144_390_000, "ax25", None, None, 1200, 50, "APRS"),
            ("2m Satellite 145.825", 145_825_000, "ax25", None, None, 1200, 50, "Satellite"),
            ("2m Simplex 146.520", 146_520_000, "ax25", None, None, 1200, 50, "146.520"),
            ("2m SSB mode on FM segment", 144_930_000, "mercury", 2300, None, None, 50, "97.221"),
            ("1.25m Simplex 223.500", 223_500_000, "ax25", None, None, 1200, 50, "223.500"),
            ("70cm Satellite 436.000", 436_000_000, "ax25", None, None, 1200, 50, "Satellite"),
            ("70cm Simplex 446.000", 446_000_000, "ax25", None, None, 1200, 50, "446.000"),
            ("HF >2.8kHz cap (9600bd)", 7_103_500, "ax25", None, None, 9600, 50, "2.8 kHz"),
            ("Out of band 15 MHz WWV", 15_000_000, "mercury", 2300, None, None, 50, "outside"),
        ],
    )
    def test_illegal_frequencies_rejected_across_all_bands(
        self,
        desc: str,
        center_hz: int,
        transport: str,
        bw: int | None,
        arq_bw: str | None,
        baud: int | None,
        power: int,
        err_substr: str,
    ) -> None:
        res = validate_gateway_frequency(
            center_hz,
            transport=transport,
            bandwidth_hz=bw,
            arq_bw=arq_bw,
            baud_rate=baud,
            power_watts=power,
            region="US",
        )
        assert res.valid is False, f"{desc} should be rejected"
        assert res.error is not None
        assert err_substr.lower() in res.error.lower(), f"{desc}: {res.error}"

    def test_unset_frequency_and_region_none_opt_out(self) -> None:
        res_opt = validate_gateway_frequency(
            0, transport="mercury", bandwidth_hz=2300, require_frequency=False
        )
        assert res_opt.valid is True
        assert res_opt.band == "unset"

        res_req = validate_gateway_frequency(
            0, transport="mercury", bandwidth_hz=2300, require_frequency=True
        )
        assert res_req.valid is False

        res_none = validate_gateway_frequency(
            7_106_500, transport="mercury", bandwidth_hz=2300, region="NONE"
        )
        assert res_none.valid is True
        assert "NONE" in res_none.rule_ref

        res_none_oob = validate_gateway_frequency(
            500_000, transport="mercury", bandwidth_hz=2300, region="NONE"
        )
        assert res_none_oob.valid is False


class TestConfigAndRuntimeEnforcement:
    def test_config_from_env_rejects_illegal_frequencies_and_allows_region_none(self) -> None:
        base_env = {
            "GATEWAY_CALLSIGN": "K7NGS-5",
            "CMS_PASSWORD": "secret",
            "CMS_API_KEY": "key",
        }
        with (
            patch.dict(os.environ, {**base_env, "GATEWAY_FREQUENCY_HZ": "144390000"}, clear=True),
            pytest.raises(BandPlanViolationError, match="APRS"),
        ):
            GatewayConfig.from_env()

        with (
            patch.dict(os.environ, {**base_env, "BAND_PLAN_REGION": "MARS"}, clear=True),
            pytest.raises(ValueError, match="BAND_PLAN_REGION"),
        ):
            GatewayConfig.from_env()

        # Disabled transports with legacy frequencies do not crash startup
        with patch.dict(
            os.environ,
            {
                **base_env,
                "MERCURY_ENABLED": "false",
                "MERCURY_CHANNEL_REPORT_ENABLED": "false",
                "MERCURY_BEACON_ENABLED": "false",
                "MERCURY_FREQUENCY_HZ": "7106500",
            },
            clear=True,
        ):
            disabled_m = MercuryConfig.from_env()
            assert disabled_m.enabled is False

        with (
            patch.dict(
                os.environ,
                {
                    **base_env,
                    "MERCURY_ENABLED": "true",
                    "MERCURY_FREQUENCY_HZ": "7106500",
                    "MERCURY_BANDWIDTH_HZ": "2300",
                },
                clear=True,
            ),
            pytest.raises(BandPlanViolationError, match="97.221"),
        ):
            MercuryConfig.from_env()

        with (
            patch.dict(
                os.environ,
                {
                    **base_env,
                    "MERCURY_ENABLED": "true",
                    "MERCURY_CHANNEL_REPORT_ENABLED": "true",
                    "MERCURY_FREQUENCY_HZ": "0",
                },
                clear=True,
            ),
            pytest.raises(BandPlanViolationError, match="> 0 Hz"),
        ):
            MercuryConfig.from_env()

        with (
            patch.dict(
                os.environ,
                {
                    **base_env,
                    "ARDOP_ENABLED": "true",
                    "ARDOP_FREQUENCY_HZ": "5358500",
                    "ARDOP_ARQ_BW": "2000MAX",
                },
                clear=True,
            ),
            pytest.raises(BandPlanViolationError, match="60m"),
        ):
            ArdopConfig.from_env()

        with patch.dict(
            os.environ,
            {
                **base_env,
                "BAND_PLAN_REGION": "NONE",
                "MERCURY_ENABLED": "true",
                "MERCURY_FREQUENCY_HZ": "7106500",
            },
            clear=True,
        ):
            m_cfg = MercuryConfig.from_env()
            assert m_cfg.frequency_hz == 7_106_500

    @pytest.mark.asyncio
    async def test_mercury_and_ardop_reconfigure_and_beacons_refuse_illegal_freq(self) -> None:
        m = MercuryClient(
            host="127.0.0.1",
            port=8750,
            callsign="K7NGS-5",
            frequency_hz=7_103_500,
            bandwidth_hz=2300,
            enabled=True,
        )
        with pytest.raises(BandPlanViolationError, match="97.221"):
            await m.reconfigure(frequency_hz=7_106_500)
        assert m.frequency_hz == 7_103_500

        with pytest.raises(BandPlanViolationError, match="500 Hz"):
            await m.reconfigure(frequency_hz=10_143_500, bandwidth_hz=2300)

        # Direct mutation bypass still caught by final RF beacon fail-safe
        m._connected.set()
        m.frequency_hz = 7_106_500
        ok, reason = await m.send_beacon_now(trigger="manual")
        assert ok is False
        assert "97.221" in reason

        a = ArdopClient(
            host="127.0.0.1",
            port=8535,
            callsign="K7NGS-5",
            grid_square="CN86RX",
            frequency_hz=7_103_500,
            arq_bw="2000MAX",
            enabled=True,
        )
        with pytest.raises(BandPlanViolationError, match="60m"):
            await a.reconfigure(frequency_hz=5_358_500)
        assert a.frequency_hz == 7_103_500

        a._connected.set()
        a.frequency_hz = 14_100_000
        ok_a, reason_a = await a.send_id_now(trigger="manual")
        assert ok_a is False
        assert "beacon" in reason_a.lower()

    @pytest.mark.asyncio
    async def test_channel_reporter_blocks_illegal_frequency_without_http_call(self) -> None:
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
            direwolf=DirewolfConfig(host="direwolf.localdomain", port=8011, enabled=False),
            cms=CmsConfig(
                host="cms.winlink.org",
                port=8772,
                api_host="api.winlink.org",
                api_port=80,
                api_key="KEY123",
                cms_callsign="K7NGS",
                channel_report_enabled=False,
            ),
            web=WebConfig(host="127.0.0.1", port=0),
            mercury=MercuryConfig(
                enabled=True,
                host="shack.localdomain",
                port=8750,
                callsign="K7NGS-5",
                bandwidth_hz=2300,
                frequency_hz=7_106_500,  # illegal 40m
                channel_report_enabled=True,
            ),
        )
        el = EventLog()
        reporter = ChannelReporter(cfg, event_log=el)
        mock_session = MagicMock()
        mock_session.get = MagicMock()
        with patch("rmsgateway.cms.channel.aiohttp.ClientSession", return_value=mock_session):
            ok = await reporter.report_now(transport="mercury")
        assert ok is False
        mock_session.get.assert_not_called()
        statuses = reporter.get_channel_statuses()
        assert len(statuses) == 1
        assert "97.221" in statuses[0]["last_error"]
        assert len(el) == 1

    @pytest.mark.asyncio
    async def test_web_api_returns_400_with_band_plan_payload(self) -> None:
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
            mercury=MercuryConfig(enabled=False, callsign="K7NGS-5", frequency_hz=7_103_500),
            ardop=ArdopConfig(
                enabled=False, callsign="K7NGS-5", grid_square="CN86RX", frequency_hz=7_103_500
            ),
        )
        mercury = MercuryClient(callsign="K7NGS-5", frequency_hz=7_103_500, enabled=False)
        ardop = ArdopClient(
            callsign="K7NGS-5", grid_square="CN86RX", frequency_hz=7_103_500, enabled=False
        )
        reporter = ChannelReporter(cfg, mercury=mercury, ardop=ardop)
        reporter.report_now = AsyncMock(return_value=True)
        app_obj = WebApp(cfg, [], channel_reporter=reporter, mercury=mercury, ardop=ardop)

        async with TestClient(TestServer(app_obj._app)) as client:
            # 1. /api/settings rejects APRS 144.390 MHz
            r_set = await client.post("/api/settings", json={"frequency_hz": 144_390_000})
            assert r_set.status == 400
            d_set = await r_set.json()
            assert d_set["code"] == "fcc-band-plan-violation"
            assert d_set["band_plan"]["valid"] is False
            assert cfg.gateway.frequency_hz == 144_930_000

            # 2. /api/mercury/config rejects 7.1065 MHz and 30m BW2300
            r_m1 = await client.post("/api/mercury/config", json={"frequency_hz": 7_106_500})
            assert r_m1.status == 400
            d_m1 = await r_m1.json()
            assert d_m1["code"] == "fcc-band-plan-violation"
            assert d_m1["band_plan"]["suggested_center_hz"] == 7_103_500

            r_m2 = await client.post(
                "/api/mercury/config",
                json={"frequency_hz": 10_143_500, "bandwidth_hz": 2300},
            )
            assert r_m2.status == 400
            assert "500 Hz" in (await r_m2.json())["error"]

            # 3. /api/mercury/config accepts 30m with 500 Hz
            r_m3 = await client.post(
                "/api/mercury/config",
                json={"frequency_hz": 10_143_500, "bandwidth_hz": 500},
            )
            assert r_m3.status == 200
            assert (await r_m3.json())["mercury"]["band_plan"]["band"] == "30m"

            # 4. /api/ardop/config rejects 60m and 10m below 28.120 MHz
            r_a1 = await client.post("/api/ardop/config", json={"frequency_hz": 5_358_500})
            assert r_a1.status == 400
            assert (await r_a1.json())["code"] == "fcc-band-plan-violation"

            r_a2 = await client.post("/api/ardop/config", json={"frequency_hz": 28_106_500})
            assert r_a2.status == 400
            assert (await r_a2.json())["band_plan"]["band"] == "10m"

            # 5. GET /api/settings includes band_plan_region and band_plan
            r_get = await client.get("/api/settings")
            assert r_get.status == 200
            settings = await r_get.json()
            assert settings["band_plan_region"] == "US"
            assert settings["band_plan"]["valid"] is True
