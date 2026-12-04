#!/usr/bin/env python3
"""Walk the integration through one session inside a bare Home Assistant.

The tests run on the Home Assistant version the test plugin brings. This
script needs no test plugin: it starts the core of whatever Home Assistant is
installed for the Python that runs it, loads the integration from
custom_components/, and uses it against the pretend device on 127.0.0.1:
add it through the dialog (web password on, wrong password first), read the
entities, open the door, switch the light, lose and regain the event stream,
make the diagnostics, unload.

So it can check a Home Assistant version the plugin does not offer yet:

    uv venv --python 3.14 /tmp/ha-smoke
    uv pip install --python /tmp/ha-smoke/bin/python homeassistant==2026.11.2
    /tmp/ha-smoke/bin/python tools/smoke_ha.py

It talks to 127.0.0.1 only. Home Assistant's own DNS resolver would start
mDNS on the local network; it is replaced by a plain one before any
connection is made, and nothing here looks a name up.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import os
from pathlib import Path
import shutil
import sys
import tempfile
from unittest.mock import patch

import homeassistant  # noqa: F401 - first, before anything imports httpx

from aiohttp.resolver import ThreadedResolver

from homeassistant import auth, bootstrap, config_entries, loader
from homeassistant.auth import auth_store
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import (
    area_registry as ar,
    category_registry as cr,
    device_registry as dr,
    entity,
    entity_registry as er,
    floor_registry as fr,
    frame,
    issue_registry as ir,
    label_registry as lr,
    restore_state as rs,
    translation,
)

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT / "tools"))

from fake_ratgdo import FakeRatgdo

DOMAIN = "homekit_ratgdo"
DOOR = "cover.garage_door_ddeeff"
LIGHT = "light.garage_door_ddeeff_light"
VEHICLE = "binary_sensor.garage_door_ddeeff_vehicle"
PASSWORD = "smoke-test-password"  # of the pretend device


async def wait_for(condition: Callable[[], object], what: str, timeout: float = 10) -> None:
    """Wait until the condition holds."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not condition():
        if loop.time() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.02)


async def bare_home_assistant(config_dir: Path) -> HomeAssistant:
    """Start the core: registries, config entries, no integrations of its own."""
    hass = HomeAssistant(str(config_dir))
    hass.auth = auth.AuthManager(hass, auth_store.AuthStore(hass), {}, {})
    hass.config.skip_pip = True
    hass.config_entries = config_entries.ConfigEntries(hass, {"_": "not empty"})
    await hass.config_entries.async_initialize()
    frame.async_setup(hass)
    entity.async_setup(hass)
    loader.async_setup(hass)
    hass.data[translation.TRANSLATION_FLATTEN_CACHE] = translation._TranslationCache(hass)
    dr.async_setup(hass)
    for registry in (ar, cr, dr, er, fr, ir, lr, rs):
        await registry.async_load(hass)
    hass.data[bootstrap.DATA_REGISTRIES_LOADED] = None
    hass.set_state(CoreState.running)
    return hass


async def session(hass: HomeAssistant, fake: FakeRatgdo) -> None:
    """One session with the pretend device."""
    flows = hass.config_entries.flow
    result = await flows.async_init(DOMAIN, context={"source": "user"})
    assert result["step_id"] == "user", result
    result = await flows.async_configure(
        result["flow_id"], {"host": "127.0.0.1", "port": fake.port}
    )
    assert result["step_id"] == "login", result
    result = await flows.async_configure(
        result["flow_id"], {"username": "admin", "password": "wrong"}
    )
    assert result["errors"] == {"base": "invalid_auth"}, result
    result = await flows.async_configure(
        result["flow_id"], {"username": "admin", "password": PASSWORD}
    )
    assert result["type"].value == "create_entry", result
    entry = result["result"]
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.LOADED, entry.state
    print(f"added through the dialog: {entry.title}, unique id {entry.unique_id}")

    coordinator = entry.runtime_data
    await wait_for(lambda: coordinator.stream_connected, "the event stream")
    states = {state.entity_id: state.state for state in hass.states.async_all()}
    for name, value in sorted(states.items()):
        print(f"  {name:52s} {value}")
    assert states[DOOR] == "closed"
    assert len(states) == 8

    await hass.services.async_call("cover", "open_cover", {"entity_id": DOOR}, blocking=True)
    await wait_for(lambda: hass.states.get(DOOR).state == "opening", "opening")
    await wait_for(lambda: hass.states.get(DOOR).state == "open", "open")
    await hass.services.async_call("light", "turn_on", {"entity_id": LIGHT}, blocking=True)
    await wait_for(lambda: hass.states.get(LIGHT).state == "on", "the light")
    fake.set_vehicle("Away")
    await wait_for(lambda: hass.states.get(VEHICLE).state == "off", "the vehicle gone")
    assert fake.commands == [("garageDoorState", "1"), ("garageLightOn", "1")]
    print("commands with login and events: ok")

    fake.drop_streams()
    await wait_for(lambda: not coordinator.stream_connected, "the stream lost")
    await wait_for(lambda: coordinator.stream_connected, "the stream back")
    assert fake.taken_channels == [0]
    print("reconnect on the same channel: ok")

    from custom_components.homekit_ratgdo.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    diagnostics = str(await async_get_config_entry_diagnostics(hass, entry))
    assert "AA:BB" not in diagnostics
    assert "192.0.2" not in diagnostics
    assert PASSWORD not in diagnostics
    device = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)[0]
    print(f"device: {device.manufacturer}, {device.model}, firmware {device.sw_version}")

    assert await hass.config_entries.async_unload(entry.entry_id)
    await wait_for(lambda: fake.connected_channels == [], "the stream closed")
    print("unload closes the stream: ok")

    seen = sorted({f"{request.method} {request.path}" for request in fake.requests})
    print("requests the pretend device saw:", ", ".join(seen))
    assert not fake.violations, fake.violations
    assert fake.max_in_flight <= 1


async def main() -> None:
    """Set everything up, run the session, take everything down."""
    config_dir = Path(tempfile.mkdtemp(prefix="ha-smoke-"))
    os.symlink(PROJECT / "custom_components", config_dir / "custom_components")
    sys.path.insert(0, str(config_dir))

    resolver = ThreadedResolver()
    resolver.real_close = resolver.close  # type: ignore[attr-defined]
    no_mdns = patch(
        "homeassistant.helpers.aiohttp_client._async_make_resolver", return_value=resolver
    )
    no_mdns.start()

    fake = FakeRatgdo(travel_time=0.5, heartbeat_unit=0.2, password=PASSWORD)
    await fake.start()
    hass = await bare_home_assistant(config_dir)
    print(f"Home Assistant {HA_VERSION}, Python {sys.version.split()[0]}")
    try:
        await session(hass, fake)
        print(f"ALL GOOD on Home Assistant {HA_VERSION}")
    finally:
        await hass.async_stop(force=True)
        await fake.stop()
        no_mdns.stop()
        shutil.rmtree(config_dir, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(main())
