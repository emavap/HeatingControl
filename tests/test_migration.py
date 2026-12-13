"""Tests for config entry migration logic in __init__.py."""

import pytest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch, call

from custom_components.heating_control import (
    _migrate_outdoor_temperature_config,
    _migrate_presence_entity_registry,
    async_migrate_entry,
)
from custom_components.heating_control.const import (
    BINARY_SENSOR_EVERYONE_AWAY,
    BINARY_SENSOR_PRESENCE,
    CONF_OUTDOOR_TEMP_COOL_THRESHOLD,
    CONF_SCHEDULES,
    CONF_SCHEDULE_TEMP_CONDITION,
    CONF_OUTDOOR_TEMP_THRESHOLD,
    CONF_OUTDOOR_TEMP_VERY_COLD_THRESHOLD,
    TEMP_CONDITION_ALWAYS,
    TEMP_CONDITION_COLD,
    TEMP_CONDITION_VERY_COLD,
    TEMP_CONDITION_WARM,
)


def _make_config_entry(
    entry_id: str = "test_entry_01",
    version: int = 2,
    minor_version: int = 1,
) -> SimpleNamespace:
    """Create a mock ConfigEntry with version info."""
    return SimpleNamespace(
        entry_id=entry_id,
        version=version,
        minor_version=minor_version,
        data={},
        options={},
    )


def _make_registry_entry(
    entity_id: str,
    unique_id: str,
    config_entry_id: str = "test_entry_01",
    domain: str = "binary_sensor",
    platform: str = "heating_control",
) -> SimpleNamespace:
    """Create a mock entity registry RegistryEntry."""
    return SimpleNamespace(
        entity_id=entity_id,
        unique_id=unique_id,
        config_entry_id=config_entry_id,
        domain=domain,
        platform=platform,
        id=f"reg_{unique_id}",
    )


# ============================================================================
# VERSION 1 → REJECTED
# ============================================================================


@pytest.mark.asyncio
async def test_version_1_rejected():
    """Version 1 config entries are incompatible and should be rejected."""
    entry = _make_config_entry(version=1, minor_version=0)
    hass = MagicMock()

    result = await async_migrate_entry(hass, entry)

    assert result is False


# ============================================================================
# VERSION 2.1 → 2.2: ENTITY RENAME
# ============================================================================


@pytest.mark.asyncio
async def test_migration_2_1_to_2_2_renames_presence_entity():
    """Migration from 2.1 should rename presence entity and persist thresholds."""
    entry = _make_config_entry(version=2, minor_version=1)
    hass = MagicMock()
    registry = MagicMock()
    registry.async_is_registered.return_value = False
    registry.async_get_entity_id.return_value = None
    registry.entities.get_entries_for_config_entry_id.return_value = [
        _make_registry_entry(
            entity_id="binary_sensor.heating_control_everyone_away",
            unique_id=f"{entry.entry_id}_{BINARY_SENSOR_EVERYONE_AWAY}",
        )
    ]

    with patch(
        "custom_components.heating_control.er.async_get",
        return_value=registry,
    ):
        result = await async_migrate_entry(hass, entry)

    assert result is True

    update_calls = hass.config_entries.async_update_entry.call_args_list
    assert update_calls[0] == call(entry, minor_version=2)
    assert update_calls[1] == call(
        entry,
        minor_version=4,
        data={
            "source_selection_mode": "legacy_temperature",
            "gas_conversion": {},
            "device_economics": {},
            "relative_heat_ratio": {},
            "price_policies": {"sensor.gas_price": {"mode": "fixed_declared"}},
            "gas_price_entity": "sensor.gas_price",
            "electricity_price_entity": "sensor.electricity_planner_current_electricity_price",
            CONF_OUTDOOR_TEMP_VERY_COLD_THRESHOLD: 5.0,
            CONF_OUTDOOR_TEMP_THRESHOLD: 18.0,
            CONF_OUTDOOR_TEMP_COOL_THRESHOLD: 25.0,
            CONF_SCHEDULES: [],
        },
    )

    registry.async_update_entity.assert_called_once_with(
        "binary_sensor.heating_control_everyone_away",
        new_unique_id=f"{entry.entry_id}_{BINARY_SENSOR_PRESENCE}",
        new_entity_id="binary_sensor.heating_control_presence",
    )


