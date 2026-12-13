"""Isolated HA runtime: real config/options flow managers, no production or device setup.

The temporary Home Assistant instance has no climate entities, no services and
never sets the integration up (entry setup is stubbed), so no coordinator or
controller can run and no hardware can be commanded.
"""

import tempfile
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from homeassistant import config_entries, loader
from homeassistant.core import HomeAssistant

import json

STRINGS = json.loads((Path(__file__).parents[1] / "custom_components/heating_control/strings.json").read_text())


def covered(result, kind):
    """Every field of a shown economics form must have a UI label in strings.json."""
    if result.get("type") != "form" or result["step_id"] not in (
            "economic_prices", "gas_conversion", "device_economics", "economic_zone", "economic_zone_add"):
        return result
    labels = STRINGS[kind]["step"][result["step_id"]]["data"]
    missing = {str(k) for k in result["data_schema"].schema} - set(labels)
    assert not missing, (result["step_id"], missing)
    return result


GAS, HP = "climate.staging_gas", "climate.staging_hp"


async def make_hass(directory):
    hass = HomeAssistant(directory)
    hass.config.components.add("persistent_notification")
    (Path(directory) / "custom_components").symlink_to(
        Path(__file__).parents[1] / "custom_components", target_is_directory=True
    )
    loader.async_setup(hass)
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    hass.config_entries.async_setup = AsyncMock(return_value=True)  # never set up the integration
    return hass


class Checked:
    def __init__(self, mgr, kind):
        self.mgr, self.kind = mgr, kind

    async def async_configure(self, fid, data):
        return covered(await self.mgr.async_configure(fid, data), self.kind)

    async def async_init(self, *a, **k):
        return covered(await self.mgr.async_init(*a, **k), self.kind)


async def stop(hass):
    await hass.async_stop()
    hass.import_executor.shutdown(wait=True)


async def prices_and_devices(mgr, fid, result):
    """economic_prices -> gas_conversion -> device models for both climate devices."""
    assert result["step_id"] == "economic_prices"
    result = await mgr.async_configure(fid, {
        "source_selection_mode": "economic",
        "gas_price_entity": "sensor.gas_price", "electricity_price_entity": "sensor.price",
        "policy_gas": "fixed_declared", "policy_electricity": "interval_dynamic",
        "policy_gas_max_age": 7200, "policy_electricity_max_age": 7200,
    })
    assert result["step_id"] == "gas_conversion"
    return result


