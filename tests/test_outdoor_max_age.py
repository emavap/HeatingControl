"""Configurable outdoor-sensor freshness limit (synthetic test inputs only)."""
from datetime import datetime, timezone
import pytest
from custom_components.heating_control.safety_policy import (
    OUTDOOR_MAX_AGE_KEY, outdoor_max_age_seconds, valid_outdoor_max_age_minutes)
from tests.test_house18 import runtime, cycle, B  # noqa: F401

STALE = 'weather_not_fresh_gas_safety'


def age(rt, seconds, field='last_updated'):
    c, _, now = rt
    now['t'] = float(int(now['t']))  # whole second: exact boundary, no float drift
    setattr(c.hass.states.get('sensor.weather'), field,
            datetime.fromtimestamp(now['t'] - seconds, timezone.utc))


def reason(rt):
    return rt[0]._economic_diagnostics['house18']['reason']


@pytest.mark.parametrize('cfg,expected', [
    ({}, 7200), (None, 7200), ({OUTDOOR_MAX_AGE_KEY: 240}, 14400),
    ({OUTDOOR_MAX_AGE_KEY: 240.0}, 14400), ({OUTDOOR_MAX_AGE_KEY: 30}, 1800),
    ({OUTDOOR_MAX_AGE_KEY: 360}, 21600), ({OUTDOOR_MAX_AGE_KEY: 361}, 7200),
    ({OUTDOOR_MAX_AGE_KEY: 29}, 7200), ({OUTDOOR_MAX_AGE_KEY: True}, 7200),
    ({OUTDOOR_MAX_AGE_KEY: '240'}, 7200), ({OUTDOOR_MAX_AGE_KEY: float('nan')}, 7200),
    ({OUTDOOR_MAX_AGE_KEY: float('inf')}, 7200), ({OUTDOOR_MAX_AGE_KEY: 240.5}, 7200),
    ({OUTDOOR_MAX_AGE_KEY: -5}, 7200), ({OUTDOOR_MAX_AGE_KEY: None}, 7200)])
def test_defaults_and_invalid_values_fall_back_to_legacy(cfg, expected):
    assert outdoor_max_age_seconds(cfg) == expected


def test_read_only_mapping_options_supported():
    from types import MappingProxyType
    assert outdoor_max_age_seconds(MappingProxyType({OUTDOOR_MAX_AGE_KEY: 240})) == 14400


def test_total_cost_limit_can_only_shorten():
    cfg = {OUTDOOR_MAX_AGE_KEY: 240}
    assert outdoor_max_age_seconds(cfg, {'weather_max_age_seconds': 600}) == 600
    assert outdoor_max_age_seconds(cfg, {'weather_max_age_seconds': 99999}) == 7200
    assert outdoor_max_age_seconds(cfg, {'mode': 'active'}) == 14400
    assert outdoor_max_age_seconds({OUTDOOR_MAX_AGE_KEY: 30},
                                   {'weather_max_age_seconds': 7200}) == 1800


def test_validator_bounds():
    assert valid_outdoor_max_age_minutes(30) and valid_outdoor_max_age_minutes(360)
    assert not valid_outdoor_max_age_minutes(29) and not valid_outdoor_max_age_minutes(361)


@pytest.mark.asyncio
@pytest.mark.parametrize('seconds,stale', [(7200, False), (7201, True)])
async def test_default_boundary_unchanged(runtime, seconds, stale):
    runtime[0].config_entry.data['disabled_devices'] = [B]
    age(runtime, seconds)
    await cycle(runtime)
    assert (reason(runtime) == STALE) is stale
    assert runtime[0]._economic_diagnostics['house18']['outdoor_max_age_seconds'] == 7200


@pytest.mark.asyncio
@pytest.mark.parametrize('seconds,stale', [
    (2 * 3600 + 48 * 60, False), (14400, False), (14401, True), (5 * 3600, True)])
