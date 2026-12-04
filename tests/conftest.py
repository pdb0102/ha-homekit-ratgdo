"""Shared pieces of the tests.

Every test talks to the pretend device (tools/fake_ratgdo.py) on 127.0.0.1.
The test plugin lets sockets reach 127.0.0.1 and nothing else, so no test can
touch a real device even by mistake.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
import json
from pathlib import Path
import sys
from typing import Any
from unittest.mock import patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.homekit_ratgdo import const

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "tools"))

from fake_ratgdo import FakeRatgdo  # noqa: E402

DOMAIN = const.DOMAIN
MAC = "aa:bb:cc:dd:ee:ff"
TITLE = "Garage Door DDEEFF"
HOST = "127.0.0.1"

# What the integration may ask of the device. Checked after every test.
ALLOWED_REQUESTS = {
    ("GET", "/status.json"),
    ("GET", "/auth"),
    ("POST", "/setgdo"),
    ("GET", "/rest/events/subscribe"),
    ("GET", "/rest/events/<n>"),
}

SetupRatgdo = Callable[..., Awaitable[MockConfigEntry]]


async def wait_for(condition: Callable[[], Any], timeout: float = 4.0, what: str = "") -> None:
    """Wait until `condition()` is true; fail the test when it takes too long."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not condition():
        if loop.time() > deadline:
            raise AssertionError(f"timed out after {timeout} s waiting for: {what or condition}")
        await asyncio.sleep(0.01)


def entity_id(hass: HomeAssistant, platform: str, suffix: str) -> str:
    """Entity id of the entity whose unique id ends in `suffix`."""
    found = er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{MAC}_{suffix}")
    assert found is not None, f"no {platform} entity {suffix}"
    return found


def state_of(hass: HomeAssistant, platform: str, suffix: str) -> str:
    """State of that entity."""
    state = hass.states.get(entity_id(hass, platform, suffix))
    assert state is not None
    return state.state


def setgdo_requests(fake: FakeRatgdo) -> list[Any]:
    """The POST /setgdo requests the pretend device accepted (HTTP 200)."""
    return [r for r in fake.requests if r.path == "/setgdo" and r.status == 200]


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Let Home Assistant load the integration from custom_components/."""


@pytest.fixture(autouse=True)
def fast_timing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shrink the integration's waiting times so that the tests are quick.

    The pretend device's heartbeat "second" is 50 ms (see the fake fixture).
    """
    monkeypatch.setattr(const, "HEARTBEAT_SECONDS", 1)
    monkeypatch.setattr(const, "STREAM_IDLE_TIMEOUT", 0.4)
    monkeypatch.setattr(const, "RESYNC_INTERVAL", 60.0)
    monkeypatch.setattr(const, "POLL_INTERVAL", 0.25)
    monkeypatch.setattr(const, "RECONNECT_DELAYS", (0.05, 0.1, 0.2, 0.4))
    monkeypatch.setattr(const, "UNAVAILABLE_AFTER", 0.7)
    monkeypatch.setattr(const, "REQUEST_TIMEOUT", 0.5)


@pytest.fixture
def entity_registry_enabled_by_default() -> Iterator[None]:
    """Also create the entities that are switched off by default."""
    with patch(
        "homeassistant.helpers.entity.Entity.entity_registry_enabled_default",
        return_value=True,
    ):
        yield


@pytest.fixture
def sample_status() -> dict[str, Any]:
    """The sanitized status answer of a real ratgdo32 disco, firmware 3.4.4."""
    path = Path(__file__).parent / "fixtures" / "status-v3.4.4-sanitized.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _check_fake(device: FakeRatgdo) -> None:
    """What must hold after every test, whatever it did."""
    assert device.violations == [], "the integration sent something it must never send"
    seen = {
        (r.method, "/rest/events/<n>" if r.path[len("/rest/events/") :].isdigit() else r.path)
        for r in device.requests
        if not r.path.startswith("/__fake__/")
    }
    assert seen <= ALLOWED_REQUESTS, f"unexpected requests: {seen - ALLOWED_REQUESTS}"
    assert device.max_in_flight <= 1, "more than one ordinary request at a time"


