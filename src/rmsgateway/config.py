"""
Configuration loader.

Reads from environment variables (via .env file using python-dotenv) with
sensible defaults. No external TOML file needed for the MVP — .env is enough.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import TypeGuard

from dotenv import load_dotenv

from rmsgateway.ultra import (
    DEFAULT_ULTRA_PORT,
    VALID_BANDWIDTHS,
    parse_secondary_callsigns,
)

# Load .env from the project root (two levels up from this file)
_ENV_PATH = Path(__file__).parent.parent.parent / ".env"
load_dotenv(_ENV_PATH)


def _opt_bool(key: str, default: bool) -> bool:
    raw = os.environ.get(key)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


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
    enabled: bool = True

    @classmethod
    def from_env(cls) -> DirewolfConfig:
        return cls(
            host=_opt("DIREWOLF_HOST", "direwolf.localdomain"),
            port=int(_opt("DIREWOLF_PORT", "8011")),
            enabled=_opt_bool("KISS_ENABLED", True),
        )


@dataclass
class UltraConfig:
    """ProjectUltra (ultra_tnc) dual-socket TCP connection settings."""

    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = DEFAULT_ULTRA_PORT
    data_port: int | None = None
    callsign: str = "N0CALL"
    secondary_callsigns: tuple[str, ...] = ()
    bandwidth_hz: int = 2300
    compression: bool = False
    listen_enabled: bool = True
    telemetry_poll_secs: float = 5.0

    @property
    def effective_data_port(self) -> int:
        return self.data_port if self.data_port is not None else self.port + 1

    @classmethod
    def from_env(cls) -> UltraConfig:
        raw_port = int(_opt("ULTRA_PORT", str(DEFAULT_ULTRA_PORT)))
        raw_data_port = os.environ.get("ULTRA_DATA_PORT", "").strip()
        data_port = int(raw_data_port) if raw_data_port else None
        raw_bw = int(_opt("ULTRA_BANDWIDTH_HZ", "2300"))
        if raw_bw not in VALID_BANDWIDTHS:
            raise ValueError(
                f"ULTRA_BANDWIDTH_HZ must be one of {sorted(VALID_BANDWIDTHS)}, got {raw_bw}"
            )
        default_call = _opt("GATEWAY_CALLSIGN", "N0CALL").strip().upper()
        callsign = _opt("ULTRA_CALLSIGN", default_call).strip().upper() or default_call
        raw_sec = _opt("ULTRA_SECONDARY_CALLSIGNS", "")
        secondaries = parse_secondary_callsigns(raw_sec) if raw_sec.strip() else ()
        return cls(
            enabled=_opt_bool("ULTRA_ENABLED", False),
            host=_opt("ULTRA_HOST", "127.0.0.1").strip() or "127.0.0.1",
            port=raw_port,
            data_port=data_port,
            callsign=callsign,
            secondary_callsigns=secondaries,
            bandwidth_hz=raw_bw,
            compression=_opt_bool("ULTRA_COMPRESSION", False),
            listen_enabled=_opt_bool("ULTRA_LISTEN", True),
            telemetry_poll_secs=max(1.0, float(_opt("ULTRA_TELEMETRY_POLL_SECS", "5.0"))),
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
    channel_report_enabled: bool = True

    @classmethod
    def from_env(cls) -> CmsConfig:
        report_enabled = _opt_bool("CHANNEL_REPORT_ENABLED", True)
        api_key = _req("CMS_API_KEY") if report_enabled else _opt("CMS_API_KEY", "")
        return cls(
            host=_opt("CMS_HOST", "cms.winlink.org"),
            port=int(_opt("CMS_PORT", "8772")),
            api_host=_opt("CMS_API_HOST", "api.winlink.org"),
            api_port=int(_opt("CMS_API_PORT", "80")),
            api_key=api_key,
            # Default: strip SSID from gateway callsign (K7NGS-5 → K7NGS)
            cms_callsign=_opt(
                "CMS_CALLSIGN",
                _opt("GATEWAY_CALLSIGN", "N0CALL").upper().split("-")[0],
            ).upper(),
            channel_report_enabled=report_enabled,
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
    ultra: UltraConfig = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.ultra is None:
            object.__setattr__(self, "ultra", UltraConfig(callsign=self.gateway.callsign))

    @classmethod
    def from_env(cls) -> Config:
        return cls(
            gateway=GatewayConfig.from_env(),
            direwolf=DirewolfConfig.from_env(),
            cms=CmsConfig.from_env(),
            web=WebConfig.from_env(),
            ultra=UltraConfig.from_env(),
        )


def is_ultra_config(obj: object) -> TypeGuard[UltraConfig]:
    """Return True if *obj* is an UltraConfig from this module.

    Checks module + class name in addition to ``isinstance`` so tests that call
    ``importlib.reload(rmsgateway.config)`` still recognize reloaded UltraConfig
    instances while excluding MagicMocks or unrelated classes.
    """
    return obj is not None and (
        isinstance(obj, UltraConfig)
        or (
            type(obj).__name__ == "UltraConfig"
            and getattr(type(obj), "__module__", "") == __name__
        )
    )
