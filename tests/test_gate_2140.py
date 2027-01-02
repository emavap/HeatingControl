"""Acceptance tests of the independent check of 31 December 2026 (its scenarios, taken over)."""
import copy

import pytest

from bench.engine import BATHROOM, GAS, LIVING, MASTER, OFFICE, TZ
from bench.scenario import (CHEAP, DEAR, ELEC, FLOOR, FROST, GASPRICE, OUTDOOR, PHONES, SECOND, _schedule, feed,
                            installation)
from bench.start_matrix import settled, simulate
from custom_components.heating_control import source_profile as sp
from bench import scenario

BAND, PRESENCE, SOURCE = 'heating_control_band_bench', 'heating_control_presence_bench', 'heating_control_house18_bench'


def run(story, start='2026-12-29T12:00', stored=None, **world):
    b = installation(start, **world)
    b.stored.update(stored or {})
    b.run(story(b))
    return b


def first(b, entity, value, service='set_temperature'):
    start = min(c[0] for c in b.commands)
    return next((round(at - start, 1) for at, e, s, v in b.commands if (e, s, v) == (entity, service, value)), None)


# -- blocker 1: nothing that is missing holds up a boiler -------------------------------------

@pytest.mark.parametrize('outdoor', [-4, 5.3, 9])
@pytest.mark.parametrize('missing', [MASTER, OFFICE, LIVING, 'price', 'phones', 'second'])
def test_a_missing_part_never_delays_a_working_boiler(outdoor, missing):
    async def story(b):
        b.devices[GAS].temperature = FROST
        if missing in b.devices or missing == 'second':
            b.devices[SECOND if missing == 'second' else missing].fault = 'offline'

        def publish(b):
            feed(b)
            for e in {'price': (ELEC,), 'phones': PHONES}.get(missing, ()):
                b.values.pop(e, None)
        await b.minutes(5, publish)
    b = run(story, outdoor=outdoor, elec=DEAR)
    assert first(b, GAS, 19.0) == 5.0
    if missing != 'second':
        assert first(b, SECOND, 19.0) <= 12.0


def test_poll_phase_does_not_matter():
    async def story(b):
        import asyncio
        start = b.loop.now
        b.devices[GAS].temperature = FROST
        b.devices[MASTER].fault = 'offline'
        for moment in (0, 59.4, 119.4, 179.4, 239.4):
            if start + moment > b.loop.now:
                await asyncio.sleep(start + moment - b.loop.now)
            feed(b)
            await b.cycle()
    b = run(story, outdoor=-4)
    assert first(b, GAS, 19.0) == 5.0


# -- blocker 2: unknown is not away ------------------------------------------------------------

def silent(b):
    feed(b)
    for phone in PHONES:
        b.values.pop(phone, None)


def test_people_at_home_get_heat_when_the_phones_report_late():
    async def story(b):
        b.devices[GAS].temperature = FROST
        start = b.loop.now
        await b.minutes(8, lambda b: feed(b) if b.loop.now - start >= 250 else silent(b))
    b = run(story, outdoor=-4)
    assert first(b, GAS, 19.0) == 5.0 and first(b, SECOND, 19.0) <= 12.0
    assert not [c for c in b.commands if c[3] in (16.0, 15.0)]


def test_phones_that_never_report_count_as_home():
    async def story(b):
        await b.minutes(300, silent)
        assert b.devices[GAS].temperature == 19.0 and b.snapshot.anyone_home
        assert 'assumes somebody is home' in ' '.join(b.snapshot.diagnostics.input_issues)
    run(story, outdoor=-4)


@pytest.mark.parametrize('home', [True, False])
@pytest.mark.parametrize('minutes,used', [(10, True), (119, True), (121, False)])
def test_the_last_known_presence_counts_for_two_hours(home, minutes, used):
    async def story(b):
        await b.minutes(1, silent)
        assert b.snapshot.anyone_home is (home if used else True)
    b = installation('2026-12-29T12:00', outdoor=-4)
    at = b.loop.now - minutes * 60
    b.stored[PRESENCE] = {'trackers': {p: {'home': home, 'at': at} for p in PHONES}}
    b.run(story(b))


