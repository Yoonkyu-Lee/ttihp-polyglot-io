"""Mutation policy and boundary vectors, independent of the current source revision."""

from contextlib import redirect_stdout
from io import StringIO
import unittest
from unittest.mock import Mock, patch

import auto_mutations as auto
from lockstep import Mismatch, ReplayTimeout, reference
from port_stimulus import (cross, gate_history, inactive, port_restart, routing, sticky,
                           top_period, turnaround)
from stimulus import IDLE, directed, loader_edges, wait_edges


class GenerationTest(unittest.TestCase):
    def test_file_filter_cannot_drop_a_misspelled_source(self):
        lines = {"loader.v": ["wire last = fire & ~rst;\n"], "other.v": ["wire n = a + b;\n"]}
        case, trace = Mock(), Mock()
        case.name = "serial_high"
        with (patch.object(auto, "sources", return_value=("fixture", None, lines)),
              patch.object(auto, "compile_rtl"), patch.object(auto, "reference", return_value=trace),
              patch.object(auto, "cases", return_value=[(1, case)]),
              patch.object(auto, "run_edit", return_value=("detected", "pins")) as run,
              redirect_stdout(StringIO())):
            trace.records = bytes(6)
            with self.assertRaisesRegex(ValueError, "missing.v"):
                auto.campaign("HEAD", 1, None, 1, ["loader.v", "missing.v"])
            self.assertEqual(auto.campaign("HEAD", 1, None, 1, ["loader.v"]), 0)
            self.assertEqual([c.args[0] for c in run.call_args_list],
                             list(auto.edits("loader.v", lines["loader.v"][0])))

    def test_async_reset_event_is_distinct_from_reset_condition_and_data_mask(self):
        rtl = """always @(posedge clk or negedge rst_n)
  if (!rst_n) oe <= 8'h00;
  else if (rst) oe <= 8'h00;
  else oe <= drive;
wire last = strobe & (count[4:0] == 5'd31) & ~rst;
assign level = value & ~od;
"""
        edits = list(auto.edits("pins.v", rtl))
        sites = {(e.line, e.rule, e.before, e.after) for e in edits}
        self.assertIn((1, "sensitivity", "or negedge rst_n", ""), sites)
        self.assertIn((1, "polarity", "negedge", "posedge"), sites)
        self.assertIn((2, "invert", "!", ""), sites)
        self.assertIn((3, "invert", "rst", "!rst"), sites)
        self.assertIn((5, "omit", "~rst", "1'b1"), sites)
        self.assertIn((6, "invert", "~", ""), sites)
        self.assertFalse(any("posedge clk" in e.before for e in edits))

    def test_one_site_at_a_time_and_comments_do_not_move_offsets(self):
        rtl = """// a == b
module demo;
  input wire [7:0] a;
  reg [7:0] data;
  localparam [1:0] FOO = 2'd0,
                   BAR = 2'd1;
  /* a <= 1'b0;
     */ wire fire = active & ~full; // active & ~full
  always @(posedge clk) if (fire) data <= data + 8'd1;
  assign out = data[5:0];
  ram r(.A_BIST_DIN(32'd0), .A_BIST_MEN(1'b0), .A_WEN(fire));
endmodule
"""
        changes = list(auto.edits("demo.v", rtl))
        self.assertEqual({e.line for e in changes}, {8, 9, 10})
        results = [e.apply(rtl.splitlines(True)) for e in changes]
        self.assertEqual(len(set(results)), len(changes))
        self.assertEqual(len({e.key for e in changes}), len(changes))
        for changed in results:
            self.assertEqual(sum(a != b for a, b in zip(rtl.splitlines(), changed.splitlines())), 1)
            self.assertIn("// active & ~full", changed)
            self.assertIn("reg [7:0] data;", changed)
        self.assertIn(rtl.replace("data <= data + 8'd1;", ";"), results)
        self.assertIn(rtl.replace("data[5:0]", "data[4:0]"), results)
        self.assertIn(rtl.replace("active & ~full;", "active & 1'b1;"), results)
        with self.assertRaises(ValueError):
            changes[0].apply([""]*11)

    def test_index_select_and_peer_edits_are_distinct(self):
        rtl = ("wire [4:0] gate;\nwire [31:0] cur, was;\n"
               "assign y = cur[gate] ? was[gate] : bus[6*thread+:6];\n")
        edits = list(auto.edits("port.v", rtl))
        self.assertEqual({e.line for e in edits}, {3})
        self.assertIn(("cur", "was"), {(e.before, e.after) for e in edits})
        self.assertIn("[0+:6]", {e.after for e in edits})
        self.assertIn("[gate[3:0]]", {e.after for e in edits})

    def test_only_mismatches_and_explicit_sram_assertions_are_detections(self):
        edit = auto.Edit("m.v", 1, 0, "operator", "+", "-")
        for error, kind in [(Mismatch("pins"), "detected"), (auto.SRAMViolation("tie"), "assertion"),
                            (ReplayTimeout("late"), "timeout"), (None, "survived")]:
            trace = Mock(records=b"123456")
            trace.compare.side_effect = error
            with patch.object(auto, "compile_rtl"):
                result, _ = auto.run_edit(edit, None, {"m.v": ["+"]}, [("a", trace)], None,
                                          auto.time.monotonic()+5)
                self.assertEqual(result, kind)
        with patch.object(auto, "compile_rtl", side_effect=RuntimeError("bad syntax")):
            result, _ = auto.run_edit(edit, None, {"m.v": ["+"]}, [], None, auto.time.monotonic()+5)
            self.assertEqual(result, "compile")

    def test_unclassified_survivor_fails_even_if_another_edit_is_detected(self):
        rtl = "wire y = x & z;\n"
        first = next(auto.edits("m.v", rtl))
        trace = Mock(records=b"123456")
        case = Mock()
        case.name = "serial"

        def evaluate(edit, *args):
            return ("survived" if edit == first else "detected"), ""

        with (patch.object(auto, "sources", return_value=("fixture", None, {"m.v": [rtl]})),
              patch.object(auto, "compile_rtl"), patch.object(auto, "reference", return_value=trace),
              patch.object(auto, "cases", return_value=[(1, case)]),
              patch.object(auto, "run_edit", side_effect=evaluate), redirect_stdout(StringIO())):
            self.assertEqual(auto.campaign("HEAD", 1, None, 2), 1)
            with patch.dict(auto.EQUIVALENT, {"fixture": {first.key: "fixture reason"}}):
                self.assertEqual(auto.campaign("HEAD", 1, None, 2), 0)


