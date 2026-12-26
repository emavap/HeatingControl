"""Sensor platform for heating_control."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN,
    SENSOR_HEATING_OUTLOOK,
    SENSOR_DECISION_DIAGNOSTICS,
    SENSOR_OUTDOOR_TEMP_BAND,
)
from .coordinator import HeatingControlCoordinator
from .device_economics import DEFAULT_GAS_PRICE
from .outlook import (
    DEFAULT_CURRENT_ENTITY,
    DEFAULT_FORECAST_ENTITY,
    build_outlook,
    parse_weather_forecast,
    resolve_weather_entity,
)

_LOGGER = logging.getLogger(__name__)

# weather.get_forecasts(type=hourly) is a service call, so it is fetched on a throttle and
# cached; a failure never changes control and only makes heat-pump COP unknown.
WEATHER_REFRESH = timedelta(minutes=30)
WEATHER_RETRY = timedelta(minutes=5)
WEATHER_CALL_TIMEOUT = 20
WEATHER_FORECAST_HOURLY = 2  # WeatherEntityFeature.FORECAST_HOURLY


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the sensor platform."""
    coordinator = hass.data[DOMAIN][entry.entry_id]

    async_add_entities(
        [
            DecisionDiagnosticsSensor(coordinator, entry),
            OutdoorTempBandSensor(coordinator, entry),
            HeatingOutlookSensor(coordinator, entry),
        ]
    )


