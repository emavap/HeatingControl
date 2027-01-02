"""Random restarts: inputs that arrive late, drop out and flap in the first ten minutes.

    python3 -m bench.random_starts OUT.json SEEDS [options.json] [blank]

With ``blank`` no presence and outdoor band are stored. With ``ideal`` the start knows both.

Also runs on an older checkout (copy this file and start_matrix.py into its bench/).
"""
import asyncio
import json
import logging
import random
import sys
from multiprocessing import Pool

from bench.engine import Bench, Device
from bench.scenario import config
from bench.start_matrix import START, UNIT

HOLD = 1799  # 1800, measured in tenths of a second
SAFETY = ('very_cold_gas_guard', 'electric_unavailable_gas_fallback', 'electric_unconfirmed_gas_fallback')


def scenario(seed, options):
    """Everything that happens, drawn from the seed only, so every release gets the same."""
    rng = random.Random(seed)
    trackers, heaters = options['device_trackers'], [e for e in options['climate_devices']
                                                     if e not in options.get('disabled_devices', ())]
    weather, power, gas = (options[k] for k in ('outdoor_temp_sensor', 'electricity_price_entity', 'gas_price_entity'))
    kind = ('inputs', 'inputs', 'phones', 'heaters')[seed % 4]  # what else may misbehave
    truth = {weather: rng.choice((-4.0, 2.0, 7.0, 9.0, 12.0)), gas: .126, power: rng.choice((.10, .80)),
             **{t: rng.random() < .75 for t in trackers}}
    events = []
    for entity in (weather, power, gas):
        if rng.random() < .6:
            events.append((0.0, entity, None))
            events.append((rng.uniform(1, 400), entity, truth[entity]))
        for _ in range(rng.choice((0, 0, 1, 3, 12))):
            at = rng.uniform(0, 600)
            events.append((at, entity, None))
            events.append((at + rng.uniform(1, 90), entity, truth[entity]))
    for _ in range(rng.choice((0, 3, 100))):  # the tariff itself jumps
        events.append((rng.uniform(0, 600), power, rng.choice((.10, .80))))
    events.append((720.0, power, truth[power]))
    for entity in (weather, gas):
        events.append((720.0, entity, truth[entity]))
    late = rng.choice((0.0, 0.0, rng.uniform(1, 400)))
    for tracker in trackers:
        if late:
            events += [(0.0, tracker, None), (late, tracker, truth[tracker])]
        if kind == 'phones':
            for _ in range(rng.choice((1, 4))):
                events.append((rng.uniform(0, 600), tracker, rng.choice((True, False, None))))
            events.append((720.0, tracker, truth[tracker]))
    if kind == 'heaters':
        for heater in rng.sample(heaters, 2):
            at = rng.choice((0.0, rng.uniform(0, 600)))
            events += [(at, heater, None), (at + rng.uniform(5, 300), heater, 'back')]
    return {'kind': kind, 'truth': truth, 'events': sorted(events, key=lambda e: e[0]),
            'source': rng.choice(('gas', 'electric')) if truth[weather] >= 5 else 'gas',
            'age': rng.choice((60, 300, 1500, 7200)), 'phase': rng.uniform(5, 60)}


def falls_silent(event, options):
    at, entity, value = event
    return at > 0 and entity in options['device_trackers'] and value is None

