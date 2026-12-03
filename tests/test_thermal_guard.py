import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugins/thermal_guard/klippy/extras"))
import thermal_guard as tg


class DetectorTests(unittest.TestCase):
    def setUp(self):
        self.d = tg.Detector()
        self.time = 0

    def step(self, temp=260, target=260, power=.4, state="printing", filename="job"):
        sample = tg.Sample(self.time, target, temp, power)
        self.time += 1
        return self.d.update(sample, state, filename)

    def steady(self):
        for _ in range(10):
            self.assertEqual(self.step(), [])

    def test_abrupt_and_persistent_deficit(self):
        self.steady()
        self.assertEqual(self.step(240, power=1), ["abrupt_deviation"])
        for _ in range(7):
            self.assertEqual(self.step(240, power=1), [])
        self.assertEqual(self.step(240, power=1), ["poor_high_duty_response", "sustained_deficit"])
        self.assertEqual(self.step(240, power=1), [])

    def test_erratic(self):
        self.steady()
        for temp in (264, 260):
            self.step(temp)
        self.assertIn("erratic_readings", self.step(264))

    def test_heater_off_rise_and_residual_heat(self):
        for i in range(30):
            self.assertEqual(self.step(110 + i, 0, 0), [])
        for i in range(8):
            self.assertEqual(self.step(140 + i, 0, 0), [])
        self.assertEqual(self.step(148, 0, 0), ["heater_off_rise"])

    def test_warmup_high_duty(self):
        reasons = []
        for i in range(50):
            reasons += self.step(30 + i * 2, power=1)
        self.assertEqual(reasons, [])
        for _ in range(20):
            reasons += self.step(128, power=1)
        self.assertEqual(reasons, ["poor_high_duty_response"])

    def test_transitions_cancel_pause_file_and_gap(self):
        for kwargs in ({"target": 220}, {"state": "paused"}, {"state": "cancelled"},
                       {"filename": "next"}):
            self.steady()
            self.assertEqual(self.step(240, **kwargs), [])
            self.assertFalse(self.d.established)
        self.steady()
        self.time += 1
        self.assertEqual(self.step(240), [])
        self.time -= 15
        self.assertEqual(self.step(270), [])

    def test_normal_runout_standby_reheat_and_cancel(self):
        self.steady()
        reasons = []
        phases = (("paused", 260, [260] * 10), ("paused", 175, range(260, 174, -1)),
                  ("paused", 175, [175] * 60), ("paused", 260, range(175, 261)),
                  ("printing", 260, [260] * 20), ("cancelled", 0, range(260, 29, -2)))
        for state, target, temperatures in phases:
            for temp in temperatures:
                reasons += self.step(temp, target, 1 if temp < target else 0, state)
        self.assertEqual(reasons, [])

    def test_storage_bound(self):
        for _ in range(200):
            self.step()
        self.assertEqual(len(self.d.samples), tg.WINDOW)


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.heater = Mock(spec=["get_status"])
        self.stats = Mock(spec=["get_status"])
        self.stats.get_status.return_value = {"state": "printing", "filename": "part.gcode"}
        sd = Mock(spec=["get_status"])
        sd.get_status.return_value = {"file_position": 75}
        heaters = Mock(spec=["lookup_heater"])
        heaters.lookup_heater.return_value = self.heater
        self.objects = {"heaters": heaters, "print_stats": self.stats, "virtual_sdcard": sd}
        self.events = {}
        self.printer = Mock(spec=["lookup_object", "get_start_args", "get_reactor",
                                  "is_shutdown", "register_event_handler"])
        self.printer.get_start_args.return_value = {"config_file": str(self.root / "config/printer.cfg")}
        self.printer.register_event_handler.side_effect = self.events.__setitem__
        self.printer.lookup_object.side_effect = self.objects.get
        self.printer.is_shutdown.return_value = False
        self.config = Mock()
        self.config.getchoice.side_effect = lambda key, choices, default: choices[default]
        self.config.get_printer.return_value = self.printer
        self.guard = tg.load_config(self.config)
        self.events["klippy:ready"]()
        self.addCleanup(self.events["klippy:disconnect"])

    def poll(self, t, temp):
        self.heater.get_status.return_value = {"target": 260, "temperature": temp, "power": 1}
        return self.guard._poll(t)

    def test_read_only_observation_shutdown_and_restart(self):
        for i in range(8):
            self.assertEqual(self.poll(i, 260), i + 1)
        self.poll(8, 240)
        self.assertFalse(self.guard.get_status(8)["recovery_required"])
        self.printer.is_shutdown.return_value = True
        self.assertEqual(self.poll(9, 235), self.guard.reactor.NEVER)
        self.events["klippy:shutdown"]()
        self.events["klippy:disconnect"]()
        status = self.guard.get_status(10)
        self.assertEqual(status["state"], "shutdown")
        self.assertEqual(status["observations"], 1)
        path, = (self.root / "logs/thermal_guard").glob("event-*.json")
        record = json.loads(path.read_text())
        self.assertEqual((record["disposition"], record["file_position"]), ("observed", 75))
        self.assertEqual(len(record["samples"]), 9)
        restarted = tg.load_config(self.config)
        self.assertIsNone(restarted.last_event)
        self.assertEqual(restarted.get_status(0)["state"], "standby")

    def test_nonfinite_and_read_error(self):
        self.poll(0, 260)
        self.poll(1, float("nan"))
        self.assertFalse(self.guard.detector.samples)
        self.heater.get_status.side_effect = RuntimeError("missing status")
        with self.assertLogs(level="ERROR"):
            self.assertEqual(self.poll(2, 240), self.guard.reactor.NEVER)
        self.assertEqual(self.guard.state, "observation_error")

    def test_reject_protect(self):
        self.config.getchoice.side_effect = lambda key, choices, default: choices["protect"]
        with self.assertRaises(KeyError):
            tg.load_config(self.config)

    def test_unwritable_log_isolated_from_reactor(self):
        (self.root / "logs").write_text("occupied")
        with self.assertLogs(level="ERROR"):
            for i in range(8):
                self.poll(i, 260)
            self.poll(8, 240)
            self.guard.writer.close()
        status = self.guard.get_status(9)
        self.assertEqual((status["state"], status["observations"], status["log_errors"]),
                         ("monitoring", 1, 1))

    def test_log_rotation(self):
        writer = self.guard.writer
        for i in range(20):
            writer._write({"sequence": i})
        paths = list((self.root / "logs/thermal_guard").iterdir())
        self.assertEqual(len(paths), 16)
        self.assertEqual({json.loads(p.read_text())["sequence"] for p in paths}, set(range(4, 20)))


