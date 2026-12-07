"""Informational gas-vs-electric heating outlook.

Pure, read-only: parses already published future electricity prices and combines them
with the existing validated gas price and the delivered-heat formulas. It never
extrapolates unpublished prices, never produces a command and is not a schedule: it
answers "which source would be cheaper per published interval, given these assumed
efficiencies", independently of what the legacy controller actually runs.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from math import isfinite
from typing import Any
from zoneinfo import ZoneInfo

from .device_economics import DEFAULT_GAS_PRICE, device_costs, positive

DEFAULT_FORECAST_ENTITY = (
    "sensor.electricity_planner_diagnostics_monitoring_nord_pool_prices"
)
DEFAULT_CURRENT_ENTITY = "sensor.electricity_planner_current_electricity_price"
HORIZON_HOURS = 48
FORECAST_MAX_AGE_SECONDS = 7200
CROSSCHECK_TOLERANCE = (
    0.002  # EUR/kWh between sensor price and the interval covering now
)
ALLOWED_STEPS = (900, 1800, 3600)

# Assumed, user-approved Midea proxy (Qlima copy is NOT manufacturer verified).
DEFAULT_COP_CURVE = ((-7.0, 2.0), (2.0, 3.0), (7.0, 4.0), (12.0, 4.5))
DEFAULT_GAS_EFFICIENCY = 0.90
DEFAULT_COP_UNCERTAINTY = 0.25
COP_SOURCE = "midea_proxy_unverified"

# Slot codes: gas cheaper / electric cheaper / indeterminate (overlap) / unknown.
GAS, ELECTRIC, TIE, UNKNOWN = "g", "e", "t", "u"

# Weather forecast input (HA weather.get_forecasts, hourly). Nothing here invents data:
# a quarter-hour without a validated temperature has an unknown heat-pump COP.
WEATHER_MAX_AGE_SECONDS = 3 * 3600  # older fetches are stale: COP becomes unknown
WEATHER_MAX_GAP_SECONDS = 2 * 3600  # never interpolate across a hole wider than this
WEATHER_LAST_POINT_VALID_SECONDS = 3600  # an hourly point covers its own hour only
TEMPERATURE_PLAUSIBLE_C = (-60.0, 60.0)

ASSUMPTIONS = (
    "Estimates only: delivered-heat cost = price / COP (electric) or price / HHV efficiency (gas).",
    "Heat-pump COP comes from an assumed Midea/Qlima proxy curve (not manufacturer verified) evaluated per interval at the forecast outdoor temperature; outside the curve range the COP is unknown, never extrapolated.",
    "Gas and resistance efficiency are assumptions, not measured. Gas price is fixed all-in; annual fees excluded.",
    "Only published future electricity prices are shown; nothing is extrapolated. Source advantage is not what the controller will run.",
)


def _stamp(value) -> datetime:
    stamp = (
        value
        if isinstance(value, datetime)
        else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    )
    if stamp.tzinfo is None:
        raise ValueError("timestamp_requires_timezone")
    return stamp.astimezone(timezone.utc)


def _number(value) -> float:
    if isinstance(value, bool):
        raise ValueError("not_a_number")
    number = float(value)
    if not isfinite(number):
        raise ValueError("not_finite")
    return number


def _unit_scale(unit) -> float:
    text = str(unit or "").replace(" ", "").casefold()
    if text in ("eur/kwh", "€/kwh"):
        return 1.0
    if text in ("c€/kwh", "ct/kwh", "cent/kwh", "cents/kwh"):
        return 0.01
    raise ValueError("forecast_unit_must_be_EUR_per_kWh")


def resolve_weather_entity(config: dict, states) -> tuple[str | None, str | None]:
    """The weather entity to read the hourly forecast from: (entity_id, reason).

    Uses ``outlook_weather_entity`` when configured, otherwise the single ``weather.*``
    entity present. Several candidates without a configured choice is ambiguous and
    nothing is guessed; the integration's outdoor sensor may be a template helper and
    is deliberately not mistaken for a forecast source.
    """
    configured = config.get("outlook_weather_entity")
    if configured:
        return str(configured), None
    try:
        candidates = sorted(
            e for e in states.keys() if str(e).startswith("weather.")
        )
    except AttributeError:
        try:
            candidates = sorted(
                s.entity_id for s in states.async_all("weather")
            )
        except AttributeError:
            candidates = []
    if len(candidates) == 1:
        return candidates[0], None
    return None, "weather_entity_not_configured" if not candidates else "weather_entity_ambiguous"


def _celsius(value, unit) -> float:
    """Convert a weather temperature to Celsius; unknown units are rejected."""
    number = _number(value)
    text = str(unit or "").replace(" ", "").replace("º", "°").casefold()
    if text in ("°c", "c"):
        celsius = number
    elif text in ("°f", "f"):
        celsius = (number - 32.0) * 5.0 / 9.0
    else:
        raise ValueError("weather_temperature_unit_unsupported")
    low, high = TEMPERATURE_PLAUSIBLE_C
    if not low <= celsius <= high:
        raise ValueError("temperature_implausible")
    return celsius


def parse_weather_forecast(
    response, entity: str | None, unit, now: datetime, fetched_at: datetime | None = None
) -> dict[str, Any]:
    """Validate a ``weather.get_forecasts`` (type hourly) response.

    ``response`` is the service response mapping ``{entity_id: {"forecast": [...]}}``.
    Returns ``{'status','reason','entity','points':[(epoch, celsius)], ...}``. Every
    point needs a timezone-aware ``datetime`` and a finite temperature in a supported
    unit (converted to Celsius); invalid points are counted and dropped, never guessed.
    """
    result: dict[str, Any] = {
        "status": "unavailable",
        "reason": None,
        "entity": entity,
        "source": "weather.get_forecasts hourly",
        "points": [],
        "invalid_points": 0,
    }
    try:
        if not entity:
            raise ValueError("weather_entity_not_configured")
        fetched = fetched_at or now
        result["fetched_at"] = _stamp(fetched).isoformat()
        if not -300 <= (now - _stamp(fetched)).total_seconds() <= WEATHER_MAX_AGE_SECONDS:
            raise ValueError("weather_forecast_stale")
        body = response.get(entity) if isinstance(response, dict) else None
        forecast = body.get("forecast") if isinstance(body, dict) else None
        if not isinstance(forecast, list) or not forecast:
            raise ValueError("weather_hourly_forecast_unavailable")
        _celsius(0, unit)  # validates the unit once, before touching points
        points: dict[int, float] = {}
        for item in forecast:
            try:
                stamp = _stamp(item["datetime"])
                points[int(stamp.timestamp())] = _celsius(item["temperature"], unit)
            except (KeyError, TypeError, ValueError, OverflowError):
                result["invalid_points"] += 1
        if not points:
            raise ValueError("weather_forecast_has_no_valid_points")
        result["points"] = sorted(points.items())
        result["unit_converted_from"] = str(unit)
        result["status"] = "ok"
    except (ValueError, TypeError, AttributeError, OverflowError) as err:
        result["reason"] = str(err)
    return result


def align_temperatures(
    slots, weather: dict | None, now: datetime, current_temp=None
) -> list[tuple[float | None, str | None]]:
    """Temperature (Celsius, basis) for every price slot, aligned on the slot midpoint.

    Hourly forecast points are linearly interpolated only between two neighbouring
    points at most two hours apart; the last point covers its own hour. A slot with no
    validated forecast is unknown (None) except the slot covering *now*, which may use
    the validated current outdoor reading, labelled ``current``. Future temperatures are
    never silently held constant. Everything is UTC epoch based, so DST is irrelevant.
    """
    points = (
        list(weather.get("points", []))
        if isinstance(weather, dict) and weather.get("status") == "ok"
        else []
    )
    now_ts = now.timestamp()
    current: float | None = None
    if current_temp is not None and not isinstance(current_temp, bool):
        try:
            candidate = float(current_temp)
            if isfinite(candidate) and TEMPERATURE_PLAUSIBLE_C[0] <= candidate <= TEMPERATURE_PLAUSIBLE_C[1]:
                current = candidate
        except (TypeError, ValueError):
            pass
    # Hourly forecasts start at the next full hour: anchor the short stretch between now
    # and the first forecast point on the validated current reading (a measured value, not
    # a hold), interpolated like any other pair of neighbouring points.
    anchored = current is not None and bool(points) and now_ts < points[0][0]
    if anchored:
        points = [(int(now_ts), current)] + points
    out: list[tuple[float | None, str | None]] = []
    for start, end, _price in slots:
        mid = (start.timestamp() + end.timestamp()) / 2
        value: float | None = None
        basis: str | None = None
        for (t0, v0), (t1, v1) in zip(points, points[1:]):
            if t0 <= mid <= t1:
                if t1 - t0 <= WEATHER_MAX_GAP_SECONDS:
                    value = v0 + (v1 - v0) * (mid - t0) / (t1 - t0)
                    basis = "current+forecast" if anchored and t0 == int(now_ts) else "forecast"
                break
        else:
            if points and points[-1][0] <= mid < points[-1][0] + WEATHER_LAST_POINT_VALID_SECONDS:
                value, basis = points[-1][1], "forecast"
        if value is None and current is not None and start.timestamp() <= now_ts < end.timestamp():
            value, basis = current, "current"
        out.append((value, basis))
    return out


def parse_forecast(state, current_state, now: datetime) -> dict[str, Any]:
    """Return {'status', 'reason', 'slots': [(start, end, price|None)], ...}.

    ``price`` is the already adjusted all-in BUY price (EUR/kWh) published by the
    electricity planner, so no tariff/VAT is recalculated here. Holes become price
    None slots (unknown); malformed slots are counted, never guessed.
    """
    result: dict[str, Any] = {
        "status": "unavailable",
        "reason": None,
        "slots": [],
        "invalid_slots": 0,
        "duplicate_slots": 0,
        "overlap_slots": 0,
        "gap_slots": 0,
    }
    try:
        if state is None:
            raise ValueError("forecast_entity_missing")
        if state.state in ("unavailable", "unknown"):
            raise ValueError("forecast_entity_unavailable")
        attrs = state.attributes
        # Verified external Planner contract: price is adjusted BUY; raw_price is spot.
        if attrs.get("transport_cost_applied") is not True:
            raise ValueError("forecast_all_in_buy_provenance_unverified")
        data = attrs.get("data")
        if not isinstance(data, list) or not data:
            raise ValueError("forecast_has_no_intervals")
        unit = attrs.get("unit_of_measurement")
        if unit is None and current_state is not None:
            unit = current_state.attributes.get("unit_of_measurement")
        scale = _unit_scale(unit)
        result["unit"] = str(unit)
        published = attrs.get("last_update") or attrs.get("evaluated_at")
        try:
            updated = _stamp(published)
        except (TypeError, ValueError):
            raise ValueError("forecast_publication_timestamp_invalid")
        age = (now - updated).total_seconds()
        result["updated_at"] = updated.isoformat()
        result["age_seconds"] = age
        if not -300 <= age <= FORECAST_MAX_AGE_SECONDS:
            raise ValueError("forecast_stale")

        points: dict[datetime, float | None] = {}
        for item in data:
            try:
                start = _stamp(item["start"])
            except (KeyError, TypeError, ValueError):
                result["invalid_slots"] += 1
                continue
            try:
                price = _number(item["price"]) * scale
            except (KeyError, TypeError, ValueError):
                price = None
                result["invalid_slots"] += 1
            if start in points:
                result["duplicate_slots"] += 1
                if points[start] != price:
                    points[start] = None
                continue
            points[start] = price
        if not points:
            raise ValueError("forecast_has_no_valid_intervals")
        starts = sorted(points)
        # Verified Planner quarter-hour contract: sparse starts never imply longer slots.
        step = 900
        delta = timedelta(seconds=step)
        slots: list[tuple[datetime, datetime, float | None]] = []
        for start in starts:
            if slots and start < slots[-1][1]:
                result["overlap_slots"] += 1
                previous = slots[-1]
                slots[-1] = (previous[0], previous[1], None)
                continue
            if slots and start > slots[-1][1]:
                result["gap_slots"] += 1
                slots.append((slots[-1][1], start, None))
            slots.append((start, start + delta, points[start]))
        result.update(status="ok", slots=slots, step_seconds=step)
        if slots[-1][1] <= now:
            result.update(status="unavailable", reason="forecast_expired")
    except (ValueError, TypeError, OverflowError) as err:
        result["reason"] = str(err)
    return result


def interpolate_cop(temperature, curve=DEFAULT_COP_CURVE) -> float:
    """Linear interpolation over assumed points; no extrapolation."""
    points = [(float(t), float(c)) for t, c in curve]
    if temperature is None or isinstance(temperature, bool):
        raise ValueError("outdoor_temperature_unavailable")
    temp = float(temperature)
    if not isfinite(temp) or not points[0][0] <= temp <= points[-1][0]:
        raise ValueError("outdoor_outside_cop_curve")
    for (a, x), (b, y) in zip(points, points[1:]):
        if a <= temp <= b:
            return x + (y - x) * (temp - a) / (b - a)
    raise ValueError("outdoor_outside_cop_curve")


INSTALLATION_PREVIEW_MODELS = {
    "climate.thermostat_hc1": {
        "heat_source": "gas",
        "efficiency": 0.90,
        "coverage": "House radiators; not the same coverage as room heaters",
    },
    "climate.black_heater": {
        "heat_source": "electric_resistance",
        "efficiency": 1.0,
        "coverage": "Bathroom only",
    },
    **{
        entity: {
            "heat_source": "heat_pump",
            "cop_curve": DEFAULT_COP_CURVE,
            "cop_source": "Approved assumed Midea curve / Qlima proxy; NOT manufacturer verified",
            "cop_uncertainty": 0.25,
            "coverage": room,
        }
        for entity, room in (
            ("climate.aircobedroom2_aircobedroom2", "Office only"),
            ("climate.aircobedroom_8ac419_aircobedroom", "Master bedroom only"),
            ("climate.aircokitchen_aircokitchen", "Living area only"),
        )
    },
}


def derive_pairs(config: dict, outdoor_band: str | None) -> list[dict]:
    """Source pairs to compare: explicit pairs, zones, configured devices, else generic."""
    explicit = config.get("outlook_pairs")
    if isinstance(explicit, list) and explicit:
        return [dict(p) for p in explicit if isinstance(p, dict)]
    economics = config.get("device_economics") or {}
    preview = config.get("outlook_devices") or INSTALLATION_PREVIEW_MODELS
    installation_pairs = []
    for entity in config.get("climate_devices", []):
        model = preview.get(entity, {})
        if model.get("heat_source") == "heat_pump":
            installation_pairs.append(
                {
                    "id": entity,
                    "label": model.get("coverage", entity),
                    "heat_pump_device": entity,
                    "gas_device": "climate.thermostat_hc1",
                    "cop_curve": model.get("cop_curve"),
                    "cop": model.get("cop"),
                    "cop_source": model.get("cop_source"),
                    "gas_efficiency": 0.90,
                }
            )
    if installation_pairs:
        return installation_pairs
    zones = config.get("economic_zones") or {}
    pairs: list[dict] = []
    if isinstance(zones, dict) and isinstance(economics, dict):
        for key, zone in zones.items():
            try:
                gas = next(
                    e for e in zone["members"] if economics[e]["heat_source"] == "gas"
                )
                hp = next(e for e in zone["members"] if e != gas)
                cop = (zone.get("cop_by_band") or {}).get(outdoor_band)
                capable = outdoor_band in (zone.get("heat_pump_capable_bands") or [])
                pairs.append(
                    {
                        "id": f"zone_{key}",
                        "label": f"Zone {key}",
                        "gas_device": gas,
                        "heat_pump_device": hp,
                        "gas_efficiency": economics[gas].get("efficiency"),
                        "cop": cop if capable else None,
                        "cop_reason": (
                            None
                            if capable
                            else f"heat_pump_not_capable_in_band_{outdoor_band}"
                        ),
                        "cop_source": economics[hp].get("cop_source", COP_SOURCE),
                        "cop_uncertainty": zone.get(
                            "cop_uncertainty", DEFAULT_COP_UNCERTAINTY
                        ),
                        "zone": key,
                    }
                )
            except (KeyError, StopIteration, TypeError, AttributeError):
                continue
    if pairs:
        return pairs
    if isinstance(economics, dict):
        gases = [
            e
            for e, v in economics.items()
            if isinstance(v, dict) and v.get("heat_source") == "gas"
        ]
        pumps = [
            e
            for e, v in economics.items()
            if isinstance(v, dict) and v.get("heat_source") == "heat_pump"
        ]
        if gases:
            for hp in pumps:
                pairs.append(
                    {
                        "id": f"device_{hp}",
                        "label": f"{hp} vs {gases[0]}",
                        "gas_device": gases[0],
                        "heat_pump_device": hp,
                        "gas_efficiency": economics[gases[0]].get("efficiency"),
                        "cop": economics[hp].get("cop"),
                        "cop_source": economics[hp].get("cop_source", COP_SOURCE),
                    }
                )
    if pairs:
        return pairs
    return [
        {
            "id": "generic",
            "label": "Potential comparison (assumed gas efficiency and heat-pump COP)",
        }
    ]


def _gas_side(config: dict, pair: dict, states, now: datetime) -> dict[str, Any]:
    """Validate the gas price through the existing normalizer (units, policy, scope, HHV)."""
    try:
        efficiency = pair.get("gas_efficiency")
        if isinstance(efficiency, bool):
            raise ValueError("gas_efficiency_must_be_fraction")
        efficiency = DEFAULT_GAS_EFFICIENCY if efficiency is None else float(efficiency)
        if not 0 < efficiency <= 1:
            raise ValueError("gas_efficiency_must_be_fraction")
    except (TypeError, ValueError) as err:
        return {"status": "unavailable", "reason": str(err)}
    entity = (
        pair.get("gas_price_entity")
        or config.get("gas_price_entity")
        or DEFAULT_GAS_PRICE
    )
    synthetic = {
        "climate_devices": ["outlook:gas"],
        "device_economics": {
            "outlook:gas": {
                "heat_source": "gas",
                "efficiency": efficiency,
                "price_entity": entity,
            }
        },
        "gas_conversion": config.get("gas_conversion", {}),
        "price_policies": config.get("price_policies", {}),
        "gas_price_entity": entity,
    }
    cost = device_costs(synthetic, states, now)["outlook:gas"]
    if cost.get("status") != "estimate":
        return {
            "status": "unavailable",
            "reason": cost.get("reason", "gas_price_unavailable"),
            "entity": entity,
        }
    interval = (
        cost.get("heat_cost_price_interval") or [cost["heat_cost_eur_per_kwh"]] * 2
    )
    return {
        "status": "estimate",
        "entity": entity,
        "price": cost["price"],
        "efficiency": efficiency,
        "efficiency_basis": "HHV (delivered heat per billed energy), assumed",
        "heat_cost": cost["heat_cost_eur_per_kwh"],
        "low": min(interval),
        "high": max(interval),
        "scope": cost["price_scope"],
        "price_policy": cost.get("price_policy"),
        "validity": cost.get("price_validity_status"),
        "warnings": list(cost.get("warnings", [])),
        "range_from_price_bounds": "heat_cost_price_interval" in cost,
    }


def classify(price, cop, uncertainty, gas) -> tuple[str, float, float, float]:
    """Return (code, nominal electric heat cost, low, high). Overlap => indeterminate."""
    nominal = price / cop
    low, high = sorted(
        price / (cop * scale) for scale in (1 - uncertainty, 1 + uncertainty)
    )
    if high < gas["low"]:
        code = ELECTRIC
    elif low > gas["high"]:
        code = GAS
    else:
        code = TIE
    return code, nominal, low, high


def build_outlook(
    config: dict,
    states,
    now: datetime,
    *,
    outdoor_temp=None,
    outdoor_band: str | None = None,
    time_zone: str = "Europe/Brussels",
    control: dict | None = None,
    weather: dict | None = None,
    outdoor_source: dict | None = None,
) -> dict[str, Any]:
    """Build the read-only outlook structure published as sensor attributes.

    ``weather`` is a validated :func:`parse_weather_forecast` result. ``outdoor_temp`` is
    the current reading from the integration's configured outdoor sensor.
    """
    now = now.astimezone(timezone.utc)
    try:
        tz = ZoneInfo(time_zone)
    except Exception:  # unknown tz string
        tz = ZoneInfo("Europe/Brussels")
        time_zone = "Europe/Brussels"
    forecast_entity = config.get("outlook_forecast_entity") or DEFAULT_FORECAST_ENTITY
    current_entity = config.get("electricity_price_entity") or DEFAULT_CURRENT_ENTITY
    out: dict[str, Any] = {
        "status": "unavailable",
        "reason": None,
        "informational_only": True,
        "actuation_allowed": False,
        "generated_at": now.isoformat(),
        "valid_until": (now + timedelta(seconds=FORECAST_MAX_AGE_SECONDS)).isoformat(),
        "time_zone": time_zone,
        "forecast_entity": forecast_entity,
        "current_price_entity": current_entity,
        "assumptions": list(ASSUMPTIONS),
        "control": control or {},
        "intervals": [],
        "scenarios": [],
    }
    forecast = parse_forecast(
        states.get(forecast_entity), states.get(current_entity), now
    )
    for key, name in (
        ("unit", "forecast_unit"),
        ("updated_at", "forecast_updated_at"),
        ("age_seconds", "forecast_age_seconds"),
        ("step_seconds", "interval_seconds"),
        ("invalid_slots", "invalid_intervals"),
        ("duplicate_slots", "duplicate_intervals"),
        ("overlap_slots", "overlapping_intervals"),
        ("gap_slots", "gap_intervals"),
    ):
        if key in forecast:
            out[name] = forecast[key]
    if forecast["status"] != "ok":
        out["reason"] = forecast["reason"]
        return out

    out["valid_until"] = (
        _stamp(forecast["updated_at"]) + timedelta(seconds=FORECAST_MAX_AGE_SECONDS)
    ).isoformat()
    horizon_end = now + timedelta(hours=HORIZON_HOURS)
    slots = [s for s in forecast["slots"] if s[1] > now and s[0] < horizon_end]
    if not slots:
        out["reason"] = "no_future_forecast_slots"
        return out

    # Integrity cross-check: the interval covering "now" must match the adjusted current price.
    current = states.get(current_entity)
    out["crosscheck"] = "not_available"
    try:
        current_value = _number(current.state) * _unit_scale(
            current.attributes.get("unit_of_measurement")
        )
        covering = [s for s in slots if s[0] <= now < s[1]]
        near = [
            s
            for s in slots
            if abs((s[0] - now).total_seconds()) <= 900 or s in covering
        ]
        if covering and covering[0][2] is not None:
            out["crosscheck_current_price"] = current_value
            out["crosscheck_interval_price"] = covering[0][2]
            matches = abs(covering[0][2] - current_value) <= CROSSCHECK_TOLERANCE
            out["crosscheck"] = "ok" if matches else "mismatch"
    except (AttributeError, TypeError, ValueError):
        pass
    if out["crosscheck"] == "mismatch":
        out["reason"] = "forecast_does_not_match_current_all_in_price"
        return out

    out["intervals"] = [
        [
            int(s[0].timestamp()),
            int(s[1].timestamp()),
            None if s[2] is None else round(s[2], 6),
        ]
        for s in slots
    ]
    out.update(
        horizon_start=slots[0][0].isoformat(),
        horizon_end=slots[-1][1].isoformat(),
        horizon_start_local=slots[0][0].astimezone(tz).isoformat(),
        horizon_end_local=slots[-1][1].astimezone(tz).isoformat(),
        covered_hours=round(
            sum((b - a).total_seconds() for a, b, p in slots if p is not None) / 3600, 2
        ),
        unknown_intervals=sum(1 for s in slots if s[2] is None),
    )
    local_now = now.astimezone(tz)
    next_midnight = (local_now + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    tomorrow_start = next_midnight.astimezone(timezone.utc)
    tomorrow_end = (next_midnight + timedelta(days=1)).astimezone(timezone.utc)
    known_tomorrow = sum(
        max(0, (min(b, tomorrow_end) - max(a, tomorrow_start)).total_seconds())
        for a, b, p in slots
        if p is not None
    )
    out["tomorrow_published"] = (
        known_tomorrow >= (tomorrow_end - tomorrow_start).total_seconds()
    )
    out["tomorrow_known_hours"] = round(known_tomorrow / 3600, 2)

    temps = align_temperatures(slots, weather, now, outdoor_temp)
    out["temperature"] = {
        "entity": (weather or {}).get("entity"),
        "source": (weather or {}).get("source"),
        "status": (weather or {}).get("status", "unavailable"),
        "reason": (weather or {}).get("reason") or (None if weather else "weather_not_fetched"),
        "fetched_at": (weather or {}).get("fetched_at"),
        "points": len((weather or {}).get("points", [])),
        "unit": "°C",
        "values": [None if t is None else round(t, 1) for t, _ in temps],
        "basis": [b for _, b in temps],
        "current_outdoor_entity_value": outdoor_temp,
        # provenance of the current reading: which entity, what kind, and whether its
        # value matches the weather entity's current temperature (evidence, not assumed)
        "current_source": dict(outdoor_source or {}),
    }
    gas_side = _gas_side(config, {}, states, now)
    out["gas"] = {
        k: gas_side[k]
        for k in ("status", "reason", "price", "efficiency", "heat_cost", "low", "high", "scope", "warnings")
        if k in gas_side
    }
    out["devices"] = device_preview(config, states, slots, temps, gas_side, now)
    out["coverage_warning"] = (
        "Cost comparison only: different rooms/capacities are not interchangeable."
    )
    for pair in derive_pairs(config, outdoor_band):
        out["scenarios"].append(_scenario(config, pair, states, now, slots, temps, outdoor_temp))
    out["summary"] = _summary(out["devices"], slots, now)
    usable = [s for s in out["scenarios"] if s["status"] != "unavailable"] + [
        d for d in out["devices"] if d["status"] in ("estimate", "partial")
    ]
    complete = all(s["status"] == "ok" for s in out["scenarios"]) and all(
        d["status"] == "estimate" for d in out["devices"] if d["heat_source"] != "unknown"
    )
    out["status"] = (
        "ok"
        if usable and complete and not out["unknown_intervals"]
        else ("partial" if usable else "unavailable")
    )
    if not usable:
        out["reason"] = (
            out["scenarios"][0].get("reason") if out["scenarios"] else "no_scenarios"
        )
    return out


def _summary(devices, slots, now: datetime) -> dict[str, Any]:
    """Cheapest known delivered-heat cost in the interval covering *now*.

    Only devices with a known cost qualify. Costs from different rooms are not
    interchangeable, so the coverage is returned; ``overlap`` flags that the runner-up's
    uncertainty band overlaps the cheapest (indeterminate, not a clear winner).
    """
    index = next((i for i, s in enumerate(slots) if s[0] <= now < s[1]), None)
    result: dict[str, Any] = {"slot": index, "cheapest": None, "overlap": None, "ranking": []}
    if index is None:
        return result
    rows = []
    for d in devices:
        costs = d.get("costs") or []
        if index < len(costs) and costs[index] is not None:
            rows.append(
                {
                    "entity": d["entity"],
                    "label": d["label"],
                    "coverage": d["coverage"],
                    "heat_source": d["heat_source"],
                    "cost": costs[index][0],
                    "low": costs[index][1],
                    "high": costs[index][2],
                }
            )
    rows.sort(key=lambda r: r["cost"])
    result["ranking"] = [r["entity"] for r in rows]
    if rows:
        result["cheapest"] = rows[0]
        if len(rows) > 1:
            result["overlap"] = rows[1]["low"] <= rows[0]["high"]
        gas_row = next((r for r in rows if r["heat_source"] == "gas"), None)
        electric_rows = [r for r in rows if r["heat_source"] != "gas"]
        if gas_row is not None and electric_rows:
            electric_best = min(electric_rows, key=lambda r: r["cost"])
            if electric_best["high"] < gas_row["cost"]:
                result["preferred"] = electric_best["entity"]
                result["preferred_source"] = "electric"
                result["preferred_reason"] = "electric_clearly_cheaper"
            else:
                result["preferred"] = gas_row["entity"]
                result["preferred_source"] = "gas"
                result["preferred_reason"] = "gas_wins_tie_or_overlap"
        else:
            result["preferred"] = rows[0]["entity"]
            result["preferred_source"] = rows[0]["heat_source"]
            result["preferred_reason"] = "only_known_source"
    return result


def _unknown(scenario, slots, reason):
    scenario["reason"] = reason
    scenario["slots"] = [[UNKNOWN, None, None, None, None] for _ in slots]
    scenario["counts"] = {UNKNOWN: len(slots)}
    return scenario


def _scenario(config, pair, states, now, slots, temps, outdoor_temp) -> dict[str, Any]:
    scenario: dict[str, Any] = {
        "id": str(pair.get("id", "pair")),
        "label": str(pair.get("label", pair.get("id", "pair"))),
        "status": "unavailable",
        "reason": None,
        "cop_verified": False,
        "slots": [],
    }
    for key in ("zone", "gas_device", "heat_pump_device"):
        if pair.get(key):
            scenario[key] = pair[key]
    gas = _gas_side(config, pair, states, now)
    scenario["gas"] = gas
    cops: list[float | None]
    try:
        if pair.get("cop") is not None:
            cop = positive(pair["cop"])
            cops = [cop] * len(slots)
            cop_basis = "configured COP"
        elif pair.get("cop_reason"):
            raise ValueError(pair["cop_reason"])
        else:
            if not pair.get("cop_curve"):
                raise ValueError("cop_assumption_not_configured")
            cops = [_cop_or_none(t, pair["cop_curve"]) for t, _ in temps]
            known = [(i, c) for i, c in enumerate(cops) if c is not None]
            if not known:
                raise ValueError(
                    "outdoor_temperature_unavailable"
                    if all(t is None for t, _ in temps)
                    else "outdoor_outside_cop_curve"
                )
            cover = next((i for i, s in enumerate(slots) if s[0] <= now < s[1]), None)
            cop = cops[cover] if cover is not None and cops[cover] is not None else known[0][1]
            cop_basis = "assumed curve at forecast outdoor temperature per interval"
        uncertainty = pair.get("cop_uncertainty", DEFAULT_COP_UNCERTAINTY)
        if isinstance(uncertainty, bool) or not 0 <= float(uncertainty) < 1:
            raise ValueError("cop_uncertainty_invalid")
        uncertainty = float(uncertainty)
        scenario["electric"] = {
            "cop": round(cop, 3),
            "cop_basis": cop_basis,
            "cop_source": pair.get("cop_source", COP_SOURCE),
            "cop_relative_uncertainty": uncertainty,
            "outdoor_temp": outdoor_temp,
            "cop_by_interval": [None if c is None else round(c, 3) for c in cops],
        }
    except (TypeError, ValueError) as err:
        return _unknown(scenario, slots, str(err))
    if gas["status"] != "estimate":
        return _unknown(scenario, slots, gas.get("reason"))
    if gas["scope"] != "variable_all_in":
        return _unknown(scenario, slots, "non_comparable_cost_scope")
    counts: Counter = Counter()
    for (_, _, price), slot_cop in zip(slots, cops):
        if price is None or slot_cop is None:
            row = [UNKNOWN, None, None, None, None]
        else:
            code, nominal, low, high = classify(price, slot_cop, uncertainty, gas)
            row = [
                code,
                round(nominal, 5),
                round(low, 5),
                round(high, 5),
                GAS if gas["heat_cost"] < nominal else ELECTRIC,
            ]
        counts[row[0]] += 1
        scenario["slots"].append(row)
    scenario["counts"] = dict(counts)
    scenario["status"] = "ok" if not counts.get(UNKNOWN) else "partial"
    return scenario


def _cop_or_none(temperature, curve):
    """COP from the assumed curve; unknown (None) with no temperature or outside the curve."""
    if temperature is None:
        return None
    try:
        return interpolate_cop(temperature, curve)
    except ValueError:
        return None


def device_preview(config, states, slots, temps, gas, now):
    """All configured devices, explicit preview metadata only; no inferred fuel/COP.

    Heat-pump COP is evaluated per interval from the aligned forecast temperature; an
    interval without a validated temperature (or outside the assumed curve) has unknown
    heat-pump cost while gas and resistance costs stay visible.
    """
    models = config.get("outlook_devices") or {
        **INSTALLATION_PREVIEW_MODELS,
        **(config.get("device_economics") or {}),
    }
    result = []
    for entity in config.get("climate_devices", []):
        model = models.get(entity, {})
        state = states.get(entity)
        attrs = getattr(state, "attributes", {})
        row = {
            "entity": entity,
            "label": attrs.get("friendly_name", entity),
            "coverage": model.get(
                "coverage", "Room coverage not declared; not interchangeable"
            ),
            "heat_source": model.get("heat_source", "unknown"),
            "status": "unknown",
            "reason": "Preview model not configured",
            "costs": [],
        }
        try:
            kind = row["heat_source"]
            cop_series: list[float | None] | None = None
            if kind == "heat_pump":
                if model.get("cop") is not None:
                    factor = positive(model["cop"])
                    cop_series = [factor] * len(slots)
                elif model.get("cop_curve") and model.get("cop_source"):
                    cop_series = [_cop_or_none(t, model["cop_curve"]) for t, _ in temps]
                    known = [c for c in cop_series if c is not None]
                    if not known:
                        raise ValueError(
                            "heat_pump_temperature_unavailable"
                            if all(t is None for t, _ in temps)
                            else "outdoor_outside_cop_curve"
                        )
                    cover = next((i for i, s in enumerate(slots) if s[0] <= now < s[1]), None)
                    factor = cop_series[cover] if cover is not None and cop_series[cover] is not None else known[0]
                else:
                    raise ValueError("COP unknown; configure an explicit assumption")
                uncertainty = float(model.get("cop_uncertainty", 0.25))
                if not 0 <= uncertainty < 1:
                    raise ValueError("Invalid COP uncertainty")
                row.update(
                    factor=factor,
                    assumption=model.get(
                        "cop_source", "User-entered COP; not measured"
                    ),
                    formula="all-in electricity / COP",
                    uncertainty=uncertainty,
                )
            elif kind in ("gas", "electric_resistance"):
                factor = float(
                    model.get("efficiency", 1 if kind == "electric_resistance" else 0)
                )
                if not 0 < factor <= 1:
                    raise ValueError("HHV efficiency must be explicitly configured")
                row.update(
                    factor=factor,
                    assumption="Assumed efficiency, not measured",
                    formula=(
                        "gas / HHV efficiency"
                        if kind == "gas"
                        else "electricity / efficiency"
                    ),
                    uncertainty=0,
                )
            else:
                raise ValueError("Heating type unknown; configure preview model")
            row.update(status="estimate", reason=None)
            for position, (_, _, price) in enumerate(slots):
                value = (
                    gas.get("price")
                    if kind == "gas"
                    and gas.get("status") == "estimate"
                    and gas.get("scope") == "variable_all_in"
                    else price if kind != "gas" else None
                )
                slot_factor = cop_series[position] if cop_series is not None else factor
                if value is None or slot_factor is None:
                    row["costs"].append(None)
                elif kind == "gas":
                    # actual external price_min/price_max bounds (already validated by the
                    # gas normalizer), divided by the same HHV efficiency: never discarded
                    row["costs"].append(
                        [
                            round(gas["heat_cost"], 6),
                            round(gas["low"], 6),
                            round(gas["high"], 6),
                        ]
                    )
                else:
                    cost = value / slot_factor
                    u = row["uncertainty"]
                    lo, hi = sorted(
                        (value / (slot_factor * (1 - u)), value / (slot_factor * (1 + u)))
                    )
                    row["costs"].append([round(cost, 6), round(lo, 6), round(hi, 6)])
            if cop_series is not None:
                row["cop"] = [None if c is None else round(c, 3) for c in cop_series]
                unknown = sum(1 for c in cop_series if c is None)
                if unknown:
                    row.update(
                        status="partial",
                        reason="heat_pump_temperature_unavailable_for_some_intervals",
                    )
        except (ValueError, TypeError, OverflowError) as err:
            row["reason"] = str(err)
        result.append(row)
    return result
