"""Whole-house arbiter: pure policy, fail-safe to legacy, gas never turned off."""
from copy import deepcopy

import pytest

from custom_components.heating_control import house_arbiter as ha

GAS = "climate.thermostat_hc1"
LIV, BATH, MAS, OFF = (
    "climate.aircokitchen_aircokitchen",
    "climate.black_heater",
    "climate.aircobedroom_8ac419_aircobedroom",
    "climate.aircobedroom2_aircobedroom2",
)
NOW = 100000.0
FRESH = {"electricity": "fresh", "gas": "fresh", "weather": "fresh"}
CAP = ["cold", "mild", "warm"]


def cov(proven=True, rooms=("living", "master")):
    table = {
        "living": {"devices": [LIV], "gas_covers": True, "proven": proven, "capable_bands": CAP},
        "master": {"devices": [MAS], "gas_covers": True, "proven": proven, "capable_bands": CAP},
        "bath": {"devices": [BATH], "gas_covers": True, "proven": proven, "capable_bands": CAP},
    }
    return {r: table[r] for r in rooms}


def demands():
    return {e: {"active": True} for e in (GAS, LIV, MAS, BATH)}


def run(band="cold", price=0.30, cop=3.5, gas=(0.125, 0.140), coverage=None, **kw):
    electric = {
        e: {"price": price, "cop": cop, "uncertainty": 0.25} for e in (LIV, MAS)
    }
    electric[BATH] = {"price": price, "cop": 1.0, "uncertainty": 0.0}
    args = dict(
        band=band, demands=demands(), observed={GAS: "heat", LIV: "off", MAS: "off", BATH: "off"},
        coverage=cov() if coverage is None else coverage, gas_device=GAS,
        gas_cost={"low": gas[0], "high": gas[1]}, electric=electric, now=NOW,
    )
    args.setdefault("inputs", dict(FRESH))
    args.update(kw)
    return ha.arbitrate(**args)


def test_unproven_coverage_changes_nothing_and_never_idles_gas():
    plan = run(coverage=cov(proven=False))
    assert plan.strategy == ha.GAS_BACKED and not plan.gas_may_drop_to_frost
    assert all(plan.rooms[r] == "legacy" for r in plan.rooms)
    assert {d["action"] for d in plan.devices.values()} == {"legacy"}


def test_very_cold_keeps_the_gas_guard_even_with_proven_cheap_electric():
    plan = run(band="very_cold", price=0.05)
    assert plan.reasons == ["very_cold_gas_backed"] and not plan.gas_may_drop_to_frost
    assert plan.devices[LIV]["action"] == "forbid_electric"
    assert plan.devices[GAS]["action"] == "legacy"


@pytest.mark.parametrize("band", [None, "unavailable", "arctic"])
def test_unknown_band_is_legacy(band):
    assert run(band=band).reasons == ["outdoor_band_unknown"]


def test_missing_gas_price_keeps_legacy():
    plan = run(gas_cost=None)
    assert plan.reasons == ["gas_price_unavailable_keep_legacy"] and plan.strategy == ha.GAS_BACKED


def test_proven_cheap_room_electric_but_gas_keeps_other_rooms():
    # only living is proven; master unproven => gas must stay for the house
    c = cov()
    c["master"]["proven"] = False
    plan = run(price=0.10, coverage=c)
    assert plan.rooms == {"living": "electric", "master": "legacy"}
    assert plan.devices[LIV]["action"] == "allow_electric"
    assert not plan.gas_may_drop_to_frost and plan.devices[GAS]["action"] == "legacy"


def test_gas_may_drop_to_frost_only_when_every_served_room_is_electric():
    plan = run(price=0.10)
    assert plan.rooms == {"living": "electric", "master": "electric"}
    assert not plan.gas_may_drop_to_frost  # room list not declared complete: unlisted rooms would go cold
    plan = run(price=0.10, policy={"coverage_complete": True})
    assert plan.gas_may_drop_to_frost and plan.devices[GAS]["action"] == "gas_frost"
    assert plan.strategy == ha.ROOM_ELECTRIC
    assert all(d["action"] != "off" for d in plan.devices.values())  # never turned off


