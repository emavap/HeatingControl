"""The devices of the source decision come from the options, also after an upgrade."""
import copy
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.heating_control import async_migrate_entry
from custom_components.heating_control import source_profile as sp

GAS, SECOND, PUMP, HEATER = 'climate.boiler', 'climate.other_boiler', 'climate.pump', 'climate.heater'


def options_2131(**extra):
    """As stored by 2.13.1: no devices of the source decision, old names."""
    return {
        'climate_devices': [PUMP, HEATER, GAS, SECOND], 'schedules': [],
        'device_economics': {GAS: {'heat_source': 'gas', 'efficiency': .9},
                             PUMP: {'heat_source': 'heat_pump', 'cop': 3},
                             HEATER: {'heat_source': 'electric_resistance', 'efficiency': 1}},
        'relative_heat_ratio': {'mode': 'active', 'zone_groups': {PUMP: 'a', HEATER: 'b'}},
        'follow_source_enabled': True, 'follow_source_devices': [SECOND],
        'house18_economic_control': True, 'house18_min_dwell_seconds': 900, **extra}


async def migrated(options, minor=4):
    entry = SimpleNamespace(version=2, minor_version=minor, data={}, options=copy.deepcopy(options))
    def update(entry, **changes):
        for key, value in changes.items():
            setattr(entry, key, value)
    assert await async_migrate_entry(SimpleNamespace(
        config_entries=SimpleNamespace(async_update_entry=update)), entry)
    return entry


@pytest.mark.asyncio
async def test_upgrade_finds_the_devices_and_keeps_the_way_back():
    before = options_2131()
    entry = await migrated(before)
    after = entry.options
    assert entry.minor_version == 5
    assert after[sp.ENABLED_KEY] is True and after[sp.MIN_DWELL_KEY] == 900
    assert after[sp.GAS_KEY] == GAS and after[sp.ELECTRIC_KEY] == [PUMP, HEATER]
    assert {k: after[k] for k in before} == before  # 2.13.1 can still read everything
    again = await migrated(after, minor=5)
    assert again.options == after


@pytest.mark.asyncio
@pytest.mark.parametrize('enabled', [False, None])
async def test_upgrade_without_source_control_adds_no_devices(enabled):
    options = options_2131(house18_economic_control=enabled)
    if enabled is None:
        del options['house18_economic_control']
    after = (await migrated(options)).options
    assert sp.GAS_KEY not in after and after.get(sp.ENABLED_KEY) in (False, None)


def test_a_second_gas_boiler_that_follows_is_never_the_source():
    options = options_2131()
    options['device_economics'][SECOND] = {'heat_source': 'gas', 'efficiency': .9}
    assert sp.derive(options) == sp.SourceProfile(GAS, frozenset((PUMP, HEATER)))


def test_two_possible_gas_sources_are_not_guessed():
    options = options_2131(follow_source_devices=[])
    options['device_economics'][SECOND] = {'heat_source': 'gas', 'efficiency': .9}
    assert sp.derive(options).gas is None
    source, reason, _ = sp.select({**options, sp.ENABLED_KEY: True}, {}, {}, {}, 9.0, 1e9, None)
    assert (source, reason) == ('legacy', 'gas_type_unconfigured_keep_actual')


def test_the_choice_of_the_user_wins():
    options = options_2131(source_gas_entity=SECOND, source_electric_entities=[PUMP])
    assert sp.profile(options) == sp.SourceProfile(SECOND, frozenset((PUMP,)))


@pytest.mark.parametrize('config', [None, {}, {'device_economics': 'x', 'relative_heat_ratio': []},
                                    {'climate_devices': [None, 3], 'device_economics': {GAS: None}}])
def test_damaged_options_give_an_empty_profile(config):
    assert sp.profile(config) == sp.SourceProfile(None, frozenset())


def _flow():
    from custom_components.heating_control.config_flow import HeatingControlConfigFlow
    flow = HeatingControlConfigFlow()
    flow._selected_climate_entities = [PUMP, HEATER, GAS, SECOND]
    flow._global_settings = options_2131()
    async def next_step():
        return {'type': 'next'}
    flow.async_step_gas_conversion = next_step
    return flow, {sp.ENABLED_KEY: True, 'gas_price_entity': 'sensor.g', 'electricity_price_entity': 'sensor.e'}


@pytest.mark.asyncio
async def test_form_suggests_and_checks_the_devices():
    flow, base = _flow()
    markers = {str(k): k for k in (await flow.async_step_economic_prices())['data_schema'].schema}
    assert markers[sp.GAS_KEY].description == {'suggested_value': GAS}
    assert markers[sp.ELECTRIC_KEY].description == {'suggested_value': [PUMP, HEATER]}
    for wrong in ({sp.GAS_KEY: GAS, sp.ELECTRIC_KEY: []}, {sp.GAS_KEY: GAS, sp.ELECTRIC_KEY: [GAS, PUMP]},
                  {sp.GAS_KEY: 'climate.unmanaged', sp.ELECTRIC_KEY: [PUMP]}):
        assert (await flow.async_step_economic_prices({**base, **wrong}))['errors'] == {
            sp.GAS_KEY: 'invalid_source_devices'}
    done = await flow.async_step_economic_prices({**base, sp.GAS_KEY: GAS, sp.ELECTRIC_KEY: [PUMP]})
    assert done == {'type': 'next'} and flow._global_settings[sp.ELECTRIC_KEY] == [PUMP]


def test_no_installation_is_written_into_the_code():
    """Only the old option names may stay, in the module that migrates them."""
    import re
    root = Path(sp.__file__).parent
    for path in root.rglob('*'):
        if path.suffix not in ('.py', '.js', '.json', '.yaml'):
            continue
        text = path.read_text()
        if path.name == 'source_profile.py':
            for name in (*sp.LEGACY_KEYS.values(), sp.LEGACY_STORE):
                text = text.replace(f"'{name}'", '')
        assert not re.search(r'house.?1\d', text, re.I), path.name
        allowed = {'climate.a', 'climate.living_room', 'climate.bedroom_ac', 'climate.set'}
        found = set(re.findall(r'climate\.[a-z0-9]+_[a-z0-9_]+', text))
        assert not {f for f in found if not re.match(r'climate\.(set|turn)_', f)} - allowed, (path.name, found)
