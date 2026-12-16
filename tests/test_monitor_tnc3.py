"""Unit tests for pat-testing/monitor-tnc3.py KISS stream decoder and settings parser."""

from __future__ import annotations

import importlib.util
import struct
from pathlib import Path
from types import ModuleType


def _load_monitor_module() -> ModuleType:
    script_path = Path(__file__).resolve().parent.parent / "pat-testing" / "monitor-tnc3.py"
    spec = importlib.util.spec_from_file_location("monitor_tnc3", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_mod = _load_monitor_module()


class TestKissEncodeAndStream:
    def test_encode_and_decode_roundtrip_with_escapes(self):
        payload = bytes([0x06, 0x04, _mod.FEND, _mod.FESC, 0x42])
        encoded = _mod.kiss_encode(payload)
        assert encoded[0] == _mod.FEND
        assert encoded[-1] == _mod.FEND
        assert bytes([_mod.FESC, _mod.TFEND]) in encoded
        assert bytes([_mod.FESC, _mod.TFESC]) in encoded

        stream = _mod.KissStream()
        assert stream.feed(encoded) == [payload]

    def test_back_to_back_and_partial_reads(self):
        f1 = _mod.kiss_encode(b"\x06\x04\x2a")
        f2 = _mod.kiss_encode(b"\x06\x04\x7f")
        combined = b"pre-sync-garbage" + f1 + bytes([_mod.FEND, _mod.FEND]) + f2

        stream = _mod.KissStream()
        out: list[bytes] = []
        # Feed 3 bytes at a time to exercise cross-read state persistence
        for i in range(0, len(combined), 3):
            out.extend(stream.feed(combined[i : i + 3]))

        assert out == [b"\x06\x04\x2a", b"\x06\x04\x7f"]

    def test_empty_feed_returns_empty_list(self):
        stream = _mod.KissStream()
        assert stream.feed(b"") == []


class TestParseSettings:
    def test_parses_all_mobilinkd_tnc3_fields(self):
        info: dict[str, object] = {}
        frames = [
            bytes([0x06, 123, 2, 1]),
            b"\x06\x282.0.1",
            b"\x06\x29Mobilinkd TNC3 2.1.1",
            bytes([0x06, 6]) + struct.pack(">H", 4164),
            bytes([0x06, 13]) + struct.pack(">h", -1),
            bytes([0x06, 25, 9]),
            bytes([0x06, 12]) + struct.pack(">H", 63),
            bytes([0x06, 27, 50]),
            bytes([0x06, 33, 30]),
            bytes([0x06, 36, 1]),
            bytes([0x06, 14, 0]),
            bytes([0x06, 124]) + struct.pack(">h", 0),
            bytes([0x06, 125]) + struct.pack(">h", 4),
        ]
        for frame in frames:
            _mod._parse_settings(frame, info)

        assert info == {
            "api_version": "2.1",
            "firmware": "2.0.1",
            "hardware": "Mobilinkd TNC3 2.1.1",
            "battery_mV": 4164,
            "input_gain": -1,
            "input_twist": 9,
            "tx_volume": 63,
            "tx_twist": 50,
            "tx_delay": 30,
            "tx_tail": 1,
            "squelch_dcd": 0,
            "min_input_gain": 0,
            "max_input_gain": 4,
        }

    def test_parses_legacy_1byte_input_atten_and_ignores_malformed_frames(self):
        info: dict[str, object] = {}
        _mod._parse_settings(bytes([0x06, 13, 1]), info)
        # Non-0x06 command, too-short frame, and truncated bodies must not raise
        _mod._parse_settings(b"", info)
        _mod._parse_settings(b"\x06", info)
        _mod._parse_settings(b"\x00\x0d\x01\x02", info)
        _mod._parse_settings(bytes([0x06, 6, 0x01]), info)  # truncated battery
        _mod._parse_settings(bytes([0x06, 13]), info)       # empty body

        assert info == {"input_atten": True}
