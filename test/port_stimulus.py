"""Constrained sequences for the ISA port state machines and same-clock rules."""

from random import Random

from stimulus import (CLEAR, FLAGS, GET, IDLE, NOP, RESET_TX, STAMP, Case, cfg,
                      log_word, mov, out, put, sched, wait)


def parallel(name, streams, pads, restart_at=None):
    program = IDLE.copy()
    for t, code in enumerate(streams):
        assert len(code) < 256
        program[256*t:256*t+len(code)] = code
    return Case(name, program, [0]*1024, pads, restart=restart_at is not None,
                restart_at=restart_at)


def cross(seed):
    """Use thread-written UO as the clock and data. TX and RX disagree on polarity."""
    rng = Random(seed ^ 0xce)
    streams = []
    for t in range(4):
        clk, data, pin = 16+t, 20+t, 12+t
        code = [mov(7, 0), wait(3, clk), cfg(6, 0x3000 | pin << 7),
                cfg(4, 0xa800 | clk << 6), cfg(5, (0xf000 if t & 1 else 0xe000) | clk << 6 | data),
                put(4, rng.randrange(2, 15))]
        for j in range(4):
            code += [wait(3+((j+t) & 1), data), wait(4, clk), wait(5, pin), wait(3, clk)]
        code += [GET, log_word(7, 0, t), STAMP, log_word(7, 0, 4+t),
                 sched(0, 2), RESET_TX, cfg(4, 0)]
        streams.append(code)
    return parallel("cross", streams, [(0, 0)]*154)


def routing(seed):
    """Force priority across the thread-number wrap and changes of ownership."""
    rng = Random(seed ^ 0xc011)
    pairs = [(a, b) for a in range(4) for b in range(a+1, 4)]
    rng.shuffle(pairs)
    streams = [[] for _ in range(4)]
    for pin in (15, 23):
        for low, high in pairs:
            due = 3+4*len(streams[0])+16
            for t, code in enumerate(streams):
                code += [cfg(6, pin << 7), cfg(4, 0x8000 if t in (low, high) else 0),
                         sched(due, int(t != low)), wait(5, pin), wait(4, pin),
                         cfg(4, 0) if t == low else NOP, sched(0, 1), cfg(4, 0)]
    for t, code in enumerate(streams):
        pin = 12+t
        code += [cfg(2, 0xf0f0), cfg(6, pin << 7), cfg(4, 0x8000), put(3, 2),
                 sched(0, 1), cfg(4, 0), cfg(2, 0xff00)]
    return parallel("routing", streams, [(0, 0)]*440)


def inactive(seed):
    """Distinguish disabled, gated and reserved inputs even when no bit is driven."""
    streams = []
    for t in range(4):
        # Index 24 is TIME for a thread but both current and previous
        # levels must be zero when a port selects it as its clock.
        code = [mov(7, 0), cfg(6, (8+t) << 7), cfg(4, 0x2800), cfg(5, 0x2801),
                FLAGS, log_word(7, 0, 256*t), STAMP, log_word(7, 0, 256*t+1),
                cfg(6, (8+t) << 7 | 0x62), cfg(4, 0xa800), cfg(5, 0xa801),
                FLAGS, log_word(7, 0, 256*t+2), STAMP, log_word(7, 0, 256*t+3)]
        for j, pin in enumerate(range(24, 32)):
            code += [cfg(6, (8+t) << 7), cfg(4, 0xa800 | pin << 6), cfg(5, 0xa000 | pin << 6),
                     FLAGS, log_word(7, 0, 256*t+4+2*j), STAMP, log_word(7, 0, 256*t+5+2*j),
                     cfg(5, 0xa800 | pin), GET, log_word(7, 0, 256*t+24+j)]
        streams.append(code)
    return parallel("inactive", streams, [(3 if n % 4 < 2 else 0, 0) for n in range(520)])


