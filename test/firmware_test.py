"""Board and runner tests with independent, hand-encoded instruction images."""
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
import json
import unittest
from unittest.mock import patch

import firmware as fw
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


class BoardTest(unittest.TestCase):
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
        for seed, first in [(1, 2), (0, 3)]:
            m = Model(*image())
            b = Board(uart, uart.Config(seed=seed), m)
            b.sim.drive("peer", "rx", 1)
            b.sim.after(11667, b.sim.drive, "peer", "rx", 0)
            b.run(tick(first+2))
            self.assertEqual(m.level, 0)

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
        row = run_scene(uart, c, two_bytes)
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
        row = run_scene(i2c, i2c.Config(op="other"), build)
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
            row = run_scene(spi, spi.Config(), idle)
        self.assertEqual(row["status"], "FAIL")
        self.assertIn("ValueError", row["reason"])

    def test_empty_checker_unmeasured_analog_and_stalled_peer(self):
        reasons, missing = fw.judge(uart, uart.Config(), Wave())
        self.assertTrue(reasons)
        self.assertIn("U-7", missing)
        row = run_scene(i2c, i2c.Config(op="sweep"), idle)
        self.assertIn("I-34", row["unmeasured"])
        self.assertEqual(row["status"], "FAIL")
        row = run_scene(uart, uart.Config(fault="frame"), idle)
        self.assertEqual(row["status"], "FAIL")
        self.assertIn("echo count", row["reason"])

    def test_grade_name_and_zero_exit_guard(self):
        c = uart.Config(name="uart.example", words=(0, 0))
        cases = [(uart, c), (uart, replace(c, name="uart.other", grade="optional"))]
        rows = [run_scene(mod, case, two_bytes) for mod, case in cases]
        with (patch.object(fw, "scenes", return_value=cases),
              patch.object(fw, "run_scene", return_value=rows[0]),
              patch.object(fw.Path, "read_text", return_value=c.name)):
            for argv, code, count in [(["uart", "--grade", REQUIRED], 0, 1),
                                      (["none"], 1, 0), (["--grade", "limit"], 1, 0)]:
                out = StringIO()
                with redirect_stdout(out):
                    self.assertEqual(fw.main(argv+["--json"]), code)
                report = json.loads(out.getvalue())
                self.assertEqual(report["executed"], count)
                self.assertEqual(report["missing_required"], [] if count else [c.name])

    def test_manifest_unselected_and_incomplete_required(self):
        row = run_scene(uart, uart.Config(words=(0, 0)), two_bytes)
        report = fw.summarize([row, dict(row, name="other", executed=False, status="FAIL")],
                              ["uart.echo", "other", "unselected"])
        self.assertEqual(report["missing_required"], ["other", "unselected"])
        self.assertEqual((report["executed"], report["failed"]), (1, 1))
        self.assertEqual(report["roles"]["uart"]["max_words"], 9)
