"""Parametric schedule-conditioned total costs; engineering intervals, not measurements."""
from copy import deepcopy
from math import isfinite
import re
from .safety_policy import LIMITS, safety_limits


def number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and isfinite(v)


def interval(v, low=0, high=100000):
    if (not isinstance(v, list) or len(v) != 2 or
            not all(number(x) and low <= x <= high for x in v) or v[0] > v[1]):
        raise ValueError('invalid_interval')
    return list(v)


def validate(raw):
    """Strict schema; no physical defaults, active mode permits incomplete commissioning."""
    if not isinstance(raw, dict):
        raise ValueError('model_must_be_object')
    allowed = {'mode', 'gas_entity', 'electric_entities', 'heat_loss_w_per_k',
               'gas_frost_thermal_kw', 'rebound_electric_kw', 'rebound_gas_thermal_kw', 'cop_uncertainty',
               'gas_efficiency_uncertainty', 'relative_margin', 'absolute_margin_eur_h', 'evidence_at',
               'max_age_seconds', 'partial_coverage_accepted', 'basis', 'power_sensors'} | set(LIMITS)
    if set(raw) - allowed:
        raise ValueError('unknown_model_field')
    r = deepcopy(raw)
    r.update(safety_limits(r, strict=True))
    if r.get('mode', 'off') not in ('off', 'active'):
        raise ValueError('invalid_mode')
    for key in ('gas_entity',):
        if key in r and (not isinstance(r[key], str) or not re.fullmatch(r'climate\.[a-z0-9_]+', r[key])):
            raise ValueError('invalid_gas_entity')
    rooms = r.get('electric_entities', [])
    if (not isinstance(rooms, list) or len(rooms) != len(set(rooms)) or
            any(not isinstance(e,str) or not re.fullmatch(r'climate\.[a-z0-9_]+', e) for e in rooms) or
            r.get('gas_entity') in rooms):
        raise ValueError('invalid_electric_entities')
    loads = r.get('heat_loss_w_per_k', {})
    if not isinstance(loads, dict) or set(loads) - set(rooms + [r.get('gas_entity')]):
        raise ValueError('invalid_load_entities')
    for e, v in loads.items():
        interval(v, 0.001, 100000)
    for key in ('gas_frost_thermal_kw',):
        if key in r: interval(r[key], 0, 1000)
    for key in ('rebound_electric_kw', 'rebound_gas_thermal_kw'):
        rebounds = r.get(key, {})
        if not isinstance(rebounds, dict) or set(rebounds) - {'gas','electric'}:
            raise ValueError('invalid_rebound')
        for v in rebounds.values(): interval(v, 0, 1000)
    for key, default, low, high in [('cop_uncertainty',.25,0,.75),
            ('gas_efficiency_uncertainty',.10,0,.50), ('relative_margin',.10,0,1), ('absolute_margin_eur_h',.02,0,100),
            ('max_age_seconds',604800,60,2678400)]:
        v = r.setdefault(key,default)
        if not number(v) or not low <= v <= high: raise ValueError('invalid_' + key)
    if 'evidence_at' in r and (not number(r['evidence_at']) or r['evidence_at'] < 0):
        raise ValueError('invalid_evidence_at')
    if 'partial_coverage_accepted' in r and not isinstance(r['partial_coverage_accepted'],bool):
        raise ValueError('invalid_partial_coverage')
    if 'basis' in r and (not isinstance(r['basis'],str) or not r['basis'].strip() or len(r['basis']) > 2000):
        raise ValueError('invalid_basis')
    sensors = r.get('power_sensors', {})
    if (not isinstance(sensors,dict) or set(sensors) - set(rooms) or
            any(not isinstance(s,str) or not re.fullmatch(r'sensor\.[a-z0-9_]+', s) for s in sensors.values())):
        raise ValueError('invalid_power_sensors')
    return r


def multiply(a,b):
    products = [x*y for x in a for y in b]
    return [min(products),max(products)]


def add(a,b):
    return [a[0]+b[0], a[1]+b[1]]


