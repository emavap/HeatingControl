# Heating Control 2.12.0 — release candidate

- Add opt-in active relative heat-price ratio policy (dimensionless, per
  automatically counted requested zones): electric runs only while the binding
  eligible-zone ratio is below the allowed ratio (defaults 1.5 / 1.25 / 1.0 for
  1 / 2 / 3+ zones, nonincreasing and positive). The defaults are a user-tuned
  economic premium tradeoff (electric allowed at up to 1.5×/1.25×/1.0× the gas
  heat price), not a physical conservatism claim. Needs no physical W/K
  commissioning; conservative lower electric COP and upper gas efficiency;
  resistance is COP=1. See docs/RELATIVE-HEAT-RATIO.md.
- Add opt-in active schedule-conditioned total EUR/hour interval selector with
  explicit source/room heat-loss bounds, frost and both-fuel recovery loads.
- The relative heat-ratio policy takes precedence over the physical total-cost
  model for dispatch when both are active; the physical model stays optional.
- Validated reusable model JSON in supported economics options; no invented loads,
  measured-COP claims or arbitrary room-count ratios. Incomplete active models
  select available managed gas with exact commissioning gaps, not shadow dispatch.
- Preserve cold<5 gas guard, frost10, cooling, disabled/away schedules, explicit
  manual intent, dwell/confirmation, stale-input safety and House16 isolation.
- Compact live numeric dashboard: actual source/reason, gas/electric EUR/h bounds,
  potential savings, current tariff vs dynamic threshold, room chips and bars;
  detailed assumptions are behind a drill-down. The relative-ratio card shows
  delivered-heat EUR/kWh, current/allowed ratio, counted zones and the derived
  electricity-tariff threshold. Missing numbers show —.
- Existing installations remain unchanged until active model explicitly configured.

Local verification and independent-review outcome: see task handoff/test logs;
no live deployment or thermal calibration claimed. All engineering values in tests
are synthetic and must NOT be copied into production. See SCHEDULE-TOTAL-COST.md
for the physical model schema/commissioning gaps, RELATIVE-HEAT-RATIO.md for the
relative ratio heuristic, and both for supported setup, HACS deployment and rollback.

HACS artifact: normal GitHub source tag v2.12.0 containing custom_components/
heating_control (including frontend/total-cost-card.js), manifest version 2.12.0.
Do not publish/deploy until parent-owned independent review and release checks pass.

Verification after review fixes: 513 unit tests and 12 isolated real-HA staging
cases passed (including the active relative heat-ratio dispatch, restart
persistence, service edit and House16 isolation, plus the total-cost tariff
reversal, frost, persisted restart and stale-tariff gas fallback); frontend
numeric/reason and relative-ratio assertions passed; compile and diff checks
clean. Supported real options-manager persistence tested with incomplete active
configuration and disabled/unknown/schedule settings preserved. Browser rendering
is not yet verified. Safety defaults remain 5 °C / 7200 seconds, and configured
limits can only strengthen protection (5–20 °C / 60–7200 seconds). The relative
heat-ratio policy is a user-tuned heuristic and is not presented as a measured
physical optimization. Main owns acceptance/publication/HACS verification;
commissioning is still a separate blocker to meaningful numeric switching.
Uncommissioned gas fallback is not presented as the requested functioning optimizer.
