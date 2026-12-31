"""Authorized very_cold-vs-actual schedule selection, real sole controller."""
import asyncio
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from bench.profile import GAS, ROOMS, PROFILE
from custom_components.heating_control.source_profile import validate_state
from custom_components.heating_control.controller import ClimateController
from tests.conftest import DummyHass, DummyState
from tests.test_calculate_heating_state import make_coordinator, freeze_time
from tests.test_economic_runtime_cycles import FakeDevices

L = ROOMS['living']
B = ROOMS['bathroom']
W = 'climate.house16'


def configuration():
    def schedule(id, entity, condition, temp, start='00:00', end='00:00', **kw):
        return dict(id=id, name=id, enabled=True, start_time=start, end_time=end,
                    device_entities=[entity], temp_condition=condition, hvac_mode='heat',
                    temperature=temp, fan_mode=None, only_when_home=True,
                    away_hvac_mode='heat', away_temperature=16, **kw)
    return {
        'source_control_enabled': True, **PROFILE, 'source_selection_mode': 'legacy_temperature',
        'climate_devices': [GAS, L, B, W], 'automatic_heating_enabled': True,
        'device_trackers': ['device_tracker.home'],
        'outdoor_temp_sensor': 'sensor.weather', 'outdoor_temp_very_cold_threshold': 5,
        'outdoor_temp_threshold': 18, 'outdoor_temp_cool_threshold': 25,
        'device_off_temperatures': {GAS: 10},
        'source_min_dwell_seconds': 60, 'source_confirm_savings_seconds': 30,
        'device_economics': {GAS: {'heat_source': 'gas', 'efficiency': .9},
                             L: {'heat_source': 'heat_pump', 'cop': 3}},
        'gas_price_entity': 'sensor.gas_price', 'electricity_price_entity': 'sensor.elec',
        'price_policies': {'sensor.gas_price': {'mode': 'fixed_declared'},
                           'sensor.elec': {'mode': 'interval_dynamic', 'max_age_seconds': 7200}},
        'schedules': [schedule('gasday', GAS, 'very_cold', 19, '07:00', '23:00'),
                      schedule('gasnight', GAS, 'very_cold', 17, '23:00', '07:00'),
                      schedule('living', L, 'cold', 19),
                      schedule('bath', B, 'very_cold', 21),
                      schedule('independent16', W, 'cold', 20)],
    }


@pytest.fixture
def runtime(monkeypatch):
    now = {'t': time.time()}
    monkeypatch.setattr(time, 'time', lambda: now['t'])
    freeze_time(monkeypatch, 12, 0)
    async def no_wait(*args): pass
    monkeypatch.setattr(asyncio, 'sleep', no_wait)
    hass = DummyHass()
    for e, mode, temp in [(GAS, 'heat', 10), (L, 'heat', 19), (B, 'off', 21), (W, 'heat', 20)]:
        hass.states.set(e, DummyState(mode, {'temperature': temp, 'hvac_modes': ['heat', 'off']}))
    for e, value in [('sensor.gas_price', '.126'), ('sensor.elec', '.9'), ('sensor.weather', '9.4')]:
        hass.states.set(e, SimpleNamespace(state=value, attributes={'unit_of_measurement': 'EUR/kWh',
                         'scope': 'variable_all_in'}, last_updated=datetime.fromtimestamp(now['t'] - 1, timezone.utc)))
    hass.states.set('device_tracker.home', DummyState('home', {}))
    cfg = configuration()
    c = make_coordinator(hass, cfg)
    c.config_entry.entry_id = 'house18_test'
    c._controller = ClimateController(hass, settle_seconds=0, final_settle=0,
                                      device_off_temperatures={GAS: 10})
    c._source_store = SimpleNamespace(async_save=AsyncMock())
    c._source_state = None
    c._house_store = SimpleNamespace(async_save=AsyncMock())
    c._house_state = {}
    c._add_watchdog_diagnostics = lambda s: s
    c._economic_handover = {}
    devices = FakeDevices(hass)
    hass.services = devices
    return c, devices, now


async def cycle(rt, advance=0):
    c, devices, now = rt
    now['t'] += advance
    return await c._async_update_data_internal()


def target(rt, entity):
    s = rt[0].hass.states.get(entity)
    return s.state, s.attributes['temperature']


def info(rt):
    return rt[0]._economic_diagnostics['source']