def evaluate(raw, actual, gas_profile, costs, outdoor, now, *, anyone_home):
    """Compare complete alternative profiles. None threshold means unsafe to infer."""
    result = {'mode':'active', 'selected_source':'gas', 'reason':'total_cost_missing_calibration',
              'missing':[], 'gas_total_eur_h':None, 'electric_total_eur_h':None,
              'break_even_electricity_eur_kwh':None, 'estimated':True,
              'measured_load':False, 'anyone_home':anyone_home,
              'partial_electric_coverage':True, 'components':{}, 'profiles':{}}
    try:
        c = validate(raw)
    except (ValueError,TypeError):
        result['reason'] = 'total_cost_invalid_configuration'
        return result
    result['mode'] = c.get('mode','off')
    if result['mode'] != 'active':
        result.update(selected_source=None, reason='total_cost_off')
        return result
    gas = c.get('gas_entity')
    rooms = c.get('electric_entities',[])
    members = set(rooms + ([gas] if gas else []))
    result['assumptions'] = c
    result['profile_metadata'] = {'gas_entity': gas, 'electric_entities': rooms}
    if rooms:
        electric_price=costs.get(rooms[0],{})
        if electric_price.get('status') == 'estimate' and number(electric_price.get('price')):
            result['electricity_price_eur_kwh']=electric_price['price']
    missing = result['missing']
    for k in ('gas_entity','electric_entities','gas_frost_thermal_kw','evidence_at','basis'):
        if not c.get(k) and c.get(k) != [0,0]: missing.append(k)
    if c.get('partial_coverage_accepted') is not True: missing.append('partial_coverage_accepted')
    age = now-c.get('evidence_at',now+1)
    result['evidence_age_seconds'] = age
    if not 0 <= age <= c['max_age_seconds']: missing.append('fresh_engineering_evidence')
    if not number(outdoor): missing.append('outdoor_temperature')
    for key in ('rebound_electric_kw', 'rebound_gas_thermal_kw'):
        if set(c.get(key,{})) != {'gas','electric'}: missing.append(key + '_both_profiles')
    # Any active heat outside the declared scope invalidates a supposedly total comparison.
    for label, table in [('electric',actual),('gas',gas_profile)]:
        result['profiles'][label] = {e:d.as_dict() for e,d in table.items() if e in members}
        if gas not in table: missing.append('gas_schedule_profile_' + label)
        for e,d in table.items():
            if e in members and d.should_be_active and d.hvac_mode == 'heat' and e not in c.get('heat_loss_w_per_k',{}):
                item='heat_loss_w_per_k:' + e
                if item not in missing: missing.append(item)
    if missing: return result
    scope = costs.get(gas,{}).get('price_scope')
    def tariff(e):
        t = costs.get(e,{})
        if t.get('status') != 'estimate' or scope != 'variable_all_in' or t.get('price_scope') != scope:
            raise ValueError('fresh_all_in_tariff:' + e)
        p = t.get('price')
        if not number(p): raise ValueError('tariff:' + e)
        heat_interval = t.get('heat_cost_price_interval')
        divisor = t.get('cop') if t.get('heat_source') == 'heat_pump' else t.get('efficiency',1)
        if heat_interval and number(divisor): return multiply(heat_interval,[divisor,divisor])
        return [p,p]
    def heat_price(e):
        t = costs.get(e,{})
        p = tariff(e)
        source = t.get('heat_source')
        if source == 'heat_pump':
            cop = t.get('cop')
            if not number(cop) or cop <= 0: raise ValueError('cop:' + e)
            return multiply(p,[1/(cop*(1+c['cop_uncertainty'])),1/(cop*(1-c['cop_uncertainty']))])
        if source == 'gas':
            eff = t.get('efficiency')
            if not number(eff) or not 0 < eff <= 1: raise ValueError('efficiency:' + e)
            u = c['gas_efficiency_uncertainty']
            return multiply(p,[1/min(1,eff*(1+u)),1/(eff*(1-u))])
        if source == 'electric_resistance': return p
        raise ValueError('heat_source:' + e)
    def load(e,d):
        if d.hvac_mode is None:
            if e != gas and not d.should_be_active: return [0,0]
            raise ValueError('unmanaged_device:' + e)
        if d.hvac_mode in ('cool','auto','heat_cool'): raise ValueError('cooling_profile')
        if not d.should_be_active or d.hvac_mode != 'heat':
            return c['gas_frost_thermal_kw'] if e == gas else [0,0]
        if not number(d.target_temp): raise ValueError('target:' + e)
        v = c.get('heat_loss_w_per_k',{}).get(e)
        if v is None: raise ValueError('heat_loss_w_per_k:' + e)
        delta = max(0,d.target_temp-outdoor)/1000
        return multiply(v,[delta,delta])
    try:
        if costs.get(gas,{}).get('heat_source') != 'gas': raise ValueError('gas_source_type')
        # Shared electric tariff must come from an explicitly mapped electric device.
        if not rooms: raise ValueError('electric_tariff_device')
        ep = tariff(rooms[0])
        result['electricity_price_eur_kwh'] = costs[rooms[0]]['price']
        totals = {}
        electric_inputs = {}
        for label,table in [('gas',gas_profile),('electric',actual)]:
            total = [0,0]
            inputs = c['rebound_electric_kw'][label][:]
            parts = {}
            for e in sorted(members):
                d = table.get(e)
                if d is None: raise ValueError('schedule_profile:' + e)
                q = load(e,d)
                if q == [0,0]: continue
                if e != gas and costs.get(e,{}).get('heat_source') not in ('heat_pump','electric_resistance'):
                    raise ValueError('electric_source_type:' + e)
                hp = heat_price(e)
                cost = multiply(q,hp)
                total = add(total,cost)
                parts[e] = {'thermal_kw':q,'heat_eur_kwh':hp,'eur_h':cost}
                if e != gas:
                    t=costs[e]
                    if tariff(e) != ep: raise ValueError('electric_tariff_mismatch')
                    divisor = [1,1]
                    if t['heat_source'] == 'heat_pump':
                        cop=t['cop']; u=c['cop_uncertainty']
                        divisor=[1/(cop*(1+u)),1/(cop*(1-u))]
                    inputs=add(inputs,multiply(q,divisor))
            gas_recovery = multiply(c['rebound_gas_thermal_kw'][label],heat_price(gas))
            total=add(total,gas_recovery)
            parts['gas_recovery']={'thermal_kw':c['rebound_gas_thermal_kw'][label], 'eur_h':gas_recovery}
            total=add(total,multiply(c['rebound_electric_kw'][label],ep))
            totals[label]=total; electric_inputs[label]=inputs
            result['components'][label]=parts
        result['gas_total_eur_h']=totals['gas']
        result['electric_total_eur_h']=totals['electric']
        margin=max(c['absolute_margin_eur_h'],abs(totals['gas'][0])*c['relative_margin'])
        result['savings_required_eur_h']=margin
        result['savings_eur_h']=[totals['gas'][0]-totals['electric'][1], totals['gas'][1]-totals['electric'][0]]
        result['savings_percent']=(100*result['savings_eur_h'][0]/totals['gas'][0]
                                   if totals['gas'][0] > 0 else None)
        result['confidence']='engineering_bounds_not_measured'

        result['selected_source']='electric' if totals['electric'][1] < totals['gas'][0]-margin else 'gas'
        result['reason']='total_electric_clearly_cheaper' if result['selected_source']=='electric' else 'total_gas_uncertainty_or_near_tie'
        # Positive-tariff affine comparison includes electric resistance/recovery
        # in BOTH alternatives. Bounds move by a common tariff shift; no silent
        # auxiliary omission or single-room approximation.
        pnow = result['electricity_price_eur_kwh']
        if ep[0] >= 0:
            def gas_base(label, bound):
                parts=result['components'][label]
                return (parts.get(gas,{}).get('eur_h',[0,0])[bound]
                        + parts['gas_recovery']['eur_h'][bound])
            eg=electric_inputs['gas'][0]
            ee=electric_inputs['electric'][1]
            bg=gas_base('gas',0)+eg*(ep[0]-pnow)
            be=gas_base('electric',1)+ee*(ep[1]-pnow)
            relative=c['relative_margin']
            denom_abs=ee-eg
            denom_rel=ee-(1-relative)*eg
            if denom_abs > 0 and denom_rel > 0:
                result['break_even_electricity_eur_kwh']=min(
                    (bg-be-c['absolute_margin_eur_h'])/denom_abs,
                    ((1-relative)*bg-be)/denom_rel)
                result['threshold_basis']='positive_tariff_common_shift_fixed_uncertainty_width'
            else:
                result['threshold_basis']='no_monotonic_switch_below_threshold'
        else:
            result['threshold_basis']='negative_tariff_piecewise_no_scalar_threshold'
        result['electric_input_kw']=electric_inputs
    except (ValueError,TypeError,KeyError,ZeroDivisionError) as err:
        missing.append(str(err))
        result.update(selected_source='gas', reason='total_cost_missing_calibration',
                      gas_total_eur_h=None, electric_total_eur_h=None,
                      break_even_electricity_eur_kwh=None)
    return result
