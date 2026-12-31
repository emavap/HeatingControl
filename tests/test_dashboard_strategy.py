"""Tests for the Heating Control Lovelace dashboard strategy."""
from __future__ import annotations
from types import SimpleNamespace

import pytest

from custom_components.heating_control.const import (
    CONF_CLIMATE_DEVICES,
    CONF_DEVICE_TRACKERS,
    DOMAIN,
)
from custom_components.heating_control.dashboard import HeatingControlDashboardStrategy
from custom_components.heating_control.models import (
    DiagnosticsSnapshot,
    HeatingStateSnapshot,
    ScheduleDecision,
)


class DummyConfigEntry:
    """Minimal config entry stub for dashboard strategy tests."""

    def __init__(
        self,
        entry_id: str,
        *,
        data: dict | None = None,
        options: dict | None = None,
    ) -> None:
        self.entry_id = entry_id
        self.data = data or {}
        self.options = options or {}


class DummyCoordinator:
    """Coordinator stub returning a predefined snapshot."""

    def __init__(self, config_entry: DummyConfigEntry, snapshot: HeatingStateSnapshot) -> None:
        self.config_entry = config_entry
        self.data = snapshot

    @property
    def config(self) -> dict:
        """Return merged config from options and data."""
        return {**self.config_entry.data, **self.config_entry.options}


def _build_snapshot(**diagnostic_kwargs) -> HeatingStateSnapshot:
    """Return a snapshot populated with diagnostics data."""
    diagnostics = DiagnosticsSnapshot(
        now_time="2024-01-01T12:00:00",
        tracker_states={},
        trackers_home=diagnostic_kwargs.get("trackers_home", 0),
        trackers_total=diagnostic_kwargs.get("trackers_total", 0),
        auto_heating_enabled=True,
        schedule_count=diagnostic_kwargs.get("schedule_count", 0),
        active_schedules=diagnostic_kwargs.get("active_schedules", 0),
        active_devices=diagnostic_kwargs.get("active_devices", 0),
    )

    return HeatingStateSnapshot(
        everyone_away=not diagnostic_kwargs.get("anyone_home", True),
        anyone_home=diagnostic_kwargs.get("anyone_home", True),
        schedule_decisions={},
        device_decisions={},
        diagnostics=diagnostics,
    )


FRONTEND_RESOURCE_KEY = "frontend_extra_module_url"
APEX_RESOURCE_URL = "/hacsfiles/apexcharts-card/apexcharts-card.js"


def _state(state: str, *, current: float | None = None, target: float | None = None):
    """Return a mock Home Assistant state for a climate entity."""
    attributes = {}
    if current is not None:
        attributes["current_temperature"] = current
    if target is not None:
        attributes["temperature"] = target
    return SimpleNamespace(state=state, attributes=attributes)


def _build_hass(
    coordinator_map: dict[str, DummyCoordinator],
    *,
    states: dict[str, SimpleNamespace] | None = None,
    include_apex: bool = True,
):
    """Construct a minimal hass namespace for strategy tests."""
    hass_data: dict[str, object] = {DOMAIN: coordinator_map}
    if include_apex:
        hass_data[FRONTEND_RESOURCE_KEY] = {APEX_RESOURCE_URL}

    state_map = states or {}
    return SimpleNamespace(
        data=hass_data,
        states=SimpleNamespace(get=lambda entity_id: state_map.get(entity_id)),
    )
@pytest.mark.asyncio
async def test_strategy_handles_missing_integration() -> None:
    """When the coordinator is missing, a helpful message should be returned."""
    hass = SimpleNamespace(
        data={},
        states=SimpleNamespace(get=lambda entity_id: None),
    )
    strategy = HeatingControlDashboardStrategy(hass, {})

    result = await strategy.async_generate()

    view = result["views"][0]
    # The _build_message method still uses sections for error messages
    message_card = view["sections"][0]["cards"][0]
    assert message_card["type"] == "markdown"
    assert "integration is not loaded" in message_card["content"]


