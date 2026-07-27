"""Service orchestration for climate device control."""
from __future__ import annotations

import asyncio
import inspect
import logging
import math
from dataclasses import dataclass
from typing import Awaitable, Callable, Dict, Iterable, Optional

__all__ = ["ClimateController"]

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceNotFound

from .const import SERVICE_CALL_TIMEOUT, TEMPERATURE_EPSILON
from .models import DeviceDecision

_LOGGER = logging.getLogger(__name__)


@dataclass
class _DeviceCommandState:
    """Track the last command sent to a device."""

    hvac_mode: Optional[str]
    temperature: Optional[float]
    fan: Optional[str]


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
    ) -> None:
        self._hass = hass
        self._settle_seconds = settle_seconds
        self._final_settle = final_settle
        self._device_off_temperatures = device_off_temperatures or {}
        self._history: Dict[str, _DeviceCommandState] = {}
        self._timed_out_devices: set[str] = set()  # Use set to prevent duplicates
        self._force_refresh_devices: set[str] = set()  # Devices that need history ignored
        self._control_issues: dict[str, str] = {}
        self._unconfirmed_devices: set[str] = set()
        self._observation_generations: dict[str, int] = {}
        self._status_changed_callback = status_changed_callback

    @property
    def control_issues(self) -> tuple[str, ...]:
        """Return current per-device validation and observed-state issues."""
        return tuple(f"{entity_id}: {issue}" for entity_id, issue in sorted(self._control_issues.items()))

    @property
    def unconfirmed_devices(self) -> tuple[str, ...]:
        """Return devices awaiting observed-state confirmation."""
        return tuple(sorted(self._unconfirmed_devices))

    def clear_history(self) -> None:
        """Clear command history for all devices.

        This forces the controller to re-send all commands on the next apply,
        regardless of what was previously sent. Used when a state transition
        occurs (presence change, outdoor temp change, schedule activation)
        to override any manual user changes to devices.
        """
        _LOGGER.debug("Clearing controller command history for all devices")
        self._history.clear()
        for entity_id in self._unconfirmed_devices.copy():
            self._invalidate_observation(entity_id)

    def update_device_off_temperatures(
        self, device_off_temperatures: Dict[str, float]
    ) -> None:
        """Update per-device off temperature configuration.

        For thermostats that don't support HVAC off mode, this specifies
        a low temperature to set instead (e.g., 10°C).
        """
        self._device_off_temperatures = device_off_temperatures

    async def async_apply(
        self,
        device_decisions: Iterable[DeviceDecision],
    ) -> list[str]:
        """Apply decisions to all devices.

        Returns list of device entity_ids that timed out during service calls.
        """
        self._timed_out_devices.clear()

        # Convert to list to allow multiple iterations
        decisions_list = list(device_decisions)

        # Collect current device IDs and clean up orphaned devices
        current_devices = {d.entity_id for d in decisions_list}
        self._force_refresh_devices &= current_devices  # Set intersection
        for entity_id in set(self._observation_generations) - current_devices:
            self._invalidate_observation(entity_id)
            self._control_issues.pop(entity_id, None)

        # Clean up history for devices no longer in configuration
        orphaned_devices = set(self._history.keys()) - current_devices
        for device_id in orphaned_devices:
            del self._history[device_id]
            _LOGGER.debug("Cleaned up history for removed device: %s", device_id)

        for decision in decisions_list:
            await self._apply_device(decision)
        return list(self._timed_out_devices)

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
        _LOGGER.info("%s", log_message)
        try:
            await asyncio.wait_for(
                self._hass.services.async_call(
                    "climate", service, data, blocking=True,
                ),
                timeout=SERVICE_CALL_TIMEOUT,
            )
            return True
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
        hvac_mode = decision.hvac_mode
        target_temp = decision.target_temp
        target_fan = decision.target_fan

        if hvac_mode is None:
            _LOGGER.debug("No HVAC mode specified for %s; leaving device untouched", entity_id)
            self._history.pop(entity_id, None)
            return

        state = self._hass.states.get(entity_id)
        if not state:
            _LOGGER.debug("Skipping %s – entity not found in state machine", entity_id)
            return
        if state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            _LOGGER.debug("Skipping %s – entity state unavailable (%s)", entity_id, state.state)
            return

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

        state_changed = previous_mode != effective_hvac_mode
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
            if temp_changed and (should_be_on or use_off_temperature):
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
            if fan_changed:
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
                    fan_succeeded = False
                    self._record_control_issue(
                        entity_id,
                        "does not advertise fan mode support",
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
            if hvac_mode_succeeded and temp_succeeded and fan_succeeded:
                self._schedule_observed_state_check(
                    entity_id,
                    effective_hvac_mode,
                    effective_temp,
                    target_fan if fan_changed else None,
                )

        except (ServiceNotFound, HomeAssistantError) as err:
            _LOGGER.error(
                "Home Assistant error controlling %s: %s",
                entity_id,
                err,
                exc_info=True,
            )
            self._force_refresh_devices.add(entity_id)
            self._record_control_issue(entity_id, f"service call failed: {err}")
        except Exception as err:  # Unexpected errors
            _LOGGER.exception("Unexpected error controlling %s", entity_id)
            self._force_refresh_devices.add(entity_id)
            self._record_control_issue(entity_id, f"unexpected control error: {err}")
            raise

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
    ) -> None:
        """Schedule non-blocking feedback verification for a successful command."""
        if not hasattr(self._hass, "async_create_task"):
            return
        generation = self._observation_generations.get(entity_id, 0) + 1
        self._observation_generations[entity_id] = generation
        self._unconfirmed_devices.add(entity_id)
        self._hass.async_create_task(
            self._async_verify_observed_state(
                entity_id,
                hvac_mode,
                temperature,
                fan_mode,
                retry_allowed=retry_allowed,
                generation=generation,
            )
        )

    async def _async_verify_observed_state(
        self,
        entity_id: str,
        hvac_mode: str,
        temperature: Optional[float],
        fan_mode: Optional[str],
        *,
        retry_allowed: bool,
        generation: int,
    ) -> None:
        """Check asynchronously that a device reflected its requested state once."""
        await asyncio.sleep(10)
        if self._observation_generations.get(entity_id) != generation:
            return
        state = self._hass.states.get(entity_id)
        observed_temperature = state.attributes.get("temperature") if state else None
        observed_fan_mode = state.attributes.get("fan_mode") if state else None
        try:
            temperature_confirmed = (
                temperature is None
                or observed_temperature is not None
                and math.isfinite(float(observed_temperature))
                and abs(float(observed_temperature) - temperature) <= TEMPERATURE_EPSILON
            )
        except (TypeError, ValueError):
            temperature_confirmed = False
        confirmed = (
            state is not None
            and state.state == hvac_mode
            and temperature_confirmed
            and (fan_mode is None or observed_fan_mode == fan_mode)
        )
        if confirmed:
            self._unconfirmed_devices.discard(entity_id)
            self._control_issues.pop(entity_id, None)
            self._notify_status_changed()
            return

        self._unconfirmed_devices.discard(entity_id)
        self._force_refresh_devices.add(entity_id)
        if not retry_allowed:
            self._control_issues[entity_id] = "command was not observed after retry"
            _LOGGER.warning("Climate command for %s was not observed after retry", entity_id)
            self._notify_status_changed()
            return

        self._control_issues[entity_id] = "command was not observed after 10 seconds; retrying once"
        _LOGGER.warning("Climate command for %s was not observed; retrying once", entity_id)
        try:
            mode_succeeded = await self._send_climate_command(
                entity_id,
                "set_hvac_mode",
                {"entity_id": entity_id, "hvac_mode": hvac_mode},
                f"Retrying {entity_id} HVAC mode to {hvac_mode}",
            )
            temp_succeeded = True
            if temperature is not None:
                temp_succeeded = await self._send_climate_command(
                    entity_id,
                    "set_temperature",
                    {"entity_id": entity_id, "temperature": temperature},
                    f"Retrying {entity_id} temperature to {temperature:.2f}°C",
                )
            fan_succeeded = True
            if fan_mode is not None:
                fan_succeeded = await self._send_climate_command(
                    entity_id,
                    "set_fan_mode",
                    {"entity_id": entity_id, "fan_mode": fan_mode},
                    f"Retrying {entity_id} fan mode to {fan_mode}",
                )
        except (ServiceNotFound, HomeAssistantError) as err:
            _LOGGER.warning("Climate retry for %s failed: %s", entity_id, err)
            self._control_issues[entity_id] = f"retry service call failed: {err}"
            self._notify_status_changed()
            return
        if mode_succeeded and temp_succeeded and fan_succeeded:
            self._schedule_observed_state_check(
                entity_id,
                hvac_mode,
                temperature,
                fan_mode,
                retry_allowed=False,
            )
        else:
            self._control_issues[entity_id] = "retry service call failed"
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
