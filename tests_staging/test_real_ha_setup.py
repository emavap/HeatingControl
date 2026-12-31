"""Real Home Assistant core staging tests (temp config dir, in-process, no network, no hardware).

pytest-homeassistant-custom-component builds a real HomeAssistant instance. The real
integration is set up from persisted config entries (including the 2.3 -> 2.4 migration),
runs real coordinator refreshes, options updates reload the entry, and unload+setup
simulates a restart. Climate devices are simulated *inside this process* by services
registered on the isolated instance. Stubbed on purpose: lovelace/frontend dashboard
registration (pre-existing, needs http infrastructure, rewrites the entry itself),
and the per-command settle/verification sleeps.
"""

import asyncio
import time
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import ServiceCall
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.heating_control.coordinator as coordinator_module
from custom_components.heating_control.const import DOMAIN

G, H = "climate.stage_gas", "climate.stage_hp"


def schedule():
    return {"id": "comfort", "name": "Comfort", "enabled": True, "start_time": "00:00", "end_time": "23:59",
            "only_when_home": False, "hvac_mode": "heat", "device_entities": [G, H], "temperature": 20.0,
            "fan_mode": "auto", "temp_condition": "always"}


def economic_data(mode="economic"):
    return {
        "climate_devices": [G, H], "automatic_heating_enabled": True, "schedules": [schedule()],
        "source_selection_mode": mode,
        "device_economics": {G: {"heat_source": "gas", "efficiency": 0.9},
                             H: {"heat_source": "heat_pump", "cop": 4.0, "cop_source": "user_estimate"}},
        "price_policies": {"sensor.gas_price": {"mode": "fixed_declared"},
                           "sensor.elec": {"mode": "interval_dynamic", "max_age_seconds": 10**9}},
        "gas_price_entity": "sensor.gas_price", "electricity_price_entity": "sensor.elec",
        "gas_conversion": {},
        "economic_zones": {"living": {
            "members": [G, H], "comfort_schedule_id": "comfort", "exclusive_zone_control": True,
            "comfort_ignores_outdoor_band": True, "heat_pump_capable_bands": ["very_cold", "cold", "mild", "warm"],
            "cop_by_band": {"very_cold": 4.0, "cold": 4.0, "mild": 4.0, "warm": 4.0},
            "min_dwell_seconds": 60, "confirm_savings_seconds": 0, "min_off_seconds": 60,
            "relative_margin": 0.1, "absolute_margin": 0.005, "cop_uncertainty": 0.25, "manual_override_seconds": 7200}},
    }


class Clock(dict):
    """One stopped clock for Home Assistant, the states and the integration."""

    def __init__(self, freezer):
        super().__init__()
        self._freezer = freezer
        self["t"] = datetime(2026, 12, 29, 11, 0, tzinfo=timezone.utc).timestamp()

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self._freezer.move_to(datetime.fromtimestamp(value, timezone.utc))


@pytest.fixture(autouse=True)
def isolate(enable_custom_integrations, monkeypatch, freezer):
    clock = Clock(freezer)
    real_sleep = asyncio.sleep

    async def quick_sleep(seconds, *a, **k):
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", quick_sleep)
    monkeypatch.setattr(coordinator_module, "DEFAULT_SETTLE_SECONDS", 0)
    monkeypatch.setattr(coordinator_module, "DEFAULT_FINAL_SETTLE", 0)
    with patch("custom_components.heating_control._async_setup_dashboard", AsyncMock()), \
         patch("custom_components.heating_control._async_setup_frontend", AsyncMock()), \
         patch("custom_components.heating_control._async_register_ws_api", AsyncMock()), \
         patch("custom_components.heating_control._async_remove_dashboard", AsyncMock()), \
         patch("custom_components.heating_control._async_refresh_dashboard", AsyncMock()):
        yield clock


