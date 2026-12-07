import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from custom_components.heating_control.house_arbiter import validated_state, reconcile, DEFAULT_POLICY, _clearly_cheaper
from custom_components.heating_control.demand_modes import eligible, validate_zone_modes
from tests.test_house_arbiter import run, GAS, NOW
from tests.test_climate_controller import make_controller, capture_background_tasks
from custom_components.heating_control.models import DeviceDecision
from tests.conftest import DummyState

@pytest.mark.parametrize('bad',['unknown',float('nan'),float('inf'),{},True])
def test_invalid_observed_setpoint_is_unknown(bad):
    r,_=reconcile(GAS,True,'heat',None,NOW,None,DEFAULT_POLICY,gas=True,desired_setpoint=19,observed_setpoint=bad)
    assert r['reason']=='observation_unknown'

@pytest.mark.parametrize('bad',[{'external':{'x':{}}},{'external':[]},{'confirmed_manual':{'x':'bad'}},{'external':{'x':{'first_seen':0,'attempts':'two','next_try':None}}}])
def test_nested_store_validation(bad):
    assert validated_state(bad,NOW)['external']=={}
    run(state=bad)

@pytest.mark.parametrize('mode,target,observed,actual,expected',[
    ('heat',10,'heat',19,True),('heat',10,'off',None,True),
    ('off',None,'heat',19,True),('off',None,'off',19,False),
    (None,None,'heat',19,False)])
def test_effective_inactive_gas(mode,target,observed,actual,expected):
    p=run(observed={GAS:observed}, desired_modes={GAS:mode},desired_setpoints={GAS:target},observed_setpoints={GAS:actual},state={'external':{GAS:{'first_seen':0,'attempts':0,'next_try':None}}})
    assert (p.reconcile.get(GAS,{}).get('action')=='send_desired') is expected

@pytest.mark.parametrize('electric,gas,win',[(.125,.125,False),(.124,.125,False),(.14,.125,False),(.08,.125,True)])
def test_gas_preferred_tie_neartie_overlap(electric,gas,win):
    assert _clearly_cheaper(electric,gas,DEFAULT_POLICY) is win

def test_cooling_is_explicit_capability_and_zone_exclusive():
    for kind in ('gas','resistance'):
        assert not eligible(kind,'cool',['heat','cool'],True)
    assert not eligible('heat_pump','cool',['heat','cool'],False)
    assert eligible('heat_pump','cool',['heat','cool'],True)
    assert validate_zone_modes({'old':['heat'],'new':['cool']})
    with pytest.raises(ValueError):validate_zone_modes({'shared':['heat','cool']})

@pytest.mark.asyncio
@pytest.mark.parametrize('new_mode',['off',None])
async def test_old_retry_cannot_follow_new_off_or_disable(dummy_hass,no_sleep,new_mode):
    e='climate.test';dummy_hass.states.set(e,DummyState('off',{'hvac_modes':['heat','off']}))
    c=make_controller(dummy_hass);tasks=capture_background_tasks(dummy_hass)
    await c.async_apply([DeviceDecision(e,True,(),'heat',19,None)])
    old=tasks.pop(0)
    await c.async_apply([DeviceDecision(e,False,(),new_mode,None,None)])
    before=len(dummy_hass.services.calls)
    await old
    assert len(dummy_hass.services.calls)==before
    for task in tasks:task.close()

@pytest.mark.asyncio
async def test_inflight_retry_serialized_before_new_off(dummy_hass,no_sleep):
    e='climate.test';dummy_hass.states.set(e,DummyState('off',{'hvac_modes':['heat','off']}))
    c=make_controller(dummy_hass);tasks=capture_background_tasks(dummy_hass)
    c._observation_generations[e]=1
    entered,release=asyncio.Event(),asyncio.Event();commands=[]
    async def send(entity,service,data,description):
        commands.append((service,data.copy()))
        if data.get('hvac_mode')=='heat':
            entered.set();await release.wait()
        return True
    c._send_climate_command=send
    retry=asyncio.create_task(c._async_verify_observed_state(e,'heat',19,None,retry_allowed=True,generation=1))
    await entered.wait()
    off=asyncio.create_task(c.async_apply([DeviceDecision(e,False,(),'off',None,None)]))
    # Retry owns the lock until its dispatch completes; new off must be last.
    release.set();await asyncio.gather(retry,off)
    assert commands[-1][1].get('hvac_mode')=='off'
    for task in tasks:task.close()

