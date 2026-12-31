"""Informational gas-vs-electric outlook: parsing, classification, safety."""

import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.heating_control import outlook as ol

FIX = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 12, 7, 13, 45, 30, tzinfo=timezone.utc)


# Entered models of a synthetic installation; the integration itself knows no devices.
MODELS = {
    "climate.gas_boiler": {"heat_source": "gas", "efficiency": 0.90, "coverage": "House"},
    "climate.bathroom_heater": {"heat_source": "electric_resistance", "efficiency": 1.0, "coverage": "Bathroom"},
    **{entity: {"heat_source": "heat_pump", "cop_curve": ol.DEFAULT_COP_CURVE, "cop_source": "assumed curve",
                "cop_uncertainty": 0.25, "coverage": entity}
       for entity in ("climate.office_heat_pump", "climate.master_heat_pump", "climate.living_heat_pump")},
}

def st(entity, state, attributes, updated=NOW):
    return SimpleNamespace(
        entity_id=entity,
        state=state,
        attributes=attributes,
        last_updated=updated,
        last_reported=updated,
    )


class States(dict):
    def get(self, key, default=None):
        return dict.get(self, key, default)


def prod_states(now=NOW, mutate=None):
    """States built from the real production snapshot (schema and values)."""
    fc = json.loads((FIX / "prod-nordpool-planner.json").read_text())
    gas = json.loads((FIX / "prod-gas-price.json").read_text())
    cur = json.loads((FIX / "prod-current-price.json").read_text())
    attrs = deepcopy(fc["attributes"])
    attrs["last_update"] = (now - timedelta(minutes=2)).isoformat()
    if mutate:
        mutate(attrs)
    data = attrs.get("data") or []

    def covers(d):
        try:
            start = datetime.fromisoformat(d["start"])
        except (KeyError, ValueError):
            return False
        return isinstance(
            d.get("price"), (int, float)
        ) and start <= now < start + timedelta(minutes=15)

    covering = [d["price"] for d in data if covers(d)]
    cur_attrs = dict(cur["attributes"])
    s = States()
    s[ol.DEFAULT_FORECAST_ENTITY] = st(
        ol.DEFAULT_FORECAST_ENTITY, fc["state"], attrs, now
    )
    s[ol.DEFAULT_CURRENT_ENTITY] = st(
        ol.DEFAULT_CURRENT_ENTITY,
        str(covering[0] if covering else cur["state"]),
        cur_attrs,
        now,
    )
    s["sensor.gas_price"] = st(
        "sensor.gas_price", gas["state"], gas["attributes"], now - timedelta(hours=1)
    )
    return s


def flat_weather(temp, now=NOW, hours=60):
    """Validated hourly forecast of constant temperature covering the whole horizon."""
    if temp is None:
        return None
    start = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    return {
        "status": "ok",
        "entity": "weather.test",
        "points": [
            (int((start + timedelta(hours=h)).timestamp()), float(temp))
            for h in range(hours)
        ],
    }


def build(states=None, config=None, temp=4.0, band="cold", now=NOW, **kw):
    kw.setdefault("weather", flat_weather(temp, now))
    return ol.build_outlook(
        config
        or {
            "outlook_pairs": [
                {
                    "id": "generic",
                    "cop_curve": ol.DEFAULT_COP_CURVE,
                    "cop_source": "midea_proxy_unverified",
                }
            ]
        },
        states or prod_states(now),
        now,
        outdoor_temp=temp,
        outdoor_band=band,
        **kw
    )


def test_actual_production_schema_parses_with_real_durations():
    out = build()
    assert out["status"] == "ok", out
    assert out["interval_seconds"] == 900
    assert out["forecast_unit"] == "€/kWh"
    assert out["crosscheck"] == "ok"
    first, last = out["intervals"][0], out["intervals"][-1]
    assert first[0] <= NOW.timestamp() < first[1]  # slot covering now is first
    assert last[1] - last[0] == 900
    assert out["covered_hours"] < 48
    assert out["tomorrow_published"] is True
    assert out["actuation_allowed"] is False and out["informational_only"] is True
    # prices are the adjusted all-in buy price, not raw: no recomputation or VAT change
    prod = json.loads((FIX / "prod-nordpool-planner.json").read_text())["attributes"][
        "data"
    ]
    by_start = {
        int(datetime.fromisoformat(d["start"]).timestamp()): d["price"] for d in prod
    }
    for start, _end, price in out["intervals"]:
        assert price == pytest.approx(by_start[start], abs=1e-6)
    assert out["horizon_start_local"].endswith("+01:00")


