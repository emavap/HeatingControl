"""Configurable safety limits: commissioning may strengthen, never weaken defaults."""
from collections.abc import Mapping
from math import isfinite

LIMITS = {
    'cold_gas_guard_c': (5.0, 5.0, 20.0),
    'weather_max_age_seconds': (7200, 60, 7200),
}


def safety_limits(raw, *, strict=False):
    raw = raw if isinstance(raw, dict) else {}
    result = {}
    for key, (default, low, high) in LIMITS.items():
        value = raw.get(key, default)
        valid = (isinstance(value, (int, float)) and not isinstance(value, bool)
                 and isfinite(value) and low <= value <= high)
        if not valid:
            if strict:
                raise ValueError('invalid_' + key)
            value = default
        result[key] = value
    return result


# Dedicated outdoor-sensor freshness limit (top-level option, integer minutes).
OUTDOOR_MAX_AGE_KEY = 'outdoor_temp_max_age_minutes'
OUTDOOR_MAX_AGE_DEFAULT_MIN = 120  # legacy fixed 7200 s
OUTDOOR_MAX_AGE_MIN_MIN = 30
OUTDOOR_MAX_AGE_MAX_MIN = 360  # bounded: never accept outdoor data older than 6 h


def valid_outdoor_max_age_minutes(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and isfinite(value) and float(value).is_integer()
            and OUTDOOR_MAX_AGE_MIN_MIN <= value <= OUTDOOR_MAX_AGE_MAX_MIN)


def outdoor_max_age_seconds(config, total_cost_limits=None):
    """Effective outdoor max age. Missing/invalid -> legacy 7200 s.

    An explicitly configured active total-cost weather_max_age_seconds can only
    shorten the dedicated limit, never lengthen it.
    """
    config = config if isinstance(config, Mapping) else {}
    minutes = config.get(OUTDOOR_MAX_AGE_KEY, OUTDOOR_MAX_AGE_DEFAULT_MIN)
    if not valid_outdoor_max_age_minutes(minutes):
        minutes = OUTDOOR_MAX_AGE_DEFAULT_MIN
    seconds = int(minutes) * 60
    raw = dict(total_cost_limits) if isinstance(total_cost_limits, Mapping) else {}
    if 'weather_max_age_seconds' in raw:
        seconds = min(seconds, safety_limits(raw)['weather_max_age_seconds'])
    return seconds
