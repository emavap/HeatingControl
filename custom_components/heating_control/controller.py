"""Service orchestration for climate device control."""
from __future__ import annotations

import asyncio
import inspect
import logging
import math
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Dict, Iterable, Optional

__all__ = ["ClimateController"]

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceNotFound

from .const import (
    DEFAULT_FINAL_SETTLE,
    DEFAULT_SETTLE_SECONDS,
    SERVICE_CALL_TIMEOUT,
    TEMPERATURE_EPSILON,
)
from .models import DeviceDecision

_LOGGER = logging.getLogger(__name__)


@dataclass
class _DeviceCommandState:
    """Track the last command sent to a device."""

    hvac_mode: Optional[str]
    temperature: Optional[float]
    fan: Optional[str]


# Seconds between looks at a device that has not shown its command yet. Members
# of the source profile keep one look (their handover waits for the answer).
VERIFY_INTERVAL = 10
SLOW_DEVICE_POLLS = 12

# An undelivered command is sent again every 5 minutes, after an hour every 30.
RESEND_SECONDS = 300
RESEND_FAST_ATTEMPTS = 12
RESEND_SLOW_SECONDS = 1800


@dataclass
class _Undelivered:
    """A command that a device never showed."""

    wanted: Optional[tuple]  # (mode, temperature); None when nothing could be sent
    seen: Optional[tuple]  # what the device showed before the command
    due: float
    attempts: int = 0
    fan: Optional[str] = None  # a fan mode that was not sent yet


