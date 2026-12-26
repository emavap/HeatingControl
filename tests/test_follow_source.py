"""Followers of the final source decision: real coordinator, real controllers, fake devices."""
import asyncio
import copy
import time
from datetime import datetime, timezone
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.heating_control import follow_source as fs
from custom_components.heating_control.controller import ClimateController
from custom_components.heating_control.house18 import GAS, MEMBERS, ROOMS
from tests.conftest import DummyHass, DummyState
from tests.test_calculate_heating_state import freeze_time, make_coordinator

L, W = ROOMS['living'], 'climate.second_house'
AUTO = {'hvac_modes': ['auto'], 'min_temp': 10, 'max_temp': 24, 'target_temp_step': .5}


class Devices:
    """mode per entity: now | slow (needs flush) | refuse (raises)."""

    def __init__(self, hass):
        self.hass, self.calls, self.mode, self.late, self.gate = hass, [], {}, [], {}

    async def async_call(self, domain, service, data, blocking=False):
        entity = data['entity_id']
        self.calls.append((entity, service, data.get('hvac_mode', data.get('temperature'))))
        if entity in self.gate:
            await self.gate[entity].wait()
        mode = self.mode.get(entity, 'now')
        if mode == 'refuse':
            from homeassistant.exceptions import HomeAssistantError
            raise HomeAssistantError('refused')
        if mode == 'slow':
            self.late.append(data)
        else:
            self.land(data)

    def land(self, data):
        old = self.hass.states.get(data['entity_id'])
        attrs = dict(old.attributes)
        if 'temperature' in data:
            attrs['temperature'] = data['temperature']
        self.hass.states.set(data['entity_id'], DummyState(data.get('hvac_mode', old.state), attrs))

    def flush(self):
        for data in self.late:
            self.land(data)
        self.late.clear()

    def of(self, entity):
        return [c[1:] for c in self.calls if c[0] == entity]


def sched(id, entity, start, end, home, away, band='always', mode='heat'):
    return dict(id=id, name=id, enabled=True, start_time=start, end_time=end, device_entities=[entity],
                temp_condition=band, hvac_mode=mode, temperature=home, fan_mode='auto', only_when_home=False,
                away_hvac_mode=mode, away_temperature=away)


def configuration(**extra):
    return {
        'house18_economic_control': True, 'source_selection_mode': 'legacy_temperature',
        'climate_devices': [W, GAS, L],  # follower first: worst case for isolation
        'automatic_heating_enabled': True, 'device_trackers': ['device_tracker.home'],
        'outdoor_temp_sensor': 'sensor.weather', 'outdoor_temp_very_cold_threshold': 5,
        'outdoor_temp_threshold': 18, 'outdoor_temp_cool_threshold': 25,
        'device_off_temperatures': {GAS: 10},
        'house18_min_dwell_seconds': 1800, 'house18_confirm_savings_seconds': 300,
        'relative_heat_ratio': {'mode': 'active', 'zone_groups': {L: '1'}},
        'device_economics': {GAS: {'heat_source': 'gas', 'efficiency': .9},
                             L: {'heat_source': 'heat_pump', 'cop': 3}},
        'gas_price_entity': 'sensor.gas_price', 'electricity_price_entity': 'sensor.elec',
        'price_policies': {'sensor.gas_price': {'mode': 'fixed_declared'},
                           'sensor.elec': {'mode': 'interval_dynamic', 'max_age_seconds': 7200}},
        'schedules': [sched('gasday', GAS, '07:00', '23:00', 19, 16, 'very_cold'),
                      sched('gasnight', GAS, '23:00', '07:00', 17, 15, 'very_cold'),
                      sched('living', L, '00:00', '00:00', 19, 16, 'cold'),
                      sched('w-day', W, '07:00', '22:00', 19, 16, mode='auto'),
                      sched('w-night', W, '22:00', '07:00', 17, 15, mode='auto')],
        fs.ENABLED_KEY: True, fs.DEVICES_KEY: [W], fs.FLOOR_KEY: 17.0, **extra}


