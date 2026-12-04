"""Following the device: stream, reconnect, polling, availability, unload, login."""

from __future__ import annotations

import asyncio
from typing import Any

from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
import pytest

from custom_components.homekit_ratgdo import const

from .conftest import (
    DOMAIN,
    FakeRatgdo,
    SetupRatgdo,
    entity_id,
    make_entry,
    state_of,
    wait_for,
)


def _count(fake: FakeRatgdo, path: str) -> int:
    return sum(1 for r in fake.requests if r.path == path)


def _reauth_flows(hass: HomeAssistant) -> list[Any]:
    return [
        flow
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"]["source"] == SOURCE_REAUTH
    ]


async def test_start_sequence(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """Status, subscribe, stream, status again; then nothing but the stream."""
    entry = await setup_ratgdo()
    assert [(r.method, r.path, r.query) for r in fake.requests] == [
        ("GET", "/status.json", []),
        ("GET", "/rest/events/subscribe", [("id", f"ha-{entry.entry_id}"), ("heartbeat", "1")]),
        ("GET", "/rest/events/0", [("id", f"ha-{entry.entry_id}")]),
        ("GET", "/status.json", []),
    ]
    assert fake.connected_channels == [0]
    assert entry.runtime_data.stream_connected
    assert entry.runtime_data.device_available

    # While the stream is up, the device is left alone.
    await asyncio.sleep(0.6)
    assert len(fake.requests) == 4


async def test_resync_while_the_stream_is_up(
    hass: HomeAssistant,
    fake: FakeRatgdo,
    setup_ratgdo: SetupRatgdo,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Now and then the whole status is read again and catches a lost event."""
    monkeypatch.setattr(const, "RESYNC_INTERVAL", 0.2)
    await setup_ratgdo()
    # A change the device never sends an event for (as if the write had failed).
    fake.state["garageLightOn"] = True
    fake._remember_reported()  # noqa: SLF001
    await wait_for(lambda: state_of(hass, "light", "light") == "on", what="the resync")
    assert fake.connected_channels == [0]


async def test_reconnect_after_a_dropped_stream(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """The stream breaks: it is opened again on the same channel, and what
    happened in between is read from the status.
    """
    entry = await setup_ratgdo()
    coordinator = entry.runtime_data
    for round_number in range(1, 4):
        subscribes = _count(fake, "/rest/events/subscribe")
        fake.drop_streams()
        # changed while nobody listened: no event will ever say so
        fake.state["garageLightOn"] = round_number % 2 == 1
        fake._remember_reported()  # noqa: SLF001
        await wait_for(
            lambda: (
                _count(fake, "/rest/events/subscribe") > subscribes and coordinator.stream_connected
            ),
            what="the reconnect",
        )
        wanted = "on" if round_number % 2 == 1 else "off"
        await wait_for(lambda: state_of(hass, "light", "light") == wanted, what="the light")
        # never more than our one channel
        assert fake.taken_channels == [0]
        assert fake.subscription_count == 1
    assert state_of(hass, "cover", "door") == "closed"

    # and events flow again
    fake.open_door()
    await wait_for(lambda: state_of(hass, "cover", "door") == "open", what="open")


async def test_quiet_stream_is_replaced(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """No heartbeat any more, connection still open: taken for dead, opened anew."""
    entry = await setup_ratgdo()
    coordinator = entry.runtime_data
    fake.set_silent(True)
    await wait_for(lambda: not coordinator.stream_connected, what="the stream given up")
    fake.set_silent(False)
    await wait_for(lambda: coordinator.stream_connected, what="the stream back")
    await wait_for(lambda: fake.connected_channels == [0], what="one channel")
    assert fake.taken_channels == [0]
    assert state_of(hass, "cover", "door") == "closed"


async def test_polling_while_the_stream_is_down(
    hass: HomeAssistant,
    fake: FakeRatgdo,
    setup_ratgdo: SetupRatgdo,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """All eight channels are taken: the status is polled, and said once."""
    fake.take_all_channels()
    entry = await setup_ratgdo(wait_stream=False)
    coordinator = entry.runtime_data
    assert state_of(hass, "cover", "door") == "closed"

    fake.open_door()  # no listener: only a poll can show it
    await wait_for(lambda: state_of(hass, "cover", "door") == "open", what="door open by poll")
    assert not coordinator.stream_connected
    assert coordinator.device_available

    polls = _count(fake, "/status.json")
    started = asyncio.get_running_loop().time()
    await wait_for(lambda: _count(fake, "/status.json") >= polls + 4, what="four more polls")
    elapsed = asyncio.get_running_loop().time() - started
    # every POLL_INTERVAL (0.25 s here), not faster
    assert 0.7 <= elapsed <= 2.0
    # the tries to subscribe grow apart; they do not come with every poll
    assert _count(fake, "/rest/events/subscribe") < _count(fake, "/status.json")
    assert caplog.text.count("gives no event stream") == 1

    # A channel becomes free: the stream comes up, polling stops.
    fake.free_ghost_channels()
    await wait_for(lambda: coordinator.stream_connected, what="the stream")
    await asyncio.sleep(0.1)
    polls = _count(fake, "/status.json")
    await asyncio.sleep(0.6)
    assert _count(fake, "/status.json") == polls
    fake.close_door()
    await wait_for(lambda: state_of(hass, "cover", "door") == "closed", what="closed by event")


async def test_unavailable_and_back(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """The device goes away: unavailable after a while. It returns: all is back."""
    entry = await setup_ratgdo()
    coordinator = entry.runtime_data
    started = asyncio.get_running_loop().time()
    await fake.set_offline(True)
    await wait_for(lambda: state_of(hass, "cover", "door") == "unavailable", what="unavailable")
    elapsed = asyncio.get_running_loop().time() - started
    assert elapsed >= const.UNAVAILABLE_AFTER - 0.1  # not at the first hiccup
    for platform, suffix in (
        ("light", "light"),
        ("lock", "remote_lockout"),
        ("binary_sensor", "motion"),
        ("sensor", "vehicle_status"),
    ):
        assert state_of(hass, platform, suffix) == "unavailable"
    assert not coordinator.device_available

    # It keeps asking, gently: the status every POLL_INTERVAL.
    fake.state["garageDoorState"] = "Open"
    await fake.set_offline(False)
    await wait_for(lambda: state_of(hass, "cover", "door") == "open", what="back")
    assert state_of(hass, "light", "light") == "off"
    await wait_for(lambda: coordinator.stream_connected, what="the stream back")
    assert fake.taken_channels == [0]


async def test_available_again_is_shown_at_once(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """Any sign of life brings the entities back, not only a status answer."""
    entry = await setup_ratgdo()
    coordinator = entry.runtime_data

    def gone() -> None:
        coordinator.device_available = False
        coordinator.async_update_listeners()
        assert state_of(hass, "cover", "door") == "unavailable"

    gone()
    await coordinator.async_command(coordinator.client.check_login)  # an answered request
    assert state_of(hass, "cover", "door") == "closed"

    gone()
    coordinator._handle_event({"upTime": fake.up_time(), "freeHeap": 1})  # noqa: SLF001
    assert state_of(hass, "cover", "door") == "closed"

    gone()
    fake.drop_streams()  # the stream opens again: that is a sign of life too
    await wait_for(lambda: state_of(hass, "cover", "door") == "closed", what="back")


async def test_short_outage_does_not_flap(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """Away for less than UNAVAILABLE_AFTER: the entities keep their state."""
    await setup_ratgdo()
    cover = entity_id(hass, "cover", "door")
    seen: list[str] = []
    hass.bus.async_listen(
        "state_changed",
        lambda event: (
            seen.append(event.data["new_state"].state) if event.data["entity_id"] == cover else None
        ),
    )
    await fake.set_offline(True)
    await asyncio.sleep(0.3)
    await fake.set_offline(False)
    await asyncio.sleep(1.0)
    assert "unavailable" not in seen
    assert state_of(hass, "cover", "door") == "closed"


async def test_device_restart(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """After a restart the device's clock starts again; the new state is taken."""
    entry = await setup_ratgdo()
    fake.open_door()
    await wait_for(lambda: state_of(hass, "cover", "door") == "open", what="open")
    fake.state["garageDoorState"] = "Closed"
    await fake.reboot()
    await wait_for(lambda: state_of(hass, "cover", "door") == "closed", what="closed after restart")
    await wait_for(lambda: entry.runtime_data.stream_connected, what="the stream back")
    assert entry.runtime_data.data["upTime"] < 5000


async def test_old_status_does_not_overwrite_a_newer_event(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """A status answer written before an event must not undo the event."""
    entry = await setup_ratgdo()
    coordinator = entry.runtime_data
    now = fake.up_time()
    old_status = {**fake.status(), "upTime": now, "garageLightOn": False}

    coordinator._handle_event({"garageLightOn": True, "upTime": now + 50})  # noqa: SLF001
    merged = coordinator._merge_status(dict(old_status))  # noqa: SLF001
    assert merged["garageLightOn"] is True  # the event was newer
    assert merged["garageDoorState"] == "Closed"

    newer_status = {**old_status, "upTime": now + 100}
    assert coordinator._merge_status(dict(newer_status))["garageLightOn"] is False  # noqa: SLF001

    # upTime far below the last event's: the device restarted, its word counts.
    coordinator._handle_event({"garageLightOn": True, "upTime": now + 500_000})  # noqa: SLF001
    restarted = {**old_status, "upTime": 1200}
    assert coordinator._merge_status(dict(restarted))["garageLightOn"] is False  # noqa: SLF001


async def test_unload_closes_the_stream(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """Unloading closes the connection, frees the channel, and ends all traffic."""
    entry = await setup_ratgdo()
    assert fake.connected_channels == [0]

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    # the device sees the closed connection and frees the channel at its next heartbeat
    await wait_for(lambda: fake.connected_channels == [], what="the stream closed")
    await wait_for(lambda: fake.taken_channels == [], what="the channel freed")
    requests = len(fake.requests)
    await asyncio.sleep(0.8)
    assert len(fake.requests) == requests
    assert state_of(hass, "cover", "door") == "unavailable"

    # and it can be set up again
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(lambda: entry.runtime_data.stream_connected, what="the stream")
    assert fake.taken_channels == [0]


async def test_reload_keeps_one_channel(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """Reloading several times never takes a second channel: the client id is fixed."""
    entry = await setup_ratgdo()
    for _ in range(3):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await wait_for(lambda: entry.runtime_data.stream_connected, what="the stream")
        await wait_for(lambda: fake.connected_channels == [0], what="one stream")
        assert fake.taken_channels == [0]
    ids = {r.query[0][1] for r in fake.requests if r.path == "/rest/events/subscribe"}
    assert ids == {f"ha-{entry.entry_id}"}


async def test_not_ready_when_the_device_is_away(
    hass: HomeAssistant, fake: FakeRatgdo, unused_port: int
) -> None:
    """No answer at set-up: Home Assistant will try again by itself."""
    entry = make_entry(unused_port)
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_another_device_at_the_address(hass: HomeAssistant, other_fake: FakeRatgdo) -> None:
    """A different MAC answers: set-up stops, nothing is subscribed or sent."""
    entry = make_entry(other_fake.port)
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert [r.path for r in other_fake.requests] == ["/status.json"]


async def test_subscribe_without_heartbeat_when_refused(
    hass: HomeAssistant,
    fake: FakeRatgdo,
    setup_ratgdo: SetupRatgdo,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A device that refuses the heartbeat argument is asked the page's way."""
    monkeypatch.setattr(const, "HEARTBEAT_SECONDS", 99)  # the firmware takes 0 to 60
    entry = await setup_ratgdo()
    queries = [r.query for r in fake.requests if r.path == "/rest/events/subscribe"]
    assert queries == [
        [("id", f"ha-{entry.entry_id}"), ("heartbeat", "99")],
        [("id", f"ha-{entry.entry_id}")],
    ]
    assert fake.subscriptions[0].heartbeat_interval == 1  # the firmware's default


# -- login ------------------------------------------------------------------------
async def test_a_401_starts_reauthentication(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """The web password is switched on later: the next command asks for a new login."""
    entry = await setup_ratgdo()
    cover = entity_id(hass, "cover", "door")
    assert not _reauth_flows(hass)

    fake.set_password("now there is one")
    with pytest.raises(HomeAssistantError, match="asks for a login"):
        await hass.services.async_call(
            "cover", "open_cover", {ATTR_ENTITY_ID: cover}, blocking=True
        )
    await hass.async_block_till_done()

    flows = _reauth_flows(hass)
    assert len(flows) == 1
    assert flows[0]["context"]["entry_id"] == entry.entry_id
    assert fake.commands == []  # the door did not move
    assert state_of(hass, "cover", "door") == "closed"  # and the state is still read
    assert entry.state is ConfigEntryState.LOADED

    # Entering the login repairs it.
    result = await hass.config_entries.flow.async_configure(
        flows[0]["flow_id"], {"username": "admin", "password": "now there is one"}
    )
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    await wait_for(lambda: entry.state is ConfigEntryState.LOADED, what="the reload")
    await hass.services.async_call("cover", "open_cover", {ATTR_ENTITY_ID: cover}, blocking=True)
    assert fake.commands == [("garageDoorState", "1")]


async def test_changed_password_starts_reauthentication(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """The password on the device was changed while Home Assistant ran."""
    fake.set_password("first")
    await setup_ratgdo(username="admin", password="first")
    assert not _reauth_flows(hass)
    fake.set_password("second")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "light", "turn_on", {ATTR_ENTITY_ID: entity_id(hass, "light", "light")}, blocking=True
        )
    await hass.async_block_till_done()
    assert len(_reauth_flows(hass)) == 1
    assert fake.commands == []


async def test_wrong_stored_login_is_noticed_at_setup(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """Set-up checks the login once; a wrong one is asked for, the state still works."""
    fake.set_password("right")
    entry = await setup_ratgdo(username="admin", password="wrong")
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert len(_reauth_flows(hass)) == 1
    assert state_of(hass, "cover", "door") == "closed"


async def test_password_switched_on_is_noticed_without_a_command(
    hass: HomeAssistant,
    fake: FakeRatgdo,
    setup_ratgdo: SetupRatgdo,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The status says "password required" and none is stored: ask for it."""
    monkeypatch.setattr(const, "RESYNC_INTERVAL", 0.2)
    await setup_ratgdo()
    assert not _reauth_flows(hass)
    fake.set_password("new")
    await wait_for(lambda: _reauth_flows(hass), what="the reauth dialog")
    assert fake.auth_challenges == 0  # found from the status alone


# -- firmware version -----------------------------------------------------------------
async def test_other_firmware_is_said_once(
    hass: HomeAssistant,
    fake: FakeRatgdo,
    setup_ratgdo: SetupRatgdo,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A firmware other than the checked one works, with one warning in the log."""
    monkeypatch.setattr(const, "RESYNC_INTERVAL", 0.1)
    fake.state["firmwareVersion"] = "3.5.0"
    entry = await setup_ratgdo()
    await asyncio.sleep(0.4)
    assert caplog.text.count("was checked against 3.4.4") == 1
    assert state_of(hass, "cover", "door") == "closed"

    # A firmware update while running: the device page shows the new version.
    fake.state["firmwareVersion"] = "3.6.0"
    device_registry = dr.async_get(hass)
    await wait_for(
        lambda: (
            [
                device.sw_version
                for device in dr.async_entries_for_config_entry(device_registry, entry.entry_id)
            ]
            == ["3.6.0"]
        ),
        what="the new version",
    )
    assert caplog.text.count("was checked against 3.4.4") == 2
    assert entry.state is ConfigEntryState.LOADED


async def test_checked_firmware_is_not_warned_about(
    hass: HomeAssistant,
    fake: FakeRatgdo,
    setup_ratgdo: SetupRatgdo,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Firmware 3.4.4: no warning."""
    await setup_ratgdo()
    assert "was checked against" not in caplog.text
