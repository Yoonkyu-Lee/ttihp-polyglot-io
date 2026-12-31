"""UART pin oracle and configurable stimulus. Microchip USART §§25.4, 23.3.3.2.

Scene (project choice, so that reception shows on the pins): the chip echoes every good character in
the same format, also while it is receiving, in order and without loss. A framing or parity error
toggles err and is not echoed. A BREAK toggles brk once and gives neither a character nor err.
"""
from dataclasses import dataclass
from pins import SECOND, REQUIRED, RECOMMENDED, LIMIT, OPTIONAL, Report

IDS = tuple(f"U-{i}" for i in range(1, 16))
MUST = {"U-1", "U-7"}
SHOULD = set(IDS) - MUST - {"U-5", "U-13"}
BASE = (9600, 19200, 38400, 57600, 115200)
FAST = (230400, 460800, 921600, 1000000)
PATTERN = (0, 255, 85, 170, 129, 1, 128, 150)


@dataclass(frozen=True)
class Config:
    name: str = "uart.echo"
    grade: str = REQUIRED
    baud: int = 1000000
    parity: str = "N"
    stop: float = 1
    bits: int = 8
    ratio: tuple = (1, 1)
    phase: int = 0
    sample_phase: int = 0
    error_per_mille: int | None = None
    seed: int = 0
    phase_span: int = 0
    words: tuple = PATTERN
    fault: str = ""
    pulse: tuple = ()  # bit index, offset from center, width (sixteenths)
    low: int = 0
    recovery: int = 16
    tx_break: int = 0

    def __post_init__(self):
        if self.parity not in ("N", "E", "O") or not 5 <= self.bits <= 9:
            raise ValueError("frame format")
        if self.stop not in (1, 2) and not (self.stop == 1.5 and self.bits == 5):
            raise ValueError("stop bits")

    @property
    def period(self):
        return round(SECOND / self.baud)

    @property
    def rx_period(self):
        a, b = self.ratio
        return round(SECOND * b / (a * self.baud))

    @property
    def length(self):
        return 1 + self.bits + (self.parity != "N") + self.stop

    @property
    def allowance(self):
        # Microchip §23.3.3.2.3 Table 23-4, D = data + parity, normal speed.
        if self.error_per_mille is not None:
            return self.error_per_mille
        return (30, 25, 20, 20, 15, 15)[self.bits+(self.parity != "N")-5]


def scenes():
    for rate in BASE + FAST:
        yield Config(f"uart.echo.{rate}", baud=rate)
    for parity in "NEO":
        for stop in (1, 2):
            if (parity, stop) != ("N", 1):
                yield Config(f"uart.8{parity}{stop}", RECOMMENDED, parity=parity, stop=stop)
        d = 20 if parity == "N" else 15
        for i, ratio in enumerate(((1000-d, 1000+d), (1, 1), (1000+d, 1000-d))):
            yield Config(f"uart.skew.{parity}.{i}", RECOMMENDED, parity=parity, ratio=ratio)
    for phase in (0, 8300, 16600):
        for fault in ("start", "parity", "frame"):
            yield Config(f"uart.{fault}.{phase}", RECOMMENDED, phase=phase, fault=fault,
                         parity="E" if fault == "parity" else "N")
        for index in (2, 9, 10):
            for width in (1, 2):
                # Review experiment: separate the 62.5 ns stress case from U-9.
                for baud, grade in ((115200, RECOMMENDED), (1000000, LIMIT)):
                    yield Config(f"uart.vote.{baud}.{phase}.{index}.{width}", grade, baud=baud,
                                 parity="E", phase=phase, pulse=(index, -0.5, width))
    for n in (9, 10, 11, 20):
        yield Config(f"uart.low.{n}", RECOMMENDED, low=n)
    for phase in (0, 500000, 937500):
        yield Config(f"uart.overlap.{phase}", RECOMMENDED, phase=phase, fault="frame")
    for bits in range(5, 10):
        yield Config(f"uart.width.{bits}", OPTIONAL, bits=bits, stop=1.5 if bits == 5 else 1,
                     words=(1, (1 << bits)-1, 5))
    yield Config("uart.break.tx", OPTIONAL, tx_break=12, words=())
    yield Config("uart.recover", OPTIONAL, low=11, recovery=2)
    for a, b in ((144, 151), (160, 153)):
        yield Config(f"uart.limit.{a}", LIMIT, ratio=(a, b))


