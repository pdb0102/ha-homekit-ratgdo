"""The client: what it sends, what it refuses to send, how it reads the device."""

from __future__ import annotations

import ast
import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import aiohttp
import pytest

from custom_components.homekit_ratgdo import api
from custom_components.homekit_ratgdo.api import (
    ALLOWED_PATHS,
    SETGDO_ALLOWED,
    DigestChallenge,
    RatgdoAuthError,
    RatgdoClient,
    RatgdoConnectionError,
    RatgdoForbiddenError,
    RatgdoResponseError,
    SSEParser,
    checked_command,
    checked_path,
    digest_authorization,
    encode_form,
    firmware_stops,
    parse_digest_challenge,
)

from .conftest import HOST, FakeRatgdo, setgdo_requests, wait_for

COMPONENT = Path(__file__).parent.parent / "custom_components" / "homekit_ratgdo"

# Every other key the firmware's /setgdo acts on (web.cpp, config.cpp at
# v3.4.4, and what the main branch adds). None may ever be sent.
FORBIDDEN_SETGDO_KEYS = [
    "resetDoor",
    "credentials",
    "updateUnderway",
    "factoryReset",
    "assistLaser",
    "softAPmode",
    "deviceName",
    "wifiChanged",
    "wifiPower",
    "wifiPhyMode",
    "staticIP",
    "localIP",
    "subnetMask",
    "gatewayIP",
    "nameserverIP",
    "passwordRequired",
    "wwwUsername",
    "wwwCredentials",
    "GDOSecurityType",
    "TTCseconds",
    "TTClight",
    "rebootSeconds",
    "LEDidle",
    "motionTriggers",
    "enableNTP",
    "ntpServer",
    "timeZone",
    "syslogEn",
    "syslogIP",
    "syslogPort",
    "syslogFacility",
    "logLevel",
    "dcOpenClose",
    "dcBypassTTC",
    "obstFromStatus",
    "dcDebounceDuration",
    "useToggle",
    "builtInTTC",
    "occupancyDuration",
    "enableIPv6",
    "vehicleThreshold",
    "vehicleHomeKit",
    "laserEnabled",
    "laserHomeKit",
    "assistDuration",
    "homespanCLI",
    "lightHomeKit",
    "motionHomeKit",
    "",
    "GARAGEDOORSTATE",
    "garageDoorState ",
]

FORBIDDEN_PATHS = [
    "/reset",
    "/reboot",
    "/update",
    "/setssid",
    "/wifiap",
    "/wifinets",
    "/rescan",
    "/logout",
    "/crashlog",
    "/clearcrashlog",
    "/showlog",
    "/showrebootlog",
    "/",
    "/index.html",
    "/rest/events/",
    "/rest/events/1/../../reset",
    "/rest/events/1?x=/reset",
    "/rest/events/1234",
    "/setgdo/",
    "reset",
    "",
]


@pytest.fixture
async def session(socket_enabled: None) -> AsyncIterator[aiohttp.ClientSession]:
    """A plain aiohttp session."""
    async with aiohttp.ClientSession() as client_session:
        yield client_session


@pytest.fixture
def client(session: aiohttp.ClientSession, fake: FakeRatgdo) -> RatgdoClient:
    """A client for the pretend device, no login stored."""
    return RatgdoClient(session, HOST, fake.port, request_timeout=0.5)


# ---------------------------------------------------------------------------
# the allow-lists
# ---------------------------------------------------------------------------
def test_setgdo_allow_list_is_exactly_three_keys() -> None:
    """The allow-list holds the three command keys, each with "0" and "1"."""
    assert dict(SETGDO_ALLOWED) == {
        "garageDoorState": frozenset({"0", "1"}),
        "garageLightOn": frozenset({"0", "1"}),
        "garageLockState": frozenset({"0", "1"}),
    }
    with pytest.raises(TypeError):
        SETGDO_ALLOWED["factoryReset"] = frozenset({"1"})  # type: ignore[index]


@pytest.mark.parametrize("key", FORBIDDEN_SETGDO_KEYS)
def test_other_setgdo_keys_are_refused(key: str) -> None:
    """No setting, reset or update key gets past the allow-list."""
    for value in ("0", "1", "true"):
        with pytest.raises(RatgdoForbiddenError):
            checked_command(key, value)


