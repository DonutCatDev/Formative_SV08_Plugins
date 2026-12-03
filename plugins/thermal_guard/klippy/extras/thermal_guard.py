"""Observe extruder temperature on the Klipper reactor. Never issue G-code."""
import collections
import json
import logging
import math
import os
import queue
import threading
import time

Sample = collections.namedtuple("Sample", "time target temperature power")
PERIOD = 1.
WINDOW = 16


class Detector:
    """Experimental screens evaluated only across contiguous comparable samples."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.samples = collections.deque(maxlen=WINDOW)
        self.context = None
        self.since = None
        self.near_since = None
        self.established = False
        self.active = set()

    def update(self, sample, state, filename):
        context = (sample.target, state, filename)
        if (context != self.context or not self.samples
                or not 0 < sample.time - self.samples[-1].time < 2):
            self.reset()
            self.context = context
            self.since = sample.time
        previous = self.samples[-1] if self.samples else None
        self.samples.append(sample)
        reasons = set()
        t = sample.time
        if sample.target > 0 and abs(sample.target - sample.temperature) <= 3:
            if self.near_since is None:
                self.near_since = t
            if t - self.near_since >= 5:
                self.established = True
        else:
            self.near_since = None

        # Use elapsed time, not a presumed sample count, for trend windows.
        window = list(self.samples)
        for i in range(len(window) - 1, -1, -1):
            if t - window[i].time >= 8:
                window = window[i:]
                break
        long_enough = t - window[0].time >= 8
        if sample.target == 0:
            if (long_enough and window[0].time - self.since >= 30
                    and sample.temperature - window[0].temperature >= 5
                    and all(s.power == 0 for s in window)):
                reasons.add("heater_off_rise")
        else:
            if self.established and previous is not None:
                if (abs(sample.temperature - previous.temperature) >= 5
                        and abs(sample.temperature - sample.target) >= 5):
                    reasons.add("abrupt_deviation")
                signs = []
                for a, b in zip(window, window[1:]):
                    delta = b.temperature - a.temperature
                    if abs(delta) >= 3:
                        signs.append(delta > 0)
                if sum(a != b for a, b in zip(signs, signs[1:])) >= 2:
                    reasons.add("erratic_readings")
            if long_enough and all(s.target - s.temperature >= 8 for s in window):
                if self.established:
                    reasons.add("sustained_deficit")
                if (self.established or window[0].time - self.since >= 30):
                    if (all(s.power >= .95 for s in window)
                            and sample.temperature - window[0].temperature < 1):
                        reasons.add("poor_high_duty_response")
        new = sorted(reasons - self.active)
        self.active = reasons
        return new


class IncidentWriter:
    """Write up to sixteen atomic JSON records off the reactor thread."""

    def __init__(self, directory):
        self.directory = directory
        self.pending = queue.Queue(maxsize=9)  # Reserve one slot for the stop marker.
        self.closed = False
        self.slot = None
        self.errors = self.dropped = 0
        self.thread = threading.Thread(target=self._run, name="thermal_guard", daemon=True)
        self.thread.start()

    def submit(self, record):
        if self.closed or self.pending.qsize() >= 8:
            self.dropped += 1
            return
        self.pending.put_nowait(record)

    def close(self):
        if not self.closed:
            self.closed = True
            self.pending.put_nowait(None)
        self.thread.join(timeout=1.)

    def _run(self):
        while True:
            record = self.pending.get()
            if record is None:
                return
            try:
                self._write(record)
            except (OSError, ValueError):
                self.errors += 1
                if self.errors == 1:
                    logging.exception("thermal_guard: unable to save observation")

    def _write(self, record):
        os.makedirs(self.directory, mode=0o700, exist_ok=True)
        paths = [os.path.join(self.directory, "event-%02d.json" % i)
                 for i in range(16)]
        if self.slot is None:
            self.slot = next((i for i, p in enumerate(paths) if not os.path.exists(p)), None)
            if self.slot is None:
                self.slot = min(range(len(paths)), key=lambda i: os.stat(paths[i]).st_mtime_ns)
        # One private directory and one fixed staging filename bound crash debris.
        tmp = os.path.join(self.directory, "event.tmp")
        try:
            os.unlink(tmp)  # Discard a partial staging file left on a previous boot.
        except FileNotFoundError:
            pass
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
            json.dump(record, output, allow_nan=False)
            output.write("\n")
        os.replace(tmp, paths[self.slot])
        self.slot = (self.slot + 1) % len(paths)


class ThermalGuard:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.mode = config.getchoice("mode", {"observe": "observe"}, "observe")
        self.name = config.getchoice("heater", {"extruder": "extruder"}, "extruder")
        cfg = self.printer.get_start_args()["config_file"]
        self.directory = os.path.abspath(os.path.join(os.path.dirname(cfg),
                                                      "..", "logs", "thermal_guard"))
        self.state = "standby"
        self.last_event = None
        self.count = 0
        self.last_reason_time = {}
        self.detector = Detector()
        self.writer = None
        self.timer = self.reactor.register_timer(self._poll)
        for event, handler in (("ready", self._ready), ("shutdown", self._shutdown),
                               ("disconnect", self._disconnect)):
            self.printer.register_event_handler("klippy:" + event, handler)

    def _ready(self):
        self.heater = self.printer.lookup_object("heaters").lookup_heater(self.name)
        self.stats = self.printer.lookup_object("print_stats", None)
        self.sd = self.printer.lookup_object("virtual_sdcard", None)
        try:
            self.writer = IncidentWriter(self.directory)
        except RuntimeError:
            logging.exception("thermal_guard: observation will run without disk logging")
        self.state = "monitoring"
        self.reactor.update_timer(self.timer, self.reactor.NOW)

    def _shutdown(self):
        self.state = "shutdown"
        self.detector.reset()
        self.reactor.update_timer(self.timer, self.reactor.NEVER)

    def _disconnect(self):
        self._shutdown()
        if self.writer is not None:
            self.writer.close()

    def _poll(self, eventtime):
        if self.state != "monitoring" or self.printer.is_shutdown():
            return self.reactor.NEVER
        try:
            heater = self.heater.get_status(eventtime)
            sample = Sample(eventtime, heater["target"], heater["temperature"], heater["power"])
            if not all(math.isfinite(value) for value in sample):
                self.detector.reset()
                return eventtime + PERIOD
            stats = self.stats.get_status(eventtime) if self.stats is not None else {}
            state = stats.get("state", "unknown")
            filename = (stats.get("filename") or "")[:512]
            reasons = self.detector.update(sample, state, filename)
            reasons = [r for r in reasons if eventtime - self.last_reason_time.get(r, -1e30) >= 60]
            if reasons:
                self.last_reason_time.update((r, eventtime) for r in reasons)
                sd = self.sd.get_status(eventtime) if self.sd is not None else {}
                event = {"heater": self.name, "reasons": reasons, "time_unix": time.time(),
                         "monotonic_s": eventtime, "target": sample.target,
                         "temperature": sample.temperature, "power": sample.power,
                         "print_state": state, "filename": filename,
                         "file_position": sd.get("file_position"), "disposition": "observed",
                         "recovery_required": False}
                self.last_event = event
                self.count += 1
                if self.writer is not None:
                    self.writer.submit(dict(event, samples=[s._asdict() for s in self.detector.samples]))
        except Exception:
            # An optional observer must not take down the printer's reactor.
            logging.exception("thermal_guard: observation stopped")
            self.state = "observation_error"
            self.detector.reset()
            return self.reactor.NEVER
        return eventtime + PERIOD

    def get_status(self, eventtime):
        return {"mode": self.mode, "state": self.state, "heater": self.name,
                "last_event": self.last_event, "observations": self.count,
                "recovery_required": False, "log_worker_started": self.writer is not None,
                "log_errors": self.writer.errors if self.writer else 0,
                "log_dropped": self.writer.dropped if self.writer else 0}


def load_config(config):
    return ThermalGuard(config)
