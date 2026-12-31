"""Synthetic installation and the rules that must always hold."""
from __future__ import annotations

from datetime import datetime

from .profile import PROFILE
from .engine import BATHROOM, GAS, LIVING, MASTER, OFFICE, TZ, Bench, Device

SECOND = 'climate.second_house'
ELEC, GASPRICE, OUTDOOR = 'sensor.elec', 'sensor.gas', 'sensor.outdoor'
PHONES = ('device_tracker.one', 'device_tracker.two')
FROST, FLOOR = 10.0, 16.0
AIRCO_MODES = ['off', 'heat_cool', 'cool', 'heat', 'fan_only', 'dry']


def _schedule(name, start, devices, temperature, condition, mode='heat', away=('off', None)):
    return {'id': name, 'name': name, 'enabled': True, 'start_time': start, 'device_entities': devices,
            'hvac_mode': mode, 'temperature': temperature, 'away_hvac_mode': away[0],
            'away_temperature': away[1], 'only_when_home': True, 'fan_mode': 'auto',
            'schedule_device_trackers': [], 'temp_condition': condition}


def config(**extra):
    pump = {'cop': 3.0, 'cop_source': 'user_estimate', 'heat_source': 'heat_pump'}
    return {
        'automatic_heating_enabled': True,
        'climate_devices': [MASTER, OFFICE, LIVING, BATHROOM, GAS, SECOND],
        'disabled_devices': [BATHROOM], 'device_off_temperatures': {GAS: FROST},
        'device_trackers': list(PHONES), 'outdoor_temp_sensor': OUTDOOR,
        'outdoor_temp_very_cold_threshold': 5.0, 'outdoor_temp_threshold': 15.0,
        'outdoor_temp_cool_threshold': 25.0, 'outdoor_temp_max_age_minutes': 240,
        'electricity_price_entity': ELEC, 'gas_price_entity': GASPRICE,
        'device_economics': {**{e: dict(pump) for e in (LIVING, MASTER, OFFICE)},
                             BATHROOM: {'efficiency': 1.0, 'heat_source': 'electric_resistance'},
                             GAS: {'efficiency': 0.9, 'heat_source': 'gas'}},
        'price_policies': {ELEC: {'mode': 'interval_dynamic', 'max_age_seconds': 7200.0},
                           GASPRICE: {'mode': 'fixed_declared', 'max_age_seconds': 7200.0}},
        'relative_heat_ratio': {'mode': 'active', 'allowed_ratios': [1.5, 1.25, 1.0],
                                'cop_uncertainty': .25, 'gas_efficiency_uncertainty': .1,
                                'zone_groups': {LIVING: 'living', MASTER: 'master', OFFICE: 'office',
                                                BATHROOM: 'bathroom'}},
        'source_control_enabled': True, **PROFILE, 'source_selection_mode': 'legacy_temperature',
        'follow_source_enabled': True, 'follow_source_devices': [SECOND], 'follow_source_floor': FLOOR,
        'schedules': [
            _schedule('living day', '07:00', [LIVING], 19.0, 'cold'),
            _schedule('living night', '22:30', [LIVING], 17.0, 'cold'),
            _schedule('master morning', '07:00', [MASTER], 20.0, 'cold'),
            _schedule('master day', '09:00', [MASTER], 20.0, 'cold', 'off'),
            _schedule('master evening', '21:00', [MASTER], 20.0, 'cold'),
            _schedule('master night', '23:00', [MASTER], 17.0, 'cold', 'off'),
            _schedule('office', '22:00', [OFFICE], 17.0, 'cold', 'off'),
            _schedule('gas day', '07:00', [GAS], 19.0, 'very_cold', away=('heat', 16.0)),
            _schedule('gas night', '22:00', [GAS], 17.0, 'very_cold', away=('heat', 15.0)),
            _schedule('second day', '07:00', [SECOND], 19.0, 'always', 'auto', ('auto', 16.0)),
            _schedule('second night', '22:00', [SECOND], 17.0, 'always', 'auto', ('auto', 15.0)),
        ], **extra}


CHEAP, TIE, DEAR = .10, .38, .80  # tie: about the limit with one room asking for heat


