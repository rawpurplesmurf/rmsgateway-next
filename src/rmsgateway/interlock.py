"""
Shared-rig interlock coordinator for multi-transport stations sharing one transceiver.

When two or more transports (e.g. Mercury and ARDOP on the same HF radio) are
assigned the same non-empty ``rig_group`` name, ``SharedRigInterlock`` coordinates:

  - Active RF session ownership (so sibling transports suppress idle RF beacons
    while another transport on the same rig is connected or transmitting)
  - Optional PTT tracking across transports in the same group
  - Per-group ``asyncio.Lock`` serialization (``tx_lock``) so sibling transports
    never race to key the same transceiver simultaneously

All methods run on the gateway's single ``asyncio`` event loop without blocking OS
locks; when ``rig_group`` is empty (the default), all checks are zero-overhead no-ops.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any


@dataclass
class _GroupState:
    active_session_owner: str | None = None
    ptt_owners: set[str] = field(default_factory=set)
    tx_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class SharedRigInterlock:
    """Asyncio-native interlock keyed by optional ``rig_group`` string."""

    def __init__(self) -> None:
        self._groups: dict[str, _GroupState] = {}
        self._noop_lock = asyncio.Lock()

    @staticmethod
    def _norm(rig_group: str) -> str:
        return rig_group.strip().lower()

    def tx_lock(self, rig_group: str) -> asyncio.Lock:
        """Return the per-group ``asyncio.Lock`` for serializing RF beacon/TX transitions."""
        key = self._norm(rig_group)
        if not key:
            return self._noop_lock
        return self._groups.setdefault(key, _GroupState()).tx_lock

    def acquire_session(self, rig_group: str, transport: str) -> bool:
        """Claim active session ownership for *transport* in *rig_group*.

        Returns True if acquired (or already owned, or *rig_group* is empty),
        False if a different transport currently owns an active session in the group.
        """
        key = self._norm(rig_group)
        if not key:
            return True
        state = self._groups.setdefault(key, _GroupState())
        if state.active_session_owner in (None, transport):
            state.active_session_owner = transport
            return True
        return False

    def release_session(self, rig_group: str, transport: str) -> None:
        """Release active session ownership if currently held by *transport*."""
        key = self._norm(rig_group)
        if not key:
            return
        state = self._groups.get(key)
        if state is not None and state.active_session_owner == transport:
            state.active_session_owner = None

    def set_ptt(self, rig_group: str, transport: str, active: bool) -> None:
        """Update PTT state for *transport* in *rig_group*."""
        key = self._norm(rig_group)
        if not key:
            return
        state = self._groups.setdefault(key, _GroupState())
        if active:
            state.ptt_owners.add(transport)
        else:
            state.ptt_owners.discard(transport)

    def is_rig_busy(self, rig_group: str, *, exclude_transport: str | None = None) -> bool:
        """Return True if another transport in *rig_group* holds a session or PTT."""
        key = self._norm(rig_group)
        if not key:
            return False
        state = self._groups.get(key)
        if state is None:
            return False
        if (
            state.active_session_owner is not None
            and state.active_session_owner != exclude_transport
        ):
            return True
        return any(owner != exclude_transport for owner in state.ptt_owners)

    def has_active_session(
        self, rig_group: str, *, exclude_transport: str | None = None
    ) -> bool:
        """Return True if a session is active in *rig_group* (excluding *exclude_transport*)."""
        key = self._norm(rig_group)
        if not key:
            return False
        state = self._groups.get(key)
        if state is None or state.active_session_owner is None:
            return False
        return state.active_session_owner != exclude_transport

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """Return a JSON-serializable snapshot of all tracked rig groups."""
        return {
            name: {
                "active_session_owner": state.active_session_owner,
                "ptt_owners": sorted(state.ptt_owners),
            }
            for name, state in sorted(self._groups.items())
        }
