"""Talks to the web interface of the ratgdo HomeKit firmware.

This is the interface the device's own web page uses (ratgdo/homekit-ratgdo32,
src/web.cpp and src/www/functions.js, read at tag v3.4.4). It is not a
published API. Everything this module may ask of the device is listed here, in
one place:

    GET  /status.json                  the whole state; never needs a login
    GET  /auth                         checks the login
    POST /setgdo                       one of three keys, value "0" or "1"
    GET  /rest/events/subscribe?id=..  asks for an event channel
    GET  /rest/events/<n>?id=..        the event stream of that channel

Nothing else is ever sent. `/setgdo` also takes every setting of the device,
a factory reset and the firmware update handshake; `SETGDO_ALLOWED` is the
allow-list that keeps those out, and `ALLOWED_PATHS` does the same for the
addresses (`/reset` un-pairs HomeKit, `/reboot`, `/update`, `/setssid`,
`/wifiap` are never called).

The module does not import Home Assistant; it only needs an aiohttp session.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import hashlib
import json
import logging
import re
import secrets
from types import MappingProxyType
from typing import Any, Final

import aiohttp
from yarl import URL

_LOGGER = logging.getLogger(__name__)

PATH_STATUS: Final = "/status.json"
PATH_AUTH: Final = "/auth"
PATH_SETGDO: Final = "/setgdo"
PATH_SUBSCRIBE: Final = "/rest/events/subscribe"

# The only fixed addresses this client may request.
ALLOWED_PATHS: Final = frozenset({PATH_STATUS, PATH_AUTH, PATH_SETGDO, PATH_SUBSCRIBE})
# The only shape an event channel address may have. The device hands the
# address out; it is checked against this before it is used.
_CHANNEL_PATH: Final = re.compile(r"/rest/events/[0-9]{1,3}")

SETGDO_DOOR: Final = "garageDoorState"
SETGDO_LIGHT: Final = "garageLightOn"
SETGDO_LOCK: Final = "garageLockState"
SETGDO_DOOR_STOP: Final = "2"
# The first firmware whose /setgdo takes garageDoorState=2 as "stop" (and
# ignores it while the door is not moving). Before it, anything but "1"
# closes the door, so a stop must never be sent to older firmware.
STOP_FIRST_FIRMWARE: Final = (3, 4, 5)

# THE allow-list for POST /setgdo: key -> the values that may be sent.
# garageDoorState: "1" opens, "0" closes. "2" stops, but only from firmware
# 3.4.5 on: before it, anything but "1" closes. So "2" is not in this list;
# checked_command() lets it through only with such a firmware version in hand.
# garageLightOn: "1" on, else off. garageLockState: "1" locks the remotes out,
# else enables them.
SETGDO_ALLOWED: Final[Mapping[str, frozenset[str]]] = MappingProxyType(
    {
        SETGDO_DOOR: frozenset({"0", "1"}),
        SETGDO_LIGHT: frozenset({"0", "1"}),
        SETGDO_LOCK: frozenset({"0", "1"}),
    }
)

# A status answer is about 2 kB (the firmware's buffer is 2560 bytes).
_MAX_BODY: Final = 64 * 1024
_MAX_EVENT: Final = 64 * 1024


class RatgdoError(Exception):
    """Something went wrong talking to the device."""


class RatgdoConnectionError(RatgdoError):
    """The device did not answer, or the connection broke."""


class RatgdoResponseError(RatgdoError):
    """The device answered, but not with what was expected."""

    def __init__(self, message: str, status: int | None = None) -> None:
        """Keep the HTTP status when there is one."""
        super().__init__(message)
        self.status = status


class RatgdoAuthError(RatgdoError):
    """The device asked for a login and did not accept what it got."""


class RatgdoForbiddenError(RatgdoError, ValueError):
    """The integration tried to send something that is not on the allow-lists."""


def checked_path(path: str) -> str:
    """Return `path` if this client may request it, raise otherwise."""
    if path in ALLOWED_PATHS or _CHANNEL_PATH.fullmatch(path):
        return path
    raise RatgdoForbiddenError(f"not an address this integration may request: {path!r}")


_VERSION: Final = re.compile(r"([0-9]{1,4})\.([0-9]{1,4})\.([0-9]{1,4})")


def firmware_stops(firmware: Any) -> bool:
    """True if this firmware version takes garageDoorState=2 as "stop".

    Only a plain "x.y.z" at or above STOP_FIRST_FIRMWARE counts. Anything
    else (missing, unreadable, older) is taken as firmware on which "2" would
    close the door.
    """
    if not isinstance(firmware, str) or (match := _VERSION.fullmatch(firmware)) is None:
        return False
    return tuple(int(part) for part in match.groups()) >= STOP_FIRST_FIRMWARE


def checked_command(key: str, value: str, firmware: str | None = None) -> tuple[str, str]:
    """Return `(key, value)` if it may be sent to /setgdo, raise otherwise.

    `firmware` is the device's firmware version; it is needed for the stop.
    """
    if key == SETGDO_DOOR and value == SETGDO_DOOR_STOP:
        if firmware_stops(firmware):
            return key, value
        raise RatgdoForbiddenError(
            f"stop is only sent to firmware 3.4.5 or later (older firmware closes the door on it),"
            f" not to {firmware!r}"
        )
    allowed = SETGDO_ALLOWED.get(key)
    if allowed is None:
        raise RatgdoForbiddenError(f"not a /setgdo key this integration may send: {key!r}")
    if not isinstance(value, str) or value not in allowed:
        raise RatgdoForbiddenError(f"not a value this integration may send for {key}: {value!r}")
    return key, value


def encode_form(key: str, value: str) -> tuple[bytes, str]:
    """Encode one form field the way the device's own page sends it.

    The page posts a browser `FormData`, which travels as multipart/form-data
    with nothing but a Content-Disposition line in each part. The same bytes
    are built here by hand: the ESP32 web server wants Content-Disposition as
    the first line of a part and takes the boundary as everything after the
    first "=" of the Content-Type, and aiohttp's own multipart writer puts a
    Content-Type line first.
    """
    boundary = "----HomeAssistantFormBoundary" + secrets.token_hex(8)
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{key}"\r\n'
        "\r\n"
        f"{value}\r\n"
        f"--{boundary}--\r\n"
    )
    return body.encode("ascii"), f"multipart/form-data; boundary={boundary}"


# ---------------------------------------------------------------------------
# HTTP digest login (RFC 2617, MD5), written out here because it is small and
# because the ESP32 web server reads the Authorization header in its own way.
# ---------------------------------------------------------------------------
_CHALLENGE_PARAM: Final = re.compile(r'(\w+)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^\s,]+))')


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8"), usedforsecurity=False).hexdigest()


def _quote(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


@dataclass(slots=True)
class DigestChallenge:
    """What the device sent in `WWW-Authenticate: Digest ...`."""

    realm: str
    nonce: str
    opaque: str | None
    qop_auth: bool
    nonce_count: int = 0


def parse_digest_challenge(header_values: list[str]) -> DigestChallenge | None:
    """Find a digest challenge this client can answer (MD5, qop auth or none)."""
    for header in header_values:
        scheme, _, rest = header.strip().partition(" ")
        if scheme.lower() != "digest":
            continue
        params: dict[str, str] = {}
        for match in _CHALLENGE_PARAM.finditer(rest):
            quoted, bare = match.group(2), match.group(3)
            value = re.sub(r"\\(.)", r"\1", quoted) if quoted is not None else bare
            params[match.group(1).lower()] = value
        if not params.get("realm") or not params.get("nonce"):
            continue
        if params.get("algorithm", "MD5").upper() != "MD5":
            continue
        qop = [item.strip().lower() for item in params.get("qop", "").split(",") if item.strip()]
        if qop and "auth" not in qop:
            continue
        return DigestChallenge(
            realm=params["realm"],
            nonce=params["nonce"],
            opaque=params.get("opaque"),
            qop_auth=bool(qop),
        )
    return None


def digest_authorization(
    username: str,
    password: str,
    method: str,
    uri: str,
    challenge: DigestChallenge,
    cnonce: str | None = None,
) -> str:
    """Build the Authorization header that answers `challenge`.

    The fields are in the order curl uses. The order matters to the ESP32 web
    server: it searches the header for the text `nonce="`, which is also the
    tail of `cnonce="`, so `nonce` has to come first; and it reads `nc` up to
    the next comma.
    """
    challenge.nonce_count += 1
    count = f"{challenge.nonce_count:08x}"
    cnonce = cnonce or secrets.token_hex(8)
    ha1 = _md5(f"{username}:{challenge.realm}:{password}")
    ha2 = _md5(f"{method}:{uri}")
    if challenge.qop_auth:
        response = _md5(f"{ha1}:{challenge.nonce}:{count}:{cnonce}:auth:{ha2}")
    else:
        response = _md5(f"{ha1}:{challenge.nonce}:{ha2}")
    parts = [
        f'username="{_quote(username)}"',
        f'realm="{_quote(challenge.realm)}"',
        f'nonce="{_quote(challenge.nonce)}"',
        f'uri="{uri}"',
    ]
    if challenge.qop_auth:
        parts += [f'cnonce="{cnonce}"', f"nc={count}", "qop=auth"]
    parts.append(f'response="{response}"')
    if challenge.opaque is not None:
        parts.append(f'opaque="{_quote(challenge.opaque)}"')
    return "Digest " + ", ".join(parts)


# ---------------------------------------------------------------------------
# Server-sent events
# ---------------------------------------------------------------------------
class SSEParser:
    """Turns the lines of an event stream into (event name, data) pairs.

    The firmware writes `event: message\\ndata: {json on one line}\\n\\n`.
    This reads the general format all the same: a blank line ends an event,
    several data lines are joined, lines that begin with a colon are comments,
    a line may end in LF or CR LF.
    """

    def __init__(self) -> None:
        """Start with nothing collected."""
        self._event = ""
        self._data: list[str] = []
        self._size = 0

    def feed(self, raw_line: bytes) -> tuple[str, str] | None:
        """Take one line (with its line end); return an event when one is complete."""
        line = raw_line.decode("utf-8", "replace")
        if line.endswith("\n"):
            line = line[:-1]
        if line.endswith("\r"):
            line = line[:-1]
        if not line:
            event = (self._event or "message", "\n".join(self._data)) if self._data else None
            self._event = ""
            self._data = []
            self._size = 0
            return event
        if line.startswith(":"):
            return None
        name, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if name == "event":
            self._event = value
        elif name == "data":
            self._size += len(value)
            if self._size > _MAX_EVENT:
                # Not something the device sends; do not collect without end.
                self._data = []
                self._size = 0
            else:
                self._data.append(value)
        return None


# ---------------------------------------------------------------------------
# The client
# ---------------------------------------------------------------------------
class RatgdoClient:
    """One ratgdo, reached over HTTP on the local network.

    Ordinary requests go one at a time (the device is a small web server on a
    microcontroller). The event stream is one more connection that stays open
    beside them, as it does for the device's own page.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        port: int = 80,
        username: str | None = None,
        password: str | None = None,
        *,
        request_timeout: float = 10.0,
        lock: asyncio.Lock | None = None,
    ) -> None:
        """Remember where the device is and how to log in.

        `lock` lets several clients for the same device take turns (the
        running integration and a dialog that checks a login).
        """
        self._session = session
        self._base = URL.build(scheme="http", host=host, port=port)
        self._username = username or ""
        self._password = password or ""
        self._request_timeout = request_timeout
        self._lock = lock or asyncio.Lock()
        self._challenge: DigestChallenge | None = None

    @property
    def base_url(self) -> str:
        """Address of the device's web page."""
        return str(self._base)

    @property
    def has_credentials(self) -> bool:
        """True when a password is stored."""
        return bool(self._password)

    def _url(self, path: str, query: Mapping[str, str] | None = None) -> URL:
        """Build an address. The one place addresses are made, and checked."""
        url = self._base.with_path(checked_path(path))
        return url.with_query(query) if query else url

    # -- ordinary requests ---------------------------------------------------
    async def _request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, str] | None = None,
        body: bytes | None = None,
        content_type: str | None = None,
        login: bool = False,
    ) -> tuple[int, str]:
        """Send one request and return (status, text).

        With `login`, a 401 is answered once with the digest login. The last
        challenge is kept and used straight away the next time; the device
        keeps one nonce until it sends the next 401 to anybody.
        """
        url = self._url(path, query)
        timeout = aiohttp.ClientTimeout(total=self._request_timeout)
        async with self._lock:
            for attempt in (1, 2):
                headers: dict[str, str] = {}
                if content_type:
                    headers["Content-Type"] = content_type
                if login and self._challenge is not None and self._password:
                    headers["Authorization"] = digest_authorization(
                        self._username, self._password, method, path, self._challenge
                    )
                try:
                    async with self._session.request(
                        method,
                        url,
                        data=body,
                        headers=headers,
                        timeout=timeout,
                        allow_redirects=False,
                    ) as response:
                        status = response.status
                        challenges = response.headers.getall("WWW-Authenticate", [])
                        text = await self._read_text(response)
                except TimeoutError as err:
                    raise RatgdoConnectionError("no answer in time") from err
                except (aiohttp.ClientError, OSError) as err:
                    raise RatgdoConnectionError(str(err) or type(err).__name__) from err

                if status != 401 or not login:
                    return status, text
                if not self._password:
                    raise RatgdoAuthError("the device asks for a login and no password is stored")
                challenge = parse_digest_challenge(challenges)
                if challenge is None:
                    raise RatgdoAuthError(
                        "the device asks for a login this integration cannot give"
                    )
                if attempt == 2:
                    self._challenge = None
                    raise RatgdoAuthError("the device did not accept the user name and password")
                self._challenge = challenge
        raise AssertionError("unreachable")  # pragma: no cover

    @staticmethod
    async def _read_text(response: aiohttp.ClientResponse) -> str:
        chunks: list[bytes] = []
        size = 0
        while chunk := await response.content.read(8192):
            size += len(chunk)
            if size > _MAX_BODY:
                raise RatgdoResponseError(
                    "the answer is far too long for a ratgdo", response.status
                )
            chunks.append(chunk)
        return b"".join(chunks).decode("utf-8", "replace")

    async def get_status(self) -> dict[str, Any]:
        """Read the whole state of the device."""
        status, text = await self._request("GET", PATH_STATUS)
        if status != 200:
            raise RatgdoResponseError(f"status.json answered HTTP {status}", status)
        try:
            data = json.loads(text)
        except ValueError as err:
            raise RatgdoResponseError("status.json is not JSON") from err
        if not isinstance(data, dict):
            raise RatgdoResponseError("status.json is not a JSON object")
        return data

    async def check_login(self) -> None:
        """Ask the device whether the stored login is good (GET /auth).

        Raises RatgdoAuthError when it is not. When the device's web password
        is switched off, the firmware answers "Authenticated" to anybody.
        """
        status, _ = await self._request("GET", PATH_AUTH, login=True)
        if status != 200:
            raise RatgdoResponseError(f"/auth answered HTTP {status}", status)

    async def send_command(self, key: str, value: str, firmware: str | None = None) -> None:
        """POST one key to /setgdo. The one place commands leave from."""
        key, value = checked_command(key, value, firmware)
        body, content_type = encode_form(key, value)
        status, text = await self._request(
            "POST", PATH_SETGDO, body=body, content_type=content_type, login=True
        )
        if status != 200:
            raise RatgdoResponseError(
                f"/setgdo answered HTTP {status}: {text.strip()[:80]}", status
            )

    async def open_door(self) -> None:
        """Open the door. While it is closing, the firmware stops it instead."""
        await self.send_command(SETGDO_DOOR, "1")

    async def close_door(self) -> None:
        """Close the door. While it is opening, the firmware stops it instead."""
        await self.send_command(SETGDO_DOOR, "0")

    async def stop_door(self, firmware: str | None) -> None:
        """Stop a moving door (firmware 3.4.5 or later; it ignores a door at rest).

        `firmware` is the version the device reported; without one at or above
        3.4.5 nothing is sent.
        """
        await self.send_command(SETGDO_DOOR, SETGDO_DOOR_STOP, firmware)

    async def set_light(self, on: bool) -> None:
        """Switch the opener's light."""
        await self.send_command(SETGDO_LIGHT, "1" if on else "0")

    async def set_remote_lockout(self, locked: bool) -> None:
        """Lock the remote controls out (True) or enable them (False)."""
        await self.send_command(SETGDO_LOCK, "1" if locked else "0")

    # -- events ----------------------------------------------------------------
    async def subscribe(self, client_id: str, heartbeat: int | None = None) -> str:
        """Ask for an event channel; returns its address, like "/rest/events/3".

        The same `client_id` always gets its own channel back, so a reconnect
        does not use up another of the device's eight. No login is asked for,
        password or not.
        """
        query = {"id": client_id}
        if heartbeat is not None:
            query["heartbeat"] = str(heartbeat)
        status, text = await self._request("GET", PATH_SUBSCRIBE, query=query)
        if status != 200:
            raise RatgdoResponseError(f"subscribe answered HTTP {status}", status)
        channel_path = text.strip()
        if not _CHANNEL_PATH.fullmatch(channel_path):
            raise RatgdoResponseError("subscribe did not answer with a channel address")
        return channel_path

    async def listen(
        self,
        channel_path: str,
        client_id: str,
        *,
        idle_timeout: float,
        on_event: Callable[[dict[str, Any]], None],
        on_open: Callable[[], None] | None = None,
    ) -> None:
        """Read the event stream until it ends. It always ends with an error.

        `on_open` is called when the device has accepted the stream, `on_event`
        with the JSON object of every "message" event. Other event types
        ("logger", "uploadStatus") and data that is not a JSON object are
        skipped. Cancelling the task closes the connection.
        """
        # The channel address takes exactly one argument, the client id.
        url = self._url(channel_path, {"id": client_id})
        timeout = aiohttp.ClientTimeout(
            total=None, sock_connect=self._request_timeout, sock_read=idle_timeout
        )
        headers = {"Accept": "text/event-stream", "Cache-Control": "no-cache"}
        parser = SSEParser()
        try:
            async with self._lock:
                async with asyncio.timeout(self._request_timeout):
                    response = await self._session.get(
                        url, headers=headers, timeout=timeout, allow_redirects=False
                    )
            try:
                if response.status != 200:
                    raise RatgdoResponseError(
                        f"the event channel answered HTTP {response.status}", response.status
                    )
                if on_open is not None:
                    on_open()
                async for raw_line in response.content:
                    event = parser.feed(raw_line)
                    if event is None or event[0] != "message":
                        continue
                    try:
                        data = json.loads(event[1])
                    except ValueError:
                        _LOGGER.debug("Skipped an event that is not JSON (%d bytes)", len(event[1]))
                        continue
                    if isinstance(data, dict):
                        on_event(data)
            finally:
                response.close()
        except TimeoutError as err:
            raise RatgdoConnectionError("the event stream went quiet") from err
        except aiohttp.ClientResponseError as err:
            # aiohttp could not read the head of the answer. The firmware writes
            # it with bare line feeds; aiohttp takes that, except in Python's
            # development mode, where it is strict.
            raise RatgdoResponseError(f"cannot read the event stream: {err.message}") from err
        except (aiohttp.ClientError, OSError) as err:
            raise RatgdoConnectionError(str(err) or type(err).__name__) from err
        except ValueError as err:
            raise RatgdoResponseError(f"cannot read the event stream: {err}") from err
        raise RatgdoConnectionError("the device closed the event stream")
