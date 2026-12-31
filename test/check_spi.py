"""SPI full-duplex pin checks. S12SPIV4 §12.4.3, KL03 Tables 37 and 39.

Scene (project choice, so that reception shows on the pins). Target: the first MISO byte is 0x96, then
the previous MOSI byte plus one, modulo 256. An incomplete byte is dropped. MISO is released within
half a period of deselection. Controller: each rising edge of go exchanges four bytes in one
selection. The first MOSI byte is 0x1D, then the previous MISO byte plus one. SCK is never faster
than configured.
"""
from dataclasses import dataclass, replace
from pins import SECOND, Z, REQUIRED, RECOMMENDED, LIMIT, OPTIONAL, Report

MODES = ("S-1a", "S-1b", "S-1c", "S-1d")
IDS = MODES + tuple(f"S-{i}" for i in range(2, 16))
SHOULD = {f"S-{i}" for i in (8, 9, 10, 12, 13)}
MUST = set(IDS) - SHOULD - {"S-11"}
PATTERN = (0, 255, 85, 170, 129, 1, 128, 150, 126, 254, 127, 105, 42)


@dataclass(frozen=True)
class Config:
    name: str = "spi.target"
    grade: str = REQUIRED
    role: str = "target"
    mode: int = 0
    hz: int = 3000000
    lsb: bool = False
    duty: int = 50
    phase: int = 0
    seed: int = 0
    phase_span: int = 0
    abort: int = 0
    words: tuple = PATTERN
    s12: bool = False
    # No numeric AC limits in S12SPIV4 §12.4.3. Declare them for a named peer.
    controller_su: int = 0
    controller_hold: int = 0
    target_su: int = 0
    target_hold: int = 0
    min_width: int | None = None
    tv: int | None = None
    disable: int | None = None
    input_delay: int = 10000
    min_hz: int | None = None
    select_margin: int | None = None
    pull: str | int = Z

    @property
    def period(self):
        return round(SECOND/self.hz)

    @property
    def half(self):
        return (self.period+1)//2

    @property
    def release_ps(self):
        # scenarios.md, SPI target. A competing drive can impose an earlier deadline.
        return self.half if self.disable is None else self.disable


def kl03(c):
    # KL03 Rev. 5.1 Tables 15, 37, 39. 24 MHz fBUS, slew limiting disabled.
    return replace(c, grade=LIMIT, controller_su=22000, target_su=3000,
                   target_hold=7000, min_width=11667, disable=41667,
                   tv=25700 if c.role == "target" else 10000)


