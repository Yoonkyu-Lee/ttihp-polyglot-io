"""UM10204 Rev. 7.0 §§3.1, 5.1, 6.1. Open-drain drives are 0 or Z.

Scene (project choice, so that reception shows on the pins). Target: a 16-byte memory behind one 7-bit
address. The first written byte sets the position (low 4 bits), which then counts up and wraps. Reads
start at the current position. No stretching unless configured. Controller: each rising edge of go
reads four bytes from position 0 (write position, repeated START, read) and writes their complement
to position 8. On NACK it sends STOP and ends. It waits while the clock is stretched. After losing
arbitration it releases both lines and starts over when the bus is free.
"""
from bisect import bisect_right
from dataclasses import dataclass, replace
from pins import Z, NS, Sim, Report, Wave, REQUIRED, RECOMMENDED, OPTIONAL

IDS = tuple(f"I-{i}" for i in range(1, 47))
MUST = set(IDS) - {"I-11", "I-17"}
SHOULD = set()
INITIAL = (0x96, 0x01, 0x80, 0xAA, 0x35) + (0,)*11
PAYLOAD = (0x81, 0xFF, 0x00, 0x55, 0xAA, 0x96)


@dataclass(frozen=True)
class Config:
    name: str = "i2c.target"
    grade: str = REQUIRED
    role: str = "target"
    khz: int = 400
    address: int = 0x52
    own: int = 0x42
    phase: int = 0
    seed: int = 0
    phase_span: int = 0
    rise: int = 100000
    fall: int = 50000
    delay: int = 150000
    low: int | None = None
    high: int | None = None
    op: str = "memory"
    probe: int = 1
    stretch: tuple = ()  # (segment, slot, extension ps), one-based slots
    nack: tuple = ()     # (segment, byte), zero-based
    race: str = ""
    spike: tuple = ()    # line, pulse width ps, offset from clock edge ps
    initial: tuple = INITIAL
    fast_on_standard: bool = False
    vdd_mv: int = 3300

    @property
    def winner(self):
        addr = self.own if self.race == "own" else self.address-1
        if self.race == "address" and self.address >= 0x48:
            addr = self.address & 0x3F
        if not 0x08 <= addr < self.address:
            raise ValueError("arbitration needs a lower, non-reserved winning address")
        return addr

    @property
    def limits(self):
        # Table 11: period, LOW, HIGH, hold START, setup START/STOP, free, data setup, valid.
        if self.khz == 400:
            return (2500, 1300, 600, 600, 600, 600, 1300, 100, 900)
        if self.khz == 100:
            return (10000, 4700, 4000, 4000, 4700, 4000, 4700, 250, 3450)
        raise ValueError("unsupported bus mode")

    @property
    def timing(self):
        period, low, high, *_ = self.limits
        lo = self.low or low*NS
        hi = self.high or max(high*NS, period*NS-lo-self.rise-self.fall)
        return lo, hi


def scenes():
    for rate in (100, 400):
        c = Config(f"i2c.target.{rate}", khz=rate, phase=6731)
        yield c
        for op in ("partial", "single", "other"):
            yield replace(c, name=c.name+"."+op, op=op)
        yield replace(c, name=c.name+".stretch", grade=OPTIONAL, stretch=(1, 10, 4000000),
                      fast_on_standard=rate == 100)
        k = replace(c, role="controller", name=f"i2c.controller.{rate}")
        yield k
        for seg, slot in ((0, 4), (1, 9), (1, 10), (2, 18)):
            yield replace(k, name=f"{k.name}.stretch.{seg}.{slot}", stretch=(seg, slot, 7300000))
        for seg, byte in ((0, 0), (0, 1), (1, 0), (2, 0), (2, 3)):
            yield replace(k, name=f"{k.name}.nack.{seg}.{byte}", nack=(seg, byte))
        for race in ("address", "own", "data", "ack"):
            yield replace(k, name=k.name+"."+race, race=race)
    for a in (*range(16), *range(240, 256)):
        yield Config(f"i2c.reserved.{a:02x}", op="reserved", probe=a)
    for pin in ("sda", "scl"):
        for offset in (60000, 393719):
            for width in (10000, 49000, 49999, 50000):
                yield Config(f"i2c.spike.{pin}.{width}.{offset}",
                             RECOMMENDED if width == 50000 else REQUIRED,
                             spike=(pin, width, offset), phase=offset % 20000)
    for op in ("general", "reset", "ten"):
        yield Config("i2c.extension."+op, OPTIONAL, op=op)
    yield Config("i2c.slew.max", rise=300000, fall=300000)
    yield Config("i2c.slew.min", rise=20000, fall=12000)
    yield Config("i2c.slew.standard", khz=100, rise=1000000, fall=300000)
    yield Config("i2c.electrical", op="sweep", rise=300000, fall=250000)


