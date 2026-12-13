"""Offline counterexamples, not an EMS emulator or proof of incident cause."""
import pytest
from tests.conftest import DummyState
from tests.test_climate_controller import make_controller, capture_background_tasks, _decision

ENTITY = "climate.thermostat_hc1"


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["delayed_feedback", "mode_sensitive_acceptance", "lost_first_publish"])
async def test_same_retry_trace_has_three_distinct_causes(dummy_hass, no_sleep, monkeypatch, cause):
    tasks = capture_background_tasks(dummy_hass)
    dummy_hass.states.set(ENTITY, DummyState("heat", {"temperature": 19.0}))
    controller = make_controller(dummy_hass)
    controller._update_device_history(ENTITY, "heat", 19.0, None, True)
    calls = dummy_hass.services.calls
    original_call = dummy_hass.services.async_call
    accepted = []
    mode_written = False
    temperature_publishes = 0

    async def transport(domain, service, data, blocking=False):
        nonlocal mode_written, temperature_publishes
        await original_call(domain, service, data, blocking=blocking)
        if service == "set_hvac_mode":
            mode_written = True
        if service == "set_temperature":
            temperature_publishes += 1
            accepts = (cause == "delayed_feedback"
                       or cause == "mode_sensitive_acceptance" and mode_written
                       or cause == "lost_first_publish" and temperature_publishes > 1)
            if accepts:
                accepted.append(data["temperature"])
            if cause != "delayed_feedback" and accepts:
                dummy_hass.states.set(ENTITY, DummyState("heat", {"temperature": 17.0}))

    monkeypatch.setattr(dummy_hass.services, "async_call", transport)
    await controller.async_apply([_decision(ENTITY, hvac_mode="heat", temp=17.0, fan=None)])
    assert [c["service"] for c in calls] == ["set_temperature"]
    assert accepted == ([17.0] if cause == "delayed_feedback" else [])
    assert dummy_hass.states.get(ENTITY).attributes["temperature"] == 19.0

    # Advance only the captured verification coroutine; no wall-clock waits.
    await tasks.pop(0)
    assert [c["service"] for c in calls] == ["set_temperature", "set_hvac_mode", "set_temperature"]
    if cause == "delayed_feedback":
        # Original accepted command's feedback arrives AFTER the retry. This
        # does not mean the retry was responsible for the observed success.
        dummy_hass.states.set(ENTITY, DummyState("heat", {"temperature": accepted[0]}))
    await tasks.pop(0)
    assert not tasks
    assert controller.control_issues == ()
    assert controller.unconfirmed_devices == ()


@pytest.mark.asyncio
async def test_late_feedback_before_check_needs_no_mode_write(dummy_hass, no_sleep):
    tasks = capture_background_tasks(dummy_hass)
    dummy_hass.states.set(ENTITY, DummyState("heat", {"temperature": 19.0}))
    controller = make_controller(dummy_hass)
    controller._update_device_history(ENTITY, "heat", 19.0, None, True)
    await controller.async_apply([_decision(ENTITY, hvac_mode="heat", temp=17.0, fan=None)])
    dummy_hass.states.set(ENTITY, DummyState("heat", {"temperature": 17.0}))
    await tasks.pop(0)
    assert [c["service"] for c in dummy_hass.services.calls] == ["set_temperature"]
    assert controller.control_issues == ()
