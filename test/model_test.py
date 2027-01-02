"""Hand-encoded vectors and end-of-clock observations from docs/isa.md."""

import unittest

from model import Model, ResetSync, UNKNOWN, Undefined


IDLE = [0x80040000 | i for i in range(1024)]
NOP = 0xf0000000
GET = 0xa0030000
CLR_FLAGS = 0xa2430000
CLR_TX = 0xa0c30000
CLR_RX = 0xa1430000


def chip(*code):
    m = Model(IDLE)
    m.load(code)
    return m


def through(m, n, ui=0, uio=0):
    for _ in range(n + 1 - m.now):
        m.step(ui, uio)
    return m.uo, m.uio_out, m.uio_oe


def cfg(arg, value):
    return 0xa0040000 | arg << 22 | value


def put(n, value):
    return 0xa0050000 | (n - 1) << 22 | value


def sched(time, value):
    return 0xa0060000 | value << 22 | time


def wait(act=0, index=25, level=1, pin=8, cancel=None):
    return (0x90000000 | act << 25 | index << 17 | level << 16 | pin << 11
            | (0 if cancel is None else 1024 | cancel))


class ResetTest(unittest.TestCase):
    def test_raw_reset_releases_without_an_edge_but_last_live_clock_executes(self):
        m = chip(0x1005005a, 0x6000ff00, 0x6000ff01, 0x100500a5, 0x6000ff01)
        sync = ResetSync(m)
        self.assertEqual(sync.pins(False)[2], 0)
        for _ in range(8):
            sync.step(0, 0, False)
        self.assertEqual(sync.pins(True)[2], 0)
        for _ in range(20):
            sync.step(0, 0, True)
        self.assertEqual(sync.pins(True), (0x5a, 0x5a, 255))
        for _ in range(5):  # No edges while the clock is stopped.
            self.assertEqual(sync.pins(False), (0x5a, 0x5a, 0))
            self.assertEqual((m.now, m.pc[0], m.regs[0][0]), (19, 4, 0xa5))
        self.assertEqual(sync.step(0, 0, False), (0xa5, 0x5a, 0))
        self.assertEqual((m.now, m.pc[0]), (20, 5))
        for _ in range(7):
            self.assertEqual(sync.step(0, 0, False), (255, 0, 0))
        self.assertEqual(sync.pins(True)[2], 0)
        self.assertEqual(sync.step(0, 0, True)[2], 0)
        self.assertEqual(m.now, 0)
        self.assertEqual([sync.step(0, 0, True)[2] for _ in range(8)], [0]*7+[255])

    def test_pending_store_and_last_serial_bit_at_first_logical_reset(self):
        for before in (False, True):
            with self.subTest(before=before):
                m = chip(0x10050000, 0x1205beef, 0x4008001f)
                m.data[31] = 0x1234
                through(m, 10)
                m.step(rst_n=before)
                m.step(rst_n=False)
                self.assertEqual(m.data[31], 0xbeef if before else 0x1234)
                for address in (31, 1024+31):
                    m.reset()
                    m.loading = True
                    m.load_address, m.load_bits, m.load_word = address, 31, 0x789abcde
                    m.sync = 3
                    m.step(3, 0, before)
                    m.step(3, 0, False)
                    self.assertEqual(m.program[31], 0xf13579bd if before else IDLE[31])
                    self.assertEqual(m.data[31], 0x79bd if before and address > 1023 else
                                     0xbeef if before else 0x1234)

    def test_no_rising_edge_when_strobe_spans_reset(self):
        m = Model()
        for _ in range(8):
            m.step(131, 0, False)
        through(m, 5, 131)
        self.assertEqual(m.load_bits, 0)
        for ui in (1, 1, 3, 3, 1):
            m.step(ui)
        self.assertEqual((m.load_bits, m.load_word), (1, 1))

    def test_serial_word_2048_replaces_program_zero(self):
        m = Model()
        through(m, 3, 128)
        program = [0x12345678, 0x87654321] + [0x80040000+i for i in range(2, 1024)]
        data = [0x4000+i for i in range(1024)]
        for word in program + [0xcafe0000 | v for v in data] + [0xabcdef01]:
            for k in reversed(range(32)):
                b = word >> k & 1
                for ui in (b, b | 2, b | 2, b):
                    m.step(ui)
            if word == 0xcafe43ff:
                self.assertEqual(m.load_address, 0)
                self.assertEqual(m.program, program)
                self.assertEqual(m.data, data)
        self.assertEqual(m.load_address, 1)
        self.assertEqual(m.program, [0xabcdef01, *program[1:]])
        self.assertEqual(m.data, data)

    def test_reset_outputs_config_and_registers_preserves_only_memory(self):
        m = chip(0x1005007a, wait(3), wait(3, pin=16), cfg(2, 0xffff), cfg(4, 0x8000))
        m.data[991] = 0x1234
        self.assertEqual(through(m, 19), (254, 0, 1))
        self.assertEqual(m.regs[0][0], 122)
        for t in range(4):
            m.regs[t][:] = [t*8+i for i in range(8)]
        for _ in range(8):
            self.assertEqual(m.step(0, 0, False), (255, 0, 0))
            self.assertEqual(m.regs, [[UNKNOWN]*8]*4)
        self.assertEqual((m.now, m.od, m.ports[0].tx, m.ports[0].flags), (0, 0, 0, 4))
        self.assertEqual((m.data[991], m.program[0]), (0x1234, 0x1005007a))

    def test_pre_reset_register_cannot_feed_pins_memory_or_control_flow(self):
        for op, use in ((0x60000101, "pin 16"), (0x32000000, "load address"),
                        (0x40080000, "store address"), (0x40400000, "store data"),
                        (0x70040004, "branch")):
            with self.subTest(use=use):
                m = chip(0x12050000, op)  # Only r1 is written on the second boot.
                m.regs[0][0] = 0
                m.data[0] = 0x1234
                m.step(rst_n=False)
                with self.assertRaisesRegex(Undefined, use):
                    through(m, 7)
                self.assertEqual(m.data[0], 0x1234)

    def test_first_rising_strobe_at_zero_shifts_exactly_once(self):
        for edge in (-1, 0, 1, 2):
            m = Model()
            for n in range(-8, 6):
                m.step(129 | (2 if edge <= n+1 < edge+2 else 0), 0, n >= 0)
                if n >= 0:
                    expected = int(0 <= edge <= n)
                    self.assertEqual((m.load_bits, m.load_word), (expected, expected), (edge, n))

    def test_serial_msb_boundary_low_half_and_restart(self):
        m = Model()
        for _ in range(8):
            m.step(128, 0, False)
        through(m, 3, 128)
        for word in [0x1005cafe] + [0] * 1022 + [0x98765432, 0x1234abcd]:
            for k in reversed(range(32)):
                bit = word >> k & 1
                for ui in (bit, bit | 2, bit | 2, bit):
                    m.step(ui)
        self.assertEqual((m.program[0], m.program[1023], m.data[:2]),
                         (0x1005cafe, 0x98765432, [0xabcd, UNKNOWN]))
        self.assertEqual(m.pc, [0, 256, 512, 768])
        for _ in range(8):
            m.step(0, 0, False)
        through(m, 3)
        self.assertEqual(m.regs[0][0], 0xcafe)
        m.step(131)
        m.step(131)
        self.assertFalse(m.loading)
        self.assertEqual(m.level, 131)

    def test_partial_load_does_not_write(self):
        m = chip()
        through(m, 4, 128)
        m.step(131)
        m.step(131)
        m.step(0, 0, False)
        self.assertEqual(m.program[0], IDLE[0])

    def test_direct_load_copy_and_sizes(self):
        image = [0x12345678]
        m = Model(image, image)
        image[0] = 0
        self.assertEqual((m.program[0], m.data[0]), (0x12345678, 0x5678))
        with self.assertRaises(ValueError):
            m.load([0] * 1025)
        with self.assertRaises(ValueError):
            m.load([], [0] * 1025)