@pytest.mark.asyncio
async def test_real_flow_roundtrip_with_typed_conversion_and_zone():
    with tempfile.TemporaryDirectory(prefix="heating-ha-staging-") as directory:
        hass = await make_hass(directory)
        try:
            mgr = Checked(hass.config_entries.flow, "config")
            result = await mgr.async_init("heating_control", context={"source": config_entries.SOURCE_USER})
            fid = result["flow_id"]
            result = await mgr.async_configure(fid, {"automatic_heating_enabled": True, "outdoor_temp_sensor": "sensor.staging_temperature"})
            assert result["step_id"] == "select_devices"
            result = await mgr.async_configure(fid, {"climate_devices": [GAS, HP]})
            result = await prices_and_devices(mgr, fid, result)
            # Invalid physical value stays on the typed form with an error.
            bad = await mgr.async_configure(fid, {
                "mode": "physical", "gas_family": "H", "direct_factor": 11.4856, "pressure_kind": "absolute",
                "pressure_mbar": 21, "atmospheric_pressure_mbar": 1013.25, "temperature_c": 15,
                "compressibility_ratio": 1.0, "reference_pressure_mbar": 1013.25, "reference_temperature_c": 0})
            assert bad["step_id"] == "gas_conversion" and bad["errors"]["base"] == "invalid_gas_conversion"
            result = await mgr.async_configure(fid, {
                "mode": "physical", "gas_family": "H", "direct_factor": 11.4856, "gross_calorific_value": 11.4,
                "pressure_kind": "gauge", "pressure_mbar": 21, "atmospheric_pressure_mbar": 1013.25,
                "temperature_c": 15, "compressibility_ratio": 1.0, "reference_pressure_mbar": 1013.25,
                "reference_temperature_c": 0})
            assert result["step_id"] == "device_economics"
            result = await mgr.async_configure(fid, {"heat_source": "gas", "efficiency_percent": 90})
            result = await mgr.async_configure(fid, {"heat_source": "heat_pump", "cop": 3.5,
                                                     "cop_source": "midea_proxy_unverified", "efficiency_percent": 100})
            assert result["step_id"] == "add_schedule"
            result = await mgr.async_configure(fid, {"add_schedule": True})
            assert result["step_id"] == "schedule_config"
            result = await mgr.async_configure(fid, {
                "name": "Comfort", "device_entities": [GAS, HP], "enabled": True,
                "hvac_mode": "heat", "temperature": 20.5, "fan_mode": "auto"})
            assert result["step_id"] == "add_schedule", result.get("errors")
            result = await mgr.async_configure(fid, {"add_schedule": False})
            assert result["step_id"] == "economic_zone_add"
            result = await mgr.async_configure(fid, {"add_another": True})
            assert result["step_id"] == "economic_zone"
            zone = {"name": "living", "gas_member": GAS, "hp_member": HP, "exclusive_zone_control": True,
                    "comfort_ignores_outdoor_band": True, "cop_mild": 3.5, "cop_warm": 4.5,
                    "min_dwell_seconds": 1800, "confirm_savings_seconds": 300, "relative_margin": 0.1,
                    "absolute_margin": 0.005, "cop_uncertainty": 0.25, "manual_override_seconds": 7200}
            schedule_id = next(k for k in result["data_schema"].schema if k == "comfort_schedule_id").default()
            # Safety declarations are mandatory: rejected zone keeps the form with a reason.
            rejected = await mgr.async_configure(fid, {**zone, "comfort_schedule_id": schedule_id,
                                                       "exclusive_zone_control": False})
            assert rejected["step_id"] == "economic_zone" and rejected["errors"]["base"] == "invalid_zone"
            result = await mgr.async_configure(fid, {**zone, "comfort_schedule_id": schedule_id})
            assert result["step_id"] == "economic_zone_add"
            result = await mgr.async_configure(fid, {"add_another": False})
            assert result["type"] == "create_entry"
            entry = hass.config_entries.async_entries("heating_control")[0]
            data = entry.data
            assert data["source_selection_mode"] == "economic"
            assert data["gas_conversion"]["mode"] == "physical" and data["gas_conversion"]["gross_calorific_value"] == 11.4
            assert data["device_economics"][GAS] == {"heat_source": "gas", "efficiency": 0.9}
            assert data["device_economics"][HP]["cop"] == 3.5
            z = data["economic_zones"]["living"]
            assert z["members"] == [GAS, HP] and z["cop_by_band"] == {"mild": 3.5, "warm": 4.5}
            assert z["heat_pump_capable_bands"] == ["mild", "warm"] and z["comfort_schedule_id"] == schedule_id
            assert hass.services.has_service("climate", "set_hvac_mode") is False  # nothing could be commanded

            # ---- options flow edit/clear roundtrip on the persisted entry ----
            opts = Checked(hass.config_entries.options, "options")
            result = await opts.async_init(entry.entry_id)
            fid = result["flow_id"]
            result = await opts.async_configure(fid, {"automatic_heating_enabled": True})
            result = await opts.async_configure(fid, {"climate_devices": [GAS, HP]})
            assert result["step_id"] == "economic_prices"
            result = await opts.async_configure(fid, {
                "source_selection_mode": "observe", "gas_price_entity": "sensor.gas_price",
                "electricity_price_entity": "sensor.price", "policy_gas": "fixed_declared",
                "policy_electricity": "interval_dynamic", "policy_gas_max_age": 7200, "policy_electricity_max_age": 7200})
            assert result["step_id"] == "gas_conversion"
            defaults = {str(k): k.default() for k in result["data_schema"].schema if hasattr(k, "default") and callable(k.default)}
            assert defaults["mode"] == "physical" and defaults["pressure_mbar"] == 21  # edit shows stored values
            result = await opts.async_configure(fid, {**{k: v for k, v in defaults.items()}, "mode": "calibrated_invoice"})
            assert result["step_id"] == "device_economics"
            result = await opts.async_configure(fid, {"heat_source": "gas", "efficiency_percent": 92})
            result = await opts.async_configure(fid, {"heat_source": "heat_pump", "cop": 3.5, "cop_source": "user_estimate",
                                                      "efficiency_percent": 100})
            while result["step_id"] == "configure_device_off_temps":
                result = await opts.async_configure(fid, {})
            assert result["step_id"] == "manage_schedules"
            result = await opts.async_configure(fid, {"action": "done"})
            assert result["step_id"] == "economic_zone"  # mode observe still validates/edits zones
            defaults = {str(k): k.default() for k in result["data_schema"].schema if hasattr(k, "default") and callable(k.default)}
            assert defaults["name"] == "living" and defaults["min_dwell_seconds"] == 1800
            result = await opts.async_configure(fid, {**defaults, "cop_mild": 3.5, "cop_warm": 4.5, "min_dwell_seconds": 900,
                                                      "exclusive_zone_control": True, "comfort_ignores_outdoor_band": True,
                                                      "confirm_savings_seconds": 300, "relative_margin": 0.1,
                                                      "absolute_margin": 0.005, "cop_uncertainty": 0.25,
                                                      "manual_override_seconds": 7200})
            assert result["step_id"] == "economic_zone_add"
            result = await opts.async_configure(fid, {"add_another": False})
            assert result["type"] == "create_entry"
            saved = result["data"]
            assert saved["source_selection_mode"] == "observe" and saved["gas_conversion"]["mode"] == "calibrated_invoice"
            assert saved["device_economics"][GAS]["efficiency"] == 0.92
            assert saved["economic_zones"]["living"]["min_dwell_seconds"] == 900
        finally:
            await stop(hass)


