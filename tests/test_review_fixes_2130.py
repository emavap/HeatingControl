"""Regression tests for the 2.12.2 review findings; each fails on 2.12.2."""
import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.heating_control import coordinator as coordinator_module
from custom_components.heating_control.controller import ClimateController
from custom_components.heating_control.house18 import GAS
from custom_components.heating_control.models import DeviceDecision
from tests.conftest import DummyHass, DummyState
from tests.test_calculate_heating_state import freeze_time, make_coordinator
from tests.test_house18 import B, L, W, cycle, info, runtime, target  # noqa: F401

COMPONENT = Path(coordinator_module.__file__).parent


async def minutes(rt, count):
    """Advance a minute at a time with fresh inputs."""
    c, _, now = rt
    for _ in range(count):
        for e in ('sensor.gas_price', 'sensor.elec', 'sensor.weather'):
            c.hass.states.get(e).last_updated = datetime.fromtimestamp(now['t'] + 59, timezone.utc)
        await cycle(rt, 60)


async def settle(controller):
    """Wait for verification tasks; always yields, even if they are already done."""
    while controller._verification_tasks:
        turn = asyncio.get_running_loop().create_future()
        asyncio.get_running_loop().call_soon(turn.set_result, None)
        await turn


def with_verification(c):
    """Let commands be checked afterwards, as in real Home Assistant."""
    c.hass.async_create_task = lambda coro: asyncio.get_running_loop().create_task(coro)
    c.async_request_refresh = AsyncMock()


def fail_with(devices, entity, error):
    """Service calls for one entity raise until the returned dict is emptied."""
    broken, real = {entity: error}, devices.async_call

    async def call(domain, service, data, blocking=False):
        if data['entity_id'] in broken:
            devices.calls.append((service, data['entity_id'], None, data.get('temperature')))
            raise broken[data['entity_id']]
        await real(domain, service, data, blocking)
    devices.async_call = call
    return broken


# 1 -- lost commands

@pytest.mark.asyncio
@pytest.mark.parametrize('error', ['refused', 'timeout'])
async def test_failed_gas_command_is_sent_again_until_it_lands(runtime, error):
    from homeassistant.exceptions import HomeAssistantError
    c, devices, _ = runtime
    broken = fail_with(devices, GAS, asyncio.TimeoutError() if error == 'timeout' else HomeAssistantError('x'))
    await cycle(runtime)
    assert target(runtime, GAS) == ('heat', 10)
    assert any(GAS in i for i in c._control_issues)
    broken.clear()
    await minutes(runtime, 6)
    assert target(runtime, GAS) == ('heat', 19)
    await minutes(runtime, 1)
    assert not any(GAS in i for i in c._control_issues)
    # Delivered: the record is closed, so a later manual return to 10 stands.
    c.hass.states.get(GAS).attributes['temperature'] = 10
    devices.calls.clear()
    await minutes(runtime, 40)
    assert target(runtime, GAS) == ('heat', 10) and not [x for x in devices.calls if x[1] == GAS]


@pytest.mark.asyncio
async def test_resend_rate_is_five_minutes(runtime):
    c, devices, _ = runtime
    fail_with(devices, GAS, asyncio.TimeoutError())
    await cycle(runtime)
    devices.calls.clear()
    await minutes(runtime, 20)
    # A device that does not answer the first call gets no second one (2.13.1).
    assert [x[0] for x in devices.calls if x[1] == GAS] == ['set_hvac_mode'] * 4


@pytest.mark.asyncio
async def test_unavailable_device_gets_its_command_when_it_returns(runtime):
    c, devices, _ = runtime
    c.hass.states.set(W, DummyState('unavailable', {'temperature': 17, 'hvac_modes': ['heat', 'off']}))
    await cycle(runtime)
    await minutes(runtime, 3)
    c.hass.states.set(W, DummyState('heat', {'temperature': 17, 'hvac_modes': ['heat', 'off']}))
    await minutes(runtime, 1)
    assert target(runtime, W) == ('heat', 20)