@pytest.mark.asyncio
async def test_live_94_expensive_electric_gas19_living_off_and_bath_exception(runtime):
    c, devices, _ = runtime
    first = await cycle(runtime)
    assert target(runtime, GAS) == ('heat', 19)
    assert info(runtime)['desired'][L]['hvac_mode'] == 'off'
    assert L in info(runtime)['pending_confirmation']
    assert first.diagnostics.outdoor_temp == 9.4
    assert first.diagnostics.outdoor_temp_state == 'cold'
    await cycle(runtime, 1)
    assert target(runtime, L)[0] == 'off'
    assert target(runtime, B) == ('heat', 21)  # exact very_cold exception, not blanket off
    assert target(runtime, W) == ('heat', 20)
    assert info(runtime)['selected_source'] == 'gas'
    calls = len(devices.calls)
    snap = await cycle(runtime, 1)
    assert len(devices.calls) == calls
    assert snap.device_decisions[GAS].target_temp == 19
    assert info(runtime)['desired'][GAS]['target_temp'] == 19


@pytest.mark.asyncio
async def test_tariff_reverse_dwell_confirmation_frost_and_no_churn(runtime):
    c, devices, now = runtime
    await cycle(runtime)
    await cycle(runtime, 1)
    devices.calls.clear()
    c.hass.states.get('sensor.elec').state = '.01'
    await cycle(runtime, 1)
    assert info(runtime)['selected_source'] == 'gas'
    assert info(runtime)['reason'].startswith('hold_dwell')
    await cycle(runtime, 61)
    assert info(runtime)['selected_source'] == 'electric'
    assert target(runtime, L) == ('heat', 19)
    assert target(runtime, GAS) == ('heat', 19)  # room confirmation first
    await cycle(runtime, 1)
    assert target(runtime, GAS) == ('heat', 10)
    assert target(runtime, B)[0] == 'off'
    assert not [x for x in devices.calls if x[1] == W]  # tariff doesn't touch16
    count = len(devices.calls)
    await cycle(runtime, 1)
    assert len(devices.calls) == count
    assert info(runtime)['desired'][GAS]['should_be_active'] is False
    assert info(runtime)['desired'][GAS]['target_temp'] == 10
    assert info(runtime)['desired'][GAS]['off_semantics'] == 'frost_setpoint'


@pytest.mark.asyncio
async def test_night_and_away_use_gas_own_schedules(runtime, monkeypatch):
    await cycle(runtime)
    freeze_time(monkeypatch, 23, 30)
    await cycle(runtime, 1)
    assert target(runtime, GAS) == ('heat', 17)
    runtime[0].hass.states.get('device_tracker.home').state = 'not_home'
    await cycle(runtime, 1)
    assert target(runtime, GAS) == ('heat', 16)


@pytest.mark.asyncio
@pytest.mark.parametrize('which', ['sensor.elec', 'sensor.weather'])
async def test_stale_inputs_select_gas_on_cold_start_and_keep_gas(runtime, which):
    c, _, now = runtime
    s = c.hass.states.get(which)
    s.last_updated = datetime.fromtimestamp(now['t'] - 8000, timezone.utc)
    await cycle(runtime)
    assert info(runtime)['selected_source'] == 'gas'
    assert target(runtime, GAS) == ('heat', 19)
    assert target(runtime, L) == ('heat', 19)  # retained until gas target acknowledged
    s.last_updated = datetime.fromtimestamp(now['t'], timezone.utc)
    await cycle(runtime, 1)
    await cycle(runtime, 1)
    assert info(runtime)['selected_source'] == 'gas'
    s.last_updated = datetime.fromtimestamp(now['t'] - 8000, timezone.utc)
    await cycle(runtime, 1)
    assert info(runtime)['selected_source'] == 'gas'
    assert target(runtime, GAS) == ('heat', 19)


@pytest.mark.asyncio
async def test_cold_guard_bypasses_electric_dwell(runtime):
    c, _, _ = runtime
    c.hass.states.get('sensor.elec').state = '.01'
    await cycle(runtime)
    assert info(runtime)['selected_source'] == 'electric'
    c.hass.states.get('sensor.weather').state = '4'
    await cycle(runtime, 1)
    assert info(runtime)['selected_source'] == 'gas'
    assert info(runtime)['reason'] == 'very_cold_gas_guard'
    assert target(runtime, GAS) == ('heat', 19)