@pytest.mark.parametrize("value", ["2", "p50", "", "true", "01", " 1", "1 ", "-1", 1, True, None])
def test_other_setgdo_values_are_refused(value: Any) -> None:
    """Only "0" and "1": "2" closes on 3.4.4 and stops on newer firmware."""
    for key in SETGDO_ALLOWED:
        with pytest.raises(RatgdoForbiddenError):
            checked_command(key, value)


@pytest.mark.parametrize(
    ("firmware", "stops"),
    [
        ("3.4.5", True),
        ("3.5.6", True),
        ("3.10.0", True),
        ("4.0.0", True),
        ("3.4.4", False),
        ("3.4.0", False),
        ("2.9.9", False),
        ("3.4", False),
        ("3.5.6-dev", False),
        ("v3.5.6", False),
        (" 3.5.6", False),
        ("", False),
        (None, False),
        (356, False),
    ],
)
def test_stop_only_with_firmware_3_4_5_or_later(firmware: Any, stops: bool) -> None:
    """Before 3.4.5 "2" closes the door: anything not plainly 3.4.5 or later is refused."""
    assert firmware_stops(firmware) is stops
    if stops:
        assert checked_command("garageDoorState", "2", firmware) == ("garageDoorState", "2")
    else:
        with pytest.raises(RatgdoForbiddenError):
            checked_command("garageDoorState", "2", firmware)


@pytest.mark.parametrize("key", ["garageLightOn", "garageLockState"])
def test_two_is_only_a_door_value(key: str) -> None:
    """The firmware version opens "2" for the door alone."""
    with pytest.raises(RatgdoForbiddenError):
        checked_command(key, "2", "3.5.6")


@pytest.mark.parametrize("firmware", ["3.4.4", None, "3.5.6-dev"])
async def test_stop_door_sends_nothing_to_older_firmware(
    client: RatgdoClient, fake: FakeRatgdo, firmware: str | None
) -> None:
    """The refusal happens before anything goes onto the network."""
    with pytest.raises(RatgdoForbiddenError):
        await client.stop_door(firmware)
    assert setgdo_requests(fake) == []
    assert fake.commands == []


async def test_stop_door_on_newer_firmware(client: RatgdoClient, fake: FakeRatgdo) -> None:
    """One field, garageDoorState=2, and the moving door stops."""
    fake.state["firmwareVersion"] = "3.5.6"
    fake.open_door()
    await wait_for(lambda: fake.state["garageDoorState"] == "Opening", what="opening")
    await client.stop_door("3.5.6")
    assert [r.form for r in setgdo_requests(fake)] == [[("garageDoorState", "2")]]
    assert fake.state["garageDoorState"] == "Stopped"


@pytest.mark.parametrize("key", FORBIDDEN_SETGDO_KEYS)
async def test_send_command_never_sends_a_forbidden_key(
    client: RatgdoClient, fake: FakeRatgdo, key: str
) -> None:
    """The refusal happens before anything goes onto the network."""
    with pytest.raises(RatgdoForbiddenError):
        await client.send_command(key, "1")
    assert fake.requests == []


def test_allowed_paths() -> None:
    """Four fixed addresses and the event channels, nothing else."""
    assert {"/status.json", "/auth", "/setgdo", "/rest/events/subscribe"} == ALLOWED_PATHS
    for path in (*ALLOWED_PATHS, "/rest/events/0", "/rest/events/7"):
        assert checked_path(path) == path


@pytest.mark.parametrize("path", FORBIDDEN_PATHS)
def test_other_paths_are_refused(path: str, session: aiohttp.ClientSession) -> None:
    """The client cannot even build the address of anything else."""
    with pytest.raises(RatgdoForbiddenError):
        checked_path(path)
    with pytest.raises(RatgdoForbiddenError):
        RatgdoClient(session, HOST, 1)._url(path)  # noqa: SLF001


