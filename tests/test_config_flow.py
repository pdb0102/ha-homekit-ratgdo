"""The dialogs: add by hand, found on the network, new login, new address."""

from __future__ import annotations

from ipaddress import ip_address
from typing import Any

from homeassistant.config_entries import SOURCE_USER, SOURCE_ZEROCONF, ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
import pytest

from custom_components.homekit_ratgdo.config_flow import split_address

from .conftest import DOMAIN, HOST, MAC, TITLE, FakeRatgdo, make_entry, wait_for


async def _start(hass: HomeAssistant) -> dict[str, Any]:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert not result["errors"]
    return result


async def _submit(
    hass: HomeAssistant, result: dict[str, Any], data: dict[str, Any]
) -> dict[str, Any]:
    result = await hass.config_entries.flow.async_configure(result["flow_id"], data)
    await hass.async_block_till_done()
    return result


@pytest.mark.parametrize(
    ("typed", "port_field", "expected"),
    [
        ("192.0.2.80", 80, ("192.0.2.80", 80)),
        (" garage-door-ddeeff.local ", 80, ("garage-door-ddeeff.local", 80)),
        ("192.0.2.80:8080", 80, ("192.0.2.80", 8080)),
        ("192.0.2.80", 8080, ("192.0.2.80", 8080)),
        ("http://192.0.2.80/", 80, ("192.0.2.80", 80)),
        ("http://192.0.2.80:81/index.html", 80, ("192.0.2.80", 81)),
        ("[2001:db8::1]", 80, ("2001:db8::1", 80)),
    ],
)
def test_split_address(typed: str, port_field: int, expected: tuple[str, int]) -> None:
    """What may be typed into the host field."""
    assert split_address(typed, port_field) == expected


@pytest.mark.parametrize("typed", ["", "   ", "http://", "/status.json"])
def test_split_address_refuses(typed: str) -> None:
    """Not an address."""
    with pytest.raises(ValueError):
        split_address(typed, 80)


async def test_no_password(hass: HomeAssistant, fake: FakeRatgdo) -> None:
    """Web password off: host and port are enough."""
    result = await _start(hass)
    result = await _submit(hass, result, {CONF_HOST: HOST, CONF_PORT: fake.port})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == TITLE
    assert result["data"] == {CONF_HOST: HOST, CONF_PORT: fake.port}
    assert result["result"].unique_id == MAC
    assert result["result"].state is ConfigEntryState.LOADED
    # The dialog read the status and asked nothing else of the device.
    assert [(r.method, r.path) for r in fake.requests][:1] == [("GET", "/status.json")]
    assert fake.auth_challenges == 0


