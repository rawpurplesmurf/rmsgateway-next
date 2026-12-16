"""Tests for frame_log.py — rolling AX.25 frame buffer."""

from __future__ import annotations

from rmsgateway.ax25.session import _encode_addr
from rmsgateway.frame_log import FRAME_LOG_MAX, FrameLog, _decode_frame_type


def _make_raw_frame(
    dest: str = "K7NGS",
    src: str = "W1AW",
    ctrl: int = 0x2F,  # SABM
    info: bytes = b"",
) -> bytes:
    dest_f = _encode_addr(dest, ssid=0, last=False)
    src_f = _encode_addr(src, ssid=0, last=True)
    return dest_f + src_f + bytes([ctrl]) + info


class TestDecodeFrameType:
    def test_i_frame(self):
        assert _decode_frame_type(0x00, "I") == "I"

    def test_rr(self):
        assert _decode_frame_type(0x01, "S") == "RR"

    def test_rnr(self):
        assert _decode_frame_type(0x05, "S") == "RNR"

    def test_rej(self):
        assert _decode_frame_type(0x09, "S") == "REJ"

    def test_sabm(self):
        assert _decode_frame_type(0x2F, "U") == "SABM"

    def test_ua(self):
        assert _decode_frame_type(0x63, "U") == "UA"

    def test_disc(self):
        assert _decode_frame_type(0x43, "U") == "DISC"

    def test_dm(self):
        assert _decode_frame_type(0x0F, "U") == "DM"

    def test_ui(self):
        assert _decode_frame_type(0x03, "U") == "UI"

    def test_unknown_u_frame(self):
        label = _decode_frame_type(0xFF, "U")
        assert "U/" in label or label.startswith("U")


class TestFrameLog:
    def test_empty_on_init(self):
        fl = FrameLog()
        assert len(fl) == 0

    def test_record_valid_frame(self):
        fl = FrameLog()
        fl.record(0, _make_raw_frame())
        assert len(fl) == 1

    def test_record_invalid_frame_silently_logged(self):
        fl = FrameLog()
        fl.record(0, b"\x00\x01")  # too short to parse
        assert len(fl) == 1  # still stored as "?" entry

    def test_record_never_raises(self):
        fl = FrameLog()
        fl.record(0, b"")  # empty
        fl.record(0, b"\xff" * 100)  # garbage
        assert len(fl) >= 0  # no exception

    def test_to_list_newest_first(self):
        fl = FrameLog()
        fl.record(0, _make_raw_frame(src="W1AW"))
        fl.record(0, _make_raw_frame(src="K1ABC"))
        frames = fl.to_list()
        assert frames[0]["src"] == "K1ABC"  # newest first

    def test_to_list_respects_limit(self):
        fl = FrameLog()
        for _ in range(20):
            fl.record(0, _make_raw_frame())
        assert len(fl.to_list(limit=5)) == 5

    def test_to_list_fields_present(self):
        fl = FrameLog()
        fl.record(0, _make_raw_frame())
        entry = fl.to_list()[0]
        assert "ts" in entry
        assert "time" in entry
        assert "src" in entry
        assert "dest" in entry
        assert "frame_type" in entry
        assert "length" in entry
        assert "info_hex" in entry

    def test_frame_type_decoded(self):
        fl = FrameLog()
        fl.record(0, _make_raw_frame(ctrl=0x2F))  # SABM
        entry = fl.to_list()[0]
        assert entry["frame_type"] == "SABM"

    def test_source_callsign_captured(self):
        fl = FrameLog()
        fl.record(0, _make_raw_frame(src="W1AW"))
        entry = fl.to_list()[0]
        assert entry["src"] == "W1AW"

    def test_info_hex_captured(self):
        fl = FrameLog()
        fl.record(0, _make_raw_frame(ctrl=0x00, info=b"\xf0\xAB\xCD"))
        entry = fl.to_list()[0]
        assert "ab" in entry["info_hex"] and "cd" in entry["info_hex"]

    def test_no_info_gives_empty_hex(self):
        fl = FrameLog()
        fl.record(0, _make_raw_frame(ctrl=0x2F, info=b""))  # SABM has no info
        entry = fl.to_list()[0]
        assert entry["info_hex"] == ""

    def test_rolling_window_caps_at_maxlen(self):
        fl = FrameLog(maxlen=5)
        for _ in range(10):
            fl.record(0, _make_raw_frame())
        assert len(fl) == 5

    def test_default_maxlen(self):
        assert FRAME_LOG_MAX == 200

    def test_length_field(self):
        raw = _make_raw_frame()
        fl = FrameLog()
        fl.record(0, raw)
        entry = fl.to_list()[0]
        assert entry["length"] == len(raw)

    def test_time_string_format(self):
        fl = FrameLog()
        fl.record(0, _make_raw_frame())
        entry = fl.to_list()[0]
        parts = entry["time"].split(":")
        assert len(parts) == 3

    def test_ssid_appended_when_nonzero(self):
        from rmsgateway.ax25.session import _encode_addr
        dest_f = _encode_addr("K7NGS", ssid=5, last=False)
        src_f = _encode_addr("W1AW", ssid=3, last=True)
        raw = dest_f + src_f + bytes([0x00])  # I frame
        fl = FrameLog()
        fl.record(0, raw)
        entry = fl.to_list()[0]
        assert "-5" in entry["dest"]
        assert "-3" in entry["src"]

    def test_empty_frame_log_is_truthy(self):
        """FrameLog must be truthy even when empty (guards use `if self.frame_log`)."""
        fl = FrameLog()
        assert len(fl) == 0       # IS empty
        assert bool(fl) is True   # but must be truthy
        assert fl                 # pythonic guard must pass

    def test_record_logs_debug_when_parse_raises(self, caplog):
        """Unexpected errors in FrameLog._parse are logged at DEBUG without raising."""
        import logging
        from unittest.mock import patch

        fl = FrameLog()
        with (
            caplog.at_level(logging.DEBUG, logger="rmsgateway.frame_log"),
            patch.object(FrameLog, "_parse", side_effect=RuntimeError("boom")),
        ):
            fl.record(0, b"\x01\x02\x03")
        assert len(fl) == 0
        assert "Failed to record frame" in caplog.text
