"""Tester for Vifte med simulert maskinvare (ingen ekte vifter berøres).

Kjør fra prosjektmappen:  python3 -m unittest discover -s tests -v
"""
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from vifte import hw  # noqa: E402
from vifte.config import FanControlConfig, new_curve  # noqa: E402
from vifte.daemon import Daemon  # noqa: E402
from vifte.engine import Engine, Hysteresis  # noqa: E402
from vifte.mcp import Server  # noqa: E402
from vifte.mcpapi import McpError  # noqa: E402

CPU = "/amdcpu/0/temperature/2"
GPU = "NVApiWrapper/0-AD103-A/sensor/0"
CASE = "/lpc/nct6798d/temperature/1"
FAN0 = "/lpc/nct6798d/control/0"
FAN1 = "/lpc/nct6798d/control/1"


class FakeBackend:
    def __init__(self):
        self.value = 0.0
        self.writes = []
        self.taken = False

    def read(self):
        return self.value

    def is_manual(self):
        return True

    def take(self):
        self.taken = True

    def write(self, p):
        self.value = p
        self.writes.append(p)

    def release(self):
        self.taken = False


class FakeHardware:
    def __init__(self):
        self.temps = {CPU: 45.0, GPU: 40.0, CASE: 30.0}
        self.rpm = {"/lpc/nct6798d/fan/0": 800.0, "/lpc/nct6798d/fan/1": 900.0}
        self.backends = {FAN0: FakeBackend(), FAN1: FakeBackend()}

    def build(self):
        sensors = [hw.Sensor(i, n, hw.TEMP, h, (lambda i=i: self.temps[i]))
                   for i, n, h in ((CPU, "Core (Tctl/Tdie)", "AMD CPU"), (GPU, "GPU", "NVIDIA"),
                                   (CASE, "SYSTIN", "Motherboard"))]
        sensors += [hw.Sensor(i, f"Fan #{k + 1}", hw.FAN, "Motherboard", (lambda i=i: self.rpm[i]))
                    for k, i in enumerate(self.rpm)]
        controls = [hw.Control(i, f"Fan #{k + 1}", "Motherboard", b)
                    for k, (i, b) in enumerate(self.backends.items())]
        return sensors, controls


def make_engine(fake=None):
    fake = fake or FakeHardware()
    return Engine(dry_run=True, hardware=fake.build()), fake


# ====================================================================== konfigurasjon

class ConfigTests(unittest.TestCase):
    NEW = {"__VERSION__": "277",
           "FanControl": {"Controls": [{"Identifier": FAN0, "Enable": True, "SelectedFanCurve": {"Name": "CPU"},
                                        "UnknownFutureField": [1, 2, 3]}],
                          "CustomSensors": [], "FanSensors": [], "TemperatureSensors": [],
                          "FanCurves": [{"Name": "CPU", "CommandMode": 0, "Points": ["40,30", "80,100"],
                                         "SelectedTempSource": {"Identifier": CPU},
                                         "HysteresisConfig": {"HysteresisValueUp": 2, "HysteresisValueDown": 2,
                                                              "ResponseTimeUp": 1, "ResponseTimeDown": 1,
                                                              "IgnoreHysteresisAtLimits": True}}]},
           "MainWindow": {"TrayIcons": [], "SomethingNew": True}}

    def test_round_trip_keeps_unknown_fields(self):
        cfg = FanControlConfig.loads(json.dumps(self.NEW))
        self.assertEqual(json.loads(cfg.dumps()), self.NEW)

    def test_whole_numbers_written_as_integers(self):
        cfg = FanControlConfig(json.loads(json.dumps(self.NEW)))
        cfg.curve("CPU")["MaximumTemperature"] = 120.0
        cfg.curve("CPU")["Fraction"] = 2.5
        text = cfg.dumps()
        self.assertIn('"MaximumTemperature": 120,', text)
        self.assertIn('"Fraction": 2.5', text)

    def test_old_format_embedded_curves_are_refreshed(self):
        old = {"Main": {"Controls": [{"Identifier": FAN0, "SelectedFanCurve": {"Name": "A", "Percent": 10}}],
                        "FanCurves": [{"Name": "A", "Percent": 10}]}}
        cfg = FanControlConfig(old)
        cfg.curve("A")["Percent"] = 55
        out = json.loads(cfg.dumps())
        self.assertEqual(out["Main"]["Controls"][0]["SelectedFanCurve"]["Percent"], 55)

    def test_rename_curve_updates_references(self):
        cfg = FanControlConfig(json.loads(json.dumps(self.NEW)))
        cfg.rename_curve("CPU", "Prosessor")
        self.assertEqual(cfg.controls[0]["SelectedFanCurve"]["Name"], "Prosessor")
        self.assertIsNotNone(cfg.curve("Prosessor"))


class CalibrationFormatTests(unittest.TestCase):
    WINDOWS = [[10, 0, False], [20, 340, False], [50, 775, False], [100, 1337, False]]

    def test_reads_windows_and_old_vifte_format(self):
        from vifte.config import calibration_points
        self.assertEqual(calibration_points(self.WINDOWS)[1], (20.0, 340.0))
        self.assertEqual(calibration_points([[20, 340], "bad", None, [5]]), [(20.0, 340.0)])
        self.assertEqual(calibration_points(None), [])

    def test_rpm_mode_with_windows_calibration(self):
        self.assertAlmostEqual(Engine.rpm_to_percent(self.WINDOWS, 775), 50)

    def test_written_like_fancontrol_on_windows(self):
        from vifte.config import calibration_entry
        self.assertEqual(calibration_entry({50: 775, 20: 340}), [[20, 340, False], [50, 775, False]])

    def test_focus_is_not_grabbed_in_a_loop(self):
        """GLib.idle_add(entry.grab_focus) gjentas så lenge grab_focus returnerer True, og markerer
        teksten på nytt hele tiden – da kan man bare skrive én bokstav."""
        import re
        gui = os.path.join(os.path.dirname(__file__), "..", "vifte", "gui")
        for name in os.listdir(gui):
            if name.endswith(".py"):
                with open(os.path.join(gui, name), encoding="utf-8") as f:
                    self.assertIsNone(re.search(r"idle_add\(\s*[\w.]+\.grab_focus\s*\)", f.read()), name)


# ====================================================================== motor

class EngineTests(unittest.TestCase):
    def setUp(self):
        self.e, self.fake = make_engine()
        cfg = FanControlConfig()
        cfg.ensure_hardware([{"id": s.id, "name": s.name, "kind": s.kind} for s in self.e.sensors],
                            [{"id": c.id, "name": c.name} for c in self.e.controls])
        g = new_curve("graph", "CPU", cfg, CPU)
        g["Points"] = ["40,30", "60,60", "80,100"]
        cfg.curves.append(g)
        cfg.control(FAN0).update(Enable=True, SelectedFanCurve={"Name": "CPU"},
                                 SelectedCommandStepUp=100, SelectedCommandStepDown=100)
        self.e.cfg = cfg

    def test_graph_curve_interpolates(self):
        self.fake.temps[CPU] = 50
        self.e.tick()
        self.assertAlmostEqual(self.e.control_state[FAN0]["out"], 45.0)
        self.assertAlmostEqual(self.fake.backends[FAN0].value, 45.0)

    def test_disabled_control_is_not_touched(self):
        self.e.tick()
        self.assertEqual(self.fake.backends[FAN1].writes, [])

    def test_shape_stop_start_and_steps(self):
        c = {"SelectedStop": 20, "SelectedStart": 35, "SelectedCommandStepUp": 8,
             "SelectedCommandStepDown": 8, "MinimumPercent": 0}
        seq, last = [], 0
        for tgt in (0, 25, 25, 25, 60, 60, 10, 10, 10, 10, 10):
            last = Engine.shape(c, tgt, last)
            seq.append(last)
        self.assertEqual(seq, [0, 35, 27, 25, 33, 41, 33, 25, 0, 0, 0])

    def test_minimum_wins_over_stop(self):
        c = {"SelectedStop": 30, "MinimumPercent": 25}
        self.assertEqual(Engine.shape(c, 10, None), 25)

    def test_hysteresis_waits_for_response_time(self):
        h = Hysteresis()
        out = [h.filter(t, 2, 2, 2, 2, False, 20, 100, now)
               for now, t in enumerate((40, 41, 43, 43, 43, 39, 38, 37))]
        self.assertEqual(out, [40, 40, 40, 40, 43, 43, 43, 37])

    def test_failsafe_forces_100_and_releases_with_hysteresis(self):
        self.e.failsafe_enabled = True
        self.e.failsafe_temp = 90
        self.fake.temps[CPU] = 50
        self.e.tick()
        self.assertLess(self.fake.backends[FAN0].value, 100)
        self.fake.temps[GPU] = 91
        self.e.tick()
        self.assertTrue(self.e.failsafe_active)
        self.assertEqual(self.fake.backends[FAN0].value, 100)
        self.assertEqual(self.fake.backends[FAN1].writes, [], "disabled controls stay with the BIOS")
        self.fake.temps[GPU] = 86            # under 90, men over 90-7: fortsatt nødmodus
        self.e.tick()
        self.assertTrue(self.e.failsafe_active)
        self.fake.temps[GPU] = 80
        self.e.tick()
        self.assertFalse(self.e.failsafe_active)
        self.assertLess(self.fake.backends[FAN0].value, 100)

    def test_auto_curve(self):
        c = new_curve("auto", "A", self.e.cfg, CPU)
        c.update(IdleTemperature=40, LoadTemperature=70, MinFanSpeed=30, MaxFanSpeed=100, Step=2,
                 Deadband=2, SelectedResponseTime=1)
        from vifte.engine import CurveState
        st = CurveState()
        self.assertEqual(self.e._auto(c, st, 30, 0), 30)          # under tomgang
        self.assertAlmostEqual(self.e._auto(c, st, 55, 1), 65)    # lineært under lastsonen
        st = CurveState()
        self.e._auto(c, st, 69, 0)                               # inn i lastsonen
        self.assertGreaterEqual(self.e._auto(c, st, 80, 1), 100)  # plutselig varme: aldri under vernet

    def test_failsafe_ignores_non_core_sensors(self):
        self.e.failsafe_enabled = True
        self.e.failsafe_temp = 90
        self.fake.temps[CASE] = 99
        self.e.tick()
        self.assertFalse(self.e.failsafe_active)


class SensorLostTests(unittest.TestCase):
    """Sikring ved sensortap: viftene går på valgt hastighet når kurvens sensor forsvinner."""

    def setUp(self):
        EngineTests.setUp(self)
        self.e.sensor_lost_speed = 80
        self.clock = [100.0]
        patcher = mock.patch("vifte.engine.time.monotonic", lambda: self.clock[0])
        patcher.start()
        self.addCleanup(patcher.stop)

    def tick(self, seconds=1):
        self.clock[0] += seconds
        self.e.tick()
        return self.fake.backends[FAN0].value

    def test_lost_sensor_runs_fans_at_chosen_speed_and_recovers(self):
        self.fake.temps[CPU] = 50
        self.assertAlmostEqual(self.tick(), 45)
        del self.fake.temps[CPU]                       # sensoren slutter å svare
        self.assertAlmostEqual(self.tick(), 45, msg="kort utfall: hold siste verdi")
        self.assertAlmostEqual(self.tick(5), 80)
        self.assertEqual(self.e.control_state[FAN0]["lost"], [CPU])
        self.assertEqual(self.e.snapshot()["sensor_lost"]["controls"], {FAN0: [CPU]})
        self.fake.temps[CPU] = 50                      # tilbake
        self.assertAlmostEqual(self.tick(), 45)
        self.assertIsNone(self.e.control_state[FAN0]["lost"])
        self.assertEqual(self.e.snapshot()["sensor_lost"]["controls"], {})

    def test_disabled_protection_holds_last_value(self):
        self.e.sensor_lost_enabled = False
        self.fake.temps[CPU] = 50
        self.tick()
        del self.fake.temps[CPU]
        self.assertAlmostEqual(self.tick(30), 45)
        self.assertIsNone(self.e.control_state[FAN0].get("lost"))

    def test_sensor_that_never_worked_leaves_fan_to_bios(self):
        del self.fake.temps[CPU]
        self.tick()
        self.tick(30)
        self.assertEqual(self.fake.backends[FAN0].writes, [])

    def test_mix_sensor_is_lost_when_one_source_is_missing(self):
        from vifte.config import new_custom_sensor
        mixs = new_custom_sensor("mix", "Maks")
        mixs.update(SelectedMixFunction=0, SelectedSensors=[{"Identifier": CPU}, {"Identifier": GPU}])
        self.e.cfg.custom_sensors.append(mixs)
        self.e.cfg.curve("CPU")["SelectedTempSource"] = {"Identifier": mixs["Identifier"]}
        self.fake.temps.update({CPU: 50, GPU: 40})
        self.assertAlmostEqual(self.tick(), 45)
        del self.fake.temps[GPU]                       # CPU svarer fortsatt, men GPU kan være varmest
        self.tick()
        self.assertAlmostEqual(self.tick(5), 80)
        self.assertEqual(self.e.control_state[FAN0]["lost"], [GPU])

    def test_emergency_mode_wins_over_sensor_loss(self):
        self.e.failsafe_enabled, self.e.failsafe_temp = True, 90
        self.fake.temps[CPU] = 50
        self.tick()
        del self.fake.temps[CPU]
        self.fake.temps[GPU] = 95
        self.assertEqual(self.tick(10), 100)