class InstallerTests(unittest.TestCase):
    def test_deferred_install_repair_and_uninstall(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            config = root / "config"
            extras = root / "klipper/klippy/extras"
            extras.mkdir(parents=True)
            config.mkdir()
            stub = root / "systemctl"
            stub.write_text('#!/bin/sh\ntouch "$SERVICE_PROBE"\nexit 1\n')
            stub.chmod(0o755)
            probe = root / "service-probe"
            origin = subprocess.run(["git", "-C", str(ROOT), "remote", "get-url", "origin"],
                                    capture_output=True, text=True)
            env = dict(os.environ, KLIPPER_DIR=str(root / "klipper"), PRINTER_CONFIG_DIR=str(config),
                       FORMATIVE_PLUGINS_REPO_DIR=str(ROOT), FORMATIVE_PLUGINS_SKIP_UPDATE="1",
                       FORMATIVE_PLUGINS_REPO_URL=origin.stdout.strip(), SERVICE_PROBE=str(probe),
                       PATH=str(root) + os.pathsep + os.environ["PATH"])
            def run(*action, ok=True):
                result = subprocess.run([str(ROOT / "install-plugins.sh"), "--no-restart",
                                         *action, "thermal_guard"], env=env, capture_output=True)
                self.assertEqual(result.returncode == 0, ok, result.stderr)
            module = extras / "thermal_guard.py"
            cfg = config / "custom_plugins/thermal-guard.cfg"
            run()
            self.assertTrue(module.is_symlink() and cfg.is_symlink())
            module.unlink()
            run("--repair")
            self.assertTrue(module.is_symlink())
            run("--uninstall")
            self.assertFalse(os.path.lexists(module) or os.path.lexists(cfg))
            module.write_text("local replacement")
            run("--repair", ok=False)
            run("--uninstall")
            self.assertEqual(module.read_text(), "local replacement")
            self.assertFalse(probe.exists())


if __name__ == "__main__":
    unittest.main()