def scenes():
    for mode in range(4):
        for role in ("target", "controller"):
            c = Config(f"spi.{role}.m{mode}", role=role, mode=mode, phase=mode*4301)
            for mhz in (1, 3, 6, 12):
                yield replace(c, name=f"{c.name}.{mhz}MHz", hz=mhz*1000000,
                              grade=LIMIT if mhz > 3 else REQUIRED)
            yield replace(c, name=c.name+".lsb", grade=OPTIONAL, lsb=True)
            yield replace(kl03(c), name=c.name+".kl03")
            if role == "controller":
                for j in (3, 6, 9):
                    yield replace(c, name=f"{c.name}.pattern{j}", words=PATTERN[j:j+3]+(0,))
            else:
                for duty in (35, 65):
                    yield replace(c, name=f"{c.name}.duty{duty}", duty=duty,
                                  pull=int(duty == 65))
                for n in range(1, 8):
                    yield replace(c, name=f"{c.name}.abort{n}", grade=RECOMMENDED, abort=n)
                yield replace(c, name=c.name+".s12", grade=RECOMMENDED, s12=True)
                # Table 39 tLead (rounded up to whole ns), and MOSI setup boundary.
                yield replace(c, name=c.name+".edge", grade=LIMIT, select_margin=42000, input_delay=0)
                yield replace(c, name=c.name+".setup", grade=LIMIT, target_su=3000,
                              input_delay=c.period//2-3000)


def bit(word, j, c):
    return word >> (j if c.lsb else 7-j) & 1


def peer(s, c):
    idle, pha = divmod(c.mode, 2)
    phase = s.phase(c)
    if c.role == "controller":
        s.drive("peer", "go", 0)
        s.drive("peer", "miso", Z)
        s.after(c.period+phase, s.drive, "peer", "go", 1)
        s.after(2*c.period+phase, s.drive, "peer", "go", 0)
        index = 0
        def launch():
            nonlocal index
            if index < 32:
                v = bit(c.words[index//8], index % 8, c)
                s.after(c.input_delay, s.drive, "peer", "miso", v)
                index += 1
        def select(v):
            nonlocal index
            index = 0
            if v:
                s.drive("peer", "miso", Z)
            elif not pha:
                launch()
        def clock(v):
            if s.read("cs") == 0 and v == idle ^ pha:
                launch()
        s.listen("cs", select)
        s.listen("sck", clock)
        return

    if c.pull != Z:
        s.pulls["miso"] = c.pull
        s.drive("other", "miso", Z)

    def send():
        for p, v in (("cs", 1), ("sck", idle), ("mosi", 0)):
            s.drive("peer", p, v)
        yield c.period+phase
        for v in (1-idle, idle):
            s.drive("peer", "sck", v)
            yield c.period
        groups = [(w,) for w in c.words] if c.s12 and not pha else [c.words, c.words[:2]]
        if c.abort:
            groups.insert(0, (0x36,))
        for g, words in enumerate(groups):
            s.drive("peer", "cs", 0)
            n = c.abort if not g and c.abort else 8*len(words)
            margin = c.half if c.select_margin is None else c.select_margin
            if not pha:
                s.after(c.input_delay, s.drive, "peer", "mosi", bit(words[0], 0, c))
            yield margin
            for j in range(2*n):
                v = idle ^ (j % 2 == 0)
                s.drive("peer", "sck", v)
                k = (j+1)//2
                if v == idle ^ pha and k < n:
                    s.after(c.input_delay, s.drive, "peer", "mosi", bit(words[k//8], k%8, c))
                if j+1 < 2*n:
                    high = c.period*c.duty//100
                    yield high if v else c.period-high
            yield margin
            s.drive("peer", "cs", 1)
            if c.pull != Z:
                s.after(c.release_ps, s.drive, "other", "miso", 1-c.pull)
                s.after(c.release_ps+c.half, s.drive, "other", "miso", Z)
                yield c.release_ps+2*c.half
            else:
                yield max(c.half, c.release_ps)
        yield c.period
    s.start(send())


def check(w, c):
    mode = MODES[c.mode]
    r = Report(IDS, w, mode)
    idle, pha = divmod(c.mode, 2)
    target = c.role == "target"
    out = "miso" if target else "mosi"
    selections = w.edges("cs", 0)
    releases = w.edges("cs", 1)
    if not target:
        requests = w.edges("go", 1)
        if selections or requests:
            r.check("S-2", len(requests) == len(selections), w.end, "one selection per go")
        for j, (a, start) in enumerate(zip(requests, selections)):
            r.check("S-2", a <= start and (not j or j >= len(releases) or releases[j-1] <= a),
                    start, "selection not triggered by go")
    if target:
        # Use the external pad contribution when a weak bias masks Z.
        driver = "dut" if w.events("miso", "dut") else None
        for j, a in enumerate([0]+releases):
            b = selections[j] if j < len(selections) else w.end+1
            deadline = a+c.release_ps if j else 0
            if deadline > w.end:
                continue
            if deadline >= b:
                # An exact-boundary release at CS assertion is legal.
                if driver or c.pull == Z:
                    r.check("S-7", w.at("miso", b, driver) == Z or
                            any(v == Z for _, v in w.between("miso", a, b, driver)),
                            b, "no MISO release before reselection")
                continue
            if w.events("miso", driver) and (driver or c.pull == Z):
                vals = [(deadline, w.at("miso", deadline, driver))] + w.between("miso", deadline, b, driver)
                for u, v in vals:
                    r.check("S-3 S-7" if j else "S-3", v == Z, u, "MISO driven while deselected")
        if driver:
            for other in ("other", "peer"):
                if w.events("miso", other):
                    for a, _ in w.events("miso", other)+w.events("miso", driver):
                        if w.at("miso", a, other) != Z:
                            r.check("S-7", w.at("miso", a, driver) == Z, a, "target overlap")
        if not selections and releases:
            r.check("S-3", False, releases[0], "missing initial deselect")
    else:
        for a in w.edges("sck"):
            r.check("S-2", w.at("cs", a) == 0, a, "SCK outside selection")
    for j, start in enumerate(selections):
        stop = releases[j] if j < len(releases) else w.end+1
        edges = w.between("sck", start, stop)
        abort = bool(target and c.abort and j == 0)
        if not target:
            bits = 32
        elif abort:
            bits = c.abort
        elif c.s12 and not pha:
            bits = 8
        else:
            bits = 8*(len(c.words) if j == int(bool(c.abort)) else 2)
        tags = f"{mode} S-4 " + ("S-14" if target else "S-2")
        if abort or (j == 1 and c.abort):
            tags += " S-12"
        if j or len(edges) > 16:
            tags += " S-15"
        r.check(tags, stop <= w.end and len(edges) == 2*bits, min(stop, w.end),
                f"expected {bits*2} edges and CS release, saw {len(edges)} edges")
        r.check(tags, w.at("sck", start-1) == idle and w.at("sck", stop-1) == idle,
                start, "wrong SCK idle polarity")
        if not edges:
            continue
        if target and c.select_margin is None and len(edges) > pha:
            sample = edges[pha][0]
            r.check("S-5", sample-start >= c.half, sample, "stimulus violates CS to first sample")
        if not target:
            # S-8, KL03 Table 37: half the actual adjacent period.
            if len(edges) >= 3:
                for gap, period, u in ((edges[0][0]-start, edges[2][0]-edges[0][0], start),
                                       (stop-edges[-1][0], edges[-1][0]-edges[-3][0], stop)):
                    r.check("S-8", 2*gap >= period, u, f"CS margin {gap} < {(period+1)//2}")
        if c.s12 and j and not pha:
            r.check("S-9", start-releases[j-1] >= c.half, start, "S12 deselect < T/2")
        if pha and len(edges) > 16:
            tags += " S-9"
        received = 0
        # scenarios.md, SPI target/controller. Addition carries between bits.
        reply = 0x96 if target else 0x1D
        for i, (a, level) in enumerate(edges):
            r.check(tags, level == (idle ^ (i%2 == 0)), a, "wrong SCK edge")
            if i and c.min_width is not None:
                r.check("S-13", a-edges[i-1][0] >= c.min_width, a, "short SCK pulse")
            if i >= 2 and not target:
                # scenarios.md, SPI controller: requested Hz is a ceiling.
                period = a-edges[i-2][0]
                # Quantize only the entire measured interval, not every cycle.
                elapsed = a-edges[i%2][0]
                r.check("S-13", period >= SECOND//c.hz and elapsed >= (i//2)*SECOND//c.hz,
                        a, "SCK exceeds requested frequency")
                if c.min_hz:
                    r.check("S-13", period <= (SECOND+c.min_hz-1)//c.min_hz,
                            a, "SCK below configured minimum")
            if i % 2 != pha:
                continue
            launch = edges[i-1][0] if i else start
            k = i//2
            local = tags + (" S-11" if c.lsb else " S-10")
            if k == 0:
                local += " S-5"
            for pin, setup, hold in (("mosi", c.target_su, c.target_hold),
                                     ("miso", c.controller_su, c.controller_hold)):
                v = w.at(pin, a)
                timing = "S-13" + (" S-6" if target and pin == out and i else "")
                if not k:
                    timing += " S-5"
                # S12SPIV4 Figs. 12-11/12: launch and sample on opposite edges.
                r.check(timing, v in (0, 1) and not w.between(pin, min(a, a-setup+1), a+max(1, hold)),
                        a, f"{pin} setup/hold violation")
                if pin == out:
                    changes = w.between(pin, launch, a+1)
                    if i and c.tv is not None and changes:
                        r.check(timing, changes[-1][0]-launch <= c.tv, changes[-1][0],
                                f"{pin} valid later than configured tV")
                    if k:
                        last = edges[i-2][0]
                        r.check(local, not w.between(pin, last+1, launch), launch,
                                f"{pin} changed before shift edge")
                    want = bit(reply, k%8, c)
                    r.check(local, v == want, a, f"{pin} bit {k}, expected {want}, got {v}")
                elif v not in (0, 1):
                    r.check(local, False, a, f"undriven {pin}")
            incoming = int(w.at("mosi" if target else "miso", a) == 1)
            received |= incoming << (k%8 if c.lsb else 7-k%8)
            if k%8 == 7:
                reply, received = (received+1) & 255, 0
    return r
