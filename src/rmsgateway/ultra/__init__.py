"""
ProjectUltra (ultra_tnc) TCP TNC protocol constants, validators, and line parsers.

Supports both stock upstream ProjectUltra (`VERSION`, `MYCALL`, `BW500`/`BW2300`/
`BW2750`, `COMPRESSION`, `LISTEN ON|OFF`, `CONNECTED`, `DISCONNECTED`, `BUFFER`,
`SN`, `BITRATE`, `STATS`, `IAMALIVE`, `PTT`, `BUSY`, `PENDING`, `CANCELPENDING`)
and ProjectUltra-fork's JSON `TELEMETRY` extension.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from typing import Any

DEFAULT_ULTRA_PORT = 8300
VALID_BANDWIDTHS: frozenset[int] = frozenset({500, 2300, 2750})
MAX_SECONDARY_CALLSIGNS = 4  # MYCALL accepts 1 primary + up to 4 secondaries (5 total)

# Matches ProjectUltra INV-CALLSIGN-CODEC-001: 3-11 chars of A-Z/0-9/'/' + optional -0..-15 SSID
SAFE_CALLSIGN_RE = re.compile(
    r"^(?=[A-Z0-9/]{3,11}(?:-(?:[0-9]|1[0-5]))?$)"
    r"[A-Z0-9]+(?:/[A-Z0-9]+)?(?:-(?:[0-9]|1[0-5]))?$"
)
SAFE_HOST_RE = re.compile(r"^[A-Za-z0-9._:\-\[\]]{1,253}$")
_BITRATE_RE = re.compile(r"^BITRATE(?:\s+\([^)]*\))?\s+(\d+)(?:\s+BPS)?$", re.IGNORECASE)
_SSID_SUFFIX_RE = re.compile(r"-(?:[0-9]|1[0-5])$")


def is_valid_callsign(raw: str) -> bool:
    """Return True if *raw* matches ProjectUltra's wire callsign rules."""
    if not isinstance(raw, str) or "\r" in raw or "\n" in raw:
        return False
    return bool(SAFE_CALLSIGN_RE.match(raw.strip().upper()))


def is_valid_host(raw: str) -> bool:
    """Return True if *raw* is a syntactically safe hostname or IP address."""
    if not isinstance(raw, str) or "\r" in raw or "\n" in raw:
        return False
    cleaned = raw.strip()
    if not cleaned or cleaned.startswith("-"):
        return False
    return bool(SAFE_HOST_RE.match(cleaned))


def strip_ssid(callsign: str) -> str:
    """Strip any trailing AX.25/Winlink numeric SSID (-0..-15) and uppercase."""
    return _SSID_SUFFIX_RE.sub("", callsign.strip().upper())


def parse_secondary_callsigns(raw: str | list[str] | tuple[str, ...]) -> tuple[str, ...]:
    """Parse and validate up to 4 optional secondary MYCALL callsigns."""
    if isinstance(raw, str):
        tokens = [tok.strip().upper() for tok in re.split(r"[\s,]+", raw.strip()) if tok.strip()]
    else:
        tokens = [str(tok).strip().upper() for tok in raw if str(tok).strip()]

    result: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        if not is_valid_callsign(tok):
            raise ValueError(f"Invalid ProjectUltra secondary callsign: {tok!r}")
        if tok not in seen:
            seen.add(tok)
            result.append(tok)
    if len(result) > MAX_SECONDARY_CALLSIGNS:
        raise ValueError(
            f"At most {MAX_SECONDARY_CALLSIGNS} secondary callsigns are supported by MYCALL"
        )
    return tuple(result)


def is_unsolicited_line(line: str) -> bool:
    """Return True if *line* is an unsolicited asynchronous event from ultra_tnc."""
    return (
        line
        in (
            "PTT ON",
            "PTT OFF",
            "BUSY ON",
            "BUSY OFF",
            "PENDING",
            "CANCELPENDING",
            "DISCONNECTED",
            "IAMALIVE",
        )
        or line.startswith("CONNECTED ")
        or line.startswith("BUFFER ")
        or line.startswith("SN ")
        or line.startswith("BITRATE ")
        or line.startswith("INCOMING ")
        or line.startswith("CANCELINCOMING ")
        or line.startswith("MONITOR ")
        or line.startswith("PONG ")
        or line.startswith("PING ")
        or line.startswith("MSG RECEIVED ")
        or line.startswith("MSG DELIVERED ")
        or line.startswith("MSG FAILED ")
        or line.startswith("FILE RECEIVED ")
        or line.startswith("FILE SENT ")
        or line.startswith("FILE FAILED ")
    )


def parse_version_line(line: str) -> str | None:
    """Parse ``VERSION <ver>`` -> ``<ver>``."""
    if not line.startswith("VERSION "):
        return None
    val = line[len("VERSION ") :].strip()
    return val or None


