"""Typed capabilities + structured decision record + stale-input / restart behaviour."""
import pytest

from custom_components.heating_control import decision_record as dr
from custom_components.heating_control import device_capabilities as cap
from custom_components.heating_control import house_arbiter as ha

THERMOSTAT_ATTRS = {"hvac_modes": ["auto", "heat", "off"], "min_temp": 5, "max_temp": 30}  # no fan_modes
AIRCO_ATTRS = {"hvac_modes": ["off", "heat", "cool"], "fan_modes": ["auto", "low"], "target_temp_step": 0.5}
HEATER_ATTRS = {"hvac_modes": ["heat", "off"], "preset_modes": ["High", "Low"], "target_temp_step": 1}


def test_frost_setpoint_is_not_true_off_even_if_off_is_advertised():
    c = cap.derive_capabilities("climate.thermostat_hc1", THERMOSTAT_ATTRS, off_temperature=10.0)
    assert c.off_mode == cap.FROST_SETPOINT and c.off_evidence == "configured" and c.frost_setpoint == 10.0
    assert not c.can_turn_off_for_handover() and c.notes
    assert not c.fan and not c.fan_applicable()  # no fan: step not applicable


def test_true_off_is_advertised_until_verified_and_unsupported_is_explicit():
    c = cap.derive_capabilities("climate.aircokitchen_aircokitchen", AIRCO_ATTRS)
    assert c.off_mode == cap.TRUE_OFF and c.off_evidence == "advertised" and c.fan_modes == ("auto", "low")
    assert cap.derive_capabilities("climate.x", AIRCO_ATTRS, verified_true_off=True).off_evidence == "verified"
    none = cap.derive_capabilities("climate.y", {"hvac_modes": ["heat"]})
    assert none.off_mode == cap.UNSUPPORTED and not none.can_turn_off_for_handover()
    assert cap.derive_capabilities("climate.z", None).off_mode == cap.UNSUPPORTED
    h = cap.derive_capabilities("climate.black_heater", HEATER_ATTRS)
    assert h.preset and h.temp_step == 1.0 and h.heat


@pytest.mark.parametrize("bad", [True, "x", float("nan"), None])
def test_bad_numbers_never_become_a_frost_setpoint(bad):
    assert cap.derive_capabilities("climate.t", THERMOSTAT_ATTRS, off_temperature=bad).off_mode == cap.TRUE_OFF


def test_input_freshness_classification():
    assert dr.input_status(30, 7200) == dr.FRESH
    assert dr.input_status(8000, 7200) == dr.STALE
    assert dr.input_status(None, 7200) == dr.MISSING
    assert dr.input_status(float("nan"), 7200) == dr.STALE
    assert dr.input_status(-4000, 7200) == dr.STALE  # clock skew


def record(**kw):
    base = dict(
        now=1000.0,
        inputs={"electricity": {"status": "fresh", "age_s": 60}, "gas": {"status": "fresh", "age_s": 3600}},
        strategy="gas_backed", reason="very_cold_gas_backed",
        desired={"climate.black_heater": "off", "climate.thermostat_hc1": "heat"},
        actual={"climate.black_heater": "off", "climate.thermostat_hc1": "heat"},
    )
    base.update(kw)
    return dr.build_record(**base)


def test_decision_record_is_deterministic_compact_and_secret_free():
    a, b = record(), record(now=2000.0)
    assert a["plan_id"] == b["plan_id"]  # time does not change the plan identity
    assert a["healthy"] is True and set(a) >= {"plan_id", "inputs", "strategy", "reason", "overrides", "pending", "failed", "devices"}
    assert record(strategy="room_electric")["plan_id"] != a["plan_id"]
    assert len(str(a)) < 1500
    assert "key" not in str(a).lower() and "token" not in str(a).lower()