def test_conservative_cop_and_margin_decide_not_the_nominal_value():
    # nominal 0.30/3.5=0.086 < gas low 0.125, but conservative 0.30/(3.5*.75)=0.114 is
    # inside the margin of 0.125 => gas stays
    plan = run(price=0.30)
    assert plan.rooms["living"] == "gas" and plan.devices[LIV]["reason"] == "gas_not_clearly_dearer"
    assert ha.conservative_electric_cost(0.30, 3.5, 0.25) == pytest.approx(0.30 / 2.625)


def test_negative_electricity_price_is_clearly_cheaper():
    plan = run(price=-0.05)
    assert plan.rooms["living"] == "electric"
    assert ha.conservative_electric_cost(-0.05, 3.0, 0.25) == pytest.approx(-0.05 / 3.75)


@pytest.mark.parametrize("bad", [(None, 3), (0.2, None), (0.2, 0), (0.2, -1), (float("nan"), 3), (True, 3)])
def test_unknown_or_invalid_price_or_cop_never_selects_electric(bad):
    price, cop = bad
    assert ha.conservative_electric_cost(price, cop, 0.25) is None
    plan = run(price=price, cop=cop)
    assert "electric" not in plan.rooms.values() and not plan.gas_may_drop_to_frost


def test_band_outside_capacity_forbids_electric():
    c = cov()
    for room in c.values():
        room["capable_bands"] = ["mild"]
    plan = run(band="cold", price=0.01, coverage=c)
    assert plan.rooms == {"living": "gas", "master": "gas"}
    assert plan.devices[LIV]["reason"] == "band_not_capable"


def test_bathroom_resistance_is_judged_by_the_same_rules_not_a_bypass():
    c = cov(rooms=("bath",))
    plan = run(price=0.20, coverage=c)  # resistance cost 0.20 > gas 0.125
    assert plan.rooms["bath"] == "gas" and plan.devices[BATH]["action"] == "forbid_electric"
    # unproven bathroom coverage: the scheduled demand is honoured (legacy), not suppressed
    plan = run(price=0.20, coverage=cov(proven=False, rooms=("bath",)))
    assert plan.devices[BATH]["action"] == "legacy"
    # resistance only wins at a clearly lower price than gas, same margin rule
    plan = run(price=0.05, coverage=c)
    assert plan.rooms["bath"] == "electric"


def test_confirmed_manual_override_is_visible_bounded_and_not_a_winner():
    obs = {GAS: "heat", LIV: "heat", MAS: "off", BATH: "off"}
    state = {"last_command": {LIV: "off"}, "confirmed_manual": {LIV: NOW + 600}}
    plan = run(price=0.10, state=state, observed=obs)
    assert plan.devices[LIV] == {"action": "manual_hold", "reason": "manual_override"}
    assert plan.manual[LIV] == NOW + 600
    assert plan.reconcile[LIV]["reason"] == "confirmed_manual_override"
    assert plan.rooms["living"] != "electric"  # manual device is not chosen
    # expired confirmation => back to normal rules (unexplained change, not a silent hold)
    plan = run(price=0.10, state={"last_command": {LIV: "off"}, "confirmed_manual": {LIV: NOW - 1}}, observed=obs)
    assert LIV not in plan.manual


def test_a_push_never_becomes_an_open_ended_manual_hold():
    obs = {GAS: "heat", LIV: "off", MAS: "off", BATH: "heat"}
    demands_off = {e: {"active": e == GAS} for e in (GAS, LIV, MAS, BATH)}
    plan = run(band="very_cold", demands=demands_off, observed=obs, state={"last_command": {BATH: "off"}}, coverage=cov(rooms=("living", "master", "bath")))
    assert plan.manual == {} and plan.reconcile[BATH]["reason"] == "unexplained_external_change"


