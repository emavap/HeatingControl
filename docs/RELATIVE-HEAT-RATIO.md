# Active relative heat-price ratio policy (2.12.0)

A compact, dimensionless dispatch heuristic for the commissioned House18 adapter.
It needs **no physical commissioning**: no heat-loss (W/K), frost, rebound or
evidence inputs. It is a user-tuned heuristic, not a measured physical
optimization, and never produces EUR/hour or savings numbers.

## Policy

The dispatcher compares delivered-heat prices, not absolute EUR/hour totals:

```
ratio = (electric_tariff / conservative_COP) / (gas_tariff / conservative_efficiency)
```

- **conservative electric COP** = `cop * (1 - cop_uncertainty)` (lowered COP
  raises the electric heat price, favouring gas).
- **conservative gas efficiency** = `min(1, efficiency * (1 + gas_efficiency_uncertainty))`
  (raised efficiency lowers the gas heat price, favouring gas).
- **electric resistance** is COP = 1 and is never treated as a heat pump.
- The ratio is **dimensionless** (EUR/kWh over EUR/kWh).

Electric is selected only when the binding (least favourable) eligible-zone ratio
is **strictly below** the allowed ratio for the counted zone count. Ties and
near-ties keep gas. Zero eligible demand is safe (gas).

## Counted zones

Zones are counted from **pre-source schedule/presence requests**, never from
current HVAC modes or post-dispatch decisions. A request is eligible when the
entity is mapped in `zone_groups`, not disabled, its finalized schedule decision
is an active `heat` request, and it is **not an away request** (a heat request
whose winning schedule requires presence that is not satisfied). Disabled, off,
cooling/auto and away requests are excluded.

The allowed ratio table is keyed by the number of eligible zones:

| Counted zones | Default allowed ratio |
| --- | --- |
| 1 zone | 1.5 |
| 2 zones | 1.25 |
| 3+ zones | 1.0 |

The table must stay **nonincreasing and positive**. The defaults encode a
user-tuned **economic premium tradeoff**, not a physical conservatism claim:
with one eligible zone electric may run at up to 1.5× the gas delivered-heat
price, falling to 1.25× for two zones and price parity (1.0×) once three or
more zones are eligible. The COP/efficiency uncertainty adjustments above are
physical (about measurement error); the ratio table itself is an economic
preference.

## Schema (validated persistent option `relative_heat_ratio`)

| Key | Meaning / validation |
| --- | --- |
| mode | off (default) or active |
| zone_groups | mapping of climate entity -> nonempty zone id string; entities must be `climate.*`; never the gas source |
| allowed_ratios | list of exactly 3 positive nonincreasing ratios for 1 / 2 / 3+ zones |
| cop_uncertainty | fractional COP uncertainty 0–0.75; default 0.25 |
| gas_efficiency_uncertainty | fractional delivered HHV efficiency uncertainty 0–0.5; default 0.10; efficiency capped at 1 |

The gas identity is fixed by the commissioned House18 adapter (the existing
`climate.thermostat_hc1`). `zone_groups` may only map House18 electric members;
extending into House16 or the gas source is rejected at runtime
(`relative_ratio_scope_invalid`). Every **eligible non-away active electric heat
request** inside the House18 scope must be mapped in `zone_groups`: an omitted
request would still be dispatched by the adapter while its economics were
silently ignored, so an unmapped eligible request fails safe to gas
(`relative_ratio_scope_invalid`).

## Precedence

When both `relative_heat_ratio.mode == "active"` and
`schedule_total_cost.mode == "active"` are configured, the relative heat-ratio
policy takes precedence for dispatch. The physical total-cost model remains
optional and observational; it is never required for the relative heuristic.

## Safety (unchanged)

The House18 adapter, House16 isolation, cold<5 gas guard, frost10, manual
override, dwell/confirmation and tariff/weather freshness gates are all
preserved. Disabling the relative model (`mode=off`) removes only its dispatch
precedence; the physical total-cost model (if still `active`) then takes
precedence. Restoring the pre-2.12 per-unit economic policy requires disabling
both models (`relative_heat_ratio.mode=off` and `schedule_total_cost.mode=off`);
the safety defaults then apply unchanged.

## Setup / edit / rollback

- **Options flow**: paste a validated JSON object into the `Relative heat-price
  ratio policy` field of the economics step (same place as the total-cost model).
  Enabling `active` requires `house18_economic_control` (the commissioned adapter).
- **Service** `heating_control.set_relative_heat_ratio`: validates and persists
  `mode`, `zone_groups`, `allowed_ratios`, `cop_uncertainty` and
  `gas_efficiency_uncertainty`. Only provided fields change; others are preserved.
  Nonincreasing/positive `allowed_ratios` and the adapter requirement are enforced.
- **Compact numeric card**: shows electric/gas delivered heat costs (EUR/kWh),
  current ratio vs allowed ratio, counted zones, the derived electricity-tariff
  threshold (`allowed * conservative_COP * gas_heat`), the controlling
  source/reason (prominently, including overrides), and the ratio diagnostics
  missing list. In relative mode it hides the physical EUR/h/savings blocks and
  the physical commissioning warning. The allowed-ratio table is **editable**
  with a Save button that calls `heating_control.set_relative_heat_ratio`
  (scoped by the card's `entry_id` from strategy config or the diagnostic
  attribute, never guessed) and surfaces service validation errors. It shows no
  EUR/hour or savings, and labels the result as a user-tuned heuristic.
- **Existing installations are unchanged** until `mode=active` is configured.
- **Rollback**: set `mode=off` in the same options flow or via the service. This
  removes the relative heuristic from dispatch; if the total-cost model is still
  `active` it resumes precedence. To fully restore the pre-2.12 per-unit economic
  policy, disable both models. Code rollback is the previous HACS tag plus the
  backed-up settings.

Local candidate only. Main owns publication/HACS update, live verification and
backup/rollback. Do not copy component files to production or deploy/publish.
