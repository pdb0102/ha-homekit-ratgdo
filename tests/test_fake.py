"""The pretend device itself: it must behave like web.cpp of firmware 3.4.4.

These tests talk to it with raw sockets and plain aiohttp, not through the
integration, so that a mistake in both at once cannot hide.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
from typing import Any

import aiohttp
import pytest

import fake_ratgdo

from .conftest import HOST, FakeRatgdo, wait_for

TOOL = Path(__file__).parent.parent / "tools" / "fake_ratgdo.py"


async def _raw(port: int, request: bytes, *, read_for: float = 0.3) -> bytes:
    """Send bytes, return what comes back within `read_for` seconds or until closed."""
    reader, writer = await asyncio.open_connection(HOST, port)
    writer.write(request)
    await writer.drain()
    received = b""
    try:
        async with asyncio.timeout(read_for):
            while chunk := await reader.read(4096):
                received += chunk
    except TimeoutError:
        pass
    writer.close()
    return received


def _get(path: str) -> bytes:
    return f"GET {path} HTTP/1.1\r\nHost: x\r\n\r\n".encode()


def test_built_in_status_matches_the_sample(sample_status: dict[str, Any]) -> None:
    """The status the tool starts with has the keys and values of the sample."""
    built_in = fake_ratgdo.DEFAULT_STATUS
    assert list(built_in) == list(sample_status)
    changing = {"upTime", "doorUpdateAt", "doorOpenAt", "doorCloseAt", "serverTime", "webRequests"}
    for key, value in sample_status.items():
        if key not in changing:
            assert built_in[key] == value, key


async def test_status_bytes(fake: FakeRatgdo) -> None:
    """An ordinary answer: CR LF head, a length, connection closed, firmware's JSON layout."""
    answer = await _raw(fake.port, _get("/status.json"))
    head, body = answer.split(b"\r\n\r\n", 1)
    lines = head.split(b"\r\n")
    assert lines[0] == b"HTTP/1.1 200 OK"
    assert b"Content-Type: application/json" in lines
    assert b"Connection: close" in lines
    assert f"Content-Length: {len(body)}".encode() in lines
    assert body.startswith(b'{\n"gitRepo": "homekit-ratgdo32",\n"upTime": ')
    assert body.endswith(b'"ttcActive": 0\n}')
    assert json.loads(body)["openHistory"]["max"] == 6


async def test_event_stream_bytes(fake: FakeRatgdo) -> None:
    """The stream head is written by hand, with bare line feeds, as SSEHandler() does."""
    await _raw(fake.port, _get("/rest/events/subscribe?id=abc"))
    answer = await _raw(fake.port, _get("/rest/events/0?id=abc"), read_for=0.2)
    assert answer.startswith(
        b"HTTP/1.1 200 OK\nContent-Type: text/event-stream;\nConnection: keep-alive\n"
        b"Cache-Control: no-cache\nAccess-Control-Allow-Origin: *\n\n"
        b'event: message\ndata: { "upTime": '
    )
    assert b"\r" not in answer
    first_event = answer.split(b"\n\n")[1]
    assert json.loads(first_event.split(b"data: ")[1]).keys() >= {"upTime", "freeHeap", "minHeap"}


async def test_channel_rules(fake: FakeRatgdo) -> None:
    """Eight channels; arguments are checked as the firmware checks them."""
    assert (await _raw(fake.port, _get("/rest/events/subscribe"))).startswith(b"HTTP/1.1 400")
    for number in range(8):
        answer = await _raw(fake.port, _get(f"/rest/events/subscribe?id=client-{number}"))
        assert answer.endswith(f"/rest/events/{number}".encode())
    # the ninth is turned away
    assert (await _raw(fake.port, _get("/rest/events/subscribe?id=ninth"))).startswith(
        b"HTTP/1.1 404"
    )
    # a known id gets its channel again
    assert (await _raw(fake.port, _get("/rest/events/subscribe?id=client-5"))).startswith(
        b"HTTP/1.1 404"
    )  # ... but not while all eight are counted as taken: the count is checked first
    assert fake.subscription_count == 8
    # Subscriptions nobody listens to are never given up (no heartbeat runs for them).
    await asyncio.sleep(0.5)
    assert fake.taken_channels == list(range(8))

    # the channel address wants exactly one argument, and the right id
    assert (await _raw(fake.port, _get("/rest/events/3"))).startswith(b"HTTP/1.1 400")
    assert (await _raw(fake.port, _get("/rest/events/3?id=client-3&x=1"))).startswith(
        b"HTTP/1.1 400"
    )
    assert (await _raw(fake.port, _get("/rest/events/9?id=client-3"))).startswith(b"HTTP/1.1 404")


