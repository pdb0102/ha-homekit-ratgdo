"""Motion, obstruction, vehicle present."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import (
    KEY_MOTION,
    KEY_OBSTRUCTED,
    KEY_VEHICLE_DETECTED,
    KEY_VEHICLE_STATUS,
    VEHICLE_PRESENT_STATES,
    VEHICLE_STATES,
)
from .coordinator import RatgdoConfigEntry, RatgdoCoordinator
from .entity import RatgdoEntity

PARALLEL_UPDATES = 0


def _flag(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _vehicle_present(value: Any) -> bool | None:
    """On while the firmware's distance sensor sees a vehicle, from the status word.

    vehicle.cpp keeps a flag `vehicleDetected` and reports it to HomeKit as
    occupancy. Firmware that publishes the flag is read by it (`flag_key`);
    for older firmware the status word stands in: "Parked" and "Arriving" are
    meant to be written while the flag is set, "Away" and "Departing" while it
    is clear. Up to 3.5.6 the word can stay "Parked" after a departure that
    the flag saw (vehicle.cpp, `setArriveDepart()`), which the flag avoids.
    """
    if not isinstance(value, str) or value not in VEHICLE_STATES:
        return None
    return value in VEHICLE_PRESENT_STATES


@dataclass(frozen=True, kw_only=True)
class RatgdoBinarySensorDescription(BinarySensorEntityDescription):
    """A binary sensor and how to read it from the status."""

    status_key: str
    value_fn: Callable[[Any], bool | None] = _flag
    # A yes/no key that, when the firmware sends it, is read instead of
    # `status_key` (with `value_fn`), which then only stands in for it.
    flag_key: str | None = None


BINARY_SENSORS: tuple[RatgdoBinarySensorDescription, ...] = (
    RatgdoBinarySensorDescription(
        key="motion",
        status_key=KEY_MOTION,
        device_class=BinarySensorDeviceClass.MOTION,
    ),
    RatgdoBinarySensorDescription(
        key="obstruction",
        translation_key="obstruction",
        status_key=KEY_OBSTRUCTED,
        device_class=BinarySensorDeviceClass.PROBLEM,
    ),
    RatgdoBinarySensorDescription(
        key="vehicle_present",
        translation_key="vehicle_present",
        status_key=KEY_VEHICLE_STATUS,
        device_class=BinarySensorDeviceClass.OCCUPANCY,
        value_fn=_vehicle_present,
        flag_key=KEY_VEHICLE_DETECTED,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RatgdoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the binary sensors."""
    async_add_entities(
        RatgdoBinarySensor(entry.runtime_data, description) for description in BINARY_SENSORS
    )


class RatgdoBinarySensor(RatgdoEntity, BinarySensorEntity):
    """One yes/no value of the status."""

    entity_description: RatgdoBinarySensorDescription

    def __init__(
        self, coordinator: RatgdoCoordinator, description: RatgdoBinarySensorDescription
    ) -> None:
        """Set up the sensor."""
        super().__init__(coordinator, description.status_key, description.key)
        self.entity_description = description

    @property
    def _flag(self) -> bool | None:
        """The firmware's own yes/no, when it sends one for this sensor."""
        key = self.entity_description.flag_key
        value = self.coordinator.data.get(key) if key is not None else None
        return value if isinstance(value, bool) else None

    @property
    def available(self) -> bool:
        """The device answers and sends the flag or the stand-in key."""
        return super().available or (self.coordinator.device_available and self._flag is not None)

    @property
    def is_on(self) -> bool | None:
        """On, off, or not known: the flag where there is one, else the stand-in."""
        flag = self._flag
        if flag is not None:
            return flag
        return self.entity_description.value_fn(self.status_value)
