#!/usr/bin/env python3
"""A pretend ratgdo for the bench.

It answers like the web server of the HomeKit firmware
(ratgdo/homekit-ratgdo32, tag v3.4.4, src/web.cpp), as far as the Home
Assistant integration in this project needs it:

    GET  /status.json             the whole state, never asks for a login
    POST /setgdo                  garageDoorState, garageLightOn, garageLockState
    GET  /auth                    checks the login (HTTP digest)
    GET  /rest/events/subscribe   hands out one of 8 event channels
    GET  /rest/events/<n>         the server-sent-event stream of a channel

Run it by hand:

    python tools/fake_ratgdo.py --port 8080
    python tools/fake_ratgdo.py --port 8080 --password secret

and change its state from a second terminal:

    python tools/fake_ratgdo.py --port 8080 ctl door open
    python tools/fake_ratgdo.py --port 8080 ctl help

Only the Python standard library is used. The server is written on plain
asyncio streams, not on aiohttp, because the firmware sends bytes that an
ordinary web framework cannot produce: the head of the event stream is written
by hand with bare line feeds, without a length and without chunking, and every
other answer closes the connection.

Things copied faithfully from the firmware, quirks included:

* the channel table of `handle_subscribe()` and `SSEHandler()`: 8 slots, a
  404 when all are counted as taken, a subscription that is never opened
  keeps its slot for ever, a client that went away is only noticed at the
  next heartbeat or broadcast, a new subscription with a known client id
  replaces the old one;
* the heartbeat (`SSEheartbeat()`): `upTime`, `freeHeap`, `minHeap`, and
  `vehicleDist` / `wifiRSSI` when they changed, where "changed" is remembered
  once for all channels together;
* the change events of `web_loop()`: only the keys that changed, with
  `upTime` last, door timestamps first;
* the digest login of the ESP32 Arduino web server: one nonce and one opaque
  value for the whole server, replaced with every 401 it sends;
* form parsing: URL-encoded bodies, and multipart bodies read the way the
  ESP32 web server reads them (Content-Disposition must be the first line of
  a part).

Everything the integration must never touch (`/reset`, `/reboot`, `/update`,
`/setssid`, `/wifiap`, any other `/setgdo` key ...) is answered harmlessly and
written down in `FakeRatgdo.violations`, so that a test can prove it never
happened.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import copy
from dataclasses import dataclass, field
import hashlib
import json
import re
import secrets
import sys
import time
from typing import Any
from urllib.parse import parse_qsl, urlsplit

FIRMWARE_VERSION = "3.4.4"
REALM = "RATGDO Login Required"
SSE_MAX_CHANNELS = 8
# MOTION_TIMER_DURATION in ratgdo.h: how long "Arriving"/"Departing" lasts.
VEHICLE_MOTION_SECONDS = 5.0

DOOR_STATES = ("Open", "Closed", "Opening", "Closing", "Stopped", "Unknown")
LOCK_STATES = ("Enabled", "Disabled", "Jammed", "Unknown")
VEHICLE_STATES = ("Away", "Arriving", "Departing", "Parked")

# The head of the event stream, byte for byte as SSEHandler() writes it.
SSE_HEAD = (
    b"HTTP/1.1 200 OK\nContent-Type: text/event-stream;\nConnection: keep-alive\n"
    b"Cache-Control: no-cache\nAccess-Control-Allow-Origin: *\n\n"
)

# Paths of the firmware that change or endanger the device. A request to one
# of them is a violation.
DANGEROUS_PATHS = frozenset(
    {
        "/reset",
        "/reboot",
        "/update",
        "/setssid",
        "/wifiap",
        "/rescan",
        "/wifinets",
        "/logout",
        "/clearcrashlog",
        "/crashlog",
        "/showlog",
        "/showrebootlog",
    }
)

# The only /setgdo keys the pretend device acts on.
COMMAND_KEYS = ("garageDoorState", "garageLightOn", "garageLockState")

# A status answer in the order build_status_json() writes it. Network details
# are made up (documentation addresses), as in the sanitized sample.
DEFAULT_STATUS: dict[str, Any] = {
    "gitRepo": "homekit-ratgdo32",
    "upTime": 0,
    "deviceName": "Garage Door DDEEFF",
    "userName": "admin",
    "paired": True,
    "firmwareVersion": FIRMWARE_VERSION,
    "localIP": "192.0.2.80",
    "subnetMask": "255.255.255.0",
    "gatewayIP": "192.0.2.1",
    "nameserverIP": "192.0.2.1",
    "macAddress": "AA:BB:CC:DD:EE:FF",
    "wifiSSID": "example",
    "wifiRSSI": "-50 dBm, Channel 6",
    "wifiBSSID": "11:22:33:44:55:66",
    "lockedAP": False,
    "wifiPower": 20,
    "GDOSecurityType": 1,
    "garageSec1Emulated": True,
    "garageDoorState": "Closed",
    "garageLockState": "Enabled",
    "garageLightOn": False,
    "garageMotion": False,
    "garageObstructed": False,
    "pinBasedObst": False,
    "passwordRequired": False,
    "rebootSeconds": 0,
    "freeHeap": 82008,
    "minHeap": 39996,
    "crashCount": 0,
    "staticIP": False,
    "syslogEn": False,
    "syslogIP": "0.0.0.0",
    "syslogPort": 514,
    "syslogFacility": 16,
    "logLevel": 3,
    "TTCseconds": 0,
    "TTClight": True,
    "motionTriggers": 30,
    "LEDidle": 0,
    "doorUpdateAt": 0,
    "doorOpenAt": 0,
    "doorCloseAt": 0,
    "enableNTP": True,
    "serverTime": 0,
    "ntpServer": "pool.ntp.org",
    "timeZone": "Etc/UTC;UTC0",
    "dcOpenClose": True,
    "dcBypassTTC": True,
    "obstFromStatus": True,
    "dcDebounceDuration": 50,
    "qrPayload": "X-HM://REDACTED",
    "openDuration": 14,
    "openHistory": {
        "max": 6,
        "count": 625,
        "duration": [13753, 12697, 12697, 13750, 13750, 13756],
    },
    "closeDuration": 13,
    "closeHistory": {
        "max": 6,
        "count": 632,
        "duration": [12698, 12699, 12697, 12692, 12689, 12697],
    },
    "occupancyDuration": 180,
    "enableIPv6": True,
    "ipv6Addresses": "",
    "distanceSensor": True,
    "vehicleStatus": "Parked",
    "vehicleDist": 168,
    "assistLaser": False,
    "vehicleHomeKit": True,
    "vehicleOccupancyHomeKit": True,
    "vehicleArrivingHomeKit": True,
    "vehicleDepartingHomeKit": True,
    "vehicleThreshold": 180,
    "laserEnabled": True,
    "laserHomeKit": True,
    "assistDuration": 60,
    "homespanCLI": False,
    "lightHomeKit": True,
    "motionHomeKit": True,
    "webRequests": 0,
    "webMaxResponseTime": 13,
    "ttcActive": 0,
}

# The keys web_loop() watches, in the order it writes them.
_WATCHED_KEYS = (
    "assistLaser",
    "paired",
    "garageDoorState",
    "garageLockState",
    "garageLightOn",
    "garageMotion",
    "pinBasedObst",
    "garageObstructed",
    "garageSec1Emulated",
    "openDuration",
    "closeDuration",
    "ttcActive",
)

HELP = """\
door open | close           move the door, as the wall button would
door stop                   stop a moving door
door state <State>          set it at once: Open Closed Opening Closing Stopped Unknown
light on | off              the opener's light
lock on | off               remotes locked out / enabled
lock state <State>          Enabled Disabled Jammed Unknown
motion on | off
obstruction on | off
vehicle arrive | depart     through Arriving / Departing, as with the door moving
vehicle parked | away       at once
detected on | off | none     the firmware's vehicle flag alone (none: firmware without it)
distance <cm>               the vehicle distance (it travels with the heartbeat)
rssi <dBm>                  the Wi-Fi signal (it travels with the heartbeat)
firmware <x.y.z>            the version it reports; from 3.4.5 garageDoorState=2 stops, before it closes
drop                        close every event stream and forget the channels
channels fill | free        take every free channel (as abandoned pages do) / give them back
silent on | off             stop answering: connections open, nothing comes back
offline on | off            stop listening and cut every connection
reboot                      offline, then back with upTime at zero
password <text> | off       switch the web password on or off
ttc <seconds>               the firmware's time-to-close delay
remove <key>                take a key out of the status answer
set <key> <json value>      put any value into the status answer
status | channels | requests | violations | help
"""


def md5_hex(text: str) -> str:
    """MD5 of a string as hex, as HTTP digest uses it."""
    return hashlib.md5(text.encode("utf-8")).hexdigest()  # noqa: S324


def firmware_json(values: dict[str, Any], *, one_line: bool = False) -> str:
    """Write JSON the way src/json.h does.

    One `"key": value,` per line between `{` and `}`. For an event the line
    feeds are turned into spaces (JSON_REMOVE_NL).
    """
    lines = [f'"{key}": {_json_value(value)}' for key, value in values.items()]
    text = "{\n" + ",\n".join(lines) + "\n}"
    return text.replace("\n", " ") if one_line else text


def _json_value(value: Any) -> str:
    if isinstance(value, dict):
        # openHistory / closeHistory are written with snprintf in one line.
        inner = ", ".join(f'"{k}": {_json_value(v)}' for k, v in value.items())
        return "{ " + inner + " }"
    if isinstance(value, list):
        return "[ " + ", ".join(_json_value(v) for v in value) + " ]"
    return json.dumps(value)


def _extract_param(auth_req: str, param: str, delimit: str) -> str:
    """Take one value out of an Authorization header as the ESP32 does.

    WebServer::_extractParam(): find the text of `param`, take everything up
    to the next `delimit`. Note that it looks for the first place the text
    appears, so `nonce="` is also found inside `cnonce="`.
    """
    begin = auth_req.find(param)
    if begin == -1:
        return ""
    start = begin + len(param)
    end = auth_req.find(delimit, start)
    return auth_req[start:] if end == -1 else auth_req[start:end]


@dataclass
class Request:
    """One request the pretend device received."""

    method: str
    path: str
    query: list[tuple[str, str]]
    form: list[tuple[str, str]]
    headers: dict[str, str]
    content_type: str = ""
    body: bytes = b""
    status: int = 0
    authenticated: bool = False

    @property
    def args(self) -> list[tuple[str, str]]:
        """All arguments as the ESP32 web server numbers them: query first."""
        return [*self.query, *self.form]


@dataclass
class _Subscription:
    """One entry of the firmware's `subscription[SSE_MAX_CHANNELS]`."""

    client_ip: str | None = None
    writer: asyncio.StreamWriter | None = None
    heartbeat_task: asyncio.Task[None] | None = None
    heartbeat_interval: int = 1
    connected: bool = False
    fail_count: int = 0
    client_uuid: str = ""
    log_viewer: bool = False
    events_sent: int = field(default=0)

    def client_connected(self) -> bool:
        """The firmware's `client.connected()`."""
        return self.writer is not None and not self.writer.is_closing()


