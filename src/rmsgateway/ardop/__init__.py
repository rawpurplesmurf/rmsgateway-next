"""
ARDOP (`ardopcf`) TCP Host Interface protocol constants, validators,
binary data-port framing, and command/event line parsers.

Verified against `pflarue/ardop` (`ardopcf` 1.0.4.1.3):
  - `src/common/TCPHostInterface.c`:
      TX data: `[uint16 BE len][payload]` (no `D:`, no CRC16, max 1024 B/chunk)
      RX data: `[uint16 BE total_len][3-byte ASCII tag][payload (total_len - 3 B)]`
               where tag is `"ARQ"`, `"FEC"`, `"IDF"`, or `"ERR"`.
  - `src/common/HostInterface.c`:
      Commands terminated with bare `\\r` (min 4 bytes incl. `\\r`).
      Replies echo `<CMD> now <VAL>`, `<CMD> <VAL>`, `<CMD>`, `DISCONNECT NOW ...`,
      or `FAULT <reason>`.
  - `src/common/ARQ.c`:
      `CONNECTED <remote_call> <bw_hz>` (2 args), preceded by `TARGET <our_call>`.
"""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass
from typing import Any

from rmsgateway.ultra import (
    is_valid_callsign,
    is_valid_host,
    strip_ssid,
)

DEFAULT_ARDOP_PORT = 8515
ARDOP_MAX_TX_CHUNK = 1024
MAX_ARDOP_AUX_CALLSIGNS = 10
MIN_ARDOP_BEACON_INTERVAL_SECS = 300
MAX_ARDOP_BEACON_INTERVAL_SECS = 7200
DEFAULT_ARDOP_BEACON_INTERVAL_SECS = 900

VALID_ARDOP_BWS: frozenset[str] = frozenset(
    {
        "200MAX",
        "500MAX",
        "1000MAX",
        "2000MAX",
        "200FORCED",
        "500FORCED",
        "1000FORCED",
        "2000FORCED",
    }
)
VALID_ARDOP_CWID: frozenset[str] = frozenset({"TRUE", "ONOFF", "FALSE"})

_MAIDENHEAD_RE = re.compile(r"^[A-R]{2}[0-9]{2}(?:[A-X]{2}(?:[0-9]{2})?)?$", re.IGNORECASE)
_SAFE_SERVICE_CODE_RE = re.compile(r"^[A-Z0-9_-]{1,16}$")

# Exact unsolicited event prefixes emitted asynchronously by ardopcf
_UNSOLICITED_EXACT: frozenset[str] = frozenset(
    {
        "PTT TRUE",
        "PTT FALSE",
        "BUSY TRUE",
        "BUSY FALSE",
        "PENDING",
        "CANCELPENDING",
        "DISCONNECTED",
        "PINGREPLY",
        "RDY",
    }
)
_UNSOLICITED_PREFIXES: tuple[str, ...] = (
    "NEWSTATE ",
    "TARGET ",
    "CONNECTED ",
    "BUFFER ",
    "INPUTPEAKS ",
    "STATUS ",
    "PING ",
    "PINGACK ",
    "REJECTEDBUSY ",
    "REJECTEDBW ",
    "HOST ",
    "PROTOCOLMODE ",
)


def is_valid_grid_square(raw: str) -> bool:
    """Return True if *raw* is a valid 4-, 6-, or 8-char Maidenhead grid square."""
    if not isinstance(raw, str) or "\r" in raw or "\n" in raw:
        return False
    return bool(_MAIDENHEAD_RE.match(raw.strip()))


def is_valid_service_code(raw: str) -> bool:
    """Return True if *raw* is a valid Winlink ServiceCode."""
    if not isinstance(raw, str) or "\r" in raw or "\n" in raw:
        return False
    return bool(_SAFE_SERVICE_CODE_RE.match(raw.strip().upper()))


def parse_aux_callsigns(raw: str | list[str] | tuple[str, ...]) -> tuple[str, ...]:
    """Parse and validate up to 10 auxiliary callsigns for ARDOP `MYAUX`."""
    if isinstance(raw, str):
        tokens = [tok.strip().upper() for tok in re.split(r"[\s,]+", raw.strip()) if tok.strip()]
    else:
        tokens = [str(tok).strip().upper() for tok in raw if str(tok).strip()]

    result: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        if not is_valid_callsign(tok):
            raise ValueError(f"Invalid ARDOP auxiliary callsign: {tok!r}")
        if tok not in seen:
            seen.add(tok)
            result.append(tok)
    if len(result) > MAX_ARDOP_AUX_CALLSIGNS:
        raise ValueError(
            f"At most {MAX_ARDOP_AUX_CALLSIGNS} auxiliary callsigns are supported by MYAUX"
        )
    return tuple(result)


