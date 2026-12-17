"""
Rhizomatica Mercury (`mercuryv2`) TCP TNC protocol constants, validators,
line parsers, and exact 14-byte `STATION LAYOUT=2` gateway beacon KISS framing.

Verified against `codewizard/mercury` (`mercuryv2` 1.9.28+):
  - `data_interfaces/net.c` & `tcp_interfaces.h` (Control/Data/Broadcast KISS)
  - `modem/gw_beacon.c` (14-byte `STATION LAYOUT=2` base-40 callsign + dial Hz + grid + bw/svc)
  - `datalink_broadcast/kiss.c` (`CMD_MODEM_FRAME = 0x03`)
  - `docs/TNC.md`, `docs/GATEWAY-BEACON.md`, `docs/STATION-ID.md`, `docs/WINLINK.md`
"""

from __future__ import annotations

import math
import re
import struct
from dataclasses import dataclass
from typing import Any

from rmsgateway.ultra import (
    is_valid_callsign,
    is_valid_host,
    parse_secondary_callsigns,
    strip_ssid,
)

DEFAULT_MERCURY_PORT = 8300
DEFAULT_MERCURY_BCAST_PORT = 8100
VALID_MERCURY_BANDWIDTHS: frozenset[int] = frozenset({500, 2300, 2750})
VALID_MERCURY_BEACON_MODES: frozenset[str] = frozenset({"station", "cqframe", "native", "off"})
MIN_MERCURY_BEACON_INTERVAL_SECS = 300
MAX_MERCURY_BEACON_INTERVAL_SECS = 7200
DEFAULT_MERCURY_BEACON_INTERVAL_SECS = 900

# Broadcast KISS framing constants (`datalink_broadcast/kiss.c`)
KISS_FEND = 0xC0
KISS_FESC = 0xDB
KISS_TFEND = 0xDC
KISS_TFESC = 0xDD
KISS_CMD_MODEM_FRAME = 0x03

# `modem/gw_beacon.c` STATION LAYOUT=2 constants
GW_BEACON_FRAME_TYPE = 7
GW_BEACON_LAYOUT_STATION = 2
GW_BEACON_HEADER_BYTE = (GW_BEACON_FRAME_TYPE << 5) | GW_BEACON_LAYOUT_STATION  # 0xE2
GW_BEACON_PAYLOAD_LEN = 14
GW_BEACON_SVC_NONE = 0
GW_BEACON_SVC_BBS = 1
GW_BEACON_SVC_CHAT = 2
GW_BEACON_SVC_MAIL = 3
GW_BEACON_SVC_RELAY = 4
GW_BEACON_SVC_RMS = 5
GW_BEACON_SVC_APRS = 6
GW_BEACON_SVC_EMERGENCY = 7

_B40_ALPHABET = " ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-/."
_B40_INDEX: dict[str, int] = {ch: idx for idx, ch in enumerate(_B40_ALPHABET) if idx > 0}
_BW_TO_TOKEN: dict[int, int] = {500: 1, 2300: 2, 2750: 3}
_TOKEN_TO_BW: dict[int, int] = {0: 0, 1: 500, 2: 2300, 3: 2750}

# Mercury BITRATE mode codes (`data_interfaces/net.c` & `docs/TNC.md`)
MERCURY_MODE_NAMES: dict[int, str] = {
    1: "DATAC1",
    3: "DATAC3",
    4: "DATAC4",
    15: "DATAC15",
    16: "DATAC16",
    17: "DATAC17",
    25: "QAM16C2",
    26: "DATAC17W",
    27: "QAM16C2W",
    28: "DATAN1",
    29: "QAM16N1",
    30: "QAM16N2",
    31: "QAM64C2",
    32: "QAM64C2W",
    100: "MFSK",
    103: "MFSK500",
    104: "MFSK2K",
    110: "PSK3",
}

_BITRATE_RE = re.compile(r"^BITRATE(?:\s+\((\d+)\))?\s+(\d+)(?:\s+BPS)?$", re.IGNORECASE)
_MAIDENHEAD_4_RE = re.compile(r"^[A-R]{2}[0-9]{2}$")
_SAFE_SERVICE_CODE_RE = re.compile(r"^[A-Z0-9_-]{1,16}$")


def is_valid_service_code(raw: str) -> bool:
    """Return True if *raw* is a valid Winlink ServiceCode (e.g. MERCURY, PUBLIC, EMCOMM)."""
    if not isinstance(raw, str) or "\r" in raw or "\n" in raw:
        return False
    return bool(_SAFE_SERVICE_CODE_RE.match(raw.strip().upper()))