@pytest.mark.asyncio
async def test_accepted_but_lost_command_is_sent_again(runtime):
    c, devices, _ = runtime
    c.hass.async_create_task = lambda coro: asyncio.get_running_loop().create_task(coro)
    c.async_request_refresh = AsyncMock()
    devices.follow = 'never'
    await cycle(runtime)
    await settle(c._controller)
    devices.follow = 'now'
    await minutes(runtime, 6)
    assert target(runtime, GAS) == ('heat', 19)


@pytest.mark.asyncio
async def test_manual_change_after_a_failure_stands(runtime):
    c, devices, _ = runtime
    broken = fail_with(devices, W, asyncio.TimeoutError())
    c.hass.states.get(W).attributes['temperature'] = 17
    await cycle(runtime)
    broken.clear()
    c.hass.states.get(W).attributes['temperature'] = 21.5  # by hand
    devices.calls.clear()
    await minutes(runtime, 30)
    assert target(runtime, W) == ('heat', 21.5)
    assert not [x for x in devices.calls if x[1] == W]


@pytest.mark.asyncio
async def test_manual_change_after_success_stands(runtime):
    c, devices, _ = runtime
    await cycle(runtime)
    c.hass.states.get(W).attributes['temperature'] = 22
    await minutes(runtime, 30)
    assert target(runtime, W) == ('heat', 22)


# 2 -- cycle timeout

@pytest.mark.asyncio
async def test_source_switch_survives_a_cycle_timeout(runtime):
    c, devices, _ = runtime
    await cycle(runtime)
    await cycle(runtime, 1)
    c.hass.states.get('sensor.elec').state = '.01'
    await cycle(runtime, 1)
    real = c._controller.async_apply
    c._controller.async_apply = AsyncMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await cycle(runtime, 61)
    c._controller.async_apply = real
    await cycle(runtime, 1)
    assert info(runtime)['selected_source'] == 'electric'
    assert target(runtime, L) == ('heat', 19)


@pytest.mark.asyncio
async def test_timeout_restores_forced_update_and_status_recovers(monkeypatch):
    from homeassistant.helpers.update_coordinator import UpdateFailed
    monkeypatch.setattr(coordinator_module, 'UPDATE_CYCLE_TIMEOUT', .01)
    freeze_time(monkeypatch, 12, 0)
    c = make_coordinator(DummyHass({W: DummyState('off', {})}), {'climate_devices': [W], 'schedules': []})
    c._last_update_complete = c._last_update_duration = None
    c._timed_out_devices, c._control_issues, c._unconfirmed_devices = set(), (), ()
    c._update_cycle_timed_out, c._force_update = False, True
    real = c._async_apply_control
    async def hang(*a, **k): await asyncio.sleep(1)
    c._async_apply_control = hang
    with pytest.raises(UpdateFailed):
        await c._async_update_data()
    assert c._force_update is True
    c._async_apply_control = real
    monkeypatch.setattr(coordinator_module, 'UPDATE_CYCLE_TIMEOUT', 5)
    snap = await c._async_update_data()
    assert snap.diagnostics.watchdog_status == 'healthy'


# 5 -- slow devices outside the source profile

