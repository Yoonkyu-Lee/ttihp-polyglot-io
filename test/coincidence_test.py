"""Hand calculations from Reset and loading, Exact clocks, Transmit and Receive."""

from collections import Counter
from contextlib import redirect_stdout
from io import StringIO
from itertools import combinations, product
import unittest
from unittest.mock import Mock, patch

import auto_mutations as auto
from coincidence import collisions, open_rx, scheduled_bits
from events import EVENTS, IMPOSSIBLE, PAIRS, observe, pair
from lockstep import Mismatch, reference
from model import UNKNOWN
from mutations import EQUIVALENT, coincidence_faults
from stimulus import IDLE, Observed, cfg, reset_writes, sched


class CoincidenceTest(unittest.TestCase):
    def test_only_memory_survives_and_the_first_reset_slot_does_not_execute(self):
        seen = set()
        for case in reset_writes():
            _, op, t, delta = case.name.split("_")
            t, delta = int(t), int(delta)
            seen.add((op, t, delta))
            with self.subTest(op=op, thread=t, reset_minus_write=delta):
                m = reference(case).model
                expected = 0x55 if op == "ST" and delta > 0 else 0x81+t
                self.assertEqual(m.data[t], expected)
                self.assertEqual(m.uo, expected if op == "ST" else 255)
                self.assertEqual(m.hits[op], int(delta > 0) + int(op == "MOV"))
                self.assertEqual(m.hits[f"reset.{op}.{t}"], int(delta == 0))
                if op != "ST":
                    self.assertEqual(m.regs, [[UNKNOWN]*8]*4)
        self.assertEqual(seen, set(product(("MOV", "LD", "ST"), range(4), range(-1, 3))))

    def test_schedule_does_not_insert_a_bit_or_change_any_subsequent_deadline(self):
        for external in (False, True):
            trace = reference(scheduled_bits(external))
            h = trace.model.hits
            self.assertEqual((h[pair("due", "tx.shift")], h[pair("due", "tx.wait")]), (12, 48))
            # First bit at 20+t. Each 64-clock block has eight 5-clock bits.
            for j, (v, delta) in enumerate(product(range(3), range(-2, 3))):
                for t in range(4):
                    word = "10010110" if (j+t) % 2 else "01101001"
                    if v == 1:
                        word = "".join("1" if x == "0" else "0" for x in word)
                    expected = "".join(x*5 for x in word)
                    # A scheduled value persists until the next drive.
                    start = 10+delta
                    stop = (start//5+1)*5
                    expected = expected[:start]+"01z"[v]*(stop-start)+expected[stop:]
                    offset = 6*(9+20+t+64*j)
                    samples = trace.records[offset:offset+6*40]
                    actual = "".join(str(out >> t & 1) if oe >> t & 1 else "z"
                                     for oe, out in zip(samples[4::6], samples[5::6]))
                    self.assertEqual(actual, expected, (external, t, v, delta))

    def test_open_uses_the_current_level_for_start_and_external_sample(self):
        m = reference(open_rx()).model
        self.assertEqual(m.hits[pair("open", "rx.start")], 4)
        self.assertEqual(m.hits[pair("open", "rx.external")], 4)
        for t in range(4):
            for j, (external, delta) in enumerate(product((False, True), range(-2, 3))):
                gate = 27+t+60*j
                address = 256*t+3*j
                # ABT and TXE stay set. A premature external edge leaves
                # only the later edge's stamp, never a complete word.
                stamp = gate+delta+10 if external else gate+delta if delta >= 0 else 0
                expected = [0x4c if delta >= 0 else 0x44, stamp, int(delta >= 0)]
                self.assertEqual(m.data[address:address+3], expected, (t, external, delta))

    def test_every_pair_has_a_witness_or_a_structural_exclusion(self):
        all_pairs = {pair(a, b) for a, b in combinations(EVENTS, 2)}
        self.assertEqual(len(all_pairs), 406)
        self.assertEqual(PAIRS | IMPOSSIBLE.keys(), all_pairs)
        self.assertFalse(PAIRS & IMPOSSIBLE.keys())
        self.assertTrue(all(IMPOSSIBLE.values()))
        hits = Counter()
        for c in (*collisions(), scheduled_bits(True)):
            hits.update(reference(c).model.hits)
        self.assertEqual(PAIRS - hits.keys(), set())
        with self.assertRaisesRegex(AssertionError, "one instruction"):
            observe(hits, ["GET", "PUT"])

    def test_pairs_never_cross_ports_clocks_or_reset_priority(self):
        program = IDLE.copy()
        # Port 0 is due in clock 16, when port 1 writes CFG. Port 0
        # writes CFG one clock earlier. Neither is a same-port collision.
        program[:4] = [cfg(4, 0x8000), sched(16, 1), cfg(3, 0), cfg(3, 0)]
        program[259] = cfg(4, 0x8000)
        m = Observed(program, [])
        for _ in range(17):
            m.step()
        self.assertEqual(m.hits["schedule_high"], 1)
        self.assertFalse(m.hits[pair("CFG", "due")])
        program[1] = sched(15, 1)
        m = Observed(program, [])
        for _ in range(15):
            m.step()
        m.step(rst_n=False)
        self.assertEqual(m.hits[pair("reset", "due")], 1)
        self.assertEqual(m.hits[pair("reset", "CFG")], 1)
        self.assertFalse(m.hits[pair("CFG", "due")])
        self.assertFalse(m.hits["schedule_high"])
        m = Observed(program, [])
        for _ in range(16):
            m.step()
        self.assertEqual(m.hits[pair("CFG", "due")], 1)

    def test_each_boundary_has_independent_edits(self):
        faults = coincidence_faults()
        self.assertEqual(set(EQUIVALENT), {"reset.write", "reset.drain"})
        self.assertTrue(all(EQUIVALENT.values()))
        self.assertEqual(Counter(f.name.split(".")[0] for f in faults),
                         {"reset": 3, "sched": 3, "open": 3})
        self.assertEqual(len({(f.file, f.before, f.after) for f in faults}), len(faults))

    def test_inactive_port_and_wrapped_command_history(self):
        program = IDLE.copy()
        program[:2] = [cfg(6, 0), cfg(4, 0xa800)]
        m = Observed(program, [])
        for _ in range(8):
            m.step()
        self.assertEqual(m.hits[pair("reset.tx", "reset.rx")], 1)
        # An edge one counter revolution later cannot meet the old TX write.
        for _ in range(65534):
            m.step()
        m.step(1)
        m.step(1)
        self.assertEqual(m.hits["tx_empty"], 1)
        self.assertFalse(m.hits[pair("CFG", "tx.edge")])
        m = Observed(program, [])
        for _ in range(3):
            m.step()
        m.step(rst_n=False)
        self.assertEqual(m.hits[pair("reset", "CFG")], 1)
        self.assertFalse(m.hits[pair("reset.tx", "reset.rx")])

    def test_dirty_baseline_cannot_count_as_a_detection_or_pass_the_campaign(self):
        good, bad = Mock(records=b"123456"), Mock(records=b"123456")
        bad.compare.side_effect = Mismatch("original differs")
        cases = [(1, Mock()), (1, Mock())]
        cases[0][1].name, cases[1][1].name = "a", "b"
        with (patch.object(auto, "sources", return_value=("fixture", None, {"m.v": ["wire y = a & b;"]})),
              patch.object(auto, "compile_rtl"), patch.object(auto, "cases", return_value=cases),
              patch.object(auto, "reference", side_effect=[good, bad]),
              patch.object(auto, "run_edit", return_value=("detected", "")) as edit,
              redirect_stdout(StringIO()) as log):
            self.assertEqual(auto.campaign("HEAD", 1, None, 2), 1)
            self.assertIn("BASELINE FAIL original differs", log.getvalue())
            self.assertTrue(edit.called)
            for args, _ in edit.call_args_list:
                self.assertEqual(args[3], [("a", good)])
