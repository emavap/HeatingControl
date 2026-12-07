"""Explicit equivalent-zone selection. Pure policy; controller owns interlocking."""
from dataclasses import replace
from math import isfinite

MODES = ('legacy_temperature', 'observe', 'economic')
BANDS = ('very_cold', 'cold', 'mild', 'warm')


def validate_zones(config):
    zones = config.get('economic_zones', {})
    if not isinstance(zones, dict):
        raise ValueError('zones_must_be_mapping')
    seen = set()
    schedules = {s.get('id'): s for s in config.get('schedules', [])}
    for key, zone in zones.items():
        members = zone.get('members', [])
        if len(members) != 2 or len(set(members)) != 2 or seen.intersection(members):
            raise ValueError('zones_require_two_distinct_nonoverlapping_members')
        seen.update(members)
        if not set(members) <= set(config.get('climate_devices', [])):
            raise ValueError('unknown_zone_member')
        if set(members).intersection(config.get('disabled_devices', [])):
            raise ValueError('disabled_zone_member')
        if set(members).intersection(config.get('device_off_temperatures', {})):
            raise ValueError('economic_requires_real_off_not_frost_setpoint')
        devices = config.get('device_economics', {})
        if not isinstance(devices, dict):
            raise ValueError('device_economics_must_be_mapping')
        heat_sources = set()
        for e in members:
            entry = devices.get(e)
            if not isinstance(entry, dict):
                raise ValueError('device_economics_member_must_be_mapping')
            heat_sources.add(entry.get('heat_source'))
        if heat_sources != {'gas', 'heat_pump'}:
            raise ValueError('zone_requires_configured_gas_and_heat_pump')
        if zone.get('exclusive_zone_control') is not True:
            raise ValueError('declare_exclusive_same_zone_not_whole_house')
        if zone.get('comfort_ignores_outdoor_band') is not True:
            raise ValueError('explicit_comfort_band_migration_required')
        if zone.get('comfort_schedule_id') not in schedules:
            raise ValueError('comfort_schedule_missing')
        schedule = schedules[zone['comfort_schedule_id']]
        if not set(schedule.get('device_entities', [])) <= set(members):
            raise ValueError('comfort_schedule_controls_other_zones')
        bands = zone.get('heat_pump_capable_bands', [])
        cops = zone.get('cop_by_band', {})
        if not bands or not set(bands) <= set(BANDS):
            raise ValueError('explicit_capacity_bands_required')
        if any(isinstance(cops.get(b), bool) or not isinstance(cops.get(b), (float, int))
               or not isfinite(cops[b]) or cops[b] <= 0 for b in bands):
            raise ValueError('explicit_band_cop_required')
        for name, default, low, high in (
            ('min_dwell_seconds', 1800, 60, 86400),
            ('confirm_savings_seconds', 300, 0, 7200),
            ('relative_margin', .1, 0, .9),
            ('absolute_margin', .005, 0, 1),
            ('cop_uncertainty', .25, 0, .9),
            ('manual_override_seconds', 7200, 60, 86400),
            ('min_off_seconds', 300, 0, 3600),
        ):
            value = zone.get(name, default)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value) or not low <= value <= high:
                raise ValueError('invalid_zone_policy_' + name)
    return zones


def _members(zone, costs=None):
    members = zone['members']
    if costs:
        gas = next((e for e in members if costs.get(e, {}).get('heat_source') == 'gas'), members[0])
    else:
        gas = members[0]
    return gas, next(e for e in members if e != gas)


def safe_source(zone, band, current, gas):
    """Comfort-preserving source that never needs a price: current if it can
    cover the band, else the gas member (the only unconditionally capable one)."""
    if band == 'very_cold':
        # Hard safety guard: never keep/return electric in the very-cold band.
        return gas
    hp = next(e for e in zone['members'] if e != gas)
    if current == hp and band in zone['heat_pump_capable_bands']:
        return hp
    return gas


def choose(zone, costs, band, current, confirmed_at, now, pending=None, gas=None):
    """Return candidate, reason, pending. Dwell covers on/off for both alternatives.

    Capacity is a safety rule and never needs prices: outside the heat-pump
    capable bands gas is selected (bypassing only economic dwell) even if the heat-pump price,
    or the gas price, is missing.
    """
    members = zone['members']
    if gas is None:
        gas, hp = _members(zone, costs)
    else:
        hp = next(e for e in members if e != gas)
    if band not in BANDS:
        return current, 'outdoor_band_unknown', None
    if band == 'very_cold':
        # Hard safety guard: gas only in the very-cold band, regardless of any
        # user-declared heat-pump capability or generous COP. Mirrors the
        # whole-house arbiter's very_cold gas guard.
        return gas, 'very_cold_gas_guard', None
    if band not in zone['heat_pump_capable_bands']:
        # Capacity is a comfort/safety rule: it bypasses only the ECONOMIC dwell. The coordinator
        # still performs the mandatory off-first interlock and the minimum-off protection.
        if current == gas:
            return gas, 'capacity_gas_current', None
        return gas, ('initial_source' if current is None else 'accepted_capacity_switch'), None
    if any(costs.get(e, {}).get('status') != 'estimate' for e in members):
        return current, 'price_unavailable', None
    if len({costs[e]['price_scope'] for e in members}) != 1:
        return current, 'non_comparable_scope', None
    cop = zone['cop_by_band'][band]
    uncertainty = zone.get('cop_uncertainty', .25)
    values = {gas: costs[gas]['heat_cost_eur_per_kwh'],
              # Conservative HP estimate, including negative price sign correctly.
              hp: max(costs[hp]['price'] / (cop * scale) for scale in (1 - uncertainty, 1 + uncertainty))}
    # Gas is the heating tie/uncertainty preference, independent of incumbent.
    # Margin is required only to select electric, not to return from a tie to gas.
    gas_interval = costs[gas].get('heat_cost_price_interval')
    gas_low = gas_interval[0] if gas_interval else values[gas]
    threshold = max(abs(gas_low) * zone.get('relative_margin', .1), zone.get('absolute_margin', .005))
    winner = hp if values[hp] < gas_low - threshold else gas
    if current is None:
        return winner, 'initial_source', None
    if winner == current:
        return current, 'current_cheapest', None
    margin_ok = winner == gas or values[current] - values[winner] > max(abs(values[current]) * zone.get('relative_margin', .1), zone.get('absolute_margin', .005))
    if not margin_ok:
        return current, 'hold_hysteresis', None
    pending = pending if pending and pending[0] == winner else (winner, now)
    if now - confirmed_at < zone.get('min_dwell_seconds', 1800):
        return current, 'hold_dwell', pending
    if now - pending[1] < zone.get('confirm_savings_seconds', 300):
        return current, 'hold_savings_confirmation', pending
    return winner, 'accepted_cost_switch', pending


def zone_decisions(comfort, members, winner):
    """Never invent setpoint; all off when comfort says off."""
    return {e: replace(comfort, entity_id=e,
                       should_be_active=comfort.should_be_active and e == winner,
                       hvac_mode=comfort.hvac_mode if e == winner else 'off',
                       target_temp=comfort.target_temp if e == winner else None,
                       target_fan=comfort.target_fan if e == winner else None)
            for e in members}
