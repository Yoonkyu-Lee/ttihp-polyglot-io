"""Clock reference for docs/isa.md. step() returns outputs at the END of now.

step() takes the synchronized reset. Use ResetSync for the external pin,
including pins(rst_n) when no clock is running.
Model(program, data) bypasses the loader. Inspect pc[t], regs[t][r], data[a],
ports[t] and ports[t].flags after any step. In a 16-bit word bits 31:16
mask unknown bits of 15:0. Unknown instruction slots are None.
"""

from dataclasses import dataclass

MASK = 0xffff
UNKNOWN = MASK << 16
RELEASE = 2


class Undefined(ValueError):
    pass


class ResetSync:
    """Reset and loading. Only OE is clamped between sampling edges."""

    def __init__(self, model):
        self.model = model
        self.sample = False
        self.running = False

    def pins(self, rst_n):
        m = self.model
        return m.uo, m.uio_out, m.uio_oe if rst_n and self.running else 0

    def step(self, ui, uio, rst_n):
        self.running, self.sample = self.sample, rst_n
        self.model.step(ui, uio, self.running)
        return self.pins(rst_n)


def _bit(word, i):
    return (word >> i) & 0x10001


def _reverse(word):
    return int(f"{word:016b}"[::-1], 2)


def _alu(fn, a, b):
    if fn == 5:
        return b
    if fn == 10:
        return _reverse(b & MASK) | (_reverse(b >> 16) << 16)
    x, y = a >> 16, b >> 16
    a, b = a & MASK, b & MASK
    if fn in (0, 1):
        # Carry or borrow can affect every bit above the first unknown.
        u = x | y
        u = (u | -u) & MASK
        v = a + b if fn == 0 else a - b
    elif fn == 2:
        v, u = a & b, (x & (b | y)) | (y & a)
    elif fn == 3:
        v, u = a | b, (x & ~b) | (y & ~a)
    elif fn == 4:
        v, u = a ^ b, x | y
    elif fn in (6, 7):
        if y & 15:
            return UNKNOWN
        k = b & 15
        v, u = (a << k, x << k) if fn == 6 else (a >> k, x >> k)
    else:
        bit = 0x8000 if fn == 8 else 1
        v, u = (a << 1, x << 1) if fn == 8 else (a >> 1, x >> 1)
        if x & bit:
            u |= b | y
        elif a & bit:
            v ^= b
            u |= y
    return (v & ~u & MASK) | ((u & MASK) << 16)


