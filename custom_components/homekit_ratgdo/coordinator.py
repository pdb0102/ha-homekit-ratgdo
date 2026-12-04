"""Keeps the state of one ratgdo: full status, event stream, polling fallback.

How the state is kept current:

1. At setup the whole status is read once (`/status.json`).
2. Then a background task subscribes to the device's server-sent events,
   opens the stream and merges every event into the state. An event carries
   only the keys that changed; a heartbeat carries `upTime`, `freeHeap`,
   `minHeap` and, when they changed, `vehicleDist` and `wifiRSSI`.
3. As soon as the stream is open the whole status is read again, and then
   every `RESYNC_INTERVAL`. That closes the gap between the first read and the
   stream, and picks up anything an event did not carry.
4. When the stream breaks or goes quiet, the task tries again after a growing
   pause, and polls `/status.json` every `POLL_INTERVAL` in the meantime.
5. When nothing at all has been heard for `UNAVAILABLE_AFTER`, the entities
   become unavailable until the device answers again.

The client id used to subscribe is fixed per config entry. The firmware gives
a known id its old channel back, so reconnecting never takes a second one of
the device's eight channels.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from . import const
from .api import (
    RatgdoAuthError,
    RatgdoClient,
    RatgdoConnectionError,
    RatgdoError,
    RatgdoResponseError,
    firmware_stops,
)
from .const import (
    CHECKED_FIRMWARE,
    DOMAIN,
    KEY_FIRMWARE,
    KEY_PASSWORD_REQUIRED,
    KEY_UPTIME,
    LOGGER,
    QUIET_KEYS,
)

type RatgdoConfigEntry = ConfigEntry[RatgdoCoordinator]

_LOCKS = f"{DOMAIN}_request_locks"


@callback
def request_lock(hass: HomeAssistant, host: str, port: int) -> asyncio.Lock:
    """The lock all requests to one device share: one request at a time.

    The running integration and the dialogs (set-up, new login, new address)
    each make their own client; with this they still take turns.
    """
    locks: dict[tuple[str, int], asyncio.Lock] = hass.data.setdefault(_LOCKS, {})
    return locks.setdefault((host.lower(), port), asyncio.Lock())


async def _cancel_and_wait(task: asyncio.Task[Any]) -> None:
    """Cancel a task and wait until it has really ended.

    One cancellation can get lost: when it arrives in the same instant as a
    timeout inside the task, the task may see only the timeout and carry on.
    So the cancellation is repeated until the task is done.
    """
    while not task.done():
        task.cancel()
        await asyncio.wait([task], timeout=1.0)


class RatgdoCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """The state of one ratgdo, pushed by the device, polled when it must be."""

    config_entry: RatgdoConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: RatgdoConfigEntry, client: RatgdoClient, mac: str
    ) -> None:
        """Set up without talking to the device yet."""
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.title}",
            # No timer of the coordinator's own: the run task below does it.
            update_interval=None,
        )
        self.client = client
        self.mac = mac
        # Always the same for this config entry (see the module text).
        self.client_id = f"ha-{entry.entry_id}"
        self.data = {}
        self.device_available = False
        self.stream_connected = False

        self._last_seen: float | None = None
        self._last_status_try = 0.0
        self._event_uptime: dict[str, int] = {}
        self._newest_event_uptime: int | None = None
        self._stream_events = 0
        self._heartbeat: int | None = const.HEARTBEAT_SECONDS
        self._run_task: asyncio.Task[None] | None = None
        self._unavailable_timer: CALLBACK_TYPE | None = None
        self._stopping = False
        self._noted_firmware: str | None = None
        self._stream_problem_logged = False
        self._status_ok = True

    # -- life cycle ------------------------------------------------------------
    async def _async_update_data(self) -> dict[str, Any]:
        """Read the whole status. Used for the first read and for manual refreshes."""
        self._last_status_try = time.monotonic()
        try:
            status = await self.client.get_status()
        except RatgdoError as err:
            self._arm_unavailable_timer()
            raise UpdateFailed(f"Cannot read the status of the ratgdo: {err}") from err
        return self._merge_status(status)

    @callback
    def async_start(self) -> None:
        """Start listening to the device's events."""
        if self._run_task is None:
            self._stopping = False
            self._run_task = self.config_entry.async_create_background_task(
                self.hass, self._run(), name=f"{DOMAIN} events {self.mac}"
            )

    async def async_shutdown(self) -> None:
        """Stop listening: close the event stream and wait until it is closed."""
        self._stopping = True
        self._cancel_unavailable_timer()
        if (task := self._run_task) is not None:
            self._run_task = None
            await _cancel_and_wait(task)
        self.stream_connected = False
        await super().async_shutdown()

    # -- the run task ------------------------------------------------------------
    async def _run(self) -> None:
        """Keep the event stream up; poll while it is down."""
        failures = 0
        while not self._stopping:
            self._stream_events = 0
            try:
                await self._stream_once()
            except RatgdoError as err:
                self._note_stream_down(err)
            except Exception:  # noqa: BLE001 - the task must outlive a surprise
                LOGGER.exception("Unexpected error while listening to the ratgdo %s", self.mac)
                self._arm_unavailable_timer()
            failures = 0 if self._stream_events else failures + 1
            delays = const.RECONNECT_DELAYS
            next_try = time.monotonic() + delays[min(failures, len(delays) - 1)]
            # Until the next try: the status every POLL_INTERVAL, at once if the
            # last read is that old already.
            while not self._stopping and (now := time.monotonic()) < next_try:
                poll_due = self._last_status_try + const.POLL_INTERVAL
                if now >= poll_due:
                    was_answering = self._status_ok
                    if await self._read_status() and not was_answering:
                        # The device is back after a silence: do not wait out
                        # the long pause, try the stream now.
                        failures = 0
                        break
                    continue
                await asyncio.sleep(min(next_try, poll_due) - now)

    async def _stream_once(self) -> None:
        """Subscribe, open the stream, and read it until it ends."""
        self._event_uptime.clear()
        self._newest_event_uptime = None
        try:
            channel = await self.client.subscribe(self.client_id, self._heartbeat)
        except RatgdoResponseError as err:
            if err.status == 400 and self._heartbeat is not None:
                # A firmware that does not take the heartbeat argument: ask the
                # way the device's own page does, from now on.
                LOGGER.debug("Subscribing with a heartbeat was refused, asking without")
                self._heartbeat = None
                channel = await self.client.subscribe(self.client_id, None)
            else:
                raise

        resync: asyncio.Task[None] | None = None

        @callback
        def opened() -> None:
            nonlocal resync
            self.stream_connected = True
            if self._mark_seen():
                self.async_update_listeners()
            if self._stream_problem_logged:
                self._stream_problem_logged = False
                LOGGER.warning("The ratgdo %s gives an event stream again", self.mac)
            LOGGER.debug("Event stream of %s is open on %s", self.mac, channel)
            resync = self.config_entry.async_create_background_task(
                self.hass, self._resync_loop(), name=f"{DOMAIN} resync {self.mac}"
            )

        try:
            await self.client.listen(
                channel,
                self.client_id,
                idle_timeout=const.STREAM_IDLE_TIMEOUT,
                on_event=self._handle_event,
                on_open=opened,
            )
        finally:
            was_connected = self.stream_connected
            self.stream_connected = False
            if resync is not None:
                await _cancel_and_wait(resync)
            if was_connected and not self._stopping:
                self.async_update_listeners()

    async def _resync_loop(self) -> None:
        """While the stream is up: the whole status now, and again now and then."""
        while self.stream_connected and not self._stopping:
            await self._read_status()
            if self.stream_connected:
                await asyncio.sleep(const.RESYNC_INTERVAL)

    async def _read_status(self) -> bool:
        """Read the whole status; never raises. Returns whether it worked."""
        self._last_status_try = time.monotonic()
        try:
            status = await self.client.get_status()
        except RatgdoError as err:
            LOGGER.debug("Status of %s not read: %s", self.mac, err)
            self._status_ok = False
            self._arm_unavailable_timer()
            return False
        self._status_ok = True
        self.async_set_updated_data(self._merge_status(status))
        return True

    def _note_stream_down(self, err: RatgdoError) -> None:
        if self._stopping:
            return
        if isinstance(err, RatgdoConnectionError) or self._stream_problem_logged:
            LOGGER.debug("Event stream of %s is down: %s", self.mac, err)
        else:
            # The device answers, but the stream cannot be had (all channels
            # taken, or a firmware that works differently). Said once.
            self._stream_problem_logged = True
            LOGGER.warning(
                "The ratgdo %s gives no event stream (%s); polling its status every %g s instead"
                " and trying again from time to time",
                self.mac,
                err,
                const.POLL_INTERVAL,
            )
        self._arm_unavailable_timer()

    # -- merging -------------------------------------------------------------------
    @callback
    def _handle_event(self, event: dict[str, Any]) -> None:
        """Merge one event into the state."""
        self._stream_events += 1
        changed = self._mark_seen()
        uptime = event.get(KEY_UPTIME)
        if isinstance(uptime, int) and not isinstance(uptime, bool):
            self._newest_event_uptime = uptime
        else:
            uptime = None
        for key, value in event.items():
            if uptime is not None:
                self._event_uptime[key] = uptime
            if key not in self.data or self.data[key] != value:
                self.data[key] = value
                if key not in QUIET_KEYS:
                    changed = True
        if changed:
            self.async_update_listeners()

    def _merge_status(self, status: dict[str, Any]) -> dict[str, Any]:
        """Make the new state from a whole status answer.

        The answer replaces the state: a key it lacks is gone. One exception:
        a key that an event has set after the answer was written keeps the
        event's value. Both carry `upTime`, the device's clock, to tell.
        """
        self._mark_seen()
        status_uptime = status.get(KEY_UPTIME)
        newest = self._newest_event_uptime
        if isinstance(status_uptime, int) and newest is not None:
            if status_uptime < newest - const.REBOOT_MARGIN_MS:
                # upTime began again: the device restarted, the events are old.
                self._event_uptime.clear()
                self._newest_event_uptime = None
            else:
                for key, event_uptime in self._event_uptime.items():
                    if event_uptime > status_uptime and key in self.data:
                        status[key] = self.data[key]
        self._after_status(status)
        return status

    def _after_status(self, status: dict[str, Any]) -> None:
        """Things to look at whenever a whole status came in."""
        firmware = status.get(KEY_FIRMWARE)
        if isinstance(firmware, str) and firmware != self._noted_firmware:
            self._noted_firmware = firmware
            if firmware not in CHECKED_FIRMWARE:
                LOGGER.warning(
                    "The ratgdo %s runs firmware %s. This integration was checked against %s and"
                    " uses the web page's own interface, which may have changed",
                    self.mac,
                    firmware,
                    " and ".join(CHECKED_FIRMWARE),
                )
            # Show the version on the device page, also after a firmware update.
            registry = dr.async_get(self.hass)
            for device in dr.async_entries_for_config_entry(registry, self.config_entry.entry_id):
                if (DOMAIN, self.mac) in device.identifiers and device.sw_version != firmware:
                    registry.async_update_device(device.id, sw_version=firmware)
        if status.get(KEY_PASSWORD_REQUIRED) is True and not self.client.has_credentials:
            # The web password was switched on and none is stored: commands
            # would fail. Ask for it now (this does nothing if already asked).
            self.config_entry.async_start_reauth(self.hass)

    # -- what the firmware offers ------------------------------------------------
    # Read from the latest status each time, so a firmware update shows at the
    # first status after the device restarted, without a reload.
    @property
    def firmware(self) -> str | None:
        """The firmware version the device reported last, None if it did not."""
        value = self.data.get(KEY_FIRMWARE)
        return value if isinstance(value, str) else None

    @property
    def can_stop(self) -> bool:
        """The firmware takes a stop command (3.4.5 or later)."""
        return firmware_stops(self.firmware)

    # -- availability --------------------------------------------------------------
    def _mark_seen(self) -> bool:
        """Note that the device answered. Returns True if it had been unavailable.

        The caller then has the entities write their state.
        """
        self._last_seen = time.monotonic()
        self._cancel_unavailable_timer()
        if self.device_available:
            return False
        self.device_available = True
        if self.data:
            LOGGER.info("The ratgdo %s answers again", self.mac)
        return True

    def _cancel_unavailable_timer(self) -> None:
        if self._unavailable_timer is not None:
            self._unavailable_timer()
            self._unavailable_timer = None

    def _arm_unavailable_timer(self) -> None:
        """Have the entities go unavailable when the silence has lasted long enough."""
        if self._unavailable_timer is not None or not self.device_available or self._stopping:
            return
        last_seen = self._last_seen if self._last_seen is not None else time.monotonic()
        remaining = max(0.0, last_seen + const.UNAVAILABLE_AFTER - time.monotonic())
        self._unavailable_timer = async_call_later(self.hass, remaining, self._silence_over)

    @callback
    def _silence_over(self, _now: Any) -> None:
        self._unavailable_timer = None
        if self._last_seen is not None and (
            time.monotonic() - self._last_seen < const.UNAVAILABLE_AFTER
        ):
            return
        if self.device_available:
            self.device_available = False
            LOGGER.info(
                "The ratgdo %s has not answered for %d s", self.mac, const.UNAVAILABLE_AFTER
            )
            self.async_update_listeners()

    # -- commands ------------------------------------------------------------------
    async def async_command(self, send: Callable[[], Any]) -> None:
        """Send one command and turn what can go wrong into Home Assistant errors."""
        try:
            await send()
        except RatgdoAuthError as err:
            # The device wants a login it did not get: ask the user for it.
            self.config_entry.async_start_reauth(self.hass)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="login_needed"
            ) from err
        except RatgdoError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        if self._mark_seen():
            self.async_update_listeners()