@pytest.mark.asyncio
async def test_unavailable_gas_never_suppresses_electric(runtime):
    c, _, _ = runtime
    c.hass.states.get(GAS).state = 'unavailable'
    await cycle(runtime)
    assert info(runtime)['selected_source'] == 'legacy'
    assert target(runtime, L) == ('heat', 19)


@pytest.mark.asyncio
async def test_disabled_device_and_disabled_gas_schedule(runtime):
    c, devices, _ = runtime
    c.config_entry.data['disabled_devices'] = [L]
    snap = await cycle(runtime)
    assert snap.device_decisions[L].hvac_mode is None
    assert not [x for x in devices.calls if x[1] == L]
    c.config_entry.data['disabled_devices'] = []
    for s in c.config_entry.data['schedules']:
        if GAS in s['device_entities']: s['enabled'] = False
    await cycle(runtime, 1)
    assert info(runtime)['selected_source'] == 'legacy'
    assert target(runtime, L) == ('heat', 19)


@pytest.mark.asyncio
async def test_explicit_manual_group_hold_expires(runtime):
    c, devices, now = runtime
    c._house_state = {'confirmed_manual': {L: now['t'] + 10}}
    await cycle(runtime)
    assert not [x for x in devices.calls if x[1] in (GAS, L, B)]
    assert info(runtime)['reason'] == 'confirmed_manual_hold'
    await cycle(runtime, 11)
    assert target(runtime, GAS) == ('heat', 19)


@pytest.mark.asyncio
async def test_cooling_is_not_rewritten(runtime):
    c, _, _ = runtime
    for s in c.config_entry.data['schedules']:
        if L in s['device_entities']: s['hvac_mode'] = 'cool'
    c.hass.states.get(L).attributes['hvac_modes'].append('cool')
    snap = await cycle(runtime)
    assert info(runtime)['reason'] == 'cooling_legacy'
    assert snap.device_decisions[L].hvac_mode == 'cool'


def test_storage_schema():
    assert validate_state({'source': 'gas', 'since': float('nan')}, 100) == {}
    assert validate_state({'source': 'electric', 'since': 50}, 100) == {'source': 'electric', 'since': 50}

@pytest.mark.asyncio
async def test_near_tie_scope_and_price_uncertainty(runtime):
    c, _, now = runtime
    c.hass.states.get('sensor.elec').state = '.30'  # /pessimistic COP2.25 > gas.14
    await cycle(runtime)
    assert info(runtime)['selected_source'] == 'gas'
    c._source_state = None
    c.hass.states.get('sensor.elec').attributes['scope'] = 'energy_only'
    await cycle(runtime, 1)
    assert info(runtime)['selected_source'] == 'gas'
    c.hass.states.get('sensor.elec').attributes.update(scope='variable_all_in', lower_bound=.01, upper_bound=.9)
    c.hass.states.get('sensor.elec').state = '.01'
    await cycle(runtime, 1)
    assert info(runtime)['selected_source'] == 'gas'


@pytest.mark.asyncio
async def test_global_auto_off_preserves_frost(runtime):
    c, _, _ = runtime
    c.config_entry.data['automatic_heating_enabled'] = False
    await cycle(runtime)
    assert target(runtime, GAS) == ('heat', 10)
    assert target(runtime, L)[0] == 'off'


@pytest.mark.asyncio
async def test_unknown_price_retains_selection_and_does_not_restart_room(runtime):
    c, devices, _ = runtime
    await cycle(runtime)
    await cycle(runtime, 1)
    devices.calls.clear()
    c.hass.states.get('sensor.elec').state = 'unknown'
    await cycle(runtime, 1)
    assert info(runtime)['selected_source'] == 'gas'
    assert not devices.calls


@pytest.mark.asyncio
async def test_explicit_manual_api_holds_shared_group_then_cancel(runtime):
    c, devices, _ = runtime
    c.async_request_refresh = AsyncMock()
    await cycle(runtime)
    await c.async_set_manual_override(L, 600)
    devices.calls.clear()
    await cycle(runtime, 1)
    assert not devices.calls
    await c.async_set_manual_override(L, 0)
    await cycle(runtime, 1)
    assert info(runtime)['reason'] != 'confirmed_manual_hold'