@pytest.mark.asyncio
@pytest.mark.parametrize('lands_at,retries', [(45, 0), (115, 0), (None, 1)])
async def test_slow_device_is_polled_before_the_retry(monkeypatch, lands_at, retries):
    hass, clock, calls = DummyHass({W: DummyState('auto', {'temperature': 19, 'hvac_modes': ['auto']})}), [0], []
    real = asyncio.sleep
    async def sleep(seconds):
        clock[0] += seconds
        if lands_at and clock[0] >= lands_at:
            hass.states.get(W).attributes['temperature'] = 17
        await real(0)
    monkeypatch.setattr(asyncio, 'sleep', sleep)
    hass.async_create_task = lambda coro: asyncio.get_running_loop().create_task(coro)
    async def call(domain, service, data, blocking=False): calls.append(service)
    hass.services.async_call = call
    ctl = ClimateController(hass, settle_seconds=0, final_settle=0)
    await ctl.async_apply([DeviceDecision(W, True, (), 'auto', 17, None)])
    assert calls.count('set_temperature') == 1
    await settle(ctl)
    assert calls.count('set_temperature') == 1 + retries
    assert bool(ctl.control_issues) is bool(retries)


# 6 -- services.yaml

def test_service_mode_options_are_strings():
    import yaml
    data = yaml.safe_load((COMPONENT / 'services.yaml').read_text())
    options = data['set_relative_heat_ratio']['fields']['mode']['selector']['select']['options']
    assert options == ['off', 'active']


# 7 -- room heater that never confirms

@pytest.mark.asyncio
async def test_unconfirmed_room_ends_double_heating_on_gas(runtime):
    c, devices, _ = runtime
    with_verification(c)
    c.config_entry.data['device_economics'][B] = {'heat_source': 'heat_pump', 'cop': 3}
    next(s for s in c.config_entry.data['schedules'] if s['id'] == 'bath')['temp_condition'] = 'always'
    await cycle(runtime)
    real = devices.async_call
    async def call(domain, service, data, blocking=False):
        if data['entity_id'] != B:
            await real(domain, service, data, blocking)
    devices.async_call = call
    c.hass.states.get('sensor.elec').state = '.01'
    both = 0
    c.hass.states.set(B, DummyState('off', {'temperature': 21, 'hvac_modes': ['heat', 'off']}))
    for _ in range(12 * 60):
        await minutes(runtime, 1)
        await settle(c._controller)
        both += target(runtime, GAS)[1] == 19 and target(runtime, L)[0] == 'heat'
    assert 0 < both <= 12 * 60 * .25
    assert target(runtime, GAS)[1] == 19 or target(runtime, L)[0] == 'heat'  # never without heat


@pytest.mark.asyncio
async def test_manual_room_change_after_handover_does_not_start_gas(runtime):
    c, _, _ = runtime
    c.hass.states.get('sensor.elec').state = '.01'
    await cycle(runtime)
    await minutes(runtime, 2)
    assert target(runtime, GAS) == ('heat', 10)
    c.hass.states.get(L).attributes['temperature'] = 23
    await minutes(runtime, 90)
    assert info(runtime)['selected_source'] == 'electric' and target(runtime, GAS) == ('heat', 10)


# 8 -- outdoor plausibility

@pytest.mark.parametrize('value', ['nan', 'inf', '-51', '61', '999'])
def test_implausible_outdoor_values_are_a_fault(value):
    c = make_coordinator(DummyHass({'sensor.out': DummyState(value, {})}), {'outdoor_temp_sensor': 'sensor.out'})
    c._previous_outdoor_temp_state = 'cold'
    assert c._get_outdoor_temp_state(c.config) == (None, 'unavailable', 'cold')


@pytest.mark.parametrize('value', ['-50', '60', '4.9'])
def test_plausible_outdoor_values_are_used(value):
    c = make_coordinator(DummyHass({'sensor.out': DummyState(value, {})}), {'outdoor_temp_sensor': 'sensor.out'})
    assert c._get_outdoor_temp_state(c.config)[0] == float(value)


# 4 + 8 -- options flow

def options_flow(options):
    from custom_components.heating_control.config_flow import HeatingControlOptionsFlow
    class Flow(HeatingControlOptionsFlow):
        config_entry = None
    flow = Flow()
    flow.config_entry = flow._config_entry = SimpleNamespace(options=options, data={})
    return flow


