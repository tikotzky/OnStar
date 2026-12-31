"""Data coordinator and remote-start timer for OnStar."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    START_POLL_TIMEOUT,
    LocationFix,
    OnStarAuthError,
    OnStarClient,
    OnStarError,
    OnStarRateLimited,
    cabin_temperature_entitled,
    command_completion_time,
    command_error,
    command_payload,
    INVALID_VEHICLE_STATE,
    OnStarCommandFailed,
    remote_start_features,
)
from .const import (
    CONF_ALLOW_EXTENSION,
    CONF_CAR_CHECK_MINUTES,
    DEFAULT_CAR_CHECK_MINUTES,
    PROBE_WAIT_SECONDS,
    RUN_CHECK_SECONDS,
    CONF_LIVE_INTERVAL,
    CONF_PARKED_INTERVAL,
    CONF_RUN_MINUTES_PER_START,
    CONF_SCAN_INTERVAL,
    CONF_SEND_TEMPERATURE,
    DEFAULT_ALLOW_EXTENSION,
    DEFAULT_CABIN_F,
    DEFAULT_LIVE_INTERVAL,
    DEFAULT_PARKED_INTERVAL,
    DEFAULT_RUN_MINUTES_PER_START,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    EXTEND_LEAD_SECONDS,
    EXTEND_LOCKOUT_SECONDS,
    EXTENSION_NOT_SUPPORTED,
    IGNITION_POLL_SECONDS,
    MAX_LOCATION_BACKOFF,
    MAX_LOCATION_FAILURES,
    SEND_TEMPERATURE_ALWAYS,
    SEND_TEMPERATURE_AUTO,
)

_LOGGER = logging.getLogger(__name__)

type OnStarConfigEntry = ConfigEntry[OnStarRuntimeData]


@dataclass
class OnStarRuntimeData:
    client: OnStarClient
    coordinator: OnStarCoordinator
    location: OnStarLocationCoordinator
    remote_start: RemoteStartManager
    details: dict[str, Any]
    commands: set[str] | None  # None = unknown, assume everything
    options_snapshot: dict[str, Any] = field(default_factory=dict)


class OnStarCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Polls diagnostics."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: OnStarClient) -> None:
        minutes = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {client.vin}",
            update_interval=timedelta(minutes=minutes),
        )
        self.client = client
        self.units: dict[str, str] = {}  # last good unit per element (GM sometimes sends null)

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            return {"diagnostics": await self.client.diagnostics()}
        except OnStarAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except OnStarError as err:
            raise UpdateFailed(f"OnStar update failed: {err}") from err


class OnStarLocationCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Polls GM's cached location: quickly while the car is driving, slowly otherwise."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: OnStarClient) -> None:
        self._live_interval = timedelta(
            seconds=entry.options.get(CONF_LIVE_INTERVAL, DEFAULT_LIVE_INTERVAL)
        )
        self._parked_interval = timedelta(
            seconds=entry.options.get(CONF_PARKED_INTERVAL, DEFAULT_PARKED_INTERVAL)
        )
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {client.vin} location",
            update_interval=self._parked_interval,
        )
        self.client = client
        self._failures = 0

    @property
    def fix(self) -> LocationFix:
        return LocationFix.from_response(self.data or {})

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            loc = await self.client.location()
        except OnStarAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except OnStarError as err:
            self._back_off(err)
            if self.data and self._failures < MAX_LOCATION_FAILURES:
                _LOGGER.debug("Keeping the last OnStar location: %s", err)
                return self.data
            raise UpdateFailed(f"OnStar location failed: {err}") from err
        self._accept(loc)
        return loc

    def _accept(self, loc: dict[str, Any]) -> None:
        self._failures = 0
        self.update_interval = (
            self._live_interval
            if LocationFix.from_response(loc).is_live()
            else self._parked_interval
        )

    def _back_off(self, err: OnStarError) -> None:
        """Double the wait on each failure; a rate limit starts from the parked interval."""
        self._failures += 1
        wait = self.update_interval or self._parked_interval
        if isinstance(err, OnStarRateLimited):
            wait = max(wait, self._parked_interval)
        wait = min(wait * 2, timedelta(seconds=MAX_LOCATION_BACKOFF))
        if isinstance(err, OnStarRateLimited) and err.retry_after:
            wait = max(wait, timedelta(seconds=err.retry_after))
        self.update_interval = wait

    async def async_refresh_location(self) -> None:
        """Ask the car for a fresh position (slow, counts against GM limits)."""
        try:
            loc = await self.client.location(refresh=True)
        except OnStarAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except OnStarError as err:
            raise HomeAssistantError(f"Location refresh failed: {err}") from err
        self._accept(loc)
        self.async_set_updated_data(loc)


class RemoteStartManager:
    """Remote start with an adjustable run time, tracked the way GM's app does.

    The car runs for a fixed time per start that GM reports in the vehicle
    details (remoteStartTimer); no command carries a duration. So:
      * shorter than one cycle -> start, then send cancelStart at the requested time
      * longer than one cycle  -> start, then extend once shortly before the first
        cycle ends (a second start with the app's startRequest body), then cancel
        at the requested time

    The end time counts from the completion time GM returns for the command.
    While a run is on, the car's ignition state is read every 10 seconds, as in
    the app, so a run that ends early or is taken over by a driver is noticed.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: OnStarClient,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.client = client
        self.vehicle_minutes, self.extension_type = remote_start_features(details)
        self.temperature_entitled = cabin_temperature_entitled(details, client.vin)
        self.cabin_fahrenheit: float = DEFAULT_CABIN_F  # set by the temperature number entity
        self.started_at: datetime | None = None
        self.ends_at: datetime | None = None
        self.extended = False
        self.last_error: str | None = None
        # What the car reported with the last start: whether the climate is on
        # and how warm the cabin is.
        self.preconditioning: str | None = None
        self.cabin_celsius: float | None = None
        self.ignition: str | None = None
        self.ignition_changed: datetime | None = None
        # What the car itself last reported, read after asking it to report in.
        self.car: dict[str, tuple[Any, datetime | None]] = {}
        self.car_checked: datetime | None = None
        self.started_elsewhere = False
        self._stopped_at: datetime | None = None
        self._check_unsubs: list[CALLBACK_TYPE] = []
        self._unsubs: list[CALLBACK_TYPE] = []
        self._listeners: list[Callable[[], None]] = []

    # ---- config ----------------------------------------------------------
    @property
    def per_start_minutes(self) -> float:
        """Minutes the car runs per start: GM's figure for this car, else the option."""
        if self.vehicle_minutes:
            return self.vehicle_minutes
        return float(self.entry.options.get(CONF_RUN_MINUTES_PER_START, DEFAULT_RUN_MINUTES_PER_START))

    @property
    def allow_extension(self) -> bool:
        if self.extension_type == EXTENSION_NOT_SUPPORTED:
            return False
        return bool(self.entry.options.get(CONF_ALLOW_EXTENSION, DEFAULT_ALLOW_EXTENSION))

    @property
    def sends_temperature(self) -> bool:
        """Whether a start carries a cabin temperature, as the app's does for entitled vehicles."""
        choice = self.entry.options.get(CONF_SEND_TEMPERATURE, SEND_TEMPERATURE_AUTO)
        if choice == SEND_TEMPERATURE_AUTO:
            return self.temperature_entitled
        return choice == SEND_TEMPERATURE_ALWAYS

    def _start(self) -> Any:
        return self.client.start(
            cabin_fahrenheit=self.cabin_fahrenheit if self.sends_temperature else None
        )

    @property
    def max_minutes(self) -> float:
        per = self.per_start_minutes
        if not self.allow_extension:
            return per
        return per - EXTEND_LEAD_SECONDS / 60 + per

    @property
    def is_running(self) -> bool:
        return self.ends_at is not None and self.ends_at > dt_util.utcnow()

    # ---- listeners -------------------------------------------------------
    @callback
    def async_add_listener(self, cb: Callable[[], None]) -> CALLBACK_TYPE:
        self._listeners.append(cb)

        def _remove() -> None:
            self._listeners.remove(cb)

        return _remove

    @callback
    def _notify(self) -> None:
        for cb in list(self._listeners):
            cb()

    @callback
    def _clear_timers(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()

    # ---- asking the car ----------------------------------------------------
    @callback
    def async_start_checks(self) -> None:
        """Ask the car now and then whether a remote start is on."""
        minutes = float(self.entry.options.get(CONF_CAR_CHECK_MINUTES, DEFAULT_CAR_CHECK_MINUTES))
        if minutes > 0:
            self._check_unsubs.append(
                async_track_time_interval(self.hass, self.async_check_car, timedelta(minutes=minutes))
            )

    async def async_check_car(self, _now: datetime | None = None) -> None:
        """Ask the car to report in, then read what it said."""
        asked = dt_util.utcnow()
        try:
            await self.client.car_state(probe=True)
        except OnStarError as err:
            _LOGGER.debug("OnStar car check failed: %s", err)
            return

        async def _read(_later: datetime) -> None:
            await self._async_read_car(asked)

        self._check_unsubs.append(async_call_later(self.hass, PROBE_WAIT_SECONDS, _read))

    @property
    def car_reports_running(self) -> bool | None:
        """Whether the car last said a remote start is on; None if it has not said."""
        remote = self.car.get("REMOTE_START_STATUS", (None, None))[0]
        cabin = self.car.get("CABIN_PRECONDITIONING_REQUEST", (None, None))[0]
        if remote is None and cabin is None:
            return None
        return str(remote).upper() == "TRUE" or str(cabin).upper() == "ACTIVE"

    async def _async_read_car(self, asked: datetime) -> None:
        try:
            state = await self.client.car_state()
        except OnStarError as err:
            _LOGGER.debug("OnStar car read failed: %s", err)
            return
        if self._stopped_at and asked < self._stopped_at:
            return  # asked before the run was stopped
        reported = [when for _value, when in state.values() if when]
        if not reported or max(reported) < asked - timedelta(seconds=PROBE_WAIT_SECONDS):
            return  # the car did not answer this time; keep what we had
        if state != self.car:
            _LOGGER.info("OnStar car state: %s", {k: v[0] for k, v in state.items()})
        self.car = state
        self.car_checked = max(reported)
        running = self.car_reports_running
        now = dt_util.utcnow()
        if running and not self.is_running:
            # Started from GM's app, the key fob or the car's own schedule.
            self._clear_timers()
            self.started_elsewhere = True
            self.started_at = now
            self.ends_at = now + timedelta(minutes=self.per_start_minutes)
            self._watch_run(self.per_start_minutes * 60)
        elif running is False and self.is_running and self.started_at and self.started_at < asked:
            self._stopped()
            return
        self._notify()

    def _watch_run(self, seconds: float) -> None:
        self._unsubs.append(async_call_later(self.hass, seconds, self._async_expired))
        self._unsubs.append(
            async_track_time_interval(self.hass, self.async_check_car, timedelta(seconds=RUN_CHECK_SECONDS))
        )

    @callback
    def _stopped(self) -> None:
        self._clear_timers()
        self.started_elsewhere = False
        # What the car said before this is out of date; ask it again.
        self.car = {}
        self._stopped_at = dt_util.utcnow()
        self.hass.async_create_task(self.async_check_car())
        self.started_at = None
        self.ends_at = None
        self.preconditioning = None
        self.cabin_celsius = None
        self._notify()

    @callback
    def async_shutdown(self) -> None:
        self._clear_timers()
        for unsub in self._check_unsubs:
            unsub()
        self._check_unsubs.clear()

    # ---- actions ---------------------------------------------------------
    async def async_start(self, minutes: float) -> None:
        if minutes <= 0:
            raise HomeAssistantError("Run time must be more than 0 minutes")
        capped = min(float(minutes), self.max_minutes)
        if capped < minutes:
            _LOGGER.info(
                "Requested %s min remote start; capping to %.1f min (vehicle limit)", minutes, capped
            )
        self._clear_timers()
        reply = await self._send(self._start, "Remote start")
        self._read_car_report(reply)

        per = self.per_start_minutes
        now = dt_util.utcnow()
        self.extended = False
        self.started_at = command_completion_time(reply) or now
        if abs((self.started_at - now).total_seconds()) > START_POLL_TIMEOUT:
            self.started_at = now  # a completion time that far off is not this command's
        self.ends_at = self.started_at + timedelta(minutes=capped)

        extend_in = max(per * 60 - EXTEND_LEAD_SECONDS, EXTEND_LOCKOUT_SECONDS)
        if capped > per:
            self._unsubs.append(async_call_later(self.hass, extend_in, self._async_extend))
        if capped < per or (capped > per and capped < self.max_minutes):
            self._unsubs.append(async_call_later(self.hass, capped * 60, self._async_timed_cancel))
        else:
            # Let the car shut itself off; just clear our state afterwards.
            self._unsubs.append(async_call_later(self.hass, capped * 60, self._async_expired))
        self._unsubs.append(
            async_track_time_interval(
                self.hass, self._async_check_ignition, timedelta(seconds=IGNITION_POLL_SECONDS)
            )
        )
        self._unsubs.append(
            async_track_time_interval(self.hass, self.async_check_car, timedelta(seconds=RUN_CHECK_SECONDS))
        )
        self.started_elsewhere = False
        self._notify()

    def _read_car_report(self, reply: Any) -> None:
        payload = command_payload(reply)
        self.preconditioning = payload.get("cabinPreconditioningStatus")
        temperature = payload.get("estimatedCabinTemperature")
        self.cabin_celsius = temperature if isinstance(temperature, (int, float)) else None
        if self.sends_temperature and payload and self.preconditioning != "ACTIVE":
            self.last_error = f"Car reported cabin preconditioning {self.preconditioning}, not ACTIVE"
            _LOGGER.warning("OnStar remote start: %s", self.last_error)

    async def async_set_temperature(self, fahrenheit: float) -> None:
        """Remember the cabin temperature; while running, send it to the car as the app does."""
        self.cabin_fahrenheit = fahrenheit
        if self.is_running and self.sends_temperature:
            self._read_car_report(await self._send(self._start, "Temperature change"))
        self._notify()

    async def async_cancel(self) -> None:
        self._clear_timers()
        try:
            await self._send(self.client.cancel_start, "Cancel remote start")
        except HomeAssistantError as err:
            cause = err.__cause__
            reply = cause.data if isinstance(cause, OnStarCommandFailed) else None
            if command_error(reply).get("code") == INVALID_VEHICLE_STATE:
                # The car is being driven or otherwise out of a remote start, so the run is over.
                error = self.last_error
                self._stopped()
                self.last_error = error
                self._notify()
            raise
        self._stopped()

    async def _async_extend(self, _now: datetime) -> None:
        try:
            await self.client.start(extend=True)
            self.extended = True
        except OnStarError as err:
            self.last_error = f"Extension failed: {err}"
            _LOGGER.error("OnStar remote start extension failed: %s", err)
            # The first cycle ends on its own; reflect that and stop the timed cancel.
            ends = (self.started_at or dt_util.utcnow()) + timedelta(minutes=self.per_start_minutes)
            wait = max((ends - dt_util.utcnow()).total_seconds(), 1)
            self._clear_timers()
            self.ends_at = ends
            self._unsubs.append(async_call_later(self.hass, wait, self._async_expired))
            self._unsubs.append(
                async_track_time_interval(
                    self.hass, self._async_check_ignition, timedelta(seconds=IGNITION_POLL_SECONDS)
                )
            )
        self._notify()

    async def _async_timed_cancel(self, _now: datetime) -> None:
        try:
            await self.client.cancel_start()
        except OnStarError as err:
            self.last_error = f"Timed shutoff failed: {err}"
            _LOGGER.error("OnStar timed remote start shutoff failed: %s", err)
        self._stopped()

    @callback
    def _async_expired(self, _now: datetime) -> None:
        self._stopped()

    async def _async_check_ignition(self, _now: datetime) -> None:
        """Read the car's ignition state; the app ends its countdown from this."""
        try:
            value, changed = await self.client.ignition()
        except OnStarError as err:
            _LOGGER.debug("OnStar ignition check failed: %s", err)
            return
        if value is None or self.started_at is None:
            return
        if (value, changed) != (self.ignition, self.ignition_changed):
            _LOGGER.info("OnStar ignition during remote start: %s (since %s)", value, changed)
        self.ignition, self.ignition_changed = value, changed
        # As in the app: ON means a driver took over; OFF reported after the start means it ended.
        ended = value == "ON" or (value == "OFF" and changed is not None and changed > self.started_at)
        if ended:
            self._stopped()
        else:
            self._notify()

    async def _send(self, fn: Callable, label: str) -> Any:
        try:
            reply = await fn()
            self.last_error = None
            return reply
        except OnStarAuthError as err:
            self.entry.async_start_reauth(self.hass)
            raise HomeAssistantError(f"{label} failed: sign-in expired") from err
        except OnStarError as err:
            self.last_error = f"{label} failed: {err}"
            self._notify()
            raise HomeAssistantError(self.last_error) from err
