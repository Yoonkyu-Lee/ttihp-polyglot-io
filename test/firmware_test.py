"""Board and runner tests with independent, hand-encoded instruction images."""
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
import json
import unittest
from unittest.mock import patch

import firmware as fw
from check_test import ethernet_capture, usb_capture
from firmware import Board, capture, driver, i2c, responses, run_scene, settings, spi, tick, uart
from model import Model
from pins import REQUIRED, Wave, X, Z


def image(*code):
    program = [0x80040000 | i for i in range(1024)]
    program[:len(code)] = code
    return program, [0]*1024


def idle(*args, **kwargs):
    return image()


def two_bytes(*args, **kwargs):
    # UO0, period 60, timer TX. Wait for RX LOW, then for now+590.
    # Two ten-bit words, each start + eight zero bits + stop.
    return image(0xa1840800, 0xa1c4003b, 0xa1048000, 0x90040000,
                 0x50000002, 0x0e04024e, 0x90310000, 0xa2450200, 0xa2450200)


def slot_sensitive(*args, **kwargs):
    # BANY r0, 16, 10 hangs if IN NOW moves from clock 2127 to 2131.
    program, data = two_bytes()
    program[5:10] = [0x7804400a] + program[5:9]
    return program, data


class BoardTest(unittest.TestCase):
    def test_ethernet_go_and_pair(self):
        # UO resets high. Drive idle, sample PINS in r1 and drive both polarities.
        m = Model(*image(0x10050000, 0x60000301, 0x52000000, 0x10050001,
                         0x60000301, 0x10050002, 0x60000301))
        board = Board(fw.ethernet, fw.ethernet.Config(), m)
        board.sim.drive("peer", "go", 1)
        w = board.run(tick(32))
        self.assertEqual(m.regs[0][1], 8)
        startup = [(0, 1), (tick(8)+fw.PAD, 0)]
        self.assertEqual(w.events("tdp"), startup+[(tick(20)+fw.PAD, 1), (tick(28)+fw.PAD, 0)])
        self.assertEqual(w.events("tdm"), startup+[(tick(28)+fw.PAD, 1)])

    def test_usb_attach_and_pins_from_clock_zero(self):
        # WAIT (always) drive uio2 high, then sample all pins.
        for i, pin in enumerate(("right", "left", "down", "up", "button")):
            m = Model(*image(0x98335000, 0x50000000))
            board = Board(fw.usb, fw.usb.Config(), m)
            board.sim.drive("peer", pin, 1)
            w = board.run(tick(14))
            self.assertEqual(m.regs[0][0], 0x600 | 4 << i)
            self.assertEqual(w.events("pull"), [(0, 0), (tick(4)+5000, 1)])
            self.assertEqual(w.events("dm"), w.events("pull"))
            self.assertEqual(w.events("dp"), [(0, 0)])
            self.assertEqual(w.at("dm", w.end, "dut"), Z)

    def test_usb_model_drives_pair_then_releases_under_pull(self):
        # Set pull-up, drive K, release D+ and D-.
        m = Model(*image(0x98335000, 0x10050001, 0x60000300, 0x60000302))
        board = Board(fw.usb, fw.usb.Config(), m)
        w = board.run(tick(20))
        self.assertEqual(w.events("dp"), [(0, 0), (tick(12)+5000, 1), (tick(16)+5000, 0)])
        self.assertEqual(w.events("dm")[-2:], [(tick(12)+5000, 0), (tick(16)+5000, 1)])
        for pin in ("dp", "dm"):
            self.assertEqual(w.events(pin, "dut")[-1], (tick(16)+5000, Z))

    def test_clock_no_cumulative_rounding(self):
        self.assertEqual([tick(i) for i in (0, 1, 2, 3, 60, 60000000)],
                         [0, 16666, 33333, 50000, 1000000, 10**12])
        for n in (0, 1, 2, 3, 60000000):
            self.assertEqual(fw.ceiling(tick(n)), n)
            self.assertEqual(fw.ceiling(tick(n)+1), n+1)

    def test_idle_setup_at_now_2000_and_phase_applied_once(self):
        c = spi.Config(mode=2, phase=7311)
        w = capture(spi, c, *image())
        self.assertEqual(w.events("cs")[:2], [(0, 1), (3*c.period+c.phase, 0)])
        self.assertEqual(w.events("sck")[0], (0, 1))
        self.assertEqual(w.events("miso", "dut"), [(0, Z)])
        # First slot of thread 0 after boot is clock 2003.
        program, data = image(0x1e0507d0, 0x90310000, 0x96008000)
        w = capture(uart, uart.Config(words=()), program, data)
        self.assertEqual(w.events("tx"), [(0, 1), (tick(8)+5000, 0)])

    def test_pad_delay_synchronizer_and_seeded_late_capture(self):
        for seed, first in [(1, 1), (0, 2)]:
            m = Model(*image())
            b = Board(uart, uart.Config(seed=seed), m)
            b.sim.drive("peer", "rx", 1)
            b.sim.after(11666, b.sim.drive, "peer", "rx", 0)
            b.run(tick(first+1))
            self.assertEqual((m.level, m.sync), (4, 0))
            self.assertEqual(m.now, first+1)
        for seed in (1, 0):
            m = Model(*image())
            b = Board(uart, uart.Config(seed=seed), m)
            b.sim.drive("peer", "rx", 1)
            b.sim.after(11667, b.sim.drive, "peer", "rx", 0)
            b.run(tick(4))
            self.assertEqual(m.level, 0)

    def test_only_last_nanosecond_can_resolve_late(self):
        # Edge 1 is at 16666 ps. Seed 0 delays the first eligible sample.
        for t, expected in [(1000, 0), (10666, 0), (10667, 4), (11666, 4)]:
            b = Board(uart, uart.Config(seed=0), Model(*image()))
            b.sim.drive("peer", "rx", 1)
            b.sim.after(t, b.sim.drive, "peer", "rx", 0)
            b.run(tick(2))
            self.assertEqual(b.model.sync, expected, t)

    def test_49ns_pulse_cannot_grow_to_four_clocks(self):
        class Recorder(Model):
            def step(self, *args):
                result = super().step(*args)
                levels.append(self.level)
                return result
        for start in (1000, 10666, 11000, 11666, 11667):
            for seed in (0, 1):
                levels = []
                b = Board(uart, uart.Config(seed=seed), Recorder(*image()))
                b.sim.drive("peer", "rx", 1)
                b.sim.after(start, b.sim.drive, "peer", "rx", 0)
                b.sim.after(start+49000, b.sim.drive, "peer", "rx", 1)
                b.run(tick(9))
                self.assertIn(levels[1:].count(0), (2, 3))

    def test_go_miso_and_uo_mapping(self):
        m = Model(*image(0x50000000, 0x60003801))
        b = Board(spi, spi.Config(role="controller"), m)
        b.sim.drive("peer", "miso", 1)
        b.sim.drive("peer", "go", 1)
        w = b.run(tick(10))
        self.assertEqual(m.regs[0][0], 0x2040)
        for p in ("cs", "sck", "mosi"):
            self.assertEqual(w.events(p), [(0, 1), (tick(8)+5000, 0)])

    def test_short_pulse_edges_cannot_arrive_reversed(self):
        m = Model(*image())
        b = Board(uart, uart.Config(seed=0), m)
        b.sim.drive("peer", "rx", 1)
        b.sim.after(1000, b.sim.drive, "peer", "rx", 0)
        b.sim.after(11000, b.sim.drive, "peer", "rx", 1)
        b.run(tick(6))
        self.assertEqual((m.level, m.sync), (4, 4))

    def test_open_drain_pullup_and_slew(self):
        # OD on SDA, drive 0, then write 1. SCL stays released.
        b = Board(i2c, i2c.Config(), Model(*image(0xa0840202, 0x96334800, 0x98334800)))
        w = b.run(400000)
        self.assertEqual(w.events("sda", "dut"), [(0, Z), (138333, 0), (205000, Z)])
        self.assertEqual(w.events("sda"), [(0, 1), (188333, 0), (305000, 1)])
        self.assertEqual(w.events("scl", "dut"), [(0, Z)])
        self.assertEqual(b.model.level, 0x600)

    def test_i2c_controller_group_and_go(self):
        m = Model(*image(0x50000000, 0x96335800))
        b = Board(i2c, i2c.Config(role="controller"), m)
        b.sim.drive("peer", "go", 1)
        w = b.run(400000)
        self.assertEqual(m.regs[0][0], 0x5800)
        self.assertEqual(w.events("sda", "dut")[-1], (138333, 0))

    def test_release_is_independent_of_value_and_pull(self):
        self.assertEqual(driver((0, 255, 0), 8), Z)
        w = capture(spi, spi.Config(pull=1), *image())
        self.assertEqual(w.at("miso", 0), 1)
        self.assertEqual(w.at("miso", 0, "dut"), Z)

    def test_conflict_reaches_oracle(self):
        c = spi.Config()
        b = Board(spi, c, Model(*image(0x96334000)))
        b.sim.drive("other", "miso", 1)
        w = b.run(100000)
        self.assertEqual(w.at("miso", 99000), X)
        self.assertIn("conflicting", fw.judge(spi, c, w)[0][0])

    def test_uart_echo_actual_pin_times(self):
        c = uart.Config(words=(0, 0))
        w = capture(uart, c, *two_bytes())
        self.assertEqual(w.events("tx"), [(0, 1), (12088333, 0), (21088333, 1),
                                          (22088333, 0), (31088333, 1)])
        row = run_scene(uart, c, two_bytes, quick=True)
        self.assertEqual((row["status"], row["words"]), ("PASS", 9))
        self.assertEqual(row["worst_ps"], {"rx_start_to_tx_start": 10088333})

    def test_spi_measure_launch_not_sample_and_release_under_pull(self):
        w = Wave()
        for pin, events in (("cs", [(0, 1), (10, 0), (100, 1)]),
                            ("sck", [(0, 0), (30, 1), (50, 0), (70, 1), (90, 0)])):
            for t, v in events:
                w.put(pin, t, v)
        for t, v in [(0, Z), (17, 1), (65, 0), (110, Z)]:
            w.put("miso", t, v, "dut")
        self.assertEqual(responses(spi, spi.Config(), w),
                         {"cs_to_miso": 7, "sck_to_miso": 15, "cs_to_miso_release": 10})
        # CPHA=1 has no CS launch. Isolate a pre-clock drive and release.
        w.lines["dut", "miso"] = [(0, Z), (17, 1), (110, Z)]
        self.assertEqual(responses(spi, spi.Config(mode=1), w),
                         {"cs_to_miso_release": 10})
        w.lines["dut", "miso"] = [(0, Z), (43, 1), (80, 0), (110, Z)]
        self.assertEqual(responses(spi, spi.Config(mode=1), w),
                         {"sck_to_miso": 13, "cs_to_miso_release": 10})

    def test_i2c_ack_uses_resolved_pad_and_driver(self):
        w = Wave()
        w.put("sda", 0, 1)
        w.put("sda", 100, 0)
        w.put("sda", 220, 1)
        w.put("scl", 0, 1)
        for k in range(9):
            w.put("scl", 200+k*100, 0)
            w.put("scl", 280+k*100, 1)
        w.put("sda", 0, Z, "dut")
        w.put("sda", 1012, 0, "dut")
        w.put("sda", 1062, 0)
        self.assertEqual(responses(i2c, i2c.Config(), w), {"scl_to_ack": 62})


