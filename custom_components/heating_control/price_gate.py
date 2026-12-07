"""Gas-default price gate: suppress electric heat unless clearly cheaper than gas.

Pure decision logic with no actuation interface. The gate only ever suppresses
electric (heat-pump / resistance) devices; it never turns the gas source off and
never forces gas on. Gas wins ties, near-ties, and overlapping uncertainty bands
("electricity only when clearly cheaper, otherwise gas").

The gate is INERT unless the user has commissioned it with proven same-room gas
coverage ("price_gate_coverage": electric entity -> gas entity that provably
serves the same room). Without that explicit, user-proven evidence the gate never
suppresses anything: a room heated only by a heat pump must never be left cold on
an unproven assumption about gas coverage. Suppression additionally requires the
declared gas fallback to be available and priced, so electric comfort is only ever
traded for a working gas alternative.

Fuel typing comes from the existing "device_economics" mapping ("heat_source"
per entity). Per-device configured COP is used for heat pumps (never the shared
assumed curve); gas is compared on its lower cost bound with a margin, and
negative electricity prices are treated conservatively.
"""

from __future__ import annotations

from dataclasses import replace
from math import isfinite

from .device_economics import device_costs

CONF_SOURCE_SELECTION_PRICE_GATE = "source_selection_price_gate"
CONF_PRICE_GATE_COVERAGE = "price_gate_coverage"

# Heat-pump COP is a user estimate; treat it pessimistically so a near-tie or
# overlapping band resolves to gas (the safe default).
COP_RELATIVE_UNCERTAINTY = 0.25
# Gas is the heating tie/uncertainty preference: electric must be clearly below
# the gas LOW bound by a margin (same engineering defaults as the whole-house
# arbiter, not user-specified numbers).
GAS_RELATIVE_MARGIN = 0.10
GAS_ABSOLUTE_MARGIN = 0.005

UNAVAILABLE_STATES = ("unavailable", "unknown")


def _finite(value):
    """True for a finite number that is not a bool."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and isfinite(value)
    )


def _conservative_electric_cost(price, cop, uncertainty):
    """Highest plausible electric heat cost; negative prices keep their sign.

    ``cop`` is lowered by the uncertainty to raise a positive cost; for a
    negative electricity price the "highest" cost is the one nearest zero
    (larger divisor), exactly like the whole-house arbiter.
    """
    if not (_finite(price) and _finite(cop) and cop > 0):
        return None
    if not _finite(uncertainty) or not 0 <= uncertainty < 1:
        return None
    return max(
        price / (cop * (1 - uncertainty)),
        price / (cop * (1 + uncertainty)),
    )


def _gas_low_bound(cost):
    """Lower bound of the gas delivered-heat cost, else the point estimate."""
    interval = cost.get("heat_cost_price_interval")
    if isinstance(interval, (list, tuple)) and len(interval) >= 2:
        low = interval[0]
        if _finite(low) and low > 0:
            return float(low)
    value = cost.get("heat_cost_eur_per_kwh")
    return float(value) if _finite(value) and value > 0 else None


def _clearly_cheaper(electric_high, gas_low):
    """True when ``electric_high`` is clearly below ``gas_low`` by a margin."""
    if electric_high is None:
        return False
    margin = max(abs(gas_low) * GAS_RELATIVE_MARGIN, GAS_ABSOLUTE_MARGIN)
    return electric_high < gas_low - margin


def _gas_fallback_available(fallback, economics, states):
    """True when ``fallback`` is a configured gas source whose entity is available."""
    if (economics.get(fallback) or {}).get("heat_source") != "gas":
        return False
    state = states.get(fallback)
    if state is None or getattr(state, "state", None) in UNAVAILABLE_STATES:
        return False
    return True


def apply_price_gate(config, states, device_decisions):
    """Return device decisions with expensive electric suppressed.

    ``device_decisions`` is the coordinator's ``{entity: DeviceDecision}`` map.
    Only ``should_be_active`` electric devices are candidates, and only when the
    gate has been commissioned with proven same-room gas coverage for them AND
    that gas fallback is available and priced.
    """
    if not config.get(CONF_SOURCE_SELECTION_PRICE_GATE, False):
        return device_decisions

    economics = config.get("device_economics") or {}
    if not isinstance(economics, dict) or not economics:
        # No fuel typing -> the controller cannot distinguish gas from electric.
        return device_decisions

    coverage = config.get(CONF_PRICE_GATE_COVERAGE) or {}
    if not isinstance(coverage, dict) or not coverage:
        # Uncommissioned: no proven same-room gas coverage declared. Never
        # suppress on a guess — a heat-pump-only room must not go cold.
        return device_decisions

    costs = device_costs(config, states)

    result = dict(device_decisions)
    for entity, decision in device_decisions.items():
        source = (economics.get(entity) or {}).get("heat_source")
        if source not in ("heat_pump", "electric_resistance"):
            continue
        if not decision.should_be_active:
            continue

        fallback = coverage.get(entity)
        if not isinstance(fallback, str):
            # No proven gas coverage for this room -> never suppress.
            continue
        fallback_decision = device_decisions.get(fallback)
        fallback_state = states.get(fallback)
        if (fallback_decision is None or not fallback_decision.should_be_active
                or fallback_decision.hvac_mode != "heat"
                or fallback_state is None or fallback_state.state not in ("heat", "auto")):
            # Available alone is not heating: never suppress into an inactive fallback.
            continue
        if not _gas_fallback_available(fallback, economics, states):
            # Declared gas fallback is not a gas source or is unavailable.
            continue
        fb_cost = costs.get(fallback) or {}
        if fb_cost.get("status") != "estimate":
            continue
        gas_low = _gas_low_bound(fb_cost)
        if gas_low is None:
            continue

        c = costs.get(entity) or {}
        if c.get("status") != "estimate":
            # Unpriced/stale electric: don't suppress on a guess.
            continue

        price = c.get("price")
        if not _finite(price):
            continue

        if source == "heat_pump":
            # Per-device configured COP, never the shared assumed curve.
            cop = c.get("cop")
            if not _finite(cop) or cop <= 0:
                cop = (economics.get(entity) or {}).get("cop")
            electric_high = _conservative_electric_cost(
                price, cop, COP_RELATIVE_UNCERTAINTY
            )
            if electric_high is None:
                continue
        else:  # electric_resistance
            electric_high = c.get("heat_cost_eur_per_kwh")
            if not _finite(electric_high):
                continue

        if _clearly_cheaper(electric_high, gas_low):
            # Even at a pessimistic COP the electric source is clearly cheaper.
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