def test_scenario_mixes_sources_with_overlap_indeterminate():
    out = build()
    scn = out["scenarios"][0]
    assert scn["id"] == "generic" and scn["cop_verified"] is False
    assert scn["electric"]["cop_source"] == "midea_proxy_unverified"
    codes = {s[0] for s in scn["slots"]}
    assert codes <= {"g", "e", "t"}
    assert "t" in codes  # +-25% COP uncertainty overlaps gas bound
    assert scn["gas"]["heat_cost"] == pytest.approx(0.126183 / 0.9)
    assert scn["gas"]["low"] == pytest.approx(
        0.112683 / 0.9
    )  # price_min/price_max bounds
    assert len(scn["slots"]) == len(out["intervals"])
    # no guaranteed winner when ranges overlap
    for code, nominal, low, high, lean in scn["slots"]:
        if code == "t":
            assert low <= scn["gas"]["high"] and high >= scn["gas"]["low"]


@pytest.mark.parametrize(
    "price,expected",
    [(0.05, "e"), (0.30, "t"), (1.20, "g"), (-0.20, "e"), (0.0, "e")],
)
def test_classify_thresholds_and_negative_prices(price, expected):
    gas = {"low": 0.125, "high": 0.14, "heat_cost": 0.14}
    code, nominal, low, high = ol.classify(price, 3.0, 0.25, gas)
    assert code == expected
    assert low <= nominal <= high or price < 0


def test_negative_price_interval_ordering():
    code, nominal, low, high = ol.classify(-0.3, 3.0, 0.25, {"low": 0.1, "high": 0.2})
    assert low < high < 0 and nominal < 0 and code == "e"


def test_outside_cop_curve_and_missing_temperature_not_guessed():
    for temp in (None, -20.0, 30.0):
        scn = build(temp=temp)["scenarios"][0]
        assert scn["status"] == "unavailable"
        assert {s[0] for s in scn["slots"]} == {"u"}
    assert ol.interpolate_cop(2.0) == 3.0 and ol.interpolate_cop(4.5) == pytest.approx(
        3.5
    )


def test_proxy_cop_and_gas_efficiency_are_overridable_assumptions():
    cfg = {
        "outlook_pairs": [
            {
                "id": "x",
                "label": "X",
                "cop": 5.0,
                "gas_efficiency": 0.8,
                "cop_uncertainty": 0.0,
            }
        ]
    }
    scn = build(config=cfg)["scenarios"][0]
    assert scn["electric"]["cop"] == 5.0 and scn["gas"]["efficiency"] == 0.8
    assert scn["gas"]["heat_cost"] == pytest.approx(0.126183 / 0.8)


@pytest.mark.parametrize("bad", [0, -1, 1.5, True, float("nan")])
def test_invalid_gas_efficiency_unavailable(bad):
    scn = build(
        config={"outlook_pairs": [{"id": "x", "gas_efficiency": bad, "cop": 3}]}
    )["scenarios"][0]
    assert scn["status"] == "unavailable"


def test_stale_forecast_missing_entity_and_expired():
    def stale(attrs):
        attrs["last_update"] = (NOW - timedelta(hours=5)).isoformat()

    assert build(prod_states(mutate=stale))["reason"] == "forecast_stale"
    s = prod_states()
    del s[ol.DEFAULT_FORECAST_ENTITY]
    assert build(s)["reason"] == "forecast_entity_missing"
    s = prod_states()
    s[ol.DEFAULT_FORECAST_ENTITY] = st("x", "unavailable", {})
    assert build(s)["reason"] == "forecast_entity_unavailable"
    late = NOW + timedelta(days=3)
    s = prod_states()
    s[ol.DEFAULT_FORECAST_ENTITY].attributes["last_update"] = (
        late - timedelta(minutes=1)
    ).isoformat()
    assert build(s, now=late)["reason"] in (
        "forecast_expired",
        "forecast_does_not_match_current_all_in_price",
    )


def test_gaps_duplicates_malformed_and_overlap():
    def mess(attrs):
        data = attrs["data"]
        dup = dict(data[3])
        del data[60:62]  # two missing quarter-hours (in the future)
        data.insert(5, dup)  # duplicate
        data.insert(6, {"start": "garbage", "price": 1})
        data.insert(
            7,
            {"start": data[8]["start"].replace(":00+00:00", ":07+00:00"), "price": 0.1},
        )  # overlap
        data[20] = {"start": data[20]["start"], "price": "NaN"}
        data[21] = {"start": data[21]["start"], "price": None}

    out = build(prod_states(mutate=mess))
    assert out["gap_intervals"] == 1 and out["duplicate_intervals"] == 1
    assert out["overlapping_intervals"] == 1 and out["invalid_intervals"] >= 3
    assert out["unknown_intervals"] >= 3 and out["status"] == "partial"
    scn = out["scenarios"][0]
    assert scn["status"] == "partial" and scn["counts"]["u"] == out["unknown_intervals"]
    # contiguous, never an invented price
    spans = out["intervals"]
    assert all(a[1] == b[0] for a, b in zip(spans, spans[1:]))
    assert sum(1 for s in spans if s[2] is None) == out["unknown_intervals"]


