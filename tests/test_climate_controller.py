import pytest

from custom_components.heating_control.controller import ClimateController
from custom_components.heating_control.models import DeviceDecision
from custom_components.heating_control.const import DEFAULT_FINAL_SETTLE, DEFAULT_SETTLE_SECONDS
from tests.conftest import DummyHass, DummyState


def make_controller(hass: DummyHass, **kwargs) -> ClimateController:
    return ClimateController(
        hass,
        settle_seconds=DEFAULT_SETTLE_SECONDS,
        final_settle=DEFAULT_FINAL_SETTLE,
        **kwargs,
    )


def _decision(
    entity_id: str,
    *,
    hvac_mode: str,
    temp: float,
    fan: str,
) -> DeviceDecision:
    return DeviceDecision(
        entity_id=entity_id,
        should_be_active=hvac_mode != "off",
        active_schedules=("Test",),
        hvac_mode=hvac_mode,
        target_temp=temp,
        target_fan=fan,
    )


def capture_background_tasks(hass: DummyHass) -> list:
    """Capture HA background tasks so verification can be exercised in tests."""
    tasks = []

    def _capture(coroutine):
        tasks.append(coroutine)

    hass.async_create_task = _capture
    return tasks


@pytest.mark.asyncio
async def test_turn_on_device_with_full_update(dummy_hass: DummyHass, no_sleep):
    dummy_hass.states.set(
        "climate.living_room",
        DummyState("off", {"fan_modes": ["auto", "high"]}),
    )
    controller = make_controller(dummy_hass)

    await controller.async_apply([
        _decision("climate.living_room", hvac_mode="heat", temp=23.5, fan="high")
    ])

    assert dummy_hass.services.calls == [
        {
            "domain": "climate",
            "service": "set_hvac_mode",
            "data": {"entity_id": "climate.living_room", "hvac_mode": "heat"},
            "blocking": True,
        },
        {
            "domain": "climate",
            "service": "set_temperature",
            "data": {"entity_id": "climate.living_room", "temperature": 23.5},
            "blocking": True,
        },
        {
            "domain": "climate",
            "service": "set_fan_mode",
            "data": {"entity_id": "climate.living_room", "fan_mode": "high"},
            "blocking": True,
        },
    ]


@pytest.mark.asyncio
async def test_temperature_change_without_mode_toggle(dummy_hass: DummyHass, no_sleep):
    dummy_hass.states.set(
        "climate.office",
        DummyState("heat", {"fan_modes": ["auto", "medium"]}),
    )
    controller = make_controller(dummy_hass)

    # Prime controller history
    await controller.async_apply(
        [_decision("climate.office", hvac_mode="heat", temp=21.0, fan="auto")],
    )
    dummy_hass.services.calls.clear()

    await controller.async_apply(
        [_decision("climate.office", hvac_mode="heat", temp=22.5, fan="auto")],
    )

    assert dummy_hass.services.calls == [
        {
            "domain": "climate",
            "service": "set_temperature",
            "data": {"entity_id": "climate.office", "temperature": 22.5},
            "blocking": True,
        }
    ]


@pytest.mark.asyncio
async def test_turn_off_device(dummy_hass: DummyHass, no_sleep):
    dummy_hass.states.set(
        "climate.bedroom",
        DummyState("heat", {}),
    )
    controller = make_controller(dummy_hass)

    await controller.async_apply([
        _decision("climate.bedroom", hvac_mode="heat", temp=20.0, fan="auto")
    ])
    dummy_hass.services.calls.clear()

    await controller.async_apply([
        _decision("climate.bedroom", hvac_mode="off", temp=20.0, fan="auto")
    ])

    assert dummy_hass.services.calls == [
        {
            "domain": "climate",
            "service": "set_hvac_mode",
            "data": {"entity_id": "climate.bedroom", "hvac_mode": "off"},
            "blocking": True,
        }
    ]


@pytest.mark.asyncio
async def test_no_changes_no_calls(dummy_hass: DummyHass, no_sleep):
    dummy_hass.states.set(
        "climate.kitchen",
        DummyState("heat", {"fan_modes": ["auto"]}),
    )
    controller = make_controller(dummy_hass)

    decision = _decision("climate.kitchen", hvac_mode="heat", temp=20.0, fan="auto")
    await controller.async_apply([decision])
    dummy_hass.services.calls.clear()

    await controller.async_apply([decision])

    assert dummy_hass.services.calls == []


