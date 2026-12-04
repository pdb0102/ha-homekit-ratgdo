"""The entities: their state from the sample, events, commands, odd input."""

from __future__ import annotations

from typing import Any

from homeassistant.components.cover import CoverEntityFeature
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
import pytest

from .conftest import (
    DOMAIN,
    MAC,
    TITLE,
    FakeRatgdo,
    SetupRatgdo,
    entity_id,
    setgdo_requests,
    state_of,
    wait_for,
)


def _record(hass: HomeAssistant, entity: str) -> list[str]:
    """Collect every state the entity goes through from now on."""
    seen: list[str] = []

    @callback
    def changed(event: Event[EventStateChangedData]) -> None:
        new_state = event.data["new_state"]
        if new_state is not None and (not seen or seen[-1] != new_state.state):
            seen.append(new_state.state)

    async_track_state_change_event(hass, [entity], changed)
    return seen


async def test_states_from_the_sample(
    hass: HomeAssistant,
    fake: FakeRatgdo,
    setup_ratgdo: SetupRatgdo,
    entity_registry_enabled_by_default: None,
) -> None:
    """Every entity shows what the sanitized status of the real device says."""
    await setup_ratgdo()

    cover = hass.states.get(entity_id(hass, "cover", "door"))
    assert cover is not None
    assert cover.entity_id == "cover.garage_door_ddeeff"
    assert cover.state == "closed"
    assert cover.attributes["device_class"] == "garage"
    assert cover.attributes["door_state"] == "closed"
    assert cover.attributes["friendly_name"] == TITLE
    # open and close, and no stop: firmware 3.4.4 has no stop command
    assert cover.attributes["supported_features"] == (
        CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE
    )

    assert state_of(hass, "light", "light") == "off"
    assert state_of(hass, "lock", "remote_lockout") == "unlocked"  # remotes "Enabled"
    assert state_of(hass, "binary_sensor", "motion") == "off"
    assert state_of(hass, "binary_sensor", "obstruction") == "off"
    assert state_of(hass, "binary_sensor", "vehicle_present") == "on"  # "Parked"
    assert state_of(hass, "sensor", "vehicle_status") == "parked"
    assert state_of(hass, "sensor", "vehicle_distance") == "168"
    assert state_of(hass, "sensor", "wifi_signal") == "-50"  # from "-50 dBm, Channel 6"
    assert state_of(hass, "sensor", "open_duration") == "14"
    assert state_of(hass, "sensor", "close_duration") == "13"

    names = {
        state.entity_id: state.attributes["friendly_name"] for state in hass.states.async_all()
    }
    assert names == {
        "cover.garage_door_ddeeff": "Garage Door DDEEFF",
        "light.garage_door_ddeeff_light": "Garage Door DDEEFF Light",
        "lock.garage_door_ddeeff_remote_lockout": "Garage Door DDEEFF Remote lockout",
        "binary_sensor.garage_door_ddeeff_motion": "Garage Door DDEEFF Motion",
        "binary_sensor.garage_door_ddeeff_obstruction": "Garage Door DDEEFF Obstruction",
        "binary_sensor.garage_door_ddeeff_vehicle": "Garage Door DDEEFF Vehicle",
        "sensor.garage_door_ddeeff_vehicle_status": "Garage Door DDEEFF Vehicle status",
        "sensor.garage_door_ddeeff_vehicle_distance": "Garage Door DDEEFF Vehicle distance",
        "sensor.garage_door_ddeeff_wi_fi_signal": "Garage Door DDEEFF Wi-Fi signal",
        "sensor.garage_door_ddeeff_opening_time": "Garage Door DDEEFF Opening time",
        "sensor.garage_door_ddeeff_closing_time": "Garage Door DDEEFF Closing time",
    }

    distance = hass.states.get(entity_id(hass, "sensor", "vehicle_distance"))
    assert distance.attributes["unit_of_measurement"] == "cm"
    status = hass.states.get(entity_id(hass, "sensor", "vehicle_status"))
    assert status.attributes["options"] == ["away", "arriving", "departing", "parked"]


