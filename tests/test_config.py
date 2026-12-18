"""Tests for config.py — loading from environment variables."""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest


def _base_env() -> dict:
    """Minimal valid environment."""
    return {
        "GATEWAY_CALLSIGN": "W1AW-5",
        "CMS_PASSWORD": "test-password",
        "CMS_API_KEY": "TESTAPIKEY12345",
    }


class TestGatewayConfig:
    def test_loads_required_fields(self):
        with patch.dict(os.environ, _base_env(), clear=True):
            from importlib import reload

            import rmsgateway.config as m
            reload(m)
            cfg = m.GatewayConfig.from_env()
        assert cfg.callsign == "W1AW-5"
        assert cfg.cms_password == "test-password"

    def test_callsign_uppercased(self):
        env = {**_base_env(), "GATEWAY_CALLSIGN": "w1aw-5"}
        with patch.dict(os.environ, env, clear=True):
            import rmsgateway.config as m
            cfg = m.GatewayConfig.from_env()
        assert cfg.callsign == "W1AW-5"

    def test_defaults_applied(self):
        with patch.dict(os.environ, _base_env(), clear=True):
            import rmsgateway.config as m
            cfg = m.GatewayConfig.from_env()
        assert cfg.frequency_hz == 144_900_000
        assert cfg.baud_rate == 1200
        assert cfg.power_watts == 50
        assert cfg.antenna_direction == 0

    def test_optional_overrides(self):
        env = {
            **_base_env(),
            "GATEWAY_GRID_SQUARE": "CN86rx",
            "GATEWAY_FREQUENCY_HZ": "144930000",
            "GATEWAY_BAUD_RATE": "9600",
            "GATEWAY_POWER_WATTS": "25",
            "GATEWAY_ANTENNA_HEIGHT_FT": "40",
            "GATEWAY_ANTENNA_GAIN_DB": "8",
            "GATEWAY_ANTENNA_DIRECTION": "180",
        }
        with patch.dict(os.environ, env, clear=True):
            import rmsgateway.config as m
            cfg = m.GatewayConfig.from_env()
        assert cfg.grid_square == "CN86RX"
        assert cfg.frequency_hz == 144_930_000
        assert cfg.baud_rate == 9600
        assert cfg.power_watts == 25
        assert cfg.antenna_height_ft == 40
        assert cfg.antenna_gain_db == 8
        assert cfg.antenna_direction == 180

    def test_missing_required_raises(self):
        with patch.dict(os.environ, {}, clear=True):
            import rmsgateway.config as m
            with pytest.raises(EnvironmentError, match="GATEWAY_CALLSIGN"):
                m.GatewayConfig.from_env()

    def test_missing_password_raises(self):
        with patch.dict(os.environ, {"GATEWAY_CALLSIGN": "W1AW"}, clear=True):
            import rmsgateway.config as m
            with pytest.raises(EnvironmentError, match="CMS_PASSWORD"):
                m.GatewayConfig.from_env()


class TestDirewolfConfig:
    def test_defaults(self):
        with patch.dict(os.environ, {}, clear=True):
            import rmsgateway.config as m
            cfg = m.DirewolfConfig.from_env()
        assert cfg.host == "direwolf.localdomain"
        assert cfg.port == 8011

    def test_overrides(self):
        env = {"DIREWOLF_HOST": "192.168.1.50", "DIREWOLF_PORT": "8001"}
        with patch.dict(os.environ, env, clear=True):
            import rmsgateway.config as m
            cfg = m.DirewolfConfig.from_env()
        assert cfg.host == "192.168.1.50"
        assert cfg.port == 8001