class Rig:
    def __init__(self, monkeypatch, config):
        self.mp, self.t = monkeypatch, float(int(time.time()))
        self.saved = {}
        monkeypatch.setattr(time, 'time', lambda: self.t)
        self.hass = DummyHass()
        self.hass.async_create_task = lambda coro: asyncio.get_running_loop().create_task(coro)
        for e, mode, temp in [(GAS, 'heat', 10), (L, 'heat', 19)]:
            self.hass.states.set(e, DummyState(mode, {'temperature': temp, 'hvac_modes': ['heat', 'off']}))
        self.hass.states.set(W, DummyState('auto', dict(AUTO, temperature=19)))
        self.prices(elec=.9, weather=9.4)
        self.hass.states.set('device_tracker.home', DummyState('home', {}))
        self.devices = self.hass.services = Devices(self.hass)
        self.clock(12)
        self.start(config)

    def clock(self, hour, minute=0):
        freeze_time(self.mp, hour, minute)

    def prices(self, elec=None, weather=None):
        for e, v in [('sensor.gas_price', .126), ('sensor.elec', elec), ('sensor.weather', weather)]:
            if v is not None:
                self.hass.states.set(e, SimpleNamespace(state=str(v), attributes={
                    'unit_of_measurement': 'EUR/kWh', 'scope': 'variable_all_in'}, last_updated=None))

    def start(self, config=None, since=None):
        """(Re)start: new coordinator and controllers, persisted selector state kept."""
        if config is None:
            config = self.c.config_entry.data
        c = self.c = make_coordinator(self.hass, config)
        c.config_entry.entry_id = 'follow_test'
        c._controller = ClimateController(self.hass, settle_seconds=0, final_settle=0,
                                          device_off_temperatures={GAS: 10})
        async def save(data): self.saved = copy.deepcopy(data)
        c._house18_store = SimpleNamespace(async_save=save)
        c._house18_state = copy.deepcopy(self.saved)
        c._house_store, c._house_state = SimpleNamespace(async_save=AsyncMock()), {}
        c._add_watchdog_diagnostics = lambda s: s
        c.async_request_refresh = AsyncMock()
        c._economic_handover = {}

    async def cycle(self, advance=60, drain=True):
        self.t += advance
        stamp = datetime.fromtimestamp(self.t - 1, timezone.utc)
        for e in ('sensor.gas_price', 'sensor.elec', 'sensor.weather'):
            if (s := self.hass.states.get(e)) is not None and not getattr(s, 'frozen', False):
                s.last_updated = stamp
        snap = await self.c._async_update_data_internal()
        if drain:
            await self.drain()
        return snap

    async def drain(self):
        lane = self.c.__dict__.get('_follower_lane')
        for _ in range(5):
            if lane:
                await lane.async_drain()
            tasks = set(self.c._controller._verification_tasks)
            if lane:
                tasks |= lane.controller._verification_tasks
            if not tasks:
                return
            await asyncio.gather(*tasks)

    async def run(self, minutes):
        for _ in range(minutes):
            await self.cycle()

    def target(self, entity=W):
        return self.hass.states.get(entity).attributes['temperature']

    def manual(self, temp):
        self.devices.land({'entity_id': W, 'temperature': temp})

    @property
    def info(self):
        return self.c._economic_diagnostics['followers'][W]

    @property
    def source(self):
        return self.c._economic_diagnostics['house18']['selected_source']

    def sent(self):
        calls = self.devices.of(W)
        self.devices.calls.clear()
        return calls

    async def electric(self):
        self.prices(elec=.10)
        await self.run(40)
        assert self.source == 'electric'


@pytest.fixture
def rig(monkeypatch):
    real = asyncio.sleep
    async def quick(*a): await real(0)
    monkeypatch.setattr(asyncio, 'sleep', quick)
    return lambda **extra: Rig(monkeypatch, configuration(**extra))


# -- pure policy -------------------------------------------------------------

@pytest.mark.parametrize('scheduled,floor,minimum,expected', [
    (19, 17, 10, 17), (17, 17, 10, 17), (16, 17, 10, 16), (15, 17, 10, 15),
    (19, 10, 12, 12), (11, 10, 12, 11), (19, 17, None, 17), (19, 17, float('nan'), 17)])
def test_reduced_target_never_raises(scheduled, floor, minimum, expected):
    assert fs.reduced_target(scheduled, floor, minimum) == expected


@pytest.mark.parametrize('value,ok', [(17, True), (17.5, True), (10, True), (25, True), (9.5, False),
                                      (25.5, False), (17.2, False), (True, False), ('17', False),
                                      (None, False), (float('nan'), False), (float('inf'), False)])
