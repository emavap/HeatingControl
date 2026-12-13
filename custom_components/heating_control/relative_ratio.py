"""Active relative effective heat-price ratio policy (dimensionless heuristic).

The dispatcher compares the delivered-heat price of the electric alternative to
that of the commissioned gas source:

    ratio = (electric_tariff / conservative_COP) / (gas_tariff / conservative_efficiency)

Conservatism favours gas: the electric COP is *lowered* and the gas efficiency is
*raised* (capped at one, HHV basis). Electric resistance is treated with COP = 1
(never as a heat pump). The allowed ratio is a user-tunable table keyed by the
number of eligible requested zones (1 / 2 / 3-or-more zones), nonincreasing and
positive. Electric is selected only when the binding (least favourable) eligible
ratio is strictly below the allowed ratio; ties and near-ties keep gas.

This is a user-tuned heuristic, NOT a measured physical optimization: it needs no
heat-loss (W/K), frost, rebound or evidence commissioning. It never fabricates
EUR/hour or savings numbers.
"""
from copy import deepcopy
from math import isfinite
import re

# 1 / 2 / 3+ zones. This is a user-tuned ECONOMIC PREMIUM tradeoff, not a
# physical-conservatism claim: electric may run while its delivered-heat price
# stays below ``allowed`` times the gas delivered-heat price. The premium is
# deliberately allowed to fall as the zone count grows (fewer zones tolerate a
# larger electric premium), and it must stay nonincreasing and positive; users
# may only submit values that keep the table nonincreasing and positive.
DEFAULT_ALLOWED_RATIOS = [1.5, 1.25, 1.0]
DEFAULT_COP_UNCERTAINTY = 0.25
DEFAULT_GAS_EFFICIENCY_UNCERTAINTY = 0.10

HEURISTIC_LABEL = (
    "user-tuned relative heat-ratio heuristic, not measured physical optimization"
)


def number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and isfinite(v)


def validate(raw):
    """Strict schema validation; no physical commissioning fields exist here."""
    if not isinstance(raw, dict):
        raise ValueError("relative_ratio_must_be_object")
    allowed = {
        "mode",
        "zone_groups",
        "allowed_ratios",
        "cop_uncertainty",
        "gas_efficiency_uncertainty",
    }
    if set(raw) - allowed:
        raise ValueError("unknown_model_field")
    r = deepcopy(raw)
    if r.get("mode", "off") not in ("off", "active"):
        raise ValueError("invalid_mode")
    zones = r.get("zone_groups", {})
    if not isinstance(zones, dict):
        raise ValueError("invalid_zone_groups")
    r["zone_groups"] = zones
    for entity, zone_id in zones.items():
        if not isinstance(entity, str) or not re.fullmatch(r"climate\.[a-z0-9_]+", entity):
            raise ValueError("invalid_zone_member")
        if not isinstance(zone_id, str) or not zone_id.strip():
            raise ValueError("invalid_zone_id")
    ratios = r.get("allowed_ratios", DEFAULT_ALLOWED_RATIOS)
    if (
        not isinstance(ratios, list)
        or len(ratios) != 3
        or any(not number(x) or x <= 0 for x in ratios)
        or not (ratios[0] >= ratios[1] >= ratios[2])
    ):
        raise ValueError("invalid_allowed_ratios")
    r["allowed_ratios"] = list(ratios)
    for key, default, low, high in [
        ("cop_uncertainty", DEFAULT_COP_UNCERTAINTY, 0.0, 0.75),
        ("gas_efficiency_uncertainty", DEFAULT_GAS_EFFICIENCY_UNCERTAINTY, 0.0, 0.50),
    ]:
        v = r.setdefault(key, default)
        if not number(v) or not low <= v <= high:
            raise ValueError("invalid_" + key)
    return r


def conservative_cop(cop, uncertainty):
    """Conservative (lowered) electric COP; never changes resistance (COP 1)."""
    return cop * (1 - uncertainty)


def conservative_efficiency(efficiency, uncertainty):
    """Conservative (raised) gas delivered efficiency, capped at one (HHV basis)."""
    return min(1.0, efficiency * (1 + uncertainty))


