"""DataUpdateCoordinator for heating_control."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import logging
import time
from typing import Any, Dict, List, Optional, Set, Tuple

__all__ = ["HeatingControlCoordinator"]

from homeassistant.const import STATE_HOME, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .house_arbiter import arbitrate, validated_state
from .device_economics import device_costs
from .safety_policy import outdoor_max_age_seconds, safety_limits
from .price_gate import apply_price_gate
from .source_profile import (ENABLED_KEY as SOURCE_ENABLED, LEGACY_STORE, SourceProfile,
                             profile as source_profile, select as select_source,
                             validate_state as validate_source_state)
from .follow_source import FollowerLane, settings as follow_settings
from .economic_dispatch import validate_zones, choose, safe_source, zone_decisions
from .input_health import input_issues, is_moment, usable
from .reasons import describe
from homeassistant.helpers.storage import Store

from .const import (
    CONF_AUTO_HEATING_ENABLED,
    CONF_CLIMATE_DEVICES,
    CONF_DEVICE_OFF_TEMPERATURES,
    CONF_DEVICE_TRACKERS,
    CONF_DISABLED_DEVICES,
    CONF_OUTDOOR_TEMP_COOL_THRESHOLD,
    CONF_OUTDOOR_TEMP_SENSOR,
    CONF_OUTDOOR_TEMP_VERY_COLD_THRESHOLD,
    CONF_OUTDOOR_TEMP_THRESHOLD,
    CONF_SCHEDULES,
    CONF_SCHEDULE_DEVICES,
    CONF_SCHEDULE_DEVICE_TRACKERS,
    CONF_SCHEDULE_ENABLED,
    CONF_SCHEDULE_END,
    CONF_SCHEDULE_FAN_MODE,
    CONF_SCHEDULE_ID,
    CONF_SCHEDULE_NAME,
    CONF_SCHEDULE_ONLY_WHEN_HOME,
    CONF_SCHEDULE_HVAC_MODE,
    CONF_SCHEDULE_AWAY_HVAC_MODE,
    CONF_SCHEDULE_AWAY_TEMPERATURE,
    CONF_SCHEDULE_START,
    CONF_SCHEDULE_TEMP_CONDITION,
    CONF_SCHEDULE_TEMPERATURE,
    CONF_RELATIVE_HEAT_RATIO,
    DEFAULT_FINAL_SETTLE,
    DEFAULT_OUTDOOR_TEMP_COOL_THRESHOLD,
    DEFAULT_OUTDOOR_TEMP_HYSTERESIS,
    DEFAULT_OUTDOOR_TEMP_VERY_COLD_THRESHOLD,
    DEFAULT_OUTDOOR_TEMP_THRESHOLD,
    DEFAULT_SCHEDULE_END,
    DEFAULT_SCHEDULE_FAN_MODE,
    DEFAULT_SCHEDULE_HVAC_MODE,
    DEFAULT_SCHEDULE_START,
    DEFAULT_SCHEDULE_TEMPERATURE,
    DEFAULT_SETTLE_SECONDS,
    DOMAIN,
    TEMP_CONDITION_ALWAYS,
    TEMP_CONDITION_NOT_COLD,
    TEMP_CONDITION_MILD,
    TEMP_CONDITION_VERY_COLD,
    TEMP_CONDITION_COLD,
    TEMP_CONDITION_WARM,
    TEMPERATURE_STEP,
    UPDATE_CYCLE_TIMEOUT,
    UPDATE_INTERVAL,
    WATCHDOG_STUCK_THRESHOLD,
)
from .controller import ClimateController

from .models import DeviceDecision, DiagnosticsSnapshot, HeatingStateSnapshot, ScheduleDecision

_LOGGER = logging.getLogger(__name__)

MINUTES_PER_DAY = 24 * 60
SOURCE_UNCONFIRMED_LIMIT = 1800
SOURCE_UNCONFIRMED_PAUSE = 7200
OUTDOOR_TEMP_PLAUSIBLE = (-50.0, 60.0)
OUTDOOR_BANDS = frozenset(('very_cold', 'cold', 'mild', 'warm'))
MEMORY_SAVE_INTERVAL = 900
PRESENCE_MEMORY = 7200  # how long the last answer of a silent tracker counts, also over a restart
STORAGE_TIMEOUT = 5
CYCLE_MARGIN = 2
LONG_OUTAGE = 4 * 3600

HVAC_MODES_WITH_TEMPERATURE = {"heat", "cool", "heat_cool", "auto"}


def _mode_supports_temperature(mode: Optional[str]) -> bool:
    """Return True if the HVAC mode typically exposes a temperature target."""
    if mode is None:
        return False
    return mode in HVAC_MODES_WITH_TEMPERATURE


def _parse_time_to_minutes(time_str: str, logger: logging.Logger) -> int:
    """Parse HH:MM time string to minutes since midnight with validation.

    Args:
        time_str: Time string in HH:MM format
        logger: Logger instance for warnings

    Returns:
        Minutes since midnight (0-1439), or 0 if invalid

    Examples:
        >>> _parse_time_to_minutes("08:30", logger)
        510  # 8 * 60 + 30
        >>> _parse_time_to_minutes("23:59", logger)
        1439
        >>> _parse_time_to_minutes("invalid", logger)
        0  # Logs warning and returns default
    """
    try:
        if not isinstance(time_str, str) or ':' not in time_str:
            raise ValueError(f"Invalid time format: {time_str}")

        parts = time_str.split(':')
        if len(parts) != 2:
            raise ValueError(f"Time must be HH:MM format: {time_str}")

        hours, minutes = int(parts[0]), int(parts[1])

        if not (0 <= hours < 24 and 0 <= minutes < 60):
            raise ValueError(f"Time out of range: {time_str}")

        total_minutes = hours * 60 + minutes
        return total_minutes

    except (ValueError, AttributeError) as err:
        logger.warning("Invalid time '%s': %s, defaulting to 00:00", time_str, err)
        return 0


class HeatingControlCoordinator(DataUpdateCoordinator[HeatingStateSnapshot]):
    """Class to manage fetching heating control data."""

    def __init__(self, hass: HomeAssistant, config_entry) -> None:
        """Initialize."""
        self.config_entry = config_entry
        self.hass = hass

        # Get per-device off temperature configuration
        config = config_entry.options or config_entry.data
        device_off_temperatures = config.get(CONF_DEVICE_OFF_TEMPERATURES, {})

        self._controller = ClimateController(
            hass,
            settle_seconds=DEFAULT_SETTLE_SECONDS,
            final_settle=DEFAULT_FINAL_SETTLE,
            device_off_temperatures=device_off_temperatures,
            status_changed_callback=self.async_request_refresh,
            fast_confirm=self._fast_confirm(config),
        )
        # Track schedule states including settings (not just is_active)
        # Key: schedule_id, Value: (is_active, hvac_mode, target_temp, target_fan)
        self._previous_schedule_states: Optional[Dict[str, Tuple[bool, str, Optional[float], Optional[str]]]] = None
        self._previous_presence_state: Optional[bool] = None
        # Track outdoor temperature state for Schmitt trigger hysteresis.
        # Prevents rapid switching between very_cold/cold/mild/warm bands.
        # This is the last valid band and is retained during sensor outages.
        self._previous_outdoor_temp_state: Optional[str] = None
        self._previous_outdoor_temp_status: Optional[str] = None
        self._outdoor_temp_fault_active = False
        self._force_update = False
        self._economic_state = None
        self._economic_store = None
        self._economic_pending = {}
        self._economic_retry = {}
        self._economic_hold = {}
        self._economic_off_at = {}
        self._economic_last_state = {}
        self._economic_handover = {}
        self._economic_started = time.time()
        self._economic_diagnostics = {}
        self._memory_restored = False
        self._band_store = self._presence_store = None
        self._band_saved = (None, 0.0)
        self._band_at: Optional[float] = None  # last moment with an outdoor value
        self._tracker_memory: Dict[str, Tuple[bool, float]] = {}
        self._presence_saved: Dict[str, Tuple[bool, float]] = {}
        self._trackers_reported: Set[str] = set()
        # Silent trackers whose last answer still counted when the silence was seen.
        self._trackers_silent: Set[str] = set()
        self._silent_saved: Set[str] = set()

        # Counter for "soft updates" in progress (schedule/device toggles).
        # When > 0, the config entry update listener should skip full reload.
        # Using a counter instead of boolean to handle concurrent rapid toggles.
        self._soft_update_count = 0

        # Watchdog state tracking
        self._last_update_start: Optional[float] = None
        self._last_update_complete: Optional[float] = None
        self._last_update_duration: Optional[float] = None
        self._timed_out_devices: set[str] = set()
        self._control_issues: tuple[str, ...] = tuple()
        self._unconfirmed_devices: tuple[str, ...] = tuple()
        self._update_cycle_timed_out: bool = False

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=UPDATE_INTERVAL),
        )

    @property
    def config(self) -> Dict[str, Any]:
        """Get current configuration (options or data).

        Uses ``options or data`` because an empty dict ``{}`` is falsy,
        so when options has not been populated yet it correctly falls
        through to ``data``.
        """
        return self.config_entry.options or self.config_entry.data

    @property
    def _source_profile(self) -> SourceProfile:
        """Gas source and electric rooms of the source decision, from the options."""
        return source_profile(self.config)

    @staticmethod
    def _fast_confirm(config) -> frozenset:
        """Devices whose handover waits for their answer."""
        return source_profile(config).members if config.get(SOURCE_ENABLED) is True else frozenset()

    def refresh_controller_config(self) -> None:
        """Refresh controller configuration from current config.

        Call this after config changes to update per-device off temperatures.
        """
        device_off_temperatures = self.config.get(CONF_DEVICE_OFF_TEMPERATURES, {})
        self._controller.update_device_off_temperatures(device_off_temperatures)
        self._controller.fast_confirm = self._fast_confirm(self.config)
        lane = self.__dict__.get('_follower_lane')
        if lane is not None:
            lane.controller.update_device_off_temperatures(device_off_temperatures)

    async def async_retire_controllers(self) -> None:
        """Permanently stop every command lane before unload or replacement."""
        await self._controller.async_shutdown()
        lane = self.__dict__.get('_follower_lane')
        if lane is not None:
            await lane.async_shutdown()

    def get_schedule_by_id(self, schedule_id: str) -> Optional[Dict[str, Any]]:
        """Get schedule config by ID or name.

        Args:
            schedule_id: Schedule ID or name to look up

        Returns:
            Schedule configuration dict, or None if not found
        """
        schedules = self.config.get(CONF_SCHEDULES, [])
        schedule_id_lower = schedule_id.casefold()

        for schedule in schedules:
            # Match by ID first
            if schedule.get(CONF_SCHEDULE_ID) == schedule_id:
                return schedule
            # Fall back to name match (case-insensitive)
            if schedule.get(CONF_SCHEDULE_NAME, "").casefold() == schedule_id_lower:
                return schedule

        return None

    async def _async_update_data(self) -> HeatingStateSnapshot:
        """Update data and apply control decisions with watchdog protection.

        NOTE: Timing variables (_last_update_start, _last_update_complete, _last_update_duration)
        are accessed without locks because DataUpdateCoordinator guarantees serial execution
        of update cycles. Only one instance of this method runs at a time.
        """
        start_time = time.time()
        self._last_update_start = start_time
        forced = self._force_update

        # Check if previous update is stuck
        if self._last_update_complete:
            time_since_complete = start_time - self._last_update_complete
            if time_since_complete > WATCHDOG_STUCK_THRESHOLD:
                _LOGGER.warning(
                    "Integration may be stuck - last update completed %.1fs ago (threshold: %ds)",
                    time_since_complete,
                    WATCHDOG_STUCK_THRESHOLD,
                )

        try:
            async with asyncio.timeout(UPDATE_CYCLE_TIMEOUT):
                snapshot = await self._async_update_data_internal()

            # Update timing
            end_time = time.time()
            self._last_update_complete = end_time
            self._last_update_duration = end_time - start_time

            _LOGGER.debug(
                "Update cycle completed in %.2fs", self._last_update_duration
            )

            return snapshot

        except asyncio.TimeoutError as err:
            end_time = time.time()
            self._last_update_complete = end_time
            self._last_update_duration = end_time - start_time
            self._update_cycle_timed_out = True
            self._force_update = self._force_update or forced  # not applied yet
            raise UpdateFailed(
                f"Heating control update exceeded {UPDATE_CYCLE_TIMEOUT}s watchdog timeout"
            ) from err

        except Exception as err:
            end_time = time.time()
            self._last_update_complete = end_time
            self._last_update_duration = end_time - start_time
            self._force_update = self._force_update or forced
            raise UpdateFailed(f"Error updating heating control: {err}") from err

    # -- stored values ----------------------------------------------------------

    async def _async_read(self, store, check):
        """A stored value after ``check``; a damaged one never stops the heating."""
        try:
            async with asyncio.timeout(STORAGE_TIMEOUT):
                raw = await store.async_load()
            return check(raw)
        except Exception as err:
            _LOGGER.warning("Starting without the stored %s: %r", getattr(store, 'key', 'value'), err)
            return check(None)

    @staticmethod
    async def _async_write(store, data) -> bool:
        try:
            await store.async_save(data)
            return True
        except Exception as err:
            _LOGGER.warning("Could not store %s: %r", getattr(store, 'key', 'value'), err)
            return False

    async def _async_restore_memory(self) -> None:
        """Last outdoor band (for its hysteresis) and last presence, across a restart."""
        if getattr(self, '_memory_restored', True):
            return
        self._memory_restored = True
        now, entry, sensor = time.time(), self.config_entry.entry_id, self.config.get(CONF_OUTDOOR_TEMP_SENSOR)
        self._band_store = Store(self.hass, 1, 'heating_control_band_' + entry)
        self._presence_store = Store(self.hass, 1, 'heating_control_presence_' + entry)

        def check_band(raw):
            if raw is None:
                return None
            band, stamp = raw['band'], raw['at']
            if not isinstance(band, str) or band not in OUTDOOR_BANDS or not is_moment(stamp, now):
                raise ValueError('not a band with a time')
            fresh = now - stamp <= outdoor_max_age_seconds(self.config)
            return (band, stamp) if fresh and raw.get('sensor') == sensor else None

        silent: Set[str] = set()

        def check_presence(raw):
            result = {}
            for tracker, value in ({} if raw is None else raw['trackers']).items():
                home, stamp = value['home'], value['at']
                if not isinstance(home, bool) or not is_moment(stamp, now):
                    raise ValueError('not a presence with a time')
                result[tracker] = (home, stamp)
            silent.update(t for t in result if raw['trackers'][t].get('silent') is True)
            return result

        saved = await self._async_read(self._band_store, check_band)
        if saved:
            self._previous_outdoor_temp_state, self._band_at = saved
            self._band_saved = saved
        self._tracker_memory = await self._async_read(self._presence_store, check_presence)
        self._presence_saved = dict(self._tracker_memory)
        self._trackers_silent, self._silent_saved = set(silent), silent

    async def _async_store_memory(self, snapshot) -> None:
        now, band = time.time(), snapshot.diagnostics.outdoor_temp_state
        if getattr(self, '_band_store', None) is not None and (
                band in OUTDOOR_BANDS and snapshot.diagnostics.outdoor_temp is not None
                and not (band == self._band_saved[0] and 0 <= now - self._band_saved[1] < MEMORY_SAVE_INTERVAL)
                and await self._async_write(self._band_store, {
                    'band': band, 'at': now, 'sensor': self.config.get(CONF_OUTDOOR_TEMP_SENSOR)})):
            self._band_saved = (band, now)
        memory = dict(self.__dict__.get('_tracker_memory') or {})
        silent = set(self.__dict__.get('_trackers_silent') or ())
        if getattr(self, '_presence_store', None) is not None and any(
                e not in self._presence_saved or value[0] != self._presence_saved[e][0]
                or value[1] - self._presence_saved[e][1] >= MEMORY_SAVE_INTERVAL
                or (e in silent) != (e in self._silent_saved)
                or (e in silent and value != self._presence_saved[e])  # the exact last answer, at once
                for e, value in memory.items()):
            if await self._async_write(self._presence_store, {'trackers': {
                    e: {'home': home, 'at': at, **({'silent': True} if e in silent else {})}
                    for e, (home, at) in memory.items()}}):
                self._presence_saved, self._silent_saved = memory, silent

    # -- presence --------------------------------------------------------------------

    def tracker_entities(self) -> Set[str]:
        """Every person or tracker that is used, for the whole house or for one schedule."""
        groups = [self.config.get(CONF_DEVICE_TRACKERS)] + [
            s.get(CONF_SCHEDULE_DEVICE_TRACKERS) for s in self.config.get(CONF_SCHEDULES) or []]
        return {t for group in groups for t in group or [] if t}

    @callback
    def note_tracker_answer(self, event) -> None:
        """Note an answer between two updates, so a silence right after it cannot hide it."""
        if self._memory_restored and usable(event.data['new_state']):
            self._note_answer(event.data['entity_id'], event.data['new_state'].state == STATE_HOME)

    def _note_answer(self, entity_id, home) -> None:
        self._tracker_memory[entity_id] = (home, time.time())
        self._trackers_reported.add(entity_id)
        self._trackers_silent.discard(entity_id)

    def _tracker_value(self, entity_id) -> Optional[bool]:
        """True home, False away, None unknown.

        A silent tracker counts as what it said last, for PRESENCE_MEMORY from that
        answer, whether or not there was a restart in between. After that it is unknown.
        """
        state = self.hass.states.get(entity_id)
        memory = self.__dict__.get('_tracker_memory')
        if usable(state):
            home = state.state == STATE_HOME
            if memory is not None:
                self._note_answer(entity_id, home)
            return home
        if memory is None or entity_id not in memory:
            return None
        home, stamp = memory[entity_id]
        now = time.time()
        if stamp > now:  # the clock was put back: count from now, so it always ends
            memory[entity_id] = (home, stamp := now)
        if now - stamp <= PRESENCE_MEMORY:
            self._trackers_silent.add(entity_id)
            return home
        if entity_id in self._trackers_silent:
            # Its answer ran out while it was seen silent: away, also after a restart.
            self._trackers_reported.add(entity_id)
        return None

    def _cycle_deadline(self) -> float | None:
        """Moment before which every command of this cycle must be finished."""
        started = getattr(self, '_last_update_start', None)
        return None if started is None else started + UPDATE_CYCLE_TIMEOUT - CYCLE_MARGIN

    async def _async_update_data_internal(self) -> HeatingStateSnapshot:
        """Internal update logic without timeout wrapper."""
        await self._async_restore_memory()
        snapshot = await self.hass.async_add_executor_job(
            self._calculate_heating_state
        )

        should_apply_control, should_reset_history = self._detect_state_transitions(snapshot)

        snapshot, economic_members = await self._async_economic_selection(
            snapshot, should_apply_control, should_reset_history
        )
        snapshot, source_changed = await self._async_source_selection(snapshot)
        # Followers only read the finished decision; their commands run in their
        # own background lane, so nothing below waits for them.
        snapshot, followers = self._plan_followers(
            snapshot, should_apply_control, should_reset_history)
        if source_changed and not should_apply_control:
            # Tariff crossing: ONLY changed source targets; preserve the other devices.
            await self._async_apply_control(
                [snapshot.device_decisions[e] for e in source_changed
                 if snapshot.device_decisions[e].hvac_mode is not None],
                preserve_history=set(snapshot.device_decisions),
            )
        if should_apply_control:
            _LOGGER.info("State transition detected, applying control decisions")
            if should_reset_history:
                # Real state transitions (presence, outdoor temp, schedule changes)
                # require resetting controller history to override manual user changes.
                # This ensures the system takes back control when state changes.
                if economic_members:
                    self._controller.clear_history(set(snapshot.device_decisions) - economic_members)
                else:
                    self._controller.clear_history()
            if economic_members:
                timed_out_devices = await self._async_apply_control(
                    (d for e, d in snapshot.device_decisions.items() if e not in economic_members),
                    preserve_history=economic_members,
                )
            else:
                timed_out_devices = await self._async_apply_control(
                    d for e, d in snapshot.device_decisions.items() if e not in followers)
            self._timed_out_devices = set(timed_out_devices)
            self._control_issues = self._controller.control_issues
            self._unconfirmed_devices = self._controller.unconfirmed_devices

            if timed_out_devices:
                device_count = len(snapshot.device_decisions)
                timeout_count = len(timed_out_devices)
                timeout_rate = timeout_count / device_count if device_count > 0 else 0

                _LOGGER.warning(
                    "The following devices timed out during control application: %s",
                    ", ".join(timed_out_devices),
                )

                # Circuit breaker: detect cascading timeout scenario
                if timeout_rate >= 0.8:  # 80% or more devices timing out
                    _LOGGER.error(
                        "CIRCUIT BREAKER: %d/%d devices (%.0f%%) are timing out. "
                        "Possible network issue or unresponsive devices. "
                        "Check device connectivity and network stability.",
                        timeout_count,
                        device_count,
                        timeout_rate * 100,
                    )
        else:
            _LOGGER.debug(
                "No state transitions, skipping control application (preserving manual changes)"
            )
            self._timed_out_devices = set()
            self._control_issues = self._controller.control_issues
            self._unconfirmed_devices = self._controller.unconfirmed_devices

        if '_source_planned_decisions' in self.__dict__:
            # Only now are the profile targets really handed to the controller; a
            # cycle that timed out above plans the same change again.
            self._source_previous_decisions = self._source_planned_decisions
        if not should_apply_control:
            await self._async_send_postponed(snapshot, followers)
            await self._async_resend_undelivered(snapshot, followers)

        self._controller.clear_resolved_observation_issues()
        self._control_issues = self._controller.control_issues
        self._merge_follower_status(followers)
        await self._async_house_feedback(snapshot)
        self._update_previous_states(snapshot)
        await self._async_store_memory(snapshot)
        if self._controller.has_postponed:
            # Do not leave the rest for a minute; started apart, so this cycle can end.
            self.hass.async_create_task(self.async_request_refresh())
        if followers:
            self._follower_lane.cycle_completed()

        self._update_cycle_timed_out = False  # this cycle got through
        # Enrich snapshot with watchdog data
        snapshot = self._add_watchdog_diagnostics(snapshot)

        return snapshot

    async def _async_send_postponed(self, snapshot, followers) -> None:
        """Send what the previous cycle had no time for. Not a new event: a device
        whose target did not change is left alone."""
        waiting = self._controller.take_postponed()
        decisions = [d for e, d in snapshot.device_decisions.items()
                     if e in waiting and e not in followers and d.hvac_mode is not None]
        # Heaters that answered before go first; the silent ones cannot hold them up.
        decisions.sort(key=lambda d: self._controller.was_silent(d.entity_id))
        if decisions:
            self._timed_out_devices |= set(await self._async_apply_control(
                decisions, preserve_history=set(snapshot.device_decisions)))

    async def _async_resend_undelivered(self, snapshot, followers) -> None:
        """Send lost commands again, with today's decision for that device."""
        due = sorted((e for e in self._controller.take_due_undelivered()
                      if e in snapshot.device_decisions and e not in followers
                      and snapshot.device_decisions[e].hvac_mode is not None),
                     key=lambda e: (e != self._source_profile.gas, e))
        if not due:
            return
        # One device per cycle: several hanging devices must not time out the cycle.
        entity = due[0]
        if not self._controller.time_for_one(self._cycle_deadline()):
            return  # still due in the next cycle
        _LOGGER.info("Sending the undelivered command for %s again", entity)
        self._controller.clear_history([entity])
        self._timed_out_devices |= set(await self._async_apply_control(
            [snapshot.device_decisions[entity]],
            preserve_history=set(snapshot.device_decisions)))

    def _plan_followers(self, snapshot, apply, reset):
        """Apply the finished source decision to follower devices.

        Returns the snapshot with their applied targets and the set of devices
        handled by the follower lane. Any problem leaves them on their schedule
        under the normal controller, exactly as without this feature.
        """
        options = follow_settings(self.config)
        if not options.enabled:
            return snapshot, frozenset()
        selection = self._economic_diagnostics.get('source')
        if not options.active or not selection:
            self._economic_diagnostics['followers'] = {
                e: {'following': False, 'reason': 'economic_control_disabled'}
                for e in options.devices}
            return snapshot, frozenset()
        try:
            lane = self.__dict__.get('_follower_lane')
            if lane is None:
                lane = self._follower_lane = FollowerLane(self.hass, ClimateController(
                    self.hass,
                    settle_seconds=DEFAULT_SETTLE_SECONDS,
                    final_settle=DEFAULT_FINAL_SETTLE,
                    device_off_temperatures=self.config.get(CONF_DEVICE_OFF_TEMPERATURES, {}),
                    status_changed_callback=self.async_request_refresh,
                    immediate_retry=False,
                ))
            transition = (snapshot.anyone_home, snapshot.diagnostics.outdoor_temp_state, tuple(
                (key, d.is_active, d.hvac_mode, d.target_temp, d.target_fan)
                for key, d in snapshot.schedule_decisions.items()))
            applied, info = lane.plan(
                self.config, options, snapshot.device_decisions,
                selection['selected_source'], selection['reason'],
                apply=apply, reset=apply and reset, transition=transition,
                auto_enabled=snapshot.diagnostics.auto_heating_enabled)
        except Exception:
            _LOGGER.exception('Follower planning failed; followers keep their schedule')
            return snapshot, frozenset()
        self._economic_diagnostics['followers'] = info
        return replace(snapshot, device_decisions={
            **snapshot.device_decisions, **applied}), frozenset(applied)

    def _merge_follower_status(self, followers) -> None:
        if not followers:
            return
        lane = self._follower_lane
        lane.controller.clear_resolved_observation_issues()
        self._timed_out_devices |= lane.take_timed_out()
        self._control_issues += lane.controller.control_issues
        self._unconfirmed_devices += lane.controller.unconfirmed_devices

    async def _async_apply_control(self, decisions, *, preserve_history=()):
        """Recheck explicit intent atomically with dispatch (same lock order as API)."""
        deadline = self._cycle_deadline()
        if self.config.get(SOURCE_ENABLED) is not True:
            return await self._controller.async_apply(
                decisions, preserve_history=preserve_history, deadline=deadline)
        lock = self.__dict__.setdefault('_house_lock', asyncio.Lock())
        async with lock:
            decisions = list(decisions)
            manual = validated_state(getattr(self, '_house_state', {}), time.time()).get('confirmed_manual', {})
            if self._source_profile.members.intersection(manual):
                preserve_history = set(preserve_history) | self._source_profile.members
                decisions = [d for d in decisions if d.entity_id not in self._source_profile.members]
            return await self._controller.async_apply(
                decisions, preserve_history=preserve_history, deadline=deadline)

    async def _async_source_selection(self, snapshot):
        """One schedule engine, scoped virtual band, persistent hysteresis."""
        if self.config.get(SOURCE_ENABLED) is not True:
            return snapshot, set()
        lock = self.__dict__.setdefault('_house_lock', asyncio.Lock())
        async with lock:
            now = time.time()
            if not hasattr(self, '_source_store'):
                # The name of 2.13.1: both releases go on with the same stored source.
                self._source_store = Store(self.hass, 1, LEGACY_STORE + self.config_entry.entry_id)
                self._source_state = await self._async_read(
                    self._source_store, lambda raw: validate_source_state(raw, now))
            if not hasattr(self, '_house_store'):
                self._house_store = Store(self.hass, 1, 'heating_control_house_' + self.config_entry.entry_id)
                self._house_state = await self._async_read(
                    self._house_store, lambda raw: validated_state(raw, now))
            manual = validated_state(self._house_state, now).get('confirmed_manual', {})
            # Preserve the full schedule engine, including per-schedule presence
            # and bathroom exceptions; merge ONLY mapped source devices.
            config = dict(self.config)
            _, builders, scheduled = self._evaluate_schedules(
                config, snapshot.diagnostics.now_time, snapshot.anyone_home,
                snapshot.diagnostics.auto_heating_enabled, 'very_cold')
            cold = self._finalize_device_decisions(config, builders, scheduled, snapshot.diagnostics.now_time)
            actual = snapshot.device_decisions
            costs = device_costs(
                config, self.hass.states, datetime.fromtimestamp(now, timezone.utc))
            total_model = config.get('schedule_total_cost', {})
            total_proposal = None
            if isinstance(total_model, dict) and total_model.get('mode') == 'active':
                from .total_cost import evaluate as evaluate_total_cost
                try:
                    total_proposal = evaluate_total_cost(
                        total_model, actual, cold, costs,
                        snapshot.diagnostics.outdoor_temp, now, anyone_home=snapshot.anyone_home)
                    total_proposal['observed_power_sensors'] = {
                        entity: {'sensor': sensor, 'state': getattr(self.hass.states.get(sensor), 'state', None),
                                 'role': 'observation_only_not_counterfactual_load'}
                        for entity, sensor in total_model.get('power_sensors', {}).items()}
                    # Commissioned adapter must not broaden the source writer scope.
                    model_members = set(total_model.get('electric_entities', [])) | {total_model.get('gas_entity')}
                    requested = {e for table in (actual, cold) for e,d in table.items()
                                 if e in self._source_profile.members and d.should_be_active and d.hvac_mode == 'heat'}
                    if (total_model.get('gas_entity') != self._source_profile.gas or
                            not model_members <= self._source_profile.members or not requested <= model_members):
                        total_proposal.update(reason='total_cost_scope_invalid', selected_source='gas',
                                              missing=['complete_commissioned_scope'])
                except Exception:
                    _LOGGER.exception('Active total cost model failed; gas safety fallback')
                    total_proposal = {'mode':'active', 'selected_source':'gas',
                                      'reason':'total_cost_error', 'missing':['model_error']}
            relative_model = config.get('relative_heat_ratio', {})
            relative_proposal = None
            if isinstance(relative_model, dict) and relative_model.get('mode') == 'active':
                from .relative_ratio import evaluate as evaluate_relative
                try:
                    relative_proposal = evaluate_relative(
                        relative_model, costs,
                        {e: d.as_dict() for e, d in actual.items()},
                        {sid: sd.as_dict() for sid, sd in snapshot.schedule_decisions.items()},
                        gas_entity=self._source_profile.gas,
                        disabled=set(config.get('disabled_devices', [])),
                        electric_scope=set(self._source_profile.members) - {self._source_profile.gas})
                except Exception:
                    _LOGGER.exception('Active relative ratio model failed; gas safety fallback')
                    relative_proposal = {'mode':'active', 'selected_source':'gas',
                                         'reason':'relative_ratio_error', 'missing':['model_error']}
            source, reason, next_state = select_source(
                config, self.hass.states, actual, cold, snapshot.diagnostics.outdoor_temp,
                now, self._source_state, total_proposal, relative_proposal)
            held = {e: until for e, until in manual.items() if e in self._source_profile.members}
            source, reason, next_state = self._source_unconfirmed_guard(
                source, reason, next_state, now, bool(held))
            if held:
                reason = 'confirmed_manual_hold'
                next_state = self._source_state or {}
                source = next_state.get('source', 'legacy')
            desired = dict(actual)
            if source == 'gas':
                for e in self._source_profile.members & set(actual):
                    if e in cold and actual[e].hvac_mode is not None:
                        desired[e] = cold[e]
            if next_state != self._source_state:
                await self._async_write(self._source_store, next_state)
            self._source_state = next_state
            decisions = dict(desired)
            pending = []
            rooms_refuse = gas_refuses = False
            if held:
                pending = list(self._source_profile.members & set(actual))
            elif source == 'gas':
                g = desired.get(self._source_profile.gas)
                if g and g.should_be_active and not self._source_observed(g) and not (
                        reason == 'electric_unconfirmed_gas_fallback' and self._source_gas_covers(g)):
                    # Confirm gas comfort setpoint before removing room heat.
                    pending = [e for e in self._source_profile.members if e != self._source_profile.gas
                               and e in desired and not desired[e].should_be_active]
                if (g and g.should_be_active and getattr(self, '_source_late_setback', False)
                        and now < getattr(self, '_source_pause_until', 0)
                        and self._source_gas_lowered(config)):
                    # The refused setback landed after all, with the rooms off: send
                    # the comfort target once more instead of reading it as manual.
                    self._source_late_setback = False
                    self._controller.note_missed(self._source_profile.gas)
            elif source == 'electric':
                rooms = [d for e, d in desired.items() if e in self._source_profile.members
                         and e != self._source_profile.gas and d.should_be_active and d.hvac_mode == 'heat']
                if rooms and not all(self._source_observed(d) for d in rooms):
                    # Confirm scheduled rooms before existing gas-frost behavior.
                    pending = [self._source_profile.gas] if self._source_profile.gas in desired else []
                # Only our own undelivered commands count. A manual change ends the
                # delivery record, so it never counts as a refusal.
                gas = desired.get(self._source_profile.gas)
                gas_refuses = bool(rooms and gas and not gas.should_be_active
                                   and self._controller.awaiting_delivery(self._source_profile.gas))
                rooms_refuse = any(
                    not self._source_observed(d) and self._controller.awaiting_delivery(d.entity_id)
                    for d in rooms)
            # Double heating: rooms heat or try to while gas still holds comfort.
            self._source_double_heating = bool(
                (rooms_refuse or gas_refuses) and not self._source_gas_lowered(config))
            self._source_gas_refuses = gas_refuses
            for e in pending:
                decisions[e] = replace(desired[e], hvac_mode=None)
            previous = getattr(self, '_source_previous_decisions', {})
            changed = {e for e in self._source_profile.members & set(decisions)
                       if decisions[e] != previous.get(e)}
            self._source_planned_decisions = dict(decisions)
            def target_record(entity, decision):
                record = decision.as_dict()
                frost = config.get(CONF_DEVICE_OFF_TEMPERATURES, {}).get(entity)
                if entity == self._source_profile.gas and decision.hvac_mode == 'off' and frost is not None:
                    record.update(hvac_mode='heat', target_temp=frost, off_semantics='frost_setpoint')
                return record
            from .schedule_cost import shadow_cost
            try:
                total_cost = shadow_cost(
                    actual, cold, costs, self._source_profile,
                    anyone_home=snapshot.anyone_home,
                    outdoor_temp=snapshot.diagnostics.outdoor_temp)
            except Exception:  # Shadow failures must never interrupt commissioned control.
                _LOGGER.exception('source shadow total-cost diagnostics failed')
                total_cost = {'mode': 'shadow_only', 'reason': 'shadow_diagnostics_error',
                              'dispatch_policy': 'existing_profile_policy'}
            self._economic_diagnostics['source'] = {
                'schedule_total_cost': total_proposal if total_proposal is not None else total_cost,
                'relative_heat_ratio': relative_proposal,
                'profile_metadata': {'gas_entity': self._source_profile.gas,
                                     'electric_entities': sorted(self._source_profile.members - {self._source_profile.gas})},
                'safety_limits': safety_limits(total_model if isinstance(total_model, dict) and
                                               total_model.get('mode') == 'active' else {}),
                'outdoor_max_age_seconds': outdoor_max_age_seconds(
                    self.config, total_model if isinstance(total_model, dict) and
                    total_model.get('mode') == 'active' else {}),
                'selected_source': source, 'reason': reason, 'reason_text': describe(reason),
                'actual_outdoor_band': snapshot.diagnostics.outdoor_temp_state,
                'schedule_band': 'very_cold' if source == 'gas' else 'actual',
                'partial_electric_coverage': True, 'estimated': True,
                'gas_burner_status': 'not_inferred', 'pending_confirmation': pending,
                'manual_until': held,
                'desired': {e: target_record(e, d) for e, d in desired.items() if e in self._source_profile.members},
                'dispatch': {e: target_record(e, d) for e, d in decisions.items() if e in self._source_profile.members},
            }
            diagnostics = replace(snapshot.diagnostics, active_devices=sum(
                d.should_be_active for d in desired.values()))
            return replace(snapshot, device_decisions=decisions, diagnostics=diagnostics), changed

    def _source_gas_lowered(self, config):
        """True once gas shows its configured frost target."""
        state = self.hass.states.get(self._source_profile.gas)
        frost = config.get(CONF_DEVICE_OFF_TEMPERATURES, {}).get(self._source_profile.gas)
        try:
            return state.state == 'off' or (
                frost is not None and float(state.attributes.get('temperature')) <= frost + .5)
        except (AttributeError, TypeError, ValueError):
            return False

    def _source_gas_covers(self, decision):
        """Gas shows at least its comfort target, also if it refused a lower one."""
        state = self.hass.states.get(self._source_profile.gas)
        try:
            return (state.state == decision.hvac_mode and
                    float(state.attributes.get('temperature')) >= decision.target_temp - .5)
        except (AttributeError, TypeError, ValueError):
            return False

    def _source_unconfirmed_guard(self, source, reason, next_state, now, manual):
        """Bound the time that gas and rooms heat together.

        If a room never confirms, gas may not be lowered; if gas refuses its frost
        target it stays at comfort. Either way both would heat on.
        After SOURCE_UNCONFIRMED_LIMIT the safe source (gas, which covers all
        rooms) takes over for SOURCE_UNCONFIRMED_PAUSE; then electric may retry.
        Only undelivered commands count, so manual changes are left alone.
        """
        if manual or source != 'electric':
            self._source_double_since = None
            return source, reason, next_state
        if now >= getattr(self, '_source_pause_until', 0):
            if not getattr(self, '_source_double_heating', False):
                self._source_double_since = None
                return source, reason, next_state
            since = getattr(self, '_source_double_since', None)
            if since is None:
                since = self._source_double_since = now
            if now - since < SOURCE_UNCONFIRMED_LIMIT:
                return source, reason, next_state
            _LOGGER.warning("Gas and rooms kept heating together; gas takes over for a while")
            self._source_pause_until = now + SOURCE_UNCONFIRMED_PAUSE
            self._source_late_setback = getattr(self, '_source_gas_refuses', False)
            self._source_double_since = None
        saved = self._source_state or {}
        since = saved.get('since', now) if saved.get('source') == 'gas' else now
        return 'gas', 'electric_unconfirmed_gas_fallback', {'source': 'gas', 'since': since}

    def _source_observed(self, decision):
        """HVAC and target acknowledgement only; never burner/output proof."""
        state = self.hass.states.get(decision.entity_id)
        if state is None or state.state != decision.hvac_mode:
            return False
        if decision.target_temp is None:
            return True
        try:
            return abs(float(state.attributes.get('temperature')) - decision.target_temp) <= .5
        except (TypeError, ValueError):
            return False

    async def async_set_manual_override(self, entity_id, duration_seconds):
        """Explicit intent only; 0 cancels, positive duration is capped at two hours.

        This grants a bounded hold, never commands a device. Disabled devices and
        frost protections remain authoritative. Call before adjusting the device.
        """
        if entity_id not in self.config.get(CONF_CLIMATE_DEVICES, []):
            raise ValueError('entity_not_managed')
        if (isinstance(duration_seconds, bool) or not isinstance(duration_seconds, int)
                or not 0 <= duration_seconds <= 7200):
            raise ValueError('duration_must_be_0_to_7200_seconds')
        lock = self.__dict__.setdefault('_house_lock', asyncio.Lock())
        async with lock:
            if not hasattr(self, '_house_store'):
                self._house_store = Store(self.hass, 1, 'heating_control_house_' + self.config_entry.entry_id)
                self._house_state = await self._async_read(
                    self._house_store, lambda raw: validated_state(raw, time.time()))
            state = validated_state(self._house_state, time.time())
            manual = state.setdefault('confirmed_manual', {})
            if duration_seconds:
                manual[entity_id] = time.time() + duration_seconds
            else:
                manual.pop(entity_id, None)
            state.setdefault('external', {}).pop(entity_id, None)
            await self._house_store.async_save(state)
            self._house_state = state
            command_lock = self._controller.__dict__.setdefault('_command_lock', asyncio.Lock())
            async with command_lock:
                members = (self._source_profile.members if self.config.get(SOURCE_ENABLED) is True
                           and entity_id in self._source_profile.members else [entity_id])
                self._controller.clear_history(members)
                self._controller.forget_undelivered(members)
            lane = self.__dict__.get('_follower_lane')
            if lane is not None and entity_id in lane.members:
                lane.forget(entity_id)
        await self.async_request_refresh()

    async def _async_house_feedback(self, snapshot):
        lock = self.__dict__.setdefault('_house_lock', asyncio.Lock())
        async with lock:
            await self._async_house_feedback_locked(snapshot)

    async def _async_house_feedback_locked(self, snapshot):
        """S1/S2 gas-backed feedback; never enables economic takeover.

        Opt-in only. Unknown pushes are bounded, not inferred manual intent.
        Persist before sending so a crash cannot reset the retry budget.
        """
        stage = self.config.get('house_control_stage', 'disabled')
        if stage not in ('observe', 'reconcile'):
            return
        if self.config.get('source_selection_mode', 'legacy_temperature') != 'legacy_temperature':
            return  # never combine the pair actuator and house reconciliation
        if not hasattr(self, '_house_store'):
            self._house_store = Store(self.hass, 1, 'heating_control_house_' + self.config_entry.entry_id)
            self._house_state = await self._async_read(
                self._house_store, lambda raw: validated_state(raw, time.time()))
        decisions = snapshot.device_decisions
        gas = self.config.get('house_gas_entity')
        if gas not in decisions:
            self._economic_diagnostics['house'] = {'stage': stage, 'blocked': 'gas_entity_not_configured'}
            return
        observed = {e: self.hass.states.get(e) for e in decisions}
        effective_modes, effective_targets = {}, {}
        frost = self.config.get(CONF_DEVICE_OFF_TEMPERATURES, {})
        for e, d in decisions.items():
            mode, target = d.hvac_mode, d.target_temp
            if mode is not None and not d.should_be_active:
                if e in frost:
                    mode, target = 'heat', frost[e]
                else:
                    mode, target = 'off', None
            effective_modes[e], effective_targets[e] = mode, target
        plan = arbitrate(
            band=snapshot.diagnostics.outdoor_temp_state,
            demands={e: {'active': d.should_be_active} for e, d in decisions.items()},
            observed={e: s.state if s else None for e, s in observed.items()},
            observed_setpoints={e: s.attributes.get('temperature') if s else None for e, s in observed.items()},
            desired_setpoints=effective_targets, desired_modes=effective_modes,
            coverage={}, gas_device=gas, gas_cost=None, electric={}, now=time.time(),
            state=self._house_state, mode='legacy_temperature',
        )
        self._economic_diagnostics['house'] = {
            'stage': stage, 'strategy': 'gas_backed_legacy',
            'economic_active': False, 'reconcile': plan.reconcile,
            'desired': {e: d.as_dict() for e, d in decisions.items()},
            'actual': {e: s.state if s else None for e, s in observed.items()},
        }
        if stage == 'observe':
            return
        next_state = {**self._house_state, 'external': plan.external}
        await self._house_store.async_save(next_state)
        self._house_state = next_state
        selected = [d for e, d in decisions.items()
                    if d.hvac_mode is not None
                    and plan.reconcile.get(e, {}).get('action') == 'send_desired'
                    # No unsolicited room heating; only gas restoration or off commands.
                    and (e == gas or not d.should_be_active)]
        if selected and snapshot.diagnostics.auto_heating_enabled:
            lane = self.__dict__.get('_follower_lane')
            if lane is not None and lane.members:
                for d in selected:
                    if d.entity_id in lane.members:
                        lane.queue_reconcile(d)
                selected = [d for d in selected if d.entity_id not in lane.members]
                if not selected:
                    return
            await self._controller.async_reconcile(selected, all_members=decisions)

    async def _async_economic_selection(self, snapshot, comfort_transition, reset_history):
        """Serialize selection so overlapping updates cannot double-send handover commands."""
        lock = self.__dict__.setdefault('_economic_lock', asyncio.Lock())
        async with lock:
            return await self._async_economic_selection_locked(snapshot, comfort_transition, reset_history)

    async def _async_economic_selection_locked(self, snapshot, comfort_transition, reset_history):
        """Optional interlocked source selection, independent of legacy transition inputs.

        Comfort demand (the zone's own schedule, outdoor band ignored), device
        eligibility/capacity and cost are evaluated separately. Handovers are
        non-blocking state machines advanced once per cycle; the in-memory
        record is disposable because every cycle re-derives need from observed
        states plus the persisted last confirmed source.
        """
        mode = self.config.get('source_selection_mode', 'legacy_temperature')
        self._economic_diagnostics = {'mode': mode, 'zones': {}}
        if self.config.get(SOURCE_ENABLED) is True:
            self._economic_diagnostics['reason'] = 'gas_backed_profile_no_pair_dispatch'
            return snapshot, set()
        if mode not in ('observe', 'economic'):
            return snapshot, set()  # No prices or storage required in disabled mode.
        try:
            zones = validate_zones(self.config)
        except (ValueError, TypeError, KeyError) as err:
            self._economic_diagnostics['reason'] = str(err)
            self._economic_handover.clear()
            return snapshot, set()
        if not zones:
            self._economic_diagnostics['reason'] = 'no_zones_configured'
            return snapshot, set()
        costs = device_costs(self.config, self.hass.states)
        now = time.time()
        if mode == 'economic' and self._economic_store is None:
            self._economic_store = Store(self.hass, 1, 'heating_control_economic_' + self.config_entry.entry_id)
        if mode == 'economic' and self._economic_state is None:
            self._economic_state = await self._async_read(
                self._economic_store, lambda raw: raw if isinstance(raw, dict) else {})
            saved_off = self._economic_state.get('_off_at')
            if isinstance(saved_off, dict):  # minimum-off protection must survive restarts
                for e, ts in saved_off.items():
                    if isinstance(ts, (int, float)) and 0 <= time.time() - ts <= 86400:
                        self._economic_off_at.setdefault(e, ts)
        before = deepcopy(self._economic_state)
        decisions = dict(snapshot.device_decisions)
        handled = set()
        band = snapshot.diagnostics.outdoor_temp_state
        if band == 'unavailable':
            band = self._previous_outdoor_temp_state
        device_cfg = self.config.get('device_economics', {})
        if not isinstance(device_cfg, dict):
            device_cfg = {}
        for key, zone in zones.items():
            members = zone['members']
            info = {'mode': mode, 'estimated': True}
            self._economic_diagnostics['zones'][key] = info
            states = [self.hass.states.get(e) for e in members]
            if any(st is None or st.state in ('unknown', 'unavailable') or 'off' not in st.attributes.get('hvac_modes', []) for st in states):
                info['reason'] = 'unavailable_or_no_true_off'
                self._economic_handover.pop(key, None)
                continue
            gas = next(e for e in members if (device_cfg.get(e) or {}).get('heat_source') == 'gas')
            for e, st in zip(members, states):
                if self._economic_last_state.get(e) == 'heat' and st.state != 'heat':
                    self._economic_off_at[e] = now
                self._economic_last_state[e] = st.state
            observed = [e for e, st in zip(members, states) if st.state == 'heat']
            record = (self._economic_state or {}).get(key, {})
            current = record.get('source') if isinstance(record, dict) else None
            stamp = record.get('confirmed_at') if isinstance(record, dict) else None
            if len(observed) == 1 and observed[0] != current:
                current, stamp = observed[0], now  # observation wins over a stale record
            elif current not in members or not isinstance(stamp, (int, float)) or not 0 <= now - stamp <= 31536000:
                current, stamp = None, now
            if mode == 'economic' and current is not None:
                self._economic_state[key] = {'source': current, 'confirmed_at': stamp}
            schedule = next(s for s in self.config.get('schedules', []) if s.get('id') == zone['comfort_schedule_id'])
            demand_config = dict(self.config)
            demand_config['schedules'] = [dict(schedule, temp_condition='always', device_entities=members)]
            _, builders, scheduled = self._evaluate_schedules(
                demand_config, snapshot.diagnostics.now_time, snapshot.anyone_home,
                snapshot.diagnostics.auto_heating_enabled, band)
            comfort = self._finalize_device_decisions(demand_config, builders, scheduled, snapshot.diagnostics.now_time)[members[0]]
            if comfort.hvac_mode not in ('heat', 'off'):
                info['reason'] = 'heating_only'
                continue
            if mode == 'economic':
                handled.update(members)  # only once the zone passed its gates; else legacy keeps control
            winner, reason, pending = choose(zone, costs, band, current, stamp, now, self._economic_pending.get(key), gas=gas)
            self._economic_pending[key] = pending
            info.update(reason=reason, would_choose=winner, current_source=current,
                        costs={e: costs.get(e) for e in members})
            if mode == 'observe':
                continue  # Strict decision and service-call invariance.
            retry_until = self._economic_retry.get(key, 0)
            ho = self._economic_handover.get(key)
            if not snapshot.diagnostics.auto_heating_enabled:
                off = zone_decisions(replace(comfort, should_be_active=False, hvac_mode='off'), members, None)
                if ho is None and (reset_history or any(st.state != 'off' for st in states)) and now >= retry_until:
                    self._controller.clear_history(members)
                    ho = self._economic_handover[key] = {'kind': 'off', 'decisions': list(off.values()), 'phase': None,
                                                         'deadline': 0, 'target': None, 'previous': current, 'switching': False}
                    self._economic_hold.pop(key, None)
                info['reason'] = 'master_off'
                if ho is not None:
                    await self._async_advance_handover(key, ho, comfort, members, current, stamp, now, info)
                decisions.update(off)
                continue
            # Manual override: explicit hold with expiry; also cleared by a comfort transition.
            hold_until = self._economic_hold.get(key)
            if hold_until is not None and (reset_history or now >= hold_until):
                self._economic_hold.pop(key, None)
                hold_until = None
                self._controller.clear_history(members)  # stale expectations must not re-trigger the hold
            if hold_until is not None and len(observed) == 2:
                # Both sources on by hand: never keep both heating; end the hold and re-run selection.
                self._economic_hold.pop(key, None)
                hold_until = None
                self._controller.clear_history(members)
            if ho is None and hold_until is None and not reset_history and self._controller.manually_changed(members):
                hold_until = self._economic_hold[key] = now + zone.get('manual_override_seconds', 7200)
            if hold_until is not None:
                info.update(reason='hold_manual', manual_hold_until=hold_until)
                self._economic_handover.pop(key, None)
                continue
            startup_guard = now - self._economic_started < zone.get('min_dwell_seconds', 1800)
            fallback = safe_source(zone, band, current, gas)
            active = comfort.should_be_active
            if startup_guard or winner is None:
                target = fallback if active else current
                info['reason'] = 'restart_guard' if startup_guard else reason
            else:
                target = winner
            if not active:
                target = current
            desired = zone_decisions(comfort, members, target if active else None)
            want = {target} if active and target else set()
            mismatch = set(observed) != want
            switching = active and target != current
            if ho is not None and ho.get('target') != target and ho['kind'] == 'switch':
                self._economic_handover.pop(key, None)  # target changed mid-flight: restart from observation
                ho = None
            wait_off = (active and target and
                        now - self._economic_off_at.get(target, -1e18) < zone.get('min_off_seconds', 300)
                        and states[members.index(target)].state != 'heat')
            if ho is None and wait_off and (comfort_transition or switching or mismatch):
                info['reason'] = 'min_off_wait'  # manufacturer protection: never restart a unit too soon
            elif ho is None and (comfort_transition or switching or mismatch) and now >= retry_until:
                for d in desired.values():
                    if not d.should_be_active and self.hass.states.get(d.entity_id).state == 'heat':
                        self._economic_off_at[d.entity_id] = now  # off command time
                self._controller.clear_history(members)
                ho = self._economic_handover[key] = {'kind': 'switch', 'decisions': list(desired.values()), 'phase': None,
                                                     'deadline': 0, 'target': target, 'previous': current, 'switching': switching}
            elif ho is None and (comfort_transition or switching or mismatch):
                info['reason'] = 'interlock_backoff'
            if ho is not None:
                await self._async_advance_handover(key, ho, comfort, members, current, stamp, now, info)
            decisions.update(desired)
        if mode == 'economic':
            self._economic_state['_off_at'] = {e: t for e, t in self._economic_off_at.items() if now - t <= 86400}
        if mode == 'economic' and self._economic_state != before:
            try:
                await self._economic_store.async_save(self._economic_state)
            except Exception as err:  # persistence must never abort control
                _LOGGER.warning("Could not persist economic source state: %s", err)
        return replace(snapshot, device_decisions=decisions,
                       diagnostics=replace(snapshot.diagnostics, active_devices=sum(d.should_be_active for d in decisions.values()))), handled

    async def _async_advance_handover(self, key, ho, comfort, members, current, stamp, now, info):
        """Advance one handover a single non-blocking step and record the outcome."""
        phase = await self._controller.async_interlock_step(ho, now)
        info['handover'] = {'kind': ho['kind'], 'phase': phase, 'target': ho.get('target')}
        if phase in ('off', 'on'):
            info['reason'] = 'handover_pending'
            return
        self._economic_handover.pop(key, None)
        if phase == 'failed' and ho['kind'] != 'switch':
            self._controller.clear_history(members)
        if phase == 'done':
            self._economic_retry.pop(key, None)
            self._economic_pending.pop(key, None)
            if ho['kind'] == 'switch' and comfort.should_be_active and ho['target']:
                self._economic_state[key] = {'source': ho['target'],
                                             'confirmed_at': now if ho['switching'] else stamp}
            info['reason'] = info.get('reason') if ho['kind'] == 'off' else 'handover_confirmed'
            return
        info['reason'] = 'interlock_unconfirmed'
        self._economic_retry[key] = now + 300
        self._controller.clear_history(members)  # unconfirmed commands must not read as manual changes
        previous = ho.get('previous')
        if ho['kind'] == 'switch' and ho['switching'] and previous in members and comfort.should_be_active:
            self._controller.clear_history(members)  # hand heat back to the previous source
            restore = self._economic_handover[key] = {
                'kind': 'restore', 'phase': None, 'deadline': 0, 'target': previous, 'previous': previous,
                'switching': False, 'decisions': list(zone_decisions(comfort, members, previous).values())}
            phase = await self._controller.async_interlock_step(restore, now)
            if phase in ('done', 'failed'):
                self._economic_handover.pop(key, None)
                if phase == 'failed':
                    self._controller.clear_history(members)

    def _detect_state_transitions(
        self, snapshot: HeatingStateSnapshot
    ) -> Tuple[bool, bool]:
        """Detect if any schedule states, settings, or presence changed.

        Returns:
            Tuple of (should_apply_control, should_reset_history):
            - should_apply_control: Whether to call controller.async_apply()
            - should_reset_history: Whether to clear controller command history first.
              This is True for real state transitions (presence, outdoor temp, schedule
              activation) to override any manual user changes to devices.
              It's False for force_update (config changes via UI) to avoid delays.

        Triggers control application when:
        - Force update is requested (e.g., config change) - no history reset
        - First run (no previous state) - with history reset
        - Presence changed (anyone_home) - with history reset
        - Outdoor temperature state changed (band transition) - with history reset
        - Schedule activation changed (is_active) - with history reset
        - Schedule settings changed (hvac_mode, temperature, fan) for active schedules - with history reset
        - Schedule was added/removed - with history reset
        """
        if self._force_update:
            _LOGGER.info("Forced update requested")
            self._force_update = False
            # NOTE: We intentionally do NOT reset controller history here.
            # The controller uses change detection to only send commands when
            # the target state differs from previously sent commands.
            # Resetting history would cause ALL devices to receive commands
            # even when their target state hasn't changed, creating long
            # delays (5s settle + 2s final per device).
            # A real event in the same minute still counts: it would be lost otherwise.
            band, previous = (snapshot.diagnostics.outdoor_temp_state,
                              getattr(self, '_previous_outdoor_temp_state', None))
            event = (
                self._previous_presence_state is not None
                and snapshot.anyone_home != self._previous_presence_state
            ) or (previous is not None and band != 'unavailable' and band != previous)
            return (True, event)

        if (
            self._previous_schedule_states is None
            or self._previous_presence_state is None
        ):
            _LOGGER.info("First run, applying initial state")
            return (True, True)

        if snapshot.anyone_home != self._previous_presence_state:
            _LOGGER.info(
                "Presence changed: %s -> %s",
                self._previous_presence_state,
                snapshot.anyone_home,
            )
            return (True, True)

        # Only a change to the band used for schedule evaluation should apply
        # control.  A sensor outage is reported as ``unavailable`` while the
        # previous valid band remains in force, so an outage/recovery alone
        # must not overwrite a manual HVAC adjustment.
        current_outdoor_status = snapshot.diagnostics.outdoor_temp_state
        previous_outdoor_band = self._previous_outdoor_temp_state
        if (
            current_outdoor_status != "unavailable"
            and previous_outdoor_band is not None
            and current_outdoor_status != previous_outdoor_band
        ):
            _LOGGER.info(
                "Outdoor temperature schedule band changed: %s -> %s",
                previous_outdoor_band,
                current_outdoor_status,
            )
            return (True, True)

        for schedule_id, decision in snapshot.schedule_decisions.items():
            previous_state = self._previous_schedule_states.get(schedule_id)

            if previous_state is None:
                _LOGGER.info("Schedule '%s' was added", decision.name)
                return (True, True)

            prev_active, prev_mode, prev_temp, prev_fan = previous_state
            curr_active = decision.is_active

            if curr_active != prev_active:
                _LOGGER.info(
                    "Schedule '%s' state changed: %s -> %s",
                    decision.name,
                    prev_active,
                    curr_active,
                )
                return (True, True)

            # Only check settings changes for active schedules
            if curr_active:
                if decision.hvac_mode != prev_mode:
                    _LOGGER.info(
                        "Schedule '%s' HVAC mode changed: %s -> %s",
                        decision.name,
                        prev_mode,
                        decision.hvac_mode,
                    )
                    return (True, True)

                # Compare temperatures with epsilon to avoid floating point issues
                if prev_temp is None and decision.target_temp is not None:
                    _LOGGER.info(
                        "Schedule '%s' temperature set: %s",
                        decision.name,
                        decision.target_temp,
                    )
                    return (True, True)
                if prev_temp is not None and decision.target_temp is None:
                    _LOGGER.info(
                        "Schedule '%s' temperature cleared",
                        decision.name,
                    )
                    return (True, True)
                if (
                    prev_temp is not None
                    and decision.target_temp is not None
                    and abs(prev_temp - decision.target_temp) > 0.1
                ):
                    _LOGGER.info(
                        "Schedule '%s' temperature changed: %.1f -> %.1f",
                        decision.name,
                        prev_temp,
                        decision.target_temp,
                    )
                    return (True, True)

                if decision.target_fan != prev_fan:
                    _LOGGER.info(
                        "Schedule '%s' fan mode changed: %s -> %s",
                        decision.name,
                        prev_fan,
                        decision.target_fan,
                    )
                    return (True, True)

        for schedule_id in self._previous_schedule_states:
            if schedule_id not in snapshot.schedule_decisions:
                _LOGGER.info("Schedule %s was removed", schedule_id)
                return (True, True)

        return (False, False)

    def _update_previous_states(self, snapshot: HeatingStateSnapshot) -> None:
        """Update stored state for next cycle comparisons.

        Stores full schedule state tuple: (is_active, hvac_mode, target_temp, target_fan)
        Stores the last valid outdoor state for Schmitt trigger hysteresis and
        the reported state separately, so outages remain visible to users.
        """
        self._previous_presence_state = snapshot.anyone_home
        outdoor_temp_state = snapshot.diagnostics.outdoor_temp_state
        self._previous_outdoor_temp_status = outdoor_temp_state
        if outdoor_temp_state in {"very_cold", "cold", "mild", "warm"}:
            self._previous_outdoor_temp_state = outdoor_temp_state
        self._previous_schedule_states = {
            schedule_id: (
                decision.is_active,
                decision.hvac_mode,
                decision.target_temp,
                decision.target_fan,
            )
            for schedule_id, decision in snapshot.schedule_decisions.items()
        }

    def _add_watchdog_diagnostics(self, snapshot: HeatingStateSnapshot) -> HeatingStateSnapshot:
        """Enrich snapshot with watchdog diagnostics."""
        # Determine watchdog status
        # Use fractions of UPDATE_CYCLE_TIMEOUT as heuristic thresholds for diagnostics
        watchdog_status = "healthy"
        if self._last_update_duration:
            if self._last_update_duration > UPDATE_CYCLE_TIMEOUT * 0.7:  # >35s
                watchdog_status = "critical"
            elif self._last_update_duration > UPDATE_CYCLE_TIMEOUT * 0.4:  # >20s
                watchdog_status = "warning"

        if self._timed_out_devices or self._update_cycle_timed_out:
            watchdog_status = "timeout"  # Timeout overrides all other statuses

        costs = device_costs(self.config, self.hass.states)
        # Create enriched diagnostics
        enriched_diagnostics = DiagnosticsSnapshot(
            now_time=snapshot.diagnostics.now_time,
            tracker_states=snapshot.diagnostics.tracker_states,
            trackers_home=snapshot.diagnostics.trackers_home,
            trackers_total=snapshot.diagnostics.trackers_total,
            auto_heating_enabled=snapshot.diagnostics.auto_heating_enabled,
            schedule_count=snapshot.diagnostics.schedule_count,
            active_schedules=snapshot.diagnostics.active_schedules,
            active_devices=snapshot.diagnostics.active_devices,
            last_update_duration=self._last_update_duration,
            timed_out_devices=tuple(self._timed_out_devices),
            control_issues=self._control_issues,
            unconfirmed_devices=self._unconfirmed_devices,
            watchdog_status=watchdog_status,
            outdoor_temp=snapshot.diagnostics.outdoor_temp,
            outdoor_temp_state=snapshot.diagnostics.outdoor_temp_state,
            thermal_costs=costs,
            source_selection=self._economic_diagnostics,
            input_issues=tuple(input_issues(
                self.config, self.hass.states, costs, time.time(),
                getattr(self, '_previous_outdoor_temp_state', None),
                outdoor_ok=snapshot.diagnostics.outdoor_temp is not None,
                band_at=getattr(self, '_band_at', None), zone=dt_util.DEFAULT_TIME_ZONE,
                presence_assumed=getattr(self, '_presence_assumed', False),
                remembered=self._remembered_trackers())),
            outdoor_missing_long=bool(
                self.config.get(CONF_OUTDOOR_TEMP_SENSOR) and snapshot.diagnostics.outdoor_temp is None
                and time.time() - (getattr(self, '_band_at', None) or self._economic_started) >= LONG_OUTAGE),
        )

        # Return new snapshot with enriched diagnostics
        return HeatingStateSnapshot(
            everyone_away=snapshot.everyone_away,
            anyone_home=snapshot.anyone_home,
            schedule_decisions=snapshot.schedule_decisions,
            device_decisions=snapshot.device_decisions,
            diagnostics=enriched_diagnostics,
        )

    @staticmethod
    def _derive_auto_end_times(schedules: List[dict]) -> Dict[str, str]:
        """Derive implicit end times per-device to allow overlapping schedules for different devices.

        A schedule runs from its start time until another schedule starts. This means:
        - Single schedule: runs 24/7 (loops continuously)
        - Two schedules at 07:00 and 03:00: the 07:00 one runs until 03:00 the next day

        For each device, schedules run sequentially. A schedule controlling multiple devices
        stays active until the last of its devices has a newer schedule take over.

        Example:
            Schedules:
            - Schedule A: 08:00-auto, devices=[bedroom, living_room]
            - Schedule B: 10:00-auto, devices=[bedroom]
            - Schedule C: 12:00-auto, devices=[living_room]

            Per-device timelines:
            - bedroom: [A@08:00, B@10:00]
            - living_room: [A@08:00, C@12:00]

            Derived end times:
            - Schedule A: 12:00 (bedroom ends at 10:00, living_room at 12:00 → take latest)
            - Schedule B: 08:00 (wraps to next Schedule A start, runs 24/7 on bedroom)
            - Schedule C: 08:00 (wraps to next Schedule A start, runs 24/7 on living_room)

        Args:
            schedules: List of schedule configurations (dicts with CONF_* keys)

        Returns:
            Dict mapping schedule_id to derived end time (HH:MM format)
            Only includes schedules that need auto-derived end times.
        """
        # Step 1: Build per-device timelines from ALL enabled schedules
        # This includes schedules with explicit end times because their START times
        # still affect when other schedules should end.
        # device_timelines[device_entity] = [(start_minutes, schedule_id, start_hm), ...]
        device_timelines: Dict[str, List[Tuple[int, str, str]]] = {}

        # schedule_info tracks only schedules that NEED auto-derived end times
        # schedule_info[schedule_id] = (index, start_hm, start_minutes, devices)
        schedule_info: Dict[str, Tuple[int, str, int, List[str]]] = {}

        for index, schedule in enumerate(schedules):
            if not schedule.get(CONF_SCHEDULE_ENABLED, True):
                # Disabled schedules don't affect timing at all
                continue

            schedule_id = (
                schedule.get(CONF_SCHEDULE_ID)
                or schedule.get(CONF_SCHEDULE_NAME)
                or f"schedule_{index}"
            )
            raw_start = str(schedule.get(CONF_SCHEDULE_START, DEFAULT_SCHEDULE_START))
            start_hm = raw_start[:5]

            start_minutes = _parse_time_to_minutes(start_hm, _LOGGER)

            devices = schedule.get(CONF_SCHEDULE_DEVICES, [])

            # Add ALL enabled schedules to device timelines (for end time calculation)
            for device_entity in devices:
                device_timelines.setdefault(device_entity, []).append(
                    (start_minutes, schedule_id, start_hm)
                )

            # Only track schedules that need auto-derived end times
            if not schedule.get(CONF_SCHEDULE_END):
                schedule_info[schedule_id] = (index, start_hm, start_minutes, devices)

        if not schedule_info:
            return {}

        # Step 2: For each device, calculate when each schedule ends for THAT device
        # device_schedule_ends[(device, schedule_id)] = end_time_minutes
        # For single schedule or all same start time: end = start (runs 24/7)
        device_schedule_ends: Dict[Tuple[str, str], int] = {}

        for device_entity, timeline in device_timelines.items():
            timeline.sort()  # Sort by start_minutes
            total = len(timeline)

            for position, (start_minutes, schedule_id, start_hm) in enumerate(timeline):
                # Find the next schedule with a different start time
                end_minutes = None
                for offset in range(1, total):
                    next_pos = (position + offset) % total
                    next_start_minutes, _, next_start_hm = timeline[next_pos]
                    if next_start_hm != start_hm:
                        end_minutes = next_start_minutes
                        break

                if end_minutes is None:
                    # No other schedule with different start time found
                    # This means single schedule or all schedules start at same time
                    # Set end = start so _is_time_in_schedule returns True (24/7)
                    end_minutes = start_minutes

                device_schedule_ends[(device_entity, schedule_id)] = end_minutes

        # Step 3: For each schedule needing auto-end, find when it should end overall
        # A schedule ends when the LAST of its devices has a newer schedule take over
        derived: Dict[str, str] = {}

        def circular_distance(start: int, end: int) -> int:
            """Calculate distance from start to end in circular time (handles midnight wrap).

            Example:
                circular_distance(1320, 120) = 240  # 22:00 to 02:00 = 4 hours
                circular_distance(480, 720) = 240   # 08:00 to 12:00 = 4 hours
            """
            if end >= start:
                return end - start
            return (MINUTES_PER_DAY - start) + end

        for schedule_id, (index, start_hm, start_minutes, devices) in schedule_info.items():
            if not devices:
                # Schedule controls no devices, run 24/7
                derived[schedule_id] = start_hm
                continue

            # Collect all end times for this schedule's devices
            end_times_minutes: List[int] = []
            for device_entity in devices:
                end_minutes = device_schedule_ends.get((device_entity, schedule_id))
                if end_minutes is not None:
                    end_times_minutes.append(end_minutes)

            if not end_times_minutes:
                # No end times found (shouldn't happen), default to 24/7
                derived[schedule_id] = start_hm
            else:
                # Use the end time that gives the LONGEST duration from start.
                # With circular time, we need to calculate the distance properly
                # to handle midnight wrap correctly.
                # Example: start=22:00, ends=[23:00 (60min), 02:00 (240min)]
                #   23:00 is only 60 minutes from start
                #   02:00 is 240 minutes from start (wraps past midnight)
                #   So 02:00 is the "latest" end time.
                latest_end_minutes = max(
                    end_times_minutes,
                    key=lambda e: circular_distance(start_minutes, e)
                )
                hours = latest_end_minutes // 60
                mins = latest_end_minutes % 60
                derived[schedule_id] = f"{hours:02d}:{mins:02d}"

        return derived

    @staticmethod
    def _is_time_in_schedule(now_hm: str, start_hm: str, end_hm: str) -> bool:
        """Check if current time is within schedule.

        Uses minute-based comparison for robustness instead of string comparison.
        String comparison can fail with non-zero-padded hours (e.g., "9:30" > "10:00").
        """
        now_m = _parse_time_to_minutes(now_hm, _LOGGER)
        start_m = _parse_time_to_minutes(start_hm, _LOGGER)
        end_m = _parse_time_to_minutes(end_hm, _LOGGER)

        if start_m == end_m:
            return True  # 24/7 schedule

        if end_m > start_m:
            # Normal schedule (e.g., 08:00 to 18:00)
            return start_m <= now_m < end_m
        else:
            # Spans midnight (e.g., 22:00 to 06:00)
            return now_m >= start_m or now_m < end_m

    def _calculate_heating_state(self) -> HeatingStateSnapshot:
        """Calculate the current heating state based on configuration."""
        config = self.config
        now = datetime.now(dt_util.DEFAULT_TIME_ZONE)  # Home Assistant's zone, not the system's
        now_hm = now.strftime("%H:%M")

        tracker_states, anyone_home, everyone_away = self._resolve_presence(config)
        # Note: _resolve_presence already returns Dict[str, bool], no conversion needed

        auto_heating_enabled = config.get(CONF_AUTO_HEATING_ENABLED, True)

        # Get outdoor temperature state for conditional schedules
        outdoor_temp, outdoor_temp_status, outdoor_temp_state = self._get_outdoor_temp_state(config)

        schedule_decisions, device_builders, devices_with_schedules = self._evaluate_schedules(
            config,
            now_hm,
            anyone_home,
            auto_heating_enabled,
            outdoor_temp_state,
        )

        device_decisions = self._finalize_device_decisions(
            config,
            device_builders,
            devices_with_schedules,
            now_hm,
        )

        if config.get(SOURCE_ENABLED) is not True:
            device_decisions = apply_price_gate(
                config, self.hass.states, device_decisions
            )

        diagnostics = DiagnosticsSnapshot(
            now_time=now_hm,
            tracker_states=tracker_states,
            trackers_home=sum(1 for v in tracker_states.values() if v),
            trackers_total=len(tracker_states),
            auto_heating_enabled=auto_heating_enabled,
            schedule_count=len(config.get(CONF_SCHEDULES, [])),
            active_schedules=sum(dec.is_active for dec in schedule_decisions.values()),
            active_devices=sum(
                dec.should_be_active for dec in device_decisions.values()
            ),
            outdoor_temp=outdoor_temp,
            outdoor_temp_state=outdoor_temp_status,
        )

        return HeatingStateSnapshot(
            everyone_away=everyone_away,
            anyone_home=anyone_home,
            schedule_decisions=schedule_decisions,
            device_decisions=device_decisions,
            diagnostics=diagnostics,
        )

    def _resolve_presence(self, config: Dict[str, Any]) -> Tuple[Dict[str, bool], bool, bool]:
        """Determine presence based on configured device trackers."""
        tracker_entities = [
            tracker for tracker in config.get(CONF_DEVICE_TRACKERS, []) if tracker
        ]

        if not tracker_entities:
            # Presence tracking disabled; assume occupants are home so schedules remain eligible.
            return {}, True, False

        values = {tracker: self._tracker_value(tracker) for tracker in tracker_entities}
        tracker_states: Dict[str, bool] = {t: value is True for t, value in values.items()}
        anyone_home = any(tracker_states.values())
        self._presence_assumed = False
        if (not anyone_home and None in values.values() and '_trackers_reported' in self.__dict__
                and not self._trackers_reported.intersection(tracker_entities)):
            # Nobody has reported since the start and nothing recent is known. Too warm
            # for some minutes is better than a cold house with people in it.
            anyone_home = self._presence_assumed = True
        everyone_away = not anyone_home

        return tracker_states, anyone_home, everyone_away

    def _remembered_trackers(self) -> Dict[str, Tuple[bool, float]]:
        """Silent trackers whose last answer is in use: that answer and until when it counts."""
        return {e: (home, at + PRESENCE_MEMORY)
                for e, (home, at) in dict(self.__dict__.get('_tracker_memory') or {}).items()
                if not usable(self.hass.states.get(e)) and self._tracker_value(e) is not None}

    @staticmethod
    def _resolve_outdoor_temp_thresholds(config: Dict[str, Any]) -> Tuple[float, float, float]:
        """Resolve outdoor temperature thresholds with backward-compatible defaults."""
        if CONF_OUTDOOR_TEMP_VERY_COLD_THRESHOLD in config:
            very_cold_threshold = float(
                config.get(
                    CONF_OUTDOOR_TEMP_VERY_COLD_THRESHOLD,
                    DEFAULT_OUTDOOR_TEMP_VERY_COLD_THRESHOLD,
                )
            )
            cold_threshold = float(
                config.get(
                    CONF_OUTDOOR_TEMP_THRESHOLD,
                    max(DEFAULT_OUTDOOR_TEMP_THRESHOLD, very_cold_threshold + TEMPERATURE_STEP),
                )
            )
        else:
            very_cold_threshold = float(
                config.get(
                    CONF_OUTDOOR_TEMP_THRESHOLD,
                    DEFAULT_OUTDOOR_TEMP_VERY_COLD_THRESHOLD,
                )
            )
            cold_threshold = max(
                DEFAULT_OUTDOOR_TEMP_THRESHOLD,
                very_cold_threshold + TEMPERATURE_STEP,
            )

        cool_threshold = float(
            config.get(
                CONF_OUTDOOR_TEMP_COOL_THRESHOLD,
                max(DEFAULT_OUTDOOR_TEMP_COOL_THRESHOLD, cold_threshold + TEMPERATURE_STEP),
            )
        )

        if cold_threshold <= very_cold_threshold:
            cold_threshold = very_cold_threshold + TEMPERATURE_STEP
        if cool_threshold <= cold_threshold:
            cool_threshold = cold_threshold + TEMPERATURE_STEP

        return very_cold_threshold, cold_threshold, cool_threshold

    @staticmethod
    def _base_outdoor_temp_state(
        outdoor_temp: float,
        very_cold_threshold: float,
        cold_threshold: float,
        cool_threshold: float,
    ) -> str:
        """Classify outdoor temperature without hysteresis."""
        if outdoor_temp < very_cold_threshold:
            return "very_cold"
        if outdoor_temp < cold_threshold:
            return "cold"
        if outdoor_temp >= cool_threshold:
            return "warm"
        return "mild"

    def _get_outdoor_temp_state(
        self, config: Dict[str, Any]
    ) -> Tuple[Optional[float], str, str]:
        """Get outdoor temperature and determine the current outdoor band.

        Returns:
            Tuple of (outdoor_temp, reported_state, schedule_state). Both
            states are one of "very_cold", "cold", "mild", "warm", or
            "unavailable". During an outage, the reported state remains
            "unavailable" while schedule evaluation retains the last valid
            band, if one exists.
            If a configured sensor is temporarily unavailable, retain the last
            valid band so its schedules are not changed by a sensor fault. If
            there is no prior valid reading, conditional schedules are inactive.
        """
        sensor_entity = config.get(CONF_OUTDOOR_TEMP_SENSOR)
        very_cold_threshold, cold_threshold, cool_threshold = self._resolve_outdoor_temp_thresholds(config)
        hysteresis = DEFAULT_OUTDOOR_TEMP_HYSTERESIS

        if not sensor_entity:
            # No sensor configured - fall back to the neutral band.
            _LOGGER.debug("No outdoor temperature sensor configured")
            return None, "mild", "mild"

        state = self.hass.states.get(sensor_entity)
        if not state or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return self._handle_unavailable_outdoor_temp(sensor_entity, "unavailable", "unavailable")

        try:
            outdoor_temp = float(state.state)
        except (ValueError, TypeError):
            return self._handle_unavailable_outdoor_temp(sensor_entity, state.state, "invalid")
        low, high = OUTDOOR_TEMP_PLAUSIBLE
        if not low <= outdoor_temp <= high:  # also rejects NaN and infinity
            return self._handle_unavailable_outdoor_temp(sensor_entity, state.state, "implausible")

        self._outdoor_temp_fault_active = False
        self._band_at = time.time()

        # Schmitt trigger logic with hysteresis
        previous_state = self._previous_outdoor_temp_state
        if previous_state is None:
            temp_state = self._base_outdoor_temp_state(
                outdoor_temp, very_cold_threshold, cold_threshold, cool_threshold
            )
        elif previous_state == "very_cold":
            if outdoor_temp < very_cold_threshold + hysteresis:
                temp_state = "very_cold"
            else:
                temp_state = self._base_outdoor_temp_state(
                    outdoor_temp, very_cold_threshold, cold_threshold, cool_threshold
                )
        elif previous_state == "cold":
            if outdoor_temp < very_cold_threshold:
                temp_state = "very_cold"
            elif outdoor_temp < cold_threshold + hysteresis:
                temp_state = "cold"
            else:
                temp_state = self._base_outdoor_temp_state(
                    outdoor_temp, very_cold_threshold, cold_threshold, cool_threshold
                )
        elif previous_state == "warm":
            if outdoor_temp >= cool_threshold - hysteresis:
                temp_state = "warm"
            else:
                temp_state = self._base_outdoor_temp_state(
                    outdoor_temp, very_cold_threshold, cold_threshold, cool_threshold
                )
        else:
            temp_state = self._base_outdoor_temp_state(
                outdoor_temp, very_cold_threshold, cold_threshold, cool_threshold
            )

        # Log state transitions
        if previous_state != temp_state:
            _LOGGER.info(
                "Outdoor temp state transition: %s → %s (temp: %.1f°C, very cold: %.1f°C, heat: %.1f°C, cool: %.1f°C, hysteresis: %.1f°C)",
                previous_state or "None",
                temp_state,
                outdoor_temp,
                very_cold_threshold,
                cold_threshold,
                cool_threshold,
                hysteresis,
            )
        else:
            _LOGGER.debug(
                "Outdoor temp: %.1f°C, thresholds: very cold %.1f°C / heat %.1f°C / cool %.1f°C (+%.1f°C hysteresis), state: %s",
                outdoor_temp,
                very_cold_threshold,
                cold_threshold,
                cool_threshold,
                hysteresis,
                temp_state,
            )

        return outdoor_temp, temp_state, temp_state

    def _handle_unavailable_outdoor_temp(
        self, sensor_entity: str, value: object, fault_kind: str
    ) -> Tuple[Optional[float], str, str]:
        """Report a sensor fault while retaining the last valid schedule band."""
        previous_state = self._previous_outdoor_temp_state
        valid_bands = {"very_cold", "cold", "mild", "warm"}
        if not getattr(self, "_outdoor_temp_fault_active", False):
            _LOGGER.warning(
                "Outdoor temperature sensor %s is %s (%s)",
                sensor_entity,
                fault_kind,
                value,
            )
        self._outdoor_temp_fault_active = True

        if previous_state in valid_bands:
            return None, "unavailable", previous_state

        return None, "unavailable", "unavailable"

    def _evaluate_schedules(
        self,
        config,
        now_hm: str,
        anyone_home: bool,
        auto_heating_enabled: bool,
        outdoor_temp_state: str,
    ) -> Tuple[
        Dict[str, ScheduleDecision],
        Dict[str, List[Dict[str, Any]]],
        Set[str],
    ]:
        """Evaluate all configured schedules and prepare device aggregations.

        Returns:
            Tuple of:
            - schedule_decisions: Per-schedule evaluation results
            - device_builders: Active schedule entries per device
            - devices_with_schedules: Set of all devices that have any schedules
        """
        schedules = config.get(CONF_SCHEDULES, [])
        schedule_decisions: Dict[str, ScheduleDecision] = {}
        device_builders: Dict[str, List[Dict[str, Any]]] = {}
        devices_with_schedules: Set[str] = set()

        now_minutes = _parse_time_to_minutes(now_hm, _LOGGER)

        auto_end_times = self._derive_auto_end_times(schedules)

        for index, schedule in enumerate(schedules):
            schedule_id = (
                schedule.get(CONF_SCHEDULE_ID)
                or schedule.get(CONF_SCHEDULE_NAME)
                or f"schedule_{index}"
            )
            schedule_name = schedule.get(CONF_SCHEDULE_NAME, "Unnamed")
            enabled = schedule.get(CONF_SCHEDULE_ENABLED, True)
            start_time = str(schedule.get(CONF_SCHEDULE_START, DEFAULT_SCHEDULE_START))[:5]
            configured_end = schedule.get(CONF_SCHEDULE_END)
            if configured_end:
                end_time = str(configured_end)[:5]
            else:
                end_time = auto_end_times.get(schedule_id, DEFAULT_SCHEDULE_END)

            start_value = _parse_time_to_minutes(start_time, _LOGGER)
            start_age = (now_minutes - start_value) % MINUTES_PER_DAY

            only_when_home = schedule.get(CONF_SCHEDULE_ONLY_WHEN_HOME, True)

            # Per-schedule presence tracking
            schedule_trackers = schedule.get(CONF_SCHEDULE_DEVICE_TRACKERS, [])
            # Filter out None, empty strings, and other falsy values
            valid_schedule_trackers = [t for t in schedule_trackers if t]

            # Fetch states ONCE and store string values to prevent race conditions
            # Store both State object and its state string value atomically
            tracker_states: Dict[str, Tuple[Optional[State], Optional[str]]] = {
                t: (
                    (state := self.hass.states.get(t)),
                    state.state if state else None
                )
                for t in valid_schedule_trackers
            }

            # Filter to usable trackers (with valid, available states)
            usable_tracker_state_values: Dict[str, str] = {}
            for tracker, (state_obj, state_value) in tracker_states.items():
                if not state_obj or not state_value:
                    continue
                if state_value in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                    _LOGGER.debug(
                        "Schedule '%s' tracker %s is %s, falling back to global presence",
                        schedule_name,
                        tracker,
                        state_value,
                    )
                    continue
                usable_tracker_state_values[tracker] = state_value
                self._tracker_value(tracker)
            for tracker in valid_schedule_trackers:
                if tracker not in usable_tracker_state_values:
                    remembered = self._tracker_value(tracker)
                    if remembered is not None:
                        usable_tracker_state_values[tracker] = STATE_HOME if remembered else 'not_home'

            # Log warning if trackers were specified but all are invalid
            if valid_schedule_trackers and not usable_tracker_state_values:
                _LOGGER.warning(
                    "Schedule '%s' has per-schedule trackers configured %s but none are usable. "
                    "Falling back to global presence tracking.",
                    schedule_name,
                    valid_schedule_trackers,
                )

            if usable_tracker_state_values:
                # Use the captured state string values (prevents race condition)
                schedule_anyone_home = any(
                    state_value == STATE_HOME
                    for state_value in usable_tracker_state_values.values()
                )
            else:
                # No specific trackers or all invalid: fall back to global presence
                schedule_anyone_home = anyone_home

            hvac_mode_home = str(
                schedule.get(CONF_SCHEDULE_HVAC_MODE, DEFAULT_SCHEDULE_HVAC_MODE)
            ).lower()
            hvac_mode_away_raw = schedule.get(CONF_SCHEDULE_AWAY_HVAC_MODE)
            hvac_mode_away = (
                str(hvac_mode_away_raw).lower()
                if hvac_mode_away_raw not in (None, "", "inherit")
                else None
            )

            device_entities = schedule.get(CONF_SCHEDULE_DEVICES, [])

            # Validate that schedule devices are in the configured climate devices list
            configured_devices = set(config.get(CONF_CLIMATE_DEVICES, []))
            unknown_devices = set(device_entities) - configured_devices
            if unknown_devices:
                _LOGGER.warning(
                    "Schedule '%s' references devices not in climate_devices: %s. "
                    "These devices will be ignored.",
                    schedule_name,
                    list(unknown_devices),
                )
                # Filter to only known devices
                device_entities = [d for d in device_entities if d in configured_devices]

            schedule_temp_home = schedule.get(CONF_SCHEDULE_TEMPERATURE)
            if schedule_temp_home is None:
                schedule_temp_home = DEFAULT_SCHEDULE_TEMPERATURE
            schedule_temp_home = float(schedule_temp_home)

            schedule_temp_away = schedule.get(CONF_SCHEDULE_AWAY_TEMPERATURE)
            if schedule_temp_away is not None:
                schedule_temp_away = float(schedule_temp_away)

            schedule_fan = schedule.get(
                CONF_SCHEDULE_FAN_MODE, DEFAULT_SCHEDULE_FAN_MODE
            )

            # Legacy two-band configs used "cold" below the old threshold and
            # "warm" (or missing) at/above it. Map them onto the new four-band
            # model until migration persists the converted values.
            temp_condition = schedule.get(CONF_SCHEDULE_TEMP_CONDITION)
            if CONF_OUTDOOR_TEMP_VERY_COLD_THRESHOLD not in config:
                if temp_condition == TEMP_CONDITION_COLD:
                    temp_condition = TEMP_CONDITION_VERY_COLD
                elif temp_condition == TEMP_CONDITION_WARM:
                    temp_condition = TEMP_CONDITION_COLD
                elif temp_condition is None:
                    temp_condition = TEMP_CONDITION_ALWAYS
            elif temp_condition is None:
                temp_condition = TEMP_CONDITION_ALWAYS

            # Evaluate if temperature condition is met
            if temp_condition == TEMP_CONDITION_ALWAYS:
                temp_condition_met = True
            elif temp_condition == TEMP_CONDITION_NOT_COLD:
                temp_condition_met = outdoor_temp_state in {"cold", "mild", "warm"}
            elif temp_condition == TEMP_CONDITION_VERY_COLD:
                temp_condition_met = outdoor_temp_state == "very_cold"
            elif temp_condition == TEMP_CONDITION_COLD:
                temp_condition_met = outdoor_temp_state == "cold"
            elif temp_condition == TEMP_CONDITION_MILD:
                temp_condition_met = outdoor_temp_state == "mild"
            elif temp_condition == TEMP_CONDITION_WARM:
                temp_condition_met = outdoor_temp_state == "warm"
            else:
                # Unknown condition, treat as always
                temp_condition_met = True

            in_time_window = self._is_time_in_schedule(
                now_hm, start_time, end_time
            )
            presence_ok = schedule_anyone_home or not only_when_home
            has_away_settings = hvac_mode_away is not None

            # Schedule is active if in time window AND temperature condition is met
            # (presence affects settings, not activation)
            is_active = (
                auto_heating_enabled
                and enabled
                and in_time_window
                and temp_condition_met
            )

            # Determine effective settings based on schedule-specific presence
            if schedule_anyone_home:
                # Someone home (per schedule trackers): use home settings
                effective_hvac_mode = hvac_mode_home
                effective_temp = schedule_temp_home
            elif has_away_settings:
                # Nobody home but we have away settings: use them
                effective_hvac_mode = hvac_mode_away
                effective_temp = schedule_temp_away
            elif only_when_home:
                # Nobody home, no away settings, schedule requires presence: turn off
                effective_hvac_mode = "off"
                effective_temp = None
            else:
                # Nobody home, no away settings, schedule doesn't require presence: use home settings
                effective_hvac_mode = hvac_mode_home
                effective_temp = schedule_temp_home

            if effective_hvac_mode in (None, "off"):
                effective_temp = None
                effective_fan = None
            elif not _mode_supports_temperature(effective_hvac_mode):
                effective_temp = None
                effective_fan = schedule_fan
            else:
                effective_fan = schedule_fan

            schedule_decisions[schedule_id] = ScheduleDecision(
                schedule_id=schedule_id,
                name=schedule_name,
                start_time=start_time,
                end_time=end_time,
                hvac_mode=effective_hvac_mode or "off",
                hvac_mode_home=hvac_mode_home,
                hvac_mode_away=hvac_mode_away,
                only_when_home=only_when_home,
                enabled=enabled,
                is_active=is_active,
                in_time_window=in_time_window,
                presence_ok=presence_ok,
                temp_condition=temp_condition,
                temp_condition_met=temp_condition_met,
                device_count=len(device_entities),
                devices=tuple(device_entities),
                schedule_device_trackers=tuple(schedule_trackers),
                target_temp=effective_temp,
                target_temp_home=(
                    schedule_temp_home
                    if _mode_supports_temperature(hvac_mode_home)
                    else None
                ),
                target_temp_away=(
                    schedule_temp_away
                    if hvac_mode_away and _mode_supports_temperature(hvac_mode_away)
                    else None
                ),
                target_fan=effective_fan,
            )

            # Track all devices that have any schedules (for turn-off logic)
            for device_entity in device_entities:
                devices_with_schedules.add(device_entity)

            if not is_active:
                continue

            for device_entity in device_entities:
                device_builders.setdefault(device_entity, []).append(
                    {
                        "schedule_name": schedule_name,
                        "schedule_id": schedule_id,
                        "order": index,
                        "start_minutes": start_value,
                        "start_age": start_age,
                        "start_time": start_time,
                        "end_time": end_time,
                        "hvac_mode": effective_hvac_mode,
                        "temperature": effective_temp,
                        "fan_mode": effective_fan,
                    }
                )

        return schedule_decisions, device_builders, devices_with_schedules

    def _finalize_device_decisions(
        self,
        config,
        device_builders: Dict[str, List[Dict[str, Any]]],
        devices_with_schedules: Set[str],
        now_hm: str,
    ) -> Dict[str, DeviceDecision]:
        """Create DeviceDecision objects for each configured device.

        Disabled devices are excluded from automatic control - they will have
        hvac_mode=None, which causes the controller to skip them entirely.

        Devices with no schedules at all are also left untouched (hvac_mode=None).

        Devices with schedules but no active schedules are turned off (hvac_mode="off").
        This ensures devices are turned off when schedules become inactive
        (e.g., due to outdoor temperature condition change).
        """
        all_devices = config.get(CONF_CLIMATE_DEVICES, [])
        disabled_devices = set(config.get(CONF_DISABLED_DEVICES, []))
        device_decisions: Dict[str, DeviceDecision] = {}

        for device_entity in all_devices:
            # Skip disabled devices - they won't be controlled by any schedule
            if device_entity in disabled_devices:
                _LOGGER.debug(
                    "Device %s is disabled - skipping automatic control",
                    device_entity,
                )
                device_decisions[device_entity] = DeviceDecision(
                    entity_id=device_entity,
                    should_be_active=False,
                    active_schedules=tuple(),
                    hvac_mode=None,  # None = controller leaves device untouched
                    target_temp=None,
                    target_fan=None,
                )
                continue

            entries = device_builders.get(device_entity, [])

            hvac_mode, target_temp, target_fan, schedule_id = self._select_device_targets(
                entries,
                now_hm,
            )

            # Determine hvac_mode for devices without active schedules:
            # - Devices with no schedules at all: leave untouched (None)
            # - Devices with schedules but none active: turn off ("off")
            if hvac_mode is None:
                if device_entity in devices_with_schedules:
                    # Device has schedules but none are active - turn it off
                    hvac_mode = "off"
                # else: device has no schedules - leave hvac_mode as None

            should_be_active = hvac_mode is not None and hvac_mode != "off"

            device_decisions[device_entity] = DeviceDecision(
                entity_id=device_entity,
                should_be_active=should_be_active,
                active_schedules=(schedule_id,) if schedule_id else tuple(),
                hvac_mode=hvac_mode,
                target_temp=target_temp,
                target_fan=target_fan,
            )

        return device_decisions

    @staticmethod
    def _select_device_targets(
        entries: List[Dict[str, Any]],
        now_hm: str,
    ) -> Tuple[Optional[str], Optional[float], Optional[str], Optional[str]]:
        """Select the hvac mode, temperature, and fan for a device.

        Selects the schedule with the most recent start time among those that:
        1. Are currently in their time window (double-check to catch edge cases)
        2. Have the highest "freshness" (most recently started)
        3. Break ties by schedule order (higher order = later in config, wins)
        """
        if not entries:
            return None, None, None, None

        # Filter to only schedules that are currently in their time window
        # This is a safety check - entries should already be filtered, but this catches edge cases
        valid_entries = []
        for entry in entries:
            start_time = entry.get("start_time", "00:00")
            end_time = entry.get("end_time", "23:59")

            # Check if current time is within this schedule's window
            if HeatingControlCoordinator._is_time_in_schedule(now_hm, start_time, end_time):
                valid_entries.append(entry)
            else:
                # Log when we filter out a schedule that shouldn't be in entries
                _LOGGER.debug(
                    "Filtered out schedule '%s' (not in time window: now=%s, window=%s-%s)",
                    entry.get("schedule_name", "Unknown"),
                    now_hm,
                    start_time,
                    end_time,
                )

        if not valid_entries:
            # No schedules are actually in their time window
            _LOGGER.debug(
                "No valid schedules found for device (had %d entries, none in time window)",
                len(entries),
            )
            return None, None, None, None

        def entry_key(entry: Dict[str, Any]) -> Tuple[int, int]:
            age = entry.get("start_age")
            if age is None:
                # Fallback: treat start_minutes as age so the freshness
                # semantics stay consistent (lower age → higher freshness).
                age = entry.get("start_minutes", 0)
            freshness = MINUTES_PER_DAY - int(age)
            return (
                freshness,
                entry.get("order", 0),
            )

        best = max(valid_entries, key=entry_key)
        mode = best.get("hvac_mode")
        temperature = best.get("temperature")
        fan_mode = best.get("fan_mode")

        # Log the selection for debugging
        if len(valid_entries) > 1:
            _LOGGER.debug(
                "Selected schedule '%s' from %d candidates (start_age=%d, order=%d)",
                best.get("schedule_name", "Unknown"),
                len(valid_entries),
                best.get("start_age", 0),
                best.get("order", 0),
            )

        if mode in (None, "off"):
            return mode, None, None, best.get("schedule_id")

        return mode, temperature, fan_mode, best.get("schedule_id")

    async def async_set_relative_heat_ratio(
        self,
        *,
        mode: Optional[str] = None,
        zone_groups: Optional[Dict[str, str]] = None,
        allowed_ratios: Optional[List[float]] = None,
        cop_uncertainty: Optional[float] = None,
        gas_efficiency_uncertainty: Optional[float] = None,
    ) -> None:
        """Validate and persist the active relative heat-ratio policy.

        Only provided fields are changed; existing values are preserved. Enabling
        the policy requires the commissioned source adapter (the only writer
        scope this heuristic is authorized to dispatch within).
        """
        from .relative_ratio import validate as validate_relative_ratio

        config_entry = self.config_entry
        source = config_entry.options or config_entry.data
        current = dict(source.get(CONF_RELATIVE_HEAT_RATIO, {}) or {})
        if mode is not None:
            current["mode"] = mode
        if zone_groups is not None:
            current["zone_groups"] = dict(zone_groups)
        if allowed_ratios is not None:
            current["allowed_ratios"] = list(allowed_ratios)
        if cop_uncertainty is not None:
            current["cop_uncertainty"] = cop_uncertainty
        if gas_efficiency_uncertainty is not None:
            current["gas_efficiency_uncertainty"] = gas_efficiency_uncertainty
        try:
            validated = validate_relative_ratio(current)
        except (ValueError, TypeError) as err:
            raise ValueError(str(err)) from err
        if validated.get("mode") == "active" and source.get(SOURCE_ENABLED) is not True:
            raise ValueError("requires_commissioned_adapter")

        update_kwargs: Dict[str, Dict] = {}
        if config_entry.options:
            new_options = dict(config_entry.options)
            new_options[CONF_RELATIVE_HEAT_RATIO] = validated
            update_kwargs["options"] = new_options
        else:
            new_data = dict(config_entry.data)
            new_data[CONF_RELATIVE_HEAT_RATIO] = validated
            update_kwargs["data"] = new_data

        # Soft update: the coordinator reads config fresh each cycle; no full reload.
        self._soft_update_count += 1
        self.hass.config_entries.async_update_entry(config_entry, **update_kwargs)
        self._force_update = True

        async def _background_refresh() -> None:
            try:
                await self.async_refresh()
            except Exception as err:
                _LOGGER.warning("Background refresh failed after relative ratio update: %s", err)
            finally:
                self._soft_update_count = max(0, self._soft_update_count - 1)

        self.hass.async_create_task(_background_refresh())

    async def async_set_schedule_enabled(
        self,
        *,
        schedule_id: Optional[str] = None,
        schedule_name: Optional[str] = None,
        enabled: bool,
    ) -> None:
        """Enable or disable a schedule and persist the change."""
        config_entry = self.config_entry
        source = config_entry.options or config_entry.data
        schedules = source.get(CONF_SCHEDULES, [])

        if not schedules:
            raise ValueError("No schedules are configured for this entry")

        new_schedules = deepcopy(schedules)
        # Check for empty strings in addition to None
        target_name = schedule_name.casefold() if schedule_name and schedule_name.strip() else None
        target_id_casefold = schedule_id.casefold() if schedule_id and schedule_id.strip() else None
        updated = False
        matched = False

        for schedule in new_schedules:
            current_id = schedule.get(CONF_SCHEDULE_ID)
            current_name = schedule.get(CONF_SCHEDULE_NAME, "")

            id_matches = False
            if schedule_id:
                if current_id == schedule_id:
                    id_matches = True
                elif not current_id and current_name.casefold() == target_id_casefold:
                    id_matches = True

            name_matches = (
                target_name is not None and current_name.casefold() == target_name
            )

            if not id_matches and not name_matches:
                continue

            matched = True

            if schedule.get(CONF_SCHEDULE_ENABLED, True) == enabled:
                break

            schedule[CONF_SCHEDULE_ENABLED] = enabled
            updated = True
            break

        if not matched:
            identifier = schedule_id or schedule_name or "unknown"
            raise ValueError(f"Schedule '{identifier}' was not found")

        if not updated:
            _LOGGER.debug(
                "Schedule %s already %s",
                schedule_id or schedule_name,
                "enabled" if enabled else "disabled",
            )
            return

        update_kwargs: Dict[str, Dict] = {}
        if config_entry.options:
            new_options = dict(config_entry.options)
            new_options[CONF_SCHEDULES] = new_schedules
            update_kwargs["options"] = new_options
        else:
            new_data = dict(config_entry.data)
            new_data[CONF_SCHEDULES] = new_schedules
            update_kwargs["data"] = new_data

        # Increment counter to skip full reload - this is just a toggle change.
        # Concurrent toggles are serialised by HA's single-threaded event loop,
        # so there is no true race condition.  The counter (rather than a bool)
        # handles rapid successive toggles: each toggle increments on entry and
        # decrements when its background refresh completes, so the "in-progress"
        # window is only closed once all pending refreshes finish.
        self._soft_update_count += 1

        # Update config entry (callback method; no await needed)
        self.hass.config_entries.async_update_entry(
            config_entry, **update_kwargs
        )

        # Schedule background refresh - don't await to keep UI responsive
        self._force_update = True

        async def _background_refresh() -> None:
            """Perform refresh and decrement counter when done."""
            try:
                await self.async_refresh()
            except Exception as err:
                _LOGGER.warning("Background refresh failed after schedule toggle: %s", err)
            finally:
                self._soft_update_count = max(0, self._soft_update_count - 1)

        self.hass.async_create_task(_background_refresh())

    async def async_set_device_enabled(
        self,
        *,
        device_entity_id: str,
        enabled: bool,
    ) -> None:
        """Enable or disable automatic control for a device and persist the change.

        When a device is disabled, it will not be controlled by any schedule.
        The controller will leave the device untouched.

        Args:
            device_entity_id: The entity_id of the climate device
            enabled: True to enable automatic control, False to disable
        """
        config_entry = self.config_entry
        source = config_entry.options or config_entry.data
        climate_devices = source.get(CONF_CLIMATE_DEVICES, [])

        if device_entity_id not in climate_devices:
            raise ValueError(f"Device '{device_entity_id}' is not configured for this entry")

        disabled_devices = list(source.get(CONF_DISABLED_DEVICES, []))
        is_currently_disabled = device_entity_id in disabled_devices

        # enabled=True means device should NOT be in disabled list
        # enabled=False means device SHOULD be in disabled list
        should_be_disabled = not enabled

        if is_currently_disabled == should_be_disabled:
            _LOGGER.debug(
                "Device %s already %s",
                device_entity_id,
                "disabled" if should_be_disabled else "enabled",
            )
            return

        if should_be_disabled:
            disabled_devices.append(device_entity_id)
        else:
            disabled_devices.remove(device_entity_id)

        update_kwargs: Dict[str, Dict] = {}
        if config_entry.options:
            new_options = dict(config_entry.options)
            new_options[CONF_DISABLED_DEVICES] = disabled_devices
            update_kwargs["options"] = new_options
        else:
            new_data = dict(config_entry.data)
            new_data[CONF_DISABLED_DEVICES] = disabled_devices
            update_kwargs["data"] = new_data

        # Increment counter to skip full reload - this is just a toggle change
        self._soft_update_count += 1

        # Update config entry (callback method; no await needed)
        self.hass.config_entries.async_update_entry(
            config_entry, **update_kwargs
        )

        _LOGGER.info(
            "Device %s automatic control %s",
            device_entity_id,
            "enabled" if enabled else "disabled",
        )

        # Schedule background refresh - don't await to keep UI responsive
        self._force_update = True

        async def _background_refresh() -> None:
            """Perform refresh and decrement counter when done."""
            try:
                await self.async_refresh()
            except Exception as err:
                _LOGGER.warning("Background refresh failed after device toggle: %s", err)
            finally:
                self._soft_update_count = max(0, self._soft_update_count - 1)

        self.hass.async_create_task(_background_refresh())

    async def async_set_master_enabled(self, enabled: bool) -> None:
        """Enable or disable automatic climate control globally.

        When disabled:
        - All schedules stop controlling devices
        - All climate devices are turned off immediately

        When enabled:
        - Normal schedule-based operation resumes
        - Devices will be controlled according to active schedules

        Args:
            enabled: True to enable automatic control, False to disable and turn off all devices
        """
        config_entry = self.config_entry
        source = config_entry.options or config_entry.data
        current_enabled = source.get(CONF_AUTO_HEATING_ENABLED, True)

        if current_enabled == enabled:
            _LOGGER.debug("Master heating control already %s", "enabled" if enabled else "disabled")
            return

        # Update config
        update_kwargs: Dict[str, Dict] = {}
        if config_entry.options:
            new_options = dict(config_entry.options)
            new_options[CONF_AUTO_HEATING_ENABLED] = enabled
            update_kwargs["options"] = new_options
        else:
            new_data = dict(config_entry.data)
            new_data[CONF_AUTO_HEATING_ENABLED] = enabled
            update_kwargs["data"] = new_data

        # Increment counter to skip full reload
        self._soft_update_count += 1

        # Update config entry
        self.hass.config_entries.async_update_entry(config_entry, **update_kwargs)

        _LOGGER.info("Master heating control %s", "enabled" if enabled else "disabled")

        # When disabling, turn off all climate devices through the single
        # writer (serialized, honors per-device off-temperatures, revokes any
        # pending verification retry so heat cannot be re-sent after master-off).
        if not enabled:
            climate_devices = source.get(CONF_CLIMATE_DEVICES, [])
            lane = self.__dict__.get('_follower_lane')
            followers = lane.members if lane is not None else frozenset()
            timed_out = await self._controller.async_master_off(
                [e for e in climate_devices if e not in followers])
            if followers:
                timed_out += await lane.async_master_off(followers)
            for device_entity_id in timed_out:
                _LOGGER.warning(
                    "Failed to turn off device %s (timed out)", device_entity_id
                )

        # Schedule background refresh
        self._force_update = True

        async def _background_refresh() -> None:
            """Perform refresh and decrement counter when done."""
            try:
                await self.async_refresh()
            except Exception as err:
                _LOGGER.warning("Background refresh failed after master toggle: %s", err)
            finally:
                self._soft_update_count = max(0, self._soft_update_count - 1)

        self.hass.async_create_task(_background_refresh())
