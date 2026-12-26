"""Config flow for Heating Control integration."""
from __future__ import annotations

import logging
from typing import Any
import uuid

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.data_entry_flow import FlowResult

from .economics_flow import EconomicsFlowMixin

from .const import (
    AWAY_HVAC_MODE_OPTIONS,
    CONF_AUTO_HEATING_ENABLED,
    CONF_CLIMATE_DEVICES,
    CONF_DEVICE_OFF_TEMPERATURES,
    CONF_DEVICE_TRACKERS,
    CONF_OUTDOOR_TEMP_COOL_THRESHOLD,
    CONF_OUTDOOR_TEMP_SENSOR,
    CONF_OUTDOOR_TEMP_VERY_COLD_THRESHOLD,
    CONF_OUTDOOR_TEMP_THRESHOLD,
    CONF_SCHEDULE_AWAY_HVAC_MODE,
    CONF_SCHEDULE_AWAY_TEMPERATURE,
    CONF_SCHEDULE_DEVICE_TRACKERS,
    CONF_SCHEDULE_DEVICES,
    CONF_SCHEDULE_ENABLED,
    CONF_SCHEDULE_END,
    CONF_SCHEDULE_FAN_MODE,
    CONF_SCHEDULE_HVAC_MODE,
    CONF_SCHEDULE_ID,
    CONF_SCHEDULE_NAME,
    CONF_SCHEDULE_ONLY_WHEN_HOME,
    CONF_SCHEDULE_START,
    CONF_SCHEDULE_TEMP_CONDITION,
    CONF_SCHEDULE_TEMPERATURE,
    CONF_SCHEDULES,
    DEFAULT_OFF_TEMPERATURE,
    DEFAULT_OUTDOOR_TEMP_COOL_THRESHOLD,
    DEFAULT_OUTDOOR_TEMP_VERY_COLD_THRESHOLD,
    DEFAULT_OUTDOOR_TEMP_THRESHOLD,
    DEFAULT_SCHEDULE_FAN_MODE,
    DEFAULT_SCHEDULE_HVAC_MODE,
    DEFAULT_SCHEDULE_START,
    DEFAULT_SCHEDULE_TEMPERATURE,
    DOMAIN,
    HVAC_MODE_OPTIONS,
    TEMP_CONDITION_COLD,
    TEMP_CONDITION_MILD,
    TEMP_CONDITION_ALWAYS,
    TEMP_CONDITION_OPTIONS,
    TEMP_CONDITION_WARM,
    TEMPERATURE_MAX,
    TEMPERATURE_MIN,
    TEMPERATURE_STEP,
)

_LOGGER = logging.getLogger(__name__)


def _extract_trackers(config: dict[str, Any] | None) -> list[str]:
    """Return configured device trackers."""
    if not config:
        return []

    trackers = config.get(CONF_DEVICE_TRACKERS, [])
    return list(trackers)


def _resolve_outdoor_temp_defaults(config: dict[str, Any] | None) -> tuple[float, float, float]:
    """Return default threshold values with backwards-compatible fallbacks."""
    config = config or {}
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


def _validate_outdoor_temp_thresholds(user_input: dict[str, Any]) -> str | None:
    """Validate outdoor temperature thresholds ordering."""
    very_cold_threshold, cold_threshold, cool_threshold = _resolve_outdoor_temp_defaults(
        user_input
    )
    if not very_cold_threshold < cold_threshold < cool_threshold:
        return "invalid_outdoor_temp_thresholds"
    return None


def _is_duplicate_schedule_name(
    name: str,
    schedules: list[dict[str, Any]],
    exclude_index: int | None = None,
) -> bool:
    """Check if a schedule name already exists (case-insensitive).

    Args:
        name: The schedule name to check.
        schedules: List of existing schedules.
        exclude_index: Index to exclude from check (for edit operations).

    Returns:
        True if the name is a duplicate, False otherwise.
    """
    name_lower = name.casefold()
    for i, schedule in enumerate(schedules):
        if exclude_index is not None and i == exclude_index:
            continue
        existing_name = schedule.get(CONF_SCHEDULE_NAME, "")
        if existing_name.casefold() == name_lower:
            return True
    return False


def _build_schedule_config(
    user_input: dict[str, Any],
    schedule_devices: list[str],
    existing_id: str | None = None,
) -> dict[str, Any]:
    """Build a schedule configuration dictionary from user input.

    Args:
        user_input: Form data from config flow.
        schedule_devices: List of selected climate device entity IDs.
        existing_id: Existing schedule ID to preserve (for edits), or None for new.

    Returns:
        Schedule configuration dictionary.
    """
    schedule_name = user_input.get(CONF_SCHEDULE_NAME, "").strip()
    return {
        CONF_SCHEDULE_ID: existing_id or str(uuid.uuid4()),
        CONF_SCHEDULE_NAME: schedule_name,
        CONF_SCHEDULE_ENABLED: user_input.get(CONF_SCHEDULE_ENABLED, True),
        CONF_SCHEDULE_START: user_input.get(CONF_SCHEDULE_START, DEFAULT_SCHEDULE_START),
        CONF_SCHEDULE_HVAC_MODE: user_input.get(
            CONF_SCHEDULE_HVAC_MODE, DEFAULT_SCHEDULE_HVAC_MODE
        ),
        CONF_SCHEDULE_ONLY_WHEN_HOME: user_input.get(CONF_SCHEDULE_ONLY_WHEN_HOME, True),
        CONF_SCHEDULE_DEVICE_TRACKERS: list(user_input.get(CONF_SCHEDULE_DEVICE_TRACKERS, [])),
        CONF_SCHEDULE_DEVICES: schedule_devices,
        CONF_SCHEDULE_TEMPERATURE: user_input.get(CONF_SCHEDULE_TEMPERATURE, DEFAULT_SCHEDULE_TEMPERATURE),
        CONF_SCHEDULE_FAN_MODE: user_input.get(CONF_SCHEDULE_FAN_MODE, DEFAULT_SCHEDULE_FAN_MODE),
        CONF_SCHEDULE_TEMP_CONDITION: user_input.get(CONF_SCHEDULE_TEMP_CONDITION, TEMP_CONDITION_ALWAYS),
    }