def test_unit_errors_and_cents_scaling():
    def bad(attrs):
        attrs["unit_of_measurement"] = "USD/MWh"

    assert (
        build(prod_states(mutate=bad))["reason"] == "forecast_unit_must_be_EUR_per_kWh"
    )

    def cents(attrs):
        attrs["unit_of_measurement"] = "c€/kWh"

    s = prod_states(mutate=cents)
    prices = [d["price"] for d in s[ol.DEFAULT_FORECAST_ENTITY].attributes["data"]]
    out = build(s)
    # values scaled /100 => no longer match the EUR/kWh current sensor => rejected, not shown
    assert out["reason"] == "forecast_does_not_match_current_all_in_price" and prices


def test_crosscheck_blocks_raw_or_inconsistent_prices():
    s = prod_states()
    s[ol.DEFAULT_CURRENT_ENTITY].state = "0.1"
    assert build(s)["reason"] == "forecast_does_not_match_current_all_in_price"


def test_dst_transition_uses_real_durations_and_local_dates():
    # 2027-03-28 spring forward in Brussels: UTC slots stay 15 min; local day is 23 h.
    now = datetime(2027, 3, 27, 21, 0, tzinfo=timezone.utc)
    start = datetime(2027, 3, 27, 21, 0, tzinfo=timezone.utc)
    data = [
        {
            "start": (start + timedelta(minutes=15 * i)).isoformat(),
            "price": 0.3 + 0.001 * i,
        }
        for i in range(4 * 30)
    ]
    attrs = {
        "data": data,
        "transport_cost_applied": True,
        "last_update": now.isoformat(),
        "unit_of_measurement": "€/kWh",
    }
    s = States()
    s[ol.DEFAULT_FORECAST_ENTITY] = st("f", "x", attrs, now)
    s[ol.DEFAULT_CURRENT_ENTITY] = st("c", "0.3", {"unit_of_measurement": "€/kWh"}, now)
    s["sensor.gas_price"] = st(
        "sensor.gas_price",
        "0.126183",
        json.loads((FIX / "prod-gas-price.json").read_text())["attributes"],
        now - timedelta(hours=1),
    )
    out = ol.build_outlook({}, s, now, outdoor_temp=5, outdoor_band="cold")
    assert all(b - a == 900 for a, b, _ in out["intervals"])
    assert out["horizon_start_local"].endswith("+01:00")
    # 00:00 CET to 03:00 CEST wall clock jump: 02:00-03:00 local does not exist
    local = [datetime.fromtimestamp(a, ZoneInfoBE) for a, _, _ in out["intervals"]]
    assert not any(t.hour == 2 and t.day == 28 for t in local)
    assert out["covered_hours"] == pytest.approx(30 * 1.0 - 0.0)


try:
    from zoneinfo import ZoneInfo

    ZoneInfoBE = ZoneInfo("Europe/Brussels")
except Exception:  # pragma: no cover
    ZoneInfoBE = timezone.utc


def test_gas_unavailable_scope_and_stale_never_produce_winner():
    s = prod_states()
    s["sensor.gas_price"].state = "unavailable"
    scn = build(s)["scenarios"][0]
    assert scn["status"] == "unavailable" and {x[0] for x in scn["slots"]} == {"u"}
    s = prod_states()
    s["sensor.gas_price"].attributes = {
        **s["sensor.gas_price"].attributes,
        "cost_scope": "energy_only",
    }
    scn = build(s)["scenarios"][0]
    assert scn["reason"] == "non_comparable_cost_scope"
    s = prod_states()
    s["sensor.gas_price"].attributes = {
        **s["sensor.gas_price"].attributes,
        "unit_of_measurement": "EUR/m3",
    }
    scn = build(s)["scenarios"][0]
    assert (
        scn["gas"]["status"] == "estimate"
    )  # EUR/m3 converted once via calibrated factor
    assert scn["gas"]["price"] == pytest.approx(0.126183 / (5180 / 451))
    s = prod_states()
    s["sensor.gas_price"].attributes = {
        **s["sensor.gas_price"].attributes,
        "unit_of_measurement": "USD/kWh",
    }
    assert build(s)["scenarios"][0]["status"] == "unavailable"


def test_zone_and_device_pairs_use_configured_values_and_capacity():
    cfg = {
        "device_economics": {
            "climate.gas": {"heat_source": "gas", "efficiency": 0.85},
            "climate.hp": {
                "heat_source": "heat_pump",
                "cop": 3.2,
                "cop_source": "midea_proxy_unverified",
            },
        },
    }
    scn = build(config=cfg)["scenarios"][0]
    assert scn["id"] == "device_climate.hp" and scn["electric"]["cop"] == 3.2
    assert scn["gas"]["efficiency"] == 0.85
    zones = dict(
        cfg,
        economic_zones={
            "z": {
                "members": ["climate.gas", "climate.hp"],
                "heat_pump_capable_bands": ["mild"],
                "cop_by_band": {"mild": 4.0},
            }
        },
    )
    cold = build(config=zones, band="cold")["scenarios"][0]
    assert cold["status"] == "unavailable" and "not_capable" in cold["reason"]
    mild = build(config=zones, band="mild")["scenarios"][0]
    assert mild["electric"]["cop"] == 4.0 and mild["zone"] == "z"


