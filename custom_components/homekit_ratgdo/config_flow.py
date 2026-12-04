"""Adding a ratgdo to Home Assistant, and changing how it is reached.

Steps:

* user: address (and port), optionally user name and password. The status is
  read to see that a ratgdo answers; its MAC address becomes the unique id,
  its device name the title.
* login: asked for when the device says its web password is switched
  on and none was given.
* zeroconf / zeroconf_confirm: a ratgdo announced itself on the network
  (`_ratgdo._tcp`, with its MAC address in the announcement).
* reauth_confirm: a command was refused, the login has to be entered again.
* reconfigure: change address or login of a ratgdo that is already set up.

A login is checked with the firmware's `GET /auth`. While the device's web
password is switched off, that answers "Authenticated" to anybody: a user name
and password given then are stored as they are, for the day it is switched on.
"""

from __future__ import annotations

from collections.abc import Mapping
from ipaddress import ip_address
from typing import Any

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
import probatio
from yarl import URL

from . import const
from .api import (
    RatgdoAuthError,
    RatgdoClient,
    RatgdoConnectionError,
    RatgdoError,
)
from .const import (
    DEFAULT_PORT,
    DOMAIN,
    KEY_DEVICE_NAME,
    KEY_DOOR,
    KEY_GIT_REPO,
    KEY_MAC,
    KEY_PASSWORD_REQUIRED,
    KEY_USER_NAME,
    LOGGER,
)
from .coordinator import request_lock

DEFAULT_USERNAME = "admin"
_PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def split_address(text: str, port: int) -> tuple[str, int]:
    """Take host and port out of what the user typed.

    Accepts a name, an address, "host:port", or a pasted "http://host/...".
    A port typed into the address wins over the port field.
    """
    text = text.strip()
    url = URL(text if "://" in text else f"http://{text}")
    if not url.host:
        raise ValueError("no host")
    return url.host, url.explicit_port or port


def _is_address(host: str) -> bool:
    try:
        ip_address(host)
    except ValueError:
        return False
    return True


def _mac_of(status: Mapping[str, Any]) -> str | None:
    """The device's MAC address in Home Assistant's form, if it sent a real one."""
    mac = status.get(KEY_MAC)
    if not isinstance(mac, str):
        return None
    formatted = format_mac(mac)
    if len(formatted) != 17 or formatted == "00:00:00:00:00:00":
        return None
    return formatted


