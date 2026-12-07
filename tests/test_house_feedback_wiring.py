"""Bounded gas-backed stage: no pair actuator or unexpected heating."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import pytest
from custom_components.heating_control.coordinator import HeatingControlCoordinator
from custom_components.heating_control.models import DeviceDecision

G,H='climate.gas','climate.heater'

@pytest.mark.asyncio
async def test_reconcile_persists_before_off_and_never_room_on():
    c=object.__new__(HeatingControlCoordinator)
    c.config_entry=SimpleNamespace(options={'house_control_stage':'reconcile','house_gas_entity':G},data={})
    c.hass=SimpleNamespace(states=SimpleNamespace(get=lambda e:SimpleNamespace(state='heat',attributes={'temperature':19})))
    c._house_store=SimpleNamespace(async_save=AsyncMock())
    c._house_state={'external':{H:{'first_seen':0,'attempts':0,'next_try':None}}}
    c._controller=SimpleNamespace(async_reconcile=AsyncMock())
    c._economic_diagnostics={}
    snapshot=SimpleNamespace(device_decisions={G:DeviceDecision(G,True,(),'heat',19,None),H:DeviceDecision(H,False,(),'off',None,None)},diagnostics=SimpleNamespace(outdoor_temp_state='very_cold',auto_heating_enabled=True))
    await c._async_house_feedback(snapshot)
    c._house_store.async_save.assert_awaited_once()
    sent=c._controller.async_reconcile.call_args.args[0]
    assert [d.entity_id for d in sent]==[H]
    assert not sent[0].should_be_active
    assert c._house_state['external'][H]['attempts']==1

@pytest.mark.asyncio
async def test_observe_never_commands_or_consumes_retry_budget():
    c=object.__new__(HeatingControlCoordinator)
    c.config_entry=SimpleNamespace(options={'house_control_stage':'observe','house_gas_entity':G},data={})
    c.hass=SimpleNamespace(states=SimpleNamespace(get=lambda e:SimpleNamespace(state='off',attributes={})))
    c._house_store=SimpleNamespace(async_save=AsyncMock());c._house_state={}
    c._controller=SimpleNamespace(async_reconcile=AsyncMock());c._economic_diagnostics={}
    snapshot=SimpleNamespace(device_decisions={G:DeviceDecision(G,True,(),'heat',19,None)},diagnostics=SimpleNamespace(outdoor_temp_state='very_cold',auto_heating_enabled=True))
    await c._async_house_feedback(snapshot)
    c._house_store.async_save.assert_not_awaited();c._controller.async_reconcile.assert_not_awaited()

@pytest.mark.asyncio
async def test_manual_intent_persists_expires_and_cancels():
    from custom_components.heating_control.controller import ClimateController
    from custom_components.heating_control.house_arbiter import validated_state
    from tests.conftest import DummyHass
    c=object.__new__(HeatingControlCoordinator)
    c.config_entry=SimpleNamespace(options={'climate_devices':[G]},data={})
    c._house_store=SimpleNamespace(async_save=AsyncMock());c._house_state={}
    c._controller=ClimateController(DummyHass(),settle_seconds=0,final_settle=0)
    c.async_request_refresh=AsyncMock()
    with patch('custom_components.heating_control.coordinator.time.time',return_value=1000):
        await c.async_set_manual_override(G,600)
        saved=c._house_store.async_save.call_args.args[0]
        assert saved['confirmed_manual'][G]==1600
        assert validated_state(saved,1599)['confirmed_manual'][G]==1600
        assert validated_state(saved,1601)['confirmed_manual']=={}
        await c.async_set_manual_override(G,0)
        assert not c._house_state['confirmed_manual']
        with pytest.raises(ValueError):await c.async_set_manual_override(G,7201)
        with pytest.raises(ValueError):await c.async_set_manual_override('climate.other',600)