def sticky(seed):
    """Read side-specific sticky flags after every combination of CLR bits."""
    streams = []
    for t in range(4):
        code = [mov(7, 0)]
        for j in range(8):
            arg = 1 | ((j+t) % 8) << 1
            code += [cfg(6, (8+t) << 7), cfg(4, 0xa800), cfg(5, 0xa801),
                     NOP, NOP, GET | arg << 22, FLAGS, log_word(7, 0, 256*t+j)]
        streams.append(code)
    pads = [(0, 0)]*320
    for j in range(8):
        for n in (19+32*j, 22+32*j):
            pads[n] = (3, 0)
    return parallel("sticky", streams, pads)


def gate_history(seed):
    """Close on, before and after a timer's first sample and reopen without a new edge."""
    streams, pads = [], [(0, 0)]*560
    for t in range(4):
        code = [mov(7, 0)]
        for j in range(7):
            start = 3+t+4*len(code)
            config = (8+t) << 7 | 64 | t
            code += [cfg(6, config | (0x1000 if j >= 3 else 0)), cfg(8, 5),
                     cfg(4, 0xb000), cfg(5, 0x8800 | (12+t) << 6 | 15),
                     NOP, NOP, FLAGS, log_word(7, 0, 256*t+2*j),
                     STAMP, log_word(7, 0, 256*t+2*j+1), NOP, FLAGS, log_word(7, 0, 256*t+24+j)]
            # Start at +15. The first sample is +18, the next is +24.
            for d in range(15, 45):
                i = start+d-1
                ui, uio = pads[i]
                if j < 3 and 17+j <= d < 21:
                    ui |= 1 << t
                if (j < 3 and not (26 <= d < 34)) or d < 15+j-1:
                    uio |= 16 << t
                pads[i] = ui, uio
        streams.append(code)
    return parallel("gate_history", streams, pads)


def turnaround(seed):
    # An output used as a gate, edge clock and timer start must use all
    # five index bits. UO7 and UIO7 deliberately hold different levels.
    code = [mov(7, 0), wait(3, 23), wait(4, 22), cfg(8, 5),
            cfg(5, 0x8800 | 23 << 6 | 22), wait(4, 23), NOP, FLAGS,
            log_word(7, 0, 0), STAMP, log_word(7, 0, 1),
            cfg(6, 15 << 7 | 0x60 | 23), cfg(4, 0x8000), put(4, 5),
            sched(0x9000, 1), wait(3, 23), FLAGS, log_word(7, 0, 2),
            cfg(6, 23 << 7), sched(0, 1), wait(3, 23)]
    due = 3 + 4*len(code)+4
    code += [sched(due, 0), wait(4, 23), cfg(4, 0), wait(4, 23)]
    return parallel("turnaround", [code], [(0, 0)]*120)


