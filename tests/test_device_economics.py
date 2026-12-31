"""Production economics validation and HA flow serialization tests."""

from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
import pytest
from custom_components.heating_control.device_economics import (
    normalize_device,
    device_costs,
    migrate_config,
)
from custom_components.heating_control.config_flow import (
    HeatingControlConfigFlow,
    HeatingControlOptionsFlow,
)


@pytest.mark.parametrize("source", ["gas", "electric_resistance", "heat_pump"])
@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf"), True])
def test_invalid_factors(source, value):
    with pytest.raises((ValueError, TypeError)):
        normalize_device({"heat_source": source, "cop": value, "efficiency": value})


def test_migration_preserves_legacy():
    old = {
        "climate_devices": ["climate.a"],
        "disabled_devices": ["climate.a"],
        "schedules": [{"id": "one"}],
    }
    new = migrate_config(old)
    assert new["device_economics"] == {}
    assert all(new[k] == v for k, v in old.items())
    assert "device_economics" not in old
    assert migrate_config(new) == new


def cost(source="gas", value=".126183", **attrs):
    now = datetime.now(timezone.utc)
    state = SimpleNamespace(
        state=value,
        attributes={
            "unit_of_measurement": "EUR/kWh",
            "scope": "variable_all_in",
            **attrs,
        },
        last_updated=now,
    )
    config = {
        "climate_devices": ["climate.a"],
        "device_economics": {
            "climate.a": {"heat_source": source, "efficiency": 0.9, "cop": 3}
        },
    }
    return config, state, now


def test_cost_formulas_and_negative_electricity():
    for source, value, expected in [
        ("gas", ".126183", 0.140203333333),
        ("heat_pump", "-.3", -0.1),
        ("electric_resistance", ".3", 1 / 3),
    ]:
        c, s, n = cost(source, value)
        result = device_costs(c, SimpleNamespace(get=lambda _: s), n)["climate.a"]
        assert result["heat_cost_eur_per_kwh"] == pytest.approx(expected)
        assert result["actuation_allowed"] is False


@pytest.mark.parametrize(
    "attrs,reason",
    [
        ({"unit_of_measurement": "EUR/MWh"}, "price_unit"),
        ({"scope": "unknown"}, "price_scope"),
        ({"vat_included": False}, "VAT"),
    ],
)
def test_invalid_price_metadata(attrs, reason):
    c, s, n = cost(**attrs)
    assert (
        reason
        in device_costs(c, SimpleNamespace(get=lambda _: s), n)["climate.a"]["reason"]
    )


def test_stale_and_override():
    c, s, n = cost()
    c["device_economics"]["climate.a"]["price_entity"] = "sensor.override"
    s.last_updated = n - timedelta(hours=3)
    seen = []

    def get(entity):
        seen.append(entity)
        return s

    assert (
        device_costs(c, SimpleNamespace(get=get), n)["climate.a"]["reason"]
        == "price_stale"
    )
    assert seen == ["sensor.override"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flow_class", [HeatingControlConfigFlow, HeatingControlOptionsFlow]
)
async def test_add_edit_percent_save_reload(flow_class):
    flow = flow_class()
    flow._global_settings = {}
    flow._selected_climate_entities = ["climate.a"]

    # Stop at the next existing wizard step without creating entries or reloading HA.
    async def done(*args, **kwargs):
        return {"type": "done"}

    flow.async_step_add_schedule = done
    flow.async_step_configure_device_off_temps = done
    result = await flow.async_step_device_economics(
        {"heat_source": "gas", "efficiency_percent": 90}
    )
    assert result["type"] == "done"
    persisted = flow._global_settings["device_economics"]["climate.a"]
    assert persisted == {"heat_source": "gas", "efficiency": 0.9}
    reloaded = flow_class()
    reloaded._global_settings = flow._global_settings
    reloaded._selected_climate_entities = ["climate.a"]
    form = await reloaded.async_step_device_economics()
    defaults = {
        k.schema: k.default()
        for k in form["data_schema"].schema
        if k.default is not __import__("voluptuous").UNDEFINED
    }
    assert defaults["efficiency_percent"] == 90


@pytest.mark.asyncio
async def test_invalid_cop_stays_on_form():
    flow = HeatingControlConfigFlow()
    flow._global_settings = {}
    flow._selected_climate_entities = ["climate.a"]
    result = await flow.async_step_device_economics(
        {"heat_source": "heat_pump", "cop": 0}
    )
    assert result["errors"] == {"base": "invalid_economics"}
    assert flow._global_settings == {}