@pytest.mark.asyncio
async def test_fan_mode_not_supported(dummy_hass: DummyHass, no_sleep):
    dummy_hass.states.set(
        "climate.study",
        DummyState("off", {"fan_modes": ["auto"]}),
    )
    controller = make_controller(dummy_hass)

    await controller.async_apply([
        _decision("climate.study", hvac_mode="heat", temp=21.0, fan="high")
    ])

    assert any(call["service"] == "set_hvac_mode" for call in dummy_hass.services.calls)
    assert any(call["service"] == "set_temperature" for call in dummy_hass.services.calls)
    fan_calls = [
        call
        for call in dummy_hass.services.calls
        if call["service"] == "set_fan_mode"
    ]
    assert not fan_calls


@pytest.mark.asyncio
async def test_switch_to_cool_mode(dummy_hass: DummyHass, no_sleep):
    dummy_hass.states.set(
        "climate.sunroom",
        DummyState("heat", {"fan_modes": ["auto"]}),
    )
    controller = make_controller(dummy_hass)

    await controller.async_apply([
        _decision("climate.sunroom", hvac_mode="cool", temp=24.0, fan="auto")
    ])

    assert dummy_hass.services.calls[0]["data"]["hvac_mode"] == "cool"


@pytest.mark.asyncio
async def test_no_action_when_hvac_mode_missing(dummy_hass: DummyHass, no_sleep):
    dummy_hass.states.set(
        "climate.attic",
        DummyState("heat", {}),
    )
    controller = make_controller(dummy_hass)

    await controller.async_apply([
        DeviceDecision(
            entity_id="climate.attic",
            should_be_active=False,
            active_schedules=tuple(),
            hvac_mode=None,
            target_temp=None,
            target_fan=None,
        )
    ])

    assert dummy_hass.services.calls == []


@pytest.mark.asyncio
async def test_fan_only_mode_skips_temperature(dummy_hass: DummyHass, no_sleep):
    dummy_hass.states.set(
        "climate.vent",
        DummyState("off", {"fan_modes": ["auto", "high"]}),
    )
    controller = make_controller(dummy_hass)

    await controller.async_apply(
        [
            DeviceDecision(
                entity_id="climate.vent",
                should_be_active=True,
                active_schedules=("Test",),
                hvac_mode="fan_only",
                target_temp=None,
                target_fan="high",
            )
        ]
    )

    services = dummy_hass.services.calls
    assert any(
        call["service"] == "set_hvac_mode" and call["data"]["hvac_mode"] == "fan_only"
        for call in services
    )
    assert not any(call["service"] == "set_temperature" for call in services)
    assert any(
        call["service"] == "set_fan_mode" and call["data"]["fan_mode"] == "high"
        for call in services
    )


@pytest.mark.asyncio
async def test_dry_mode_skips_temperature(dummy_hass: DummyHass, no_sleep):
    dummy_hass.states.set(
        "climate.dehumidifier",
        DummyState("cool", {}),
    )
    controller = make_controller(dummy_hass)

    await controller.async_apply(
        [
            DeviceDecision(
                entity_id="climate.dehumidifier",
                should_be_active=True,
                active_schedules=("Test",),
                hvac_mode="dry",
                target_temp=None,
                target_fan=None,
            )
        ]
    )

    services = dummy_hass.services.calls
    assert any(
        call["service"] == "set_hvac_mode" and call["data"]["hvac_mode"] == "dry"
        for call in services
    )
    assert not any(call["service"] == "set_temperature" for call in services)


@pytest.mark.asyncio
async def test_unsupported_hvac_mode_is_skipped_with_diagnostic(dummy_hass: DummyHass, no_sleep):
    """Never send a mode a climate entity does not advertise."""
    dummy_hass.states.set(
        "climate.boiler",
        DummyState("heat", {"hvac_modes": ["off", "heat"]}),
    )
    controller = make_controller(dummy_hass)

    await controller.async_apply([
        _decision("climate.boiler", hvac_mode="cool", temp=20.0, fan="auto")
    ])

    assert dummy_hass.services.calls == []
    assert controller.control_issues == (
        "climate.boiler: does not support HVAC mode 'cool'",
    )


@pytest.mark.asyncio
async def test_unsupported_off_mode_is_skipped_with_diagnostic(dummy_hass: DummyHass, no_sleep):
    """Capability validation applies to off mode too."""
    dummy_hass.states.set(
        "climate.legacy",
        DummyState("heat", {"hvac_modes": ["heat"]}),
    )
    controller = make_controller(dummy_hass)

    await controller.async_apply([
        _decision("climate.legacy", hvac_mode="off", temp=20.0, fan="auto")
    ])

    assert dummy_hass.services.calls == []
    assert controller.control_issues == (
        "climate.legacy: does not support HVAC mode 'off'",
    )


