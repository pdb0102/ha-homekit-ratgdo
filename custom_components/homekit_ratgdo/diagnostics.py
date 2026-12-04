"""The diagnostics download of a ratgdo.

What goes in is chosen by an allow-list: only status keys known to say
nothing about the network or the household are shown with their value. Every
other key, and every key a newer firmware may add, is shown by name with its
value replaced. So the download can be handed to somebody else as it is:
no network name, no address, no MAC, no device name, no time zone, not the
HomeKit pairing code (`qrPayload`), and not when the door last moved
(`doorOpenAt`, `doorCloseAt`, `doorUpdateAt`: with the device's clock they
would tell when somebody came or went).
"""

from __future__ import annotations

import time
from typing import Any

from homeassistant.components.diagnostics import REDACTED
from homeassistant.const import CONF_PORT
from homeassistant.core import HomeAssistant

from . import const
from .const import CHECKED_FIRMWARE
from .coordinator import RatgdoConfigEntry

# Status keys of firmware 3.4.4 to 3.5.6 whose values identify nothing.
SAFE_STATUS_KEYS = frozenset(
    {
        "gitRepo",
        "upTime",
        "paired",
        "firmwareVersion",
        "wifiRSSI",
        "lockedAP",
        "wifiPower",
        "GDOSecurityType",
        "garageSec1Emulated",
        "garageDoorState",
        "garageLockState",
        "garageLightOn",
        "garageMotion",
        "garageObstructed",
        "pinBasedObst",
        "passwordRequired",
        "rebootSeconds",
        "freeHeap",
        "minHeap",
        "crashCount",
        "staticIP",
        "syslogEn",
        "syslogPort",
        "syslogFacility",
        "logLevel",
        "TTCseconds",
        "TTClight",
        "motionTriggers",
        "LEDidle",
        "enableNTP",
        "serverTime",
        "dcOpenClose",
        "dcBypassTTC",
        "obstFromStatus",
        "dcDebounceDuration",
        "openDuration",
        "openHistory",
        "closeDuration",
        "closeHistory",
        "occupancyDuration",
        "enableIPv6",
        "distanceSensor",
        "vehicleStatus",
        "vehicleDist",
        "assistLaser",
        "vehicleHomeKit",
        "vehicleOccupancyHomeKit",
        "vehicleArrivingHomeKit",
        "vehicleDepartingHomeKit",
        "vehicleThreshold",
        "laserEnabled",
        "laserHomeKit",
        "assistDuration",
        "homespanCLI",
        "lightHomeKit",
        "motionHomeKit",
        "webRequests",
        "webMaxResponseTime",
        "ttcActive",
        "batteryState",
        "openingsCount",
        "builtInTTC",
        "builtInTTCremaining",
        "builtInTTChold",
        "useToggle",
        # added after 3.4.4 (to 3.5.6), and our vehicle flag
        "vehicleDetected",
        "manuallyOperated",
        "gdoFirmware",
        "encDoorPosition",
        "encSteps",
    }
)


def redact_status(status: dict[str, Any]) -> dict[str, Any]:
    """Keep the values of the known harmless keys, replace all others."""
    return {key: (value if key in SAFE_STATUS_KEYS else REDACTED) for key, value in status.items()}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: RatgdoConfigEntry
) -> dict[str, Any]:
    """Return what helps to find a fault, without what identifies the house."""
    coordinator = entry.runtime_data
    last_seen = coordinator._last_seen  # noqa: SLF001
    return {
        "checked_firmware": CHECKED_FIRMWARE,
        "entry": {
            "title": REDACTED,
            "unique_id": REDACTED,
            "data": {
                key: (value if key == CONF_PORT else REDACTED) for key, value in entry.data.items()
            },
        },
        "connection": {
            "device_available": coordinator.device_available,
            "event_stream_connected": coordinator.stream_connected,
            "heartbeat_seconds_asked": coordinator._heartbeat,  # noqa: SLF001
            "seconds_since_last_answer": (
                None if last_seen is None else round(time.monotonic() - last_seen, 1)
            ),
            "poll_interval": const.POLL_INTERVAL,
            "resync_interval": const.RESYNC_INTERVAL,
        },
        "status": redact_status(coordinator.data),
    }
