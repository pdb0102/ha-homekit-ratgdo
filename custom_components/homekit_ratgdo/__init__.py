"""HomeKit ratgdo: a garage door opener controller, through its own web page.

For a ratgdo that runs the HomeKit firmware (ratgdo/homekit-ratgdo32) and
stays paired to Apple Home. Home Assistant reads and controls the same device
over the firmware's local web interface, as a second path beside HomeKit.

Checked against firmware 3.4.4 (source tag v3.4.4). See api.py for exactly
what is sent to the device, and coordinator.py for how its state is followed.
"""

from __future__ import annotations

from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import const
from .api import RatgdoAuthError, RatgdoClient, RatgdoError
from .const import (
    DEFAULT_PORT,
    DOMAIN,
    KEY_MAC,
    KEY_PASSWORD_REQUIRED,
    LOGGER,
    PLATFORMS,
)
from .coordinator import RatgdoConfigEntry, RatgdoCoordinator, request_lock


async def async_setup_entry(hass: HomeAssistant, entry: RatgdoConfigEntry) -> bool:
    """Set up one ratgdo."""
    host = entry.data[CONF_HOST]
    port = entry.data.get(CONF_PORT, DEFAULT_PORT)
    client = RatgdoClient(
        async_get_clientsession(hass),
        host,
        port,
        entry.data.get(CONF_USERNAME),
        entry.data.get(CONF_PASSWORD),
        request_timeout=const.REQUEST_TIMEOUT,
        lock=request_lock(hass, host, port),
    )
    if (mac := entry.unique_id) is None:
        raise ConfigEntryError("This entry has no MAC address; remove it and add the ratgdo again")
    coordinator = RatgdoCoordinator(hass, entry, client, mac)
    # Raises ConfigEntryNotReady when the device does not answer; Home
    # Assistant then tries again by itself.
    await coordinator.async_config_entry_first_refresh()

    answered_mac = coordinator.data.get(KEY_MAC)
    if isinstance(answered_mac, str) and dr.format_mac(answered_mac) != mac:
        # Another device answers at this address. Do not send it door commands.
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="wrong_device",
            translation_placeholders={"host": host},
        )

    if coordinator.data.get(KEY_PASSWORD_REQUIRED) is True and client.has_credentials:
        # The state needs no login, commands do. Find out now whether the
        # stored login still works, not when the door has to move.
        try:
            await client.check_login()
        except RatgdoAuthError:
            entry.async_start_reauth(hass)
        except RatgdoError as err:
            LOGGER.debug("Could not check the login of %s: %s", mac, err)

    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.async_start()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: RatgdoConfigEntry) -> bool:
    """Unload one ratgdo: remove the entities, close the event stream."""
    if unloaded := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        await entry.runtime_data.async_shutdown()
    return unloaded