class FakeRatgdo:
    """The pretend device. Start it, talk to it over HTTP, steer it by method calls."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        username: str = "admin",
        password: str | None = None,
        travel_time: float = 4.0,
        vehicle_motion_time: float = VEHICLE_MOTION_SECONDS,
        latency: float = 0.0,
        heartbeat_unit: float = 1.0,
        status: dict[str, Any] | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.travel_time = travel_time
        self.vehicle_motion_time = vehicle_motion_time
        self.latency = latency
        # Length of one heartbeat "second". Tests make it shorter.
        self.heartbeat_unit = heartbeat_unit

        self.state: dict[str, Any] = copy.deepcopy(status or DEFAULT_STATUS)
        self.state["userName"] = username
        self.state["passwordRequired"] = password is not None
        self._last_reported: dict[str, Any] = {}
        self._last_door_state: str | None = None
        self._vehicle_status_change = False
        # Shared by all channels, as the statics in SSEheartbeat() are.
        self._last_heartbeat_distance: Any = 0
        self._last_heartbeat_rssi: Any = None

        self._boot = time.monotonic()
        self._door_update_at = self._boot
        self._door_open_at = self._boot
        self._door_close_at = self._boot

        self.subscriptions = [_Subscription() for _ in range(SSE_MAX_CHANNELS)]
        self.subscription_count = 0
        # One nonce and one opaque for the whole server (ESP32 WebServer).
        self._snonce = ""
        self._sopaque = ""

        self.silent = False
        self.offline = False
        self.requests: list[Request] = []
        self.violations: list[str] = []
        self.commands: list[tuple[str, str]] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.auth_challenges = 0

        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._door_task: asyncio.Task[None] | None = None
        self._vehicle_task: asyncio.Task[None] | None = None
        self._ttc_task: asyncio.Task[None] | None = None
        self._remember_reported()

    # ------------------------------------------------------------------
    # life cycle
    # ------------------------------------------------------------------
    async def start(self) -> None:
        """Start listening. With port 0 the system picks a free port."""
        self._server = await asyncio.start_server(
            self._handle_connection, self.host, self.port, reuse_address=True
        )
        self.port = self._server.sockets[0].getsockname()[1]
        self.offline = False

    async def stop(self) -> None:
        """Stop everything: listener, connections, timers."""
        await self._close_listener()
        for task in (self._door_task, self._vehicle_task, self._ttc_task, *self._tasks):
            if task is not None:
                task.cancel()
        for sub in self.subscriptions:
            if sub.heartbeat_task is not None:
                sub.heartbeat_task.cancel()
        pending = [
            t
            for t in (
                self._door_task,
                self._vehicle_task,
                self._ttc_task,
                *self._tasks,
                *(s.heartbeat_task for s in self.subscriptions),
            )
            if t is not None
        ]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._tasks.clear()

    async def _close_listener(self) -> None:
        if self._server is not None:
            self._server.close()
            for writer in list(self._writers):
                if writer.transport is not None:
                    writer.transport.abort()
            # Also connections that were accepted this very moment (Python 3.13+).
            if hasattr(self._server, "abort_clients"):
                self._server.abort_clients()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._server.wait_closed(), 2.0)
            self._server = None

    @property
    def url(self) -> str:
        """Base address of the pretend device."""
        return f"http://{self.host}:{self.port}"

    # ------------------------------------------------------------------
    # steering: what the garage does
    # ------------------------------------------------------------------
    def up_time(self) -> int:
        """Milliseconds since boot, the firmware's `_millis()`."""
        return int((time.monotonic() - self._boot) * 1000)

    def open_door(self) -> None:
        """What open_door() in comms.cpp does."""
        door = self.state.get("garageDoorState")
        if self._ttc_task is not None and not self._ttc_task.done():
            # In a time-to-close delay: opening cancels it, the door stays open.
            self._ttc_task.cancel()
            self.state["ttcActive"] = 0
            self._last_reported.pop("garageDoorState", None)
            self._broadcast_changes()
            return
        if door == "Open":
            # "Door already open; ignored request", but the state is reported again.
            self._last_reported.pop("garageDoorState", None)
            self._broadcast_changes()
            return
        if door == "Closing":
            self.stop_door()
            return
        self._move("Opening", "Open")

    def close_door(self) -> None:
        """What close_door() in comms.cpp does."""
        door = self.state.get("garageDoorState")
        if door == "Closed":
            self._last_reported.pop("garageDoorState", None)
            self._broadcast_changes()
            return
        if door == "Opening":
            self.stop_door()
            return
        ttc = int(self.state.get("TTCseconds") or 0)
        if ttc > 0:
            if self._ttc_task is None or self._ttc_task.done():
                self._ttc_task = asyncio.get_running_loop().create_task(self._ttc_countdown(ttc))
            return
        self._move("Closing", "Closed")

    def knows_stop(self) -> bool:
        """Firmware 3.4.5 or later: garageDoorState=2 means stop."""
        match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", str(self.state.get("firmwareVersion")))
        return match is not None and tuple(int(p) for p in match.groups()) >= (3, 4, 5)

    def stop_request(self) -> None:
        """stop_door() of 3.4.5 and later: ignored unless the door is moving."""
        if self.state.get("garageDoorState") in ("Opening", "Closing"):
            self.stop_door()
            return
        # "Door is not moving; ignored stop request"; the state is reported again.
        self._last_reported.pop("garageDoorState", None)
        self._broadcast_changes()

    def stop_door(self) -> None:
        """Stop a moving door where it is."""
        if self._door_task is not None:
            self._door_task.cancel()
            self._door_task = None
        self.set_door_state("Stopped")

    def set_door_state(self, door: str) -> None:
        """Set the door state at once and report it."""
        if door not in DOOR_STATES:
            raise ValueError(f"unknown door state {door!r}")
        self.state["garageDoorState"] = door
        self._broadcast_changes()

    def _move(self, moving: str, final: str) -> None:
        if self._door_task is not None:
            self._door_task.cancel()
        self._door_task = asyncio.get_running_loop().create_task(self._travel(moving, final))

    async def _travel(self, moving: str, final: str) -> None:
        started_from = self.state.get("garageDoorState")
        self.set_door_state(moving)
        await asyncio.sleep(self.travel_time)
        seconds = max(1, round(self.travel_time))
        if final == "Open" and started_from == "Closed":
            self.state["openDuration"] = seconds
        if final == "Closed" and started_from == "Open":
            self.state["closeDuration"] = seconds
        self._door_task = None
        self.set_door_state(final)

    async def _ttc_countdown(self, seconds: int) -> None:
        try:
            for remaining in range(seconds, 0, -1):
                self.state["ttcActive"] = remaining
                self._broadcast_changes()
                await asyncio.sleep(1)
        finally:
            self.state["ttcActive"] = 0
        self._move("Closing", "Closed")

    def set_light(self, on: bool) -> None:
        """Switch the opener's light."""
        if self.state.get("garageLightOn") == on:
            # "Light already on; ignored request", reported again all the same.
            self._last_reported.pop("garageLightOn", None)
        self.state["garageLightOn"] = on
        self._broadcast_changes()

    def set_lock(self, locked: bool) -> None:
        """Lock out or enable the remotes."""
        wanted = "Disabled" if locked else "Enabled"
        if self.state.get("garageLockState") == wanted:
            self._last_reported.pop("garageLockState", None)
        self.state["garageLockState"] = wanted
        self._broadcast_changes()

    def set_lock_state(self, lock_state: str) -> None:
        """Set the remotes state at once, any of the firmware's four values."""
        if lock_state not in LOCK_STATES:
            raise ValueError(f"unknown lock state {lock_state!r}")
        self.state["garageLockState"] = lock_state
        self._broadcast_changes()

    def set_motion(self, motion: bool) -> None:
        """Set the motion flag."""
        self.state["garageMotion"] = motion
        self._broadcast_changes()

    def set_obstructed(self, obstructed: bool) -> None:
        """Set the obstruction flag."""
        self.state["garageObstructed"] = obstructed
        self._broadcast_changes()

    def set_vehicle(self, status: str, distance: int | None = None) -> None:
        """Set the vehicle status at once: Away, Arriving, Departing, Parked."""
        if status not in VEHICLE_STATES:
            raise ValueError(f"unknown vehicle status {status!r}")
        if self._vehicle_task is not None:
            self._vehicle_task.cancel()
            self._vehicle_task = None
        self.state["vehicleStatus"] = status
        if "vehicleDetected" in self.state:
            self.state["vehicleDetected"] = status in ("Arriving", "Parked")
        if distance is not None:
            self.state["vehicleDist"] = distance
        self._vehicle_status_change = True
        self._broadcast_changes()

    def set_vehicle_detected(self, detected: bool | None) -> None:
        """Set the firmware's vehicle flag alone (None: firmware without the flag).

        This is what firmware up to 3.5.6 does when its status word goes stale:
        the detection changes and is announced, the word stays.
        """
        if detected is None:
            self.state.pop("vehicleDetected", None)
            return
        self.state["vehicleDetected"] = detected
        self._vehicle_status_change = True
        self._broadcast_changes()

    def vehicle_arrive(self) -> None:
        """A vehicle drives in: Arriving, a few seconds later Parked."""
        self._vehicle_sequence("Arriving", "Parked", 120)

    def vehicle_depart(self) -> None:
        """The vehicle leaves: Departing, a few seconds later Away."""
        self._vehicle_sequence("Departing", "Away", 260)

    def _vehicle_sequence(self, first: str, then: str, distance: int) -> None:
        self.set_vehicle(first, distance)
        self._vehicle_task = asyncio.get_running_loop().create_task(self._vehicle_settle(then))

    async def _vehicle_settle(self, then: str) -> None:
        await asyncio.sleep(self.vehicle_motion_time)
        self._vehicle_task = None
        self.state["vehicleStatus"] = then
        if "vehicleDetected" in self.state:
            self.state["vehicleDetected"] = then in ("Arriving", "Parked")
        self._vehicle_status_change = True
        self._broadcast_changes()

    def set_distance(self, centimetres: int) -> None:
        """Set the measured distance. It is only sent with the next heartbeat."""
        self.state["vehicleDist"] = centimetres

    def set_rssi(self, dbm: int) -> None:
        """Set the Wi-Fi signal. It is only sent with the next heartbeat."""
        self.state["wifiRSSI"] = f"{dbm} dBm, Channel 6"

    def set_password(self, password: str | None) -> None:
        """Switch the web password on (a text) or off (None)."""
        self.password = password
        self.state["passwordRequired"] = password is not None

    def drop_streams(self) -> None:
        """Close every event stream and forget the channels."""
        for sub in self.subscriptions:
            if sub.client_ip is not None:
                self._remove_subscription(sub)
        self.subscription_count = 0

    def take_all_channels(self) -> None:
        """Hand every free channel to a client that never listens.

        This is what the firmware ends up with when pages subscribe and never
        open their stream: the channels stay taken until it restarts.
        """
        for number, sub in enumerate(self.subscriptions):
            if sub.client_ip is None:
                sub.client_ip = "192.0.2.99"
                sub.client_uuid = f"ghost-{number}"
                sub.connected = False
                self.subscription_count += 1

    def free_ghost_channels(self) -> None:
        """Give back the channels take_all_channels() took."""
        for sub in self.subscriptions:
            if sub.client_uuid.startswith("ghost-"):
                self._remove_subscription(sub)

    def set_silent(self, silent: bool) -> None:
        """Stop answering: connections are accepted, nothing comes back."""
        self.silent = silent

    async def set_offline(self, offline: bool) -> None:
        """Stop listening and cut every connection, or come back."""
        if offline and not self.offline:
            self.offline = True
            await self._close_listener()
            self.drop_streams()
        elif not offline and self.offline:
            await self.start()

    async def reboot(self, down_for: float = 0.0) -> None:
        """Go away and come back with upTime at zero, as after a restart."""
        await self.set_offline(True)
        if down_for:
            await asyncio.sleep(down_for)
        self._boot = time.monotonic()
        self._door_update_at = self._door_open_at = self._door_close_at = self._boot
        self._snonce = self._sopaque = ""
        self._remember_reported()
        await self.set_offline(False)

    @property
    def connected_channels(self) -> list[int]:
        """Channels with an open event stream."""
        return [
            number
            for number, sub in enumerate(self.subscriptions)
            if sub.connected and sub.client_connected()
        ]

    @property
    def taken_channels(self) -> list[int]:
        """Channels that are handed out, listening or not."""
        return [n for n, sub in enumerate(self.subscriptions) if sub.client_ip is not None]

    # ------------------------------------------------------------------
    # status and events
    # ------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        """The status answer, as build_status_json() fills it."""
        now = time.monotonic()
        status = dict(self.state)
        dynamic = {
            "upTime": self.up_time(),
            "doorUpdateAt": int((now - self._door_update_at) * 1000),
            "doorOpenAt": int((now - self._door_open_at) * 1000),
            "doorCloseAt": int((now - self._door_close_at) * 1000),
            "serverTime": int(time.time()),
        }
        for key, value in dynamic.items():
            if key in status:
                status[key] = value
        # The firmware leaves the durations out while they are zero.
        for key, history in (("openDuration", "openHistory"), ("closeDuration", "closeHistory")):
            if not status.get(key):
                status.pop(key, None)
                status.pop(history, None)
        if not status.get("distanceSensor"):
            for key in ("vehicleStatus", "vehicleDist", "assistLaser"):
                status.pop(key, None)
        return status

    def _remember_reported(self) -> None:
        self._last_reported = {k: self.state.get(k) for k in _WATCHED_KEYS}
        self._last_door_state = self.state.get("garageDoorState")

    def _broadcast_changes(self) -> None:
        """What web_loop() does: send the keys that changed to every channel."""
        now = time.monotonic()
        changed: dict[str, Any] = {}
        door = self.state.get("garageDoorState")
        if door != self._last_door_state:
            self._last_door_state = door
            self._door_update_at = now
            if door == "Open":
                self._door_open_at = now
            if door == "Closed":
                self._door_close_at = now
            changed["doorUpdateAt"] = int((now - self._door_update_at) * 1000)
            changed["doorOpenAt"] = int((now - self._door_open_at) * 1000)
            changed["doorCloseAt"] = int((now - self._door_close_at) * 1000)
        if self.state.get("distanceSensor") and self._vehicle_status_change:
            self._vehicle_status_change = False
            changed["vehicleStatus"] = self.state.get("vehicleStatus")
            if "vehicleDetected" in self.state:
                changed["vehicleDetected"] = self.state["vehicleDetected"]
        for key in _WATCHED_KEYS:
            if key not in self.state:
                continue
            if key not in self._last_reported or self._last_reported[key] != self.state[key]:
                self._last_reported[key] = self.state[key]
                changed[key] = self.state[key]
        if not changed:
            return
        changed["upTime"] = self.up_time()
        self._sse_broadcast(firmware_json(changed, one_line=True))

    def _sse_broadcast(self, data: str) -> None:
        """SSEBroadcastState() for a status message."""
        if self.silent or self.subscription_count == 0:
            return
        for sub in self.subscriptions:
            if not sub.connected:
                continue
            if sub.client_connected():
                self._sse_write(sub, "message", data)
            else:
                self._remove_subscription(sub)

    def _sse_write(self, sub: _Subscription, event: str, data: str) -> None:
        assert sub.writer is not None
        sub.writer.write(f"event: {event}\ndata: {data}\n\n".encode())
        sub.events_sent += 1

    def send_raw_event(self, text: str) -> None:
        """Write any text to every open stream. For tests of odd input."""
        for sub in self.subscriptions:
            if sub.connected and sub.client_connected():
                assert sub.writer is not None
                sub.writer.write(text.encode())

    def _remove_subscription(self, sub: _Subscription) -> None:
        """removeSSEsubscription()."""
        if self.subscription_count > 0:
            self.subscription_count -= 1
        if sub.heartbeat_task is not None:
            if sub.heartbeat_task is not asyncio.current_task():
                sub.heartbeat_task.cancel()
            sub.heartbeat_task = None
        if sub.writer is not None:
            sub.writer.close()
        sub.writer = None
        sub.client_ip = None
        sub.client_uuid = ""
        sub.connected = False

    async def _heartbeat_loop(self, sub: _Subscription) -> None:
        """The Ticker of one channel, calling SSEheartbeat()."""
        while True:
            await asyncio.sleep(sub.heartbeat_interval * self.heartbeat_unit)
            if self.silent:
                continue
            if sub.client_ip is None:
                return
            if not sub.connected:
                sub.fail_count += 1
                if sub.fail_count > 5:
                    self._remove_subscription(sub)
                    return
                continue
            if not sub.client_connected():
                self._remove_subscription(sub)
                return
            beat: dict[str, Any] = {
                "upTime": self.up_time(),
                "freeHeap": self.state.get("freeHeap", 0),
                "minHeap": self.state.get("minHeap", 0),
            }
            distance = self.state.get("vehicleDist")
            if self.state.get("distanceSensor") and distance != self._last_heartbeat_distance:
                self._last_heartbeat_distance = distance
                beat["vehicleDist"] = distance
            rssi = self.state.get("wifiRSSI")
            if rssi != self._last_heartbeat_rssi:
                self._last_heartbeat_rssi = rssi
                beat["wifiRSSI"] = rssi
            self._sse_write(sub, "message", firmware_json(beat, one_line=True))

    # ------------------------------------------------------------------
    # the web server
    # ------------------------------------------------------------------
    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._writers.add(writer)
        keep_open = False
        try:
            request = await self._read_request(reader)
            if request is None:
                return
            self.requests.append(request)
            if self.silent:
                # Not answering: wait until the other side gives up.
                await reader.read()
                return
            sse = request.method == "GET" and self._is_channel_path(request.path)
            if not sse:
                self.in_flight += 1
                self.max_in_flight = max(self.max_in_flight, self.in_flight)
            try:
                if self.latency:
                    await asyncio.sleep(self.latency)
                keep_open = await self._dispatch(request, reader, writer)
            finally:
                if not sse:
                    self.in_flight -= 1
        except ConnectionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError:
            pass
        finally:
            if not keep_open:
                self._writers.discard(writer)
                writer.close()

    async def _read_request(self, reader: asyncio.StreamReader) -> Request | None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError:
            return None
        lines = head.decode("latin-1").split("\r\n")
        try:
            method, target, _version = lines[0].split(" ", 2)
        except ValueError:
            return None
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                name, value = line.split(":", 1)
                headers[name.strip().lower()] = value.strip()
        length = int(headers.get("content-length", "0") or 0)
        body = await reader.readexactly(length) if length else b""
        parts = urlsplit(target)
        content_type = headers.get("content-type", "")
        return Request(
            method=method,
            path=parts.path,
            query=parse_qsl(parts.query, keep_blank_values=True),
            form=self._parse_form(content_type, body),
            headers=headers,
            content_type=content_type,
            body=body,
        )

    @staticmethod
    def _parse_form(content_type: str, body: bytes) -> list[tuple[str, str]]:
        """Read a POST body the way the ESP32 web server does (Parsing.cpp)."""
        lowered = content_type.lower()
        if lowered.startswith("application/x-www-form-urlencoded"):
            return parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True)
        if not lowered.startswith("multipart/"):
            return []
        # boundary = everything after the first "=", quotes removed.
        boundary = content_type[content_type.find("=") + 1 :].replace('"', "")
        lines = body.decode("utf-8", "replace").split("\r\n")
        args: list[tuple[str, str]] = []
        if lines[0] != "--" + boundary:
            # _parseForm() gives up when the body does not begin with the boundary.
            return args
        index = 0
        while index < len(lines):
            if lines[index] != "--" + boundary:
                index += 1
                continue
            index += 1
            # The line after the boundary must be Content-Disposition.
            if index >= len(lines) or lines[index][:19].lower() != "content-disposition":
                continue
            disposition = lines[index]
            name_start = disposition.find("=")
            if name_start == -1:
                continue
            name = disposition[name_start + 2 :]
            if "=" in name:
                # a file upload, not ours
                continue
            name = name[:-1]
            index += 1
            while index < len(lines) and lines[index] != "":
                index += 1  # skip the other part headers
            index += 1
            value_lines: list[str] = []
            while index < len(lines) and not lines[index].startswith("--" + boundary):
                value_lines.append(lines[index])
                index += 1
            args.append((name, "\n".join(value_lines)))
        return args

    @staticmethod
    def _is_channel_path(path: str) -> bool:
        return path.startswith("/rest/events/") and path != "/rest/events/subscribe"

    async def _dispatch(
        self, request: Request, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> bool:
        """handle_everything(). Returns True when the connection stays open."""
        path, method = request.path, request.method
        if path.startswith("/__fake__/"):
            return await self._handle_control(request, writer)
        if path in DANGEROUS_PATHS:
            self.violations.append(f"{method} {path}")
            self._send(request, writer, 200, "text/plain", "The pretend device ignored this.\n")
            return False
        if path == "/status.json" and method == "GET":
            self.state["webRequests"] = int(self.state.get("webRequests", 0)) + 1
            # handle_status(): last_reported_garage_door = garage_door
            self._remember_reported()
            self._send(
                request,
                writer,
                200,
                "application/json",
                firmware_json(self.status()),
                {"Cache-Control": "no-cache, no-store"},
            )
            return False
        if path == "/auth" and method == "GET":
            if not self._authenticate(request, writer):
                return False
            self._send(request, writer, 200, "text/plain", "Authenticated")
            return False
        if path == "/setgdo" and method == "POST":
            self._handle_setgdo(request, writer)
            return False
        if path == "/rest/events/subscribe" and method == "GET":
            self._handle_subscribe(request, writer)
            return False
        if method == "GET" and self._is_channel_path(path):
            digits = path[len("/rest/events/") :]
            # atoi(): leading digits, anything else is 0
            number = int(digits) if digits.isdigit() else 0
            if number < SSE_MAX_CHANNELS:
                return self._handle_channel(number, request, reader, writer)
        self._send(request, writer, 404, "text/plain", "404: Not Found\n")
        return False

    def _send(
        self,
        request: Request,
        writer: asyncio.StreamWriter,
        code: int,
        content_type: str,
        body: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        """WebServer::send(): CRLF lines, a length, and the connection is closed."""
        reasons = {
            200: "OK",
            400: "Bad Request",
            401: "Unauthorized",
            404: "Not Found",
            503: "Service Unavailable",
        }
        raw = body.encode("utf-8")
        head = [f"HTTP/1.1 {code} {reasons.get(code, 'OK')}", f"Content-Type: {content_type}"]
        head += [f"{name}: {value}" for name, value in (headers or {}).items()]
        head += [f"Content-Length: {len(raw)}", "Connection: close", "", ""]
        writer.write("\r\n".join(head).encode("latin-1") + raw)
        request.status = code

    def _authenticate(self, request: Request, writer: asyncio.StreamWriter) -> bool:
        """The AUTHENTICATE() macro: digest login when a password is required."""
        if self.password is None:
            return True
        if self._digest_ok(request):
            request.authenticated = True
            return True
        # requestAuthentication(DIGEST_AUTH, www_realm): new nonce, new opaque.
        self._snonce = secrets.token_hex(16)
        self._sopaque = secrets.token_hex(16)
        self.auth_challenges += 1
        challenge = (
            f'Digest realm="{REALM}", qop="auth", nonce="{self._snonce}", opaque="{self._sopaque}"'
        )
        self._send(request, writer, 401, "text/html", "", {"WWW-Authenticate": challenge})
        return False

    def _digest_ok(self, request: Request) -> bool:
        """WebServer::authenticate() of the ESP32 Arduino core, digest branch."""
        auth_req = request.headers.get("authorization", "")
        if not auth_req.startswith("Digest"):
            return False
        auth_req = auth_req[7:]
        username = _extract_param(auth_req, 'username="', '"')
        realm = _extract_param(auth_req, 'realm="', '"')
        uri = _extract_param(auth_req, 'uri="', '"')
        if not username:
            return False
        # ratgdoAuthenticate() hands back the stored password whatever the
        # user name is; the hash is made with the name the client sent.
        ha1 = md5_hex(f"{username}:{realm}:{self.password}")
        nonce = _extract_param(auth_req, 'nonce="', '"')
        response = _extract_param(auth_req, 'response="', '"')
        opaque = _extract_param(auth_req, 'opaque="', '"')
        if not (realm and response and nonce and uri and opaque):
            return False
        if opaque != self._sopaque or nonce != self._snonce or realm != REALM:
            return False
        with_qop = "qop=auth" in auth_req or 'qop="auth"' in auth_req
        ha2 = md5_hex(f"{request.method}:{uri}")
        if with_qop:
            count = _extract_param(auth_req, "nc=", ",")
            cnonce = _extract_param(auth_req, 'cnonce="', '"')
            expected = md5_hex(f"{ha1}:{nonce}:{count}:{cnonce}:auth:{ha2}")
        else:
            expected = md5_hex(f"{ha1}:{nonce}:{ha2}")
        return response == expected

    def _handle_setgdo(self, request: Request, writer: asyncio.StreamWriter) -> None:
        """handle_setgdo(), cut down to the three command keys."""
        args = request.args
        if not (len(args) == 1 and args[0][0] == "timeZone") and not self._authenticate(
            request, writer
        ):
            return
        error = False
        for key, value in args:
            if key not in COMMAND_KEYS:
                # A setting, a reset, an update ... the real firmware would act on it.
                self.violations.append(f"POST /setgdo {key}={value}")
                error = True
                break
            self.commands.append((key, value))
            wanted = _atoi(value) == 1
            if key == "garageDoorState":
                if wanted:
                    self.open_door()
                elif _atoi(value) == 2 and self.knows_stop():
                    self.stop_request()
                else:
                    # Up to 3.4.4 anything but "1" closes, "2" included.
                    self.close_door()
            elif key == "garageLightOn":
                self.set_light(wanted)
            elif key == "garageLockState":
                self.set_lock(wanted)
        if error:
            self._send(request, writer, 400, "text/plain", "400: Bad Request, invalid argument\n")
            return
        self._send(request, writer, 200, "text/html", "<p>Success.</p>")

    def _handle_subscribe(self, request: Request, writer: asyncio.StreamWriter) -> None:
        """handle_subscribe(), line by line."""
        args = request.query
        if self.subscription_count == SSE_MAX_CHANNELS:
            self._send(request, writer, 404, "text/plain", "404: Not Found\n")
            return
        if len(args) < 1:
            self._send(request, writer, 400, "text/plain", "400: Bad Request, missing argument\n")
            return
        id_index = 0
        log_viewer = False
        heartbeat_index = -1
        for index, (name, _value) in enumerate(args):
            if name == "id":
                id_index = index
            elif name == "log":
                log_viewer = True
            elif name == "heartbeat":
                heartbeat_index = index
        client_uuid = args[id_index][1]

        found_existing = False
        channel = SSE_MAX_CHANNELS
        for number, sub in enumerate(self.subscriptions):
            if sub.client_uuid == client_uuid:
                channel = number
                if sub.connected:
                    # Already listening: closed down, a new one is made below.
                    self._remove_subscription(sub)
                    break
                found_existing = True
                break
        if not found_existing:
            channel = SSE_MAX_CHANNELS
            for number, sub in enumerate(self.subscriptions):
                if sub.client_ip is None:
                    channel = number
                    break
            if channel < SSE_MAX_CHANNELS:
                self.subscription_count += 1
        if channel >= SSE_MAX_CHANNELS:
            self._send(request, writer, 503, "text/plain", "No free subscription slots available")
            return

        heartbeat_interval = 1
        if heartbeat_index >= 0:
            wanted = _atoi(args[heartbeat_index][1])
            if wanted < 0 or wanted > 60:
                self._send(
                    request, writer, 400, "text/plain", "Invalid heartbeat interval (0 - 60)"
                )
                return
            heartbeat_interval = wanted

        sub = self.subscriptions[channel]
        if sub.heartbeat_task is not None:
            sub.heartbeat_task.cancel()
        peer = writer.get_extra_info("peername")
        sub.client_ip = peer[0] if peer else "127.0.0.1"
        sub.writer = None
        sub.heartbeat_task = None
        sub.connected = False
        sub.fail_count = 0
        sub.client_uuid = client_uuid
        sub.log_viewer = log_viewer
        sub.heartbeat_interval = heartbeat_interval
        sub.events_sent = 0
        self._send(
            request,
            writer,
            200,
            "text/plain",
            f"/rest/events/{channel}",
            {"Cache-Control": "no-cache, no-store"},
        )

    def _handle_channel(
        self,
        channel: int,
        request: Request,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> bool:
        """SSEHandler(). Returns True when the connection became a stream."""
        args = request.query
        if len(args) != 1:
            self._send(request, writer, 400, "text/plain", "400: Bad Request, missing argument\n")
            return False
        sub = self.subscriptions[channel]
        # v3.4.4 takes over the connection before it checks the client id.
        previous = sub.writer
        sub.writer = writer
        if sub.client_uuid != args[0][1]:
            if previous is not None:
                previous.close()
            self._send(request, writer, 404, "text/plain", "404: Not Found\n")
            return False
        if previous is not None and previous is not writer:
            previous.close()
        writer.write(SSE_HEAD)
        request.status = 200
        sub.connected = True
        sub.fail_count = 0
        if sub.heartbeat_task is not None:
            sub.heartbeat_task.cancel()
            sub.heartbeat_task = None
        if sub.heartbeat_interval:
            sub.heartbeat_task = asyncio.get_running_loop().create_task(self._heartbeat_loop(sub))
        watcher = asyncio.get_running_loop().create_task(self._watch_stream(reader, writer))
        self._tasks.add(watcher)
        watcher.add_done_callback(self._tasks.discard)
        return True

    async def _watch_stream(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Notice that the listener closed its side. The firmware only finds
        out at the next heartbeat or broadcast; closing our side here is what
        makes `client.connected()` false by then.
        """
        try:
            with contextlib.suppress(ConnectionError, asyncio.IncompleteReadError):
                await reader.read()
        finally:
            self._writers.discard(writer)
            writer.close()

    # ------------------------------------------------------------------
    # steering from the command line
    # ------------------------------------------------------------------
    async def _handle_control(self, request: Request, writer: asyncio.StreamWriter) -> bool:
        command = request.body.decode("utf-8", "replace")
        # The answer is written first: "offline" and "reboot" cut connections.
        try:
            answer, later = self._control_plan(command)
        except (ValueError, IndexError) as err:
            answer, later = f"error: {err}\n", None
        self._send(request, writer, 200, "text/plain", answer)
        with contextlib.suppress(ConnectionError):
            await writer.drain()
        if later is not None:
            writer.close()
            self._writers.discard(writer)
            await later()
        return False

    def _control_plan(self, command: str) -> tuple[str, Any]:
        """Run a command; return the answer and what to do after answering."""
        words = command.split()
        if words[:1] == ["offline"]:
            offline = _on_off(words[1])

            async def later() -> None:
                await self.set_offline(offline)

            return "ok\n", later
        if words[:1] == ["reboot"]:

            async def later_reboot() -> None:
                await self.reboot(down_for=3.0)

            return "ok\n", later_reboot
        return self.control(command), None

    def control(self, command: str) -> str:
        """Run one steering command (see HELP) and return the answer text."""
        words = command.split()
        if not words or words[0] == "help":
            return HELP
        verb, rest = words[0], words[1:]
        if verb == "door":
            if rest[0] == "open":
                self.open_door()
            elif rest[0] == "close":
                self.close_door()
            elif rest[0] == "stop":
                self.stop_door()
            elif rest[0] == "state":
                self.set_door_state(rest[1].capitalize())
            else:
                raise ValueError("door open | close | stop | state <State>")
        elif verb == "light":
            self.set_light(_on_off(rest[0]))
        elif verb == "lock":
            if rest[0] == "state":
                self.set_lock_state(rest[1].capitalize())
            else:
                self.set_lock(_on_off(rest[0]))
        elif verb == "motion":
            self.set_motion(_on_off(rest[0]))
        elif verb == "obstruction":
            self.set_obstructed(_on_off(rest[0]))
        elif verb == "vehicle":
            if rest[0] == "arrive":
                self.vehicle_arrive()
            elif rest[0] == "depart":
                self.vehicle_depart()
            else:
                self.set_vehicle(rest[0].capitalize())
        elif verb == "detected":
            self.set_vehicle_detected({"on": True, "off": False, "none": None}[rest[0]])
        elif verb == "firmware":
            self.state["firmwareVersion"] = rest[0]
        elif verb == "distance":
            self.set_distance(int(rest[0]))
        elif verb == "rssi":
            self.set_rssi(int(rest[0]))
        elif verb == "drop":
            self.drop_streams()
        elif verb == "channels" and rest[:1] == ["fill"]:
            self.take_all_channels()
        elif verb == "channels" and rest[:1] == ["free"]:
            self.free_ghost_channels()
        elif verb == "silent":
            self.set_silent(_on_off(rest[0]))
        elif verb == "password":
            self.set_password(None if rest[0] == "off" else rest[0])
        elif verb == "ttc":
            self.state["TTCseconds"] = int(rest[0])
        elif verb == "remove":
            self.state.pop(rest[0], None)
        elif verb == "set":
            self.state[rest[0]] = json.loads(" ".join(rest[1:]))
            self._broadcast_changes()
        elif verb == "status":
            return firmware_json(self.status()) + "\n"
        elif verb == "channels":
            return self._channels_text()
        elif verb == "requests":
            return "".join(
                f"{r.status} {r.method} {r.path} {dict(r.args)}\n" for r in self.requests[-40:]
            )
        elif verb == "violations":
            return "".join(f"{v}\n" for v in self.violations) or "none\n"
        else:
            raise ValueError(f"unknown command {verb!r}, try: help")
        return "ok\n"

    def _channels_text(self) -> str:
        lines = [f"counted as taken: {self.subscription_count} of {SSE_MAX_CHANNELS}\n"]
        for number, sub in enumerate(self.subscriptions):
            if sub.client_ip is None:
                lines.append(f"{number}: free\n")
            else:
                listening = (
                    "listening" if sub.connected and sub.client_connected() else "not listening"
                )
                lines.append(
                    f"{number}: {sub.client_uuid} {listening}, heartbeat {sub.heartbeat_interval} s,"
                    f" {sub.events_sent} events\n"
                )
        return "".join(lines)


def _atoi(text: str) -> int:
    """C's atoi(): the leading number, 0 when there is none."""
    text = text.strip()
    digits = ""
    for position, char in enumerate(text):
        if char.isdigit() or (position == 0 and char in "+-"):
            digits += char
        else:
            break
    try:
        return int(digits)
    except ValueError:
        return 0


def _on_off(word: str) -> bool:
    if word in ("on", "1", "true", "yes"):
        return True
    if word in ("off", "0", "false", "no"):
        return False
    raise ValueError(f"expected on or off, got {word!r}")


# ----------------------------------------------------------------------
# command line
# ----------------------------------------------------------------------
async def _send_control(host: str, port: int, command: str) -> str:
    reader, writer = await asyncio.open_connection(host, port)
    body = command.encode("utf-8")
    writer.write(
        b"POST /__fake__/control HTTP/1.1\r\nHost: fake\r\nContent-Type: text/plain\r\n"
        + f"Content-Length: {len(body)}\r\n\r\n".encode()
        + body
    )
    await writer.drain()
    answer = await reader.read()
    writer.close()
    return answer.split(b"\r\n\r\n", 1)[-1].decode("utf-8", "replace")


async def _console(fake: FakeRatgdo) -> None:
    """Read steering commands from the terminal the pretend device runs in."""
    loop = asyncio.get_running_loop()
    while True:
        line = await loop.run_in_executor(None, sys.stdin.readline)
        if not line:
            return
        command = line.strip()
        if not command:
            continue
        try:
            words = command.split()
            if words[0] == "offline":
                await fake.set_offline(_on_off(words[1]))
                print("ok")
            elif words[0] == "reboot":
                await fake.reboot(down_for=3.0)
                print("ok")
            else:
                print(fake.control(command), end="")
        except (ValueError, IndexError) as err:
            print(f"error: {err}")


async def _serve(args: argparse.Namespace) -> None:
    status = None
    if args.status_file:
        with open(args.status_file, encoding="utf-8") as handle:
            status = json.load(handle)
    fake = FakeRatgdo(
        host=args.host,
        port=args.port,
        username=args.username,
        password=args.password,
        travel_time=args.travel_time,
        latency=args.latency,
        status=status,
    )
    if args.ttc:
        fake.state["TTCseconds"] = args.ttc
    await fake.start()
    login = f"password on, user {args.username}" if args.password else "password off"
    print(f"Pretend ratgdo (firmware {FIRMWARE_VERSION}) at {fake.url}, {login}.", flush=True)
    print(
        f"Steer it from another terminal:  python {sys.argv[0]} --port {fake.port} ctl help",
        flush=True,
    )
    if sys.stdin.isatty():
        print("Or type a command here (help). Ctrl-C stops it.")
        await _console(fake)
    else:
        await asyncio.Event().wait()


def main() -> None:
    """Run the pretend device, or send one steering command to a running one."""
    parser = argparse.ArgumentParser(
        description="A pretend ratgdo (HomeKit firmware 3.4.4 web interface) for the bench."
    )
    parser.add_argument(
        "--host", default="127.0.0.1", help="address to listen on (default: this Mac only)"
    )
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--username", default="admin")
    parser.add_argument("--password", default=None, help="switch the web password on")
    parser.add_argument(
        "--travel-time", type=float, default=4.0, help="seconds the door takes to move"
    )
    parser.add_argument("--latency", type=float, default=0.1, help="seconds every answer takes")
    parser.add_argument("--ttc", type=int, default=0, help="time-to-close delay in seconds")
    parser.add_argument("--status-file", default=None, help="a status.json to start from")
    parser.add_argument("command", nargs="*", help="ctl <words>: steer a running pretend device")
    args = parser.parse_args()

    if args.command:
        if args.command[0] != "ctl":
            parser.error("the only command is: ctl <words>, for example: ctl door open")
        print(asyncio.run(_send_control(args.host, args.port, " ".join(args.command[1:]))), end="")
        return
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_serve(args))


if __name__ == "__main__":
    main()
