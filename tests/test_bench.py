"""Difficult days in simulated time: real coordinator and controllers (see bench/)."""
from datetime import timedelta

import pytest

from bench.engine import GAS, LIVING, MASTER, OFFICE, TZ
from bench.scenario import CHEAP, DEAR, FLOOR, FROST, SECOND, TIE, Rules, feed, installation

from custom_components.heating_control.coordinator import HeatingControlCoordinator


def play(start, story, **world):
    bench = installation(start, **world)
    rules = Rules(bench)
    bench.run(story(bench))
    return bench, rules


def shown(bench):
    d = bench.devices
    return d[GAS].temperature, d[LIVING].state, d[LIVING].temperature, d[SECOND].temperature


# -- fixed in 2.13.1 ----------------------------------------------------------

def test_forced_refresh_does_not_lose_the_command_a_returning_device_missed():
    async def story(b):
        await b.minutes(60, feed)
        second = b.devices[SECOND]
        assert second.temperature == FLOOR
        second.fault = 'offline'
        b.coordinator._force_update = True  # an option or switch was changed
        await b.minutes(3, feed)
        second.fault, second.temperature = None, 21.0  # back with its own setpoint
        b.coordinator._force_update = True
        await b.minutes(10, feed)
    bench, rules = play('2026-12-28T12:00', story)
    assert bench.devices[SECOND].temperature == FLOOR and not rules.broken


def test_two_hanging_aircos_do_not_starve_the_others():
    async def story(b):
        await b.minutes(20, feed)
        b.devices[MASTER].fault = b.devices[OFFICE].fault = 'hang'
        await b.minutes(25, feed)  # across the 07:00 schedules
        assert b.devices[LIVING].temperature == 19.0
        assert not b.failures
    play('2026-12-29T06:30', story)


def test_three_hanging_aircos_do_not_block_gas_and_updates():
    async def story(b):
        await b.minutes(20, feed)
        for entity in (MASTER, OFFICE, LIVING):
            b.devices[entity].fault = 'hang'
        await b.minutes(25, feed)
        assert len(b.failures) <= 1  # the first cycle learns which devices are silent
        b.world['elec'] = DEAR
        await b.minutes(15, feed)
        assert b.devices[GAS].temperature == 19.0 and len(b.failures) <= 1
    play('2026-12-29T06:30', story)


@pytest.mark.parametrize('lands', [False, True])
@pytest.mark.parametrize('service', ['set_hvac_mode', 'set_temperature', 'set_fan_mode'])
def test_one_silent_call_does_not_block_the_others(service, lands):
    """The night setback while one kind of call never answers."""
    async def story(b):
        await b.minutes(45, feed)
        living = b.devices[LIVING]
        assert living.temperature == 19.0
        living.hanging, living.lands, living.fan = (service,), lands, 'low'
        await b.minutes(20, feed)  # across 22:30
        assert living.state == 'heat' and not b.failures
        assert living.temperature == (17.0 if lands or service != 'set_temperature' else 19.0)
        assert living.fan == ('auto' if lands or service != 'set_fan_mode' else 'low')
    play('2026-12-28T21:40', story)


def test_all_calls_land_without_an_answer():
    async def story(b):
        await b.minutes(45, feed)
        living = b.devices[LIVING]
        living.hanging, living.lands = ('set_hvac_mode', 'set_temperature', 'set_fan_mode'), True
        living.fan = 'low'
        await b.minutes(20, feed)
        assert (living.state, living.temperature, living.fan) == ('heat', 17.0, 'auto')
        count = len(b.sent(LIVING))
        await b.minutes(10, feed)  # before the 23:00 schedule
        assert len(b.sent(LIVING)) == count and not b.failures and b.issues == ()
    play('2026-12-28T21:40', story)


def test_mode_that_lands_without_an_answer_still_gets_its_temperature():
    async def story(b):
        await b.minutes(30, feed)
        living = b.devices[LIVING]
        assert living.state == 'off'
        living.temperature = 20.0  # its own remembered setpoint
        living.hanging, living.lands = ('set_hvac_mode',), True
        b.world['elec'] = CHEAP
        await b.minutes(120, feed)
        assert (living.state, living.temperature, b.source) == ('heat', 19.0, 'electric')
    play('2026-12-28T12:00', story, elec=DEAR)


@pytest.mark.parametrize('fault', ['deaf', 'refuse', 'hang'])
def test_a_device_that_drops_out_after_a_lost_command_is_not_reported_all_day(fault):
    async def story(b):
        await b.minutes(60, feed)
        second = b.devices[SECOND]
        second.fault = fault
        b.world['elec'] = DEAR  # gas wins: 19 degrees again
        seen = set()
        b.on_cycle.append(lambda b, s: seen.update(b.issues))
        await b.minutes(50, feed)
        assert any(SECOND in issue for issue in seen)  # reachable but not obeying
        second.fault = 'offline'
        await b.minutes(3, feed)
        assert b.issues == ()
        count = len(b.sent(SECOND))
        await b.minutes(300, feed)
        assert b.issues == () and len(b.sent(SECOND)) == count
        second.fault = None
        await b.minutes(10, feed)
        assert second.temperature == 19.0 and b.issues == ()
    play('2026-12-28T10:00', story)


# -- behaviour that must stay --------------------------------------------------

