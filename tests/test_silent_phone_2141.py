"""2.14.1: a phone that falls silent keeps its last answer for two hours (simulated time)."""
import pytest

from bench.engine import LIVING
from bench.scenario import PHONES, feed, installation

ONE, TWO = PHONES
STORE = 'heating_control_presence_bench'


def says(one, two):
    """Phones with these answers; None is silence (unavailable)."""
    def publish(b):
        feed(b)
        for phone, name, value in ((ONE, 'Phone One', one), (TWO, 'Phone Two', two)):
            b.set(phone, 'unavailable' if value is None else 'home' if value else 'not_home',
                  {'friendly_name': name})
    return publish


def run(story, start='2026-12-29T12:00', **kw):
    b = installation(start, **kw)
    b.run(story(b))
    return b


def issue(b):
    return ' '.join(t for t in b.snapshot.diagnostics.input_issues if t.startswith('Presence'))


def expire(b, minutes):
    """Jump to this many minutes after the last answer of phone one, without cycles."""
    b.loop.now = b.coordinator._tracker_memory[ONE][1] + minutes * 60


@pytest.mark.parametrize('silence', ['unavailable', 'unknown', None])
@pytest.mark.parametrize('minutes,home', [(1, True), (119, True), (121, False)])
def test_the_last_answer_counts_for_two_hours(silence, minutes, home):
    async def story(b):
        await b.minutes(5, says(True, False))

        def silent(b):
            feed(b)
            b.set(TWO, 'not_home')
            b.values.pop(ONE, None) if silence is None else b.set(ONE, silence)
        await b.minutes(1, silent)
        assert b.snapshot.anyone_home
        expire(b, minutes)
        silent(b)
        await b.cycle()
        assert b.snapshot.anyone_home is home
        assert (b.devices[LIVING].state == 'heat') is home
    run(story)


def test_two_hours_with_every_cycle_in_between():
    async def story(b):
        await b.minutes(5, says(True, False))
        last = b.coordinator._tracker_memory[ONE][1]
        seen = []
        b.on_cycle.append(lambda b, s: seen.append((b.loop.now - last, s.anyone_home)))
        await b.minutes(130, says(None, False))
        assert all(home is (age <= 7200) for age, home in seen)
        assert {home for _, home in seen} == {True, False}
    run(story)


@pytest.mark.parametrize('answer', [True, False])
def test_an_answer_just_before_the_silence_is_not_missed(answer):
    """Presence is read once a minute; the phone answers and falls silent in between."""
    async def story(b):
        await b.minutes(5, says(not answer, False))
        commands = len(b.commands)
        b.report(ONE, 'home' if answer else 'not_home')
        assert len(b.commands) == commands  # only noted; the next update uses it
        says(None, False)(b)
        await b.cycle()
        assert b.snapshot.anyone_home is answer
    run(story)


def test_both_phones_silent_each_by_itself():
    async def story(b):
        await b.minutes(5, says(True, True))
        await b.minutes(60, says(None, True))
        await b.minutes(70, says(None, None))  # one ran out, two still counts
        assert b.snapshot.anyone_home
        assert 'Phone One,' in issue(b) and 'Phone Two (last answer home' in issue(b)
        await b.minutes(52, says(None, None))
        assert not b.snapshot.anyone_home
    run(story)


def test_a_silent_phone_that_was_away_stays_away():
    async def story(b):
        await b.minutes(5, says(False, False))
        await b.minutes(180, says(None, None))
        assert not b.snapshot.anyone_home
    b = run(story)
    assert not [c for c in b.commands if c[3] == 19.0]


@pytest.mark.parametrize('answer', [True, False])
def test_an_answer_counts_at_once(answer):
    async def story(b):
        await b.minutes(5, says(not answer, False))
        await b.minutes(30, says(None, False))
        assert b.snapshot.anyone_home is not answer
        says(answer, False)(b)
        await b.cycle()
        assert b.snapshot.anyone_home is answer and issue(b) == ''
    run(story)


def test_flapping_starts_the_two_hours_again_and_sends_nothing():
    async def story(b):
        await b.minutes(10, says(True, False))
        before = len(b.commands)
        for _ in range(40):
            await b.minutes(7, says(None, False))
            await b.minutes(1, says(True, False))
            assert b.snapshot.anyone_home
        assert len(b.commands) == before
        await b.minutes(118, says(None, False))
        assert b.snapshot.anyone_home
        await b.minutes(4, says(None, False))
        assert not b.snapshot.anyone_home
    # no schedule starts or ends between 12:00 and 20:00
    run(story)


def test_flapping_between_kinds_of_silence_does_not_extend():
    async def story(b):
        await b.minutes(5, says(True, False))

        def silent(b):
            says(None, False)(b)
            b.set(ONE, ('unknown', 'unavailable')[int(b.loop.now / 60) % 2])
        await b.minutes(122, silent)
        assert not b.snapshot.anyone_home
    run(story)


@pytest.mark.parametrize('before,after,home', [(30, 88, True), (30, 92, False), (118, 4, False), (125, 1, False)])
@pytest.mark.parametrize('restarts', [1, 3])
def test_the_two_hours_go_on_over_a_restart(before, after, home, restarts):
    async def story(b):
        await b.minutes(5, says(True, False))
        await b.minutes(before, says(None, None))
        for _ in range(restarts):
            await b.restart()
            await b.minutes(after / restarts, says(None, None))
        assert b.snapshot.anyone_home is home
        assert 'assumes' not in issue(b)
    run(story)