async def test_custom_4h(runtime, seconds, stale):
    c = runtime[0]
    c.config_entry.data['disabled_devices'] = [B]
    c.config_entry.data[OUTDOOR_MAX_AGE_KEY] = 240
    age(runtime, seconds)
    await cycle(runtime)
    assert (reason(runtime) == STALE) is stale
    assert c._economic_diagnostics['house18']['outdoor_max_age_seconds'] == 14400


@pytest.mark.asyncio
async def test_last_reported_preferred_over_last_updated(runtime):
    """An unchanged value that was re-reported is fresh (HA last_reported)."""
    c = runtime[0]
    c.config_entry.data['disabled_devices'] = [B]
    age(runtime, 3 * 3600)
    age(runtime, 60, 'last_reported')
    await cycle(runtime)
    assert reason(runtime) != STALE


@pytest.mark.asyncio
async def test_invalid_stored_option_uses_legacy_default(runtime):
    c = runtime[0]
    c.config_entry.data['disabled_devices'] = [B]
    c.config_entry.data[OUTDOOR_MAX_AGE_KEY] = 99999
    age(runtime, 2 * 3600 + 48 * 60)
    await cycle(runtime)
    assert reason(runtime) == STALE


def _flow():
    from custom_components.heating_control.config_flow import HeatingControlConfigFlow
    flow = HeatingControlConfigFlow()
    flow._global_settings = {'unknown': {'preserve': 1}, 'schedules': [{'id': 'keep'}],
                             'price_policies': {'x': {'mode': 'fixed_declared'}}}
    async def next_step(): return {'type': 'next'}
    flow.async_step_gas_conversion = next_step
    base = {'house18_economic_control': True, 'source_selection_mode': 'legacy_temperature',
            'gas_price_entity': 'sensor.gas', 'electricity_price_entity': 'sensor.elec'}
    return flow, base


@pytest.mark.asyncio
async def test_options_flow_accepts_4h_and_preserves_other_options():
    flow, base = _flow()
    ok = await flow.async_step_economic_prices(dict(base, **{OUTDOOR_MAX_AGE_KEY: 240.0}))
    assert ok['type'] == 'next'
    assert flow._global_settings[OUTDOOR_MAX_AGE_KEY] == 240
    assert isinstance(flow._global_settings[OUTDOOR_MAX_AGE_KEY], int)
    assert flow._global_settings['unknown'] == {'preserve': 1}
    assert flow._global_settings['schedules'] == [{'id': 'keep'}]


@pytest.mark.asyncio
@pytest.mark.parametrize('bad', [29, 361, 240.5, True, 0, -1])
async def test_options_flow_rejects_out_of_bounds(bad):
    flow, base = _flow()
    res = await flow.async_step_economic_prices(dict(base, **{OUTDOOR_MAX_AGE_KEY: bad}))
    assert res['errors'] == {OUTDOOR_MAX_AGE_KEY: 'invalid_outdoor_max_age'}
    assert OUTDOOR_MAX_AGE_KEY not in flow._global_settings


@pytest.mark.asyncio
async def test_options_form_defaults_to_2h_and_shows_existing():
    flow, _ = _flow()
    form = await flow.async_step_economic_prices()
    def default(f):
        for k in f['data_schema'].schema:
            if str(k) == OUTDOOR_MAX_AGE_KEY:
                return k.default()
    assert default(form) == 120
    flow._global_settings[OUTDOOR_MAX_AGE_KEY] = 240
    assert default(await flow.async_step_economic_prices()) == 240
    flow._global_settings[OUTDOOR_MAX_AGE_KEY] = 9999
    assert default(await flow.async_step_economic_prices()) == 120


def test_translations_have_label_and_error():
    import json, pathlib
    root = pathlib.Path('custom_components/heating_control')
    for name in ('strings.json', 'translations/en.json'):
        d = json.loads((root / name).read_text())
        for sec in ('config', 'options'):
            if 'economic_prices' in d[sec]['step']:
                assert 'minutes' in d[sec]['step']['economic_prices']['data'][OUTDOOR_MAX_AGE_KEY]
                assert 'invalid_outdoor_max_age' in d[sec]['error']