def test_outlook_never_mutates_inputs_or_config():
    s = prod_states()
    cfg = {"device_economics": {}}
    snapshot = deepcopy(s[ol.DEFAULT_FORECAST_ENTITY].attributes)
    build(s, cfg)
    assert s[ol.DEFAULT_FORECAST_ENTITY].attributes == snapshot and cfg == {
        "device_economics": {}
    }


def test_attribute_payload_is_compact_and_json_safe():
    out = build()
    raw = json.dumps(out)
    assert len(raw) < 60000
    json.loads(raw)


def test_missing_cop_never_invents_performance():
    out = ol.build_outlook({}, prod_states(), NOW, outdoor_temp=4)
    assert out["scenarios"][0]["reason"] == "cop_assumption_not_configured"


def test_all_five_installation_devices_and_unknown_are_preserved():
    cfg = {
        "outlook_devices": MODELS, "climate_devices": list(MODELS) + ["climate.unknown"]
    }
    out = ol.build_outlook(cfg, prod_states(), NOW, outdoor_temp=4)
    assert len(out["devices"]) == 6
    assert sum(d["heat_source"] == "heat_pump" for d in out["devices"]) == 3
    resistance = next(
        d for d in out["devices"] if d["heat_source"] == "electric_resistance"
    )
    assert resistance["factor"] == 1
    assert resistance["costs"][0][0] == pytest.approx(out["intervals"][0][2], abs=1e-6)
    assert out["devices"][-1]["status"] == "unknown"


def test_unverified_scope_conflicts_sparse_slots_and_bad_timestamp():
    s = prod_states()
    s[ol.DEFAULT_FORECAST_ENTITY].attributes["transport_cost_applied"] = False
    assert build(s)["reason"] == "forecast_all_in_buy_provenance_unverified"
    s = prod_states()
    s[ol.DEFAULT_FORECAST_ENTITY].attributes["last_update"] = "bad"
    assert build(s)["reason"] == "forecast_publication_timestamp_invalid"
    s = prod_states()
    attrs = s[ol.DEFAULT_FORECAST_ENTITY].attributes
    attrs["data"] = attrs["data"][::4]
    parsed = ol.parse_forecast(
        s[ol.DEFAULT_FORECAST_ENTITY], s[ol.DEFAULT_CURRENT_ENTITY], NOW
    )
    assert parsed["step_seconds"] == 900 and parsed["gap_slots"] > 0
    s = prod_states()
    attrs = s[ol.DEFAULT_FORECAST_ENTITY].attributes
    duplicate = dict(attrs["data"][60])
    duplicate["price"] += 1
    attrs["data"].append(duplicate)
    parsed = ol.parse_forecast(
        s[ol.DEFAULT_FORECAST_ENTITY], s[ol.DEFAULT_CURRENT_ENTITY], NOW
    )
    assert any(p is None for a, b, p in parsed["slots"])


# --- forecast temperature -> per-interval COP -------------------------------------

def hourly(points, unit="°C"):
    return {
        "weather.test": {
            "forecast": [
                {"datetime": t.isoformat(), "temperature": v} for t, v in points
            ]
        }
    }


H0 = NOW.replace(minute=0, second=0, microsecond=0)


def test_weather_parser_units_timezones_and_invalid_points():
    resp = hourly([(H0, 41.0), (H0 + timedelta(hours=1), 50.0)])
    ok = ol.parse_weather_forecast(resp, "weather.test", "°F", NOW)
    assert ok["status"] == "ok"
    assert [round(v, 2) for _, v in ok["points"]] == [5.0, 10.0]  # Fahrenheit -> Celsius
    resp["weather.test"]["forecast"] += [
        {"datetime": "2026-12-07T15:00:00", "temperature": 3},  # naive timestamp
        {"datetime": H0.isoformat(), "temperature": True},  # bool
        {"datetime": H0.isoformat(), "temperature": "nan"},
        {"datetime": H0.isoformat(), "temperature": 999},  # implausible
        {"temperature": 3},
    ]
    parsed = ol.parse_weather_forecast(resp, "weather.test", "°C", NOW)
    assert parsed["status"] == "ok" and parsed["invalid_points"] == 5
    for bad, reason in (
        ({}, "weather_hourly_forecast_unavailable"),
        ({"weather.test": {"forecast": []}}, "weather_hourly_forecast_unavailable"),
    ):
        assert ol.parse_weather_forecast(bad, "weather.test", "°C", NOW)["reason"] == reason
    assert ol.parse_weather_forecast(resp, "weather.test", "K", NOW)["reason"] == (
        "weather_temperature_unit_unsupported"
    )
    assert ol.parse_weather_forecast(resp, None, "°C", NOW)["reason"] == (
        "weather_entity_not_configured"
    )
    stale = ol.parse_weather_forecast(
        resp, "weather.test", "°C", NOW, fetched_at=NOW - timedelta(hours=4)
    )
    assert stale["reason"] == "weather_forecast_stale" and stale["points"] == []