def flow_options():
    return {'climate_devices': [W], 'automatic_heating_enabled': True, 'disabled_devices': [],
            'device_economics': {}, 'schedules': [
                {'id': 'a', 'name': 'A', 'enabled': True, 'start_time': '07:00', 'device_entities': [W]},
                {'id': 'b', 'name': 'B', 'enabled': True, 'start_time': '22:00', 'device_entities': [W]}]}


async def until_schedules(flow, master=True):
    await flow.async_step_init()
    await flow.async_step_init({'automatic_heating_enabled': master, 'device_trackers': []})
    flow._selected_climate_entities = [W]
    await flow.async_step_manage_schedules()


@pytest.mark.asyncio
async def test_done_keeps_switches_changed_during_the_flow():
    import copy
    flow = options_flow(flow_options())
    await until_schedules(flow)
    live = copy.deepcopy(flow.config_entry.options)
    live.update(automatic_heating_enabled=False, disabled_devices=[W])
    live['schedules'][1]['enabled'] = False
    flow.config_entry.options = live
    saved = (await flow.async_step_manage_schedules({'action': 'done'}))['data']
    assert saved['automatic_heating_enabled'] is False and saved['disabled_devices'] == [W]
    assert [s['enabled'] for s in saved['schedules']] == [True, False]


@pytest.mark.asyncio
async def test_done_keeps_explicit_edits_from_the_flow():
    flow = options_flow(flow_options())
    await until_schedules(flow, master=False)
    flow._pending_schedules[0] = {**flow._pending_schedules[0], 'enabled': False}
    saved = (await flow.async_step_manage_schedules({'action': 'done'}))['data']
    assert saved['automatic_heating_enabled'] is False
    assert [s['enabled'] for s in saved['schedules']] == [False, True]


@pytest.mark.asyncio
async def test_deleting_every_schedule_sticks():
    flow = options_flow(flow_options())
    await until_schedules(flow)
    for _ in range(2):
        await flow.async_step_select_schedule_to_delete({'schedule_index': '0'})
        await flow.async_step_confirm_delete({'action': 'confirm'})
    saved = (await flow.async_step_manage_schedules({'action': 'done'}))['data']
    assert saved['schedules'] == []


@pytest.mark.asyncio
async def test_edit_form_shows_errors_and_allows_no_away_temperature():
    flow = options_flow(flow_options())
    await until_schedules(flow)
    flow._active_schedule_index = 0
    form = await flow.async_step_edit_schedule()
    values = form['data_schema']({'name': 'A2', 'device_entities': [W]})
    assert 'away_temperature' not in values
    form = await flow.async_step_edit_schedule({**values, 'name': ''})
    assert form['errors'] == {'name': 'empty_schedule_name'}


# 9 -- recorder

def test_bulky_diagnostics_are_not_recorded():
    from custom_components.heating_control.sensor import DecisionDiagnosticsSensor
    assert {'source_selection', 'thermal_costs'} <= DecisionDiagnosticsSensor._unrecorded_attributes


@pytest.mark.asyncio
async def test_one_resend_per_cycle_and_gas_first(runtime):
    c, devices, _ = runtime
    broken = fail_with(devices, GAS, asyncio.TimeoutError())
    broken[W] = asyncio.TimeoutError()
    c.hass.states.get(W).attributes['temperature'] = 17
    await cycle(runtime)
    devices.calls.clear()
    order = []
    for _ in range(7):
        await minutes(runtime, 1)
        order += [{x[1] for x in devices.calls if x[1] in (GAS, W)}]
        devices.calls.clear()
    assert [s for s in order if s] == [{GAS}, {W}]


# -- final review of 58956d8 ----------------------------------------------------