class BoundaryTest(unittest.TestCase):
    def test_receive_data_changes_between_samples(self):
        case = next(c for c in directed() if c.name == "between_edges")
        self.assertEqual(reference(case).model.uo, 0)
        case.inputs[18] = (3, 0)  # Move the pulse onto the second rising edge.
        self.assertEqual(reference(case).model.uo, 2)

    def test_partial_reload_does_not_commit_word_10(self):
        case = loader_edges(7)
        m = reference(case).model
        self.assertEqual(m.program[:3], [0x96339000, 0x98334800, 0x80040002])
        self.assertNotEqual(m.program[8], IDLE[8])
        self.assertEqual(m.program[9:], IDLE[9:])
        self.assertEqual(m.data, case.data)

    def test_actions_stall_and_all_owner_pairs_contend(self):
        m = reference(wait_edges(42)).model
        self.assertEqual(m.hits["retired"], 120)
        self.assertGreater(m.hits["wait_retry"], 100)
        self.assertEqual(reference(routing(1)).model.hits["owner_conflict"], 12)
        m = reference(cross(1)).model
        self.assertEqual(m.data[:8], [5, 12, 5, 12, 88, 89, 90, 91])
        self.assertEqual(reference(turnaround(1)).model.data[:3], [12, 24, 68])

    def test_timer_gate_history_and_disabled_sources(self):
        m = reference(gate_history(1)).model
        self.assertEqual(m.data[:6:2], [100, 100, 108])
        self.assertEqual(m.data[24:31], [108, 108, 124, 4, 4, 12, 12])
        m = reference(inactive(1)).model
        for t in range(4):
            self.assertEqual(m.data[256*t:256*t+4], [4, 0, 4, 0])
            self.assertEqual(m.data[256*t+24:256*t+32], [0]*8)

    def test_all_clear_combinations_and_default_period_after_reset(self):
        flags = [60, 28, 36, 4, 12, 12, 4, 4]
        m = reference(sticky(5)).model
        boot = reference(port_restart(5)).model
        for t in range(4):
            self.assertEqual(m.data[256*t:256*t+8], flags[t:]+flags[:t])
            self.assertEqual(boot.data[256*t+5], 3)

    def test_high_period_and_timestamp_bits_survive(self):
        m = reference(top_period(1)).model
        # GET first succeeds in its own slot strictly after the last sample.
        self.assertEqual(m.data[:4], [1]*4)
        self.assertEqual(m.data[4:8], [49195, 49200, 32813, 14])
        self.assertEqual(m.data[8:12], [33, 34, 35, 32770])
