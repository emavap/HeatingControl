"""The Heating Control integration."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Optional

__all__ = ["async_setup_entry", "async_unload_entry"]

from .device_economics import migrate_config
from .source_profile import from_old_names, migrate as migrate_source_profile

import voluptuous as vol

from homeassistant.components import frontend, websocket_api
try:  # Home Assistant 2024.4+ exposes StaticPathConfig
    from homeassistant.components.http import StaticPathConfig
except ImportError:  # pragma: no cover - older HA cores
    StaticPathConfig = None  # type: ignore[assignment]
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
)

from .const import (
    ATTR_ENTRY_ID,
    ATTR_SCHEDULE_ID,
    ATTR_SCHEDULE_NAME,
    BINARY_SENSOR_EVERYONE_AWAY,
    BINARY_SENSOR_PRESENCE,
    CONF_OUTDOOR_TEMP_COOL_THRESHOLD,
    CONF_SCHEDULES,
    CONF_SCHEDULE_TEMP_CONDITION,
    CONF_OUTDOOR_TEMP_VERY_COLD_THRESHOLD,
    CONF_OUTDOOR_TEMP_THRESHOLD,
    CONF_SCHEDULE_ENABLED,
    DEFAULT_OUTDOOR_TEMP_COOL_THRESHOLD,
    DEFAULT_OUTDOOR_TEMP_VERY_COLD_THRESHOLD,
    DEFAULT_OUTDOOR_TEMP_THRESHOLD,
    TEMP_CONDITION_ALWAYS,
    TEMP_CONDITION_COLD,
    TEMP_CONDITION_VERY_COLD,
    TEMP_CONDITION_WARM,
    TEMPERATURE_STEP,
    DASHBOARD_CREATED_KEY,
    DASHBOARD_ENTRY_ID_LENGTH,
    DASHBOARD_ICON,
    DASHBOARD_TITLE,
    DASHBOARD_URL_PATH_TEMPLATE,
    DOMAIN,
    SERVICE_SET_SCHEDULE_ENABLED,
    SERVICE_SET_RELATIVE_HEAT_RATIO,
)
from .coordinator import HeatingControlCoordinator
from .dashboard import SUPPORTS_DASHBOARD_STRATEGY

_LOGGER = logging.getLogger(__name__)

# Config entry version for migrations
CONFIG_VERSION = 2
CONFIG_MINOR_VERSION = 5

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.SENSOR, Platform.SWITCH]

SERVICES_REGISTERED_KEY = f"{DOMAIN}_services_registered"
FRONTEND_REGISTERED_KEY = f"{DOMAIN}_frontend_registered"
WS_REGISTERED_KEY = f"{DOMAIN}_ws_registered"

FRONTEND_STATIC_PATH = f"/{DOMAIN}-frontend"
FRONTEND_STRATEGY_SCRIPT = "dashboard-strategy.js"
FRONTEND_OUTLOOK_SCRIPT = "outlook-card.js"
FRONTEND_TOTAL_COST_SCRIPT = "total-cost-card.js"

SET_SCHEDULE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY_ID): cv.string,
        vol.Optional(ATTR_SCHEDULE_ID): cv.string,
        vol.Optional(ATTR_SCHEDULE_NAME): cv.string,
        vol.Required(CONF_SCHEDULE_ENABLED): cv.boolean,
    }
)

SET_RELATIVE_HEAT_RATIO_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY_ID): cv.string,
        vol.Optional("mode"): vol.In(("off", "active")),
        vol.Optional("zone_groups"): {cv.string: cv.string},
        vol.Optional("allowed_ratios"): vol.All(
            [vol.Coerce(float)], vol.Length(min=3, max=3)
        ),
        vol.Optional("cop_uncertainty"): vol.Coerce(float),
        vol.Optional("gas_efficiency_uncertainty"): vol.Coerce(float),
    }
)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate old config entries to new format with device support."""
    _LOGGER.info(
        "Migrating Heating Control config entry from version %s.%s to %s.%s",
        entry.version,
        entry.minor_version,
        CONFIG_VERSION,
        CONFIG_MINOR_VERSION,
    )

    # Version 1 -> 2: Remove old config and force reconfiguration
    if entry.version == 1:
        _LOGGER.warning(
            "Heating Control version 1 configuration is incompatible with version 2. "
            "The integration will be removed and must be reconfigured to enable device support."
        )
        # Return False to remove the config entry
        return False

    # Version 2.1 -> 2.2: Rename everyone_away entity to presence
    if entry.version == 2 and entry.minor_version < 2:
        _LOGGER.info(
            "Migrating entity registry: renaming everyone_away -> presence"
        )
        _migrate_presence_entity_registry(hass, entry.entry_id)

        hass.config_entries.async_update_entry(entry, minor_version=2)
        _LOGGER.info("Migration to version 2.2 complete")

    # Stage all additive migrations before a single persistence operation.
    if entry.version == 2 and entry.minor_version < 5:
        data = dict(entry.data)
        options = dict(entry.options)
        if entry.minor_version < 3:
            if options:
                options = _migrate_outdoor_temperature_config(options)
            else:
                data = _migrate_outdoor_temperature_config(data)
        if entry.minor_version < 4:
            data = migrate_config(data)
            options = migrate_config(options) if options else options
        updates = {"minor_version": CONFIG_MINOR_VERSION, "data": migrate_source_profile(data)}
        if options:
            updates["options"] = migrate_source_profile(options)
        hass.config_entries.async_update_entry(entry, **updates)

    return True


