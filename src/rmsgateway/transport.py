"""
Transport-agnostic RF session protocol shared by AX.25 (Direwolf KISS),
ProjectUltra (`ultra_tnc`), Rhizomatica Mercury (`mercuryv2`), and ARDOP
(`ardopcf`) transports.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Protocol, runtime_checkable


@runtime_checkable
class RFSession(Protocol):
    """Contract for a connected RF session bridged by ProxySession to Winlink CMS."""

    closed: asyncio.Event

    @property
    def remote(self) -> str:
        """Full remote station callsign including optional SSID (e.g. 'W1AW-1')."""
        ...

    @property
    def remote_call(self) -> str:
        """Base remote station callsign without SSID for CMS Telnet login."""
        ...

    @property
    def our(self) -> str:
        """Local gateway callsign that accepted this connection."""
        ...

    @property
    def transport_name(self) -> str:
        """Short identifier for this transport ('ax25', 'projectultra', 'mercury', 'ardop')."""
        ...

    @property
    def coalesce_bytes(self) -> int:
        """Maximum bytes ProxySession should coalesce before forwarding CMS -> RF."""
        ...

    @property
    def drain_timeout_secs(self) -> float:
        """Maximum seconds to wait for outbound RF TX acknowledgement on clean EOF."""
        ...

    @property
    def peer_disc_wait_secs(self) -> float:
        """Seconds to wait for peer-initiated disconnect after draining final bytes."""
        ...

    async def send(self, data: bytes) -> None:
        """Send raw payload bytes toward the RF peer."""
        ...

    async def drain(self, timeout: float = 15.0) -> bool:
        """Wait until all queued outbound bytes are acknowledged over RF (or closed)."""
        ...

    async def close(self, drain: bool = True, drain_timeout: float = 15.0) -> None:
        """Close the RF link cleanly (optionally draining pending outbound data)."""
        ...

    async def run(self) -> None:
        """Drive session background work until closed."""
        ...

    def __aiter__(self) -> AsyncIterator[bytes]:
        """Yield inbound payload chunks from the RF peer until closed and drained."""
        ...
