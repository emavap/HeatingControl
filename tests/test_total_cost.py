"""Synthetic engineering inputs only: these are NOT commissioned house values."""
import copy
import json
from datetime import datetime, timezone
import pytest
from custom_components.heating_control.total_cost import validate, evaluate
from custom_components.heating_control.models import DeviceDecision

G='climate.test_gas'
L='climate.test_living'
B='climate.test_bath'
NOW=1800000000


def d(e, temp=19, mode='heat'):
    return DeviceDecision(e, mode=='heat', ('test_schedule',), mode, temp, None)


def config():
    return dict(mode='active', gas_entity=G, electric_entities=[L,B],
                heat_loss_w_per_k={G:[500,500],L:[80,80],B:[30,30]},
                gas_frost_thermal_kw=[0,0], rebound_electric_kw={'gas':[0,0],'electric':[0,0]},
                rebound_gas_thermal_kw={'gas':[0,0],'electric':[0,0]},
                evidence_at=NOW-1, basis='SYNTHETIC TEST ONLY', partial_coverage_accepted=True,
                gas_efficiency_uncertainty=0, cop_uncertainty=0,
                relative_margin=0, absolute_margin_eur_h=0)


def prices(p=.3):
    common=dict(status='estimate',price_scope='variable_all_in')
    return {G:dict(common,heat_source='gas',price=.1,efficiency=1),
            L:dict(common,heat_source='heat_pump',price=p,cop=3),
            B:dict(common,heat_source='electric_resistance',price=p,efficiency=1)}


def profiles(bath=False):
    return ({G:d(G,10,'off'),L:d(L),B:d(B,19,'heat' if bath else 'off')},
            {G:d(G),L:d(L,19,'off'),B:d(B,19,'off')})


def run(c=None,p=None,t=9,home=True,actual=None,cold=None):
    a,b=profiles()
    return evaluate(c or config(),actual or a,cold or b,p or prices(),t,NOW,anyone_home=home)


def test_exact_totals_and_threshold_living_only():
    r=run()
    assert r['missing']==[]
    assert r['gas_total_eur_h']==[.5,.5]
    assert r['electric_total_eur_h']==pytest.approx([.08,.08])
    assert r['break_even_electricity_eur_kwh']==pytest.approx(1.875)
    assert r['selected_source']=='electric'
    assert r['savings_percent']==pytest.approx(84)


def test_resistance_multiroom_and_gas_auxiliary():
    a,b=profiles(True)
    r=run(actual=a,cold=b)
    assert r['electric_total_eur_h']==pytest.approx([.17,.17])
    a[B]=d(B,40)
    c=config();c['heat_loss_w_per_k'][B]=[300,300]
    assert run(c,actual=a,cold=b)['selected_source']=='gas'
    b[B]=d(B)
    assert run(actual=a,cold=b)['break_even_electricity_eur_kwh'] is not None


@pytest.mark.parametrize('temp,home',[(17,True),(16,False),(15,False)])
def test_night_away_derive_targets(temp,home):
    a,b=profiles();b[G]=d(G,temp)
    r=run(actual=a,cold=b,home=home)
    assert r['gas_total_eur_h'][0]==pytest.approx((temp-9)*.05)
    assert r['anyone_home']==home
    a[L]=d(L,21)
    assert run(actual=a,cold=b)['electric_total_eur_h'][0] > r['electric_total_eur_h'][0]


def test_rebound_and_frost_are_not_ignored():
    c=config();c['gas_frost_thermal_kw']=[.5,1]
    c['rebound_electric_kw']['electric']=[.1,.2]
    r=run(c)
    assert r['electric_total_eur_h']==pytest.approx([.16,.24])
    assert r['selected_source']=='electric'


def test_sparse_stale_future_missing_load_and_scope_gas_fallback():
    for key in ['heat_loss_w_per_k','gas_frost_thermal_kw','rebound_electric_kw','rebound_gas_thermal_kw','evidence_at','basis']:
        c=config();c.pop(key)
        r=run(c);assert r['selected_source']=='gas';assert r['missing'];assert r['electric_total_eur_h'] is None
    for stamp in [NOW-700000,NOW+1]:
        c=config();c['evidence_at']=stamp
        assert run(c)['selected_source']=='gas'
    p=prices();p[L]['price_scope']='energy_only'
    assert run(p=p)['selected_source']=='gas'


def test_uncertainty_and_near_tie_gas():
    c=config();c['heat_loss_w_per_k'][L]=[80,600]
    r=run(c)
    assert r['selected_source']=='gas'
    assert r['reason']=='total_gas_uncertainty_or_near_tie'
    assert run(p=prices(1.875))['selected_source']=='gas'


@pytest.mark.parametrize('patch',[
    {'heat_loss_w_per_k':{L:[2,1]}}, {'heat_loss_w_per_k':{L:[True,1]}},
    {'cop_uncertainty':1}, {'mode':'shadow'}, {'relative_margin':-1},
    {'gas_frost_thermal_kw':[0,float('nan')]}, {'unknown':3},
    {'electric_entities':[L,L]}, {'power_sensors':{L:'switch.bad'}}])
def test_schema_rejects_bad_inputs(patch):
    c=config();c.update(patch)
    with pytest.raises((ValueError,TypeError)):validate(c)


