"""Real Home Assistant core: a phone that falls silent between two updates and over a reload."""
from tests_staging.test_follow_source_real_ha import options, setup, world  # noqa: F401
from tests_staging.test_real_ha_setup import isolate, refresh  # noqa: F401

PHONE, PRESENCE = 'device_tracker.phone', 'binary_sensor.heating_control_presence'


async def test_the_last_answer_is_noted_between_updates_and_kept(hass, world, isolate):
    entry = await setup(hass, options())
    assert hass.states.get(PRESENCE).state == 'on'
    for answer, presence in (('not_home', 'off'), ('home', 'on')):
        hass.states.async_set(PHONE, answer)
        hass.states.async_set(PHONE, 'unavailable')
        await hass.async_block_till_done()
        await refresh(hass, entry, isolate)
        assert hass.states.get(PRESENCE).state == presence
    issues = hass.states.get('sensor.heating_control_decision_diagnostics').attributes['input_issues']
    assert any('last answer home, counts until' in text for text in issues)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(PRESENCE).state == 'on'
    assert await hass.config_entries.async_unload(entry.entry_id)