def encode_callsign_b40(callsign: str) -> bytes:
    """Encode a 1-9 char Mercury callsign right-to-left in base-40 as 6 bytes LE.

    Matches `modem/gw_beacon.c` `b40_encode`:
      - Alphabet: 1..26='A'..'Z', 27..36='0'..'9', 37='-', 38='/', 39='.'
      - Packed right-to-left so least-significant base-40 digit is callsign[0].
    """
    cleaned = callsign.strip().upper()
    if not cleaned or len(cleaned) > 9:
        raise ValueError(f"Mercury beacon callsign must be 1..9 chars, got {callsign!r}")
    val = 0
    for ch in reversed(cleaned):
        idx = _B40_INDEX.get(ch)
        if idx is None:
            raise ValueError(
                f"Unsupported character {ch!r} in Mercury beacon callsign {callsign!r}"
            )
        val = val * 40 + idx
    return val.to_bytes(6, byteorder="little", signed=False)


def decode_callsign_b40(raw: bytes) -> str:
    """Decode a 6-byte LE base-40 Mercury callsign."""
    if len(raw) != 6:
        raise ValueError(f"Expected 6 bytes for base-40 callsign, got {len(raw)}")
    val = int.from_bytes(raw, byteorder="little", signed=False)
    chars: list[str] = []
    while val > 0:
        idx = val % 40
        val //= 40
        if idx == 0 or idx >= len(_B40_ALPHABET):
            break
        chars.append(_B40_ALPHABET[idx])
    return "".join(chars)


def encode_grid4_u16(grid_square: str) -> int:
    """Encode a 4+ char Maidenhead grid locator into Mercury's uint16 (1..32400, 0=unset)."""
    cleaned = grid_square.strip().upper()[:4]
    if not cleaned:
        return 0
    if not _MAIDENHEAD_4_RE.match(cleaned):
        return 0
    f1 = ord(cleaned[0]) - ord("A")
    f2 = ord(cleaned[1]) - ord("A")
    d1 = ord(cleaned[2]) - ord("0")
    d2 = ord(cleaned[3]) - ord("0")
    return ((f1 * 18 + f2) * 10 + d1) * 10 + d2 + 1


def decode_grid4_u16(encoded: int) -> str:
    """Decode Mercury's uint16 Maidenhead grid locator (0 -> '')."""
    if encoded <= 0 or encoded > 32400:
        return ""
    val = encoded - 1
    d2 = val % 10
    val //= 10
    d1 = val % 10
    val //= 10
    f2 = val % 18
    f1 = val // 18
    return f"{chr(ord('A') + f1)}{chr(ord('A') + f2)}{d1}{d2}"


def center_to_usb_dial_hz(center_freq_hz: int, offset_hz: int = 1500) -> int:
    """Convert Winlink RF center frequency (Hz) to HF USB dial frequency (Hz)."""
    if center_freq_hz <= 0:
        return 0
    if center_freq_hz < 30_000_000 and center_freq_hz > offset_hz:
        return center_freq_hz - offset_hz
    return center_freq_hz


def encode_gateway_beacon_frame(
    callsign: str,
    *,
    dial_freq_hz: int = 0,
    grid_square: str = "",
    bandwidth_hz: int = 2300,
    service_code: int = GW_BEACON_SVC_RMS,
) -> bytes:
    """Encode a 14-byte Mercury `STATION LAYOUT=2` gateway beacon frame.

    Layout (`modem/gw_beacon.c`):
      - byte 0      : 0xE2 ((7 << 5) | 2)
      - bytes 1..6  : 6-byte LE base-40 callsign (max 9 chars)
      - bytes 7..10 : uint32 LE USB dial frequency in Hz (0 = unknown)
      - bytes 11..12: uint16 LE 4-char Maidenhead grid + 1 (0 = unset)
      - byte 13     : (bw_token & 0x03) | ((service_code & 0x3F) << 2)
    """
    call_bytes = encode_callsign_b40(callsign)
    freq = max(0, min(0xFFFFFFFF, int(dial_freq_hz)))
    grid_u16 = encode_grid4_u16(grid_square)
    bw_token = _BW_TO_TOKEN.get(int(bandwidth_hz), 0)
    svc = max(0, min(0x3F, int(service_code)))
    tail = (bw_token & 0x03) | ((svc & 0x3F) << 2)
    return (
        bytes([GW_BEACON_HEADER_BYTE])
        + call_bytes
        + struct.pack("<IHB", freq, grid_u16, tail)
    )


