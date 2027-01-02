"""Regression tests for the 2.13.1 review findings (simulated time, see bench/)."""
import asyncio

import pytest

from bench.engine import GAS, LIVING, MASTER, OFFICE
from bench.scenario import ELEC, PHONES, SECOND, feed
from tests.test_bench import play


def late(*missing):
    """Inputs that have not been loaded yet, as in the first minutes after a restart."""
    def publish(bench):
        feed(bench)
        for entity in missing:
            bench.values.pop(entity, None)
    return publish


# -- restart while the inputs are still loading ---------------------------------

def test_presence_is_the_last_known_until_the_phones_are_loaded():
    async def story(b):
        await b.minutes(5, feed)
        await b.restart()
        await b.minutes(1, late(*PHONES))
        assert b.snapshot.anyone_home and b.devices[LIVING].state == 'heat'
        await b.minutes(1, feed)
        assert b.snapshot.anyone_home
    play('2026-12-29T12:00', story)


def test_away_is_applied_at_once_when_the_phones_say_so():
    async def story(b):
        await b.minutes(30, feed)
        assert b.devices[LIVING].state == 'heat'
        await b.restart()
        b.world['home'] = False
        await b.minutes(1, feed)
        assert b.devices[LIVING].state == 'off'
    play('2026-12-29T12:00', story)


def test_restart_still_puts_the_schedule_back():
    async def story(b):
        await b.minutes(30, feed)
        b.devices[LIVING].temperature = 23.0  # by hand
        await b.minutes(20, feed)
        assert b.devices[LIVING].temperature == 23.0
        await b.restart()
        await b.minutes(2, late(*PHONES))
        await b.minutes(4, feed)
        assert b.devices[LIVING].temperature == 19.0
    play('2026-12-29T12:00', story)


# -- outdoor band across a restart -----------------------------------------------

def test_restart_keeps_the_outdoor_band_inside_the_hysteresis():
    """31 Dec 2026: 5.3 degrees after 4.5 turned from very cold to cold by a restart."""
    async def story(b):
        await b.minutes(30, feed)
        b.world['outdoor'] = 5.3
        await b.minutes(30, feed)
        assert b.snapshot.diagnostics.outdoor_temp_state == 'very_cold'
        await b.restart()
        await b.minutes(30, feed)
        assert b.snapshot.diagnostics.outdoor_temp_state == 'very_cold'
        assert b.source == 'gas' and b.devices[LIVING].state == 'off'
        b.world['outdoor'] = 6.1
        await b.minutes(1, feed)
        assert b.snapshot.diagnostics.outdoor_temp_state == 'cold'
    play('2026-12-31T09:00', story, outdoor=4.5)


def test_an_old_band_is_not_restored():
    async def story(b):
        await b.minutes(5, feed)
        await b.coordinator.async_retire_controllers()
        await asyncio.sleep(5 * 3600)  # longer than the limit of this installation (4 hours)
        b.start()
        b.world['outdoor'] = 5.3
        await b.minutes(3, feed)
        assert b.snapshot.diagnostics.outdoor_temp_state == 'cold'
    play('2026-12-31T09:00', story, outdoor=4.5)


# -- several silent devices ------------------------------------------------------

def test_four_silent_devices_do_not_fail_the_cycle_or_starve_the_healthy_one():
    """Everybody comes home; four of five devices never answer."""
    from bench.engine import BATHROOM
    from bench.scenario import _schedule
    devices = [MASTER, OFFICE, BATHROOM, GAS, LIVING]
    silent = devices[:4]

    async def story(b):
        await b.minutes(10, feed)
        for entity in silent:
            b.devices[entity].fault = 'hang'
        b.world['home'] = True
        await b.minutes(8, feed)
        assert not b.failures
        assert b.devices[LIVING].state == 'heat'
        for entity in silent:
            b.devices[entity].fault = None
        await b.minutes(60, feed)
        assert all(b.devices[e].state == 'heat' and b.devices[e].temperature == 19.0 for e in devices)
        assert b.issues == () and not b.failures
    play('2026-12-29T12:00', story, home=False, source_control_enabled=False, follow_source_enabled=False,
         disabled_devices=[], device_off_temperatures={}, climate_devices=devices,
         relative_heat_ratio={}, schedules=[_schedule('all', '00:00', devices, 19.0, 'always')])


