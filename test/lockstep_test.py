"""Self-tests of the comparison harness, independent of the project RTL."""

from collections import Counter
import shutil
import subprocess
import unittest
from unittest.mock import patch

import firmware
import mutations
from lockstep import (Mismatch, ReplayTimeout, Trace, cases, check_words, compile_rtl, project,
                      reference, replay_timeout, retired_by_thread, scratch)
from port_stimulus import gated, long_periods, port_races, port_restart, rx_config, words
from stimulus import (BOUNDARIES, COND, CORE, IDLE, PORT, controls, core, directed, filters,
                      interleaved, loader_boundaries, mixed, pin_conditions, resize_filter,
                      straight, wait)


class StimulusTest(unittest.TestCase):
    def test_loader_edges_straddle_release_and_obey_pad_holds(self):
        seen = set()
        for c in loader_boundaries():
            _, mode, kind, slot, msb = c.name.split("_")
            mode, slot, msb = int(mode), int(slot), int(msb)
            self.assertIn(slot, (-1, 0, 1, 2))
            self.assertIn(kind, ("rise", "fall"))
            self.assertIn((mode, msb), ((0, 0), (0, 1), (1, 0), (1, 1)))
            seen.add((mode, kind, slot, msb))
            ui, _, rst = zip(*c.prelude)
            release = rst.index(True, rst.index(False))
            self.assertEqual(rst[release-8:release], (False,)*8)
            self.assertEqual([v >> 7 for v in ui[release-9:release+5]],
                             [1-mode]+[mode]*12+[1-mode])
            clock = [v >> 1 & 1 for v in ui]
            at = release+slot
            self.assertEqual(clock[at-2:at+2], [0, 0, 1, 1] if kind == "rise" else [1, 1, 0, 0])
            for i in range(1, len(clock)):
                if clock[i] != clock[i-1]:
                    self.assertEqual(clock[i-2:i+2], [clock[i-1]]*2+[clock[i]]*2)
                    if clock[i]:
                        self.assertEqual(len({v & 1 for v in ui[i-1:i+3]}), 1)
            trace = reference(c)
            m = trace.model
            self.assertTrue(trace.check_program)
            self.assertEqual(m.hits[f"loader.{mode}.{kind}.{slot}"], 1)
            self.assertEqual(m.program[0], (0x80040003 if msb else 0x100500a5)
                             if mode else 0x96338000)
            self.assertEqual(m.uo, (0xf7 if msb else 0xff) if mode else 0xfe)
            self.assertEqual(m.program[1:], c.program[1:])
            self.assertEqual(m.data, c.data)
        self.assertEqual(len(seen), 32)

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
        self.assertEqual({k for k in CORE | PORT | BOUNDARIES if not counts[k]}, set())
        self.assertEqual(counts["loader_wrap"], 1)
        self.assertEqual(counts["closed_reset"], 1)
        self.assertEqual(counts["close_put_full"], 1)
        self.assertEqual(counts["schedule_wrap"], 1)
        case = next(c for c in directed() if c.name == "close_put_full")
        case.inputs = [(2, 0)]*len(case.inputs)
        self.assertFalse(reference(case).model.hits["close_put_full"])

    def test_mixed_program_is_seeded_and_all_threads_make_progress(self):
        self.assertEqual(mixed(41), mixed(41))
        self.assertNotEqual(mixed(41).program, mixed(42).program)
        for seed in (1, 41, 631, 1017):
            m = reference(mixed(seed)).model
            self.assertGreaterEqual(min(retired_by_thread(m.hits)), 200)
            self.assertEqual(m.hits["issued"], m.hits["retired"])
            self.assertEqual(sum(retired_by_thread(m.hits)), m.hits["retired"])
            for cond in COND[:6]:
                for kind in ("sign", "equal", "adjacent", "upper_only", "imm8_high",
                             "reg.yes", "reg.no", "imm.yes", "imm.no"):
                    self.assertGreater(m.hits[f"{cond}.{kind}"], 0, (seed, cond, kind))

    def test_idle_retry_and_unreachable_instructions_do_not_count(self):
        program = IDLE.copy()
        program[0:3] = [wait(0, index=2), 0xf0000000, 0x70040005]
        trace = Trace(program, [0]*1024, observe=True)
        for _ in range(12):
            trace.step(0, 0)
        hits = trace.model.hits
        self.assertEqual((hits["wait_retry"], hits["retired"], hits["BEQ.imm.yes"]), (3, 0, 0))
        for _ in range(8):
            trace.step(4, 0)
        self.assertEqual((hits["issued"], hits["reserved"], hits["retired"]), (5, 1, 1))
        self.assertEqual(retired_by_thread(hits), [1, 0, 0, 0])

    def test_interleaved_visits_all_cancel_settings_after_restart(self):
        case = interleaved(77)
        m = reference(case).model
        self.assertEqual(m.pc, [248, 504, 760, 1016])
        self.assertGreaterEqual(min(m.hits[f"restarted.{t}"] for t in range(4)), 232)
        case.restart = False
        hits = reference(case).model.hits
        for i in range(32):
            for level in range(2):
                self.assertEqual(hits[f"cancel.source.{i}.{level}"], 1)

    def test_boundaries_are_sampled_during_execution(self):
        case = straight(17)
        self.assertEqual(reference(case).model.hits["pc.linear"], 4)
        case.inputs = case.inputs[:1024]
        self.assertFalse(reference(case).model.hits["pc.linear"])
        case = controls(17)
        self.assertTrue(reference(case).model.hits["cancel.reset"])
        case.restart = False
        self.assertFalse(reference(case).model.hits["cancel.reset"])
        m = reference(pin_conditions(17)).model
        for t in range(4):
            self.assertEqual(m.data[256*t+32], 0x1fe)  # TIME low with R7 in the future
        self.assertEqual(m.hits["cancel.not_ready"], 4)
        self.assertEqual((m.uio_oe, m.uo), (255, 255))

    def test_filter_history_requires_real_input_changes(self):
        case = filters(37)
        hits = reference(case).model.hits
        for bank in range(2):
            for length in (1, 2, 3):
                for result in ("reject", "accept"):
                    self.assertTrue(hits[f"filter.{bank}.{length}.{result}"])
        self.assertTrue(hits["filter.noise"])
        self.assertTrue(hits["filter.independent"])
        case.inputs = [(0, 0)]*len(case.inputs)
        self.assertFalse(reference(case).model.hits["filter.noise"])
        self.assertTrue(reference(resize_filter(37)).model.hits["filter.resize"])

    def test_missing_mutation_families_and_ambiguous_edits_are_errors(self):
        faults = mutations.core_faults() + mutations.boundary_faults()
        mutations.validate(faults, True)
        with self.assertRaisesRegex(ValueError, "time"):
            mutations.validate([f for f in faults if not f.name.startswith("time.")], True)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            mutations.validate(faults + faults[:1], True)
        all_faults = faults + mutations.port_faults()
        mutations.validate(all_faults, False)
        for rule in ("reset_due", "tx_closed", "rx_false"):
            with self.assertRaisesRegex(ValueError, rule):
                mutations.validate([f for f in all_faults if f.name != rule], False)
        with scratch() as directory:
            f = faults[0]
            (directory / f.file).write_text(f.before*2)
            with self.assertRaisesRegex(ValueError, "exactly one"):
                f.edit(directory)

    def test_port_priorities_drive_observable_events(self):
        for seed in (1, 17, 2001):
            m = reference(port_races(seed)).model
            self.assertEqual(m.hits["schedule.next_bit"], 4)
            for t in range(4):
                self.assertEqual(m.data[256*t+2:256*t+4], [4, 4])
            for event in ("release.reset", "release.uio", "release.uo_high", "release.uo_low"):
                self.assertGreaterEqual(m.hits[event], 4)
            m = reference(gated(seed)).model
            self.assertEqual(m.hits["gate.closed_flags"], 20)
            self.assertEqual(m.hits["gate.after_owed"], 20)
            for t in range(4):
                # No ABT after CTL. After CLEAR and PUT the word stays
                # buffered (BUSY and !TXE) until a fresh edge.
                self.assertEqual(m.data[256*t:256*t+20], [4, 0x24, 0x80, 0x80]*5)

    def test_port_cfg_scope_and_second_boot(self):
        case = rx_config(17)
        m = reference(case).model
        for i in range(9):
            # The next block starts with CTL. Six of nine words preserve
            # RXF, adding 6 * 2 passes * 4 threads to the eight probes.
            self.assertEqual(m.hits[f"full_cfg.{i}"], 8 + (48 if i == 6 else 0))
        for t in range(4):
            for j in range(18):
                arg = case.program[256*t+3+7*j] >> 22 & 15
                flags = 4 if arg in (5, 6, 8) else 12
                self.assertEqual(m.data[256*t+2*j:256*t+2*j+2], [flags, 13+t+28*j])
        case = port_restart(17)
        m = reference(case).model
        self.assertEqual(m.hits["port.restart"], 1)
        for t in range(4):
            self.assertEqual(m.data[256*t:256*t+3], [4, 0, 4])
            self.assertEqual(m.data[256*t+4], 12)
        case.restart = False
        self.assertFalse(reference(case).model.hits["port.restarted_flags"])

    def test_period_width_and_word_boundaries_are_observed(self):
        m = reference(long_periods(42)).model
        self.assertEqual(m.data[:4], [2]*4)
        self.assertEqual(m.data[8:12], [33, 34, 35, 36])
        for side in ("tx", "rx"):
            self.assertEqual(m.hits[f"{side}.4096"], 2)
            self.assertEqual(m.hits[f"{side}.256"], 4)
        m = reference(words(42)).model
        self.assertEqual(m.data[:4], [0x8003, 0xc001]*2)
        self.assertEqual(m.data[8:12], [0x402, 0x4020]*2)

    def test_timeout_scales_with_clocks_and_does_not_kill_a_mutant(self):
        trace = Trace(IDLE, [0]*1024)
        self.assertGreater(replay_timeout(500000), replay_timeout(1000))
        with patch("lockstep.invoke", side_effect=subprocess.TimeoutExpired("vvp", 181)) as invoke:
            with self.assertRaisesRegex(ReplayTimeout, "9 clocks exceeded 181s"):
                trace.compare("image", "fixture")
            self.assertEqual(invoke.call_args.kwargs["timeout"], replay_timeout(9))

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