@pytest.mark.asyncio
async def test_migration_2_1_to_2_2_skips_entity_id_rename_when_target_exists():
    """Migration should keep going if the target entity_id is already registered."""
    entry = _make_config_entry(version=2, minor_version=1)
    hass = MagicMock()
    registry = MagicMock()
    registry.async_is_registered.return_value = True
    registry.async_get_entity_id.return_value = None
    registry.entities.get_entries_for_config_entry_id.return_value = [
        _make_registry_entry(
            entity_id="binary_sensor.heating_control_everyone_away",
            unique_id=f"{entry.entry_id}_{BINARY_SENSOR_EVERYONE_AWAY}",
        )
    ]

    with patch(
        "custom_components.heating_control.er.async_get",
        return_value=registry,
    ):
        result = await async_migrate_entry(hass, entry)

    assert result is True
    registry.async_update_entity.assert_called_once_with(
        "binary_sensor.heating_control_everyone_away",
        new_unique_id=f"{entry.entry_id}_{BINARY_SENSOR_PRESENCE}",
    )


@pytest.mark.asyncio
async def test_migration_2_1_to_2_2_removes_duplicate_legacy_presence_entry():
    """Migration should remove the stale legacy entity when the new unique_id already exists."""
    entry = _make_config_entry(version=2, minor_version=1)
    hass = MagicMock()
    registry = MagicMock()
    registry.async_is_registered.return_value = True
    registry.async_get_entity_id.return_value = "binary_sensor.heating_control_presence"
    registry.entities.get_entries_for_config_entry_id.return_value = [
        _make_registry_entry(
            entity_id="binary_sensor.heating_control_everyone_away",
            unique_id=f"{entry.entry_id}_{BINARY_SENSOR_EVERYONE_AWAY}",
        )
    ]

    with patch(
        "custom_components.heating_control.er.async_get",
        return_value=registry,
    ):
        result = await async_migrate_entry(hass, entry)

    assert result is True
    registry.async_remove.assert_called_once_with(
        "binary_sensor.heating_control_everyone_away"
    )


@pytest.mark.asyncio
async def test_migration_2_1_to_2_2_ignores_other_entities():
    """Migration should ignore unrelated registry entries."""
    entry = _make_config_entry(version=2, minor_version=1)
    hass = MagicMock()
    registry = MagicMock()
    registry.entities.get_entries_for_config_entry_id.return_value = [
        _make_registry_entry(
            entity_id="binary_sensor.heating_control_schedule_abc123",
            unique_id="test_entry_01_schedule_abc123",
        ),
        _make_registry_entry(
            entity_id="binary_sensor.heating_control_device_bedroom",
            unique_id="test_entry_01_device_bedroom",
        ),
        _make_registry_entry(
            entity_id="switch.heating_control_master",
            unique_id="test_entry_01_master_enabled",
            domain="switch",
            platform="heating_control",
        ),
    ]

    with patch("custom_components.heating_control.er.async_get", return_value=registry):
        await async_migrate_entry(hass, entry)

    registry.async_update_entity.assert_not_called()
    registry.async_remove.assert_not_called()


@pytest.mark.asyncio
async def test_migration_2_1_to_2_2_no_matching_entity():
    """Migration should succeed even if the old entity doesn't exist."""
    entry = _make_config_entry(version=2, minor_version=1)
    hass = MagicMock()
    registry = MagicMock()
    registry.entities.get_entries_for_config_entry_id.return_value = []

    with patch("custom_components.heating_control.er.async_get", return_value=registry):
        result = await async_migrate_entry(hass, entry)

    # Migration should still succeed
    assert result is True

    update_calls = hass.config_entries.async_update_entry.call_args_list
    assert update_calls[0] == call(entry, minor_version=2)
    assert update_calls[1] == call(
        entry,
        minor_version=4,
        data={
            "source_selection_mode": "legacy_temperature",
            "gas_conversion": {},
            "device_economics": {},
            "relative_heat_ratio": {},
            "price_policies": {"sensor.gas_price": {"mode": "fixed_declared"}},
            "gas_price_entity": "sensor.gas_price",
            "electricity_price_entity": "sensor.electricity_planner_current_electricity_price",
            CONF_OUTDOOR_TEMP_VERY_COLD_THRESHOLD: 5.0,
            CONF_OUTDOOR_TEMP_THRESHOLD: 18.0,
            CONF_OUTDOOR_TEMP_COOL_THRESHOLD: 25.0,
            CONF_SCHEDULES: [],
        },
    )

    registry.async_update_entity.assert_not_called()
    registry.async_remove.assert_not_called()