def decode_gateway_beacon_frame(frame: bytes) -> dict[str, Any]:
    """Decode a 14-byte Mercury `STATION LAYOUT=2` beacon frame into fields."""
    if len(frame) != GW_BEACON_PAYLOAD_LEN:
        raise ValueError(
            f"Expected {GW_BEACON_PAYLOAD_LEN}-byte Mercury beacon frame, got {len(frame)}"
        )
    if frame[0] != GW_BEACON_HEADER_BYTE:
        raise ValueError(f"Unexpected Mercury beacon header byte: 0x{frame[0]:02X}")
    callsign = decode_callsign_b40(frame[1:7])
    dial_freq_hz, grid_u16, tail = struct.unpack("<IHB", frame[7:14])
    bw_token = tail & 0x03
    service_code = (tail >> 2) & 0x3F
    return {
        "callsign": callsign,
        "dial_freq_hz": dial_freq_hz,
        "grid_square": decode_grid4_u16(grid_u16),
        "bandwidth_hz": _TOKEN_TO_BW.get(bw_token, 0),
        "service_code": service_code,
    }


def kiss_escape(payload: bytes) -> bytes:
    """Escape KISS FEND (0xC0) and FESC (0xDB) bytes."""
    out = bytearray()
    for b in payload:
        if b == KISS_FEND:
            out.extend((KISS_FESC, KISS_TFEND))
        elif b == KISS_FESC:
            out.extend((KISS_FESC, KISS_TFESC))
        else:
            out.append(b)
    return bytes(out)


def kiss_unescape(escaped: bytes) -> bytes:
    """Unescape a KISS payload body (excluding FEND markers and command byte)."""
    out = bytearray()
    i = 0
    n = len(escaped)
    while i < n:
        b = escaped[i]
        if b == KISS_FESC and i + 1 < n:
            nxt = escaped[i + 1]
            if nxt == KISS_TFEND:
                out.append(KISS_FEND)
            elif nxt == KISS_TFESC:
                out.append(KISS_FESC)
            else:
                out.append(nxt)
            i += 2
        else:
            out.append(b)
            i += 1
    return bytes(out)


def encode_mercury_kiss_modem_frame(payload: bytes) -> bytes:
    """Wrap a raw 14-byte Mercury modem frame in KISS command 0x03 (`CMD_MODEM_FRAME`)."""
    return bytes([KISS_FEND, KISS_CMD_MODEM_FRAME]) + kiss_escape(payload) + bytes([KISS_FEND])


def is_mercury_unsolicited_line(line: str) -> bool:
    """Return True if *line* is an unsolicited asynchronous event from Mercury."""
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
            "ENCRYPTED LINK",
            "UNENCRYPTED LINK",
            "ENCRYPTION READY",
            "ENCRYPTION DISABLED",
        )
        or line.startswith("CONNECTED ")
        or line.startswith("BUFFER ")
        or line.startswith("SN ")
        or line.startswith("BITRATE ")
        or line.startswith("REGISTERED ")
        or line.startswith("CQFRAME ")
        or line.startswith("IDSENT ")
        or line.startswith("IDHEARD ")
        or line.startswith("MONITOR ")
    )


def parse_mercury_version_line(line: str) -> str | None:
    """Parse Mercury's `VERSION ...` or `VARA version ...` reply lines."""
    if line.startswith("VERSION "):
        return line[len("VERSION ") :].strip() or None
    if line.lower().startswith("vara version "):
        return line.strip()
    return None


def parse_mercury_connected_line(line: str) -> tuple[str, str, int] | None:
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


def parse_mercury_buffer_line(line: str) -> int | None:
    """Parse ``BUFFER <bytes>`` -> non-negative integer."""
    if not line.startswith("BUFFER "):
        return None
    try:
        return max(0, int(line[len("BUFFER ") :].strip()))
    except ValueError:
        return None


def parse_mercury_sn_line(line: str) -> float | None:
    """Parse ``SN <db>`` -> finite float dB."""
    if not line.startswith("SN "):
        return None
    try:
        val = float(line[len("SN ") :].strip())
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def parse_mercury_bitrate_line(line: str) -> tuple[int | None, str, int] | None:
    """Parse ``BITRATE (<code>) <bps> BPS`` -> ``(mode_code, mode_name, bps)``."""
    match = _BITRATE_RE.match(line.strip())
    if not match:
        return None
    raw_code = match.group(1)
    code = int(raw_code) if raw_code is not None else None
    bps = max(0, int(match.group(2)))
    mode_name = MERCURY_MODE_NAMES.get(code, f"MODE_{code}") if code is not None else ""
    return code, mode_name, bps


