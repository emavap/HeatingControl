"""Gas conversion, source choice policy and coordinator source-selection modes."""

import asyncio
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import custom_components.heating_control.coordinator as coordinator_module
from custom_components.heating_control.device_economics import device_costs
from custom_components.heating_control.economic_dispatch import choose, safe_source, validate_zones
from custom_components.heating_control.gas_conversion import GasConversion
from tests.conftest import DummyHass, DummyState
from tests.test_calculate_heating_state import base_schedule, make_coordinator

NOW = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)


# ---------------- gas conversion ----------------
def test_default_is_calibrated_historical_invoice_factor():
    conv = GasConversion()
    assert conv.factor() == pytest.approx(11.4855875831, abs=1e-9)
    assert conv.factor() == pytest.approx(5180 / 451)
    assert conv.energy(451) == pytest.approx(5180)
    assert conv.volume(conv.energy(3.3)) == pytest.approx(3.3)


def test_nm3_is_corrected_once_and_energy_kwh_is_not_a_volume():
    conv = GasConversion(mode="physical", gross_calorific_value=11.2)
    assert conv.factor("Nm3") == 11.2  # already normalized, no pressure/temperature again
    assert conv.factor("m3") != conv.factor("Nm3")
    with pytest.raises(ValueError):
        conv.factor("kWh")


def test_physical_gauge_vs_absolute_and_reference_conditions():
    gauge = GasConversion(mode="physical", pressure_mbar=21, pressure_kind="gauge")
    absolute = GasConversion(mode="physical", pressure_mbar=1013.25 + 21, pressure_kind="absolute")
    assert gauge.factor() == pytest.approx(absolute.factor())
    expected = 11.5 * (1013.25 + 21) / 1013.25 * 273.15 / (273.15 + 15)
    assert gauge.factor() == pytest.approx(expected)
    # Same number mistaken as absolute would differ: kind matters.
    assert GasConversion(mode="physical", pressure_mbar=21, pressure_kind="absolute").pressure_kind == "absolute"
    with pytest.raises(ValueError):
        GasConversion(mode="physical", pressure_mbar=21, pressure_kind="absolute").factor()


def test_l_gas_default_and_family_alone_is_not_composition():
    assert GasConversion.from_config({"gas_family": "L"}).gross_calorific_value == 10.0
    assert GasConversion.from_config({}).gross_calorific_value == 11.5
    with pytest.raises(ValueError):
        GasConversion(gas_family="X").factor()


@pytest.mark.parametrize(
    "kw",
    [
        {"gross_calorific_value": float("nan")}, {"gross_calorific_value": True},
        {"gross_calorific_value": 3}, {"compressibility_ratio": 2},
        {"temperature_c": 200}, {"atmospheric_pressure_mbar": 100},
        {"mode": "bogus"}, {"direct_factor": 0},
    ],
)
def test_conversion_physical_bounds_rejected(kw):
    with pytest.raises(ValueError):
        GasConversion(**kw).factor()


def gas_state(value, unit, **attrs):
    attrs.update(unit_of_measurement=unit)
    return SimpleNamespace(state=str(value), attributes=attrs, last_reported=NOW, last_updated=NOW)


def cfg(**extra):
    base = {
        "climate_devices": ["climate.g"],
        "device_economics": {"climate.g": {"heat_source": "gas", "efficiency": 0.9}},
        "price_policies": {"sensor.gas_price": {"mode": "fixed_declared"}},
    }
    base.update(extra)
    return base


def test_external_gas_price_units_normalized_without_vat_or_adder():
    out = {}
    for value, unit in ((0.126183, "EUR/kWh"), (12.6183, "c€/kWh"), (0.126183 * 11.4855875831, "EUR/m3")):
        r = device_costs(cfg(), SimpleNamespace(get=lambda _, s=gas_state(value, unit): s), NOW)["climate.g"]
        assert r["status"] == "estimate", r
        out[unit] = r["price"]
        assert r["heat_cost_eur_per_kwh"] == pytest.approx(r["price"] / 0.9)  # no extra VAT/adder
    assert out["EUR/kWh"] == pytest.approx(0.126183)
    assert out["c€/kWh"] == pytest.approx(0.126183)
    assert out["EUR/m3"] == pytest.approx(0.126183)


