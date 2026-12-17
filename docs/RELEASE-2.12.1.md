# Heating Control 2.12.1 — configurable outdoor temperature freshness

## Change
House18 previously treated the outdoor temperature sensor as stale after a fixed
7200 s (2 h) without a report and fell back to managed gas. 2.12.1 adds a dedicated
option in the economics (prices) options step:

| Option | Unit | Default | Allowed |
|---|---|---|---|
| `outdoor_temp_max_age_minutes` | whole minutes | 120 (= previous 2 h) | 30–360 (6 h ceiling) |

- Missing, non-integer, boolean, non-finite or out-of-range stored values fall back to
  120 min, so existing installs behave exactly as before. No data migration.
- Age is measured from HA `last_reported` (falls back to `last_updated`), so an
  unchanged value that the sensor re-reports counts as fresh. Sensor polling is unchanged.
- An *active* `schedule_total_cost.weather_max_age_seconds` (60–7200) can still only
  shorten the effective limit: effective = min(dedicated, total-cost value).
- Diagnostics: `source_selection.house18.outdoor_max_age_seconds` shows the effective limit.
- Unchanged: price freshness, room/actuator availability, cold gas guard, dwell,
  confirmation, manual intent, cooling, House16.

## Verification
- `python3 -m pytest -q`: 561 passed (new tests/test_outdoor_max_age.py: default 7200 s
  boundary accept/reject at 7200/7201 s, 240 min accepts 2 h 48 and 4 h exactly, rejects
  4 h + 1 s and 5 h, last_reported preference, invalid/default fallback, read-only
  mapping options, options-flow accept/reject/defaults, translations).
- `HEATING_STAGING=1 python3 -m pytest tests_staging/test_real_ha_setup.py -p pytest_homeassistant_custom_component --asyncio-mode=auto -q`:
  13 passed (new: default 7200 s, options update to 240 min, reload and restart persistence).
- Staging found and fixed one bug: real HA passes options as a read-only mapping, not a dict.