def test_record_flags_divergence_pending_failure_unknown_and_stale_inputs():
    actual = {"climate.black_heater": "heat", "climate.thermostat_hc1": "heat"}
    r = record(actual=actual)
    assert r["devices"]["climate.black_heater"]["state"] == dr.DIVERGED and not r["healthy"]
    r = record(actual=actual, pending={"climate.black_heater": {"command": "off", "since": 990}})
    assert r["devices"]["climate.black_heater"]["state"] == dr.PENDING
    r = record(actual=actual, pending={"climate.black_heater": {}}, failed={"climate.black_heater": {"attempts": 2, "error": "timeout"}})
    assert r["devices"]["climate.black_heater"]["state"] == dr.DIVERGED and r["failed"]
    r = record(actual={"climate.black_heater": "unavailable", "climate.thermostat_hc1": "heat"})
    assert r["devices"]["climate.black_heater"]["state"] == dr.UNKNOWN
    r = record(inputs={"electricity": {"status": "stale", "age_s": 9000}})
    assert r["healthy"] is False


# --- arbiter: stale data, restarts, partial failures ---------------------------------

GAS, LIV, BATH = "climate.thermostat_hc1", "climate.aircokitchen_aircokitchen", "climate.black_heater"
COV = {"living": {"devices": [LIV], "gas_covers": True, "proven": True, "capable_bands": ["cold", "mild"]}}
ELEC = {LIV: {"price": 0.05, "cop": 3.5, "uncertainty": 0.25}}


def plan(**kw):
    args = dict(band="cold", demands={GAS: {"active": True}, LIV: {"active": True}, BATH: {"active": False}},
                observed={GAS: "heat", LIV: "off", BATH: "off"}, coverage=COV, gas_device=GAS,
                gas_cost={"low": 0.125, "high": 0.14}, electric=ELEC, now=10000.0)
    args.setdefault("inputs", {"electricity": "fresh", "gas": "fresh", "weather": "fresh"})
    args.update(kw)
    return ha.arbitrate(**args)


def test_stale_or_missing_price_or_weather_fails_safe_to_legacy():
    assert plan().rooms["living"] == "electric"  # sanity: would choose electric with fresh data
    for status in ("stale", "missing"):
        p = plan(inputs={"electricity": "fresh", "gas": "fresh", "weather": status})
        assert p.rooms == {} and p.reasons == ["inputs_not_fresh:weather"] and p.strategy == ha.GAS_BACKED
        assert not p.gas_may_drop_to_frost


def test_restart_keeps_the_external_change_grace_instead_of_resetting_it():
    obs = {GAS: "heat", LIV: "off", BATH: "heat"}
    first = plan(observed=obs, now=10000.0, state={"last_command": {BATH: "off"}})
    persisted = {"external": first.external, "last_command": {BATH: "off"}}
    # HA restarts: state is restored from persisted storage, grace continues from first_seen
    later = plan(observed=obs, now=10000.0 + 901, state=persisted)
    assert later.reconcile[BATH]["action"] == "send_desired"
    # a restart that LOSES the state only restarts the visible grace (no immediate command)
    lost = plan(observed=obs, now=10000.0 + 901, state={})
    assert lost.reconcile[BATH]["action"] == "hold_visible"


def test_partial_failure_one_device_failing_does_not_block_the_others():
    obs = {GAS: "heat", LIV: "off", BATH: "heat"}
    st = {"external": {BATH: {"first_seen": 0, "attempts": 2, "next_try": 0}}}
    p = plan(observed=obs, state=st, now=5000.0)
    assert p.reconcile[BATH]["action"] == "fight_detected"  # visible, bounded
    assert p.devices[LIV]["action"] == "allow_electric"  # other rooms unaffected
    assert GAS not in p.reconcile or p.reconcile[GAS]["desired"] == "heat"


def test_negative_prices_uncertainty_and_cold_guard_together():
    cold = plan(band="very_cold", electric={LIV: {"price": -0.2, "cop": 3.5, "uncertainty": 0.25}})
    assert cold.devices[LIV]["action"] == "forbid_electric"  # guard wins over any price
    neg = plan(electric={LIV: {"price": -0.2, "cop": 3.5, "uncertainty": 0.25}})
    assert neg.rooms["living"] == "electric"
    unsure = plan(electric={LIV: {"price": 0.30, "cop": 3.5, "uncertainty": 0.25}})
    assert unsure.rooms["living"] == "gas"
