# ADR-0002: whole-house heating architecture (planner -> actuator -> feedback)

Status: accepted design; layers 1-3 partially implemented (pure modules + tests), actuator and migration pending. Date 2026-12-07. Supersedes the pair-only zone idea in THERMAL_ECONOMICS.md for activation purposes.

## Context (evidence)
* Legacy: schedules/presence/outdoor band -> per-device decisions -> controller applies ONLY on state transitions ("preserving manual changes"), no expiry, no reconciliation. The unexplained 20:53 bathroom-heater change therefore persists and is indistinguishable from intent. No attributable HA service call was recorded, but null context/incomplete logging cannot prove external origin or a button; origin UNKNOWN.
* The shipped economic mode is pair-only (1 gas + 1 heat pump, exclusive same-zone); this house has one whole-house gas thermostat (frost setpoint 10 C, not true off), three single-room aircos and a resistance heater. A cost winner per pair could switch off whole-house heat.
* Unsupported fan modes were recorded as failed commands, blocking observation/confirmation of the thermostat.

## Decision: one pipeline, one writer
1. **Comfort demands** (existing schedule/presence/band evaluation, unchanged) -> per-device desired comfort.
2. **House planner** (`house_arbiter.py`, pure): one plan for the whole house from demands, user-proven coverage, capacity/band, external prices with bounds, COP proxy + uncertainty, cold guard (<5 C very_cold = gas-backed), dwell, input freshness. Fail-safe = legacy plan (identical to today's decisions). Gas thermostat is never turned off (frost setpoint at most, only when every served room is proven electric).
3. **Actuator** (sole writer, serialized, to be built in `controller`): applies a plan with typed capabilities, confirmed handover (loser confirmed off before winner on), bounded retries/backoff, observes actual state, records failures. Nothing else (outlook, scripts of this integration) commands devices.
4. **Feedback**: observed states -> `house_arbiter.reconcile` classifies: as planned / pending / unexplained external (visible, 900 s grace, <=2 reconcile commands, then `fight_detected`) / confirmed manual (explicit, bounded 7200 s). An unknown external change is never treated as proven manual intent. Gas thermostat: 60 s grace, desired is always heat.
5. **Outlook** shares the cost model, never commands.

## Contracts
* `DeviceCapabilities` (`device_capabilities.py`): off_mode true_off|frost_setpoint|unsupported with evidence advertised|configured|verified; fan/preset/temp range typed; fan absent = step not applicable (controller fixed: no failed command, no blocked observation).
* `DecisionRecord` (`decision_record.py`): plan id (deterministic), input freshness, strategy+reason, overrides with expiry, pending/failed commands, desired vs actual per device, healthy flag; published as diagnostics, secret-free.
* Coverage config (user-proven only): room -> {devices, gas_covers, proven, capable_bands}. Unproven => legacy.

## Migration / staging (no big bang)
S0 (done) evidence preserved, attribution automation, outlook live, pure modules + tests.
S1 observe-only: coordinator computes the plan + DecisionRecord every cycle, publishes diagnostics, sends nothing (legacy keeps control). Compare plan vs legacy decisions in prod for a period.
S2 reconcile-only for non-gas devices (external-change handling) behind an option, with persisted state (external/last_command/confirmed_manual/dwell).
S3 electric allowed per proven room via the sole actuator; gas stays on until every served room is proven.
Each stage: staging HA test, independent review, fresh backup, one restart, verify, rollback = previous files + backup. Legacy remains the default (`source_selection_mode` legacy_temperature) until S3 is explicitly enabled.

## Test matrix (implemented in tests/test_house_arbiter.py, test_capabilities_and_record.py, test_heating_outlook.py)
external-on incident replay, restart (state kept/lost), stale/missing inputs, partial failure, whole-house coverage (proven/unproven/mixed), uncertainty + margin, negative prices, cold guard, manual (confirmed/expired), dwell, capability typing, record determinism. Still to add with the actuator: serialized handover, retry/backoff against fake services, persistence round-trip, staging HA setup/reload.

## Open items
Actuator implementation + wiring (S1-S3), persisted store, config-flow coverage option, independent review of actuator, user-proven physical coverage (needed only to enable electric; gas fallback is safe now).

## Independent review outcome (twin-partner, 2026-12-07) and disposition
Verdict: design sound; NO-GO for the actuator until findings fixed; conditional go for S1 (observe-only).
Fixed in pure code + tests (334 pass): (1) unavailable/unknown observations are never external changes (`observation_unknown`, tracking untouched); (2) desired state is on/off semantic (heat/on/auto = on) plus setpoint within 0.5 C, device-type aware inputs (observed/desired setpoints); a room device switched OFF while scheduled is visible only, never fought; only whole-house gas is restored; (3) outside `economic` mode the reconciler follows the LEGACY demand only, `forbid_electric` has no effect before S3; (5) missing/non-fresh required inputs (electricity, gas, weather) fail safe to legacy; plus gas may idle only when the user declared the room list complete (`coverage_complete`).
Open before S2/S3: (4) a single writer: reconcile commands must go through `ClimateController` (shared `_history`, lock) so `manually_changed` and the legacy transition apply do not misread or overwrite them; persisted state store; capability-typed command builder (frost setpoint/switch-like heaters) in the actuator; remaining review points (output truncated at the display cap) to be re-requested on the actuator review.

## Recovery requirements and checkpoint (21:45 CET)
User23291/23294: optional collections of independent gas generators and arbitrary aircos; source-to-many-zone coverage, no exactly-one global winner across independent wings. Radiator/TRV is an emitter, not a boiler: emitter -> room/zone -> assigned generator. Optional room sensors/multiple emitters; verified valve isolation and actual feedback required before selecting room airco over radiators. Legacy uncontrolled radiators constrain coverage. Missing/stale sensor, unavailable/stuck TRV or lost Wi-Fi retains safe generator availability. Minimum-flow/bypass, pump-overrun and minimum-cycle safeguards must be commissioned before new boiler-enable control. No future entity invented/enabled. Pure coverage_graph.py represents these contracts and tests independent circuits, arbitrary aircos, unknown valve feedback and invalid ownership/references; not commissioned runtime dispatch.

Recovery code serializes legacy apply, interlock and bounded reconciliation through one controller lock/history. Coordinator opt-in house_control_stage=observe|reconcile (default disabled) computes legacy-demand feedback; reconcile persists retry state before dispatch and prohibits unsolicited room-on commands. UNDEPLOYED pending independent review. Explicit manual-override API, validated persisted-state schema, inactive-gas/frost semantics, complete economic topology dispatch and coverage UI remain required before full completion. Tests340 +11 subtests; existing real HA core staging6 pass, not live hardware tests.

User23297 authorizes bounded live HA command/confirmation/restore acceptance after code/review/staging. HVAC heat/off or service success is not burner confirmation when action telemetry absent. Whole-house-gas to single-room-airco handover remains prohibited; no fake production weather/prices or safety bypass.

## First independent recovery review and fixes (21:55)
Actuator deployment blocked by review. Fixes now pending targeted re-review: verifier retries share command lock and recheck generations after service awaits; disabling invalidates observations. Effective inactive gas expectations include configured frost target (otherwise actual off), unmanaged decisions omitted. Nested persisted metadata and finite observed setpoints validated. Explicit heating_control.set_manual_override accepts managed entity, duration0..7200 seconds, persists absolute expiry, cancels pending retry authority; zero cancels. Scope is house-feedback hold only: legacy schedule transitions and safety remain authoritative. Unknown push is not manual intent. Tests cover invalid/NaN state, inactive gas, retry/off/disable/interlock serialization and service/settle cancellation, override persistence/expiry/cancel, duplicate source/emitter ownership and hydraulic gates. No production changes.

## User23307: gas tie preference and separate cooling
Prefer gas for equal/near-equal heating costs and overlapping uncertainty. Electric heat must beat gas low-bound with conservative COP-adjusted high cost by a meaningful configurable margin; existing policy defaults relative_margin=0.10 and absolute_margin=0.005 EUR/kWh are engineering defaults, NOT user-specified numbers. Do not silently relax coverage/comfort/coldguard/dwell. Cooling is a separate demand: only verified cooling-capable heat pumps advertising cool are eligible; never boilers/radiators/resistance. Pure demand_modes.py rejects same-zone heat/cool conflicts, independent wings may differ. No automatic cooling enabled. Future cooling actuator needs deadband/mode interlock and relevant humidity/condensation/hydraulic safeguards; no assumed hardware capabilities.

## Second recovery review: cancellation and lifecycle (22:12)
Review blocked actuator release again: a cancelled OFF during settle retained old heat-verifier authority, and unloaded controllers retained delayed retry authority. Fix: each device application invalidates prior observation generation before first await; cancellation never rolls back authority. Controller shutdown permanently retires dispatch, invalidates generations, cancels/drains tracked verification tasks and waits for shared command lock/in-flight services before replacement owner setup. Retired dispatch is gated before/after service await and scheduling. Successful unload invokes shutdown; setup defensively retires existing owner. Tests reproduce old heat19 verifier + cancelled off settle, delayed verifier after unload/setup, tracked task drain and in-flight retirement blocking further command steps.
Pair economic selector now also prefers gas for near ties/overlap regardless of incumbent/no incumbent, using real heat_cost_price_interval lower gas bound and configurable margin, while preserving minimum dwell and savings-confirmation delay. Pair architecture still NOT enabled for this installation. Further targeted independent review required; no production writes.

## House18 commissioned schedule policy (2026-12-09; not deployed)

User23577 resolved comfort: gas-winning House18 must use its EXISTING very_cold
behavior even when actual weather is mild. This supersedes the earlier transition-
only, room-acceptance proposal. The existing schedule engine computes a separate
very_cold counterfactual, merged only for mapped House18 devices (including any
bathroom exception); House16 and actual outdoor diagnostics remain untouched.
Electric-winning restores the unchanged actual-temperature schedule branch,
including existing gas frost10. This specific user-accepted comfort/source-switch
policy is NOT a complete electric coverage proof or generic whole-house handover
permission. No coverage_complete or exclusive pair declarations are made.

Every cycle reevaluates conservative scoped costs, gas-near-tie preference,25% COP
uncertainty, persisted dwell/savings confirmation and fresh inputs. Only changed
House18 targets enter the existing sole serialized controller on tariff crossings;
selected desired/dispatch/reason diagnostics stay consistent across cycles.
HVAC/setpoint acknowledgements guard comfort-source transitions, not burner firing.
Explicit bounded manual intent freezes/revokes retry authority for the shared group;
missing/unavailable gas or disabled gas comfort never suppresses scheduled rooms
into an inactive fallback. Pair dispatch/generic gate remain excluded.
See HOUSE18-ECONOMIC-ACTIVATION.md for activation/rollback and exact failure policy.
Unit tests use the real schedule engine/controller; real-HA staging includes fixed
mapped IDs at9.4C, expensive electricity gas19/livingOFF, tariff reverse to existing
electric branch/frost10, no-churn, House16 isolation and restart persistence.
No production writes or live hardware acceptance occurred.

Targeted pre-production review fix: missing/stale/unknown prices or weather now
immediately select available, managed gas / very_cold schedules, bypassing economic
dwell and clearing pending confirmation (also from an electric/frost10 incumbent
and cold start). Disabled/unavailable gas and inactive scheduled gas comfort retain
actual legacy room comfort. Cooling/manual gates remain unchanged. Unit tests cover
weather/gas/electric stale/missing/unknown, pending reset, fallback availability and
House16 isolation; real-HA staging replays unknown electricity after electric restart.
A supported economic_prices Boolean toggle now enables/disables House18 through the
official HA options flow. It normalizes pair mode/generic gate to inert legacy,
requires no false coverage declarations, and preserves unknown top-level options,
disabled flags, trackers, schedules, device models and frost through a real options-
manager enable/disable roundtrip. Raw live core.config_entries editing is NOT needed.

## Followers of the source decision (2026-12-26, 2.13.0)

Marco replaced "House16 remains independent": its boiler follows the same final
decision as House18. House16 has no electric heating, so it is lowered to a floor
instead of being switched off. Decisions:
- Follower, not member: membership would feed its `auto` schedule into the cooling
  gate and let it influence the economics.
- Separate command lane (a second `ClimateController`, background task). This is a
  deliberate exception to "one writer": each device still has exactly one writer.
- Its own dwell for lowering again, because a `legacy` interruption clears the
  profile's dwell. Restoring heat is never delayed.
- Marco set the House16 floor to 16 °C (code default stays 17).
- Undelivered commands are tracked in the controller and sent again at a bounded
  rate; a manual change ends that.