@callback
def _migrate_presence_entity_registry(hass: HomeAssistant, entry_id: str) -> None:
    """Migrate legacy everyone_away entities to the presence naming scheme.

    This migration is intentionally defensive: if the new entity_id or unique_id
    already exists because of a prior partial migration or a manually recreated
    entity, the stale legacy entity is removed instead of aborting startup.
    """
    old_unique_id = f"{entry_id}_{BINARY_SENSOR_EVERYONE_AWAY}"
    new_unique_id = f"{entry_id}_{BINARY_SENSOR_PRESENCE}"
    target_entity_id = "binary_sensor.heating_control_presence"
    entity_registry = er.async_get(hass)

    for entity_entry in er.async_entries_for_config_entry(entity_registry, entry_id):
        if entity_entry.unique_id != old_unique_id:
            continue

        conflict_entity_id = entity_registry.async_get_entity_id(
            entity_entry.domain,
            entity_entry.platform,
            new_unique_id,
        )
        if conflict_entity_id and conflict_entity_id != entity_entry.entity_id:
            _LOGGER.warning(
                "Removing duplicate legacy presence entity %s because %s already uses unique_id %s",
                entity_entry.entity_id,
                conflict_entity_id,
                new_unique_id,
            )
            entity_registry.async_remove(entity_entry.entity_id)
            continue

        updates: dict[str, str] = {"new_unique_id": new_unique_id}
        if (
            not entity_registry.async_is_registered(target_entity_id)
            or target_entity_id == entity_entry.entity_id
        ):
            updates["new_entity_id"] = target_entity_id

        try:
            entity_registry.async_update_entity(entity_entry.entity_id, **updates)
        except ValueError as err:
            _LOGGER.warning(
                "Removing legacy presence entity %s after migration conflict: %s",
                entity_entry.entity_id,
                err,
            )
            entity_registry.async_remove(entity_entry.entity_id)