def slots_from(start, count, step=900):
    return [
        (
            start + timedelta(seconds=i * step),
            start + timedelta(seconds=(i + 1) * step),
            0.2,
        )
        for i in range(count)
    ]


def test_alignment_interpolates_hourly_to_quarter_hours_without_future_hold():
    w = ol.parse_weather_forecast(
        hourly([(H0, 2.0), (H0 + timedelta(hours=1), 6.0)]), "weather.test", "°C", NOW
    )
    slots = slots_from(H0, 12)  # 3 hours of quarter hours
    temps = ol.align_temperatures(slots, w, NOW, current_temp=2.4)
    # midpoint of slot 0 is 07.5 min -> 2.5; hour 1 final point covers only its own hour
    assert temps[0] == (pytest.approx(2.5), "forecast")
    assert temps[3][0] == pytest.approx(5.5) and temps[3][1] == "forecast"
    assert temps[4][1] == "forecast" and temps[4][0] == 6.0  # last point's own hour
    # beyond the last published hour: unknown, NOT the current temperature held
    assert temps[8] == (None, None) and temps[11] == (None, None)
    # no forecast: only the slot covering now may use the validated current reading
    none = ol.align_temperatures(slots_from(NOW - timedelta(minutes=15), 4), None, NOW, 2.4)
    assert [b for _, b in none] == [None, "current", None, None] or sum(
        b == "current" for _, b in none
    ) == 1
    assert ol.align_temperatures(slots, None, NOW, current_temp=float("nan"))[0] == (None, None)


def test_alignment_never_interpolates_across_large_gaps_and_handles_dst():
    w = {"status": "ok", "points": [(int(H0.timestamp()), 2.0), (int((H0 + timedelta(hours=3)).timestamp()), 8.0)]}
    temps = ol.align_temperatures(slots_from(H0 + timedelta(hours=1), 4), w, NOW)
    assert all(v is None for v, _ in temps)  # 3 h hole is never bridged
    # Spring-forward night: 1h UTC points straddle local 02:00->03:00; UTC epoch logic is exact
    start = datetime(2027, 3, 28, 0, 0, tzinfo=timezone.utc)  # 01:00 CET -> 03:00 CEST at 01:00 UTC
    pts = [(int((start + timedelta(hours=h)).timestamp()), float(h)) for h in range(6)]
    temps = ol.align_temperatures(
        slots_from(start, 8), {"status": "ok", "points": pts}, start
    )
    assert [round(v, 3) for v, _ in temps] == [0.125, 0.375, 0.625, 0.875, 1.125, 1.375, 1.625, 1.875]


def test_cop_varies_per_interval_with_forecast_temperature():
    pts = [(H0 + timedelta(hours=h), t) for h, t in enumerate((-7.0, 2.0, 7.0, 12.0))]
    w = ol.parse_weather_forecast(hourly(pts), "weather.test", "°C", NOW)
    cfg = {"outlook_devices": MODELS, "climate_devices": ["climate.living_heat_pump", "climate.bathroom_heater", "climate.gas_boiler"]}
    out = ol.build_outlook(cfg, prod_states(), NOW, outdoor_temp=3.0, weather=w)
    hp = out["devices"][0]
    first, later = hp["cop"][0], hp["cop"][8]
    assert first is not None and later is not None and first < later  # colder -> lower COP
    assert 2.5 < hp["cop"][0] < 3.2  # ~0.8C at 13:52, between curve points
    # cost follows price / that interval's COP (not one constant factor)
    price = out["intervals"][8][2]
    assert hp["costs"][8][0] == pytest.approx(price / hp["cop"][8], rel=1e-3)
    assert out["temperature"]["values"][0] == pytest.approx(0.9, abs=0.3)


def test_missing_forecast_keeps_gas_and_resistance_visible():
    cfg = {"climate_devices": list(MODELS), "outlook_devices": MODELS}
    out = ol.build_outlook(cfg, prod_states(), NOW, outdoor_temp=4.0, weather=None)
    by = {d["entity"]: d for d in out["devices"]}
    gas, res = by["climate.gas_boiler"], by["climate.bathroom_heater"]
    assert gas["status"] == "estimate" and gas["costs"][5] is not None
    assert res["status"] == "estimate" and res["costs"][5] is not None
    hp = by["climate.living_heat_pump"]
    assert hp["status"] in ("partial", "unknown")
    assert out["status"] == "partial"  # not wholly unavailable
    # only the slot covering now may use the current reading; the future stays unknown
    assert hp["costs"][0] is not None and hp["costs"][5] is None
    assert out["temperature"]["basis"][0] == "current" and out["temperature"]["basis"][5] is None


