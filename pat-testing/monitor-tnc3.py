#!/usr/bin/env python3
"""Live Mobilinkd TNC3 RX Audio Input Meter & Gain Calibration CLI.

Speaks Mobilinkd's KISS Extended Hardware Command (0x06) protocol directly over
``/dev/rfcomm0`` using the Python standard library only — no phone companion app
or Bluetooth disconnect required.
"""

from __future__ import annotations

import argparse
import contextlib
import math
import os
import select
import struct
import sys
import termios
import time
import tty

FEND = 0xC0
FESC = 0xDB
TFEND = 0xDC
TFESC = 0xDD

_CMD_PTT_OFF = b"\x06\x0a"
_CMD_GET_ALL = b"\x06\x7f"
_CMD_STREAM_VOLUME = b"\x06\x05"
_CMD_AUTO_ADJUST = b"\x06\x2b"
_CMD_SAVE_EEPROM = b"\x06\x2a"


def kiss_encode(payload: bytes) -> bytes:
    """Wrap *payload* in FEND delimiters with KISS FESC byte stuffing."""
    out = bytearray([FEND])
    for b in payload:
        if b == FEND:
            out.extend((FESC, TFEND))
        elif b == FESC:
            out.extend((FESC, TFESC))
        else:
            out.append(b)
    out.append(FEND)
    return bytes(out)