@dataclass(slots=True)
class Port:
    tx: int = 0
    rx: int = 0
    ctl: int = 0
    tper: int = 0
    rper: int = 0
    was_open: bool = False
    active: bool = False
    full: bool = False
    owed: bool = False
    word: int = 0
    length: int = 0
    shift: int = 0
    last_index: int = 0
    left: int = 0
    timer: int = 0
    scheduled: bool = False
    time: int = 0
    value: int = 0
    receiving: bool = False
    count: int = 0
    partial: int = 0
    rtimer: int = 0
    buffer: int = 0
    stamp: int = 0
    rxf: bool = False
    ovf: bool = False
    udf: bool = False
    abt: bool = False

    @property
    def output(self):
        return (self.ctl >> 7) & 31

    @property
    def txe(self):
        return not self.full

    @property
    def busy(self):
        return self.active or self.full or self.scheduled

    @property
    def flags(self):
        return (self.txe << 2 | self.rxf << 3 | self.ovf << 4 | self.udf << 5
                | self.abt << 6 | self.busy << 7)

    def reset_tx(self):
        self.active = self.full = self.scheduled = self.owed = self.udf = self.abt = False
        self.word = self.length = self.last_index = self.shift = self.left = 0
        self.timer = self.time = self.value = 0

    def reset_rx(self):
        self.receiving = self.rxf = self.ovf = False
        self.count = self.partial = self.rtimer = self.buffer = 0

    def transmit(self, pins, edges, now):
        tx = self.tx
        clock = 1 << (tx >> 6 & 31)
        select = tx >> 11 & 3
        changed = edges & clock
        back = changed and select < 2 and bool(pins & clock) != select
        edge = tx & 0x2000 and changed and not back
        expire = not tx & 0x2000 and self.active and not self.timer
        ask = (edge or expire) and (not self.active or not self.left)
        drive = None
        if self.full and (ask or not self.active and (
                not tx & 0x2000 or tx & 1 or self.owed and not back)):
            self.active, self.full, self.owed = True, False, False
            self.shift, self.left, self.timer = self.word, self.length - 1, self.tper
            self.last_index = self.left
            drive = _bit(self.shift, self.left if tx & 0x4000 else 0)
        elif ask:
            self.active = False
            if edge:
                self.udf = self.owed = True
        elif edge or expire:
            self.left -= 1
            self.timer = self.tper
            drive = _bit(self.shift, self.left if tx & 0x4000 else self.last_index - self.left)
        elif self.active:
            self.timer = (self.timer - 1) & MASK
        if back:
            self.owed = False
        if self.scheduled and not (now - self.time) & 0x8000:
            self.scheduled = False
            drive = self.value
        return drive

    def receive(self, pins, edges, now):
        rx = self.rx
        clock = 1 << (rx >> 6 & 31)
        select = rx >> 11 & 3
        back = select < 2 and bool(pins & clock) != select
        edge = edges & clock and not back
        if rx & 0x2000:
            if not edge:
                return
            self.stamp = now
        elif not self.receiving:
            if edge:
                self.receiving = True
                self.count, self.rtimer, self.stamp = 0, self.rper // 2, now
            return
        elif self.rtimer:
            self.rtimer -= 1
            return
        elif not self.count and back:
            self.receiving = False
            return
        bit = pins >> (rx & 31) & 1
        word = self.partial if self.count else 0
        self.partial = (word << 1 | bit) if rx & 0x4000 else (word | bit << self.count)
        self.count += 1
        self.rtimer = self.rper
        if self.count == (self.ctl >> 12) + 1:
            self.receiving, self.count = False, 0
            if self.rxf:
                self.ovf = True
            else:
                self.buffer, self.rxf = self.partial, True


