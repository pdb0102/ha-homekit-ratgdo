# HomeKit ratgdo for Home Assistant

A Home Assistant custom integration for a [ratgdo](https://github.com/ratgdo/homekit-ratgdo32)
garage door controller that runs the **HomeKit firmware** and stays paired with Apple Home.

## Why this exists

The ratgdo is a small board that sits on a Chamberlain or LiftMaster opener. With its HomeKit
firmware it pairs straight with Apple Home, which is fast and reliable. The catch is that a
HomeKit accessory pairs with one controller at a time, so Home Assistant can't join in through
HomeKit, and switching the board to the ESPHome firmware means giving up the direct Apple Home
pairing.

The HomeKit firmware also serves a small web page, and that page has an interface of its own.
This integration uses that interface. Home Assistant gets the door, the light, the remote
lockout and the vehicle sensor, can open and close the door, and is told about changes by the
device within a second. Apple Home carries on exactly as before: this is a second path to the
same opener, not a replacement.

## What it doesn't do

- It doesn't touch HomeKit. It can't pair or unpair anything.
- It doesn't use a published API, because the firmware doesn't have one. It talks to the
  device the way the device's own web page does, so a firmware update could break it. See
  [Before you update the firmware](#before-you-update-the-firmware).
- It never changes settings, reboots the device or updates its firmware. It sends exactly
  three commands: door, light and remote lockout.
- It only offers Stop on firmware 3.4.5 or later. Older firmware has no stop command on its web
  interface, and the value newer firmware uses for "stop" makes older firmware close the door,
  so the integration never sends it there. (On older firmware, asking the door to open while
  it's closing makes the firmware stop it, just as the wall button does.)

## What it has been tested with

- Firmware **3.4.4** and **3.5.6**, read from the source at those tags of
  `ratgdo/homekit-ratgdo32` (`src/web.cpp`, `src/www/functions.js`, `src/comms.cpp`,
  `src/vehicle.cpp`).
- A pretend device built from that source (`tools/fake_ratgdo.py`). Every test runs against
  it; no test talks to a real ratgdo.
- One real status reply from a ratgdo32 disco, with its network details replaced
  (`tests/fixtures/status-v3.4.4-sanitized.json`).
- One real ratgdo32 disco in daily use since November 2026, with its web password off: on
  3.4.4 at first, since December on 3.5.6 with the vehicle change described
  [below](#the-vehicle-sensor). The door state follows the door as it moves, and the light and
  the door both work from Home Assistant.

Three things have only been tested against the pretend device so far: logging in when the
device's web password is on, stopping the door, and reading `vehicleDetected`.

If the device reports a firmware version other than 3.4.4 or 3.5.6, the integration writes a
warning to the log and carries on.

## Installation

### With HACS

1. In HACS, open the menu (three dots, top right) and choose **Custom repositories**.
2. Add `https://github.com/pdb0102/ha-homekit-ratgdo` with the type **Integration**.
3. Find "HomeKit ratgdo" in HACS, download it, and restart Home Assistant.

### By hand

1. Copy the folder `custom_components/homekit_ratgdo` into `/config/custom_components/` on
   your Home Assistant.
2. Restart Home Assistant.

### Setting it up

Go to **Settings → Devices & services → Add integration** and search for **Garage Door**
(that's the name the integration shows in Home Assistant; its domain is `homekit_ratgdo`).
Enter the ratgdo's address and leave the port at 80. If the web password on the ratgdo is off,
leave the user name and password empty.

You may not need to type anything: the firmware announces itself on the network with mDNS (the
same mechanism that finds printers), so Home Assistant often offers the ratgdo under
**Discovered** on its own.

To change the address or the login later, open the integration, choose the three dots, then
**Reconfigure**.

It needs Home Assistant 2026.10 or newer and installs no extra Python packages.

## The entities

You get one device, named the way the ratgdo names itself.

| Entity | What it shows | Notes |
|---|---|---|
| Cover (the garage door) | open, closed, opening, closing | Can open and close the door, and stop it on firmware 3.4.5 or later. The attribute `door_state` holds the firmware's own word, which can also be `stopped` or `unknown`; a stopped door shows as open. |
| Light | on, off | The opener's light. |
| Lock "Remote lockout" | locked, unlocked, jammed | Locked means the radio remotes are disabled. It does **not** mean the door is bolted. |
| Binary sensor "Motion" | on, off | |
| Binary sensor "Obstruction" | problem, ok | |
| Binary sensor "Vehicle" | detected, clear | The firmware's own detection, `vehicleDetected`, where it sends one; otherwise on while the status says Parked or Arriving. |
| Sensor "Vehicle status" | away, arriving, departing, parked | The firmware's own four states. |
| Sensor "Vehicle distance" | centimeters | Updated with the heartbeat, at most every 5 seconds. |
| Sensor "Wi-Fi signal" | dBm | Diagnostic; off by default. |
| Sensors "Opening time" and "Closing time" | seconds | Diagnostic; off by default. The firmware's median of its last few timed runs. |

The remote lockout is a lock rather than a switch because that's how the firmware treats it
(including a "jammed" state), it's how Apple Home shows it, and "turn everything off" actions
leave locks alone.

If the firmware stops sending one value, only that entity becomes unavailable. A door state the
integration doesn't recognize shows as "unknown".

### The vehicle sensor

When a vehicle leaves within 5 minutes of the door moving, the firmware's status goes Parked,
Departing, Away, with Departing lasting about 5 seconds. At other times it goes straight from
Parked to Away. Arriving works the same way in reverse.

Up to and including 3.5.6, that status can go stale. Once a vehicle has been detected without
the door moving, the next departure can leave the status at "Parked", while the firmware's own
detection, the one HomeKit shows as occupancy, correctly says the vehicle has gone. This was
seen on a real device. Firmware that also sends its detection itself, as `vehicleDetected`,
avoids the problem; that change is not in an official release as of 3.5.6. Where the firmware
sends `vehicleDetected`, the binary sensor "Vehicle" follows it; otherwise it falls back to the
status. If all you want to know is whether a vehicle is there, use the binary sensor.

## With or without a web password

The ratgdo can protect its web page with a user name and password ("Require Password" in its
settings). The integration works either way.

- **Reading the state never needs the login.** Status and events come through with or without
  a password.
- **Commands need the login when the password is on.** The integration then uses HTTP digest
  authentication, which never sends the password itself over the network.
- If the password is off, leave the login empty and the integration won't send one.
- If the password is on, the setup dialog asks for it and checks it.
- If you turn the password on later, Home Assistant shows a "Reauthentication required" notice
  for the integration, within 5 minutes or at the next command. The state keeps updating in
  the meantime.
- If you change the password on the ratgdo, the next command fails and Home Assistant asks for
  the new one.

Home Assistant keeps the password in its own configuration storage, as it does for every
integration.

**A word of advice:** with the password off, anything on your network can open the garage door
with a single request. Turning it on costs nothing with this integration.

## How it stays in sync

1. It reads the device's full status once.
2. It subscribes to the device's event stream and keeps that connection open. The device sends
   each change as it happens, plus a heartbeat every 5 seconds.
3. Every 5 minutes it reads the full status again, to pick up anything an event didn't carry.
4. If the stream breaks or goes quiet for 20 seconds, it reconnects, and reads the status every
   30 seconds until the stream is back.
5. If the device hasn't answered for 60 seconds, the entities become unavailable.

It sends one request at a time. The device has 8 event channels, and the integration always
uses the same one.

## Diagnostics

The diagnostics download (the integration's menu, then **Download diagnostics**) is safe to
attach to an issue as it is. It's
built from an allow-list: only status values known to say nothing about your network or your
household are shown, and everything else, including any key a newer firmware adds, appears by
name with its value replaced. Left out are the address, the MAC, the network name, the device
name, the login, the time zone, the HomeKit pairing code and the times the door last moved.

## Before you update the firmware

Because the integration relies on the web page's own interface, it's worth checking a few
things before you update the ratgdo, and again afterwards.

1. Read the release notes for changes to the web page, `status.json`, `setgdo` or the events.
2. After the update, look at the Home Assistant log. A single warning about the new version is
   expected.
3. Check that the door state follows a real door movement within a second. If it lags by up
   to 30 seconds, the event stream no longer works and the integration has fallen back to
   polling; the log will say so.
4. Try the light first. It's the harmless command.

Known changes between 3.4.4 and 3.5.6, none of which break the integration:

- `garageDoorState=2` means "stop" from 3.4.5 on; on 3.4.4 and older it means "close". The
  integration sends it only to firmware that reports 3.4.5 or later.
- The page can also log in with an `X-API-Key` header. Digest login still works.
- New status keys appeared. The integration ignores keys it doesn't use, and the diagnostics
  show the harmless ones.

## For developers

### The pretend device

`tools/fake_ratgdo.py` behaves like the firmware and listens on 127.0.0.1 only. It needs
nothing but Python.

```
python tools/fake_ratgdo.py --port 8080
python tools/fake_ratgdo.py --port 8080 --password secret
```

Open `http://127.0.0.1:8080/status.json` to see its status, and steer it from a second
terminal:

```
python tools/fake_ratgdo.py --port 8080 ctl door open
python tools/fake_ratgdo.py --port 8080 ctl vehicle depart
python tools/fake_ratgdo.py --port 8080 ctl drop
python tools/fake_ratgdo.py --port 8080 ctl help
```

`ctl help` lists every command: door, light, lock, motion, obstruction, vehicle, distance,
dropping the event streams, not answering, going offline, rebooting, and turning the password
on and off.

It records every request. Anything the integration must never send (`/reset`, `/reboot`,
`/update`, a settings key) gets a harmless answer and shows up in `ctl violations`.

### Watching a real ratgdo without changing anything

`tools/watch_ratgdo.py` reads the status once and then prints events as they arrive. It uses
the integration's own client and contains no code that sends a command.

```
.venv/bin/python tools/watch_ratgdo.py <address> --seconds 60
```

It prints the values the entities use and the names of all status keys, but no network
details unless you add `--all-values`. While it runs it uses one of the device's 8 event
channels (always the same one) and gives it back when it stops.

### The tests

The tests need Python 3.14 and `uv`.

```
uv venv --python 3.14 .venv
uv pip install --python .venv/bin/python -r requirements_test.txt
.venv/bin/python -m pytest
```

They run on Home Assistant 2026.10.4, the newest version the test plugin
(`pytest-homeassistant-custom-component` 0.13.375) supports. The plugin lets the tests reach
127.0.0.1 and nothing else.

To try a newer Home Assistant without the plugin, use the smoke script. It starts a bare Home
Assistant core and walks the integration through one session with the pretend device.

```
uv venv --python 3.14 /tmp/ha-smoke
uv pip install --python /tmp/ha-smoke/bin/python homeassistant==2026.11.2
/tmp/ha-smoke/bin/python tools/smoke_ha.py
```

### Files

```
custom_components/homekit_ratgdo/
  api.py           everything sent to the device, and the two allow-lists
  coordinator.py   status, event stream, reconnecting, polling, availability
  config_flow.py   the dialogs: add, found on the network, new login, new address
  cover.py light.py lock.py binary_sensor.py sensor.py entity.py
  diagnostics.py   the diagnostics download, with private details removed
  const.py         names, firmware values, all timings
tools/fake_ratgdo.py   the pretend device
tools/watch_ratgdo.py  read-only: status and events of a real device
tools/smoke_ha.py      one session inside a bare Home Assistant
tests/                 the tests
```

## License

MIT. See [LICENSE](LICENSE).