def test_a_first_report_ends_the_assumption():
    async def story(b):
        await b.minutes(2, silent)
        assert b.snapshot.anyone_home

        def one_away(b):
            silent(b)
            b.set(PHONES[0], 'not_home')
        await b.minutes(2, one_away)
        assert not b.snapshot.anyone_home and b.devices[GAS].temperature == 16.0
    run(story, outdoor=-4)


def test_presence_is_stored_and_survives_a_restart():
    async def story(b):
        b.world['home'] = False
        await b.minutes(5, feed)
        await b.restart()
        await b.minutes(2, silent)
        assert not b.snapshot.anyone_home and b.devices[GAS].temperature == 16.0
    run(story, outdoor=-4)


def test_phones_that_fall_silent_while_running_are_away_after_two_hours():
    async def story(b):
        await b.minutes(5, feed)
        await b.minutes(3, silent)
        assert b.snapshot.anyone_home and b.devices[GAS].temperature == 19.0
        await b.minutes(120, silent)
        assert not b.snapshot.anyone_home and b.devices[GAS].temperature == 16.0
    run(story, outdoor=-4)


# -- blocker 3: the way back ----------------------------------------------------------------------

def test_the_source_is_stored_where_the_older_release_reads_it():
    async def story(b):
        await b.minutes(60, feed)
        assert b.source == 'electric' and b.stored[SOURCE]['source'] == 'electric'
        b.world['elec'] = DEAR
        await b.minutes(60, feed)
        assert b.source == 'gas' and b.stored[SOURCE]['source'] == 'gas'
        assert not [k for k in b.stored if k.startswith('heating_control_source_')]
    run(story)


def test_settings_go_both_ways():
    new = {sp.ENABLED_KEY: True, sp.MIN_DWELL_KEY: 900, 'other': 1}
    both = sp.with_old_names(new)
    assert both['house18_economic_control'] is True and both['house18_min_dwell_seconds'] == 900
    assert sp.from_old_names(both) == both
    changed = {**both, 'house18_economic_control': False}  # switched off in the older release
    assert sp.from_old_names(changed)[sp.ENABLED_KEY] is False


# -- blocker 5: damaged stored values ----------------------------------------------------------------

DAMAGED = ['text', 7, [], {}, {'band': []}, {'band': {}, 'at': 1}, {'band': 'cold', 'at': 'x'}, {'band': 'cold', 'at': []},
           {'band': 'cold', 'at': 10 ** 400}, {'band': 'cold', 'at': float('nan')}, {'trackers': []},
           {'trackers': {'a': 1}}, {'trackers': {'a': {'home': 'yes', 'at': 1}}}, {'trackers': {PHONES[0]: {'home': True}}},
           {'source': [], 'since': []}, {'source': 'gas', 'since': 10 ** 400}, {'pending': {}, 'pending_since': 'x'},
           {'confirmed_manual': {'x': 10 ** 400}}, {'external': {'x': []}}, {'confirmed_manual': 5}]


@pytest.mark.parametrize('raw', DAMAGED, ids=lambda raw: str(raw)[:40])
@pytest.mark.parametrize('key', [BAND, PRESENCE, SOURCE, 'heating_control_house_bench'])
def test_a_damaged_file_never_stops_the_start(key, raw):
    async def story(b):
        b.devices[GAS].temperature = FROST
        if isinstance(raw, dict) and 'band' in raw:
            b.stored[key] = {'sensor': OUTDOOR, **copy.deepcopy(raw)}
        await b.minutes(2, feed)
        assert not b.failures and b.devices[GAS].temperature == 19.0
    run(story, outdoor=-4, stored={key: copy.deepcopy(raw)})


@pytest.mark.parametrize('error', ['async_load', 'async_save'])
def test_a_disk_that_does_not_work_never_stops_the_heating(monkeypatch, error):
    async def broken(self, *args):
        raise OSError('disk')

    async def story(b):
        from custom_components.heating_control import coordinator
        monkeypatch.setattr(coordinator.Store, error, broken)
        b.devices[GAS].temperature = FROST
        await b.minutes(2, feed)
        assert not b.failures and b.devices[GAS].temperature == 19.0
    run(story, outdoor=-4)