def test_floor_validation_and_default(value, ok):
    assert fs.valid_floor(value) is ok
    assert fs.settings(configuration(**{fs.FLOOR_KEY: value})).floor == (float(value) if ok else 17.0)


def test_settings_scope_and_defaults():
    assert not fs.settings({}).enabled and not fs.settings(None).active
    assert fs.settings(MappingProxyType(configuration())).devices == (W,)
    everything = configuration(**{fs.DEVICES_KEY: [W, W, 'climate.unmanaged', 5, *MEMBERS]})
    assert fs.settings(everything).devices == (W,)
    assert not fs.settings(configuration(house18_economic_control=False)).active
    assert not fs.settings(configuration(**{fs.ENABLED_KEY: 'yes'})).active
    assert not fs.settings(configuration(**{fs.DEVICES_KEY: 'climate.x'})).active


# -- 1-3: same decision, schedule on gas, floor on electric -------------------

@pytest.mark.asyncio
async def test_gas_uses_schedule_and_electric_uses_floor_after_dwell(rig):
    r = rig()
    await r.cycle()
    assert r.source == 'gas' and r.target() == 19
    assert r.info['reason'].startswith('schedule:gas:') and r.info['following'] is True
    r.sent()
    r.prices(elec=.10)
    await r.run(29)
    assert r.source == 'gas' and r.target() == 19 and r.sent() == []  # dwell shared
    await r.run(3)
    assert r.source == 'electric' and r.target() == 17
    assert r.sent() == [('set_temperature', 17.0)]  # exactly one command
    assert {k: r.info[k] for k in ('current_source', 'scheduled_target', 'applied_target', 'reason')} == {
        'current_source': 'electric', 'scheduled_target': 19.0, 'applied_target': 17.0,
        'reason': 'reduced_to_floor'}
    await r.run(60)
    assert r.sent() == []


@pytest.mark.asyncio
@pytest.mark.parametrize('home,hour,scheduled,applied', [
    (True, 12, 19, 17), (False, 12, 16, 16), (True, 23, 17, 17), (False, 23, 15, 15)])
async def test_presence_and_time_while_electric(rig, home, hour, scheduled, applied):
    r = rig()
    r.clock(hour)
    r.hass.states.get('device_tracker.home').state = 'home' if home else 'not_home'
    r.prices(elec=.10)
    await r.cycle()
    assert r.source == 'electric'
    assert (r.info['scheduled_target'], r.info['applied_target'], r.target()) == (scheduled, applied, applied)


@pytest.mark.asyncio
async def test_day_night_and_presence_changes_while_electric(rig):
    r = rig()
    await r.electric()
    for hour, home, expected in [(22, 'home', 17), (23, 'not_home', 15), (7, 'not_home', 16),
                                 (8, 'home', 17), (22, 'home', 17)]:
        r.clock(hour)
        r.hass.states.get('device_tracker.home').state = home
        await r.cycle()
        assert r.target() == expected
        assert all(v == 'auto' or v <= 17 for _, v in r.sent())


@pytest.mark.asyncio
async def test_custom_floor(rig):
    r = rig(**{fs.FLOOR_KEY: 18.5})
    await r.electric()
    assert r.target() == 18.5


# -- 2: every safety fallback restores the schedule at once -------------------

@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['cold', 'price_unknown', 'price_stale', 'weather_stale',
                                   'weather_missing', 'gas_price_missing', 'room_unavailable', 'model_error'])
async def test_safety_fallbacks_restore_schedule_immediately(rig, fault):
    r = rig()
    await r.electric()
    r.sent()
    if fault == 'cold':
        r.prices(weather=4.9)
    elif fault == 'price_unknown':
        r.hass.states.get('sensor.elec').state = 'unknown'
    elif fault.endswith('stale'):
        s = r.hass.states.get('sensor.elec' if fault.startswith('price') else 'sensor.weather')
        s.frozen, s.last_updated = True, datetime.fromtimestamp(r.t - 8000, timezone.utc)
    elif fault == 'weather_missing':
        r.hass.states._states.pop('sensor.weather')
    elif fault == 'gas_price_missing':
        r.hass.states._states.pop('sensor.gas_price')
    elif fault == 'room_unavailable':
        r.hass.states.get(L).state = 'unavailable'
    else:
        r.c.config_entry.data['relative_heat_ratio'] = {'mode': 'active', 'zone_groups': {W: 'x'}}
    await r.cycle()
    assert r.source == 'gas' and r.target() == 19
    assert [c for c in r.sent() if c[0] == 'set_temperature'] == [('set_temperature', 19.0)]