def _apply_away_settings(
    schedule_config: dict[str, Any],
    user_input: dict[str, Any],
    preserve_existing: bool = False,
) -> str | None:
    """Apply away mode settings to a schedule config.

    Args:
        schedule_config: Schedule config dict to modify in place.
        user_input: Form data from config flow.
        preserve_existing: If True, remove away settings when not specified.

    Returns:
        Error key if validation fails, None otherwise.
    """
    away_mode = user_input.get(CONF_SCHEDULE_AWAY_HVAC_MODE, "inherit")
    away_temp = user_input.get(CONF_SCHEDULE_AWAY_TEMPERATURE)

    # Validate away settings
    if away_temp is not None and (not away_mode or away_mode == "inherit"):
        return "away_temp_without_mode"

    if away_mode and away_mode != "inherit":
        schedule_config[CONF_SCHEDULE_AWAY_HVAC_MODE] = away_mode
        if away_temp is not None:
            schedule_config[CONF_SCHEDULE_AWAY_TEMPERATURE] = away_temp
    elif preserve_existing:
        schedule_config.pop(CONF_SCHEDULE_AWAY_HVAC_MODE, None)
        schedule_config.pop(CONF_SCHEDULE_AWAY_TEMPERATURE, None)

    return None


def _detect_schedule_overlaps(schedules: list[dict[str, Any]]) -> list[str]:
    """Detect overlapping schedules for the same devices.

    Returns a list of warning messages about overlapping schedules.
    """
    warnings = []
    for i, schedule_a in enumerate(schedules):
        devices_a = set(schedule_a.get(CONF_SCHEDULE_DEVICES, []))
        start_a = schedule_a.get(CONF_SCHEDULE_START, "00:00")
        name_a = schedule_a.get(CONF_SCHEDULE_NAME, f"Schedule {i+1}")

        for j, schedule_b in enumerate(schedules[i+1:], start=i+1):
            devices_b = set(schedule_b.get(CONF_SCHEDULE_DEVICES, []))
            common_devices = devices_a & devices_b

            if common_devices:
                start_b = schedule_b.get(CONF_SCHEDULE_START, "00:00")
                name_b = schedule_b.get(CONF_SCHEDULE_NAME, f"Schedule {j+1}")
                # Check if they have the same start time (definite conflict)
                if start_a == start_b:
                    device_list = ", ".join(d.replace("climate.", "") for d in common_devices)
                    warnings.append(
                        f"⚠️ '{name_a}' and '{name_b}' start at the same time ({start_a}) "
                        f"for: {device_list}"
                    )
    return warnings