@pytest.mark.asyncio
async def test_real_flow_legacy_mode_skips_zone_step_and_keeps_defaults():
    with tempfile.TemporaryDirectory(prefix="heating-ha-staging-") as directory:
        hass = await make_hass(directory)
        try:
            mgr = Checked(hass.config_entries.flow, "config")
            result = await mgr.async_init("heating_control", context={"source": config_entries.SOURCE_USER})
            fid = result["flow_id"]
            await mgr.async_configure(fid, {"automatic_heating_enabled": True, "outdoor_temp_sensor": "sensor.staging_temperature"})
            result = await mgr.async_configure(fid, {"climate_devices": [GAS]})
            result = await mgr.async_configure(fid, {
                "source_selection_mode": "legacy_temperature", "gas_price_entity": "sensor.gas_price",
                "electricity_price_entity": "sensor.price", "policy_gas": "fixed_declared",
                "policy_electricity": "interval_dynamic", "policy_gas_max_age": 7200, "policy_electricity_max_age": 7200})
            defaults = {str(k): k.default() for k in result["data_schema"].schema if hasattr(k, "default") and callable(k.default)}
            assert abs(defaults["direct_factor"] - 5180 / 451) < 1e-9 and defaults["mode"] == "calibrated_invoice"
            result = await mgr.async_configure(fid, defaults)
            result = await mgr.async_configure(fid, {"heat_source": "unconfigured", "efficiency_percent": 100})
            assert result["step_id"] == "add_schedule"
            result = await mgr.async_configure(fid, {"add_schedule": False})
            assert result["type"] == "create_entry"
            assert result["data"]["source_selection_mode"] == "legacy_temperature"
            assert not result["data"].get("economic_zones")
        finally:
            await stop(hass)