class RatgdoConfigFlow(ConfigFlow, domain=DOMAIN):
    """The dialogs of the HomeKit ratgdo integration."""

    VERSION = 1

    def __init__(self) -> None:
        """Nothing is known yet."""
        self._host = ""
        self._port = DEFAULT_PORT
        self._status: dict[str, Any] = {}
        self._name = ""

    # -- helpers ---------------------------------------------------------------
    def _client(
        self, host: str, port: int, username: str | None = None, password: str | None = None
    ) -> RatgdoClient:
        return RatgdoClient(
            async_get_clientsession(self.hass),
            host,
            port,
            username,
            password,
            request_timeout=const.REQUEST_TIMEOUT,
            lock=request_lock(self.hass, host, port),
        )

    async def _async_read_status(self, host: str, port: int) -> tuple[dict[str, Any], str | None]:
        """Read the status; returns (status, error key)."""
        try:
            status = await self._client(host, port).get_status()
        except RatgdoConnectionError:
            return {}, "cannot_connect"
        except RatgdoError:
            return {}, "not_ratgdo"
        if _mac_of(status) is None or KEY_DOOR not in status:
            return {}, "not_ratgdo"
        return status, None

    async def _async_check_login(
        self, host: str, port: int, username: str, password: str
    ) -> str | None:
        """Check a login with GET /auth; returns an error key or None."""
        try:
            await self._client(host, port, username, password).check_login()
        except RatgdoAuthError:
            return "invalid_auth"
        except RatgdoConnectionError:
            return "cannot_connect"
        except RatgdoError as err:
            LOGGER.debug("Unexpected answer to the login check: %s", err)
            return "not_ratgdo"
        return None

    def _default_username(self, status: Mapping[str, Any]) -> str:
        name = status.get(KEY_USER_NAME)
        return name if isinstance(name, str) and name else DEFAULT_USERNAME

    def _create(self, username: str | None, password: str | None) -> ConfigFlowResult:
        name = self._status.get(KEY_DEVICE_NAME)
        data: dict[str, Any] = {CONF_HOST: self._host, CONF_PORT: self._port}
        if password:
            data[CONF_USERNAME] = username or self._default_username(self._status)
            data[CONF_PASSWORD] = password
        return self.async_create_entry(
            title=name if isinstance(name, str) and name else "ratgdo", data=data
        )

    # -- set up by hand ----------------------------------------------------------
    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask where the ratgdo is."""
        errors: dict[str, str] = {}
        if user_input is not None:
            error: str | None
            try:
                host, port = split_address(user_input[CONF_HOST], user_input[CONF_PORT])
            except ValueError:
                error = "invalid_host"
            else:
                status, error = await self._async_read_status(host, port)
            if error is None:
                await self.async_set_unique_id(_mac_of(status))
                self._abort_if_unique_id_configured()
                self._host, self._port, self._status = host, port, status
                username = (user_input.get(CONF_USERNAME) or "").strip()
                password = user_input.get(CONF_PASSWORD) or ""
                if password:
                    username = username or self._default_username(status)
                    error = await self._async_check_login(host, port, username, password)
                    if error is None:
                        return self._create(username, password)
                elif status.get(KEY_PASSWORD_REQUIRED) is True:
                    return await self.async_step_login()
                else:
                    return self._create(None, None)
            errors["base"] = error

        schema = probatio.Schema(
            {
                probatio.Required(CONF_HOST): str,
                probatio.Required(CONF_PORT, default=DEFAULT_PORT): cv.port,
                probatio.Optional(CONF_USERNAME): str,
                probatio.Optional(CONF_PASSWORD): _PASSWORD,
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(schema, user_input or {}),
            errors=errors,
        )

    async def async_step_login(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The device wants a login for commands: ask for it."""
        errors: dict[str, str] = {}
        if user_input is not None:
            username = user_input[CONF_USERNAME].strip() or self._default_username(self._status)
            error = await self._async_check_login(
                self._host, self._port, username, user_input[CONF_PASSWORD]
            )
            if error is None:
                return self._create(username, user_input[CONF_PASSWORD])
            errors["base"] = error

        schema = probatio.Schema(
            {
                probatio.Required(CONF_USERNAME, default=self._default_username(self._status)): str,
                probatio.Required(CONF_PASSWORD): _PASSWORD,
            }
        )
        return self.async_show_form(
            step_id="login",
            data_schema=schema,
            errors=errors,
            description_placeholders={"name": self._display_name()},
        )

    def _display_name(self) -> str:
        name = self._status.get(KEY_DEVICE_NAME)
        return name if isinstance(name, str) and name else (self._name or self._host)

    # -- found on the network ------------------------------------------------------
    async def async_step_zeroconf(self, discovery_info: ZeroconfServiceInfo) -> ConfigFlowResult:
        """A device announced `_ratgdo._tcp`."""
        properties = discovery_info.properties
        mac = _mac_of({KEY_MAC: properties.get(KEY_MAC)})
        repo = properties.get(KEY_GIT_REPO) or ""
        if mac is None or not repo.startswith("homekit-ratgdo"):
            return self.async_abort(reason="not_ratgdo")
        host = discovery_info.host
        port = discovery_info.port or DEFAULT_PORT

        await self.async_set_unique_id(mac)
        entry = self.hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, mac)
        if entry is not None and _is_address(entry.data.get(CONF_HOST, "")):
            # Set up by address: follow the device when its address changes.
            # A ratgdo set up by name keeps the name.
            self._abort_if_unique_id_configured(updates={CONF_HOST: host, CONF_PORT: port})
        self._abort_if_unique_id_configured()

        self._host, self._port = host, port
        self._name = properties.get(KEY_DEVICE_NAME) or discovery_info.name.split(".")[0]
        self.context["title_placeholders"] = {"name": self._name}
        return await self.async_step_zeroconf_confirm()

    async def async_step_zeroconf_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask whether the found ratgdo should be added."""
        errors: dict[str, str] = {}
        if user_input is not None:
            status, error = await self._async_read_status(self._host, self._port)
            if error is None:
                if _mac_of(status) != self.unique_id:
                    return self.async_abort(reason="wrong_device")
                self._status = status
                if status.get(KEY_PASSWORD_REQUIRED) is True:
                    return await self.async_step_login()
                return self._create(None, None)
            errors["base"] = error
        return self.async_show_form(
            step_id="zeroconf_confirm",
            errors=errors,
            description_placeholders={"name": self._name, "host": self._host},
        )

    # -- the login stopped working ---------------------------------------------------
    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """A command was refused, or the device began to ask for a login."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the login again and check it."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            username = user_input[CONF_USERNAME].strip() or DEFAULT_USERNAME
            error = await self._async_check_login(
                entry.data[CONF_HOST],
                entry.data.get(CONF_PORT, DEFAULT_PORT),
                username,
                user_input[CONF_PASSWORD],
            )
            if error is None:
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={
                        CONF_USERNAME: username,
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                    },
                )
            errors["base"] = error

        schema = probatio.Schema(
            {
                probatio.Required(
                    CONF_USERNAME, default=entry.data.get(CONF_USERNAME) or DEFAULT_USERNAME
                ): str,
                probatio.Required(CONF_PASSWORD): _PASSWORD,
            }
        )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=schema,
            errors=errors,
            description_placeholders={"name": entry.title},
        )

    # -- change address or login -----------------------------------------------------
    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change how a ratgdo that is already set up is reached."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            error: str | None
            try:
                host, port = split_address(user_input[CONF_HOST], user_input[CONF_PORT])
            except ValueError:
                error = "invalid_host"
            else:
                status, error = await self._async_read_status(host, port)
            if error is None:
                await self.async_set_unique_id(_mac_of(status))
                self._abort_if_unique_id_mismatch(reason="wrong_device")
                typed_password = user_input.get(CONF_PASSWORD) or ""
                # An empty password field keeps the stored password.
                password = typed_password or entry.data.get(CONF_PASSWORD) or ""
                username = (
                    (user_input.get(CONF_USERNAME) or "").strip()
                    or entry.data.get(CONF_USERNAME)
                    or self._default_username(status)
                )
                required = status.get(KEY_PASSWORD_REQUIRED) is True
                if required and not password:
                    error = "password_required"
                elif password and (required or typed_password):
                    error = await self._async_check_login(host, port, username, password)
            if error is None:
                updates: dict[str, Any] = {CONF_HOST: host, CONF_PORT: port}
                if password:
                    updates[CONF_USERNAME] = username
                    updates[CONF_PASSWORD] = password
                return self.async_update_reload_and_abort(entry, data_updates=updates)
            errors["base"] = error

        schema = probatio.Schema(
            {
                probatio.Required(CONF_HOST): str,
                probatio.Required(CONF_PORT, default=DEFAULT_PORT): cv.port,
                probatio.Optional(CONF_USERNAME): str,
                probatio.Optional(CONF_PASSWORD): _PASSWORD,
            }
        )
        suggested = user_input or {
            CONF_HOST: entry.data[CONF_HOST],
            CONF_PORT: entry.data.get(CONF_PORT, DEFAULT_PORT),
            CONF_USERNAME: entry.data.get(CONF_USERNAME),
        }
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
            description_placeholders={"name": entry.title},
        )