def test_gas_nm3_uses_single_correction_and_reports_estimate():
    conv = {"mode": "physical", "gross_calorific_value": 11.0}
    r = device_costs(cfg(gas_conversion=conv), SimpleNamespace(get=lambda _: gas_state(1.1, "EUR/Nm3")), NOW)["climate.g"]
    assert r["price"] == pytest.approx(0.1)
    assert r["gas_volume_unit"] == "Nm3" and r["gas_conversion_estimated"] is True


def test_invalid_conversion_makes_price_unavailable_not_exception():
    r = device_costs(cfg(gas_conversion={"gross_calorific_value": 99}),
                     SimpleNamespace(get=lambda _: gas_state(1.4, "EUR/m3")), NOW)["climate.g"]
    assert r["status"] == "unavailable"


def test_electric_planner_all_in_price_not_converted_as_gas_and_negative_ok():
    c = {"climate_devices": ["climate.h"], "device_economics": {"climate.h": {"heat_source": "heat_pump", "cop": 4}}}
    st = gas_state(-0.08, "EUR/kWh")
    r = device_costs(c, SimpleNamespace(get=lambda _: st), NOW)["climate.h"]
    assert r["status"] == "estimate" and r["heat_cost_eur_per_kwh"] == pytest.approx(-0.02)
    st = gas_state(1, "EUR/m3")  # volume price is only meaningful for gas
    assert device_costs(c, SimpleNamespace(get=lambda _: st), NOW)["climate.h"]["status"] == "unavailable"


# ---------------- choose() policy ----------------
ZONE = {
    "members": ["climate.g", "climate.h"],
    "heat_pump_capable_bands": ["mild", "warm", "cold"],
    "cop_by_band": {"mild": 4.0, "warm": 5.0, "cold": 2.5},
    "min_dwell_seconds": 1800, "confirm_savings_seconds": 300,
    "relative_margin": .1, "absolute_margin": .005, "cop_uncertainty": .25,
}


def costs(gas=0.14, elec=0.20, scope="variable_all_in", status="estimate"):
    return {
        "climate.g": {"status": status, "price_scope": scope, "heat_source": "gas", "heat_cost_eur_per_kwh": gas, "price": gas},
        "climate.h": {"status": "estimate", "price_scope": scope, "heat_source": "heat_pump", "heat_cost_eur_per_kwh": elec / 4, "price": elec},
    }


def test_gas_when_electricity_expensive_and_hold_when_current():
    assert choose(ZONE, costs(elec=0.8), "mild", "climate.g", 0, 10000)[:2] == ("climate.g", "current_cheapest")


def test_switch_requires_dwell_then_confirmation():
    c = costs(gas=0.14, elec=0.08)  # hp 0.02..0.0267 << gas
    cand, reason, pend = choose(ZONE, c, "mild", "climate.g", 0, 100)
    assert (cand, reason) == ("climate.g", "hold_dwell")
    cand, reason, pend = choose(ZONE, c, "mild", "climate.g", 0, 2000, None)
    assert reason == "hold_savings_confirmation"
    cand, reason, _ = choose(ZONE, c, "mild", "climate.g", 0, 2400, pend)
    assert (cand, reason) == ("climate.h", "accepted_cost_switch")


def test_hysteresis_deadband_blocks_marginal_switch():
    c = costs(gas=0.1, elec=0.4)  # hp conservative 0.1333 at COP*.75... gas still cheaper
    assert choose(ZONE, c, "mild", "climate.h", 0, 10**6)[1] != "accepted_cost_switch"
    c = costs(gas=0.1, elec=0.30)  # hp conservative 0.1 ~ equal -> inside deadband
    assert choose(ZONE, c, "mild", "climate.g", 0, 10**6)[1] in ("current_cheapest", "hold_hysteresis")