async def test_password_needed(hass: HomeAssistant, fake: FakeRatgdo) -> None:
    """Web password on, none typed: the dialog asks for it and checks it."""
    fake.set_password("open sesame")
    result = await _start(hass)
    result = await _submit(hass, result, {CONF_HOST: HOST, CONF_PORT: fake.port})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "login"
    assert result["description_placeholders"] == {"name": TITLE}

    result = await _submit(hass, result, {CONF_USERNAME: "admin", CONF_PASSWORD: "open sesame"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        CONF_HOST: HOST,
        CONF_PORT: fake.port,
        CONF_USERNAME: "admin",
        CONF_PASSWORD: "open sesame",
    }
    assert [(r.path, r.status) for r in fake.requests[:3]] == [
        ("/status.json", 200),
        ("/auth", 401),
        ("/auth", 200),
    ]
    assert not hass.config_entries.flow.async_progress()


async def test_wrong_password(hass: HomeAssistant, fake: FakeRatgdo) -> None:
    """A wrong password is said to be wrong; the right one then works."""
    fake.set_password("open sesame")
    result = await _start(hass)
    result = await _submit(hass, result, {CONF_HOST: HOST, CONF_PORT: fake.port})
    result = await _submit(hass, result, {CONF_USERNAME: "admin", CONF_PASSWORD: "open says me"})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "login"
    assert result["errors"] == {"base": "invalid_auth"}
    assert not hass.config_entries.async_entries(DOMAIN)

    result = await _submit(hass, result, {CONF_USERNAME: "admin", CONF_PASSWORD: "open sesame"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_PASSWORD] == "open sesame"


async def test_password_typed_at_once(hass: HomeAssistant, fake: FakeRatgdo) -> None:
    """User name and password in the first dialog: checked there."""
    fake.set_password("open sesame")
    result = await _start(hass)
    result = await _submit(
        hass, result, {CONF_HOST: HOST, CONF_PORT: fake.port, CONF_PASSWORD: "nope"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "invalid_auth"}

    result = await _submit(
        hass, result, {CONF_HOST: HOST, CONF_PORT: fake.port, CONF_PASSWORD: "open sesame"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # No user name typed: the one the device names in its status is used.
    assert result["data"][CONF_USERNAME] == "admin"
    assert result["data"][CONF_PASSWORD] == "open sesame"


async def test_password_given_while_the_device_asks_for_none(
    hass: HomeAssistant, fake: FakeRatgdo
) -> None:
    """Password off on the device, a login typed anyway: stored for later."""
    result = await _start(hass)
    result = await _submit(
        hass,
        result,
        {CONF_HOST: HOST, CONF_PORT: fake.port, CONF_USERNAME: "owner", CONF_PASSWORD: "later"},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_USERNAME] == "owner"
    assert result["data"][CONF_PASSWORD] == "later"


async def test_cannot_connect(hass: HomeAssistant, fake: FakeRatgdo, unused_port: int) -> None:
    """Nothing answers: an error on the form, and a second try works."""
    result = await _start(hass)
    result = await _submit(hass, result, {CONF_HOST: HOST, CONF_PORT: unused_port})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}

    result = await _submit(hass, result, {CONF_HOST: f"{HOST}:{fake.port}", CONF_PORT: 80})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_HOST: HOST, CONF_PORT: fake.port}


async def test_device_does_not_answer(hass: HomeAssistant, fake: FakeRatgdo) -> None:
    """The connection opens, nothing comes back: also "cannot connect"."""
    fake.set_silent(True)
    result = await _start(hass)
    result = await _submit(hass, result, {CONF_HOST: HOST, CONF_PORT: fake.port})
    assert result["errors"] == {"base": "cannot_connect"}


async def test_not_a_ratgdo(hass: HomeAssistant, canned_server: Any) -> None:
    """Some other web server: said so."""
    server = await canned_server(
        b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 13\r\nConnection: close\r\n\r\n<html></html>"
    )
    result = await _start(hass)
    result = await _submit(hass, result, {CONF_HOST: HOST, CONF_PORT: server.port})
    assert result["errors"] == {"base": "not_ratgdo"}


async def test_status_without_mac(hass: HomeAssistant, fake: FakeRatgdo) -> None:
    """A status without a MAC address cannot be told apart: not accepted."""
    del fake.state["macAddress"]
    result = await _start(hass)
    result = await _submit(hass, result, {CONF_HOST: HOST, CONF_PORT: fake.port})
    assert result["errors"] == {"base": "not_ratgdo"}


async def test_invalid_host(hass: HomeAssistant) -> None:
    """Nonsense in the host field."""
    result = await _start(hass)
    result = await _submit(hass, result, {CONF_HOST: "http://", CONF_PORT: 80})
    assert result["errors"] == {"base": "invalid_host"}


async def test_same_device_twice(hass: HomeAssistant, fake: FakeRatgdo) -> None:
    """The same ratgdo is not added a second time."""
    make_entry(fake.port).add_to_hass(hass)
    result = await _start(hass)
    result = await _submit(hass, result, {CONF_HOST: HOST, CONF_PORT: fake.port})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


# -- found on the network ------------------------------------------------------
def _discovery(port: int, **properties: str) -> ZeroconfServiceInfo:
    """What Home Assistant hands over for the firmware's `_ratgdo._tcp` announcement."""
    txt = {
        "model": "ratgdo_32",
        "firmwareVersion": "3.4.4",
        "deviceName": TITLE,
        "gitRepo": "homekit-ratgdo32",
        "macAddress": "AA:BB:CC:DD:EE:FF",
        "wifiSSID": "example",
        "distanceSensor": "true",
        "passwordRequired": "false",
    }
    txt.update(properties)
    return ZeroconfServiceInfo(
        ip_address=ip_address(HOST),
        ip_addresses=[ip_address(HOST)],
        port=port,
        hostname="garage-door-ddeeff.local.",
        type="_ratgdo._tcp.local.",
        name=f"{TITLE}._ratgdo._tcp.local.",
        properties=txt,
    )


async def test_zeroconf(hass: HomeAssistant, fake: FakeRatgdo) -> None:
    """Found on the network: nothing is asked of the device before the user says yes."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=_discovery(fake.port)
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "zeroconf_confirm"
    assert result["description_placeholders"] == {"name": TITLE, "host": HOST}
    assert fake.requests == []

    result = await _submit(hass, result, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == TITLE
    assert result["data"] == {CONF_HOST: HOST, CONF_PORT: fake.port}
    assert result["result"].unique_id == MAC


async def test_zeroconf_with_password(hass: HomeAssistant, fake: FakeRatgdo) -> None:
    """Found on the network, web password on: the login dialog follows."""
    fake.set_password("open sesame")
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=_discovery(fake.port)
    )
    result = await _submit(hass, result, {})
    assert result["step_id"] == "login"
    result = await _submit(hass, result, {CONF_USERNAME: "admin", CONF_PASSWORD: "open sesame"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_PASSWORD] == "open sesame"


async def test_zeroconf_already_set_up_follows_a_new_address(
    hass: HomeAssistant, fake: FakeRatgdo
) -> None:
    """Set up by address, announced at another: the entry follows."""
    entry = make_entry(1, host="192.0.2.80")
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=_discovery(fake.port)
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == HOST
    assert entry.data[CONF_PORT] == fake.port


async def test_zeroconf_already_set_up_by_name_keeps_the_name(
    hass: HomeAssistant, fake: FakeRatgdo
) -> None:
    """Set up by name: the name stays."""
    entry = make_entry(fake.port, host="garage.example.net")
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=_discovery(fake.port)
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == "garage.example.net"
    assert fake.requests == []


@pytest.mark.parametrize(
    "properties",
    [{"macAddress": ""}, {"gitRepo": "esphome-ratgdo"}, {"macAddress": "not a mac"}],
)
async def test_zeroconf_not_ours(
    hass: HomeAssistant, fake: FakeRatgdo, properties: dict[str, str]
) -> None:
    """An announcement that does not look like the HomeKit firmware is left alone."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=_discovery(fake.port, **properties)
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_ratgdo"
    assert fake.requests == []


async def test_zeroconf_other_device_at_the_address(
    hass: HomeAssistant, other_fake: FakeRatgdo
) -> None:
    """The announcement names one MAC, another device answers: nothing is added."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=_discovery(other_fake.port)
    )
    result = await _submit(hass, result, {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_device"


# -- new login --------------------------------------------------------------------
async def test_reauth(hass: HomeAssistant, fake: FakeRatgdo) -> None:
    """The stored login stopped working: ask again, check, store, reload."""
    fake.set_password("new password")
    entry = make_entry(fake.port, username="admin", password="old password")
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"

    result = await _submit(hass, result, {CONF_USERNAME: "admin", CONF_PASSWORD: "still wrong"})
    assert result["errors"] == {"base": "invalid_auth"}
    assert entry.data[CONF_PASSWORD] == "old password"

    result = await _submit(hass, result, {CONF_USERNAME: "admin", CONF_PASSWORD: "new password"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_PASSWORD] == "new password"
    assert entry.data[CONF_HOST] == HOST
    await wait_for(lambda: entry.state is ConfigEntryState.LOADED, what="the reload")


async def test_reauth_device_away(hass: HomeAssistant, fake: FakeRatgdo) -> None:
    """The device does not answer during the new login: said so, nothing stored."""
    fake.set_password("pw")
    entry = make_entry(fake.port, username="admin", password="old")
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    fake.set_silent(True)
    result = await _submit(hass, result, {CONF_USERNAME: "admin", CONF_PASSWORD: "pw"})
    assert result["errors"] == {"base": "cannot_connect"}
    assert entry.data[CONF_PASSWORD] == "old"


# -- new address ------------------------------------------------------------------
async def test_reconfigure_address(hass: HomeAssistant, fake: FakeRatgdo, unused_port: int) -> None:
    """The ratgdo moved: the new address is checked and stored."""
    entry = make_entry(unused_port)
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"

    result = await _submit(hass, result, {CONF_HOST: HOST, CONF_PORT: unused_port})
    assert result["errors"] == {"base": "cannot_connect"}

    result = await _submit(hass, result, {CONF_HOST: HOST, CONF_PORT: fake.port})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == {CONF_HOST: HOST, CONF_PORT: fake.port}
    await wait_for(lambda: entry.state is ConfigEntryState.LOADED, what="the reload")


async def test_reconfigure_login(hass: HomeAssistant, fake: FakeRatgdo) -> None:
    """The web password was switched on: enter it under Reconfigure."""
    fake.set_password("pw")
    entry = make_entry(fake.port)
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)

    result = await _submit(hass, result, {CONF_HOST: HOST, CONF_PORT: fake.port})
    assert result["errors"] == {"base": "password_required"}

    result = await _submit(
        hass, result, {CONF_HOST: HOST, CONF_PORT: fake.port, CONF_PASSWORD: "wrong"}
    )
    assert result["errors"] == {"base": "invalid_auth"}

    result = await _submit(
        hass, result, {CONF_HOST: HOST, CONF_PORT: fake.port, CONF_PASSWORD: "pw"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_USERNAME] == "admin"
    assert entry.data[CONF_PASSWORD] == "pw"


async def test_reconfigure_keeps_the_stored_password(hass: HomeAssistant, fake: FakeRatgdo) -> None:
    """An empty password field keeps what is stored, and it is checked again."""
    fake.set_password("pw")
    entry = make_entry(fake.port, username="admin", password="pw")
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    result = await _submit(hass, result, {CONF_HOST: HOST, CONF_PORT: fake.port})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == {
        CONF_HOST: HOST,
        CONF_PORT: fake.port,
        CONF_USERNAME: "admin",
        CONF_PASSWORD: "pw",
    }


async def test_reconfigure_wrong_device(
    hass: HomeAssistant, fake: FakeRatgdo, other_fake: FakeRatgdo
) -> None:
    """The new address belongs to another ratgdo: refused, nothing changed."""
    entry = make_entry(fake.port)
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    result = await _submit(hass, result, {CONF_HOST: HOST, CONF_PORT: other_fake.port})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_device"
    assert entry.data[CONF_PORT] == fake.port