async def _verify_run(monkeypatch, entity, before, wanted, on_sleep=None):
    """Send one command to a device that never follows; returns (controller, sent)."""
    hass, clock, sent = DummyHass({entity: DummyState(*before)}), [0], []
    real = asyncio.sleep
    async def sleep(seconds):
        clock[0] += seconds
        if on_sleep:
            on_sleep(clock[0], hass.states.get(entity))
        await real(0)
    monkeypatch.setattr(asyncio, 'sleep', sleep)
    hass.async_create_task = lambda coro: asyncio.get_running_loop().create_task(coro)
    async def call(domain, service, data, blocking=False): sent.append((clock[0], service))
    hass.services.async_call = call
    ctl = ClimateController(hass, settle_seconds=0, final_settle=0)
    await ctl.async_apply([DeviceDecision(entity, True, (), *wanted, None)])
    await settle(ctl)
    return ctl, sent


@pytest.mark.asyncio
@pytest.mark.parametrize('entity,retry_at', [(GAS, 10), (W, 120)])
async def test_profile_members_are_retried_after_ten_seconds(monkeypatch, entity, retry_at):
    _, sent = await _verify_run(monkeypatch, entity, ('heat', {'temperature': 10}), ('heat', 19))
    assert [t for t, s in sent if s == 'set_temperature'] == [0, retry_at]


@pytest.mark.asyncio
async def test_remembered_setpoint_after_a_mode_change_is_not_manual(monkeypatch):
    def wake(now, state):
        state.state, state.attributes['temperature'] = 'heat', 23
    ctl, sent = await _verify_run(monkeypatch, L, ('off', {'temperature': 17}), ('heat', 19), wake)
    assert [s for _, s in sent].count('set_temperature') == 2 and ctl.awaiting_delivery(L)


@pytest.mark.asyncio
async def test_new_target_replaces_an_undelivered_one():
    hass = DummyHass({W: DummyState('heat', {'temperature': 15})})
    ctl = ClimateController(hass, settle_seconds=0, final_settle=0)
    ctl._note_undelivered(W, ('heat', 19), ('heat', 15))
    await ctl.async_apply([DeviceDecision(W, True, (), 'heat', 17, None)])
    assert not ctl.awaiting_delivery(W)


def _gas_refuses_frost(devices):
    real = devices.async_call
    async def call(domain, service, data, blocking=False):
        if data['entity_id'] == GAS and data.get('temperature') == 10:
            devices.calls.append((service, GAS, None, 10))
            raise asyncio.TimeoutError
        await real(domain, service, data, blocking)
    devices.async_call = call
    return lambda: setattr(devices, 'async_call', real)


@pytest.mark.asyncio
@pytest.mark.parametrize('night', [False, True])
async def test_gas_refusing_its_setback_is_bounded(runtime, monkeypatch, night):
    c, devices, _ = runtime
    await cycle(runtime)
    await minutes(runtime, 1)
    restore = _gas_refuses_frost(devices)
    c.hass.states.get('sensor.elec').state = '.01'
    if night:
        await minutes(runtime, 5)
        freeze_time(monkeypatch, 23, 30)
        real = devices.async_call
        async def call(domain, service, data, blocking=False):
            if data['entity_id'] == GAS:
                raise asyncio.TimeoutError
            await real(domain, service, data, blocking)
        devices.async_call = call  # gas now refuses 10 and its night target 17
    both = 0
    for _ in range(12 * 60):
        await minutes(runtime, 1)
        both += target(runtime, L)[0] == 'heat'
        assert target(runtime, GAS)[1] == 19
    assert 0 < both <= 12 * 60 * .25
    if not night:
        restore()
        await minutes(runtime, 180)
        assert info(runtime)['selected_source'] == 'electric' and target(runtime, GAS) == ('heat', 10)


@pytest.mark.asyncio
async def test_manual_gas_change_while_electric_stands(runtime):
    c, devices, _ = runtime
    c.hass.states.get('sensor.elec').state = '.01'
    await cycle(runtime)
    await minutes(runtime, 2)
    c.hass.states.get(GAS).attributes['temperature'] = 20
    await minutes(runtime, 120)
    assert info(runtime)['selected_source'] == 'electric' and target(runtime, GAS) == ('heat', 20)


