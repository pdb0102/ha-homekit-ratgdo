"""What newer firmware offers: the stop (3.4.5 on) and the vehicle flag, with the fall-backs."""

from __future__ import annotations

from homeassistant.components.cover import CoverEntityFeature
from homeassistant.const import ATTR_ENTITY_ID, ATTR_SUPPORTED_FEATURES
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
import pytest

from .conftest import FakeRatgdo, SetupRatgdo, entity_id, setgdo_requests, state_of, wait_for


def _features(hass: HomeAssistant) -> int:
    return hass.states.get(entity_id(hass, "cover", "door")).attributes[ATTR_SUPPORTED_FEATURES]


@pytest.mark.parametrize(
    ("firmware", "stop"),
    [("3.4.4", False), ("3.4.5", True), ("3.5.6", True), ("3.5.6-dev", False), (None, False)],
)
async def test_stop_is_offered_from_3_4_5(
    hass: HomeAssistant,
    fake: FakeRatgdo,
    setup_ratgdo: SetupRatgdo,
    firmware: str | None,
    stop: bool,
) -> None:
    """Open and close always; stop only on firmware that takes it."""
    if firmware is None:
        fake.state.pop("firmwareVersion")
    else:
        fake.state["firmwareVersion"] = firmware
    await setup_ratgdo()
    features = _features(hass)
    assert features & CoverEntityFeature.OPEN
    assert features & CoverEntityFeature.CLOSE
    assert bool(features & CoverEntityFeature.STOP) is stop


async def test_stop_stops_a_moving_door(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """One POST of garageDoorState=2; the door stops and shows as open, stopped."""
    fake.state["firmwareVersion"] = "3.5.6"
    await setup_ratgdo()
    cover = entity_id(hass, "cover", "door")
    fake.open_door()
    await wait_for(lambda: hass.states.get(cover).state == "opening", what="opening")

    await hass.services.async_call("cover", "stop_cover", {ATTR_ENTITY_ID: cover}, blocking=True)

    assert [r.form for r in setgdo_requests(fake)] == [[("garageDoorState", "2")]]
    await wait_for(
        lambda: hass.states.get(cover).attributes.get("door_state") == "stopped", what="stopped"
    )
    assert hass.states.get(cover).state == "open"


async def test_stop_at_rest_is_ignored_by_the_firmware(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """The firmware decides with its own state: a closed door stays closed."""
    fake.state["firmwareVersion"] = "3.5.6"
    await setup_ratgdo()
    cover = entity_id(hass, "cover", "door")

    await hass.services.async_call("cover", "stop_cover", {ATTR_ENTITY_ID: cover}, blocking=True)

    assert [r.form for r in setgdo_requests(fake)] == [[("garageDoorState", "2")]]
    assert fake.state["garageDoorState"] == "Closed"
    assert hass.states.get(cover).state == "closed"


async def test_stop_follows_a_firmware_update(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """Updated to 3.5.6 while running: stop appears at the first status after the restart."""
    await setup_ratgdo()
    cover = entity_id(hass, "cover", "door")
    assert not _features(hass) & CoverEntityFeature.STOP
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "cover", "stop_cover", {ATTR_ENTITY_ID: cover}, blocking=True
        )

    fake.state["firmwareVersion"] = "3.5.6"
    await fake.reboot()
    await wait_for(lambda: _features(hass) & CoverEntityFeature.STOP, what="stop offered")

    fake.open_door()
    await wait_for(lambda: hass.states.get(cover).state == "opening", what="opening")
    await hass.services.async_call("cover", "stop_cover", {ATTR_ENTITY_ID: cover}, blocking=True)
    assert [r.form for r in setgdo_requests(fake)] == [[("garageDoorState", "2")]]


async def test_vehicle_follows_the_flag_when_the_word_goes_stale(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """With the flag, the vehicle sensor is the firmware's detection; the word is still shown."""
    fake.state["vehicleDetected"] = True
    await setup_ratgdo()
    present = entity_id(hass, "binary_sensor", "vehicle_present")
    assert hass.states.get(present).state == "on"

    # What firmware up to 3.5.6 did on 12-04: the detection goes, the word stays.
    fake.set_vehicle_detected(False)
    await wait_for(lambda: hass.states.get(present).state == "off", what="flag off")
    assert state_of(hass, "sensor", "vehicle_status") == "parked"

    # The word is already (stale) "parked": wait on the flag, not on the word.
    fake.vehicle_arrive()
    await wait_for(lambda: hass.states.get(present).state == "on", what="arrived")
    await wait_for(lambda: state_of(hass, "sensor", "vehicle_status") == "parked", what="parked")


async def test_vehicle_from_the_flag_alone(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """The flag without the word still makes a working sensor."""
    fake.state["vehicleDetected"] = False
    fake.state.pop("vehicleStatus")
    await setup_ratgdo()
    present = entity_id(hass, "binary_sensor", "vehicle_present")
    assert hass.states.get(present).state == "off"
    assert state_of(hass, "sensor", "vehicle_status") == "unavailable"


async def test_vehicle_without_the_flag_reads_the_word(
    hass: HomeAssistant, fake: FakeRatgdo, setup_ratgdo: SetupRatgdo
) -> None:
    """Firmware without the flag: the word stands in, as before."""
    assert "vehicleDetected" not in fake.state
    await setup_ratgdo()
    present = entity_id(hass, "binary_sensor", "vehicle_present")
    assert hass.states.get(present).state == "on"  # the sample says Parked
    fake.vehicle_depart()
    await wait_for(lambda: hass.states.get(present).state == "off", what="departing")
