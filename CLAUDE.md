# ha-homekit-ratgdo: working on this repository

A Home Assistant custom integration (domain `homekit_ratgdo`, shown as "Garage Door") for a ratgdo on the **HomeKit firmware** (`ratgdo/homekit-ratgdo32`, checked against 3.4.4). The device stays paired with Apple Home; the integration uses the firmware's own local web interface as a second path. `README.md` is for users and says what was tested and how.

## Layout
- `custom_components/homekit_ratgdo/`: the integration (local push, no outside Python packages). `api.py` holds everything sent to the device and **the two allow-lists**: `SETGDO_ALLOWED` (only `garageDoorState`, `garageLightOn` and `garageLockState`, with fixed values, are ever posted to `/setgdo`) and `ALLOWED_PATHS` (`/reset`, `/reboot`, `/update` and the Wi-Fi pages are never called).
- `tools/fake_ratgdo.py`: the pretend device, built from the firmware's source; every test runs against it, on 127.0.0.1.
- `tools/watch_ratgdo.py <address> --seconds N`: a read-only watcher of a real device (no command code).
- `tools/smoke_ha.py`: one session in a bare Home Assistant core.
- `tests/`: the tests; `tests/fixtures/` holds one real status reply with made-up network details.

## Running the tests
```sh
uv venv --python 3.14 .venv
uv pip install --python .venv/bin/python -r requirements_test.txt
.venv/bin/python -m pytest -q
.venv/bin/ruff check . && .venv/bin/ruff format --check .
```
The test plugin pins its own Home Assistant version (see `requirements_test.txt`). `tools/smoke_ha.py` covers a newer core: install `homeassistant==<version>` into a separate venv and run it there.

## Rules
- **Commands go only through the allow-lists in `api.py`.** Never add a path or a `/setgdo` key around them; the tests and the pretend device's `ctl violations` check every refusal.
- **Tests talk only to 127.0.0.1.** Nothing in this repository may contact a real device except `tools/watch_ratgdo.py`, which has no command code. A command to a real door, light or lock is a live step its owner takes, watching the door.
- **Nothing of any household:** no real addresses (use `192.0.2.x`), no real MACs (use `00:00:5e:00:53:xx` or the placeholders the tests already use), no network names, no HomeKit pairing codes. `tests/test_packaging.py` scans for addresses and MACs.
- **Stop is gated by the firmware version** (`firmware_stops()` in `api.py`): `garageDoorState=2` stops from 3.4.5 on and closes the door before it, so `checked_command()` lets it through only with a plain version of 3.4.5 or later in hand. Features that a status key announces (`vehicleDetected`) are read by the key, not the version.
- **The diagnostics download is an allow-list** (`diagnostics.py`): a status key shows its value only if it says nothing about the network or the household; everything else, and every key a newer firmware adds, is shown by name only.
- This is the web page's own interface, not a published one: before supporting a new firmware, read its source (`src/web.cpp`, `src/www/functions.js`) and the README's section on firmware updates.
- Standard library only in shipped code: `manifest.json` lists no requirements.