@pytest.mark.asyncio
async def test_failed_gas_ack_keeps_room_heat_and_no_unbounded_resend(runtime):
    c, devices, _ = runtime
    devices.follow = 'never'
    await cycle(runtime)
    count = len(devices.calls)
    for _ in range(3): await cycle(runtime, 1)
    assert target(runtime, GAS) == ('heat', 10)
    assert target(runtime, L) == ('heat', 19)
    assert L in info(runtime)['pending_confirmation']
    assert not [x for x in devices.calls if x[1] == L and x[2] == 'off']
    assert len(devices.calls) == count


@pytest.mark.asyncio
async def test_dispatch_rechecks_manual_intent_after_planning(runtime):
    c, devices, now = runtime
    raw = c._calculate_heating_state()
    snap, changed = await c._async_source_selection(raw)
    # Intent arriving AFTER plan but BEFORE dispatch must still win atomically.
    c._house_state = {'confirmed_manual': {L: now['t'] + 100}}
    await c._async_apply_control(snap.device_decisions.values())
    assert not [x for x in devices.calls if x[1] in (GAS, L, B)]


@pytest.mark.asyncio
async def test_disabled_gas_and_bad_fuel_mapping_keep_actual(runtime):
    c, _, _ = runtime
    c.config_entry.data['disabled_devices'] = [GAS]
    snap = await cycle(runtime)
    assert snap.device_decisions[GAS].hvac_mode is None
    assert target(runtime, L) == ('heat', 19)
    c.config_entry.data['disabled_devices'] = []
    c.config_entry.data['device_economics'] = []
    await cycle(runtime, 1)
    assert info(runtime)['reason'] == 'gas_type_unconfigured_keep_actual'


@pytest.mark.asyncio
@pytest.mark.parametrize('which', ['sensor.weather', 'sensor.gas_price', 'sensor.elec'])
@pytest.mark.parametrize('fault', ['stale', 'missing', 'unknown'])
async def test_bad_inputs_from_electric_force_gas_without_dwell(runtime, which, fault):
    c, devices, now = runtime
    c.hass.states.get('sensor.elec').state = '.01'
    await cycle(runtime)
    assert info(runtime)['selected_source'] == 'electric'
    assert target(runtime, GAS) == ('heat', 10)
    c.config_entry.data['price_policies']['sensor.gas_price'] = {'mode': 'interval_dynamic', 'max_age_seconds': 7200}
    c._source_state.update(pending='gas', pending_since=now['t'])
    devices.calls.clear()
    if fault == 'stale':
        c.hass.states.get(which).last_updated = datetime.fromtimestamp(now['t'] - 8000, timezone.utc)
    elif fault == 'missing':
        c.hass.states._states.pop(which)
    else:
        c.hass.states.get(which).state = 'unknown'
    await cycle(runtime, 1)
    assert info(runtime)['selected_source'] == 'gas'
    assert info(runtime)['reason'].endswith('gas_safety')
    assert target(runtime, GAS) == ('heat', 19)
    assert 'pending' not in c._source_state and 'pending_since' not in c._source_state
    await cycle(runtime, 1)
    assert target(runtime, L)[0] == 'off'
    assert not [x for x in devices.calls if x[1] == W]


@pytest.mark.asyncio
@pytest.mark.parametrize('disabled', [False, True])
async def test_bad_weather_retains_actual_when_gas_unavailable_or_disabled(runtime, disabled):
    c, _, now = runtime
    c.hass.states.get('sensor.elec').state = '.01'
    await cycle(runtime)
    c.hass.states.get('sensor.weather').last_updated = datetime.fromtimestamp(now['t'] - 8000, timezone.utc)
    if disabled:
        c.config_entry.data['disabled_devices'] = [GAS]
    else:
        c.hass.states.get(GAS).state = 'unavailable'
    await cycle(runtime, 1)
    assert info(runtime)['selected_source'] == 'legacy'
    assert target(runtime, L) == ('heat', 19)


@pytest.mark.asyncio
@pytest.mark.parametrize('which', ['sensor.weather', 'sensor.gas_price', 'sensor.elec'])
async def test_unknown_input_cold_start_uses_available_gas(runtime, which):
    c, _, _ = runtime
    c.hass.states.get(which).state = 'unknown'
    await cycle(runtime)
    assert info(runtime)['selected_source'] == 'gas'
    assert info(runtime)['reason'].endswith('gas_safety')
    assert target(runtime, GAS) == ('heat', 19)
    assert 'pending' not in c._source_state
