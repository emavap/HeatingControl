"""Master-off must route through the single writer, not a direct service bypass."""

from types import SimpleNamespace

import pytest

from custom_components.heating_control.controller import ClimateController
from custom_components.heating_control.coordinator import HeatingControlCoordinator
from custom_components.heating_control.models import DeviceDecision
from tests.conftest import DummyHass, DummyState
from tests.test_climate_controller import make_controller


# ---------------------------------------------------------------- controller
@pytest.mark.asyncio
async def test_master_off_honors_frost_off_temperature(dummy_hass, no_sleep):
    e = "climate.gas"
    dummy_hass.states.set(
        e,
        DummyState("heat", {"hvac_modes": ["heat", "off"], "min_temp": 5, "max_temp": 30, "temperature": 21}),
    )
    c = make_controller(dummy_hass, device_off_temperatures={e: 10.0})
    await c.async_master_off([e])
    calls = dummy_hass.services.calls
    assert not any(cal["data"].get("hvac_mode") == "off" for cal in calls)
    assert any(
        cal["service"] == "set_temperature" and cal["data"].get("temperature") == 10.0
        for cal in calls
    )


@pytest.mark.asyncio
async def test_master_off_sends_hvac_off_for_normal_device(dummy_hass, no_sleep):
    e = "climate.airco"
    dummy_hass.states.set(e, DummyState("heat", {"hvac_modes": ["heat", "off"], "temperature": 21}))
    c = make_controller(dummy_hass)
    await c.async_master_off([e])
    assert any(
        cal["service"] == "set_hvac_mode" and cal["data"].get("hvac_mode") == "off"
        for cal in dummy_hass.services.calls
    )


@pytest.mark.asyncio
async def test_master_off_forces_off_even_when_history_says_off(dummy_hass, no_sleep):
    e = "climate.test"
    dummy_hass.states.set(e, DummyState("off", {"hvac_modes": ["heat", "off"], "temperature": 21}))
    c = make_controller(dummy_hass)
    await c.async_apply([DeviceDecision(e, False, (), "off", None, None)])
    dummy_hass.services.calls.clear()
    # Device was manually turned on after our last off command.
    dummy_hass.states.set(e, DummyState("heat", {"hvac_modes": ["heat", "off"], "temperature": 21}))
    await c.async_master_off([e])
    assert any(
        cal["service"] == "set_hvac_mode" and cal["data"].get("hvac_mode") == "off"
        for cal in dummy_hass.services.calls
    )


@pytest.mark.asyncio
async def test_master_off_revokes_pending_retry_authority(dummy_hass, no_sleep):
    e = "climate.test"
    dummy_hass.states.set(e, DummyState("heat", {"hvac_modes": ["heat", "off"], "temperature": 21}))
    c = make_controller(dummy_hass)
    c._observation_generations[e] = 1
    c._unconfirmed_devices.add(e)
    await c.async_master_off([e])
    assert c._observation_generations[e] != 1
    assert e not in c._unconfirmed_devices


# ---------------------------------------------------------------- coordinator
@pytest.mark.asyncio
async def test_master_disable_routes_through_controller_and_keeps_disabled_off(no_sleep):
    config = {
        "automatic_heating_enabled": True,
        "climate_devices": ["climate.gas", "climate.airco", "climate.disabled"],
        "disabled_devices": ["climate.disabled"],
        "device_off_temperatures": {"climate.gas": 10.0},
    }
    hass = DummyHass({
        "climate.gas": DummyState("heat", {"hvac_modes": ["heat", "off"], "min_temp": 5, "max_temp": 30, "temperature": 21}),
        "climate.airco": DummyState("heat", {"hvac_modes": ["heat", "off"], "temperature": 21}),
        "climate.disabled": DummyState("heat", {"hvac_modes": ["heat", "off"], "temperature": 21}),
    })
    updates = []
    hass.config_entries = SimpleNamespace(async_update_entry=lambda entry, **kw: updates.append(kw))
    created = []
    hass.async_create_task = created.append  # capture the background refresh coroutine

    coord = HeatingControlCoordinator.__new__(HeatingControlCoordinator)
    coord.hass = hass
    coord.config_entry = SimpleNamespace(options=None, data=config, entry_id="e1")
    coord._controller = ClimateController(
        hass, settle_seconds=0, final_settle=0, device_off_temperatures={"climate.gas": 10.0}
    )
    coord._soft_update_count = 0
    coord._force_update = False

    await coord.async_set_master_enabled(False)

    calls = hass.services.calls
    # Frost gas: set to its off temperature, never hvac "off".
    assert not any(
        c["data"].get("entity_id") == "climate.gas" and c["data"].get("hvac_mode") == "off"
        for c in calls
    )
    assert any(
        c["data"].get("entity_id") == "climate.gas" and c["data"].get("temperature") == 10.0
        for c in calls
    )
    # Normal AND disabled devices are turned off (existing master semantics).
    for e in ("climate.airco", "climate.disabled"):
        assert any(
            c["data"].get("entity_id") == e and c["data"].get("hvac_mode") == "off"
            for c in calls
        )

    for coro in created:
        coro.close()
