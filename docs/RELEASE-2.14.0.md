# Heating Control 2.14.0

The choice between gas and electric works exactly as in 2.13.1, also after a restart, and
schedules, targets, limits, prices and options keep their meaning. This release repairs what happened around restarts and silent inputs.

## Repairs

- **A restart no longer looks like everybody left.** While Home Assistant was still
  loading the phones, "not loaded" counted as "away". The last known presence is now
  stored and used until the phones report. Without a stored answer, or with one older
  than 2 hours, the heating assumes that somebody is home until the first report.
- **A damaged or slow stored file never stops the heating.** After 5 seconds it is skipped, with a
  line in the log.
- **A restart keeps the outdoor band.** Leaving "very cold" needs 1 degree extra, but
  a restart forgot the band and could switch from gas to electric at once. The last
  band is now stored and used again, unless it is older than the outdoor age limit.
- **Silent heaters no longer stop the updates.** With several heaters not answering,
  every update ran into its 120 second limit: it failed, repeated without end, and the
  healthy heaters behind them got nothing. An update now starts no heater that it
  cannot finish; the others follow a minute later, heaters that answered first.
- **An event is not lost** when a switch or option was used in the same minute.
- **Schedules use the time zone of Home Assistant**, not that of the operating system.

## New

- **Missing or old inputs are shown.** The diagnostics sensor has `input_issues`: plain
  texts when the outdoor temperature, a phone or a price has no value or is too old.
  `watchdog_status` keeps its meaning: whether the commands got through.
- **New dashboard** with four pages: Now, Schedules, Prices, Settings. The old page kept
  the status of the last restart as fixed text; now everything that changes is live.
  Switches ask before they change the heating. All controls are still there.

## Good to know

- The presence sensor is "unknown" while the heating only assumes that somebody is home.
- Phones that fall silent while Home Assistant runs count as away, as before.
- Without an outdoor value the last weather stays in use, as before. The page now shows
  since when, and gives a clear warning after 4 hours.
- A change of heat source because of the price also ends a manual change, as before.
- The dashboard is written again at every start, so changes made by hand in its editor
  are lost, as before.
- Going back to 2.13.1 needs no change of options: settings and the running source are
  stored where 2.13.1 reads them, and changes made there are taken over again. Only a
  different choice of devices is not known to 2.13.1.

## Devices of the gas/electric choice are options now

Up to 2.13.1 the gas thermostat and the electric heaters of that choice were written
into the code. They are now in the options ("Gas thermostat of that choice", "Electric
heaters of that choice"). An existing installation is filled in by itself from the heat
types and price rule that were already entered; nothing has to be done. The old option
names are kept up to date, so 2.13.1 can be installed again. The attribute
`source_selection.house18` is now called `source_selection.source`, with a new
`reason_text` in plain words.

The price rule card and the outlook use ct/kWh, give the reason in words, and say why
when there is nothing to compare.
