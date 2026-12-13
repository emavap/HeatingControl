"""Synthetic inputs only: relative heat-ratio heuristic, not commissioned values."""
import copy
import pytest
from custom_components.heating_control.relative_ratio import (
    validate,
    count_eligible_zones,
    evaluate,
    conservative_cop,
    conservative_efficiency,
    DEFAULT_ALLOWED_RATIOS,
)

G = "climate.test_gas"
L = "climate.test_living"
B = "climate.test_bath"


def model(**kw):
    base = dict(
        mode="active",
        zone_groups={L: "1", B: "2"},
        allowed_ratios=[1.5, 1.25, 1.0],
        cop_uncertainty=0.0,
        gas_efficiency_uncertainty=0.0,
    )
    base.update(kw)
    return base


def costs(elec_p=0.3, gas_p=0.1):
    common = dict(status="estimate", price_scope="variable_all_in")
    return {
        G: dict(common, heat_source="gas", price=gas_p, efficiency=0.9),
        L: dict(common, heat_source="heat_pump", price=elec_p, cop=3.0),
        B: dict(common, heat_source="electric_resistance", price=elec_p, efficiency=1.0),
    }


def req(entity, active=True, mode="heat", sids=("s",)):
    return {entity: {"should_be_active": active, "hvac_mode": mode, "active_schedules": list(sids)}}


def schedules(presence_ok=True):
    return {"s": {"presence_ok": presence_ok}}


def test_validate_defaults_and_roundtrip():
    v = validate(model())
    assert v["allowed_ratios"] == [1.5, 1.25, 1.0]
    assert v["cop_uncertainty"] == 0.0
    assert validate({"mode": "off"}) == {
        "mode": "off",
        "zone_groups": {},
        "allowed_ratios": DEFAULT_ALLOWED_RATIOS,
        "cop_uncertainty": 0.25,
        "gas_efficiency_uncertainty": 0.10,
    }


@pytest.mark.parametrize(
    "patch",
    [
        {"mode": "shadow"},
        {"unknown": 3},
        {"zone_groups": {L: ""}},
        {"zone_groups": {"bad": "1"}},
        {"zone_groups": {"climate.x": 1}},
        {"allowed_ratios": [1.5, 1.3, 1.4]},  # not nonincreasing
        {"allowed_ratios": [1.5, 1.3]},  # wrong length
        {"allowed_ratios": [1.5, 0, 1.0]},  # nonpositive
        {"allowed_ratios": [True, 1.0, 1.0]},
        {"cop_uncertainty": 0.8},
        {"gas_efficiency_uncertainty": 0.6},
    ],
)
def test_schema_rejects_bad_inputs(patch):
    m = model()
    m.update(patch)
    with pytest.raises((ValueError, TypeError)):
        validate(m)


def test_count_eligible_zones_exclusions():
    zones = {L: "1", B: "2"}
    requested = req(L, active=True, mode="heat", sids=("s",))
    requested.update(req(B, active=True, mode="heat", sids=("s",)))
    counted, eligible, exclusions = count_eligible_zones(
        zones, requested, schedules(), disabled=set()
    )
    assert counted == ["1", "2"] and set(eligible) == {L, B}
    # Disabled device excluded.
    counted, eligible, exclusions = count_eligible_zones(
        zones, requested, schedules(), disabled={L}
    )
    assert counted == ["2"] and exclusions[L] == "disabled"
    # Off/cooling excluded.
    requested = req(L, active=False, mode="off", sids=("s",))
    requested.update(req(B, active=True, mode="cool", sids=("s",)))
    counted, eligible, exclusions = count_eligible_zones(
        zones, requested, schedules(), disabled=set()
    )
    assert counted == [] and exclusions[L] == "not_heating_request"
    # Away request (winning schedule requires presence that is not satisfied).
    requested = req(L, active=True, mode="heat", sids=("s",))
    requested.update(req(B, active=True, mode="heat", sids=("s",)))
    counted, eligible, exclusions = count_eligible_zones(
        zones, requested, schedules(presence_ok=False), disabled=set()
    )
    assert counted == [] and exclusions[L] == "away_request"
    # No schedule request at all.
    counted, eligible, exclusions = count_eligible_zones(
        zones, {}, schedules(), disabled=set()
    )
    assert counted == [] and exclusions[L] == "no_schedule_request" and exclusions[B] == "no_schedule_request"


def test_conservative_uncertainty_favours_gas():
    assert conservative_cop(3.0, 0.25) == pytest.approx(2.25)
    assert conservative_efficiency(0.9, 0.1) == pytest.approx(0.99)
    assert conservative_efficiency(0.95, 0.1) == pytest.approx(1.0)  # capped