@pytest.mark.asyncio
async def test_real_flow_no_gas_or_hp_keeps_existing_zones_and_new_zone_can_be_skipped():
    with tempfile.TemporaryDirectory(prefix="heating-ha-staging-") as directory:
        hass = await make_hass(directory)
        try:
            mgr = Checked(hass.config_entries.flow, "config")
            result = await mgr.async_init("heating_control", context={"source": config_entries.SOURCE_USER})
            fid = result["flow_id"]
            await mgr.async_configure(fid, {"automatic_heating_enabled": True, "outdoor_temp_sensor": "sensor.t"})
            await mgr.async_configure(fid, {"climate_devices": [GAS, HP]})
            await mgr.async_configure(fid, {
                "source_selection_mode": "economic", "gas_price_entity": "sensor.gas_price",
                "electricity_price_entity": "sensor.price", "policy_gas": "fixed_declared",
                "policy_electricity": "interval_dynamic", "policy_gas_max_age": 7200, "policy_electricity_max_age": 7200})
            result = await mgr.async_configure(fid, {
                "mode": "calibrated_invoice", "gas_family": "H", "direct_factor": 11.4856, "pressure_kind": "gauge",
                "pressure_mbar": 21, "atmospheric_pressure_mbar": 1013.25, "temperature_c": 15,
                "compressibility_ratio": 1.0, "reference_pressure_mbar": 1013.25, "reference_temperature_c": 0})
            await mgr.async_configure(fid, {"heat_source": "gas", "efficiency_percent": 90})
            await mgr.async_configure(fid, {"heat_source": "heat_pump", "cop": 3.0, "cop_source": "user_estimate", "efficiency_percent": 100})
            await mgr.async_configure(fid, {"add_schedule": True})
            await mgr.async_configure(fid, {"name": "C", "device_entities": [GAS, HP], "enabled": True,
                                            "hvac_mode": "heat", "temperature": 20.0, "fan_mode": "auto"})
            result = await mgr.async_configure(fid, {"add_schedule": False})
            assert result["step_id"] == "economic_zone_add"
            result = await mgr.async_configure(fid, {"add_another": True})
            assert result["step_id"] == "economic_zone"
            result = await mgr.async_configure(fid, {  # skip: no dead end, flow finishes without zone
                "name": "skip", "gas_member": GAS, "hp_member": HP, "comfort_schedule_id": next(
                    k for k in result["data_schema"].schema if k == "comfort_schedule_id").default(),
                "exclusive_zone_control": False, "comfort_ignores_outdoor_band": False, "min_dwell_seconds": 1800,
                "confirm_savings_seconds": 300, "relative_margin": 0.1, "absolute_margin": 0.005,
                "cop_uncertainty": 0.25, "manual_override_seconds": 7200, "remove": True})
            assert result["step_id"] == "economic_zone_add"
            result = await mgr.async_configure(fid, {"add_another": False})
            assert result["type"] == "create_entry" and not result["data"].get("economic_zones")
        finally:
            await stop(hass)