def test_second_boiler_switched_off_for_a_day_is_quiet_and_recovers():
    async def story(b):
        await b.minutes(60, feed)
        second = b.devices[SECOND]
        second.fault = 'offline'
        count = len(b.sent(SECOND))
        await b.minutes(20 * 60, feed)
        assert len(b.sent(SECOND)) == count and b.issues == ()
        assert b.source == 'electric' and b.devices[LIVING].temperature == 19.0
        second.fault, second.temperature = None, 21.0
        await b.minutes(3, feed)
        assert second.temperature == FLOOR and len(b.sent(SECOND)) <= count + 3
    bench, rules = play('2026-12-28T15:16', story)
    assert not rules.broken and not bench.failures


@pytest.mark.parametrize('start', ['2026-12-31T18:00', '2026-03-28T18:00', '2026-10-24T18:00'])
def test_midnight_year_change_and_clock_change(start):
    async def story(b):
        seen = {}
        b.on_cycle.append(lambda b, s: seen.setdefault(
            b.now.astimezone(TZ).strftime('%d %H:%M'), b.devices[LIVING].temperature))
        await b.until(b.now + timedelta(hours=16), feed)
        at = {k[3:]: v for k, v in seen.items()}
        assert at['22:20'] == 19.0 and at['22:35'] == 17.0
        assert at['06:55'] == 17.0 and at['07:05'] == 19.0
    bench, rules = play(start, story)
    assert not rules.broken and [s[2] for s in rules.switches] == ['electric']
    assert bench.devices[GAS].temperature == FROST


def test_price_jitter_around_the_limit_does_not_flip_flop():
    async def story(b):
        for minute in range(12 * 60):
            # 8 minutes each way: long enough to confirm, so only the dwell holds it.
            b.world['elec'] = TIE + (.03 if minute % 16 < 8 else -.03)
            await b.minutes(1, feed)
    _, rules = play('2026-12-28T09:30', story)
    times = [t for t, *_ in rules.switches[1:]]
    assert times
    assert all(b - a >= 1800 for a, b in zip(times, times[1:]))
    assert not rules.broken


@pytest.mark.parametrize('share,expected', [(.99, 'electric'), (1.01, 'gas'), (1.08, 'gas')])
def test_choice_just_below_and_just_above_the_allowed_ratio(share, expected):
    async def story(b):
        await b.minutes(3, feed)
        limit = b.house18['relative_heat_ratio']['electricity_tariff_threshold_eur_kwh']
        b.world['elec'] = share * limit
        await b.minutes(60, feed)
        assert b.source == expected
    play('2026-12-28T12:00', story)


def test_schedule_ends_exactly_on_its_end_minute():
    in_schedule = HeatingControlCoordinator._is_time_in_schedule
    assert in_schedule('07:00', '07:00', '09:00') and in_schedule('08:59', '07:00', '09:00')
    assert not in_schedule('09:00', '07:00', '09:00')
    assert in_schedule('23:59', '22:30', '07:00') and not in_schedule('07:00', '22:30', '07:00')


def test_cold_guard_jitter_around_five_degrees_does_not_flip_flop():
    async def story(b):
        for minute in range(6 * 60):
            b.world['outdoor'] = 5.1 if minute % 6 < 3 else 4.9
            await b.minutes(1, feed)
    _, rules = play('2026-12-28T12:00', story)
    assert len(rules.switches) <= 2 and not rules.broken


def test_gas_takes_over_when_an_airco_drops_out_and_when_power_gets_dear():
    async def story(b):
        await b.minutes(60, feed)
        assert shown(b) == (FROST, 'heat', 19.0, FLOOR)
        b.devices[LIVING].fault = 'offline'
        await b.minutes(3, feed)
        assert b.devices[GAS].temperature == 19.0
        b.devices[LIVING].fault = None
        await b.minutes(75, feed)
        assert shown(b) == (FROST, 'heat', 19.0, FLOOR)
        b.world['elec'] = DEAR
        await b.minutes(10, feed)
        assert shown(b)[:2] == (19.0, 'off') and b.devices[SECOND].temperature == 19.0
    _, rules = play('2026-12-28T10:00', story)
    assert not rules.broken


@pytest.mark.parametrize('entity,change', [
    (LIVING, {'temperature': 21.0}), (LIVING, {'state': 'off'}),
    (GAS, {'temperature': 20.0}), (SECOND, {'temperature': 20.0})])
def test_manual_change_stands_until_the_next_event(entity, change):
    async def story(b):
        await b.minutes(60, feed)
        device = b.devices[entity]
        before = {k: getattr(device, k) for k in change}
        vars(device).update(change)
        count = len(b.commands)
        await b.until(b.now.astimezone(TZ).replace(hour=20, minute=59), feed)
        assert {k: getattr(device, k) for k in change} == change and len(b.commands) == count
        await b.minutes(3, feed)  # the 21:00 schedule takes over
        assert {k: getattr(device, k) for k in change} == before
    play('2026-12-28T16:00', story)


def test_restart_halfway_keeps_the_choice():
    async def story(b):
        await b.minutes(60, feed)
        await b.restart()
        await b.minutes(5, feed)
        assert shown(b) == (FROST, 'heat', 19.0, FLOOR)
    _, rules = play('2026-12-28T12:00', story)
    assert [s[2] for s in rules.switches] == ['electric'] and not rules.broken


def test_missing_or_negative_prices():
    async def story(b):
        b.world['elec'] = -.05
        await b.minutes(60, feed)
        assert b.source == 'electric'
        b.world['elec'] = None
        await b.minutes(3, feed)
        assert b.source == 'gas' and b.devices[GAS].temperature == 19.0
    _, rules = play('2026-12-28T12:00', story)
    assert not rules.broken
