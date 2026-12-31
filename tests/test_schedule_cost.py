from dataclasses import replace
import pytest
from custom_components.heating_control.models import DeviceDecision
from custom_components.heating_control.source_profile import profile
from bench.profile import GAS, ROOMS, PROFILE
from custom_components.heating_control.schedule_cost import shadow_cost


def decision(e, temp=19, mode='heat'):
    return DeviceDecision(e, mode == 'heat', ('schedule',), mode, temp, None)


def model(actual, cold=None, costs=None, home=True):
    return shadow_cost(actual, cold or {GAS: decision(GAS)}, costs or {}, profile(PROFILE),
                       anyone_home=home, outdoor_temp=9)


def test_living_vs_multiroom_and_resistance():
    living = ROOMS['living']
    first = model({living: decision(living)})
    actual = {e: decision(e) for e in ROOMS.values()}
    costs = {GAS: {'status': 'estimate', 'price_scope': 'all_in'},
             ROOMS['bathroom']: {'status': 'estimate', 'price_scope': 'all_in',
                'heat_source': 'electric_resistance', 'heat_cost_eur_per_kwh': .3}}
    multi = model(actual, costs=costs)
    assert len(first['electric_components']) == 1
    assert len(multi['electric_components']) == 4
    assert multi['electric_components'][ROOMS['bathroom']]['upper_eur_per_kwh_heat'] == .3
    assert multi['electric_total_eur_per_hour_interval'] is None


@pytest.mark.parametrize('home,temp', [(True,17), (False,16), (False,15)])
def test_away_night_and_schedule_changes(home,temp):
    living = ROOMS['living']
    result = model({living: decision(living, mode='off')}, {GAS: decision(GAS,temp)}, home=home)
    assert result['anyone_home'] == home
    assert result['gas_schedule_profile'][GAS]['target_temp'] == temp
    assert not result['electric_components']
    assert model({living: decision(living,21)})['electric_schedule_profile'][living]['target_temp'] == 21


def test_sparse_stale_history_never_becomes_zero_counterfactual():
    result = model({})
    assert result['gas_total_eur_per_hour_interval'] is None
    assert result['break_even_electricity_eur_per_kwh'] is None
    assert result['threshold_status'] == 'unidentifiable_not_zero'
    assert result['mode'] == 'shadow_only'
    assert result['missing_calibration']
    assert result['dispatch_policy'] == 'existing_profile_policy'


def test_house16_isolation_and_no_mutation():
    foreign = 'climate.house16'
    actual = {foreign: decision(foreign)}
    result = model(actual)
    assert result['electric_schedule_profile'] == {}
    assert actual[foreign] == decision(foreign)


from tests.test_house18 import runtime, cycle


@pytest.mark.asyncio
async def test_shadow_exception_does_not_change_dispatch(runtime, monkeypatch):
    import custom_components.heating_control.schedule_cost as module
    def fail(*args, **kwargs):
        raise ValueError('bad shadow input')
    monkeypatch.setattr(module, 'shadow_cost', fail)
    c, _, _ = runtime
    await cycle(runtime)
    diagnostic = c._economic_diagnostics['source']
    assert diagnostic['selected_source'] == 'gas'
    assert diagnostic['schedule_total_cost']['reason'] == 'shadow_diagnostics_error'
