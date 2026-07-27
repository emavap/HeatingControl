from types import SimpleNamespace

from custom_components.heating_control.const import DEFAULT_FINAL_SETTLE, DEFAULT_SETTLE_SECONDS
from custom_components.heating_control.controller import ClimateController
from custom_components.heating_control.coordinator import HeatingControlCoordinator
from custom_components.heating_control.models import (
    DiagnosticsSnapshot,
    HeatingStateSnapshot,
    ScheduleDecision,
)
from tests.conftest import DummyHass


def make_coordinator() -> HeatingControlCoordinator:
    coordinator = HeatingControlCoordinator.__new__(HeatingControlCoordinator)
    coordinator.hass = DummyHass()
    coordinator.config_entry = SimpleNamespace(options=None, data={})
    coordinator._controller = ClimateController(
        coordinator.hass,
        settle_seconds=DEFAULT_SETTLE_SECONDS,
        final_settle=DEFAULT_FINAL_SETTLE,
    )
    coordinator._previous_schedule_states = None
    coordinator._previous_presence_state = None
    coordinator._previous_outdoor_temp_state = None
    coordinator._force_update = False
    return coordinator


def snapshot(
    *,
    anyone_home: bool,
    schedule_states: dict[str, bool],
    outdoor_temp_state: str = "mild",
) -> HeatingStateSnapshot:
    schedule_decisions = {
        schedule_id: ScheduleDecision(
            schedule_id=schedule_id,
            name=schedule_id.title(),
            start_time="00:00",
            end_time="23:59",
            hvac_mode="heat",
            hvac_mode_home="heat",
            hvac_mode_away=None,
            only_when_home=True,
            enabled=True,
            is_active=is_active,
            in_time_window=True,
            presence_ok=True,
            temp_condition="always",
            temp_condition_met=True,
            device_count=0,
            devices=(),
            schedule_device_trackers=(),
            target_temp=20.0,
            target_temp_home=20.0,
            target_temp_away=None,
            target_fan="auto",
        )
        for schedule_id, is_active in schedule_states.items()
    }

    diagnostics = DiagnosticsSnapshot(
        now_time="00:00",
        tracker_states={"device_tracker.test": anyone_home},
        trackers_home=int(anyone_home),
        trackers_total=1,
        auto_heating_enabled=True,
        schedule_count=len(schedule_states),
        active_schedules=sum(schedule_states.values()),
        active_devices=0,
        outdoor_temp_state=outdoor_temp_state,
    )

    return HeatingStateSnapshot(
        everyone_away=not anyone_home,
        anyone_home=anyone_home,
        schedule_decisions=schedule_decisions,
        device_decisions={},
        diagnostics=diagnostics,
    )


def test_force_update_flag():
    """Force update should apply control but NOT reset history (to avoid UI delays)."""
    coordinator = make_coordinator()
    coordinator._force_update = True
    result = coordinator._detect_state_transitions(
        snapshot(anyone_home=True, schedule_states={})
    )

    # Force update returns (True, False) - apply but don't reset history
    assert result == (True, False)
    assert coordinator._force_update is False


def test_first_run_triggers_update():
    """First run should apply control AND reset history (fresh start)."""
    coordinator = make_coordinator()

    result = coordinator._detect_state_transitions(
        snapshot(anyone_home=True, schedule_states={})
    )
    # First run returns (True, True) - apply and reset history
    assert result == (True, True)


def test_presence_change_detected():
    """Presence change should apply control AND reset history (override manual changes)."""
    coordinator = make_coordinator()
    # Previous state: (is_active, hvac_mode, target_temp, target_fan)
    coordinator._previous_schedule_states = {"morning": (False, "heat", 20.0, "auto")}
    coordinator._previous_presence_state = False

    result = coordinator._detect_state_transitions(
        snapshot(anyone_home=True, schedule_states={"morning": False})
    )
    # Presence change returns (True, True) - apply and reset history
    assert result == (True, True)