def _string_literals(path: Path) -> list[str]:
    """All text constants in a source file that are not documentation."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                docstrings.add(id(body[0].value))
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
    ]


def test_source_names_no_forbidden_address_or_key() -> None:
    """Outside comments and documentation, the code does not even spell them."""
    forbidden_words = {
        "/reset",
        "/reboot",
        "/update",
        "/setssid",
        "/wifiap",
        "/logout",
        "factoryReset",
        "resetDoor",
        "updateUnderway",
        "credentials",
        "softAPmode",
    }
    paths_in_code = set()
    for source in sorted(COMPONENT.glob("*.py")):
        for text in _string_literals(source):
            for word in forbidden_words:
                assert word not in text, f"{source.name} contains {word!r} in {text!r}"
            if text.startswith("/") and " " not in text:
                paths_in_code.add(text)
    # Every address spelled in the code is one of the allowed four, or the
    # pattern of an event channel.
    assert paths_in_code == {*ALLOWED_PATHS, "/rest/events/[0-9]{1,3}"}


# ---------------------------------------------------------------------------
# small parts
# ---------------------------------------------------------------------------
def test_sse_parser_reads_the_firmware_format() -> None:
    """event + data + blank line, as web.cpp writes it."""
    parser = SSEParser()
    assert parser.feed(b"event: message\n") is None
    assert parser.feed(b'data: { "upTime": 1, "garageDoorState": "Open" }\n') is None
    assert parser.feed(b"\n") == ("message", '{ "upTime": 1, "garageDoorState": "Open" }')


def test_sse_parser_reads_the_general_format() -> None:
    """Comments, CR LF, a missing event name, several data lines, other fields."""
    parser = SSEParser()
    lines = [
        b": keep-alive\r\n",
        b"\r\n",
        b"retry: 5000\n",
        b"id: 7\n",
        b"data: a\r\n",
        b"data:b\r\n",
    ]
    assert [parser.feed(line) for line in lines] == [None] * 6
    assert parser.feed(b"\r\n") == ("message", "a\nb")
    assert parser.feed(b"event: logger\n") is None
    assert parser.feed(b"\n") is None  # an event without data is not an event
    assert parser.feed(b"data: x\n") is None
    assert parser.feed(b"\n") == ("message", "x")  # the name does not carry over


def test_digest_matches_rfc_2617_example() -> None:
    """The worked example of RFC 2617, section 3.5."""
    challenge = parse_digest_challenge(
        [
            'Digest realm="testrealm@host.com", qop="auth,auth-int",'
            ' nonce="dcd98b7102dd2f0e8b11d0f600bfb0c093", opaque="5ccc069c403ebaf9f0171e9517f40e41"'
        ]
    )
    assert challenge is not None
    header = digest_authorization(
        "Mufasa", "Circle Of Life", "GET", "/dir/index.html", challenge, cnonce="0a4f113b"
    )
    assert 'response="6629fae49393a05397450978507c4ef1"' in header
    assert "nc=00000001," in header
    # nonce must come before cnonce for the ESP32 web server (see api.py)
    assert header.index(' nonce="') < header.index('cnonce="')
    assert header.startswith('Digest username="Mufasa", realm="testrealm@host.com", nonce="')


def test_digest_without_qop() -> None:
    """The older form of digest, no qop: RFC 2069."""
    challenge = DigestChallenge(realm="r", nonce="n", opaque=None, qop_auth=False)
    header = digest_authorization("u", "p", "GET", "/auth", challenge)
    ha1 = api._md5("u:r:p")  # noqa: SLF001
    ha2 = api._md5("GET:/auth")  # noqa: SLF001
    assert f'response="{api._md5(f"{ha1}:n:{ha2}")}"' in header  # noqa: SLF001
    assert "qop" not in header
    assert "opaque" not in header


def test_digest_challenges_that_cannot_be_answered() -> None:
    """Basic, another algorithm, or only auth-int: no answer is attempted."""
    assert parse_digest_challenge(['Basic realm="x"']) is None
    assert parse_digest_challenge(['Digest realm="x", nonce="n", algorithm=SHA-256']) is None
    assert parse_digest_challenge(['Digest realm="x", nonce="n", qop="auth-int"']) is None
    assert parse_digest_challenge(['Digest realm="x"']) is None
    assert parse_digest_challenge([]) is None


def test_form_is_encoded_like_a_browser_does() -> None:
    """One part, Content-Disposition only, and the ESP32's parser can read it."""
    body, content_type = encode_form("garageDoorState", "1")
    boundary = content_type.split("boundary=")[1]
    assert content_type == f"multipart/form-data; boundary={boundary}"
    assert (
        body
        == (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="garageDoorState"\r\n'
            "\r\n"
            "1\r\n"
            f"--{boundary}--\r\n"
        ).encode()
    )
    assert FakeRatgdo._parse_form(content_type, body) == [("garageDoorState", "1")]  # noqa: SLF001


