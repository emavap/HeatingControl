"""Real Home Assistant core: a second boiler follows the source decision. Simulated devices only."""
import asyncio
import copy
import time

import pytest
from homeassistant.helpers.template import Template
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.heating_control.const import DOMAIN
from custom_components.heating_control.house18 import GAS, ROOMS
from tests_staging.test_real_ha_setup import isolate, refresh  # noqa: F401

L, W = ROOMS['living'], 'climate.second_boiler'
PRICE = {'unit_of_measurement': 'EUR/kWh', 'scope': 'variable_all_in'}
FOLLOW = {'follow_source_enabled': True, 'follow_source_devices': [W], 'follow_source_floor': 17.0}


def sched(id, entity, start, home, away, mode='heat', band='always'):
    return {'id': id, 'name': id, 'enabled': True, 'start_time': start, 'device_entities': [entity],
            'temperature': home, 'hvac_mode': mode, 'fan_mode': 'auto', 'only_when_home': False,
            'away_hvac_mode': mode, 'away_temperature': away, 'temp_condition': band,
            'schedule_device_trackers': []}


def options(**extra):
    return {
        'house18_economic_control': True, 'source_selection_mode': 'legacy_temperature',
        'house18_min_dwell_seconds': 60, 'house18_confirm_savings_seconds': 0,
        'climate_devices': [W, GAS, L], 'automatic_heating_enabled': True,
        'device_trackers': ['device_tracker.phone'], 'disabled_devices': [],
        'outdoor_temp_sensor': 'sensor.out', 'outdoor_temp_very_cold_threshold': 5.0,
        'outdoor_temp_threshold': 18.0, 'outdoor_temp_cool_threshold': 25.0,
        'device_off_temperatures': {GAS: 10.0}, 'unknown_future_option': {'keep': [1, 2]},
        'schedules': [sched('gas', GAS, '00:00', 19.0, 16.0, band='very_cold'),
                      sched('living', L, '00:00', 19.0, 16.0, band='cold'),
                      sched('second', W, '00:00', 19.0, 16.0, mode='auto')],
        'device_economics': {GAS: {'heat_source': 'gas', 'efficiency': .9},
                             L: {'heat_source': 'heat_pump', 'cop': 3.0, 'cop_source': 'user_estimate'}},
        'gas_price_entity': 'sensor.gas_price', 'electricity_price_entity': 'sensor.elec',
        'price_policies': {'sensor.gas_price': {'mode': 'fixed_declared', 'max_age_seconds': 7200},
                           'sensor.elec': {'mode': 'interval_dynamic', 'max_age_seconds': 7200}},
        'relative_heat_ratio': {'mode': 'active', 'zone_groups': {L: '1'}}, **extra}


@pytest.fixture
def world(hass):
    hass.states.async_set(GAS, 'heat', {'temperature': 10, 'hvac_modes': ['heat', 'off']})
    hass.states.async_set(L, 'off', {'temperature': 19, 'hvac_modes': ['heat', 'off']})
    hass.states.async_set(W, 'auto', {'temperature': 19, 'hvac_modes': ['auto'], 'min_temp': 10,
                                     'max_temp': 24, 'target_temp_step': .5, 'friendly_name': 'Second'})
    hass.states.async_set('sensor.gas_price', '.126', PRICE)
    hass.states.async_set('sensor.elec', '.9', PRICE)
    hass.states.async_set('sensor.out', '9.4', {'unit_of_measurement': '°C'})
    hass.states.async_set('device_tracker.phone', 'home')
    calls, gate = [], {}

    async def handler(call):
        entity = call.data['entity_id']
        calls.append((entity, call.service, call.data.get('hvac_mode', call.data.get('temperature'))))
        if entity in gate:
            await gate[entity].wait()
        old = hass.states.get(entity)
        attrs = dict(old.attributes)
        if 'temperature' in call.data:
            attrs['temperature'] = call.data['temperature']
        hass.states.async_set(entity, call.data.get('hvac_mode', old.state), attrs)
    for service in ('set_hvac_mode', 'set_temperature', 'set_fan_mode'):
        hass.services.async_register('climate', service, handler)
    return calls, gate