def test_incident_replay_bathroom_heater_on_in_very_cold_is_reconciled_without_a_fight_loop():
    """20:53 incident: device turned on externally while the plan/legacy wants it off."""
    demands_off = {e: {"active": e == GAS} for e in (GAS, LIV, MAS, BATH)}
    state = {"last_command": {BATH: "off", GAS: "heat"}}
    obs = {GAS: "heat", LIV: "off", MAS: "off", BATH: "heat"}
    seen = []
    for dt in (0, 300, 899, 900, 950, 1021, 1100, 1200, 5000):
        plan = run(band="very_cold", demands=demands_off, observed=obs, state=state, now=NOW + dt, coverage=cov(rooms=("living", "master", "bath")))
        state["external"] = plan.external
        if state["external"] and BATH in state["external"] and dt == 0:
            state["external"][BATH]["first_seen"] = NOW  # first sight at t0
        r = plan.reconcile.get(BATH, {})
        seen.append((dt, r.get("action"), r.get("reason")))
        assert plan.devices[BATH]["action"] == "forbid_electric"
    actions = [a for _, a, _ in seen]
    assert actions[:3] == ["hold_visible"] * 3  # grace: visible, nothing sent
    assert actions.count("send_desired") == 2  # bounded: exactly two attempts
    assert seen[-1][1] == "fight_detected"  # then visible and no more commands
    assert [a for _, a, _ in seen[actions.index("fight_detected"):]] == ["fight_detected"] * len(seen[actions.index("fight_detected"):])
    # once the device really is off, tracking clears
    obs[BATH] = "off"
    plan = run(band="very_cold", demands=demands_off, observed=obs, state=state, now=NOW + 6000, coverage=cov(rooms=("living", "master", "bath")))
    assert BATH not in plan.reconcile and BATH not in plan.external


def test_our_own_plan_change_is_sent_immediately_not_treated_as_external():
    # we last commanded 'heat'; the plan now wants 'off' (very_cold guard) => plain command
    demands_off = {e: {"active": e == GAS} for e in (GAS, LIV, MAS, BATH)}
    plan = run(band="very_cold", demands=demands_off, observed={GAS: "heat", LIV: "off", MAS: "off", BATH: "heat"}, state={"last_command": {BATH: "heat"}})
    assert plan.reconcile[BATH] == {"action": "send_desired", "desired": "off", "reason": "plan_changed"}


def test_gas_thermostat_is_restored_fast_and_never_asked_to_go_off():
    obs = {GAS: "off", LIV: "off", MAS: "off", BATH: "off"}
    state = {"last_command": {GAS: "heat"}}
    plan = run(band="very_cold", observed=obs, state=state, now=NOW)
    assert plan.reconcile[GAS]["action"] == "hold_visible"  # 60 s grace
    state["external"] = plan.external
    plan = run(band="very_cold", observed=obs, state=state, now=NOW + 61)
    assert plan.reconcile[GAS] == {"action": "send_desired", "desired": "heat", "reason": "reconcile_after_grace"}
    # whatever the history, the gas device is never given desired=off
    for dt in range(0, 4000, 37):
        p = run(band="cold", observed=obs, state={"last_command": {GAS: "off"}}, now=NOW + dt)
        assert p.reconcile.get(GAS, {}).get("desired", "heat") == "heat"


def test_planned_devices_not_selected_are_reconciled_to_off_only_after_grace():
    obs = {GAS: "heat", LIV: "heat", MAS: "off", BATH: "off"}  # living heater on but gas keeps the room
    plan = run(price=0.30, observed=obs, state={"last_command": {LIV: "off"}}, mode="economic")
    assert plan.devices[LIV]["action"] == "forbid_electric"
    assert plan.reconcile[LIV]["action"] == "hold_visible"
    # outside economic mode the planner never drives the reconciler: legacy demand only
    legacy = run(price=0.30, observed=obs, state={"last_command": {LIV: "off"}})
    assert LIV not in legacy.reconcile


