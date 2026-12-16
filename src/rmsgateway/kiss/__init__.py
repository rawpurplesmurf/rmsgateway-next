"""KISS protocol framing — encode and decode KISS frames."""

from __future__ import annotations

# KISS special bytes
FEND = 0xC0   # Frame End — marks start/end of each frame
FESC = 0xDB   # Frame Escape
TFEND = 0xDC  # Transposed FEND (follows FESC)
TFESC = 0xDD  # Transposed FESC (follows FESC)

# KISS command bytes (low nibble of the command byte)
CMD_DATA = 0x00        # Data frame for port 0
CMD_TX_DELAY = 0x01
CMD_PERSISTENCE = 0x02
CMD_SLOT_TIME = 0x03
CMD_TX_TAIL = 0x04
CMD_FULL_DUPLEX = 0x05
CMD_SET_HARDWARE = 0x06
CMD_RETURN = 0xFF      # Exit KISS mode


def encode(data: bytes, port: int = 0, command: int = CMD_DATA) -> bytes:
    """
    Encode raw AX.25 frame bytes into a KISS frame.

    KISS frame structure:
        FEND | CMD | <escaped data> | FEND

    Args:
        data:    The raw bytes to encapsulate (typically an AX.25 frame).
        port:    TNC port number (0–15). Combined with command into one byte.
        command: KISS command nibble (default 0x00 = data frame).

    Returns:
        Bytes ready to write to the KISS TCP stream.
    """
    cmd_byte = ((port & 0x0F) << 4) | (command & 0x0F)
    escaped = bytearray()
    for byte in data:
        if byte == FEND:
            escaped.extend([FESC, TFEND])
        elif byte == FESC:
            escaped.extend([FESC, TFESC])
        else:
            escaped.append(byte)
    return bytes([FEND, cmd_byte]) + bytes(escaped) + bytes([FEND])


def decode(stream: bytes) -> list[tuple[int, int, bytes]]:
    """
    Decode one or more KISS frames from a raw byte buffer.

    Handles partial frames at the start/end (they are silently discarded —
    the caller is responsible for buffering the TCP stream correctly).

    Returns:
        List of (port, command, data) tuples for each complete frame found.
    """
    frames: list[tuple[int, int, bytes]] = []
    # Split on FEND; valid frames are between two FENDs
    segments = stream.split(bytes([FEND]))
    for segment in segments:
        if len(segment) < 1:
            continue  # Empty segment (adjacent FENDs are normal)
        cmd_byte = segment[0]
        port = (cmd_byte >> 4) & 0x0F
        command = cmd_byte & 0x0F
        payload = _unescape(segment[1:])
        frames.append((port, command, payload))
    return frames


def _unescape(data: bytes) -> bytes:
    """Remove KISS escaping from a raw (command-stripped) payload."""
    result = bytearray()
    i = 0
    while i < len(data):
        b = data[i]
        if b == FESC and i + 1 < len(data):
            nxt = data[i + 1]
            if nxt == TFEND:
                result.append(FEND)
            elif nxt == TFESC:
                result.append(FESC)
            else:
                result.append(nxt)  # Malformed — pass through
            i += 2
        else:
            result.append(b)
            i += 1
    return bytes(result)