def test_schedule_activation_detected():
    """Schedule activation should apply control AND reset history (override manual changes)."""
    coordinator = make_coordinator()
    # Previous state: (is_active, hvac_mode, target_temp, target_fan)
    coordinator._previous_schedule_states = {"morning": (False, "heat", 20.0, "auto")}
    coordinator._previous_presence_state = True

    result = coordinator._detect_state_transitions(
        snapshot(anyone_home=True, schedule_states={"morning": True})
    )
    # Schedule activation returns (True, True) - apply and reset history
    assert result == (True, True)


def test_schedule_removed_detected():
    """Schedule removal should apply control AND reset history (override manual changes)."""
    coordinator = make_coordinator()
    # Previous state: (is_active, hvac_mode, target_temp, target_fan)
    coordinator._previous_schedule_states = {"morning": (True, "heat", 20.0, "auto")}
    coordinator._previous_presence_state = True

    result = coordinator._detect_state_transitions(
        snapshot(anyone_home=True, schedule_states={})
    )
    # Schedule removal returns (True, True) - apply and reset history
    assert result == (True, True)


def test_no_changes_returns_false():
    """No changes should not apply control and not reset history."""
    coordinator = make_coordinator()
    # Previous state: (is_active, hvac_mode, target_temp, target_fan)
    coordinator._previous_schedule_states = {"morning": (False, "heat", 20.0, "auto")}
    coordinator._previous_presence_state = False

    result = coordinator._detect_state_transitions(
        snapshot(anyone_home=False, schedule_states={"morning": False})
    )
    # No changes returns (False, False) - don't apply, don't reset
    assert result == (False, False)


def test_outdoor_sensor_outage_does_not_reapply_retained_band():
    """An outage reports unavailable without reapplying unchanged schedules."""
    coordinator = make_coordinator()
    coordinator._previous_schedule_states = {"morning": (True, "heat", 20.0, "auto")}
    coordinator._previous_presence_state = True
    coordinator._previous_outdoor_temp_state = "cold"
    coordinator._previous_outdoor_temp_status = "cold"

    result = coordinator._detect_state_transitions(
        snapshot(
            anyone_home=True,
            schedule_states={"morning": True},
            outdoor_temp_state="unavailable",
        )
    )

    assert result == (False, False)


def test_outdoor_sensor_recovery_to_retained_band_does_not_reapply():
    """Recovery to the retained band must preserve manual HVAC adjustments."""
    coordinator = make_coordinator()
    coordinator._previous_schedule_states = {"morning": (True, "heat", 20.0, "auto")}
    coordinator._previous_presence_state = True
    coordinator._previous_outdoor_temp_state = "cold"
    coordinator._previous_outdoor_temp_status = "unavailable"

    result = coordinator._detect_state_transitions(
        snapshot(
            anyone_home=True,
            schedule_states={"morning": True},
            outdoor_temp_state="cold",
        )
    )

    assert result == (False, False)


def test_outdoor_sensor_recovery_to_new_band_reapplies_control():
    """Recovery to a different band must apply the changed schedule policy."""
    coordinator = make_coordinator()
    coordinator._previous_schedule_states = {"morning": (True, "heat", 20.0, "auto")}
    coordinator._previous_presence_state = True
    coordinator._previous_outdoor_temp_state = "cold"
    coordinator._previous_outdoor_temp_status = "unavailable"

    result = coordinator._detect_state_transitions(
        snapshot(
            anyone_home=True,
            schedule_states={"morning": True},
            outdoor_temp_state="mild",
        )
    )

    assert result == (True, True)


def test_temperature_change_detected():
    """Test that temperature change triggers state transition for active schedules."""
    coordinator = make_coordinator()
    # Previous state: active schedule with temp=20.0
    coordinator._previous_schedule_states = {"morning": (True, "heat", 20.0, "auto")}
    coordinator._previous_presence_state = True

    # Create snapshot with different temperature (21.0)
    schedule_decisions = {
        "morning": ScheduleDecision(
            schedule_id="morning",
            name="Morning",
            start_time="00:00",
            end_time="23:59",
            hvac_mode="heat",
            hvac_mode_home="heat",
            hvac_mode_away=None,
            only_when_home=True,
            enabled=True,
            is_active=True,
            in_time_window=True,
            presence_ok=True,
            temp_condition="always",
            temp_condition_met=True,
            device_count=0,
            devices=(),
            schedule_device_trackers=(),
            target_temp=21.0,  # Changed from 20.0
            target_temp_home=21.0,
            target_temp_away=None,
            target_fan="auto",
        )
    }
    diagnostics = DiagnosticsSnapshot(
        now_time="00:00",
        tracker_states={"device_tracker.test": True},
        trackers_home=1,
        trackers_total=1,
        auto_heating_enabled=True,
        schedule_count=1,
        active_schedules=1,
        active_devices=0,
    )
    snap = HeatingStateSnapshot(
        everyone_away=False,
        anyone_home=True,
        schedule_decisions=schedule_decisions,
        device_decisions={},
        diagnostics=diagnostics,
    )

    # Temperature change returns (True, True) - apply and reset history
    assert coordinator._detect_state_transitions(snap) == (True, True)