class PumpEngineTests(unittest.TestCase):
    def setUp(self):
        EngineTests.setUp(self)
        self.fake.temps[CPU] = 50

    def test_bios_pump_is_never_touched_even_if_the_configuration_enables_it(self):
        self.e.pumps = {FAN0: {"mode": "bios", "speed": 100}}
        self.e.failsafe_enabled, self.e.failsafe_temp = True, 90
        self.fake.temps[GPU] = 95                       # nødmodus
        self.e.tick()
        self.assertEqual(self.fake.backends[FAN0].writes, [])
        self.assertEqual(self.e.control_state[FAN0]["pump"], "bios")

    def test_marking_a_running_fan_as_pump_hands_it_back(self):
        self.e.tick()
        self.assertTrue(self.e.controls[0].taken)
        self.e.pumps = {FAN0: {"mode": "bios"}}
        self.e.tick()
        self.assertFalse(self.e.controls[0].taken)

    def test_fixed_pump_never_below_70_and_100_in_emergency(self):
        self.e.pumps = {FAN0: {"mode": "fixed", "speed": 20}}
        self.e.tick()
        self.assertEqual(self.fake.backends[FAN0].value, 70)
        self.e.failsafe_enabled, self.e.failsafe_temp = True, 90
        self.fake.temps[GPU] = 95
        self.e.tick()
        self.assertEqual(self.fake.backends[FAN0].value, 100)


class NoFanTests(unittest.TestCase):
    def setUp(self):
        EngineTests.setUp(self)
        self.fake.rpm["/lpc/nct6798d/fan/1"] = 0.0
        self.fake.backends[FAN1].value = 64.0

    def wait(self, seconds=31):
        with mock.patch("vifte.engine.time.monotonic", return_value=1000.0):
            self.e.tick()
        with mock.patch("vifte.engine.time.monotonic", return_value=1000.0 + seconds):
            self.e.tick()
        return self.e.control_state[FAN1]["no_fan"]

    def test_signal_without_rpm_on_an_unused_output_is_no_fan(self):
        self.assertTrue(self.wait())

    def test_needs_to_last(self):
        self.assertFalse(self.wait(5))

    def test_rpm_or_low_signal_is_not_no_fan(self):
        self.fake.backends[FAN1].value = 10.0
        self.assertFalse(self.wait())
        self.fake.backends[FAN1].value = 64.0
        self.fake.rpm["/lpc/nct6798d/fan/1"] = 500.0
        self.assertFalse(self.wait())

    def test_pump_and_controlled_fan_are_not_no_fan(self):
        self.e.pumps = {FAN1: {"mode": "bios"}}
        self.assertFalse(self.wait())
        self.e.pumps = {}
        self.fake.rpm["/lpc/nct6798d/fan/0"] = 0.0
        self.fake.backends[FAN0].value = 64.0
        self.wait()
        self.assertFalse(self.e.control_state[FAN0]["no_fan"])


# ====================================================================== MCP / sikkerhet

class McpTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.engine, self.fake = make_engine()
        self.d = Daemon(self.dir, dry_run=True, engine=self.engine)
        self.d.handle({"cmd": "settings", "mcp_enabled": True, "mcp_floor": 25, "failsafe_temp": 90})
        self.d.engine.tick()

    def tearDown(self):
        shutil.rmtree(self.dir)

    def call(self, tool, **args):
        return self.d.handle({"cmd": "mcp_call", "name": tool, "args": args})["result"]

    def rejected(self, tool, **args):
        with self.assertRaises(McpError) as cm:
            self.call(tool, **args)
        return str(cm.exception)

    def good_curve(self, name="CPU"):
        return self.call("create_curve", name=name, type="graph", temperature_source=CPU,
                         points=[[40, 30], [60, 55], [85, 100]])

    def test_disabled_rejects_everything(self):
        self.d.handle({"cmd": "settings", "mcp_enabled": False})
        with self.assertRaises(RuntimeError) as cm:
            self.call("get_status")
        self.assertIn("turned off", str(cm.exception))

    def test_enabling_mcp_forces_failsafe(self):
        self.assertTrue(self.d.engine.failsafe_enabled)
        self.d.handle({"cmd": "settings", "mcp_enabled": False})
        self.assertFalse(self.d.engine.failsafe_enabled)

    def test_enabling_mcp_forces_sensor_loss_protection_above_floor(self):
        self.d.handle({"cmd": "settings", "sensor_lost_enabled": False, "sensor_lost_speed": 5,
                       "mcp_floor": 40})
        safety = self.d.safety()
        self.assertEqual(safety["sensor_lost_speed"], 30, "clamped to 30–100")
        self.assertTrue(self.d.engine.sensor_lost_enabled)
        self.assertEqual(self.d.engine.sensor_lost_speed, 40, "never below Claude's floor")
        self.d.handle({"cmd": "settings", "mcp_enabled": False})
        self.assertFalse(self.d.engine.sensor_lost_enabled)

    def test_new_configuration_is_only_written_when_saved(self):
        start = self.d.settings["current"]
        self.d.handle({"cmd": "new", "name": "Test"})
        self.assertEqual(self.d.settings["current"], "Test.json")
        self.assertFalse(os.path.exists(self.d.path("Test")))
        self.assertIn("Test.json", self.d.handle({"cmd": "state"})["configs"])
        self.d.handle({"cmd": "load", "name": start})            # «Forkast»: bytt uten å lagre
        self.assertNotIn("Test.json", self.d.handle({"cmd": "state"})["configs"])
        self.d.handle({"cmd": "new", "name": "Test"})
        self.d.handle({"cmd": "save"})
        self.assertTrue(os.path.exists(self.d.path("Test")))
        with self.assertRaises(RuntimeError):
            self.d.handle({"cmd": "new", "name": "Test"})

    def test_history_command_for_the_app(self):
        self.d._last_history = 0
        self.d.record_history()
        h = self.d.handle({"cmd": "history"})
        self.assertEqual(len(h["t"]), 1)
        self.assertEqual(h["series"][CASE], [30.0], "all sensors, not just CPU/GPU")
        self.assertEqual(set(self.d.handle({"cmd": "history", "ids": [CPU]})["series"]), {CPU})

    def test_status_lists_hardware(self):
        st = self.call("get_status")
        self.assertEqual({c["id"] for c in st["controls"]}, {FAN0, FAN1})
        self.assertEqual(st["safety"]["floor_percent"], 25)

    def test_curve_below_floor_rejected(self):
        msg = self.rejected("create_curve", name="X", type="graph", temperature_source=CPU,
                            points=[[30, 0], [80, 100]])
        self.assertIn("floor", msg)

    def test_falling_curve_rejected(self):
        self.assertIn("never fall", self.rejected("create_curve", name="X", type="graph", temperature_source=CPU,
                                                  points=[[30, 50], [60, 30], [80, 100]]))

    def test_curve_must_reach_100_before_emergency(self):
        self.assertIn("emergency", self.rejected("create_curve", name="X", type="graph",
                                                 temperature_source=CPU, points=[[30, 30], [95, 100]]))
        self.assertIn("never reaches 100", self.rejected("create_curve", name="Y", type="graph",
                                                         temperature_source=CPU, points=[[30, 30], [80, 90]]))

    def test_unknown_sensor_rejected(self):
        self.rejected("create_curve", name="X", type="graph", temperature_source="/nope/0",
                      points=[[30, 30], [80, 100]])

    def test_slow_hysteresis_rejected(self):
        self.assertIn("too slowly", self.rejected(
            "create_curve", name="X", type="graph", temperature_source=CPU, points=[[30, 30], [80, 100]],
            hysteresis={"up": 10}))

    def test_flat_and_other_types_rejected(self):
        self.rejected("create_curve", name="X", type="flat")
        cfg = self.d.engine.cfg.copy()
        flat = new_curve("flat", "Silent", cfg)
        flat["Percent"] = 10
        cfg.curves.append(flat)
        self.d.handle({"cmd": "apply_config", "raw": cfg.raw})
        self.assertIn("flat", self.rejected("configure_control", control=FAN0, curve="Silent"))

    def test_assign_valid_curve_and_engine_follows(self):
        self.good_curve()
        r = self.call("configure_control", control=FAN0, curve="CPU")
        self.assertTrue(r["enabled"])
        self.fake.temps[CPU] = 40
        for _ in range(20):
            self.d.engine.tick()
        self.assertAlmostEqual(self.fake.backends[FAN0].value, 30, delta=0.5)

    def test_control_rules(self):
        self.good_curve()
        self.assertIn("stop", self.rejected("configure_control", control=FAN0, curve="CPU", stop=40))
        self.assertIn("floor", self.rejected("configure_control", control=FAN0, curve="CPU", offset=-10,
                                             minimum=0))
        self.assertIn("offset", self.rejected("configure_control", control=FAN0, curve="CPU", offset=-30))
        self.assertIn("floor", self.rejected("configure_control", control=FAN0, manual=10))
        self.assertIn("step_up", self.rejected("configure_control", control=FAN0, curve="CPU", step_up=1))
        # minimum kan løfte en lav kurve over gulvet
        self.call("configure_control", control=FAN0, curve="CPU", offset=-10, minimum=25)

    def test_rejected_change_leaves_config_untouched(self):
        before = json.dumps(self.d.engine.cfg.raw, sort_keys=True)
        rev = self.d.rev
        self.rejected("configure_control", control=FAN0, manual=5)
        self.assertEqual(json.dumps(self.d.engine.cfg.raw, sort_keys=True), before)
        self.assertEqual(self.d.rev, rev)

    def test_release_to_bios_always_allowed(self):
        cfg = self.d.engine.cfg.copy()
        cfg.control(FAN0).update(Enable=True, ManualControl=True, ManualControlValue=0)
        self.d.handle({"cmd": "apply_config", "raw": cfg.raw})
        self.call("configure_control", control=FAN0, enabled=False)
        self.assertFalse(self.d.engine.cfg.control(FAN0)["Enable"])

    def test_editing_curve_in_use_is_checked_against_controls(self):
        self.good_curve()
        self.call("configure_control", control=FAN0, curve="CPU", offset=-5)
        self.assertIn("floor", self.rejected("update_curve", name="CPU", points=[[40, 25], [85, 100]]))

    def test_mix_rules(self):
        self.good_curve("A")
        self.call("create_curve", name="G", type="graph", temperature_source=GPU, points=[[40, 30], [80, 100]])
        self.call("create_curve", name="M", type="mix", curves=["A", "G"], function="max")
        self.call("configure_control", control=FAN1, curve="M")
        cfg = self.d.engine.cfg.copy()
        cfg.curve("M")["SelectedMixFunction"] = 1   # min – laget av brukeren
        self.d.handle({"cmd": "apply_config", "raw": cfg.raw})
        self.assertIn("max or average", self.rejected("configure_control", control=FAN1, curve="M"))

    def test_custom_sensor_rules(self):
        self.call("create_custom_sensor", name="Hottest", type="max", sources=[CPU, GPU])
        self.call("create_curve", name="Case", type="linear", temperature_source="Hottest",
                  min_temp=40, max_temp=80, min_speed=30)
        self.rejected("create_custom_sensor", name="Slow", type="time_average", sources=[CPU], seconds=120)

    def test_undo_and_conflict_with_app(self):
        self.good_curve()
        self.call("undo")
        self.assertIsNone(self.d.engine.cfg.curve("CPU"))
        self.good_curve()
        self.d.handle({"cmd": "apply_config", "raw": self.d.engine.cfg.raw})   # brukeren endrer i appen
        self.assertIn("changed in the Vifte app", self.rejected("undo"))

    def test_save_never_overwrites_other_configuration(self):
        with open(os.path.join(self.dir, "Configurations", "Gaming.json"), "w") as f:
            f.write("{}")
        self.assertIn("already exists", self.rejected("save_configuration", name="Gaming"))

    def test_tools_listed_even_when_service_is_down(self):
        class Down:
            def call(self, *a, **k):
                raise OSError("no socket")
        out = io.StringIO()
        Server(client=Down(), out=out).run(io.StringIO(json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n"))
        self.assertTrue(json.loads(out.getvalue())["result"]["tools"])

    def test_save_makes_backup(self):
        self.call("save_configuration")
        self.good_curve()
        self.call("save_configuration")
        backups = os.listdir(os.path.join(self.dir, "Configurations", "backups"))
        self.assertEqual(len(backups), 2)

    def test_calibration_never_goes_below_floor(self):
        task = {"cancel": False}
        self.d._wait = lambda t, s: None
        self.d._rpm = lambda s, t, n=3: 500.0
        seen = []
        orig = self.d.engine.override.__setitem__

        class Spy(dict):
            def __setitem__(s, k, v):
                seen.append(v)
                dict.__setitem__(s, k, v)
        self.d.engine.override = Spy()
        cfg = self.d.engine.cfg.copy()
        cfg.control(FAN0)["PairedFanSensor"] = {"Identifier": "/lpc/nct6798d/fan/0"}
        self.d.handle({"cmd": "apply_config", "raw": cfg.raw})
        self.d.calibrate(task, FAN0, min_percent=25)
        self.assertTrue(seen)
        self.assertGreaterEqual(min(seen), 25)
        del orig

    def test_pump_setting_is_stored_and_clamped(self):
        self.d.handle({"cmd": "set_pump", "id": FAN1, "mode": "fixed", "speed": 10})
        self.assertEqual(self.d.engine.pumps[FAN1], {"mode": "fixed", "speed": 70})
        d2 = Daemon(self.dir, dry_run=True, engine=make_engine()[0])
        self.assertEqual(d2.engine.pumps[FAN1]["mode"], "fixed", "survives a restart")
        self.d.handle({"cmd": "set_pump", "id": FAN1, "mode": None})
        self.assertEqual(self.d.engine.pumps, {})

    def test_pump_is_never_calibrated_or_paired(self):
        self.d.handle({"cmd": "set_pump", "id": FAN1, "mode": "bios"})
        self.d._wait = lambda t, s: None
        self.d._rpm = lambda s, t, n=3: 500.0
        cfg = self.d.engine.cfg.copy()
        cfg.control(FAN1)["PairedFanSensor"] = {"Identifier": "/lpc/nct6798d/fan/1"}
        self.d.handle({"cmd": "apply_config", "raw": cfg.raw})
        with self.assertRaises(RuntimeError):
            self.d.calibrate({"cancel": False}, FAN1)
        touched = set()

        class Spy(dict):
            def __setitem__(s, k, v):
                touched.add(k)
                dict.__setitem__(s, k, v)
        self.d.engine.override = Spy()
        self.d.pair({"cancel": False})
        self.assertIn(FAN0, touched)
        self.assertNotIn(FAN1, touched)

    def test_claude_cannot_change_a_pump(self):
        self.good_curve()
        self.d.handle({"cmd": "set_pump", "id": FAN1, "mode": "bios"})
        msg = self.rejected("configure_control", control=FAN1, curve="CPU")
        self.assertIn("pump", msg)
        self.rejected("configure_control", control=FAN1, name="Pump?")
        self.rejected("calibrate_control", control=FAN1)
        status = {c["id"]: c for c in self.call("get_status")["controls"]}
        self.assertEqual(status[FAN1]["pump"], "bios")
        self.assertFalse(status[FAN1]["claude_can_change"])
        self.assertTrue(status[FAN0]["claude_can_change"])

    def test_locked_fan_and_the_curves_it_uses_are_off_limits(self):
        self.good_curve("CPU")
        self.good_curve("Other")
        self.call("create_curve", name="Mix", type="mix", curves=["CPU", "Other"], function="max")
        self.call("configure_control", control=FAN0, curve="Mix")
        self.d.handle({"cmd": "set_claude_lock", "id": FAN0, "locked": True})
        self.assertIn("locked", self.rejected("configure_control", control=FAN0, offset=5))
        # indirekte: CPU-kurven inngår i mix-kurven den låste viften bruker
        self.rejected("update_curve", name="CPU", points=[[40, 35], [60, 60], [85, 100]])
        self.rejected("update_curve", name="Mix", function="average")
        # en kurve den låste viften ikke bruker, kan fortsatt endres
        self.call("create_curve", name="Free", type="graph", temperature_source=CPU,
                  points=[[40, 30], [60, 55], [85, 100]])
        self.call("update_curve", name="Free", points=[[40, 35], [60, 55], [85, 100]])
        self.call("configure_control", control=FAN1, curve="Free")
        self.d.handle({"cmd": "set_claude_lock", "id": FAN0, "locked": False})
        self.call("configure_control", control=FAN0, offset=5)

    def test_mcp_cannot_reach_dangerous_commands(self):
        for name in ("delete", "uninstall", "settings", "apply_config", "import", "pause"):
            self.rejected(name)

    def test_stdio_server_round_trip(self):
        d = self.d

        class Direct:
            def call(self, cmd, **kw):
                resp = d.handle(dict(cmd=cmd, **kw))
                return resp

        out = io.StringIO()
        srv = Server(client=Direct(), out=out)
        lines = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_status", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "configure_control", "arguments": {"control": FAN0, "manual": 0}}},
            {"jsonrpc": "2.0", "id": 5, "method": "nope"},
        ]
        srv.run(io.StringIO("\n".join(json.dumps(x) for x in lines) + "\n"))
        replies = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3, 4, 5])
        self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "vifte")
        self.assertIn("get_status", [t["name"] for t in replies[1]["result"]["tools"]])
        self.assertFalse(replies[2]["result"]["isError"])
        self.assertTrue(replies[3]["result"]["isError"])
        self.assertIn("floor", replies[3]["result"]["content"][0]["text"])
        self.assertEqual(replies[4]["error"]["code"], -32601)

    def test_tool_schemas_are_valid_json_schema_objects(self):
        for t in self.d.mcp.tools():
            self.assertEqual(t["inputSchema"]["type"], "object")
            self.assertTrue(t["description"])
            for req in t["inputSchema"].get("required", []):
                self.assertIn(req, t["inputSchema"]["properties"])


