#!/usr/bin/env python3
"""Watch a ratgdo without changing anything: status once, then its events.

This uses the integration's own client (custom_components/homekit_ratgdo/api.py)
the way the integration does, minus Home Assistant and minus every command:

    GET /status.json
    GET /rest/events/subscribe?id=ratgdo-watch&heartbeat=5
    GET /rest/events/<n>?id=ratgdo-watch          (kept open, events printed)

There is no code in this file that opens or closes the door, switches the
light or locks the remotes. It takes one of the device's eight event channels
while it runs and always the same one (the client id is fixed). When it stops,
it closes the connection; the device frees the channel at its next heartbeat.

    .venv/bin/python tools/watch_ratgdo.py 127.0.0.1 --port 8080 --seconds 30

By default it prints no network details: of the status only the values the
entities use, and the names of all keys. `--all-values` prints everything.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
from pathlib import Path
import sys
import time
from typing import Any

import aiohttp

API_FILE = (
    Path(__file__).resolve().parent.parent / "custom_components" / "homekit_ratgdo" / "api.py"
)
CLIENT_ID = "ratgdo-watch"

# The values the entities are made from. Nothing here names a network.
SHOWN = (
    "firmwareVersion",
    "gitRepo",
    "passwordRequired",
    "GDOSecurityType",
    "garageDoorState",
    "garageLockState",
    "garageLightOn",
    "garageMotion",
    "garageObstructed",
    "distanceSensor",
    "vehicleStatus",
    "vehicleDist",
    "wifiRSSI",
    "openDuration",
    "closeDuration",
    "TTCseconds",
    "ttcActive",
    "upTime",
)
HEARTBEAT_KEYS = {"upTime", "freeHeap", "minHeap"}


def load_api() -> Any:
    """Load api.py by its path, so that Home Assistant itself is not needed."""
    spec = importlib.util.spec_from_file_location("ratgdo_api", API_FILE)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["ratgdo_api"] = module
    spec.loader.exec_module(module)
    return module


async def watch(args: argparse.Namespace) -> int:
    """Read the status, then print events until the time is up."""
    api = load_api()
    started = time.monotonic()
    beats: list[float] = []
    last_event = [started]
    counts = {"heartbeats": 0, "changes": 0}

    def stamp() -> str:
        return f"{time.monotonic() - started:7.2f} s"

    def on_event(event: dict[str, Any]) -> None:
        now = time.monotonic()
        extra = {key: value for key, value in event.items() if key not in HEARTBEAT_KEYS}
        if "freeHeap" in event:
            # only heartbeats carry freeHeap; the gap is to the heartbeat before
            gap = now - last_event[0]
            last_event[0] = now
            counts["heartbeats"] += 1
            beats.append(gap)
            text = f"heartbeat (+{gap:.2f} s) upTime={event.get('upTime')}"
            if extra:
                text += "  with " + json.dumps(extra)
        else:
            counts["changes"] += 1
            text = "CHANGE " + json.dumps(event)
        print(f"{stamp()}  {text}", flush=True)

    async with aiohttp.ClientSession() as session:
        client = api.RatgdoClient(session, args.host, args.port, request_timeout=10.0)
        try:
            status = await client.get_status()
        except api.RatgdoError as err:
            print(f"The status could not be read: {err}")
            return 1
        print(f"{stamp()}  status.json: {len(status)} keys")
        if args.all_values:
            print(json.dumps(status, indent=1))
        else:
            for key in SHOWN:
                if key in status:
                    print(f"             {key}: {json.dumps(status[key])}")
            print("             keys:", " ".join(status))

        try:
            channel = await client.subscribe(CLIENT_ID, args.heartbeat)
        except api.RatgdoError as err:
            print(f"No event channel: {err}")
            return 1
        print(f"{stamp()}  subscribed as {CLIENT_ID!r}: channel {channel}", flush=True)
        last_event[0] = time.monotonic()
        try:
            async with asyncio.timeout(args.seconds):
                await client.listen(
                    channel,
                    CLIENT_ID,
                    idle_timeout=max(20.0, 4.0 * args.heartbeat),
                    on_event=on_event,
                    on_open=lambda: print(f"{stamp()}  the stream is open", flush=True),
                )
        except TimeoutError:
            print(f"{stamp()}  time is up, the stream is closed")
        except api.RatgdoError as err:
            print(f"{stamp()}  the stream ended: {err}")
            return 1
        finally:
            spaced = beats[1:]
            if spaced:
                print(
                    f"heartbeats: {counts['heartbeats']}, spacing"
                    f" {min(spaced):.2f} to {max(spaced):.2f} s"
                    f" (asked for {args.heartbeat} s); changes: {counts['changes']}"
                )
            print("The device frees the channel at its next heartbeat.")
    return 0


def main() -> None:
    """Parse the command line and watch."""
    parser = argparse.ArgumentParser(
        description="Watch a ratgdo (HomeKit firmware) without changing anything."
    )
    parser.add_argument("host", help="name or address of the ratgdo")
    parser.add_argument("--port", type=int, default=80)
    parser.add_argument("--seconds", type=float, default=60.0, help="how long to listen")
    parser.add_argument(
        "--heartbeat", type=int, default=5, help="heartbeat to ask for, 0 to 60 seconds"
    )
    parser.add_argument(
        "--all-values", action="store_true", help="print the whole status, network details too"
    )
    args = parser.parse_args()
    try:
        raise SystemExit(asyncio.run(watch(args)))
    except KeyboardInterrupt:
        print("\nstopped; the stream is closed")


if __name__ == "__main__":
    main()