def test_evaluate_single_zone_electric_wins():
    r = evaluate(model(), costs(), req(L, active=True, mode="heat", sids=("s",)),
                 schedules(), gas_entity=G, disabled=set())
    assert r["missing"] == []
    assert r["counted_zones"] == 1
    assert r["allowed_ratio"] == 1.5
    assert r["gas_heat_eur_kwh"] == pytest.approx(0.1 / 0.9)
    assert r["electric_heat_eur_kwh"] == pytest.approx(0.3 / 3.0)
    assert r["current_ratio"] == pytest.approx(0.9)
    assert r["selected_source"] == "electric"
    assert r["reason"] == "relative_electric_clearly_cheaper"
    assert r["measured_physical"] is False
    assert r["electricity_tariff_threshold_eur_kwh"] == pytest.approx(1.5 * 3.0 * (0.1 / 0.9))


def test_evaluate_two_zones_resistance_binding_forces_gas():
    requested = req(L, active=True, mode="heat", sids=("s",))
    requested.update(req(B, active=True, mode="heat", sids=("s",)))
    r = evaluate(model(), costs(), requested, schedules(), gas_entity=G, disabled=set())
    assert r["counted_zones"] == 2
    assert r["allowed_ratio"] == 1.25
    # Resistance COP=1 (not heat pump): its ratio dominates.
    assert r["resistance_only"] is True
    assert r["cop"] == 1.0
    assert r["current_ratio"] == pytest.approx(0.3 / (0.1 / 0.9))
    assert r["selected_source"] == "gas"
    assert r["reason"] == "relative_gas_near_tie_or_cheaper"


def test_zero_demand_safe():
    requested = req(L, active=False, mode="off", sids=("s",))
    r = evaluate(model(), costs(), requested, schedules(), gas_entity=G, disabled=set())
    assert r["selected_source"] == "gas"
    assert r["reason"] == "no_eligible_zone_request"
    assert r["counted_zones"] == 0


def test_scope_guard_rejects_gas_or_out_of_scope_zone():
    bad = model(zone_groups={L: "1", G: "2"})
    r = evaluate(bad, costs(), req(L), schedules(), gas_entity=G,
                 electric_scope={L, B})
    assert r["reason"] == "relative_ratio_scope_invalid"
    bad2 = model(zone_groups={L: "1", "climate.other": "2"})
    r = evaluate(bad2, costs(), req(L), schedules(), gas_entity=G,
                 electric_scope={L, B})
    assert r["reason"] == "relative_ratio_scope_invalid"


def test_unmapped_active_in_scope_request_fails_safe():
    # B is an eligible non-away active electric heat request inside scope but is
    # absent from zone_groups; it must never be dispatched unpriced.
    requested = req(L, active=True, mode="heat", sids=("s",))
    requested.update(req(B, active=True, mode="heat", sids=("s",)))
    r = evaluate(model(zone_groups={L: "1"}), costs(), requested, schedules(),
                 gas_entity=G, electric_scope={L, B})
    assert r["reason"] == "relative_ratio_scope_invalid"
    assert r["selected_source"] == "gas"
    assert any("unmapped_electric_request" in m for m in r["missing"])
    assert "climate.test_bath" in r["missing"][0]


def test_omitted_but_not_eligible_requests_are_not_fatal():
    # Away, disabled, inactive, or absent requests inside scope do not trigger the
    # omitted-device fail-safe: only eligible non-away active heat requests matter.
    away = req(L, active=True, mode="heat", sids=("s",))
    away.update(req(B, active=True, mode="heat", sids=("s",)))
    r = evaluate(model(zone_groups={L: "1"}), costs(), away,
                 schedules(presence_ok=False), gas_entity=G, electric_scope={L, B})
    assert r["reason"] != "relative_ratio_scope_invalid"
    # disabled
    dis = req(L, active=True, mode="heat", sids=("s",))
    dis.update(req(B, active=True, mode="heat", sids=("s",)))
    r = evaluate(model(zone_groups={L: "1"}), costs(), dis, schedules(),
                 gas_entity=G, electric_scope={L, B}, disabled={B})
    assert r["reason"] != "relative_ratio_scope_invalid"
    # inactive
    off = req(L, active=True, mode="heat", sids=("s",))
    off.update(req(B, active=False, mode="off", sids=("s",)))
    r = evaluate(model(zone_groups={L: "1"}), costs(), off, schedules(),
                 gas_entity=G, electric_scope={L, B})
    assert r["reason"] != "relative_ratio_scope_invalid"
    # not requested at all
    r = evaluate(model(zone_groups={L: "1"}), costs(), req(L), schedules(),
                 gas_entity=G, electric_scope={L, B})
    assert r["reason"] != "relative_ratio_scope_invalid"