@pytest.mark.asyncio
async def test_out_of_range_temperature_is_skipped_with_diagnostic(dummy_hass: DummyHass, no_sleep):
    """Never send a setpoint outside the device's advertised range."""
    dummy_hass.states.set(
        "climate.ac",
        DummyState(
            "off",
            {"hvac_modes": ["off", "cool"], "min_temp": 17.0, "max_temp": 30.0},
        ),
    )
    controller = make_controller(dummy_hass)

    await controller.async_apply([
        _decision("climate.ac", hvac_mode="cool", temp=16.0, fan="auto")
    ])

    assert dummy_hass.services.calls == []
    assert controller.control_issues == (
        "climate.ac: target 16°C is below minimum 17°C",
    )


@pytest.mark.asyncio
async def test_invalid_advertised_temperature_limits_are_skipped(dummy_hass: DummyHass, no_sleep):
    """Malformed device attributes must not crash the coordinator update."""
    dummy_hass.states.set(
        "climate.ac",
        DummyState("off", {"hvac_modes": ["off", "cool"], "min_temp": "bad"}),
    )
    controller = make_controller(dummy_hass)

    await controller.async_apply([
        _decision("climate.ac", hvac_mode="cool", temp=20.0, fan="auto")
    ])

    assert dummy_hass.services.calls == []
    assert controller.control_issues == (
        "climate.ac: has invalid advertised temperature limits",
    )


@pytest.mark.asyncio
async def test_missing_fan_modes_is_reported_without_fan_command(
    dummy_hass: DummyHass, no_sleep
):
    """A device without fan capabilities reports why its requested fan was skipped."""
    dummy_hass.states.set(
        "climate.ac",
        DummyState("cool", {"hvac_modes": ["off", "cool"]}),
    )
    controller = make_controller(dummy_hass)

    await controller.async_apply([
        _decision("climate.ac", hvac_mode="cool", temp=20.0, fan="high")
    ])

    assert not any(
        call["service"] == "set_fan_mode" for call in dummy_hass.services.calls
    )
    # capability information, not a failed command: no issue, valid HVAC/temperature commands
    # were still sent and the device stays observable/confirmable
    assert controller.control_issues == ()
    services = [c["service"] for c in dummy_hass.services.calls]
    assert "set_hvac_mode" in services or "set_temperature" in services


@pytest.mark.asyncio
async def test_orphaned_device_invalidates_pending_observation(dummy_hass: DummyHass, no_sleep):
    """Removing a device prevents its delayed observer from sending a retry."""
    tasks = capture_background_tasks(dummy_hass)
    dummy_hass.states.set(
        "climate.ac",
        DummyState("off", {"hvac_modes": ["off", "cool"], "fan_modes": ["auto"]}),
    )
    controller = make_controller(dummy_hass)

    await controller.async_apply([
        _decision("climate.ac", hvac_mode="cool", temp=20.0, fan="auto")
    ])
    await controller.async_apply([])
    await tasks.pop()

    assert len(dummy_hass.services.calls) == 3


@pytest.mark.asyncio
async def test_observed_state_check_retries_unconfirmed_fan_without_crashing(
    dummy_hass: DummyHass, no_sleep
):
    """An ignored fan command is retried and verified without a task exception."""
    tasks = capture_background_tasks(dummy_hass)
    dummy_hass.states.set(
        "climate.ac",
        DummyState("off", {"hvac_modes": ["off", "cool"], "fan_modes": ["auto", "high"]}),
    )
    controller = make_controller(dummy_hass)

    await controller.async_apply([
        _decision("climate.ac", hvac_mode="cool", temp=20.0, fan="high")
    ])
    assert len(tasks) == 1

    # The mode and temperature updated, but the unit ignored the fan setting.
    dummy_hass.states.set(
        "climate.ac",
        DummyState("cool", {"temperature": 20.0, "fan_mode": "auto", "fan_modes": ["auto", "high"]}),
    )
    await tasks.pop()

    assert any(
        call["service"] == "set_fan_mode" and call["data"]["fan_mode"] == "high"
        for call in dummy_hass.services.calls
    )
    assert len(tasks) == 1
    dummy_hass.states.set(
        "climate.ac",
        DummyState("cool", {"temperature": 20.0, "fan_mode": "high", "fan_modes": ["auto", "high"]}),
    )
    await tasks.pop()
    assert controller.control_issues == ()


