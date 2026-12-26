# Heating Control 2.13.0

Heating devices outside the economic profile can follow its gas/electric decision,
and lost commands are no longer abandoned. Existing installations keep their
behaviour until the new option is switched on, apart from the fixes below.

## New: devices that follow the source decision

A heating-only thermostat outside the economic profile (for example a second
boiler) can follow the final gas/electric decision. Off by default.

| Final decision | Target of the follower |
|---|---|
| `gas`, for any reason | its own schedule |
| `electric` | min(schedule for this time and presence, floor) |
| `legacy` (cooling, gas thermostat unavailable, ...) | its own schedule |
| master off, or automatic control of the device off | nothing is sent; the last setpoint stays |
| economic control off, or the option off | its own schedule, normal controller |

- It reads the finished decision and never influences it.
- It never raises a scheduled target, never goes below 10 °C because of the
  floor, and never sends `off` because of the decision.
- A source change is an event: it ends a manual change, like a schedule,
  presence or outdoor-band change. It sends one `set_temperature`, and nothing if
  the thermostat already shows the target.
- Restoring the schedule is immediate. Reducing again waits for the configured
  dwell (default 30 minutes). This matters when the gas thermostat is briefly
  unavailable: that resets the profile's own dwell.
- Followers have their own command lane in the background. A slow, refused or
  hanging follower cannot delay the profile, and the reverse.
- Diagnostics: `source_selection.followers.<entity>` with `following`,
  `current_source`, `scheduled_target`, `applied_target`, `observed_target`,
  `floor`, `available` and `reason`. The generated dashboard shows the same.

| Option | Default | Allowed |
|---|---|---|
| `follow_source_enabled` | false | true / false |
| `follow_source_devices` | empty | managed devices outside the profile |
| `follow_source_floor` | 17.0 °C | 10 to 25 in steps of 0.5 |

No migration: config version stays 2.4 and missing options mean off.

Do not add such a device to the profile members (an `auto` schedule would read as
cooling and stop the economics), and do not enter its floor as an off temperature
(that form stores one value for all devices).

## Fixes from the 2.12.2 review

1. Lost commands are no longer abandoned. A refused, timed-out, unseen or
   missed (device unavailable) command is sent again with the current decision:
   as soon as the device returns (nothing is sent if it already shows the target), otherwise every 5 minutes for an hour and then
   every 30 minutes. One device per cycle, gas first. It stops once the device
   shows the command or was changed by hand. Timeouts are listed as an issue.
2. A cycle timeout no longer loses a source switch or a forced update, and the
   timeout status clears after the next good cycle.
3. The options flow no longer undoes the master, device and schedule switches
   used while it was open, unless the flow itself changed them.
4. Devices outside the profile are checked every 10 seconds for up to 120 seconds
   before a retry. Profile members keep their single check after 10 seconds.
5. If a room never confirms, or gas refuses its frost target, gas and rooms heat together for at most 30 minutes.
   Then gas takes over for 2 hours before electric is tried again
   (`electric_unconfirmed_gas_fallback`). Only undelivered commands count: manual
   changes of rooms or gas never trigger this. If the refused frost target still
   lands during those 2 hours, the gas comfort target is sent once more.
6. Smaller: `"off"` quoted in services.yaml; edit-schedule errors are shown; a
   schedule without away temperature can be edited; deleting all schedules
   sticks; outdoor values outside -50 to 60 °C and NaN count as a sensor fault;
   the ratio card keeps values being typed.
7. The recorder skips the bulky diagnostics attributes. Live values are unchanged,
   but their history is no longer in the database.

Not changed: the 7 second settle time when the mode already matches. Home
Assistant may show an old mode, and it is not known whether every device accepts
two commands back to back, so skipping it is not provably safe.

With healthy devices, profile commands and diagnostics are identical to 2.12.2.

## Turning it on (after the HACS update and one restart)

Settings → Devices & services → Heating Control → Configure. Leave every value as
shown, except on the page "Energy prices and source selection":

| Field | Value |
|---|---|
| Let selected heating devices follow the source decision | on |
| Heating devices that follow | `climate.house16_thermostat` |
| Lowest target while electric is chosen (°C) | **16** (the form shows 17; change it) |

Pages: `init` → `select_devices` → `economic_prices` → `gas_conversion` →
`device_economics` (one per device) → `configure_device_off_temps` →
`manage_schedules`. On the off-temperature page keep only
`climate.thermostat_hc1` at 10; do not add the second boiler. Finish with `Done`.
API clients submit each page's default and suggested values and add on
`economic_prices`:

```json
{"follow_source_enabled": true,
 "follow_source_devices": ["climate.house16_thermostat"],
 "follow_source_floor": 16.0}
```

## Before/after check

Save the entry's `data` and `options` (a read-only copy of
`.storage/core.config_entries`) before and after, then:

```bash
sel='.data.entries[] | select(.domain=="heating_control") | {data, options}'
diff <(jq -S "$sel" before.json) <(jq -S "$sel" after.json)
```

Expected: only the three `follow_source_*` keys. Any other line: stop and undo.
With a floor of 16 the expected House 16 targets while electric are 16 at home,
day and night, and unchanged 16/15 when away.

Then compare the setpoints of all climate entities. Only the follower may differ,
and only while the decision is electric.

## Rollback

1. Quick: same options flow, first field off. The reload restores the schedule.
2. Full: do step 1, install v2.12.2 through HACS and restart once. 2.12.2 ignores
   the new keys. Its options flow keeps them, so they are harmless.

## Known limits

- If somebody returns a slow thermostat to exactly the setpoint it had before a
  command, before that command was seen, this looks like a lost command and it is
  sent again. Any other manual value stands until the next event or restart.
- After gas refused its frost target, setting gas to that same value by hand within
  the 2 hour gas period is corrected once.
- A frost target below the minimum of the gas thermostat is never sent. It is listed
  as an issue, and gas and rooms then heat together without a time limit.
- A manual room change while gas refuses its frost target also ends the time limit.