class TestCmsConfig:
    def test_defaults(self):
        with patch.dict(os.environ, {"GATEWAY_CALLSIGN": "W1AW", "CMS_API_KEY": "KEY"}, clear=True):
            import rmsgateway.config as m
            cfg = m.CmsConfig.from_env()
        assert cfg.host == "cms.winlink.org"
        assert cfg.port == 8772
        assert cfg.api_host == "api.winlink.org"
        assert cfg.api_port == 80

    def test_cms_callsign_strips_ssid_by_default(self):
        env = {"GATEWAY_CALLSIGN": "W1AW-5", "CMS_API_KEY": "KEY"}
        with patch.dict(os.environ, env, clear=True):
            import rmsgateway.config as m
            cfg = m.CmsConfig.from_env()
        assert cfg.cms_callsign == "W1AW"

    def test_cms_callsign_explicit_override(self):
        env = {"GATEWAY_CALLSIGN": "W1AW-5", "CMS_CALLSIGN": "W1AW-10", "CMS_API_KEY": "KEY"}
        with patch.dict(os.environ, env, clear=True):
            import rmsgateway.config as m
            cfg = m.CmsConfig.from_env()
        assert cfg.cms_callsign == "W1AW-10"

    def test_api_key_required(self):
        with patch.dict(os.environ, {"GATEWAY_CALLSIGN": "W1AW"}, clear=True):
            import rmsgateway.config as m
            with pytest.raises(EnvironmentError, match="CMS_API_KEY"):
                m.CmsConfig.from_env()


class TestWebConfig:
    def test_defaults(self):
        with patch.dict(os.environ, {}, clear=True):
            import rmsgateway.config as m
            cfg = m.WebConfig.from_env()
        assert cfg.host == "0.0.0.0"
        assert cfg.port == 8080

    def test_overrides(self):
        env = {"WEB_HOST": "127.0.0.1", "WEB_PORT": "9090"}
        with patch.dict(os.environ, env, clear=True):
            import rmsgateway.config as m
            cfg = m.WebConfig.from_env()
        assert cfg.host == "127.0.0.1"
        assert cfg.port == 9090


class TestUltraConfig:
    def test_defaults(self):
        with patch.dict(os.environ, {"GATEWAY_CALLSIGN": "K7NGS-5"}, clear=True):
            import rmsgateway.config as m

            cfg = m.UltraConfig.from_env()
        assert cfg.enabled is False
        assert cfg.host == "127.0.0.1"
        assert cfg.port == 8300
        assert cfg.data_port is None
        assert cfg.effective_data_port == 8301
        assert cfg.callsign == "K7NGS-5"
        assert cfg.secondary_callsigns == ()
        assert cfg.bandwidth_hz == 2300
        assert cfg.compression is False
        assert cfg.listen_enabled is True

    def test_overrides(self):
        env = {
            "GATEWAY_CALLSIGN": "K7NGS-5",
            "ULTRA_ENABLED": "true",
            "ULTRA_HOST": "shack.localdomain",
            "ULTRA_PORT": "8950",
            "ULTRA_DATA_PORT": "8999",
            "ULTRA_CALLSIGN": "k7ngs-10",
            "ULTRA_SECONDARY_CALLSIGNS": "K7NGS-5, W1AW-1",
            "ULTRA_BANDWIDTH_HZ": "500",
            "ULTRA_COMPRESSION": "true",
            "ULTRA_LISTEN": "false",
            "ULTRA_TELEMETRY_POLL_SECS": "2.5",
        }
        with patch.dict(os.environ, env, clear=True):
            import rmsgateway.config as m

            cfg = m.UltraConfig.from_env()
        assert cfg.enabled is True
        assert cfg.host == "shack.localdomain"
        assert cfg.port == 8950
        assert cfg.data_port == 8999
        assert cfg.effective_data_port == 8999
        assert cfg.callsign == "K7NGS-10"
        assert cfg.secondary_callsigns == ("K7NGS-5", "W1AW-1")
        assert cfg.bandwidth_hz == 500
        assert cfg.compression is True
        assert cfg.listen_enabled is False
        assert cfg.telemetry_poll_secs == pytest.approx(2.5)

    def test_invalid_bandwidth_raises(self):
        with patch.dict(os.environ, {"ULTRA_BANDWIDTH_HZ": "1200"}, clear=True):
            import rmsgateway.config as m

            with pytest.raises(ValueError, match="ULTRA_BANDWIDTH_HZ"):
                m.UltraConfig.from_env()

    def test_kiss_disabled_and_channel_report_optional_api_key(self):
        env = {
            "GATEWAY_CALLSIGN": "K7NGS-5",
            "CMS_PASSWORD": "pw",
            "KISS_ENABLED": "false",
            "CHANNEL_REPORT_ENABLED": "false",
        }
        with patch.dict(os.environ, env, clear=True):
            import rmsgateway.config as m

            cfg = m.Config.from_env()
        assert cfg.direwolf.enabled is False
        assert cfg.cms.channel_report_enabled is False
        assert cfg.cms.api_key == ""


