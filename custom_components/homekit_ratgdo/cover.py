"""The garage door."""

from __future__ import annotations

from typing import Any

from homeassistant.components.cover import CoverDeviceClass, CoverEntity, CoverEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import (
    DOOR_CLOSED,
    DOOR_CLOSING,
    DOOR_OPEN,
    DOOR_OPENING,
    DOOR_STATES,
    DOOR_STOPPED,
    DOOR_UNKNOWN,
    KEY_DOOR,
    KEY_TTC_ACTIVE,
)
from .coordinator import RatgdoConfigEntry, RatgdoCoordinator
from .entity import RatgdoEntity

# Commands go to the device one at a time (see api.RatgdoClient).
PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RatgdoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the door."""
    async_add_entities([RatgdoCover(entry.runtime_data)])


class RatgdoCover(RatgdoEntity, CoverEntity):
    """The door, in the firmware's own six states.

    Open and close always; stop only on firmware 3.4.5 or later, which takes
    "garageDoorState=2" as stop and ignores it while the door is not moving,
    judged on its own state. Older firmware has no stop on its web interface
    (it stops a moving door when told to go the other way, and "2" closes):
    a stop built on that here could turn into a full open or close when the
    state here is a moment old, so there it is not offered. The features are
    read from the latest status, so they follow a firmware update.
    """

    _attr_name = None  # the door is the device: it carries the device's name
    _attr_device_class = CoverDeviceClass.GARAGE

    def __init__(self, coordinator: RatgdoCoordinator) -> None:
        """Set up the door."""
        super().__init__(coordinator, KEY_DOOR, "door")

    @property
    def supported_features(self) -> CoverEntityFeature:
        """Open and close, and stop where the firmware has it."""
        features = CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE
        if self.coordinator.can_stop:
            features |= CoverEntityFeature.STOP
        return features

    @property
    def _door(self) -> str:
        value = self.status_value
        return value if isinstance(value, str) and value in DOOR_STATES else DOOR_UNKNOWN

    @property
    def is_closed(self) -> bool | None:
        """Closed, not closed, or not known."""
        door = self._door
        if door == DOOR_CLOSED:
            return True
        if door in (DOOR_OPEN, DOOR_OPENING, DOOR_CLOSING, DOOR_STOPPED):
            return False
        return None

    @property
    def is_opening(self) -> bool:
        """The door is moving up."""
        return self._door == DOOR_OPENING

    @property
    def is_closing(self) -> bool:
        """The door is moving down, or the firmware counts down to closing it.

        With a time-to-close delay set on the device, a close request first
        beeps and flashes for that long; the device's own page shows
        "Closing" during the countdown, and so does this.
        """
        door = self._door
        if door == DOOR_CLOSING:
            return True
        countdown = self.coordinator.data.get(KEY_TTC_ACTIVE)
        return (
            door in (DOOR_OPEN, DOOR_STOPPED)
            and isinstance(countdown, int)
            and not isinstance(countdown, bool)
            and countdown > 0
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The firmware's own word for the door.

        Home Assistant has no "stopped" state for a cover: a door stopped
        half-way shows as open. This attribute keeps the difference.
        """
        return {"door_state": self._door.lower()}

    async def async_open_cover(self, **kwargs: Any) -> None:
        """Open the door."""
        await self.coordinator.async_command(self.coordinator.client.open_door)

    async def async_close_cover(self, **kwargs: Any) -> None:
        """Close the door."""
        await self.coordinator.async_command(self.coordinator.client.close_door)

    async def async_stop_cover(self, **kwargs: Any) -> None:
        """Stop the door. The client sends nothing unless the firmware takes it."""
        firmware = self.coordinator.firmware
        await self.coordinator.async_command(lambda: self.coordinator.client.stop_door(firmware))