def parse_mercury_cwid_line(line: str) -> bool | None:
    """Parse bare ``CWID ON`` / ``CWID OFF`` response (Mercury 1.9.28+)."""
    upper = line.strip().upper()
    if upper == "CWID ON":
        return True
    if upper == "CWID OFF":
        return False
    return None


@dataclass
class MercuryTelemetry:
    """Live telemetry snapshot for the connected Rhizomatica Mercury TNC."""

    state: str = "DISCONNECTED"
    ptt: bool = False
    busy: bool = False
    listen: bool = False
    cwid: bool = True
    encrypted: bool = False
    local_call: str = ""
    remote_call: str = ""
    bw_hz: int = 2300
    tx_backlog_bytes: int = 0
    mode_code: int | None = None
    waveform: str = ""
    snr_valid: bool = False
    snr_db: float | None = None
    bitrate_bps: int = 0
    tnc_version: str = ""
    vara_compat_version: str = ""
    last_id_sent: str = ""
    last_id_heard: str = ""
    last_beacon_ts: float | None = None
    last_beacon_mode: str = ""

    def reset_for_disconnect(self) -> None:
        """Reset transient RF link fields on TCP or RF disconnect."""
        self.state = "DISCONNECTED"
        self.ptt = False
        self.busy = False
        self.encrypted = False
        self.remote_call = ""
        self.tx_backlog_bytes = 0
        self.mode_code = None
        self.waveform = ""
        self.bitrate_bps = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "ptt": self.ptt,
            "busy": self.busy,
            "listen": self.listen,
            "cwid": self.cwid,
            "encrypted": self.encrypted,
            "local_call": self.local_call,
            "remote_call": self.remote_call,
            "bw_hz": self.bw_hz,
            "tx_backlog_bytes": self.tx_backlog_bytes,
            "mode_code": self.mode_code,
            "waveform": self.waveform,
            "snr_valid": self.snr_valid,
            "snr_db": self.snr_db,
            "bitrate_bps": self.bitrate_bps,
            "tnc_version": self.tnc_version,
            "vara_compat_version": self.vara_compat_version,
            "last_id_sent": self.last_id_sent,
            "last_id_heard": self.last_id_heard,
            "last_beacon_ts": self.last_beacon_ts,
            "last_beacon_mode": self.last_beacon_mode,
        }


__all__ = [
    "DEFAULT_MERCURY_BCAST_PORT",
    "DEFAULT_MERCURY_BEACON_INTERVAL_SECS",
    "DEFAULT_MERCURY_PORT",
    "GW_BEACON_HEADER_BYTE",
    "GW_BEACON_PAYLOAD_LEN",
    "GW_BEACON_SVC_APRS",
    "GW_BEACON_SVC_BBS",
    "GW_BEACON_SVC_CHAT",
    "GW_BEACON_SVC_EMERGENCY",
    "GW_BEACON_SVC_MAIL",
    "GW_BEACON_SVC_NONE",
    "GW_BEACON_SVC_RELAY",
    "GW_BEACON_SVC_RMS",
    "KISS_CMD_MODEM_FRAME",
    "KISS_FEND",
    "KISS_FESC",
    "KISS_TFEND",
    "KISS_TFESC",
    "MAX_MERCURY_BEACON_INTERVAL_SECS",
    "MERCURY_MODE_NAMES",
    "MIN_MERCURY_BEACON_INTERVAL_SECS",
    "VALID_MERCURY_BANDWIDTHS",
    "VALID_MERCURY_BEACON_MODES",
    "MercuryTelemetry",
    "center_to_usb_dial_hz",
    "decode_callsign_b40",
    "decode_gateway_beacon_frame",
    "decode_grid4_u16",
    "encode_callsign_b40",
    "encode_gateway_beacon_frame",
    "encode_grid4_u16",
    "encode_mercury_kiss_modem_frame",
    "is_mercury_unsolicited_line",
    "is_valid_callsign",
    "is_valid_host",
    "is_valid_service_code",
    "kiss_escape",
    "kiss_unescape",
    "parse_mercury_bitrate_line",
    "parse_mercury_buffer_line",
    "parse_mercury_connected_line",
    "parse_mercury_cwid_line",
    "parse_mercury_sn_line",
    "parse_mercury_version_line",
    "parse_secondary_callsigns",
    "strip_ssid",
]