def simulate_devices(hass, g_state="off", h_state="off"):
    calls = []
    caps = {"hvac_modes": ["off", "heat"], "temperature": 20.0, "target_temp_step": 0.5}
    hass.states.async_set(G, g_state, caps)
    hass.states.async_set(H, h_state, caps)
    now = datetime.now(timezone.utc)
    hass.states.async_set("sensor.gas_price", "0.126183", {"unit_of_measurement": "EUR/kWh", "scope": "variable_all_in"})
    hass.states.async_set("sensor.elec", "0.05", {"unit_of_measurement": "EUR/kWh", "scope": "variable_all_in"})

    async def handler(call: ServiceCall):
        calls.append((call.service, call.data["entity_id"], call.data.get("hvac_mode"), call.data.get("temperature")))
        for entity in ([call.data["entity_id"]] if isinstance(call.data["entity_id"], str) else call.data["entity_id"]):
            old = hass.states.get(entity)
            attrs, mode = dict(old.attributes), old.state
            if call.service == "set_hvac_mode":
                mode = call.data["hvac_mode"]
            if "temperature" in call.data:
                attrs["temperature"] = call.data["temperature"]
            hass.states.async_set(entity, mode, attrs)

    for service in ("set_hvac_mode", "set_temperature", "set_fan_mode"):
        hass.services.async_register("climate", service, handler)
    return calls


def heating(hass):
    return [e for e in (G, H) if hass.states.get(e).state == "heat"]


async def refresh(hass, entry, clock, advance=70):
    clock["t"] += advance
    await hass.data[DOMAIN][entry.entry_id].async_refresh()
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_migration_23_setup_legacy_default_behaves_as_baseline(hass):
    calls = simulate_devices(hass)
    data = {"climate_devices": [G], "automatic_heating_enabled": True, "schedules": [dict(schedule(), device_entities=[G])]}
    entry = MockConfigEntry(domain=DOMAIN, version=2, minor_version=3, data=data)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.minor_version == 5 and entry.data["source_selection_mode"] == "legacy_temperature"
    assert heating(hass) == [G] and not any(c[1] == H for c in calls)
    diag = hass.data[DOMAIN][entry.entry_id].data.diagnostics.as_dict()
    assert diag["source_selection"]["mode"] == "legacy_temperature" and diag["source_selection"]["zones"] == {}


@pytest.mark.asyncio
async def test_economic_lifecycle_switch_options_reload_and_restart(hass, hass_storage, isolate):
    clock = isolate
    calls = simulate_devices(hass)
    entry = MockConfigEntry(domain=DOMAIN, version=2, minor_version=4, data=economic_data())
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    # Startup guard: comfort is kept by the safe source (gas); the heat pump is not touched yet.
    assert heating(hass) == [G]
    assert not [c for c in calls if c[1] == H and c[2] == "heat"]
    # Dwell elapsed and electricity is much cheaper: off-first handover to the heat pump.
    calls.clear()
    await refresh(hass, entry, clock, advance=4000)
    assert heating(hass) == [H], (heating(hass), calls)
    assert calls.index(next(c for c in calls if c[1] == G and c[2] == "off")) < calls.index(
        next(c for c in calls if c[1] == H and c[2] == "heat"))
    zone = hass.data[DOMAIN][entry.entry_id].data.diagnostics.as_dict()["source_selection"]["zones"]["living"]
    assert zone["current_source"] in (G, H)
    saved = next(v for k, v in hass_storage.items() if k.startswith("heating_control_economic_"))
    assert saved["data"]["living"]["source"] == H
    # Options save persists and reloads the entry; economic state survives, never both on.
    hass.config_entries.async_update_entry(entry, options={**economic_data(), "source_selection_mode": "economic",
                                                          "automatic_heating_enabled": True})
    await hass.async_block_till_done()
    assert entry.state.value == "loaded" and entry.options["source_selection_mode"] == "economic"
    assert len(heating(hass)) <= 1
    # Restart simulation: unload + set up again from the persisted entry and storage.
    calls.clear()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert DOMAIN not in hass.data or entry.entry_id not in hass.data.get(DOMAIN, {})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert heating(hass) == [H] and not [c for c in calls if c[2] == "heat" and c[1] == G]