def test_hvac_mode_change_detected():
    """Test that HVAC mode change triggers state transition for active schedules."""
    coordinator = make_coordinator()
    # Previous state: active schedule with heat mode
    coordinator._previous_schedule_states = {"morning": (True, "heat", 20.0, "auto")}
    coordinator._previous_presence_state = True

    # Create snapshot with different HVAC mode (cool)
    schedule_decisions = {
        "morning": ScheduleDecision(
            schedule_id="morning",
            name="Morning",
            start_time="00:00",
            end_time="23:59",
            hvac_mode="cool",  # Changed from "heat"
            hvac_mode_home="cool",
            hvac_mode_away=None,
            only_when_home=True,
            enabled=True,
            is_active=True,
            in_time_window=True,
            presence_ok=True,
            temp_condition="always",
            temp_condition_met=True,
            device_count=0,
            devices=(),
            schedule_device_trackers=(),
            target_temp=20.0,
            target_temp_home=20.0,
            target_temp_away=None,
            target_fan="auto",
        )
    }
    diagnostics = DiagnosticsSnapshot(
        now_time="00:00",
        tracker_states={"device_tracker.test": True},
        trackers_home=1,
        trackers_total=1,
        auto_heating_enabled=True,
        schedule_count=1,
        active_schedules=1,
        active_devices=0,
    )
    snap = HeatingStateSnapshot(
        everyone_away=False,
        anyone_home=True,
        schedule_decisions=schedule_decisions,
        device_decisions={},
        diagnostics=diagnostics,
    )

    # HVAC mode change returns (True, True) - apply and reset history
    assert coordinator._detect_state_transitions(snap) == (True, True)


def test_inactive_schedule_settings_change_ignored():
    """Test that settings changes are ignored for inactive schedules."""
    coordinator = make_coordinator()
    # Previous state: inactive schedule with temp=20.0
    coordinator._previous_schedule_states = {"morning": (False, "heat", 20.0, "auto")}
    coordinator._previous_presence_state = True

    # Create snapshot with different temperature but still inactive
    schedule_decisions = {
        "morning": ScheduleDecision(
            schedule_id="morning",
            name="Morning",
            start_time="00:00",
            end_time="23:59",
            hvac_mode="heat",
            hvac_mode_home="heat",
            hvac_mode_away=None,
            only_when_home=True,
            enabled=True,
            is_active=False,  # Still inactive
            in_time_window=True,
            presence_ok=True,
            temp_condition="always",
            temp_condition_met=True,
            device_count=0,
            devices=(),
            schedule_device_trackers=(),
            target_temp=25.0,  # Changed, but should be ignored since inactive
            target_temp_home=25.0,
            target_temp_away=None,
            target_fan="auto",
        )
    }
    diagnostics = DiagnosticsSnapshot(
        now_time="00:00",
        tracker_states={"device_tracker.test": True},
        trackers_home=1,
        trackers_total=1,
        auto_heating_enabled=True,
        schedule_count=1,
        active_schedules=0,
        active_devices=0,
    )
    snap = HeatingStateSnapshot(
        everyone_away=False,
        anyone_home=True,
        schedule_decisions=schedule_decisions,
        device_decisions={},
        diagnostics=diagnostics,
    )

    # Should return (False, False) because settings changes for inactive schedules don't trigger updates
    assert coordinator._detect_state_transitions(snap) == (False, False)
