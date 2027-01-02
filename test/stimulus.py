"""ISA-only stimulus and dynamic coverage. All times are execution clocks."""

from collections import Counter
from copy import copy
from dataclasses import dataclass
from itertools import product
from random import Random

from events import PAIRS, observe, requests
from model import Model, ResetSync

NOP = 0xf0000000
IDLE = [0x80040000 | i for i in range(1024)]
ALU = "ADD SUB AND OR XOR MOV SHL SHR CRCL CRCR REV".split()
COND = "BEQ BNE BLT BGE BANY BNONE BPIN".split()
ACT = "wait shift_in_l shift_in_r low high release shift_out_l shift_out_r".split()
SOURCES = "PINS UO NOW STAMP FLAGS TID".split()
CFG = "FILTUI FILTUIO OD CANCEL TX RX CTL TPER RPER".split()
CORE = set(ALU + COND + ACT + SOURCES + CFG[:4] + [
    "LD", "ST", "UIO", "OUT", "REL", "JMP", "link", "indirect", "reserved",
    "taken", "fallthrough", "wait_retry", "forward", "immediate", "register", "loader_wrap",
    "reset_running", "filtered_reject", "filtered_pass", "open_drain", "cancel_ready",
])
PORT = set(CFG[4:] + """
PUT GET SCHED CLR tx_timer tx_edge tx_early rx_timer rx_edge tx_msb tx_lsb rx_msb rx_lsb
tx_fall tx_rise tx_both2 tx_both3 rx_fall rx_rise rx_both2 rx_both3
tx_shift tx_load tx_empty rx_sample rx_complete rx_overflow false_start
gate_close gate_reopen closed_put abort_put abort_sched owner_conflict thread_blocked
owed_load owed_back owed_expired schedule_wrap rx_gate_abort
schedule_low schedule_high schedule_release schedule_over_shift
put_load put_edge put_delayed get_empty_sample get_full_sample
close_put close_sched replace_due reset_shift reset_due reset_sample
reset_close ctl_close clear_ovf clear_udf clear_abt
closed_reset off_close close_put_full clear_reset_tx clear_reset_rx
disabled.PUT disabled.SCHED reserved.SCHED flags.PUT flags.SCHED
release.uio release.uo release.reset release.uo_low release.uo_high
gate.owed gate.after_owed gate.ctl_closed gate.closed_flags
schedule.next_bit
port.restart port.restarted_flags tx.word16 rx.word16
tx.256 tx.4096 rx.256 rx.4096
""".split())
PORT.update(f"full_cfg.{i}" for i in range(9))
PORT.update(PAIRS)
PORT.update(f"guard.{owner}.{writer}.{bank}.{state}.{op}.{value}"
            for owner, writer, bank, state, op, value in product(
                range(4), range(4), ("uio", "uo"), ("idle", "active", "closed"),
                ("out", "wait", "left", "right"), (0, 1)))
PORT.update(f"guard.{owner}.{writer}.uio.{state}.{op}.2"
            for owner, writer, state, op in product(range(4), range(4), ("idle", "active"), ("out", "wait")))
PORT.update(f"priority.{low}.{high}.{bank}.{winner}.{loser}"
            for low in range(4) for high in range(low+1, 4) for bank in ("uio", "uo")
            for winner, loser in [(0, 1), (1, 0), ("idle", 0)] + ([(2, 0), (1, 2)] if bank == "uio" else []))
PORT.update(f"cfg.{arg}.{writer}.{increase}.{delta}"
            for arg, writer, increase, delta in product(range(3), range(4), range(2), (-1, 0, 1)))


def serial(words, ui7="low"):
    if ui7 not in ("low", "high", "toggle"):
        raise ValueError(ui7)
    for _ in range(8):
        yield 128, 0, False
    for _ in range(4):
        yield 128, 0, True
    # Reset and loading. Seven is coprime to the four samples per bit,
    # so both edges cross every strobe phase after the initial hold.
    mode = {"low": (0,), "high": (128,), "toggle": (128, 128, 128, 0, 0, 0, 0)}[ui7]
    n = 0
    for word in words:
        for k in reversed(range(32)):
            bit = word >> k & 1
            for ui in (bit, bit | 2, bit | 2, bit):
                yield ui | mode[n % len(mode)], 0, True
                n += 1
    for _ in range(5):
        yield mode[n % len(mode)], 0, True
        n += 1


def reset():
    for _ in range(8):
        yield 0, 0, False


def cfg(arg, value):
    return 0xa0040000 | arg << 22 | value


def put(n, value):
    return 0xa0050000 | (n-1) << 22 | value


def sched(time, value):
    return 0xa0060000 | value << 22 | time


def mov(rd, value):
    return 0x10050000 | rd << 25 | value


def out(ra, group=1, mask=255):
    return 0x60000000 | ra << 22 | mask << 8 | group


def wait(act, pin=8, index=25, level=1):
    return 0x90000000 | act << 25 | index << 17 | level << 16 | pin << 11


@dataclass
class Case:
    name: str
    program: list
    data: list
    inputs: list
    serial: bool = False
    restart: bool = False
    restart_at: int = 253
    prelude: tuple = ()  # Optional first run, followed by another synchronized reset.
    ui7: str = "low"


