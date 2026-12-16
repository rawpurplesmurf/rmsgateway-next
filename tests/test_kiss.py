"""Tests for KISS frame encode/decode round-trips."""

from rmsgateway.kiss import CMD_DATA, FEND, FESC, TFEND, TFESC, decode, encode


def test_encode_basic():
    """Simple frame with no special bytes encodes correctly."""
    data = b"\x82\x86\x66\x86\x98\x9c\xe0"  # sample AX.25 address bytes
    frame = encode(data)
    assert frame[0] == FEND
    assert frame[-1] == FEND
    assert frame[1] == CMD_DATA  # port 0, command 0


def test_encode_escapes_fend():
    """A FEND byte in the payload is escaped as FESC TFEND."""
    data = bytes([FEND])
    frame = encode(data)
    payload = frame[2:-1]  # strip leading FEND+CMD and trailing FEND
    assert payload == bytes([FESC, TFEND])


def test_encode_escapes_fesc():
    """A FESC byte in the payload is escaped as FESC TFESC."""
    data = bytes([FESC])
    frame = encode(data)
    payload = frame[2:-1]
    assert payload == bytes([FESC, TFESC])


def test_roundtrip_arbitrary():
    """Encode then decode returns the original data."""
    data = bytes(range(256))
    frame = encode(data)
    decoded = decode(frame)
    assert len(decoded) == 1
    port, command, payload = decoded[0]
    assert port == 0
    assert command == CMD_DATA
    assert payload == data


def test_roundtrip_multiple_frames():
    """Multiple frames concatenated decode to multiple results."""
    a = b"hello"
    b_ = b"world"
    stream = encode(a) + encode(b_)
    frames = decode(stream)
    payloads = [f[2] for f in frames]
    assert a in payloads
    assert b_ in payloads


def test_port_encoding():
    """Port number is correctly packed into the command byte."""
    data = b"\x01\x02"
    frame = encode(data, port=3)
    cmd_byte = frame[1]
    port = (cmd_byte >> 4) & 0x0F
    assert port == 3
