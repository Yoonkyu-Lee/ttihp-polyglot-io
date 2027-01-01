"""Same-port coincidences, evaluated at clock entry, before ISA priority rules.

Instructions include retries. 'open' is a transition from a closed clock,
'due' is firing an existing schedule, 'clear' requests CLR flag clearing and
'wait' is an active countdown. At the first clock of a chip reset, count
only reset versus each pending request, never two suppressed events.
"""

from itertools import combinations

COMMANDS = ("CFG", "PUT", "SCHED", "GET", "CLR")
TX = "tx.edge tx.expire tx.ask tx.load tx.shift tx.udf tx.back tx.wait".split()
RX = "rx.edge rx.start rx.sample rx.external rx.timer rx.last rx.false rx.ovf rx.wait".split()
EVENTS = (*TX, *RX, "open", "close", "due", *COMMANDS, "reset.tx", "reset.rx", "clear", "reset")


def pair(a, b):
    return "pair."+min(a, b)+"+"+max(a, b)


def exclusions():
    impossible = {}

    def exclude(names, others, reason):
        for a in names.split():
            for b in others.split():
                if a != b:
                    impossible[pair(a, b)] = reason

    instructions = " ".join(COMMANDS)
    exclude(instructions, instructions, "Only one thread issues one instruction per clock.")
    exclude("clear", "CFG PUT GET SCHED", "Flag clear requires CLR.")
    exclude("reset.tx reset.rx", "PUT GET SCHED", "Only CFG or CLR can request a side reset.")
    exclude("open", "close", "A gate cannot change in both directions.")
    exclude("close", " ".join(e for e in (*TX, *RX, "due") if e != "tx.back"),
            "Closing blocks all open-qualified events. Back is a raw opposite edge.")
    exclude("open", "tx.expire tx.shift tx.wait rx.timer rx.wait rx.false",
            "A closed clock clears both active bits before the gate reopens.")
    exclude("tx.edge tx.udf", "tx.expire", "TX uses either the external clock or its timer.")
    exclude("tx.edge tx.udf", "tx.back", "A selected edge cannot also be an opposite edge.")
    exclude("tx.shift", "tx.load tx.ask tx.udf", "A shift needs bits left. A request needs none.")
    exclude("tx.udf", "tx.load", "Underflow requires an empty buffer.")
    exclude("tx.wait", "tx.edge tx.expire tx.load tx.ask tx.udf tx.shift",
            "The active countdown is the final else branch of Transmit.")
    exclude("rx.start", "rx.sample rx.external rx.timer rx.last rx.false rx.ovf rx.wait",
            "Start needs an idle timer receiver. Its first sample is at least one clock later.")
    exclude("rx.wait", "rx.sample rx.external rx.timer rx.last rx.false rx.ovf",
            "An active timer counts down only when no sample is due.")
    exclude("rx.external", "rx.timer rx.false", "External and timed sampling use different sources.")
    exclude("rx.false", "rx.edge", "A false start sees the level opposite to the selected edge.")
    exclude("rx.false", "rx.last rx.ovf", "A false start stores no bit and cannot complete a word.")
    exclude("rx.ovf", "GET", "GET takes the old word before the new one can overflow.")
    return impossible


IMPOSSIBLE = exclusions()
PAIRS = {pair(a, b) for a, b in combinations(EVENTS, 2)} - IMPOSSIBLE.keys()


def requests(p, pins, edges, now, previously_closed, command, arg, full):
    """ISA definitions, including events that lose to a higher-priority line."""
    events = []
    if command in COMMANDS:
        events.append(command)
        if command == "CLR" and arg & 8:
            events.append("clear")
        if (command == "CFG" and arg in (4, 6, 7)) or (command == "CLR" and arg & 2):
            events.append("reset.tx")
        if (command == "CFG" and arg in (5, 6, 8)) or (command == "CLR" and arg & 4):
            events.append("reset.rx")
    opened = not p.ctl & 64 or (pins >> (p.ctl & 31) & 1) == (p.ctl >> 5 & 1)
    if opened and previously_closed:
        events.append("open")
    if not opened and p.was_open:
        events.append("close")
    if p.tx & 0x8000:
        clock, select = 1 << (p.tx >> 6 & 31), p.tx >> 11 & 3
        back = edges & clock and select < 2 and bool(pins & clock) != select
        if back:
            events.append("tx.back")
        if opened:
            ext = p.tx & 0x2000
            edge = ext and edges & clock and not back
            expire = not ext and p.active and not p.timer
            ask = (edge or expire) and not (p.active and p.left)
            if edge:
                events.append("tx.edge")
            if expire:
                events.append("tx.expire")
            if ask:
                events.append("tx.ask")
            if p.full and (ask or not p.active and (not ext or p.tx & 1 or p.owed and not back)):
                events.append("tx.load")
            elif ask:
                if edge:
                    events.append("tx.udf")
            elif edge or expire:
                events.append("tx.shift")
            elif p.active:
                events.append("tx.wait")
            if p.scheduled and not (now-p.time) & 0x8000:
                events.append("due")
    if opened and p.rx & 0x8000:
        clock, select = 1 << (p.rx >> 6 & 31), p.rx >> 11 & 3
        opposite = select < 2 and bool(pins & clock) != select
        edge = edges & clock and not opposite
        ext = p.rx & 0x2000
        sample = edge if ext else p.receiving and not p.rtimer
        if edge:
            events.append("rx.edge")
        if not ext and edge and not p.receiving:
            events.append("rx.start")
        elif sample:
            events.extend(("rx.sample", "rx.external" if ext else "rx.timer"))
            if not ext and not p.count and opposite:
                events.append("rx.false")
            elif p.count == p.ctl >> 12:
                events.append("rx.last")
                if full and command != "GET":
                    events.append("rx.ovf")
        elif p.receiving:
            events.append("rx.wait")
    return events


def observe(hits, events, resetting=False):
    pairs = (("reset", e) for e in events) if resetting else combinations(events, 2)
    for a, b in pairs:
        key = pair(a, b)
        if key not in PAIRS:
            raise AssertionError(f"{key}: {IMPOSSIBLE.get(key, 'unknown event')}")
        hits[key] += 1