def test_summary_cheapest_qualified_with_overlap_flag():
    cfg = {"climate_devices": list(MODELS), "outlook_devices": MODELS}
    out = ol.build_outlook(cfg, prod_states(), NOW, outdoor_temp=4.0, weather=flat_weather(4.0))
    s = out["summary"]
    assert s["cheapest"]["entity"] in out["summary"]["ranking"]
    assert s["ranking"][0] == s["cheapest"]["entity"]
    assert "coverage" in s["cheapest"] and isinstance(s["overlap"], bool)
    # known costs only qualify
    out = ol.build_outlook(cfg, prod_states(), NOW, outdoor_temp=None, weather=None)
    assert "climate.living_heat_pump" not in out["summary"]["ranking"]


def test_negative_prices_and_out_of_curve_temperature_are_unknown_not_clamped():
    w = {"status": "ok", "points": [(int(H0.timestamp()) - 3600, -20.0), (int(H0.timestamp()) + 7 * 3600, -20.0)]}
    cfg = {"outlook_devices": MODELS, "climate_devices": ["climate.living_heat_pump", "climate.bathroom_heater"]}
    out = ol.build_outlook(cfg, prod_states(), NOW, outdoor_temp=-20.0, weather=w)
    hp = out["devices"][0]
    assert hp["status"] == "unknown" and hp["reason"] == "outdoor_outside_cop_curve"
    assert out["devices"][1]["status"] == "estimate"  # resistance unaffected


def test_resolve_weather_entity_never_guesses():
    class S(dict):
        pass
    s = S({"weather.a": 1, "sensor.x": 2})
    assert ol.resolve_weather_entity({}, s) == ("weather.a", None)
    s["weather.b"] = 3
    assert ol.resolve_weather_entity({}, s) == (None, "weather_entity_ambiguous")
    assert ol.resolve_weather_entity({"outlook_weather_entity": "weather.b"}, s) == ("weather.b", None)
    assert ol.resolve_weather_entity({}, S()) == (None, "weather_entity_not_configured")


def test_attribute_payload_with_five_devices_and_graph_data_stays_compact():
    cfg = {"climate_devices": list(MODELS), "outlook_devices": MODELS}
    out = ol.build_outlook(cfg, prod_states(), NOW, outdoor_temp=4.0, weather=flat_weather(4.0))
    raw = json.dumps(out)
    assert len(raw) < 70000, len(raw)


# --- sensor: weather.get_forecasts retrieval ---------------------------------------

@pytest.mark.asyncio
async def test_sensor_fetches_hourly_forecast_via_service_and_caches():
    from custom_components.heating_control import sensor as sens

    calls = []

    class Services:
        async def async_call(self, domain, service, data, blocking, return_response):
            calls.append((domain, service, data, blocking, return_response))
            return hourly([(H0, 41.0), (H0 + timedelta(hours=1), 50.0)])

    states = prod_states()
    states["weather.test"] = st("weather.test", "cloudy", {"supported_features": 3, "temperature_unit": "°F"})
    hass = SimpleNamespace(states=states, services=Services(), config=SimpleNamespace(time_zone="Europe/Brussels"))
    obj = sens.HeatingOutlookSensor.__new__(sens.HeatingOutlookSensor)
    obj.hass = hass
    obj.coordinator = SimpleNamespace(config={"outlook_devices": MODELS, "climate_devices": ["climate.bathroom_heater"]}, data=None)
    obj._weather_raw = None
    obj._weather_next_try = None
    obj._outlook = {}
    obj.async_write_ha_state = lambda: None
    obj._recompute = lambda: None
    await obj._async_fetch_weather()
    assert calls == [("weather", "get_forecasts", {"entity_id": "weather.test", "type": "hourly"}, True, True)]
    assert obj._weather_raw["unit"] == "°F" and obj._weather_next_try is not None
    parsed = obj._weather_result(obj._weather_raw["fetched_at"])
    assert parsed["status"] == "ok" and round(parsed["points"][0][1], 1) == 5.0
    # failing provider keeps the last good forecast and retries soon
    class Boom(Services):
        async def async_call(self, *a, **k):
            raise RuntimeError("provider down")
    hass.services = Boom()
    good = obj._weather_raw
    await obj._async_fetch_weather()
    assert obj._weather_raw["response"] == good["response"] and obj._weather_raw["last_error"] == "weather_forecast_fetch_failed"
    # no hourly support: recorded reason, no service call
    states["weather.test"] = st("weather.test", "cloudy", {"supported_features": 1})
    obj._weather_raw = None
    await obj._async_fetch_weather()
    assert obj._weather_result(NOW)["reason"] == "weather_hourly_forecast_unsupported"