async def test_a_client_that_goes_away_frees_its_channel(fake: FakeRatgdo) -> None:
    """Noticed at the next heartbeat of that channel."""
    await _raw(fake.port, _get("/rest/events/subscribe?id=abc"))
    await _raw(fake.port, _get("/rest/events/0?id=abc"), read_for=0.1)  # connects, then leaves
    await wait_for(lambda: fake.taken_channels == [], what="the channel freed")
    assert fake.subscription_count == 0


async def test_a_wrong_id_costs_the_channel(fake: FakeRatgdo) -> None:
    """v3.4.4 takes the connection over before it checks the id (fixed on main)."""
    async with aiohttp.ClientSession() as session:
        await session.get(f"{fake.url}/rest/events/subscribe?id=abc")
        stream = await session.get(f"{fake.url}/rest/events/0?id=abc")
        await wait_for(lambda: fake.connected_channels == [0], what="the stream")
        assert (await _raw(fake.port, _get("/rest/events/0?id=somebody-else"))).startswith(
            b"HTTP/1.1 404"
        )
        await wait_for(lambda: fake.taken_channels == [], what="the channel lost")
        stream.close()


async def test_heartbeat_values_are_shared_between_channels(fake: FakeRatgdo) -> None:
    """A changed distance is sent once, to whichever channel beats first."""
    received: dict[str, list[dict[str, Any]]] = {"a": [], "b": []}

    async def listen(session: aiohttp.ClientSession, name: str) -> None:
        async with session.get(f"{fake.url}/rest/events/subscribe?id={name}") as answer:
            path = await answer.text()
        async with session.get(f"{fake.url}{path}?id={name}") as stream:
            async for line in stream.content:
                if line.startswith(b"data: "):
                    received[name].append(json.loads(line[6:]))

    async with aiohttp.ClientSession() as session:
        tasks = [asyncio.create_task(listen(session, name)) for name in ("a", "b")]
        await wait_for(lambda: received["a"] and received["b"], what="both streams")
        for name in ("a", "b"):
            received[name].clear()
        fake.set_distance(99)
        await asyncio.sleep(0.3)
        got = [name for name in ("a", "b") if any("vehicleDist" in e for e in received[name])]
        assert len(got) == 1
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_door_follows_the_firmware_rules(fake: FakeRatgdo) -> None:
    """Open while closing stops; close while opening stops; "2" closes on 3.4.4."""
    post = (
        "POST /setgdo HTTP/1.1\r\nHost: x\r\nContent-Type: application/x-www-form-urlencoded\r\n"
        "Content-Length: {}\r\n\r\n{}"
    )

    async def send(body: str) -> bytes:
        return await _raw(fake.port, post.format(len(body), body).encode(), read_for=0.2)

    assert b"<p>Success.</p>" in await send("garageDoorState=1")
    assert fake.state["garageDoorState"] == "Opening"
    await send("garageDoorState=0")
    assert fake.state["garageDoorState"] == "Stopped"
    await send("garageDoorState=1")
    await wait_for(lambda: fake.state["garageDoorState"] == "Open", what="open")
    await send("garageDoorState=2")  # anything but 1 closes
    assert fake.state["garageDoorState"] == "Closing"
    await send("garageDoorState=1")
    assert fake.state["garageDoorState"] == "Stopped"

    # a key that is not a command is refused and written down
    assert (await send("TTCseconds=5")).startswith(b"HTTP/1.1 400")
    assert fake.violations == ["POST /setgdo TTCseconds=5"]
    assert (await _raw(fake.port, b"POST /reboot HTTP/1.1\r\nHost: x\r\n\r\n")).startswith(
        b"HTTP/1.1 200"
    )
    assert fake.violations == ["POST /setgdo TTCseconds=5", "POST /reboot"]
    # These were meant: this test plays a careless client, not the integration.
    fake.violations.clear()
    fake.requests.clear()


async def test_login_is_asked_for_the_way_the_esp32_does(fake: FakeRatgdo) -> None:
    """A fresh nonce and opaque with every 401; curl-style answers are accepted."""
    fake.set_password("pw")
    first = await _raw(fake.port, _get("/auth"))
    second = await _raw(fake.port, _get("/auth"))
    assert first.startswith(b"HTTP/1.1 401")
    assert b'WWW-Authenticate: Digest realm="RATGDO Login Required", qop="auth", nonce="' in first
    assert first != second
    # status and events never ask
    assert (await _raw(fake.port, _get("/status.json"))).startswith(b"HTTP/1.1 200")
    assert (await _raw(fake.port, _get("/rest/events/subscribe?id=x"))).startswith(b"HTTP/1.1 200")

    async with aiohttp.ClientSession() as session:
        digest = aiohttp.DigestAuthMiddleware("admin", "pw")
        async with session.get(f"{fake.url}/auth", middlewares=(digest,)) as answer:
            assert answer.status == 200
            assert await answer.text() == "Authenticated"
        wrong = aiohttp.DigestAuthMiddleware("admin", "wrong")
        async with session.get(f"{fake.url}/auth", middlewares=(wrong,)) as answer:
            assert answer.status == 401