@pytest.mark.asyncio
async def test_restart_with_both_off_restores_heat_from_persisted_source(hass, hass_storage):
    simulate_devices(hass)
    hass_storage["heating_control_economic_stub"] = {}
    entry = MockConfigEntry(domain=DOMAIN, version=2, minor_version=4, data=economic_data(), entry_id="stub")
    hass_storage["heating_control_economic_stub"] = {"version": 1, "minor_version": 1, "key": "heating_control_economic_stub",
                                                     "data": {"living": {"source": G, "confirmed_at": time.time() - 4000}}}
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert heating(hass) == [G]  # nothing was heating after the "crash"; gas (last confirmed) resumes


@pytest.mark.asyncio
async def test_observe_mode_changes_nothing_beyond_legacy_baseline(hass, isolate):
    calls = simulate_devices(hass)
    data = economic_data("observe")
    data["schedules"] = [dict(schedule(), device_entities=[G])]
    entry = MockConfigEntry(domain=DOMAIN, version=2, minor_version=4, data=data)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert heating(hass) == [G] and not any(c[1] == H for c in calls)
    zone = hass.data[DOMAIN][entry.entry_id].data.diagnostics.as_dict()["source_selection"]
    assert zone["mode"] == "observe"


@pytest.mark.asyncio
async def test_min_off_survives_restart(hass, hass_storage, isolate):
    clock = isolate
    calls = simulate_devices(hass)
    hass_storage["heating_control_economic_stub"] = {
        "version": 1, "minor_version": 1, "key": "heating_control_economic_stub",
        "data": {"living": {"source": G, "confirmed_at": clock["t"] - 4000}, "_off_at": {G: clock["t"] - 30}}}
    data = economic_data()
    entry = MockConfigEntry(domain=DOMAIN, version=2, minor_version=4, data=data, entry_id="stub")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert not [c for c in calls if c[2] == "heat"], calls  # gas went off 30 s ago, min_off 60 s
    await refresh(hass, entry, clock, advance=5)
    assert heating(hass) == []
    await refresh(hass, entry, clock, advance=70)
    assert len(heating(hass)) == 1  # after min_off exactly one source heats (cost winner)


def forecast_attrs(now, drop=(), age=0):
    from datetime import timedelta

    q = now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0)
    data = [{"start": (q + timedelta(minutes=15 * i)).isoformat(), "price": 0.30 + 0.002 * (i % 40)}
            for i in range(-4, 150) if i not in drop]
    return {"data": data, "transport_cost_applied": True, "last_update": (now - timedelta(seconds=age)).isoformat()}, 0.30 + 0.002 * 0


@pytest.mark.asyncio
async def test_outlook_sensor_is_live_informational_and_never_actuates(hass, isolate):
    """The outlook entity follows forecast state changes and never sends climate commands."""
    from homeassistant.util import dt as dt_util

    calls = simulate_devices(hass)
    now = dt_util.utcnow()
    attrs, price = forecast_attrs(now)
    hass.states.async_set("sensor.stage_forecast", "today+tomorrow", attrs)
    hass.states.async_set("sensor.elec", str(price), {"unit_of_measurement": "EUR/kWh", "scope": "variable_all_in"})
    data = economic_data("observe")
    data["schedules"] = [dict(schedule(), device_entities=[G])]
    data["outlook_forecast_entity"] = "sensor.stage_forecast"
    data["price_policies"]["sensor.elec"] = {"mode": "interval_dynamic", "max_age_seconds": 10**9}
    entry = MockConfigEntry(domain=DOMAIN, version=2, minor_version=4, data=data)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    outlook = "sensor.heating_control_heating_outlook"
    state = hass.states.get(outlook)
    assert state is not None and state.state in ("ok", "partial", "unavailable")
    baseline_calls = list(calls)
    # Live update: a hole in the forecast changes the entity without a coordinator refresh.
    attrs, _ = forecast_attrs(now, drop={20, 21, 22})
    hass.states.async_set("sensor.stage_forecast", "today+tomorrow", attrs)
    await hass.async_block_till_done()
    state = hass.states.get(outlook)
    assert state.attributes["actuation_allowed"] is False and state.attributes["informational_only"] is True
    if state.state != "unavailable":
        assert state.state == "partial" and state.attributes["unknown_intervals"] >= 1
    # Stale data: no stale prices are shown.
    attrs, _ = forecast_attrs(now, age=3 * 3600)
    hass.states.async_set("sensor.stage_forecast", "today+tomorrow", attrs)
    await hass.async_block_till_done()
    assert hass.states.get(outlook).state == "unavailable"
    assert hass.states.get(outlook).attributes["reason"] == "forecast_stale"
    # Forecast sensor missing/unavailable never raises and never commands devices.
    hass.states.async_set("sensor.stage_forecast", "unavailable", {})
    await hass.async_block_till_done()
    assert hass.states.get(outlook).state == "unavailable"
    assert calls == baseline_calls

