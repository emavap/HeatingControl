"""Are the inputs of the decisions there and recent? Pure reading, no commands."""
from __future__ import annotations

from datetime import datetime

from .safety_policy import outdoor_max_age_seconds

NO_VALUE = (None, "", "unknown", "unavailable")
# Reasons of device_costs that mean "no usable price now", not "not configured".
PRICE_REASONS = {
    "price_entity_missing": "no value",
    "price_stale": "not reported for too long",
    "price_interval_expired": "the last known price has ended",
    "price_fixed_expired": "the fixed price has ended",
    "price_not_yet_valid": "not valid yet",
    "invalid_price": "no usable value",
}


def usable(state) -> bool:
    return state is not None and state.state not in NO_VALUE


def has_value(states, entity) -> bool:
    return bool(entity) and usable(states.get(entity))


def is_moment(value, now) -> bool:
    """A stored time that can be true: a finite number, not in the future."""
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and 0 <= value <= now)


def _name(states, entity) -> str:
    state = states.get(entity)
    return str((getattr(state, "attributes", None) or {}).get("friendly_name") or entity)


def _tracker_groups(config):
    yield [t for t in config.get("device_trackers") or [] if t]
    for schedule in config.get("schedules") or []:
        if schedule.get("enabled", True):
            yield [t for t in schedule.get("schedule_device_trackers") or [] if t]


def _age(state, now):
    stamp = getattr(state, "last_reported", None) or getattr(state, "last_updated", None)
    try:
        return now - stamp.timestamp()
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def input_issues(config, states, costs, now, band, *, outdoor_ok, band_at=None, zone=None,
                 presence_assumed=False, remembered=None) -> list[str]:
    """Plain texts for people; stable while nothing changes, so history stays small."""
    issues = []
    sensor = config.get("outdoor_temp_sensor")
    if sensor:
        limit = outdoor_max_age_seconds(config)
        if not outdoor_ok:
            since = f" since {datetime.fromtimestamp(band_at, zone):%d-%m %H:%M}" if band_at else ""
            kept = f"; the weather of then stays in use: {band.replace('_', ' ')}" if band and since else ""
            issues.append(f"Outdoor temperature: no value{since}{kept}")
        else:
            age = _age(states.get(sensor), now)
            if age is not None and age > limit:
                issues.append(f"Outdoor temperature: not reported for more than {limit / 3600:g} hours")
    silent = sorted({t for group in _tracker_groups(config) for t in group if not has_value(states, t)})
    if silent:
        def who(tracker):
            if tracker not in (remembered or {}):
                return _name(states, tracker)
            home, until = remembered[tracker]
            return (f"{_name(states, tracker)} (last answer {'home' if home else 'away'}, "
                    f"counts until {datetime.fromtimestamp(until, zone):%d-%m %H:%M})")
        text = "Presence: no value from " + ", ".join(who(t) for t in silent)
        if presence_assumed:
            text += "; the heating assumes somebody is home"
        issues.append(text)
    disabled = set(config.get("disabled_devices") or [])
    prices: dict[str, str] = {}
    for entity, cost in costs.items():
        if entity in disabled or cost.get("status") == "estimate" or not cost.get("price_entity"):
            continue
        price = cost["price_entity"]
        if not has_value(states, price):
            prices[price] = "no value"
        elif cost.get("reason") in PRICE_REASONS:
            prices[price] = PRICE_REASONS[cost["reason"]]
    issues += [f"{_name(states, price)}: {text}" for price, text in sorted(prices.items())]
    return issues
