"""Schedule-conditioned total-cost shadow model. Never authorizes dispatch.

Schedules identify comfort requests, NOT thermal loads. Without matched loads,
rebound and partial-coverage valuation, even a plausible EUR/hour is misleading.
"""
from .source_profile import finite
from .price_gate import _gas_low_bound, _conservative_electric_cost


def shadow_cost(actual, cold, costs, devices, *, anyone_home, outdoor_temp):
    """Publish the two complete scheduled alternatives and calibration equations.

    Use finalized schedule decisions so disabled devices, precedence, away/night,
    and future schedule edits are handled by the existing engine, not copied times.
    No history-file reads, recorder queries, or extra control/configuration writes.
    """
    def profile(table):
        return {e: d.as_dict() for e, d in sorted(table.items()) if e in devices.members}

    electric = {e: d for e, d in actual.items() if e in devices.electric
                and d.should_be_active and d.hvac_mode == 'heat'}
    gas = costs.get(devices.gas, {})
    scope = gas.get('price_scope')
    gas_low = _gas_low_bound(gas) if gas.get('status') == 'estimate' else None
    components = {}
    for e in sorted(electric):
        c = costs.get(e, {})
        high = None
        if c.get('status') == 'estimate' and scope and c.get('price_scope') == scope:
            if c.get('heat_source') == 'heat_pump':
                cop = c.get('cop')
                high = _conservative_electric_cost(c.get('price'), cop, .25)
                interval = c.get('heat_cost_price_interval')
                if interval and finite(cop) and high is not None:
                    high = max(high, _conservative_electric_cost(interval[1] * cop, cop, .25))
            elif c.get('heat_source') == 'electric_resistance':
                high = c.get('heat_cost_eur_per_kwh')
                interval = c.get('heat_cost_price_interval')
                if interval and high is not None:
                    high = max(high, interval[1])
        components[e] = {
            'heat_source': c.get('heat_source', 'unconfigured'),
            'upper_eur_per_kwh_heat': high if finite(high) else None,
            'thermal_kw_interval': None,
            'total_eur_per_hour_interval': None,
            'schedule_ids': list(electric[e].active_schedules),
        }
    missing = [
        'matched_weather_presence_setpoint_gas_space_heat_kw_interval_excluding_DHW',
        'per_active_device_thermal_kw_intervals_including_bathroom_resistance',
        'whole_cycle_rebound_and_gas_frost_energy_intervals',
        'partial_coverage_comfort_acceptance_for_unheated_rooms',
        'matched_window_sample_count_age_and_out_of_sample_error_bounds',
    ]
    if gas_low is None or any(c['upper_eur_per_kwh_heat'] is None for c in components.values()):
        missing.append('fresh_comparable_all_in_tariffs_and_device_models')
    return {
        'mode': 'shadow_only', 'dispatch_policy': 'existing_profile_policy',
        'profile_metadata': {'gas_entity': devices.gas, 'electric_entities': sorted(devices.electric)},
        'reason': 'schedule_conditioned_load_calibration_missing',
        'anyone_home': anyone_home, 'outdoor_temp': outdoor_temp,
        'gas_schedule_profile': profile(cold), 'electric_schedule_profile': profile(actual),
        'partial_electric_coverage': True, 'schedules_are_measured_load': False,
        'gas_lower_eur_per_kwh_heat': gas_low,
        'electric_components': components,
        'gas_total_eur_per_hour_interval': None,
        'electric_total_eur_per_hour_interval': None,
        'break_even_electricity_eur_per_kwh': None,
        'threshold_status': 'unidentifiable_not_zero',
        'comparison_equation': 'gas_space_heat_kw * gas_heat_price vs sum(room_thermal_kw * room_heat_price) + gas_frost_eur_h + rebound_eur_h',
        'decision_requirement': 'electric_upper_total < gas_lower_total with savings margin; uncertainty/near_tie prefers gas',
        'missing_calibration': missing,
        'history_status': 'not_calibrated_no_causal_counterfactual',
    }