@pytest.mark.asyncio
async def test_house_observe_manual_service_restart_and_expiry(hass,hass_storage,isolate):
    calls=simulate_devices(hass)
    data={'climate_devices':[G,H], 'automatic_heating_enabled':True,
          'schedules':[dict(schedule(),device_entities=[G])],
          'source_selection_mode':'legacy_temperature','house_control_stage':'observe','house_gas_entity':G}
    entry=MockConfigEntry(domain=DOMAIN,version=2,minor_version=4,data=data)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    baseline=list(calls)
    hass.states.async_set(H,'heat',{'hvac_modes':['heat','off'],'temperature':19})
    await refresh(hass,entry,isolate,advance=20)
    c=hass.data[DOMAIN][entry.entry_id]
    assert c._economic_diagnostics['house']['stage']=='observe'
    assert calls==baseline
    await hass.services.async_call(DOMAIN,'set_manual_override',{'entry_id':entry.entry_id,'entity_id':G,'duration_seconds':600},blocking=True)
    await hass.async_block_till_done()
    expiry=c._house_state['confirmed_manual'][G]
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    c=hass.data[DOMAIN][entry.entry_id]
    assert c._house_state['confirmed_manual'][G]==expiry
    await refresh(hass,entry,isolate,advance=601)
    assert G not in c._economic_diagnostics['house']['reconcile'] or c._economic_diagnostics['house']['reconcile'][G].get('reason')!='confirmed_manual_override'

@pytest.mark.asyncio
async def test_house_reconcile_unexpected_on_without_room_on(hass,hass_storage,isolate):
    calls=simulate_devices(hass)
    data={'climate_devices':[G,H], 'automatic_heating_enabled':True,
          'schedules':[dict(schedule(),device_entities=[G]), dict(schedule(),id='roomoff',name='Room off',device_entities=[H],hvac_mode='off')],
          'source_selection_mode':'legacy_temperature','house_control_stage':'reconcile','house_gas_entity':G}
    entry=MockConfigEntry(domain=DOMAIN,version=2,minor_version=4,data=data)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done();calls.clear()
    hass.states.async_set(H,'heat',{'hvac_modes':['heat','off'],'temperature':19})
    await refresh(hass,entry,isolate,advance=20)
    assert not calls
    await refresh(hass,entry,isolate,advance=901)
    assert hass.states.get(H).state=='off'
    assert not [c for c in calls if c[1]==H and c[2]=='heat']
    c=hass.data[DOMAIN][entry.entry_id]
    saved=hass_storage['heating_control_house_'+entry.entry_id]['data']
    assert H not in saved['external']  # observed OFF clears the completed incident

@pytest.mark.asyncio
async def test_unload_retires_old_verifier_before_new_owner(hass,isolate):
    calls=simulate_devices(hass)
    data={'climate_devices':[G],'automatic_heating_enabled':True,'schedules':[dict(schedule(),device_entities=[G])]}
    entry=MockConfigEntry(domain=DOMAIN,version=2,minor_version=4,data=data);entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    old=hass.data[DOMAIN][entry.entry_id]._controller
    old._observation_generations[G]=100
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert old._retired and not old._verification_tasks
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done();calls.clear()
    hass.states.async_set(G,'off',{'hvac_modes':['heat','off'],'temperature':10})
    await old._async_verify_observed_state(G,'heat',19,None,retry_allowed=True,generation=100)
    assert calls==[]
    assert hass.data[DOMAIN][entry.entry_id]._controller is not old