@pytest.fixture
async def fake(sample_status: dict[str, Any], socket_enabled: None) -> AsyncIterator[FakeRatgdo]:
    """A pretend ratgdo, started from the sanitized sample, web password off."""
    device = FakeRatgdo(
        status=sample_status,
        travel_time=0.15,
        vehicle_motion_time=0.15,
        heartbeat_unit=0.05,
    )
    await device.start()
    yield device
    await device.stop()
    _check_fake(device)


@pytest.fixture
async def other_fake(socket_enabled: None) -> AsyncIterator[FakeRatgdo]:
    """A second pretend ratgdo with another MAC address."""
    device = FakeRatgdo(travel_time=0.15, heartbeat_unit=0.05)
    device.state["macAddress"] = "AA:BB:CC:00:00:01"
    device.state["deviceName"] = "Garage Door 000001"
    await device.start()
    yield device
    await device.stop()
    _check_fake(device)


@pytest.fixture(autouse=True)
async def unload_entries(hass: HomeAssistant) -> AsyncIterator[None]:
    """Unload what a test set up, so that no task or timer is left behind."""
    yield
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state in (ConfigEntryState.LOADED, ConfigEntryState.SETUP_RETRY):
            await hass.config_entries.async_unload(entry.entry_id)
    for flow in hass.config_entries.flow.async_progress():
        hass.config_entries.flow.async_abort(flow["flow_id"])
    await hass.async_block_till_done()


def make_entry(
    port: int, *, username: str | None = None, password: str | None = None, host: str = HOST
) -> MockConfigEntry:
    """A config entry for the pretend device, as the config flow would store it."""
    data: dict[str, Any] = {CONF_HOST: host, CONF_PORT: port}
    if password:
        data[CONF_USERNAME] = username or "admin"
        data[CONF_PASSWORD] = password
    return MockConfigEntry(domain=DOMAIN, title=TITLE, unique_id=MAC, data=data)


@pytest.fixture
def setup_ratgdo(hass: HomeAssistant, fake: FakeRatgdo) -> SetupRatgdo:
    """Set the integration up against the pretend device and wait for the stream."""

    async def _setup(
        *,
        username: str | None = None,
        password: str | None = None,
        wait_stream: bool = True,
    ) -> MockConfigEntry:
        entry = make_entry(fake.port, username=username, password=password)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        if wait_stream:
            coordinator = entry.runtime_data
            await wait_for(lambda: coordinator.stream_connected, what="the event stream")
            # the status read that follows the opening of the stream
            await wait_for(
                lambda: sum(1 for r in fake.requests if r.path == "/status.json") >= 2,
                what="the status read after the stream opened",
            )
            await hass.async_block_till_done()
        return entry

    return _setup


class CannedServer:
    """A server that gives every request the same answer. Not a ratgdo."""

    def __init__(self, answer: bytes) -> None:
        """Remember the answer."""
        self.answer = answer
        self.port = 0
        self.requests: list[str] = []
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        """Listen on a free port of 127.0.0.1."""
        self._server = await asyncio.start_server(self._handle, HOST, 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        """Stop listening."""
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            self.requests.append(head.split(b"\r\n", 1)[0].decode())
            writer.write(self.answer)
            await writer.drain()
        except asyncio.IncompleteReadError, ConnectionError:
            pass
        finally:
            writer.close()


@pytest.fixture
async def canned_server(
    socket_enabled: None,
) -> AsyncIterator[Callable[[bytes], Awaitable[CannedServer]]]:
    """Start servers that answer with fixed bytes."""
    servers: list[CannedServer] = []

    async def _start(answer: bytes) -> CannedServer:
        server = CannedServer(answer)
        await server.start()
        servers.append(server)
        return server

    yield _start
    for server in servers:
        await server.stop()


@pytest.fixture
def unused_port(socket_enabled: None) -> Iterator[int]:
    """A port on 127.0.0.1 where nothing listens."""
    import socket

    with socket.socket() as sock:
        sock.bind((HOST, 0))
        port = sock.getsockname()[1]
    yield port
