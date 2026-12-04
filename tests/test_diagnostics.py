"""The diagnostics download says nothing about the network or the household."""

from __future__ import annotations

import json

from homeassistant.core import HomeAssistant

from custom_components.homekit_ratgdo.diagnostics import (
    SAFE_STATUS_KEYS,
    async_get_config_entry_diagnostics,
)

from .conftest import FakeRatgdo, SetupRatgdo

# Everything in the sanitized sample (and in the test set-up) that stands for
# something private on the real device.
PRIVATE = [
    "192.0.2.80",
    "192.0.2.1",
    "255.255.255.0",
    "AA:BB:CC:DD:EE:FF",
    "aa:bb:cc:dd:ee:ff",
    "11:22:33:44:55:66",
    "example",  # the Wi-Fi name
    "X-HM://",  # the HomeKit pairing code
    "Garage Door DDEEFF",
    "DDEEFF",
    "admin",
    "the-web-password",
    "Etc/UTC",
    "pool.ntp.org",
    "127.0.0.1",
    "2001:db8::80",
    "0.0.0.0",
]


async def test_diagnostics_are_redacted(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """No address, name, MAC, login or pairing code; the useful rest is there."""
    fake.set_password("the-web-password")
    fake.state["ipv6Addresses"] = "2001:db8::80"
    fake.state["keyOfANewerFirmware"] = "192.0.2.80"
    entry = await setup_ratgdo(username="admin", password="the-web-password")

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(diagnostics)
    for private in PRIVATE:
        assert private not in text, private

    status = diagnostics["status"]
    for key in (
        "localIP",
        "subnetMask",
        "gatewayIP",
        "nameserverIP",
        "macAddress",
        "wifiSSID",
        "wifiBSSID",
        "ipv6Addresses",
        "syslogIP",
        "qrPayload",
        "deviceName",
        "userName",
        "ntpServer",
        "timeZone",
        "doorOpenAt",
        "doorCloseAt",
        "doorUpdateAt",
        "keyOfANewerFirmware",  # unknown keys are shown by name only
    ):
        assert status[key] == "**REDACTED**", key

    assert status["garageDoorState"] == "Closed"
    assert status["firmwareVersion"] == "3.4.4"
    assert status["vehicleStatus"] == "Parked"
    assert status["passwordRequired"] is True
    assert status["openHistory"]["count"] == 625
    assert diagnostics["checked_firmware"] == ("3.4.4", "3.5.6")
    assert diagnostics["connection"]["event_stream_connected"] is True
    assert diagnostics["connection"]["device_available"] is True
    assert diagnostics["entry"]["data"] == {
        "host": "**REDACTED**",
        "port": fake.port,
        "username": "**REDACTED**",
        "password": "**REDACTED**",
    }
    assert diagnostics["entry"]["title"] == "**REDACTED**"
    assert diagnostics["entry"]["unique_id"] == "**REDACTED**"


def test_safe_keys_name_nothing_private() -> None:
    """The allow-list of the download holds none of the identifying keys."""
    private_keys = {
        "localIP",
        "subnetMask",
        "gatewayIP",
        "nameserverIP",
        "macAddress",
        "wifiSSID",
        "wifiBSSID",
        "ipv6Addresses",
        "syslogIP",
        "qrPayload",
        "deviceName",
        "userName",
        "ntpServer",
        "timeZone",
        "accessoryID",
        "doorOpenAt",
        "doorCloseAt",
        "doorUpdateAt",
    }
    assert not private_keys & SAFE_STATUS_KEYS
