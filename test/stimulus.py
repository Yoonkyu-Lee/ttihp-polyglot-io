"""ISA-only stimulus and dynamic coverage. All times are execution clocks."""

from collections import Counter
from dataclasses import dataclass
from random import Random

from model import Model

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
""".split())


def serial(words):
    for _ in range(8):
        yield 128, 0, False
    for _ in range(4):
        yield 128, 0, True
    for word in words:
        for k in reversed(range(32)):
            bit = word >> k & 1
            for ui in (bit, bit | 2, bit | 2, bit):
                yield ui, 0, True
    for _ in range(5):
        yield 0, 0, True


def reset():
    for _ in range(8):
        yield 0, 0, False


class ResetSync:
    """ISA Reset and loading: FF1 samples now, logical reset changes next clock."""

    def __init__(self, model):
        self.model = model
        self.sample = False

    def step(self, ui, uio, rst_n):
        previous, self.sample = self.sample, rst_n
        return self.model.step(ui, uio, previous)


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


class Observed(Model):
    """Count instructions actually issued and events at their sampling clocks."""

    def __init__(self, program, data):
        self.hits = Counter()
        self.command = None
        self.store = None
        self.wrapped = set()
        super().__init__(program, data)

    def _filter(self):
        for k, count in enumerate(self.counts):
            if count:
                if not (self.sync ^ self.level) >> k & 1:
                    self.hits["filtered_reject"] += 1
                elif count >= self.filters[k]:
                    self.hits["filtered_pass"] += 1
        super()._filter()

    def _drive(self, i, v, owner=None):
        if 8 <= i < 24 and self.owners[i] is not owner:
            self.hits["thread_blocked" if owner is None else "owner_conflict"] += 1
        elif 8 <= i < 16 and v == 1 and self.od >> (i-8) & 1:
            self.hits["open_drain"] += 1
        super()._drive(i, v, owner)

    def _execute(self, t, w):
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
            if sub == 0:
                name = CFG[arg] if arg < 9 else "reserved"
            else:
                name = ("", "PUT", "SCHED", "CLR" if arg & 1 else "GET")[sub]
            if p.abt and name in ("PUT", "SCHED"):
                self.hits["abort_" + name.lower()] += 1
            self.command = (self.now, p, name, arg, p.rxf)
        cmd = super()._execute(t, w)
        if op == 9 and self.pc[t] == pc:
            name = "wait_retry"
        if op == 7:
            self.hits["taken" if self.pc[t] == w & 1023 else "fallthrough"] += 1
        self.hits[name] += 1
        return cmd

    def _advance(self, p, edges, reset):
        if not edges and not (p.active or p.full or p.receiving or p.scheduled or
                              p.ctl & 64 or reset or self.command and self.command[0] == self.now):
            return super()._advance(p, edges, reset)
        name, arg, full = "", 0, p.rxf
        if self.command and self.command[0] == self.now and self.command[1] is p:
            _, _, name, arg, full = self.command
        h, pins = self.hits, self.pins
        opened = not p.ctl & 64 or (pins >> (p.ctl & 31) & 1) == (p.ctl >> 5 & 1)
        closing = not opened and p.was_open
        clearing = name == "CLR" and arg & 8
        if closing:
            h["gate_close"] += 1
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
                    if reset & 2:
                        h["reset_due"] += 1
                    else:
                        h[("schedule_low", "schedule_high", "schedule_release")[p.value]] += 1
                        if name == "SCHED":
                            h["replace_due"] += 1
                        if load or shift:
                            h["schedule_over_shift"] += 1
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