def test_a_damaged_file_is_logged(caplog):
    async def story(b):
        await b.cycle()
    run(story, stored={BAND: {'band': [], 'at': 1, 'sensor': OUTDOOR}})
    assert 'Starting without the stored' in caplog.text


# -- blocker 6: old weather is kept, and said ------------------------------------------------------------

def test_kept_weather_shows_its_age_and_warns_after_four_hours():
    async def story(b):
        await b.minutes(8, feed)
        await b.restart()
        b.world['outdoor'] = None
        await b.minutes(20, feed)
        text, = b.snapshot.diagnostics.input_issues
        assert 'since 29-12 12:0' in text and 'very cold' in text
        assert not b.snapshot.diagnostics.outdoor_missing_long
        await b.minutes(225, feed)
        assert b.snapshot.diagnostics.outdoor_missing_long
        assert b.snapshot.schedule_decisions['gas day'].is_active  # still kept, not switched off
        b.world['outdoor'] = 12
        await b.minutes(2, feed)
        assert b.coordinator._previous_outdoor_temp_state == 'cold'
        assert not b.snapshot.diagnostics.outdoor_missing_long and b.snapshot.diagnostics.input_issues == ()
    run(story, outdoor=4.5)


# -- other scenarios of the check ----------------------------------------------------------------------------

def test_manual_change_and_tariff_as_in_2131():
    """Known and unchanged: a switch of source also ends a manual change. A choice for later."""
    async def story(b):
        await b.minutes(40, feed)
        b.devices[LIVING].temperature, b.devices[SECOND].temperature = 23, 22
        await b.minutes(10, feed)
        assert (b.devices[LIVING].temperature, b.devices[SECOND].temperature) == (23, 22)
        b.world['elec'] = DEAR
        await b.minutes(38, feed)
        assert b.devices[LIVING].state == 'off' and b.devices[SECOND].temperature == 19.0
    run(story)


def test_manual_change_stands_until_presence_changes():
    async def story(b):
        await b.minutes(30, feed)
        b.devices[GAS].temperature = 22
        await b.minutes(20, feed)
        assert b.devices[GAS].temperature == 22
        b.world['home'] = False
        await b.minutes(10, feed)
        assert b.devices[GAS].temperature == 16
    run(story, outdoor=-3)


def test_one_of_four_silent_devices_recovers():
    devices = [MASTER, OFFICE, BATHROOM, GAS, LIVING]

    async def story(b):
        for e in devices[:4]:
            b.devices[e].fault = 'hang'
        await b.minutes(20, feed)
        assert b.devices[LIVING].state == 'heat' and not b.failures
        b.devices[GAS].fault = None
        await b.minutes(60, feed)
        assert b.devices[GAS].temperature == 19.0 and not b.failures
    run(story, source_control_enabled=False, follow_source_enabled=False, disabled_devices=[],
        device_off_temperatures={}, climate_devices=devices, relative_heat_ratio={},
        schedules=[_schedule('gate', '00:00', devices, 19.0, 'always')])


# -- the start matrix, a part of it with fixed limits (bench/start_matrix.py runs all of it) ---------------------

@pytest.mark.parametrize('phase', [60, 25, 59.4])
@pytest.mark.parametrize('missing', [(), (OUTDOOR,), (ELEC,), (GASPRICE,), (LIVING,), (MASTER,), PHONES])
@pytest.mark.parametrize('stored', ['gas', 'electric'])
def test_boilers_have_their_cold_weather_target_in_time(stored, missing, phase):
    options = scenario.config()
    for arrival in (20, 100, None):
        log, failures = simulate(options, -4, True, CHEAP, stored, missing, arrival, phase)
        times = settled(log, {GAS: ('heat', 19.0), SECOND: ('auto', 19.0), **{
            e: ('off', None) for e in (LIVING, MASTER, OFFICE, BATHROOM)}})
        assert not failures and times[GAS] <= 8
        assert times[SECOND] is not None and times[SECOND] <= (20 if missing != (OUTDOOR,) else 135), (arrival, times)