@pytest.mark.asyncio
@pytest.mark.parametrize('use_total_model', [False, True])
async def test_source_94_gas_own_schedule_and_tariff_reverse(hass, isolate, use_total_model):
    """Fixed production IDs, simulated devices only; no live HA/network access."""
    from bench.profile import GAS, ROOMS, PROFILE
    gas, living, wing = GAS, ROOMS['living'], 'climate.independent_house16'
    calls = []
    for entity, target in ((gas, 10), (living, 19), (wing, 20)):
        hass.states.async_set(entity, 'heat', {'temperature': target, 'hvac_modes': ['heat', 'off'],
                                              'target_temp_step': .5})
    attrs = {'unit_of_measurement': 'EUR/kWh', 'scope': 'variable_all_in'}
    hass.states.async_set('sensor.gas_price', '.126', attrs)
    hass.states.async_set('sensor.elec', '.9', attrs)
    hass.states.async_set('sensor.house18_weather', '9.4', {'unit_of_measurement': '°C'})

    async def handler(call):
        entity = call.data['entity_id']
        calls.append((entity, call.service, dict(call.data)))
        old = hass.states.get(entity)
        state, attributes = old.state, dict(old.attributes)
        if 'hvac_mode' in call.data: state = call.data['hvac_mode']
        if 'temperature' in call.data: attributes['temperature'] = call.data['temperature']
        hass.states.async_set(entity, state, attributes)
    for service in ('set_hvac_mode', 'set_temperature', 'set_fan_mode'):
        hass.services.async_register('climate', service, handler)

    def sched(id, entity, band, target):
        return {'id': id, 'name': id, 'enabled': True, 'start_time': '00:00', 'end_time': '00:00',
                'device_entities': [entity], 'temperature': target, 'hvac_mode': 'heat',
                'fan_mode': None, 'only_when_home': False, 'temp_condition': band}
    data = {
        'source_control_enabled': True, **PROFILE, 'source_selection_mode': 'legacy_temperature',
        'source_min_dwell_seconds': 60, 'source_confirm_savings_seconds': 30,
        'climate_devices': [gas, living, wing], 'automatic_heating_enabled': True,
        'outdoor_temp_sensor': 'sensor.house18_weather', 'outdoor_temp_very_cold_threshold': 5,
        'outdoor_temp_threshold': 18, 'outdoor_temp_cool_threshold': 25,
        'device_off_temperatures': {gas: 10},
        'schedules': [sched('gas_own', gas, 'very_cold', 19),
                      sched('living_own', living, 'cold', 19), sched('house16_own', wing, 'cold', 20)],
        'device_economics': {gas: {'heat_source': 'gas', 'efficiency': .9},
                             living: {'heat_source': 'heat_pump', 'cop': 3}},
        'gas_price_entity': 'sensor.gas_price', 'electricity_price_entity': 'sensor.elec',
        'price_policies': {'sensor.gas_price': {'mode': 'fixed_declared'},
                           'sensor.elec': {'mode': 'interval_dynamic', 'max_age_seconds': 7200}},
    }
    if use_total_model:
        data['schedule_total_cost'] = {
            'mode':'active', 'gas_entity':gas, 'electric_entities':[living],
            'heat_loss_w_per_k':{gas:[200,200], living:[100,100]},
            'gas_frost_thermal_kw':[0,.01],
            'rebound_electric_kw':{'gas':[0,0], 'electric':[0,0]},
            'rebound_gas_thermal_kw':{'gas':[0,0], 'electric':[0,0]},
            'partial_coverage_accepted':True, 'basis':'SYNTHETIC ISOLATED TEST ONLY',
            'evidence_at':isolate['t']-1,
        }
    entry = MockConfigEntry(domain=DOMAIN, version=2, minor_version=4, data=data)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await refresh(hass, entry, isolate, advance=1)  # confirms gas setpoint before room-off
    assert hass.states.get(gas).state == 'heat'
    assert hass.states.get(gas).attributes['temperature'] == 19
    assert hass.states.get(living).state == 'off'
    coordinator = hass.data[DOMAIN][entry.entry_id]
    diag = coordinator.data.diagnostics.as_dict()
    assert diag['outdoor_temp'] == 9.4 and diag['outdoor_temp_state'] == 'cold'
    selected = diag['source_selection']['source']
    assert selected['selected_source'] == 'gas'
    assert selected['desired'][gas]['target_temp'] == 19
    if use_total_model:
        assert selected['schedule_total_cost']['mode'] == 'active'
        assert selected['reason'] == 'total_gas_uncertainty_or_near_tie'
        assert selected['schedule_total_cost']['gas_total_eur_h'] is not None
    calls.clear()
    hass.states.async_set('sensor.elec', '.01', attrs)
    await refresh(hass, entry, isolate, advance=1)
    assert coordinator.data.diagnostics.source_selection['source']['selected_source'] == 'gas'
    await refresh(hass, entry, isolate, advance=61)
    await refresh(hass, entry, isolate, advance=1)
    assert hass.states.get(living).state == 'heat'
    assert hass.states.get(living).attributes['temperature'] == 19
    assert hass.states.get(gas).state == 'heat'  # frost, NEVER burner-state inference
    assert hass.states.get(gas).attributes['temperature'] == 10
    assert not [c for c in calls if c[0] == wing]
    assert coordinator.data.diagnostics.source_selection['source']['selected_source'] == 'electric'
    calls.clear()
    await refresh(hass, entry, isolate, advance=1)
    assert not calls
    # Persisted selector survives owner replacement; no invented full-coverage declaration.
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.data[DOMAIN][entry.entry_id].data.diagnostics.source_selection['source']['selected_source'] == 'electric'
    assert hass.states.get(gas).attributes['temperature'] == 10
    # Unknown electricity after restart must restore whole-house gas immediately,
    # despite the electric incumbent's economic dwell and its frost10 target.
    calls.clear()
    hass.states.async_set('sensor.elec', 'unknown', attrs)
    await refresh(hass, entry, isolate, advance=1)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    selected = coordinator.data.diagnostics.source_selection['source']
    assert selected['selected_source'] == 'gas'
    assert selected['reason'] == ('total_cost_missing_calibration' if use_total_model
                                  else 'electric_price_or_scope_unavailable_gas_safety')
    assert hass.states.get(gas).attributes['temperature'] == 19
    await refresh(hass, entry, isolate, advance=1)
    assert hass.states.get(living).state == 'off'
    assert not [c for c in calls if c[0] == wing]
    assert 'pending' not in coordinator._source_state


