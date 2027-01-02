"""Self-tests of the comparison harness, independent of the project RTL."""

from collections import Counter
import shutil
import subprocess
import unittest
from unittest.mock import patch

import firmware
import mutations
from lockstep import (Mismatch, PinViolation, ReplayTimeout, Trace, cases, check_words, compile_rtl, project,
                      reference, replay_timeout, retired_by_thread, scratch)
from port_stimulus import (config_timing, gated, guards, long_periods, port_races,
                           port_restart, priorities, rx_config, words)
from stimulus import (BOUNDARIES, COND, CORE, IDLE, PORT, controls, core, directed, filters,
                      interleaved, loader_boundaries, mixed, open_drain_cases, page_paths, pin_conditions,
                      reset_loads, reset_pins, resize_filter,
                      straight, wait)


def pad(trace, n, pin):
    at = 6*(9+n)  # Eight reset samples and the first high sample precede clock zero.
    uo, oe, out = trace.records[at+3:at+6]
    bit = 1 << (pin & 7)
    if pin < 16 and not oe & bit:
        return 2
    return int(bool((uo if pin >= 16 else out) & bit))


class StimulusTest(unittest.TestCase):
    def test_all_od_writers_hold_zero_across_both_direction_changes(self):
        for c in open_drain_cases():
            trace = reference(c)
            source = c.name[3:]
            first = 19 if source in ("out", "wait") else 28
            spacing = 1 if source == "shift" else 4
            for k in range(8):
                bit = 1 << k
                for event in ("first", "sink", "release"):
                    self.assertTrue(trace.model.hits[f"od.{source}.{k}.{event}"])
                if k >= 4:
                    continue
                at = 9+first+k
                self.assertEqual(pad(trace, first+k-1, k+8), 1)
                self.assertFalse(trace.od_masks[at-1] & bit)
                self.assertEqual([pad(trace, first+k+j*spacing, k+8) for j in range(3)], [2, 0, 2])
                self.assertTrue(all(m & bit for m in trace.od_masks[at:]))
                for i in range(at+1, at+2*spacing+1):
                    out = trace.records[6*i+5] | trace.records[6*(i-1)+5]
                    oe = trace.records[6*i+4] | trace.records[6*(i-1)+4]
                    self.assertFalse(out & oe & bit)

    def test_reset_straddles_the_last_strobe_without_a_hold_violation(self):
        for c in reset_loads():
            before = c.name.endswith("_1")
            program = "program" in c.name
            edge = len(c.prelude)-3-int(before)
            self.assertEqual([u & 3 for u, _, _ in c.prelude[edge-1:edge+3]], [1, 3, 3, 3])
            self.assertEqual([v for _, _, v in c.prelude[edge-1:edge+3]], [True, before, False, False])
            trace = reference(c)
            self.assertTrue(trace.check_program)
            self.assertEqual(trace.model.program, [0x1005a55b if before and program else IDLE[0], *IDLE[1:]])
            self.assertEqual(trace.model.data, [0xa55b if before and not program else 0x5aa4]+[0x5aa4]*1023)

    def test_asynchronous_clamp_on_last_live_slot_does_not_mask_uo(self):
        for c in reset_pins():
            trace = reference(c)
            self.assertEqual(trace.stopped, c.name == "reset_stopped")
            # Records 27,28,29 correspond to clocks 18,19 and first reset.
            self.assertEqual([trace.records[6*i+3] for i in (27, 28, 29)], [0x5a, 0xa5, 255])
            self.assertEqual([trace.records[6*i+4] for i in (27, 28, 29)], [255, 0, 0])

    def test_all_page_pairs_and_full_link_are_observable_in_memory(self):
        hits = Counter()
        for case in page_paths():
            m = reference(case).model
            hits.update(m.hits)
            for t in range(4):
                b = t*256
                visits = m.data[b:b+49]
                self.assertEqual(visits[0], b+5)
                for start in (0, 16, 32):
                    pages = [pc >> 8 for pc in visits[start:start+17]]
                    self.assertEqual(set(zip(pages, pages[1:])),
                                     {(a, b) for a in range(4) for b in range(4)})
                if case.name == "pages":
                    # Each jump follows a three-instruction log and a MOV.
                    # The third tour has no link and must keep the last one.
                    links = m.data[b+129:b+177]
                    self.assertEqual(links[:32], [pc+5 for pc in visits[:32]])
                    self.assertEqual(links[32:], [visits[31]+5]*16)
                self.assertEqual(m.data[b+255], (b+256) % 1024)
        self.assertEqual(len([k for k in hits if k.startswith("path.")]), 12*4*4*4)
        self.assertFalse([k for k in BOUNDARIES if k.startswith("path.") and not hits[k]])

    def test_owned_pin_rejects_conflicting_levels_but_wait_still_shifts(self):
        hits = Counter()
        for case in guards():
            trace = reference(case)
            hits.update(trace.model.hits)
            for t in range(4):
                for j in range(12):
                    pin = 8+8*(j//6)+4*(j % 2)+t
                    level = 2 if j in (4, 5) else j % 2
                    start = 7+80*j
                    self.assertEqual([pad(trace, start+d, pin) for d in range(28, 68)], [level]*40)
                    if j in (2, 3, 8, 9):
                        self.assertEqual(pad(trace, start+69, pin), 1-level)
                    if j in (4, 5):
                        self.assertEqual(pad(trace, start+20, pin), j % 2)
                    address = 256*t+2*j
                    self.assertEqual(trace.model.data[address:address+2],
                                     [0xfffe, 0x7fff] if j % 2 == 0 else [0, 0])
        self.assertFalse([k for k in PORT if k.startswith("guard.") and not hits[k]])

    def test_priority_requires_both_ports_on_the_same_pin(self):
        case = priorities()
        keys = {k for k in PORT if k.startswith("priority.")}
        self.assertEqual(len(keys), 48)
        self.assertFalse(keys-reference(case).model.hits.keys())
        # Remove port 0. No pair involving 0 can still count.
        case.program[:256] = IDLE[:256]
        hits = reference(case).model.hits
        self.assertEqual(keys-hits.keys(), {k for k in keys if k.startswith("priority.0.")})

    def test_cfg_uses_old_setting_until_the_end_of_the_write_clock(self):
        case = config_timing()
        trace = reference(case)
        m = trace.model
        for p in range(4):
            writer = (p-1) % 4
            for j in range(18):
                n = 39+56*j+writer
                delta = j % 3-1
                pin = 16+p if j < 12 else 12+writer
                self.assertEqual(pad(trace, n+delta-1, pin), 0)
                if j < 12:
                    # f=2 -> 0 accepts at n+1 for all three arrivals.
                    # f=0 -> 2 delays only the edge arriving after n.
                    delay = (1, 1, 1, -1, 0, 3)[j % 6]
                    self.assertEqual(m.data[256*p+j], n+delay)
                    self.assertEqual(pad(trace, n+delta, pin), 1)
                else:
                    self.assertEqual(pad(trace, n+delta, pin), (2, 2, 1, 1, 1, 2)[j % 6])
                self.assertEqual(m.data[256*p+64+j], 12)
        keys = {k for k in PORT if k.startswith("cfg.")}
        self.assertEqual(len(keys), 72)
        self.assertFalse(keys-m.hits.keys())
        case.inputs = [(0, 0)]*len(case.inputs)
        self.assertEqual(keys-reference(case).model.hits.keys(),
                         {k for k in keys if not k.startswith("cfg.2.")})

    def test_serial_wrap_is_checked_before_the_first_store(self):
        case = core(1, load=True)
        trace = reference(case)
        self.assertEqual(trace.after_wrap-trace.before_wrap, 32*4)
        self.assertEqual(trace.initial[0] ^ case.program[0], 0xffffffff)
        self.assertEqual(trace.initial[1:], case.program[1:])
        self.assertNotIn(case.program[0] & 65535, case.data)
        self.assertNotEqual(trace.model.data[0], case.data[0])
        cycles = len(trace.records)//6
        with (patch("lockstep.invoke", return_value=f"COMPLETE {cycles} {cycles}"),
              patch("lockstep.check_words") as check):
            trace.compare("fixture", "serial")
        checks = {call.args[0].name: call.args[1] for call in check.call_args_list}
        self.assertEqual(checks["before.prog"], trace.initial)
        self.assertEqual(checks["after.prog"], case.program)
        for name in ("before.mem", "after.mem"):
            self.assertEqual(checks[name], case.data)
        self.assertEqual(checks["result.mem"], trace.model.data)

    def test_every_serial_data_bit_has_both_levels_before_execution(self):
        for seed in (1, 2, 42, 65537):
            c = core(seed, load=True)
            self.assertEqual(len(set(c.data)), 1024)
            self.assertNotIn(c.program[0] & 65535, c.data)
            for bit in range(16):
                self.assertEqual({v >> bit & 1 for v in c.data}, {0, 1}, (seed, bit))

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
        loads = {}
        for _, case in cases([1]):
            trace = reference(case)
            counts.update(trace.model.hits)
            if case.serial:
                loads[case.ui7] = trace
        self.assertEqual({k for k in CORE | PORT | BOUNDARIES if not counts[k]}, set())
        self.assertEqual(counts["loader_wrap"], 3)
        self.assertEqual(set(loads), {"low", "high", "toggle"})
        base = loads["low"]
        for mode, trace in loads.items():
            end = 12+2049*32*4+5
            ui = trace.records[1:6*end:6]
            self.assertEqual(ui[:12], bytes([128])*12)
            levels = [v >> 7 for v in ui[12:]]
            if mode == "toggle":
                self.assertEqual({(v, i % 4) for i, v in enumerate(levels) if i and v != levels[i-1]},
                                 {(v, i) for v in (0, 1) for i in range(4)})
            else:
                self.assertEqual(set(levels), {int(mode == "high")})
            self.assertEqual(bytes(v & 127 for v in ui), bytes(v & 127 for v in base.records[1:6*end:6]))
            self.assertEqual(trace.records[6*end:], base.records[6*end:])
            self.assertEqual(trace.model.program, base.model.program)
            self.assertEqual(trace.model.data, base.model.data)
            self.assertEqual(trace.model.regs, base.model.regs)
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

    def test_safety_edits_target_both_sides_of_reset_and_each_od_writer(self):
        for no_ports in (False, True):
            faults = mutations.safety_faults(no_ports)
            expected = {"reset_stopped", "reset_between", "od_out", "od_wait"}
            expected.update(f"rst_load_{bank}_{prior}" for bank in ("program", "data") for prior in (0, 1))
            if not no_ports:
                expected.update(("od_shift", "od_sched"))
            covered = {f.case for f in faults}
            self.assertTrue(expected <= covered)
            self.assertTrue(any(c.startswith("rst_ST_") and c.endswith("_1") for c in covered))
            self.assertEqual(len({(f.file, f.before, f.after) for f in faults}), len(faults))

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
    def fixture(self, work, assignment, out="8'bxxxxxxxx"):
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
    assign uio_out = {out};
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
            self.assertEqual(trace.compare(image, "idle", "regs"), 15)
            image = self.fixture(work, "assign uio_oe = (ui_in == 55) ? 8'bx : 0;")
            with self.assertRaisesRegex(Mismatch, "clock=3 .*t=0 pc=0 insn=80040000.*RTL"):
                trace.compare(image, "bad")
            image = self.fixture(work, "assign uio_oe = ui_in == 55;")
            trace.records[12*6+4] = 1
            with self.assertRaisesRegex(Mismatch, "RTL .*out=xxxxxxxx"):
                trace.compare(image, "drive")

    def test_old_and_new_od_levels_are_checked_even_when_released(self):
        program = IDLE.copy()
        program[:4] = [0xa0840101, wait(4), wait(3), wait(4)]
        trace = Trace(program, [0]*1024)
        for n in range(24):
            # Fixture represents the pins at the beginning of clock n.
            trace.step(int(8 <= n < 12 or n >= 16), int(12 <= n < 16))
        with scratch() as work:
            for out in ("ui_in", "ui_in[0] ? 8'bx : 8'b0", "8'b0"):
                image = self.fixture(work, "assign uio_oe = uio_in;", out)
                if out == "8'b0":
                    self.assertEqual(trace.compare(image, "OD"), 33)
                else:
                    with self.assertRaises(PinViolation) as failure:
                        trace.compare(image, "OD")
                    self.assertEqual(set(failure.exception.issues), {"od_level", "od_mix"})

    def test_oe_before_clock_during_stop_and_on_reset_release(self):
        trace = Trace(IDLE, [0]*1024)
        trace.stopped = True
        for n in range(32):
            trace.step(0, 0, n < 8 or n >= 16)
        with scratch() as work:
            for rule, expr in (("powerup", "edge_count == 0 ? 8'bx : 0"),
                               ("assertion", "edge_count == 17 && !rst_n && !clk"),
                               ("held", "edge_count == 20 && !rst_n"),
                               ("release", "edge_count == 25 && rst_n && !clk")):
                image = self.fixture(work, f"""integer edge_count = 0;
                    always @(posedge clk) edge_count <= edge_count + 1;
                    assign uio_oe = {expr};""")
                with self.assertRaisesRegex(PinViolation, rule):
                    trace.compare(image, "OE")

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