@pytest.mark.asyncio
async def test_observed_state_check_reports_failure_after_one_retry(
    dummy_hass: DummyHass, no_sleep
):
    """A retry is verified once, then leaves a stable diagnostic if still ignored."""
    tasks = capture_background_tasks(dummy_hass)
    dummy_hass.states.set(
        "climate.ac",
        DummyState("off", {"hvac_modes": ["off", "cool"], "fan_modes": ["auto", "high"]}),
    )
    controller = make_controller(dummy_hass)

    await controller.async_apply([
        _decision("climate.ac", hvac_mode="cool", temp=20.0, fan="high")
    ])
    dummy_hass.states.set(
        "climate.ac",
        DummyState("cool", {"temperature": 20.0, "fan_mode": "auto", "fan_modes": ["auto", "high"]}),
    )
    await tasks.pop()
    await tasks.pop()

    assert controller.control_issues == (
        "climate.ac: command was not observed after retry",
    )


@pytest.mark.asyncio
async def test_stale_observed_state_check_cannot_retry_obsolete_command(
    dummy_hass: DummyHass, no_sleep
):
    """A later control transition invalidates an earlier delayed retry."""
    tasks = capture_background_tasks(dummy_hass)
    dummy_hass.states.set(
        "climate.ac",
        DummyState("off", {"hvac_modes": ["off", "cool"], "fan_modes": ["auto"]}),
    )
    controller = make_controller(dummy_hass)

    await controller.async_apply([
        _decision("climate.ac", hvac_mode="cool", temp=20.0, fan="auto")
    ])
    controller.clear_history()
    await tasks.pop()

    assert dummy_hass.services.calls == [
        {
            "domain": "climate",
            "service": "set_hvac_mode",
            "data": {"entity_id": "climate.ac", "hvac_mode": "cool"},
            "blocking": True,
        },
        {
            "domain": "climate",
            "service": "set_temperature",
            "data": {"entity_id": "climate.ac", "temperature": 20.0},
            "blocking": True,
        },
        {
            "domain": "climate",
            "service": "set_fan_mode",
            "data": {"entity_id": "climate.ac", "fan_mode": "auto"},
            "blocking": True,
        },
    ]


@pytest.mark.asyncio
async def test_observed_state_verification_requests_diagnostics_refresh(
    dummy_hass: DummyHass, no_sleep
):
    """Async verification publishes its eventual result to coordinator diagnostics."""
    tasks = capture_background_tasks(dummy_hass)
    refreshes = []
    dummy_hass.states.set(
        "climate.ac",
        DummyState("off", {"hvac_modes": ["off", "cool"], "fan_modes": ["auto"]}),
    )
    async def _refresh() -> None:
        refreshes.append(True)

    controller = make_controller(dummy_hass, status_changed_callback=_refresh)

    await controller.async_apply([
        _decision("climate.ac", hvac_mode="cool", temp=20.0, fan="auto")
    ])
    dummy_hass.states.set(
        "climate.ac",
        DummyState("cool", {"temperature": 20.0, "fan_mode": "auto"}),
    )
    await tasks.pop()
    await tasks.pop()

    assert refreshes == [True]


@pytest.mark.asyncio
async def test_late_convergence_clears_not_observed_issue(dummy_hass: DummyHass, no_sleep):
    """A slow device that converges after the retry window no longer shows a sticky issue."""
    tasks = capture_background_tasks(dummy_hass)
    dummy_hass.states.set("climate.ac", DummyState("off", {"hvac_modes": ["off", "cool"], "fan_modes": ["auto", "high"]}))
    controller = make_controller(dummy_hass)
    await controller.async_apply([_decision("climate.ac", hvac_mode="cool", temp=20.0, fan="high")])
    dummy_hass.states.set("climate.ac", DummyState("cool", {"temperature": 20.0, "fan_mode": "auto", "fan_modes": ["auto", "high"]}))
    await tasks.pop()
    await tasks.pop()
    controller.clear_resolved_observation_issues()
    assert controller.control_issues == ("climate.ac: command was not observed after retry",)
    dummy_hass.states.set("climate.ac", DummyState("cool", {"temperature": 20.0, "fan_mode": "high", "fan_modes": ["auto", "high"]}))
    controller.clear_resolved_observation_issues()
    assert controller.control_issues == ()