def _eligible_request(entity, requested, schedule_decisions, disabled=()):
    """Return (eligible, exclusion_reason) for one pre-source heat request.

    An entity is eligible only when it has an active ``heat`` request, is not
    disabled, and is not an away request (a heat request whose winning schedule
    requires presence that is not satisfied). Current HVAC modes and
    post-dispatch decisions never participate.
    """
    if entity in set(disabled):
        return False, "disabled"
    d = requested.get(entity)
    if d is None:
        return False, "no_schedule_request"
    should = d.get("should_be_active") if isinstance(d, dict) else getattr(d, "should_be_active", None)
    mode = d.get("hvac_mode") if isinstance(d, dict) else getattr(d, "hvac_mode", None)
    if not should or mode != "heat":
        return False, "not_heating_request"
    sids = d.get("active_schedules") if isinstance(d, dict) else getattr(d, "active_schedules", ())
    for sid in (sids or ()):
        sd = schedule_decisions.get(sid) if isinstance(schedule_decisions, dict) else None
        if sd is None:
            continue
        presence_ok = sd.get("presence_ok") if isinstance(sd, dict) else getattr(sd, "presence_ok", True)
        if presence_ok is False:
            return False, "away_request"
    return True, None


def count_eligible_zones(zone_groups, requested, schedule_decisions, disabled=()):
    """Count distinct zone IDs with eligible pre-source schedule/presence requests.

    Only *requests* are counted: disabled devices, off/cooling/auto modes, and
    away requests (a heat request whose winning schedule requires presence that is
    not satisfied) are excluded. Current HVAC modes and post-dispatch decisions
    never participate.
    """
    eligible = {}
    exclusions = {}
    for entity, zone_id in zone_groups.items():
        ok, reason = _eligible_request(entity, requested, schedule_decisions, disabled)
        if ok:
            eligible[entity] = zone_id
        else:
            exclusions[entity] = reason
    return sorted(set(eligible.values())), sorted(eligible), exclusions