async def setup(hass, opts):
    entry = MockConfigEntry(domain=DOMAIN, version=2, minor_version=4, data={'climate_devices': []}, options=opts)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def goal(hass, entity=W):
    return hass.states.get(entity).attributes['temperature']


def picture(hass):
    return hass.states.get('sensor.heating_control_decision_diagnostics').attributes['source_selection']


async def go(hass, entry, clock, elec):
    hass.states.async_set('sensor.elec', str(elec), PRICE)
    for _ in range(4):
        await refresh(hass, entry, clock, advance=70)


async def test_lifecycle_restart_and_presence(hass, world, isolate):
    calls, _ = world
    entry = await setup(hass, options(**FOLLOW))
    assert picture(hass)['house18']['selected_source'] == 'gas' and goal(hass) == 19
    calls.clear()
    await go(hass, entry, isolate, .10)
    assert picture(hass)['house18']['selected_source'] == 'electric'
    assert goal(hass) == 17 and goal(hass, GAS) == 10
    assert [c for c in calls if c[0] == W] == [(W, 'set_temperature', 17.0)]
    info = picture(hass)['followers'][W]
    assert (info['scheduled_target'], info['applied_target'], info['reason']) == (19.0, 17.0, 'reduced_to_floor')
    # Restart while electric, after a manual change: the reduced target comes back.
    hass.states.async_set(W, 'auto', {**hass.states.get(W).attributes, 'temperature': 21})
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert goal(hass) == 17
    hass.states.async_set('device_tracker.phone', 'not_home')
    await refresh(hass, entry, isolate)
    assert goal(hass) == 16
    hass.states.async_set('device_tracker.phone', 'home')
    await refresh(hass, entry, isolate)
    assert goal(hass) == 17
    # Cold guard, then a restart on gas.
    hass.states.async_set('sensor.out', '4.0', {'unit_of_measurement': '°C'})
    await refresh(hass, entry, isolate)
    assert picture(hass)['house18']['reason'] == 'very_cold_gas_guard' and goal(hass) == 19
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert goal(hass) == 19
    assert not [c for c in calls if c[0] == W and c[2] == 'off']


async def test_hanging_second_boiler_never_delays_the_profile(hass, world, isolate):
    calls, gate = world
    entry = await setup(hass, options(**FOLLOW))
    gate[W] = asyncio.Event()
    hass.states.async_set('sensor.elec', '.10', PRICE)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    for _ in range(5):
        isolate['t'] += 70
        await asyncio.wait_for(coordinator.async_refresh(), 5)
    assert goal(hass, GAS) == 10 and hass.states.get(L).state == 'heat' and goal(hass) == 19
    gate[W].set()
    await hass.async_block_till_done()
    assert goal(hass) == 17


async def test_master_switch_and_missing_thermostat(hass, world, isolate):
    calls, _ = world
    entry = await setup(hass, options(**FOLLOW))
    await go(hass, entry, isolate, .10)
    calls.clear()
    coordinator = hass.data[DOMAIN][entry.entry_id]
    await coordinator.async_set_master_enabled(False)
    await hass.async_block_till_done()
    assert not [c for c in calls if c[0] == W] and goal(hass) == 17
    await coordinator.async_set_master_enabled(True)
    await hass.async_block_till_done()
    # Master off removed the electric demand, so the shared decision is gas now.
    assert picture(hass)['house18']['selected_source'] == 'gas' and goal(hass) == 19
    await go(hass, entry, isolate, .10)
    assert goal(hass) == 17
    kept = hass.states.get(W)
    hass.states.async_remove(W)
    await go(hass, entry, isolate, .9)
    assert goal(hass, GAS) == 19 and coordinator.last_update_success
    hass.states.async_set(W, kept.state, kept.attributes)
    await refresh(hass, entry, isolate)
    assert goal(hass) == 19


async def walk(hass, entry, prices=None, meanwhile=None):
    """Submit the official options flow like the UI: every shown value unchanged except `prices`."""
    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    for _ in range(20):
        if result['type'] != 'form':
            return result
        values = {}
        for marker in result['data_schema'].schema:
            suggested = (marker.description or {}).get('suggested_value')
            if suggested not in (None, ''):
                values[str(marker)] = suggested
        if result['step_id'] == 'economic_prices':
            values.update(prices or {})
            if meanwhile:
                await meanwhile()
        result = await flow.async_configure(result['flow_id'], values)
        assert not result.get('errors'), result
    raise AssertionError('flow did not finish')


