"""What all entities of a ratgdo share."""

from __future__ import annotations

from typing import Any

from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    DOMAIN,
    KEY_DISTANCE_SENSOR,
    KEY_FIRMWARE,
    KEY_GIT_REPO,
    MANUFACTURER,
)
from .coordinator import RatgdoCoordinator


def model_from_status(status: dict[str, Any]) -> str | None:
    """Name the board as far as the status tells.

    The status has no model field. It names the firmware's repository, and
    says whether the vehicle distance sensor of the "disco" board was found.
    """
    if isinstance(model := status.get("model"), str) and model:
        return model
    repo = status.get(KEY_GIT_REPO)
    if repo == "homekit-ratgdo32":
        return "ratgdo32 disco" if status.get(KEY_DISTANCE_SENSOR) is True else "ratgdo32"
    if repo == "homekit-ratgdo":
        return "ratgdo v2.5"
    return repo if isinstance(repo, str) and repo else None


class RatgdoEntity(CoordinatorEntity[RatgdoCoordinator]):
    """One value of the ratgdo's status.

    `status_key` is the key in the status the entity shows. The entity is
    available while the device answers and that key is there; a key the
    firmware does not send only takes this one entity away.
    """

    _attr_has_entity_name = True
    status_key: str

    def __init__(self, coordinator: RatgdoCoordinator, status_key: str, unique_suffix: str) -> None:
        """Tie the entity to its status key and to the device."""
        super().__init__(coordinator)
        self.status_key = status_key
        self._attr_unique_id = f"{coordinator.mac}_{unique_suffix}"
        entry = coordinator.config_entry
        status = coordinator.data
        firmware = status.get(KEY_FIRMWARE)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.mac)},
            connections={(CONNECTION_NETWORK_MAC, coordinator.mac)},
            manufacturer=MANUFACTURER,
            model=model_from_status(status),
            name=entry.title,
            sw_version=firmware if isinstance(firmware, str) else None,
            configuration_url=coordinator.client.base_url,
        )

    @property
    def available(self) -> bool:
        """The device answers and sends this entity's key."""
        return self.coordinator.device_available and self.status_key in self.coordinator.data

    @property
    def status_value(self) -> Any:
        """The raw value of this entity's key, None when it is missing."""
        return self.coordinator.data.get(self.status_key)