def parse_connected_line(line: str) -> tuple[str, str, int] | None:
    """Parse ``CONNECTED <src> <dst> <bw>`` -> ``(src, dst, bw_hz)``."""
    if not line.startswith("CONNECTED "):
        return None
    parts = line.split()
    if len(parts) < 3:
        return None
    src = parts[1].upper()
    dst = parts[2].upper()
    bw = 2300
    if len(parts) >= 4:
        try:
            parsed_bw = int(parts[3])
            if parsed_bw > 0:
                bw = parsed_bw
        except ValueError:
            pass
    return src, dst, bw


def parse_buffer_line(line: str) -> int | None:
    """Parse ``BUFFER <bytes>`` -> non-negative integer."""
    if not line.startswith("BUFFER "):
        return None
    try:
        return max(0, int(line[len("BUFFER ") :].strip()))
    except ValueError:
        return None


def parse_sn_line(line: str) -> float | None:
    """Parse ``SN <db>`` -> finite float dB."""
    if not line.startswith("SN "):
        return None
    try:
        val = float(line[len("SN ") :].strip())
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def parse_bitrate_line(line: str) -> int | None:
    """Parse ``BITRATE (0) <bps> BPS`` or ``BITRATE <bps>`` -> integer bps."""
    match = _BITRATE_RE.match(line.strip())
    if not match:
        return None
    try:
        return max(0, int(match.group(1)))
    except ValueError:
        return None


def parse_stats_line(line: str) -> dict[str, str] | None:
    """Parse ``STATS key=value ...`` into a dict."""
    if not line.startswith("STATS "):
        return None
    out: dict[str, str] = {}
    for token in line[len("STATS ") :].split():
        if "=" in token:
            k, v = token.split("=", 1)
            if k:
                out[k.strip()] = v.strip()
    return out


def parse_telemetry_line(line: str) -> dict[str, Any] | None:
    """Parse ``TELEMETRY {json}`` into a dict."""
    if not line.startswith("TELEMETRY "):
        return None
    raw_json = line[len("TELEMETRY ") :].strip()
    if not raw_json:
        return None
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


@dataclass
class UltraArqStats:
    """ARQ counters reported by ultra_tnc STATS / TELEMETRY."""

    frames_sent: int = 0
    frames_received: int = 0
    retx: int = 0
    timeouts: int = 0
    failed: int = 0
    out_of_order: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "frames_sent": self.frames_sent,
            "frames_received": self.frames_received,
            "retx": self.retx,
            "timeouts": self.timeouts,
            "failed": self.failed,
            "out_of_order": self.out_of_order,
        }


