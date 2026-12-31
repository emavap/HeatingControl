"""When does every heater have its right target after a start? One checkout, many situations.

    python3 -m bench.start_matrix OUT.json [options.json] [presence]

With ``presence`` the last known presence is stored, as after every normal restart.

Also runs on an older checkout (copy this file into its bench/), so releases can be compared. Time per heater: the last moment it entered its right target (0: never left it).
"""
import asyncio
import itertools
import json
import logging
import sys
from datetime import datetime
from multiprocessing import Pool

from bench.engine import TZ, Bench, Device
from bench.scenario import config

START = datetime.fromisoformat('2026-12-29T12:00:00').replace(tzinfo=TZ)
MINUTES = 80
WEATHER = (-4, 5.3, 9, 20, 28)
ARRIVALS = (20, 100, 250, None)  # seconds after the start; None: never
PHASES = (60, 25, 59.4)  # moment of the second update cycle
UNIT = {'unit_of_measurement': 'EUR/kWh', 'scope': 'variable_all_in'}


def world(options, weather, home, price):
    values = {options['outdoor_temp_sensor']: (weather, {}),
              options['electricity_price_entity']: (price, UNIT), options['gas_price_entity']: (.126, UNIT)}
    values.update({t: ('home' if home else 'not_home', {}) for t in options['device_trackers']})
    return values


def simulate(options, weather, home, price, stored, missing=(), arrival=None, phase=60, extra=None, ideal=False):
    """Returns {device: [(second, state, target), ...]}."""
    gas = next(e for e, v in options['device_economics'].items() if v['heat_source'] == 'gas')
    second, = options['follow_source_devices']
    electric = stored == 'electric'
    rooms = [e for e in options['climate_devices'] if e not in (gas, second)]
    living = next(s['device_entities'][0] for s in options['schedules']
                  if s['device_entities'][0] in rooms and s['temperature'] == 19 and s['hvac_mode'] == 'heat')
    devices = [Device(gas, 'heat', 10.0, ['auto', 'heat', 'off']), Device(second, 'auto', 17.0, ['auto'], 10, 24),
               *(Device(e, 'heat' if electric and e == living else 'off', 19.0 if e == living else 20.0,
                        ['off', 'cool', 'heat'], 17, 30, fans=['auto', 'low']) for e in rooms)]
    storage = dict(extra or {})
    if stored:
        storage['heating_control_house18_bench'] = {'source': stored, 'since': START.timestamp() - 7200}
    bench = Bench(options, START, devices, stored=storage)
    began, values = bench.loop.now, world(options, weather, home, price)
    log = {e: [(0.0, d.state, d.temperature)] for e, d in bench.devices.items()}
    land = bench._land

    def landed(device, service, value):
        land(device, service, value)
        log[device.entity].append((round(bench.loop.now - began, 1), device.state, device.temperature))
    bench._land = landed

    def publish(entity):
        if entity in bench.devices:
            bench.devices[entity].fault = None
        else:
            bench.set(entity, *values[entity])

    trace = []
    bench.on_cycle.append(lambda b, s: trace.append((round(b.loop.now - began, 1), b.source, b.house18.get('reason'))))

    if ideal:
        missing = tuple(e for e in missing if e not in options['device_trackers'])

    async def story():
        if ideal:
            bench.coordinator._previous_outdoor_temp_state = known_band(weather)
        for entity in missing:
            if entity in bench.devices:
                bench.devices[entity].fault = 'offline'
            if arrival is not None:
                bench.loop.call_later(arrival, publish, entity)
        due = 0.0
        while bench.loop.now - began < MINUTES * 60:
            for entity in values:
                if entity not in missing or arrival is not None and bench.loop.now - began >= arrival:
                    bench.set(entity, *values[entity])
            await bench.cycle()
            due = phase if due == 0 else due + 60
            while due <= bench.loop.now - began:
                due += 60
            await asyncio.sleep(min(10.5, max(0, began + due - bench.loop.now)))
            left = began + due - bench.loop.now
            if left > 0:
                try:
                    await asyncio.wait_for(bench._wake.wait(), left)
                    due -= 60 if due > 60 else 0  # an extra cycle; the regular one still comes
                except asyncio.TimeoutError:
                    pass
            bench._wake.clear()
    bench.run(story())
    simulate.trace = trace
    return log, bench.failures


def known_band(weather):
    return 'very_cold' if weather < 5 else 'cold' if weather < 18 else 'mild' if weather < 25 else 'warm'


def settled(log, right):
    result = {}
    for entity, moments in log.items():
        since = None
        for second, state, target in moments:
            good = state == right[entity][0] and (state == 'off' or abs(target - right[entity][1]) < .3)
            since = (second if since is None else since) if good else None
        result[entity] = since
    return result


def situations(options):
    inputs = [options['outdoor_temp_sensor'], options['electricity_price_entity'], options['gas_price_entity'],
              *options['climate_devices']]
    phones = tuple(options['device_trackers'])
    cases = [((), None), *(((e,), a) for e in (*inputs, *phones) for a in ARRIVALS), *((phones, a) for a in ARRIVALS)]
    return itertools.product(WEATHER, (True, False), (.10, .80), ('gas', 'electric'), cases, PHASES)


def _one(job):
    logging.disable(logging.CRITICAL)
    options, known, (weather, home, price, stored, (missing, arrival), phase) = job
    known, ideal = known == 'presence', known == 'ideal'
    extra = {'heating_control_band_bench': {
        'band': known_band(weather), 'at': START.timestamp() - 60, 'sensor': options['outdoor_temp_sensor']},
        'heating_control_presence_bench': {'trackers': {
        t: {'home': home, 'at': START.timestamp() - 60} for t in options['device_trackers']}}} if known else None
    log, failures = simulate(options, weather, home, price, stored, missing, arrival, phase, extra, ideal)
    return {'key': [weather, home, price, stored, list(missing), arrival, phase], 'log': log,
            'failures': len(failures), 'sources': simulate.trace}


def main(out, path=None, presence=None):
    logging.disable(logging.CRITICAL)
    if path:
        options = json.load(open(path))[0]['options']
    else:
        options = config()
    try:
        from custom_components.heating_control.source_profile import migrate
        options = migrate(options)
    except ImportError:
        pass
    with Pool() as pool:
        result = pool.map(_one, [(options, presence, s) for s in situations(options)], 20)
    # The right targets: everything present, nothing to wait for.
    right = {}
    for weather, home, price in itertools.product(WEATHER, (True, False), (.10, .80)):
        log, _ = simulate(options, weather, home, price, None)
        right[f'{weather}|{home}|{price}'] = {e: m[-1][1:] for e, m in log.items()}
    json.dump({'right': right, 'runs': result}, open(out, 'w'))
    print(len(result), 'situations')


if __name__ == '__main__':
    main(*sys.argv[1:])