class HeatingControlConfigFlow(EconomicsFlowMixin, config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Heating Control."""

    VERSION = 2
    MINOR_VERSION = 4

    def __init__(self):
        """Initialize the config flow state containers."""
        # In-progress schedules gathered before creating the entry
        self._pending_schedules: list[dict[str, Any]] = []
        # Global integration settings from the initial step
        self._global_settings: dict[str, Any] = {}
        # Climate devices chosen for Heating Control management
        self._selected_climate_entities: list[str] = []

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the initial step - global settings."""
        errors: dict[str, str] = {}

        if user_input is not None:
            threshold_error = _validate_outdoor_temp_thresholds(user_input)
            if threshold_error:
                errors["base"] = threshold_error
            else:
                self._global_settings = {
                    **user_input,
                    CONF_DEVICE_TRACKERS: list(user_input.get(CONF_DEVICE_TRACKERS, [])),
                }
                return await self.async_step_select_devices()

        form_defaults = user_input or self._global_settings
        default_trackers = _extract_trackers(form_defaults)
        very_cold_threshold, cold_threshold, cool_threshold = _resolve_outdoor_temp_defaults(
            form_defaults
        )
        current_sensor = form_defaults.get(CONF_OUTDOOR_TEMP_SENSOR)

        data_schema = vol.Schema(
            {
                vol.Optional(
                    CONF_DEVICE_TRACKERS,
                    default=default_trackers,
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="device_tracker", multiple=True)
                ),
                vol.Required(
                    CONF_AUTO_HEATING_ENABLED,
                    default=form_defaults.get(CONF_AUTO_HEATING_ENABLED, True),
                ): selector.BooleanSelector(),
                vol.Optional(
                    CONF_OUTDOOR_TEMP_SENSOR,
                    default=current_sensor,
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor", multiple=False)
                ) if current_sensor else selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor", multiple=False)
                ),
                vol.Optional(
                    CONF_OUTDOOR_TEMP_VERY_COLD_THRESHOLD,
                    default=very_cold_threshold,
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=-20.0, max=40.0, step=0.5, unit_of_measurement="°C"
                    )
                ),
                vol.Optional(
                    CONF_OUTDOOR_TEMP_THRESHOLD,
                    default=cold_threshold
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=-20.0, max=40.0, step=0.5, unit_of_measurement="°C"
                    )
                ),
                vol.Optional(
                    CONF_OUTDOOR_TEMP_COOL_THRESHOLD,
                    default=cool_threshold,
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=-20.0, max=40.0, step=0.5, unit_of_measurement="°C"
                    )
                ),
            }
        )

        return self.async_show_form(
            step_id="user", data_schema=data_schema, errors=errors
        )

    async def async_step_select_devices(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Select which climate devices to manage."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._selected_climate_entities = user_input.get(CONF_CLIMATE_DEVICES, [])
            self._global_settings["device_economics"] = {
                entity: value for entity, value in self._global_settings.get("device_economics", {}).items()
                if entity in self._selected_climate_entities
            }
            self._global_settings["economic_zones"] = {
                name: zone for name, zone in (self._global_settings.get("economic_zones") or {}).items()
                if set(zone.get("members", [])) <= set(self._selected_climate_entities)
            }
            if not self._selected_climate_entities:
                errors["base"] = "no_devices"
            else:
                return await self.async_step_economic_prices()

        data_schema = vol.Schema(
            {
                vol.Required(CONF_CLIMATE_DEVICES): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="climate", multiple=True)
                ),
            }
        )

        return self.async_show_form(
            step_id="select_devices",
            data_schema=data_schema,
            errors=errors,
            description_placeholders={
                "info": "Select all climate devices (aircos, heaters) that you want to manage with schedules."
            }
        )

    async def _economics_finish(self):
        return await self.async_step_add_schedule({"add_schedule": False})

    async def async_step_add_schedule(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Ask if user wants to add a schedule."""
        errors: dict[str, str] = {}

        if user_input is not None:
            if user_input.get("add_schedule"):
                return await self.async_step_schedule_config()
            else:
                if self._needs_zone_step():
                    return await self._begin_economic_zones()
                # Done adding schedules, create the entry
                await self.async_set_unique_id("heating_control_instance")
                self._abort_if_unique_id_configured()

                config_data = {
                    **self._global_settings,
                    CONF_CLIMATE_DEVICES: self._selected_climate_entities,
                    CONF_SCHEDULES: self._pending_schedules,
                }
                return self.async_create_entry(title="Heating Control", data=config_data)

        data_schema = vol.Schema(
            {
                vol.Required("add_schedule", default=True): selector.BooleanSelector(),
            }
        )

        description = f"Schedules configured: {len(self._pending_schedules)}\n\n"
        if self._pending_schedules:
            description += "Schedules:\n"
            for schedule in self._pending_schedules:
                name = schedule.get(CONF_SCHEDULE_NAME, "Unnamed")
                start = schedule.get(CONF_SCHEDULE_START, "")
                device_count = len(schedule.get(CONF_SCHEDULE_DEVICES, []))
                hvac_mode = schedule.get(
                    CONF_SCHEDULE_HVAC_MODE, DEFAULT_SCHEDULE_HVAC_MODE
                )
                description += (
                    f"- {name} (starts {start}, auto end, mode {hvac_mode}): "
                    f"{device_count} devices\n"
                )

            # Add overlap warnings if any
            overlap_warnings = _detect_schedule_overlaps(self._pending_schedules)
            if overlap_warnings:
                description += "\n\n" + "\n".join(overlap_warnings)

        return self.async_show_form(
            step_id="add_schedule",
            data_schema=data_schema,
            errors=errors,
            description_placeholders={"schedules": description}
        )

    async def async_step_schedule_config(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure a single schedule."""
        errors: dict[str, str] = {}

        if user_input is not None:
            # Validate schedule name
            schedule_name = user_input.get(CONF_SCHEDULE_NAME, "").strip()
            if not schedule_name:
                errors[CONF_SCHEDULE_NAME] = "empty_schedule_name"
            elif _is_duplicate_schedule_name(schedule_name, self._pending_schedules):
                errors[CONF_SCHEDULE_NAME] = "duplicate_schedule_name"

            # Validate at least one device is selected
            schedule_devices = user_input.get(CONF_SCHEDULE_DEVICES, [])
            if not schedule_devices:
                errors[CONF_SCHEDULE_DEVICES] = "no_devices_selected"

            if not errors:
                schedule_config = _build_schedule_config(user_input, schedule_devices)
                away_error = _apply_away_settings(schedule_config, user_input)
                if away_error:
                    errors[CONF_SCHEDULE_AWAY_TEMPERATURE] = away_error
                else:
                    self._pending_schedules.append(schedule_config)
                    return await self.async_step_add_schedule()

        # Create device options from available devices
        device_options = [{"label": device, "value": device} for device in self._selected_climate_entities]

        data_schema = vol.Schema(
            {
                vol.Required(CONF_SCHEDULE_NAME): selector.TextSelector(),
                vol.Required(CONF_SCHEDULE_ENABLED, default=True): selector.BooleanSelector(),
                vol.Required(
                    CONF_SCHEDULE_HVAC_MODE,
                    default=DEFAULT_SCHEDULE_HVAC_MODE,
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=HVAC_MODE_OPTIONS,
                        multiple=False,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Required(CONF_SCHEDULE_TEMPERATURE, default=DEFAULT_SCHEDULE_TEMPERATURE): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=TEMPERATURE_MIN, max=TEMPERATURE_MAX, step=TEMPERATURE_STEP, unit_of_measurement="°C"
                    )
                ),
                vol.Required(CONF_SCHEDULE_FAN_MODE, default=DEFAULT_SCHEDULE_FAN_MODE): selector.TextSelector(),
                vol.Optional(CONF_SCHEDULE_START, default=DEFAULT_SCHEDULE_START): selector.TimeSelector(),
                vol.Required(CONF_SCHEDULE_ONLY_WHEN_HOME, default=True): selector.BooleanSelector(),
                vol.Optional(CONF_SCHEDULE_DEVICE_TRACKERS, default=[]): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="device_tracker", multiple=True)
                ),
                vol.Optional(CONF_SCHEDULE_AWAY_HVAC_MODE, default="inherit"): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=AWAY_HVAC_MODE_OPTIONS,
                        multiple=False,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(CONF_SCHEDULE_AWAY_TEMPERATURE): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=TEMPERATURE_MIN, max=TEMPERATURE_MAX, step=TEMPERATURE_STEP, unit_of_measurement="°C"
                    )
                ),
                vol.Optional(CONF_SCHEDULE_DEVICES, default=[]): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=device_options,
                        multiple=True,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(CONF_SCHEDULE_TEMP_CONDITION, default=TEMP_CONDITION_ALWAYS): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=TEMP_CONDITION_OPTIONS,
                        multiple=False,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
            }
        )

        return self.async_show_form(
            step_id="schedule_config",
            data_schema=data_schema,
            errors=errors,
            description_placeholders={
                "info": (
                    "Configure a schedule with a start time; it stays active until the next schedule starts. "
                    "Select HVAC modes and temperatures for when people are home, and optionally different settings "
                    "for when everyone is away. Use 'Temperature Condition' to activate this schedule only when outdoor temperature is very cold, cold, mild, or warm."
                )
            }
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> HeatingControlOptionsFlow:
        """Get the options flow for this handler."""
        return HeatingControlOptionsFlow()


class HeatingControlOptionsFlow(EconomicsFlowMixin, config_entries.OptionsFlow):
    """Handle options flow for Heating Control."""

    def __init__(self) -> None:
        """Initialize options flow."""
        # Note: self.config_entry is automatically available from parent class
        # Mutable copy of current schedules shown in the options flow
        self._pending_schedules: list[dict[str, Any]] = []
        # Updated global settings staged during the options flow
        self._global_settings: dict[str, Any] = {}
        # Snapshot of the climate devices selection
        self._selected_climate_entities: list[str] = []
        # Per-device off temperature settings (for thermostats without off mode)
        self._device_off_temperatures: dict[str, float] = {}
        # Index of the schedule currently being edited (if any)
        self._active_schedule_index: int | None = None
        # Switch positions when the flow read them: only differences made inside
        # the flow may overwrite switches that were used in the meantime.
        self._master_at_start: bool | None = None
        self._schedules_loaded = False
        self._enabled_at_start: dict[str, bool] = {}

    def _keep_live_switches(self, config_data, live) -> dict[str, Any]:
        """Do not undo dashboard switches that changed while the flow was open."""
        config_data.pop("disabled_devices", None)  # not editable in this flow
        if "disabled_devices" in live:
            config_data["disabled_devices"] = list(live["disabled_devices"])
        if (self._master_at_start is not None
                and config_data.get(CONF_AUTO_HEATING_ENABLED, True) == self._master_at_start):
            config_data[CONF_AUTO_HEATING_ENABLED] = live.get(CONF_AUTO_HEATING_ENABLED, True)
        live_enabled = {s.get(CONF_SCHEDULE_ID): s.get(CONF_SCHEDULE_ENABLED, True)
                        for s in live.get(CONF_SCHEDULES, [])}
        schedules = []
        for schedule in config_data[CONF_SCHEDULES]:
            key, enabled = schedule.get(CONF_SCHEDULE_ID), schedule.get(CONF_SCHEDULE_ENABLED, True)
            if (key is not None and key in live_enabled and live_enabled[key] != enabled
                    and self._enabled_at_start.get(key) == enabled):
                schedule = {**schedule, CONF_SCHEDULE_ENABLED: live_enabled[key]}
            schedules.append(schedule)
        config_data[CONF_SCHEDULES] = schedules
        return config_data

    def _build_schedule_options(self) -> list[dict[str, str]]:
        """Build schedule selector options for edit/delete operations."""
        return [
            {
                "label": f"{idx + 1}. {schedule.get(CONF_SCHEDULE_NAME, 'Unnamed')} "
                         f"(starts {schedule.get(CONF_SCHEDULE_START, '')}, mode "
                         f"{schedule.get(CONF_SCHEDULE_HVAC_MODE, DEFAULT_SCHEDULE_HVAC_MODE)}"
                         + (
                             f" / away {schedule.get(CONF_SCHEDULE_AWAY_HVAC_MODE)}"
                             if schedule.get(CONF_SCHEDULE_AWAY_HVAC_MODE)
                             else ""
                         )
                         + ")",
                "value": str(idx)
            }
            for idx, schedule in enumerate(self._pending_schedules)
        ]

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Manage the options - global settings."""
        errors: dict[str, str] = {}
        # Home Assistant attaches ``config_entry`` once the options flow is
        # running.  Keep recovery/edge-case paths safe before that happens.
        config_entry = getattr(self, "_config_entry", None)
        if config_entry is None:
            try:
                config_entry = self.config_entry
            except ValueError:
                config_entry = None
        current_config = (
            config_entry.options or config_entry.data
            if config_entry is not None
            else {}
        )

        if self._master_at_start is None:
            self._master_at_start = current_config.get(CONF_AUTO_HEATING_ENABLED, True)

        if user_input is not None:
            threshold_error = _validate_outdoor_temp_thresholds(user_input)
            if threshold_error:
                errors["base"] = threshold_error
            else:
                self._global_settings = {
                    **current_config,
                    **user_input,
                    CONF_DEVICE_TRACKERS: list(user_input.get(CONF_DEVICE_TRACKERS, [])),
                }
                return await self.async_step_select_devices()

        form_defaults = user_input or current_config
        default_trackers = _extract_trackers(form_defaults)
        very_cold_threshold, cold_threshold, cool_threshold = _resolve_outdoor_temp_defaults(
            form_defaults
        )

        # Build schema fields - handle optional outdoor temp sensor carefully
        schema_fields = {
            vol.Optional(
                CONF_DEVICE_TRACKERS,
                default=default_trackers,
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="device_tracker", multiple=True)
            ),
            vol.Required(
                CONF_AUTO_HEATING_ENABLED,
                default=form_defaults.get(CONF_AUTO_HEATING_ENABLED, True)
            ): selector.BooleanSelector(),
        }

        # Only add default for outdoor_temp_sensor if it's configured
        current_sensor = form_defaults.get(CONF_OUTDOOR_TEMP_SENSOR)
        if current_sensor:
            schema_fields[vol.Optional(
                CONF_OUTDOOR_TEMP_SENSOR,
                default=current_sensor,
            )] = selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor", multiple=False)
            )
        else:
            schema_fields[vol.Optional(CONF_OUTDOOR_TEMP_SENSOR)] = selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor", multiple=False)
            )

        schema_fields[vol.Optional(
            CONF_OUTDOOR_TEMP_VERY_COLD_THRESHOLD,
            default=very_cold_threshold
        )] = selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=-20.0, max=40.0, step=0.5, unit_of_measurement="°C"
            )
        )

        schema_fields[vol.Optional(
            CONF_OUTDOOR_TEMP_THRESHOLD,
            default=cold_threshold
        )] = selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=-20.0, max=40.0, step=0.5, unit_of_measurement="°C"
            )
        )

        schema_fields[vol.Optional(
            CONF_OUTDOOR_TEMP_COOL_THRESHOLD,
            default=cool_threshold
        )] = selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=-20.0, max=40.0, step=0.5, unit_of_measurement="°C"
            )
        )

        data_schema = vol.Schema(schema_fields)

        return self.async_show_form(
            step_id="init",
            data_schema=data_schema,
            errors=errors,
        )

    async def async_step_select_devices(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Select which climate devices to manage."""
        current_config = self.config_entry.options or self.config_entry.data

        if user_input is not None:
            self._selected_climate_entities = user_input.get(CONF_CLIMATE_DEVICES, [])
            self._global_settings["device_economics"] = {
                entity: value for entity, value in self._global_settings.get("device_economics", {}).items()
                if entity in self._selected_climate_entities
            }
            self._global_settings["economic_zones"] = {
                name: zone for name, zone in (self._global_settings.get("economic_zones") or {}).items()
                if set(zone.get("members", [])) <= set(self._selected_climate_entities)
            }
            # Load existing off temperatures
            self._device_off_temperatures = dict(
                current_config.get(CONF_DEVICE_OFF_TEMPERATURES, {})
            )
            return await self.async_step_economic_prices()

        data_schema = vol.Schema(
            {
                vol.Required(
                    CONF_CLIMATE_DEVICES,
                    default=current_config.get(CONF_CLIMATE_DEVICES, [])
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="climate", multiple=True)
                ),
            }
        )

        return self.async_show_form(step_id="select_devices", data_schema=data_schema)

    async def async_step_configure_device_off_temps(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure which devices need off-temperature instead of HVAC off mode.

        Some thermostats (like gas boilers) don't support HVAC off mode.
        For these devices, we set a low temperature instead of turning them off.
        """
        if user_input is not None:
            # Process user input - build device_off_temperatures dict
            selected_devices = user_input.get("devices_needing_off_temp", [])
            off_temp = user_input.get("off_temperature", DEFAULT_OFF_TEMPERATURE)

            self._device_off_temperatures = {}
            for entity_id in selected_devices:
                self._device_off_temperatures[entity_id] = off_temp

            return await self.async_step_manage_schedules()

        # Get currently configured devices that use off-temperature
        current_off_temp_devices = list(self._device_off_temperatures.keys())
        # Get the current off temperature (use first value or default)
        current_off_temp = (
            next(iter(self._device_off_temperatures.values()), None)
            if self._device_off_temperatures
            else DEFAULT_OFF_TEMPERATURE
        )

        data_schema = vol.Schema(
            {
                vol.Optional(
                    "devices_needing_off_temp",
                    default=current_off_temp_devices,
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(
                        domain="climate",
                        multiple=True,
                        include_entities=self._selected_climate_entities,
                    )
                ),
                vol.Optional(
                    "off_temperature",
                    default=current_off_temp,
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=5.0,
                        max=20.0,
                        step=0.5,
                        unit_of_measurement="°C",
                        mode="box",
                    )
                ),
            }
        )

        return self.async_show_form(
            step_id="configure_device_off_temps",
            data_schema=data_schema,
        )

    async def _economics_finish(self):
        return await self.async_step_manage_schedules({"action": "done"})

    async def async_step_manage_schedules(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Manage schedules."""
        # This step is also used by recovery and validation branches.  The
        # entry can be unavailable while such a flow is being constructed.
        config_entry = getattr(self, "_config_entry", None)
        if config_entry is None:
            try:
                config_entry = self.config_entry
            except ValueError:
                config_entry = None
        current_config = (
            config_entry.options or config_entry.data
            if config_entry is not None
            else {}
        )

        if not self._schedules_loaded:
            # Once only: an empty list later means that all were deleted.
            self._schedules_loaded = True
            if not self._pending_schedules:
                self._pending_schedules = list(current_config.get(CONF_SCHEDULES, []))
                self._enabled_at_start = {
                    s.get(CONF_SCHEDULE_ID): s.get(CONF_SCHEDULE_ENABLED, True)
                    for s in self._pending_schedules}

        if user_input is not None:
            action = user_input.get("action")

            if action == "add":
                return await self.async_step_add_schedule()
            elif action == "edit":
                return await self.async_step_select_schedule_to_edit()
            elif action == "delete":
                return await self.async_step_select_schedule_to_delete()
            elif action == "done":
                if self._needs_zone_step():
                    return await self._begin_economic_zones()
                config_data = {
                    **self._global_settings,
                    CONF_CLIMATE_DEVICES: self._selected_climate_entities,
                    CONF_DEVICE_OFF_TEMPERATURES: self._device_off_temperatures,
                    CONF_SCHEDULES: self._pending_schedules,
                }
                config_data = self._keep_live_switches(config_data, current_config)
                return self.async_create_entry(title="", data=config_data)

        schedule_list = "Schedules:\n\n"
        if self._pending_schedules:
            for idx, schedule in enumerate(self._pending_schedules):
                name = schedule.get(CONF_SCHEDULE_NAME, "Unnamed")
                start = schedule.get(CONF_SCHEDULE_START, "")
                device_count = len(schedule.get(CONF_SCHEDULE_DEVICES, []))
                hvac_mode = schedule.get(
                    CONF_SCHEDULE_HVAC_MODE, DEFAULT_SCHEDULE_HVAC_MODE
                )
                away_mode = schedule.get(CONF_SCHEDULE_AWAY_HVAC_MODE)
                away_fragment = f", away {away_mode}" if away_mode else ""
                schedule_list += (
                    f"{idx + 1}. {name} (starts {start}, auto end, mode {hvac_mode}{away_fragment}): "
                    f"{device_count} devices\n"
                )

            # Add overlap warnings if any
            overlap_warnings = _detect_schedule_overlaps(self._pending_schedules)
            if overlap_warnings:
                schedule_list += "\n" + "\n".join(overlap_warnings) + "\n"
        else:
            schedule_list = "No schedules configured yet.\n\n"

        # Build action options based on whether schedules exist
        action_options = [{"label": "Add Schedule", "value": "add"}]
        if self._pending_schedules:
            action_options.extend([
                {"label": "Edit Schedule", "value": "edit"},
                {"label": "Delete Schedule", "value": "delete"},
            ])
        action_options.append({"label": "Done", "value": "done"})

        data_schema = vol.Schema(
            {
                vol.Required("action", default="done"): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=action_options,
                        mode=selector.SelectSelectorMode.LIST,
                    )
                ),
            }
        )

        return self.async_show_form(
            step_id="manage_schedules",
            data_schema=data_schema,
            description_placeholders={"schedules": schedule_list}
        )

    async def async_step_add_schedule(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Add a schedule."""
        errors: dict[str, str] = {}

        if user_input is not None:
            # Validate schedule name
            schedule_name = user_input.get(CONF_SCHEDULE_NAME, "").strip()
            if not schedule_name:
                errors[CONF_SCHEDULE_NAME] = "empty_schedule_name"
            elif _is_duplicate_schedule_name(schedule_name, self._pending_schedules):
                errors[CONF_SCHEDULE_NAME] = "duplicate_schedule_name"

            # Validate at least one device is selected
            schedule_devices = user_input.get(CONF_SCHEDULE_DEVICES, [])
            if not schedule_devices:
                errors[CONF_SCHEDULE_DEVICES] = "no_devices_selected"

            if not errors:
                schedule_config = _build_schedule_config(user_input, schedule_devices)
                away_error = _apply_away_settings(schedule_config, user_input)
                if away_error:
                    errors[CONF_SCHEDULE_AWAY_TEMPERATURE] = away_error
                else:
                    self._pending_schedules.append(schedule_config)
                    return await self.async_step_manage_schedules()

        device_options = [{"label": device, "value": device} for device in self._selected_climate_entities]

        data_schema = vol.Schema(
            {
                vol.Required(CONF_SCHEDULE_NAME): selector.TextSelector(),
                vol.Required(CONF_SCHEDULE_ENABLED, default=True): selector.BooleanSelector(),
                vol.Required(
                    CONF_SCHEDULE_HVAC_MODE,
                    default=DEFAULT_SCHEDULE_HVAC_MODE,
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=HVAC_MODE_OPTIONS,
                        multiple=False,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Required(CONF_SCHEDULE_TEMPERATURE, default=DEFAULT_SCHEDULE_TEMPERATURE): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=TEMPERATURE_MIN, max=TEMPERATURE_MAX, step=TEMPERATURE_STEP, unit_of_measurement="°C"
                    )
                ),
                vol.Required(CONF_SCHEDULE_FAN_MODE, default=DEFAULT_SCHEDULE_FAN_MODE): selector.TextSelector(),
                vol.Optional(CONF_SCHEDULE_START, default=DEFAULT_SCHEDULE_START): selector.TimeSelector(),
                vol.Required(CONF_SCHEDULE_ONLY_WHEN_HOME, default=True): selector.BooleanSelector(),
                vol.Optional(CONF_SCHEDULE_DEVICE_TRACKERS, default=[]): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="device_tracker", multiple=True)
                ),
                vol.Optional(CONF_SCHEDULE_AWAY_HVAC_MODE, default="inherit"): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=AWAY_HVAC_MODE_OPTIONS,
                        multiple=False,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(CONF_SCHEDULE_AWAY_TEMPERATURE): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=TEMPERATURE_MIN, max=TEMPERATURE_MAX, step=TEMPERATURE_STEP, unit_of_measurement="°C"
                    )
                ),
                vol.Optional(CONF_SCHEDULE_DEVICES, default=[]): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=device_options,
                        multiple=True,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(CONF_SCHEDULE_TEMP_CONDITION, default=TEMP_CONDITION_ALWAYS): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=TEMP_CONDITION_OPTIONS,
                        multiple=False,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
            }
        )

        return self.async_show_form(
            step_id="add_schedule",
            data_schema=data_schema,
            errors=errors,
            description_placeholders={
                "info": (
                    "Configure a schedule with a start time; it stays active until the next schedule starts. "
                    "Select HVAC modes and temperatures for when people are home, and optionally different settings "
                    "for when everyone is away. Use 'Temperature Condition' to activate this schedule only when outdoor temperature is very cold, cold, mild, or warm."
                )
            }
        )

    async def async_step_select_schedule_to_edit(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Select which schedule to edit."""
        # Guard: Ensure schedules exist
        if not self._pending_schedules:
            _LOGGER.warning("Attempted to edit schedule but no schedules available")
            return await self.async_step_manage_schedules()

        if user_input is not None:
            try:
                self._active_schedule_index = int(user_input.get("schedule_index"))
                return await self.async_step_edit_schedule()
            except (ValueError, TypeError) as err:
                _LOGGER.error("Invalid schedule index selected: %s", err)
                return await self.async_step_manage_schedules()

        # Build schedule options using helper
        schedule_options = self._build_schedule_options()

        data_schema = vol.Schema(
            {
                vol.Required("schedule_index"): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=schedule_options,
                        mode=selector.SelectSelectorMode.LIST,
                    )
                ),
            }
        )

        return self.async_show_form(
            step_id="select_schedule_to_edit",
            data_schema=data_schema,
            description_placeholders={"info": "Select a schedule to edit."}
        )

    async def async_step_edit_schedule(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Edit an existing schedule."""
        # Validate index bounds
        if self._active_schedule_index is None or not (0 <= self._active_schedule_index < len(self._pending_schedules)):
            _LOGGER.error("Invalid schedule index for edit: %s (total: %d)",
                         self._active_schedule_index, len(self._pending_schedules))
            self._active_schedule_index = None
            return await self.async_step_manage_schedules()

        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                # Validate schedule name
                schedule_name = user_input.get(CONF_SCHEDULE_NAME, "").strip()
                if not schedule_name:
                    errors[CONF_SCHEDULE_NAME] = "empty_schedule_name"
                elif _is_duplicate_schedule_name(
                    schedule_name, self._pending_schedules, exclude_index=self._active_schedule_index
                ):
                    errors[CONF_SCHEDULE_NAME] = "duplicate_schedule_name"

                # Validate at least one device is selected
                schedule_devices = user_input.get(CONF_SCHEDULE_DEVICES, [])
                if not schedule_devices:
                    errors[CONF_SCHEDULE_DEVICES] = "no_devices_selected"

                # Update the schedule at the stored index
                existing_schedule = self._pending_schedules[self._active_schedule_index]
                existing_id = existing_schedule.get(CONF_SCHEDULE_ID, str(uuid.uuid4()))
                schedule_config = _build_schedule_config(user_input, schedule_devices, existing_id)

                away_error = _apply_away_settings(schedule_config, user_input, preserve_existing=True)
                if away_error:
                    errors[CONF_SCHEDULE_AWAY_TEMPERATURE] = away_error
                elif not errors:
                    # Preserve end_time if it existed
                    if CONF_SCHEDULE_END in existing_schedule:
                        schedule_config[CONF_SCHEDULE_END] = existing_schedule[CONF_SCHEDULE_END]
                    self._pending_schedules[self._active_schedule_index] = schedule_config
                    self._active_schedule_index = None
                    return await self.async_step_manage_schedules()
            except (IndexError, KeyError) as err:
                _LOGGER.error("Error updating schedule: %s", err)
                self._active_schedule_index = None
                return await self.async_step_manage_schedules()

        # Get current schedule data
        current_schedule = self._pending_schedules[self._active_schedule_index]
        device_options = [{"label": device, "value": device} for device in self._selected_climate_entities]

        data_schema = vol.Schema(
            {
                vol.Required(
                    CONF_SCHEDULE_NAME,
                    default=current_schedule.get(CONF_SCHEDULE_NAME, "")
                ): selector.TextSelector(),
                vol.Required(
                    CONF_SCHEDULE_ENABLED,
                    default=current_schedule.get(CONF_SCHEDULE_ENABLED, True)
                ): selector.BooleanSelector(),
                vol.Required(
                    CONF_SCHEDULE_HVAC_MODE,
                    default=current_schedule.get(CONF_SCHEDULE_HVAC_MODE, DEFAULT_SCHEDULE_HVAC_MODE)
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=HVAC_MODE_OPTIONS,
                        multiple=False,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Required(
                    CONF_SCHEDULE_TEMPERATURE,
                    default=current_schedule.get(CONF_SCHEDULE_TEMPERATURE, DEFAULT_SCHEDULE_TEMPERATURE)
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=TEMPERATURE_MIN, max=TEMPERATURE_MAX, step=TEMPERATURE_STEP, unit_of_measurement="°C"
                    )
                ),
                vol.Required(
                    CONF_SCHEDULE_FAN_MODE,
                    default=current_schedule.get(CONF_SCHEDULE_FAN_MODE, DEFAULT_SCHEDULE_FAN_MODE)
                ): selector.TextSelector(),
                vol.Optional(
                    CONF_SCHEDULE_START,
                    default=current_schedule.get(CONF_SCHEDULE_START, DEFAULT_SCHEDULE_START)
                ): selector.TimeSelector(),
                vol.Optional(
                    CONF_SCHEDULE_AWAY_HVAC_MODE,
                    default=current_schedule.get(CONF_SCHEDULE_AWAY_HVAC_MODE, "inherit")
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=AWAY_HVAC_MODE_OPTIONS,
                        multiple=False,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                (vol.Optional(CONF_SCHEDULE_AWAY_TEMPERATURE)
                 if current_schedule.get(CONF_SCHEDULE_AWAY_TEMPERATURE) is None
                 else vol.Optional(
                    CONF_SCHEDULE_AWAY_TEMPERATURE,
                    default=current_schedule.get(CONF_SCHEDULE_AWAY_TEMPERATURE)
                )): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=TEMPERATURE_MIN, max=TEMPERATURE_MAX, step=TEMPERATURE_STEP, unit_of_measurement="°C"
                    )
                ),
                vol.Required(
                    CONF_SCHEDULE_ONLY_WHEN_HOME,
                    default=current_schedule.get(CONF_SCHEDULE_ONLY_WHEN_HOME, True)
                ): selector.BooleanSelector(),
                vol.Optional(
                    CONF_SCHEDULE_DEVICE_TRACKERS,
                    default=current_schedule.get(CONF_SCHEDULE_DEVICE_TRACKERS, [])
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="device_tracker", multiple=True)
                ),
                vol.Optional(
                    CONF_SCHEDULE_DEVICES,
                    default=current_schedule.get(CONF_SCHEDULE_DEVICES, [])
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=device_options,
                        multiple=True,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    CONF_SCHEDULE_TEMP_CONDITION,
                    default=current_schedule.get(
                        CONF_SCHEDULE_TEMP_CONDITION,
                        TEMP_CONDITION_ALWAYS,
                    )
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=TEMP_CONDITION_OPTIONS,
                        multiple=False,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
            }
        )

        # Build detailed schedule information
        schedule_info_parts = [
            f"**Editing schedule: {current_schedule.get(CONF_SCHEDULE_NAME, 'Unnamed')}**",
            "",
            f"**Current Configuration:**",
            f"- Start Time: {current_schedule.get(CONF_SCHEDULE_START, DEFAULT_SCHEDULE_START)}",
            f"- HVAC Mode (Home): {current_schedule.get(CONF_SCHEDULE_HVAC_MODE, DEFAULT_SCHEDULE_HVAC_MODE).title()}",
            f"- Temperature (Home): {current_schedule.get(CONF_SCHEDULE_TEMPERATURE, DEFAULT_SCHEDULE_TEMPERATURE)}°C",
        ]

        away_mode = current_schedule.get(CONF_SCHEDULE_AWAY_HVAC_MODE)
        away_temp = current_schedule.get(CONF_SCHEDULE_AWAY_TEMPERATURE)
        if away_mode:
            schedule_info_parts.append(f"- HVAC Mode (Away): {away_mode.title()}")
        if away_temp is not None:
            schedule_info_parts.append(f"- Temperature (Away): {away_temp}°C")

        fan_mode = current_schedule.get(CONF_SCHEDULE_FAN_MODE)
        if fan_mode:
            schedule_info_parts.append(f"- Fan Mode: {fan_mode}")

        temp_condition = current_schedule.get(
            CONF_SCHEDULE_TEMP_CONDITION,
            TEMP_CONDITION_COLD,
        )
        schedule_info_parts.append(
            f"- Temperature Condition: {temp_condition.replace('_', ' ').title()}"
        )
        schedule_info_parts.append(f"- Only When Home: {'Yes' if current_schedule.get(CONF_SCHEDULE_ONLY_WHEN_HOME, True) else 'No'}")

        devices = current_schedule.get(CONF_SCHEDULE_DEVICES, [])
        if devices:
            schedule_info_parts.append(f"- Devices: {len(devices)}")

        schedule_info = "\n".join(schedule_info_parts)

        return self.async_show_form(
            step_id="edit_schedule",
            data_schema=data_schema,
            errors=errors,
            description_placeholders={
                "info": schedule_info
            }
        )

    async def async_step_select_schedule_to_delete(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Select which schedule to delete."""
        # Guard: Ensure schedules exist
        if not self._pending_schedules:
            _LOGGER.warning("Attempted to delete schedule but no schedules available")
            return await self.async_step_manage_schedules()

        if user_input is not None:
            try:
                self._active_schedule_index = int(user_input.get("schedule_index"))
                return await self.async_step_confirm_delete()
            except (ValueError, TypeError) as err:
                _LOGGER.error("Invalid schedule index selected: %s", err)
                return await self.async_step_manage_schedules()

        # Build schedule options using helper
        schedule_options = self._build_schedule_options()

        data_schema = vol.Schema(
            {
                vol.Required("schedule_index"): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=schedule_options,
                        mode=selector.SelectSelectorMode.LIST,
                    )
                ),
            }
        )

        return self.async_show_form(
            step_id="select_schedule_to_delete",
            data_schema=data_schema,
            description_placeholders={"info": "Select a schedule to delete."}
        )

    async def async_step_confirm_delete(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm deletion of a schedule."""
        # Validate index bounds
        if self._active_schedule_index is None or not (0 <= self._active_schedule_index < len(self._pending_schedules)):
            _LOGGER.error("Invalid schedule index for delete: %s (total: %d)",
                         self._active_schedule_index, len(self._pending_schedules))
            self._active_schedule_index = None
            return await self.async_step_manage_schedules()

        schedule_to_delete = self._pending_schedules[self._active_schedule_index]
        schedule_name = schedule_to_delete.get(CONF_SCHEDULE_NAME, "Unnamed")

        if user_input is not None:
            action = user_input.get("action")
            if action == "confirm":
                try:
                    # Delete the schedule
                    _LOGGER.info("Deleting schedule: %s", schedule_name)
                    del self._pending_schedules[self._active_schedule_index]
                    self._active_schedule_index = None
                except IndexError as err:
                    _LOGGER.error("Error deleting schedule: %s", err)
                    self._active_schedule_index = None
            else:
                # Cancel deletion
                _LOGGER.debug("Schedule deletion cancelled: %s", schedule_name)
                self._active_schedule_index = None
            return await self.async_step_manage_schedules()

        # Use select dropdown for better UX instead of boolean toggle
        data_schema = vol.Schema(
            {
                vol.Required("action", default="cancel"): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            {"label": "← Cancel - Don't delete", "value": "cancel"},
                            {"label": f"🗑️ Yes, delete '{schedule_name}'", "value": "confirm"},
                        ],
                        mode=selector.SelectSelectorMode.LIST,
                    )
                ),
            }
        )

        return self.async_show_form(
            step_id="confirm_delete",
            data_schema=data_schema,
            description_placeholders={
                "info": f"You are about to delete the schedule: '{schedule_name}'\n\n"
                        f"Starts at: {schedule_to_delete.get(CONF_SCHEDULE_START, '')} (auto end)\n"
                        f"Devices: {len(schedule_to_delete.get(CONF_SCHEDULE_DEVICES, []))}\n\n"
                        "This action cannot be undone."
            }
        )