@pytest.mark.asyncio
async def test_five_degree_crossing_does_not_flap(rig):
    r = rig()
    await r.electric()
    r.sent()
    for i in range(60):
        r.prices(weather=4.9 if i % 2 else 5.1)
        await r.cycle()
    assert r.target() == 19
    temps = [c for c in r.sent() if c[0] == 'set_temperature']
    assert temps == [('set_temperature', 19.0)]
    r.prices(weather=8)
    await r.run(40)
    assert r.source == 'electric' and r.target() == 17


@pytest.mark.asyncio
async def test_no_electric_demand_means_schedule(rig):
    r = rig()
    r.c.config_entry.data['schedules'][2]['enabled'] = False
    r.prices(elec=.01)
    await r.run(40)
    assert r.source == 'gas' and r.target() == 19


# -- 4: legacy, cooling, disabled paths --------------------------------------

@pytest.mark.asyncio
async def test_legacy_and_cooling_keep_schedule(rig):
    r = rig()
    r.prices(elec=.10)
    r.c.config_entry.data['schedules'][2]['hvac_mode'] = 'cool'
    await r.cycle()
    assert r.source == 'legacy' and r.target() == 19
    assert r.info['reason'] == 'schedule:legacy:cooling_legacy'


@pytest.mark.asyncio
@pytest.mark.parametrize('change', [
    {fs.ENABLED_KEY: False}, {fs.DEVICES_KEY: []}, {'house18_economic_control': False}])
async def test_inactive_feature_matches_config_without_the_options(rig, change):
    traces = []
    for active in (True, False):
        r = rig(**(change if active else {}))
        if not active:
            for k in (fs.ENABLED_KEY, fs.DEVICES_KEY, fs.FLOOR_KEY):
                r.c.config_entry.data.pop(k)
            if 'house18_economic_control' in change:
                r.c.config_entry.data['house18_economic_control'] = False
        r.prices(elec=.10)
        await r.run(35)
        r.clock(22)
        await r.run(3)
        assert '_follower_lane' not in r.c.__dict__
        traces.append(r.devices.calls)
    assert traces[0] == traces[1]


@pytest.mark.asyncio
async def test_master_off_never_sends_off_or_a_target(rig):
    r = rig()
    await r.electric()
    r.sent()
    r.c.config_entry.data['automatic_heating_enabled'] = False
    r.c._force_update = True
    await r.run(3)
    assert r.sent() == [] and r.target() == 17
    assert r.info['reason'] == 'master_off' and not r.info['following']


@pytest.mark.asyncio
async def test_device_auto_control_off_leaves_it_alone(rig):
    r = rig()
    await r.electric()
    r.sent()
    r.c.config_entry.data['disabled_devices'] = [W]
    r.c._force_update = True
    r.prices(elec=.9)
    await r.run(40)
    assert r.source == 'gas' and r.sent() == [] and r.target() == 17
    assert r.info['reason'] == 'automatic_control_off'
    r.c.config_entry.data['disabled_devices'] = []
    r.c._force_update = True
    await r.cycle()
    assert r.target() == 19


@pytest.mark.asyncio
async def test_non_heating_follower_schedule_is_never_rewritten(rig):
    r = rig()
    r.c.config_entry.data['schedules'][3]['hvac_mode'] = 'cool'
    r.hass.states.get(W).attributes['hvac_modes'] = ['auto', 'cool']
    await r.electric()
    assert r.target() == 19 and r.info['reason'] == 'no_heating_schedule'


# -- 5: manual changes and write economy --------------------------------------

@pytest.mark.asyncio
async def test_manual_change_stands_until_source_change(rig):
    r = rig()
    await r.electric()
    r.sent()
    r.manual(20)
    await r.run(30)
    assert r.target() == 20 and r.sent() == []
    r.prices(elec=.9)
    await r.run(40)
    assert r.source == 'gas' and r.target() == 19
    assert r.sent() == [('set_temperature', 19.0)]