def test_capacity_band_excludes_heat_pump_even_when_cheaper():
    z = dict(ZONE, heat_pump_capable_bands=["mild", "warm"])
    c = costs(gas=0.14, elec=-0.1)
    assert choose(z, c, "cold", "climate.h", 0, 10**6)[:2] == ("climate.g", "accepted_capacity_switch")
    assert choose(z, c, "cold", "climate.h", 0, 10)[:2] == ("climate.g", "accepted_capacity_switch")


def test_negative_electricity_chooses_heat_pump():
    assert choose(ZONE, costs(elec=-0.05), "mild", "climate.g", 0, 10**6, ("climate.h", 0))[0] == "climate.h"


def test_safe_source_very_cold_never_returns_electric():
    zone = {"members": ["climate.g", "climate.h"],
            "heat_pump_capable_bands": ["very_cold", "cold"]}
    assert safe_source(zone, "very_cold", "climate.h", "climate.g") == "climate.g"
    assert safe_source(zone, "very_cold", "climate.g", "climate.g") == "climate.g"
    assert safe_source(zone, "cold", "climate.h", "climate.g") == "climate.h"
    assert safe_source(zone, "cold", "climate.g", "climate.g") == "climate.g"


@pytest.mark.parametrize("bad", ["status", "scope", "band"])
def test_invalid_stale_scope_band_and_restart_fail_safe(bad):
    c = costs(status="unavailable" if bad == "status" else "estimate")
    if bad == "scope":
        c["climate.h"]["price_scope"] = "energy_only"
    band = "bogus" if bad == "band" else "mild"
    current = None if bad == "restart" else "climate.g"
    cand, reason, _ = choose(ZONE, c, band, current, 0, 10**6)
    assert cand == current and reason != "accepted_cost_switch"


# ---------------- validate_zones ----------------
def zone_config(**zone_over):
    zone = {
        "members": ["climate.g", "climate.h"], "exclusive_zone_control": True,
        "comfort_ignores_outdoor_band": True, "comfort_schedule_id": "comfort",
        "heat_pump_capable_bands": ["mild"], "cop_by_band": {"mild": 4.0},
    }
    zone.update(zone_over)
    return {
        "climate_devices": ["climate.g", "climate.h"],
        "device_economics": {"climate.g": {"heat_source": "gas", "efficiency": .9},
                             "climate.h": {"heat_source": "heat_pump", "cop": 3}},
        "schedules": [base_schedule("comfort", "00:00", "23:59", devices=["climate.g", "climate.h"])],
        "economic_zones": {"living": zone},
    }


def test_valid_zone_and_each_safety_requirement():
    assert validate_zones(zone_config())
    for over in ({"exclusive_zone_control": False}, {"comfort_ignores_outdoor_band": False},
                 {"comfort_schedule_id": "nope"}, {"members": ["climate.g"]},
                 {"cop_by_band": {"mild": 0}}, {"heat_pump_capable_bands": []},
                 {"min_dwell_seconds": 5}, {"relative_margin": True}):
        with pytest.raises(ValueError):
            validate_zones(zone_config(**over))
    c = zone_config()
    c["device_off_temperatures"] = {"climate.g": 10}
    with pytest.raises(ValueError):
        validate_zones(c)
    c = zone_config()
    c["disabled_devices"] = ["climate.h"]
    with pytest.raises(ValueError):
        validate_zones(c)


@pytest.mark.parametrize("bad", ["string", ["climate.g", "climate.h"], 7, None])
def test_malformed_device_economics_fails_safe_value_error_not_attribute_error(bad):
    # A corrupt .storage value must raise ValueError (caught by the coordinator's
    # fail-safe-to-legacy guard), never AttributeError/TypeError that escapes to
    # UpdateFailed.
    c = zone_config()
    c["device_economics"] = bad
    with pytest.raises(ValueError):
        validate_zones(c)


@pytest.mark.parametrize("bad", ["string", 7, ["heat_source"], None])
def test_malformed_device_economics_member_fails_safe_value_error(bad):
    c = zone_config()
    c["device_economics"]["climate.g"] = bad
    with pytest.raises(ValueError):
        validate_zones(c)