@pytest.mark.asyncio
async def test_source_relative_heat_ratio_policy_persistence_and_service(hass, isolate):
    """Active relative heat-ratio heuristic: dispatch, restart persistence, service edit."""
    from bench.profile import GAS, ROOMS, PROFILE
    gas, living, wing = GAS, ROOMS['living'], 'climate.independent_house16'
    calls = []
    for entity, target in ((gas, 10), (living, 19), (wing, 20)):
        hass.states.async_set(entity, 'heat', {'temperature': target, 'hvac_modes': ['heat', 'off'],
                                              'target_temp_step': .5})
    attrs = {'unit_of_measurement': 'EUR/kWh', 'scope': 'variable_all_in'}
    hass.states.async_set('sensor.gas_price', '.126', attrs)
    hass.states.async_set('sensor.elec', '.9', attrs)
    hass.states.async_set('sensor.house18_weather', '9.4', {'unit_of_measurement': '°C'})

    async def handler(call):
        entity = call.data['entity_id']
        calls.append((entity, call.service, dict(call.data)))
        old = hass.states.get(entity)
        state, attributes = old.state, dict(old.attributes)
        if 'hvac_mode' in call.data: state = call.data['hvac_mode']
        if 'temperature' in call.data: attributes['temperature'] = call.data['temperature']
        hass.states.async_set(entity, state, attributes)
    for service in ('set_hvac_mode', 'set_temperature', 'set_fan_mode'):
        hass.services.async_register('climate', service, handler)

    def sched(id, entity, band, target):
        return {'id': id, 'name': id, 'enabled': True, 'start_time': '00:00', 'end_time': '00:00',
                'device_entities': [entity], 'temperature': target, 'hvac_mode': 'heat',
                'fan_mode': None, 'only_when_home': False, 'temp_condition': band}
    data = {
        'source_control_enabled': True, **PROFILE, 'source_selection_mode': 'legacy_temperature',
        'source_min_dwell_seconds': 60, 'source_confirm_savings_seconds': 30,
        'climate_devices': [gas, living, wing], 'automatic_heating_enabled': True,
        'outdoor_temp_sensor': 'sensor.house18_weather', 'outdoor_temp_very_cold_threshold': 5,
        'outdoor_temp_threshold': 18, 'outdoor_temp_cool_threshold': 25,
        'device_off_temperatures': {gas: 10},
        'schedules': [sched('gas_own', gas, 'very_cold', 19),
                      sched('living_own', living, 'cold', 19), sched('house16_own', wing, 'cold', 20)],
        'device_economics': {gas: {'heat_source': 'gas', 'efficiency': .9},
                             living: {'heat_source': 'heat_pump', 'cop': 3}},
        'gas_price_entity': 'sensor.gas_price', 'electricity_price_entity': 'sensor.elec',
        'price_policies': {'sensor.gas_price': {'mode': 'fixed_declared'},
                           'sensor.elec': {'mode': 'interval_dynamic', 'max_age_seconds': 7200}},
        'relative_heat_ratio': {'mode': 'active', 'zone_groups': {living: '1'}},
    }
    entry = MockConfigEntry(domain=DOMAIN, version=2, minor_version=4, data=data)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await refresh(hass, entry, isolate, advance=1)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    selected = coordinator.data.diagnostics.as_dict()['source_selection']['source']
    assert selected['selected_source'] == 'gas'
    assert selected['reason'] == 'relative_gas_near_tie_or_cheaper'
    rr = selected['relative_heat_ratio']
    assert rr['mode'] == 'active' and rr['counted_zones'] == 1
    assert rr['allowed_ratio'] == 1.5 and rr['current_ratio'] > 1.5
    assert rr['measured_physical'] is False
    assert hass.states.get(living).state == 'off'
    # Cheap electricity crosses the ratio below the allowed 1.5 after dwell.
    calls.clear()
    hass.states.async_set('sensor.elec', '.01', attrs)
    await refresh(hass, entry, isolate, advance=1)
    await refresh(hass, entry, isolate, advance=61)
    await refresh(hass, entry, isolate, advance=1)
    assert coordinator.data.diagnostics.source_selection['source']['selected_source'] == 'electric'
    assert hass.states.get(living).state == 'heat'
    assert hass.states.get(gas).attributes['temperature'] == 10  # frost10
    assert not [c for c in calls if c[0] == wing]
    # Restart persists the electric incumbent and the heuristic config.
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = hass.data[DOMAIN][entry.entry_id]
    assert coordinator.data.diagnostics.source_selection['source']['selected_source'] == 'electric'
    assert coordinator.config['relative_heat_ratio']['mode'] == 'active'
    # Service edit: tighten the allowed ratio so the current ratio no longer passes.
    await hass.services.async_call(
        DOMAIN, 'set_relative_heat_ratio',
        {'entry_id': entry.entry_id, 'allowed_ratios': [0.01, 0.01, 0.01]}, blocking=True)
    await hass.async_block_till_done()
    assert coordinator.config['relative_heat_ratio']['allowed_ratios'] == [0.01, 0.01, 0.01]
    await refresh(hass, entry, isolate, advance=61)  # electric→gas dwell/confirmation elapse
    assert coordinator.data.diagnostics.source_selection['source']['selected_source'] == 'gas'
    assert coordinator.data.diagnostics.source_selection['source']['reason'].startswith('relative_gas')
    # Invalid (nonincreasing) table is rejected by the service.
    with pytest.raises(Exception):
        await hass.services.async_call(
            DOMAIN, 'set_relative_heat_ratio',
            {'entry_id': entry.entry_id, 'allowed_ratios': [0.5, 0.9, 0.8]}, blocking=True)