class RunnerTest(unittest.TestCase):
    def test_ethernet_has_a_separate_manifest_and_selectable_source(self):
        eth = fw.ethernet
        self.assertFalse(any(m in (eth, fw.ether_rx) for m, _ in fw.scenes()))
        self.assertEqual(sum(c.grade == REQUIRED for _, c in fw.scenes()), 129)
        self.assertEqual(len(list(fw.usb.scenes())), 6)
        from ethernet_rx_test import capture as rx_capture
        manifest = [c.name for m in (eth, fw.ether_rx) for c in m.scenes()]
        self.assertEqual(len(set(manifest)), 48)
        def fake_scene(mod, c, **kwargs):
            self.assertIs(mod, fw.ether_rx if c.name.startswith("ethernet.rx.") else eth)
            self.assertEqual(settings(mod, c), ("ethernet", {}))
            wave = ethernet_capture(c) if mod is eth else rx_capture(c)
            with patch.object(fw, "capture", return_value=wave):
                return run_scene(mod, c, idle, **kwargs)
        with patch.object(fw, "run_scene", side_effect=fake_scene):
            for args, names, file in (
                    ([], manifest, "ethernet.s"),
                    (["ethernet.repeat", "--ethernet-source", "fw/transmit.s"],
                     ["ethernet.repeat"], "transmit.s"),
                    (["ethernet.unknown"], [], None)):
                out = StringIO()
                with redirect_stdout(out):
                    rc = fw.main(["--grade", "ethernet", "--quick", "--json", *args])
                result = json.loads(out.getvalue())
                self.assertEqual(rc, int(not names), result)
                self.assertEqual(result["missing_required"], [])
                self.assertEqual([r["name"] for r in result["scenes"]], names)
                for row in result["scenes"]:
                    self.assertEqual(row["source"], file)
                    if row["name"].startswith("ethernet.rx."):
                        self.assertEqual(row["status"], "PASS")
                        continue
                    self.assertEqual(row["worst_ps"]["td_skew"], 0)
                    if row["name"] == "ethernet.spacing":
                        self.assertIn(row["worst_ps"]["go_to_td"], (7300000, 7350000))
                    else:
                        self.assertEqual(row["worst_ps"]["go_to_td"], 5000000)

    def test_ethernet_phase_window_and_stalled_transmitter(self):
        eth = fw.ethernet
        for c in eth.scenes():
            attempts = list(fw.trials(eth, c, False))
            self.assertEqual(len(attempts), 40)
            slots = set()
            for a in attempts:
                t = a.requests[0][0]+a.phase+fw.PAD
                n = fw.ceiling(t)
                if tick(n)-t == fw.SETUP//2:
                    slots.add(n % 4)
            self.assertEqual(slots, {0, 1, 2, 3})
        c = replace(eth.Config(), duration=50000000, requests=((10000000, 5000000),))
        row = run_scene(eth, c, lambda path: image(0x10050000, 0x60000301), quick=True)
        self.assertEqual((row["status"], row["executed_trials"]), ("FAIL", 1))
        self.assertIn("trigger", row["reason"])

    def test_usb_is_opt_in_and_has_its_own_manifest(self):
        self.assertFalse(any(mod is fw.usb for mod, _ in fw.scenes()))
        self.assertEqual(sum(c.grade == REQUIRED for _, c in fw.scenes()), 129)
        def fake_scene(mod, c, **kwargs):
            self.assertIs(mod, fw.usb)
            self.assertEqual(settings(mod, c), ("usb_device", {}))
            w, _ = usb_capture(c)
            with patch.object(fw, "capture", return_value=w):
                return run_scene(mod, c, idle, **kwargs)
        with patch.object(fw, "run_scene", side_effect=fake_scene):
            for prefix in ([], ["usb.hid"], ["usb.unknown"]):
                out = StringIO()
                with redirect_stdout(out):
                    rc = fw.main(["--grade", "usb", "--quick", "--json", *prefix])
                report = json.loads(out.getvalue())
                self.assertEqual(rc, int(prefix == ["usb.unknown"]), report)
                self.assertEqual(report["missing_required"], [])
                self.assertEqual([row["name"] for row in report["scenes"]],
                                 [c.name for c in fw.usb.scenes() if not prefix or c.name in prefix])
                for row in report["scenes"]:
                    self.assertEqual(row["source"], "usb_device.s")
                    self.assertEqual(row["worst_ps"], {"eop_to_sop": 2666667})

    def test_usb_failure_includes_rule_and_stops_the_adaptive_peer(self):
        def reject(sim, c):
            # A device already attached at reset fails immediately.
            sim.drive("dut", "pull", 1)
            original(sim, c)
        original = fw.usb.peer
        with patch.object(fw.usb, "peer", reject):
            w = capture(fw.usb, fw.usb.Config(), *image())
        self.assertEqual(w.end, 0)
        with patch.object(fw, "capture", return_value=w):
            row = run_scene(fw.usb, fw.usb.Config(), idle, quick=True)
        self.assertEqual((row["status"], row["executed_trials"]), ("FAIL", 1))
        self.assertIn("attach", row["reason"])

    def test_own_only_for_controller_arbitration_at_own_address(self):
        for mod, c in fw.scenes():
            defines = settings(mod, c)[1]
            if c.name in ("i2c.controller.100.own", "i2c.controller.400.own"):
                self.assertEqual(defines["OWN"], c.own)
            else:
                self.assertNotIn("OWN", defines)
        c = i2c.Config(role="controller", race="own", own=0x31)
        self.assertEqual(settings(i2c, c)[1]["OWN"], 0x31)

    def test_port_variant_fallback_and_assembly(self):
        for exists, name in [(True, "uart_port.s"), (False, "uart.s")]:
            with patch.object(fw.Path, "is_file", return_value=exists):
                self.assertEqual(fw.source("uart", None).name, "uart.s")
                with patch.object(fw, "assemble", wraps=two_bytes) as build:
                    row = run_scene(uart, uart.Config(words=(0, 0)), build, quick=True, variant="port")
                    self.assertEqual(build.call_args.args[0].name, name)
                    self.assertEqual((row["source"], row["status"]), (name, "PASS"))

    def test_contract(self):
        for mod, c, expected in [
            (uart, uart.Config(baud=9600, parity="O", stop=2),
             ("uart", dict(BAUD=9600, PARITY=2, STOP=2))),
            (uart, uart.Config(parity="E"), ("uart", dict(BAUD=1000000, PARITY=1, STOP=1))),
            (spi, spi.Config(mode=3, lsb=True), ("spi_target", dict(MODE=3, LSB=1))),
            (spi, spi.Config(role="controller"), ("spi_controller", dict(MODE=0, LSB=0, RATE=3000000))),
            (i2c, i2c.Config(khz=100), ("i2c_target", dict(ADDR=82, RATE=100000))),
            (i2c, i2c.Config(role="controller"), ("i2c_controller", dict(ADDR=82, RATE=400000))),
        ]:
            self.assertEqual(settings(mod, c), expected)

    def test_build_path_no_assembler_dependency(self):
        def build(path, **defines):
            self.assertEqual(path.parts[-2:], ("fw", "i2c_target.s"))
            self.assertEqual(defines, dict(ADDR=82, RATE=400000))
            return image()
        row = run_scene(i2c, i2c.Config(op="other"), build, quick=True)
        self.assertEqual(row["status"], "PASS", row)

    def test_malformed_image_and_missing_assembler(self):
        for error in (FileNotFoundError("assembler"), SystemExit(2)):
            def broken(*args, **kwargs):
                raise error
            r = run_scene(spi, spi.Config(), broken)
            self.assertEqual((r["status"], r["executed"]), ("FAIL", False))
            self.assertIn(type(error).__name__, r["reason"])
        for p, d in (([0], [0]*1024), ([0]*1024, [-1]*1024), ([2**32]*1024, [0]*1024)):
            with self.assertRaises(ValueError):
                fw.size(p, d)

    def test_peer_failure_in_callback(self):
        def peer(s, c):
            s.after(1000, int, "not-an-integer")
        with patch.object(spi, "peer", peer):
            row = run_scene(spi, spi.Config(), idle, quick=True)
        self.assertEqual(row["status"], "FAIL")
        self.assertIn("ValueError", row["reason"])

    def test_empty_checker_unmeasured_analog_and_stalled_peer(self):
        reasons, missing = fw.judge(uart, uart.Config(), Wave())
        self.assertTrue(reasons)
        self.assertIn("U-7", missing)
        row = run_scene(i2c, i2c.Config(op="sweep"), idle, quick=True)
        self.assertIn("I-34", row["silicon_only"])
        self.assertNotIn("I-34", row["unmeasured"])
        self.assertEqual(row["status"], "FAIL")
        row = run_scene(uart, uart.Config(fault="frame"), idle, quick=True)
        self.assertEqual(row["status"], "FAIL")
        self.assertIn("echo count", row["reason"])

    def test_grade_name_and_zero_exit_guard(self):
        c = uart.Config(name="uart.example", words=(0, 0))
        cases = [(uart, c), (uart, replace(c, name="uart.other", grade="optional"))]
        rows = [run_scene(mod, case, two_bytes, quick=True) for mod, case in cases]
        with (patch.object(fw, "scenes", return_value=cases),
              patch.object(fw, "run_scene", return_value=rows[0]),
              patch.object(fw.Path, "read_text", return_value=c.name)):
            for argv, code, count in [(["uart", "--grade", REQUIRED], 0, 1),
                                      (["none"], 1, 0), (["--grade", "limit"], 1, 0)]:
                out = StringIO()
                with redirect_stdout(out):
                    self.assertEqual(fw.main(argv+["--json", "--quick"]), code)
                report = json.loads(out.getvalue())
                self.assertEqual((report["mode"], report["silicon_count"]), ("한 위상", 0))
                self.assertEqual(report["executed"], count)
                self.assertEqual(report["missing_required"], [] if count else [c.name])

    def test_manifest_unselected_and_incomplete_required(self):
        row = run_scene(uart, uart.Config(words=(0, 0)), two_bytes, quick=True)
        report = fw.summarize([row, dict(row, name="other", executed=False, status="FAIL")],
                              ["uart.echo", "other", "unselected"])
        self.assertEqual(report["missing_required"], ["other", "unselected"])
        self.assertEqual((report["executed"], report["failed"]), (1, 1))
        self.assertEqual(report["roles"]["uart"]["max_words"], 9)