def test_scope_range_hhv_and_proxy():
    c, s, n = cost("heat_pump", ".3", lower_bound=0.2, upper_bound=0.4)
    c["device_economics"]["climate.a"]["cop_source"] = "midea_proxy_unverified"
    r = device_costs(c, SimpleNamespace(get=lambda _: s), n)["climate.a"]
    assert r["heat_cost_price_interval"] == pytest.approx([0.2 / 3, 0.4 / 3])
    assert r["cop_verified"] is False
    assert any("similar heat pump" in w for w in r["warnings"])
    c, s, n = cost(basis="LHV")
    assert (
        device_costs(c, SimpleNamespace(get=lambda _: s), n)["climate.a"]["reason"]
        == "gas_price_requires_HHV_basis"
    )


@pytest.mark.asyncio
async def test_coordinator_costs_do_not_change_decisions_or_commands(dummy_hass):
    from tests.test_calculate_heating_state import make_coordinator, base_schedule

    c = {
        "climate_devices": ["climate.a"],
        "automatic_heating_enabled": True,
        "schedules": [base_schedule("all", "00:00", "23:59", devices=["climate.a"])],
    }
    coordinator = make_coordinator(dummy_hass, c)
    before = coordinator._calculate_heating_state()
    c.update(migrate_config(c))
    c["device_economics"] = {"climate.a": {"heat_source": "heat_pump", "cop": 3}}
    after = coordinator._calculate_heating_state()
    assert after.device_decisions == before.device_decisions
    assert after.schedule_decisions == before.schedule_decisions
    coordinator._last_update_duration = None
    coordinator._timed_out_devices = set()
    coordinator._update_cycle_timed_out = False
    coordinator._control_issues = ()
    coordinator._unconfirmed_devices = ()
    enriched = coordinator._add_watchdog_diagnostics(after)
    assert enriched.device_decisions == before.device_decisions
    assert (
        enriched.diagnostics.thermal_costs["climate.a"]["reason"]
        == "price_entity_missing"
    )
    assert dummy_hass.services.calls == []


@pytest.mark.asyncio
async def test_options_final_save_preserves_disabled_devices_and_economics():
    from unittest.mock import patch

    flow = HeatingControlOptionsFlow()
    current = {
        "climate_devices": ["climate.a"],
        "disabled_devices": ["climate.a"],
        "device_economics": {"climate.a": {"heat_source": "gas", "efficiency": 0.9}},
        "schedules": [{"id": "one", "name": "Existing"}],
    }
    flow._config_entry = SimpleNamespace(options=current, data={})
    flow.hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_get_known_entry=lambda _: flow._config_entry
        )
    )
    flow.handler = "test"
    await flow.async_step_init({"automatic_heating_enabled": True})
    flow._selected_climate_entities = ["climate.a"]
    flow._device_off_temperatures = {}
    flow._pending_schedules = current["schedules"]
    result = await flow.async_step_manage_schedules({"action": "done"})
    assert result["data"]["disabled_devices"] == ["climate.a"]
    assert result["data"]["device_economics"] == current["device_economics"]
    assert result["data"]["schedules"] == current["schedules"]