def arq_bw_to_hz(arq_bw: str) -> int:
    """Extract numeric bandwidth in Hz from an ARDOP ARQBW string (e.g. '2000MAX' -> 2000)."""
    cleaned = arq_bw.strip().upper()
    for prefix, hz in (("2000", 2000), ("1000", 1000), ("500", 500), ("200", 200)):
        if cleaned.startswith(prefix):
            return hz
    return 2000


def encode_ardop_data_frames(data: bytes, max_chunk: int = ARDOP_MAX_TX_CHUNK) -> list[bytes]:
    """Split *data* into `ardopcf` TCP data-port frames (`uint16 BE length + payload`)."""
    if not data:
        return []
    limit = max(1, min(65535, int(max_chunk)))
    frames: list[bytes] = []
    for offset in range(0, len(data), limit):
        chunk = data[offset : offset + limit]
        frames.append(struct.pack(">H", len(chunk)) + chunk)
    return frames


class ArdopDataDeframer:
    """Stateful streaming deframer for `ardopcf` TCP data port RX frames.

    Wire format (`TCPHostInterface.c:SendDataToHost`):
      `[uint16 BE total_len][3-byte ASCII tag][payload of (total_len - 3) bytes]`
    """

    def __init__(self, max_buffer_bytes: int = 512 * 1024) -> None:
        self._buf = bytearray()
        self._max_buffer_bytes = max_buffer_bytes

    def feed(self, chunk: bytes) -> list[tuple[str, bytes]]:
        """Append raw TCP bytes and return all complete `(tag, payload)` frames."""
        if not chunk:
            return []
        self._buf.extend(chunk)
        if len(self._buf) > self._max_buffer_bytes:
            # Guard against corrupt stream growth
            del self._buf[: len(self._buf) - 65536]

        frames: list[tuple[str, bytes]] = []
        while len(self._buf) >= 2:
            total_len = (self._buf[0] << 8) | self._buf[1]
            if total_len == 0:
                del self._buf[:2]
                continue
            if len(self._buf) < 2 + total_len:
                break
            body = bytes(self._buf[2 : 2 + total_len])
            del self._buf[: 2 + total_len]
            if total_len < 3:
                continue
            tag = body[:3].decode("ascii", errors="replace").upper()
            payload = body[3:]
            frames.append((tag, payload))
        return frames

    def clear(self) -> None:
        self._buf.clear()


def is_ardop_unsolicited_line(line: str) -> bool:
    """Return True if *line* is an asynchronous ARDOP event rather than a command reply."""
    if line in _UNSOLICITED_EXACT:
        return True
    return line.startswith(_UNSOLICITED_PREFIXES)


def command_reply_matches(cmd: str, line: str) -> bool:
    """Return True if *line* is the direct command-port reply for *cmd*.

    `ardopcf` command replies follow `HostInterface.c`:
      - `FAULT <msg>` -> error for any command
      - `<VERB>` exact match (e.g. `INITIALIZE`, `SENDID`, `ABORT`)
      - `<VERB> ...` prefix match (e.g. `MYCALL now K7NGS-5`, `STATE DISC`,
        `VERSION ARDOPCF_1.0.4.1.3`, `DISCONNECT NOW TRUE`, `BUFFER 0`)
    """
    if line.startswith("FAULT"):
        return True
    verb = cmd.strip().split()[0].upper()
    upper_line = line.strip().upper()
    if upper_line == verb:
        return True
    return upper_line.startswith(f"{verb} ")


def parse_ardop_version_line(line: str) -> str | None:
    if not line.upper().startswith("VERSION "):
        return None
    return line[len("VERSION ") :].strip() or None


def parse_ardop_connected_line(line: str) -> tuple[str, int] | None:
    """Parse ``CONNECTED <remote_call> <bw_hz>`` -> ``(remote_call, bw_hz)``."""
    if not line.upper().startswith("CONNECTED "):
        return None
    parts = line.split()
    if len(parts) < 2:
        return None
    remote = parts[1].strip().upper()
    bw = 2000
    if len(parts) >= 3:
        try:
            parsed_bw = int(parts[2])
            if parsed_bw > 0:
                bw = parsed_bw
        except ValueError:
            pass
    return remote, bw