@dataclass
class UltraTelemetry:
    """Live telemetry snapshot for the connected ProjectUltra TNC."""

    state: str = "DISCONNECTED"
    mode_label: str = "IDLE"
    ptt: bool = False
    busy: bool = False
    listen: bool = False
    local_call: str = ""
    remote_call: str = ""
    bw_hz: int = 2300
    tx_backlog_bytes: int = 0
    waveform: str = ""
    modulation: str = ""
    code_rate: str = ""
    snr_valid: bool = False
    snr_db: float | None = None
    snr_source: str = "none"
    fading_index: float | None = None
    channel_class: str = ""
    phy_bps: int = 0
    goodput_bps: float = 0.0
    rx_audio_stalled: bool = False
    rx_stall_recoveries: int = 0
    build_version: str = ""
    arq: UltraArqStats = field(default_factory=UltraArqStats)

    def reset_for_disconnect(self) -> None:
        """Reset transient RF link fields on TCP or RF disconnect."""
        self.state = "DISCONNECTED"
        self.mode_label = "IDLE"
        self.ptt = False
        self.busy = False
        self.remote_call = ""
        self.tx_backlog_bytes = 0
        self.phy_bps = 0
        self.goodput_bps = 0.0

    def update_from_telemetry_json(self, data: dict[str, Any]) -> None:
        """Merge fields from ProjectUltra-fork's ``TELEMETRY {...}`` JSON."""
        if isinstance(data.get("state"), str):
            self.state = data["state"].upper()
        if isinstance(data.get("mode_label"), str):
            self.mode_label = data["mode_label"]
        if isinstance(data.get("ptt"), bool):
            self.ptt = data["ptt"]
        if isinstance(data.get("busy"), bool):
            self.busy = data["busy"]
        if isinstance(data.get("listen"), bool):
            self.listen = data["listen"]
        if isinstance(data.get("local_call"), str):
            self.local_call = data["local_call"].strip().upper()
        if isinstance(data.get("remote_call"), str):
            self.remote_call = data["remote_call"].strip().upper()
        if isinstance(data.get("bw_hz"), int):
            self.bw_hz = data["bw_hz"]
        if isinstance(data.get("tx_backlog_bytes"), int):
            self.tx_backlog_bytes = max(0, data["tx_backlog_bytes"])
        if isinstance(data.get("waveform"), str):
            self.waveform = data["waveform"]
        if isinstance(data.get("data_mod"), str):
            self.modulation = data["data_mod"]
        if isinstance(data.get("data_rate"), str):
            self.code_rate = data["data_rate"]
        if isinstance(data.get("snr_valid"), bool):
            self.snr_valid = data["snr_valid"]
        raw_snr = data.get("snr_db")
        if (
            isinstance(raw_snr, (int, float))
            and not isinstance(raw_snr, bool)
            and math.isfinite(float(raw_snr))
        ):
            self.snr_db = float(raw_snr)
            self.snr_valid = True
        elif data.get("snr_valid") is False:
            self.snr_db = None
        if isinstance(data.get("snr_source"), str):
            self.snr_source = data["snr_source"]
        raw_fade = data.get("fading_index")
        if isinstance(raw_fade, (int, float)) and not isinstance(raw_fade, bool):
            self.fading_index = float(raw_fade)
        if isinstance(data.get("channel_class"), str):
            self.channel_class = data["channel_class"]
        if isinstance(data.get("phy_bps"), int):
            self.phy_bps = max(0, data["phy_bps"])
        raw_gp = data.get("goodput_bps")
        if isinstance(raw_gp, (int, float)) and not isinstance(raw_gp, bool):
            self.goodput_bps = max(0.0, float(raw_gp))
        if isinstance(data.get("rx_audio_stalled"), bool):
            self.rx_audio_stalled = data["rx_audio_stalled"]
        if isinstance(data.get("rx_stall_recoveries"), int):
            self.rx_stall_recoveries = max(0, data["rx_stall_recoveries"])
        if isinstance(data.get("build_version"), str) and data["build_version"]:
            self.build_version = data["build_version"]

        arq = data.get("arq")
        if isinstance(arq, dict):
            self.arq.frames_sent = int(arq.get("frames_sent", self.arq.frames_sent) or 0)
            self.arq.frames_received = int(
                arq.get("frames_received", self.arq.frames_received) or 0
            )
            self.arq.retx = int(arq.get("retx", self.arq.retx) or 0)
            self.arq.timeouts = int(arq.get("timeouts", self.arq.timeouts) or 0)
            self.arq.failed = int(arq.get("failed", self.arq.failed) or 0)
            self.arq.out_of_order = int(arq.get("out_of_order", self.arq.out_of_order) or 0)

    def update_from_stats_fields(self, fields: dict[str, str]) -> None:
        """Merge fields from upstream ProjectUltra's ``STATS key=value ...`` line."""
        def _int(key: str, default: int) -> int:
            raw = fields.get(key)
            if raw is None:
                return default
            try:
                return int(raw)
            except ValueError:
                return default

        self.arq.frames_sent = _int("frames_sent", self.arq.frames_sent)
        self.arq.frames_received = _int("frames_recv", self.arq.frames_received)
        self.arq.retx = _int("retx", self.arq.retx)
        self.arq.timeouts = _int("timeouts", self.arq.timeouts)
        self.arq.failed = _int("failed", self.arq.failed)
        self.arq.out_of_order = _int("out_of_order", self.arq.out_of_order)
        self.phy_bps = max(0, _int("bps", self.phy_bps))
        self.tx_backlog_bytes = max(0, _int("backlog", self.tx_backlog_bytes))

        mode = fields.get("mode")
        if mode is not None:
            self.waveform = "" if mode == "none" else mode
        mod = fields.get("mod")
        if mod is not None:
            self.modulation = "" if mod == "none" else mod
        rate = fields.get("rate")
        if rate is not None:
            self.code_rate = "" if rate == "none" else rate
        snr_source = fields.get("snr_source")
        if snr_source is not None:
            self.snr_source = snr_source
        snr_raw = fields.get("snr")
        if snr_raw is not None:
            if snr_raw == "none":
                self.snr_valid = False
                self.snr_db = None
            else:
                try:
                    parsed_snr = float(snr_raw)
                    if math.isfinite(parsed_snr):
                        self.snr_db = parsed_snr
                        self.snr_valid = True
                except ValueError:
                    pass

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "mode_label": self.mode_label,
            "ptt": self.ptt,
            "busy": self.busy,
            "listen": self.listen,
            "local_call": self.local_call,
            "remote_call": self.remote_call,
            "bw_hz": self.bw_hz,
            "tx_backlog_bytes": self.tx_backlog_bytes,
            "waveform": self.waveform,
            "modulation": self.modulation,
            "code_rate": self.code_rate,
            "snr_valid": self.snr_valid,
            "snr_db": self.snr_db,
            "snr_source": self.snr_source,
            "fading_index": self.fading_index,
            "channel_class": self.channel_class,
            "phy_bps": self.phy_bps,
            "goodput_bps": self.goodput_bps,
            "rx_audio_stalled": self.rx_audio_stalled,
            "rx_stall_recoveries": self.rx_stall_recoveries,
            "build_version": self.build_version,
            "arq": self.arq.to_dict(),
        }
