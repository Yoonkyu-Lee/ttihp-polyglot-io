"""Execution boundaries and simultaneous events on one port (docs/isa.md)."""

from itertools import product

from port_stimulus import parallel
from stimulus import CLEAR, FLAGS, GET, NOP, STAMP, cfg, log_word, mov, put, sched


def pulse(pads, index, first, stop):
    """Times are synchronized levels. Present each pad one clock earlier."""
    bank, bit = divmod(index, 8)
    for n in range(first-1, stop-1):
        ui, uio = pads[n]
        pads[n] = (ui, uio | 1 << bit) if bank else (ui | 1 << bit, uio)


def scheduled_bits(external=False):
    """One override around bit 2, then five more observable bits without a new PUT."""
    streams, pads = [], [(0, 0)]*970
    for t in range(4):
        code = []
        for j, (v, delta) in enumerate(product(range(3), range(-2, 3))):
            first = 3+t+4*len(code)+17
            msb = (j+t) & 1
            bits = 0x69 if v == 1 else 0x96
            tx = 0x8000 | msb << 14 | (0x2800 | t << 6 if external else 0)
            code += [cfg(6, (8+t) << 7), cfg(7, 4), cfg(4, tx),
                     sched(first+10+delta, v), put(8, bits)] + [NOP]*11
            if external:
                for n in range(first, first+41, 5):
                    pulse(pads, t, n, n+2)
        streams.append(code)
    return parallel("sched_edges" if external else "sched_bits", streams, pads)


def open_rx():
    """Only a selected edge at or after opening can sample or start a word."""
    streams, pads = [], [(0, 0)]*800
    for t in range(4):
        code = [mov(7, 0)]
        for j, (external, delta) in enumerate(product((False, True), range(-2, 3))):
            gate = 3+t+4*len(code)+20
            edge = gate+delta
            rx = 0x8800 | external << 13 | (4+t) << 6 | (8+t)
            address = 256*t+3*j
            code += [cfg(6, 0x1060 | t), cfg(8, 5), cfg(5, rx)] + [NOP]*6
            code += [FLAGS, log_word(7, 0, address), STAMP, log_word(7, 0, address+1)]
            code += [GET, log_word(7, 0, address+2)] if delta >= 0 else [NOP, NOP]
            # Open -> closed -> open, with a real interval closed after CTL.
            pulse(pads, t, gate-21, gate-6)
            pulse(pads, t, gate, gate+39)
            pulse(pads, 4+t, edge, edge+6)
            if external:
                pulse(pads, 4+t, edge+10, edge+12)
            # A one-clock data pulse distinguishes a delayed first sample.
            first = edge if external else edge+3
            pulse(pads, 8+t, first, first+1)
        streams.append(code)
    return parallel("open_rx", streams, pads)


def collision(t, tx, rx, gate, command, pads):
    """Place the instruction, deadlines and selected pad events at clock n."""
    n = 47+t
    ctl = (16+t) << 7
    if gate == "open":
        ctl |= 64 | (8+t)
        pulse(pads, 8+t, n-18, n)
    if gate == "close":
        ctl |= 96 | (8+t)
        pulse(pads, 8+t, n-42, n)
    external = tx in ("empty", "load")
    code = [mov(7, 0), cfg(6, ctl), cfg(7, 12 if tx == "wait" else 10), cfg(8, 5),
            cfg(5, 0x8000 | (rx == "edge") << 13 | (4+t) << 6 | (12+t)),
            cfg(4, 0x8000 | external << 13 | t << 6), NOP, CLEAR,
            NOP if tx == "empty" else put(1 if tx == "refill" else 4, 5),
            sched(n, 0), put(3, 6) if tx == "refill" else NOP, command,
            FLAGS, log_word(7, 0, t), STAMP, log_word(7, 0, t+4)]
    if command == GET | 1 << 25:
        code.append(log_word(7, 1, t+8))
    # The old received word is full even before closing. A second completion
    # can overflow it or replace it on GET. Timer samples follow starts by 3.
    pulse(pads, 4+t, n-24, n-23)
    if rx in ("timer", "false", "wait"):
        start = n-2 if rx == "wait" else n-3
        pulse(pads, 4+t, start-1, start)
    if rx == "false":
        pulse(pads, 4+t, n, n+2)
    else:
        pulse(pads, 4+t, n-1, n)
    pulse(pads, 12+t, n, n+1)
    if external:
        pulse(pads, t, n-1, n)
    else:
        pulse(pads, t, n, n+2)  # Back can coincide with a timer expiration.
    return code


def collisions():
    # A Latin square puts every instruction against every TX and RX profile,
    # including both side resets. Gate transitions get their own rows.
    commands = (cfg(6, 0), put(3, 2), sched(60, 1), GET | 1 << 25, GET | 15 << 22)
    transmit = ("load", "empty", "shift", "refill", "wait")
    receive = ("start", "edge", "timer", "false", "wait")
    rows = [(tx, rx, "steady", commands[(i+j) % 5])
            for i, tx in enumerate(transmit) for j, rx in enumerate(receive)]
    # No refill before opening. The waiting word would stall the second PUT.
    rows += [(tx, "edge" if i % 2 else "start", "open", commands[i])
             for i, tx in enumerate(("load", "empty", "shift", "wait", "wait"))]
    rows += [("empty" if i == 1 else "wait", "edge", "close", cmd)
             for i, cmd in enumerate(commands)]
    rows.append(("wait", "edge", "open", commands[2]))
    for j in range(0, len(rows), 4):
        pads = [(0, 0)]*100
        streams = [collision(t, *row, pads) for t, row in enumerate(rows[j:j+4])]
        case = parallel(f"collision_{j//4}", streams, pads)
        # Each boot executes the same stimulus. On the first, interrupt one
        # of the four slots. Keep its exact pad stimulus across assertion.
        n = 47+(0, 1, 2, 3, 0, 3, 2, 1, 0)[j//4]
        case.prelude = tuple((*pads[i], i < n-1) for i in range(n))
        yield case
