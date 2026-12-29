# Heating Control 2.13.1

Fixes for devices that drop out or stop answering. No change to the gas/electric
choice, schedules, targets, limits or options.

- **A returning device gets the command it missed.** If a device was unavailable
  while an option was changed and came back around another forced refresh, the
  command could be dropped as "nothing changed". A second boiler then kept its own
  setpoint (for example 21 °C instead of the floor) until the next schedule event.
- **Devices that do not answer no longer hold up the rest.** A device was given up
  to three calls of 30 seconds each. Two such devices made every update exceed its
  time limit: the update was repeated without end, the entities went unavailable
  and the healthy devices behind them got no commands. When several
  devices share an update, one newly silent device may now cost two timeouts, and
  a device that was silent before, or a second one, only one. What was skipped
  goes out with the normal resend (after 5 minutes), one device at a time.
- **A mode call that never answers does not block the temperature.** When a
  command is sent again, a mode that the device already shows is not repeated.
- **No lasting warning for a device that is switched off.** "Command was not
  observed", "timed out" and "failed" are hidden while the device is unavailable
  and its command is waiting. Its availability is still shown, and the command is
  sent when it returns.

Side effect: when two or more devices are silent at once, the skipped steps of one
of them (temperature, fan) arrive with the resend instead of directly.

## Test bench

`bench/` runs the real coordinator and controllers in simulated time with a
synthetic installation; `tests/test_bench.py` holds the difficult days (outages,
hanging devices, clock change, year change, price and temperature around a limit,
manual changes, restart). `bench.scenario.Rules` checks in every cycle that gas and
rooms do not keep heating together, that demand is served, and that commands stay
within the limits of the device.