@pytest.mark.parametrize("password", [None, "pw"])
async def test_command_line(fake: FakeRatgdo, password: str | None) -> None:
    """The steering commands, as `ctl` sends them."""
    fake.set_password(password)

    async def ctl(command: str) -> str:
        return await fake_ratgdo._send_control(HOST, fake.port, command)  # noqa: SLF001

    assert await ctl("door open") == "ok\n"
    await wait_for(lambda: fake.state["garageDoorState"] == "Open", what="open")
    assert await ctl("light on") == "ok\n"
    assert fake.state["garageLightOn"] is True
    assert await ctl("vehicle away") == "ok\n"
    assert fake.state["vehicleStatus"] == "Away"
    assert await ctl("vehicle arrive") == "ok\n"
    await wait_for(lambda: fake.state["vehicleStatus"] == "Parked", what="parked")
    assert await ctl("motion on") == "ok\n"
    assert await ctl("obstruction on") == "ok\n"
    assert fake.state["garageMotion"] is True
    assert fake.state["garageObstructed"] is True
    assert await ctl("lock on") == "ok\n"
    assert fake.state["garageLockState"] == "Disabled"
    assert await ctl("door state stopped") == "ok\n"
    assert fake.state["garageDoorState"] == "Stopped"
    assert "counted as taken: 0 of 8" in await ctl("channels")
    assert '"garageDoorState": "Stopped"' in await ctl("status")
    assert "door open | close" in await ctl("help")
    assert (await ctl("door sideways")).startswith("error:")
    assert (await ctl("nonsense")).startswith("error:")
    assert await ctl("silent on") == "ok\n"
    assert fake.silent
    fake.set_silent(False)
    assert await ctl("offline on") == "ok\n"
    await wait_for(lambda: fake.offline, what="offline")
    with pytest.raises(OSError):
        await asyncio.open_connection(HOST, fake.port)
    await fake.set_offline(False)
    assert (await _raw(fake.port, _get("/status.json"))).startswith(b"HTTP/1.1 200")


async def test_runs_by_hand(unused_port: int) -> None:
    """`python tools/fake_ratgdo.py --port N` starts, answers, and takes `ctl`."""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(TOOL),
        "--port",
        str(unused_port),
        "--travel-time",
        "0.1",
        "--latency",
        "0",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        assert process.stdout is not None
        banner = await asyncio.wait_for(process.stdout.readline(), 10)
        assert f"http://127.0.0.1:{unused_port}".encode() in banner
        ctl = await asyncio.create_subprocess_exec(
            sys.executable,
            str(TOOL),
            "--port",
            str(unused_port),
            "ctl",
            "door",
            "open",
            stdout=asyncio.subprocess.PIPE,
        )
        out, _ = await asyncio.wait_for(ctl.communicate(), 10)
        assert out == b"ok\n"
        await asyncio.sleep(0.3)
        status = (await _raw(unused_port, _get("/status.json"))).split(b"\r\n\r\n", 1)[1]
        assert json.loads(status)["garageDoorState"] == "Open"
    finally:
        process.terminate()
        await process.wait()


async def test_watch_tool_only_reads(fake: FakeRatgdo) -> None:
    """tools/watch_ratgdo.py: status, subscribe, stream, and not one command."""
    tool = TOOL.parent / "watch_ratgdo.py"
    source = tool.read_text(encoding="utf-8")
    for word in (
        "send_command",
        "open_door",
        "close_door",
        "set_light",
        "set_remote",
        "check_login",
    ):
        assert word not in source, word

    watcher = await asyncio.create_subprocess_exec(
        sys.executable,
        str(tool),
        HOST,
        "--port",
        str(fake.port),
        "--seconds",
        "1",
        "--heartbeat",
        "1",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    await wait_for(lambda: fake.connected_channels == [0], timeout=10, what="the watcher's stream")
    fake.open_door()
    out, _ = await asyncio.wait_for(watcher.communicate(), 15)
    text = out.decode()
    assert watcher.returncode == 0, text
    assert "the stream is open" in text
    assert 'CHANGE {"doorUpdateAt": 0' in text
    assert '"garageDoorState": "Opening"' in text
    assert "heartbeat (+" in text
    # no network detail is printed unless asked for
    for private in ("192.0.2", "AA:BB:CC", "11:22:33", "X-HM", "DDEEFF"):
        assert private not in text, private
    assert [(r.method, r.path) for r in fake.requests] == [
        ("GET", "/status.json"),
        ("GET", "/rest/events/subscribe"),
        ("GET", "/rest/events/0"),
    ]
    assert fake.commands == []
    await wait_for(lambda: fake.taken_channels == [], what="the channel freed")