class KissStream:
    """Incremental KISS frame decoder."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._in_frame = False
        self._esc = False

    def feed(self, data: bytes) -> list[bytes]:
        frames: list[bytes] = []
        for b in data:
            if b == FEND:
                if self._in_frame and self._buf:
                    frames.append(bytes(self._buf))
                self._buf.clear()
                self._in_frame = True
                self._esc = False
                continue
            if not self._in_frame:
                continue
            if self._esc:
                if b == TFEND:
                    self._buf.append(FEND)
                elif b == TFESC:
                    self._buf.append(FESC)
                self._esc = False
            elif b == FESC:
                self._esc = True
            else:
                self._buf.append(b)
        return frames


def _parse_settings(frame: bytes, info: dict[str, object]) -> None:
    if len(frame) < 2 or frame[0] != 0x06:
        return
    sub, body = frame[1], frame[2:]
    if sub == 123 and len(body) >= 2:
        info["api_version"] = f"{body[0]}.{body[1]}"
    elif sub == 40:
        info["firmware"] = body.decode("ascii", errors="replace")
    elif sub == 41:
        info["hardware"] = body.decode("ascii", errors="replace")
    elif sub == 6 and len(body) >= 2:
        info["battery_mV"] = (body[0] << 8) | body[1]
    elif sub == 13 and len(body) >= 2:
        info["input_gain"] = struct.unpack(">h", body[:2])[0]
    elif sub == 13 and len(body) == 1:
        info["input_atten"] = bool(body[0])
    elif sub == 25 and len(body) >= 1:
        info["input_twist"] = body[0]
    elif sub == 12 and len(body) >= 2:
        info["tx_volume"] = (body[0] << 8) | body[1]
    elif sub == 27 and len(body) >= 1:
        info["tx_twist"] = body[0]
    elif sub == 33 and len(body) >= 1:
        info["tx_delay"] = body[0]
    elif sub == 36 and len(body) >= 1:
        info["tx_tail"] = body[0]
    elif sub == 14 and len(body) >= 1:
        info["squelch_dcd"] = body[0]
    elif sub == 124 and len(body) >= 2:
        info["min_input_gain"] = struct.unpack(">h", body[:2])[0]
    elif sub == 125 and len(body) >= 2:
        info["max_input_gain"] = struct.unpack(">h", body[:2])[0]


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Mobilinkd TNC3 live RX audio input meter & gain calibration CLI"
    )
    parser.add_argument("--device", default="/dev/rfcomm0", help="Serial KISS device path")
    parser.add_argument(
        "--duration",
        type=float,
        default=0.0,
        help="Stop streaming after N seconds (0 = until Ctrl-C)",
    )
    parser.add_argument(
        "--set-input-gain",
        type=int,
        default=None,
        help="Set TNC3 input_gain (range 0..4 on TNC3 2.1.1)",
    )
    parser.add_argument(
        "--auto-adjust",
        action="store_true",
        help="Run TNC3 built-in auto input gain/twist calibration (keep SQL=0 open squelch)",
    )
    parser.add_argument(
        "--save",
        action="store_true",
        help="Persist settings to TNC3 EEPROM",
    )
    args = parser.parse_args()

    fd = os.open(args.device, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        tty.setraw(fd)
        attrs = termios.tcgetattr(fd)
        attrs[4] = termios.B38400
        attrs[5] = termios.B38400
        termios.tcsetattr(fd, termios.TCSANOW, attrs)

        # Stop any prior stream and allow Bluetooth RFCOMM to settle
        os.write(fd, kiss_encode(_CMD_PTT_OFF))
        time.sleep(0.8)

        if args.set_input_gain is not None:
            os.write(fd, kiss_encode(struct.pack(">BBh", 6, 0x02, args.set_input_gain)))
            time.sleep(0.3)
            print(f"Set TNC3 input_gain = {args.set_input_gain}")

        if args.auto_adjust:
            print("Running TNC3 auto input gain/twist calibration (SQL=0 open squelch)...")
            os.write(fd, kiss_encode(_CMD_AUTO_ADJUST))
            time.sleep(2.0)

        if args.save:
            os.write(fd, kiss_encode(_CMD_SAVE_EEPROM))
            time.sleep(0.4)
            print("Saved settings to TNC3 EEPROM.")

        os.write(fd, kiss_encode(_CMD_GET_ALL))

        decoder = KissStream()
        info: dict[str, object] = {}
        deadline = time.monotonic() + 1.2
        while time.monotonic() < deadline:
            r, _, _ = select.select([fd], [], [], 0.1)
            if not r:
                continue
            try:
                chunk = os.read(fd, 4096)
            except OSError as exc:
                print(f"\nSerial read error during settings query: {exc}", file=sys.stderr)
                return
            if not chunk:
                print("\nSerial device closed during settings query.", file=sys.stderr)
                return
            for frame in decoder.feed(chunk):
                _parse_settings(frame, info)

        print("Mobilinkd TNC Settings:")
        for key, val in sorted(info.items()):
            print(f"  {key:16s}: {val}")
        print()
        print("Streaming live RX audio input level (Ctrl-C to stop)...")
        print("Target: open squelch ~80-86% (raw ~80-130); live packet ~60-80% (raw ~30-150)\n")

        os.write(fd, kiss_encode(_CMD_STREAM_VOLUME))

        peak_raw = 0
        start = time.monotonic()
        while True:
            if args.duration > 0 and (time.monotonic() - start) >= args.duration:
                break
            r, _, _ = select.select([fd], [], [], 0.2)
            if not r:
                continue
            try:
                chunk = os.read(fd, 4096)
            except OSError as exc:
                print(f"\nSerial device disconnected: {exc}", file=sys.stderr)
                break
            if not chunk:
                print("\nSerial device closed (EOF).", file=sys.stderr)
                break
            for frame in decoder.feed(chunk):
                if len(frame) >= 3 and frame[0] == 0x06 and frame[1] == 0x04:
                    raw = frame[2]
                    peak_raw = max(peak_raw, raw)
                    log_pct = (math.log2(max(raw, 1)) / 8.0) * 100.0
                    bars = int(round(log_pct / 4.0))
                    bar_str = "#" * bars + "-" * (25 - bars)
                    if raw >= 245:
                        tag = "CLIP!"
                    elif log_pct >= 55:
                        tag = "GOOD "
                    elif log_pct >= 30:
                        tag = "LOW  "
                    else:
                        tag = "QUIET"
                    line = (
                        f"\rRX [{bar_str}] {log_pct:5.1f}% "
                        f"raw={raw:3d} pk={peak_raw:3d} {tag}\x1b[K"
                    )
                    sys.stdout.write(line)
                    sys.stdout.flush()
    except KeyboardInterrupt:
        pass
    finally:
        with contextlib.suppress(OSError):
            os.write(fd, kiss_encode(_CMD_PTT_OFF))
            time.sleep(0.1)
        os.close(fd)
        print("\nStopped stream cleanly.")


if __name__ == "__main__":
    main()
