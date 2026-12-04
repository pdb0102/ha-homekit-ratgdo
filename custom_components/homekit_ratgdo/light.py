"""The opener's light."""

from __future__ import annotations

from typing import Any

from homeassistant.components.light import ColorMode, LightEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import KEY_LIGHT
from .coordinator import RatgdoConfigEntry, RatgdoCoordinator
from .entity import RatgdoEntity

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RatgdoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the light."""
    async_add_entities([RatgdoLight(entry.runtime_data)])


class RatgdoLight(RatgdoEntity, LightEntity):
    """The light on the opener: on or off."""

    _attr_translation_key = "light"
    _attr_color_mode = ColorMode.ONOFF
    _attr_supported_color_modes = {ColorMode.ONOFF}

    def __init__(self, coordinator: RatgdoCoordinator) -> None:
        """Set up the light."""
        super().__init__(coordinator, KEY_LIGHT, "light")

    @property
    def is_on(self) -> bool | None:
        """On, off, or not known."""
        value = self.status_value
        return value if isinstance(value, bool) else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Switch the light on."""
        await self.coordinator.async_command(lambda: self.coordinator.client.set_light(True))

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Switch the light off."""
        await self.coordinator.async_command(lambda: self.coordinator.client.set_light(False))