def test_a_postponed_command_does_not_undo_a_manual_change_of_another_event():
    """Only what the event really changed is sent later."""
    async def story(b):
        await b.minutes(30, feed)
        b.devices[LIVING].temperature = 23.0  # by hand
        b.coordinator._controller._postponed.add(LIVING)
        await b.minutes(5, feed)
        assert b.devices[LIVING].temperature == 23.0
    play('2026-12-29T12:00', story)


# -- an event during a forced refresh ----------------------------------------------

def test_coming_home_during_a_forced_refresh_still_takes_back_control():
    from bench.scenario import _schedule
    async def story(b):
        await b.minutes(30, feed)
        second = b.devices[SECOND]
        assert second.temperature == 18.0
        second.temperature = 21.0  # by hand while away
        await b.minutes(10, feed)
        b.world['home'] = True
        b.coordinator._force_update = forced  # a switch was used in the same minute
        await b.minutes(3, feed)
        assert second.temperature == 18.0
    for forced in (False, True):
        play('2026-12-29T12:00', story, home=False, follow_source_enabled=False,
             schedules=[_schedule('same', '00:00', [SECOND], 18.0, 'always', 'auto', ('auto', 18.0))])


# -- time zone -----------------------------------------------------------------------

def test_schedules_use_the_home_assistant_time_zone():
    from datetime import datetime, timezone
    from unittest.mock import patch
    from zoneinfo import ZoneInfo
    from homeassistant.util import dt as dt_util
    from custom_components.heating_control import coordinator as module
    from tests.conftest import DummyHass
    from tests.test_calculate_heating_state import make_coordinator

    class Clock(datetime):  # the process runs in UTC, Home Assistant in Brussels
        @classmethod
        def now(cls, tz=None):
            moment = datetime(2026, 7, 1, 5, 30, tzinfo=timezone.utc)
            return moment.astimezone(tz) if tz else moment.replace(tzinfo=None)
    c = make_coordinator(DummyHass({}), {'climate_devices': [], 'schedules': []})
    with (patch.object(module, 'datetime', Clock),
          patch.object(dt_util, 'DEFAULT_TIME_ZONE', ZoneInfo('Europe/Brussels'))):
        assert c._calculate_heating_state().diagnostics.now_time == '07:30'


# -- inputs that went silent are shown ---------------------------------------------------

def test_silent_inputs_are_reported_and_cleared():
    async def story(b):
        await b.minutes(10, feed)
        assert b.snapshot.diagnostics.input_issues == ()
        b.world['outdoor_reported'] = b.now
        await b.minutes(5 * 60, feed)  # same value, no new report
        found = b.snapshot.diagnostics.input_issues
        assert len(found) == 1 and 'Outdoor temperature' in found[0]
        b.world['outdoor_reported'] = None
        def silent(b):
            feed(b)
            b.set(ELEC, 'unavailable', {'friendly_name': 'Power price'})
            b.set(PHONES[0], 'unavailable', {'friendly_name': 'Phone of One'})
        await b.minutes(2, silent)
        assert b.snapshot.diagnostics.input_issues == (
            'Presence: no value from Phone of One (last answer home, counts until 29-12 17:10)', 'Power price: no value')
        await b.minutes(2, feed)
        assert b.snapshot.diagnostics.input_issues == ()
        assert b.snapshot.diagnostics.as_dict()['input_issues'] == []
    play('2026-12-29T10:00', story)


def test_a_missing_outdoor_sensor_says_which_band_is_kept():
    async def story(b):
        await b.minutes(10, feed)
        b.world['outdoor'] = None
        await b.minutes(3, feed)
        text, = b.snapshot.diagnostics.input_issues
        assert 'no value' in text and 'cold' in text
    play('2026-12-29T10:00', story)
