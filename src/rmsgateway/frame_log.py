"""
Frame log — circular buffer of recently received AX.25 frames.

Keeps the last FRAME_LOG_MAX frames decoded from the KISS/Direwolf stream.
Used by the web dashboard for debugging; has no effect on gateway operation.

Each FrameEntry captures:
  - Wallclock timestamp of receipt
  - Parsed source / destination callsigns
  - Decoded frame type (SABM, I, RR, UA, DISC, UI, …)
  - Raw frame length in bytes
  - Up to the first 40 bytes of the info field as hex
"""

from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

from rmsgateway.ax25.session import _parse_frame

log = logging.getLogger(__name__)

FRAME_LOG_MAX = 200  # rolling window size


# ── Frame-type decoder ─────────────────────────────────────────────────────────

_U_TYPES: dict[int, str] = {
    0x2F: "SABM",
    0x6F: "SABME",
    0x63: "UA",
    0x73: "UA",
    0x0F: "DM",
    0x1F: "DM",
    0x43: "DISC",
    0x53: "DISC",
    0x03: "UI",
    0x13: "UI",
}

_S_TYPES: dict[int, str] = {
    0x00: "RR",
    0x04: "RNR",
    0x08: "REJ",
    0x0C: "SREJ",
}


def _decode_frame_type(ctrl: int, ftype: str) -> str:
    """Return a human-readable label for a frame control byte."""
    if ftype == "I":
        return "I"
    if ftype == "S":
        return _S_TYPES.get(ctrl & 0x0C, "S")
    # U frame — mask the P/F bit (bit 4)
    return _U_TYPES.get(ctrl & 0xEF, f"U/{ctrl:#04x}")


# ── Entry ──────────────────────────────────────────────────────────────────────

@dataclass(slots=True)
class FrameEntry:
    """One decoded frame snapshot."""

    ts: float          # time.time() at receipt
    src: str           # K7NGS-5 / W1AW
    dest: str          # destination callsign
    frame_type: str    # SABM | I | RR | UA | DISC | UI | DM | ?
    length: int        # total raw bytes received
    info_hex: str      # hex dump of first 40 info bytes (empty if none)

    def to_dict(self) -> dict[str, Any]:
        import datetime
        return {
            "ts": self.ts,
            "time": datetime.datetime.fromtimestamp(self.ts).strftime("%H:%M:%S"),
            "src": self.src,
            "dest": self.dest,
            "frame_type": self.frame_type,
            "length": self.length,
            "info_hex": self.info_hex,
        }


# ── Log ────────────────────────────────────────────────────────────────────────

class FrameLog:
    """
    Thread/asyncio-safe rolling frame log.

    Designed to be called from the KISS on_frame sync callback, so it must
    not block or schedule coroutines itself.

    Usage::

        log = FrameLog()
        # Wire into KissClient:
        client = KissClient(host, port, on_frame=lambda p, r: (log.record(p, r), ...))
    """

    def __init__(self, maxlen: int = FRAME_LOG_MAX) -> None:
        self._log: deque[FrameEntry] = deque(maxlen=maxlen)

    # ── Public ────────────────────────────────────────────────────────────

    def record(self, port: int, raw: bytes) -> None:
        """Parse *raw* and append a FrameEntry. Never raises."""
        try:
            self._log.append(self._parse(raw))
        except Exception as exc:  # log must never affect the gateway
            raw_len = len(raw) if isinstance(raw, (bytes, bytearray, memoryview)) else -1
            log.debug("[FrameLog] Failed to record frame (len=%d): %s", raw_len, exc)

    def to_list(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return up to *limit* entries as JSON-ready dicts, newest first."""
        entries = list(self._log)
        return [e.to_dict() for e in reversed(entries[-limit:])]

    def __len__(self) -> int:
        return len(self._log)

    # Always truthy — see EventLog.__bool__ for rationale.
    def __bool__(self) -> bool:
        return True

    # ── Internal ──────────────────────────────────────────────────────────

    @staticmethod
    def _parse(raw: bytes) -> FrameEntry:
        ts = time.time()
        frame = _parse_frame(raw, log_errors=False)
        if frame is None:
            return FrameEntry(
                ts=ts,
                src="?",
                dest="?",
                frame_type="?",
                length=len(raw),
                info_hex=raw[:40].hex(" ") if raw else "",
            )

        src_ssid = frame["src_ssid"]
        dest_ssid = frame["dest_ssid"]
        src = f"{frame['src']}-{src_ssid}" if src_ssid else frame["src"]
        dest = f"{frame['dest']}-{dest_ssid}" if dest_ssid else frame["dest"]

        ftype = _decode_frame_type(frame["ctrl"], frame["frame_type"])
        info = frame.get("info", b"") or b""
        info_hex = info[:40].hex(" ") if info else ""

        return FrameEntry(
            ts=ts,
            src=src,
            dest=dest,
            frame_type=ftype,
            length=len(raw),
            info_hex=info_hex,
        )