def test_grouping_counts_distinct_zones_and_demand_change():
    # Two entities mapped to the same zone count once; a second zone becoming
    # active raises the count and lowers the allowed ratio.
    one_zone = model(zone_groups={L: "1", B: "1"})
    requested = req(L, active=True, mode="heat", sids=("s",))
    requested.update(req(B, active=True, mode="heat", sids=("s",)))
    r = evaluate(one_zone, costs(), requested, schedules(), gas_entity=G,
                 electric_scope={L, B})
    assert r["counted_zones"] == 1
    assert r["allowed_ratio"] == 1.5
    # Demand change: B moves to its own zone -> 2 counted zones -> allowed 1.25.
    two_zone = model(zone_groups={L: "1", B: "2"})
    r = evaluate(two_zone, costs(), requested, schedules(), gas_entity=G,
                 electric_scope={L, B})
    assert r["counted_zones"] == 2
    assert r["allowed_ratio"] == 1.25


def test_gas_tariff_zero_or_negative_rejected_before_division():
    for gas_p in (0.0, -0.1):
        c = costs(gas_p=gas_p)
        r = evaluate(model(), c, req(L), schedules(), gas_entity=G, disabled=set())
        assert r["selected_source"] == "gas"
        assert "gas_price_efficiency" in r["missing"]
        assert r["gas_heat_eur_kwh"] is None


def test_interval_conservative_electric_upper_gas_lower():
    # Tariff uncertainty intervals: electric uses its UPPER bound, gas its LOWER
    # bound, so the ratio is computed conservatively (favouring gas).
    common = dict(status="estimate", price_scope="variable_all_in")
    c = {
        G: dict(common, heat_source="gas", price=0.1, efficiency=0.9,
                heat_cost_price_interval=[0.08 / 0.9, 0.12 / 0.9]),
        L: dict(common, heat_source="heat_pump", price=0.3, cop=3.0,
                heat_cost_price_interval=[0.24 / 3.0, 0.36 / 3.0]),
        B: dict(common, heat_source="electric_resistance", price=0.3, efficiency=1.0),
    }
    r = evaluate(model(), c, req(L), schedules(), gas_entity=G, disabled=set())
    assert r["gas_heat_eur_kwh"] == pytest.approx(0.08 / 0.9)
    assert r["electric_heat_eur_kwh"] == pytest.approx(0.36 / 3.0)
    assert r["current_ratio"] == pytest.approx((0.36 / 3.0) / (0.08 / 0.9))
    # Without the interval, the point ratio would be lower; the interval upper
    # bound raises it conservatively.
    r_point = evaluate(model(), costs(), req(L), schedules(), gas_entity=G, disabled=set())
    assert r["current_ratio"] > r_point["current_ratio"]


def test_missing_cost_inputs_fall_back_to_gas():
    c = costs()
    c[L]["status"] = "unavailable"
    r = evaluate(model(), c, req(L), schedules(), gas_entity=G, disabled=set())
    assert r["selected_source"] == "gas" and r["missing"]
    assert r["electric_heat_eur_kwh"] is None


def test_conservative_ratio_uses_lower_cop_and_upper_efficiency():
    m = model(cop_uncertainty=0.25, gas_efficiency_uncertainty=0.10)
    r = evaluate(m, costs(), req(L), schedules(), gas_entity=G, disabled=set())
    gas_heat = 0.1 / 0.99
    electric_heat = 0.3 / (3.0 * 0.75)
    assert r["gas_heat_eur_kwh"] == pytest.approx(gas_heat)
    assert r["electric_heat_eur_kwh"] == pytest.approx(electric_heat)
    assert r["current_ratio"] == pytest.approx(electric_heat / gas_heat)


def test_evaluate_no_mutation_of_model():
    m = model()
    saved = copy.deepcopy(m)
    evaluate(m, costs(), req(L), schedules(), gas_entity=G, disabled=set())
    assert m == saved


from unittest.mock import AsyncMock
from tests.test_house18 import runtime, cycle, GAS, L as LIVE_L, B as LIVE_B, W


def runtime_model(**kw):
    base = dict(mode="active", zone_groups={LIVE_L: "1"})
    base.update(kw)
    return base


@pytest.mark.asyncio
async def test_relative_policy_selects_electric_and_preserves_house16(runtime):
    c, _, _ = runtime
    c.config_entry.data["relative_heat_ratio"] = runtime_model()
    c.hass.states.get("sensor.elec").state = ".01"
    await cycle(runtime)
    h = c._economic_diagnostics["house18"]
    assert h["selected_source"] == "electric"
    assert h["reason"] == "relative_electric_clearly_cheaper"
    rr = h["relative_heat_ratio"]
    assert rr["mode"] == "active"
    assert rr["counted_zones"] == 1
    assert rr["allowed_ratio"] == 1.5
    assert rr["current_ratio"] is not None
    assert rr["electric_heat_eur_kwh"] is not None
    assert rr["gas_heat_eur_kwh"] is not None
    assert rr["electricity_tariff_threshold_eur_kwh"] is not None
    assert rr["measured_physical"] is False
    assert c.hass.states.get(W).state == "heat"  # House16 isolation