class SleepTests(unittest.TestCase):
    """Hvilemodus: tjenesten gir fra seg viftene og holder seg unna maskinvaren (særlig
    skjermkortet) til den får beskjed om at maskinen og NVIDIA-driveren er våkne igjen."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        holder = type("H", (), {})()
        EngineTests.setUp(holder)
        self.e, self.fake = holder.e, holder.fake
        cfg = self.e.cfg
        self.d = Daemon(self.dir, dry_run=True, engine=self.e)
        self.e.cfg = cfg
        self.fake.temps[CPU] = 50
        self.clock = [1000.0]
        patcher = mock.patch("vifte.daemon.time.monotonic", lambda: self.clock[0])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.d.step()
        self.fan = self.fake.backends[FAN0]
        self.assertTrue(self.fan.taken)

    def sleep(self):
        self.d.sleep_request.set()          # SIGUSR2 fra vifte-suspend.service
        self.d.step()

    def test_fans_are_released_and_hardware_left_alone_while_asleep(self):
        self.sleep()
        self.assertFalse(self.fan.taken)
        self.assertTrue(self.d.handle({"cmd": "state"})["sleeping"])
        writes = len(self.fan.writes)
        with mock.patch.object(self.e, "tick", side_effect=AssertionError("leste maskinvaren")):
            self.clock[0] += 5
            self.d.step()
        self.assertEqual(len(self.fan.writes), writes)

    def test_wake_signal_takes_the_fans_back(self):
        self.sleep()
        self.d.reapply.set()                # SIGUSR1 fra vifte-resume.service
        self.d.step()
        self.assertIsNone(self.d.sleeping)
        self.assertTrue(self.fan.taken)
        self.assertFalse(self.d.handle({"cmd": "state"})["sleeping"])

    def test_fans_taken_back_if_the_wake_signal_never_comes(self):
        self.sleep()
        self.clock[0] += Daemon.SLEEP_MAX_AWAKE - 1
        self.d.step()
        self.assertFalse(self.fan.taken)
        self.clock[0] += 2
        self.d.step()
        self.assertIsNone(self.d.sleeping)
        self.assertTrue(self.fan.taken)

    def test_running_job_is_cancelled_and_new_jobs_refused(self):
        self.d.task = {"kind": "calibrate", "done": False, "cancel": False}
        self.sleep()
        self.assertTrue(self.d.task["cancel"])
        self.d.task["done"] = True
        with self.assertRaises(RuntimeError):
            self.d._start_task("calibrate", lambda task: None)

    def test_wait_for_sleep_gives_up_when_the_service_is_not_running(self):
        from vifte.daemon import wait_for_sleep
        self.assertFalse(wait_for_sleep(os.path.join(self.dir, "ingen.sock"), timeout=5))


class NvGuardTests(unittest.TestCase):
    def test_hanging_call_times_out_and_recovers(self):
        g = hw.NvGuard(timeout=0.2)
        release = threading.Event()
        self.assertEqual(g.call(lambda x: x + 1, 1), 2)
        self.assertEqual(g.call(release.wait), hw.NvGuard.ERROR_TIMEOUT)
        # Så lenge kallet henger, sendes ingen nye kall til driveren
        called = []
        self.assertEqual(g.call(called.append, 1), hw.NvGuard.ERROR_TIMEOUT)
        self.assertEqual(called, [])
        release.set()
        time_left = 50
        while g._stuck is not None and not g._stuck.is_set() and time_left:
            time.sleep(0.02)
            time_left -= 1
        self.assertEqual(g.call(lambda: 0), 0)

    def test_errors_are_passed_on(self):
        g = hw.NvGuard(timeout=1)
        with self.assertRaises(ValueError):
            g.call(int, "x")


class UpdaterTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir)

    def make_tar(self, files, name="src.tar.gz"):
        import tarfile
        path = os.path.join(self.dir, name)
        with tarfile.open(path, "w:gz") as tar:
            for arc, data in files.items():
                info = tarfile.TarInfo(arc)
                raw = data.encode()
                info.size = len(raw)
                tar.addfile(info, io.BytesIO(raw))
        return path

    def test_versions(self):
        from vifte import updater
        self.assertEqual(updater.parse_version("v1.2.3"), (1, 2, 3))
        self.assertEqual(updater.parse_version("1.2"), (1, 2, 0))
        self.assertIsNone(updater.parse_version("latest"))
        self.assertTrue(updater.is_newer("v1.0.10", "1.0.9"))
        self.assertFalse(updater.is_newer("v1.0.1", "1.0.1"))
        self.assertFalse(updater.is_newer("v0.9.0", "1.0.0"))
        self.assertFalse(updater.is_newer("nonsense", "1.0.0"))

    def test_monthly_schedule(self):
        from vifte import updater
        now = 1_800_000_000
        self.assertTrue(updater.due(None, now))
        self.assertFalse(updater.due(now - 29 * 86400, now))
        self.assertTrue(updater.due(now - 31 * 86400, now))
        self.assertFalse(updater.due(None, now, enabled=False))

    def test_custom_interval(self):
        from vifte import updater
        now = 1_800_000_000
        self.assertTrue(updater.due(now - 2 * 86400, now, interval=86400))
        self.assertFalse(updater.due(now - 3600, now, interval=86400))
        self.assertTrue(updater.due(now - 8 * 86400, now, interval=7 * 86400))
        self.assertFalse(updater.due(None, now, interval=0))
        self.assertTrue(updater.due("tull", now, interval=86400))

    def test_remind_same_version_after_interval(self):
        from vifte import updater
        now = 1_800_000_000
        seen = {"tag": "v2.0.8", "at": now - 2 * 86400}
        self.assertTrue(updater.should_remind("v2.0.8", None, now, 1))
        self.assertTrue(updater.should_remind("v2.0.9", seen, now, 30))    # ny versjon: med én gang
        self.assertTrue(updater.should_remind("v2.0.8", seen, now, 1))     # daglig: et døgn er gått
        self.assertFalse(updater.should_remind("v2.0.8", seen, now, 7))    # ukentlig: ikke ennå
        self.assertFalse(updater.should_remind("v2.0.8", seen, now, 0))    # «Aldri»: 7 dager
        self.assertTrue(updater.should_remind("v2.0.8", {"tag": "v2.0.8", "at": now - 8 * 86400}, now, 0))
        self.assertTrue(updater.should_remind("v2.0.8", {"tag": "v2.0.8"}, now, 7))

    def test_clock_was_ahead(self):
        from vifte import updater
        now = 1_800_000_000
        ahead = now + 365 * 86400
        self.assertTrue(updater.due(ahead, now))
        self.assertFalse(updater.due(ahead, now, interval=0))
        self.assertTrue(updater.should_remind("v2.0.8", {"tag": "v2.0.8", "at": ahead}, now, 7))

    def test_reminder_due(self):
        from vifte import updater
        now = 1_800_000_000
        old = {"tag": "v2.0.8", "at": now - 30 * 86400}
        self.assertTrue(updater.reminder_due(old, None, now, 30, "2.0.7"))
        self.assertFalse(updater.reminder_due(dict(old, at=now - 29 * 86400), None, now, 30, "2.0.7"))
        self.assertFalse(updater.reminder_due(old, None, now, 30, "2.0.8"))        # alt oppdatert
        self.assertFalse(updater.reminder_due(old, "v2.0.8", now, 30, "2.0.7"))    # hoppet over
        self.assertFalse(updater.reminder_due(old, None, now, 0, "2.0.7"))         # «Aldri»
        self.assertFalse(updater.reminder_due(None, None, now, 30, "2.0.7"))
        self.assertFalse(updater.reminder_due({"tag": 5, "at": 0}, None, now, 30, "2.0.7"))

    def test_interval_setting(self):
        from vifte import updater
        self.assertEqual(updater.interval_from(None, True), 30)    # gammelt oppsett: på
        self.assertEqual(updater.interval_from(None, False), 0)    # gammelt oppsett: av
        self.assertEqual(updater.interval_from(7), 7)
        self.assertEqual(updater.interval_from(0, True), 0)
        self.assertEqual(updater.interval_from(5), 30)             # ukjent verdi
        self.assertEqual(updater.interval_from("x"), 30)

    def test_release_info_rejects_prereleases(self):
        from vifte import updater
        info = updater.release_info({"tag_name": "v1.2.0", "body": "x", "html_url": "u"})
        self.assertEqual(info["version"], "1.2.0")
        with self.assertRaises(ValueError):
            updater.release_info({"tag_name": "v2.0.0", "prerelease": True})

    def test_extract_accepts_matching_release(self):
        from vifte import updater
        tar = self.make_tar({"vifte-1.2.0/install.sh": "#!/bin/bash\n",
                             "vifte-1.2.0/vifte/__init__.py": '__version__ = "1.2.0"\n'})
        src = updater.extract(tar, os.path.join(self.dir, "out"), "v1.2.0")
        self.assertTrue(os.path.isfile(os.path.join(src, "install.sh")))

    def test_extract_rejects_path_traversal(self):
        from vifte import updater
        tar = self.make_tar({"vifte-1.2.0/install.sh": "", "../../evil.sh": "rm -rf /"})
        with self.assertRaises(ValueError):
            updater.extract(tar, os.path.join(self.dir, "out"), "v1.2.0")
        self.assertFalse(os.path.exists(os.path.join(self.dir, "evil.sh")))

    def test_extract_rejects_wrong_version(self):
        from vifte import updater
        tar = self.make_tar({"vifte-1.2.0/install.sh": "",
                             "vifte-1.2.0/vifte/__init__.py": '__version__ = "1.1.0"\n'})
        with self.assertRaises(ValueError):
            updater.extract(tar, os.path.join(self.dir, "out"), "v1.2.0")


class TrayMenuTests(unittest.TestCase):
    def test_temperature_labels_update_without_new_layout(self):
        try:
            from vifte.gui.tray import Menu
        except (ImportError, ValueError) as ex:
            self.skipTest(f"GTK not available: {ex}")

        class Conn:
            def __init__(self):
                self.signals = []

            def register_object(self, *a):
                return 1

            def emit_signal(self, _dest, _path, _iface, name, params):
                self.signals.append((name, params.unpack() if params else None))

        conn = Conn()
        menu = Menu(conn, "/test")
        menu.set([{"key": "cpu", "label": "CPU: 45 °C"}, {"separator": True}, {"label": "Quit"}])
        conn.signals.clear()
        menu.update_labels({"cpu": "CPU: 45 °C"})
        self.assertEqual(conn.signals, [], "unchanged text sends nothing")
        menu.update_labels({"cpu": "CPU: 52 °C"})
        self.assertEqual([n for n, _ in conn.signals], ["ItemsPropertiesUpdated"])
        self.assertEqual(conn.signals[0][1][0][0][1]["label"], "CPU: 52 °C")


class AlertTests(unittest.TestCase):
    def test_alert_needs_ten_seconds_and_rearms_below_limit(self):
        from vifte.gui.alerts import AlertMonitor
        a = AlertMonitor()
        rules = [{"sensor": CPU, "temp": 80}]
        temps = {CPU: 85}

        def run(now):
            return a.check(now, rules, temps.get)
        self.assertEqual(run(0), [])
        self.assertEqual(run(5), [], "kort topp: ingen varsel")
        self.assertEqual(run(10), [("temp", rules[0], 85)])
        self.assertEqual(run(20), [], "bare ett varsel")
        temps[CPU] = 79                                  # under grensen, men innenfor slingringsmonnet
        run(21)
        temps[CPU] = 85
        self.assertEqual(run(40), [], "ikke nullstilt før 3 grader under")
        temps[CPU] = 76
        run(41)
        temps[CPU] = 85
        run(42)
        self.assertEqual(len(run(52)), 1)

    def test_emergency_and_lost_sensor_alerts_only_on_change(self):
        from vifte.gui.alerts import AlertMonitor
        a = AlertMonitor()
        self.assertEqual(a.check(0, [], dict().get, True, [FAN0]), [], "ingen varsel om tilstand ved oppstart")
        a = AlertMonitor()
        a.check(0, [], dict().get, False, [])
        self.assertEqual(a.check(1, [], dict().get, True, [FAN0]), [("failsafe",), ("lost", [FAN0])])
        self.assertEqual(a.check(2, [], dict().get, True, [FAN0]), [])


class PairedNameTests(unittest.TestCase):
    def setUp(self):
        try:
            from vifte.gui.common import Model
        except Exception as ex:  # uten GTK
            self.skipTest(f"GTK not available: {ex}")
        e, _ = make_engine()
        cfg = FanControlConfig()
        cfg.ensure_hardware([{"id": s.id, "name": s.name, "kind": s.kind} for s in e.sensors],
                            [{"id": c.id, "name": c.name} for c in e.controls])
        cfg.control(FAN1).update(NickName="AIO Pumpe", PairedFanSensor={"Identifier": "/lpc/nct6798d/fan/1"})
        self.m = Model(None)
        self.m.cfg = cfg
        self.m.names_follow_pairing = True

    def test_speed_sensor_shows_the_paired_fans_name(self):
        self.assertEqual(self.m.display_name("/lpc/nct6798d/fan/1"), "AIO Pumpe")
        self.assertEqual(self.m.display_name("/lpc/nct6798d/fan/0"), "Fan #1", "not paired")
        self.assertEqual(self.m.cfg.sensor_entry("/lpc/nct6798d/fan/1")["NickName"], "Fan #2", "display only")

    def test_own_name_wins_and_setting_can_turn_it_off(self):
        self.m.cfg.sensor_entry("/lpc/nct6798d/fan/1")["NickName"] = "Pumpe RPM"
        self.assertEqual(self.m.display_name("/lpc/nct6798d/fan/1"), "Pumpe RPM")
        self.m.cfg.sensor_entry("/lpc/nct6798d/fan/1")["NickName"] = "Fan #2"
        self.m.names_follow_pairing = False
        self.assertEqual(self.m.display_name("/lpc/nct6798d/fan/1"), "Fan #2")


class MoveCardTests(unittest.TestCase):
    def test_drag_forward_lands_after_and_backward_before(self):
        try:
            from vifte.gui.common import move_entry
        except Exception as ex:
            self.skipTest(f"GTK not available: {ex}")
        lst = [{"Identifier": x} for x in "abcd"]
        order = lambda: "".join(x["Identifier"] for x in lst)   # noqa: E731
        self.assertTrue(move_entry(lst, "a", "c"))
        self.assertEqual(order(), "bcad")
        self.assertTrue(move_entry(lst, "d", "b"))
        self.assertEqual(order(), "dbca")
        self.assertFalse(move_entry(lst, "d", "d"))
        self.assertFalse(move_entry(lst, "x", "a"))

    def test_move_whole_group_keeps_order_inside_groups(self):
        try:
            from vifte.gui.common import move_group
        except Exception as ex:
            self.skipTest(f"GTK not available: {ex}")
        lst = [{"Identifier": i, "g": g} for i, g in (("a1", "A"), ("b1", "B"), ("a2", "A"), ("c1", "C"), ("b2", "B"))]
        key = lambda e: e["g"]   # noqa: E731
        ids = lambda: [e["Identifier"] for e in lst]   # noqa: E731
        self.assertTrue(move_group(lst, key, "C", "A"))         # bakover: C før A
        self.assertEqual(ids(), ["c1", "a1", "a2", "b1", "b2"])
        self.assertTrue(move_group(lst, key, "C", "B"))         # framover: C etter B
        self.assertEqual(ids(), ["a1", "a2", "b1", "b2", "c1"])
        self.assertFalse(move_group(lst, key, "A", "A"))
        self.assertFalse(move_group(lst, key, "X", "A"))


class StressLinkTests(unittest.TestCase):
    def test_finds_stress_in_path_and_in_local_bin(self):
        try:
            from vifte.gui.common import stress_path
        except Exception as ex:
            self.skipTest(f"GTK not available: {ex}")
        with tempfile.TemporaryDirectory() as home:
            local = os.path.join(home, ".local", "bin")
            os.makedirs(local)
            with mock.patch.dict(os.environ, {"HOME": home, "PATH": os.path.join(home, "none")}):
                self.assertIsNone(stress_path())
                exe = os.path.join(local, "stresstest")
                with open(exe, "w") as f:
                    f.write("#!/bin/sh\n")
                os.chmod(exe, 0o755)
                self.assertEqual(stress_path(), exe, "found outside PATH")


class LookTests(unittest.TestCase):
    def test_heat_step_follows_temperature_and_does_not_flicker(self):
        from vifte.gui.look import heat_step
        self.assertEqual([heat_step(t) for t in (40, 55, 70, 85)], ["cool", "mild", "warm", "hot"])
        self.assertEqual(heat_step(49, "mild"), "mild")   # like under grensen: blir stående
        self.assertEqual(heat_step(47, "mild"), "cool")
        self.assertEqual(heat_step(40, "hot"), "cool")
        self.assertEqual(heat_step(40, "cool", emergency=True), "emergency")
        self.assertIsNone(heat_step(None))

    def test_status_and_fan_summary(self):
        from vifte.gui.look import fan_summary, safety_state, temp_status
        self.assertEqual([temp_status(t) for t in (40, 70, 85)], ["calm", "warm", "hot"])
        self.assertEqual(fan_summary({"a": {"out": 20.0}, "b": {"out": 40.0}, "c": {"out": None},
                                      "p": {"out": 70.0, "pump": "fixed"}}), (30.0, 2, 1))
        self.assertEqual(fan_summary({}), (None, 0, 0))
        ok = {"failsafe": {"enabled": True}}
        self.assertEqual(safety_state(ok), "ok")
        self.assertEqual(safety_state({"failsafe": {"enabled": False}}), "no_emergency")
        self.assertEqual(safety_state({**ok, "paused": True}), "paused")
        self.assertEqual(safety_state({**ok, "sensor_lost": {"controls": {"x": ["s"]}}}), "sensor_lost")
        self.assertEqual(safety_state({"failsafe": {"enabled": True, "active": True}}), "emergency")
        broken = {**ok, "control_state": {"x": {"hw_error": {"kind": "write"}}}}
        self.assertEqual(safety_state(broken), "hardware")
        self.assertEqual(safety_state({**broken, "failsafe": {"enabled": True, "active": True}}), "emergency")

    SENSORS = [
        {"id": "/amdcpu/0/temperature/2", "name": "Core (Tctl/Tdie)", "kind": "temperature", "hardware": "AMD CPU"},
        {"id": "/hwmon/asusec/0/temperature/0", "name": "CPU", "kind": "temperature", "hardware": "ASUS EC"},
        {"id": "/hwmon/asusec/0/temperature/2", "name": "Motherboard", "kind": "temperature", "hardware": "ASUS EC"},
        {"id": "/lpc/nct6799d/temperature/0", "name": "SYSTIN", "kind": "temperature", "hardware": "Hovedkort"},
        {"id": "/lpc/nct6799d/fan/1", "name": "Fan #2", "kind": "fan", "hardware": "Hovedkort"},
        {"id": "/nvme/0/temperature/0", "name": "Composite", "kind": "temperature",
         "hardware": "NVMe 0 (Samsung SSD 980 PRO 1TB)"},
        {"id": "/nvme/0/temperature/1", "name": "Sensor 1", "kind": "temperature",
         "hardware": "NVMe 0 (Samsung SSD 980 PRO 1TB)"},
        {"id": "/nvme/1/temperature/0", "name": "Composite", "kind": "temperature",
         "hardware": "NVMe 1 (Samsung SSD 990 PRO 2TB)"},
        {"id": "/hdd/0/temperature/0", "name": "Temperature", "kind": "temperature",
         "hardware": "WDC WD40EFRX-68N32N0"},
    ]

    def test_board_sensor_choice(self):
        from vifte.gui.look import board_choice, board_sensors
        self.assertEqual([s["id"] for s in board_sensors(self.SENSORS)],
                         ["/hwmon/asusec/0/temperature/0", "/hwmon/asusec/0/temperature/2",
                          "/lpc/nct6799d/temperature/0"])
        self.assertEqual(board_choice(self.SENSORS), "/hwmon/asusec/0/temperature/2")       # «Motherboard»
        no_mb = [s for s in self.SENSORS if s["name"] != "Motherboard"]
        self.assertEqual(board_choice(no_mb), "/lpc/nct6799d/temperature/0")               # «SYSTIN»
        self.assertEqual(board_choice(self.SENSORS, "/amdcpu/0/temperature/2"), "/amdcpu/0/temperature/2")
        self.assertEqual(board_choice(self.SENSORS, "/borte"), "/hwmon/asusec/0/temperature/2")
        self.assertIsNone(board_choice(self.SENSORS[:1]))

    def test_disks_and_selection(self):
        from vifte.gui.look import disk_names, disk_selection, disks
        self.assertEqual(disk_names("NVMe 1 (Samsung SSD 990 PRO 2TB)"), ("Samsung SSD 990 PRO 2TB", "990 PRO 2TB"))
        self.assertEqual(disk_names("WDC WD40EFRX-68N32N0"), ("WDC WD40EFRX-68N32N0", "WD40EFRX-68N32N0"))
        self.assertEqual(disk_names("Samsung"), ("Samsung", "Samsung"))
        d = disks(self.SENSORS)
        self.assertEqual([x["id"] for x in d], ["/nvme/0/temperature/0", "/nvme/1/temperature/0",
                                                "/hdd/0/temperature/0"])   # én sensor per disk
        values = {"/nvme/0/temperature/0": 52.0, "/nvme/1/temperature/0": 47.0, "/hdd/0/temperature/0": None}
        self.assertEqual([x["id"] for x in disk_selection(d, values)], ["/nvme/0/temperature/0"])
        self.assertEqual(len(disk_selection(d, values, "all")), 3)
        self.assertEqual([x["id"] for x in disk_selection(d, values, "pick", "/nvme/1/temperature/0")],
                         ["/nvme/1/temperature/0"])
        self.assertEqual([x["id"] for x in disk_selection(d, values, "pick", "/borte")], ["/nvme/0/temperature/0"])
        self.assertEqual([x["id"] for x in disk_selection(d, {})], ["/nvme/0/temperature/0"])
        self.assertEqual(disk_selection([], values), [])

    def test_clamp_point_keeps_order_and_range(self):
        from vifte.gui.look import clamp_point
        pts = [(40, 20), (60, 40), (80, 80)]
        self.assertEqual(clamp_point(pts, 1, 70, 50), (70, 50))
        self.assertEqual(clamp_point(pts, 1, 95, 50), (80, 50))     # ikke forbi neste punkt
        self.assertEqual(clamp_point(pts, 1, 10, 50), (40, 50))     # ikke forbi forrige punkt
        self.assertEqual(clamp_point(pts, 0, -5, -3), (-5, 0))      # første punkt: bare nabo til høyre
        self.assertEqual(clamp_point(pts, 2, 120, 140), (120, 100))
        self.assertEqual(clamp_point(pts, 2, 120, 2400, 2000), (120, 2000))   # RPM-modus

    def test_new_point(self):
        from vifte.gui.look import new_point
        pts = [(40, 20), (60, 40), (90, 100)]
        self.assertEqual(new_point(pts, 0), (50, 30))               # mellom det valgte og neste
        self.assertEqual(new_point(pts, 2), (75, 70))               # siste valgt: største mellomrom
        self.assertEqual(new_point(pts, None), (75, 70))
        self.assertEqual(new_point([(40, 20), (41, 30), (60, 50)], 0), (50, 40))   # ikke plass ved det valgte
        self.assertIsNone(new_point([(40, 20), (41, 30)], 0))
        self.assertEqual(new_point([(40, 20)], 0), (50, 20))
        self.assertEqual(new_point([(115, 20)], 0, (20, 120)), (105, 20))
        self.assertEqual(new_point([], None, (20, 120), 2000), (70, 1000))

    def test_neighbours(self):
        from vifte.gui.look import neighbours
        self.assertEqual(neighbours(["a", "b", "c"], "b"), ("a", "c"))
        self.assertEqual(neighbours(["a", "b", "c"], "a"), (None, "b"))
        self.assertEqual(neighbours(["a", "b", "c"], "c"), ("b", None))
        self.assertEqual(neighbours(["a"], "x"), (None, None))

    def test_css_font_sizes_follow_text_scaling(self):
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "vifte", "gui", "style.css")
        with open(path, encoding="utf-8") as f:
            self.assertNotRegex(f.read(), r"font-size:\s*[\d.]+px")   # px følger ikke «Stor tekst»

    def test_status_colors_have_contrast(self):
        from vifte.gui.look import STATUS_COLORS

        def lum(c):
            v = [int(c[i:i + 2], 16) / 255 for i in (1, 3, 5)]
            r, g, b = (x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in v)
            return 0.2126 * r + 0.7152 * g + 0.0722 * b
        fg = lum(STATUS_COLORS["vifte_status_fg"])
        for name in ("vifte_calm", "vifte_warm"):
            self.assertGreaterEqual((lum(STATUS_COLORS[name]) + 0.05) / (fg + 0.05), 4.5)

    def test_history_ticks(self):
        from vifte.gui.look import HISTORY_RANGES, history_ticks
        self.assertEqual(history_ticks(5), [5, 4, 3, 2, 1, 0])
        self.assertEqual(history_ticks(10), [10, 8, 6, 4, 2, 0])
        self.assertEqual(history_ticks(30), [30, 20, 10, 0])
        for n in HISTORY_RANGES:
            self.assertEqual((history_ticks(n)[0], history_ticks(n)[-1]), (n, 0))

    def test_merge_history_uses_live_seconds_after_the_first_one(self):
        from vifte.gui.look import merge_history
        t = [100, 105, 110, 115]
        series = {"cpu": [40, 41, 42, 43], "gpu": [50, 51]}       # gpu kortere: resten mangler
        t2, out = merge_history(t, series, [111, 112, 113], {"cpu": [44, 45, 46]})
        self.assertEqual(t2, [100, 105, 110, 111, 112, 113])
        self.assertEqual(out["cpu"], [40, 41, 42, 44, 45, 46])
        self.assertEqual(out["gpu"], [50, 51, None, None, None, None])
        # uten sekundmålinger: bare tjenestens historikk
        self.assertEqual(merge_history(t, series, [], {}), (t, {"cpu": [40, 41, 42, 43], "gpu": [50, 51, None, None]}))

    def test_group_kind(self):
        from vifte.gui.look import group_kind
        self.assertEqual(group_kind(["/amdcpu/0/temperature/2", "/amdcpu/0/temperature/3"]), "cpu")
        self.assertEqual(group_kind(["NVApiWrapper/0-AD103-A/fan/0"]), "gpu")
        self.assertEqual(group_kind(["/gpu-amd/0/temperature/0"]), "gpu")
        self.assertEqual(group_kind(["/lpc/nct6799d/control/1"]), "board")
        self.assertEqual(group_kind(["/hwmon/asusec/0/temperature/2"]), "board")
        self.assertEqual(group_kind(["/nvme/1/temperature/0"]), "disk")
        self.assertEqual(group_kind(["/hwmon/spd5118/0/temperature/0", None]), "other")
        self.assertEqual(group_kind([]), "other")

    def test_palette_has_the_same_tokens_in_light_and_dark(self):
        from vifte.gui.look import PALETTE, STATUS_COLORS, palette_css
        self.assertEqual(set(PALETTE["dark"]), set(PALETTE["light"]))
        for dark in (True, False):
            css = palette_css(dark)
            for name in list(PALETTE["dark"]) + list(STATUS_COLORS) + ["accent_bg_color", "accent_fg_color"]:
                self.assertIn(f"@define-color {name} ", css)
            self.assertNotIn("var(", css)        # GTK 4.12 forstår ikke CSS-variabler
            self.assertNotIn("--accent", css)
        self.assertIn("@define-color accent_bg_color #F0A400;", palette_css(True))
        self.assertIn("@define-color accent_bg_color #C47F00;", palette_css(False))
        self.assertIn(":root { --accent-bg-color: #F0A400;", palette_css(True, css_vars=True))

    def test_palette_can_follow_the_desktop_accent(self):
        from vifte.gui.look import PALETTE, palette_css
        for dark in (True, False):
            css = palette_css(dark, css_vars=True, own_accent=False)
            for name in PALETTE["dark"]:                      # alle tokens finnes fortsatt
                self.assertIn(f"@define-color {name} ", css)
            self.assertIn("@define-color vifte_accent @accent_bg_color;", css)
            self.assertIn("@define-color vifte_accent_text @accent_color;", css)
            self.assertNotIn("@define-color accent_bg_color", css)   # skrivebordets aksent overstyres ikke
            self.assertNotIn("--accent", css)


class DebugLogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": os.path.join(self.tmp, "state"),
                                                "XDG_CONFIG_HOME": os.path.join(self.tmp, "config")})
        self.env.start()

    def tearDown(self):
        from vifte import debuglog
        for h in list(debuglog._logger.handlers):
            debuglog._logger.removeHandler(h)
        debuglog._ready = False
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_writes_only_when_turned_on(self):
        from vifte import debuglog
        from vifte.i18n import set_setting
        with mock.patch.object(sys, "excepthook", sys.excepthook), \
                mock.patch("threading.excepthook"), mock.patch("os.geteuid", return_value=1000):
            debuglog.setup("test")
            debuglog.call("load", {"name": "A"}, 3, result={"ok": True})
            self.assertIsNone(debuglog.latest())          # av: ingenting skrives
            set_setting("debug", True)
            debuglog.refresh()
            debuglog.call("state", {}, 2, result={"big": 1})          # hyppige kall logges bare ved feil
            debuglog.call("apply_config", {"raw": {"x": "y" * 1000}}, 12, result={"rev": 4})
            debuglog.call("history", {}, 1, err=ConnectionError("borte"))
            debuglog.command(["pkexec", "install.sh"], 1, "linje\n" * 100)
            with open(debuglog.latest(), encoding="utf-8") as f:
                text = f.read()
        self.assertNotIn("vifted state", text)
        self.assertIn("vifted apply_config raw=<", text)      # hele konfigurasjonen skrives ikke
        self.assertIn("vifted history  (1 ms) → ConnectionError: borte", text)
        self.assertIn("lines left out", text)
        self.assertEqual(oct(os.stat(debuglog.log_dir()).st_mode & 0o777), "0o700")

    def test_cleanup_deletes_old_logs(self):
        from vifte import debuglog
        os.makedirs(debuglog.log_dir())
        old, new = (os.path.join(debuglog.log_dir(), n) for n in ("vifte-2026-01-01.log", "vifte-2026-11-22.log"))
        for f in (old, new):
            open(f, "w").close()
        os.utime(old, (0, 0))
        debuglog.cleanup()
        self.assertEqual(os.listdir(debuglog.log_dir()), [os.path.basename(new)])
        self.assertEqual(debuglog.latest(), new)


class PromptTests(unittest.TestCase):
    def test_every_language_has_the_whole_setup_prompt(self):
        import re
        from vifte import i18n, prompts
        self.assertEqual(set(prompts.SETUP), i18n.CODES)
        for code, text in prompts.SETUP.items():
            with self.subTest(lang=code):
                self.assertEqual(re.findall(r"^(\d+)\.", text, re.M), [str(n) for n in range(1, 21)])
                self.assertIn("Stress", text)
                self.assertEqual(text.count("\n"), prompts.SETUP["nb"].count("\n"))


class TranslationTests(unittest.TestCase):
    def test_other_languages_are_complete_and_keep_placeholders(self):
        from vifte import i18n
        for code in sorted(i18n.CODES - {"nb", "en"}):
            table = i18n._table(code)
            self.assertTrue(table, f"no translations for {code}")
            for en in i18n.EN.values():
                with self.subTest(lang=code, text=en[:40]):
                    self.assertIn(en, table)
                    tr = table[en]
                    self.assertEqual(tr.count("{}"), en.count("{}"))
                    self.assertEqual(tr.count("\n"), en.count("\n"))
            unused = set(table) - set(i18n.EN.values())
            self.assertEqual(unused, set(), f"{code}: translations for texts that no longer exist")

    def test_language_selection(self):
        from vifte import i18n
        old = dict(os.environ)
        try:
            for lang, expected in (("de_DE.UTF-8", "de"), ("fr_CA.UTF-8", "fr"), ("es_ES.UTF-8", "es"),
                                   ("nb_NO.UTF-8", "nb"), ("it_IT.UTF-8", "en")):
                for var in ("LANGUAGE", "LC_ALL", "LC_MESSAGES"):
                    os.environ.pop(var, None)
                os.environ["LANG"] = lang
                self.assertEqual(i18n.system_language(), expected)
            os.environ["VIFTE_LANG"] = "de"
            i18n._lang = None
            self.assertEqual(i18n._("Lagre"), "Speichern")
            self.assertEqual(i18n._("Laget kurven «{}»").format("CPU"), "Kurve „CPU“ erstellt")
        finally:
            os.environ.clear()
            os.environ.update(old)
            i18n._lang = None

    def test_every_ui_string_has_english_translation(self):
        import ast
        from vifte.i18n import EN
        root = os.path.join(os.path.dirname(__file__), "..", "vifte")
        missing = []
        for dirpath, _dirs, files in os.walk(root):
            for fn in files:
                if not fn.endswith(".py"):
                    continue
                path = os.path.join(dirpath, fn)
                with open(path, encoding="utf-8") as fh:
                    tree = ast.parse(fh.read())
                for node in ast.walk(tree):
                    if not isinstance(node, ast.Call) or not node.args:
                        continue
                    f = node.func
                    name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
                    arg = node.args[0] if name == "_" else node.args[1] if name in ("_say",) and len(
                        node.args) > 1 else node.args[0] if name == "log_mcp" else None
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value not in EN:
                        missing.append(f"{fn}:{node.lineno}: {arg.value!r}")
        self.assertEqual(missing, [])


# ====================================================================== robusthet

class RobustnessTests(unittest.TestCase):
    """Feil funnet i kodegjennomgangen: hver test feilet før rettelsen."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.engine, self.fake = make_engine()
        self.d = Daemon(self.dir, dry_run=True, engine=self.engine)
        self.d.handle({"cmd": "settings", "mcp_enabled": True, "mcp_floor": 25, "failsafe_temp": 90})
        self.d.engine.tick()
        nowait = mock.patch.object(Daemon, "_wait", lambda *_a: None)
        nowait.start()
        self.addCleanup(nowait.stop)

    def tearDown(self):
        shutil.rmtree(self.dir)

    def call(self, tool, **args):
        return self.d.handle({"cmd": "mcp_call", "name": tool, "args": args})["result"]

    def curve_on(self, *controls):
        self.call("create_curve", name="CPU", type="graph", temperature_source=CPU,
                  points=[[40, 30], [60, 55], [85, 100]])
        for c in controls or (FAN0,):
            self.call("configure_control", control=c, curve="CPU")

    def pair(self, control=FAN0, fan="/lpc/nct6798d/fan/0"):
        self.d.engine.cfg.control(control)["PairedFanSensor"] = {"Identifier": fan}

    def task(self, undo=False):
        return {"cancel": False, "progress": 0, "undo": undo}

    def path(self, name="userConfig.json"):
        return os.path.join(self.dir, "Configurations", name)

    # ---- kalibrering
    def test_calibration_without_speed_reading_fails_instead_of_stopping_the_fan(self):
        self.curve_on()
        self.pair()
        self.d._rpm = lambda *_a, **_k: 0.0
        for floor in (0, 25):
            with self.assertRaises(RuntimeError) as cm:
                self.d.calibrate(self.task(), FAN0, floor)
            self.assertIn("turtall", str(cm.exception))
        entry = self.d.engine.cfg.control(FAN0)
        self.assertEqual((entry["SelectedStop"], entry["SelectedStart"], entry["Calibration"]), (0, 0, None))
        self.d.engine.override.clear()
        self.fake.temps[CPU] = 70.0
        for _ in range(5):
            self.d.engine.tick()
        self.assertGreater(self.fake.backends[FAN0].value, 50)

    def test_calibration_is_kept_when_the_configuration_changes_meanwhile(self):
        self.curve_on()
        self.pair()
        calls = []

        def rpm(*_a, **_k):
            calls.append(1)
            if len(calls) == 3:   # en endring i appen eller fra Claude midt i kalibreringen
                self.d.handle({"cmd": "apply_config", "raw": self.d.engine.cfg.copy().raw})
            return 800.0
        self.d._rpm = rpm
        self.assertEqual(self.d.calibrate(self.task(), FAN0, 25), {"points": 9})
        self.assertEqual(len(self.d.engine.cfg.control(FAN0)["Calibration"]), 9)
        calls.clear()
        self.d.engine.cfg.control(FAN0)["Calibration"] = None
        self.d.calibrate(self.task(), FAN0)
        self.assertTrue(self.d.engine.cfg.control(FAN0)["Calibration"])

    def test_claude_can_undo_after_its_own_calibration(self):
        self.curve_on()
        self.pair()
        self.d._rpm = lambda *_a, **_k: 800.0
        self.d.calibrate(self.task(undo=True), FAN0, 25)
        self.assertTrue(self.d.engine.cfg.control(FAN0)["Calibration"])
        self.call("undo")                                   # kalibreringen
        self.assertIsNone(self.d.engine.cfg.control(FAN0)["Calibration"])
        self.assertTrue(self.d.engine.cfg.control(FAN0)["Enable"])
        self.call("undo")                                   # configure_control
        self.assertFalse(self.d.engine.cfg.control(FAN0)["Enable"])

    def test_calibration_started_in_the_app_is_not_claudes_to_undo(self):
        self.curve_on()
        self.pair()
        self.d._rpm = lambda *_a, **_k: 800.0
        self.d.calibrate(self.task(), FAN0, 25)
        with self.assertRaises(McpError):
            self.call("undo")
        self.assertTrue(self.d.engine.cfg.control(FAN0)["Calibration"])

    # ---- filer
    def test_import_never_overwrites_an_existing_configuration(self):
        self.curve_on()
        self.d.save()
        with open(self.path()) as f:
            before = f.read()
        self.assertIn('"CPU"', before)
        text = FanControlConfig().dumps()
        r = self.d.handle({"cmd": "import", "name": "userConfig.json", "text": text})
        self.assertEqual(r["name"], "userConfig (2).json")
        self.assertEqual(self.d.settings["current"], "userConfig (2).json")
        with open(self.path()) as f:
            self.assertEqual(f.read(), before)
        # samme innhold en gang til gir ikke enda en kopi
        self.assertEqual(self.d.handle({"cmd": "import", "name": "userConfig.json", "text": text})["name"],
                         "userConfig (2).json")
        self.assertEqual(self.d.handle({"cmd": "import", "name": "userConfig.json", "text": before})["name"],
                         "userConfig.json")

    def test_failed_save_keeps_the_previous_file(self):
        self.curve_on()
        self.d.save()
        with open(self.path()) as f:
            before = f.read()
        self.call("update_curve", name="CPU", points=[[40, 35], [85, 100]])
        with mock.patch("vifte.daemon.os.fsync", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.d.save()
        with open(self.path()) as f:
            self.assertEqual(f.read(), before)
        self.assertTrue(self.d.dirty)
        self.d.save()
        with open(self.path() + ".bak") as f:
            self.assertEqual(f.read(), before)

    def test_backups_are_pruned_per_configuration(self):
        self.curve_on()
        self.d.save()
        bdir = os.path.join(self.dir, "Configurations", "backups")
        os.makedirs(bdir)
        for i in range(32):
            open(os.path.join(bdir, f"userConfig-20261101-0000{i:02d}.json"), "w").close()
        self.d.save("alpha")
        self.call("save_configuration")
        files = os.listdir(bdir)
        self.assertEqual(len([f for f in files if f.startswith("alpha-")]), 1)
        self.assertEqual(len([f for f in files if f.startswith("userConfig-")]), 32)   # ikke alpha sin sak
        self.d.load("userConfig.json")
        self.call("save_configuration")
        files = sorted(f for f in os.listdir(bdir) if f.startswith("userConfig-"))
        self.assertEqual(len(files), 30)
        self.assertNotIn("userConfig-20261101-000000.json", files)   # de eldste ryker først

    def test_corrupt_configuration_at_startup_falls_back_to_the_backup(self):
        self.curve_on()
        self.d.save()
        self.d.save()                       # nå har også .bak kurven
        with open(self.path(), "w") as f:
            f.write("{ødelagt")
        with self.assertLogs("vifte", "ERROR"):
            d = Daemon(self.dir, dry_run=True, engine=make_engine()[0])
        self.assertEqual([c["Name"] for c in d.engine.cfg.curves], ["CPU"])
        self.assertTrue(os.path.exists(self.path() + ".corrupt"))

    def test_corrupt_configuration_without_backup_starts_empty(self):
        for text in ("{ødelagt", "[1, 2]", '{"FanControl": {"Controls": 5}}'):
            with open(self.path(), "w") as f:
                f.write(text)
            if os.path.exists(self.path() + ".bak"):
                os.remove(self.path() + ".bak")
            with self.subTest(text=text), self.assertLogs("vifte", "ERROR"):
                d = Daemon(self.dir, dry_run=True, engine=make_engine()[0])
                self.assertEqual(d.engine.cfg.curves, [])
                self.assertEqual(len(d.engine.cfg.controls), 2)

    def test_corrupt_settings_do_not_stop_the_service(self):
        state = os.path.join(self.dir, "state.json")
        for text in ('{"interval": "x", "mcp_floor": null, "failsafe_temp": NaN, "current": 5, '
                     '"pumps": [1], "aliases": "a", "claude_locked": {"a": 1}}', "[1, 2]",
                     '{"pumps": {"' + FAN0 + '": {"mode": "fixed", "speed": "fast"}}}'):
            with open(state, "w") as f:
                f.write(text)
            with self.subTest(text=text[:20]):
                d = Daemon(self.dir, dry_run=True, engine=make_engine()[0])
                self.assertEqual((d.engine.interval, d.settings["failsafe_temp"], d.settings["current"]),
                                 (1.0, 95.0, "userConfig.json"))

    # ---- regulering
    def test_one_broken_control_does_not_stop_the_others(self):
        self.curve_on(FAN0, FAN1)
        for _ in range(3):
            self.d.engine.tick()
        self.assertTrue(self.fake.backends[FAN0].taken)
        cfg = self.d.engine.cfg.copy()
        cfg.control(FAN0).update(ManualControl=True, ManualControlValue=None)   # som i en importert fil
        self.d.handle({"cmd": "apply_config", "raw": cfg.raw})
        self.fake.temps[CPU] = 85.0
        with self.assertLogs("vifte.engine", "ERROR") as logs:
            for _ in range(12):
                self.d.engine.tick()
        self.assertEqual(len(logs.output), 1)                     # logges én gang, ikke hvert sekund
        self.assertEqual(self.fake.backends[FAN1].value, 100.0)   # naboen følger kurven
        self.assertFalse(self.fake.backends[FAN0].taken)          # den ødelagte er gitt til BIOS
        self.assertIn("error", self.d.engine.control_state[FAN0])
        cfg.control(FAN0).update(ManualControlValue=50)
        self.d.handle({"cmd": "apply_config", "raw": cfg.raw})
        with self.assertLogs("vifte.engine", "WARNING"):
            self.d.engine.tick()
        self.assertNotIn("error", self.d.engine.control_state[FAN0])
        self.assertEqual(self.fake.backends[FAN0].value, 50.0)

    def test_broken_control_still_gets_emergency_speed(self):
        self.curve_on(FAN0)
        self.d.engine.tick()
        cfg = self.d.engine.cfg.copy()
        cfg.control(FAN0).update(ManualControl=True, ManualControlValue=None)
        self.d.handle({"cmd": "apply_config", "raw": cfg.raw})
        self.fake.temps[CPU] = 95.0
        with self.assertLogs("vifte.engine", "WARNING"):
            self.d.engine.tick()
            self.d.engine.tick()
        self.assertEqual(self.fake.backends[FAN0].value, 100.0)

    def test_entries_that_are_not_objects_are_skipped(self):
        self.curve_on(FAN1)
        cfg = self.d.engine.cfg.copy()
        cfg.controls.insert(0, None)
        cfg.custom_sensors.append("x")
        self.d.handle({"cmd": "apply_config", "raw": cfg.raw})
        with self.assertLogs("vifte.engine", "ERROR"):
            self.d.engine.tick()
        self.assertTrue(self.fake.backends[FAN1].taken)

    def test_repeated_failures_hand_the_fans_back(self):
        self.curve_on(FAN0, FAN1)
        self.d.step()
        self.assertTrue(self.fake.backends[FAN0].taken)
        with mock.patch.object(self.d.engine, "tick", side_effect=RuntimeError("x")), \
                self.assertLogs("vifte", "ERROR"):
            for _ in range(Daemon.TICK_FAILURES_BEFORE_RELEASE - 1):
                self.d.step()
            self.assertTrue(self.fake.backends[FAN0].taken)      # et enkelt hikk slipper ikke viftene
            self.d.step()
        self.assertFalse(self.fake.backends[FAN0].taken or self.fake.backends[FAN1].taken)
        self.d.step()
        self.assertTrue(self.fake.backends[FAN0].taken)          # og styringen tas opp igjen

    def test_fans_are_taken_again_after_resume(self):
        self.curve_on()
        self.d.step()
        backend = self.fake.backends[FAN0]
        backend.taken, backend.writes = False, []      # BIOS/driveren tok viften under hvilemodus
        self.d.step()
        self.assertEqual(backend.writes, [])           # uendret verdi skrives ikke på nytt av seg selv
        self.d.reapply.set()
        self.d.step()
        self.assertTrue(backend.taken)
        self.assertEqual(len(backend.writes), 1)
        self.assertFalse(self.d.reapply.is_set())

    def test_not_a_number_never_becomes_zero_percent(self):
        with self.assertRaises(McpError) as cm:
            self.call("create_curve", name="L", type="linear", temperature_source=CPU, min_temp=40,
                      max_temp=80, min_speed=float("nan"))
        self.assertIn("finite", str(cm.exception))
        with self.assertRaises(McpError):
            self.call("configure_control", control=FAN0, manual=float("inf"))
        # og i motoren: en NaN-temperatur er «ingen verdi», ikke 0 %
        self.curve_on()
        self.d.engine.tick()
        before = self.fake.backends[FAN0].value
        self.fake.temps[CPU] = float("nan")
        self.d.engine.tick()
        self.assertEqual(self.fake.backends[FAN0].value, before)

    def test_file_sensor_reads_only_regular_files(self):
        fifo = os.path.join(self.dir, "pipe")
        os.mkfifo(fifo)                                 # å åpne den ville hengt reguleringen
        with open(os.path.join(self.dir, "sensors", "nan.sensor"), "w") as f:
            f.write("nan\n")
        with open(os.path.join(self.dir, "sensors", "ok.sensor"), "w") as f:
            f.write("42,5\n")
        cfg = self.d.engine.cfg.copy()
        cfg.custom_sensors.extend([{"Identifier": "File/pipe", "Name": "pipe", "FileName": fifo},
                                   {"Identifier": "File/nan", "Name": "nan", "FileName": "nan"},
                                   {"Identifier": "File/ok", "Name": "ok", "FileName": "ok"}])
        self.d.handle({"cmd": "apply_config", "raw": cfg.raw})
        self.d.engine.tick()
        self.assertEqual(self.d.engine.custom_values, {"File/pipe": None, "File/nan": None, "File/ok": 42.5})

    # ---- samtidige endringer
    def test_app_cannot_overwrite_newer_changes(self):
        rev, raw = self.d.rev, self.d.engine.cfg.copy().raw
        self.curve_on()
        with self.assertRaises(RuntimeError):
            self.d.handle({"cmd": "apply_config", "raw": raw, "rev": rev})
        self.assertEqual([c["Name"] for c in self.d.engine.cfg.curves], ["CPU"])
        self.d.handle({"cmd": "apply_config", "raw": self.d.engine.cfg.copy().raw, "rev": self.d.rev})

    def test_app_sends_the_revision_it_builds_on(self):
        from vifte.gui.common import Model
        client = mock.Mock()
        client.call.return_value = {"rev": 8}
        m = Model(client)
        m.rev = 7
        m.push()
        self.assertEqual(client.call.call_args.kwargs["rev"], 7)
        self.assertEqual(m.rev, 8)

    def test_graphics_card_fans_are_paired_without_running_them(self):
        fake = FakeHardware()
        sensors, controls = fake.build()
        nv = FakeBackend()
        controls.append(hw.Control("NVApiWrapper/0-AD103-A/control/0", "Control 1", "NVIDIA", nv))
        sensors.append(hw.Sensor("NVApiWrapper/0-AD103-A/fan/0", "Fan 1", hw.FAN, "NVIDIA", lambda: 0.0))
        d = Daemon(tempfile.mkdtemp(), dry_run=True, engine=Engine(dry_run=True, hardware=(sensors, controls)))
        self.addCleanup(shutil.rmtree, d.data_dir)
        d._rpm = lambda *_a, **_k: 800.0
        result = d.pair(self.task())
        self.assertEqual(result, {"NVApiWrapper/0-AD103-A/control/0": "NVApiWrapper/0-AD103-A/fan/0"})
        self.assertNotIn("NVApiWrapper/0-AD103-A/control/0", d.engine.override)
        self.assertIn(FAN0, d.engine.override)
        entry = d.engine.cfg.control("NVApiWrapper/0-AD103-A/control/0")
        self.assertEqual(entry["PairedFanSensor"]["Identifier"], "NVApiWrapper/0-AD103-A/fan/0")

    def test_watchdog_message_reaches_systemd(self):
        import socket
        from vifte.daemon import sd_notify
        path = os.path.join(self.dir, "notify")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.bind(path)
            s.settimeout(2)
            with mock.patch.dict(os.environ, {"NOTIFY_SOCKET": path}):
                sd_notify("WATCHDOG=1")
            self.assertEqual(s.recv(64), b"WATCHDOG=1")
        with mock.patch.dict(os.environ, {"NOTIFY_SOCKET": ""}):
            sd_notify("WATCHDOG=1")       # uten systemd: ingenting skjer

    def test_resume_reloads_instead_of_restarting(self):
        data = os.path.join(os.path.dirname(__file__), "..", "data")
        with open(os.path.join(data, "vifte-resume.service")) as f:
            resume = f.read()
        with open(os.path.join(data, "vifted.service")) as f:
            service = f.read()
        self.assertIn("systemctl reload vifted.service", resume)
        self.assertNotIn("restart", resume)       # en omstart ville forkastet ulagrede endringer
        for line in ("ExecReload=/bin/kill -USR1 $MAINPID", "WatchdogSec=", "--release-fans"):
            self.assertIn(line, service)


class HwmonTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.boot = self.write("boot_id", "boot-1")
        for p in (mock.patch.object(hw.ModeStore, "path", os.path.join(self.dir, "pwm_modes.json")),
                  mock.patch.object(hw.ModeStore, "BOOT_ID", self.boot)):
            p.start()
            self.addCleanup(p.stop)

    def write(self, name, text):
        path = os.path.join(self.dir, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        return path

    def read(self, name):
        with open(os.path.join(self.dir, name)) as f:
            return f.read().strip()

    def test_bios_mode_is_remembered_across_a_killed_service(self):
        self.write("pwm1", "128")
        self.write("pwm1_enable", "5")            # Smart Fan IV, slik BIOS satte den
        first = hw.HwmonPwm(self.dir, 1)
        first.take()
        self.assertEqual(self.read("pwm1_enable"), "1")
        # tjenesten blir drept her; den nye finner utgangen i manuell modus
        second = hw.HwmonPwm(self.dir, 1)
        second.take()
        second.release()
        self.assertEqual(self.read("pwm1_enable"), "5")

    def test_unknown_manual_mode_falls_back_to_automatic(self):
        self.write("pwm1", "128")
        self.write("pwm1_enable", "1")
        b = hw.HwmonPwm(self.dir, 1)
        b.take()
        b.release()
        self.assertEqual(self.read("pwm1_enable"), "2")

    def test_left_over_manual_fans_are_released(self):
        self.write("pwm1", "128")
        self.write("pwm1_enable", "5")
        self.write("pwm2", "128")
        self.write("pwm2_enable", "5")
        for n in (1, 2):
            hw.HwmonPwm(self.dir, n).take()
        self.write("pwm2_enable", "5")            # denne ble gitt tilbake på vanlig måte
        self.assertEqual(hw.restore_saved_modes(), 1)
        self.assertEqual((self.read("pwm1_enable"), self.read("pwm2_enable")), ("5", "5"))
        self.assertEqual(hw.restore_saved_modes(), 0)

    def test_saved_modes_do_not_survive_a_reboot(self):
        self.write("pwm1", "128")
        self.write("pwm1_enable", "5")
        hw.HwmonPwm(self.dir, 1).take()
        self.write("boot_id", "boot-2")
        self.assertEqual(hw.ModeStore.load(), {})
        self.assertEqual(hw.restore_saved_modes(), 0)
        self.assertEqual(self.read("pwm1_enable"), "1")

    def test_release_falls_back_to_full_speed_when_auto_fails(self):
        self.write("pwm1", "128")
        self.write("pwm1_enable", "5")
        b = hw.HwmonPwm(self.dir, 1)
        b.take()
        with mock.patch.object(hw, "_read", return_value="1"):   # står fortsatt i manuell modus
            self.assertEqual(b.release(), "full")
        self.assertEqual(self.read("pwm1"), "255")

    def test_release_reports_auto(self):
        self.write("pwm1", "128")
        self.write("pwm1_enable", "5")
        b = hw.HwmonPwm(self.dir, 1)
        b.take()
        self.assertEqual(b.release(), "auto")
        self.assertEqual(self.read("pwm1_enable"), "5")

    def test_many_ccds_do_not_collide_with_the_summary_sensors(self):
        self.write("hwmon0/name", "k10temp")
        self.write("hwmon0/temp1_input", "40000")
        self.write("hwmon0/temp1_label", "Tctl")
        for k in range(1, 9):
            self.write(f"hwmon0/temp{k + 2}_input", str(30000 + k * 1000))
            self.write(f"hwmon0/temp{k + 2}_label", f"Tccd{k}")
        with mock.patch.object(hw.glob, "glob", return_value=[os.path.join(self.dir, "hwmon0")]):
            sensors, _controls = hw.scan_hwmon()
        ids = {s.id: s.name for s in sensors}
        self.assertEqual(len(ids), len(sensors))
        self.assertEqual(ids["/amdcpu/0/temperature/8"], "CCD6 (Tdie)")
        self.assertEqual(ids["/amdcpu/0/temperature/9"], "CCDs Max (Tdie)")
        self.assertEqual(ids["/amdcpu/0/temperature/10"], "CCDs Average (Tdie)")
        self.assertEqual({ids["/amdcpu/0/temperature/29"], ids["/amdcpu/0/temperature/30"]},
                         {"CCD7 (Tdie)", "CCD8 (Tdie)"})
        for s in sensors:
            s.update()
        self.assertEqual({s.id: s.value for s in sensors}["/amdcpu/0/temperature/9"], 38.0)


class HardwareFaultTests(unittest.TestCase):
    """Revisjonsfunn 11–13: feil mot maskinvaren skal synes og gi en trygg tilstand."""

    def setUp(self):
        EngineTests.setUp(self)
        self.clock = [100.0]
        patcher = mock.patch("vifte.engine.time.monotonic", lambda: self.clock[0])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.fake.temps[CPU] = 50
        self.backend = self.fake.backends[FAN0]

    def tick(self, seconds=1):
        self.clock[0] += seconds
        self.e.tick()
        return self.e.control_state[FAN0]

    def test_failed_release_keeps_control_and_is_retried(self):
        self.tick()
        self.assertTrue(self.backend.taken)
        broken = mock.Mock(side_effect=OSError("enable er skrivebeskyttet"))
        with mock.patch.object(self.backend, "release", broken):
            self.e.cfg.control(FAN0)["Enable"] = False
            st = self.tick()
            ctl = self.e.resolve(FAN0)
            self.assertTrue(ctl.taken, "styringen beholdes når frigivingen feiler")
            self.assertEqual(st["hw_error"]["kind"], "release")
            self.tick()
            self.assertEqual(broken.call_count, 2, "prøves igjen neste runde")
        st = self.tick()
        self.assertFalse(ctl.taken)
        self.assertEqual(ctl.released_to, "auto")
        self.assertNotIn("hw_error", st)

    def test_fallback_to_full_speed_is_reported(self):
        self.tick()
        with mock.patch.object(self.backend, "release", return_value="full"):
            self.e.cfg.control(FAN0)["Enable"] = False
            st = self.tick()
        self.assertEqual(st["hw_error"]["kind"], "full")
        self.e.cfg.control(FAN0)["Enable"] = True
        self.assertNotIn("hw_error", self.tick(), "forsvinner når Vifte styrer viften igjen")

    def test_write_errors_are_shown_and_the_fan_is_handed_back(self):
        self.e.cfg.control(FAN0)["ForceApply"] = True     # skriv hver runde
        self.tick()
        with mock.patch.object(self.backend, "write", side_effect=OSError("I/O-feil")):
            st = self.tick()
            self.assertEqual(st["hw_error"], {"kind": "write", "detail": "I/O-feil"})
            for _ in range(Engine.WRITE_FAILS_BEFORE_RELEASE - 1):
                st = self.tick()
            self.assertFalse(self.backend.taken, "etter flere feil styrer BIOS viften")
            self.assertEqual(st["hw_error"]["kind"], "write")
            self.tick(5)
            self.assertFalse(self.backend.taken, "ingen nye forsøk før pausen er over")
        self.tick(Engine.WRITE_RETRY_AFTER)
        st = self.tick()
        self.assertTrue(self.backend.taken)
        self.assertNotIn("hw_error", st)
        self.assertAlmostEqual(self.backend.value, st["out"])

    def test_pause_stops_calibration_override(self):
        self.tick()
        self.e.override[FAN0] = 30
        self.e.paused = True
        self.tick()
        self.assertFalse(self.backend.taken, "pause gir viften til BIOS, også under kalibrering")
        self.assertNotIn(30, self.backend.writes)

    def test_pause_cancels_a_running_task(self):
        d = Daemon(tempfile.mkdtemp(), dry_run=True, engine=self.e)
        d.task = {"kind": "calibrate", "done": False, "cancel": False}
        d.handle({"cmd": "settings", "paused": True})
        self.assertTrue(d.task["cancel"])
        self.assertTrue(self.e.paused)


class SettingLimitTests(unittest.TestCase):
    def test_limited(self):
        from vifte.daemon import limited
        self.assertEqual(limited("interval", 0), 0.25)
        self.assertEqual(limited("interval", 1e6), 10.0)
        self.assertEqual(limited("interval", "abc"), 1.0)
        self.assertEqual(limited("interval", float("nan")), 1.0)
        self.assertEqual(limited("interval", True), 1.0)
        self.assertEqual(limited("mcp_floor", 33.7), 33)
        self.assertEqual(limited("failsafe_temp", float("inf")), 95.0)
        self.assertEqual(limited("sensor_lost_speed", 5), 30)

    def test_startup_and_socket_use_the_same_limits(self):
        d_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d_dir)
        with open(os.path.join(d_dir, "state.json"), "w") as f:
            json.dump({"interval": 1e6, "failsafe_temp": "varmt", "sensor_lost_speed": 500}, f)
        d = Daemon(d_dir, dry_run=True, engine=make_engine()[0])
        self.assertEqual(d.engine.interval, 10.0)
        self.assertEqual(d.settings["failsafe_temp"], 95.0)
        self.assertEqual(d.settings["sensor_lost_speed"], 100)
        d.handle({"cmd": "settings", "interval": 0, "failsafe_temp": float("nan")})
        self.assertEqual(d.engine.interval, 0.25)
        self.assertEqual(d.settings["failsafe_temp"], 95.0)


class AtomicWriteTests(unittest.TestCase):
    def test_backup_and_no_left_over_files(self):
        from vifte.daemon import write_atomic
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        path = os.path.join(d, "Claude.json")
        write_atomic(path, "første")
        os.chmod(path, 0o640)
        write_atomic(path, "andre", backup=True)
        with open(path) as f, open(path + ".bak") as b:
            self.assertEqual((f.read(), b.read()), ("andre", "første"))
        self.assertEqual(sorted(os.listdir(d)), ["Claude.json", "Claude.json.bak"])
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o640, "rettighetene beholdes")

    def test_failed_write_leaves_the_file_and_no_temp(self):
        from vifte.daemon import write_atomic
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        path = os.path.join(d, "Claude.json")
        write_atomic(path, "gammel")
        with mock.patch("vifte.daemon.os.replace", side_effect=OSError("avbrutt")), \
                self.assertRaises(OSError):
            write_atomic(path, "ny")
        with open(path) as f:
            self.assertEqual(f.read(), "gammel")
        self.assertEqual(os.listdir(d), ["Claude.json"])


