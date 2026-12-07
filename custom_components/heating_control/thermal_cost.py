"""Pure observe-only thermal economics; no Home Assistant or actuation interface."""
from dataclasses import dataclass
from math import isfinite

@dataclass(frozen=True)
class Price:
    value: float
    age_seconds: float
    unit: str = 'EUR/kWh'
    vat_included: bool = True
    scope: str = 'variable_all_in'
    fixed: bool = False

def cop_at(temperature, curve):
    """Interpolate configured assumed points, without extrapolation or SCOP."""
    points = tuple((float(t), float(c)) for t, c in curve)
    if len(points) < 2 or any(not isfinite(v) for p in points for v in p):
        raise ValueError('invalid COP curve')
    if any(c <= 0 for _, c in points) or any(a[0] >= b[0] for a, b in zip(points, points[1:])):
        raise ValueError('invalid COP curve')
    if not isfinite(temperature) or not points[0][0] <= temperature <= points[-1][0]:
        raise ValueError('temperature outside curve')
    for (a, x), (b, y) in zip(points, points[1:]):
        if a <= temperature <= b:
            return x + (y - x) * (temperature - a) / (b - a)
    raise ValueError('invalid temperature')

def evaluate(gas, electricity, temperature, temperature_age, *, mode='disabled',
             eta_hhv=0.90, curve=(), cop_source='assumed_midea_blanc2',
             qlima_proxy_source=None, uncertainty=0.25, comfort_demand=False,
             gas_eligible=True, airco_eligible=True, manual_override=False,
             current_source=None, dwell_seconds=0, min_dwell_seconds=900,
             hysteresis=0.10, max_age=7200, fixed_max_age=2678400):
    """Diagnostics only. Comfort and eligibility are separate caller inputs.

    Efficiency is delivered heat / billed HHV gas energy. Prices include VAT.
    Fixed prices have an explicit longer freshness limit. No output is a command.
    """
    result = {'mode': mode, 'actuation_allowed': False, 'recommendation': None}
    if mode == 'disabled':
        return result
    try:
        if mode != 'observe':
            raise ValueError('only disabled/observe supported')
        if not (0 < eta_hhv <= 1 and 0 <= uncertainty < 1 and 0 <= hysteresis < 1):
            raise ValueError('invalid efficiency/uncertainty/hysteresis')
        if any(not isfinite(v) or v < 0 for v in (max_age, fixed_max_age, min_dwell_seconds, dwell_seconds)):
            raise ValueError('invalid age policy')
        for name, price in (('gas', gas), ('electricity', electricity)):
            if price.unit not in ('EUR/kWh', '€/kWh') or price.vat_included is not True:
                raise ValueError(name + ': require EUR/kWh including VAT')
            if not isfinite(price.value) or (name == 'gas' and price.value <= 0):
                raise ValueError(name + ': invalid price')
            limit = fixed_max_age if price.fixed else max_age
            if not isfinite(price.age_seconds) or not 0 <= price.age_seconds <= limit:
                raise ValueError(name + ': stale/invalid age')
        if gas.scope not in ('energy_only', 'variable_all_in') or electricity.scope != 'variable_all_in':
            raise ValueError('unknown cost scope')
        if not isfinite(temperature_age) or not 0 <= temperature_age <= max_age:
            raise ValueError('stale outdoor temperature')
        if cop_source != 'assumed_midea_blanc2':
            raise ValueError('unsupported COP provenance')
        if qlima_proxy_source not in (None, cop_source):
            raise ValueError('Qlima proxy must explicitly match Midea source')
        cop = cop_at(temperature, curve)
        gas_cost = gas.value / eta_hhv
        air_cost = electricity.value / cop
        bounds = sorted(electricity.value / (cop * scale) for scale in (1 - uncertainty, 1 + uncertainty))
        result.update(gas_scope=gas.scope, gas_heat_eur_kwh=gas_cost,
                      electricity_heat_eur_kwh=air_cost, break_even_cop=electricity.value / gas_cost,
                      estimated_cop=cop, cop_source=cop_source, cop_verified=False,
                      qlima_proxy_source=qlima_proxy_source, cop_relative_uncertainty=uncertainty,
                      electricity_heat_interval=bounds, efficiency_hhv=eta_hhv,
                      scope_warning=('Gas energy-only estimate; excludes grid/levies/annual fee; not like-for-like all-in' if gas.scope == 'energy_only' else None))
        if manual_override:
            result['reason'] = 'manual_override'
        elif not comfort_demand:
            result['reason'] = 'no_comfort_demand'
        elif not gas_eligible and not airco_eligible:
            result['reason'] = 'no_eligible_source'
        else:
            candidate = 'airco' if air_cost < gas_cost else 'gas'
            if not airco_eligible:
                candidate = 'gas'
            elif not gas_eligible:
                candidate = 'airco'
            eligible = {'gas': gas_eligible, 'airco': airco_eligible}
            if current_source in eligible and eligible[current_source] and candidate != current_source:
                current_cost = gas_cost if current_source == 'gas' else air_cost
                next_cost = gas_cost if candidate == 'gas' else air_cost
                if dwell_seconds < min_dwell_seconds or current_cost - next_cost <= abs(current_cost) * hysteresis:
                    candidate = current_source
                    result['reason'] = 'dwell_or_hysteresis_hold'
            result['recommendation'] = candidate
            result.setdefault('reason', 'estimated_cost_subject_to_scope_and_COP_uncertainty')
        result['nominal_cost_candidate'] = 'airco' if air_cost < gas_cost else 'gas'
        result['comparable_cost_scope'] = gas.scope == electricity.scope
        if gas.scope != electricity.scope:
            result.update(recommendation=None, reason='non_comparable_cost_scope')
        elif comfort_demand and not manual_override and gas_eligible != airco_eligible:
            result['reason'] = 'only_eligible_source'
        elif comfort_demand and not manual_override and gas_eligible and airco_eligible and bounds[0] <= gas_cost <= bounds[1]:
            result.update(recommendation=None, reason='COP_uncertainty_indeterminate')
        result['tariff_validity_verified'] = False
        result['status'] = 'estimate'
    except (ValueError, TypeError, OverflowError) as err:
        result.update(status='unavailable', reason=str(err), recommendation=None)
    return result