def _migrate_outdoor_temperature_config(config: dict[str, Any]) -> dict[str, Any]:
    """Return config migrated to the four-band outdoor temperature model."""
    migrated = dict(config)

    legacy_threshold = float(
        migrated.get(
            CONF_OUTDOOR_TEMP_THRESHOLD,
            DEFAULT_OUTDOOR_TEMP_VERY_COLD_THRESHOLD,
        )
    )

    if CONF_OUTDOOR_TEMP_VERY_COLD_THRESHOLD in migrated:
        very_cold_threshold = float(
            migrated.get(
                CONF_OUTDOOR_TEMP_VERY_COLD_THRESHOLD,
                DEFAULT_OUTDOOR_TEMP_VERY_COLD_THRESHOLD,
            )
        )
        cold_threshold = float(
            migrated.get(
                CONF_OUTDOOR_TEMP_THRESHOLD,
                max(DEFAULT_OUTDOOR_TEMP_THRESHOLD, very_cold_threshold + TEMPERATURE_STEP),
            )
        )
    else:
        very_cold_threshold = legacy_threshold
        cold_threshold = max(
            DEFAULT_OUTDOOR_TEMP_THRESHOLD,
            very_cold_threshold + TEMPERATURE_STEP,
        )
    cool_threshold = float(
        migrated.get(
            CONF_OUTDOOR_TEMP_COOL_THRESHOLD,
            max(DEFAULT_OUTDOOR_TEMP_COOL_THRESHOLD, cold_threshold + TEMPERATURE_STEP),
        )
    )

    if very_cold_threshold >= cold_threshold:
        cold_threshold = very_cold_threshold + TEMPERATURE_STEP
    if cool_threshold <= cold_threshold:
        cool_threshold = cold_threshold + TEMPERATURE_STEP

    migrated[CONF_OUTDOOR_TEMP_VERY_COLD_THRESHOLD] = very_cold_threshold
    migrated[CONF_OUTDOOR_TEMP_THRESHOLD] = cold_threshold
    migrated[CONF_OUTDOOR_TEMP_COOL_THRESHOLD] = cool_threshold

    schedules = migrated.get(CONF_SCHEDULES, [])
    migrated_schedules = []
    for schedule in schedules:
        migrated_schedule = dict(schedule)
        temp_condition = migrated_schedule.get(CONF_SCHEDULE_TEMP_CONDITION)
        if temp_condition == TEMP_CONDITION_COLD:
            migrated_schedule[CONF_SCHEDULE_TEMP_CONDITION] = TEMP_CONDITION_VERY_COLD
        elif temp_condition == TEMP_CONDITION_WARM:
            migrated_schedule[CONF_SCHEDULE_TEMP_CONDITION] = TEMP_CONDITION_COLD
        elif temp_condition is None:
            migrated_schedule[CONF_SCHEDULE_TEMP_CONDITION] = TEMP_CONDITION_ALWAYS
        migrated_schedules.append(migrated_schedule)
    migrated[CONF_SCHEDULES] = migrated_schedules

    return migrated