def top_period(seed):
    streams, pads = [], [(0, 0)]*65600
    for t, period in enumerate((0x7fff, 0x8000, 0xfffe, 0xffff)):
        code = [mov(7, 0), cfg(6, (8+t) << 7 | (0x1000 if t < 2 else 0)),
                cfg(7, period), cfg(8, period), cfg(4, 0x8000),
                cfg(5, 0x8800 | t << 6 | (4+t)), put(3, 5),
                GET, log_word(7, 0, t), 0x50000002, log_word(7, 0, 4+t),
                STAMP, log_word(7, 0, 8+t)]
        streams.append(code)
        start = 33+t if t < 3 else 32770
        for n in range(start-1, len(pads)):
            bit = int(n == start + period//2)
            pads[n] = (pads[n][0] | (1 | bit << 4) << t, 0)
    return parallel("top_period", streams, pads)


def port_races(seed):
    rng = Random(seed ^ 0xbee)
    streams = []
    for t in range(4):
        pin = (8 if t < 2 else 16) + t
        code = [mov(7, 0), FLAGS, log_word(7, 0, 256*t), STAMP, log_word(7, 0, 256*t+1),
                wait(4, pin), cfg(6, pin << 7), put(16, rng.getrandbits(16)),
                FLAGS, log_word(7, 0, 256*t+2), sched(600, 0), FLAGS, log_word(7, 0, 256*t+3),
                cfg(4, 0x8000), cfg(7, 3), sched(0, 3), FLAGS, log_word(7, 0, 256*t+27)]
        # At P=4, the second bit lands nine clocks after SCHED. Make it
        # different from the first bit so masking it on a UO is observable.
        actions = [0, 1, 2, 2] * 2
        rng.shuffle(actions)
        high = False
        for j, value in enumerate(actions):
            now = 3+t+4*len(code)
            bits = 1 if value == 1 else 2
            if value == 2:
                high = not high
                bits = 1 if high else 2
            code += [sched(now+9, value) | rng.randrange(4) << 24,
                     put(3, bits | rng.getrandbits(13) << 3), FLAGS, log_word(7, 0, 256*t+4+j),
                     FLAGS, log_word(7, 0, 256*t+12+j)]
        for j, reset in enumerate((RESET_TX, cfg(4, 0x8000), cfg(7, 3), cfg(6, pin << 7))):
            # Hold a driven HIGH before resetting on a due release.
            code += [sched(0, 1)]
            now = 3+t+4*len(code)
            code += [sched(now+4, 2), reset, FLAGS, log_word(7, 0, 256*t+20+j)]
        # A register deadline differs from all unused immediate bits.
        for j, value in enumerate((0, 1, 2)):
            now = 3+t+4*len(code)
            code += [mov(2, now+7), 0xa0120000 | value << 22 | rng.randrange(0x1000, 0x7000),
                     FLAGS, log_word(7, 0, 256*t+24+j)]
        # At P=1 the scheduled LOW hides bit 1 for exactly one clock.
        # Bit 2 must still appear on the very next clock.
        code.append(cfg(7, 0))
        now = 3+t+4*len(code)
        code += [sched(now+6, 0), put(3, 7), FLAGS, log_word(7, 0, 256*t+28)]
        streams.append(code)
    return parallel("races", streams, [(0, 0)]*460)


def gated(seed):
    rng = Random(seed ^ 0x0ed)
    streams, pads = [], [(0, 0)]*512
    for t in range(4):
        pin, gate, clock = 8+t, 1 << (4+t), 1 << t
        code = [mov(7, 0)]
        for j in range(5):
            start = 3+t+4*len(code)
            ctl = pin << 7 | 64 | (4+t)
            # Write CTL while closed, open, ask without a word, close
            # again with no back edge. CLEAR alone must not revive owed.
            code += [cfg(6, ctl), FLAGS, cfg(4, 0xa800 | t << 6), log_word(7, 0, 256*t+4*j),
                     FLAGS, log_word(7, 0, 256*t+4*j+1), CLEAR, put(2, rng.randrange(4)),
                     FLAGS, log_word(7, 0, 256*t+4*j+2), FLAGS, log_word(7, 0, 256*t+4*j+3),
                     RESET_TX, cfg(6, pin << 7)]
            for d in range(-1, 54):
                mask = gate if d < 10 or 16 <= d < 22 else 0
                if 13 <= d < 38 or 40 <= d < 42:
                    mask |= clock
                n = start+d-1
                pads[n] = (pads[n][0] | mask, 0)
        streams.append(code)
    return parallel("gated", streams, pads)


def rx_config(seed):
    rng = Random(seed ^ 0xc09)
    streams, pads = [], [(0, 0)]*900
    for t in range(4):
        code = [mov(7, 0)]
        args = list(range(9))*2
        rng.shuffle(args)
        for j, arg in enumerate(args):
            start = 3+t+4*len(code)
            # A full one-bit word and nonzero STAMP exist before each CFG.
            # Unknown extra resets are visible in RXF even without a GET.
            code += [cfg(6, (8+t) << 7), cfg(5, 0xa800 | t << 6 | (4+t)),
                     cfg(arg, 0), FLAGS, log_word(7, 0, 256*t+2*j),
                     STAMP, log_word(7, 0, 256*t+2*j+1)]
            n = start+5
            pads[n] = (pads[n][0] | 17 << t, 0)
        start = 3+t+4*len(code)
        code += [cfg(6, 0x60 | (4+t)), cfg(5, 0xa800 | t << 6),
                 FLAGS, log_word(7, 0, 256*t+36), STAMP, log_word(7, 0, 256*t+37)]
        pads[start+5] = (pads[start+5][0] | 1 << t, 0)
        streams.append(code)
    return parallel("rx_config", streams, pads)


def port_restart(seed):
    rng = Random(seed ^ 0xba5e)
    streams = []
    for t in range(4):
        pin = 8+t
        # Data memory survives reset. First entry arms both sides. Only the
        # second entry reads flags, probes the old pin and uses default periods.
        base = 256*t
        code = [mov(7, 0), 0x35c00000 | (base+100), 0x72840000 | (base+14),
                mov(3, 1), log_word(7, 3, base+100), cfg(6, 0x1000 | pin << 7),
                cfg(4, 0x8000), cfg(5, 0x8801), cfg(7, 511+t), cfg(8, 8191+t),
                put(16, 1), put(7, 0), sched(500, 2), IDLE[base+13],
                FLAGS, log_word(7, 0, base), STAMP, log_word(7, 0, base+1),
                wait(4, pin), put(3, 0), FLAGS, log_word(7, 0, base+2),
                cfg(4, 0x8000), put(2, 0), cfg(6, 0x1000 | pin << 7), cfg(5, 0x8801),
                put(3, 2), FLAGS, log_word(7, 0, base+3), FLAGS, log_word(7, 0, base+4),
                GET, log_word(7, 0, base+5)]
        streams.append(code)
    pads = [(3 if 13 <= n < 18 or n >= 68 else 0, 0) for n in range(160)]
    pads[71] = (1, 0)
    return parallel("port_restart", streams, pads, rng.randint(95, 138))


def long_periods(seed):
    rng = Random(seed ^ 0x4096)
    periods = [256, 4095, 4096, rng.randint(4097, 5200)]
    rng.shuffle(periods)
    length = 2*max(periods)+100
    streams = []
    pads = [(0, 0)]*length
    for t, period in enumerate(periods):
        code = [mov(7, 0), cfg(6, 0x1000 | (8+t) << 7), cfg(7, period), cfg(8, period),
                cfg(4, 0x8000), cfg(5, 0x8800 | t << 6 | (4+t)), put(2, 1), GET,
                log_word(7, 0, t), 0x50000002, log_word(7, 0, 4+t), STAMP, log_word(7, 0, 8+t)]
        streams.append(code)
        start = 33+t
        # Just one sample has the data bit set. Advancing the sample or
        # truncating the period changes the received word or GET completion.
        for n in range(start-1, length):
            bit = int(n == start + period//2 + period+1)
            pads[n] = (pads[n][0] | (1 | bit << 4) << t, 0)
    return parallel("periods", streams, pads)


def words(seed):
    rng = Random(seed ^ 0xf00)
    streams = []
    for t in range(4):
        mode = 0x4000 if t % 2 else 0
        # One rising edge every four clocks. The first word uses both
        # extreme bit positions. A second word catches stale partial data.
        code = [mov(7, 0), cfg(6, 0xf000 | (8+t) << 7),
                cfg(4, 0xa800 | mode), cfg(5, 0xa801 | mode),
                mov(3, 0x8001 | rng.randrange(32768)), 0xa3d90000,
                GET | 5 << 25, log_word(7, 5, t), STAMP, log_word(7, 0, t+4),
                GET, log_word(7, 0, t+8), FLAGS, log_word(7, 0, t+12)]
        streams.append(code)
    pads = [(int(n >= 28 and n < 156 and n % 4 == 0) |
             (2 if n in (28, 32, 88, 96, 132) else 0), 0) for n in range(200)]
    return parallel("words", streams, pads)


def guards():
    """Rotate the writer across all four owners. Drive the opposite level."""
    for distance in range(4):
        streams, pads = [], [(0, 0)]*980
        for t in range(4):
            code = [mov(7, 256*t)]
            for j in range(12):
                bank, state, level = j//6, ("idle", "active", "closed")[j//2 % 3], j % 2
                start = 3+4*len(code)
                own = 8+8*bank+4*level+t
                pin = 8+8*bank+4*level+(t+distance) % 4
                bit = 1 << (pin & 7)
                other = 1 << ((pin & 7) ^ 4)
                opposite = 0 if level else 0xffff
                ctl = own << 7 | (65 if state == "closed" else 0)
                send = put(3, 2 if level else 5) if state == "active" else NOP
                code += [cfg(4, 0), wait(3+level, own), cfg(6, ctl), cfg(4, 0xa800),
                         send, mov(1, opposite), NOP,
                         out(1, bank, bit), out(1, bank, bit | other), wait(4-level, pin),
                         wait(6, pin) | 1 << 22, log_word(7, 1, 2*j),
                         mov(1, opposite), wait(7, pin) | 1 << 22, log_word(7, 1, 2*j+1),
                         out(1, 2, bit) if not bank else NOP, wait(5, pin) if not bank else NOP,
                         NOP, cfg(4, 0), cfg(6, 0)]
                if state == "active":
                    # The second bit spans every thread attempt. No concurrent
                    # shift can conceal a thread write. The last bit must follow.
                    for d in (21, 24, 69):
                        pads[start+d-1] = (1, 0)
                elif state == "closed":
                    for d in range(21, 77):
                        pads[start+d-1] = (2, 0)
            streams.append(code)
        yield parallel("guard" if distance == 1 else f"guard_{distance}", streams, pads)


def priorities():
    """Opposite simultaneous drives, an idle owner, then a handover."""
    streams = [[] for _ in range(4)]
    for bank in range(2):
        for low in range(4):
            for high in range(low+1, 4):
                pin = 8+8*bank+low+high
                n = 3+4*len(streams[0])
                values = [(0, 1), (1, 0)] + ([(2, 0), (1, 2)] if not bank else [])
                for t, code in enumerate(streams):
                    code += [cfg(6, pin << 7), cfg(4, 0x8000 if t in (low, high) else 0)]
                    for i, (a, b) in enumerate(values):
                        code.append(sched(n+12+4*i, a if t == low else b))
                    code += [NOP, sched(0, 0) if t == high else NOP,
                             cfg(4, 0) if t == low else NOP, sched(0, 0), cfg(4, 0)]
    return parallel("priorities", streams, [(0, 0)]*540)


def config_timing():
    """Thread t changes the input filter or OD of port (t+1) mod 4."""
    streams, pads = [], [(0, 0)]*1024
    for p in range(4):
        code = [mov(7, p*256)]
        for j in range(18):
            arg, increase, delta = j//6, (j//3) % 2, j % 3-1
            writer = (p-1) % 4
            clock = writer+8*(arg == 1)
            pin = 12+writer if arg == 2 else 16+p
            mask = 1 << (p+4*(arg == 2))
            old, new = (0, mask if arg == 2 else 2)
            if not increase:
                old, new = new, old
            # Slot 8 is the CFG. Each program also configures a different
            # port from the one whose data and STAMP it records.
            due = 3+4*(len(code)+8)+writer+delta
            code += [cfg(4, 0), wait(3, pin), cfg(arg, mask << 8 | old),
                     cfg(6, pin << 7), cfg(4, 0x8000), cfg(5, 0xa800 | clock << 6 | clock),
                     sched(due, 1), NOP, cfg(arg, mask << 8 | new), NOP,
                     STAMP, log_word(7, 0, j), FLAGS, log_word(7, 0, 64+j)]
            for n in range(due-1, due+10):
                ui, uio = pads[n]
                pads[n] = (ui, uio | 1 << writer) if arg == 1 else (ui | 1 << writer, uio)
        streams.append(code)
    return parallel("config", streams, pads)