# ============================================================================
# ALREADY AT VERSION 2.3 → NO MIGRATION
# ============================================================================


@pytest.mark.asyncio
async def test_already_at_2_4_no_migration():
    """Config entry already at 2.3 should not trigger any migration."""
    entry = _make_config_entry(version=2, minor_version=4)
    hass = MagicMock()
    result = await async_migrate_entry(hass, entry)

    assert result is True
    hass.config_entries.async_update_entry.assert_not_called()


@pytest.mark.asyncio
async def test_future_minor_version_no_migration():
    """Config entry at a future minor version should not trigger migration."""
    entry = _make_config_entry(version=2, minor_version=4)
    hass = MagicMock()
    result = await async_migrate_entry(hass, entry)

    assert result is True
    hass.config_entries.async_update_entry.assert_not_called()


# ============================================================================
# EDGE CASES
# ============================================================================


@pytest.mark.asyncio
async def test_migration_passes_correct_entry_id():
    """Migration should look up registry entries using the config entry ID."""
    entry = _make_config_entry(
        entry_id="my_custom_entry_id", version=2, minor_version=1
    )
    hass = MagicMock()
    registry = MagicMock()
    registry.entities.get_entries_for_config_entry_id.return_value = []

    with patch("custom_components.heating_control.er.async_get", return_value=registry):
        await async_migrate_entry(hass, entry)

    registry.entities.get_entries_for_config_entry_id.assert_called_once_with(
        "my_custom_entry_id"
    )


@pytest.mark.asyncio
async def test_migration_uses_entry_id_in_unique_ids():
    """Migration should derive new unique IDs from the actual entry_id."""
    custom_entry_id = "01ABCDEF"
    entry = _make_config_entry(entry_id=custom_entry_id, version=2, minor_version=1)
    hass = MagicMock()
    registry = MagicMock()
    registry.async_get_entity_id.return_value = None
    registry.async_is_registered.return_value = False
    registry.entities.get_entries_for_config_entry_id.return_value = [
        _make_registry_entry(
            entity_id="binary_sensor.heating_control_everyone_away",
            unique_id=f"{custom_entry_id}_{BINARY_SENSOR_EVERYONE_AWAY}",
        )
    ]

    with patch(
        "custom_components.heating_control.er.async_get",
        return_value=registry,
    ):
        await async_migrate_entry(hass, entry)

    registry.async_update_entity.assert_called_once_with(
        "binary_sensor.heating_control_everyone_away",
        new_unique_id=f"{custom_entry_id}_{BINARY_SENSOR_PRESENCE}",
        new_entity_id="binary_sensor.heating_control_presence",
    )


def test_migrate_presence_entity_registry_removes_legacy_entry_when_update_conflicts():
    """Unexpected registry conflicts should not abort migration."""
    registry = MagicMock()
    registry.async_get_entity_id.return_value = None
    registry.async_is_registered.return_value = False
    registry.async_update_entity.side_effect = ValueError(
        "Unique id 'entry_presence' is already in use"
    )
    registry.entities.get_entries_for_config_entry_id.return_value = [
        _make_registry_entry(
            entity_id="binary_sensor.heating_control_everyone_away",
            unique_id="entry_everyone_away",
        )
    ]
    hass = MagicMock()

    with patch("custom_components.heating_control.er.async_get", return_value=registry):
        _migrate_presence_entity_registry(hass, "entry")

    registry.async_remove.assert_called_once_with(
        "binary_sensor.heating_control_everyone_away"
    )


