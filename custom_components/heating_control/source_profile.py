"""Which heater is the gas source, which are the electric rooms, and which side runs.

The devices are options (``source_gas_entity``, ``source_electric_entities``). When they
are not set, they follow from the heat types that were entered for the devices.
This is NOT a complete electric coverage claim: gas selection reuses the very_cold
schedules, electric selection the actual-weather schedules including the gas frost target.
"""
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite
from .device_economics import device_costs
from .safety_policy import outdoor_max_age_seconds, safety_limits
from .price_gate import _gas_low_bound, _conservative_electric_cost, _clearly_cheaper

ENABLED_KEY = 'source_control_enabled'
GAS_KEY = 'source_gas_entity'
ELECTRIC_KEY = 'source_electric_entities'
MIN_DWELL_KEY = 'source_min_dwell_seconds'
CONFIRM_KEY = 'source_confirm_savings_seconds'
# Names up to 2.13.1. Every change is written under both, so an older release goes on with
# the same settings. The source itself is stored under one name for both.
LEGACY_KEYS = {
    ENABLED_KEY: 'house18_economic_control',
    MIN_DWELL_KEY: 'house18_min_dwell_seconds',
    CONFIRM_KEY: 'house18_confirm_savings_seconds',
}
LEGACY_STORE = 'heating_control_house18_'


@dataclass(frozen=True)
class SourceProfile:
    gas: str | None
    electric: frozenset

    @property
    def members(self) -> frozenset:
        return self.electric | ({self.gas} if self.gas else frozenset())


def _strings(value) -> list:
    return [e for e in value if isinstance(e, str) and e] if isinstance(value, (list, tuple, set)) else []


def derive(config) -> SourceProfile:
    """The profile that follows from the other options; without a guess in doubt."""
    def mapping(key):
        value = config.get(key)
        return value if isinstance(value, Mapping) else {}
    managed = _strings(config.get('climate_devices'))
    kinds = {e: d.get('heat_source') for e, d in mapping('device_economics').items() if isinstance(d, Mapping)}
    model, ratio = mapping('schedule_total_cost'), mapping('relative_heat_ratio')
    followers = set(_strings(config.get('follow_source_devices')))
    gas = next((e for e in (model.get('gas_entity'), config.get('house_gas_entity')) if e in managed), None)
    if gas is None:
        found = [e for e in managed if kinds.get(e) == 'gas' and e not in followers]
        gas = found[0] if len(found) == 1 else None
    zones = ratio.get('zone_groups')
    named = {*_strings(model.get('electric_entities')), *(zones if isinstance(zones, Mapping) else ())}
    electric = {e for e in managed if e != gas and e not in followers
                and (e in named or kinds.get(e) in ('heat_pump', 'electric_resistance'))}
    return SourceProfile(gas, frozenset(electric))


def profile(config) -> SourceProfile:
    config = config if isinstance(config, Mapping) else {}
    gas, electric = config.get(GAS_KEY), config.get(ELECTRIC_KEY)
    if not (isinstance(gas, str) and gas) and electric is None:
        return derive(config)
    if not (isinstance(gas, str) and gas):
        gas = derive(config).gas
    rooms = derive(config).electric if electric is None else _strings(electric)
    return SourceProfile(gas, frozenset(rooms) - {gas})


def with_old_names(config) -> dict:
    """What 2.13.1 reads must be the same as what this release uses."""
    return {**config, **{old: config[new] for new, old in LEGACY_KEYS.items() if new in config}}


def from_old_names(config) -> dict:
    """This release always writes both names. A difference was made by an older release."""
    return {**config, **{new: config[old] for new, old in LEGACY_KEYS.items()
                         if new in config and old in config and config[new] != config[old]}}