async def test_options_round_trip_keeps_everything_else(hass, world, isolate):
    before = options()
    entry = await setup(hass, copy.deepcopy(before))
    assert 'followers' not in picture(hass)
    # A save without choosing anything keeps the feature off and all behaviour.
    assert (await walk(hass, entry))['type'] == 'create_entry'
    await hass.async_block_till_done()
    neutral = dict(entry.options)
    assert neutral['follow_source_enabled'] is False
    # Turn on with only the three documented values.
    await walk(hass, entry, FOLLOW)
    await hass.async_block_till_done()
    after = dict(entry.options)
    assert {k for k in after if after[k] != neutral.get(k)} == {'follow_source_enabled', 'follow_source_devices'}
    for key, value in before.items():
        if key not in ('relative_heat_ratio', 'device_economics', 'schedules'):
            assert after[key] == value, key
    assert after['schedules'] == before['schedules']
    assert after['relative_heat_ratio']['zone_groups'] == {L: '1'}
    await go(hass, entry, isolate, .10)
    assert goal(hass) == 17
    # An untouched later save changes nothing at all.
    await walk(hass, entry)
    await hass.async_block_till_done()
    assert dict(entry.options) == after
    # Off again: the schedule returns by itself after the reload.
    await walk(hass, entry, {'follow_source_enabled': False})
    await hass.async_block_till_done()
    assert picture(hass)['house18']['selected_source'] == 'electric'
    assert goal(hass) == 19 and 'followers' not in picture(hass)


async def test_switch_used_during_the_flow_survives(hass, world, isolate):
    entry = await setup(hass, options())
    coordinator = hass.data[DOMAIN][entry.entry_id]
    async def meanwhile():
        await coordinator.async_set_device_enabled(device_entity_id=W, enabled=False)
        await coordinator.async_set_schedule_enabled(schedule_id='living', enabled=False)
        await coordinator.async_set_master_enabled(False)
        await hass.async_block_till_done()
    await walk(hass, entry, meanwhile=meanwhile)
    await hass.async_block_till_done()
    assert entry.options['disabled_devices'] == [W]
    assert entry.options['automatic_heating_enabled'] is False
    assert [s['enabled'] for s in entry.options['schedules']] == [True, False, True]


async def test_invalid_choice_is_rejected_by_the_real_flow(hass, world):
    entry = await setup(hass, options())
    with pytest.raises(AssertionError, match='invalid_follow_devices'):
        await walk(hass, entry, {**FOLLOW, 'follow_source_devices': [GAS]})


async def test_dashboard_card_renders_live_values(hass, world, isolate):
    from custom_components.heating_control.dashboard import HeatingControlDashboardStrategy
    entry = await setup(hass, options(**FOLLOW))
    async def cards():
        view = (await HeatingControlDashboardStrategy(hass, {'entry_id': entry.entry_id}).async_generate())
        return [c['content'] for c in view['views'][0]['cards'][0]['cards'] if 'Following the source' in
                str(c.get('content'))]
    card, = await cards()
    await go(hass, entry, isolate, .10)
    text = Template(card, hass).async_render(parse_result=False)
    for part in ('**Second**: following', 'source electric', 'Scheduled 19.0°', 'applied 17.0°',
                 'thermostat now 17.0°', 'Reason: reduced to floor'):
        assert part in text, text
    hass.states.async_remove('sensor.heating_control_decision_diagnostics')
    assert 'no data' in Template(card, hass).async_render(parse_result=False)
    hass.config_entries.async_update_entry(entry, options=options())
    await hass.async_block_till_done()
    assert await cards() == []


async def test_downgrade_keeps_options_readable(hass, world):
    """2.12.2 ignores the new keys: same config version, nothing migrated."""
    entry = await setup(hass, options(**FOLLOW))
    assert (entry.version, entry.minor_version) == (2, 4)