def evaluate(model, costs, requested, schedule_decisions, *, gas_entity,
             disabled=(), electric_scope=None):
    """Pure decision; returns a dict for dispatch and the compact card.

    ``requested`` and ``schedule_decisions`` may be dicts (as_dict shapes) or
    dataclass objects. ``costs`` is the device_costs output. No service calls.
    """
    result = {
        "mode": "active",
        "selected_source": "gas",
        "reason": "relative_ratio_missing_inputs",
        "missing": [],
        "counted_zones": None,
        "allowed_ratio": None,
        "current_ratio": None,
        "gas_heat_eur_kwh": None,
        "electric_heat_eur_kwh": None,
        "electricity_tariff_threshold_eur_kwh": None,
        "cop": None,
        "resistance_only": None,
        "estimated": True,
        "measured_physical": False,
        "heuristic": True,
        "label": HEURISTIC_LABEL,
        "electric_entities": [],
        "zone_details": {},
        "exclusions": {},
    }
    try:
        c = validate(model)
    except (ValueError, TypeError):
        result["reason"] = "relative_ratio_invalid_configuration"
        return result
    result["mode"] = c.get("mode", "off")
    if result["mode"] != "active":
        result.update(selected_source=None, reason="relative_ratio_off")
        return result
    zones = c.get("zone_groups", {})
    result["allowed_ratios"] = list(c["allowed_ratios"])
    result["zone_groups"] = dict(zones)
    if electric_scope is not None:
        scope = set(electric_scope)
        if gas_entity is None or gas_entity in zones or set(zones) - scope:
            result["reason"] = "relative_ratio_scope_invalid"
            return result
        # No omitted unpriced resistance: an eligible non-away active electric
        # heat request inside the authorized scope that is absent from
        # zone_groups would still be dispatched by the House18 adapter while its
        # economics were silently ignored. Fail safe instead.
        unmapped = sorted(
            entity for entity in scope
            if entity not in zones
            and _eligible_request(entity, requested, schedule_decisions, disabled)[0]
        )
        if unmapped:
            result["missing"].append("unmapped_electric_request:" + ",".join(unmapped))
            result["reason"] = "relative_ratio_scope_invalid"
            return result
    counted, eligible, exclusions = count_eligible_zones(
        zones, requested, schedule_decisions, disabled
    )
    result["zone_details"] = {z: [e for e in eligible if zones[e] == z] for z in counted}
    result["exclusions"] = exclusions
    result["electric_entities"] = eligible
    result["counted_zones"] = len(counted)
    if not eligible:
        # Zero eligible demand is safe: nothing electric to substitute for gas.
        result["reason"] = "no_eligible_zone_request"
        result["selected_source"] = "gas"
        return result
    g = costs.get(gas_entity, {}) if isinstance(costs, dict) else {}
    if g.get("status") != "estimate" or g.get("heat_source") != "gas":
        result["missing"].append("gas_cost_estimate")
        return result
    gas_tariff = g.get("price")
    gas_eff = g.get("efficiency")
    # A zero/negative gas tariff would make ``ratio = electric / gas`` divide by
    # zero or invert sign; reject before any direct evaluation.
    if (not number(gas_tariff) or gas_tariff <= 0
            or not number(gas_eff) or not 0 < gas_eff <= 1):
        result["missing"].append("gas_price_efficiency")
        return result
    gas_eff_conservative = conservative_efficiency(
        gas_eff, c["gas_efficiency_uncertainty"]
    )
    gas_heat = gas_tariff / gas_eff_conservative
    # Conservative tariff interval: use the gas price LOWER bound so the ratio is
    # never understated (a lower gas heat price raises the ratio, favouring gas).
    gas_interval = g.get("heat_cost_price_interval")
    if (isinstance(gas_interval, (list, tuple)) and len(gas_interval) >= 2
            and number(gas_interval[0]) and gas_interval[0] > 0):
        # heat_cost_price_interval is delivered-heat EUR/kWh on the NOMINAL
        # efficiency; rescale to the conservative (raised) efficiency basis.
        gas_heat_lower = gas_interval[0] * gas_eff / gas_eff_conservative
        gas_heat = min(gas_heat, gas_heat_lower)
    result["gas_heat_eur_kwh"] = gas_heat
    scope = g.get("price_scope")
    ratios = {}
    heats = {}
    worst = None
    for entity in eligible:
        ec = costs.get(entity, {})
        if ec.get("status") != "estimate":
            result["missing"].append("electric_cost_estimate:" + entity)
            return result
        if ec.get("price_scope") != scope:
            result["missing"].append("non_comparable_scope:" + entity)
            return result
        tariff = ec.get("price")
        if not number(tariff):
            result["missing"].append("electric_tariff:" + entity)
            return result
        source = ec.get("heat_source")
        if source == "heat_pump":
            cop = ec.get("cop")
            if not number(cop) or cop <= 0:
                result["missing"].append("cop:" + entity)
                return result
            effective_cop = conservative_cop(cop, c["cop_uncertainty"])
        elif source == "electric_resistance":
            cop = 1.0
            effective_cop = 1.0
        else:
            result["missing"].append("electric_source_type:" + entity)
            return result
        heat = tariff / effective_cop
        # Conservative tariff interval: use the electric price UPPER bound so the
        # ratio is never understated (a higher electric heat price raises the
        # ratio, favouring gas).
        ec_interval = ec.get("heat_cost_price_interval")
        if (isinstance(ec_interval, (list, tuple)) and len(ec_interval) >= 2
                and number(ec_interval[1]) and ec_interval[1] > 0):
            if source == "heat_pump":
                # interval[1] is delivered heat on the NOMINAL COP; re-derive the
                # upper bound on the conservative (lowered) COP basis.
                heat_upper = ec_interval[1] / (1 - c["cop_uncertainty"])
            else:
                heat_upper = ec_interval[1]  # resistance COP is exactly 1
            heat = max(heat, heat_upper)
        ratio = heat / gas_heat
        ratios[entity] = ratio
        heats[entity] = heat
        if worst is None or ratio > ratios[worst]:
            worst = entity
    result["current_ratio"] = ratios[worst]
    result["electric_heat_eur_kwh"] = heats[worst]
    binding = costs[worst]
    if binding.get("heat_source") == "heat_pump":
        result["cop"] = binding.get("cop")
        result["resistance_only"] = False
        effective_cop = conservative_cop(binding["cop"], c["cop_uncertainty"])
    else:
        result["cop"] = 1.0
        result["resistance_only"] = True
        effective_cop = 1.0
    allowed = c["allowed_ratios"][min(len(counted), 3) - 1]
    result["allowed_ratio"] = allowed
    # Electricity tariff at which the ratio equals the allowed ratio.
    result["electricity_tariff_threshold_eur_kwh"] = allowed * effective_cop * gas_heat
    result["selected_source"] = "electric" if ratios[worst] < allowed else "gas"
    result["reason"] = (
        "relative_electric_clearly_cheaper"
        if result["selected_source"] == "electric"
        else "relative_gas_near_tie_or_cheaper"
    )
    return result