class TestTopLevelConfig:
    def test_from_env_builds_all_sections(self):
        env = {**_base_env(), "GATEWAY_GRID_SQUARE": "CN86rx"}
        with patch.dict(os.environ, env, clear=True):
            import rmsgateway.config as m
            cfg = m.Config.from_env()
        assert cfg.gateway.callsign == "W1AW-5"
        assert cfg.direwolf.host == "direwolf.localdomain"
        assert cfg.direwolf.enabled is True
        assert cfg.cms.host == "cms.winlink.org"
        assert cfg.web.port == 8080
        assert cfg.ultra.enabled is False
        assert cfg.ultra.callsign == "W1AW-5"
        assert cfg.mercury.enabled is False
        assert cfg.mercury.callsign == "W1AW-5"
        assert cfg.ardop.enabled is False
        assert cfg.ardop.callsign == "W1AW-5"


class TestMercuryConfig:
    def test_defaults(self):
        with patch.dict(os.environ, {"GATEWAY_CALLSIGN": "K7NGS-5"}, clear=True):
            import rmsgateway.config as m

            cfg = m.MercuryConfig.from_env()
        assert cfg.enabled is False
        assert cfg.host == "127.0.0.1"
        assert cfg.port == 8300
        assert cfg.effective_data_port == 8301
        assert cfg.effective_bcast_port == 8100
        assert cfg.callsign == "K7NGS-5"
        assert cfg.bandwidth_hz == 2300
        assert cfg.cwid is True
        assert cfg.busy_detect is False
        assert cfg.service_code == "MERCURY"
        assert cfg.beacon_mode == "station"
        assert cfg.beacon_interval_secs == 900

    def test_overrides_and_non_default_bcast_port(self):
        env = {
            "GATEWAY_CALLSIGN": "K7NGS-5",
            "MERCURY_ENABLED": "true",
            "MERCURY_HOST": "shack.localdomain",
            "MERCURY_PORT": "8750",
            "MERCURY_CALLSIGN": "k7ngs-5",
            "MERCURY_SECONDARY_CALLSIGNS": "K7NGS-10, W1AW-1",
            "MERCURY_BANDWIDTH_HZ": "500",
            "MERCURY_CWID": "false",
            "MERCURY_BUSY_DETECT": "true",
            "MERCURY_FREQUENCY_HZ": "7103500",
            "MERCURY_POWER_WATTS": "25",
            "MERCURY_SERVICE_CODE": "mercury",
            "MERCURY_CHANNEL_REPORT_ENABLED": "true",
            "MERCURY_BEACON_ENABLED": "true",
            "MERCURY_BEACON_MODE": "cqframe",
            "MERCURY_BEACON_INTERVAL_SECS": "100",
            "MERCURY_RIG_GROUP": "ft991",
        }
        with patch.dict(os.environ, env, clear=True):
            import rmsgateway.config as m

            cfg = m.MercuryConfig.from_env()
        assert cfg.enabled is True
        assert cfg.host == "shack.localdomain"
        assert cfg.port == 8750
        assert cfg.effective_data_port == 8751
        assert cfg.effective_bcast_port == 8752
        assert cfg.secondary_callsigns == ("K7NGS-10", "W1AW-1")
        assert cfg.bandwidth_hz == 500
        assert cfg.cwid is False
        assert cfg.busy_detect is True
        assert cfg.frequency_hz == 7_103_500
        assert cfg.power_watts == 25
        assert cfg.channel_report_enabled is True
        assert cfg.beacon_enabled is True
        assert cfg.beacon_mode == "cqframe"
        assert cfg.beacon_interval_secs == 300  # clamped to 300s floor
        assert cfg.rig_group == "ft991"

    def test_invalid_bandwidth_and_beacon_mode_raise(self):
        import rmsgateway.config as m

        with (
            patch.dict(os.environ, {"MERCURY_BANDWIDTH_HZ": "1200"}, clear=True),
            pytest.raises(ValueError, match="MERCURY_BANDWIDTH_HZ"),
        ):
            m.MercuryConfig.from_env()

        with (
            patch.dict(os.environ, {"MERCURY_BEACON_MODE": "bogus"}, clear=True),
            pytest.raises(ValueError, match="MERCURY_BEACON_MODE"),
        ):
            m.MercuryConfig.from_env()


