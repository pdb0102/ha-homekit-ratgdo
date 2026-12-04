"""Vehicle status and distance; Wi-Fi signal and door durations for diagnosis."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import re
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfLength,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import (
    KEY_CLOSE_DURATION,
    KEY_OPEN_DURATION,
    KEY_VEHICLE_DISTANCE,
    KEY_VEHICLE_STATUS,
    KEY_WIFI_RSSI,
    VEHICLE_STATES,
)
from .coordinator import RatgdoConfigEntry, RatgdoCoordinator
from .entity import RatgdoEntity

PARALLEL_UPDATES = 0

_LEADING_NUMBER = re.compile(r"\s*(-?\d+)")


def _number(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _vehicle_status(value: Any) -> str | None:
    """One of the firmware's four words, in lower case; anything else is unknown."""
    if isinstance(value, str) and value in VEHICLE_STATES:
        return value.lower()
    return None


def _rssi(value: Any) -> int | None:
    """The firmware sends text like "-50 dBm, Channel 6"; take the number."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str) and (match := _LEADING_NUMBER.match(value)):
        return int(match.group(1))
    return None


@dataclass(frozen=True, kw_only=True)
class RatgdoSensorDescription(SensorEntityDescription):
    """A sensor and how to read it from the status."""

    status_key: str
    value_fn: Callable[[Any], str | int | float | None] = _number


SENSORS: tuple[RatgdoSensorDescription, ...] = (
    RatgdoSensorDescription(
        key="vehicle_status",
        translation_key="vehicle_status",
        status_key=KEY_VEHICLE_STATUS,
        device_class=SensorDeviceClass.ENUM,
        options=[state.lower() for state in VEHICLE_STATES],
        value_fn=_vehicle_status,
    ),
    RatgdoSensorDescription(
        key="vehicle_distance",
        translation_key="vehicle_distance",
        status_key=KEY_VEHICLE_DISTANCE,
        device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement=UnitOfLength.CENTIMETERS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
    ),
    RatgdoSensorDescription(
        key="wifi_signal",
        translation_key="wifi_signal",
        status_key=KEY_WIFI_RSSI,
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=_rssi,
    ),
    # openDuration / closeDuration: the firmware's figure for how long the
    # door takes, in whole seconds. It is the median of the last runs it timed
    # (up to six), updated after every full run.
    RatgdoSensorDescription(
        key="open_duration",
        translation_key="open_duration",
        status_key=KEY_OPEN_DURATION,
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    RatgdoSensorDescription(
        key="close_duration",
        translation_key="close_duration",
        status_key=KEY_CLOSE_DURATION,
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RatgdoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the sensors."""
    async_add_entities(RatgdoSensor(entry.runtime_data, description) for description in SENSORS)


class RatgdoSensor(RatgdoEntity, SensorEntity):
    """One value of the status."""

    entity_description: RatgdoSensorDescription

    def __init__(
        self, coordinator: RatgdoCoordinator, description: RatgdoSensorDescription
    ) -> None:
        """Set up the sensor."""
        super().__init__(coordinator, description.status_key, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> str | int | float | None:
        """The value, None when the firmware sent something unexpected."""
        return self.entity_description.value_fn(self.status_value)
