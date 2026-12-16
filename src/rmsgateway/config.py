"""
Configuration loader.

Reads from environment variables (via .env file using python-dotenv) with
sensible defaults. No external TOML file needed for the MVP — .env is enough.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

# Load .env from the project root (two levels up from this file)
_ENV_PATH = Path(__file__).parent.parent.parent / ".env"
load_dotenv(_ENV_PATH)


def _req(key: str) -> str:
    """Return env var or raise a clear error if missing."""
    val = os.environ.get(key)
    if not val:
        raise OSError(
            f"Required environment variable '{key}' is not set. "
            f"Copy .env.example to .env and fill in your credentials."
        )
    return val


def _opt(key: str, default: str) -> str:
    return os.environ.get(key, default)


@dataclass
class GatewayConfig:
    """Core gateway identity and credentials."""

    callsign: str
    cms_password: str
    grid_square: str
    frequency_hz: int
    baud_rate: int
    power_watts: int
    antenna_height_ft: int
    antenna_gain_db: int
    antenna_direction: int

    @classmethod
    def from_env(cls) -> GatewayConfig:
        rf_call = _req("GATEWAY_CALLSIGN").upper()
        return cls(
            callsign=rf_call,
            cms_password=_req("CMS_PASSWORD"),
            grid_square=_opt("GATEWAY_GRID_SQUARE", "AA00").upper(),
            frequency_hz=int(_opt("GATEWAY_FREQUENCY_HZ", "144900000")),
            baud_rate=int(_opt("GATEWAY_BAUD_RATE", "1200")),
            power_watts=int(_opt("GATEWAY_POWER_WATTS", "50")),
            antenna_height_ft=int(_opt("GATEWAY_ANTENNA_HEIGHT_FT", "20")),
            antenna_gain_db=int(_opt("GATEWAY_ANTENNA_GAIN_DB", "0")),
            antenna_direction=int(_opt("GATEWAY_ANTENNA_DIRECTION", "0")),
        )


@dataclass(frozen=True)
class DirewolfConfig:
    """Direwolf KISS TCP connection settings."""

    host: str
    port: int

    @classmethod
    def from_env(cls) -> DirewolfConfig:
        return cls(
            host=_opt("DIREWOLF_HOST", "direwolf.localdomain"),
            port=int(_opt("DIREWOLF_PORT", "8011")),
        )


@dataclass(frozen=True)
class CmsConfig:
    """Winlink CMS connection settings."""

    host: str
    port: int
    # Channel reporting endpoint — matches LinBPQ WL2KREPORT: www.winlink.org, 8778
    api_host: str
    api_port: int
    # API key for channel/add endpoint (sourced from LinBPQ binary)
    api_key: str
    # CMS account callsign — may differ from the RF gateway callsign (no SSID)
    # e.g. gateway RF call is K7NGS-5, but CMS account login is K7NGS
    cms_callsign: str

    @classmethod
    def from_env(cls) -> CmsConfig:
        return cls(
            host=_opt("CMS_HOST", "cms.winlink.org"),
            port=int(_opt("CMS_PORT", "8772")),
            api_host=_opt("CMS_API_HOST", "api.winlink.org"),
            api_port=int(_opt("CMS_API_PORT", "80")),
            api_key=_req("CMS_API_KEY"),
            # Default: strip SSID from gateway callsign (K7NGS-5 → K7NGS)
            cms_callsign=_opt(
                "CMS_CALLSIGN",
                _opt("GATEWAY_CALLSIGN", "N0CALL").upper().split("-")[0],
            ).upper(),
        )


@dataclass(frozen=True)
class WebConfig:
    """Web dashboard settings."""

    host: str
    port: int

    @classmethod
    def from_env(cls) -> WebConfig:
        return cls(
            host=_opt("WEB_HOST", "0.0.0.0"),  # nosec B104 — intentional, user-configurable
            port=int(_opt("WEB_PORT", "8080")),
        )


@dataclass(frozen=True)
class Config:
    """Top-level configuration container."""

    gateway: GatewayConfig
    direwolf: DirewolfConfig
    cms: CmsConfig
    web: WebConfig

    @classmethod
    def from_env(cls) -> Config:
        return cls(
            gateway=GatewayConfig.from_env(),
            direwolf=DirewolfConfig.from_env(),
            cms=CmsConfig.from_env(),
            web=WebConfig.from_env(),
        )