# ---------------------------------------------------------------------------
# against the pretend device
# ---------------------------------------------------------------------------
async def test_status(client: RatgdoClient, sample_status: dict[str, Any]) -> None:
    """The whole status comes back as a dictionary with the sample's keys."""
    status = await client.get_status()
    assert set(status) == set(sample_status)
    assert status["macAddress"] == "AA:BB:CC:DD:EE:FF"
    assert status["garageDoorState"] == "Closed"
    assert status["openHistory"]["duration"][0] == 13753


@pytest.mark.parametrize(
    ("method", "args", "expected"),
    [
        ("open_door", (), ("garageDoorState", "1")),
        ("close_door", (), ("garageDoorState", "0")),
        ("set_light", (True,), ("garageLightOn", "1")),
        ("set_light", (False,), ("garageLightOn", "0")),
        ("set_remote_lockout", (True,), ("garageLockState", "1")),
        ("set_remote_lockout", (False,), ("garageLockState", "0")),
    ],
)
async def test_each_command_sends_one_field(
    client: RatgdoClient,
    fake: FakeRatgdo,
    method: str,
    args: tuple[Any, ...],
    expected: tuple[str, str],
) -> None:
    """One POST to /setgdo with exactly one form field, and no login header."""
    await getattr(client, method)(*args)
    assert len(fake.requests) == 1
    request = fake.requests[0]
    assert (request.method, request.path, request.status) == ("POST", "/setgdo", 200)
    assert request.query == []
    assert request.form == [expected]
    assert request.content_type.startswith("multipart/form-data; boundary=")
    assert "authorization" not in request.headers
    assert fake.commands == [expected]


async def test_login_is_given_when_asked_and_reused(
    session: aiohttp.ClientSession, fake: FakeRatgdo
) -> None:
    """Password on: one 401, then the same nonce serves the next commands."""
    fake.set_password("correct horse")
    client = RatgdoClient(session, HOST, fake.port, "admin", "correct horse")
    await client.open_door()
    assert fake.auth_challenges == 1
    assert [r.status for r in fake.requests] == [401, 200]
    assert fake.requests[1].authenticated
    assert fake.requests[1].form == [("garageDoorState", "1")]

    await client.set_light(True)
    await client.check_login()
    assert fake.auth_challenges == 1  # no further 401
    assert [r.status for r in fake.requests] == [401, 200, 200, 200]
    assert fake.commands == [("garageDoorState", "1"), ("garageLightOn", "1")]


async def test_login_survives_a_new_nonce(session: aiohttp.ClientSession, fake: FakeRatgdo) -> None:
    """Somebody else got a 401 in between (a browser): our nonce is stale once."""
    fake.set_password("pw")
    client = RatgdoClient(session, HOST, fake.port, "admin", "pw")
    await client.check_login()
    stranger = RatgdoClient(session, HOST, fake.port, "admin", "wrong")
    with pytest.raises(RatgdoAuthError):
        await stranger.check_login()
    await client.close_door()
    assert setgdo_requests(fake)[-1].authenticated
    assert fake.commands == [("garageDoorState", "0")]


async def test_any_user_name_works_on_this_firmware(
    session: aiohttp.ClientSession, fake: FakeRatgdo
) -> None:
    """ratgdoAuthenticate() in web.cpp only compares the password (ESP32)."""
    fake.set_password("pw")
    await RatgdoClient(session, HOST, fake.port, "somebody", "pw").check_login()


async def test_wrong_password(session: aiohttp.ClientSession, fake: FakeRatgdo) -> None:
    """Two tries at most, then RatgdoAuthError; the door does not move."""
    fake.set_password("pw")
    client = RatgdoClient(session, HOST, fake.port, "admin", "wrong")
    with pytest.raises(RatgdoAuthError):
        await client.open_door()
    assert [r.status for r in fake.requests] == [401, 401]
    assert fake.commands == []


async def test_login_wanted_and_none_stored(client: RatgdoClient, fake: FakeRatgdo) -> None:
    """Password on, nothing stored: one request, RatgdoAuthError."""
    fake.set_password("pw")
    with pytest.raises(RatgdoAuthError):
        await client.open_door()
    assert [r.status for r in fake.requests] == [401]
    assert fake.commands == []