@pytest.mark.asyncio
async def test_cancelled_retry_releases_writer_lock(dummy_hass,no_sleep):
    e='climate.test';dummy_hass.states.set(e,DummyState('off',{'hvac_modes':['heat','off']}))
    c=make_controller(dummy_hass);tasks=capture_background_tasks(dummy_hass);c._observation_generations[e]=1
    entered=asyncio.Event()
    async def send(*args):
        entered.set();await asyncio.Event().wait()
    c._send_climate_command=send
    retry=asyncio.create_task(c._async_verify_observed_state(e,'heat',19,None,retry_allowed=True,generation=1))
    await entered.wait();retry.cancel()
    with pytest.raises(asyncio.CancelledError):await retry
    assert not c._command_lock.locked()
    await c.async_apply([DeviceDecision(e,False,(),None,None,None)])
    assert c._observation_generations[e]!=1
    for task in tasks:task.close()

@pytest.mark.asyncio
async def test_retry_cannot_overtake_interlock_off(dummy_hass,no_sleep):
    e='climate.test';dummy_hass.states.set(e,DummyState('heat',{'hvac_modes':['heat','off'],'temperature':10}))
    c=make_controller(dummy_hass);tasks=capture_background_tasks(dummy_hass);c._observation_generations[e]=1
    entered,release=asyncio.Event(),asyncio.Event();commands=[]
    async def send(entity,service,data,description):
        commands.append(data.copy())
        if data.get('hvac_mode')=='heat':entered.set();await release.wait()
        if 'hvac_mode' in data:dummy_hass.states.set(e,DummyState(data['hvac_mode'],{'hvac_modes':['heat','off']}))
        return True
    c._send_climate_command=send
    retry=asyncio.create_task(c._async_verify_observed_state(e,'heat',19,None,retry_allowed=True,generation=1))
    await entered.wait()
    handover={'decisions':[DeviceDecision(e,False,(),'off',None,None)],'phase':None}
    off=asyncio.create_task(c.async_interlock_step(handover,1000))
    release.set();await asyncio.gather(retry,off)
    assert commands[-1].get('hvac_mode')=='off'
    for task in tasks:task.close()

@pytest.mark.asyncio
async def test_cancel_during_apply_settle_releases_lock(dummy_hass,monkeypatch):
    e='climate.test';dummy_hass.states.set(e,DummyState('off',{'hvac_modes':['heat','off']}))
    c=make_controller(dummy_hass);entered=asyncio.Event()
    async def settle(*args):entered.set();await asyncio.Event().wait()
    monkeypatch.setattr('custom_components.heating_control.controller.asyncio.sleep',settle)
    task=asyncio.create_task(c.async_apply([DeviceDecision(e,True,(),'heat',19,None)]))
    await entered.wait();task.cancel()
    with pytest.raises(asyncio.CancelledError):await task
    assert not c._command_lock.locked()
    await c.async_apply([DeviceDecision(e,False,(),None,None,None)])