@pytest.mark.parametrize("bad", [None, [], "invalid", 3])
def test_malformed_options_do_not_break_diagnostics(bad):
    c, s, n = cost()
    c["device_economics"] = bad
    r = device_costs(c, SimpleNamespace(get=lambda _: s), n)["climate.a"]
    assert r["status"] == "unavailable"
    assert r["actuation_allowed"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("use_options", [False, True])
async def test_real_migration_23_preserves_active_storage(use_options):
    from custom_components.heating_control import async_migrate_entry

    old = {
        "climate_devices": ["climate.a"],
        "disabled_devices": ["climate.a"],
        "schedules": [{"id": "one"}],
    }
    entry = SimpleNamespace(
        version=2,
        minor_version=3,
        data=old.copy(),
        options=old.copy() if use_options else {},
    )

    def update(entry, **kwargs):
        for k, v in kwargs.items():
            setattr(entry, k, v)

    hass = SimpleNamespace(config_entries=SimpleNamespace(async_update_entry=update))
    assert await async_migrate_entry(hass, entry)
    active = entry.options or entry.data
    assert entry.minor_version == 5
    assert active == migrate_config(old)
    assert await async_migrate_entry(hass, entry)
    assert (entry.options or entry.data) == active


@pytest.mark.asyncio
async def test_device_removal_prunes_models_and_new_device_unconfigured():
    flow = HeatingControlConfigFlow()
    flow._global_settings = {
        "device_economics": {
            "climate.removed": {"heat_source": "gas", "efficiency": 0.9}
        }
    }
    await flow.async_step_select_devices({"climate_devices": ["climate.new"]})
    assert flow._global_settings["device_economics"] == {}
    result = device_costs(
        {"climate_devices": ["climate.new"], **flow._global_settings},
        SimpleNamespace(get=lambda _: None),
    )
    assert result["climate.new"]["reason"] == "unconfigured_heat_source"


def test_normalized_units_and_negative_price_label():
    c, s, n = cost("heat_pump", "-.3", unit_of_measurement=" EUR / kWh ")
    result = device_costs(c, SimpleNamespace(get=lambda _: s), n)["climate.a"]
    assert result["negative_electricity_price"] is True
    assert result["heat_cost_eur_per_kwh"] == pytest.approx(-0.1)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [True, 0, 101, float("nan")])
async def test_percent_validation_rejects_bad_backend_input(bad):
    flow = HeatingControlConfigFlow()
    flow._global_settings = {}
    flow._selected_climate_entities = ["climate.a"]
    result = await flow.async_step_device_economics(
        {"heat_source": "gas", "efficiency_percent": bad}
    )
    assert result["errors"] == {"base": "invalid_economics"}


@pytest.mark.asyncio
async def test_override_can_be_cleared_on_edit():
    flow = HeatingControlConfigFlow()
    flow._global_settings = {
        "device_economics": {
            "climate.a": {
                "heat_source": "gas",
                "efficiency": 0.9,
                "price_entity": "sensor.override",
            }
        }
    }
    flow._selected_climate_entities = ["climate.a"]
    form = await flow.async_step_device_economics()
    schema = form["data_schema"]
    validated = schema({"heat_source": "gas", "efficiency_percent": 90})
    assert "price_entity" not in validated

    async def done():
        return {"type": "done"}

    flow.async_step_add_schedule = done
    await flow.async_step_device_economics(validated)
    assert "price_entity" not in flow._global_settings["device_economics"]["climate.a"]


def test_fixed_contract_static_expiry_and_unavailable():
    c, s, n = cost()
    s.last_updated = n - timedelta(days=30)
    r = device_costs(c, SimpleNamespace(get=lambda _: s), n)["climate.a"]
    assert r["status"] == "estimate"
    assert r["price_validity_status"] == "fixed_validity_unknown"
    c["price_policies"] = {
        "sensor.gas_price": {
            "mode": "fixed_declared",
            "valid_until": (n - timedelta(days=1)).isoformat(),
        }
    }
    assert (
        device_costs(c, SimpleNamespace(get=lambda _: s), n)["climate.a"]["reason"]
        == "price_fixed_expired"
    )
    s.state = "unavailable"
    assert (
        device_costs(c, SimpleNamespace(get=lambda _: s), n)["climate.a"]["status"]
        == "unavailable"
    )


def test_actual_ha_state_fixed_model_and_untrusted_tariff_attribute():
    from homeassistant.core import State

    c, _, n = cost()
    state = State(
        "sensor.gas_price",
        "0.126183",
        {
            "unit_of_measurement": "EUR/kWh",
            "price_scope": "variable_all_in",
            "estimated": True,
            "price_min": 0.112683,
            "price_max": 0.126183,
        },
        last_updated=n - timedelta(days=30),
        last_changed=n - timedelta(days=30),
    )
    r = device_costs(c, SimpleNamespace(get=lambda _: state), n)["climate.a"]
    assert r["status"] == "estimate"
    assert r["price_policy_legacy_fallback"] is True
    c["device_economics"]["climate.a"]["price_entity"] = "sensor.custom"
    state = State(
        "sensor.custom",
        ".3",
        {
            "unit_of_measurement": "EUR/kWh",
            "scope": "variable_all_in",
            "tariff_type": "fixed",
        },
        last_updated=n - timedelta(days=30),
    )
    assert (
        device_costs(c, SimpleNamespace(get=lambda _: state), n)["climate.a"]["reason"]
        == "price_stale"
    )