def test_frontend_shared_graph_checks(tmp_path):
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    pts = [(H0 + timedelta(hours=h), 2.0 + (h % 12) * 0.8) for h in range(-1, 60)]
    w = ol.parse_weather_forecast(hourly(pts), "weather.test", "°C", NOW)
    cfg = {"climate_devices": list(MODELS), "outlook_devices": MODELS}
    out = ol.build_outlook(cfg, prod_states(), NOW, outdoor_temp=2.4, weather=w)
    path = tmp_path / "attrs.json"
    path.write_text(json.dumps(out))
    root = Path(__file__).parent.parent
    res = subprocess.run(
        [node, "tests/frontend/outlook_graph.cjs", str(path), str(int(NOW.timestamp()))],
        cwd=root, capture_output=True, text=True,
    )
    assert res.returncode == 0, res.stdout + res.stderr


@pytest.mark.asyncio
async def test_sensor_retry_cadence_and_task_cancel():
    from custom_components.heating_control import sensor as sens

    class Services:
        async def async_call(self, *a, **k):
            raise RuntimeError("down")

    states = prod_states()
    hass = SimpleNamespace(states=states, services=Services(), config=SimpleNamespace(time_zone="UTC"))
    obj = sens.HeatingOutlookSensor.__new__(sens.HeatingOutlookSensor)
    obj.hass, obj.coordinator = hass, SimpleNamespace(config={}, data=None)
    obj._weather_raw = obj._weather_next_try = obj._weather_task = None
    obj._outlook = {}
    obj.async_write_ha_state = lambda: None
    obj._recompute = lambda: None
    t0 = sens.dt_util.utcnow()
    await obj._async_fetch_weather()  # no weather entity at all: cheap re-check each minute
    assert obj._weather_raw["reason"] == "weather_entity_not_configured"
    assert timedelta(seconds=30) < obj._weather_next_try - t0 < timedelta(seconds=90)
    states["weather.test"] = st("weather.test", "cloudy", {"supported_features": 3, "temperature_unit": "°C"})
    await obj._async_fetch_weather()  # provider call fails: back off WEATHER_RETRY
    assert obj._weather_raw["reason"] == "weather_forecast_fetch_failed"
    assert obj._weather_next_try - t0 > timedelta(minutes=4)
    import asyncio
    obj._weather_task = asyncio.ensure_future(asyncio.sleep(30))
    obj._cancel_weather_task()
    await asyncio.sleep(0)
    assert obj._weather_task.cancelled()


def test_current_reading_anchors_the_stretch_before_the_first_hourly_point():
    first = H0 + timedelta(hours=1)  # provider's first point is the next full hour
    w = {"status": "ok", "points": [(int(first.timestamp()), 6.0), (int((first + timedelta(hours=1)).timestamp()), 6.0)]}
    slots = slots_from(H0, 8)
    temps = ol.align_temperatures(slots, w, NOW, current_temp=2.0)
    assert temps[3][1] == "current+forecast" and 2.0 < temps[3][0] < 6.0  # between measured and forecast
    assert temps[0][1] in (None, "current") and temps[5][1] == "forecast"
    # without a validated current reading nothing is anchored or held
    assert ol.align_temperatures(slots, w, NOW, current_temp=None)[3] == (None, None)
    assert ol.align_temperatures(slots, w, NOW, current_temp=999)[3] == (None, None)


def test_gas_device_uses_external_price_bounds_not_a_point_value():
    cfg = {"outlook_devices": MODELS, "climate_devices": ["climate.gas_boiler"]}
    out = ol.build_outlook(cfg, prod_states(), NOW, outdoor_temp=4.0, weather=flat_weather(4.0))
    gas = out["devices"][0]
    fixture = json.loads((FIX / "prod-gas-price.json").read_text())["attributes"]
    lo, hi = fixture["price_min"] / 0.9, fixture["price_max"] / 0.9  # EUR/kWh, same HHV efficiency
    cost, low, high = gas["costs"][3]
    assert (low, high) == (pytest.approx(lo, abs=1e-6), pytest.approx(hi, abs=1e-6))
    assert low < high and cost == pytest.approx(0.126183 / 0.9, abs=1e-6)
    assert out["gas"]["low"] == pytest.approx(lo, abs=1e-6)
    assert out["gas"]["high"] == pytest.approx(hi, abs=1e-6)