class TestArdopConfig:
    def test_defaults(self):
        with patch.dict(
            os.environ,
            {"GATEWAY_CALLSIGN": "K7NGS-5", "GATEWAY_GRID_SQUARE": "CN86rx"},
            clear=True,
        ):
            import rmsgateway.config as m

            cfg = m.ArdopConfig.from_env()
        assert cfg.enabled is False
        assert cfg.port == 8515
        assert cfg.effective_data_port == 8516
        assert cfg.callsign == "K7NGS-5"
        assert cfg.grid_square == "CN86RX"
        assert cfg.arq_bw == "2000MAX"
        assert cfg.arq_timeout_secs == 90
        assert cfg.cwid == "TRUE"
        assert cfg.busydet == 5
        assert cfg.drivelevel is None
        assert cfg.service_code == "PUBLIC"

    def test_overrides_and_validation(self):
        env = {
            "GATEWAY_CALLSIGN": "K7NGS-5",
            "ARDOP_ENABLED": "true",
            "ARDOP_HOST": "shack.localdomain",
            "ARDOP_PORT": "8535",
            "ARDOP_DATA_PORT": "8599",
            "ARDOP_AUX_CALLSIGNS": "K7NGS-10",
            "ARDOP_GRID_SQUARE": "CN86rx",
            "ARDOP_ARQ_BW": "500MAX",
            "ARDOP_ARQ_TIMEOUT_SECS": "120",
            "ARDOP_CWID": "ONOFF",
            "ARDOP_BUSYDET": "7",
            "ARDOP_DRIVELEVEL": "85",
            "ARDOP_FREQUENCY_HZ": "7103500",
            "ARDOP_CHANNEL_REPORT_ENABLED": "true",
            "ARDOP_BEACON_ENABLED": "true",
            "ARDOP_BEACON_INTERVAL_SECS": "600",
            "ARDOP_RIG_GROUP": "ft991",
        }
        with patch.dict(os.environ, env, clear=True):
            import rmsgateway.config as m

            cfg = m.ArdopConfig.from_env()
        assert cfg.enabled is True
        assert cfg.effective_data_port == 8599
        assert cfg.aux_callsigns == ("K7NGS-10",)
        assert cfg.arq_bw == "500MAX"
        assert cfg.cwid == "ONOFF"
        assert cfg.busydet == 7
        assert cfg.drivelevel == 85
        assert cfg.channel_report_enabled is True
        assert cfg.beacon_enabled is True

    def test_invalid_bw_and_cwid_raise(self):
        import rmsgateway.config as m

        with (
            patch.dict(os.environ, {"ARDOP_ARQ_BW": "3000MAX"}, clear=True),
            pytest.raises(ValueError, match="ARDOP_ARQ_BW"),
        ):
            m.ArdopConfig.from_env()

        with (
            patch.dict(os.environ, {"ARDOP_CWID": "MAYBE"}, clear=True),
            pytest.raises(ValueError, match="ARDOP_CWID"),
        ):
            m.ArdopConfig.from_env()

    def test_mercury_channel_report_requires_cms_api_key(self):
        env = {
            "GATEWAY_CALLSIGN": "K7NGS-5",
            "CHANNEL_REPORT_ENABLED": "false",
            "MERCURY_CHANNEL_REPORT_ENABLED": "true",
        }
        with patch.dict(os.environ, env, clear=True):
            import rmsgateway.config as m

            with pytest.raises(OSError, match="CMS_API_KEY"):
                m.CmsConfig.from_env()