@pytest.mark.asyncio
@pytest.mark.parametrize('with_total_model', [False, True])
async def test_house18_toggle_official_options_flow_preserves_unknown_and_disabled(with_total_model):
    """No raw storage edits: actual HA flow manager saves and disables the toggle."""
    with tempfile.TemporaryDirectory(prefix='heating-ha-options-') as directory:
        hass = await make_hass(directory)
        try:
            mgr = Checked(hass.config_entries.flow, 'config')
            r = await mgr.async_init('heating_control', context={'source': config_entries.SOURCE_USER})
            fid = r['flow_id']
            await mgr.async_configure(fid, {'automatic_heating_enabled': True, 'device_trackers': ['device_tracker.original'],
                                            'outdoor_temp_sensor': 'sensor.weather'})
            await mgr.async_configure(fid, {'climate_devices': [GAS, HP]})
            r = await mgr.async_configure(fid, {'source_selection_mode': 'legacy_temperature',
                'gas_price_entity': 'sensor.gas_price', 'electricity_price_entity': 'sensor.price'})
            def defaults(result):
                return {str(k): k.default() for k in result['data_schema'].schema
                        if hasattr(k, 'default') and callable(k.default)}
            r = await mgr.async_configure(fid, defaults(r))
            r = await mgr.async_configure(fid, {'heat_source': 'gas', 'efficiency_percent': 90})
            r = await mgr.async_configure(fid, {'heat_source': 'heat_pump', 'cop': 3.5, 'cop_source': 'user_estimate'})
            assert r['step_id'] == 'add_schedule'
            r = await mgr.async_configure(fid, {'add_schedule': False})
            entry = hass.config_entries.async_entries('heating_control')[0]
            original = {**entry.data, 'disabled_devices': [HP], 'unknown_future_option': {'keep': [1, 2]},
                        'price_gate_coverage': {HP: GAS}, 'house18_min_dwell_seconds': 1800,
                        'device_off_temperatures': {GAS: 10},
                        'schedules': [{'id': 'preserve', 'name': 'Preserve', 'enabled': False,
                                       'start_time': '00:00', 'end_time': '00:00', 'device_entities': [GAS],
                                       'hvac_mode': 'heat', 'temperature': 19, 'temp_condition': 'very_cold'}]}
            hass.config_entries.async_update_entry(entry, options=original)
            for enabled in (True, False):
                opts = Checked(hass.config_entries.options, 'options')
                r = await opts.async_init(entry.entry_id)
                fid = r['flow_id']
                r = await opts.async_configure(fid, defaults(r))
                r = await opts.async_configure(fid, defaults(r))
                assert r['step_id'] == 'economic_prices'
                fields = defaults(r)
                assert fields['house18_economic_control'] is (not enabled)
                if enabled:
                    fields.update(source_selection_mode='economic', source_selection_price_gate=True)
                if with_total_model:
                    fields['schedule_total_cost_json'] = json.dumps({
                        'mode':'active' if enabled else 'off',
                        'gas_entity':GAS, 'electric_entities':[HP],
                        'heat_loss_w_per_k':{},
                        'cold_gas_guard_c':6, 'weather_max_age_seconds':3600,
                    })
                r = await opts.async_configure(fid, {**fields, 'house18_economic_control': enabled})
                r = await opts.async_configure(fid, defaults(r))
                r = await opts.async_configure(fid, defaults(r))
                r = await opts.async_configure(fid, defaults(r))
                while r.get('step_id') == 'configure_device_off_temps':
                    r = await opts.async_configure(fid, defaults(r))
                assert r['step_id'] == 'manage_schedules'
                r = await opts.async_configure(fid, {'action': 'done'})
                assert r['type'] == 'create_entry'
                saved = entry.options
                assert saved['house18_economic_control'] is enabled
                if with_total_model:
                    assert saved['schedule_total_cost']['mode'] == ('active' if enabled else 'off')
                    assert saved['schedule_total_cost']['heat_loss_w_per_k'] == {}
                    assert saved['schedule_total_cost']['cold_gas_guard_c'] == 6
                    assert saved['schedule_total_cost']['weather_max_age_seconds'] == 3600
                    assert 'schedule_total_cost_json' not in saved
                for key in ('disabled_devices', 'unknown_future_option', 'price_gate_coverage',
                            'house18_min_dwell_seconds', 'schedules', 'device_off_temperatures',
                            'device_trackers', 'climate_devices', 'device_economics'):
                    assert saved[key] == original[key], key
                assert saved['source_selection_mode'] == 'legacy_temperature'
                assert not saved['source_selection_price_gate']
        finally:
            await stop(hass)