def test_negative_price_interval_sign_correct_and_no_mutation():
    c=config();p=prices(-.3);saved=copy.deepcopy(c)
    c['cop_uncertainty']=.25
    r=run(c,p)
    assert r['electric_total_eur_h'][0] < r['electric_total_eur_h'][1] < 0
    assert c['heat_loss_w_per_k']==saved['heat_loss_w_per_k']


from tests.test_house18 import runtime, cycle, GAS, L as LIVE_L, B as LIVE_B, W


def runtime_model(now):
    c=config();c.update(gas_entity=GAS,electric_entities=[LIVE_L],
                       heat_loss_w_per_k={GAS:[500,500],LIVE_L:[80,80]},evidence_at=now-1)
    return c


@pytest.mark.asyncio
async def test_active_total_not_old_unit_threshold_controls(runtime):
    c,devices,now=runtime
    c.config_entry.data['disabled_devices']=[LIVE_B]
    c.config_entry.data['schedule_total_cost']=runtime_model(now['t'])
    await cycle(runtime)
    h=c._economic_diagnostics['house18']
    assert h['selected_source']=='electric'  # .9 EUR/kWh fails old per-unit test, but selective total wins
    assert h['reason']=='total_electric_clearly_cheaper'
    assert h['schedule_total_cost']['mode']=='active'
    assert c.hass.states.get(W).state=='heat'  # independent House16


@pytest.mark.asyncio
async def test_active_missing_evidence_overrides_dwell_with_gas(runtime):
    c,_,now=runtime
    c.config_entry.data['disabled_devices']=[LIVE_B]
    model=runtime_model(now['t']);c.config_entry.data['schedule_total_cost']=model
    await cycle(runtime)
    assert c._economic_diagnostics['house18']['selected_source']=='electric'
    model.pop('evidence_at')
    await cycle(runtime)
    assert c._economic_diagnostics['house18']['selected_source']=='gas'
    assert c._economic_diagnostics['house18']['reason']=='total_cost_missing_calibration'


@pytest.mark.asyncio
async def test_active_scope_cannot_add_house16(runtime):
    c,_,now=runtime
    model=runtime_model(now['t']);model['electric_entities'].append(W)
    c.config_entry.data['schedule_total_cost']=model
    await cycle(runtime)
    assert c._economic_diagnostics['house18']['reason']=='total_cost_scope_invalid'
    assert c.hass.states.get(W).state=='heat'


@pytest.mark.asyncio
async def test_supported_options_editor_validates_and_preserves_settings():
    from custom_components.heating_control.config_flow import HeatingControlConfigFlow
    flow=HeatingControlConfigFlow()
    flow._global_settings={'unknown':{'preserve':1},'disabled_devices':['climate.keep'],
                           'schedules':[{'id':'keep'}]}
    async def next_step(): return {'type':'next'}
    flow.async_step_gas_conversion=next_step
    base={'house18_economic_control':True,'source_selection_mode':'legacy_temperature',
          'gas_price_entity':'sensor.gas','electricity_price_entity':'sensor.elec'}
    bad=await flow.async_step_economic_prices(dict(base,schedule_total_cost_json='{bad'))
    assert bad['errors']=={'base':'invalid_economics'}
    assert 'schedule_total_cost' not in flow._global_settings
    ok=await flow.async_step_economic_prices(dict(base,schedule_total_cost_json=json.dumps(config())))
    assert ok['type']=='next'
    assert flow._global_settings['schedule_total_cost']['mode']=='active'
    assert 'schedule_total_cost_json' not in flow._global_settings
    assert flow._global_settings['unknown']=={'preserve':1}
    assert flow._global_settings['disabled_devices']==['climate.keep']
    assert flow._global_settings['schedules']==[{'id':'keep'}]
    saved=copy.deepcopy(flow._global_settings['schedule_total_cost'])
    await flow.async_step_economic_prices(base)
    assert flow._global_settings['schedule_total_cost']==saved


@pytest.mark.asyncio
async def test_active_cold_manual_stale_and_dwell_safety(runtime):
    c,_,now=runtime
    c.config_entry.data['disabled_devices']=[LIVE_B]
    c.config_entry.data['schedule_total_cost']=runtime_model(now['t'])
    await cycle(runtime)
    assert c._economic_diagnostics['house18']['selected_source']=='electric'
    c.config_entry.data['schedule_total_cost']['heat_loss_w_per_k'][LIVE_L]=[1000,1000]
    await cycle(runtime)
    assert c._economic_diagnostics['house18']['reason'].startswith('hold_dwell:total_')
    c._house_state={'confirmed_manual':{LIVE_L:now['t']+100}}
    await cycle(runtime)
    assert c._economic_diagnostics['house18']['reason']=='confirmed_manual_hold'
    c._house_state={}
    c.hass.states.get('sensor.elec').last_updated=datetime.fromtimestamp(now['t']-8000,timezone.utc)
    await cycle(runtime)
    assert c._economic_diagnostics['house18']['selected_source']=='gas'
    c.hass.states.get('sensor.weather').state='4'
    await cycle(runtime)
    assert c._economic_diagnostics['house18']['reason']=='very_cold_gas_guard'
