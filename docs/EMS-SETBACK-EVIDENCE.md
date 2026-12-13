# EMS HC1 setback: offline review, 2026-12-11

Scope: local tests and public source only. No live changes, publish, restart, or policy edits.

## Result

The existing first command is temperature-only because controller history already contains heat; retry sends mode then temperature. Successful HA service completion means dispatch, not EMS receipt or bus acceptance. At 10 seconds the controller checks observed HA mode/target and retries once; a second check confirms or reports failure. No evidence-backed command-behavior fix yet.

Public source reviewed: https://github.com/emsesp/EMS-ESP32/blob/v3.7.0/src/devices/thermostat.cpp (retrieved 2026-12-11).
- register_device_values_hc registers seltemp with set_temp.
- set_temperature, RC300/RC100 branch: generic seltemp chooses offset10 in manual, offset8 otherwise; CR120 manual uses22. Validation reads monitor type, unlike explicit manualtemp's set type.
- A valid offset enqueues write_command and returns true; it does not synchronously confirm thermostat acceptance.
- set_mode_n enqueues mode and immediately updates cached hc mode before validation. Thus retry mode can change the next seltemp's chosen offset even before bus feedback. This is a plausible mechanism, NOT proof it happened here.
- RC200/CW100/CR120/CR50 is a family description, not sufficient to choose exact product/model flag. Actual product ID/model flag and pre-command raw hc.mode are needed. Current manual mode is not historical evidence.

Tests in tests/test_ems_feedback_scenarios.py separately model accepted-first/late-feedback, mode-gated acceptance, and first-publication loss. All produce the same initial temperature-only, retry mode+temperature, then success trace. A fourth case confirms feedback arriving before verification causes no retry. Virtual verification steps are deterministic, not measured firmware timing or firmware emulation.

## Next natural setback: safe evidence collection by authorized live owner

Do not change target, mode, schedules, QoS, timeout, log configuration, firmware or subscriptions on the EMS device; do not generate test commands. Start a bounded passive capture before the scheduled transition, stop after both verification windows (e.g. five minutes spanning the event). Preserve UTC timestamps and clock offsets for HA, broker and bridge.

1. On an existing authorized read-only broker subscription/client, capture only ems-esp/thermostat/hc1/seltemp, ems-esp/thermostat/hc1/mode, ems-esp/thermostat_data and relevant existing EMS status counters. Include topic, exact payload, receive timestamp, retained flag and QoS. Do not subscribe to # or collect unrelated/private topics. Mark retained starting snapshots as snapshots, not fresh feedback. Credentials must remain in the existing client store, never artifacts/arguments.
2. Save existing HA service-call/state events for HC1, including context IDs, desired/observed target, mode and timestamps, plus integration warning times. Capture pre-transition raw hc mode, manualtemp, tempautotemp if exposed, seltemp and existing firmware/product identification.
3. If an already-enabled read-only EMS receive/Tx/bus trace exists, export that same interval: MQTT receive command, selected EMS destination/type/offset/value, Tx queue/send/result, validation read and response. Do not enable a logging mode or bus watch that writes configuration without separate authorization. Request redaction of unrelated device traffic.
4. Check whether first broker-delivered command appears at EMS receive; whether it selects manual/auto offset; whether write and validation complete before retry; and whether raw HC1 monitor seltemp changes before HA does. Compare retry offsets and pre/post cached/raw mode.

Interpretation: first EMS-accepted write plus delayed monitor/HA observation supports feedback latency; first command received but wrong-mode offset versus retry's corrected offset supports a mode/cache issue; missing EMS receive with broker delivery narrows bridge delivery (not proven by zero aggregate counters). Broker capture alone cannot prove device receive or bus acceptance. If no pre-existing EMS trace is available, this remains the explicit missing evidence; request a separately authorized narrowly scoped diagnostic session, not a speculative behavior change. Repeated post-retry success alone never identifies the cause.

Do not deploy the test-only change as a heating fix. No new unconditional mode write, longer timeout, warning suppression or live rollout is justified by this review.
