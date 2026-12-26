# House18 economic schedule control (not deployed)

User23577 explicitly selected the existing very_cold comfort policy when gas wins.
This replaces the earlier inert room-acceptance proposal. No additional room
acceptance list is required. This is a commissioned schedule policy, **not** a
claim that partial electric room coverage can heat the whole house.

## Mapping and exact behavior

HC1 climate.thermostat_hc1 serves ALL House18. Electric devices cover only:
- living: climate.aircokitchen_aircokitchen
- master: climate.aircobedroom_8ac419_aircobedroom
- office: climate.aircobedroom2_aircobedroom2
- bathroom: climate.black_heater (resistance)

House16 is never a member of this source policy. Since 2.13.0 it can optionally
FOLLOW the finished decision (see RELEASE-2.13.0.md) without influencing it. No complete room list, verified
valves, exclusive pairs or coverage_complete declaration is invented.

Every coordinator cycle evaluates actual-weather schedules normally and evaluates
a second snapshot with the EXISTING schedule engine in very_cold. Only mapped
House18 DeviceDecisions from that counterfactual may replace actual decisions.
This preserves gas's own schedules (e.g.19 day/17 night), enabled flags, device
exclusions, presence, per-schedule trackers, away targets and any bathroom exception.
Gas selection does NOT blanket-disable every electric device: exact very_cold
behavior, including any independently configured exception, is authoritative.
Actual weather and outdoor diagnostics are never falsified.

- **Gas wins:** House18 follows the virtual very_cold snapshot. No actual-weather
  room top-ups are added. Gas need not already be above frost10: it is commanded
  to its own scheduled comfort target. Before stopping room heat, gas HVAC mode
  and target are acknowledged; that is NOT proof the burner is firing.
- **Electric wins:** restore the unchanged ACTUAL-temperature schedule branch,
  including existing gas frost10 behavior. This is the user's explicit existing
  source-switch comfort choice, not proven complete demanded electric coverage.
  Only independently scheduled room heat can start. Confirm room HVAC/targets
  before allowing the gas target reduction. Never true-off HC1 through this policy.
- Cooling/mixed heat-cool remains actual legacy, no invented cooling demand.
- Disabled gas or missing/unavailable gas fallback: actual legacy, no room heat
  suppression. If gas has no scheduled comfort while actual rooms demand heat,
  retain actual schedules rather than suppress them into an inactive fallback.
- Below5C forces gas-backed very_cold schedules, bypassing economic dwell.
- Missing/stale/unknown weather or costs immediately select the available gas /
  very_cold branch, including a prior electric incumbent at frost10 or a cold start
  without valid inputs. This bypasses economic dwell and resets pending savings
  confirmation. Existing gas availability/type/management and cooling gates remain
  authoritative: disabled/unavailable gas keeps actual legacy, never suppresses
  room comfort into an unavailable fallback. Unknown/unavailable room heating also
  selects available gas fallback immediately.

## Cost and state contract

All actually scheduled, enabled electric HEAT candidates must clearly beat gas
before selecting the actual-temperature/electric branch; any noncompetitive
candidate prefers gas. Compare equal variable cost scopes. Gas uses the low price
bound; heat pumps use25% COP uncertainty and electric upper price bounds, including
negative prices correctly. Electric must beat gas by max(10%, .005 EUR/kWh heat).
Per-device configured COP/efficiency and price validation remain authoritative;
no guessed live costs or shared proxy curve are injected. Fixed-declared tariff
validity is the existing device_costs contract, not independently verified billing.

Defaults: minimum dwell1800s; persistent pending savings confirmation300s.
Options house18_min_dwell_seconds (60..86400) and
house18_confirm_savings_seconds (0..7200) can explicitly tune these; invalid values
use defaults. Persisted state is validated and survives reload/restart.
Tariff crossings are reevaluated every cycle. Only CHANGED House18 decisions are
sent through the existing serialized ClimateController; normal comfort transitions
retain normal legacy authority. No repeated tariff-only command churn; existing
bounded verification retries remain responsible for failed/unconfirmed commands.
Pending handover can retain the old available source indefinitely without retrying
unboundedly; failures/pending are visible, never assumed confirmed.

Explicit heating_control.set_manual_override on a mapped device holds the shared
House18 group for the bounded duration (max7200s; zero cancels), revoking group
verification authority. Disabled/unmanaged devices are never enabled by this
policy. Unknown external pushes are not treated as explicit manual intent.

Diagnostics source_selection.house18 publishes selected_source, reason,
actual_outdoor_band, schedule_band, partial_electric_coverage=true, desired targets,
dispatch targets, pending_confirmation and explicit manual expiry. They are
recomputed consistently every cycle, not reverted to raw schedules on tariff ticks.

## Exact activation after independent review and staging

1. Review diff and run unit+real-HA staging; fresh backup integration+config entry.
   Parent already holds a protected rollback tar; implementation made NO live writes.
2. Preserve ALL schedules, trackers, disabled flags, House16 settings, configured
   economics and valid tariff policies. Verify actual mappings above, HC1 gas HHV
   efficiency, room COPs, resistance typing, price scope and fresh weather entity.
   Keep device_off_temperatures[climate.thermostat_hc1]=10.
3. Roll out the reviewed code and reload with the new profile still disabled
   (default false). Then use the SUPPORTED options flow, never edit live
   core.config_entries/storage:
   Settings → Devices & services → Heating Control → Configure. Submit global
   settings and device selection unchanged. On the economic_prices form enable
   house18_economic_control (House18 economic schedules). Keep existing prices,
   tariff policies/validity and all other form values unchanged. Enabling this
   toggle automatically selects source_selection_mode=legacy_temperature and
   source_selection_price_gate=false; no exclusive-pair confirmation is needed.
   Continue unchanged through gas conversion, each device economics model and
   off-temperatures (confirm HC1=10), then choose Done in schedule management.
   Save completes the official options flow and triggers the normal reload.

   For an authorized API client, start Home Assistant
   POST /api/config/config_entries/options/flow with {"handler": "ENTRY_ID"};
   submit each returned step to /api/config/config_entries/options/flow/FLOW_ID,
   preserving its current/default/suggested field values. Set ONLY
   house18_economic_control=true on economic_prices, then finish the same steps
   above. Do not send the bool blindly to the init form or replace entry.options.
   Cancel rather than guess a missing field. Preserve tariff validity bounds when
   submitting optional suggested values. The HA integration-options tool/UI may
   drive this same official flow instead of direct HTTP.

   Keep economic_zones empty; no pair declarations. Unknown top-level options,
   disabled flags, schedules, trackers and models are preserved by the normal
   options merge (covered by a real HA options-manager enable/disable roundtrip).
   The obsolete house18_gas_comfort_rooms list has no effect and need not be edited.
4. After the official options save/reload, verify actual9.4C +
   expensive electricity changes gasfrost10/living19 to gas's own19/livingOFF,
   subject to HVAC/setpoint handover acknowledgement and exact bathroom schedule.
   Verify night/away, tariff reverse after dwell, frost10, no House16 tariff calls,
   diagnostics and bounded failure/manual handling. No burner claim without telemetry.
5. Rollback: run the same official options flow with house18_economic_control
   disabled and otherwise unchanged, or restore backup/reload. Original
   actual-temperature schedules resume.

Tests simulate services inside the process; no production hardware acceptance has
been performed. Price forecast/outlook remains informational and never actuates.
