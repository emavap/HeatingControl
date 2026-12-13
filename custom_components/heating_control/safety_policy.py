"""Configurable safety limits: commissioning may strengthen, never weaken defaults."""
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