def test_migrate_outdoor_temperature_config_preserves_existing_new_thresholds():
    """Existing four-band threshold values should be preserved while filling missing ones."""
    migrated = _migrate_outdoor_temperature_config(
        {
            CONF_OUTDOOR_TEMP_THRESHOLD: 12.0,
            CONF_OUTDOOR_TEMP_VERY_COLD_THRESHOLD: -3.0,
        }
    )

    assert migrated[CONF_OUTDOOR_TEMP_VERY_COLD_THRESHOLD] == -3.0
    assert migrated[CONF_OUTDOOR_TEMP_THRESHOLD] == 12.0
    assert migrated[CONF_OUTDOOR_TEMP_COOL_THRESHOLD] == 25.0


def test_migrate_outdoor_temperature_config_reclassifies_legacy_threshold_and_conditions():
    """Legacy two-band config should map onto very_cold/cold/mild/warm bands."""
    migrated = _migrate_outdoor_temperature_config(
        {
            CONF_OUTDOOR_TEMP_THRESHOLD: 5.0,
            CONF_SCHEDULES: [
                {"id": "legacy-1", "name": "Legacy Schedule"},
                {
                    "id": "legacy-2",
                    "name": "Legacy Warm",
                    CONF_SCHEDULE_TEMP_CONDITION: TEMP_CONDITION_WARM,
                },
                {
                    "id": "legacy-3",
                    "name": "Legacy Cold",
                    CONF_SCHEDULE_TEMP_CONDITION: TEMP_CONDITION_COLD,
                },
            ],
        }
    )

    assert migrated[CONF_OUTDOOR_TEMP_VERY_COLD_THRESHOLD] == 5.0
    assert migrated[CONF_OUTDOOR_TEMP_THRESHOLD] == 18.0
    assert migrated[CONF_OUTDOOR_TEMP_COOL_THRESHOLD] == 25.0

    schedules = migrated[CONF_SCHEDULES]
    assert schedules[0][CONF_SCHEDULE_TEMP_CONDITION] == TEMP_CONDITION_ALWAYS
    assert schedules[1][CONF_SCHEDULE_TEMP_CONDITION] == TEMP_CONDITION_COLD
    assert schedules[2][CONF_SCHEDULE_TEMP_CONDITION] == TEMP_CONDITION_VERY_COLD


@pytest.mark.asyncio
async def test_migration_2_2_to_2_3_persists_thresholds_in_options():
    """Threshold migration should update options when the entry uses options storage."""
    entry = _make_config_entry(version=2, minor_version=2)
    entry.options = {CONF_OUTDOOR_TEMP_THRESHOLD: 8.0}
    entry.data = {CONF_OUTDOOR_TEMP_THRESHOLD: 5.0}
    hass = MagicMock()

    result = await async_migrate_entry(hass, entry)

    assert result is True
    hass.config_entries.async_update_entry.assert_called_once_with(
        entry,
        minor_version=4,
        data={
            CONF_OUTDOOR_TEMP_THRESHOLD: 5.0,
            "source_selection_mode": "legacy_temperature",
            "gas_conversion": {},
            "device_economics": {},
            "relative_heat_ratio": {},
            "price_policies": {"sensor.gas_price": {"mode": "fixed_declared"}},
            "gas_price_entity": "sensor.gas_price",
            "electricity_price_entity": "sensor.electricity_planner_current_electricity_price",
        },
        options={
            "source_selection_mode": "legacy_temperature",
            "gas_conversion": {},
            "device_economics": {},
            "relative_heat_ratio": {},
            "price_policies": {"sensor.gas_price": {"mode": "fixed_declared"}},
            "gas_price_entity": "sensor.gas_price",
            "electricity_price_entity": "sensor.electricity_planner_current_electricity_price",
            CONF_OUTDOOR_TEMP_THRESHOLD: 18.0,
            CONF_OUTDOOR_TEMP_VERY_COLD_THRESHOLD: 8.0,
            CONF_OUTDOOR_TEMP_COOL_THRESHOLD: 25.0,
            CONF_SCHEDULES: [],
        },
    )
