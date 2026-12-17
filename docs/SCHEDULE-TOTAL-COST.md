# Schedule-aware total-cost selector (2.12.0 candidate)

## Relationship to the relative heat-ratio policy

The opt-in active relative heat-price ratio heuristic (see
RELATIVE-HEAT-RATIO.md) is a dimensionless dispatch policy that needs no W/K,
frost, rebound or evidence commissioning. When both it and this physical
total-cost model are active, the relative ratio policy takes precedence for
dispatch; this physical model remains optional and observational.

## Active, not shadow

The supported economics options form accepts **Schedule total-cost model**, a
validated JSON object stored as schedule_total_cost. mode=active replaces the old
per-unit economic winner with total EUR/hour interval comparison. It is not a
shadow setting. Missing/expired engineering evidence selects managed gas immediately
and reports total_cost_missing_calibration; it does not pretend the load is zero.
Disabling this model (mode=off) removes it from dispatch. If the relative
heat-ratio policy is still active it takes precedence instead; only when both
models are disabled does the commissioned v2.11.8 unit-cost policy apply.

The pure total_cost.py model contains no installation IDs or schedule times.
The currently commissioned runtime adapter remains scoped to existing House18
members: it rejects any extension into House16 or omission of active House18 heat.
This release does not authorize a new generic household writer or gas-coverage claim.

## Model and exact schema

Every interval is [lower, upper], finite, ordered, nonnegative unless stated.
Unknown keys and invalid types/ranges are rejected by the options form before save.
Incomplete but structurally valid active models are allowed and safely select gas.

| Key | Meaning / validation |
| --- | --- |
| mode | off (default) or active |
| gas_entity | climate ID of commissioned gas source |
| electric_entities | unique climate IDs, no gas duplication |
| heat_loss_w_per_k | mapping of gas source AND every scheduled electric device to positive [W/K low, high]; gas value is effective gas-supplied whole-house loss, not one room |
| gas_frost_thermal_kw | explicit delivered-heat kW interval while gas is at existing off/frost target |
| rebound_electric_kw | gas and electric keys: explicit average electrical kW recovery/auxiliary interval for each complete alternative |
| rebound_gas_thermal_kw | gas and electric keys: explicit average delivered gas-heat kW recovery interval for each alternative |
| evidence_at | Unix UTC seconds for engineering evidence; future dates rejected at runtime |
| max_age_seconds | 60–2678400; default 604800 (7 days) |
| basis | nonempty provenance/assumptions string, max 2000 characters |
| partial_coverage_accepted | must be true before electric can win |
| cold_gas_guard_c | active-mode gas-only guard below this outdoor temperature; default 5 °C, allowed 5–20 °C (cannot weaken existing protection) |
| weather_max_age_seconds | active-mode outdoor-report maximum age; default 7200 seconds, allowed 60–7200. Since 2.12.1 it can only shorten the dedicated `outdoor_temp_max_age_minutes` option (see RELEASE-2.12.1.md) |
| cop_uncertainty | fractional COP uncertainty 0–0.75; default 0.25 |
| gas_efficiency_uncertainty | fractional delivered HHV efficiency uncertainty 0–0.5; default 0.10; upper efficiency capped at 1 |
| relative_margin | 0–1; default 0.10 |
| absolute_margin_eur_h | 0–100; default 0.02 EUR/h |
| power_sensors | optional electric-device -> sensor ID mapping; observational diagnostics ONLY, never a counterfactual or dispatch load |

Per-device heat source, COP/efficiency, price entities, all-in price scope and
freshness remain in existing supported device-economics/tariff forms. The new
model requires comparable variable_all_in scopes. It inherits the existing
weather freshness gate. The safety keys above are validated/persisted in the same
options JSON; invalid runtime values revert to unchanged safe defaults. mode=off
restores original 5 °C / 7200-second limits. Effective safety_limits appear in
control diagnostics. Rebound bounds represent the full repeating heating cycle
(including later recovery), normalized per hour; explicit [0,0] is a commissioning
claim requiring evidence, NOT a default. Calibrate gas W/K for the gas-supplied
portion when resistance supplements the gas alternative to avoid double counting.

