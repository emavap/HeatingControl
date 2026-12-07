"""Gas-default price gate: electric only when clearly cheaper than gas.

The gate is inert unless the user declares proven same-room gas coverage
(the price_gate_coverage mapping) and that gas fallback is available and priced.
"""

from datetime import datetime, timezone
from types import SimpleNamespace

from custom_components.heating_control.models import DeviceDecision
from custom_components.heating_control.price_gate import apply_price_gate


class States:
    def __init__(self, mapping):
        self._mapping = mapping

    def get(self, entity_id, default=None):
        return self._mapping.get(entity_id, default)


def _price(value, **attrs):
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        state=str(value),
        attributes={"unit_of_measurement": "EUR/kWh", "scope": "variable_all_in", **attrs},
        last_updated=now,
        last_reported=now,
    )


def _climate(state):
    return SimpleNamespace(state=state, attributes={"hvac_modes": ["heat", "off"]})


def _decision(active=True):
    return DeviceDecision(
        entity_id="placeholder",
        should_be_active=active,
        active_schedules=("s",) if active else tuple(),
        hvac_mode="heat" if active else "off",
        target_temp=20.0 if active else None,
        target_fan=None,
    )


GAS = {"heat_source": "gas", "efficiency": 0.9, "price_entity": "sensor.gas"}
HP = {"heat_source": "heat_pump", "cop": 3.0, "price_entity": "sensor.elec"}
RES = {"heat_source": "electric_resistance", "efficiency": 1.0, "price_entity": "sensor.elec"}


def _cfg(extra=(), coverage=True):
    cfg = {
        "climate_devices": ["climate.gas", "climate.airco"] + list(extra),
        "device_economics": {
            "climate.gas": dict(GAS),
            "climate.airco": dict(HP),
        },
        "source_selection_price_gate": True,
    }
    for e in extra:
        cfg["device_economics"][e] = dict(RES)
    if coverage is True:
        cfg["price_gate_coverage"] = {
            "climate.airco": "climate.gas",
            **{e: "climate.gas" for e in extra},
        }
    elif coverage is not None:
        cfg["price_gate_coverage"] = coverage
    return cfg


def _decisions(extra=()):
    decisions = {"climate.gas": _decision(True), "climate.airco": _decision(True)}
    for e in extra:
        decisions[e] = _decision(True)
    return decisions


def _states(elec_price, gas_state="heat", extra=()):
    mapping = {
        "sensor.gas": _price(0.126183),
        "sensor.elec": _price(elec_price),
        "climate.gas": _climate(gas_state),
    }
    for e in extra:
        mapping[e] = _climate("heat")
    return States(mapping)


def _run(elec_price, extra=(), coverage=True, gas_state="heat"):
    return apply_price_gate(
        _cfg(extra=extra, coverage=coverage),
        _states(elec_price, gas_state, extra),
        _decisions(extra),
    )


def test_gate_off_unchanged():
    cfg = {"device_economics": {"climate.airco": dict(HP)}, "source_selection_price_gate": False}
    decisions = {"climate.airco": _decision(True)}
    assert apply_price_gate(cfg, States({}), decisions) is decisions


def test_no_fuel_typing_unchanged():
    cfg = {"device_economics": {}, "source_selection_price_gate": True}
    decisions = {"climate.airco": _decision(True)}
    assert apply_price_gate(cfg, States({}), decisions) is decisions


def test_uncommissioned_gate_never_suppresses():
    # No proven same-room gas coverage declared: the gate is inert even when
    # electric is clearly costlier. A heat-pump-only room must never go cold.
    out = _run(0.33, coverage=None)
    assert out["climate.airco"].should_be_active is True
    assert out["climate.airco"].hvac_mode == "heat"


def test_gas_never_suppressed():
    out = _run(0.42)
    assert out["climate.gas"].should_be_active is True
    assert out["climate.gas"].hvac_mode == "heat"


def test_electric_kept_when_clearly_cheaper():
    out = _run(0.28)  # pessimistic 0.1244 < gas low threshold 0.1262
    assert out["climate.airco"].should_be_active is True


def test_electric_suppressed_on_near_tie():
    out = _run(0.33)  # pessimistic 0.1467 >= gas low threshold -> gas wins
    assert out["climate.airco"].should_be_active is False
    assert out["climate.airco"].hvac_mode == "off"
    assert out["climate.gas"].should_be_active is True


def test_resistance_suppressed_when_costlier_than_gas():
    out = _run(0.20, extra=("climate.res",))
    assert out["climate.res"].should_be_active is False
    assert out["climate.airco"].should_be_active is True  # 0.20 -> 0.0889 < gas
    assert out["climate.gas"].should_be_active is True


def test_unavailable_gas_fallback_never_suppresses():
    out = _run(0.33, gas_state="unavailable")
    assert out["climate.airco"].should_be_active is True


def test_unknown_gas_fallback_never_suppresses():
    out = _run(0.33, gas_state="unknown")
    assert out["climate.airco"].should_be_active is True


def test_declared_fallback_must_be_a_gas_source():
    cfg = _cfg(coverage={"climate.airco": "climate.gas"})
    cfg["device_economics"]["climate.gas"]["heat_source"] = "heat_pump"
    out = apply_price_gate(cfg, _states(0.33), _decisions())
    assert out["climate.airco"].should_be_active is True


def test_per_device_cop_honored_not_shared_curve():
    def run(cop):
        cfg = _cfg(coverage={"climate.airco": "climate.gas"})
        cfg["device_economics"]["climate.airco"] = {
            "heat_source": "heat_pump", "cop": cop, "price_entity": "sensor.elec",
        }
        return apply_price_gate(cfg, _states(0.28), _decisions())

    assert run(6.0)["climate.airco"].should_be_active is True  # 0.28/4.5 = 0.0622
    assert run(2.0)["climate.airco"].should_be_active is False  # 0.28/1.5 = 0.1867


def test_negative_electricity_price_is_clearly_cheaper():
    out = _run(-0.05)
    assert out["climate.airco"].should_be_active is True


def test_gas_low_bound_is_used_with_margin():
    # A declared gas price lower bound raises the bar: 0.28 elec is kept against
    # the point estimate (0.1262) but suppressed against the LOW bound (0.11).
    cfg = _cfg(coverage={"climate.airco": "climate.gas"})
    states = States({
        "sensor.gas": _price(0.126183, lower_bound=0.11, upper_bound=0.15),
        "sensor.elec": _price(0.28),
        "climate.gas": _climate("heat"),
    })
    out = apply_price_gate(cfg, states, _decisions())
    assert out["climate.airco"].should_be_active is False


def test_inactive_gas_fallback_never_suppresses_electric():
    decisions = _decisions()
    decisions['climate.gas'] = _decision(False)
    result = apply_price_gate(_cfg(), _states(0.9), decisions)
    assert result['climate.airco'].should_be_active


def test_observed_off_gas_never_suppresses_electric():
    result = apply_price_gate(_cfg(), _states(0.9, gas_state='off'), _decisions())
    assert result['climate.airco'].should_be_active