class CoreTest(unittest.TestCase):
    def test_slots_and_thread_local_registers(self):
        m = chip()
        for start in m.pc:
            m.program[start:start+2] = [0x50000002, 0x52000005]
        through(m, 2)
        self.assertEqual(m.pc, [0, 256, 512, 768])
        through(m, 10)
        self.assertEqual([r[:2] for r in m.regs], [[3, 0], [4, 1], [5, 2], [6, 3]])

    def test_alu_register_and_immediate(self):
        for op, a, b, expected in [
            (0, 65535, 3, 2), (1, 2, 3, 65535), (2, 0xc5, 0x53, 0x41),
            (3, 0xc5, 0x53, 0xd7), (4, 0xc5, 0x53, 0x96), (5, UNKNOWN, 0xabcd, 0xabcd),
            (6, 0x8003, 17, 6), (7, 0x8010, 20, 0x801),
            (8, 0x8003, 0x1021, 0x1027), (8, 3, 0x1021, 6),
            (9, 5, 0x8408, 0x840a), (9, 4, 0x8408, 2), (10, UNKNOWN, 0x8003, 0xc001),
        ]:
            for operand in (0x40000 | b, 0x100000 | 0xdead):
                with self.subTest(op=op, operand=operand):
                    m = chip(op // 4 << 28 | 0x02400000 | op % 4 << 16 | operand)
                    m.regs[0][1:3] = [a, b]
                    through(m, 3)
                    self.assertEqual(m.regs[0][1], expected)

    def test_store_and_load_next_thread_modulo(self):
        m = chip(0x400c0005)
        m.regs[0][:2] = [1021, 0x9abc]
        m.regs[1][0] = 1
        m.program[256] = 0x32000001
        through(m, 4)
        self.assertEqual((m.data[2], m.regs[1][1]), (0x9abc, 0x9abc))

    def test_branches_unsigned_and_imm8(self):
        for cond, taken, missed in [(0, 255, 254), (1, 254, 255), (2, 2, 0xffff),
                                    (3, 0xffff, 1), (4, 1, 256), (5, 256, 1)]:
            for b in (0x40000 | 255 << 10, 1 << 19):
                for a, dest in [(taken, 992), (missed, 1)]:
                    m = chip(0x70000000 | cond << 25 | b | 992)
                    m.regs[0][:2] = [a, 255]
                    through(m, 3)
                    self.assertEqual(m.pc[0], dest)

    def test_jmp_link_alias_and_pc_wrap(self):
        m = chip(0x80020000)
        m.regs[0][0] = 0xafff
        m.program[1023] = 0x8206000a
        through(m, 3)
        self.assertEqual((m.pc[0], m.regs[0][0]), (1023, 1))
        through(m, 7)
        self.assertEqual((m.pc[0], m.regs[0][1]), (10, 0))

    def test_bpin_time_signed_wrap_one_and_flags(self):
        for index, deadline, level in [(24, 4, 0), (24, 3, 1), (24, 0xffff, 1),
                                       (24, 32771, 0), (25, 0, 1), (26, 0, 1),
                                       (27, 0, 0), (28, 0, 0), (29, 0, 0),
                                       (30, 0, 0), (31, 0, 0)]:
            m = chip(0x7c00002a | index << 17 | level << 16)
            m.regs[0][7] = deadline
            through(m, 3)
            self.assertEqual(m.pc[0], 42)

    def test_reserved_and_unused_fields(self):
        m = chip(0x20030000, 0x50000006, 0x50000007, 0x6000ff03, 0x7e000000,
                 cfg(9, 0xffff), cfg(4, 0x8000), sched(111, 3), NOP, 0x51fffffc)
        through(m, 39)
        self.assertEqual((m.pc[0], m.regs[0][0], m.ports[0].busy), (10, 4, False))

    def test_wait_poll_action_only_once(self):
        m = chip(wait(3, 1), wait(4), wait(5))
        self.assertEqual(through(m, 5), (255, 0, 0))
        self.assertEqual(m.pc[0], 0)
        self.assertEqual(m.step(2), (255, 0, 0))
        self.assertEqual(m.step(2), (255, 0, 1))
        self.assertEqual(through(m, 11), (255, 1, 1))
        self.assertEqual(through(m, 15)[2], 0)

    def test_wait_cancel_even_if_ready_and_no_shift(self):
        for index in [25, 24, 2]:
            m = chip(cfg(3, 0x21), wait(6, index, cancel=31))
            through(m, 7, 2)
            self.assertEqual((m.pc[0], m.regs[0][0], m.uio_oe), (31, UNKNOWN, 0))

    def test_wait_shift_both_ways(self):
        for act, expected, level in [(1, 7, 0), (2, 0xc001, 0), (6, 6, 1), (7, 0x4001, 1)]:
            m = chip(wait(act, pin=25 if act < 3 else 8))
            m.regs[0][0] = 0x8003
            through(m, 3)
            self.assertEqual((m.regs[0][0], m.uio_out, m.uio_oe), (expected, level, level))

    def test_unknown_fetch_branch_jump_and_time(self):
        for m in (Model(), chip(0x70040001), chip(0x80000000), chip(wait(0, 24))):
            with self.assertRaises(Undefined):
                through(m, 3)

    def test_unknown_load_store_and_masked_bits(self):
        m = chip(0x10050000, 0x32000000, 0x40080001, 0x024600ff, 0x60400100)
        with self.assertRaisesRegex(Undefined, "store data"):
            through(m, 11)
        m.strict = False
        through(m, 15)
        self.assertEqual((m.data[1], m.regs[0][1]), (UNKNOWN, 0x00ff0000))
        m.strict = True
        with self.assertRaisesRegex(Undefined, "pin 8"):
            through(m, 19)
        m = chip(wait(1, pin=25), 0x60000100)
        through(m, 7)
        self.assertEqual(m.uio_out, 1)

    def test_unknown_relaxed_and_unused(self):
        m = chip(wait(3, pin=1), wait(6, pin=28), wait(5, pin=16), 0x6000ff02)
        self.assertEqual(through(m, 15), (255, 0, 0))
        m = Model([0x6000ff01, 0x70040009], strict=False)
        self.assertEqual(through(m, 7)[0], 0)
        self.assertEqual(m.pc[0], 9)


class PinTest(unittest.TestCase):
    def test_masked_out_and_real_pad_readback(self):
        m = chip(0x60000f00, 0x6000aa01, 0x52000000, 0x54000001, 0x60000502)
        m.regs[0][0] = 0x55
        self.assertEqual(through(m, 7, 0x32, 0xa0), (0x55, 5, 15))
        through(m, 19, 0x32, 0xa0)
        self.assertEqual((m.regs[0][1:3], m.uio_oe), ([0xa032, 0x55], 10))

    def test_od_change_does_not_drive(self):
        m = chip(wait(4), cfg(2, 0x0303), cfg(2, 0x0200), wait(4), wait(3))
        through(m, 11)
        self.assertEqual((m.od, m.uio_oe, m.uio_out), (1, 1, 1))
        self.assertEqual(through(m, 15)[1:], (0, 0))
        self.assertEqual(through(m, 19)[1:], (0, 1))

    def test_od_written_mask_needs_a_data_write_and_honors_ownership(self):
        m = chip(0x100500ff, 0x6000ff00, cfg(2, 0xff55), 0x6000ff00, cfg(2, 0xff00),
                 0x60000102, 0x60000400, cfg(6, 8 << 7), cfg(4, 0x8000),
                 cfg(2, 0xff01), wait(4), sched(0, 1))
        self.assertEqual(through(m, 11)[1:], (255, 255))
        self.assertEqual(m.od_written, 0)
        self.assertEqual(through(m, 15)[1:], (0xaa, 0xaa))
        self.assertEqual(m.od_written, 0x55)
        self.assertEqual(through(m, 19)[1:], (0xaa, 0xaa))
        self.assertEqual(m.od_written, 0x55)
        through(m, 27)
        self.assertEqual(m.od_written, 0x50)
        through(m, 43)
        self.assertEqual(m.od_written, 0x50)
        through(m, 48)
        self.assertEqual(m.od_written, 0x51)
        self.assertEqual((m.uio_oe, m.uio_out), (0xae, 0xae))

    def test_filter_exact_clocks_independent_groups(self):
        for f in range(4):
            m = chip(cfg(0, 0x0100 | f), cfg(1, 0x0200 | f))
            through(m, 7)
            levels = []
            for _ in range(5):
                m.step(3, 3)
                levels.append(m.level)
            self.assertEqual(levels, [0] + [0x102] * f + [0x303] * (4 - f))

    def test_filter_interrupted_and_shortened(self):
        m = chip(cfg(0, 0x0103), NOP, cfg(0, 0x0101))
        through(m, 5)
        for v in (1, 1, 0, 1, 1):
            m.step(v)
        self.assertEqual((m.level, m.counts[0]), (0, 1))
        m.step(1)
        self.assertEqual((m.level, m.counts[0]), (0, 2))
        m.step(1)
        self.assertEqual((m.level, m.counts[0]), (1, 0))

    def test_new_filtered_level_used_in_slot(self):
        m = chip(cfg(0, 0x0102), wait(3, 0))
        through(m, 3)
        self.assertEqual(through(m, 7, 1)[2], 1)

    def test_owner_priority_transfer_and_pin_hold(self):
        m = chip(cfg(6, 8 << 7), cfg(4, 0x8000), put(1, 0), cfg(4, 0), wait(3))
        m.program[256:261] = [cfg(6, 8 << 7), cfg(4, 0x8000), put(1, 1), put(1, 1), NOP]
        m.program[512:516] = [wait(4), wait(3), wait(4), wait(4)]
        self.assertEqual(through(m, 9)[1:], (1, 1))
        self.assertEqual(through(m, 15)[1:], (0, 1))
        self.assertIs(m.owners[8], m.ports[1])
        self.assertEqual(through(m, 19)[1:], (1, 1))

    def test_uo_edge_visible_next_clock_and_port_special_indices_zero(self):
        m = chip(cfg(5, 0xa000 | 16 << 6 | 25), wait(3, pin=16))
        through(m, 7)
        self.assertFalse(m.ports[0].rxf)
        m.step()
        self.assertEqual((m.ports[0].stamp, m.ports[0].buffer), (8, 0))


class TransmitTest(unittest.TestCase):
    def test_timer_bit_order_put_delay_last_period_and_busy(self):
        for tx, bits in [(0x8000, [1, 0, 0]), (0xc000, [0, 0, 1])]:
            m = chip(cfg(6, 1024), cfg(7, 2), cfg(4, tx), put(3, 0xfff9))
            p = m.ports[0]
            self.assertEqual(through(m, 15)[2], 0)
            self.assertEqual(p.flags, 128)
            for bit in bits:
                for _ in range(3):
                    self.assertEqual(m.step()[1:], (bit, 1))
                    self.assertEqual(p.flags, 132)
            m.step()
            self.assertEqual((p.flags, m.uio_oe), (4, 1))

    def test_min_max_period_and_16_bits(self):
        m = chip(cfg(6, 1024), cfg(4, 0xc000), put(16, 0x8001))
        through(m, 11)
        self.assertEqual([m.step()[1] for _ in range(16)], [1] + [0]*14 + [1])
        m.step()
        self.assertFalse(m.ports[0].busy)
        m = chip(cfg(4, 0x8000), cfg(7, 65535), put(2, 2))
        through(m, 12)
        self.assertEqual(m.ports[0].timer, 65535)
        m.step()
        self.assertEqual(m.ports[0].timer, 65534)

    def test_put_stalls_even_when_previous_word_loads_that_slot(self):
        m = chip(cfg(6, 1024), cfg(4, 0xa800), put(2, 1), put(1, 0))
        through(m, 13)
        through(m, 15, 1)
        self.assertEqual((m.pc[0], m.uio_out, m.ports[0].flags), (3, 1, 132))
        through(m, 19)
        self.assertEqual((m.pc[0], m.ports[0].flags), (4, 128))
        through(m, 21, 1)
        self.assertEqual((m.uio_out, m.ports[0].left), (0, 0))
        through(m, 23)
        through(m, 25, 1)
        self.assertEqual(m.ports[0].flags, 132)

    def test_early_then_underrun_and_flag_clear(self):
        m = chip(cfg(6, 1024), cfg(4, 0xa801), put(1, 1), CLR_FLAGS)
        self.assertEqual(through(m, 12)[1:], (1, 1))
        through(m, 14, 1)
        self.assertEqual(m.ports[0].flags, 36)
        m.step(1)
        self.assertEqual((m.ports[0].flags, m.ports[0].owed), (4, True))

    def test_owed_same_clock_put_and_opposite_edge(self):
        for back in (False, True):
            m = chip(cfg(6, 1024), cfg(4, 0xa800), put(1, 1))
            through(m, 9)
            m.step(1)
            m.step(0 if back else 1)
            p = m.ports[0]
            self.assertEqual((p.owed, p.udf, p.full, m.uio_oe), (True, True, True, 0))
            m.step(0 if back else 1)
            self.assertEqual((p.owed, p.full, m.uio_oe), (False, back, int(not back)))
            if back:
                through(m, 14, 1)
                self.assertEqual(m.uio_oe, 1)

    def test_schedule_replacement_due_and_hidden_shift(self):
        m = chip(cfg(6, 1024), cfg(4, 0x8000), sched(15, 1), sched(20, 0),
                 put(2, 1), sched(30, 1), sched(28, 2))
        self.assertEqual(through(m, 14)[2], 0)
        self.assertEqual(through(m, 15)[1:], (1, 1))
        self.assertEqual(through(m, 20)[1:], (0, 1))
        self.assertEqual(m.ports[0].left, 1)
        self.assertEqual(m.step()[1:], (0, 1))
        self.assertEqual(m.ports[0].left, 0)
        self.assertEqual(through(m, 28)[2], 0)
        self.assertEqual(through(m, 30)[2], 0)

    def test_schedule_past_half_range_and_wrap(self):
        for time, first in [(10, 12), (11, 12), (12, 12), (14, 14),
                            (32779, 32779), (32780, 32780), (32781, 12)]:
            m = chip(cfg(6, 1024), cfg(4, 0x8000), sched(time, 1))
            self.assertEqual(through(m, first - 1)[2], 0)
            self.assertEqual(m.step()[1:], (1, 1))
        m = chip(cfg(6, 1024), cfg(4, 0x8000), sched(1, 1))
        through(m, 10)
        m.now = 65535
        self.assertEqual([m.step()[2] for _ in range(3)], [0, 0, 1])
        self.assertEqual((m.now, m.pc[0]), (2, 3))

    def test_off_discards_and_unknown_bit_only_on_drive(self):
        m = chip(put(1, 1), sched(12, 1), cfg(6, 1024), cfg(4, 0x8000), 0xa0010000)
        self.assertEqual(through(m, 19)[2], 0)
        with self.assertRaises(Undefined):
            m.step()

    def test_resets_win_over_due_schedule_and_shift(self):
        for reset in (cfg(4, 0x8000), cfg(6, 1024), cfg(7, 99), CLR_TX):
            m = chip(cfg(6, 1024), cfg(4, 0x8000), sched(19, 1), put(4, 8), reset)
            self.assertEqual(through(m, 19)[1:], (0, 1))
            self.assertEqual(m.ports[0].flags, 4)

    def test_od_port_and_old_config_on_same_clock(self):
        m = chip(cfg(6, 1024), cfg(4, 0x8000), sched(15, 1), cfg(2, 257), put(1, 1))
        self.assertEqual(through(m, 15)[1:], (1, 1))
        self.assertEqual(through(m, 20)[2], 0)


class GateTest(unittest.TestCase):
    def test_closed_reset_releases_newly_owned_pin(self):
        m = chip(cfg(6, 1024), cfg(4, 0x8000), put(4, 15), cfg(4, 0))
        m.program[256:260] = [cfg(6, 0x460), cfg(4, 0x8000), NOP, CLR_TX]
        self.assertEqual(through(m, 15)[1:], (1, 1))
        self.assertEqual(m.step()[2], 0)
        self.assertFalse(m.ports[1].abt)

    def test_disabled_tx_never_releases_on_close_or_reset(self):
        m = chip(cfg(6, 0x460), wait(4), CLR_TX)
        through(m, 9, 1)
        self.assertEqual(through(m, 12)[1:], (1, 1))
        self.assertTrue(m.ports[0].abt)

    def test_full_put_retries_on_close_then_sees_abort(self):
        m = chip(cfg(6, 0x461), cfg(4, 0xa800), put(2, 3), put(1, 1))
        through(m, 13, 2)
        self.assertFalse(m.ports[0].txe)
        through(m, 15)
        self.assertEqual((m.pc[0], m.ports[0].flags), (3, 68))
        through(m, 19, 2)
        self.assertEqual((m.pc[0], m.ports[0].flags), (4, 68))

    def test_clear_and_side_reset_override_only_that_sides_event(self):
        # At 15 a rising edge would cause both UDF and OVF.
        for arg, flags in [(9, 60), (11, 28), (13, 36), (15, 4)]:
            m = chip(cfg(4, 0xa800), cfg(5, 0xa801), NOP, GET | arg << 22)
            through(m, 10)
            through(m, 12, 3)
            m.step()
            through(m, 15, 1)
            self.assertEqual(m.ports[0].flags, flags)

    def test_initial_closed_wait_reopen_close_abort_clear(self):
        m = chip(cfg(6, 0x460), cfg(4, 0x8000), put(3, 7), sched(15, 0),
                 put(1, 1), sched(24, 1), CLR_FLAGS, put(1, 1))
        p = m.ports[0]
        through(m, 15)
        self.assertEqual((p.full, p.scheduled, p.abt), (True, True, False))
        m.step(1)
        self.assertEqual(m.step(0)[1:], (0, 1))
        self.assertEqual(m.step(1)[2], 0)
        self.assertEqual(p.flags, 68)
        through(m, 26, 1)
        self.assertEqual((p.flags, m.uio_oe), (68, 0))
        through(m, 32, 1)
        self.assertEqual((p.abt, m.uio_oe), (False, 1))

    def test_closing_discards_commands_and_beats_tx_reset_except_ctl(self):
        for cmd in (put(1, 1), sched(20, 1), CLR_FLAGS, CLR_TX, cfg(4, 0), cfg(6, 0x460)):
            m = chip(cfg(6, 0x460), cfg(4, 0x8000), put(6, 63), cmd)
            through(m, 13, 1)
            self.assertEqual(m.uio_oe, 1)
            through(m, 15)
            p = m.ports[0]
            self.assertEqual((m.uio_oe, p.busy, p.abt, m.pc[0]), (0, False, cmd != cfg(6, 0x460), 4))

    def test_closing_drops_partial_and_preserves_complete_rx(self):
        m = chip(cfg(6, 0x1061), cfg(5, 0xb002))
        through(m, 7, 2)
        for ui in (7, 2, 7, 5, 7, 7):
            m.step(ui)
        p = m.ports[0]
        self.assertEqual((p.abt, p.count, p.rxf, p.buffer), (True, 0, True, 1))

    def test_both_edge_encodings_and_reset_owed(self):
        for tx in (0xb000, 0xb800):
            m = chip(cfg(4, tx), cfg(7, 1))
            through(m, 4)
            through(m, 6, 1)
            self.assertTrue(m.ports[0].owed)
            m.step(1)
            self.assertEqual((m.ports[0].owed, m.ports[0].udf), (False, False))
            through(m, 9)
            self.assertTrue(m.ports[0].owed)


class ReceiveTest(unittest.TestCase):
    def test_edge_order_last_bit_stamp_high_zero(self):
        for rx, expected in [(0xa801, 3), (0xe801, 6)]:
            m = chip(cfg(6, 0x2000), cfg(5, rx), NOP, 0x50000003, 0x52000004, GET | 2 << 25)
            through(m, 7)
            for ui in (3, 0, 3, 0, 1, 0):
                m.step(ui)
            through(m, 23)
            self.assertEqual(m.regs[0][:3], [13, 12, expected])
            self.assertFalse(m.ports[0].rxf)

    def test_get_empty_retries_then_takes_old_on_next_sample(self):
        m = chip(cfg(5, 0xa801), GET)
        through(m, 5)
        through(m, 7, 3)
        self.assertEqual((m.pc[0], m.regs[0][0]), (1, UNKNOWN))
        through(m, 9)
        through(m, 11, 1)
        p = m.ports[0]
        self.assertEqual((m.regs[0][0], p.buffer, p.rxf, p.ovf), (1, 0, True, False))

    def test_overflow_drop_new_and_flag_set_wins(self):
        m = chip(cfg(5, 0xa801), NOP, CLR_FLAGS, CLR_FLAGS)
        through(m, 3)
        through(m, 6, 3)
        through(m, 9)
        through(m, 11, 1)
        self.assertEqual((m.ports[0].flags, m.ports[0].buffer), (28, 1))
        through(m, 15, 1)
        self.assertEqual(m.ports[0].flags, 12)
        m = chip(cfg(4, 0xa800), CLR_FLAGS)
        through(m, 5)
        through(m, 7, 1)
        self.assertTrue(m.ports[0].udf)

    def test_rx_resets_win_and_keep_stamp(self):
        for reset in (cfg(5, 0), cfg(6, 0), cfg(8, 8), CLR_RX):
            m = chip(cfg(5, 0xa801), NOP, reset)
            through(m, 3)
            through(m, 6, 3)
            through(m, 9)
            through(m, 11, 1)
            p = m.ports[0]
            self.assertEqual((p.stamp, p.count, p.flags), (5, 0, 4))

    def test_timer_samples_odd_even_and_one(self):
        for period, first in [(1, 14), (2, 14), (5, 16), (6, 16)]:
            m = chip(cfg(6, 0x1000), cfg(8, period-1), cfg(5, 0x8801))
            through(m, 11)
            through(m, first-1, 3)
            p = m.ports[0]
            self.assertEqual((p.stamp, p.count), (13, 0))
            m.step(0)
            self.assertEqual(p.count, 1)
            through(m, first + period)
            self.assertEqual((p.rxf, p.buffer, p.stamp, p.receiving), (True, 1, 13, False))

    def test_false_start_both_polarities_and_both_edges(self):
        for rx, idle, pulse, valid in [(0x8801, 0, 1, False), (0x8001, 1, 0, False),
                                       (0x9001, 0, 1, True), (0x9801, 1, 0, True)]:
            m = chip(cfg(8, 5), cfg(5, rx))
            through(m, 7, idle)
            m.step(pulse)
            through(m, 12, idle | 2)
            p = m.ports[0]
            self.assertEqual((p.stamp, p.receiving, p.rxf), (9, False, valid))

    def test_stamp_and_flags_read_start_of_clock(self):
        m = chip(cfg(5, 0xa801), 0x50000003, 0x52000004)
        through(m, 5)
        through(m, 7, 1)
        through(m, 9)
        through(m, 11, 3)
        self.assertEqual(m.regs[0][:2], [0, 12])
        self.assertEqual((m.ports[0].stamp, m.ports[0].flags), (11, 28))