def _schedule(schedule_id, **changes):
    values = dict(
        schedule_id=schedule_id, name=schedule_id.title(), start_time="06:00", end_time="09:00",
        hvac_mode="heat", hvac_mode_home="heat", hvac_mode_away="off", only_when_home=True, enabled=True,
        is_active=True, in_time_window=True, presence_ok=True, temp_condition="cold", temp_condition_met=True,
        device_count=1, devices=("climate.living_room",), schedule_device_trackers=(), target_temp=21.0,
        target_temp_home=21.0, target_temp_away=None, target_fan="auto")
    return ScheduleDecision(**{**values, **changes})


async def _layout(active=True, devices=("climate.living_room", "climate.hall")):
    decision = _schedule("morning", is_active=active, in_time_window=active, presence_ok=active)
    diagnostics = DiagnosticsSnapshot(
        now_time="06:30", tracker_states={}, trackers_home=int(active), trackers_total=1,
        auto_heating_enabled=True, schedule_count=1, active_schedules=int(active), active_devices=int(active))
    snapshot = HeatingStateSnapshot(
        everyone_away=not active, anyone_home=active, schedule_decisions={"morning": decision},
        device_decisions={}, diagnostics=diagnostics)
    entry = DummyConfigEntry("entry", options={
        CONF_CLIMATE_DEVICES: list(devices), CONF_DEVICE_TRACKERS: ["device_tracker.person"]})
    hass = _build_hass({"entry": DummyCoordinator(entry, snapshot)}, states={
        e: _state("heat", current=21.5, target=22.0) for e in devices})
    return await HeatingControlDashboardStrategy(hass, {"entry_id": "entry"}).async_generate()


@pytest.mark.asyncio
async def test_layout_does_not_contain_the_current_state():
    """The layout is stored once per start: whatever changes later must be live."""
    assert await _layout(active=True) == await _layout(active=False)


@pytest.mark.asyncio
async def test_four_pages_with_every_control():
    result = await _layout()
    assert [v["path"] for v in result["views"]] == ["smart-heating", "schedules", "cost-details", "controls"]
    text = str(result)
    for entity in ("switch.heating_control_master", "switch.heating_schedule_entry_morning_enabled",
                   "switch.heating_device_entry_living_room_enabled", "climate.hall", "device_tracker.person",
                   "binary_sensor.heating_control_presence", "custom:heating-control-total-cost-card",
                   "custom:heating-control-outlook-card"):
        assert entity in text, entity


@pytest.mark.asyncio
async def test_switches_ask_before_they_change_the_heating():
    def tiles(node):
        if isinstance(node, dict):
            if node.get("type") == "tile" and str(node.get("entity")).startswith("switch."):
                yield node
            for value in node.values():
                yield from tiles(value)
        elif isinstance(node, list):
            for value in node:
                yield from tiles(value)
    found = list(tiles(await _layout()))
    assert len(found) == 4
    assert all(t["icon_tap_action"]["confirmation"]["text"] for t in found)


@pytest.mark.asyncio
async def test_empty_option_lists_override_data() -> None:
    """Options with empty lists should override config entry data."""
    entry = DummyConfigEntry(
        "entry-clean",
        data={CONF_CLIMATE_DEVICES: ["climate.living_room"], CONF_DEVICE_TRACKERS: ["device_tracker.person"]},
        options={CONF_CLIMATE_DEVICES: [], CONF_DEVICE_TRACKERS: []})
    hass = _build_hass({"entry-clean": DummyCoordinator(entry, _build_snapshot())})
    result = await HeatingControlDashboardStrategy(hass, {"entry_id": "entry-clean"}).async_generate()
    assert len(result["views"]) == 4
    assert "climate.living_room" not in str(result) and "device_tracker.person" not in str(result)