class Model:
    def __init__(self, program=(), data=(), *, strict=True):
        self.strict = strict
        self.program = [None] * 1024
        self.data = [UNKNOWN] * 1024
        self.load(program, data)
        self.reset()

    def load(self, program, data=()):
        if len(program) > 1024 or len(data) > 1024:
            raise ValueError("memory image too long")
        self.program[:len(program)] = program
        self.data[:len(data)] = [word & MASK for word in data]

    def reset(self):
        # Reset and loading: only the memories retain defined contents.
        self.regs = [[UNKNOWN] * 8 for _ in range(4)]
        self.pc = [0, 256, 512, 768]
        self.ports = [Port() for _ in range(4)]
        self.cancel = [0] * 4
        self.filters = [0] * 16
        self.counts = [0] * 16
        self.owners = [None] * 32
        self._running = []
        self.uo, self.uio_out, self.uio_oe = 255, 0, 0
        self.od_written = 0
        self.od = self.now = self.sync = self.level = self._pending = 0
        self.pins = 255 << 16
        self.loading = None
        self.load_bits = self.load_word = self.load_address = 0
        self._warmup = 3

    def _known(self, word, use, mask=MASK):
        if self.strict and word >> 16 & mask:
            raise Undefined(f"clock {self.now}: unknown value used for {use}")
        return word & mask

    def _filter(self):
        changed = (self.sync ^ self.level) | self._pending
        while changed:
            mask = changed & -changed
            i = mask.bit_length() - 1
            if not (self.sync ^ self.level) & mask:
                self.counts[i] = 0
            elif self.counts[i] >= self.filters[i]:
                self.level ^= mask
                self.counts[i] = 0
            else:
                self.counts[i] += 1
            changed ^= mask
        self._pending = self.sync ^ self.level

    def _drive(self, i, v, owner=None):
        if not 8 <= i < 24 or self.owners[i] is not owner:
            return
        if v != RELEASE:
            v = self._known(v, f"pin {i}", 1)
        mask = 1 << (i & 7)
        if i >= 16:
            if v != RELEASE:
                self.uo = self.uo | mask if v else self.uo & ~mask
        elif v == RELEASE:
            self.od_written &= ~mask
            self.uio_oe &= ~mask
        elif self.od & mask:
            # Pins / Open drain. Only an actual write establishes this
            # invariant. Neither a CFG nor a change of owner writes a pin.
            self.od_written |= mask
            self.uio_out &= ~mask
            self.uio_oe = self.uio_oe & ~mask if v else self.uio_oe | mask
        else:
            self.od_written &= ~mask
            self.uio_oe |= mask
            self.uio_out = self.uio_out | mask if v else self.uio_out & ~mask

    def _pin(self, t, i):
        if i < 24:
            return self.pins >> i & 1
        if i == 24:
            return int(not (self.now - self._known(self.regs[t][7], "TIME")) & 0x8000)
        if i == 25:
            return 1
        return self.ports[t].flags >> (i - 24) & 1

    def _config(self, t, arg, b):
        if arg > 8:
            return
        used = (0xff03, 0xff03, MASK, 63, 0xffc1, 0xffdf, MASK, MASK, MASK)[arg]
        b = self._known(b, "configuration", used)
        if arg < 2:
            for k in range(8):
                if b & (256 << k):
                    self.filters[8 * arg + k] = b & 3
        elif arg == 2:
            mask = b >> 8
            self.od = (self.od & ~mask) | (b & mask)
        elif arg == 3:
            self.cancel[t] = b
        else:
            p = self.ports[t]
            setattr(p, ("tx", "rx", "ctl", "tper", "rper")[arg - 4], b)
            if arg == 6:
                p.was_open = False
            self._running = [q for q in self.ports if (q.tx | q.rx) & 0x8000 or q.ctl & 64]
            self.owners = [None] * 32
            for q in reversed(self._running):
                if q.tx & 0x8000:
                    self.owners[q.output] = q

    def _execute(self, t, w):
        pc = self.pc[t]
        if w is None:
            if self.strict:
                raise Undefined(f"clock {self.now}: uninitialized instruction at {pc}")
            w = 0
        op = w >> 28
        rd, ra = w >> 25 & 7, w >> 22 & 7
        r, p = self.regs[t], self.ports[t]
        a = r[ra]
        b = w & MASK if w & 0x40000 else r[w >> 19 & 7]
        nxt = (pc + 1) & 1023
        target = w & 1023
        sub = w >> 16 & 3
        cmd = None
        if op < 3:
            fn = op * 4 + sub
            if fn != 11:
                r[rd] = _alu(fn, a, b)
        elif op == 3:
            self._known(a, "load address", 1023)
            r[rd] = UNKNOWN if a >> 16 & 1023 else self.data[(a + target) & 1023]
        elif op == 4:
            addr = self._known(a, "store address", 1023)
            value = r[w >> 19 & 7]
            self._known(value, "store data")
            self.data[(addr + target) & 1023] = value
        elif op == 5:
            src = w & 7
            if src < 6:
                r[rd] = (self.level, self.uo, self.now, p.stamp, p.flags, t)[src]
        elif op == 6:
            group, mask = w & 3, w >> 8 & 255
            while mask and group != 3:
                k = mask.bit_length() - 1
                self._drive((16 if group == 1 else 8) + k, RELEASE if group == 2 else _bit(a, k))
                mask ^= 1 << k
        elif op == 7:
            if rd == 6:
                take = self._pin(t, w >> 17 & 31) == (sub & 1)
            elif rd < 6:
                if w & 0x40000:
                    b = w >> 10 & 255
                if rd >= 4:
                    both = self._known(_alu(2, a, b), "bit branch")
                    take = bool(both) == (rd == 4)
                else:
                    a, b = self._known(a, "branch"), self._known(b, "branch")
                    take = (a == b, a != b, a < b, a >= b)[rd]
            else:
                take = False
            if take:
                nxt = target
        elif op == 8:
            nxt = target if w & 0x40000 else self._known(a, "jump", 1023)
            if w & 0x20000:
                r[rd] = (pc + 1) & 1023
        elif op == 9:
            cancel = self.cancel[t]
            pin = w >> 11 & 31
            if w & 1024 and self._pin(t, cancel & 31) == cancel >> 5:
                nxt = target
            elif self._pin(t, w >> 17 & 31) != (sub & 1):
                return None
            elif rd in (1, 2, 6, 7):
                if rd >= 6:
                    self._drive(pin, _bit(a, 15 if rd == 6 else 0))
                    bit = 0
                else:
                    bit = self._pin(t, pin)
                if rd in (1, 6):
                    r[ra] = (a << 1 & 0xfffefffe) | bit
                else:
                    r[ra] = (a >> 1 & 0x7fff7fff) | bit << 15
            elif rd:
                self._drive(pin, rd - 3)
        elif op == 10:
            arg = w >> 22 & 15
            if sub == 3:
                if arg & 1:
                    if arg & 8:
                        p.abt = p.udf = p.ovf = False
                    cmd = (sub, arg, 0)
                elif p.rxf:
                    r[rd], p.rxf = p.buffer, False
                else:
                    return None
            elif sub == 0:
                cmd = (sub, arg, b)
            elif p.tx & 0x8000 and not p.abt:
                if sub == 1 and p.full:
                    return None
                if sub == 1 or arg & 3 != 3:
                    cmd = (sub, arg, b)
        self.pc[t] = nxt
        return cmd

    def _advance(self, p, edges, reset):
        pins, ctl = self.pins, p.ctl
        opened = not ctl & 64 or (pins >> (ctl & 31) & 1) == (ctl >> 5 & 1)
        closing = not opened and p.was_open
        p.was_open = opened
        if reset & 2:
            p.reset_tx()
        if reset & 4:
            p.reset_rx()
        if not opened:
            p.active = p.owed = p.receiving = False
            p.count = 0
            if closing:
                p.abt = not reset & 16
                p.full = p.scheduled = False
            if p.tx & 0x8000:
                self._drive(p.output, RELEASE, p)
        else:
            if p.tx & 0x8000 and not reset & 2:
                v = p.transmit(pins, edges, self.now)
                if v is not None:
                    self._drive(p.output, v, p)
            if p.rx & 0x8000 and not reset & 4:
                p.receive(pins, edges, self.now)
        return closing

    def step(self, ui=0, uio=0, rst_n=True):
        if not rst_n:
            # Exact clocks applies across clock 0 too. A strobe already
            # high during reset is not a rising edge on release.
            previous = self.sync
            self.reset()
            self.pins |= previous
            self.level = previous
            self.sync = ui | uio << 8
            return 255, 0, 0
        if self.loading is None:
            self.loading = bool(ui & 128)
        if self.sync != self.level or self._pending:
            self._filter()
        self.sync = ui | uio << 8
        pins = self.level | self.uo << 16
        edges = pins ^ self.pins
        self.pins = pins
        t = (self.now - 3) & 3
        cmd = None
        if self.loading:
            if edges & pins & 2:
                self.load_word = self.load_word << 1 | (pins & 1)
                self.load_bits += 1
                if self.load_bits == 32:
                    if self.load_address < 1024:
                        self.program[self.load_address] = self.load_word
                    else:
                        self.data[self.load_address - 1024] = self.load_word & MASK
                    self.load_address = (self.load_address + 1) & 2047
                    self.load_bits = self.load_word = 0
        elif self._warmup:
            self._warmup -= 1
        else:
            pc = self.pc[t]
            w = self.program[pc]
            if w != 0x80040000 | pc:
                cmd = self._execute(t, w)

        # GET and flag clears precede events. PUT, SCHED, configuration and
        # ownership changes commit afterwards, with the old gate and owner.
        if cmd:
            sub, arg, b = cmd
            reset = {4: 2, 5: 4, 6: 22, 7: 2, 8: 4}.get(arg, 0) if sub == 0 else (
                arg & 6 if sub == 3 else 0)
            port = self.ports[t]
            closing = False
            for p in self._running:
                if p is port:
                    closing = self._advance(p, edges, reset)
                else:
                    self._advance(p, edges, 0)
            if sub == 0:
                self._config(t, arg, b)
            elif not closing and sub == 1:
                port.word, port.length, port.full = b, arg + 1, True
            elif not closing and sub == 2:
                port.time = self._known(b, "schedule time")
                port.value, port.scheduled = arg & 3, True
        else:
            for p in self._running:
                self._advance(p, edges, 0)
        self.now = (self.now + 1) & MASK
        return self.uo, self.uio_out, self.uio_oe
