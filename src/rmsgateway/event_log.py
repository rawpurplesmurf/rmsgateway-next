"""
Event log — rolling buffer of notable gateway events shown in the dashboard.

Captures two kinds of events:

  BEACON       — RF station-ID or gateway beacon transmitted over RF (FCC §97.119)
  CHANNEL_REG  — Winlink API channel registration / deletion result
  ULTRA        — ProjectUltra TNC lifecycle and session events
  MERCURY      — Rhizomatica Mercury TNC lifecycle, session, and RF beacon events
  ARDOP        — ARDOP (ardopcf) TNC lifecycle, session, and SENDID beacon events

Each event records:
  - Wallclock timestamp
  - Kind / status
  - Human-readable description
  - Optional detail (HTTP status, error text, …)

The log is bounded at EVENT_LOG_MAX entries (default 100); oldest entries are
silently evicted.  It has no disk persistence — it resets on container restart.
"""

from __future__ import annotations

import contextlib
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

EVENT_LOG_MAX = 100


@dataclass(slots=True)
class EventEntry:
    """One gateway event snapshot."""

    ts: float          # time.time() at occurrence
    kind: str          # "beacon" | "channel_reg" | "ultra" | "mercury" | "ardop"
    status: str        # "ok" | "error" | "warning"
    description: str   # one-line human summary
    detail: str = ""   # extra context (HTTP status, error message, …)

    def to_dict(self) -> dict[str, Any]:
        import datetime
        return {
            "ts": self.ts,
            "time": datetime.datetime.fromtimestamp(self.ts).strftime("%H:%M:%S"),
            "kind": self.kind,
            "status": self.status,
            "description": self.description,
            "detail": self.detail,
        }


class EventLog:
    """
    Thread/asyncio-safe rolling event log.

    Designed to be called from async handlers in ChannelReporter and StationID.

    Usage::

        log = EventLog()
        # pass to ChannelReporter and StationID
        reporter = ChannelReporter(config, event_log=log)
        sid = StationID(kiss_client, callsign, event_log=log)
    """

    def __init__(self, maxlen: int = EVENT_LOG_MAX) -> None:
        self._log: deque[EventEntry] = deque(maxlen=maxlen)

    # ── Public record helpers ──────────────────────────────────────────────

    def record_beacon(
        self,
        callsign: str,
        trigger: str,          # "startup" | "periodic" | "session-end"
        *,
        success: bool = True,
        error: str = "",
    ) -> None:
        """Record a station-ID beacon event."""
        with contextlib.suppress(Exception):
            self._log.append(EventEntry(
                ts=time.time(),
                kind="beacon",
                status="ok" if success else "error",
                description=f"{callsign} — beacon TX ({trigger})",
                detail=error,
            ))

    def record_channel_reg(
        self,
        callsign: str,
        freq_hz: int,
        host: str,
        *,
        http_status: int | None = None,
        success: bool = True,
        error: str = "",
        mode_label: str = "",
        service_code: str = "",
    ) -> None:
        """Record a Winlink channel registration event."""
        with contextlib.suppress(Exception):
            freq_mhz = freq_hz / 1_000_000
            mode_suffix = f" [{mode_label}]" if mode_label else ""
            svc_tag = f" {service_code}" if service_code and service_code != "PUBLIC" else ""
            if success:
                parts: list[str] = []
                if http_status:
                    parts.append(f"HTTP {http_status}")
                if mode_label:
                    parts.append(f"{mode_label}{svc_tag}")
                detail = " · ".join(parts)
                description = f"{callsign}{mode_suffix} @ {freq_mhz:.4f} MHz → {host}"
            else:
                detail = error or (f"HTTP {http_status}" if http_status else "unknown error")
                description = f"{callsign}{mode_suffix} registration failed"
            self._log.append(EventEntry(
                ts=time.time(),
                kind="channel_reg",
                status="ok" if success else ("warning" if http_status else "error"),
                description=description,
                detail=detail,
            ))

    def record_ultra(
        self,
        description: str,
        *,
        status: str = "ok",
        detail: str = "",
    ) -> None:
        """Record a ProjectUltra TNC lifecycle or session event."""
        with contextlib.suppress(Exception):
            self._log.append(EventEntry(
                ts=time.time(),
                kind="ultra",
                status=status if status in ("ok", "warning", "error") else "ok",
                description=description,
                detail=detail,
            ))

    def record_mercury(
        self,
        description: str,
        *,
        status: str = "ok",
        detail: str = "",
    ) -> None:
        """Record a Rhizomatica Mercury TNC lifecycle, session, or RF beacon event."""
        with contextlib.suppress(Exception):
            self._log.append(EventEntry(
                ts=time.time(),
                kind="mercury",
                status=status if status in ("ok", "warning", "error") else "ok",
                description=description,
                detail=detail,
            ))

    def record_ardop(
        self,
        description: str,
        *,
        status: str = "ok",
        detail: str = "",
    ) -> None:
        """Record an ARDOP (ardopcf) TNC lifecycle, session, or SENDID beacon event."""
        with contextlib.suppress(Exception):
            self._log.append(EventEntry(
                ts=time.time(),
                kind="ardop",
                status=status if status in ("ok", "warning", "error") else "ok",
                description=description,
                detail=detail,
            ))

    def to_list(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return up to *limit* entries as JSON-ready dicts, newest first."""
        entries = list(self._log)
        return [e.to_dict() for e in reversed(entries[-limit:])]

    def __len__(self) -> int:
        return len(self._log)

    # An EventLog object is always truthy — even when empty.
    # Python's default __bool__ delegates to __len__, which returns 0 for an
    # empty log.  That would cause `if event_log:` guards to silently skip
    # recording on startup.  Explicitly override to prevent the bug.
    def __bool__(self) -> bool:
        return True
