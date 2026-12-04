"""The lock-out of the remote controls.

The opener can be told to ignore its radio remotes (the "lock" button of the
wall panel). The firmware calls the state Enabled or Disabled (of the
remotes), and Jammed or Unknown when it cannot tell.

This is a lock entity, not a switch, for three reasons. The firmware itself
models it as a lock with exactly a lock's states (ratgdo.h, LockCurrentState),
and "Jammed" has a place in a lock where a switch could only be unknown. Apple
Home shows the very same thing as a lock, so both apps agree. And a lock is
left alone by "switch everything off" actions, and voice assistants ask before
unlocking.

Locked here means: the remotes are locked out. It does not mean the door is
bolted.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.lock import LockEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import KEY_LOCK, REMOTES_DISABLED, REMOTES_ENABLED, REMOTES_JAMMED
from .coordinator import RatgdoConfigEntry, RatgdoCoordinator
from .entity import RatgdoEntity

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RatgdoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the remote lock-out."""
    async_add_entities([RatgdoRemoteLockout(entry.runtime_data)])


class RatgdoRemoteLockout(RatgdoEntity, LockEntity):
    """Locked: the remotes are disabled. Unlocked: they work."""

    _attr_translation_key = "remote_lockout"

    def __init__(self, coordinator: RatgdoCoordinator) -> None:
        """Set up the lock-out."""
        super().__init__(coordinator, KEY_LOCK, "remote_lockout")

    @property
    def is_locked(self) -> bool | None:
        """Remotes disabled, enabled, or not known."""
        value = self.status_value
        if value == REMOTES_DISABLED:
            return True
        if value == REMOTES_ENABLED:
            return False
        return None

    @property
    def is_jammed(self) -> bool:
        """The firmware reports "Jammed"."""
        return bool(self.status_value == REMOTES_JAMMED)

    async def async_lock(self, **kwargs: Any) -> None:
        """Lock the remotes out."""
        await self.coordinator.async_command(
            lambda: self.coordinator.client.set_remote_lockout(True)
        )

    async def async_unlock(self, **kwargs: Any) -> None:
        """Enable the remotes."""
        await self.coordinator.async_command(
            lambda: self.coordinator.client.set_remote_lockout(False)
        )