class HeatingControlSensor(CoordinatorEntity, SensorEntity):
    """Base sensor for heating control."""

    def __init__(
        self,
        coordinator: HeatingControlCoordinator,
        entry: ConfigEntry,
        sensor_type: str,
        name: str,
        icon: str | None = None,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._entry_id = entry.entry_id
        self._attr_unique_id = f"{entry.entry_id}_{sensor_type}"
        self._attr_name = f"Heating Control {name}"
        self._sensor_type = sensor_type
        if icon:
            self._attr_icon = icon

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info."""
        return DeviceInfo(
            identifiers={(DOMAIN, self._entry_id)},
            name="Heating Control",
            manufacturer="Heating Control",
            model="Smart Heating Schedule",
        )


class DecisionDiagnosticsSensor(HeatingControlSensor):
    """Sensor for decision diagnostics."""

    # Live attributes stay complete; only the recorder skips these (13 KB a minute).
    _unrecorded_attributes = frozenset(
        {"source_selection", "thermal_costs", "now_time", "last_update_duration"}
    )

    def __init__(
        self, coordinator: HeatingControlCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the sensor."""
        super().__init__(
            coordinator,
            entry,
            SENSOR_DECISION_DIAGNOSTICS,
            "Decision Diagnostics",
            "mdi:chart-box-outline",
        )

    @property
    def native_value(self) -> str:
        """Return the state."""
        snapshot = self.coordinator.data
        if not snapshot:
            return "0/0 schedules active"

        diagnostics = snapshot.diagnostics
        active_schedules = diagnostics.active_schedules
        schedule_count = diagnostics.schedule_count
        return f"{active_schedules}/{schedule_count} schedules active"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the diagnostics as attributes."""
        snapshot = self.coordinator.data
        if not snapshot:
            return {}

        diagnostics = snapshot.diagnostics.as_dict()

        active_devices = sum(
            1 for decision in snapshot.device_decisions.values() if decision.should_be_active
        )

        diagnostics.update(
            {
                # Reliable identity for dashboard cards that were added manually
                # (outside the strategy that already injects entry_id into config).
                "entry_id": self._entry_id,
                "active_devices": active_devices,
                "total_devices": len(snapshot.device_decisions),
                "everyone_away": snapshot.everyone_away,
                "anyone_home": snapshot.anyone_home,
            }
        )
        return diagnostics


_BAND_LABELS = {
    "unavailable": "Unavailable",
    "very_cold": "Very Cold",
    "cold": "Cold",
    "mild": "Mild",
    "warm": "Warm",
}

_BAND_ICONS = {
    "unavailable": "mdi:thermometer-alert",
    "very_cold": "mdi:snowflake-alert",
    "cold": "mdi:snowflake",
    "mild": "mdi:thermometer",
    "warm": "mdi:weather-sunny",
}


class OutdoorTempBandSensor(HeatingControlSensor):
    """Sensor for the current outdoor temperature band.

    Reports 'Very Cold', 'Cold', 'Mild', 'Warm', or 'Unavailable' as its state, mirroring
    the coordinator's Schmitt-trigger classification.  Because this is a proper
    HA entity, the dashboard button that references it gets live updates via
    WebSocket instead of stale layout-baked strings.
    """

    def __init__(
        self, coordinator: HeatingControlCoordinator, entry: ConfigEntry
    ) -> None:
        """Initialize the sensor."""
        super().__init__(
            coordinator,
            entry,
            SENSOR_OUTDOOR_TEMP_BAND,
            "Outdoor Temp Band",
        )

    @property
    def native_value(self) -> str:
        """Return the human-readable band label."""
        snapshot = self.coordinator.data
        if not snapshot:
            return _BAND_LABELS["mild"]
        state = snapshot.diagnostics.outdoor_temp_state
        return _BAND_LABELS.get(state, _BAND_LABELS["mild"])

    @property
    def icon(self) -> str:
        """Return an icon that matches the current band."""
        snapshot = self.coordinator.data
        if not snapshot:
            return _BAND_ICONS["mild"]
        state = snapshot.diagnostics.outdoor_temp_state
        return _BAND_ICONS.get(state, _BAND_ICONS["mild"])

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the raw outdoor temperature for convenience."""
        snapshot = self.coordinator.data
        if not snapshot:
            return {}
        return {"outdoor_temp": snapshot.diagnostics.outdoor_temp}


class HeatingOutlookSensor(HeatingControlSensor):
    """Read-only gas-vs-electric outlook over the published future electricity prices.

    Informational only: it never changes controller state or sends commands. The large
    interval tables are excluded from the recorder; the dashboard card renders them live.
    """

    _unrecorded_attributes = frozenset(
        {"intervals", "scenarios", "assumptions", "control", "devices", "temperature", "summary"}
    )

    def __init__(
        self, coordinator: HeatingControlCoordinator, entry: ConfigEntry
    ) -> None:
        super().__init__(
            coordinator,
            entry,
            SENSOR_HEATING_OUTLOOK,
            "Heating Outlook",
            "mdi:chart-timeline-variant",
        )
        self._outlook: dict[str, Any] = {}
        self._weather_raw: dict[str, Any] | None = None
        self._weather_next_try: datetime | None = None
        self._weather_task: asyncio.Task | None = None

    async def _async_fetch_weather(self) -> None:
        """Fetch the hourly forecast of the resolved weather entity (read-only service)."""
        now = dt_util.utcnow()
        entity, reason = resolve_weather_entity(self.coordinator.config, self.hass.states)
        raw: dict[str, Any] = {"entity": entity, "reason": reason}
        state = self.hass.states.get(entity) if entity else None
        if entity and (state is None or state.state in ("unavailable", "unknown")):
            raw["reason"] = "weather_entity_unavailable"
        elif entity and not int(state.attributes.get("supported_features") or 0) & WEATHER_FORECAST_HOURLY:
            raw["reason"] = "weather_hourly_forecast_unsupported"
        elif entity:
            try:
                async with asyncio.timeout(WEATHER_CALL_TIMEOUT):
                    response = await self.hass.services.async_call(
                        "weather",
                        "get_forecasts",
                        {"entity_id": entity, "type": "hourly"},
                        blocking=True,
                        return_response=True,
                    )
                raw.update(
                    response=response,
                    unit=state.attributes.get("temperature_unit"),
                    fetched_at=now,
                    reason=None,
                )
            except Exception as err:  # service/provider failure: COP unknown, control untouched
                _LOGGER.debug("Weather forecast fetch for %s failed: %s", entity, err)
                raw["reason"] = "weather_forecast_fetch_failed"
        ok = raw.get("reason") is None
        previous = self._weather_raw if self._weather_raw and self._weather_raw.get("response") else None
        # keep the last good forecast on a transient failure; it ages out by its fetch time
        self._weather_raw = raw if ok or previous is None or previous.get("entity") != entity else {**previous, "last_error": raw["reason"]}
        called = "response" in raw or raw.get("reason") == "weather_forecast_fetch_failed"
        # failures before any service call (entity missing/unavailable) only cost a lookup,
        # so they are re-checked each minute; a failing provider call waits WEATHER_RETRY
        self._weather_next_try = now + (WEATHER_REFRESH if ok else WEATHER_RETRY if called else timedelta(seconds=60))
        self._recompute()
        self.async_write_ha_state()

    @callback
    def _cancel_weather_task(self) -> None:
        task = self._weather_task
        if task and not task.done():
            task.cancel()

    def _weather_due(self) -> bool:
        return self._weather_next_try is None or dt_util.utcnow() >= self._weather_next_try

    @callback
    def _schedule_weather(self, force: bool = False) -> None:
        if self._weather_task and not self._weather_task.done():
            return
        if force or self._weather_due():
            self._weather_task = self.hass.async_create_task(self._async_fetch_weather())

    def _outdoor_source(self, outdoor_temp) -> dict[str, Any]:
        """Describe the configured outdoor reading: entity, platform, weather agreement."""
        entity = self.coordinator.config.get("outdoor_temp_sensor")
        info: dict[str, Any] = {"entity": entity}
        if not entity:
            return info
        try:
            from homeassistant.helpers import entity_registry as er

            entry = er.async_get(self.hass).async_get(entity)
            info["platform"] = entry.platform if entry else None
        except Exception:  # registry unavailable (tests): provenance simply unknown
            info["platform"] = None
        weather, _ = resolve_weather_entity(self.coordinator.config, self.hass.states)
        state = self.hass.states.get(weather) if weather else None
        try:
            current = float(state.attributes.get("temperature"))
            info["weather_entity"] = weather
            # agreement is only evidence when the reading itself is currently available
            info["matches_weather_current"] = (
                None if outdoor_temp is None else abs(float(outdoor_temp) - current) <= 0.05
            )
        except (AttributeError, TypeError, ValueError):
            info["matches_weather_current"] = None
        return info

    def _weather_result(self, now) -> dict[str, Any] | None:
        raw = self._weather_raw
        if not raw:
            return None
        if raw.get("response") is None:
            return {"status": "unavailable", "reason": raw.get("reason"), "entity": raw.get("entity"), "points": []}
        return parse_weather_forecast(
            raw["response"], raw.get("entity"), raw.get("unit"), now, raw.get("fetched_at")
        )

    def _watched_entities(self) -> list[str]:
        config = self.coordinator.config
        weather, _ = resolve_weather_entity(config, self.hass.states)
        return [
            e
            for e in (
                config.get("outlook_forecast_entity") or DEFAULT_FORECAST_ENTITY,
                config.get("electricity_price_entity") or DEFAULT_CURRENT_ENTITY,
                config.get("gas_price_entity") or DEFAULT_GAS_PRICE,
                weather,
            )
            if e
        ]

    def _recompute(self) -> None:
        coordinator = self.coordinator
        config = coordinator.config
        snapshot = coordinator.data
        diagnostics = getattr(snapshot, "diagnostics", None)
        mode = config.get("source_selection_mode", "legacy_temperature")
        control = {
            "source_selection_mode": mode,
            "note": (
                "Legacy temperature control: the outlook does not change what runs."
                if mode == "legacy_temperature"
                else "Observe mode: the outlook does not change what runs."
                if mode == "observe"
                else "Economic mode applies only to declared zones; see actual_sources."
            ),
        }
        zones = (getattr(coordinator, "_economic_diagnostics", {}) or {}).get("zones", {})
        if zones:
            control["actual_sources"] = {
                key: {
                    "current_source": info.get("current_source"),
                    "would_choose": info.get("would_choose"),
                    "reason": info.get("reason"),
                }
                for key, info in zones.items()
            }
        try:
            now = dt_util.utcnow()
            self._outlook = build_outlook(
                config,
                self.hass.states,
                now,
                weather=self._weather_result(now),
                outdoor_source=self._outdoor_source(getattr(diagnostics, "outdoor_temp", None)),
                outdoor_temp=getattr(diagnostics, "outdoor_temp", None),
                outdoor_band=getattr(diagnostics, "outdoor_temp_state", None),
                time_zone=str(self.hass.config.time_zone),
                control=control,
            )
        except Exception as err:  # never break the sensor/coordinator for a display value
            self._outlook = {
                "status": "unavailable",
                "reason": f"outlook_error: {err}",
                "informational_only": True,
                "actuation_allowed": False,
            }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._recompute()

        @callback
        def _changed(event) -> None:
            if str(event.data.get("entity_id", "")).startswith("weather."):
                # only a weather entity that just (re)appeared skips the retry delay; a
                # provider that keeps failing stays throttled by WEATHER_RETRY
                old = event.data.get("old_state")
                new = event.data.get("new_state")
                reappeared = (old is None or old.state in ("unavailable", "unknown")) and new is not None and new.state not in ("unavailable", "unknown")
                self._schedule_weather(force=reappeared)
            self._recompute()
            self.async_write_ha_state()

        self._schedule_weather(force=True)
        self.async_on_remove(self._cancel_weather_task)

        self.async_on_remove(
            async_track_state_change_event(self.hass, self._watched_entities(), _changed)
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        self._schedule_weather()
        self._recompute()
        super()._handle_coordinator_update()

    @property
    def native_value(self) -> str:
        return str(self._outlook.get("status", "unavailable"))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return dict(self._outlook)
