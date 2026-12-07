"""Whole-house heating arbiter (pure policy, NOT yet wired into the coordinator).

One central decision over *all* scheduled comfort demands instead of independent
gas / airco / bathroom decisions. It never actuates: it returns a Plan that the
controller (owner of interlocks, observation and restore) would apply.

Safety contract (each point is covered by tests/test_house_arbiter.py):
* Fail safe = legacy: with unproven coverage, unknown price/COP/temperature, or an
  ineligible band the plan changes nothing; every scheduled demand is honoured and the
  gas thermostat keeps its legacy demand.
* The gas thermostat is NEVER turned off by this policy. At most it is allowed to drop
  to its configured frost setpoint, and only when every room it serves has a proven,
  eligible, clearly cheaper electric alternative.
* The legacy cold guard stays: in the ``very_cold`` band no electric device may take
  over (gas-backed strategy), exactly like today's schedule bands.
* The bathroom resistance heater is a normal plan member: it is judged with the same
  prices (efficiency 1.0) and coverage rules, not as an independent cost bypass.
* Manual changes are visible and bounded (``manual_until``); they are neither treated as
  the scheduler's winner nor silently overwritten.
* Electric is chosen only if its conservative cost (COP lowered by the uncertainty) is
  below the gas LOW price bound by a margin; a minimum dwell and a confirmed-off step
  precede any change of source.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from math import isfinite
from typing import Any

GAS_BACKED = "gas_backed"
ROOM_ELECTRIC = "room_electric"
BANDS = ("very_cold", "cold", "mild", "warm")
DEFAULT_POLICY = {
    "min_dwell_seconds": 1800,
    "relative_margin": 0.10,
    "absolute_margin": 0.005,
    "manual_override_seconds": 7200,
    # unexplained external change (device/app/timer/push): visible hold, then ONE bounded
    # reconcile series; never an unbounded hold and never a fight loop
    "unexplained_grace_seconds": 900,
    "gas_unexplained_grace_seconds": 60,  # whole-house heat lost: reconcile fast
    "reconcile_retry_seconds": 120,
    "reconcile_max_attempts": 2,
    # gas may only idle when the user declared the room list COMPLETE (every room the
    # whole-house thermostat heats); unlisted rooms would otherwise go unheated
    "coverage_complete": False,
}


@dataclass
class Plan:
    strategy: str = GAS_BACKED
    # entity -> {"action": legacy|allow_electric|forbid_electric|manual_hold|gas_frost,
    #            "reason": str}
    devices: dict[str, dict[str, str]] = field(default_factory=dict)
    rooms: dict[str, str] = field(default_factory=dict)  # room -> gas|electric|legacy
    gas_may_drop_to_frost: bool = False
    # ordered handover steps the controller must confirm before the next one
    steps: list[tuple[str, str]] = field(default_factory=list)
    manual: dict[str, float] = field(default_factory=dict)  # entity -> manual_until
    # entity -> {"action": hold_visible|send_desired|fight_detected, "desired", "reason"}
    reconcile: dict[str, dict[str, Any]] = field(default_factory=dict)
    external: dict[str, dict[str, Any]] = field(default_factory=dict)  # state to persist
    reasons: list[str] = field(default_factory=list)


def _finite(value) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and isfinite(value)
    )


def conservative_electric_cost(price, cop, uncertainty) -> float | None:
    """Highest plausible electric heat cost (COP lowered by its uncertainty).

    Negative prices keep their sign: the 'highest' cost is then the one nearest zero.
    """
    if not (_finite(price) and _finite(cop) and cop > 0):
        return None
    if not _finite(uncertainty) or not 0 <= uncertainty < 1:
        return None
    return max(price / (cop * (1 - uncertainty)), price / (cop * (1 + uncertainty)))


def validated_state(state, now):
    """Discard corrupt nested storage instead of aborting control updates."""
    if not isinstance(state, dict):
        return {}
    result = dict(state)
    manual = state.get('confirmed_manual')
    result['confirmed_manual'] = {e: min(t, now + 7200) for e, t in manual.items()
        if isinstance(e, str) and _finite(t) and t > now} if isinstance(manual, dict) else {}
    external = state.get('external')
    result['external'] = {}
    for e, record in (external.items() if isinstance(external, dict) else ()):
        if not isinstance(record, dict):
            continue
        first, attempts, retry = record.get('first_seen'), record.get('attempts'), record.get('next_try')
        if (_finite(first) and first <= now and isinstance(attempts, int)
                and not isinstance(attempts, bool) and 0 <= attempts <= 2
                and (retry is None or _finite(retry))):
            result['external'][e] = {'first_seen': first, 'attempts': attempts, 'next_try': retry}
    for key in ('last_command', 'off_confirmed'):
        if not isinstance(result.get(key), dict):
            result[key] = {}
    if not _finite(result.get('since')):
        result.pop('since', None)
    if result.get('strategy') not in (GAS_BACKED, ROOM_ELECTRIC):
        result.pop('strategy', None)
    result['last_command'] = {e: v for e, v in result['last_command'].items()
                              if isinstance(e, str) and isinstance(v, str)}
    result['off_confirmed'] = {e: v for e, v in result['off_confirmed'].items()
                               if isinstance(e, str) and isinstance(v, bool)}
    return result


def _clearly_cheaper(electric_high, gas_low, policy) -> bool:
    margin = max(abs(gas_low) * policy["relative_margin"], policy["absolute_margin"])
    return electric_high < gas_low - margin


ON_STATES = ("heat", "on", "auto", "heat_cool")
UNKNOWN_STATES = ("unavailable", "unknown", None)
SETPOINT_TOLERANCE = 0.5
REQUIRED_INPUTS = ("electricity", "gas", "weather")


def _is_on(state) -> bool:
    return state in ON_STATES


def _desired_on(entity, plan, demands, gas_device, mode) -> bool:
    """Desired on/off. Outside economic mode this is the LEGACY demand only: the planner's
    forbid_electric never reaches the reconciler until the actuator is enabled (S3)."""
    if entity == gas_device:
        return True  # whole-house heat: never desired off (frost setpoint at most)
    if not demands.get(entity, {}).get("active"):
        return False
    if mode == "economic" and plan.devices.get(entity, {}).get("action") == "forbid_electric":
        return False
    return True


def reconcile(entity, desired_on, observed, last_command, now, ext, pol, gas=False,
              desired_setpoint=None, observed_setpoint=None):
    """One device: explained / unknown / unexplained / bounded reconcile. Pure.

    * unavailable/unknown observation: no action, tracking untouched (never an external change).
    * on/off compared semantically (heat/on/auto = on) and, when both are known, the setpoint
      within a tolerance (a frost-setpoint device is 'on' at its frost temperature).
    * differs, no confirmed manual: visible hold until the grace elapsed, then at most
      ``reconcile_max_attempts`` commands ``reconcile_retry_seconds`` apart, then
      ``fight_detected`` (visible, no more commands).
    """
    if observed in UNKNOWN_STATES:
        return {"action": "none", "reason": "observation_unknown"}, ext
    if ((desired_setpoint is not None and not _finite(desired_setpoint))
            or (observed_setpoint is not None and not _finite(observed_setpoint))):
        return {'action': 'none', 'reason': 'observation_unknown'}, ext
    onoff = _is_on(observed) != desired_on
    mismatch = onoff
    if (not onoff and desired_on and desired_setpoint is not None
            and observed_setpoint is not None
            and abs(float(observed_setpoint) - float(desired_setpoint)) > SETPOINT_TOLERANCE):
        mismatch = True
    desired = "heat" if desired_on else "off"
    if not mismatch:
        return {"action": "none", "reason": "as_planned"}, None
    if onoff and last_command is not None and last_command == ("heat" if _is_on(observed) else "off"):
        # we commanded exactly this state earlier; the plan changed: plain command, not external
        return {"action": "send_desired", "desired": desired, "reason": "plan_changed"}, ext
    if onoff and desired_on and not gas and not _is_on(observed):
        # a room device switched OFF while its schedule wants heat: visible, never fought
        # (a person may have turned it off); only whole-house gas is restored
        ext = dict(ext or {"first_seen": now, "attempts": 0, "next_try": None})
        return {"action": "hold_visible", "desired": desired, "reason": "off_while_scheduled_on_not_fought"}, ext
    ext = dict(ext or {"first_seen": now, "attempts": 0, "next_try": None})
    grace = pol["gas_unexplained_grace_seconds"] if gas else pol["unexplained_grace_seconds"]
    if now - ext["first_seen"] < grace:
        return {"action": "hold_visible", "desired": desired, "reason": "unexplained_external_change"}, ext
    if ext["attempts"] >= pol["reconcile_max_attempts"]:
        return {"action": "fight_detected", "desired": desired, "reason": "device_reverts_after_reconcile"}, ext
    if ext["next_try"] is not None and now < ext["next_try"]:
        return {"action": "hold_visible", "desired": desired, "reason": "awaiting_retry_window"}, ext
    ext["attempts"] += 1
    ext["next_try"] = now + pol["reconcile_retry_seconds"]
    return {"action": "send_desired", "desired": desired, "reason": "reconcile_after_grace"}, ext


def _decide(
    *,
    band: str | None,
    demands: dict[str, dict[str, Any]],
    observed: dict[str, str],
    coverage: dict[str, dict[str, Any]],
    gas_device: str,
    gas_cost: dict[str, float] | None,
    electric: dict[str, dict[str, Any]],
    now: float,
    state: dict[str, Any] | None = None,
    policy: dict[str, float] | None = None,
    inputs: dict[str, str] | None = None,
) -> Plan:
    """Return the coherent whole-house plan.

    ``demands``   entity -> {"active": bool, ...} scheduled comfort demand (legacy result)
    ``observed``  entity -> HA state ('heat', 'off', ...)
    ``coverage``  room -> {"devices": [electric entities], "gas_covers": bool,
                  "proven": bool, "capable_bands": [...]}; user-proven facts only
    ``gas_cost``  {"low": x, "high": y} EUR/kWh heat from the external gas price bounds
    ``electric``  entity -> {"price": all-in EUR/kWh, "cop": x, "uncertainty": u}
    ``state``     {"strategy", "since", "manual": {entity: ts}, "last_command": {entity: s},
                  "off_confirmed": {entity: bool}}
    """
    pol = {**DEFAULT_POLICY, **(policy or {})}
    st = validated_state(state, now)
    plan = Plan()
    electric_entities = {e for c in coverage.values() for e in c.get("devices", [])}

    # --- manual overrides: ONLY explicitly confirmed ones are held (bounded). An observed
    # state that differs from the last command is an UNEXPLAINED external change: visible,
    # grace-bounded, then reconciled a bounded number of times (never an open-ended hold).
    manual = {
        e: until for e, until in (st.get("confirmed_manual") or {}).items() if until > now
    }
    plan.manual = manual

    def legacy(entity, reason):
        action = "manual_hold" if entity in manual else "legacy"
        plan.devices[entity] = {"action": action, "reason": "manual_override" if entity in manual else reason}

    for entity in demands:
        legacy(entity, "legacy_demand")
    plan.devices.setdefault(gas_device, {"action": "legacy", "reason": "legacy_demand"})

    if band not in BANDS:
        plan.reasons.append("outdoor_band_unknown")
        return plan
    if band == "very_cold":
        # legacy cold guard: gas-backed, no electric takeover; electric devices keep their
        # (band-gated) schedule behaviour untouched.
        for entity in electric_entities:
            if entity not in manual:
                plan.devices[entity] = {"action": "forbid_electric", "reason": "very_cold_gas_guard"}
        plan.reasons.append("very_cold_gas_backed")
        return plan

    provided = inputs or {}
    stale = sorted(k for k in REQUIRED_INPUTS if provided.get(k) != "fresh")  # missing == not fresh
    if stale:
        # any non-fresh price/weather input: fail safe to legacy, never act on stale data
        plan.reasons.append("inputs_not_fresh:" + ",".join(stale))
        return plan

    gas_ok = (
        isinstance(gas_cost, dict)
        and _finite(gas_cost.get("low"))
        and _finite(gas_cost.get("high"))
    )
    if not gas_ok:
        plan.reasons.append("gas_price_unavailable_keep_legacy")
        return plan

    chosen: dict[str, str] = {}
    for room, cov in coverage.items():
        devices = list(cov.get("devices", []))
        if not cov.get("proven") or not cov.get("gas_covers"):
            plan.rooms[room] = "legacy"
            plan.reasons.append(f"{room}:coverage_unproven_keep_legacy")
            continue
        if band not in cov.get("capable_bands", []):
            plan.rooms[room] = "gas"
            for e in devices:
                if e not in manual:
                    plan.devices[e] = {"action": "forbid_electric", "reason": "band_not_capable"}
            plan.reasons.append(f"{room}:band_not_capable")
            continue
        best = None
        for e in devices:
            inputs = electric.get(e) or {}
            cost = conservative_electric_cost(
                inputs.get("price"), inputs.get("cop"), inputs.get("uncertainty", 0.25)
            )
            if cost is None or e in manual:
                continue
            if best is None or cost < best[1]:
                best = (e, cost)
        if best and _clearly_cheaper(best[1], gas_cost["low"], pol):
            chosen[room] = best[0]
            plan.rooms[room] = "electric"
        else:
            plan.rooms[room] = "gas"
            for e in devices:
                if e not in manual:
                    plan.devices[e] = {"action": "forbid_electric", "reason": "gas_not_clearly_dearer"}
    # dwell: a changed decision waits until the previous one has lasted long enough
    previous = st.get("strategy")
    since = st.get("since")
    desired = ROOM_ELECTRIC if chosen else GAS_BACKED
    if previous and previous != desired and _finite(since) and now - since < pol["min_dwell_seconds"]:
        prev_rooms = st.get("rooms") or {}
        plan.reasons.append("hold_dwell")
        plan.strategy = previous
        chosen = {
            r: e
            for r, e in chosen.items()
            if prev_rooms.get(r) == "electric"
        }
        for room in list(plan.rooms):
            if plan.rooms[room] == "electric" and room not in chosen:
                plan.rooms[room] = "gas"
        for room, entity in (st.get("room_devices") or {}).items():
            if prev_rooms.get(room) == "electric" and room in plan.rooms and plan.rooms[room] != "legacy":
                chosen.setdefault(room, entity)
                plan.rooms[room] = "electric"
    else:
        plan.strategy = desired

    for room, entity in chosen.items():
        plan.devices[entity] = {"action": "allow_electric", "reason": "conservative_cost_clearly_below_gas"}
        # off-first handover: any other source in the room must be confirmed off first
        for other in coverage[room].get("devices", []):
            if other != entity and observed.get(other) == "heat":
                plan.steps.append(("turn_off_and_confirm", other))

    # gas may only idle (to frost, never off) when every room it serves is electric-covered
    served = [r for r, c in coverage.items() if c.get("gas_covers")]
    plan.gas_may_drop_to_frost = (
        bool(pol.get("coverage_complete"))
        and bool(served)
        and all(plan.rooms.get(r) == "electric" for r in served)
    )
    if plan.gas_may_drop_to_frost:
        plan.devices[gas_device] = {"action": "gas_frost", "reason": "all_served_rooms_electric"}
    return plan


def arbitrate(
    *,
    band,
    demands,
    observed,
    coverage,
    gas_device,
    gas_cost,
    electric,
    now,
    state=None,
    policy=None,
    inputs=None,
    mode="legacy_temperature",
    observed_setpoints=None,
    desired_setpoints=None,
    desired_modes=None,
) -> Plan:
    """Decide the house plan, then reconcile every device against what was observed."""
    pol = {**DEFAULT_POLICY, **(policy or {})}
    st = validated_state(state, now)
    plan = _decide(
        band=band, demands=demands, observed=observed, coverage=coverage,
        gas_device=gas_device, gas_cost=gas_cost, electric=electric, now=now,
        state=st, policy=policy, inputs=inputs,
    )
    last = st.get("last_command", {})
    tracked = st.get("external", {})
    setpoints = observed_setpoints or {}
    targets = desired_setpoints or {}
    for entity in sorted(set(demands) | {gas_device}):
        if entity in plan.manual:
            plan.reconcile[entity] = {"action": "hold_visible", "reason": "confirmed_manual_override", "until": plan.manual[entity]}
            continue
        if desired_modes is not None and desired_modes.get(entity) is None:
            continue  # unmanaged/disabled is never reconciled
        desired_on = (_is_on(desired_modes[entity]) if desired_modes is not None
                      else _desired_on(entity, plan, demands, gas_device, mode))
        result, ext = reconcile(
            entity, desired_on, observed.get(entity),
            last.get(entity), now, tracked.get(entity), pol, gas=entity == gas_device,
            desired_setpoint=targets.get(entity), observed_setpoint=setpoints.get(entity),
        )
        if result["action"] != "none":
            plan.reconcile[entity] = result
        if ext is not None:
            plan.external[entity] = ext
    return plan