@pytest.mark.asyncio
async def test_relative_precedence_over_physical_model(runtime):
    c, _, _ = runtime
    c.config_entry.data["relative_heat_ratio"] = runtime_model()
    c.config_entry.data["schedule_total_cost"] = {
        "mode": "active", "gas_entity": GAS, "electric_entities": [LIVE_L]
    }
    c.hass.states.get("sensor.elec").state = ".01"
    await cycle(runtime)
    h = c._economic_diagnostics["house18"]
    assert h["selected_source"] == "electric"
    assert h["reason"] == "relative_electric_clearly_cheaper"


@pytest.mark.asyncio
async def test_relative_scope_guard_rejects_house16(runtime):
    c, _, _ = runtime
    c.config_entry.data["relative_heat_ratio"] = runtime_model(zone_groups={LIVE_L: "1", W: "2"})
    c.hass.states.get("sensor.elec").state = ".01"
    await cycle(runtime)
    h = c._economic_diagnostics["house18"]
    assert h["reason"] == "relative_ratio_scope_invalid"
    assert h["selected_source"] == "gas"
    assert c.hass.states.get(W).state == "heat"


@pytest.mark.asyncio
async def test_relative_missing_inputs_gas_fallback_and_cold_guard(runtime):
    c, _, _ = runtime
    c.config_entry.data["relative_heat_ratio"] = runtime_model()
    c.hass.states.get("sensor.elec").state = "unknown"
    await cycle(runtime)
    h = c._economic_diagnostics["house18"]
    assert h["selected_source"] == "gas"
    c.hass.states.get("sensor.elec").state = ".01"
    c.hass.states.get("sensor.weather").state = "4"
    await cycle(runtime, 1)
    assert c._economic_diagnostics["house18"]["reason"] == "very_cold_gas_guard"


@pytest.mark.asyncio
async def test_service_validates_persists_and_requires_adapter(runtime):
    import asyncio as _asyncio
    from types import SimpleNamespace
    c, _, _ = runtime
    updated = {}
    c._soft_update_count = 0
    c.async_refresh = AsyncMock()
    c.hass.async_create_task = _asyncio.create_task
    c.hass.config_entries = SimpleNamespace(
        async_update_entry=lambda entry, **kw: updated.update(kw))
    await c.async_set_relative_heat_ratio(
        mode="active", zone_groups={LIVE_L: "1"},
        allowed_ratios=[1.6, 1.3, 1.1],
        cop_uncertainty=0.2, gas_efficiency_uncertainty=0.05)
    await _asyncio.sleep(0)
    saved = updated["data"]["relative_heat_ratio"]
    assert saved["mode"] == "active"
    assert saved["zone_groups"] == {LIVE_L: "1"}
    assert saved["allowed_ratios"] == [1.6, 1.3, 1.1]
    assert saved["cop_uncertainty"] == 0.2
    with pytest.raises(ValueError):
        await c.async_set_relative_heat_ratio(allowed_ratios=[1.0, 1.3, 1.1])
    # Enabling without the commissioned adapter is rejected.
    c.config_entry.data["house18_economic_control"] = False
    c.config_entry.options = {"house18_economic_control": False}
    with pytest.raises(ValueError):
        await c.async_set_relative_heat_ratio(mode="active")


@pytest.mark.asyncio
async def test_service_only_ratios_preserves_other_settings(runtime):
    import asyncio as _asyncio
    from types import SimpleNamespace
    c, _, _ = runtime
    c.config_entry.data["relative_heat_ratio"] = dict(
        mode="active", zone_groups={LIVE_L: "1"},
        allowed_ratios=[1.5, 1.25, 1.0], cop_uncertainty=0.2,
        gas_efficiency_uncertainty=0.05)
    updated = {}
    c._soft_update_count = 0
    c.async_refresh = AsyncMock()
    c.hass.async_create_task = _asyncio.create_task
    c.hass.config_entries = SimpleNamespace(
        async_update_entry=lambda entry, **kw: updated.update(kw))
    # Only the ratio table changes; mode/zone_groups/uncertainties are preserved.
    await c.async_set_relative_heat_ratio(allowed_ratios=[1.4, 1.2, 1.0])
    await _asyncio.sleep(0)
    saved = updated["data"]["relative_heat_ratio"]
    assert saved["mode"] == "active"
    assert saved["zone_groups"] == {LIVE_L: "1"}
    assert saved["allowed_ratios"] == [1.4, 1.2, 1.0]
    assert saved["cop_uncertainty"] == 0.2
    assert saved["gas_efficiency_uncertainty"] == 0.05