@pytest.mark.asyncio
async def test_manual_hold_stops_the_double_heating_timer(runtime):
    c, devices, now = runtime
    await cycle(runtime)
    await minutes(runtime, 1)
    _gas_refuses_frost(devices)
    c.hass.states.get('sensor.elec').state = '.01'
    await minutes(runtime, 5)
    while now['t'] - c._house18_double_since < 29 * 60:
        await minutes(runtime, 1)
    assert info(runtime)['selected_source'] == 'electric'
    c._house_state = {'confirmed_manual': {L: now['t'] + 1200}}
    await minutes(runtime, 21)
    assert info(runtime)['selected_source'] == 'electric'


@pytest.mark.asyncio
async def test_manual_change_before_the_retry_is_not_overwritten(monkeypatch):
    def by_hand(now, state):
        if now >= 30:
            state.attributes['temperature'] = 21
    ctl, sent = await _verify_run(monkeypatch, W, ('heat', {'temperature': 19}), ('heat', 16), by_hand)
    assert [s for _, s in sent].count('set_temperature') == 1
    assert not ctl.awaiting_delivery(W) and ctl.control_issues == ()


# -- final check of 83d9158 -------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize('follow', [False, True])
@pytest.mark.parametrize('room', [('off', 19), ('heat', 22)])
async def test_manual_room_and_gas_changes_both_stand(runtime, room, follow):
    c, devices, _ = runtime
    with_verification(c)
    if follow:
        c.config_entry.data.update(follow_source_enabled=True, follow_source_devices=[W],
                                   follow_source_floor=16.0)
    c.hass.states.get('sensor.elec').state = '.01'
    await cycle(runtime)
    await minutes(runtime, 2)
    await settle(c._controller)
    assert target(runtime, GAS) == ('heat', 10)
    assert ('followers' in c._economic_diagnostics) is follow
    c.hass.states.set(L, DummyState(room[0], {'temperature': room[1], 'hvac_modes': ['heat', 'off']}))
    await minutes(runtime, 5)
    c.hass.states.get(GAS).attributes['temperature'] = 20
    devices.calls.clear()
    for _ in range(180):
        await minutes(runtime, 1)
        await settle(c._controller)
    assert (target(runtime, L), target(runtime, GAS)) == (room, ('heat', 20))
    assert info(runtime)['selected_source'] == 'electric'
    assert not [x for x in devices.calls if x[1] in (GAS, L)]


@pytest.mark.asyncio
async def test_scheduled_gas_next_to_electric_is_not_a_refusal(runtime):
    c, devices, _ = runtime
    for s in c.config_entry.data['schedules']:
        if s['id'].startswith('gas'):
            s['temp_condition'] = 'always'
    fail_with(devices, GAS, asyncio.TimeoutError())
    c.hass.states.get(GAS).attributes['temperature'] = 15
    c.hass.states.get('sensor.elec').state = '.01'
    await cycle(runtime)
    await minutes(runtime, 60)
    assert c._controller.awaiting_delivery(GAS)
    assert info(runtime)['selected_source'] == 'electric'


async def _into_gas_fallback(runtime):
    c, devices, _ = runtime
    await cycle(runtime)
    await minutes(runtime, 1)
    restore = _gas_refuses_frost(devices)
    c.hass.states.get('sensor.elec').state = '.01'
    await minutes(runtime, 5)
    while info(runtime)['selected_source'] == 'electric':
        await minutes(runtime, 1)
    await minutes(runtime, 2)
    assert target(runtime, GAS) == ('heat', 19) and target(runtime, L)[0] == 'off'
    restore()