class SweepTest(unittest.TestCase):
    def test_all_required_grids_and_setup_windows(self):
        for mod, c in fw.scenes():
            if c.grade != REQUIRED:
                continue
            with self.subTest(scene=c.name):
                cases = list(fw.trials(mod, c, False))
                self.assertEqual(len(cases), 40)
                grid = {c.phase + i*1000000//240 for i in range(16)}
                for seed in (c.seed, c.seed+1):
                    phases = {v.phase for v in cases if v.seed == seed}
                    self.assertTrue(grid <= phases)
                    # Inspect actual peer events, including I2C bus slew.
                    slots = set()
                    for v in cases:
                        if v.seed != seed or v.phase in grid:
                            continue
                        s = i2c.bus(v) if mod is i2c else fw.Sim(seed)
                        mod.peer(s, v)
                        pin = ("rx" if mod is uart else "go" if v.role == "controller"
                               else "cs" if mod is spi else "sda")
                        while not s.wave.edges(pin):
                            self.assertIsNotNone(s.next_time)
                            s.run(s.next_time)
                        arrival = s.wave.edges(pin)[0] + 5000
                        n = fw.ceiling(arrival)
                        self.assertEqual(tick(n) - arrival, 500)
                        slots.add(n % 4)
                    self.assertEqual(slots, {0, 1, 2, 3})

    def test_quick_misses_slot_bug_and_sweep_reports_first_failure(self):
        c = uart.Config(words=(0, 0))
        fast = run_scene(uart, c, slot_sensitive, quick=True)
        self.assertEqual((fast["status"], fast["trials"]), ("PASS", 1))
        row = run_scene(uart, c, slot_sensitive)
        self.assertEqual((row["status"], row["failed_trials"], row["executed_trials"]),
                         ("FAIL", 23, 40))
        self.assertEqual(row["first_failure"], dict(phase_ps=27833, offset_ps=27833, seed=0))
        self.assertIn("echo count", row["reason"])
        replay = replace(c, phase=27833, seed=0)
        self.assertEqual(run_scene(uart, replay, slot_sensitive, quick=True)["reason"], row["reason"])
        self.assertEqual(run_scene(uart, replace(replay, seed=1), slot_sensitive,
                                   quick=True)["status"], "PASS")

    def test_worst_is_across_all_phases_even_after_failure(self):
        c = uart.Config(words=(0, 0))
        row = run_scene(uart, c, two_bytes)
        self.assertEqual((row["status"], row["worst_ps"]["rx_start_to_tx_start"]),
                         ("PASS", 10127167))
        cases = [(False, "peer", [], {}, 0), (True, "", [], {"delay": 77}, 0),
                 (True, "timing", [], {"delay": 88}, 0)] + [(True, "", [], {"delay": 3}, 0)]*37
        with patch.object(fw, "run_trial", side_effect=[fw.Trial(*args) for args in cases]):
            row = run_scene(uart, c, idle)
        self.assertEqual((row["failed_trials"], row["executed_trials"], row["reason"]), (2, 39, "peer"))
        self.assertEqual(row["worst_ps"], {"delay": 88})
        self.assertFalse(row["executed"])

    def test_rtl_timeout_is_incomplete_not_a_mismatch(self):
        from lockstep import Mismatch, ReplayTimeout, Trace
        c = uart.Config(words=(0, 0))
        for error, status, timeouts, mismatches in (
                (ReplayTimeout("late"), "TIMEOUT", 1, 0), (Mismatch("bad pin"), "FAIL", 0, 1)):
            with patch.object(Trace, "compare", side_effect=error), patch.object(fw, "capture"):
                row = run_scene(uart, c, idle, quick=True, rtl="fixture")
            report = fw.summarize([row], {c.name})
            self.assertEqual(row["status"], status)
            self.assertEqual(report["rtl_timeouts"], timeouts)
            self.assertEqual(report["rtl_mismatches"], mismatches)
            self.assertEqual(report["failed_trials"], mismatches)
            self.assertEqual(report["missing_required"], [c.name])

    def test_silicon_items_distinct_from_pass_fail_and_not_run(self):
        c = next(c for _, c in fw.scenes() if c.name == "i2c.electrical")
        s = i2c.bus(c)
        i2c.peer(s, c)
        i2c.Memory(s, c, "dut", 50000)
        with patch.object(fw, "capture", return_value=s.run()):
            row = run_scene(i2c, c, idle, quick=True)
        self.assertEqual((row["status"], row["executed"], row["unmeasured"]),
                         ("SILICON_ONLY", True, []))
        self.assertEqual(row["silicon_only"], [f"I-{i}" for i in range(34, 42)])
        with (patch.object(fw, "scenes", return_value=[(i2c, c)]),
              patch.object(fw, "run_scene", return_value=row),
              patch.object(fw.Path, "read_text", return_value=c.name)):
            out = StringIO()
            with redirect_stdout(out):
                self.assertEqual(fw.main(["--quick"]), 0)
            self.assertIn("실리콘에서만 잴 수 있음 8", out.getvalue())
            self.assertIn("한 위상", out.getvalue())
            self.assertNotIn("PASS", out.getvalue())
            out = StringIO()
            with redirect_stdout(out):
                self.assertEqual(fw.main(["--json", "--jobs", "1"]), 0)
            report = json.loads(out.getvalue())
            self.assertEqual((report["silicon_count"], report["failed"], report["missing_required"]),
                             (8, 0, []))