def test_heat_pump_bounds_follow_cop_uncertainty_and_stay_ordered_for_negative_prices():
    def negative(attrs):
        for item in attrs["data"]:
            if datetime.fromisoformat(item["start"]) < NOW + timedelta(hours=2):
                item["price"] = -0.12
    cfg = {"outlook_devices": MODELS, "climate_devices": ["climate.living_heat_pump"]}
    s = prod_states(mutate=negative)
    out = ol.build_outlook(cfg, s, NOW, outdoor_temp=7.0, weather=flat_weather(7.0))
    hp = out["devices"][0]
    for k, (cost, low, high) in enumerate(c for c in hp["costs"] if c):
        assert low <= cost <= high, (k, cost, low, high)  # ordered even when negative
        factor = hp["cop"][k]
        assert low == pytest.approx(min(p := out["intervals"][k][2] / (factor * 0.75), out["intervals"][k][2] / (factor * 1.25)), abs=1e-6)
    assert any(c[0] < 0 for c in hp["costs"] if c)  # negative electricity really present


def test_summary_is_indeterminate_when_gas_and_heat_pump_bands_overlap():
    cfg = {"outlook_devices": MODELS, "climate_devices": ["climate.gas_boiler", "climate.living_heat_pump"]}
    out = ol.build_outlook(cfg, prod_states(), NOW, outdoor_temp=4.0, weather=flat_weather(4.0))
    s = out["summary"]
    rows = {d["entity"]: d["costs"][s["slot"]] for d in out["devices"]}
    gas_band, hp_band = rows["climate.gas_boiler"], rows["climate.living_heat_pump"]
    overlapping = hp_band[1] <= gas_band[2] and gas_band[1] <= hp_band[2]
    assert s["overlap"] is True if overlapping else s["overlap"] is False
    assert overlapping  # at 4 C the real bands overlap, so no clear winner may be claimed


def test_current_reading_provenance_is_published_for_the_label():
    out = ol.build_outlook(
        {"outlook_devices": MODELS, "climate_devices": ["climate.bathroom_heater"]}, prod_states(), NOW, outdoor_temp=2.4,
        weather=flat_weather(2.4),
        outdoor_source={"entity": "sensor.outdoor_temperature", "platform": "template", "matches_weather_current": True},
    )
    src = out["temperature"]["current_source"]
    assert src["platform"] == "template" and src["matches_weather_current"] is True
    assert ol.build_outlook({}, prod_states(), NOW)["temperature"]["current_source"] == {}


@pytest.mark.asyncio
async def test_weather_periodic_refresh_and_stale_forecast_simulated(monkeypatch):
    """Simulated clock: 30 min cache, refresh when due, >3 h old forecast => HP unknown only."""
    from custom_components.heating_control import sensor as sens

    clock = {"now": NOW}
    monkeypatch.setattr(sens.dt_util, "utcnow", lambda: clock["now"])
    calls = []

    class Services:
        async def async_call(self, domain, service, data, blocking, return_response):
            calls.append(clock["now"])
            return hourly([(H0 + timedelta(hours=h), 3.0 + h) for h in range(0, 30)])

    states = prod_states()
    states["weather.test"] = st("weather.test", "cloudy", {"supported_features": 3, "temperature_unit": "°C"})
    hass = SimpleNamespace(states=states, services=Services(), config=SimpleNamespace(time_zone="UTC"))
    obj = sens.HeatingOutlookSensor.__new__(sens.HeatingOutlookSensor)
    obj.hass, obj.coordinator = hass, SimpleNamespace(config={"outlook_devices": MODELS, "climate_devices": ["climate.living_heat_pump", "climate.gas_boiler"]}, data=None)
    obj._weather_raw = obj._weather_next_try = obj._weather_task = None
    obj._outlook = {}
    obj.async_write_ha_state = lambda: None
    obj._recompute = lambda: None
    await obj._async_fetch_weather()
    assert len(calls) == 1 and not obj._weather_due()
    clock["now"] = NOW + timedelta(minutes=29)
    assert not obj._weather_due()  # cached: no service call before 30 min
    clock["now"] = NOW + timedelta(minutes=31)
    assert obj._weather_due()
    await obj._async_fetch_weather()
    assert len(calls) == 2
    # provider stops answering: the last good forecast ages out after 3 h
    class Down(Services):
        async def async_call(self, *a, **k):
            raise RuntimeError("down")
    hass.services = Down()
    fetched = clock["now"]
    clock["now"] = fetched + timedelta(hours=2)
    await obj._async_fetch_weather()
    assert obj._weather_result(clock["now"])["status"] == "ok"  # still within 3 h
    clock["now"] = fetched + timedelta(hours=3, minutes=1)
    stale = obj._weather_result(clock["now"])
    assert stale["status"] == "unavailable" and stale["reason"] == "weather_forecast_stale"
    out = ol.build_outlook(obj.coordinator.config, states, NOW, outdoor_temp=None, weather=stale)
    by = {d["entity"]: d for d in out["devices"]}
    assert by["climate.gas_boiler"]["status"] == "estimate"  # gas stays visible
    assert by["climate.living_heat_pump"]["status"] in ("unknown", "partial")
    assert out["status"] == "partial"