def migrate(config) -> dict:
    """Give an installation of up to 2.13.1 the new names; the old ones stay stored."""
    result = dict(config)
    for new, old in LEGACY_KEYS.items():
        if old in result:
            result.setdefault(new, result[old])
    if result.get(ENABLED_KEY) is True and GAS_KEY not in result and ELECTRIC_KEY not in result:
        found = derive(result)
        if found.gas:
            result[GAS_KEY] = found.gas
            result[ELECTRIC_KEY] = [e for e in result.get('climate_devices', []) if e in found.electric]
    return result


def finite(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and isfinite(x)


def validate_state(raw, now):
    raw = raw if isinstance(raw, dict) else {}
    result = {}
    if raw.get('source') in ('gas', 'electric') and finite(raw.get('since')) and 0 <= raw['since'] <= now:
        result.update(source=raw['source'], since=raw['since'])
    if (raw.get('pending') in ('gas', 'electric') and finite(raw.get('pending_since'))
            and 0 <= raw['pending_since'] <= now):
        result.update(pending=raw['pending'], pending_since=raw['pending_since'])
    return result


def available(states, entity):
    s = states.get(entity)
    return s is not None and s.state not in ('unknown', 'unavailable')


def select(config, states, actual, cold, outdoor_temp, now, saved, total_cost=None, relative=None):
    """Return source, reason, persisted selection state. No service calls.

    Defaults: 30min dwell + 5min savings confirmation; hard cold/unavailable
    fallback bypass economic dwell. Invalid policy numbers fail closed to defaults.
    """
    st = validate_state(saved, now)
    raw_limits = config.get('schedule_total_cost')
    active_limits = (raw_limits if isinstance(raw_limits, dict) and
                     raw_limits.get('mode') == 'active' else {})
    limits = safety_limits(active_limits)
    weather_max_age = outdoor_max_age_seconds(config, active_limits)
    current = st.get('source')
    devices = profile(config)
    gas_entity, members = devices.gas, devices.members
    def safe_gas(reason):
        # Called only after gas availability/type/management gates. Staleness
        # must never strand a prior electric selection at whole-house frost.
        return 'gas', reason, {'source': 'gas',
                              'since': st['since'] if current == 'gas' else now}
    disabled = set(config.get('disabled_devices', []))
    gas_demand = cold.get(gas_entity)
    gas_ok = (gas_entity not in disabled and gas_demand is not None
              and gas_demand.hvac_mode is not None and available(states, gas_entity))
    # Never substitute for cooling, including mixed heating/cooling schedules.
    if any(d.hvac_mode in ('cool', 'heat_cool', 'auto')
           for table in (actual, cold) for e, d in table.items() if e in members):
        return 'legacy', 'cooling_legacy', {}
    economics = config.get('device_economics')
    gas_mapping = economics.get(gas_entity) if isinstance(economics, dict) else None
    if not isinstance(gas_mapping, dict) or gas_mapping.get('heat_source') != 'gas':
        return 'legacy', 'gas_type_unconfigured_keep_actual', {}
    if not gas_ok:
        return 'legacy', 'gas_unavailable_or_disabled_keep_actual', {}
    if finite(outdoor_temp) and outdoor_temp < limits['cold_gas_guard_c']:
        return 'gas', 'very_cold_gas_guard', {'source': 'gas', 'since': st.get('since', now) if current == 'gas' else now}
    candidates = [e for e, d in actual.items() if e in devices.electric
                  and e not in disabled and d.should_be_active and d.hvac_mode == 'heat']
    if candidates and not gas_demand.should_be_active:
        return 'legacy', 'gas_schedule_not_heating_keep_actual', {}
    weather = states.get(config.get('outdoor_temp_sensor'))
    stamp = getattr(weather, 'last_reported', None) or getattr(weather, 'last_updated', None)
    try:
        age = now - stamp.timestamp()
    except (AttributeError, TypeError, ValueError, OverflowError):
        age = None
    if (not finite(outdoor_temp) or not available(states, config.get('outdoor_temp_sensor'))
            or age is None or not 0 <= age <= weather_max_age):
        return safe_gas('weather_not_fresh_gas_safety')
    # No independently scheduled electric demand: use gas schedules; no invented room-on.
    if relative is not None and relative.get('mode') == 'active':
        # Active relative heat-ratio policy takes precedence over the physical
        # total-cost model: it needs no W/K commissioning and is the documented
        # primary dispatch heuristic when enabled.
        if relative.get('missing') or relative.get('reason') in (
                'relative_ratio_invalid_configuration', 'relative_ratio_error',
                'relative_ratio_scope_invalid'):
            return safe_gas(relative['reason'])
        if any(not available(states, e) for e in candidates):
            return safe_gas('electric_unavailable_gas_fallback')
        desired, reason = relative['selected_source'], relative['reason']
        if not candidates:
            desired, reason = 'gas', 'no_electric_heat_demand'
    elif total_cost is not None and total_cost.get('mode') == 'active':
        if total_cost.get('missing') or total_cost.get('reason') in (
                'total_cost_invalid_configuration', 'total_cost_error', 'total_cost_scope_invalid'):
            return safe_gas(total_cost['reason'])
        if any(not available(states, e) for e in candidates):
            return safe_gas('electric_unavailable_gas_fallback')
        desired, reason = total_cost['selected_source'], total_cost['reason']
        if not candidates:
            desired, reason = 'gas', 'no_electric_heat_demand'
    elif not candidates:
        desired, reason = 'gas', 'no_electric_heat_demand'
    elif any(not available(states, e) for e in candidates):
        return 'gas', 'electric_unavailable_gas_fallback', {'source': 'gas', 'since': now}
    else:
        costs = device_costs(config, states, datetime.fromtimestamp(now, timezone.utc))
        g = costs.get(gas_entity, {})
        gas_low = _gas_low_bound(g)
        if g.get('status') != 'estimate' or g.get('heat_source') != 'gas' or gas_low is None:
            return safe_gas('gas_price_unavailable_gas_safety')
        cheap = []
        for e in candidates:
            c = costs.get(e, {})
            if c.get('status') != 'estimate' or c.get('price_scope') != g.get('price_scope'):
                return safe_gas('electric_price_or_scope_unavailable_gas_safety')
            source = c.get('heat_source')
            if source == 'heat_pump':
                cop = c.get('cop')
                high = _conservative_electric_cost(c.get('price'), cop, .25)
                interval = c.get('heat_cost_price_interval')
                if interval and high is not None:
                    price_high = interval[1] * cop
                    high = max(high, _conservative_electric_cost(price_high, cop, .25))
            elif source == 'electric_resistance':
                high = c.get('heat_cost_eur_per_kwh')
                interval = c.get('heat_cost_price_interval')
                if interval and high is not None:
                    high = max(high, interval[1])
            else:
                return safe_gas('electric_type_unconfigured_gas_safety')
            if not finite(high):
                return safe_gas('electric_cost_invalid_gas_safety')
            cheap.append(_clearly_cheaper(high, gas_low))
        desired = 'electric' if all(cheap) else 'gas'
        reason = 'electric_clearly_cheaper' if desired == 'electric' else 'gas_near_tie_or_cheaper'
    if current is None:
        return desired, reason, {'source': desired, 'since': now}
    if desired == current:
        return current, reason, {'source': current, 'since': st['since']}
    def duration(key, default, low, high):
        v = config.get(key, default)
        return v if finite(v) and low <= v <= high else default
    dwell = duration(MIN_DWELL_KEY, 1800, 60, 86400)
    confirmation = duration(CONFIRM_KEY, 300, 0, 7200)
    if st.get('pending') != desired:
        st.update(pending=desired, pending_since=now)
    if now - st['since'] < dwell:
        return current, 'hold_dwell:' + reason, st
    if now - st['pending_since'] < confirmation:
        return current, 'hold_savings_confirmation:' + reason, st
    return desired, reason, {'source': desired, 'since': now}