def test_dwell_holds_the_previous_decision_then_releases():
    state = {"strategy": ha.GAS_BACKED, "since": NOW - 300, "rooms": {"living": "gas", "master": "gas"}}
    held = run(price=0.10, state=state)
    assert "hold_dwell" in held.reasons and held.strategy == ha.GAS_BACKED
    assert "electric" not in held.rooms.values() and not held.gas_may_drop_to_frost
    state["since"] = NOW - 1801
    assert run(price=0.10, state=state).strategy == ha.ROOM_ELECTRIC


def test_off_first_handover_for_other_sources_in_the_room():
    c = {"living": {"devices": [LIV, BATH], "gas_covers": True, "proven": True, "capable_bands": CAP}}
    plan = run(price=0.10, coverage=c, observed={GAS: "heat", LIV: "off", BATH: "heat", MAS: "off"})
    assert plan.rooms["living"] == "electric"
    assert ("turn_off_and_confirm", BATH) in plan.steps and plan.devices[LIV]["action"] == "allow_electric"


def test_inputs_are_never_mutated():
    d, o, cvg = demands(), {GAS: "heat"}, cov()
    snap = deepcopy((d, o, cvg))
    ha.arbitrate(band="cold", demands=d, observed=o, coverage=cvg, gas_device=GAS,
                 gas_cost={"low": 0.125, "high": 0.14}, electric={}, now=NOW)
    assert (d, o, cvg) == snap


def test_unavailable_or_unknown_observation_is_never_an_external_change():
    for bad in ("unavailable", "unknown", None):
        p = run(band="very_cold", observed={GAS: bad, LIV: "off", MAS: "off", BATH: bad}, now=NOW + 5000)
        assert GAS not in p.reconcile and BATH not in p.reconcile
        assert GAS not in p.external and BATH not in p.external


def test_on_semantics_and_setpoint_are_compared_for_thermostat_and_switch_like_devices():
    # a heater reporting 'on' (switch-like) equals desired heat; 'auto' thermostat is on too
    p = run(band="very_cold", observed={GAS: "auto", LIV: "off", MAS: "off", BATH: "off"})
    assert GAS not in p.reconcile
    # thermostat left at a frost-like setpoint while comfort wants 19: external change, visible
    p = run(band="very_cold", observed={GAS: "heat", LIV: "off", MAS: "off", BATH: "off"},
            observed_setpoints={GAS: 5.0}, desired_setpoints={GAS: 19.0}, state={"last_command": {GAS: "heat"}})
    assert p.reconcile[GAS]["reason"] == "unexplained_external_change"
    p = run(band="very_cold", observed={GAS: "heat", LIV: "off", MAS: "off", BATH: "off"},
            observed_setpoints={GAS: 19.3}, desired_setpoints={GAS: 19.0})
    assert GAS not in p.reconcile  # within tolerance


def test_missing_input_keys_count_as_not_fresh():
    for inputs in (None, {}, {"electricity": "fresh"}, {"electricity": "fresh", "gas": "fresh"}):
        p = run(price=0.05, inputs=inputs)
        assert p.rooms == {} and p.reasons[0].startswith("inputs_not_fresh:") and not p.gas_may_drop_to_frost


def test_room_device_turned_off_while_scheduled_is_visible_never_fought_but_gas_is_restored():
    obs = {GAS: "off", LIV: "off", MAS: "off", BATH: "off"}
    st = {"external": {LIV: {"first_seen": 0, "attempts": 0, "next_try": None}, GAS: {"first_seen": 0, "attempts": 0, "next_try": None}}}
    p = run(band="cold", observed=obs, state=st, now=NOW)
    assert p.reconcile[LIV]["action"] == "hold_visible" and p.reconcile[LIV]["reason"] == "off_while_scheduled_on_not_fought"
    assert p.reconcile[GAS]["action"] == "send_desired" and p.reconcile[GAS]["desired"] == "heat"
