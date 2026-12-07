"""Gas-default price gate: electric only when clearly cheaper than gas."""
from datetime import datetime, timezone
from types import SimpleNamespace

from custom_components.heating_control.models import DeviceDecision
from custom_components.heating_control.price_gate import apply_price_gate


class States:
    def __init__(self, mapping):
        self._mapping = mapping

    def get(self, entity_id, default=None):
        return self._mapping.get(entity_id, default)


def _state(value):
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        state=str(value),
        attributes={"unit_of_measurement": "EUR/kWh", "scope": "variable_all_in"},
        last_updated=now,
        last_reported=now,
    )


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


def _run(elec_price, extra=(), outdoor_temp=2.0):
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
    states = States({"sensor.gas": _state(0.126183), "sensor.elec": _state(elec_price)})
    decisions = {"climate.gas": _decision(True), "climate.airco": _decision(True)}
    for e in extra:
        decisions[e] = _decision(True)
    return apply_price_gate(cfg, states, decisions, outdoor_temp)


def test_gate_off_unchanged():
    cfg = {"device_economics": {"climate.airco": dict(HP)}, "source_selection_price_gate": False}
    decisions = {"climate.airco": _decision(True)}
    assert apply_price_gate(cfg, States({}), decisions) is decisions


def test_no_fuel_typing_unchanged():
    cfg = {"device_economics": {}, "source_selection_price_gate": True}
    decisions = {"climate.airco": _decision(True)}
    assert apply_price_gate(cfg, States({}), decisions) is decisions


def test_gas_never_suppressed():
    out = _run(0.42)
    assert out["climate.gas"].should_be_active is True
    assert out["climate.gas"].hvac_mode == "heat"


def test_electric_kept_when_clearly_cheaper():
    out = _run(0.28)  # pessimistic 0.1244 < gas 0.1402
    assert out["climate.airco"].should_be_active is True


def test_electric_suppressed_on_near_tie():
    out = _run(0.33)  # pessimistic 0.1467 >= gas 0.1402 -> gas wins
    assert out["climate.airco"].should_be_active is False
    assert out["climate.airco"].hvac_mode == "off"
    assert out["climate.gas"].should_be_active is True


def test_resistance_suppressed_when_costlier_than_gas():
    out = _run(0.20, extra=("climate.res",))
    assert out["climate.res"].should_be_active is False
    assert out["climate.airco"].should_be_active is True  # 0.20 -> 0.0889 < gas
    assert out["climate.gas"].should_be_active is True