@pytest.mark.asyncio
async def test_late_setback_does_not_leave_the_house_unheated(runtime):
    c, devices, _ = runtime
    await _into_gas_fallback(runtime)
    c.hass.states.get(GAS).attributes['temperature'] = 10  # lands now
    await minutes(runtime, 2)
    assert target(runtime, GAS) == ('heat', 19)
    c.hass.states.get(GAS).attributes['temperature'] = 10  # only once: this one is manual
    await minutes(runtime, 10)
    assert target(runtime, GAS) == ('heat', 10)


@pytest.mark.asyncio
async def test_manual_gas_change_during_the_fallback_stands(runtime):
    c, _, _ = runtime
    await _into_gas_fallback(runtime)
    c.hass.states.get(GAS).attributes['temperature'] = 15
    await minutes(runtime, 20)
    assert target(runtime, GAS) == ('heat', 15)


@pytest.mark.parametrize('shown,covers', [(19, True), (18.5, True), (18, False), (10, False), (None, False)])
def test_gas_covers_only_at_its_comfort_target(runtime, shown, covers):
    c = runtime[0]
    c.hass.states.get(GAS).attributes['temperature'] = shown
    assert c._house18_gas_covers(DeviceDecision(GAS, True, (), 'heat', 19, None)) is covers


@pytest.mark.asyncio
async def test_missed_command_that_cannot_be_sent_is_closed():
    ctl = ClimateController(DummyHass({W: DummyState('auto', {'temperature': 19, 'hvac_modes': ['auto']})}),
                            settle_seconds=0, final_settle=0)
    ctl.note_missed(W)
    await ctl.async_apply([DeviceDecision(W, False, (), 'off', None, None)])
    assert not ctl.awaiting_delivery(W) and ctl.take_due_undelivered() == set()


@pytest.mark.asyncio
async def test_manual_change_during_an_outage_at_the_check_stands(monkeypatch):
    def outage(now, state):
        state.state = 'unavailable'
    ctl, _ = await _verify_run(monkeypatch, W, ('heat', {'temperature': 19}), ('heat', 16), outage)
    ctl._hass.states.set(W, DummyState('heat', {'temperature': 21}))
    assert ctl.awaiting_delivery(W)
    ctl.take_due_undelivered()
    assert not ctl.awaiting_delivery(W)


@pytest.mark.asyncio
async def test_manual_change_after_the_retry_ends_the_delivery(monkeypatch):
    def by_hand(now, state):
        if now >= 150:
            state.attributes['temperature'] = 21
    ctl, sent = await _verify_run(monkeypatch, W, ('heat', {'temperature': 19}), ('heat', 16), by_hand)
    assert [s for _, s in sent].count('set_temperature') == 2
    assert not ctl.awaiting_delivery(W) and ctl.control_issues == ()


@pytest.mark.asyncio
async def test_manual_change_after_a_resend_closes_the_old_record(monkeypatch):
    real_init = ClimateController.__init__
    def init(self, *a, **k):
        real_init(self, *a, **k)
        self._note_undelivered(W, ('heat', 16), ('heat', 19))
    monkeypatch.setattr(ClimateController, '__init__', init)
    def by_hand(now, state):
        state.attributes['temperature'] = 21
    ctl, _ = await _verify_run(monkeypatch, W, ('heat', {'temperature': 19}), ('heat', 16), by_hand)
    assert not ctl.awaiting_delivery(W)


@pytest.mark.asyncio
async def test_unconfirmed_command_counts_as_awaiting(monkeypatch):
    seen = []
    ref = {}
    real = ClimateController._schedule_observed_state_check
    def schedule(self, *a, **k):
        ref['ctl'] = self
        real(self, *a, **k)
    monkeypatch.setattr(ClimateController, '_schedule_observed_state_check', schedule)
    await _verify_run(monkeypatch, W, ('heat', {'temperature': 19}), ('heat', 16),
                      lambda now, state: seen.append(ref['ctl'].awaiting_delivery(W)) if ref else None)
    assert seen and all(seen)
