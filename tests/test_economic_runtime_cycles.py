"""Multi-cycle runtime tests: real coordinator selection + real ClimateController.

Only the Home Assistant service layer is simulated (devices follow commands
instantly, with a delay, or never). No live hardware, no real HA instance.
"""

import asyncio
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import custom_components.heating_control.coordinator as coordinator_module
from custom_components.heating_control.controller import ClimateController
from custom_components.heating_control.economic_dispatch import choose
from custom_components.heating_control.gas_conversion import GasConversion
from tests.conftest import DummyHass, DummyState
from tests.test_calculate_heating_state import make_coordinator
from tests.test_gas_conversion_and_dispatch import ZONE, costs, zone_config

CAPS = {"hvac_modes": ["off", "heat"]}


class FakeDevices:
    """follow: 'now' applies at once, 'delayed' on flush(), 'never' ignores commands."""

    def __init__(self, hass, follow="now"):
        self.hass, self.follow, self.calls, self.queue = hass, follow, [], []

    async def async_call(self, domain, service, data, blocking=False):
        self.calls.append((service, data["entity_id"], data.get("hvac_mode"), data.get("temperature")))
        if self.follow == "now":
            self._apply(service, data)
        elif self.follow == "delayed":
            self.queue.append((service, data))

    def flush(self):
        for service, data in self.queue:
            self._apply(service, data)
        self.queue.clear()

    round_step = None

    def _apply(self, service, data):
        old = self.hass.states.get(data["entity_id"])
        attrs, mode = dict(old.attributes), old.state
        if self.round_step and "temperature" in data:
            data = dict(data, temperature=round(data["temperature"] / self.round_step) * self.round_step)
        if service == "set_hvac_mode":
            mode = data["hvac_mode"]
        if "temperature" in data:
            attrs["temperature"] = data["temperature"]
        self.hass.states.set(data["entity_id"], DummyState(mode, attrs))

    def heat_commands(self, entity):
        return [c for c in self.calls if c[1] == entity and c[2] == "heat"]


class FakeStore:
    saved = None

    def __init__(self, *a, **k):
        pass

    async def async_load(self):
        return FakeStore.saved

    async def async_save(self, data):
        FakeStore.saved = {k: dict(v) for k, v in data.items()}