@pytest.mark.asyncio
async def test_manual_change_ends_at_source_change_even_if_target_is_equal(rig):
    r = rig()
    r.clock(23)
    await r.cycle()
    r.manual(21)
    r.sent()
    await r.electric()  # night: 17 on gas and 17 on electric
    assert r.target() == 17 and r.sent() == [('set_temperature', 17.0)]


@pytest.mark.asyncio
async def test_source_change_without_new_target_sends_nothing(rig):
    r = rig()
    r.clock(23)
    await r.cycle()
    r.sent()
    await r.electric()
    assert r.target() == 17 and r.sent() == []


@pytest.mark.asyncio
async def test_manual_change_ends_at_presence_and_schedule_events(rig):
    r = rig()
    await r.electric()
    r.manual(21)
    r.hass.states.get('device_tracker.home').state = 'not_home'
    await r.cycle()
    assert r.target() == 16
    r.manual(21)
    r.clock(22)
    await r.cycle()
    assert r.target() == 15


@pytest.mark.asyncio
async def test_price_flapping_causes_no_extra_writes(rig):
    r = rig()
    await r.electric()
    r.sent()
    for i in range(240):  # four hours, price jumps every minute
        r.prices(elec=.9 if i % 2 else .10)
        await r.cycle()
    assert r.sent() == []


@pytest.mark.asyncio
async def test_short_gas_thermostat_outage_does_not_flap(rig):
    """A legacy blip clears the profile's own dwell; the follower keeps its own."""
    r = rig()
    await r.electric()
    r.sent()
    for _ in range(5):
        r.hass.states.get(GAS).state = 'unavailable'
        await r.cycle()
        assert r.source == 'legacy' and r.target() == 19
        r.hass.states.get(GAS).state = 'heat'
        await r.cycle()
        assert r.source == 'electric'
    assert r.info['reason'] == 'schedule:waiting_min_dwell'
    assert r.sent() == [('set_temperature', 19.0)]
    await r.run(30)
    assert r.target() == 17 and r.sent() == [('set_temperature', 17.0)]


@pytest.mark.asyncio
async def test_gas_to_legacy_is_not_an_event(rig):
    r = rig()
    await r.cycle()
    r.manual(20)
    r.sent()
    r.hass.states.get(GAS).state = 'unavailable'
    await r.cycle()
    r.hass.states.get(GAS).state = 'heat'
    await r.cycle()
    assert r.target() == 20 and r.sent() == []


# -- slow, refused, unavailable -----------------------------------------------

@pytest.mark.asyncio
async def test_slow_write_then_quick_reversal_still_sends_the_final_target(rig, monkeypatch):
    r = rig()
    await r.electric()
    r.manual(17)
    r.devices.mode[W] = 'slow'
    # The check after the command is still pending: only the history knows about 19.
    monkeypatch.setattr(r.c._follower_lane.controller, '_schedule_observed_state_check', lambda *a, **k: None)
    r.sent()
    r.hass.states.get('sensor.elec').state = 'unknown'  # no outdoor-band event
    await r.cycle(drain=False)
    await r.c._follower_lane.async_drain()
    assert r.target() == 17  # 19 is still travelling
    r.c._follower_lane._restored_at = None
    r.prices(elec=.10)
    r.c._house18_state = {}
    await r.cycle(drain=False)
    await r.c._follower_lane.async_drain()
    assert r.source == 'electric'
    assert [c for c in r.devices.of(W) if c[0] == 'set_temperature'] == [
        ('set_temperature', 19.0), ('set_temperature', 17.0)]


@pytest.mark.asyncio
async def test_never_confirmed_write_is_paced_without_mode(rig):
    r = rig()
    await r.cycle()
    r.devices.mode[W] = 'slow'
    r.sent()
    await r.electric()
    sent = r.sent()  # one at the switch, then one every five minutes
    assert set(sent) == {('set_temperature', 17.0)} and 2 <= len(sent) <= 3
    assert any(W in i and 'sending again' in i for i in r.c._control_issues)
    r.devices.flush()
    r.sent()
    await r.run(20)
    assert r.sent() == []
    assert not any(W in i for i in r.c._control_issues)