For each finalized schedule profile: steady delivered heat = W/K *
max(scheduled target - outdoor, 0) / 1000. COP/efficiency and tariff bounds convert
to cost intervals. Both alternatives include any scheduled resistance devices,
gas frost demand, electric auxiliaries and gas/electric recovery. No instantaneous
hvac_action/current-temperature zero-load comparison, room multiplier or measured
COP claim. Schedules identify requests, not measured loads.

Electric wins only if its upper total is below the gas lower total minus
max(absolute margin, relative margin * abs(gas lower total)). Overlap/tie picks gas.
The displayed threshold solves BOTH margin inequalities, including electric loads
in the gas alternative. It assumes positive tariff and a common price shift with
fixed uncertainty width. Negative tariffs or non-monotonic slope show no scalar
threshold (—); interval dispatch still works. Savings are potential electric-vs-gas
model differences, not realized savings. Two-decimal costs/three-decimal tariffs
are display precision, not measurement accuracy.

## Safe active uncommissioned setup

Use the existing options flow, preserve all other form fields/settings, and paste
an object with mode=active, gas_entity and electric_entities mapped to the existing
commissioned devices. Empty heat_loss_w_per_k is valid. Do NOT insert test loads or
fabricate frost/recovery/evidence values. Include every active House18 electric
request (bathroom included if eligible). Such setup activates the new selector's
explicit gas safety fallback and exposes exact missing fields; it is NOT a
commissioned cost optimization and will not produce invented EUR/h numbers.

Minimum outstanding physical inputs: bounded effective gas-supplied whole-house
W/K, per-scheduled-room W/K (especially bedroom/bathroom), gas frost heat demand,
and both-fuel full-cycle recovery intervals, with provenance/date and accepted
partial-room comfort. Existing configured COP/efficiency remains an estimate.
Disabled/off devices need no load until they become eligible; newly active missing
loads immediately fall back to gas. No fixed times, room counts or new schedules.

## Evidence limitation

Reviewed Dec7–13 history: gas counter 713 rows, heating energy 8581, DHW 819,
outdoor 146, thermostat 644, kitchen estimated power 1243, office 50. End-point
deltas 29.096 m³, 286.06 heating kWh and 32.08 DHW kWh are not normalized matched
thermal demand or proven delivered heat. Bedroom/bath power absent. Kitchen's
supplied 1.078 kWh at Dec13 02:10–06 UTC cannot be compared causally to gas:
gas was also zero during preceding 00–02:10. Never use that as a savings ratio.

## Dashboard and deployment

Main view: actual controlling source/reason badge, gas/electric cost bounds with
comparison bars, potential savings EUR/h and %, current electricity vs threshold,
scheduled-device chips. Missing numbers are —. Expand Decision details for model
gaps/provenance or tap diagnostics; cost-details subview retains the older forecast.
No raw model JSON or repeated caveats in the main view. Room chips use the
adapter/profile electric-device whitelist and explicit gas identity, independent
of assumptions/calibration availability; missing identity metadata suppresses
chips instead of guessing that gas is a room.

Local candidate only. Main owns publication/HACS update, supported options flow,
backup/rollback, reload/restart and live verification. Do not copy component files
to production. Snapshot canonical entry data+options, schedules/disabled/manual/
frost and House16 state; after supported update/config save verify only authorized
model fields changed. Confirm installed manifest, frontend registration/rendering,
entity recovery, model mode=active, actual controlling reason (including safety/
dwell), no pending hardware command errors, unchanged unrelated controls. Rollback:
mode=off in the same supported flow removes this model from dispatch (the
relative heat-ratio policy, if still active, then takes precedence); disabling
both models restores the old policy. HACS 2.11.8 plus backed-up settings is the
code rollback. Do not restore raw live storage while HA runs.