async def test_source_outdoor_max_age_option_default_update_reload_restart(hass, hass_storage, isolate):
    """Dedicated outdoor freshness option: default 2 h, options update to 4 h survives reload/restart."""
    from bench.profile import GAS, ROOMS, PROFILE
    gas, living = GAS, ROOMS['living']
    for entity, target in ((gas, 10), (living, 19)):
        hass.states.async_set(entity, 'heat', {'temperature': target, 'hvac_modes': ['heat', 'off']})
    attrs = {'unit_of_measurement': 'EUR/kWh', 'scope': 'variable_all_in'}
    hass.states.async_set('sensor.gas_price', '.126', attrs)
    hass.states.async_set('sensor.elec', '.9', attrs)
    hass.states.async_set('sensor.house18_weather', '9.4', {'unit_of_measurement': '°C'})

    async def handler(call):
        old = hass.states.get(call.data['entity_id'])
        state, attributes = old.state, dict(old.attributes)
        if 'hvac_mode' in call.data: state = call.data['hvac_mode']
        if 'temperature' in call.data: attributes['temperature'] = call.data['temperature']
        hass.states.async_set(call.data['entity_id'], state, attributes)
    for service in ('set_hvac_mode', 'set_temperature', 'set_fan_mode'):
        hass.services.async_register('climate', service, handler)
    sched = lambda id, entity, band, t: {
        'id': id, 'name': id, 'enabled': True, 'start_time': '00:00', 'end_time': '00:00',
        'device_entities': [entity], 'temperature': t, 'hvac_mode': 'heat', 'fan_mode': None,
        'only_when_home': False, 'temp_condition': band}
    data = {
        'source_control_enabled': True, **PROFILE, 'source_selection_mode': 'legacy_temperature',
        'climate_devices': [gas, living], 'automatic_heating_enabled': True,
        'outdoor_temp_sensor': 'sensor.house18_weather', 'outdoor_temp_very_cold_threshold': 5,
        'outdoor_temp_threshold': 18, 'outdoor_temp_cool_threshold': 25,
        'device_off_temperatures': {gas: 10},
        'schedules': [sched('gas_own', gas, 'very_cold', 19), sched('living_own', living, 'cold', 19)],
        'device_economics': {gas: {'heat_source': 'gas', 'efficiency': .9},
                             living: {'heat_source': 'heat_pump', 'cop': 3}},
        'gas_price_entity': 'sensor.gas_price', 'electricity_price_entity': 'sensor.elec',
        'price_policies': {'sensor.gas_price': {'mode': 'fixed_declared'},
                           'sensor.elec': {'mode': 'interval_dynamic', 'max_age_seconds': 7200}},
    }
    entry = MockConfigEntry(domain=DOMAIN, version=2, minor_version=4, data=data)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await refresh(hass, entry, isolate, advance=1)
    h18 = lambda: hass.data[DOMAIN][entry.entry_id].data.diagnostics.source_selection['source']
    assert h18()['outdoor_max_age_seconds'] == 7200
    hass.config_entries.async_update_entry(entry, options={**data, 'outdoor_temp_max_age_minutes': 240})
    await hass.async_block_till_done()
    await refresh(hass, entry, isolate, advance=70)
    assert entry.state.value == 'loaded'
    assert h18()['outdoor_max_age_seconds'] == 14400
    assert h18()['reason'] != 'weather_not_fresh_gas_safety'
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await refresh(hass, entry, isolate, advance=1)
    assert h18()['outdoor_max_age_seconds'] == 14400
    assert entry.options['price_policies'] == data['price_policies']