async def test_status_and_events_need_no_login(client: RatgdoClient, fake: FakeRatgdo) -> None:
    """With the password on, state and events still come without a login."""
    fake.set_password("pw")
    assert (await client.get_status())["passwordRequired"] is True
    channel = await client.subscribe("ha-test", 1)
    events: list[dict[str, Any]] = []
    task = asyncio.create_task(
        client.listen(channel, "ha-test", idle_timeout=1, on_event=events.append)
    )
    await wait_for(lambda: events, what="a heartbeat")
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert fake.auth_challenges == 0


async def test_events_and_heartbeat(client: RatgdoClient, fake: FakeRatgdo) -> None:
    """Change events carry the changed keys; heartbeats carry upTime and heap."""
    channel = await client.subscribe("ha-test", 1)
    assert channel == "/rest/events/0"
    events: list[dict[str, Any]] = []
    opened: list[bool] = []
    task = asyncio.create_task(
        client.listen(
            channel,
            "ha-test",
            idle_timeout=1,
            on_event=events.append,
            on_open=lambda: opened.append(True),
        )
    )
    await wait_for(lambda: opened, what="the stream to open")
    await wait_for(lambda: events, what="the first heartbeat")
    # The first heartbeat also brings distance and signal ("changed" from nothing).
    assert set(events[0]) == {"upTime", "freeHeap", "minHeap", "vehicleDist", "wifiRSSI"}
    await wait_for(lambda: len(events) >= 2, what="the second heartbeat")
    assert set(events[1]) == {"upTime", "freeHeap", "minHeap"}

    fake.open_door()
    await wait_for(
        lambda: [e for e in events if e.get("garageDoorState") == "Open"], what="door open"
    )
    door = [e for e in events if "garageDoorState" in e]
    assert [e["garageDoorState"] for e in door] == ["Opening", "Open"]
    assert list(door[0]) == [
        "doorUpdateAt",
        "doorOpenAt",
        "doorCloseAt",
        "garageDoorState",
        "upTime",
    ]

    fake.send_raw_event("event: logger\ndata: a log line\n\n")
    fake.send_raw_event("event: message\ndata: not json at all\n\n")
    fake.send_raw_event("event: message\ndata: [1, 2, 3]\n\n")
    fake.send_raw_event(": a comment\n\n")
    fake.send_raw_event('data: {"marker": 1}\r\n\r\n')
    await wait_for(lambda: [e for e in events if "marker" in e], what="the marker event")
    assert all(isinstance(e, dict) for e in events)
    assert not [e for e in events if "a log line" in str(e)]

    fake.drop_streams()
    with pytest.raises(RatgdoConnectionError):
        await task


async def test_same_client_id_keeps_one_channel(client: RatgdoClient, fake: FakeRatgdo) -> None:
    """Subscribing again with the same id never takes a second channel."""
    for _ in range(12):
        assert await client.subscribe("ha-test", 1) == "/rest/events/0"
    assert fake.taken_channels == [0]
    # ... also when the stream of that channel is open: it is replaced.
    task = asyncio.create_task(
        client.listen("/rest/events/0", "ha-test", idle_timeout=1, on_event=lambda e: None)
    )
    await wait_for(lambda: fake.connected_channels == [0], what="the stream")
    assert await client.subscribe("ha-test", 1) == "/rest/events/0"
    assert fake.taken_channels == [0]
    with pytest.raises(RatgdoConnectionError):
        await task  # the device closed the old stream


async def test_all_channels_taken(client: RatgdoClient, fake: FakeRatgdo) -> None:
    """Eight channels handed out: the ninth subscriber gets a 404."""
    fake.take_all_channels()
    with pytest.raises(RatgdoResponseError) as error:
        await client.subscribe("ha-test", 1)
    assert error.value.status == 404


async def test_heartbeat_out_of_range_is_refused_by_the_device(
    client: RatgdoClient, fake: FakeRatgdo
) -> None:
    """The firmware takes 0 to 60 seconds."""
    with pytest.raises(RatgdoResponseError) as error:
        await client.subscribe("ha-test", 61)
    assert error.value.status == 400
    assert await client.subscribe("ha-test", 60) == "/rest/events/0"
    assert fake.requests[-1].query == [("id", "ha-test"), ("heartbeat", "60")]
    assert await client.subscribe("ha-test") == "/rest/events/0"
    assert fake.requests[-1].query == [("id", "ha-test")]


