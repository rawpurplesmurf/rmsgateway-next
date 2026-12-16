"""
FCC Part 97.119 station identification.

Transmits a UI (unconnected information) frame containing the gateway
callsign in plain ASCII at least every 10 minutes during any period when
the gateway has been active since the last identification.

The UI frame is sent directly via the KISS client — no AX.25 session needed.

FCC 47 CFR §97.119(a):
  "Each amateur station ... must transmit its assigned call sign on its
  operating frequency at the end of each communication, and at least every
  10 minutes during a communication..."

We fire the ID:
  - On gateway startup (always, whether or not there are active sessions)
  - Every ID_INTERVAL seconds thereafter
  - At the end of every proxy session (clean identification on session end)
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading

from opentelemetry.trace import Status, StatusCode

from rmsgateway.event_log import EventLog
from rmsgateway.kiss.client import KissClient
from rmsgateway.telemetry import trace_operation

log = logging.getLogger(__name__)

ID_INTERVAL = 9 * 60   # 9 minutes — fires just under the 10-minute limit
BEACON_DEST = b"ID    "  # 6-char padded conventional beacon destination callsign


def _build_id_frame(callsign: str, message: str | None = None) -> bytes:
    """
    Build a raw AX.25 UI frame containing the gateway callsign as plaintext.

    Format:
      Dest:  ID      (conventional beacon destination)
      Src:   <CALLSIGN>
      Ctrl:  0x03 (UI frame, unnumbered)
      PID:   0xF0 (no layer 3)
      Info:  "<CALLSIGN> Winlink RMS Gateway" (or custom message)
    """
    call = callsign.upper().split("-")[0][:6].ljust(6)

    def _addr(s: str, last: bool = False) -> bytes:
        padded = s[:6].ljust(6)
        raw = bytes(ord(c) << 1 for c in padded)
        ssid_byte = 0x60 | (0x01 if last else 0x00)   # SSID=0, reserved bits set
        return raw + bytes([ssid_byte])

    dest_field = _addr("ID    ", last=False)
    src_field = _addr(call, last=True)
    ctrl = bytes([0x03])   # UI frame
    pid = bytes([0xF0])    # No Layer 3
    text = message if message is not None else f"{callsign.upper()} Winlink RMS Gateway"
    info = text.encode("ascii", errors="replace")

    return dest_field + src_field + ctrl + pid + info


class StationID:
    """
    Background task that transmits periodic station identification.

    Usage::

        sid = StationID(kiss_client, "N0CALL")
        asyncio.create_task(sid.run())

        # Call this at end of every proxy session too:
        await sid.identify_now()
    """

    def __init__(
        self,
        kiss_client: KissClient,
        callsign: str,
        event_log: EventLog | None = None,
    ) -> None:
        self.kiss = kiss_client
        self.callsign = callsign
        self.event_log = event_log
        self.enabled: bool = True
        self.interval_secs: int = ID_INTERVAL
        self.beacon_on_session_end: bool = True
        self.message: str = f"{callsign.upper()} Winlink RMS Gateway"
        self._frame = _build_id_frame(callsign, self.message)
        self._stopping = False
        self._trigger = "startup"  # tracks why the next identify_now() fires
        self._wake_event: asyncio.Event = asyncio.Event()
        self._counter_lock: threading.Lock = threading.Lock()
        self.beacons_tx_total: int = 0

    def get_counters(self) -> dict[str, int]:
        """Return a thread-safe snapshot of station ID beacon counters."""
        with self._counter_lock:
            return {
                "beacons_tx_total": int(self.beacons_tx_total),
            }

    def update_settings(
        self,
        *,
        enabled: bool | None = None,
        interval_secs: int | None = None,
        beacon_on_session_end: bool | None = None,
        message: str | None = None,
    ) -> None:
        """Update runtime beacon settings and wake the loop immediately."""
        prev_enabled = self.enabled
        prev_interval = self.interval_secs

        if enabled is not None:
            self.enabled = bool(enabled)
        if interval_secs is not None:
            self.interval_secs = max(30, min(3600, int(interval_secs)))
        if beacon_on_session_end is not None:
            self.beacon_on_session_end = bool(beacon_on_session_end)
        if message is not None:
            cleaned = message.strip()
            if cleaned:
                self.message = cleaned
                self._frame = _build_id_frame(self.callsign, self.message)

        if self.event_log is not None and (
            prev_enabled != self.enabled or prev_interval != self.interval_secs
        ):
            state_str = (
                f"enabled ({self.interval_secs}s)" if self.enabled else "stopped"
            )
            self.event_log.record_beacon(
                self.callsign,
                f"config: {state_str}",
                success=True,
            )

        self._wake_event.set()

    async def run(self) -> None:
        """Transmit ID immediately on start, then every interval_secs seconds."""
        self._trigger = "startup"
        while not self._stopping:
            self._wake_event.clear()
            if self.enabled:
                await self.identify_now()
            self._trigger = "periodic"
            try:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        self._wake_event.wait(),
                        timeout=self.interval_secs,
                    )
            except asyncio.CancelledError:
                break

    async def identify_now(
        self,
        trigger: str = "",
        *,
        force: bool = False,
    ) -> bool:
        """Transmit a station ID frame immediately. Returns True if sent."""
        t = trigger or self._trigger
        if not force:
            if not self.enabled:
                log.debug("[StationID] Skipping beacon (%s) — beacons disabled", t)
                return False
            if t == "session-end" and not self.beacon_on_session_end:
                log.debug("[StationID] Skipping session-end beacon — disabled")
                return False

        with trace_operation(
            "rmsgateway.station_id.beacon",
            {"callsign": self.callsign, "trigger": t},
        ) as span:
            try:
                await self.kiss.send(self._frame)
                with self._counter_lock:
                    self.beacons_tx_total += 1
                span.set_attribute("beacon.transmitted", True)
                log.info("[StationID] Transmitted ID for %s (%s)", self.callsign, t)
                if self.event_log is not None:
                    self.event_log.record_beacon(self.callsign, t, success=True)
                return True
            except Exception as exc:
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, str(exc)))
                span.set_attribute("beacon.transmitted", False)
                log.warning("[StationID] Failed to transmit ID: %s", exc)
                if self.event_log is not None:
                    self.event_log.record_beacon(
                        self.callsign, t, success=False, error=str(exc)
                    )
                return False

    async def stop(self) -> None:
        self._stopping = True
        self._wake_event.set()