class ClimateController:
    """Encapsulate calls to Home Assistant climate services."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        settle_seconds: int,
        final_settle: int,
        device_off_temperatures: Optional[Dict[str, float]] = None,
        status_changed_callback: Optional[Callable[[], Awaitable[None] | None]] = None,
        immediate_retry: bool = True,
        fast_confirm: Iterable[str] = (),
    ) -> None:
        # Members of the source profile: checked once and retried soon.
        self.fast_confirm = frozenset(fast_confirm)
        # False: an unseen command is only sent again by the slower resend.
        self._immediate_retry = immediate_retry
        self._hass = hass
        self._settle_seconds = settle_seconds
        self._final_settle = final_settle
        self._device_off_temperatures = device_off_temperatures or {}
        self._retired = False
        self._verification_tasks = set()
        self._history: Dict[str, _DeviceCommandState] = {}
        self._timed_out_devices: set[str] = set()  # Use set to prevent duplicates
        self._devices_waiting = False  # several devices share the current update cycle
        self._force_refresh_devices: set[str] = set()  # Devices that need history ignored
        self._control_issues: dict[str, str] = {}
        self._unconfirmed_devices: set[str] = set()
        self._observation_generations: dict[str, int] = {}
        self._status_changed_callback = status_changed_callback
        self._undelivered: dict[str, _Undelivered] = {}
        self._postponed: set[str] = set()  # no time left for these in the last cycle

    # -- time budget of one update cycle -------------------------------------

    @staticmethod
    def _longest(timeouts: int) -> int:
        """Seconds a device takes when ``timeouts`` of its calls are never answered."""
        return timeouts * SERVICE_CALL_TIMEOUT + DEFAULT_SETTLE_SECONDS + DEFAULT_FINAL_SETTLE

    def time_for_one(self, deadline: Optional[float]) -> bool:
        """True when even a silent device, sent alone, ends before the deadline."""
        return deadline is None or time.time() + self._longest(3) <= deadline

    def _time_for_next(self, deadline: Optional[float]) -> bool:
        """Same for the next device of a series (see ``give_up`` in _apply_device)."""
        if deadline is None:
            return True
        return time.time() + self._longest(1 if self._timed_out_devices else 2) <= deadline

    @property
    def has_postponed(self) -> bool:
        return bool(self._postponed)

    def was_silent(self, entity_id) -> bool:
        return entity_id in self._force_refresh_devices

    def take_postponed(self) -> set[str]:
        """Devices that the previous cycle had no time for."""
        result, self._postponed = self._postponed, set()
        return result

    # -- undelivered commands ----------------------------------------------

    def _shown(self, entity_id: str) -> Optional[tuple]:
        """Observed (mode, temperature), or None when the device is not usable."""
        state = self._hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return None
        try:
            temperature = float(state.attributes.get("temperature"))
        except (TypeError, ValueError):
            temperature = None
        return state.state, temperature

    def _note_undelivered(self, entity_id, wanted, seen, fan=None) -> None:
        if wanted is None:
            # The next command must really go out. The one before the outage may
            # be equal to it, but says nothing about what the device shows now.
            self._history.pop(entity_id, None)
        previous = self._undelivered.get(entity_id)
        attempts = 1
        if previous is not None and previous.wanted == wanted:
            attempts, seen = previous.attempts + 1, previous.seen or seen
        delay = RESEND_SECONDS if attempts <= RESEND_FAST_ATTEMPTS else RESEND_SLOW_SECONDS
        self._undelivered[entity_id] = _Undelivered(
            wanted, seen, 0 if wanted is None else time.time() + delay, attempts, fan)

    def note_missed(self, entity_id) -> None:
        """Have the current decision sent again at the next opportunity."""
        self._undelivered.pop(entity_id, None)
        self._note_undelivered(entity_id, None, None)

    def forget_undelivered(self, entity_ids) -> None:
        for entity_id in entity_ids:
            self._undelivered.pop(entity_id, None)
            self._postponed.discard(entity_id)

    def _judge(self, entity_id, wanted, old, shown) -> tuple[bool, bool]:
        """Return (delivered, by_hand) for a usable device.

        By hand: it shows something that neither ``old``, the state before the
        command, nor the command itself explains.
        """
        tolerance = self._temp_tolerance(self._hass.states.get(entity_id))

        def same(a, b):
            return a is not None and b is not None and abs(a - b) <= tolerance

        mode, temperature = wanted
        delivered = shown[0] == mode and (temperature is None or same(shown[1], temperature))
        by_hand = not delivered and old is not None and (
            shown[0] not in (old[0], mode)
            or None not in (old[1], shown[1], temperature)
            and not same(shown[1], old[1]) and not same(shown[1], temperature))
        return delivered, by_hand

    def _changed_by_hand(self, entity_id, wanted, old) -> bool:
        """True when somebody changed the device while its command was unconfirmed.

        Only judged when the command did not change the mode: a device that
        switches mode may show its own remembered setpoint for a moment.
        """
        shown = self._shown(entity_id)
        return (shown is not None and old is not None and old[0] == wanted[0]
                and self._judge(entity_id, wanted, old, shown)[1])

    def awaiting_delivery(self, entity_id) -> bool:
        """True while a command was sent or missed and the device has not shown it."""
        return (entity_id in self._undelivered or entity_id in self._unconfirmed_devices
                or entity_id in self._postponed)

    def take_due_undelivered(self) -> set[str]:
        """Devices whose lost command must be sent again now.

        A record ends once the device shows the command, or shows something that
        neither the old state nor the command explains: then somebody changed it
        by hand, and that stands until the next event.
        """
        due = set()
        now = time.time()
        for entity_id, record in list(self._undelivered.items()):
            shown = self._shown(entity_id)
            if shown is None:
                continue
            if record.wanted is not None:
                delivered, by_hand = self._judge(entity_id, record.wanted, record.seen, shown)
                if delivered and record.fan is not None:
                    state = self._hass.states.get(entity_id)
                    delivered = state.attributes.get("fan_mode") == record.fan
                if delivered or by_hand:
                    del self._undelivered[entity_id]
                    if entity_id not in self._unconfirmed_devices:
                        self._control_issues.pop(entity_id, None)
                    continue
            if now >= record.due:
                due.add(entity_id)
        return due

    @property
    def control_issues(self) -> tuple[str, ...]:
        """Return current per-device validation and observed-state issues.

        An unavailable device with a waiting command is left out: it is switched
        off or out of reach, and gets the command when it returns.
        """
        return tuple(f"{entity_id}: {issue}" for entity_id, issue in sorted(self._control_issues.items())
                     if entity_id not in self._undelivered or self._shown(entity_id) is not None)

    @property
    def unconfirmed_devices(self) -> tuple[str, ...]:
        """Return devices awaiting observed-state confirmation."""
        return tuple(sorted(self._unconfirmed_devices))

    def clear_history(self, entity_ids=None) -> None:
        """Clear command history for all devices.

        This forces the controller to re-send all commands on the next apply,
        regardless of what was previously sent. Used when a state transition
        occurs (presence change, outdoor temp change, schedule activation)
        to override any manual user changes to devices.
        """
        _LOGGER.debug("Clearing controller command history for all devices")
        targets = set(entity_ids) if entity_ids is not None else set(self._history) | self._unconfirmed_devices
        for entity_id in targets:
            self._history.pop(entity_id, None)
            self._invalidate_observation(entity_id)

    def update_device_off_temperatures(
        self, device_off_temperatures: Dict[str, float]
    ) -> None:
        """Update per-device off temperature configuration.

        For thermostats that don't support HVAC off mode, this specifies
        a low temperature to set instead (e.g., 10°C).
        """
        self._device_off_temperatures = device_off_temperatures

    async def async_shutdown(self):
        """Permanently revoke dispatch authority and drain the retiring writer."""
        self._retired = True
        for entity in list(self._observation_generations):
            self._invalidate_observation(entity)
        tasks = list(self._verification_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        lock = self.__dict__.setdefault('_command_lock', asyncio.Lock())
        async with lock:
            self._history.clear()

    async def async_apply(self, device_decisions, *, preserve_history=(), deadline=None):
        """The sole serialized writer, including bounded reconciliation.

        With a ``deadline`` (epoch seconds) no device is started that could pass it;
        those devices wait in ``take_postponed`` for the next cycle.
        """
        lock = self.__dict__.setdefault('_command_lock', asyncio.Lock())
        async with lock:
            return await self._async_apply_locked(
                device_decisions, preserve_history=preserve_history, deadline=deadline)

    async def async_reconcile(self, decisions, *, all_members=()):
        """Refresh selected expectations through the same command owner/history."""
        lock = self.__dict__.setdefault('_command_lock', asyncio.Lock())
        async with lock:
            decisions = list(decisions)
            self.clear_history(d.entity_id for d in decisions)
            return await self._async_apply_locked(decisions, preserve_history=all_members)

    async def async_apply_events(self, take) -> list[str]:
        """Apply queued follower events; ``take`` is called once the lock is held.

        ``take()`` returns ``{entity_id: (decision, kind)}``. Kinds: ``reset``
        re-sends everything (a schedule event), ``source`` sends only what the
        device does not already show, ``apply`` sends only what differs from the
        last command. Returns the devices whose service call timed out.
        """
        lock = self.__dict__.setdefault('_command_lock', asyncio.Lock())
        async with lock:
            batch = take()
            if self._retired:
                return []
            self._timed_out_devices.clear()
            for entity_id, (decision, kind) in batch.items():
                state = self._hass.states.get(entity_id)
                if kind == "reset":
                    self.clear_history([entity_id])
                elif kind == "source" and self._shown(entity_id) is not None:
                    if self._already_applied(decision):
                        self._undelivered.pop(entity_id, None)  # nothing left to deliver
                        continue
                    self._force_refresh_devices.discard(entity_id)
                    self._history[entity_id] = _DeviceCommandState(
                        hvac_mode=decision.hvac_mode if state.state == decision.hvac_mode else None,
                        temperature=None,
                        fan=decision.target_fan,
                    )
                try:
                    await self._apply_device(decision)
                except Exception:  # logged and recorded by _apply_device
                    continue
            return list(self._timed_out_devices)

    def _already_applied(self, decision: DeviceDecision) -> bool:
        """Observed as wanted, and no different command may still be in flight."""
        entity_id = decision.entity_id
        if entity_id in self._force_refresh_devices or not self._observed_decision(decision):
            return False
        last = self._history.get(entity_id)
        return last is None or (
            last.hvac_mode == decision.hvac_mode
            and (decision.target_temp is None or last.temperature is not None
                 and abs(last.temperature - decision.target_temp) <= TEMPERATURE_EPSILON)
        )

    async def async_master_off(self, entities: Iterable[str]) -> list[str]:
        """Turn every listed device off through the single writer.

        Serialized with every other command on ``_command_lock``, honors
        per-device ``device_off_temperatures`` (frost-setpoint devices are set
        to their low temperature, never ``off``), and revokes any pending
        verification retry before sending so a stale retry cannot re-enable
        heat after master-off. Returns the entity ids whose service call
        timed out.
        """
        lock = self.__dict__.setdefault('_command_lock', asyncio.Lock())
        async with lock:
            if self._retired:
                return []
            self._timed_out_devices.clear()
            targets = {e for e in entities if isinstance(e, str)}
            # Revoke pending retries and drop history so a device manually
            # turned on since our last command is still forced off.
            for entity in targets:
                self._invalidate_observation(entity)
                self._history.pop(entity, None)
            for entity in targets:
                await self._apply_device(
                    DeviceDecision(entity, False, (), "off", None, None)
                )
            return list(self._timed_out_devices)

    async def _async_apply_locked(
        self,
        device_decisions: Iterable[DeviceDecision],
        *, preserve_history=(), deadline=None,
    ) -> list[str]:
        """Apply decisions to all devices.

        Returns list of device entity_ids that timed out during service calls.
        """
        if self._retired:
            return []
        self._timed_out_devices.clear()

        # Convert to list to allow multiple iterations
        decisions_list = list(device_decisions)

        # Collect current device IDs and clean up orphaned devices
        current_devices = {d.entity_id for d in decisions_list} | set(preserve_history)
        self._force_refresh_devices &= current_devices  # Set intersection
        self.forget_undelivered(set(self._undelivered) - current_devices)
        for entity_id in set(self._observation_generations) - current_devices:
            self._invalidate_observation(entity_id)
            self._control_issues.pop(entity_id, None)

        # Clean up history for devices no longer in configuration
        orphaned_devices = set(self._history.keys()) - current_devices - set(preserve_history)
        for device_id in orphaned_devices:
            del self._history[device_id]
            _LOGGER.debug("Cleaned up history for removed device: %s", device_id)

        self._devices_waiting = len(decisions_list) > 1
        try:
            for decision in decisions_list:
                if decision.hvac_mode is not None and not self._time_for_next(deadline):
                    self._postponed.add(decision.entity_id)
                    continue
                await self._apply_device(decision)
        finally:
            self._devices_waiting = False
        return list(self._timed_out_devices)

    def manually_changed(self, members):
        """True when a member's observed state differs from the last commanded one.

        Devices awaiting feedback verification are not treated as manual; devices
        without any command history are unknown (no authority), also not manual.
        """
        for entity in members:
            expected = self._history.get(entity)
            state = self._hass.states.get(entity)
            if entity in self._unconfirmed_devices or expected is None:
                continue
            if state is None or state.state != expected.hvac_mode:
                return True
            if expected.temperature is not None:
                try:
                    if abs(float(state.attributes.get("temperature")) - expected.temperature) > self._temp_tolerance(state):
                        return True
                except (TypeError, ValueError):
                    return True
        return False

    @staticmethod
    def _temp_tolerance(state):
        """Setpoint tolerance: half the device's own target_temp_step (rounding), never below epsilon."""
        attrs = getattr(state, "attributes", None) or {}
        for key in ("target_temp_step", "target_temperature_step"):
            try:
                step = float(attrs.get(key))
            except (TypeError, ValueError):
                continue
            if math.isfinite(step) and step > 0:
                return max(TEMPERATURE_EPSILON, step / 2 + 1e-9)
        return TEMPERATURE_EPSILON

    def _observed_off(self, entity_id):
        state = self._hass.states.get(entity_id)
        return state is not None and state.state == "off"

    def _observed_decision(self, d):
        state = self._hass.states.get(d.entity_id)
        try:
            return (state is not None and state.state == d.hvac_mode
                    and (d.target_temp is None
                         or abs(float(state.attributes.get("temperature")) - d.target_temp) <= self._temp_tolerance(state)))
        except (TypeError, ValueError):
            return False

    async def async_interlock_step(self, handover, now, timeout=120):
        lock = self.__dict__.setdefault('_command_lock', asyncio.Lock())
        async with lock:
            return await self._async_interlock_locked(handover, now, timeout)

    async def _async_interlock_locked(self, handover, now, timeout=120):
        """Advance a true-off-first handover by one non-blocking step.

        `handover` is a plain dict owned by the caller: {'decisions': [...],
        'phase': None|'off'|'on'|'done'|'failed', 'deadline': float}. It never
        sleeps: each call sends commands at most once per phase and then only
        compares observed states against deadlines, so the coordinator cycle is
        not blocked and a restart simply loses the in-memory record (the caller
        re-derives the situation from observed states). Returns the phase.
        """
        if self._retired:
            return "failed"
        self._timed_out_devices.clear()
        phase = handover.get("phase")
        decisions = list(handover["decisions"])
        active = [d for d in decisions if d.should_be_active]
        losers = [d for d in decisions if not d.should_be_active]
        if phase in ("done", "failed"):
            return phase
        if phase is None:
            if len(active) > 1:
                handover["phase"] = "failed"
                return "failed"
            for d in losers:
                state = self._hass.states.get(d.entity_id)
                if d.entity_id in self._device_off_temperatures or state is None or "off" not in state.attributes.get("hvac_modes", []):
                    self._record_control_issue(d.entity_id, "economic interlock requires confirmed true off")
                    handover["phase"] = "failed"
                    return "failed"
            for d in losers:
                if not self._observed_off(d.entity_id):
                    await self._apply_device(d)
            phase = handover["phase"] = "off"
            handover["deadline"] = now + timeout
        if phase == "off":
            if all(self._observed_off(d.entity_id) for d in losers):
                for d in active:
                    await self._apply_device(d)
                phase = handover["phase"] = "on"
                handover["deadline"] = now + timeout
            elif now > handover["deadline"]:
                for d in losers:
                    self._record_control_issue(d.entity_id, "economic interlock off not observed; winner blocked")
                handover["phase"] = "failed"
                return "failed"
            else:
                return "off"
        if phase == "on":
            if all(self._observed_decision(d) for d in active):
                handover["phase"] = "done"
                return "done"
            if now > handover["deadline"]:
                for d in active:
                    self._record_control_issue(d.entity_id, "economic winner not observed")
                handover["phase"] = "failed"
                return "failed"
        return handover["phase"]

    async def _send_climate_command(
        self,
        entity_id: str,
        service: str,
        data: dict,
        log_message: str,
    ) -> bool:
        """Send a climate service call with timeout handling.

        Args:
            entity_id: Climate entity ID for timeout tracking.
            service: Climate service name (e.g., "set_hvac_mode").
            data: Service call data dict.
            log_message: Human-readable description for logging.

        Returns:
            True if the command succeeded, False if it timed out.
        """
        if self._retired:
            return False
        _LOGGER.info("%s", log_message)
        try:
            await asyncio.wait_for(
                self._hass.services.async_call(
                    "climate", service, data, blocking=True,
                ),
                timeout=SERVICE_CALL_TIMEOUT,
            )
            return not self._retired
        except asyncio.TimeoutError:
            _LOGGER.error(
                "Timeout on %s for %s (timeout=%ds)",
                service,
                entity_id,
                SERVICE_CALL_TIMEOUT,
            )
            self._timed_out_devices.add(entity_id)
            return False

    async def _apply_device(self, decision: DeviceDecision) -> None:
        """Apply commands for a single climate device."""
        entity_id = decision.entity_id
        if self._retired:
            return
        self._postponed.discard(entity_id)
        # Revoke old retry BEFORE any command/settle await, even if cancelled.
        self._invalidate_observation(entity_id)
        hvac_mode = decision.hvac_mode
        target_temp = decision.target_temp
        target_fan = decision.target_fan

        if hvac_mode is None:
            _LOGGER.debug("No HVAC mode specified for %s; leaving device untouched", entity_id)
            self._history.pop(entity_id, None)
            self._invalidate_observation(entity_id)
            self._undelivered.pop(entity_id, None)
            return

        state = self._hass.states.get(entity_id)
        if not state:
            _LOGGER.debug("Skipping %s – entity not found in state machine", entity_id)
            self._note_undelivered(entity_id, None, None)
            return
        if state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            _LOGGER.debug("Skipping %s – entity state unavailable (%s)", entity_id, state.state)
            self._note_undelivered(entity_id, None, None)
            return
        seen = self._shown(entity_id)
        missed = self._undelivered.get(entity_id)
        if missed is not None and missed.wanted is None:
            del self._undelivered[entity_id]  # the device is back; this command replaces it

        # If device previously timed out, ignore history to force full refresh
        if entity_id in self._force_refresh_devices:
            _LOGGER.info(
                "Forcing full refresh for %s (previous timeout)", entity_id
            )
            previous_mode = None
            previous_temp = None
            previous_fan = None
        else:
            previous = self._history.get(entity_id)
            previous_mode = previous.hvac_mode if previous else None
            previous_temp = previous.temperature if previous else None
            previous_fan = previous.fan if previous else None

        hvac_mode = hvac_mode or "off"
        should_be_on = hvac_mode != "off"

        # Check if device uses off_temperature instead of HVAC off mode
        off_temperature = self._device_off_temperatures.get(entity_id)
        use_off_temperature = not should_be_on and off_temperature is not None

        # When using off_temperature, we set a low temp instead of changing HVAC mode
        if use_off_temperature:
            # Don't change HVAC mode - device stays in current mode (e.g., heat)
            # Just set the low temperature to effectively turn it off
            effective_hvac_mode = previous_mode if previous_mode and previous_mode != "off" else "heat"
            effective_temp = off_temperature
        else:
            effective_hvac_mode = hvac_mode
            effective_temp = target_temp

        supported_modes = state.attributes.get("hvac_modes")
        if supported_modes is not None and effective_hvac_mode not in supported_modes:
            self._record_control_issue(
                entity_id,
                f"does not support HVAC mode '{effective_hvac_mode}'",
            )
            return

        if effective_temp is not None:
            if not math.isfinite(effective_temp):
                self._record_control_issue(entity_id, "target temperature is not finite")
                return
            min_temp = state.attributes.get("min_temp")
            max_temp = state.attributes.get("max_temp")
            try:
                min_temp = float(min_temp) if min_temp is not None else None
                max_temp = float(max_temp) if max_temp is not None else None
            except (TypeError, ValueError):
                self._record_control_issue(
                    entity_id,
                    "has invalid advertised temperature limits",
                )
                return
            if (
                min_temp is not None and not math.isfinite(min_temp)
            ) or (
                max_temp is not None and not math.isfinite(max_temp)
            ):
                self._record_control_issue(
                    entity_id,
                    "has invalid advertised temperature limits",
                )
                return
            if min_temp is not None and effective_temp < min_temp:
                self._record_control_issue(
                    entity_id,
                    f"target {effective_temp:g}°C is below minimum {min_temp:g}°C",
                )
                return
            if max_temp is not None and effective_temp > max_temp:
                self._record_control_issue(
                    entity_id,
                    f"target {effective_temp:g}°C is above maximum {max_temp:g}°C",
                )
                return

        self._control_issues.pop(entity_id, None)
        wanted = (effective_hvac_mode, effective_temp)
        record = self._undelivered.get(entity_id)
        if record is not None and record.wanted != wanted:
            del self._undelivered[entity_id]

        # Sending again: a mode that the device already shows is not repeated, so a
        # mode call that never answers cannot keep the temperature from being sent.
        state_changed = previous_mode != effective_hvac_mode and not (
            entity_id in self._force_refresh_devices
            and effective_hvac_mode != "off" and seen[0] == effective_hvac_mode)
        temp_changed = (
            effective_temp is not None
            and (previous_temp is None or abs(previous_temp - effective_temp) > TEMPERATURE_EPSILON)
        )
        # Fan changes only matter when device is actually on (not using off_temperature)
        fan_changed = (
            should_be_on
            and not use_off_temperature
            and target_fan is not None
            and previous_fan != target_fan
        )

        if not state_changed and not temp_changed and not fan_changed:
            _LOGGER.debug("No changes required for %s", entity_id)
            return

        # Track which operations succeeded for history updates
        hvac_mode_succeeded = not state_changed
        temp_succeeded = not temp_changed
        fan_succeeded = not fan_changed

        known_silent = entity_id in self._force_refresh_devices

        def give_up(timeouts: int) -> bool:
            """True when other devices should no longer wait for this one.

            Every unanswered call takes its full timeout. One newly silent device
            may take two of them; a device that was silent before, or a second one
            in the same cycle, only one. The resend handles one device at a time
            and always makes every call.
            """
            return self._devices_waiting and timeouts > 0 and (
                timeouts > 1 or known_silent or self._timed_out_devices != {entity_id})

        try:
            # --- HVAC mode ---
            if state_changed:
                if should_be_on:
                    log_msg = f"Setting {entity_id} HVAC mode to {hvac_mode}"
                elif use_off_temperature:
                    log_msg = f"Setting {entity_id} to {effective_hvac_mode} mode for off-temperature control"
                else:
                    log_msg = f"Turning {entity_id} OFF"

                hvac_mode_succeeded = await self._send_climate_command(
                    entity_id,
                    "set_hvac_mode",
                    {"entity_id": entity_id, "hvac_mode": effective_hvac_mode},
                    log_msg,
                )
                if hvac_mode_succeeded:
                    await asyncio.sleep(self._settle_seconds)

            # --- Temperature ---
            if (temp_changed and (should_be_on or use_off_temperature)
                    and not give_up(int(not hvac_mode_succeeded))):
                if use_off_temperature:
                    log_msg = (
                        f"Setting {entity_id} off-temperature to {off_temperature:.1f}°C"
                        f" (device doesn't support off mode)"
                    )
                else:
                    log_msg = f"Setting {entity_id} temperature to {target_temp:.2f}°C"

                temp_succeeded = await self._send_climate_command(
                    entity_id,
                    "set_temperature",
                    {"entity_id": entity_id, "temperature": effective_temp},
                    log_msg,
                )

            # --- Fan mode ---
            fan_skipped = fan_changed and give_up((not hvac_mode_succeeded) + (not temp_succeeded))
            if fan_changed and not fan_skipped:
                fan_modes = state.attributes.get("fan_modes", [])
                if fan_modes and target_fan in fan_modes:
                    fan_succeeded = await self._send_climate_command(
                        entity_id,
                        "set_fan_mode",
                        {"entity_id": entity_id, "fan_mode": target_fan},
                        f"Setting {entity_id} fan mode to {target_fan}",
                    )
                elif fan_modes:
                    fan_succeeded = False
                    self._record_control_issue(
                        entity_id,
                        f"does not support fan mode '{target_fan}'",
                    )
                else:
                    # No fan capability at all: the fan step is not applicable. HVAC mode and
                    # temperature (already sent above) stay valid and the device is still
                    # observed/confirmed; this is capability information, not a failed command.
                    fan_succeeded = True
                    _LOGGER.debug(
                        "%s does not advertise fan mode support; fan step not applicable",
                        entity_id,
                    )

            # --- Final settle after HVAC mode change ---
            if state_changed and hvac_mode_succeeded:
                await asyncio.sleep(self._final_settle)

            # Update command history and force refresh status
            # For off_temperature mode, track the effective values to detect changes correctly
            history_hvac_mode = effective_hvac_mode if hvac_mode_succeeded else previous_mode
            history_temp = effective_temp if temp_succeeded else previous_temp
            history_fan = target_fan if fan_succeeded else previous_fan
            # For off_temperature, device is technically "on" (in heat mode) so don't clear temp/fan
            device_active_for_history = should_be_on or use_off_temperature

            self._update_device_history(
                entity_id,
                history_hvac_mode,
                history_temp,
                history_fan,
                device_active_for_history,
            )
            self._update_force_refresh_status(
                entity_id,
                hvac_mode_succeeded,
                temp_succeeded,
                fan_succeeded,
            )
            if (entity_id in self._undelivered or entity_id in self._timed_out_devices
                    or not (hvac_mode_succeeded and temp_succeeded)):
                # Kept until the device really shows the command.
                fan = target_fan if fan_skipped and target_fan in (
                    state.attributes.get("fan_modes") or ()) else None
                self._note_undelivered(entity_id, wanted, seen, fan)
            if entity_id in self._timed_out_devices:
                self._control_issues[entity_id] = "service call timed out; sending again later"
            if hvac_mode_succeeded and temp_succeeded and fan_succeeded:
                self._schedule_observed_state_check(
                    entity_id,
                    effective_hvac_mode,
                    effective_temp,
                    target_fan if fan_changed else None,
                    retry_allowed=self._immediate_retry,
                    before=seen,
                )

        except (ServiceNotFound, HomeAssistantError) as err:
            _LOGGER.error(
                "Home Assistant error controlling %s: %s",
                entity_id,
                err,
                exc_info=True,
            )
            self._force_refresh_devices.add(entity_id)
            self._note_undelivered(entity_id, wanted, seen)
            self._record_control_issue(entity_id, f"service call failed: {err}")
        except Exception as err:  # Unexpected errors
            _LOGGER.exception("Unexpected error controlling %s", entity_id)
            self._force_refresh_devices.add(entity_id)
            self._note_undelivered(entity_id, wanted, seen)
            self._record_control_issue(entity_id, f"unexpected control error: {err}")
            raise

    def clear_resolved_observation_issues(self) -> None:
        """Drop stale 'not observed' issues once the device reflects the last command.

        Slow devices (e.g. eBUS bridges) can converge after the verification
        window; the warning must not stay sticky after the setpoint matches.
        """
        for entity_id, issue in list(self._control_issues.items()):
            if not issue.startswith("command was not observed"):
                continue
            if entity_id in self._unconfirmed_devices:
                continue
            expected = self._history.get(entity_id)
            state = self._hass.states.get(entity_id)
            if expected is None or state is None or state.state != expected.hvac_mode:
                continue
            if expected.temperature is not None:
                try:
                    if abs(float(state.attributes.get("temperature")) - expected.temperature) > self._temp_tolerance(state):
                        continue
                except (TypeError, ValueError):
                    continue
            if expected.fan is not None and state.attributes.get("fan_modes") and state.attributes.get("fan_mode") != expected.fan:
                continue
            self._control_issues.pop(entity_id, None)
            self._force_refresh_devices.discard(entity_id)
            _LOGGER.info("Climate command for %s observed late; clearing issue", entity_id)

    def _record_control_issue(self, entity_id: str, issue: str) -> None:
        """Store a user-visible control issue without issuing a bad command."""
        _LOGGER.warning("Skipping climate command for %s: %s", entity_id, issue)
        self._control_issues[entity_id] = issue
        self._invalidate_observation(entity_id)

    def _invalidate_observation(self, entity_id: str) -> None:
        """Invalidate pending observed-state checks for an obsolete command."""
        self._observation_generations[entity_id] = (
            self._observation_generations.get(entity_id, 0) + 1
        )
        self._unconfirmed_devices.discard(entity_id)

    def _notify_status_changed(self) -> None:
        """Request a coordinator refresh after asynchronous verification."""
        if self._status_changed_callback is not None:
            callback_result = self._status_changed_callback()
            if inspect.isawaitable(callback_result):
                self._hass.async_create_task(callback_result)

    def _schedule_observed_state_check(
        self,
        entity_id: str,
        hvac_mode: str,
        temperature: Optional[float],
        fan_mode: Optional[str],
        *,
        retry_allowed: bool = True,
        before: Optional[tuple] = None,
    ) -> None:
        """Schedule non-blocking feedback verification for a successful command."""
        if self._retired or not hasattr(self._hass, "async_create_task"):
            return
        generation = self._observation_generations.get(entity_id, 0) + 1
        self._observation_generations[entity_id] = generation
        self._unconfirmed_devices.add(entity_id)
        task = self._hass.async_create_task(
            self._async_verify_observed_state(
                entity_id,
                hvac_mode,
                temperature,
                fan_mode,
                retry_allowed=retry_allowed,
                generation=generation,
                before=before,
            )
        )

        if isinstance(task, asyncio.Task):
            self._verification_tasks.add(task)
            task.add_done_callback(self._verification_tasks.discard)

    async def _async_verify_observed_state(
        self,
        entity_id: str,
        hvac_mode: str,
        temperature: Optional[float],
        fan_mode: Optional[str],
        *,
        retry_allowed: bool,
        generation: int,
        before: Optional[tuple] = None,
    ) -> None:
        """Check asynchronously that a device reflected its requested state once."""
        polls = 1 if entity_id in self.fast_confirm else SLOW_DEVICE_POLLS
        for remaining in range(polls - 1, -1, -1):
            await asyncio.sleep(VERIFY_INTERVAL)
            lock = self.__dict__.setdefault('_command_lock', asyncio.Lock())
            async with lock:
                if self._retired or self._observation_generations.get(entity_id) != generation:
                    return
                if self._changed_by_hand(entity_id, (hvac_mode, temperature), before):
                    # A manual change stands until the next event or restart.
                    _LOGGER.info("%s was changed by hand; not sending the command again", entity_id)
                    self._unconfirmed_devices.discard(entity_id)
                    self._undelivered.pop(entity_id, None)
                    self._control_issues.pop(entity_id, None)
                    self._notify_status_changed()
                    return
                if remaining and not self._observed_decision(
                    DeviceDecision(entity_id, True, (), hvac_mode, temperature, None)
                ):
                    continue  # slow device: look again; other devices are not held up
                await self._async_verify_locked(entity_id, hvac_mode, temperature, fan_mode,
                                                retry_allowed=retry_allowed, generation=generation,
                                                before=before)
                return

    async def _async_verify_locked(self, entity_id, hvac_mode, temperature, fan_mode, *, retry_allowed, generation,
                                   before=None):
        if self._retired or self._observation_generations.get(entity_id) != generation:
            return
        # What the device showed before the command, so that a change by hand between
        # now and the resend is recognised. After a mode change that is ambiguous.
        old = before if before is not None and before[0] == hvac_mode else self._shown(entity_id)
        state = self._hass.states.get(entity_id)
        observed_temperature = state.attributes.get("temperature") if state else None
        observed_fan_mode = state.attributes.get("fan_mode") if state else None
        fan_modes = state.attributes.get("fan_modes", []) if state else []
        fan_applicable = bool(fan_modes)
        try:
            temperature_confirmed = (
                temperature is None
                or observed_temperature is not None
                and math.isfinite(float(observed_temperature))
                and abs(float(observed_temperature) - temperature) <= self._temp_tolerance(state)
            )
        except (TypeError, ValueError):
            temperature_confirmed = False
        confirmed = (
            state is not None
            and state.state == hvac_mode
            and temperature_confirmed
            and (fan_mode is None or not fan_applicable or observed_fan_mode == fan_mode)
        )
        if confirmed:
            self._unconfirmed_devices.discard(entity_id)
            self._control_issues.pop(entity_id, None)
            self._notify_status_changed()
            return

        self._unconfirmed_devices.discard(entity_id)
        self._force_refresh_devices.add(entity_id)
        if not retry_allowed:
            self._control_issues[entity_id] = (
                "command was not observed after retry" if self._immediate_retry
                else "command was not observed; sending again later")
            self._note_undelivered(entity_id, (hvac_mode, temperature), old)
            _LOGGER.warning("Climate command for %s was not observed after retry", entity_id)
            self._notify_status_changed()
            return

        self._control_issues[entity_id] = "command was not observed in time; retrying once"
        _LOGGER.warning("Climate command for %s was not observed; retrying once", entity_id)
        try:
            mode_succeeded = await self._send_climate_command(
                entity_id,
                "set_hvac_mode",
                {"entity_id": entity_id, "hvac_mode": hvac_mode},
                f"Retrying {entity_id} HVAC mode to {hvac_mode}",
            )
            if self._observation_generations.get(entity_id) != generation:
                return
            temp_succeeded = True
            if temperature is not None:
                temp_succeeded = await self._send_climate_command(
                    entity_id,
                    "set_temperature",
                    {"entity_id": entity_id, "temperature": temperature},
                    f"Retrying {entity_id} temperature to {temperature:.2f}°C",
                )
            if self._observation_generations.get(entity_id) != generation:
                return
            fan_succeeded = True
            if fan_mode is not None and fan_applicable:
                fan_succeeded = await self._send_climate_command(
                    entity_id,
                    "set_fan_mode",
                    {"entity_id": entity_id, "fan_mode": fan_mode},
                    f"Retrying {entity_id} fan mode to {fan_mode}",
                )
        except (ServiceNotFound, HomeAssistantError) as err:
            _LOGGER.warning("Climate retry for %s failed: %s", entity_id, err)
            self._control_issues[entity_id] = f"retry service call failed: {err}"
            self._note_undelivered(entity_id, (hvac_mode, temperature), old)
            self._notify_status_changed()
            return
        if self._observation_generations.get(entity_id) != generation:
            return
        if mode_succeeded and temp_succeeded and fan_succeeded:
            self._schedule_observed_state_check(
                entity_id,
                hvac_mode,
                temperature,
                fan_mode,
                retry_allowed=False,
                before=before,
            )
        else:
            self._control_issues[entity_id] = "retry service call failed"
            self._note_undelivered(entity_id, (hvac_mode, temperature), old)
        self._notify_status_changed()

    def _update_device_history(
        self,
        entity_id: str,
        hvac_mode: Optional[str],
        temperature: Optional[float],
        fan: Optional[str],
        should_be_on: bool,
    ) -> None:
        """Update command history for a device.

        Args:
            entity_id: Climate entity ID
            hvac_mode: HVAC mode that was set (or None if failed)
            temperature: Temperature that was set (or None if failed/not applicable)
            fan: Fan mode that was set (or None if failed/not applicable)
            should_be_on: Whether device should be in an active state
        """
        # When off, always store None for temp/fan to ensure they're set on next turn-on
        if not should_be_on:
            temperature = None
            fan = None

        self._history[entity_id] = _DeviceCommandState(
            hvac_mode=hvac_mode,
            temperature=temperature,
            fan=fan,
        )

    def _update_force_refresh_status(
        self,
        entity_id: str,
        hvac_mode_succeeded: bool,
        temp_succeeded: bool,
        fan_succeeded: bool,
    ) -> None:
        """Update force refresh status based on operation results.

        Devices that experience command failures are marked for force refresh
        on the next cycle to ensure state synchronization.

        Args:
            entity_id: Climate entity ID
            hvac_mode_succeeded: Whether HVAC mode command succeeded
            temp_succeeded: Whether temperature command succeeded
            fan_succeeded: Whether fan mode command succeeded
        """
        operation_failed = not (hvac_mode_succeeded and temp_succeeded and fan_succeeded)

        if operation_failed:
            self._force_refresh_devices.add(entity_id)
            _LOGGER.debug(
                "Marked %s for force refresh (hvac=%s, temp=%s, fan=%s)",
                entity_id,
                hvac_mode_succeeded,
                temp_succeeded,
                fan_succeeded,
            )
        elif entity_id in self._force_refresh_devices:
            # All operations succeeded - clear force refresh flag
            self._force_refresh_devices.discard(entity_id)
            _LOGGER.debug(
                "Cleared force refresh flag for %s (all operations succeeded)",
                entity_id,
            )
