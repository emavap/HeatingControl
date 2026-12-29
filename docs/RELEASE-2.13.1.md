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
  and the healthy devices behind them got no commands. Now the first timeout ends
  the attempt for that device; the normal resend (5 minutes) continues.
- **No lasting warning for a device that is switched off.** "Command was not
  observed", "timed out" and "failed" are hidden while the device is unavailable
  and its command is waiting. Its availability is still shown, and the command is
  sent when it returns.

Side effect: a device whose mode call times out gets its temperature with the next
resend instead of directly after.

## Test bench

`bench/` runs the real coordinator and controllers in simulated time with a
synthetic installation; `tests/test_bench.py` holds the difficult days (outages,
hanging devices, clock change, year change, price and temperature around a limit,
manual changes, restart). `bench.scenario.Rules` checks in every cycle that gas and
rooms do not keep heating together, that demand is served, and that commands stay
within the limits of the device.