class ClientRetryTests(unittest.TestCase):
    OK = b'{"ok": true, "n": 1}\n'

    def client(self, *reads):
        """En klient der hver ny forbindelse svarer med neste liste av linjer (eller kaster)."""
        from vifte.client import Client
        c = Client("/finnes/ikke")
        files = []

        def connect():
            f = mock.Mock()
            f.readline.side_effect = list(reads[len(files)])
            files.append(f)
            c.sock, c.file = mock.Mock(), f
        c.connect = connect
        return c, files

    def test_timeout_is_never_retried(self):
        c, files = self.client([TimeoutError("timed out")], [self.OK])
        with self.assertRaises(TimeoutError):
            c.call("load", name="x")
        self.assertEqual(len(files), 1)                       # kommandoen ble sendt én gang
        self.assertEqual(files[0].write.call_count, 1)
        c, files = self.client([self.OK, TimeoutError("timed out")], [self.OK])
        c.call("state")
        with self.assertRaises(TimeoutError):
            c.call("load", name="x")
        self.assertEqual(len(files), 1)

    def test_stale_connection_is_retried_once(self):
        c, files = self.client([self.OK, b""], [self.OK])     # tjenesten ble startet på nytt
        c.call("state")
        self.assertEqual(c.call("state"), {"n": 1})
        self.assertEqual(len(files), 2)

    def test_a_sent_command_that_changes_something_is_not_sent_again(self):
        c, files = self.client([self.OK, b""], [self.OK])     # brudd etter at «load» er sendt
        c.call("state")
        with self.assertRaises(ConnectionError):
            c.call("load", name="x")
        self.assertEqual(len(files), 1)

    def test_a_command_that_could_not_be_sent_is_retried(self):
        c, files = self.client([self.OK], [self.OK])
        c.call("state")
        files[0].flush.side_effect = BrokenPipeError("tjenesten er startet på nytt")
        self.assertEqual(c.call("load", name="x"), {"n": 1})
        self.assertEqual(len(files), 2)

    def test_close_closes_the_file_too(self):
        c, files = self.client([self.OK])
        c.call("state")
        sock = c.sock
        c.close()
        files[0].close.assert_called_once()
        sock.close.assert_called_once()

    def test_fresh_connection_that_closes_is_not_retried(self):
        c, files = self.client([b""], [self.OK])
        with self.assertRaises(ConnectionError):
            c.call("state")
        self.assertEqual(len(files), 1)


if __name__ == "__main__":
    unittest.main()
