"""Tests for AX.25 frame parsing."""

from rmsgateway.ax25.session import (
    _DISC,
    _SABM,
    _UA,
    _callsign_str,
    _decode_addr,
    _encode_addr,
    _parse_frame,
)


def test_encode_decode_addr_roundtrip():
    """Encoding then decoding an address is idempotent."""
    encoded = _encode_addr("W1AW", ssid=3, last=True)
    call, ssid, is_last, offset = _decode_addr(encoded, 0)
    assert call == "W1AW"
    assert ssid == 3
    assert is_last is True
    assert offset == 7


def test_encode_addr_pads_short_callsign():
    """Short callsigns are padded to 6 characters."""
    encoded = _encode_addr("KD9", ssid=0)
    assert len(encoded) == 7


def test_callsign_str_no_ssid():
    assert _callsign_str("W1AW", 0) == "W1AW"


def test_callsign_str_with_ssid():
    assert _callsign_str("W1AW", 5) == "W1AW-5"


def _build_test_frame(dest: str, src: str, ctrl: int, info: bytes = b"") -> bytes:
    """Build a minimal raw AX.25 frame for testing."""
    dest_field = _encode_addr(dest, ssid=0, last=False)
    src_field = _encode_addr(src, ssid=0, last=True)
    return dest_field + src_field + bytes([ctrl]) + info


def test_parse_sabm_frame():
    raw = _build_test_frame("N0CALL", "W1AW", _SABM)
    frame = _parse_frame(raw)
    assert frame is not None
    assert frame["dest"] == "N0CALL"
    assert frame["src"] == "W1AW"
    assert frame["ctrl"] == _SABM
    assert frame["frame_type"] == "U"


def test_parse_ua_frame():
    raw = _build_test_frame("W1AW", "N0CALL", _UA)
    frame = _parse_frame(raw)
    assert frame is not None
    assert frame["frame_type"] == "U"


def test_parse_i_frame():
    """I-frames have bit 0 = 0 in the control byte."""
    i_ctrl = 0x00  # NS=0, NR=0, P=0
    raw = _build_test_frame("N0CALL", "W1AW", i_ctrl, info=b"\xf0Hello")
    frame = _parse_frame(raw)
    assert frame is not None
    assert frame["frame_type"] == "I"
    assert frame["info"] == b"Hello"


def test_parse_too_short_returns_none():
    assert _parse_frame(b"\x00\x01\x02") is None


def test_parse_disc_frame():
    raw = _build_test_frame("N0CALL", "W1AW", _DISC)
    frame = _parse_frame(raw)
    assert frame is not None
    assert frame["ctrl"] == _DISC
