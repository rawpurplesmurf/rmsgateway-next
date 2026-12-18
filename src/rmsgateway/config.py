"""
Configuration loader.

Reads from environment variables (via .env file using python-dotenv) with
sensible defaults across all RF transports:
  - Direwolf KISS (VHF/UHF AX.25)
  - ProjectUltra (`ultra_tnc`)
  - Rhizomatica Mercury (`mercuryv2`)
  - ARDOP (`ardopcf`)
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import TypeGuard

from dotenv import load_dotenv

from rmsgateway.ardop import (
    DEFAULT_ARDOP_BEACON_INTERVAL_SECS,
    DEFAULT_ARDOP_PORT,
    MAX_ARDOP_BEACON_INTERVAL_SECS,
    MIN_ARDOP_BEACON_INTERVAL_SECS,
    VALID_ARDOP_BWS,
    VALID_ARDOP_CWID,
    parse_aux_callsigns,
)
from rmsgateway.band_plan import (
    VALID_BAND_PLAN_REGIONS,
    BandPlanViolationError,
    validate_gateway_frequency,
)
from rmsgateway.mercury import (
    DEFAULT_MERCURY_BCAST_PORT,
    DEFAULT_MERCURY_BEACON_INTERVAL_SECS,
    DEFAULT_MERCURY_PORT,
    MAX_MERCURY_BEACON_INTERVAL_SECS,
    MIN_MERCURY_BEACON_INTERVAL_SECS,
    VALID_MERCURY_BANDWIDTHS,
    VALID_MERCURY_BEACON_MODES,
)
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


def _band_plan_region_from_env() -> str:
    raw = _opt("BAND_PLAN_REGION", "US").strip().upper() or "US"
    if raw not in VALID_BAND_PLAN_REGIONS:
        raise ValueError(
            f"BAND_PLAN_REGION must be one of {sorted(VALID_BAND_PLAN_REGIONS)}, got {raw!r}"
        )
    return raw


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
    service_code: str = "PUBLIC"
    hours: str = "00-23"
    band_plan_region: str = "US"

    @classmethod
    def from_env(cls) -> GatewayConfig:
        rf_call = _req("GATEWAY_CALLSIGN").upper()
        freq_hz = int(_opt("GATEWAY_FREQUENCY_HZ", "144900000"))
        baud_rate = int(_opt("GATEWAY_BAUD_RATE", "1200"))
        power_watts = int(_opt("GATEWAY_POWER_WATTS", "50"))
        region = _band_plan_region_from_env()
        kiss_enabled = _opt_bool("KISS_ENABLED", True)
        if kiss_enabled:
            check = validate_gateway_frequency(
                freq_hz,
                transport="ax25",
                baud_rate=baud_rate,
                power_watts=power_watts,
                region=region,
                require_frequency=True,
            )
            if not check.valid:
                raise BandPlanViolationError(check)
        return cls(
            callsign=rf_call,
            cms_password=_req("CMS_PASSWORD"),
            grid_square=_opt("GATEWAY_GRID_SQUARE", "AA00").upper(),
            frequency_hz=freq_hz,
            baud_rate=baud_rate,
            power_watts=power_watts,
            antenna_height_ft=int(_opt("GATEWAY_ANTENNA_HEIGHT_FT", "20")),
            antenna_gain_db=int(_opt("GATEWAY_ANTENNA_GAIN_DB", "0")),
            antenna_direction=int(_opt("GATEWAY_ANTENNA_DIRECTION", "0")),
            service_code=_opt("GATEWAY_SERVICE_CODE", "PUBLIC").strip().upper() or "PUBLIC",
            hours=_opt("GATEWAY_HOURS", "00-23").strip() or "00-23",
            band_plan_region=region,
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


@dataclass
class MercuryConfig:
    """Rhizomatica Mercury (`mercuryv2`) TCP TNC + online/RF beacon settings."""

    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = DEFAULT_MERCURY_PORT
    data_port: int | None = None
    bcast_port: int | None = None
    callsign: str = "N0CALL"
    secondary_callsigns: tuple[str, ...] = ()
    bandwidth_hz: int = 2300
    listen_enabled: bool = True
    cwid: bool = True
    busy_detect: bool = False
    frequency_hz: int = 0
    power_watts: int = 50
    service_code: str = "MERCURY"
    channel_report_enabled: bool = False
    beacon_enabled: bool = False
    beacon_mode: str = "station"
    beacon_interval_secs: int = DEFAULT_MERCURY_BEACON_INTERVAL_SECS
    rig_group: str = ""

    @property
    def effective_data_port(self) -> int:
        return self.data_port if self.data_port is not None else self.port + 1

    @property
    def effective_bcast_port(self) -> int:
        if self.bcast_port is not None:
            return self.bcast_port
        if self.port == DEFAULT_MERCURY_PORT:
            return DEFAULT_MERCURY_BCAST_PORT
        return self.port + 2

    @classmethod
    def from_env(cls) -> MercuryConfig:
        raw_port = int(_opt("MERCURY_PORT", str(DEFAULT_MERCURY_PORT)))
        raw_data_port = os.environ.get("MERCURY_DATA_PORT", "").strip()
        data_port = int(raw_data_port) if raw_data_port else None
        raw_bcast_port = os.environ.get("MERCURY_BCAST_PORT", "").strip()
        bcast_port = int(raw_bcast_port) if raw_bcast_port else None

        raw_bw = int(_opt("MERCURY_BANDWIDTH_HZ", "2300"))
        if raw_bw not in VALID_MERCURY_BANDWIDTHS:
            raise ValueError(
                f"MERCURY_BANDWIDTH_HZ must be one of {sorted(VALID_MERCURY_BANDWIDTHS)}, "
                f"got {raw_bw}"
            )

        beacon_mode = _opt("MERCURY_BEACON_MODE", "station").strip().lower() or "station"
        if beacon_mode not in VALID_MERCURY_BEACON_MODES:
            raise ValueError(
                f"MERCURY_BEACON_MODE must be one of {sorted(VALID_MERCURY_BEACON_MODES)}, "
                f"got {beacon_mode!r}"
            )

        default_call = _opt("GATEWAY_CALLSIGN", "N0CALL").strip().upper()
        callsign = _opt("MERCURY_CALLSIGN", default_call).strip().upper() or default_call
        raw_sec = _opt("MERCURY_SECONDARY_CALLSIGNS", "")
        secondaries = parse_secondary_callsigns(raw_sec) if raw_sec.strip() else ()

        default_power = int(_opt("GATEWAY_POWER_WATTS", "50"))
        raw_power = os.environ.get("MERCURY_POWER_WATTS", "").strip()
        power_watts = int(raw_power) if raw_power else default_power

        raw_interval = int(
            _opt("MERCURY_BEACON_INTERVAL_SECS", str(DEFAULT_MERCURY_BEACON_INTERVAL_SECS))
        )
        interval = max(
            MIN_MERCURY_BEACON_INTERVAL_SECS,
            min(MAX_MERCURY_BEACON_INTERVAL_SECS, raw_interval),
        )

        enabled = _opt_bool("MERCURY_ENABLED", False)
        freq_hz = max(0, int(_opt("MERCURY_FREQUENCY_HZ", "0")))
        clamped_power = max(0, power_watts)
        ch_report = _opt_bool("MERCURY_CHANNEL_REPORT_ENABLED", False)
        beacon_on = _opt_bool("MERCURY_BEACON_ENABLED", False)
        region = _band_plan_region_from_env()
        require_freq = bool(enabled and (ch_report or beacon_on))
        if enabled or ch_report or beacon_on:
            check = validate_gateway_frequency(
                freq_hz,
                transport="mercury",
                bandwidth_hz=raw_bw,
                power_watts=clamped_power,
                region=region,
                require_frequency=require_freq,
            )
            if not check.valid:
                raise BandPlanViolationError(check)

        return cls(
            enabled=enabled,
            host=_opt("MERCURY_HOST", "127.0.0.1").strip() or "127.0.0.1",
            port=raw_port,
            data_port=data_port,
            bcast_port=bcast_port,
            callsign=callsign,
            secondary_callsigns=secondaries,
            bandwidth_hz=raw_bw,
            listen_enabled=_opt_bool("MERCURY_LISTEN", True),
            cwid=_opt_bool("MERCURY_CWID", True),
            busy_detect=_opt_bool("MERCURY_BUSY_DETECT", False),
            frequency_hz=freq_hz,
            power_watts=clamped_power,
            service_code=_opt("MERCURY_SERVICE_CODE", "MERCURY").strip().upper() or "MERCURY",
            channel_report_enabled=ch_report,
            beacon_enabled=beacon_on,
            beacon_mode=beacon_mode,
            beacon_interval_secs=interval,
            rig_group=_opt("MERCURY_RIG_GROUP", "").strip(),
        )


@dataclass
class ArdopConfig:
    """ARDOP (`ardopcf`) TCP Host Interface + online/RF beacon settings."""

    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = DEFAULT_ARDOP_PORT
    data_port: int | None = None
    callsign: str = "N0CALL"
    aux_callsigns: tuple[str, ...] = ()
    grid_square: str = "AA00"
    arq_bw: str = "2000MAX"
    arq_timeout_secs: int = 90
    cwid: str = "TRUE"
    busydet: int = 5
    drivelevel: int | None = None
    listen_enabled: bool = True
    frequency_hz: int = 0
    power_watts: int = 50
    service_code: str = "PUBLIC"
    channel_report_enabled: bool = False
    beacon_enabled: bool = False
    beacon_interval_secs: int = DEFAULT_ARDOP_BEACON_INTERVAL_SECS
    rig_group: str = ""

    @property
    def effective_data_port(self) -> int:
        return self.data_port if self.data_port is not None else self.port + 1

    @classmethod
    def from_env(cls) -> ArdopConfig:
        raw_port = int(_opt("ARDOP_PORT", str(DEFAULT_ARDOP_PORT)))
        raw_data_port = os.environ.get("ARDOP_DATA_PORT", "").strip()
        data_port = int(raw_data_port) if raw_data_port else None

        arq_bw = _opt("ARDOP_ARQ_BW", "2000MAX").strip().upper() or "2000MAX"
        if arq_bw not in VALID_ARDOP_BWS:
            raise ValueError(
                f"ARDOP_ARQ_BW must be one of {sorted(VALID_ARDOP_BWS)}, got {arq_bw!r}"
            )

        cwid = _opt("ARDOP_CWID", "TRUE").strip().upper() or "TRUE"
        if cwid not in VALID_ARDOP_CWID:
            raise ValueError(
                f"ARDOP_CWID must be one of {sorted(VALID_ARDOP_CWID)}, got {cwid!r}"
            )

        raw_timeout = int(_opt("ARDOP_ARQ_TIMEOUT_SECS", "90"))
        arq_timeout = max(30, min(240, raw_timeout))

        raw_busydet = int(_opt("ARDOP_BUSYDET", "5"))
        busydet = max(0, min(10, raw_busydet))

        raw_drive = os.environ.get("ARDOP_DRIVELEVEL", "").strip()
        drivelevel: int | None = None
        if raw_drive:
            drivelevel = max(0, min(100, int(raw_drive)))

        default_call = _opt("GATEWAY_CALLSIGN", "N0CALL").strip().upper()
        callsign = _opt("ARDOP_CALLSIGN", default_call).strip().upper() or default_call
        raw_aux = _opt("ARDOP_AUX_CALLSIGNS", "")
        aux_callsigns = parse_aux_callsigns(raw_aux) if raw_aux.strip() else ()

        default_grid = _opt("GATEWAY_GRID_SQUARE", "AA00").strip().upper() or "AA00"
        grid_square = _opt("ARDOP_GRID_SQUARE", default_grid).strip().upper() or default_grid

        default_power = int(_opt("GATEWAY_POWER_WATTS", "50"))
        raw_power = os.environ.get("ARDOP_POWER_WATTS", "").strip()
        power_watts = int(raw_power) if raw_power else default_power

        raw_interval = int(
            _opt("ARDOP_BEACON_INTERVAL_SECS", str(DEFAULT_ARDOP_BEACON_INTERVAL_SECS))
        )
        interval = max(
            MIN_ARDOP_BEACON_INTERVAL_SECS,
            min(MAX_ARDOP_BEACON_INTERVAL_SECS, raw_interval),
        )

        enabled = _opt_bool("ARDOP_ENABLED", False)
        freq_hz = max(0, int(_opt("ARDOP_FREQUENCY_HZ", "0")))
        clamped_power = max(0, power_watts)
        ch_report = _opt_bool("ARDOP_CHANNEL_REPORT_ENABLED", False)
        beacon_on = _opt_bool("ARDOP_BEACON_ENABLED", False)
        region = _band_plan_region_from_env()
        require_freq = bool(enabled and (ch_report or beacon_on))
        if enabled or ch_report or beacon_on:
            check = validate_gateway_frequency(
                freq_hz,
                transport="ardop",
                arq_bw=arq_bw,
                power_watts=clamped_power,
                region=region,
                require_frequency=require_freq,
            )
            if not check.valid:
                raise BandPlanViolationError(check)

        return cls(
            enabled=enabled,
            host=_opt("ARDOP_HOST", "127.0.0.1").strip() or "127.0.0.1",
            port=raw_port,
            data_port=data_port,
            callsign=callsign,
            aux_callsigns=aux_callsigns,
            grid_square=grid_square,
            arq_bw=arq_bw,
            arq_timeout_secs=arq_timeout,
            cwid=cwid,
            busydet=busydet,
            drivelevel=drivelevel,
            listen_enabled=_opt_bool("ARDOP_LISTEN", True),
            frequency_hz=freq_hz,
            power_watts=clamped_power,
            service_code=_opt("ARDOP_SERVICE_CODE", "PUBLIC").strip().upper() or "PUBLIC",
            channel_report_enabled=ch_report,
            beacon_enabled=beacon_on,
            beacon_interval_secs=interval,
            rig_group=_opt("ARDOP_RIG_GROUP", "").strip(),
        )


@dataclass(frozen=True)
class CmsConfig:
    """Winlink CMS connection settings."""

    host: str
    port: int
    # Channel reporting endpoint — matches LinBPQ WL2KREPORT: api.winlink.org:80
    api_host: str
    api_port: int
    # API key for channel/add & channel/delete endpoints
    api_key: str
    # CMS account callsign — may differ from the RF gateway callsign (no SSID)
    # e.g. gateway RF call is K7NGS-5, but CMS account login is K7NGS
    cms_callsign: str
    channel_report_enabled: bool = True

    @classmethod
    def from_env(cls) -> CmsConfig:
        report_enabled = _opt_bool("CHANNEL_REPORT_ENABLED", True)
        any_channel_report = (
            report_enabled
            or _opt_bool("MERCURY_CHANNEL_REPORT_ENABLED", False)
            or _opt_bool("ARDOP_CHANNEL_REPORT_ENABLED", False)
        )
        api_key = _req("CMS_API_KEY") if any_channel_report else _opt("CMS_API_KEY", "")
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
    mercury: MercuryConfig = None  # type: ignore[assignment]
    ardop: ArdopConfig = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.ultra is None:
            object.__setattr__(self, "ultra", UltraConfig(callsign=self.gateway.callsign))
        if self.mercury is None:
            object.__setattr__(
                self,
                "mercury",
                MercuryConfig(
                    callsign=self.gateway.callsign,
                    power_watts=self.gateway.power_watts,
                ),
            )
        if self.ardop is None:
            object.__setattr__(
                self,
                "ardop",
                ArdopConfig(
                    callsign=self.gateway.callsign,
                    grid_square=self.gateway.grid_square,
                    power_watts=self.gateway.power_watts,
                ),
            )

    @classmethod
    def from_env(cls) -> Config:
        return cls(
            gateway=GatewayConfig.from_env(),
            direwolf=DirewolfConfig.from_env(),
            cms=CmsConfig.from_env(),
            web=WebConfig.from_env(),
            ultra=UltraConfig.from_env(),
            mercury=MercuryConfig.from_env(),
            ardop=ArdopConfig.from_env(),
        )


def is_ultra_config(obj: object) -> TypeGuard[UltraConfig]:
    """Return True if *obj* is an UltraConfig from this module."""
    return obj is not None and (
        isinstance(obj, UltraConfig)
        or (
            type(obj).__name__ == "UltraConfig"
            and getattr(type(obj), "__module__", "") == __name__
        )
    )


def is_mercury_config(obj: object) -> TypeGuard[MercuryConfig]:
    """Return True if *obj* is a MercuryConfig from this module."""
    return obj is not None and (
        isinstance(obj, MercuryConfig)
        or (
            type(obj).__name__ == "MercuryConfig"
            and getattr(type(obj), "__module__", "") == __name__
        )
    )


def is_ardop_config(obj: object) -> TypeGuard[ArdopConfig]:
    """Return True if *obj* is an ArdopConfig from this module."""
    return obj is not None and (
        isinstance(obj, ArdopConfig)
        or (
            type(obj).__name__ == "ArdopConfig"
            and getattr(type(obj), "__module__", "") == __name__
        )
    )
