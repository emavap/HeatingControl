"""Real Home Assistant core: a restart while phones, weather and prices are still loading."""
from bench.profile import GAS, ROOMS, PROFILE
from tests_staging.test_follow_source_real_ha import PRICE, W, go, goal, options, picture, setup, world  # noqa: F401
from tests_staging.test_real_ha_setup import isolate, refresh  # noqa: F401

L = ROOMS['living']


async def test_restart_with_late_phones(hass, world, isolate):
    entry = await setup(hass, options())
    await go(hass, entry, isolate, .10)
    assert picture(hass)['source']['selected_source'] == 'electric'
    assert hass.states.get(L).state == 'heat' and goal(hass, GAS) == 10
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    phone = hass.states.get('device_tracker.phone')
    hass.states.async_remove('device_tracker.phone')
    calls, _ = world
    calls.clear()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get('binary_sensor.heating_control_presence').state == 'on'  # last known
    assert goal(hass, GAS) == 10 and hass.states.get(L).state == 'heat'
    assert not [c for c in calls if c[2] in ('off', 16.0)]
    hass.states.async_set('device_tracker.phone', phone.state)
    await refresh(hass, entry, isolate)
    assert picture(hass)['source']['selected_source'] == 'electric' and goal(hass, GAS) == 10


async def test_phones_that_were_never_seen_count_as_home(hass, world, isolate):
    hass.states.async_remove('device_tracker.phone')
    hass.states.async_set('sensor.out', '-4')
    entry = await setup(hass, options())
    assert goal(hass, GAS) == 19
    assert hass.states.get('binary_sensor.heating_control_presence').state == 'unknown'
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_settings_changed_by_the_older_release_are_taken_over(hass, world):
    from custom_components.heating_control import source_profile as sp
    changed = {**sp.with_old_names(options()), 'house18_economic_control': False}
    entry = await setup(hass, changed)
    assert entry.options[sp.ENABLED_KEY] is False


async def test_the_options_screen_writes_both_names(hass, world):
    from tests_staging.test_follow_source_real_ha import walk
    entry = await setup(hass, options())
    await walk(hass, entry, {'source_control_enabled': False,
                             'relative_heat_ratio_json': '{"mode": "off"}'})
    await hass.async_block_till_done()
    assert entry.options['source_control_enabled'] is False and entry.options['house18_economic_control'] is False