async def test_quiet_stream_is_given_up(client: RatgdoClient, fake: FakeRatgdo) -> None:
    """No byte for the idle time: the stream counts as dead."""
    channel = await client.subscribe("ha-test", 1)
    events: list[dict[str, Any]] = []
    task = asyncio.create_task(
        client.listen(channel, "ha-test", idle_timeout=0.3, on_event=events.append)
    )
    await wait_for(lambda: events, what="a heartbeat")
    fake.set_silent(True)
    with pytest.raises(RatgdoConnectionError, match="quiet"):
        await task


async def test_device_gone(session: aiohttp.ClientSession, unused_port: int) -> None:
    """Nothing listens: RatgdoConnectionError, for every kind of request."""
    client = RatgdoClient(session, HOST, unused_port, request_timeout=0.5)
    with pytest.raises(RatgdoConnectionError):
        await client.get_status()
    with pytest.raises(RatgdoConnectionError):
        await client.open_door()
    with pytest.raises(RatgdoConnectionError):
        await client.subscribe("ha-test")
    with pytest.raises(RatgdoConnectionError):
        await client.listen("/rest/events/0", "ha-test", idle_timeout=0.3, on_event=lambda e: None)


async def test_device_does_not_answer(client: RatgdoClient, fake: FakeRatgdo) -> None:
    """The connection opens and nothing comes back: a timeout, not a hang."""
    fake.set_silent(True)
    with pytest.raises(RatgdoConnectionError, match="in time"):
        await client.get_status()


@pytest.mark.parametrize(
    "answer",
    [
        b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 13\r\nConnection: close\r\n\r\n<html></html>",
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 9\r\nConnection: close\r\n\r\n[1, 2, 3]",
        b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
        b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n"
        + b" " * 200_000,
    ],
    ids=["html", "json-list", "404", "401", "endless"],
)
async def test_not_a_ratgdo(
    session: aiohttp.ClientSession, canned_server: Any, answer: bytes
) -> None:
    """Something else answers: RatgdoResponseError, and no second request."""
    server = await canned_server(answer)
    client = RatgdoClient(session, HOST, server.port, request_timeout=0.5)
    with pytest.raises(RatgdoResponseError):
        await client.get_status()
    assert len(server.requests) == 1


async def test_redirects_are_not_followed(
    session: aiohttp.ClientSession, canned_server: Any
) -> None:
    """A redirect could lead anywhere; the client stays with the device."""
    elsewhere = await canned_server(
        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}"
    )
    server = await canned_server(
        b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:%d/reset\r\n"
        b"Content-Length: 0\r\nConnection: close\r\n\r\n" % elsewhere.port
    )
    client = RatgdoClient(session, HOST, server.port, request_timeout=0.5)
    with pytest.raises(RatgdoResponseError):
        await client.get_status()
    with pytest.raises(RatgdoResponseError):
        await client.open_door()
    with pytest.raises(RatgdoResponseError):
        await client.subscribe("ha-test")
    with pytest.raises(RatgdoResponseError):
        await client.listen("/rest/events/0", "ha-test", idle_timeout=0.3, on_event=lambda e: None)
    assert elsewhere.requests == []


async def test_subscribe_answer_must_be_a_channel(
    session: aiohttp.ClientSession, canned_server: Any
) -> None:
    """The address the device hands out is checked before it is used."""
    server = await canned_server(
        b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 6\r\nConnection: close\r\n\r\n/reset"
    )
    client = RatgdoClient(session, HOST, server.port, request_timeout=0.5)
    with pytest.raises(RatgdoResponseError):
        await client.subscribe("ha-test")


async def test_esp32_form_parser_wants_the_browser_layout() -> None:
    """What aiohttp's own multipart writer produces would not be understood.

    This is why encode_form() builds the body by hand: the ESP32 web server
    looks for Content-Disposition on the first line of a part, and aiohttp
    writes Content-Type first.
    """

    class Sink:
        data = b""

        async def write(self, chunk: bytes) -> None:
            self.data += chunk

    writer = aiohttp.MultipartWriter("form-data")
    part = writer.append("1")
    part.set_content_disposition("form-data", name="garageDoorState")
    sink = Sink()
    await writer.write(sink)  # type: ignore[arg-type]
    content_type = f"multipart/form-data; boundary={writer.boundary}"
    assert b'name="garageDoorState"' in sink.data
    assert FakeRatgdo._parse_form(content_type, sink.data) == []  # noqa: SLF001