def bus(c):
    return Sim(c.seed, {"sda": 1, "scl": 1}, {p: (c.rise, c.fall) for p in ("sda", "scl")})


class Lost(Exception):
    pass


class Master:
    def __init__(self, s, c, who):
        self.s, self.c, self.who = s, c, who
        self.lo, self.hi = c.timing

    def line(self, pin, level):
        self.s.drive(self.who, pin, Z if level else 0)

    def begin(self, repeated=False, join=False):
        if repeated:
            yield self.c.delay
            self.line("sda", 1)
            yield self.lo-self.c.delay
            self.line("scl", 1)
            yield ("scl", 1)
            yield max(self.hi, self.c.limits[4]*NS)
        if not join:
            self.line("sda", 0)
            yield ("sda", 0)
        yield self.c.limits[3]*NS
        self.line("scl", 0)
        yield ("scl", 0)

    def slot(self, b):
        yield self.c.delay
        self.line("sda", b != 0)
        yield self.lo-self.c.delay
        self.line("scl", 1)
        yield ("scl", 1)
        value = self.s.read("sda")
        if b == 1 and value == 0:
            raise Lost
        # Another controller can end HIGH first (UM10204 Fig. 7).
        yield ("scl", 0, self.hi) if self.c.race else self.hi
        self.line("scl", 0)
        yield ("scl", 0)
        return int(value == 1)

    def write(self, word, count=8):
        for i in range(count):
            yield from self.slot((word >> (7-i)) & 1)
        if count == 8:
            return (yield from self.slot(None)) == 0

    def read(self, last):
        value = 0
        for _ in range(8):
            value = 2*value + (yield from self.slot(None))
        yield from self.slot(int(last))
        return value

    def stop(self):
        yield self.c.delay
        self.line("sda", 0)
        yield self.lo-self.c.delay
        self.line("scl", 1)
        yield ("scl", 1)
        yield self.c.limits[5]*NS
        self.line("sda", 1)
        yield ("sda", 1)
        yield self.c.limits[6]*NS


def exercise(s, c):
    m = Master(s, c, "peer")
    a = c.address << 1
    yield 2000000+s.phase(c)
    yield from m.begin()
    if c.op in ("reserved", "other"):
        yield from m.write(c.probe if c.op == "reserved" else a ^ 2)
        if c.op == "reserved" and c.probe == 1:
            yield from m.begin(True)
            yield from m.write(a)
    elif c.op in ("general", "reset", "ten"):
        for b in {"general": (0, 4), "reset": (0, 6), "ten": (0xF4, c.address, 0x0E, 0x96)}[c.op]:
            yield from m.write(b)
        if c.op == "ten":
            yield from m.begin(True)
            yield from m.write(0xF4)
            yield from m.write(c.address)
            yield from m.write(14)
            yield from m.begin(True)
            yield from m.write(0xF5)
            yield from m.read(True)
    else:
        for b in (a, 0xFE, *PAYLOAD):
            yield from m.write(b)
        yield from m.stop()
        yield from m.begin()
        if c.op == "partial":
            yield from m.write(0xDE, 4)
            yield from m.begin(True)
        for b in (a, 14):
            yield from m.write(b)
        yield from m.begin(True)
        yield from m.write(a+1)
        n = 1 if c.op == "single" else len(PAYLOAD)
        for j in range(n):
            yield from m.read(j == n-1)
    yield from m.stop()