@pytest.mark.asyncio
async def test_refused_write_is_paced_visible_and_recovers(rig):
    r = rig()
    await r.cycle()
    r.devices.mode[W] = 'refuse'
    r.sent()
    await r.electric()
    r.sent()
    await r.run(180)
    sent = r.sent()  # every 5 minutes for an hour, then every 30
    assert set(sent) == {('set_temperature', 17.0)} and 12 <= len(sent) <= 17
    assert any(W in i and 'refused' in i for i in r.c._control_issues)
    r.devices.mode[W] = 'now'
    r.prices(elec=.9)
    await r.run(40)
    assert r.target() == 19
    assert not any(W in i for i in r.c._control_issues)


@pytest.mark.asyncio
async def test_retry_is_dropped_after_a_manual_change(rig):
    r = rig()
    await r.electric()
    r.devices.mode[W] = 'refuse'
    r.prices(weather=4)
    await r.cycle()
    r.devices.mode[W] = 'now'
    r.manual(20)
    r.sent()
    await r.run(20)
    assert r.target() == 20 and r.sent() == []


@pytest.mark.asyncio
async def test_unavailable_follower_is_set_once_when_it_returns(rig):
    r = rig()
    await r.electric()
    r.hass.states.get(W).state = 'unavailable'
    r.sent()
    r.prices(elec=.9)
    await r.run(40)
    assert r.source == 'gas' and r.sent() == []
    r.hass.states.get(W).state = 'auto'
    await r.run(5)
    assert r.target() == 19 and r.sent() == [('set_temperature', 19.0)]


# -- 6: isolation --------------------------------------------------------------