def parse_ardop_target_line(line: str) -> str | None:
    """Parse ``TARGET <our_call>`` -> ``our_call``."""
    if not line.upper().startswith("TARGET "):
        return None
    val = line[len("TARGET ") :].strip().upper()
    return val or None


def parse_ardop_buffer_line(line: str) -> int | None:
    """Parse ``BUFFER <bytes>`` -> non-negative integer."""
    if not line.upper().startswith("BUFFER "):
        return None
    try:
        return max(0, int(line[len("BUFFER ") :].strip()))
    except ValueError:
        return None


def parse_ardop_newstate_line(line: str) -> str | None:
    """Parse ``NEWSTATE <state>`` or ``STATE <state>`` -> uppercase state name."""
    upper = line.strip().upper()
    if upper.startswith("NEWSTATE "):
        return upper[len("NEWSTATE ") :].strip() or None
    if upper.startswith("STATE "):
        return upper[len("STATE ") :].strip() or None
    return None


def parse_ardop_inputpeaks_line(line: str) -> tuple[int, int] | None:
    """Parse ``INPUTPEAKS <min> <max>`` -> ``(min_val, max_val)``."""
    if not line.upper().startswith("INPUTPEAKS "):
        return None
    parts = line.split()
    if len(parts) < 3:
        return None
    try:
        return int(parts[1]), int(parts[2])
    except ValueError:
        return None


@dataclass
class ArdopTelemetry:
    """Live telemetry snapshot for the connected `ardopcf` TNC."""

    state: str = "DISC"
    ptt: bool = False
    busy: bool = False
    listen: bool = False
    cwid: str = "TRUE"
    local_call: str = ""
    target_call: str = ""
    remote_call: str = ""
    arq_bw: str = "2000MAX"
    bw_hz: int = 2000
    tx_backlog_bytes: int = 0
    input_peak_min: int | None = None
    input_peak_max: int | None = None
    last_status: str = ""
    last_id_frame: str = ""
    tnc_version: str = ""
    last_beacon_ts: float | None = None

    def reset_for_disconnect(self) -> None:
        """Reset transient RF link fields on TCP or RF disconnect."""
        self.state = "DISC"
        self.ptt = False
        self.busy = False
        self.remote_call = ""
        self.target_call = ""
        self.tx_backlog_bytes = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "ptt": self.ptt,
            "busy": self.busy,
            "listen": self.listen,
            "cwid": self.cwid,
            "local_call": self.local_call,
            "target_call": self.target_call,
            "remote_call": self.remote_call,
            "arq_bw": self.arq_bw,
            "bw_hz": self.bw_hz,
            "tx_backlog_bytes": self.tx_backlog_bytes,
            "input_peak_min": self.input_peak_min,
            "input_peak_max": self.input_peak_max,
            "last_status": self.last_status,
            "last_id_frame": self.last_id_frame,
            "tnc_version": self.tnc_version,
            "last_beacon_ts": self.last_beacon_ts,
        }


__all__ = [
    "ARDOP_MAX_TX_CHUNK",
    "DEFAULT_ARDOP_BEACON_INTERVAL_SECS",
    "DEFAULT_ARDOP_PORT",
    "MAX_ARDOP_AUX_CALLSIGNS",
    "MAX_ARDOP_BEACON_INTERVAL_SECS",
    "MIN_ARDOP_BEACON_INTERVAL_SECS",
    "VALID_ARDOP_BWS",
    "VALID_ARDOP_CWID",
    "ArdopDataDeframer",
    "ArdopTelemetry",
    "arq_bw_to_hz",
    "command_reply_matches",
    "encode_ardop_data_frames",
    "is_ardop_unsolicited_line",
    "is_valid_callsign",
    "is_valid_grid_square",
    "is_valid_host",
    "is_valid_service_code",
    "parse_ardop_buffer_line",
    "parse_ardop_connected_line",
    "parse_ardop_inputpeaks_line",
    "parse_ardop_newstate_line",
    "parse_ardop_target_line",
    "parse_ardop_version_line",
    "parse_aux_callsigns",
    "strip_ssid",
]