async def test_device_and_registry(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """One device; the diagnostic sensors exist but are switched off."""
    entry = await setup_ratgdo()
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert len(devices) == 1
    device = devices[0]
    assert device.identifiers == {(DOMAIN, MAC)}
    assert device.connections == {(dr.CONNECTION_NETWORK_MAC, MAC)}
    assert device.manufacturer == "ratgdo"
    assert device.model == "ratgdo32 disco"
    assert device.sw_version == "3.4.4"
    assert device.name == TITLE
    assert device.configuration_url == f"http://127.0.0.1:{fake.port}"

    registry = er.async_get(hass)
    entries = er.async_entries_for_config_entry(registry, entry.entry_id)
    assert len(entries) == 11
    disabled = {e.unique_id for e in entries if e.disabled_by is not None}
    assert disabled == {f"{MAC}_wifi_signal", f"{MAC}_open_duration", f"{MAC}_close_duration"}
    diagnostic = {e.unique_id for e in entries if e.entity_category is not None}
    assert diagnostic == disabled
    assert len(hass.states.async_all()) == 8


async def test_door_events_in_order(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """Somebody opens and closes the door: opening, open, closing, closed."""
    await setup_ratgdo()
    cover = entity_id(hass, "cover", "door")
    seen = _record(hass, cover)

    fake.open_door()
    await wait_for(lambda: hass.states.get(cover).state == "open", what="door open")
    assert seen == ["opening", "open"]
    assert hass.states.get(cover).attributes["door_state"] == "open"

    fake.close_door()
    await wait_for(lambda: hass.states.get(cover).state == "closed", what="door closed")
    assert seen == ["opening", "open", "closing", "closed"]


async def test_door_stopped_half_way(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """Stopped: Home Assistant shows "open", the attribute keeps "stopped"."""
    await setup_ratgdo()
    cover = entity_id(hass, "cover", "door")
    fake.open_door()
    await wait_for(lambda: hass.states.get(cover).state == "opening", what="opening")
    fake.stop_door()
    await wait_for(
        lambda: hass.states.get(cover).attributes["door_state"] == "stopped", what="stopped"
    )
    assert hass.states.get(cover).state == "open"


async def test_vehicle_events_in_order(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """Parked to Away at once; then arriving and departing with their in-between states."""
    await setup_ratgdo()
    status = entity_id(hass, "sensor", "vehicle_status")
    present = entity_id(hass, "binary_sensor", "vehicle_present")
    seen_status = _record(hass, status)
    seen_present = _record(hass, present)

    fake.set_vehicle("Away")
    await wait_for(lambda: hass.states.get(status).state == "away", what="away")
    assert seen_status == ["away"]
    assert seen_present == ["off"]

    fake.vehicle_arrive()
    await wait_for(lambda: hass.states.get(status).state == "parked", what="parked")
    assert seen_status == ["away", "arriving", "parked"]
    assert seen_present == ["off", "on"]  # present from "Arriving" on

    fake.vehicle_depart()
    await wait_for(lambda: hass.states.get(status).state == "away", what="away again")
    assert seen_status == ["away", "arriving", "parked", "departing", "away"]
    assert seen_present == ["off", "on", "off"]  # gone from "Departing" on


async def test_other_events(
    hass: HomeAssistant,
    fake: FakeRatgdo,
    setup_ratgdo: SetupRatgdo,
    entity_registry_enabled_by_default: None,
) -> None:
    """Light, lock-out, motion, obstruction; distance and signal with the heartbeat."""
    await setup_ratgdo()
    fake.set_light(True)
    fake.set_lock(True)
    fake.set_motion(True)
    fake.set_obstructed(True)
    fake.set_distance(42)
    fake.set_rssi(-71)
    await wait_for(lambda: state_of(hass, "sensor", "wifi_signal") == "-71", what="signal")
    assert state_of(hass, "light", "light") == "on"
    assert state_of(hass, "lock", "remote_lockout") == "locked"
    assert state_of(hass, "binary_sensor", "motion") == "on"
    assert state_of(hass, "binary_sensor", "obstruction") == "on"
    assert state_of(hass, "sensor", "vehicle_distance") == "42"

    fake.set_lock_state("Jammed")
    await wait_for(lambda: state_of(hass, "lock", "remote_lockout") == "jammed", what="jammed")
    fake.set_lock_state("Unknown")
    await wait_for(lambda: state_of(hass, "lock", "remote_lockout") == "unknown", what="unknown")

    fake.open_door()
    await wait_for(lambda: state_of(hass, "cover", "door") == "open", what="open")
    # the pretend door took 0.15 s; the firmware rounds to whole seconds, at least 1
    await wait_for(lambda: state_of(hass, "sensor", "open_duration") == "1", what="duration")


@pytest.mark.parametrize(
    ("domain", "service", "suffix", "field", "final"),
    [
        ("cover", "open_cover", "door", ("garageDoorState", "1"), "open"),
        ("light", "turn_on", "light", ("garageLightOn", "1"), "on"),
        ("lock", "lock", "remote_lockout", ("garageLockState", "1"), "locked"),
    ],
)
@pytest.mark.parametrize("password", [None, "correct horse battery"])
async def test_commands_send_exactly_one_field(
    hass: HomeAssistant,
    fake: FakeRatgdo,
    setup_ratgdo: SetupRatgdo,
    caplog: pytest.LogCaptureFixture,
    domain: str,
    service: str,
    suffix: str,
    field: tuple[str, str],
    final: str,
    password: str | None,
) -> None:
    """A service call is one POST /setgdo with one field, with and without login."""
    caplog.set_level("DEBUG")
    fake.set_password(password)
    await setup_ratgdo(username="admin" if password else None, password=password)
    target = entity_id(hass, domain, suffix)
    challenges_before = fake.auth_challenges

    await hass.services.async_call(domain, service, {ATTR_ENTITY_ID: target}, blocking=True)

    posts = [r for r in fake.requests if r.method == "POST"]
    assert len(posts) == 1
    assert posts[0].path == "/setgdo"
    assert posts[0].status == 200
    assert posts[0].query == []
    assert posts[0].form == [field]
    assert fake.commands == [field]
    assert posts[0].authenticated is (password is not None)
    if password is None:
        assert "authorization" not in posts[0].headers
        assert fake.auth_challenges == 0
    else:
        # The login was checked at set-up; its nonce served the command too.
        assert challenges_before == 1
        assert fake.auth_challenges == 1
        assert password not in caplog.text
        assert "Digest " not in caplog.text
    await wait_for(lambda: hass.states.get(target).state == final, what=final)


async def test_the_opposite_commands(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """Close, off, unlock send "0"."""
    fake.state.update(garageDoorState="Open", garageLightOn=True, garageLockState="Disabled")
    await setup_ratgdo()
    for domain, service, suffix in (
        ("cover", "close_cover", "door"),
        ("light", "turn_off", "light"),
        ("lock", "unlock", "remote_lockout"),
    ):
        await hass.services.async_call(
            domain, service, {ATTR_ENTITY_ID: entity_id(hass, domain, suffix)}, blocking=True
        )
    assert [r.form for r in setgdo_requests(fake)] == [
        [("garageDoorState", "0")],
        [("garageLightOn", "0")],
        [("garageLockState", "0")],
    ]
    await wait_for(lambda: state_of(hass, "cover", "door") == "closed", what="closed")
    assert state_of(hass, "light", "light") == "off"
    assert state_of(hass, "lock", "remote_lockout") == "unlocked"


async def test_stop_is_not_offered(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """A stop call is refused by Home Assistant and nothing reaches the device."""
    await setup_ratgdo()
    cover = entity_id(hass, "cover", "door")
    fake.open_door()
    await wait_for(lambda: hass.states.get(cover).state == "opening", what="opening")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "cover", "stop_cover", {ATTR_ENTITY_ID: cover}, blocking=True
        )
    assert setgdo_requests(fake) == []
    await wait_for(lambda: hass.states.get(cover).state == "open", what="open")


async def test_command_fails_when_the_device_is_away(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """The command is not carried out: the caller is told so."""
    await setup_ratgdo()
    cover = entity_id(hass, "cover", "door")
    fake.set_silent(True)
    with pytest.raises(HomeAssistantError, match="did not carry out"):
        await hass.services.async_call(
            "cover", "open_cover", {ATTR_ENTITY_ID: cover}, blocking=True
        )
    assert fake.commands == []


async def test_time_to_close_countdown_shows_as_closing(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """With the firmware's close delay, the cover is "closing" during the countdown."""
    fake.state.update(garageDoorState="Open", TTCseconds=1)
    await setup_ratgdo()
    cover = entity_id(hass, "cover", "door")
    seen = _record(hass, cover)
    await hass.services.async_call("cover", "close_cover", {ATTR_ENTITY_ID: cover}, blocking=True)
    await wait_for(lambda: hass.states.get(cover).state == "closing", what="closing")
    # the door itself has not moved yet
    assert hass.states.get(cover).attributes["door_state"] == "open"
    await wait_for(lambda: hass.states.get(cover).state == "closed", what="closed")
    assert seen == ["closing", "closed"]


async def test_missing_keys(
    hass: HomeAssistant,
    fake: FakeRatgdo,
    setup_ratgdo: SetupRatgdo,
    entity_registry_enabled_by_default: None,
) -> None:
    """A key the firmware does not send takes one entity away, not the rest."""
    for key in ("vehicleDist", "garageLightOn", "openDuration", "wifiRSSI"):
        del fake.state[key]
    fake.state["distanceSensor"] = True
    await setup_ratgdo()
    assert state_of(hass, "sensor", "vehicle_distance") == "unavailable"
    assert state_of(hass, "light", "light") == "unavailable"
    assert state_of(hass, "sensor", "open_duration") == "unavailable"
    assert state_of(hass, "sensor", "wifi_signal") == "unavailable"
    assert state_of(hass, "cover", "door") == "closed"
    assert state_of(hass, "sensor", "vehicle_status") == "parked"
    assert state_of(hass, "binary_sensor", "vehicle_present") == "on"
    assert state_of(hass, "sensor", "close_duration") == "13"

    # The key turns up later (an event carries it): the entity comes to life.
    fake.set_light(True)
    await wait_for(lambda: state_of(hass, "light", "light") == "on", what="light")


async def test_no_distance_sensor(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """A board without the distance sensor sends no vehicle keys at all."""
    fake.state["distanceSensor"] = False
    entry = await setup_ratgdo()
    assert state_of(hass, "sensor", "vehicle_status") == "unavailable"
    assert state_of(hass, "sensor", "vehicle_distance") == "unavailable"
    assert state_of(hass, "binary_sensor", "vehicle_present") == "unavailable"
    assert state_of(hass, "cover", "door") == "closed"
    device = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)[0]
    assert device.model == "ratgdo32"


async def test_unknown_keys_and_values(
    hass: HomeAssistant,
    fake: FakeRatgdo,
    setup_ratgdo: SetupRatgdo,
    entity_registry_enabled_by_default: None,
) -> None:
    """Keys nobody knows are ignored; values nobody knows become "unknown"."""
    fake.state["somethingNew"] = {"nested": [1, 2, 3]}
    fake.state["encDoorPosition"] = 37
    entry = await setup_ratgdo()
    assert entry.runtime_data.data["somethingNew"] == {"nested": [1, 2, 3]}
    assert state_of(hass, "cover", "door") == "closed"

    def send(values: dict[str, Any]) -> None:
        fake.state.update(values)
        fake.send_raw_event(
            "event: message\ndata: "
            + __import__("json").dumps({**values, "upTime": fake.up_time()})
            + "\n\n"
        )

    send({"garageDoorState": "Sideways", "anotherNewKey": True})
    cover = entity_id(hass, "cover", "door")
    await wait_for(lambda: hass.states.get(cover).state == "unknown", what="unknown door")
    assert hass.states.get(cover).attributes["door_state"] == "unknown"

    send({"garageDoorState": "Unknown"})  # what the firmware sends before it knows
    await wait_for(lambda: entry.runtime_data.data["garageDoorState"] == "Unknown", what="event")
    assert hass.states.get(cover).state == "unknown"

    send(
        {
            "garageDoorState": 3,
            "garageLightOn": "yes",
            "garageLockState": 1,
            "garageMotion": "true",
            "garageObstructed": None,
            "vehicleStatus": "Hovering",
            "vehicleDist": "far",
            "wifiRSSI": "no signal",
            "closeDuration": [13],
        }
    )
    await wait_for(lambda: state_of(hass, "sensor", "vehicle_status") == "unknown", what="unknown")
    for platform, suffix in (
        ("cover", "door"),
        ("light", "light"),
        ("lock", "remote_lockout"),
        ("binary_sensor", "motion"),
        ("binary_sensor", "obstruction"),
        ("binary_sensor", "vehicle_present"),
        ("sensor", "vehicle_distance"),
        ("sensor", "wifi_signal"),
        ("sensor", "close_duration"),
    ):
        assert state_of(hass, platform, suffix) == "unknown", suffix

    send({"garageDoorState": "Open"})
    await wait_for(lambda: hass.states.get(cover).state == "open", what="open")
