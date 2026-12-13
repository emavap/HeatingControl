# Heating Control 2.12.0 — release candidate

- Add opt-in active schedule-conditioned total EUR/hour interval selector with
  explicit source/room heat-loss bounds, frost and both-fuel recovery loads.
- Validated reusable model JSON in supported economics options; no invented loads,
  measured-COP claims or arbitrary room-count ratios. Incomplete active models
  select available managed gas with exact commissioning gaps, not shadow dispatch.
- Preserve cold<5 gas guard, frost10, cooling, disabled/away schedules, explicit
  manual intent, dwell/confirmation, stale-input safety and House16 isolation.
- Compact live numeric dashboard: actual source/reason, gas/electric EUR/h bounds,
  potential savings, current tariff vs dynamic threshold, room chips and bars;
  detailed assumptions are behind a drill-down. Missing numbers show —.
- Existing installations remain unchanged until active model explicitly configured.

Local verification and independent-review outcome: see task handoff/test logs;
no live deployment or thermal calibration claimed. All engineering values in tests
are synthetic and must NOT be copied into production. See SCHEDULE-TOTAL-COST.md
for schema, commissioning gaps, supported setup, HACS deployment and rollback.

HACS artifact: normal GitHub source tag v2.12.0 containing custom_components/
heating_control (including frontend/total-cost-card.js), manifest version 2.12.0.
Do not publish/deploy until parent-owned independent review and release checks pass.

Verification at local handoff: 477 tests passed; 11 isolated real-HA staging cases
passed (including active total-cost tariff reversal, frost, persisted restart and
stale-tariff gas fallback); frontend numeric/reason assertions passed; compile and
diff checks clean. Supported real options-manager persistence tested with incomplete
active configuration and disabled/unknown/schedule settings preserved. Browser
rendering is not yet verified. Both independent Pi review attempts timed out without
findings (120s/300s), so independent review remains a parent-owned release gate.