def play(seed, options, mode='known'):
    s = scenario(seed, options)
    if mode == 'ideal':  # nobody is taken for away, no band is lost: also for an older release
        s['events'] = [e for e in s['events'] if not (e[0] == 0 and e[1] in options['device_trackers'] and e[2] is None)]
    if mode == 'answering':  # as blank, but no phone falls silent after the start
        s['events'] = [e for e in s['events'] if not falls_silent(e, options)]
    truth, trackers = s['truth'], options['device_trackers']
    boiler = next(e for e, v in options['device_economics'].items() if v['heat_source'] == 'gas')
    second, = options['follow_source_devices']
    rooms = [e for e in options['climate_devices'] if e not in (boiler, second)]
    living = next(x['device_entities'][0] for x in options['schedules']
                  if x['device_entities'][0] in rooms and x['temperature'] == 19 and x['hvac_mode'] == 'heat')
    home, electric = any(truth[t] for t in trackers), s['source'] == 'electric'
    comfort = 19.0 if home else 16.0
    devices = [Device(boiler, 'heat', 10.0 if electric else comfort, ['auto', 'heat', 'off']),
               Device(second, 'auto', 17.0 if electric else 19.0, ['auto'], 10, 24),
               *(Device(e, 'heat' if electric and home and e == living else 'off', 19.0, ['off', 'cool', 'heat'],
                        17, 30, fans=['auto', 'low']) for e in rooms)]
    now, weather = START.timestamp(), truth[options['outdoor_temp_sensor']]
    band = 'very_cold' if weather < 5 else 'cold'
    memory = {
        'heating_control_presence_bench': {'trackers': {t: {'home': truth[t], 'at': now - 60} for t in trackers}},
        'heating_control_band_bench': {'band': band, 'at': now - 60, 'sensor': options['outdoor_temp_sensor']}}
    bench = Bench(options, START, devices, stored={
        'heating_control_house18_bench': {'source': s['source'], 'since': now - s['age']}, **(memory if mode == 'known' else {})})
    values = dict(truth)
    sources, shown = [], []

    def publish(entity):
        value = values[entity]
        if value is None:
            bench.values.pop(entity, None)
        elif entity in trackers:
            bench.report(entity, 'home' if value else 'not_home')
        else:
            bench.set(entity, value, dict(UNIT) if 'temp' not in entity and 'outdoor' not in entity else {})

    def happen(entity, value):
        if entity not in bench.devices:
            values[entity] = value
            publish(entity)
        elif value is None:
            bench.devices[entity].fault = 'offline'
        else:
            bench.devices[entity].fault = None

    def look():
        heat = bench.devices[boiler].fault is None and bench.devices[boiler].temperature > 12 or any(
            bench.devices[r].fault is None and bench.devices[r].state == 'heat' for r in rooms)
        shown.append((round(bench.loop.now - now), heat or not home, bench.devices[second].temperature))
        if bench.loop.now - now < 5400:
            bench.loop.call_later(10, look)

    async def story():
        if mode == 'ideal':
            bench.coordinator._previous_outdoor_temp_state = band
        for at, entity, value in s['events']:
            if at:
                bench.loop.call_later(at, happen, entity, value)
            else:
                happen(entity, value)
        for entity in truth:
            if values[entity] is not None:
                publish(entity)
        look()
        due = s['phase']
        while bench.loop.now - now < 5400:
            for entity in truth:
                publish(entity)
            began = bench.loop.now
            await bench.cycle()
            sources.append((round(began - now, 1), bench.source, bench.house18.get('reason', ''),
                            bool(bench.snapshot and bench.snapshot.anyone_home)))
            while due <= bench.loop.now - now + .01:
                due += 60
            await asyncio.sleep(min(10.5, max(0, now + due - bench.loop.now)))
            left = now + due - bench.loop.now
            if left > 0:
                try:
                    await asyncio.wait_for(bench._wake.wait(), left)
                except asyncio.TimeoutError:
                    pass
            bench._wake.clear()
    bench.run(story())
    return {'seed': seed, 'kind': s['kind'], 'weather': weather, 'home': home, 'source': s['source'], 'age': s['age'],
            'sources': sources, 'failures': len(bench.failures), 'boiler': boiler, 'rooms': rooms, 'second': second,
            'commands': [(round(t - now, 1), e, v, x) for t, e, v, x in bench.commands if v != 'set_fan_mode'],
            'cold': sum(10 for i, (t, heat, _) in enumerate(shown) if not heat)}


def changes(run):
    """Source changes as (second, seconds since the last one, new source, reason). 'legacy' is no source."""
    current, since, result = run['source'], -run['age'], []
    for at, source, reason, _ in run['sources']:
        if source in ('gas', 'electric') and source != current:
            result.append((at, at - since, source, reason))
            current, since = source, at
    return result


def reversals(run):
    """A heater that was told A, then B, then A again within the hold time.

    Not counted: people who come and go. A minute is allowed for the delivery itself.
    """
    found, moves, last_home = [], [], None
    for at, _, _, home in run['sources']:
        if last_home is not None and home != last_home:
            moves.append(at)
        last_home = home
    for entity in (run['boiler'], *run['rooms']):
        # Starts as the stored source left it.
        electric = run['source'] == 'electric'
        flips, last = [], electric == (entity != run['boiler']) if entity == run['boiler'] else None
        for at, e, service, value in run['commands']:
            if e != entity:
                continue
            if entity == run['boiler']:
                if service != 'set_temperature':
                    continue
                on = value > 12
            else:
                if service != 'set_hvac_mode':
                    continue
                on = value == 'heat'
            if last is not None and on != last:
                flips.append(at)
            last = on
        found += [(entity, a, b) for a, b in zip(flips, flips[1:]) if b - a < HOLD - 60
                  and not any(a - 60 <= at <= b for at in moves)]
    return found


def _job(job):
    logging.disable(logging.CRITICAL)
    return play(*job)


def main(out, seeds, path=None, known='known'):
    options = json.load(open(path))[0]['options'] if path else config()
    try:
        from custom_components.heating_control.source_profile import migrate
        options = migrate(options)
    except ImportError:
        pass
    with Pool() as pool:
        runs = pool.map(_job, [(seed, options, known) for seed in range(int(seeds))], 10)
    json.dump(runs, open(out, 'w'))
    print(len(runs), 'runs')


if __name__ == '__main__':
    main(*sys.argv[1:])
