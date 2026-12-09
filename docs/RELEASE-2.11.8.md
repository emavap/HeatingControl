# Heating Control 2.11.8

- Add opt-in House18 economic schedule arbitration: gas uses existing very-cold schedules; electric uses actual-weather schedules. Partial electric coverage is never declared complete.
- Preserve independent House16 decisions, presence/away rules, disabled devices, cooling, bathroom schedule exceptions and thermostat frost protection.
- Reevaluate tariffs with conservative cost scopes/uncertainty, gas-near-tie preference, persistent dwell and savings confirmation.
- Missing/stale/unknown economic inputs immediately prefer available gas; preserve actual room comfort if gas is unavailable or disabled.
- Use one serialized writer, HVAC/setpoint handover acknowledgement, bounded explicit manual intent and changed-target-only dispatch. HVAC heat is not proof of burner firing.
- Add the supported House18 activation toggle to the economics options form; preserve unknown options and existing operational settings.
- Publish selected source/reason, actual versus virtual temperature band, effective frost targets and pending acknowledgement diagnostics.

Validation: 442 unit tests and 10 isolated real Home Assistant staging tests. Price reversals, stale-input recovery, night/away, disabled/manual/cooling and independent-house isolation are simulated tests, not claims of live hardware fault injection. Existing settings remain unchanged unless the profile is explicitly enabled. See HOUSE18-ECONOMIC-ACTIVATION.md for activation and rollback.