class Memory:
    def __init__(self, s, c, who="peer", filter_ps=0):
        self.s, self.c, self.who = s, c, who
        self.mem = list(c.initial)
        self.ptr = 0
        self.active = False
        self.seg = -1
        self.level = {"sda": 1, "scl": 1}
        self.ten = False
        self.driving = False
        self.filter = filter_ps
        for p in self.level:
            s.drive(who, p, Z)
            s.listen(p, lambda v, p=p: s.after(filter_ps, self.edge, p, v))

    def edge(self, pin, v):
        if self.s.read(pin) != v or self.level[pin] == v:
            return
        self.level[pin] = v
        if pin == "sda":
            if self.level["scl"]:
                self.active = not v
                if not v:
                    self.seg += 1
                    self.pos = self.shift = 0
                    self.match = self.reading = False
                    self.index = 0
            return
        if not self.active:
            return
        if v:
            self.sample(self.level["sda"])
            return
        if self.c.stretch[:2] == (self.seg, self.pos+1):
            self.s.drive(self.who, "scl", 0)
            self.s.after(self.c.timing[0]+self.c.stretch[2]-self.filter,
                         self.s.drive, self.who, "scl", Z)
        k = self.pos % 9
        drive = False
        if k == 8:
            drive = self.match and not self.reading
        elif self.reading and self.match:
            drive = not (self.mem[self.ptr] & (128 >> k))
        if drive != self.driving:
            self.s.after(max(0, self.c.delay-self.filter), self.s.drive, self.who, "sda", 0 if drive else Z)
            self.driving = drive

    def sample(self, v):
        self.pos += 1
        k = self.pos % 9
        if k == 0:
            if self.reading:
                self.ptr = (self.ptr+1) % 16
                self.match &= v == 0
            elif self.pos == 9:
                self.reading = self.match and self.direction
            self.shift = 0
            return
        self.shift = (self.shift*2 + int(v == 1)) & 255
        if k != 8 or self.reading:
            return
        b = self.shift
        if self.pos == 8:
            self.direction = bool(b & 1)
            self.match = b >> 1 == self.c.address
            if self.c.op in ("general", "reset") and b == 0:
                self.match = True
            if self.c.op == "ten":
                self.match = b == 0xF4 or (b == 0xF5 and self.ten)
        elif self.match:
            if self.c.op == "ten" and self.pos == 17:
                self.ten = self.match = b == self.c.address
            elif not self.index:
                self.ptr = b & 15
                self.index += 1
            else:
                self.mem[self.ptr] = b
                self.ptr = (self.ptr+1) % 16
        if self.c.nack == (self.seg, self.pos//9):
            self.match = False


def contender(s, c):
    # Join the observed START. Longer LOW and shorter HIGH force clock synchronization.
    m = Master(s, c, "rival")
    m.lo += 300000
    m.hi -= 200000
    yield from m.begin(join=True)
    if c.race in ("own", "address"):
        yield from m.write(c.winner << 1)
    elif c.race == "data":
        for v in (c.address << 1, 0, 0xB3):
            yield from m.write(v)
    else:
        yield from m.write(c.address*2+1)
        for i in range(5):
            yield from m.read(i == 4)
    yield from m.stop()


def peer(s, c):
    if c.role == "controller":
        Memory(s, c)
        phase = s.phase(c)
        s.drive("peer", "go", 0)
        s.after(2000000+phase, s.drive, "peer", "go", 1)
        s.after(3000000+phase, s.drive, "peer", "go", 0)
        if c.race:
            starts = 0
            def compete(v):
                nonlocal starts
                if v == 0 and s.read("scl"):
                    if starts == {"address": 0, "own": 0, "data": 2, "ack": 1}[c.race]:
                        s.start(contender(s, c))
                    starts += 1
            s.listen("sda", compete)
    else:
        s.start(exercise(s, c))
    if c.spike:
        pin, width, offset = c.spike
        falls = 0
        def noise(v):
            nonlocal falls
            if pin == "scl" and any(a <= s.now <= b for _, a, b in s.wave.spikes):
                return
            if not v:
                falls += 1
            if falls in (1, 2, 74, 93):
                s.after(offset, s.spike, pin, width)
        s.listen("scl", noise)


@dataclass(frozen=True)
class Sweep:
    # Bench observations at one pin, in mV, uA, fF, ps. None means unmeasured.
    pin: str
    time: int
    vdd: int
    falling_mv: int | None = None
    rising_mv: int | None = None
    sink_ua: int | None = None
    vol_mv: int | None = None
    pin_ff: int | None = None
    bus_ff: int | None = None
    pad_fall: int | None = None
    bus_fall: int | None = None
    off_drive: tuple = ()


def electrical(r, w, c):
    for m in w.sweeps:
        def test(i, ok, reason):
            r.check(f"I-{i}", ok, m.time, m.pin+" "+reason)
        fast = c.khz == 400
        if m.falling_mv is not None and m.rising_mv is not None:
            test(34, 3*m.vdd <= 10*m.falling_mv <= 10*m.rising_mv <= 7*m.vdd,
                 "input thresholds outside VIL/VIH")
            if fast:
                test(38, 20*(m.rising_mv-m.falling_mv) >= m.vdd, "insufficient hysteresis")
        if m.vol_mv is not None:
            if m.vdd > 2000 and m.sink_ua == 3000:
                test(35, m.vol_mv <= 400, "VOL > 0.4 V at 3 mA")
            if fast and m.vdd <= 2000 and m.sink_ua == 2000:
                test(36, m.vol_mv*5 <= m.vdd, "VOL > 0.2 VDD at 2 mA")
            if fast and m.sink_ua == 6000 and m.bus_ff == 400000:
                test(41, m.vol_mv <= 600, "VOL > 0.6 V at 6 mA")
        if m.bus_ff is not None and m.pin_ff is not None:
            test(37, m.bus_ff <= 400000 and m.pin_ff <= 10000, "excess capacitive load")
        if m.bus_fall is not None and m.pad_fall is not None:
            test(39, m.pad_fall <= 250000 and m.bus_fall <= 300000 and
                 (not fast or 5500*m.pad_fall >= 20000*m.vdd), "pad/bus fall outside Table 10/11")
        if fast and m.off_drive:
            test(40, m.off_drive == (Z, Z), "unpowered pad obstructs LOW/HIGH probe")


def plan(c):
    # Independent transcript: delimiter, bytes (including address), ACK levels, read flag.
    a = c.address*2
    def write(data, start="S", nack=False):
        return (start, tuple(data), (0,)*(len(data)-1)+(int(nack),), False)
    def read(data, address=a+1):
        return ("Sr", (address, *data), (0,)*len(data)+(1,), True)
    if c.role == "controller":
        normal = [write((a, 0)), read(c.initial[:4]),
                  write((a, 8, *(v ^ 255 for v in c.initial[:4])))]
        if c.nack:
            i, j = c.nack
            return normal[:i]+[write(normal[i][1][:j+1], normal[i][0], True)]
        if c.race:
            if c.race in ("address", "own"):
                first = [write((c.winner*2,), nack=c.race == "address")]
            elif c.race == "data":
                first = normal[:2]+[write((a, 0, 0xB3))]
            else:
                first = [normal[0], read(c.initial[:5])]
            if c.race == "data":
                # The winner wrote register zero before the retry.
                normal = plan(replace(c, race="", initial=(0xB3, *c.initial[1:])))
            return first + normal
        return normal
    if c.op == "other":
        return [write((a ^ 2,), nack=True)]
    if c.op == "reserved":
        return [write((c.probe,), nack=True)] + ([write((a,), "Sr")] if c.probe == 1 else [])
    if c.op in ("general", "reset"):
        return [write((0, 4 if c.op == "general" else 6))]
    if c.op == "ten":
        return [write((0xF4, c.address, 14, 0x96)), write((0xF4, c.address, 14), "Sr"),
                read((0x96,), 0xF5)]
    prefix = [write((a, 254, *PAYLOAD))]
    if c.op == "partial":
        prefix.append(("S", (), (), False))
    return prefix + [write((a, 14), "Sr" if c.op == "partial" else "S"),
                     read(PAYLOAD[:1] if c.op == "single" else PAYLOAD)]


def clean(w, c, r):
    filtered = Wave()
    for pin in ("scl", "sda"):
        omit = set()
        for p, a, b in w.spikes:
            if pin != p or c.khz != 400 or not 0 < b-a <= 50000:
                continue
            seq = w.between(pin, a, b+1)
            if len(seq) == 2 and seq[0][0] == a and seq[1] == (b, w.at(pin, a-1)):
                omit.update((a, b))
                filtered.spikes.append((pin, a, b))
                if w.between(pin, a, b+1, "dut"):
                    r.check("I-15 I-33 I-44", False, a, "DUT drive during injected pulse")
        for t, v in w.events(pin):
            if t not in omit:
                filtered.put(pin, t, v, span=w.spans.get((pin, t)))
    filtered.end = w.end
    return filtered


def decode(v, r, c):
    period, low, high, hd, sr, sto, buf, su, vd = [n*NS for n in c.limits]
    fast = c.khz == 400
    records = []
    rise = fall = last_stop = start = prev_clock = None
    active = False
    last_data = 0
    for t, p, level in sorted((t, p, level) for p in ("sda", "scl")
                              for t, level in v.events(p)[1:]):
        width = v.spans.get((p, t))
        begin = t-(width or 0)
        if width is not None:
            if level:
                r.check("I-29", width <= (300000 if fast else 1000000), t, f"{p} rise too slow")
                if fast:
                    r.check("I-31", width >= 20000, t, f"{p} rise too fast")
            else:
                r.check("I-30", width <= 300000, t, f"{p} fall too slow")
                if fast:
                    r.check("I-32", width*5500 >= 20000*c.vdd_mv, t, f"{p} fall too fast")
        if p == "sda":
            last_data = t
            if v.at("scl", t) == 0:
                if fall is not None and width is not None and ("scl", fall) in v.spans:
                    r.check("I-26", begin >= fall, begin, "SDA left stable band before SCL LOW")
                continue
            if active and records and records[-1][2]:
                records[-1][2].pop()  # Sr/P preparation rise is not a sampled data bit.
            if not level:
                if active and rise is not None:
                    r.check("I-22", begin-rise >= sr, t, "repeated START setup")
                elif last_stop is not None:
                    r.check("I-24", begin-last_stop >= buf, t, "bus free interval")
                records.append(("Sr" if active else "S", t, []))
                active, start = True, t
            else:
                r.check("I-2 I-5", active and rise is not None, t, "unexpected STOP")
                if rise is not None:
                    r.check("I-23", begin-rise >= sto, t, "STOP setup")
                active, last_stop = False, t
                records.append(("P", t, []))
            fall = prev_clock = None
            continue
        if not level:
            if start is not None:
                r.check("I-21", begin-start >= hd, t, "START hold")
                start = None
            elif rise is not None and active:
                r.check("I-20", begin-rise >= high, t, "short SCL HIGH")
            if fall is not None and active:
                r.check("I-18", t-fall >= period, t, "short SCL period")
            fall = t
        else:
            if fall is not None:
                r.check("I-19", begin-fall >= low, t, "short SCL LOW")
                if active:
                    if prev_clock is not None:
                        r.check("I-18", t-prev_clock >= period, t, "short SCL rising period")
                    prev_clock = t
                    r.check("I-25", begin-last_data >= su, t, "data setup before SCL rise")
                    records[-1][2].append((fall, t, v.at("sda", t), last_data))
            rise = t
    return records


def check(w, c):
    r = Report(IDS, w, "I-1")
    v = clean(w, c, r)
    have = all(w.events(p, "dut") for p in ("sda", "scl"))
    for p in ("sda", "scl"):
        for t, level in w.events(p, "dut"):
            if level not in (0, Z):
                r.check("I-1", False, t, f"active HIGH or unknown on {p}")
        if w.events(p):
            idle = v.at(p, 0) == v.at(p, w.end) == 1
            if have or not idle:
                r.check("I-1", idle, w.end, f"{p} not idle")
            for t, level in w.events(p):
                if level not in (0, 1):
                    r.check("I-1", False, t, f"unresolved {p}")
    records = decode(v, r, c)
    falls = v.edges("scl", 0)
    ctrl = c.role == "controller"
    if not records and not w.edges("go", 1):
        electrical(r, w, c)
        return r
    transactions = plan(c)
    if ctrl:
        go = w.edges("go", 1)
        r.check("I-2", bool(go) and bool(records) and go[0] <= records[0][1],
                records[0][1] if records else w.end, "missing or unsolicited controller transaction")
        transactions *= max(1, len(go))
    expected = []
    for i, entry in enumerate(transactions):
        if i and entry[0] == "S":
            expected.append(("P", (), (), False))
        expected.append(entry)
    expected.append(("P", (), (), False))
    context = ""
    if v.spikes:
        context += " I-15 I-33 I-44"
    if c.stretch:
        holder = "peer" if ctrl else "dut"
        if any(b-a > c.timing[0] for (a, level), (b, _) in
               zip(w.events("scl", holder), w.events("scl", holder)[1:]) if level == 0):
            context += " I-10 I-42" if ctrl else " I-11"
    competing = c.race and w.edges("scl", 0, "rival")
    if competing:
        context += " I-13 I-45"
    def check(ids, ok, t, reason):
        r.check(ids+context, ok, t, reason)
    check("I-2 I-5", len(records) == len(expected), w.end, "wrong number of START/STOP conditions")
    if any(k == "Sr" for k, _, _ in records):
        check("I-3", [x[0] for x in records] == [x[0] for x in expected],
              w.end, "unexpected STOP or repeated START")
    seg = -1
    vd = c.limits[-1]*NS
    for j, ((kind, a, slots), (want, data, ack, read)) in enumerate(zip(records, expected)):
        check("I-2 I-5", kind == want, a, f"expected {want}, got {kind}")
        if kind == "P" or want == "P":
            continue
        seg += 1
        partial = not data
        n = 4 if partial else len(data)*9
        ids = "I-6 I-5" if not partial else "I-3 I-5"
        check(ids, len(slots) == n, a, f"expected {n} clocks, got {len(slots)}")
        race = competing and seg == {"address": 0, "own": 0, "ack": 1, "data": 2}[c.race]
        loss = (7-(c.address ^ c.winner).bit_length() if c.race in ("address", "own")
                else {"ack": 44, "data": 13}.get(c.race))
        if race and len(slots) > loss:
            u = slots[loss][1]
            end = records[j+1][1] if j+1 < len(records) else w.end
            if have:
                for f, h, _, _ in slots[:loss+1]:
                    for actor in ("rival", "dut"):
                        releases = [t for t, b in w.between("scl", f, h+1, actor) if b == Z]
                        r.check("I-12", bool(releases) and w.at("scl", h, actor) == Z and
                                releases[-1]-f >= c.limits[1]*NS, h,
                                f"{actor} failed to synchronize LOW with shared SCL")
                r.check("I-13 I-45", w.at("sda", u, "dut") == Z and v.at("sda", u) == 0,
                        u, "loss requires released SDA and dominant zero")
                if c.race != "own":
                    for t, b in w.between("sda", u, end, "dut"):
                        r.check("I-13 I-45", b == Z, t, "loser drove SDA")
                boundary = min(len(slots)-1, (loss//9)*9+8)
                for t, b in w.between("scl", slots[boundary][1], end, "dut"):
                    r.check("I-13 I-45", b == Z, t, "loser clocked past lost byte")
        for k, (fall, rise, value, changed) in enumerate(slots[:n]):
            byte, pos = divmod(k, 9)
            is_ack = pos == 8
            source_master = not (read and byte > 0)
            master_drives = source_master != is_ack
            expected_bit = (ack[byte] if is_ack else
                            ((0xDE if partial else data[byte]) >> (7-pos)) & 1)
            ids = "I-6" if is_ack else "I-4"
            if is_ack and not byte:
                ids += " I-4"
            if read and byte and is_ack:
                ids += " I-7"
                if byte == len(data)-1:
                    ended = j+1 < len(records) and records[j+1][0] in ("P", "Sr")
                    check("I-7", ended and len(slots) == n, rise, "read did not end at final NACK")
                    if have and not ctrl and ended:
                        for u, drive in w.between("sda", rise, records[j+1][1], "dut"):
                            check("I-7", drive == Z, u, "target kept transmitting after NACK")
            if read and k in (8, 9):
                ids += " I-43"
            if kind == "Sr":
                ids += " I-3"
            if c.op == "reserved" and not seg and is_ack:
                ids += " I-16"
            if c.op in ("ten", "reset", "general"):
                ids += " I-17"
            if race and c.race == "own" and is_ack:
                ids += " I-14 I-46"
            check(ids, value == expected_bit, rise, f"segment {seg} byte {byte} bit {pos}: "
                  f"expected {expected_bit}, got {value}")
            if have:
                driving = master_drives == ctrl
                if race and k >= loss:
                    driving = c.race == "own" and is_ack
                want_drive = 0 if driving and not expected_bit else Z
                check(ids, w.at("sda", rise, "dut") == want_drive, rise,
                      f"wrong SDA ownership at slot {k+1}")
                index = bisect_right(falls, rise)
                until = falls[index] if index < len(falls) else w.end
                for u, drive in w.between("sda", rise+1, until, "dut"):
                    check(ids+" I-5", drive == want_drive, u, "SDA driver changed during SCL HIGH")
                if not ctrl and not c.stretch and w.between("scl", fall, rise, "dut"):
                    r.check("I-1", False, fall, "non-stretching target drove SCL")
            stretched = False
            if c.stretch[:2] == (seg, k+1) and have:
                holder = "peer" if ctrl else "dut"
                release = next((t for t, b in w.between("scl", fall, w.end+1, holder) if b == Z), None)
                if release is not None and release > fall+c.timing[0]:
                    stretched = True
                    setup = 1250000 if c.fast_on_standard else c.limits[-2]*NS
                    early = ctrl and any(b == 0 for _, b in w.between("scl", fall+1, release, "dut"))
                    r.check("I-10 I-42" if ctrl else "I-11", not early and
                            release-changed >= setup and rise >= release, rise, "invalid stretch recovery")
            if changed >= fall and not stretched:
                check("I-9 I-28" if is_ack else "I-8 I-27", changed-fall <= vd,
                      changed, f"SDA valid {changed-fall} ps after SCL LOW, limit {vd}")
    electrical(r, w, c)
    for item in ("I-37", "I-41"):
        if r[item].count:
            for i in range(18, 33):
                timed = r[f"I-{i}"]
                if timed.status == "FAIL":
                    r.check(item, False, timed.time, f"loaded timing violation I-{i}")
    return r