@pytest.mark.asyncio
async def test_old_heat_verifier_cannot_revive_after_cancelled_off(dummy_hass,monkeypatch):
    e='climate.test';dummy_hass.states.set(e,DummyState('heat',{'hvac_modes':['heat','off'],'temperature':19}))
    c=make_controller(dummy_hass);tasks=capture_background_tasks(dummy_hass)
    c._schedule_observed_state_check(e,'heat',19,None)
    old=tasks.pop();old_generation=c._observation_generations[e]
    entered=asyncio.Event()
    async def settle(*args):entered.set();await asyncio.Event().wait()
    monkeypatch.setattr('custom_components.heating_control.controller.asyncio.sleep',settle)
    off=asyncio.create_task(c.async_apply([DeviceDecision(e,False,(),'off',None,None)]))
    await entered.wait();off.cancel()
    with pytest.raises(asyncio.CancelledError):await off
    assert c._observation_generations[e]!=old_generation
    async def no_wait(*args):pass
    monkeypatch.setattr('custom_components.heating_control.controller.asyncio.sleep',no_wait)
    before=len(dummy_hass.services.calls);await old
    assert len(dummy_hass.services.calls)==before

@pytest.mark.asyncio
async def test_retired_owner_cannot_dispatch_delayed_verifier(dummy_hass,no_sleep):
    e='climate.test';dummy_hass.states.set(e,DummyState('off',{'hvac_modes':['heat','off']}))
    c=make_controller(dummy_hass);tasks=capture_background_tasks(dummy_hass)
    c._schedule_observed_state_check(e,'heat',19,None);old=tasks.pop()
    await c.async_shutdown()
    await old;await c.async_apply([DeviceDecision(e,True,(),'heat',19,None)])
    assert dummy_hass.services.calls==[]

@pytest.mark.parametrize('current',[None,'climate.g','climate.hp'])
@pytest.mark.parametrize('hp_cost,gas_low,winner',[(.1,.1,'climate.g'),(.099,.1,'climate.g'),(.095,.09,'climate.g'),(.05,.1,'climate.hp')])
def test_pair_gas_ties_all_incumbents(current,hp_cost,gas_low,winner):
    from custom_components.heating_control.economic_dispatch import choose
    zone={'members':['climate.g','climate.hp'],'heat_pump_capable_bands':['cold'],
          'cop_by_band':{'cold':1},'cop_uncertainty':0,'confirm_savings_seconds':0,'min_dwell_seconds':100}
    costs={'climate.g':{'status':'estimate','price_scope':'same','heat_cost_eur_per_kwh':.1,'heat_cost_price_interval':[gas_low,.1]},
           'climate.hp':{'status':'estimate','price_scope':'same','price':hp_cost}}
    assert choose(zone,costs,'cold',current,0,1000,gas='climate.g')[0]==winner
    if current and current!=winner:
        assert choose(zone,costs,'cold',current,950,1000,gas='climate.g')[1]=='hold_dwell'

@pytest.mark.asyncio
async def test_shutdown_drains_inflight_service_and_blocks_remaining_steps(dummy_hass,no_sleep):
    e='climate.test';dummy_hass.states.set(e,DummyState('off',{'hvac_modes':['heat','off']}))
    c=make_controller(dummy_hass);entered,release=asyncio.Event(),asyncio.Event();calls=[]
    async def service(domain,name,data,blocking=False):
        calls.append(name);entered.set();await release.wait()
    dummy_hass.services.async_call=service
    apply=asyncio.create_task(c.async_apply([DeviceDecision(e,True,(),'heat',19,None)]))
    await entered.wait()
    shutdown=asyncio.create_task(c.async_shutdown())
    # Let shutdown revoke synchronously before releasing in-flight service.
    while not c._retired:
        await asyncio.get_running_loop().run_in_executor(None,lambda:None)
    assert not shutdown.done()
    release.set();await asyncio.gather(apply,shutdown)
    assert calls==['set_hvac_mode']
    assert not c._verification_tasks

@pytest.mark.asyncio
async def test_shutdown_cancels_and_drains_tracked_verification(dummy_hass):
    c=make_controller(dummy_hass)
    dummy_hass.async_create_task=asyncio.create_task
    c._schedule_observed_state_check('climate.test','heat',19,None)
    tracked=list(c._verification_tasks)
    assert tracked
    await c.async_shutdown()
    assert all(t.done() for t in tracked)
    assert all(t.cancelled() for t in tracked)
    assert not c._verification_tasks