def peer(s, c):
    t = c.rx_period
    def send():
        s.drive("peer", "rx", 1)
        yield 2*t + s.phase(c)
        for i, word in enumerate(c.words):
            if i == 1 and (c.fault or c.pulse or c.low):
                # Align to an actual echo, including its implementation-dependent latency.
                yield ("tx", 0)
                yield s.phase(c)
                if c.fault == "start" or c.low:
                    s.drive("peer", "rx", 0)
                    yield c.low*t if c.low else t//4
                    s.drive("peer", "rx", 1)
                    yield t*c.recovery//16
            bits = [0] + [(word >> j) & 1 for j in range(c.bits)]
            if c.parity != "N":
                bits.append((sum(bits) + (c.parity == "O") + (i == 1 and c.fault == "parity")) % 2)
            bits.append(int(i != 1 or c.fault != "frame"))
            for j, b in enumerate(bits):
                s.drive("peer", "rx", b)
                if i == 1 and c.pulse and c.pulse[0] == j:
                    _, offset, width = c.pulse
                    a = round((8+offset)*t/16)
                    s.after(a, s.drive, "peer", "rx", 1-b)
                    s.after(a+round(width*t/16), s.drive, "peer", "rx", b)
                yield t
            s.drive("peer", "rx", 1)
            yield round((c.stop-1)*t) + (t if i == 1 and c.fault == "frame" else 0)
        yield 4*round(c.length*max(t, c.period))
    s.start(send())


def receive(w, c):
    # Sample 1 is the first LOW. Votes 8/9/10 are offsets 7/8/9.
    t = c.period
    ready = 0
    for a in w.edges("rx", 0):
        if a < ready:
            continue
        b = next((u for u in w.edges("rx", 1) if u > a), w.end)
        if b-a > round(c.length*t):
            yield a, a+round(c.length*t), "brk", False
            ready = b
            continue
        n = c.bits + (c.parity != "N") + 2
        data = []
        split = False
        for j in range(n):
            votes = [w.at("rx", a+c.sample_phase+j*t+round(i*t/16)) for i in (7, 8, 9)]
            votes = [v == 1 for v in votes]
            split |= len(set(votes)) > 1
            data.append(int(sum(votes) >= 2))
        if data[0]:
            yield a, b, "reject", False
            ready = a + t//2
            continue
        ready = a + (n-1)*t + 9*t//16 + c.sample_phase
        word = sum(data[j+1] << j for j in range(c.bits))
        if not data[-1] or (c.parity != "N" and sum(data[1:-1]) % 2 != (c.parity == "O")):
            word = "err"
        yield a, ready, word, split


