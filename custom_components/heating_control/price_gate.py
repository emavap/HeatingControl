"""Gas-default price gate: suppress electric heat unless clearly cheaper than gas.

Pure decision logic with no actuation interface. The gate only ever suppresses
electric (heat-pump / resistance) devices; it never turns the gas source off and
never forces gas on. Gas wins ties, near-ties, and overlapping uncertainty bands
("electricity only when clearly cheaper, otherwise gas").

Fuel typing comes from the existing ``device_economics`` mapping
(``heat_source`` per entity). If that mapping is absent, empty, or a required
price is unavailable, the gate is inert and legacy decisions pass through
unchanged (fail-safe: never suppress without a priced gas alternative).
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Dict, Optional

from .device_economics import device_costs
from .outlook import DEFAULT_COP_CURVE, interpolate_cop

CONF_SOURCE_SELECTION_PRICE_GATE = "source_selection_price_gate"

# Heat-pump COP is an unverified assumed curve; treat it pessimistically so a
# near-tie or overlapping band resolves to gas (the safe default).
COP_RELATIVE_UNCERTAINTY = 0.25


def _gas_delivered_cost(costs: Dict[str, Any], economics: Dict[str, Any]) -> Optional[float]:
    """Delivered heat cost (EUR/kWh) of the first priced gas source, or None."""
    for entity, c in costs.items():
        if (economics.get(entity) or {}).get("heat_source") == "gas" and c.get("status") == "estimate":
            value = c.get("heat_cost_eur_per_kwh")
            if isinstance(value, (int, float)):
                return float(value)
    return None


def _clearly_cheaper(cost: Any, gas_cost: float) -> bool:
    """True when ``cost`` is a finite number strictly below gas cost."""
    return isinstance(cost, (int, float)) and float(cost) < gas_cost


def apply_price_gate(
    config: Dict[str, Any],
    states: Any,
    device_decisions: Dict[str, Any],
    outdoor_temp: Optional[float] = None,
) -> Dict[str, Any]:
    """Return device decisions with expensive electric suppressed.

    ``device_decisions`` is the coordinator's ``{entity: DeviceDecision}`` map.
    Only ``should_be_active`` electric devices are candidates for suppression.
    """
    if not config.get(CONF_SOURCE_SELECTION_PRICE_GATE, False):
        return device_decisions

    economics = config.get("device_economics") or {}
    if not isinstance(economics, dict) or not economics:
        # No fuel typing -> the controller cannot distinguish gas from electric.
        return device_decisions

    costs = device_costs(config, states)
    gas_cost = _gas_delivered_cost(costs, economics)
    if gas_cost is None:
        # No priced gas alternative -> never suppress electric.
        return device_decisions

    result = dict(device_decisions)
    for entity, decision in device_decisions.items():
        source = (economics.get(entity) or {}).get("heat_source")
        if source not in ("heat_pump", "electric_resistance"):
            continue
        if not decision.should_be_active:
            continue

        c = costs.get(entity) or {}
        if c.get("status") != "estimate":
            # Unpriced/stale electric: don't suppress on a guess.
            continue

        price = c.get("price")
        if not isinstance(price, (int, float)):
            continue

        if source == "heat_pump":
            cop = None
            if outdoor_temp is not None:
                try:
                    cop = interpolate_cop(outdoor_temp, DEFAULT_COP_CURVE)
                except (ValueError, TypeError):
                    cop = None
            if cop is None:
                cop = c.get("cop") or (economics.get(entity) or {}).get("cop")
            if not isinstance(cop, (int, float)) or cop <= 0:
                continue
            electric_cost = float(price) / float(cop)
            pessimistic = electric_cost / (1.0 - COP_RELATIVE_UNCERTAINTY)
        else:  # electric_resistance
            electric_cost = c.get("heat_cost_eur_per_kwh")
            if not isinstance(electric_cost, (int, float)):
                continue
            pessimistic = float(electric_cost)

        if _clearly_cheaper(pessimistic, gas_cost):
            # Even at a pessimistic COP the electric source is cheaper: allow it.
            continue

        result[entity] = replace(
            decision,
            should_be_active=False,
            active_schedules=tuple(),
            hvac_mode="off",
            target_temp=None,
            target_fan=None,
        )

    return result