async def _profile_trace(rig, follower=None, **extra):
    """Commands to the profile devices, stamped per cycle, over a busy day."""
    r = rig(**extra)
    if follower == 'missing':
        r.hass.states._states.pop(W)
    elif follower == 'unavailable':
        r.hass.states.get(W).state = 'unavailable'
    elif follower:
        r.devices.mode[W] = follower
    trace, diag = [], []
    for i in range(400):
        r.prices(elec=[.9, .10, .30][i // 45 % 3], weather=4.5 if 150 < i < 190 else 9.4)
        r.clock((6 + i // 25) % 24, i % 60)
        r.hass.states.get('device_tracker.home').state = 'home' if i % 170 < 120 else 'not_home'
        r.hass.states.get(GAS).state = 'unavailable' if i in (260, 261) else 'heat'
        await r.cycle()
        trace += [(i, c) for c in r.devices.calls if c[0] in MEMBERS]
        r.devices.calls.clear()
        diag.append(copy.deepcopy(r.c._economic_diagnostics['house18']))
    return trace, diag


@pytest.mark.asyncio
@pytest.mark.parametrize('follower', ['now', 'slow', 'refuse', 'unavailable', 'missing'])
async def test_profile_commands_and_diagnostics_are_identical(rig, follower):
    base = await _profile_trace(rig, **{fs.ENABLED_KEY: False})
    assert len(base[0]) > 20
    assert await _profile_trace(rig, follower) == base


@pytest.mark.asyncio
async def test_hanging_follower_blocks_neither_cycle_nor_handover(rig):
    r = rig()
    await r.cycle()
    gate = r.devices.gate[W] = asyncio.Event()
    r.prices(elec=.10)
    for _ in range(40):
        await asyncio.wait_for(r.cycle(drain=False), 1)
    assert r.source == 'electric' and r.target(GAS) == 10 and r.target(L) == 19
    assert r.target() == 19 and r.c._follower_lane._busy()
    gate.set()
    await r.drain()
    assert r.target() == 17


@pytest.mark.asyncio
async def test_hanging_profile_device_does_not_block_follower(rig):
    r = rig()
    await r.cycle()
    await r.cycle()
    gate = r.devices.gate[L] = asyncio.Event()
    r.prices(elec=.10)
    await r.run(27)
    for _ in range(8):
        task = asyncio.ensure_future(r.cycle(drain=False))
        for _ in range(20):
            await asyncio.sleep(0)
        if not task.done():
            break
    assert not task.done() and r.target() == 17
    gate.set()
    await task


@pytest.mark.asyncio
async def test_planning_error_never_reaches_the_profile(rig, monkeypatch):
    r = rig()
    monkeypatch.setattr(fs.FollowerLane, 'plan', lambda *a, **k: 1 / 0)
    await r.cycle()
    assert r.source == 'gas' and r.target(GAS) == 19 and r.target() == 19


@pytest.mark.asyncio
async def test_failing_profile_cycle_does_not_repeat_follower_writes(rig, monkeypatch):
    r = rig()
    monkeypatch.setattr(r.c, '_async_apply_control', AsyncMock(side_effect=RuntimeError('boom')))
    for _ in range(5):
        with pytest.raises(RuntimeError):
            await r.cycle()
        await r.drain()
    assert len([c for c in r.sent() if c[0] == 'set_temperature']) == 1


# -- restart ---------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize('state,expected', [('gas', 19), ('electric', 17), ('legacy', 19)])
async def test_restart_reimposes_the_right_target(rig, state, expected):
    r = rig()
    await r.cycle()
    if state != 'gas':
        await r.electric()
    if state == 'legacy':
        r.hass.states.get(GAS).state = 'unavailable'
        await r.cycle()
    r.manual(22)
    r.start()
    await r.cycle()
    assert r.source == state and r.target() == expected


# -- explicit override, housekeeping ----------------------------------------------

@pytest.mark.asyncio
async def test_manual_service_revokes_pending_follower_work(rig):
    r = rig()
    await r.electric()
    r.devices.mode[W] = 'refuse'
    r.prices(weather=4)
    await r.cycle()
    assert r.c._follower_lane.controller._undelivered
    await r.c.async_set_manual_override(W, 600)
    assert not r.c._follower_lane.controller._undelivered


@pytest.mark.asyncio
async def test_retired_lane_sends_nothing(rig):
    r = rig()
    await r.cycle()
    await r.c.async_retire_controllers()
    r.sent()
    r.c._follower_lane.queue_reconcile(
        SimpleNamespace(entity_id=W, hvac_mode='auto', target_temp=12., target_fan=None))
    await r.drain()
    assert r.sent() == []


# -- options form and dashboard ------------------------------------------------------

def _flow(**stored):
    from custom_components.heating_control.config_flow import HeatingControlConfigFlow
    flow = HeatingControlConfigFlow()
    flow._global_settings = {'unknown': {'keep': 1}, 'price_policies': {}, **stored}
    flow._selected_climate_entities = [W, GAS, L]
    async def next_step(): return {'type': 'next'}
    flow.async_step_gas_conversion = next_step
    return flow, {'house18_economic_control': True, 'gas_price_entity': 'sensor.g',
                  'electricity_price_entity': 'sensor.e'}


@pytest.mark.asyncio
@pytest.mark.parametrize('extra,error', [
    ({fs.ENABLED_KEY: True, fs.DEVICES_KEY: [GAS]}, fs.DEVICES_KEY),
    ({fs.ENABLED_KEY: True, fs.DEVICES_KEY: []}, fs.DEVICES_KEY),
    ({fs.ENABLED_KEY: True}, fs.DEVICES_KEY),
    ({fs.ENABLED_KEY: True, fs.DEVICES_KEY: ['climate.unmanaged']}, fs.DEVICES_KEY),
    ({fs.ENABLED_KEY: False, fs.FLOOR_KEY: 9.5}, fs.FLOOR_KEY)])
async def test_form_rejects_invalid_values(extra, error):
    flow, base = _flow()
    result = await flow.async_step_economic_prices({**base, **extra})
    assert error in result['errors'] and fs.ENABLED_KEY not in flow._global_settings


@pytest.mark.asyncio
async def test_form_saves_and_shows_values():
    flow, base = _flow()
    markers = {str(k): k for k in (await flow.async_step_economic_prices())['data_schema'].schema}
    assert markers[fs.ENABLED_KEY].default() is False and markers[fs.FLOOR_KEY].default() == 17.0
    done = await flow.async_step_economic_prices(
        {**base, fs.ENABLED_KEY: True, fs.DEVICES_KEY: [W], fs.FLOOR_KEY: 16.5})
    assert done == {'type': 'next'} and flow._global_settings['unknown'] == {'keep': 1}
    markers = {str(k): k for k in (await flow.async_step_economic_prices())['data_schema'].schema}
    assert markers[fs.ENABLED_KEY].default() is True and markers[fs.FLOOR_KEY].default() == 16.5
    assert markers[fs.DEVICES_KEY].description == {'suggested_value': [W]}


def test_texts_exist_and_match():
    import json
    from pathlib import Path
    root = Path(fs.__file__).parent
    a, b = (json.loads((root / p).read_text()) for p in ('strings.json', 'translations/en.json'))
    assert a == b
    for section in ('config', 'options'):
        step = a[section]['step']['economic_prices']
        for key in (fs.ENABLED_KEY, fs.DEVICES_KEY, fs.FLOOR_KEY):
            assert step['data'][key] and step['data_description'][key]
            assert 'ouse 1' not in step['data'][key] + step['data_description'][key]
        assert {'invalid_follow_floor', 'invalid_follow_devices'} <= set(a[section]['error'])


@pytest.mark.asyncio
async def test_lost_off_command_of_a_follower_with_real_off(rig):
    r = rig()
    r.hass.states.get(W).attributes['hvac_modes'] = ['auto', 'off']
    await r.cycle()
    r.c.config_entry.data['schedules'][3]['away_hvac_mode'] = 'off'
    r.hass.states.get('device_tracker.home').state = 'not_home'
    r.hass.states.get(W).state = 'unavailable'
    await r.run(2)
    r.hass.states.get(W).state = 'auto'
    await r.run(2)
    assert r.hass.states.get(W).state == 'off'


@pytest.mark.asyncio
async def test_waiting_event_is_not_weakened_by_a_later_update(rig):
    """A schedule event queued behind a hanging write must still end a manual change."""
    r = rig()
    await r.electric()
    gate = r.devices.gate[W] = asyncio.Event()
    r.hass.states.get('device_tracker.home').state = 'not_home'
    await r.cycle(drain=False)
    await asyncio.sleep(0)
    r.hass.states.get('device_tracker.home').state = 'home'
    await r.cycle(drain=False)
    r.c._force_update = True
    await r.cycle(drain=False)
    assert r.c._follower_lane._queue[W][1] == 'reset'
    del r.devices.gate[W]
    gate.set()
    await r.drain()
    assert r.target() == 17


# -- final review of 58956d8 ----------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize('event', ['restart', 'presence'])
async def test_return_at_target_closes_the_record(rig, event):
    r = rig(**{fs.FLOOR_KEY: 16.0})
    await r.electric()
    assert r.target() == 16
    r.hass.states.get(W).state = 'unavailable'
    if event == 'restart':
        r.start()
    else:
        r.hass.states.get('device_tracker.home').state = 'not_home'  # away target is 16 too
    await r.cycle()
    r.hass.states.get(W).state = 'auto'
    await r.run(10)
    r.sent()
    r.manual(20)
    await r.run(60)
    assert r.target() == 20 and r.sent() == []


@pytest.mark.asyncio
@pytest.mark.parametrize('seconds', [15, 60, 110])
async def test_manual_change_during_a_slow_command_stands(rig, monkeypatch, seconds):
    r = rig(**{fs.FLOOR_KEY: 16.0})
    await r.cycle()
    r.devices.mode[W] = 'slow'
    await r.run(29)
    clock, real = [0], asyncio.sleep
    async def sleep(s, *a):
        clock[0] += s
        if clock[0] >= seconds and r.devices.of(W) and r.target() == 19:
            r.manual(21)
        await real(0)
    r.sent()
    r.prices(elec=.10)
    r.c._house18_state = {}
    monkeypatch.setattr(asyncio, 'sleep', sleep)
    await r.cycle()
    assert r.source == 'electric' and r.target() == 21
    assert not any(W in i for i in r.c._control_issues)
    await r.run(120)
    assert r.target() == 21 and r.sent() == [('set_temperature', 16.0)]


@pytest.mark.asyncio
async def test_normal_controller_never_resends_to_a_follower(rig):
    r = rig()
    await r.electric()
    r.c._controller._note_undelivered(W, None, None)  # left over from a planning error
    r.sent()
    await r.run(5)
    assert r.sent() == []


@pytest.mark.asyncio
async def test_hanging_resend_is_not_queued_twice(rig):
    r = rig()
    await r.electric()
    r.devices.mode[W] = 'refuse'
    r.prices(weather=4)
    await r.cycle()
    r.devices.mode[W] = 'slow'
    gate = r.devices.gate[W] = asyncio.Event()
    r.sent()
    for _ in range(9):
        await r.cycle(drain=False)
        await asyncio.sleep(0)
    gate.set()
    del r.devices.gate[W]
    await r.c._follower_lane.async_drain()
    assert [c for c in r.sent() if c[0] == 'set_temperature'] == [('set_temperature', 19.0)]
