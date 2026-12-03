# Thermal Guard

Thermal Guard samples the extruder's temperature, requested target, commanded duty, and print state once per second. In `observe` mode, a candidate produces a status record and a local incident file. Printing, heating, parking, pause, resume, and native heater verification continue under their existing owners. The plugin registers no G-code commands. Its thresholds are experimental.

## Observation rules

A change in target, filename, or print state starts a new window. A gap of two seconds or more or a non-increasing clock also starts a new window. Monitoring covers idle, warm-up, printing, paused, and cooldown periods. An established target requires five contiguous seconds within 3 °C.

| Reason | Evidence in a continuous window |
|---|---|
| `abrupt_deviation` | After establishment, two consecutive samples differ by at least 5 °C and the second is at least 5 °C from target. |
| `sustained_deficit` | After establishment, every sampled temperature over at least eight seconds is at least 8 °C below target. |
| `poor_high_duty_response` | Over at least eight seconds the deficit stays at least 8 °C, duty stays at least 95%, and net temperature gain is under 1 °C. During initial warm-up the window must start at least 30 seconds after the target change. |
| `erratic_readings` | After establishment, steps of at least 3 °C reverse direction at least twice in the recent window, which extends back to the first sample at least eight seconds old when available. |
| `heater_off_rise` | At zero target and zero commanded duty, the reading rises at least 5 °C over an eight-second window beginning at least 30 seconds after entering the current context. |

Each reason is recorded at onset, at most once per minute. Several reasons can describe one incident. Duty describes the heater command. It cannot verify electrical delivery. Klipper exposes smoothed temperature through heater status and uses the latest sensor temperature in its Stats log. Timing from a Stats replay is specific to that source. [Upstream heater implementation](https://github.com/Klipper3d/klipper/blob/ac2a7f8b0e1ba61afe51e7e25583772d6e65e1fa/klippy/extras/heaters.py)

## Status and retention

Query `thermal_guard` through Klipper's object status API. It reports mode, heater, monitoring state, observation count, latest event and log health. Each event includes its reasons, wall-clock and monotonic timestamps, readings, print state, filename, and available virtual-SD byte position. Disposition is `observed` and `recovery_required` is false. An unexpected status-read error stops this observer and sets `state` to `observation_error`. Native shutdown stops sampling. Restart begins a new in-memory history.

The observer keeps 16 samples in memory. A background worker writes up to 16 rotating JSON files in `../logs/thermal_guard/` relative to the main printer configuration directory. At most eight records wait for disk I/O. `log_worker_started`, `log_dropped`, and `log_errors` distinguish missing or incomplete disk evidence from an uneventful run. An interrupted process may leave a staging file or lose queued observations.

## Pilot acceptance

The shared configuration must include `custom_plugins/*.cfg`. The installer supplies the `[thermal_guard]` section. The supported heater is `extruder` and the only accepted mode is `observe`.

For an approved pilot maintenance window, install with `./install-plugins.sh --no-restart thermal_guard`, then perform the agreed restart when idle. Verify Ready and `thermal_guard.state == "monitoring"`. Check log health and reactor load during a representative complete print, ordinary pause, supervised runout and recovery, and cooldown. Review any observations against Klipper and SD history. Local replay cannot establish pilot timing or printer overhead.

Repair uses `./install-plugins.sh --no-restart --repair thermal_guard`. Rollback uses `./install-plugins.sh --no-restart --uninstall thermal_guard` followed by an idle restart. Verify Ready and the absence of the status object. Historical incident files stay in printer data for review.