def test_the_stored_moment_is_the_last_answer():
    """Answers are stored every 15 minutes; the last one before a silence at once."""
    async def story(b):
        await b.minutes(14, says(True, False))
        last = b.coordinator._tracker_memory[ONE][1]
        await b.minutes(1, says(None, False))
        assert b.stored[STORE]['trackers'][ONE]['at'] == last
        writes = str(b.stored[STORE])
        await b.minutes(10, says(None, False))
        assert str(b.stored[STORE]['trackers'][ONE]) in writes
    run(story)


def test_an_answer_between_two_updates_is_stored_too():
    async def story(b):
        await b.minutes(5, says(True, False))
        await b.minutes(10, says(None, False))
        b.report(ONE, 'home')
        last = b.coordinator._tracker_memory[ONE][1]
        await b.minutes(1, says(None, False))
        assert b.stored[STORE]['trackers'][ONE] == {'home': True, 'at': last, 'silent': True}
    run(story)


def test_a_restart_after_the_answer_ran_out_does_not_bring_it_home():
    async def story(b):
        await b.minutes(5, says(True, True))
        await b.minutes(130, says(None, None))
        assert not b.snapshot.anyone_home
        await b.restart()
        await b.minutes(3, says(None, None))
        assert not b.snapshot.anyone_home and 'assumes' not in issue(b)
        await b.minutes(1, says(True, None))
        assert b.snapshot.anyone_home
    run(story)


def test_long_stop_of_home_assistant_is_as_before():
    """Home Assistant itself was off for three hours: the phones were not seen silent."""
    async def story(b):
        await b.minutes(20, says(False, False))
        b.loop.now += 3 * 3600
        await b.restart()
        await b.minutes(2, says(None, None))
        assert b.snapshot.anyone_home and 'assumes somebody is home' in issue(b)
    run(story)


def test_an_answer_ends_the_silence_in_the_store_too():
    """Silent for a moment, back, and then a long stop: as any other long stop."""
    async def story(b):
        await b.minutes(3, says(True, True))
        await b.minutes(2, says(None, None))
        assert b.stored[STORE]['trackers'][ONE]['silent'] is True
        await b.minutes(2, says(True, True))
        assert 'silent' not in b.stored[STORE]['trackers'][ONE]
        b.loop.now += 3 * 3600
        await b.restart()
        await b.minutes(2, says(None, None))
        assert b.snapshot.anyone_home and 'assumes somebody is home' in issue(b)
    run(story)


def test_a_phone_that_never_answered_counts_as_before():
    async def story(b):
        await b.minutes(5, says(False, None))
        assert not b.snapshot.anyone_home and issue(b) == 'Presence: no value from Phone Two'
    run(story)

    async def start(b):  # away remembered, the other never heard: assumed home, as in 2.14.0
        await b.minutes(1, says(None, None))
        assert b.snapshot.anyone_home and 'assumes' in issue(b)
    b = installation('2026-12-29T12:00')
    b.stored[STORE] = {'trackers': {ONE: {'home': False, 'at': b.loop.now - 600}}}
    b.run(start(b))


@pytest.mark.parametrize('start', ['2027-03-28T01:00', '2026-10-25T01:30'])
def test_summer_and_winter_time_do_not_change_the_length(start):
    async def story(b):
        await b.minutes(5, says(True, False))
        last = b.coordinator._tracker_memory[ONE][1]
        seen = []
        b.on_cycle.append(lambda b, s: seen.append((b.loop.now - last, s.anyone_home)))
        await b.minutes(130, says(None, False))
        assert all(home is (age <= 7200) for age, home in seen) and not seen[-1][1]
    run(story, start)


def test_a_clock_that_is_put_back_does_not_end_or_stretch_it_without_end():
    async def story(b):
        await b.minutes(5, says(True, False))
        await b.minutes(1, says(None, False))
        b.coordinator._tracker_memory[ONE] = (True, b.loop.now + 86400)  # the clock went back a day
        await b.minutes(1, says(None, False))
        assert b.snapshot.anyone_home
        await b.minutes(123, says(None, False))
        assert not b.snapshot.anyone_home
    run(story)


def test_the_list_says_who_and_until_when_and_stays_the_same():
    async def story(b):
        await b.minutes(5, says(True, False))
        texts = set()
        b.on_cycle.append(lambda b, s: texts.add(issue(b)))
        await b.minutes(100, says(None, False))
        assert texts == {'Presence: no value from Phone One (last answer home, counts until 29-12 14:04)'}
        await b.minutes(25, says(None, False))
        assert issue(b) == 'Presence: no value from Phone One'
        await b.minutes(1, says(True, False))
        assert issue(b) == ''
    run(story)


def test_a_phone_of_one_schedule_keeps_its_answer_too():
    def config(b):
        for schedule in b.coordinator.config['schedules']:
            schedule['schedule_device_trackers'] = [ONE]

    async def story(b):
        config(b)
        await b.minutes(5, says(True, False))
        await b.minutes(60, says(None, False))
        assert b.devices[LIVING].state == 'heat'
        await b.minutes(65, says(None, False))
        assert b.devices[LIVING].state == 'off'
    run(story)