def loader_edges(seed):
    """Reload a prefix of an already runnable image, then abandon a partial word."""
    rng = Random(seed ^ 0x10ad)
    program = IDLE.copy()
    program[:4] = [wait(3, 16), wait(4, 8), wait(3, 17), 0x80040000]
    words = [wait(3, 18), wait(4, 9), 0x80040002] + [rng.getrandbits(32) for _ in range(6)]
    records = [(0, 0, True)]*19 + [(128, 0, False)]*9 + [(130, 0, False)] + [(130, 0, True)]*6
    records.extend([(0, 0, True)]*4)
    for i in range(32*len(words)+31):
        bit = words[i//32] >> (31-i%32) & 1 if i < 32*len(words) else 1
        # UI0 may change outside [-1,+2] around a rising strobe. Keep UI1
        # high past that window on some bits to separate rising and falling.
        width = rng.randint(2, 6)
        for d in range(-1, width+rng.randint(1, 3)):
            ui = (bit if d <= 2 else 1-bit) | (2 if 0 <= d < width else 0)
            records.append((ui | rng.randrange(64) << 2, rng.randrange(256), True))
    records.extend([(0, 0, True)]*6)
    return Case("loader_edges", program, [rng.randrange(65536) for _ in program],
                [(0, 0)]*40, prelude=tuple(records))


STROBE_SLOTS = (-1, 0, 1, 2)


def loader_boundaries():
    """Slot n uses the pad sampled one clock earlier, with no filter."""
    program = IDLE.copy()
    program[0], program[3] = wait(3, 16), wait(3, 19)
    for mode, rising, slot, msb in product((0, 1), (True, False), STROBE_SLOTS, (0, 1)):
        word = 0x80040003 if msb else 0x100500a5
        # Reset and loading: UI7 changes in slots -1..2 would violate
        # the 8 low / 4 released sample hold. Switch exactly at its limits.
        other = (1-mode) << 7
        records = [(0, 0, True)]*4 + [(other, 0, True)]*6
        # The pad sample at i=0 releases rst_n and reaches the loader in
        # logical clock 0. A rise at -1 must not supply the first bit.
        first = slot if rising and slot >= 0 else slot + (4 if rising else 2)
        for i in range(-8, first+32*4+3):
            pin7 = mode << 7 if i < 4 else other
            if i < first-1:
                strobe = slot <= i < slot+2 if rising else -6 <= i < slot
                data = 1-msb
            else:
                k, phase = divmod(i-first+1, 4)
                strobe = k < 32 and phase in (1, 2)
                data = word >> (31-k) & 1 if k < 32 else 0
            records.append((pin7 | strobe << 1 | data, 0, i >= 0))
        edge = "rise" if rising else "fall"
        yield Case(f"loader_{mode}_{edge}_{slot}_{msb}", program, [0]*1024,
                   [(0, 0)]*24, prelude=tuple(records))


def count_loader_edges(records, hits):
    """Measure real pad transitions relative to the first sampled high rst_n."""
    for r in range(9, len(records)-4):
        if not records[r][2] or records[r-1][2]:
            continue
        window = records[r-8:r+4]
        if any(v[2] for v in window[:8]) or not all(v[2] for v in window[8:]):
            continue
        mode = records[r][0] >> 7
        if any(ui >> 7 != mode for ui, _, _ in window):
            continue
        if records[r-9][0] >> 7 != mode:
            hits[f"loader.setup.{mode}"] += 1
        if records[r+4][0] >> 7 != mode:
            hits[f"loader.hold.{mode}"] += 1
        for slot in STROBE_SLOTS:
            i = r+slot
            a, b, c, d, e = (v[0] for v in records[i-2:i+3])
            if (a ^ b) & 2 or not (b ^ c) & 2 or (c ^ d) & 2:
                continue
            if c & 2 and ((b ^ c) | (d ^ c) | (e ^ c)) & 1:
                continue
            edge = "rise" if c & 2 else "fall"
            hits[f"loader.{mode}.{edge}.{slot}"] += 1


def reset_writes():
    """Move the first logical reset clock across a write in each execution slot."""
    for t in range(4):
        base = 256*t
        for op, code, resume in (
            ("MOV", [mov(1, 0x55), mov(1, 1)], []),
            ("LD", [mov(7, 0), mov(1, 0x55), 0x33c00000 | t], []),
            ("ST", [mov(7, 0), mov(1, 0x55), log_word(7, 1, t)],
             [mov(7, 0), 0x33c00000 | t, out(1)]),
        ):
            # UI0 selects the second entry. Only memory survives. Rebuild
            # the address before reading the store back at the pins.
            words = [0x7c010000 | (base+1+len(code)), *code, *resume]
            program = IDLE.copy()
            program[base:base+len(words)] = words
            write = 3+t+4*len(code)
            for delta in (-1, 0, 1, 2):
                # The first low pad sample still executes. The next clock is reset.
                yield Case(f"rst_{op}_{t}_{delta}", program, [0x81+t]*1024, [(1, 0)]*22,
                           prelude=((0, 0, True),)*(write+delta-1))


def reset_loads():
    """The synchronized 32nd strobe lands just before or in logical reset."""
    for bank, prior in product(("program", "data"), (True, False)):
        prefix = [] if bank == "program" else IDLE
        # Keep UI0=1 from one sample before the rise through two after it.
        # The pad rise coincides with the first low reset sample for slot 0.
        stream = list(serial([*prefix, 0x1005a55b]))[:-8]
        prelude = [(0, 0, True)]*6 + stream + [(3, 0, True)]*prior + [(3, 0, False)]*3
        yield Case(f"rst_load_{bank}_{int(prior)}", IDLE.copy(), [0x5aa4]*1024,
                   [(0, 0)]*20, prelude=tuple(prelude))


def reset_pins():
    # All eight enables are high at assertion. UO changes on the last live
    # clock before reset, so an asynchronous reset of the core is observable.
    program = IDLE.copy()
    program[:5] = [mov(0, 0x5a), out(0, 0), out(0), mov(0, 0xa5), out(0)]
    for mode in ("between", "stopped"):
        yield Case("reset_"+mode, program, [0]*1024, [(0, 0)]*28,
                   prelude=((0, 0, True),)*19)


def open_drain_cases(no_ports=False):
    """Start high in push-pull. Only the first OD write may change that pin."""
    for source in (("out", "wait") if no_ports else ("out", "wait", "shift", "sched")):
        program = IDLE.copy()
        for t in range(4):
            code = [mov(0, 255), mov(1, 0)]
            for k in (t, t+4):
                pin, bit = 8+k, 1 << k
                code += [wait(4, pin), cfg(2, bit*257)]
                if source == "out":
                    code += [out(r, 0, bit) for r in (0, 1, 0)]
                elif source == "wait":
                    code += [wait(a, pin) for a in (4, 3, 4, 3, 7)]
                else:
                    code += [cfg(6, pin << 7), cfg(4, 0x8000)]
                    if source == "shift":
                        code += [put(3, 5), NOP]
                    else:
                        code += [sched(0, v) for v in (1, 0, 1)]
                    code.append(cfg(4, 0))
                code += [cfg(2, bit << 8), NOP]
            program[256*t:256*t+len(code)] = code
        yield Case("od_"+source, program, [0]*1024, [(0, 0)]*108)


def wait_edges(seed):
    rng = Random(seed ^ 0x101)
    program = IDLE.copy()
    for t in range(4):
        pin = 8+t
        code = [wait(3, 16+t), mov(7, 0)]
        for act in (3, 4, 5, 6, 7, 1, 2):
            code += [mov(1, rng.choice((0x8001, 0xff01))), wait(act, pin, t) | 1 << 22,
                     log_word(7, 1, 256*t+act), wait(0, index=t, level=0)]
        program[t*256:t*256+len(code)] = code
    return Case("wait_edges", program, [0]*1024,
                [(15 if 28 <= n % 48 < 39 else 0, rng.randrange(256)) for n in range(350)])


def core(seed, load=False, restart=False):
    rng = Random(seed)
    program = IDLE.copy()
    data = [rng.randrange(65536) for _ in range(1024)]
    for t in range(4):
        base = t * 256
        code = [mov(r, rng.randrange(65536)) for r in range(8)]
        # Thread 1 reads the word written one clock earlier by thread 0.
        code += [mov(0, 0), (0x4008002a, 0x3200002a, NOP, NOP)[t], out(1)]
        functions = list(range(11)) * 2
        rng.shuffle(functions)
        for j, fn in enumerate(functions):
            a, b = rng.randrange(1, 8), rng.randrange(1, 8)
            operand = 0x40000 | rng.randrange(65536) if j % 2 else b << 19
            code += [fn//4 << 28 | 2 << 25 | a << 22 | fn%4 << 16 | operand,
                     0x40100000 | (base+j), out(2, t % 2)]
        for src in range(6):
            code += [0x52000000 | src, out(1), 0x40080000 | (base+64+src)]
        for cond in range(7):
            for value in (0, 1):
                code.append(mov(1, value))
                operand = (25 << 17 | value << 16) if cond == 6 else (1 << 22 | 0x40400)
                code += [0x70000000 | cond << 25 | operand | (base+len(code)+2),
                         wait(3+value, 8+t), out(1, 2, 1 << t)]
        for act in range(8):
            code += [mov(1, 0x8001), wait(act, 8+t) | 1 << 22, out(1)]
        code += [0x82060000 | (base+len(code)+2), wait(3, 16), out(1)]
        code += [mov(2, base+len(code)+3), 0x80800000, wait(4, 16), NOP]
        for _ in range(15):
            ra, rb = rng.randrange(1, 8), rng.randrange(1, 8)
            off = rng.randrange(1024)
            code += [0x40000000 | ra << 22 | rb << 19 | off,
                     0x36000000 | ra << 22 | off, out(3, rng.randrange(3), rng.randrange(1, 256))]
        code += [wait(0, index=2), wait(0, index=2, level=0), out(3)]
        # Keep final register values observable even without a hierarchy probe.
        code += [0x40000000 | r << 19 | (992+8*t+r) for r in range(8)]
        assert len(code) < 256
        program[base:base+len(code)] = code
    inputs = [(rng.randrange(128 if n < 4 else 256) & ~4 | (4 if 925 <= n < 950 else 0),
               rng.randrange(256)) for n in range(1040)]
    if load:
        # An odd stride gives distinct nonzero masks modulo 65536. Exercise
        # both levels of every data bit without aliasing the wrapped word.
        data = [(program[0] & 65535) ^ (0x9e37 * (i+1) & 65535) for i in range(1024)]
    return Case("serial" if load else "restart" if restart else "core", program, data, inputs, load, restart)


GET, CLEAR, RESET_TX, RESET_RX = 0xa0030000, 0xa2430000, 0xa0c30000, 0xa1430000
FLAGS, STAMP = 0x50000004, 0x50000003


def scenario(name, code, changes=(), length=72, other=()):
    program = IDLE.copy()
    program[:len(code)] = code
    program[256:256+len(other)] = other
    # Changes are expressed at the synchronized pin, one clock after the pad.
    events = dict(changes)
    ui = 0
    inputs = []
    for n in range(length):
        ui = events.get(n+1, ui)
        inputs.append((ui, 0))
    return Case(name, program, [0]*1024, inputs)


def directed():
    tx = [cfg(6, 1024), cfg(4, 0xa800)]
    gate = [cfg(6, 0x461), cfg(4, 0x8000)]
    read = [FLAGS, out(0), STAMP, out(0)]
    yield scenario("actions", [mov(0, 0), wait(1, pin=25), out(0), wait(2, pin=25),
                               wait(3), wait(4), wait(5), wait(6), mov(0, 1), wait(7)])
    yield scenario("filter", [cfg(0, 0x0103), cfg(1, 0x0102), cfg(2, 257),
                              wait(3), wait(4), cfg(3, 0x39), wait(3) | 1024 | 8,
                              wait(3, 16), 0x50000000, out(0)],
                   [(6, 1), (8, 0), (10, 1)])
    yield scenario("threshold", [cfg(0, 0x0103), 0x50000000, out(0), 0x50000000, out(0),
                                 cfg(1, 0x0102), 0x50000000, 0x10070008, out(0)],
                   [(5, 1)])
    yield scenario("owners", tx + [put(2, 1), wait(3), cfg(4, 0), wait(4)],
                   [(13, 1), (14, 0), (17, 1)],
                   other=[cfg(6, 1024), cfg(4, 0x8000), put(3, 0), put(4, 15)])
    yield scenario("stall", tx + [put(2, 1), put(1, 0)] + read,
                   [(15, 1), (16, 0), (21, 1), (22, 0), (25, 1), (26, 0), (31, 1)])
    for back in (False, True):
        yield scenario("back" if back else "owed", tx + [put(2, 1)] + read,
                       [(11, 1), (12 if back else 14, 0), (18, 1)])
    yield scenario("expired_owed", tx + [put(1, 1)] + read, [(9, 1), (10, 0), (18, 1)])
    yield scenario("rx_gate", [cfg(6, 0x1062), cfg(5, 0xa801), NOP, FLAGS, out(0),
                               GET, out(0)] + read,
                   [(2, 4), (9, 7), (10, 4), (11, 0), (12, 4),
                    (13, 5), (14, 4), (22, 7)])
    yield scenario("early", [cfg(6, 1024), cfg(4, 0xe801), put(3, 5), CLEAR] + read,
                   [(13, 1), (14, 0), (15, 1), (16, 0), (19, 1)])
    yield scenario("clear_udf", tx + [CLEAR] + read, [(11, 1)])
    yield scenario("get", [cfg(5, 0xa801), GET, GET, out(0), GET, out(0)] + read,
                   [(7, 3), (8, 0), (11, 1), (12, 0), (23, 3)])
    # Both sampled bits are zero. A high level entirely between selected
    # edges must not enter the partially assembled receive word.
    yield scenario("between_edges", [cfg(6, 0x1000), cfg(5, 0xa801), GET, out(0),
                                    mov(7, 0), log_word(7, 0, 2)],
                   [(11, 1), (12, 0), (14, 2), (16, 0), (19, 1), (20, 0)])
    yield scenario("overflow", [cfg(5, 0xa801), NOP, CLEAR] + read + [GET, out(0)],
                   [(5, 3), (6, 0), (11, 1)])
    yield scenario("false", [cfg(8, 5), cfg(5, 0x8801)] + read + [GET, out(0)],
                   [(9, 1), (10, 0), (24, 3)])
    yield scenario("reset_rx", [cfg(5, 0xa801), NOP, RESET_RX] + read,
                   [(6, 3), (8, 0), (11, 1)])
    for label, cmd in [("put", put(1, 1)), ("sched", sched(20, 1)), ("clear", CLEAR),
                       ("tx", RESET_TX), ("ctl", cfg(6, 0x461))]:
        yield scenario("close_" + label, gate + [put(8, 255), cmd, put(1, 1), sched(24, 1)]
                       + read + [CLEAR, put(1, 0)], [(2, 2), (15, 0), (17, 2)])
    yield scenario("closed", gate + [put(3, 3), sched(16, 0)] + read, [(18, 2), (21, 0), (29, 2)])
    yield scenario("closed_reset", [cfg(6, 1024), cfg(4, 0x8000), put(4, 15), cfg(4, 0)],
                   other=[cfg(6, 0x460), cfg(4, 0x8000), NOP, RESET_TX])
    yield scenario("off_close", [cfg(6, 0x460), wait(4), RESET_TX] + read, [(2, 1), (11, 0)])
    yield scenario("close_put_full", [cfg(6, 0x461), cfg(4, 0xa800), put(2, 3),
                                     put(1, 1), 0x50000002, out(0)] + read,
                   [(2, 2), (15, 0), (17, 2)])
    for arg in (11, 13, 15):
        yield scenario(f"combined_{arg}", [cfg(4, 0xa800), cfg(5, 0xa801), NOP,
                                          GET | arg << 22] + read, [(12, 3), (13, 0), (15, 1)])
    timer = [cfg(6, 1024), cfg(4, 0x8000)]
    yield scenario("schedule", timer + [sched(15, 1), sched(20, 0), put(2, 1),
                                        sched(30, 1), sched(28, 2)] + read)
    yield scenario("reset_tx", timer + [sched(19, 1), put(4, 8), RESET_TX] + read)
    yield scenario("shift_reset", timer + [put(4, 8), RESET_TX] + read)
    yield scenario("due_reset", timer + [sched(15, 1), RESET_TX] + read)
    yield scenario("tx_period", [cfg(6, 1024), cfg(7, 2), cfg(4, 0xc000),
                                 put(4, 10), put(3, 6), FLAGS, out(0)] + read)
    yield scenario("rx_period", [cfg(6, 0x2000), cfg(8, 4), cfg(5, 0xc801), GET, out(0)] + read,
                   [(13, 1), (16, 3), (17, 1), (21, 3), (22, 1), (26, 3), (27, 1)])
    # TIME reaches 32767 first. Set a second deadline without crossing the signed half range.
    yield scenario("wrap", timer + [mov(7, 32767), wait(0, index=24),
                                    mov(7, 65520), wait(0, index=24), sched(2, 1)] + read,
                   length=65570)


def ports(seed):
    rng = Random(seed)
    program = IDLE.copy()
    for t in range(4):
        tx = 0xa000 | t << 11 | (t & 1) << 14
        rx = tx | 1
        code = [cfg(6, (2+t) << 12 | (8+t) << 7), cfg(4, tx), cfg(5, rx)]
        for _ in range(4):
            code += [put(rng.randint(2, 6), rng.randrange(65536)), GET, out(0), FLAGS, out(0)]
        code += [cfg(7, rng.randrange(1, 6)), cfg(8, rng.randrange(1, 6)),
                 cfg(4, tx & ~0x2000), cfg(5, rx & ~0x2000)]
        for _ in range(8):
            code += [put(rng.randint(1, 16), rng.randrange(65536)), FLAGS, out(0),
                     GET, out(0), STAMP, out(0), CLEAR]
        program[256*t:256*t+len(code)] = code
    return Case("ports", program, [0]*1024,
                [(rng.randrange(128) & ~1 | ((n//3) & 1), rng.randrange(256)) for n in range(1500)])


# Every seed permutes the required operand classes. Each short block has a
# bounded exit and writes its result to a separate address before reusing rd.
BOUNDARY = (0, 1, 0x7fff, 0x8000, 0xffff)
DELTAS = (0, 1, 0x7fff, 0x8000, 0xffff)
MODES = ("reg", "imm")


def log_word(base, source, addr):
    return 0x40000000 | base << 22 | source << 19 | addr


def random_pads(rng, clocks):
    return [(rng.randrange(128 if n < 4 else 256), rng.randrange(256)) for n in range(clocks)]


def required_boundaries():
    bins = set("""
    alu.carry alu.borrow shift.0 shift.15 shift.upper LD.wrap ST.wrap
    branch.forward branch.backward jump.alias jump.indirect_high link.wrap pc.linear
    time.wrap time.wait_equal time.wait_before time.action time.cancel
    cancel.reset cancel.not_ready cancel.distinct
    od.preserve od.ignore od.clear od.set od.zero od.full
    filter.resize filter.mask_preserve filter.noise filter.independent
    """.split())
    for fn in ALU:
        bins.update(f"{fn}.{mode}" for mode in MODES)
    for arg in CFG[:4]:
        bins.update(f"{arg}.{mode}" for mode in MODES)
    bins.update(f"reserved.{op}" for op in (2, 5, 6, 7, 10, *range(11, 16)))
    for cond in COND[:6]:
        for mode in MODES:
            bins.update(f"{cond}.{mode}.{outcome}" for outcome in ("yes", "no"))
        bins.update(f"{cond}.{kind}" for kind in
                    ("sign", "equal", "adjacent", "upper_only", "imm8_high"))
    for field in ("rd", "ra", "rb"):
        bins.update(f"{field}.{r}" for r in range(8))
    for value in BOUNDARY:
        bins.add(f"operand.{value}")
    for delta in DELTAS:
        for level in range(2):
            bins.add(f"time.bpin.{delta}.{level}")
    for t in range(4):
        bins.add(f"page.{t}")
        for level in range(2):
            for outcome in ("yes", "no"):
                bins.add(f"cancel.{t}.{level}.{outcome}")
    for pin in range(32):
        bins.update((f"bpin.{pin}.0", f"bpin.{pin}.1", f"wait.pin.{pin}"))
        bins.update(f"cancel.source.{pin}.{level}" for level in range(2))
        for act in range(3, 8):
            bins.add(f"write.{act}.{pin}")
    for bank in range(2):
        for length in range(4):
            bins.add(f"filter.{bank}.{length}.accept")
            if length:
                bins.add(f"filter.{bank}.{length}.reject")
    return bins


BOUNDARIES = required_boundaries()
BOUNDARIES.update(f"loader.ui7.{mode}.{address}" for mode, address in product(
    ("low", "high", "toggle"), (0, 1023, 1024, 2047, 2048)))
BOUNDARIES.update(f"loader.ui7.edge.{level}.{phase}" for level, phase in product((0, 1), range(4)))
BOUNDARIES.update(f"reset.load.{bank}.{when}" for bank in ("program", "data")
                  for when in ("before", "during"))
BOUNDARIES.update(f"reset.store.before.{t}" for t in range(4))
for bins, sources in ((BOUNDARIES, ("out", "wait")), (PORT, ("shift", "sched"))):
    bins.update(f"od.{source}.{k}.{edge}" for source, k, edge in product(
        sources, range(8), ("first", "sink", "release")))
BOUNDARIES.update(f"reset.{op}.{t}" for t in range(4) for op in ("LD", "MOV", "ST"))
BOUNDARIES.update(f"loader.{mode}.{edge}.{slot}"
                  for mode, edge, slot in product((0, 1), ("rise", "fall"), STROBE_SLOTS))
BOUNDARIES.update(f"loader.{limit}.{mode}" for limit, mode in product(("setup", "hold"), (0, 1)))
TRANSFERS = ("alias", "link", "reg", "direct", *COND, "cancel")
BOUNDARIES.update(f"path.{kind}.{t}.{src}.{dst}"
                  for kind in TRANSFERS for t, src, dst in product(range(4), repeat=3))
BOUNDARIES.update(f"link.carry.{page}" for page in range(4))


def page_paths():
    """Walk every ordered page pair per thread and instruction, including returns."""
    tour = (0, 0, 1, 0, 2, 0, 3, 1, 1, 2, 1, 3, 2, 2, 3, 3, 0)
    for group in range(4):
        program = IDLE.copy()
        kinds = TRANSFERS[3*group:3*group+3]
        for t in range(4):
            base = 256*t
            program[base:base+5] = [mov(7, base), mov(3, 0), mov(0, 0), mov(1, 1), cfg(3, 57)]
            # Rotate the tour by thread, so no two blocks share an address.
            # Permute the offsets to distinguish every jump from fallthrough.
            path = [256*((tour[j % 16]+t) % 4)+5+5*(17*j % 49) for j in range(49)]
            for j, pc in enumerate(path):
                program[pc:pc+3] = [mov(4, pc), log_word(7, 4, j), log_word(7, 3, 128+j)]
                if j == 48:
                    program[pc+3] = 0x80040000 | (base+255)
                    break
                target, kind = path[j+1], kinds[j//16]
                ra = 3 if kind == "alias" else 2
                program[pc+3] = mov(ra, 0xfc00 | target)
                if kind in ("alias", "link", "reg"):
                    insn = 0x86000000 | ra << 22 | (kind != "reg") << 17 | (target ^ 1023)
                elif kind == "direct":
                    insn = 0x86060000 | target
                elif kind == "cancel":
                    insn = wait(3, 16) | 1024 | target
                elif kind == "BPIN":
                    insn = 0x7c330000 | target
                else:
                    cond = COND.index(kind)
                    a, b = int(cond >= 3), int(cond in (1, 2, 4))
                    insn = 0x70040000 | cond << 25 | a << 22 | b << 10 | target
                program[pc+4] = insn
            program[base+255] = 0x86060000 | (base+250)
            program[base+250] = log_word(7, 3, 255)
        yield Case(("pages", "branches", "relations", "pin_paths")[group],
                   program, [0xffff]*1024, [(0, 0)]*1024)

def mixed(seed):
    rng = Random(seed ^ 0x1024)
    program = IDLE.copy()
    blocks = []
    for cond in range(6):
        for imm, pairs in enumerate((
            [(0, 0x8000), (0x8000, 0x8000), (0x8000, 0x7fff),
             (0x7fff, 0x8000), (0x8001, 1), (0xffff, 0xfffe), (1, 0)],
            [(0xff, 0xff), (0x7f, 0x80), (0xffff, 0xff),
             (0x8000, 1), (0x100, 0xff), (0x80, 0x80), (0, 0)],
        )):
            for x, y in pairs:
                blocks.append(("branch", cond, imm, x, y))
    for fn in range(11):
        for imm in (0, 1):
            for x, y in [(0x8001, 0xffff), (0x7ffe, 0x8000),
                         (rng.choice(BOUNDARY), rng.choice((1, 8, 16, 31)))]:
                blocks.append(("alu", fn, imm, x, y))
            if fn == 3:
                blocks.append(("alu", fn, imm, 0x8000, 1))
    rng.shuffle(blocks)
    streams = []
    for t in range(4):
        zero = (seed+t) % 8
        regs = [r for r in range(8) if r != zero]
        streams.append(([mov(r, 0 if r == zero else rng.choice(BOUNDARY)) for r in range(8)],
                        zero, regs))
    # Balance static words, not just block count, across the four entry pages.
    def emit(kind, fn, imm, x, y):
        t = min(range(4), key=lambda i: len(streams[i][0]))
        code, zero, regs = streams[t]
        ra, rb, rd = rng.sample(regs, 3)
        slot = t*256 + len(code)
        code.extend([mov(ra, x), mov(rb, y if not imm else y ^ 0xffff)])
        b = rb << 19 | imm << 18
        if kind == "branch":
            # Both paths rejoin at ST, with opposite values even for a
            # comparison whose arithmetic result is zero.
            canary = rng.randrange(65536)
            b |= (y if imm else rng.randrange(256)) << 10
            code.extend([mov(rd, canary),
                         0x70000000 | fn << 25 | ra << 22 | b | (slot+5),
                         mov(rd, canary ^ 0xffff)])
        else:
            rd = rng.choice((rd, ra, rb))
            b |= y if imm else rng.randrange(65536)
            code.append(fn//4 << 28 | rd << 25 | ra << 22 | b | fn%4 << 16)
        code.append(log_word(zero, rd, slot))

    for block in blocks:
        emit(*block)
    for t, (code, zero, regs) in enumerate(streams):
        # Offsets and discarded fields are independent of the register data.
        for k, offset in enumerate((0, 1, 511, 512, 1023)):
            ra, rb, rd = rng.sample(regs, 3)
            address = 232 + t*256 + k
            extra = rng.randrange(512) << 10
            code.extend([mov(ra, (address-offset) & 0xffff), mov(rb, rng.choice(BOUNDARY)),
                         log_word(ra, rb, offset) | extra | rd << 25,
                         0x30000000 | rd << 25 | ra << 22 | rng.randrange(4096) << 10 | offset,
                         log_word(zero, rd, address+8)])
        while len(code) < 250:
            rd, ra, rb = rng.choices(regs, k=3)
            fn = rng.randrange(11)
            operand = rng.choice((rb << 19 | rng.randrange(65536),
                                  0x40000 | rng.choice((*BOUNDARY, rng.randrange(65536)))))
            code.extend([fn//4 << 28 | rd << 25 | ra << 22 | operand | fn%4 << 16,
                         out(rd, rng.randrange(3), rng.randrange(256))])
        assert len(code) < 256
        program[256*t:256*t+len(code)] = code
    return Case("mixed", program, [rng.randrange(65536) for _ in program], random_pads(rng, 1024))


def interleaved(seed):
    """Vary the ordering of shared configuration, per-thread conditions and I/O."""
    rng = Random(seed ^ 0xcafe)
    program = IDLE.copy()
    settings = list(range(64))
    rng.shuffle(settings)
    for t in range(4):
        base = t*256
        code = [mov(r, rng.choice(BOUNDARY) if r else 0) for r in range(8)]
        for j in range(16):
            arg, word = rng.randrange(3), rng.getrandbits(16)
            setting = settings.pop() | rng.randint(1, 1023) << 6
            fn = rng.randrange(11)
            operand = rng.choice((4 << 19, 0x40000 | rng.choice(BOUNDARY)))
            code += [mov(4, word), cfg(arg, word) if j & 1 else 0xa0200000 | arg << 22,
                     mov(4, setting), cfg(3, setting) if j & 1 else 0xa0e00000,
                     mov(1, rng.randint(1, 3))]
            loop = base+len(code)
            # R1 is private to the loop. The data path can change on every
            # iteration without changing the bound or blocking another thread.
            code += [0x54000000 | rng.randrange(6),
                     fn//4 << 28 | 3 << 25 | 2 << 22 | operand | fn%4 << 16,
                     0x02450001, 0x72440000 | loop]
            target = base+len(code)+2
            code += [wait(rng.randrange(8), rng.randrange(32), rng.choice((25, 26)))
                     | 3 << 22 | 1024 | target, mov(4, 0),
                     log_word(0, 4, base+j), log_word(0, 3, base+16+j),
                     0x3a000000 | (base+16+j), out(5, rng.randrange(3), rng.randrange(256))]
        assert len(code) < 256
        program[base:base+len(code)] = code
    return Case("interleaved", program, [0]*1024, random_pads(rng, 1540),
                restart=True, restart_at=rng.randint(120, 940))


def flow(seed):
    # Run through every page boundary in both sequential and linked paths.
    # Each local loop has a small nonzero counter and a backwards branch.
    rng = Random(seed ^ 0xbad)
    program = IDLE.copy()
    for t in range(4):
        base = 256*t
        r, a, link = rng.sample(range(8), 3)
        code = [mov(r, rng.randint(2, 6)), mov(a, 1), out(r),
                0x00010000 | r << 25 | r << 22 | a << 19,
                0x72040000 | r << 22 | (base+2),
                mov(link, 0xfc00 | base+250),
                0x80020000 | link << 25 | link << 22 | rng.randrange(1024)]
        program[base:base+len(code)] = code
        program[base+250:base+256] = [
            out(link), 0x80060000 | a << 25 | base+253, mov(a, 0),
            out(a), 0x50000002 | r << 25, out(r)]
    return Case("flow", program, [0]*1024, random_pads(rng, 650))


def straight(seed):
    rng = Random(seed ^ 0x400)
    program = []
    for t in range(4):
        code = [mov(r, rng.randrange(65536)) for r in range(8)]
        unused = [(2, 0x30000, 0x30000), (5, 6, 7), (5, 7, 7),
                  (6, 3, 3), (7, 7 << 25, 7 << 25), (10, 15 << 22, 15 << 22 | 3 << 16)]
        unused += [(op, 0, 0) for op in range(11, 16)]
        while len(code) < 256:
            rng.shuffle(unused)
            for op, value, mask in unused:
                r = rng.randrange(8)
                code += [op << 28 | rng.getrandbits(28) & ~mask | value,
                         0x00040000 | r << 25 | r << 22 | rng.randrange(65536),
                         out(r, rng.randrange(2))]
        program.extend(code[:256])
    return Case("straight", program, [0]*1024, random_pads(rng, 1300))


def deadlines(seed):
    rng = Random(seed ^ 0x7000)
    program = IDLE.copy()
    for t in range(4):
        base = t*256
        code = [mov(0, 0), mov(1, 0), mov(6, 0x8000)]
        pairs = [(d, level) for d in DELTAS for level in range(2)]
        rng.shuffle(pairs)
        for delta, level in pairs:
            # At BPIN, now is the IN value plus eight, including across zero.
            # R6 (encoded in the index field) and RA are unrelated to R7.
            code.extend([0x54000002, 0x0e840000 | ((8-delta) & 0xffff),
                         0x7c300000 | rng.randrange(7) << 22 | level << 16 | (base+len(code)+4),
                         0x12440001, out(1),
                         wait(1, pin=24) | 1 << 22, out(1)])
        code.extend([0x54000002, 0x0e84000c, wait(3, 8+t, 24), 0x54000002, out(2),
                     wait(4, 8+t), 0x80040000 | (base+3)])
        program[base:base+len(code)] = code
    return Case("time", program, [0]*1024, random_pads(rng, 65680))


def links(seed):
    rng = Random(seed ^ 42)
    program = IDLE.copy()
    # The link of the instruction at 1023 must be zero, not 1024.
    for t in range(4):
        program[t*256:t*256+2] = [mov(5, 0xffff), 0x800403ff]
    program[1023] = 0x8a060080
    program[128:131] = [out(5), mov(0, 0), log_word(0, 5, 42)]
    return Case("links", program, [0]*1024, random_pads(rng, 32))


def controls(seed):
    rng = Random(seed ^ 0xca11)
    program = IDLE.copy()
    for t in range(4):
        base, pin = 256*t, 8+t
        # Default cancellation (ui0 LOW) must win before any CFG, including
        # on re-entry after reset with the opposite previous condition.
        code = [wait(3, pin) | 1024 | base+2, wait(3, 16+t), mov(0, 0xffff),
                out(0, 0, 1 << t), mov(7, 0)]
        for j in range(8):
            index = (t+j) % 4
            level = (j//2+t//2) & 1
            value = index | level << 5
            reg = rng.randrange(1, 7)
            code += [mov(reg, value), cfg(3, value) if j & 1 else 0xa0c00000 | reg << 19]
            # Each outcome takes two slots: the CFG writes stay aligned.
            code.extend([wait(3, pin) | 1024 | base+len(code)+2,
                         0x80040000 | (base+len(code)+3),
                         wait(4, pin), wait(5, pin)])
        code.extend([cfg(3, 25), wait(4, pin)])
        code.extend(mov(r, rng.choice(BOUNDARY)) for r in range(1, 7))
        while len(code) < 66:
            code.append(out(0, 0, 1 << t))
        # Cover every BPIN level, including the port flags and TIME.
        for index in range(32):
            level = (index+t) & 1
            code.extend([0x7c000000 | rng.randrange(8) << 22 | index << 17 | level << 16
                         | (base+len(code)+2), wait(3, pin), wait(4, pin)])
        for act in range(1, 8):
            indices = list(range(t, 32, 4))
            rng.shuffle(indices)
            for index in indices:
                code.append(wait(act, index) | rng.randrange(1, 7) << 22 | rng.randrange(1024))
        code += [out(r) for r in range(1, 7)]
        assert len(code) < 256
        program[base:base+len(code)] = code
    pads = random_pads(rng, 1024)
    # Hold unlike levels on four cancel sources while all threads configure.
    pads[:260] = [(0x0a, uio) for _, uio in pads[:260]]
    return Case("controls", program, [0]*1024, pads, restart=True)


def pin_conditions(seed):
    rng = Random(seed ^ 0x51de)
    program = IDLE.copy()
    pins = 0x07ffa45a  # TXE, ONE, TIME, UO high, UIO0 low
    for t in range(4):
        base = 256*t
        code = [mov(7, 0), mov(6, 0x8000), mov(0, 255), out(0, 0), cfg(3, 56),
                wait(3, 8+t, 25, 0) | 1024 | (base+7), wait(3, 16+t),
                mov(7, 0x8000), wait(1, 24, 26), mov(7, 0), log_word(7, 0, base+32)]
        indices = list(range(32))
        rng.shuffle(indices)
        for i in indices:
            code += [wait(1, 24, i, pins >> i & 1), log_word(7, 0, base+i)]
        # A spurious write or release must be visible even if the pin was
        # previously floating. Keep both output banks high for these checks.
        for i in indices:
            if not 8 <= i < 16:
                code.append(wait(5, i))
            if not 8 <= i < 24:
                code.append(wait(3, i))
        program[base:base+len(code)] = code
    return Case("conditions", program, [0]*1024, [(0x5a, 0xa4)]*480)


def masks(seed):
    rng = Random(seed ^ 0x0d)
    code = [mov(0, 255), mov(1, 0), out(0, 0)]
    for k, mask in enumerate([255, 0, 1, 128, 0x55, 0xaa] + [rng.randrange(256) for _ in range(19)]):
        value = [0x55, 0xaa, 0xfe, 0x7f, 0x33, 0xcc][k%6]
        b = mask << 8 | value
        code += [mov(2, b), cfg(2, b) if k % 2 == 0 else 0xa0900000,
                 out(0, 0), out(1, 0, mask), out(0, 0, ~mask & 255),
                 out(1, 1, mask), out(0, 1, ~mask & 255), out(0, 2, mask)]
    program = IDLE.copy()
    program[:len(code)] = code
    return Case("masks", program, [0]*1024, random_pads(rng, 850), restart=True)


def filters(seed):
    rng = Random(seed ^ 0xf17)
    program = IDLE.copy()
    pads = [(0, 0)] * 1000
    streams = [[mov(7, 0), 0x50000000, log_word(7, 0, 800+t)] for t in range(4)]
    pads[5:7] = [(255, 255)]*2
    # Four interleaved INs sample all 16 pins on each clock of a 28-clock
    # burst. Spill all seven snapshots per thread without overwriting them.
    for block in range(14):
        masks = rng.sample(range(1, 255), 2)
        start = 3 + 4*len(streams[0])
        for t, code in enumerate(streams):
            bank = t % 2
            length = (block + bank) % 4
            mask = masks[bank]
            select = mask if t < 2 else 255 ^ mask
            f = length if t < 2 else 3-length
            word = (select << 8) | rng.randrange(64) << 2 | f
            code.append(mov(0, word))
            code.append(cfg(bank, word) if block % 2 else 0xa0000000 | bank << 22)
            code.extend(0x50000000 | r << 25 | rng.randrange(1 << 22) << 3 for r in range(7))
            code.extend(log_word(7, r, 32*block+8*t+r) for r in range(7))
        # Repeated interrupted runs, exactly f and f+1, both polarities.
        for j in range(28):
            on = j in (0, 2, 4, 5, 7, 8, 9, 11, 12, 13, 14, 19, 21, 22, 25)
            pads[start+7+j] = (255 if on else 0, 255 if on ^ bool(block & 4) else 0)
    for t, code in enumerate(streams):
        program[t*256:t*256+len(code)] = code
    return Case("filters", program, [0]*1024, pads, restart=True)


def resize_filter(seed):
    rng = Random(seed ^ 0xf)
    program = IDLE.copy()
    pads = [(0, 0)] * 160
    for t in range(4):
        # Two samples have accrued when the shorter length takes effect.
        # Another thread observes the new level on the very next clock.
        code = [mov(7, 0)]
        for j in range(4):
            bank = j % 2
            first = 3+4*len(code)
            if t == 0:
                code += [cfg(bank, 0xff03), cfg(bank, 0xff01)]
                pads[first+2:first+6] = [(255, 255)]*4
            else:
                code += [mov(0, rng.randrange(65536)), 0x50000000]
            code += [log_word(7, 0, j*4+t) if t else mov(0, 0), mov(1, 0)]
        program[t*256:t*256+len(code)] = code
    return Case("resize", program, [0]*1024, pads)


class Observed(Model):
    """Count instructions actually issued and events at their sampling clocks."""

    def __init__(self, program, data):
        self.hits = Counter()
        self.command = None
        self._driven = {}
        self.record = -1
        self.changes = []
        self.high_drives = {}
        self.store = None
        self.wrapped = set()
        super().__init__(program, data)

    def _pending_reset(self):
        # Sample the logical clock that reset suppresses without executing it.
        t = (self.now-3) & 3
        w = self.program[self.pc[t]]
        if w is None:
            return
        op, sub, arg = w >> 28, w >> 16 & 3, w >> 22 & 15
        name = {3: "LD", 4: "ST"}.get(op, "")
        if op == 1 and sub == 1:
            name = "MOV"
        if name:
            self.hits[f"reset.{name}.{t}"] += 1
        if not self._running and op != 10:
            return
        if op == 10:
            name = ("CFG" if arg < 9 else "", "PUT", "SCHED" if arg & 3 != 3 else "",
                    "CLR" if arg & 1 else "GET")[sub]
        probe = copy(self)
        probe.counts = self.counts.copy()
        Model._filter(probe)
        pins = probe.level | self.uo << 16
        for p in self.ports:
            events = requests(p, pins, pins ^ self.pins, self.now, id(p) in self._closed,
                              name if p is self.ports[t] else "", arg, p.rxf)
            observe(self.hits, events, resetting=True)

    def reset(self):
        if getattr(self, "loading", None) is False and not self._warmup:
            self._pending_reset()
        if any(p.tx and p.rx and p.tper and p.rper and p.full and p.scheduled
               for p in getattr(self, "ports", ())):
            self.hits["port.restart"] += 1
        self._disabled = [None]*4
        self._closed_ctl = [False]*4
        self._owed_closed = set()
        self._closed = set()
        self._last_override = {}
        self.wrapped.clear()
        self._last_reject = [None]*16
        self._cancel_written = [False]*4
        self._linear = [0]*4
        self.command = self.store = None
        super().reset()

    def _config(self, t, arg, value):
        h = self.hits
        if arg < 3:
            for p in self._running:
                if p is self.ports[t] or self.owners[p.output] is not p:
                    continue
                pin = p.output if arg == 2 else p.rx >> 6 & 31
                k = pin & 7
                if pin >> 3 != min(arg, 1) or not value & (256 << k):
                    continue
                if arg == 2:
                    old, new = self.od >> k & 1, value >> k & 1
                elif p.rx & 0x8000:
                    old, new = self.filters[pin], value & 3
                else:
                    continue
                if old != new:
                    self.changes.append((self.record, t, arg, pin, id(p), int(new > old)))
        if arg == 6:
            self._closed.discard(id(self.ports[t]))
        if arg in (4, 6, 7):
            self._closed_ctl[t] = (arg == 6 and value & 64 and
                                   (self.pins >> (value & 31) & 1) != (value >> 5 & 1))
            if self._closed_ctl[t]:
                h["gate.ctl_closed"] += 1
        if arg == 3:
            self._cancel_written[t] = True
        elif arg == 2:
            mask, bits = (value >> 8) & 255, value & 255
            if not mask:
                h["od.zero"] += 1
            if mask == 255:
                h["od.full"] += 1
            for name, active in (("preserve", self.od & ~bits & ~mask),
                                 ("ignore", ~self.od & bits & ~mask),
                                 ("clear", self.od & mask & ~bits),
                                 ("set", ~self.od & bits & mask)):
                if active:
                    h["od."+name] += 1
        elif arg in (0, 1):
            for k in range(8):
                i = 8*arg+k
                if self.filters[i] == value & 3:
                    continue
                if not value & (256 << k):
                    h["filter.mask_preserve"] += 1
                elif self.counts[i]:
                    h["filter.resize"] += 1
        super()._config(t, arg, value)

    def _filter(self):
        for k, count in enumerate(self.counts):
            f = self.filters[k]
            if (self.sync ^ self.level) >> k & 1:
                if count >= f:
                    self.hits[f"filter.{k//8}.{f}.accept"] += 1
                    self._last_reject[k] = None
                    if count:
                        self.hits["filtered_pass"] += 1
            elif count:
                self.hits["filtered_reject"] += 1
                if count == f:
                    self.hits[f"filter.{k//8}.{f}.reject"] += 1
                last = self._last_reject[k]
                if last is not None and (self.now-last) & 65535 <= f+1:
                    self.hits["filter.noise"] += 1
                self._last_reject[k] = self.now
        super()._filter()

    def _operands(self, t, w, op, rd, name):
        h, r = self.hits, self.regs[t]
        ra, rb = w >> 22 & 7, w >> 19 & 7
        imm = bool(w & 0x40000)
        mode = MODES[imm]
        a, b = r[ra], r[rb]
        if op <= 2 and name != "reserved":
            if imm:
                b = w & 65535
            else:
                h[f"rb.{rb}"] += 1
            h[f"rd.{rd}"] += 1
            h[f"ra.{ra}"] += 1
            h[f"{name}.{mode}"] += 1
            if b in BOUNDARY:
                h[f"operand.{b}"] += 1
            if name == "ADD" and a <= 65535 and a + b > 65535:
                h["alu.carry"] += 1
            if name == "SUB" and a < b:
                h["alu.borrow"] += 1
            if name in ("SHL", "SHR"):
                h[f"shift.{b & 15}"] += 1
                if b > 15:
                    h["shift.upper"] += 1
        elif op in (3, 4):
            if (a & 1023) + (w & 1023) > 1023:
                h[f"{name}.wrap"] += 1
        elif name == "PINS" and self.filters[:8] != self.filters[8:]:
            h["filter.independent"] += 1
        elif op == 7 and rd < 6:
            if imm:
                b = w >> 10 & 255
                if b >= 128:
                    h[f"{name}.imm8_high"] += 1
            if (a ^ b) & 0x8000:
                h[f"{name}.sign"] += 1
            if a == b:
                h[f"{name}.equal"] += 1
            if abs(a-b) == 1:
                h[f"{name}.adjacent"] += 1
            if a != b and not (a ^ b) & 255:
                h[f"{name}.upper_only"] += 1
        elif op == 8:
            if not imm and a > 1023:
                h["jump.indirect_high"] += 1
            if not imm and rd == ra and w & 0x20000:
                h["jump.alias"] += 1
            if self.pc[t] == 1023 and w & 0x20000:
                h["link.wrap"] += 1
        elif op == 9 or op == 7 and rd == 6:
            pin, level = w >> 17 & 31, w >> 16 & 1
            delta = (self.now-r[7]) & 65535
            if op == 7:
                h[f"bpin.{pin}.{level}"] += 1
                if pin == 24 and delta in DELTAS:
                    h[f"time.bpin.{delta}.{level}"] += 1
            else:
                if w & 1024:
                    active = name == "cancel"
                    setting = self.cancel[t]
                    h[f"cancel.source.{setting & 31}.{setting >> 5}"] += 1
                    h[f"cancel.{t}.{setting >> 5}.{'yes' if active else 'no'}"] += 1
                    if not self._cancel_written[t] and self.hits["reset_running"]:
                        h["cancel.reset"] += 1
                    if len(set(self.cancel)) == 4:
                        h["cancel.distinct"] += 1
                    if setting & 31 == 24:
                        h["time.cancel"] += 1
                    if active and self._pin(t, pin) != level:
                        h["cancel.not_ready"] += 1
                    if active:
                        return
                if pin == 24:
                    if not delta:
                        h["time.wait_equal"] += 1
                    if delta & 32768:
                        h["time.wait_before"] += 1
                if self._pin(t, pin) == level:
                    h[f"wait.pin.{pin}"] += 1
                    target = w >> 11 & 31
                    if rd >= 3:
                        h[f"write.{rd}.{target}"] += 1
                    elif rd and target == 24:
                        h["time.action"] += 1


    def step(self, ui=0, uio=0, rst_n=True):
        self.record += 1
        self._driven.clear()
        return super().step(ui, uio, rst_n)

    def count_config_edges(self, records):
        # Join real CFG writes with another port's move on the recorded pins.
        # For filter writes the selected pad must also rise in that clock.
        for n, t, arg, pin, port, increase in self.changes:
            for delta in (-1, 0, 1):
                index = n+delta
                output = self.high_drives.get((index, port))
                if output is None:
                    continue
                if arg < 2:
                    offset = 6*(index-1)+1+arg
                    bit = 1 << (pin & 7)
                    if not records[offset] & bit or records[offset-6] & bit:
                        continue
                byte = 6*index + (3 if output >= 16 else 4)
                change = records[byte] ^ records[byte-6]
                if output < 16:
                    change |= records[byte+1] ^ records[byte-5]
                if change & (1 << (output & 7)):
                    self.hits[f"cfg.{arg}.{t}.{increase}.{delta}"] += 1

    def _conflict(self, i, v, owner):
        p = self.owners[i]
        if p is None or v > 2 or (i >= 16 and v == 2):
            return
        low = next(t for t, q in enumerate(self.ports) if q is p)
        bank = "uio" if i < 16 else "uo"
        k = i & 7
        if i < 16:
            current = (self.uio_out >> k & 1) if self.uio_oe >> k & 1 else 2
            if v == 1 and self.od >> k & 1:
                v = 2
        else:
            current = self.uo >> k & 1
        if owner is not None:
            high = next(t for t, q in enumerate(self.ports) if q is owner)
            winner = self._driven.get(i, "idle")
            if v != (current if winner == "idle" else winner):
                self.hits[f"priority.{low}.{high}.{bank}.{winner}.{v}"] += 1
        elif v != current:
            t, w = self._issue
            op = "out" if w >> 28 == 6 else {6: "left", 7: "right"}.get(w >> 25 & 7, "wait")
            if p.ctl & 64 and (self.pins >> (p.ctl & 31) & 1) != (p.ctl >> 5 & 1):
                state = "closed"
            else:
                state = "active" if p.active else "queued" if p.busy else "idle"
            self.hits[f"guard.{low}.{t}.{bank}.{state}.{op}.{v}"] += 1

    def _drive(self, i, v, owner=None):
        if 8 <= i < 24 and self.owners[i] is not owner:
            self.hits["thread_blocked" if owner is None else "owner_conflict"] += 1
            self._conflict(i, v, owner)
        elif 8 <= i < 24:
            if owner is not None:
                if v == 1:
                    self.high_drives[self.record, id(owner)] = i
                self._driven[i] = v
            if i < 16 and v == 1 and self.od >> (i-8) & 1:
                self.hits["open_drain"] += 1
            if i < 16 and v in (0, 1) and self.od >> (i-8) & 1:
                k = i-8
                if owner is None:
                    source = "out" if self._issue[1] >> 28 == 6 else "wait"
                else:
                    source = "sched" if self._due_drive == (self.record, id(owner)) else "shift"
                if self.od_written >> k & 1:
                    if (self.uio_oe >> k & 1) == v:
                        edge = "release" if v else "sink"
                        self.hits[f"od.{source}.{k}.{edge}"] += 1
                elif v and self.uio_out & self.uio_oe & (1 << k):
                    self.hits[f"od.{source}.{k}.first"] += 1
        super()._drive(i, v, owner)

    def _execute(self, t, w):
        self._issue = t, w
        p, pc, r = self.ports[t], self.pc[t], self.regs[t]
        op, rd, sub = w >> 28, w >> 25 & 7, w >> 16 & 3
        arg, addr = w >> 22 & 15, (r[w >> 22 & 7] + w) & 1023
        name = "reserved"
        if op < 3 and op*4+sub < 11:
            name = ALU[op*4+sub]
            self.hits["immediate" if w & 0x40000 else "register"] += 1
        elif op == 3:
            name = "LD"
            if self.store == (self.now-1, addr):
                self.hits["forward"] += 1
        elif op == 4:
            name = "ST"
            self.store = self.now, addr
        elif op == 5 and w & 7 < 6:
            name = SOURCES[w & 7]
            if name == "FLAGS":
                if self._closed_ctl[t]:
                    self.hits["gate.closed_flags"] += 1
                    self._closed_ctl[t] = False
                if self._disabled[t]:
                    self.hits["flags."+self._disabled[t]] += 1
                    self._disabled[t] = None
                if self.hits["port.restart"] and p.tx == p.rx == p.ctl == p.tper == p.rper == 0:
                    self.hits["port.restarted_flags"] += 1
        elif op == 6 and w & 3 < 3:
            name = ("UIO", "OUT", "REL")[w & 3]
        elif op == 7 and rd < 7:
            name = COND[rd]
        elif op == 8:
            name = "JMP"
            if w & 0x20000:
                self.hits["link"] += 1
            if not w & 0x40000:
                self.hits["indirect"] += 1
        elif op == 9:
            name = ACT[rd]
            if w & 1024 and self._pin(t, self.cancel[t] & 31) == self.cancel[t] >> 5:
                if self._pin(t, w >> 17 & 31) == sub & 1:
                    self.hits["cancel_ready"] += 1
                name = "cancel"
        elif op == 10:
            self._disabled[t] = None
            if sub == 0:
                name = CFG[arg] if arg < 9 else "reserved"
                if arg < 9:
                    self.hits[f"{name}.{MODES[bool(w & 0x40000)]}"] += 1
                    if p.rxf:
                        self.hits[f"full_cfg.{arg}"] += 1
            else:
                name = ("", "PUT", "SCHED", "CLR" if arg & 1 else "GET")[sub]
                if name in ("PUT", "SCHED") and not p.tx & 0x8000 and not p.abt:
                    self.hits["disabled."+name] += 1
                    self._disabled[t] = name
                if name == "SCHED" and arg & 3 == 3:
                    self.hits["reserved.SCHED"] += 1
                    name = "reserved"
            if p.abt and name in ("PUT", "SCHED"):
                self.hits["abort_" + name.lower()] += 1
            self.command = (self.now, p, name, arg, p.rxf)
            # Model.step skips _advance on a disabled, ungated port. The
            # command can still request both side resets in this clock.
            if not ((p.tx | p.rx) & 0x8000 or p.ctl & 64):
                command = "CFG" if name in CFG else name
                observe(self.hits, requests(p, self.pins, 0, self.now, False, command, arg, p.rxf))
        self._operands(t, w, op, rd, name)
        cmd = super()._execute(t, w)
        if op == 8 or name == "cancel" or (op == 7 and rd < 7 and self.pc[t] != (pc+1) & 1023):
            kind = name
            if op == 8:
                if w & 0x40000:
                    kind = "direct"
                elif not w & 0x20000:
                    kind = "reg"
                else:
                    kind = "alias" if (w >> 22 & 7) == rd else "link"
                if pc & 255 == 255 and w & 0x20000 and r[rd] == (pc+1) & 1023:
                    self.hits[f"link.carry.{pc >> 8}"] += 1
            self.hits[f"path.{kind}.{t}.{pc >> 8}.{self.pc[t] >> 8}"] += 1
        self.hits["issued"] += 1
        if name == "reserved":
            self.hits[f"reserved.{op}"] += 1
        self._linear[t] = self._linear[t]+1 if self.pc[t] == (pc+1) & 1023 else 0
        if self._linear[t] == 257:
            self.hits["pc.linear"] += 1
        if self.now == 65535:
            self.hits["time.wrap"] += 1
        if pc & 255 == 255 and op not in (7, 8) and self.pc[t] == (pc+1) & 1023:
            self.hits[f"page.{pc >> 8}"] += 1
        if op == 9 and name != "cancel" and self.pc[t] == pc:
            name = "wait_retry"
        if name not in ("wait_retry", "reserved") and not (
                name in ("PUT", "GET", "JMP") and self.pc[t] == pc):
            self.hits["retired"] += 1
            self.hits[f"retired.{t}"] += 1
        if op == 7 and rd < 7 and w & 1023 != (pc+1) & 1023:
            taken = self.pc[t] == w & 1023
            self.hits["taken" if taken else "fallthrough"] += 1
            if taken:
                self.hits["branch.forward" if self.pc[t] > pc else "branch.backward"] += 1
            if rd < 6:
                mode = MODES[bool(w & 0x40000)]
                self.hits[f"{name}.{mode}.{'yes' if taken else 'no'}"] += 1
        self.hits[name] += 1
        return cmd

    def _advance(self, p, edges, reset):
        self._due_drive = None
        # Retain PUT for one more clock, never through a wrap of now.
        if self.command and (self.now-self.command[0]) & 65535 > 1:
            self.command = None
        if not edges and not (p.active or p.full or p.receiving or p.scheduled or
                              p.ctl & 64 or reset or self.command and self.command[0] == self.now):
            return super()._advance(p, edges, reset)
        name, arg, full = "", 0, p.rxf
        if self.command and self.command[0] == self.now and self.command[1] is p:
            _, _, name, arg, full = self.command
        h, pins = self.hits, self.pins
        opened = not p.ctl & 64 or (pins >> (p.ctl & 31) & 1) == (p.ctl >> 5 & 1)
        command = "CFG" if name in CFG else name
        observe(h, requests(p, pins, edges, self.now, id(p) in self._closed, command, arg, full))
        if opened:
            self._closed.discard(id(p))
        else:
            self._closed.add(id(p))
        closing = not opened and p.was_open
        clearing = name == "CLR" and arg & 8
        if closing:
            h["gate_close"] += 1
            if p.owed and not reset & 2:
                self._owed_closed.add(id(p))
                h["gate.owed"] += 1
            if p.count or p.receiving:
                h["rx_gate_abort"] += 1
            if not p.tx & 0x8000:
                h["off_close"] += 1
            if name == "PUT" and p.full:
                h["close_put_full"] += 1
            elif name in ("PUT", "SCHED"):
                h["close_" + name.lower()] += 1
            if reset & 2:
                h["ctl_close" if reset & 16 else "reset_close"] += 1
            if clearing:
                h["clear_abt"] += 1
        elif (not opened and reset & 2 and p.tx & 0x8000 and self.owners[p.output] is p
              and 8 <= p.output < 16 and self.uio_oe >> (p.output-8) & 1):
            h["closed_reset"] += 1
        elif opened and not p.was_open and p.ctl & 64 and (p.abt or p.full):
            h["gate_reopen"] += 1
        elif not opened and name == "PUT" and not p.abt:
            h["closed_put"] += 1
        if opened and id(p) in self._owed_closed and name == "PUT" and not p.abt:
            self._owed_closed.remove(id(p))
            h["gate.after_owed"] += 1
        for side, config in (("tx", p.tx), ("rx", p.rx)):
            if not opened or not config & 0x8000:
                continue
            select, mask = config >> 11 & 3, 1 << (config >> 6 & 31)
            back = select < 2 and bool(pins & mask) != select
            edge = edges & mask and not back
            external = config & 0x2000
            if side == "tx":
                event = edge if external else p.active and not p.timer
                ask = event and (not p.active or not p.left)
                load = p.full and (ask or not p.active and (
                    not external or config & 1 or p.owed and not (edges & mask and back)))
                shift = event and p.active and p.left
                due = p.scheduled and not (self.now - p.time) & 0x8000
                if due:
                    self._due_drive = self.record, id(p)
                    if reset & 2:
                        h["reset_due"] += 1
                        if (p.value == 2 and 8 <= p.output < 16 and self.owners[p.output] is p
                                and self.uio_oe >> (p.output-8) & 1):
                            h["release.reset"] += 1
                    else:
                        h[("schedule_low", "schedule_high", "schedule_release")[p.value]] += 1
                        if name == "SCHED":
                            h["replace_due"] += 1
                        if load or shift:
                            h["schedule_over_shift"] += 1
                            self._last_override[id(p)] = self.now
                        if shift and p.value == 2 and 8 <= p.output < 24 and self.owners[p.output] is p:
                            h["release.uio" if p.output < 16 else "release.uo"] += 1
                            if p.output >= 16:
                                high = pins >> p.output & 1
                                h["release.uo_high" if high else "release.uo_low"] += 1
                        if id(p) in self.wrapped:
                            h["schedule_wrap"] += 1
                            self.wrapped.remove(id(p))
                if name == "SCHED" and not p.abt and self.now > 65500:
                    self.wrapped.add(id(p))
                if reset & 2:
                    if clearing and ask and not p.full and external:
                        h["clear_reset_tx"] += 1
                    if shift:
                        h["reset_shift"] += 1
                    continue
                if name == "PUT" and not p.abt:
                    if load:
                        h["put_load"] += 1
                    if ask and not p.full and external:
                        h["put_edge"] += 1
                if load:
                    h["tx_load"] += 1
                    if p.length == 16:
                        h["tx.word16"] += 1
                    if (self.command and self.command[0] == self.now-1 and
                            self.command[1] is p and self.command[2] == "PUT"):
                        h["put_delayed"] += 1
                    if p.owed and not ask:
                        h["owed_load"] += 1
                    if external and config & 1 and not ask:
                        h["tx_early"] += 1
                if p.owed and edges & mask and back:
                    h["owed_back"] += 1
                    if not p.full:
                        h["owed_expired"] += 1
                if shift:
                    h["tx_shift"] += 1
                    if not due and self._last_override.get(id(p)) == (self.now-1) & 65535:
                        h["schedule.next_bit"] += 1
                    if not external:
                        for boundary in (256, 4096):
                            if p.tper >= boundary:
                                h[f"tx.{boundary}"] += 1
                if ask and not p.full and external:
                    h["tx_empty"] += 1
                    if clearing:
                        h["clear_udf"] += 1
                if not (load or shift):
                    continue
            else:
                sample = edge if external else p.receiving and not p.rtimer
                if not sample:
                    continue
                if reset & 4:
                    if clearing and full and p.count == p.ctl >> 12:
                        h["clear_reset_rx"] += 1
                    h["reset_sample"] += 1
                    continue
                if not external and not p.count and back:
                    h["false_start"] += 1
                    continue
                h["rx_sample"] += 1
                if p.count == p.ctl >> 12:
                    h["rx_complete"] += 1
                    if p.count == 15:
                        h["rx.word16"] += 1
                    if not external and p.count:
                        for boundary in (256, 4096):
                            if p.rper >= boundary:
                                h[f"rx.{boundary}"] += 1
                    if name == "GET":
                        h["get_full_sample" if full else "get_empty_sample"] += 1
                    elif full:
                        h["rx_overflow"] += 1
                        if clearing:
                            h["clear_ovf"] += 1
            h[side + ("_edge" if external else "_timer")] += 1
            h[side + ("_msb" if config & 0x4000 else "_lsb")] += 1
            if external and edge:
                h[side + ("_fall", "_rise", "_both2", "_both3")[select]] += 1
        return super()._advance(p, edges, reset)
