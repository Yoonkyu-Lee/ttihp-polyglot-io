"""Self-test with pin-level responders and single-fault trace variants."""
import unittest
from dataclasses import replace
from pathlib import Path
from random import Random

import check_uart as uart
import check_spi as spi
import check_i2c as i2c
from pins import NS, SECOND, REQUIRED, RECOMMENDED, LIMIT, Z, X, Sim, Wave, resolve

MODULES = uart, spi, i2c
CASES = [(m, c) for m in MODULES for c in m.scenes()]
NAMES = [c.name for _, c in CASES if c.grade == REQUIRED]
CLOCKS = (50000000, 60000000)
SEEDS = (41, 137, 631)


def ceildiv(n, d):
    return -(-n//d)


class Clocked(Sim):
    """Event-sparse clock domain. Skip cycles on which no register changes."""
    PAD = 5000

    def __init__(self, board, hz, phase, inputs, filtered=False):
        super().__init__()
        self.board, self.hz, self.phase = board, hz, phase
        self.cycle = -1
        self.samples = {}
        self.stable = {}
        self.filter_cycles = ceildiv(50000*hz, SECOND) if filtered else 0
        for pin, idle in inputs.items():
            self.wave.put(pin, 0, idle)
            board.listen(pin, lambda v, p=pin: self.input(p, v))

    def time(self, cycle):
        return self.phase+cycle*SECOND//self.hz

    def schedule(self, cycle, fn, *args):
        def on_tick():
            self.now, self.cycle = self.board.now, cycle
            fn(*args)
        self.board.after(self.time(cycle)-self.board.now, on_tick)

    def input(self, pin, v):
        # First FF samples the pad at edge n. FF2 sees that value at n+1.
        n = max(0, ceildiv((self.board.now+self.PAD-self.phase)*self.hz, SECOND))
        key = (pin, n)
        if key not in self.samples:
            self.schedule(n+1, self.sync, key)
        self.samples[key] = v

    def sync(self, key):
        p, n = key
        v = self.samples.pop(key)
        if self.stable.get(p, (None,))[0] == v:
            return
        self.stable[p] = (v, n)
        if self.filter_cycles:
            # UM10204 Table 10 [8]. Require stable samples spanning 50 ns.
            # Resolve the last FF2 sample before deciding on that same tick.
            self.schedule(self.cycle+self.filter_cycles, self.after, 0, self.accept, p, v, n)
        else:
            self._publish(p, v)

    def accept(self, p, v, n):
        if self.stable[p] == (v, n):
            self._publish(p, v)

    def after(self, delay, fn, *args):
        if delay < 0:
            raise ValueError("missed clock deadline")
        self.schedule(max(0, self.cycle)+ceildiv(delay*self.hz, SECOND), fn, *args)

    def drive(self, who, pin, v):
        if self.cycle < 0:
            self.board.drive(who, pin, v)
        else:
            # Register the decision on the following clock, then cross the output pad.
            delay = self.time(self.cycle+1)+self.PAD-self.board.now
            self.board.after(delay, self.board.drive, who, pin, v)


def clock_uart(s, c):
    for pin in ("tx", "err", "brk"):
        s.drive("dut", pin, int(pin == "tx"))
    busy = False
    next_tx = 0
    def start(v):
        nonlocal busy
        if v or busy:
            return
        busy = True
        s.start(receive(s.cycle))
    def receive(first):
        nonlocal busy, next_tx
        frame = []
        for j in range(10):
            votes = 0
            for offset in (7, 8, 9):
                sample = first + round((16*j+offset)*s.hz/(16*c.baud))
                yield (sample-s.cycle)*SECOND//s.hz
                votes += s.read("rx")
            frame.append(int(votes >= 2))
        busy = False
        if frame[0] or not frame[-1]:
            s.drive("dut", "err", 1)
            return
        tx = max(next_tx, s.cycle)
        for j, level in enumerate(frame):
            s.schedule(tx+round(j*s.hz/c.baud), s.drive, "dut", "tx", level)
        next_tx = tx+round(10*s.hz/c.baud)
        s.schedule(next_tx, lambda: None)
    s.listen("rx", start)


def echo(s, c):
    t = c.period
    for p in ("tx", "err", "brk"):
        s.drive("dut", p, int(p == "tx"))
    if c.tx_break:
        s.after(t, s.drive, "dut", "tx", 0)
        s.after((1+c.tx_break)*t, s.drive, "dut", "tx", 1)
        return
    free = busy = 0
    def toggle(pin):
        s.drive("dut", pin, 1-s.read(pin))
    def receive(a):
        nonlocal free, busy
        data = []
        for i in range(2+c.bits+(c.parity != "N")):
            u = a+c.sample_phase+i*t+t//2
            yield u-round(t/16)-s.now
            votes = [s.read("rx")]
            for _ in range(2):
                yield round(t/16)
                votes.append(s.read("rx"))
            data.append(sorted(votes)[1])
            if not i and data[0]:
                busy = s.now
                return
        busy = s.now
        if not any(data) and s.read("rx") == 0:
            yield ("rx", 1, a+round(c.length*t)+1-s.now)
            if s.now > a+round(c.length*t):
                toggle("brk")
                return
        if not data[-1] or (c.parity != "N" and sum(data) % 2 != (c.parity == "E")):
            toggle("err")
            return
        launch = max(s.now+t//8, free)
        for j, b in enumerate(data):
            s.after(launch-s.now+j*t, s.drive, "dut", "tx", b)
        free = launch+round(c.length*t)
        s.after(free-s.now, lambda: None)
    def edge(v):
        nonlocal busy
        if v == 0 and s.now >= busy:
            busy = s.now+round((c.length-c.stop+0.55)*t)
            s.start(receive(s.now))
    s.listen("rx", edge)


def spi_target(s, c, wrong_edge=False):
    s.drive("dut", "miso", Z)
    n = word = 0
    reply = 0x96
    def shift():
        b = (reply >> (n if c.lsb else 7-n)) & 1
        s.after(0 if isinstance(s, Clocked) else 8000, s.drive, "dut", "miso", b)
    def cs(v):
        nonlocal n, word, reply
        n = word = 0
        reply = 0x96
        if v:
            s.after(0 if isinstance(s, Clocked) else 12000, s.drive, "dut", "miso", Z)
        elif c.mode in (0, 2):
            shift()
    def clock(v):
        nonlocal n, word, reply
        if s.read("cs"):
            return
        sample = v == int(c.mode in (0, 3))
        if sample != wrong_edge:
            word |= s.read("mosi") << (n if c.lsb else 7-n)
            n += 1
            if n == 8:
                reply, n, word = (word+1) % 256, 0, 0
        if not sample:
            shift()
    s.listen("cs", cs)
    s.listen("sck", clock)


def spi_controller(s, c):
    for pin, val in (("cs", 1), ("sck", c.mode >> 1), ("mosi", 0)):
        s.drive("dut", pin, val)
    def send():
        yield ("go", 1)
        yield 50000
        s.drive("dut", "cs", 0)
        reply = 0x1D
        half = c.half
        margin = half
        if isinstance(s, Clocked):
            clocks = ceildiv(s.hz, 2*c.hz)
            half = clocks*SECOND//s.hz
            # Reserve a cycle if the first/last half-period is fractional in ps.
            margin = (clocks+int(bool(clocks*SECOND % s.hz)))*SECOND//s.hz
        for j in range(4):
            word = 0
            valid = True
            for n in range(8):
                shift = n if c.lsb else 7-n
                bit = X if reply == X else reply >> shift & 1
                for edge in range(2):
                    if not edge and not c.mode % 2:
                        s.drive("dut", "mosi", bit)
                    yield margin if j == n == edge == 0 else half
                    s.drive("dut", "sck", (c.mode >> 1) ^ (1-edge))
                    if edge == c.mode % 2:
                        sample = s.read("miso")
                        valid &= sample in (0, 1)
                        word |= int(sample == 1) << shift
                    elif c.mode % 2:
                        s.drive("dut", "mosi", bit)
            reply = (word+1) % 256 if valid else X
        yield margin
        s.drive("dut", "cs", 1)
        yield c.period
    s.start(send())


def controller(s, c):
    # The clocked controller always observes external falling edges, even
    # when the test fixture does not announce a competitor.
    m = i2c.Master(s, replace(c, race="multi") if isinstance(s, Clocked) else c, "dut")
    for p in ("scl", "sda"):
        s.drive("dut", p, Z)
    if c.race == "own" or isinstance(s, Clocked):
        i2c.Memory(s, replace(c, address=c.own, stretch=(), nack=()), "dut")
    def operation():
        a = 2*c.address
        yield from m.begin()
        for b in (a, 0):
            if not (yield from m.write(b)):
                return
        yield from m.begin(True)
        if not (yield from m.write(a+1)):
            return
        buf = []
        for j in range(4):
            buf.append((yield from m.read(j == 3)))
        yield from m.stop()
        yield from m.begin()
        for b in (a, 8, *(255-x for x in buf)):
            if not (yield from m.write(b)):
                return
    yield ("go", 1)
    while True:
        try:
            yield from operation()
            yield from m.stop()
            return
        except i2c.Lost:
            while True:
                yield ("sda", 1)
                if s.read("scl"):
                    break
                yield ("sda", 0)
            yield c.limits[6]*NS


def capture(mod, c, wrong_edge=False, clock=None, reverse=False):
    s = i2c.bus(c) if mod == i2c else Sim(c.seed)
    mod.peer(s, c)
    board = s
    if clock:
        if mod == uart:
            inputs = {"rx": 1}
        elif mod == spi:
            inputs = ({"cs": 1, "mosi": 0, "sck": c.mode >> 1} if c.role == "target"
                      else {"go": 0, "miso": Z})
        else:
            inputs = {"scl": 1, "sda": 1, "go": 0}
        s = Clocked(board, *clock, inputs, filtered=mod == i2c and c.khz == 400)
    if mod == uart:
        (clock_uart if clock else echo)(s, c)
    elif mod == spi:
        if reverse:
            c = replace(c, lsb=not c.lsb)
        if c.role == "target":
            spi_target(s, c, wrong_edge)
        else:
            spi_controller(s, c)
    elif c.op == "sweep":
        i2c.Memory(s, replace(c, delay=0) if clock else c, "dut", 0 if clock else 50000)
        for p in ("scl", "sda"):
            for mv, ua, vol in ((3300, 3000, 400), (1800, 2000, 360), (3300, 6000, 600)):
                board.wave.sweeps.append(i2c.Sweep(p, 0, mv, mv*3//10, mv*7//10, ua, vol,
                                             10000, 400000, 250000, 300000, (Z, Z)))
    elif c.role == "controller":
        s.start(controller(s, c))
    else:
        i2c.Memory(s, replace(c, initial=(0,)*16, delay=0 if clock else c.delay),
                   "dut", 50000 if c.khz == 400 and not clock else 0)
    return board.run()


def exercised(m, c):
    if m == uart:
        if c.tx_break:
            return {"U-13"}
        ids = {"U-7"}
        if c.bits == 8:
            ids.add("U-1" if c.parity == "N" and c.stop == 1 else "U-4")
        if c.low > c.length:
            ids.update(("U-12", "U-15"))
        if c.pulse:
            ids.add("U-9")
        if c.fault:
            ids.add("U-8" if c.fault == "start" else "U-11")
        return ids
    if m == spi:
        ids = {spi.MODES[c.mode], "S-4", "S-5", "S-15", "S-13"}
        ids.update(("S-3", "S-6", "S-7", "S-14") if c.role == "target" else ("S-2", "S-8"))
        if c.abort:
            ids.add("S-12")
        return ids
    ids = {1, 2, 4, 5, 6, 18, 19, 20, 21, 23, 25, 26, 29, 30}
    if c.op in ("memory", "single", "partial", "sweep") and not c.nack:
        ids.update((3, 7, 8, 9, 22, 24, 27, 28, 43))
    if c.op == "sweep":
        ids.update(range(34, 42))
    if c.op == "reserved":
        ids.add(16)
    if c.stretch:
        ids.update((10, 42) if c.role == "controller" else (11,))
    if c.spike:
        ids.update((15, 33, 44))
    if c.race:
        ids.update((12, 13, 45))
        if c.race == "own":
            ids.update((14, 46))
    if c.khz == 400:
        ids.update((31, 32))
    return {f"I-{i}" for i in ids}


class Good(unittest.TestCase):
    def test_clocked(self):
        for hz in CLOCKS:
            for seed in SEEDS:
                rng = Random(seed)
                covered = set()
                for mod, c in CASES:
                    if c.grade != REQUIRED:
                        continue
                    phase = rng.randrange(SECOND//hz)
                    with self.subTest(scene=c.name, hz=hz, seed=seed, phase=phase):
                        w = capture(mod, c, clock=(hz, phase))
                        report = mod.check(w, c)
                        self.assertFalse(report.failures(), report.failures())
                        active = {i for i, result in report.items() if result.status == "PASS"}
                        self.assertFalse(exercised(mod, c)-active, exercised(mod, c)-active)
                        covered.update(active)
                missing = set.union(*(m.MUST for m in MODULES))-covered
                self.assertFalse(missing, (hz, seed, missing))

    def test_scene_contract(self):
        for mod, c in CASES:
            if mod == uart and c.pulse:
                self.assertEqual(c.grade, LIMIT if c.baud > 115200 else RECOMMENDED)
            if mod == spi and c.grade == REQUIRED:
                self.assertEqual(c.release_ps, c.half)
                self.assertEqual((c.disable, c.select_margin, c.min_width, c.min_hz, c.tv), (None,)*5)
                self.assertEqual((c.target_su, c.target_hold, c.controller_su, c.controller_hold),
                                 (0, 0, 0, 0))
        for mod, c in CASES:
            if mod == spi and c.name.endswith((".edge", ".kl03", ".setup")):
                self.assertEqual(c.grade, LIMIT)

    def test_scenes(self):
        covered = set()
        for mod, c in CASES:
            with self.subTest(scene=c.name):
                w = capture(mod, c)
                results = mod.check(w, c)
                self.assertFalse(results.failures(), (c.name, results.failures()))
                active = {i for i, v in results.items() if v.status == "PASS"}
                self.assertFalse(exercised(mod, c)-active, (c.name, exercised(mod, c)-active))
                if c.grade == REQUIRED:
                    covered.update(active)
                for v in results.values():
                    self.assertEqual(v.status == "NOT_RUN", v.count == 0)
        self.assertFalse(set.union(*(m.MUST for m in MODULES)) - covered,
                         set.union(*(m.MUST for m in MODULES)) - covered)

    def test_manifest(self):
        names = Path(__file__).with_name("required.txt").read_text(encoding="utf8").splitlines()
        self.assertEqual(sorted(NAMES), sorted(names))
        self.assertEqual(len(set(c.name for _, c in CASES)), len(CASES))

    def test_seed(self):
        for m in MODULES:
            c = m.Config(phase_span=20000, seed=41)
            w = capture(m, c)
            self.assertEqual(w.lines, capture(m, c).lines)
            self.assertNotEqual(w.lines, capture(m, replace(c, seed=42)).lines)
            self.assertFalse(m.check(w, c).failures())

    def test_empty_and_unknown(self):
        for m in MODULES:
            w = Wave()
            self.assertTrue(all(v.status == "NOT_RUN" for v in m.check(w, m.Config()).values()))
            w.put({uart:"tx", spi:"miso", i2c:"sda"}[m], 0, X)
            self.assertTrue(m.check(w, m.Config()).failures())

    def test_resolution(self):
        self.assertEqual(resolve([Z, Z], 0), 0)
        self.assertEqual(resolve([Z, 0], 1), 0)
        self.assertEqual(resolve([0, 1]), X)
        s = Sim(42, {"p": 1}, {"p": (80, 30)})
        s.drive("dut", "p", 0)
        s.after(40, s.drive, "peer", "p", 1)
        s.after(50, s.drive, "peer", "p", Z)
        s.after(70, s.drive, "dut", "p", Z)
        s.after(90, s.drive, "peer", "p", 0)
        self.assertEqual(s.run(40).at("p", 40), X)
        self.assertEqual(s.run().at("p", 150), 0)
        self.assertRaises(ValueError, s.after, 1.5, print)

    def test_digital_only(self):
        c = i2c.Config()
        w = capture(i2c, c)
        w.spans.clear()
        w.lines = {k:v for k,v in w.lines.items() if isinstance(k, str)}
        report = i2c.check(w, c)
        for i in (1, 26, 29, 30, 31, 32, *range(34, 42)):
            self.assertEqual(report[f"I-{i}"].status, "NOT_RUN")

    def test_inclusive_limits(self):
        for mod, c in ((spi, spi.Config(tv=8000, disable=12000)),
                       (spi, spi.Config(controller_su=158666, target_hold=176666)),
                       (uart, uart.Config(error_per_mille=0)),
                       (i2c, i2c.Config(delay=800000)),
                       (i2c, i2c.Config(khz=100, delay=3350000)),
                       (i2c, i2c.Config(low=1750000, high=600000))):
            with self.subTest(name=c.name):
                self.assertFalse(mod.check(capture(mod, c), c).failures())
        c = i2c.Config()
        for delta in (-150000, 950000):
            w = capture(i2c, c)
            move(w, "sda", 2, delta)
            r = i2c.check(w, c)
            self.assertEqual(r["I-25"].status, "PASS")
            self.assertEqual(r["I-26"].status, "PASS")
        w = capture(i2c, c)
        delay_ack(w, c, 900000)
        self.assertEqual(i2c.check(w, c)["I-9"].status, "PASS")

    def test_uart_baud(self):
        for parity, bound in (("N", 20), ("E", 15), ("O", 15)):
            for error in (-bound, bound):
                c = uart.Config(words=(0,), parity=parity)
                w = capture(uart, c)
                retime_tx(w, error)
                self.assertFalse(uart.check(w, c).failures())
                w = capture(uart, c)
                retime_tx(w, error+(1 if error > 0 else -1))
                self.assertEqual(uart.check(w, c)["U-10"].status, "FAIL")
        c = uart.Config()
        w = capture(uart, c)
        move(w, "tx", 2, 35000)
        self.assertFalse(uart.check(w, c).failures())

    def test_uart_phase(self):
        # Only the slow receiver and late phases miss this transition.
        c = uart.Config(words=(0x55,))
        w = capture(uart, c)
        move(w, "tx", 3, -420000)
        origin = w.edges("tx", 0)[0]
        bits = (0, 1, 0, 1, 0, 1, 0, 1, 0, 1)
        for skew in (0, 20):
            self.assertIsNone(uart.votes(w, origin, bits, c.baud, skew))
        self.assertRegex(uart.check(w, c)["U-10"].reason, r"RX -20 per mille, phase [1-9]")

    def test_spi_limits(self):
        c = spi.Config()
        w = capture(spi, c)
        move(w, ("dut", "miso"), -1, c.half-12000)
        self.assertFalse(spi.check(w, c).failures())
        self.assertEqual(spi.check(w, spi.kl03(c))["S-7"].status, "FAIL")
        for role in ("target", "controller"):
            c = spi.Config(role=role)
            w = capture(spi, c, clock=(50000000, 1))
            self.assertFalse(spi.check(w, c).failures())
            if role == "controller":
                self.assertEqual(spi.check(w, replace(c, min_hz=2900000))["S-13"].status, "FAIL")

    def test_spi_width(self):
        # Vary the width threshold without changing the period or data.
        c = spi.Config(role="controller")
        w = capture(spi, c)
        self.assertFalse(spi.check(w, replace(c, min_width=c.half)).failures())
        r = spi.check(w, replace(c, min_width=c.half+1))
        self.assertEqual(r["S-13"].reason, "short SCK pulse")


def retime_tx(w, per_mille):
    first = w.edges("tx", 0)[0]
    w.lines["tx"] = [(first+round((u-first)*1000/(1000+per_mille)), v) if u >= first else (u,v)
                     for u, v in w.events("tx")]


def move(w, pin, index, delta):
    line = w.lines[pin]
    t, v = line[index]
    if (pin, t) in w.spans:
        w.spans[pin, t+delta] = w.spans.pop((pin, t))
    line[index] = (t+delta, v)
    line.sort()


def force(w, pin, start, stop, value):
    line = w.lines[pin]
    last = next((v for u, v in reversed(line) if u <= stop), Z)
    changed = [(t, v) for t, v in line if not start <= t <= stop]
    changed.extend(((start, value), (stop, last)))
    line.clear()
    for t, v in sorted(changed):
        if not line or line[-1][1] != v:
            line.append((t, v))


def flip(w, pin, a, b):
    force(w, pin, a, b, 1-w.at(pin, a))


def disturb_spi(w, c, k, group=0):
    start = w.edges("cs", 0)[group]
    a = w.between("sck", start, w.end)[2*k+c.mode%2][0]
    flip(w, "miso" if c.role == "target" else "mosi", a-30000, a+10000)


def reorder(w, pin, a, period, order):
    data = [w.at(pin, a+j*period+period//2) for j in range(8)]
    for j, source in enumerate(order):
        force(w, pin, a+j*period, a+(j+1)*period, data[source])


def shifted_reply(w, c, order):
    # Send the complete wrong byte at legal setup/hold times.
    first = w.edges("cs", 0)[0]
    launch = w.between("sck", first, w.end)[2*48-1][0]+8000
    reorder(w, "miso", launch, c.period, order)


def i2c_slots(w, c):
    r = i2c.Report(i2c.IDS, w, "I-1")
    return [slots for k, _, slots in i2c.decode(i2c.clean(w, c, r), r, c) if k != "P"]


def corrupt_slot(w, c, segment, k):
    f, h, v, _ = i2c_slots(w, c)[segment][k]
    b = next(t for t in w.edges("scl", 0) if t > h)
    force(w, "sda", f+300000, b+100000, 1-v)


def bad_sweep(w, index, **changes):
    w.sweeps[index] = replace(w.sweeps[index], **changes)


def faults():
    u = uart.Config()
    for name, c, ids, fault in (
        ("stop_short_clock", u, "U-1 U-3", lambda w: move(w, "tx", 2, -200000)),
        ("slow_baud", replace(u, baud=9600), "U-2", lambda w: retime_tx(w, -21)),
        ("fast_baud", u, "U-1 U-3", lambda w: retime_tx(w, 21)),
        ("phase_vote", replace(u, words=(0x55,)), "U-1 U-10", lambda w: move(w, "tx", 3, -420000)),
        ("wrong_parity", replace(u, parity="O"), "U-4", lambda w: move(w, "tx", 2, u.period)),
        ("drop_tail", u, "U-6 U-7", lambda w: w.lines["tx"].__delitem__(slice(-4, None))),
        ("false_start_echo", replace(u, fault="start"), "U-8",
         lambda w: force(w, "tx", w.end-12000000, w.end-10000000, 0)),
        ("single_sample", replace(u, parity="E", pulse=(2, -0.5, 1)), "U-9",
         lambda w: w.put("err", w.end, 1)),
        ("ignore_two_votes", replace(u, parity="E", pulse=(2, -0.5, 2)), "U-9",
         lambda w: w.lines["err"].pop()),
        ("skew_loss", replace(u, ratio=(102, 98)), "U-10",
         lambda w: w.lines["tx"].pop()),
        ("ignore_parity", replace(u, parity="E", fault="parity"), "U-11 U-14",
         lambda w: w.lines["err"].pop()),
        ("ignore_stop", replace(u, fault="frame"), "U-11", lambda w: w.lines["err"].pop()),
        ("repeat_break", replace(u, low=20), "U-12", lambda w: w.put("brk", w.end, 0)),
        ("break_stalls_tx", replace(u, low=11), "U-15", lambda w: move(w, "tx", 2, 200000)),
        ("premature_break", replace(u, low=10), "U-11", lambda w: w.put("brk", w.end, 1)),
        ("reversed_word", u, "U-1", lambda w: reorder(w, "tx", w.events("tx")[1][0]+51*u.period,
                                                      u.period, reversed(range(8)))),
    ):
        yield uart, name, c, ids, fault
    for mode in range(4):
        c = spi.Config(mode=mode)
        yield spi, f"first_{mode}", c, spi.MODES[mode]+" S-5 S-14", lambda w, c=c: disturb_spi(w, c, 0)
    t = spi.Config()
    k = spi.Config(role="controller")
    for name, c, ids, fault in (
        ("missing_clock", k, "S-2", lambda w: w.lines["sck"].pop()),
        ("select_drive", t, "S-3", lambda w: force(w, ("dut", "miso"), 2000, 200000, 1)),
        ("shift_reply", t, "S-4 S-15", lambda w: shifted_reply(w, t, (7,0,1,2,3,4,5,6))),
        ("turnaround_overlap", replace(t, pull=1), "S-7",
         lambda w: force(w, ("dut", "miso"), w.edges("cs", 1)[0]+t.half,
                         w.edges("cs", 1)[0]+t.half+1, 0)),
        ("controller_last", k, "S-4 S-15", lambda w: disturb_spi(w, k, 31)),
        ("late_miso", replace(t, tv=8000), "S-6", lambda w: move(w, "miso", 2, 1)),
        ("miss_setup", replace(t, controller_su=22000), "S-6 S-13", lambda w: move(w, "miso", 2, 136668)),
        ("miss_half_release", t, "S-7", lambda w: move(w, ("dut", "miso"), -1, t.half-12000+1)),
        ("late_release", replace(t, disable=12000), "S-7",
         lambda w: move(w, ("dut", "miso"), -1, 1)),
        ("cs_lead", k, "S-8", lambda w: move(w, "cs", 1, 1)),
        ("cs_lag", k, "S-8", lambda w: move(w, "cs", -1, -1)),
        ("cs_gap", replace(t, s12=True), "S-9", lambda w: move(w, "cs", 3, -1)),
        ("bit_order", t, "S-10", lambda w: shifted_reply(w, t, reversed(range(8)))),
        ("abort_leak", replace(t, abort=7), "S-12", lambda w: disturb_spi(w, t, 8, 1)),
        ("runt_high", spi.kl03(k), "S-13", lambda w: move(w, "sck", 2, -k.half+11666)),
        ("over_speed", k, "S-13", lambda w: move(w, "sck", 3, -2)),
        ("sample_other_edge", replace(t, mode=1), "S-1b S-4", None),
    ):
        yield spi, name, c, ids, fault
    for role in ("target", "controller"):
        for lsb in (False, True):
            yield spi, f"{role}_reverse_{lsb}", spi.Config(role=role, lsb=lsb), (
                "S-1a S-5 "+("S-11" if lsb else "S-10")), "reverse"

    i = i2c.Config()
    a = replace(i, role="controller")
    for name, c, ids, fault in (
        ("push_pull", i, "I-1", lambda w: force(w, ("dut", "sda"), 10000, 20000, 1)),
        ("no_stop", a, "I-2", lambda w: w.lines["sda"].pop()),
        ("ignore_restart", i, "I-3 I-43", lambda w: corrupt_slot(w, i, 2, 9)),
        ("pointer_wrap", i, "I-4", lambda w: corrupt_slot(w, i, 2, 27)),
        ("partial_leak", replace(i, op="partial"), "I-3",
         lambda w: corrupt_slot(w, i, 3, 11)),
        ("other_address", replace(i, op="other"), "I-6", lambda w: corrupt_slot(w, i, 0, 8)),
        ("sda_high_change", i, "I-5", lambda w: flip(w, "sda", 4300000, 4500000)),
        ("early_ack", i, "I-6", lambda w: corrupt_slot(w, i, 0, 8)),
        ("last_ack", a, "I-7", lambda w: corrupt_slot(w, a, 1, 44)),
        ("nack_continue", replace(a, nack=(0, 0)), "I-2", lambda w: w.lines["sda"].pop()),
        ("data_late", a, "I-8 I-27", lambda w: move(w, "sda", 2, 650001)),
        ("ack_late", i, "I-9 I-28", lambda w: delay_ack(w, i, 900001)),
        ("ignore_stretch", replace(a, stretch=(1, 10, 7300000)), "I-10 I-42",
         lambda w: force(w, ("dut", "scl"), 76000000, 77000000, 0)),
        ("no_sync", replace(a, race="data"), "I-12",
         lambda w: force(w, ("dut", "scl"), 170200000, 171500000, Z)),
        ("lost_address_drive", replace(a, race="address"), "I-13 I-45",
         lambda w: force(w, ("dut", "sda"), 5000000, 5300000, 0)),
        ("lost_data_drive", replace(a, race="data"), "I-13 I-45",
         lambda w: force(w, ("dut", "sda"), 205000000, 207000000, 0)),
        ("lost_nack_drive", replace(a, race="ack"), "I-13 I-45",
         lambda w: force(w, ("dut", "sda"), 170000000, 171000000, 0)),
        ("miss_role_swap", replace(a, race="own"), "I-14 I-46",
         lambda w: corrupt_slot(w, a, 0, 8)),
        ("glitch_corruption", replace(i, spike=("scl", 49000, 60000)), "I-15 I-33 I-44",
         lambda w: corrupt_slot(w, i, 2, 9)),
        ("false_start_on_spike", replace(i, spike=("sda", 49999, 60000)), "I-15 I-33 I-44",
         lambda w: corrupt_slot(w, i, 0, 8)),
        ("start_byte_ack", replace(i, op="reserved"), "I-16",
         lambda w: corrupt_slot(w, i, 0, 8)),
        ("clock_fast", i, "I-18", lambda w: move(w, "scl", 3, -1)),
        ("low_short", i, "I-19", lambda w: move(w, "scl", 2, -1)),
        ("high_short", i, "I-20", lambda w: move(w, "scl", 3, -450001)),
        ("start_hold", i, "I-21", lambda w: move(w, "scl", 1, -1)),
        ("restart_setup", i, "I-22", lambda w: move_at(w, "sda", 234300000, -450001)),
        ("stop_setup", i, "I-23", lambda w: move(w, "sda", -1, -1)),
        ("bus_free", i, "I-24", lambda w: move_at(w, "sda", 186150000, -1)),
        ("setup_short", i, "I-25", lambda w: move(w, "sda", 2, 950001)),
        ("hold_short", i, "I-26", lambda w: move(w, "sda", 2, -150001)),
        ("slow_rise", i, "I-29", lambda w: w.spans.update({("sda",2950000):300001})),
        ("slow_fall", i, "I-30", lambda w: w.spans.update({("sda",2050000):300001})),
        ("fast_rise", i, "I-31", lambda w: w.spans.update({("sda",2950000):19999})),
        ("fast_fall", i, "I-32", lambda w: w.spans.update({("sda",2050000):11999})),
    ):
        yield i2c, name, c, ids, fault
    for j, (index, kwargs) in enumerate(((0, dict(falling_mv=989)), (0, dict(vol_mv=401)),
        (1, dict(vol_mv=361)), (0, dict(pin_ff=10001)), (0, dict(falling_mv=2200, rising_mv=2364)),
        (0, dict(pad_fall=250001)), (0, dict(off_drive=(0, Z))), (2, dict(vol_mv=601)))):
        yield i2c, f"electrical_{34+j}", replace(i, op="sweep"), f"I-{34+j}", (
            lambda w, index=index, kwargs=kwargs: bad_sweep(w, index, **kwargs))


def move_at(w, pin, t, delta):
    move(w, pin, [u for u,_ in w.events(pin)].index(t), delta)


def delay_ack(w, c, delay):
    f, _, _, t = i2c_slots(w, c)[2][8]
    move_at(w, "sda", t, f+delay-t)


FAULTS = list(faults())


class Bad(unittest.TestCase):
    def test_defects(self):
        detected = set()
        for m, name, c, ids, mutate in FAULTS:
            with self.subTest(defect=name):
                w = capture(m, c, wrong_edge=mutate is None, reverse=mutate == "reverse")
                if callable(mutate):
                    self.assertFalse(m.check(w, c).failures())
                    mutate(w)
                failures = m.check(w, c).failures()
                for i in ids.split():
                    self.assertIn(i, failures, (name, failures))
                    self.assertIsInstance(failures[i].time, int)
                    self.assertTrue(failures[i].reason)
                    detected.add(i)
        self.assertFalse(set.union(*(m.MUST | m.SHOULD for m in MODULES))-detected,
                         set.union(*(m.MUST | m.SHOULD for m in MODULES))-detected)


def tearDownModule():
    print(f"{len(CASES)} scenes ({len(NAMES)} required), "
          f"{len(NAMES)*len(CLOCKS)*len(SEEDS)} clocked cases, {len(FAULTS)} defects")