@callback
def _take_over_old_names(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """After a visit to 2.13.1: go on with the settings that were changed there."""
    updates = {key: new for key, old in (("data", dict(entry.data)), ("options", dict(entry.options)))
               if (new := from_old_names(old)) != old}
    if updates:
        hass.config_entries.async_update_entry(entry, **updates)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Heating Control from a config entry."""
    previous = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if previous is not None:
        await previous.async_retire_controllers()
    _take_over_old_names(hass, entry)
    coordinator = HeatingControlCoordinator(hass, entry)

    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = coordinator

    # Create device entry for this integration
    device_registry = dr.async_get(hass)
    device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.entry_id)},
        manufacturer="Heating Control",
        model="Smart Heating Schedule",
        name="Heating Control",
    )

    await _async_register_services(hass)
    if SUPPORTS_DASHBOARD_STRATEGY:
        await _async_register_ws_api(hass)
    # The outlook card is a plain custom element, needed by storage-mode dashboards too.
    await _async_setup_frontend(hass)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_on_unload(entry.add_update_listener(async_reload_entry))
    if trackers := coordinator.tracker_entities():
        entry.async_on_unload(async_track_state_change_event(
            hass, trackers, coordinator.note_tracker_answer))

    # Auto-create dashboard if it doesn't exist
    await _async_setup_dashboard(hass, entry)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        entry_store = hass.data.get(DOMAIN)
        if entry_store is not None:
            coordinator = entry_store.get(entry.entry_id)
            if coordinator is not None:
                await coordinator.async_retire_controllers()
            entry_store.pop(entry.entry_id, None)
            if not entry_store:
                await _async_unregister_services(hass)
                _teardown_frontend(hass)
                hass.data.pop(DOMAIN, None)

        # Remove auto-created dashboard on integration removal
        await _async_remove_dashboard(hass, entry)

    return unload_ok


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handle config entry options update by reloading the entry.

    If the coordinator's _soft_update_count is > 0, this was a "soft"
    toggle (schedule/device enable/disable) that doesn't require a full reload.
    """
    # Check if the coordinator is requesting to skip reload
    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if entry_data is not None:
        coordinator: HeatingControlCoordinator = entry_data
        if getattr(coordinator, "_soft_update_count", 0) > 0:
            _LOGGER.debug(
                "Skipping full reload - soft update (schedule/device toggle) in progress"
            )
            # No dashboard refresh needed - entities update via coordinator
            # and the dashboard strategy generates from live state
            return

    _LOGGER.info("Configuration updated, reloading Heating Control entry")
    await hass.config_entries.async_reload(entry.entry_id)

    # Trigger dashboard refresh to show updated configuration
    await _async_refresh_dashboard(hass, entry)


async def _async_setup_dashboard(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Auto-create a dashboard for easy access to heating controls."""
    generated_config: Optional[dict[str, Any]] = None

    if not SUPPORTS_DASHBOARD_STRATEGY:
        _LOGGER.debug(
            "Lovelace strategies unavailable; generating storage-mode dashboard for %s",
            entry.entry_id,
        )
        try:
            from .dashboard import HeatingControlDashboardStrategy

            strategy = HeatingControlDashboardStrategy(
                hass, {"entry_id": entry.entry_id}
            )
            generated_config = await strategy.async_generate()
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.warning(
                "Failed to generate fallback dashboard for entry %s: %s",
                entry.entry_id,
                err,
            )
            return
        if not isinstance(generated_config, dict) or "views" not in generated_config:
            _LOGGER.warning(
                "Generated fallback dashboard invalid for entry %s; skipping",
                entry.entry_id,
            )
            return

    dashboard_url = entry.data.get(DASHBOARD_CREATED_KEY)
    url_path = dashboard_url or DASHBOARD_URL_PATH_TEMPLATE.format(
        entry_id=entry.entry_id[:DASHBOARD_ENTRY_ID_LENGTH]
    )

    if not dashboard_url:
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, DASHBOARD_CREATED_KEY: url_path},
        )
        _LOGGER.info(
            "Preparing auto-generated '%s' dashboard at /%s",
            DASHBOARD_TITLE,
            url_path,
        )
    else:
        _LOGGER.debug("Dashboard already recorded at %s", url_path)

    try:
        await _async_register_lovelace_dashboard(
            hass,
            url_path,
            entry.entry_id,
            created_dashboard=dashboard_url is None,
            generated_config=generated_config,
        )
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.warning(
            "Failed to set up Lovelace dashboard (non-critical): %s",
            err,
        )


async def _async_setup_frontend(hass: HomeAssistant) -> None:
    """Expose frontend resources (dashboard strategy and the outlook card)."""
    if hass.data.get(FRONTEND_REGISTERED_KEY):
        return

    frontend_dir = Path(__file__).parent / "frontend"
    if not frontend_dir.exists():
        _LOGGER.debug(
            "Frontend directory %s is missing; skipping strategy asset registration",
            frontend_dir,
        )
        return

    if StaticPathConfig is None:
        _LOGGER.debug(
            "Static path registration unavailable; skipping strategy asset exposure"
        )
        return

    try:
        await hass.http.async_register_static_paths(
            [
                StaticPathConfig(
                    FRONTEND_STATIC_PATH,
                    str(frontend_dir),
                    cache_headers=False,
                )
            ]
        )
        if SUPPORTS_DASHBOARD_STRATEGY:
            frontend.add_extra_js_url(
                hass, f"{FRONTEND_STATIC_PATH}/{FRONTEND_STRATEGY_SCRIPT}?v=20261207-graph6"
            )
        frontend.add_extra_js_url(
            hass, f"{FRONTEND_STATIC_PATH}/{FRONTEND_OUTLOOK_SCRIPT}?v=2.14.1"
        )
        frontend.add_extra_js_url(
            hass, f"{FRONTEND_STATIC_PATH}/{FRONTEND_TOTAL_COST_SCRIPT}?v=2.14.1"
        )
    except Exception:  # pylint: disable=broad-except
        hass.data.pop(FRONTEND_REGISTERED_KEY, None)
        raise

    hass.data[FRONTEND_REGISTERED_KEY] = True


def _teardown_frontend(hass: HomeAssistant) -> None:
    """Remove registered frontend resources when no entries remain."""
    if not hass.data.pop(FRONTEND_REGISTERED_KEY, None):
        return

    if SUPPORTS_DASHBOARD_STRATEGY:
        frontend.remove_extra_js_url(
            hass, f"{FRONTEND_STATIC_PATH}/{FRONTEND_STRATEGY_SCRIPT}?v=20261207-graph6"
        )
    frontend.remove_extra_js_url(
        hass, f"{FRONTEND_STATIC_PATH}/{FRONTEND_OUTLOOK_SCRIPT}?v=2.14.1"
    )
    frontend.remove_extra_js_url(
        hass, f"{FRONTEND_STATIC_PATH}/{FRONTEND_TOTAL_COST_SCRIPT}?v=2.14.1"
    )


async def _async_register_ws_api(hass: HomeAssistant) -> None:
    """Register websocket handlers for dashboard generation."""
    if not SUPPORTS_DASHBOARD_STRATEGY:
        return

    if hass.data.get(WS_REGISTERED_KEY):
        return

    hass.data[WS_REGISTERED_KEY] = True

    @websocket_api.websocket_command(
        {
            vol.Required("type"): f"{DOMAIN}/generate_dashboard",
            vol.Optional("config", default={}): dict,
        }
    )
    @websocket_api.async_response
    async def websocket_generate_dashboard(
        hass: HomeAssistant,
        connection: websocket_api.ActiveConnection,
        msg: dict[str, Any],
    ) -> None:
        """Return the generated dashboard for the requested config."""
        config: dict[str, Any] = dict(msg["config"] or {})
        config.pop("type", None)
        from .dashboard import HeatingControlDashboardStrategy

        strategy = HeatingControlDashboardStrategy(hass, config)

        try:
            dashboard_config = await strategy.async_generate()
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.error(
                "Failed to generate Heating Control dashboard via websocket: %s",
                err,
                exc_info=True,
            )
            connection.send_error(
                msg["id"], "dashboard_generation_failed", str(err)
            )
            return

        connection.send_result(msg["id"], dashboard_config)

    try:
        websocket_api.async_register_command(hass, websocket_generate_dashboard)
    except Exception:  # pylint: disable=broad-except
        hass.data.pop(WS_REGISTERED_KEY, None)
        raise


async def _async_register_lovelace_dashboard(
    hass: HomeAssistant,
    url_path: str,
    entry_id: str,
    *,
    created_dashboard: bool,
    generated_config: Optional[dict[str, Any]] = None,
) -> None:
    """Ensure the auto-created dashboard is registered with Lovelace."""
    from homeassistant.components.lovelace import dashboard as lovelace_dashboard
    from homeassistant.components.lovelace import const as lovelace_const

    lovelace_data = hass.data.get(lovelace_const.LOVELACE_DATA)
    if lovelace_data is None:
        _LOGGER.debug(
            "Lovelace not initialised; skipping dashboard registration for %s",
            url_path,
        )
        return

    try:
        dashboards_collection = lovelace_dashboard.DashboardsCollection(hass)
        await dashboards_collection.async_load()
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.warning(
            "Unable to load Lovelace dashboards; skipping auto-registration: %s",
            err,
        )
        return

    desired_fields = {
        lovelace_const.CONF_TITLE: DASHBOARD_TITLE,
        lovelace_const.CONF_ICON: DASHBOARD_ICON,
        lovelace_const.CONF_SHOW_IN_SIDEBAR: True,
        lovelace_const.CONF_REQUIRE_ADMIN: False,
    }

    dashboard_item: Optional[dict[str, Any]] = None
    existing_item_id: Optional[str] = None
    for item in dashboards_collection.data.values():
        if item.get(lovelace_const.CONF_URL_PATH) == url_path:
            dashboard_item = item
            existing_item_id = item["id"]
            break

    created_item = False
    if dashboard_item is None:
        try:
            dashboard_item = await dashboards_collection.async_create_item(
                {
                    lovelace_const.CONF_URL_PATH: url_path,
                    lovelace_const.CONF_TITLE: DASHBOARD_TITLE,
                    lovelace_const.CONF_ICON: DASHBOARD_ICON,
                    lovelace_const.CONF_SHOW_IN_SIDEBAR: True,
                    lovelace_const.CONF_REQUIRE_ADMIN: False,
                    lovelace_const.CONF_ALLOW_SINGLE_WORD: True,
                }
            )
            _LOGGER.debug("Created Lovelace dashboard entry for %s", url_path)
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.warning(
                "Could not create Lovelace dashboard entry for %s: %s",
                url_path,
                err,
            )
            return
        created_item = True
        existing_item_id = dashboard_item["id"]
    else:
        updates: dict[str, Any] = {
            key: value
            for key, value in desired_fields.items()
            if dashboard_item.get(key) != value
        }
        if updates:
            try:
                dashboard_item = await dashboards_collection.async_update_item(
                    existing_item_id, updates
                )
                _LOGGER.debug(
                    "Updated Lovelace dashboard metadata for %s with %s",
                    url_path,
                    updates,
                )
            except Exception as err:  # pylint: disable=broad-except
                _LOGGER.warning(
                    "Could not update Lovelace dashboard entry for %s: %s",
                    url_path,
                    err,
                )

    if dashboard_item is None:
        return

    existing_dashboard = lovelace_data.dashboards.get(url_path)
    if isinstance(existing_dashboard, lovelace_dashboard.LovelaceStorage):
        existing_dashboard.config = dashboard_item
        dashboard_store = existing_dashboard
    else:
        dashboard_store = lovelace_dashboard.LovelaceStorage(hass, dashboard_item)
        lovelace_data.dashboards[url_path] = dashboard_store

    if generated_config is None:
        desired_config: dict[str, Any] = {
            "strategy": {
                "type": f"custom:{DOMAIN}-smart-heating",
                "entry_id": entry_id,
            }
        }
    else:
        desired_config = generated_config
    should_save_config = True

    try:
        current_config = await dashboard_store.async_load(False)
    except lovelace_dashboard.ConfigNotFound:
        current_config = None
    except HomeAssistantError as err:  # pylint: disable=broad-except
        _LOGGER.debug(
            "Lovelace dashboard '%s' config not yet available (%s), overwriting",
            url_path,
            err,
        )
        current_config = None

    if isinstance(current_config, dict):
        if current_config == desired_config:
            should_save_config = False
        else:
            _LOGGER.debug(
                "Replacing Lovelace dashboard '%s' config with Heating Control strategy",
                url_path,
            )

    if should_save_config:
        await dashboard_store.async_save(desired_config)
        _LOGGER.debug("Saved strategy config for Lovelace dashboard '%s'", url_path)

    panel_kwargs = {
        "frontend_url_path": url_path,
        "require_admin": dashboard_item.get(
            lovelace_const.CONF_REQUIRE_ADMIN, False
        ),
        "config": {"mode": lovelace_const.MODE_STORAGE},
        "update": not created_item,
    }

    if dashboard_item.get(lovelace_const.CONF_SHOW_IN_SIDEBAR, True):
        panel_kwargs["sidebar_title"] = dashboard_item.get(
            lovelace_const.CONF_TITLE, DASHBOARD_TITLE
        )
        panel_kwargs["sidebar_icon"] = dashboard_item.get(
            lovelace_const.CONF_ICON, DASHBOARD_ICON
        )

    try:
        frontend.async_register_built_in_panel(
            hass,
            lovelace_const.DOMAIN,
            **panel_kwargs,
        )
    except ValueError as err:
        _LOGGER.debug(
            "Panel registration skipped for %s (likely already registered): %s",
            url_path,
            err,
        )
        return

    if created_dashboard or created_item:
        _LOGGER.info("Registered Lovelace dashboard at /%s", url_path)
    else:
        _LOGGER.debug("Ensured Lovelace dashboard is registered at /%s", url_path)


async def _async_remove_dashboard(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove auto-created dashboard when integration is uninstalled."""
    dashboard_url = entry.data.get(DASHBOARD_CREATED_KEY)

    if not dashboard_url:
        # No dashboard was auto-created
        return

    try:
        await hass.async_add_executor_job(
            _remove_dashboard_sync,
            hass,
            dashboard_url,
        )
        _LOGGER.info("Removed auto-created dashboard at /%s", dashboard_url)
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.warning("Failed to remove dashboard (non-critical): %s", err)


def _remove_dashboard_sync(hass: HomeAssistant, url_path: str) -> None:
    """Remove dashboard file synchronously (runs in executor)."""
    storage_dir = Path(hass.config.path(".storage"))
    dashboard_file = storage_dir / f"lovelace.{url_path}"

    if dashboard_file.exists():
        dashboard_file.unlink()
        _LOGGER.debug("Removed dashboard file: %s", dashboard_file)


async def _async_refresh_dashboard(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Trigger dashboard refresh after configuration changes."""
    dashboard_url = entry.data.get(DASHBOARD_CREATED_KEY)

    if not dashboard_url:
        _LOGGER.debug("No dashboard URL found for entry %s, skipping refresh", entry.entry_id)
        return

    try:
        # Fire event to notify frontend that dashboard should be refreshed
        hass.bus.async_fire(
            "lovelace_updated",
            {"url_path": dashboard_url},
        )
        _LOGGER.debug("Fired lovelace_updated event for dashboard %s", dashboard_url)

        # Also fire a custom event for any listeners
        hass.bus.async_fire(
            f"{DOMAIN}_dashboard_updated",
            {
                "entry_id": entry.entry_id,
                "dashboard_url": dashboard_url,
            },
        )
        _LOGGER.info("Dashboard refresh triggered for %s", dashboard_url)
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.warning("Failed to trigger dashboard refresh (non-critical): %s", err)


async def _async_register_services(hass: HomeAssistant) -> None:
    """Register integration services once."""
    if hass.data.get(SERVICES_REGISTERED_KEY):
        return

    async def async_handle_manual_override(call: ServiceCall) -> None:
        coordinator = _resolve_coordinator_for_service(hass, call.data.get(ATTR_ENTRY_ID))
        try:
            await coordinator.async_set_manual_override(call.data['entity_id'], call.data['duration_seconds'])
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err

    hass.services.async_register(DOMAIN, 'set_manual_override', async_handle_manual_override,
        schema=vol.Schema({vol.Optional(ATTR_ENTRY_ID): cv.string,
                           vol.Required('entity_id'): cv.entity_id,
                           vol.Required('duration_seconds'): vol.All(vol.Coerce(int), vol.Range(min=0, max=7200))}))

    async def async_handle_set_schedule_enabled(call: ServiceCall) -> None:
        """Enable or disable a Heating Control schedule."""
        entry_id: Optional[str] = call.data.get(ATTR_ENTRY_ID)
        schedule_id: Optional[str] = call.data.get(ATTR_SCHEDULE_ID)
        schedule_name: Optional[str] = call.data.get(ATTR_SCHEDULE_NAME)
        enabled: bool = call.data[CONF_SCHEDULE_ENABLED]

        if not schedule_id and not schedule_name:
            raise HomeAssistantError("Provide either schedule_id or schedule_name")

        coordinator = _resolve_coordinator_for_service(hass, entry_id)

        try:
            await coordinator.async_set_schedule_enabled(
                schedule_id=schedule_id,
                schedule_name=schedule_name,
                enabled=enabled,
            )
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err

    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_SCHEDULE_ENABLED,
        async_handle_set_schedule_enabled,
        schema=SET_SCHEDULE_SCHEMA,
    )

    async def async_handle_set_relative_heat_ratio(call: ServiceCall) -> None:
        """Validate and persist the active relative heat-price ratio policy."""
        coordinator = _resolve_coordinator_for_service(hass, call.data.get(ATTR_ENTRY_ID))
        try:
            await coordinator.async_set_relative_heat_ratio(
                mode=call.data.get("mode"),
                zone_groups=call.data.get("zone_groups"),
                allowed_ratios=call.data.get("allowed_ratios"),
                cop_uncertainty=call.data.get("cop_uncertainty"),
                gas_efficiency_uncertainty=call.data.get("gas_efficiency_uncertainty"),
            )
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err

    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_RELATIVE_HEAT_RATIO,
        async_handle_set_relative_heat_ratio,
        schema=SET_RELATIVE_HEAT_RATIO_SCHEMA,
    )
    hass.data[SERVICES_REGISTERED_KEY] = True


async def _async_unregister_services(hass: HomeAssistant) -> None:
    """Remove integration services when no entries remain."""
    if not hass.data.get(SERVICES_REGISTERED_KEY):
        return

    if hass.services.has_service(DOMAIN, SERVICE_SET_SCHEDULE_ENABLED):
        hass.services.async_remove(DOMAIN, SERVICE_SET_SCHEDULE_ENABLED)

    if hass.services.has_service(DOMAIN, SERVICE_SET_RELATIVE_HEAT_RATIO):
        hass.services.async_remove(DOMAIN, SERVICE_SET_RELATIVE_HEAT_RATIO)

    if hass.services.has_service(DOMAIN, 'set_manual_override'):
        hass.services.async_remove(DOMAIN, 'set_manual_override')
    hass.data.pop(SERVICES_REGISTERED_KEY, None)


def _resolve_coordinator_for_service(
    hass: HomeAssistant, entry_id: Optional[str]
) -> HeatingControlCoordinator:
    """Return the coordinator to use for a service call."""
    domain_data = hass.data.get(DOMAIN)

    if not domain_data:
        raise HomeAssistantError("No Heating Control entries are configured")

    if entry_id:
        coordinator = domain_data.get(entry_id)
        if coordinator is None:
            raise HomeAssistantError(
                f"Heating Control entry '{entry_id}' was not found"
            )
        return coordinator

    if len(domain_data) == 1:
        return next(iter(domain_data.values()))

    raise HomeAssistantError(
        "Multiple Heating Control entries exist; set entry_id in the service call"
    )