def installation(start, elec=CHEAP, outdoor=9.0, home=True, **extra):
    fans = ['auto', 'low', 'medium', 'high']
    start = datetime.fromisoformat(start).replace(tzinfo=TZ)
    bench = Bench(config(**extra), start, [
        Device(GAS, 'heat', 17.0, ['auto', 'heat', 'off']),
        *(Device(e, 'off', 20.0, AIRCO_MODES, 17, 30, fans=fans) for e in (LIVING, MASTER, OFFICE)),
        Device(BATHROOM, 'off', 20.0, ['off', 'heat']),
        Device(SECOND, 'auto', 17.0, ['auto'], 10, 24, delay=12.0)])
    bench.world = {'elec': elec, 'outdoor': outdoor, 'home': home}
    return bench


def feed(bench):
    """Publish the current world just before an update cycle."""
    world = bench.world
    unit = {'unit_of_measurement': 'EUR/kWh', 'scope': 'variable_all_in'}
    for entity, value in ((ELEC, world['elec']), (GASPRICE, .12)):
        bench.set(entity, 'unavailable' if value is None else value, dict(unit))
    if world['outdoor'] is None:
        bench.set(OUTDOOR, 'unavailable')
    else:
        bench.set(OUTDOOR, world['outdoor'], {}, world.get('outdoor_reported'))
    for phone in PHONES:
        bench.set(phone, 'home' if world['home'] else 'not_home')


class Rules:
    """Watches every update cycle; ``broken`` lists what went wrong.

    Double or missing heating is judged only while no device of the first house
    has an injected fault; every other rule holds under any fault.
    """

    OVERLAP_SECONDS = 45 * 60  # documented limit (30 min) plus the switch itself

    def __init__(self, bench):
        self.broken, self.switches = [], []
        self._overlap = self._cold = self._last = None
        self._seen = 0
        bench.on_cycle.append(self)

    def _fail(self, bench, text):
        self.broken.append(f'{bench.now.astimezone(TZ):%m-%d %H:%M} {text}')

    def __call__(self, bench, snapshot):
        now, gas = bench.loop.now, bench.devices[GAS]
        rooms = [bench.devices[e] for e in (LIVING, MASTER, OFFICE)]
        for _, entity, service, value in bench.commands[self._seen:]:
            device = bench.devices[entity]
            if service == 'set_temperature' and not device.low <= value <= device.high:
                self._fail(bench, f'{entity} got {value}, outside {device.low}-{device.high}')
            if service == 'set_hvac_mode' and value not in device.modes:
                self._fail(bench, f'{entity} got unsupported mode {value}')
            if service == 'set_hvac_mode' and value in ('cool', 'dry', 'heat_cool', 'fan_only'):
                self._fail(bench, f'{entity} was told to {value} in winter')
            if entity == BATHROOM:
                self._fail(bench, 'a disabled device got a command')
        self._seen = len(bench.commands)
        source = bench.source
        if source != self._last:
            self.switches.append((now, self._last, source, bench.house18.get('reason', '')))
            self._last = source
        gas_on = gas.fault != 'offline' and gas.state == 'heat' and gas.temperature > FROST + .5
        room_on = any(r.fault != 'offline' and r.state == 'heat' for r in rooms)
        # A broken device may cause either; judge from the moment all work again.
        healthy = not any(d.fault for d in (gas, *rooms))
        overlap = healthy and gas_on and room_on
        self._overlap = (self._overlap or now) if overlap else None
        if overlap and now - self._overlap > self.OVERLAP_SECONDS:
            self._fail(bench, 'gas and rooms heat together for too long')
            self._overlap = now
        # Demand but no heat source at all in the first house.
        wanted = [d for d in bench.house18.get('desired', {}).values() if d['should_be_active']]
        cold = healthy and bool(wanted) and not gas_on and not room_on
        self._cold = (self._cold or now) if cold else None
        if cold and now - self._cold > self.OVERLAP_SECONDS:
            self._fail(bench, 'heat is wanted but nothing heats')
            self._cold = now
        info = bench.coordinator._economic_diagnostics.get('followers', {}).get(SECOND)
        if info and info.get('applied_target') is not None and info['applied_target'] > info['scheduled_target']:
            self._fail(bench, 'the second house got more than its schedule')
