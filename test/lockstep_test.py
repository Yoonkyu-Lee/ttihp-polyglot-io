"""Self-tests of the comparison harness, independent of the project RTL."""

from collections import Counter
import shutil
import unittest

import firmware
from lockstep import Mismatch, Trace, cases, check_words, compile_rtl, project, reference, scratch
from stimulus import CORE, PORT, IDLE, core, directed


class StimulusTest(unittest.TestCase):
    def test_external_reset_assertion_and_release_each_take_one_clock(self):
        code = IDLE.copy()
        code[0] = 0x96338000  # WAIT ONE, drive UO0 LOW
        trace = Trace(code, [0]*1024)
        self.assertEqual(trace.model.now, 0)
        self.assertEqual([trace.step(0, 0)[0] for _ in range(4)], [255, 255, 255, 254])
        self.assertEqual(trace.step(0, 0, False)[0], 254)
        self.assertEqual(trace.model.now, 5)
        for _ in range(7):
            self.assertEqual(trace.step(0, 0, False)[0], 255)
        trace.step(0, 0, True)
        self.assertEqual(trace.model.now, 0)
        self.assertEqual([trace.step(0, 0)[0] for _ in range(4)], [255, 255, 255, 254])

    def test_all_events_observed_and_not_just_encoded(self):
        counts = Counter()
        for _, case in cases([1]):
            trace = reference(case)
            counts.update(trace.model.hits)
        self.assertEqual((CORE | PORT) - counts.keys(), set())
        self.assertEqual(counts["loader_wrap"], 1)
        self.assertEqual(counts["closed_reset"], 1)
        self.assertEqual(counts["close_put_full"], 1)
        self.assertEqual(counts["schedule_wrap"], 1)
        case = next(c for c in directed() if c.name == "close_put_full")
        case.inputs = [(2, 0)]*len(case.inputs)
        self.assertFalse(reference(case).model.hits["close_put_full"])

    def test_core_only_random_seed_and_coverage(self):
        case = core(41)
        self.assertEqual(case, core(41))
        self.assertNotEqual(case.program, core(137).program)
        self.assertNotEqual(case.inputs, core(137).inputs)
        self.assertFalse(any(w >> 28 == 10 for w in case.program))
        hits = reference(case).model.hits
        for scene in directed():
            if scene.name in ("filter", "threshold"):
                hits.update(reference(scene).model.hits)
        self.assertEqual(CORE - hits.keys(), {"loader_wrap", "reset_running"})
        self.assertEqual(PORT & hits.keys(), set())

    def test_recording_includes_boot_and_same_pin_inputs(self):
        c = firmware.uart.Config(words=(0, 0))
        program, data = IDLE.copy(), [0]*1024
        trace = Trace(program, data)
        plain = firmware.capture(firmware.uart, c, program, data)
        traced = firmware.capture(firmware.uart, c, program, data, trace)
        self.assertEqual(plain.lines, traced.lines)
        self.assertEqual(len(trace.records)//6, 9 + 2000 + firmware.ceiling(traced.end))
        self.assertEqual(trace.records[9*6+1], 4)
        self.assertIn(0, trace.records[(2009+120)*6+1::6])

    def test_unknown_bits_are_masked_only_on_reference_side(self):
        with scratch() as work:
            path = work / "reg"
            path.write_text("xxxxxxxxxxxxxxx1\n")
            check_words(path, [0xfffe0001], 16, "fixture")
            with self.assertRaises(Mismatch):
                check_words(path, [1], 16, "fixture")
            with self.assertRaises(Mismatch):
                check_words(path, [0xfffe0000], 16, "fixture")
            with self.assertRaises(RuntimeError):
                check_words(path, [1, 2], 16, "fixture")


@unittest.skipUnless(shutil.which("iverilog") and shutil.which("vvp"), "Icarus unavailable")
class TransportTest(unittest.TestCase):
    # Inert wires and memories, not a DUT implementation. The fixture lets
    # the reader and comparator run even before a circuit is available.
    def fixture(self, work, assignment):
        top, names = project()
        for name in names:
            path = work / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text("")
        (work / names[0]).write_text(f"""
module fixture_ram #(parameter W=16) ();
    reg [W-1:0] memory [0:1023];
endmodule
module fixture_macro #(parameter W=16) ();
    fixture_ram #(W) i_SRAM_1P_behavioral_bm_bist();
endmodule
module {top}(input clk, rst_n, ena, input [7:0] ui_in, uio_in,
             output [7:0] uo_out, uio_oe, uio_out);
    fixture_macro #(32) pmem();
    fixture_macro dmem();
    reg [15:0] regs [0:31];
    assign uo_out = 255;
    assign uio_out = 8'bxxxxxxxx;
    {assignment}
endmodule
""")
        return compile_rtl(work, work, "regs")

    def test_floating_x_and_first_bad_clock(self):
        trace = Trace(IDLE, [42]*1024)
        for ui in [0, 0, 0, 0, 55, 0]:
            trace.step(ui, 0)
        with scratch() as work:
            image = self.fixture(work, "assign uio_oe = 0;")
            self.assertEqual(trace.compare(image, "idle", "regs"), 9)
            image = self.fixture(work, "assign uio_oe = (ui_in == 55) ? 8'bx : 0;")
            with self.assertRaisesRegex(Mismatch, "clock=3 .*t=0 pc=0 insn=80040000.*RTL"):
                trace.compare(image, "bad")
            image = self.fixture(work, "assign uio_oe = ui_in == 55;")
            trace.records[12*6+4] = 1
            with self.assertRaisesRegex(Mismatch, "RTL .*out=xxxxxxxx"):
                trace.compare(image, "drive")

    def test_final_memory_corruption(self):
        trace = Trace(IDLE, [42]*1024)
        for _ in range(10):
            trace.step(0, 0)
        with scratch() as work:
            image = self.fixture(work, """assign uio_oe = 0;
                always @(posedge clk) dmem.i_SRAM_1P_behavioral_bm_bist.memory[3] <= 16'h0;""")
            with self.assertRaisesRegex(Mismatch, r"result.mem\[3\]"):
                trace.compare(image, "store")

    def test_firmware_replay_cannot_pass_on_the_model_alone(self):
        from firmware_test import idle, two_bytes
        with scratch() as work:
            rtl = self.fixture(work, "assign uio_oe = 0;")
            row = firmware.run_scene(firmware.i2c, firmware.i2c.Config(op="other"), idle,
                                     quick=True, rtl=rtl)
            self.assertEqual(row["status"], "PASS", row)
            self.assertGreater(row["rtl_clocks"], 2000)
            row = firmware.run_scene(firmware.uart, firmware.uart.Config(words=(0, 0)),
                                     two_bytes, quick=True, rtl=rtl)
            self.assertEqual(row["status"], "FAIL")
            self.assertIn("Mismatch", row["reason"])
            self.assertIn("clock=", row["reason"])
