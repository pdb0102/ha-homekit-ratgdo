"""Constants of the HomeKit ratgdo integration."""

from __future__ import annotations

import logging
from typing import Final

from homeassistant.const import Platform

DOMAIN: Final = "homekit_ratgdo"
LOGGER: Final = logging.getLogger(__package__)

PLATFORMS: Final = [
    Platform.BINARY_SENSOR,
    Platform.COVER,
    Platform.LIGHT,
    Platform.LOCK,
    Platform.SENSOR,
]

DEFAULT_PORT: Final = 80
MANUFACTURER: Final = "ratgdo"

# The firmware versions this integration was read and tested against: the web
# page's own interface of ratgdo/homekit-ratgdo32 at tags v3.4.4 and v3.5.6.
# It is not a published API, so another version may behave differently.
CHECKED_FIRMWARE: Final = ("3.4.4", "3.5.6")

# --- timing, all in seconds -------------------------------------------------
# Tests shorten these; nothing else changes them.

# Heartbeat asked for when subscribing (the firmware takes 0 to 60, and uses 1
# when nothing is asked). Every heartbeat is a write from the device's timer
# task, so fewer is gentler; the vehicle distance and the Wi-Fi signal only
# travel with it.
HEARTBEAT_SECONDS: Final = 5
# No byte on the event stream for this long: the stream is taken for dead.
# (The device's own page waits 30 s with a 1 s heartbeat.)
STREAM_IDLE_TIMEOUT: Final = 20.0
# While the stream is up, the whole status is read again this often, to pick
# up anything an event did not carry.
RESYNC_INTERVAL: Final = 300.0
# While the stream is down, the status is polled this often.
POLL_INTERVAL: Final = 30.0
# Pauses before the next try to get the stream back: the first after a stream
# that had worked, then one step further with every failure in a row.
RECONNECT_DELAYS: Final = (1.0, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0)
# Nothing heard from the device for this long: the entities go unavailable.
UNAVAILABLE_AFTER: Final = 60.0
# Longest wait for one ordinary answer (status, command, login, subscribe).
REQUEST_TIMEOUT: Final = 10.0
# A status answer that claims to be this much older than the newest event can
# only come from a device that restarted (upTime began again).
REBOOT_MARGIN_MS: Final = 60_000

# --- status keys ------------------------------------------------------------
KEY_DEVICE_NAME: Final = "deviceName"
KEY_MAC: Final = "macAddress"
KEY_FIRMWARE: Final = "firmwareVersion"
KEY_GIT_REPO: Final = "gitRepo"
KEY_USER_NAME: Final = "userName"
KEY_PASSWORD_REQUIRED: Final = "passwordRequired"  # noqa: S105 - a status key
KEY_UPTIME: Final = "upTime"
KEY_DOOR: Final = "garageDoorState"
KEY_LIGHT: Final = "garageLightOn"
KEY_LOCK: Final = "garageLockState"
KEY_MOTION: Final = "garageMotion"
KEY_OBSTRUCTED: Final = "garageObstructed"
KEY_TTC_ACTIVE: Final = "ttcActive"
KEY_DISTANCE_SENSOR: Final = "distanceSensor"
KEY_VEHICLE_STATUS: Final = "vehicleStatus"
# The firmware's own yes/no for "a vehicle is there" (what HomeKit shows as
# occupancy). Only firmware that publishes it sends it; older firmware has
# the status word alone.
KEY_VEHICLE_DETECTED: Final = "vehicleDetected"
KEY_VEHICLE_DISTANCE: Final = "vehicleDist"
KEY_WIFI_RSSI: Final = "wifiRSSI"
KEY_OPEN_DURATION: Final = "openDuration"
KEY_CLOSE_DURATION: Final = "closeDuration"

# Keys that change with every heartbeat or status answer and that no entity
# shows. A change of only these does not make the entities write their state.
QUIET_KEYS: Final = frozenset(
    {
        KEY_UPTIME,
        "freeHeap",
        "minHeap",
        "doorUpdateAt",
        "doorOpenAt",
        "doorCloseAt",
        "serverTime",
        "webRequests",
        "webMaxResponseTime",
    }
)

# --- the firmware's own values (ratgdo.h, vehicle.cpp at v3.4.4) -------------
DOOR_OPEN: Final = "Open"
DOOR_CLOSED: Final = "Closed"
DOOR_OPENING: Final = "Opening"
DOOR_CLOSING: Final = "Closing"
DOOR_STOPPED: Final = "Stopped"
DOOR_UNKNOWN: Final = "Unknown"
DOOR_STATES: Final = (
    DOOR_OPEN,
    DOOR_CLOSED,
    DOOR_OPENING,
    DOOR_CLOSING,
    DOOR_STOPPED,
    DOOR_UNKNOWN,
)

# REMOTES_STATE(): what the remotes are, not what the door is.
REMOTES_ENABLED: Final = "Enabled"
REMOTES_DISABLED: Final = "Disabled"
REMOTES_JAMMED: Final = "Jammed"

VEHICLE_AWAY: Final = "Away"
VEHICLE_ARRIVING: Final = "Arriving"
VEHICLE_DEPARTING: Final = "Departing"
VEHICLE_PARKED: Final = "Parked"
VEHICLE_STATES: Final = (VEHICLE_AWAY, VEHICLE_ARRIVING, VEHICLE_DEPARTING, VEHICLE_PARKED)
# vehicle.cpp: "Arriving" is set when the sensor has just begun to see a
# vehicle, "Departing" when it has just stopped seeing one. So these two
# statuses mean "a vehicle is detected", which is what the firmware reports
# to HomeKit as occupancy.
VEHICLE_PRESENT_STATES: Final = frozenset({VEHICLE_ARRIVING, VEHICLE_PARKED})
