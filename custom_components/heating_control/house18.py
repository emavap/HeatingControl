"""House18 economic schedule policy; NOT a complete electric coverage claim.

Gas selection reuses very_cold schedules. Electric selection reuses actual-weather
schedules, including existing gas frost behavior, as explicitly commissioned.
"""
from datetime import datetime, timezone
from math import isfinite
from .device_economics import device_costs
from .safety_policy import outdoor_max_age_seconds, safety_limits
from .price_gate import _gas_low_bound, _conservative_electric_cost, _clearly_cheaper

GAS = 'climate.thermostat_hc1'
ROOMS = {
    'living': 'climate.aircokitchen_aircokitchen',
    'master': 'climate.aircobedroom_8ac419_aircobedroom',
    'office': 'climate.aircobedroom2_aircobedroom2',
    'bathroom': 'climate.black_heater',
}
MEMBERS = frozenset((GAS, *ROOMS.values()))
COVERAGE = {entity: GAS for entity in ROOMS.values()}  # partial, never complete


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
    def safe_gas(reason):
        # Called only after gas availability/type/management gates. Staleness
        # must never strand a prior electric selection at whole-house frost.
        return 'gas', reason, {'source': 'gas',
                              'since': st['since'] if current == 'gas' else now}
    disabled = set(config.get('disabled_devices', []))
    gas_demand = cold.get(GAS)
    gas_ok = (GAS not in disabled and gas_demand is not None
              and gas_demand.hvac_mode is not None and available(states, GAS))
    # Never substitute for cooling, including mixed heating/cooling schedules.
    if any(d.hvac_mode in ('cool', 'heat_cool', 'auto')
           for table in (actual, cold) for e, d in table.items() if e in MEMBERS):
        return 'legacy', 'cooling_legacy', {}
    economics = config.get('device_economics')
    gas_mapping = economics.get(GAS) if isinstance(economics, dict) else None
    if not isinstance(gas_mapping, dict) or gas_mapping.get('heat_source') != 'gas':
        return 'legacy', 'gas_type_unconfigured_keep_actual', {}
    if not gas_ok:
        return 'legacy', 'gas_unavailable_or_disabled_keep_actual', {}
    if finite(outdoor_temp) and outdoor_temp < limits['cold_gas_guard_c']:
        return 'gas', 'very_cold_gas_guard', {'source': 'gas', 'since': st.get('since', now) if current == 'gas' else now}
    candidates = [e for e, d in actual.items() if e in ROOMS.values()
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
        g = costs.get(GAS, {})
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
    dwell = duration('house18_min_dwell_seconds', 1800, 60, 86400)
    confirmation = duration('house18_confirm_savings_seconds', 300, 0, 7200)
    if st.get('pending') != desired:
        st.update(pending=desired, pending_since=now)
    if now - st['since'] < dwell:
        return current, 'hold_dwell:' + reason, st
    if now - st['pending_since'] < confirmation:
        return current, 'hold_savings_confirmation:' + reason, st
    return desired, reason, {'source': desired, 'since': now}