@pytest.fixture
def clock(monkeypatch):
    state = {"t": time.time(), "sleeps": []}
    monkeypatch.setattr(time, "time", lambda: state["t"])
    real = asyncio.sleep

    async def fake_sleep(seconds, *a, **k):
        state["sleeps"].append(seconds)
        await real(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(coordinator_module, "Store", FakeStore)
    FakeStore.saved = None
    return state


def build(clock, mode="economic", elec=0.05, gas=0.14, follow="now", zone=None, g_state="heat", h_state="off",
          started_ago=10**6, bands=None):
    config = zone_config(min_dwell_seconds=60, confirm_savings_seconds=0, **(zone or {}))
    if bands:
        config["economic_zones"]["living"]["heat_pump_capable_bands"] = bands
        config["economic_zones"]["living"]["cop_by_band"] = {b: 4.0 for b in bands}
    config.update(
        automatic_heating_enabled=True, source_selection_mode=mode,
        price_policies={"sensor.gas_price": {"mode": "fixed_declared"},
                        "sensor.elec": {"mode": "interval_dynamic", "max_age_seconds": 10**9}},
        gas_price_entity="sensor.gas_price", electricity_price_entity="sensor.elec",
    )
    stamp = datetime.fromtimestamp(clock["t"], timezone.utc)

    def price(value):
        return SimpleNamespace(state=str(value), last_reported=stamp, last_updated=stamp,
                               attributes={"unit_of_measurement": "EUR/kWh", "scope": "variable_all_in"})

    hass = DummyHass({
        "climate.g": DummyState(g_state, dict(CAPS, temperature=21)),
        "climate.h": DummyState(h_state, dict(CAPS, temperature=21)),
        "sensor.gas_price": price(gas), "sensor.elec": price(elec),
    })
    hass.services = FakeDevices(hass, follow)
    co = make_coordinator(hass, config)
    co._controller = ClimateController(hass, settle_seconds=0, final_settle=0)
    co.config_entry = SimpleNamespace(options=None, data=config, entry_id="e1")
    co._economic_state = None
    co._economic_store = None
    co._economic_pending, co._economic_retry, co._economic_hold, co._economic_handover = {}, {}, {}, {}
    co._economic_off_at, co._economic_last_state = {}, {}
    co._economic_started = clock["t"] - started_ago
    return co, hass


async def cycle(co, transition=False, clock=None, advance=60):
    if clock and advance:
        clock["t"] += advance
    snap = co._calculate_heating_state()
    out, handled = await co._async_economic_selection(snap, transition, transition)
    return out, handled, co._economic_diagnostics["zones"].get("living", {})


def seed(co, clock, source="climate.g", age=4000):
    co._economic_state = {"living": {"source": source, "confirmed_at": clock["t"] - age}}


# ---------------------------------------------------------------- handover
@pytest.mark.asyncio
async def test_instant_devices_switch_in_one_cycle_without_long_sleep(clock):
    co, hass = build(clock)
    seed(co, clock)
    out, handled, info = await cycle(co, clock=clock)
    assert handled == {"climate.g", "climate.h"}
    calls = hass.services.calls
    off = next(i for i, c in enumerate(calls) if c[1] == "climate.g" and c[2] == "off")
    on = next(i for i, c in enumerate(calls) if c[1] == "climate.h" and c[2] == "heat")
    assert off < on
    assert co._economic_state["living"]["source"] == "climate.h"
    assert info["reason"] == "handover_confirmed"
    assert max(clock["sleeps"] or [0]) < 10  # the 10 s waits are gone from the update cycle


@pytest.mark.asyncio
async def test_delayed_devices_handover_spans_cycles_and_never_overlaps(clock):
    co, hass = build(clock, follow="delayed")
    seed(co, clock)
    _, _, info = await cycle(co, clock=clock)
    assert info["reason"] == "handover_pending" and info["handover"]["phase"] == "off"
    assert hass.services.heat_commands("climate.h") == []  # winner blocked until loser observed off
    _, _, info = await cycle(co, clock=clock)  # loser not yet observed off: still blocked, no resend storm
    assert hass.services.heat_commands("climate.h") == []
    offs = [c for c in hass.services.calls if c[1] == "climate.g" and c[2] == "off"]
    assert len(offs) == 1
    hass.services.flush()
    _, _, info = await cycle(co, clock=clock)
    assert info["handover"]["phase"] == "on" and hass.services.heat_commands("climate.h")
    assert hass.states.get("climate.g").state == "off"
    hass.services.flush()
    _, _, info = await cycle(co, clock=clock)
    assert info["reason"] == "handover_confirmed"
    assert co._economic_state["living"]["source"] == "climate.h"
    assert FakeStore.saved["living"]["source"] == "climate.h"


@pytest.mark.asyncio
async def test_failed_handover_never_enables_winner_restores_previous_and_backs_off(clock):
    co, hass = build(clock, follow="never")
    seed(co, clock)
    await cycle(co, clock=clock)
    clock["t"] += 200  # past the 120 s deadline
    _, _, info = await cycle(co, clock=clock, advance=0)
    assert info["reason"] in ("interlock_unconfirmed", "handover_pending")
    assert hass.services.heat_commands("climate.h") == []  # winner was never enabled
    assert co._economic_state["living"]["source"] == "climate.g"
    sent = len(hass.services.calls)
    for _ in range(3):  # within the 300 s backoff nothing new is started
        _, _, info = await cycle(co, clock=clock, advance=30)
    assert hass.services.heat_commands("climate.h") == []
    assert info["reason"] in ("interlock_backoff", "handover_pending")
    assert len(hass.services.calls) <= sent + 4


@pytest.mark.asyncio
async def test_concurrent_updates_do_not_double_send(clock):
    co, hass = build(clock, follow="delayed")
    seed(co, clock)
    snap = co._calculate_heating_state()
    await asyncio.gather(*[co._async_economic_selection(snap, False, False) for _ in range(4)])
    offs = [c for c in hass.services.calls if c[1] == "climate.g" and c[2] == "off"]
    assert len(offs) == 1


@pytest.mark.asyncio
async def test_restart_mid_handover_recovers_heat_from_observed_state(clock):
    co, hass = build(clock, follow="never")
    seed(co, clock)
    await cycle(co, clock=clock)  # in-flight record, then "process dies"
    assert co._economic_handover
    FakeStore.saved = {"living": {"source": "climate.g", "confirmed_at": clock["t"] - 4000}}
    hass.states.set("climate.g", DummyState("off", dict(CAPS, temperature=21)))  # loser already off
    co2, _ = build(clock, started_ago=0)  # new process: startup guard active, no handover record
    co2.hass = hass
    hass.services = FakeDevices(hass, "now")
    co2._controller = ClimateController(hass, settle_seconds=0, final_settle=0)
    _, _, info = await cycle(co2, clock=clock, advance=10)
    assert info["reason"] in ("restart_guard", "handover_confirmed")
    assert hass.states.get("climate.g").state == "heat"  # comfort preserved from last confirmed source
    assert hass.states.get("climate.h").state == "off"


# ---------------------------------------------------------------- safety fallback
@pytest.mark.asyncio
async def test_capacity_forced_gas_does_not_need_any_heat_pump_price(clock):
    co, hass = build(clock, elec="unavailable", g_state="off", h_state="heat", bands=["warm"])
    seed(co, clock, source="climate.h")
    _, _, info = await cycle(co, clock=clock)  # default band is mild: HP not capable
    assert info["would_choose"] == "climate.g" and info["reason"] in ("accepted_capacity_switch", "handover_confirmed")
    assert hass.states.get("climate.g").state == "heat" and hass.states.get("climate.h").state == "off"


def test_choose_capacity_gas_with_both_prices_missing_bypasses_only_economic_dwell():
    z = dict(ZONE, heat_pump_capable_bands=["warm"], cop_by_band={"warm": 4.0})
    bad = costs(status="unavailable")
    bad["climate.h"]["status"] = "unavailable"
    assert choose(z, bad, "cold", "climate.h", 0, 10**6)[:2] == ("climate.g", "accepted_capacity_switch")
    assert choose(z, bad, "cold", "climate.h", 0, 10)[:2] == ("climate.g", "accepted_capacity_switch")
    assert choose(z, bad, "cold", "climate.g", 0, 10)[:2] == ("climate.g", "capacity_gas_current")
    assert choose(z, bad, "cold", None, 0, 10)[:2] == ("climate.g", "initial_source")


def test_very_cold_hard_guard_overrides_declared_capacity_and_cop():
    # Even when the user declares the heat pump capable in very_cold with a
    # generous COP and cheap electricity, the hard gas guard must win.
    z = dict(ZONE, heat_pump_capable_bands=["very_cold", "cold"],
             cop_by_band={"very_cold": 6.0, "cold": 4.0})
    c = costs(gas=0.14, elec=-0.10)
    for current in ("climate.h", "climate.g", None):
        cand, reason, _ = choose(z, c, "very_cold", current, 0, 10**6)
        assert cand == "climate.g"
        assert reason == "very_cold_gas_guard"


@pytest.mark.asyncio
async def test_startup_guard_keeps_comfort_with_safe_source_without_cost_switch(clock):
    co, hass = build(clock, started_ago=0)
    seed(co, clock)
    _, _, info = await cycle(co, clock=clock, advance=10)
    assert info["reason"] == "restart_guard"
    assert hass.states.get("climate.g").state == "heat" and hass.services.heat_commands("climate.h") == []


@pytest.mark.asyncio
async def test_unavailable_prices_keep_current_source_heating(clock):
    co, hass = build(clock, elec="unavailable")
    seed(co, clock)
    _, _, info = await cycle(co, transition=True, clock=clock)
    assert info["reason"] in ("price_unavailable", "handover_confirmed")
    assert hass.states.get("climate.g").state == "heat" and hass.states.get("climate.h").state == "off"


@pytest.mark.asyncio
async def test_no_confirmed_source_and_nothing_heating_gets_initial_source(clock):
    co, hass = build(clock, elec=0.8, g_state="off")
    co._economic_state = {}
    _, _, info = await cycle(co, clock=clock)
    assert hass.states.get("climate.g").state == "heat"
    assert co._economic_state["living"]["source"] == "climate.g"


@pytest.mark.asyncio
async def test_unavailable_member_leaves_zone_to_legacy_control(clock):
    co, hass = build(clock)
    seed(co, clock)
    hass.states.set("climate.h", DummyState("unavailable", {}))
    _, handled, info = await cycle(co, clock=clock)
    assert handled == set() and info["reason"] == "unavailable_or_no_true_off"
    assert hass.services.calls == []


# ---------------------------------------------------------------- manual override
@pytest.mark.asyncio
async def test_manual_override_hold_expires_and_is_cleared_by_comfort_transition(clock):
    co, hass = build(clock, elec=0.8, zone={"manual_override_seconds": 600})
    seed(co, clock)
    await cycle(co, transition=True, clock=clock)  # baseline commands recorded
    hass.states.set("climate.g", DummyState("off", dict(CAPS, temperature=21)))  # user switches it off
    n = len(hass.services.calls)
    _, _, info = await cycle(co, clock=clock)
    assert info["reason"] == "hold_manual" and len(hass.services.calls) == n
    _, _, info = await cycle(co, clock=clock, advance=300)
    assert info["reason"] == "hold_manual" and len(hass.services.calls) == n  # still inside expiry
    _, _, info = await cycle(co, clock=clock, advance=400)  # past 600 s: hold expired, comfort re-applied
    assert hass.states.get("climate.g").state == "heat"
    # a fresh manual change is held, a comfort transition clears the hold at once
    hass.states.set("climate.g", DummyState("off", dict(CAPS, temperature=21)))
    _, _, info = await cycle(co, clock=clock)
    assert info["reason"] == "hold_manual"
    await cycle(co, transition=True, clock=clock)
    assert hass.states.get("climate.g").state == "heat"


@pytest.mark.asyncio
async def test_master_off_applies_once_then_not_every_cycle(clock):
    co, hass = build(clock)
    seed(co, clock)
    co.config["automatic_heating_enabled"] = False
    await cycle(co, transition=True, clock=clock)
    assert hass.states.get("climate.g").state == "off"
    n = len(hass.services.calls)
    await cycle(co, clock=clock)
    await cycle(co, clock=clock)
    assert len(hass.services.calls) == n
    assert max(clock["sleeps"] or [0]) < 10


# ---------------------------------------------------------------- modes
@pytest.mark.asyncio
async def test_legacy_and_observe_never_touch_devices(clock):
    for mode in ("legacy_temperature", "observe"):
        co, hass = build(clock, mode=mode)
        seed(co, clock)
        snap = co._calculate_heating_state()
        out, handled = await co._async_economic_selection(snap, True, True)
        assert handled == set() and hass.services.calls == [] and out.device_decisions == snap.device_decisions


@pytest.mark.asyncio
async def test_invalid_zone_config_leaves_legacy_control_and_drops_handover(clock):
    co, hass = build(clock)
    co.config["economic_zones"]["living"]["exclusive_zone_control"] = False
    snap = co._calculate_heating_state()
    out, handled = await co._async_economic_selection(snap, True, True)
    assert handled == set() and out is snap and "reason" in co._economic_diagnostics


# ---------------------------------------------------------------- controller state machine
@pytest.mark.asyncio
async def test_interlock_step_validations(clock):
    co, hass = build(clock)
    snap = co._calculate_heating_state()
    template = snap.device_decisions["climate.g"]
    from custom_components.heating_control.economic_dispatch import zone_decisions
    members = ["climate.g", "climate.h"]
    ctl = co._controller
    both = [template, template.__class__(**{**template.__dict__, "entity_id": "climate.h"})]
    assert await ctl.async_interlock_step({"decisions": both, "phase": None}, clock["t"]) == "failed"
    ctl.update_device_off_temperatures({"climate.g": 10})
    ho = {"decisions": list(zone_decisions(template, members, "climate.h").values()), "phase": None}
    assert await ctl.async_interlock_step(ho, clock["t"]) == "failed"
    assert hass.services.heat_commands("climate.h") == []


def test_nm3_is_rejected_in_calibrated_mode_and_physical_uses_reference_conditions():
    with pytest.raises(ValueError):
        GasConversion().factor("Nm3")
    phys = GasConversion(mode="physical", gross_calorific_value=11.2)
    assert phys.factor("Nm3") == 11.2
    assert phys.factor("m3") != phys.factor("Nm3")


# ---------------------------------------------------------------- round-2 review fixes
@pytest.mark.asyncio
async def test_failed_handover_is_not_misread_as_manual_hold_after_backoff(clock):
    co, hass = build(clock, follow="never")
    seed(co, clock)
    await cycle(co, clock=clock)
    clock["t"] += 200
    await cycle(co, clock=clock, advance=0)  # switch fails, restore attempted
    clock["t"] += 200
    await cycle(co, clock=clock, advance=0)  # restore deadline passes too
    clock["t"] += 400  # beyond the 300 s backoff
    _, _, info = await cycle(co, clock=clock, advance=0)
    assert info["reason"] != "hold_manual" and "climate.g" not in co._economic_hold and not co._economic_hold


@pytest.mark.asyncio
async def test_hold_never_keeps_both_sources_running(clock):
    co, hass = build(clock, elec=0.8)
    seed(co, clock)
    await cycle(co, transition=True, clock=clock)
    hass.states.set("climate.g", DummyState("off", dict(CAPS, temperature=21)))  # manual change -> hold
    _, _, info = await cycle(co, clock=clock)
    assert info["reason"] == "hold_manual"
    hass.states.set("climate.g", DummyState("heat", dict(CAPS, temperature=21)))
    hass.states.set("climate.h", DummyState("heat", dict(CAPS, temperature=21)))  # user turns both on
    await cycle(co, clock=clock)
    await cycle(co, clock=clock)
    states = {hass.states.get(e).state for e in ("climate.g", "climate.h")}
    assert [hass.states.get(e).state for e in ("climate.g", "climate.h")].count("heat") == 1, states


@pytest.mark.asyncio
async def test_zero_zones_reports_reason_and_store_failure_does_not_abort(clock, monkeypatch):
    co, hass = build(clock)
    co.config["economic_zones"] = {}
    snap = co._calculate_heating_state()
    out, handled = await co._async_economic_selection(snap, False, False)
    assert handled == set() and co._economic_diagnostics["reason"] == "no_zones_configured"
    co, hass = build(clock)
    seed(co, clock)

    class Broken(FakeStore):
        async def async_save(self, data):
            raise OSError("disk full")

    monkeypatch.setattr(coordinator_module, "Store", Broken)
    out, handled, info = await cycle(co, clock=clock)
    assert handled == {"climate.g", "climate.h"} and info["reason"]


# ---------------------------------------------------------------- final-pass additions
@pytest.mark.asyncio
@pytest.mark.parametrize("advertise_step,expect_done", [(True, True), (False, False)])
async def test_setpoint_rounding_uses_device_target_temp_step_not_a_hardcoded_value(clock, advertise_step, expect_done):
    co, hass = build(clock)
    co.config["schedules"][0]["temperature"] = 20.3
    hass.services.round_step = 0.5  # device reports 20.5 for a 20.3 request
    if advertise_step:
        for e in ("climate.g", "climate.h"):
            old = hass.states.get(e)
            hass.states.set(e, DummyState(old.state, dict(old.attributes, target_temp_step=0.5)))
    seed(co, clock)
    _, _, info = await cycle(co, clock=clock)
    if expect_done:
        assert info["reason"] == "handover_confirmed" and co._economic_state["living"]["source"] == "climate.h"
    else:  # no step advertised: 0.2 deviation exceeds epsilon, winner is not considered confirmed yet
        assert info["reason"] == "handover_pending" and co._economic_state["living"]["source"] == "climate.g"


@pytest.mark.asyncio
async def test_capacity_switch_bypasses_only_economic_dwell_not_off_first_or_min_off(clock):
    co, hass = build(clock, g_state="off", h_state="heat", bands=["warm"])
    seed(co, clock, source="climate.h", age=5)  # economic dwell (60 s) NOT elapsed
    await cycle(co, clock=clock, advance=1)
    calls = hass.services.calls
    off = next(i for i, c in enumerate(calls) if c[1] == "climate.h" and c[2] == "off")
    on = next(i for i, c in enumerate(calls) if c[1] == "climate.g" and c[2] == "heat")
    assert off < on  # mandatory off-first even for the forced capacity switch
    assert hass.states.get("climate.g").state == "heat" and hass.states.get("climate.h").state == "off"
    # Band becomes heat-pump capable and cheap again: the heat pump may not restart before min_off.
    zone = co.config["economic_zones"]["living"]
    zone["heat_pump_capable_bands"] = ["mild", "warm"]
    zone["cop_by_band"] = {"mild": 4.0, "warm": 4.0}
    _, _, info = await cycle(co, clock=clock, advance=120)  # dwell ok (60 s), min_off 300 s not
    assert info["reason"] == "min_off_wait" and hass.services.heat_commands("climate.h") == []
    assert hass.states.get("climate.g").state == "heat"  # comfort continues on gas meanwhile
    _, _, info = await cycle(co, clock=clock, advance=300)
    assert hass.states.get("climate.h").state == "heat" and hass.states.get("climate.g").state == "off"


@pytest.mark.asyncio
async def test_comfort_transition_during_restore_never_enables_winner_or_both(clock):
    co, hass = build(clock, follow="never")
    seed(co, clock)
    await cycle(co, clock=clock)
    clock["t"] += 200
    await cycle(co, clock=clock, advance=0)  # switch failed -> restore handover in flight
    assert co._economic_handover.get("living", {}).get("kind") == "restore"
    await cycle(co, transition=True, clock=clock, advance=5)  # comfort transition mid-restore
    assert hass.services.heat_commands("climate.h") == []
    hass.services.follow = "now"
    for _ in range(12):
        await cycle(co, clock=clock, advance=60)
        heating = [e for e in ("climate.g", "climate.h") if hass.states.get(e).state == "heat"]
        assert len(heating) <= 1
    # Devices respond again: after the backoff exactly one source heats (the cheaper one), never both.
    assert len([e for e in ("climate.g", "climate.h") if hass.states.get(e).state == "heat"]) == 1