def votes(w, a, bits, baud, offset):
    # Microchip §§23.3.3.2.1-2, Figs. 23-6..8. For any 16x phase p in
    # [0,1), votes occur at 16*j + {7,8,9} + p ticks from the falling edge.
    # Only a pin transition can change a vote. Sweep every such breakpoint
    # exactly, including p=0, with integer numerators in units of 1/den ps.
    num, den = SECOND*1000, 16*baud*(1000+offset)
    for j, want in enumerate(bits):
        base = (16*j+7)*num
        first = a+base//den
        end = a+(base+3*num+den-1)//den
        phases = {0}
        for u, _ in w.between("tx", first, end):
            phases.add(((u-a)*den-base) % num)
        for phase in sorted(phases):
            times = [a+(base+phase+i*num)//den for i in range(3)]
            if sum(w.at("tx", u) == want for u in times) < 2:
                return times[1], f"TX bit {j} fails 16x vote at RX {offset:+} per mille, phase {phase}/{num}"
    return None


def check(w, c):
    r = Report(IDS, w, "U-1")
    t = c.period
    if c.tx_break:
        for a in w.edges("tx", 0):
            b = next((x for x in w.edges("tx", 1) if x > a), w.end)
            r.check("U-13", b-a == t*c.tx_break, b, "wrong transmitted BREAK length")
        return r
    for pin in ("rx", "tx", "err", "brk"):
        for a, v in w.events(pin):
            if v not in (0, 1):
                r.check("U-1", False, a, f"invalid {pin} level")
    ins = list(receive(w, c))
    if not ins and not w.edges("tx", 0):
        return r
    words = [(a, b, v) for a, b, v, _ in ins if isinstance(v, int)]
    tags = []
    if words or w.edges("tx", 0):
        tags.append("U-1" if (c.bits, c.parity, c.stop) == (8, "N", 1) else
                    "U-4" if c.bits == 8 else "U-5")
    if words and c.baud in BASE:
        tags.append("U-2")
    gapless = any(y[0]-x[0] == round(c.length*c.rx_period)
                  for x, y in zip(ins, ins[1:]) if type(x[2]) is int and type(y[2]) is int)
    if gapless:
        tags.append("U-7")
        if c.baud in FAST:
            tags.append("U-3")
        if c.rx_period != t:
            tags.append("U-10")
    if any(v == "reject" for _, _, v, _ in ins):
        tags.append("U-8")
    if any(split for _, _, _, split in ins):
        tags.append("U-9")
    out = []
    end = 0
    # §25.4 permits idle after the stop bits. A longer HIGH is not a baud
    # measurement. Use the fastest permitted transmitter for minimum length.
    minimum = int(2*c.length)*SECOND*1000//(2*c.baud*(1000+c.allowance))
    for a in w.edges("tx", 0):
        if a < end:
            continue
        end = a + minimum
        out.append((a, end))
    overlaps = {v for a, b, v, _ in ins for x, y in out if a < y and b > x}
    if any(type(v) is int for v in overlaps):
        tags.append("U-6")
    if "err" in overlaps or any(x <= a+t//2 < y for a, _, _, _ in ins for x, y in out):
        tags.append("U-14")
    if "brk" in overlaps:
        tags.append("U-15")
    for pin, tag in (("err", "U-11"), ("brk", "U-12")):
        expected = [(a, b) for a, b, v, _ in ins if v == pin]
        actual = w.edges(pin)
        if expected or actual:
            tags.append(tag)
            if pin == "brk" and c.recovery == 2:
                tags.append("U-13")
        r.check(" ".join(tags), len(actual) == len(expected) and w.at(pin, 0) in (0, 1),
                actual[len(expected)] if len(actual) > len(expected) else w.end,
                f"{pin} toggles {len(actual)}, expected {len(expected)}")
        for u, (a, b) in zip(actual, expected):
            earliest = b+1 if pin == "brk" else b-t//8-(t if c.parity != "N" else 0)
            r.check(" ".join(tags), u >= earliest, u, f"premature {pin} for input at {a}")
    ids = " ".join(tags)
    r.check(ids, w.at("tx", 0) == 1, 0, "TX idle must be high")
    r.check(ids, len(out) == len(words), out[len(words)][0] if len(out) > len(words) else w.end,
            f"echo count {len(out)}, expected {len(words)}")
    for index, ((a, end), (_, received, v)) in enumerate(zip(out, words)):
        # §23.3.3.2.2 Fig. 23-8: back up two 16x ticks to the first stop vote.
        r.check(ids, a >= received-t//8, a, "echo before first stop sample")
        bits = [0] + list(map(int, f"{v:0{c.bits}b}"[::-1]))
        if c.parity != "N":
            bits.append((v.bit_count() & 1) ^ (c.parity == "O"))
        bits.append(1)
        expected = [j for j, bit in enumerate(bits) if not j or bits[j-1] != bit]
        stop = out[index+1][0] if index+1 < len(out) else w.end+1
        actual = w.between("tx", a, stop)
        r.check(ids, len(actual) == len(expected), a, f"extra or missing transition for {v:#x}")
        rate_ids = ids if "U-10" in tags or not c.allowance else ids+" U-10"
        if len(actual) == len(expected):
            # Table 23-4 divides the total error equally. Charge the measured
            # TX rate once, from start through the last observable boundary.
            span = expected[-1]*SECOND*1000
            fastest = c.baud*(1000+c.allowance)
            slowest = c.baud*(1000-c.allowance)
            elapsed = actual[-1][0]-a
            r.check(rate_ids, span//fastest <= elapsed <= (span+slowest-1)//slowest,
                    actual[-1][0], f"accumulated TX baud error over {expected[-1]} bits")
        for skew in (-c.allowance, 0, c.allowance):
            failure = votes(w, a, bits, c.baud, skew)
            r.check(rate_ids, not failure, *(failure or (a, "")))
        r.check(ids, w.end >= end, w.end, "capture ends inside stop")
    return r
