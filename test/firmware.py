"""Run assembled firmware against the existing pin oracles (integer ps).

The scene starts at now=2000 (USB observes boot from clock 0). The peer applies Config.phase once. Only
the first synchronizer flop's optional late capture is injected here.
"""

import argparse
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass, replace
from itertools import repeat
import json
import os
from pathlib import Path
from random import Random
import sys

import check_ethernet as ethernet
import check_ethernet_rx as ether_rx
import check_i2c as i2c
import check_spi as spi
import check_uart as uart
import check_usb as usb
from check_test import exercised
from model import Model
from pins import LIMIT, NS, OPTIONAL, RECOMMENDED, REQUIRED, SECOND, Report, Sim, Z

ROOT = Path(__file__).resolve().parents[1]
HZ = 60_000_000
PAD = 5 * NS
READY = 2000
# 추론: setup 시간과 클럭 불확실성을 합친 창. 실리콘 측정값은 없다.
SETUP = 1 * NS
SILICON = {f"I-{i}" for i in range(34, 42)}
SILICON_LABEL = "실리콘에서만 잴 수 있음"
MODULE = {m.Config: m for m in (uart, spi, i2c, usb, ethernet, ether_rx)}

# ISA indices, including the drive contribution on bidirectional inputs.
PINS = {
    "ethernet": {"tdp": 16, "tdm": 17, "go": 3, "rd": 2},
    "usb_device": {"dp": 8, "dm": 9, "pull": 10,
                   "right": 2, "left": 3, "down": 4, "up": 5, "button": 6},
    "uart": {"rx": 2, "tx": 16, "err": 17, "brk": 18},
    "spi_target": {"cs": 3, "sck": 4, "mosi": 5, "miso": 8},
    "spi_controller": {"go": 13, "cs": 19, "sck": 20, "mosi": 21, "miso": 6},
    "i2c_target": {"sda": 9, "scl": 10},
    "i2c_controller": {"sda": 11, "scl": 12, "go": 14},
}


def settings(mod, c):
    if mod in (ethernet, ether_rx):
        return "ethernet", {}
    if mod is usb:
        return "usb_device", {}
    if mod is uart:
        return "uart", dict(BAUD=c.baud, PARITY="NEO".index(c.parity), STOP=c.stop)
    if mod is spi:
        defines = dict(MODE=c.mode, LSB=int(c.lsb))
        if c.role == "controller":
            defines["RATE"] = c.hz
        return "spi_" + c.role, defines
    defines = dict(ADDR=c.address, RATE=c.khz * 1000)
    if c.role == "controller" and c.race == "own":
        defines["OWN"] = c.own
    return "i2c_" + c.role, defines


def source(role, variant):
    path = ROOT / "fw" / (role + ".s")
    port = path.with_name(role + "_port.s")
    return port if variant == "port" and port.is_file() else path


def assemble(path, **defines):
    sys.path.insert(0, str(ROOT))
    try:
        from fw.asm import assemble as build
        return build(path, **defines)
    finally:
        sys.path.pop(0)


def size(program, data):
    for words, bits in ((program, 32), (data, 16)):
        if len(words) != 1024 or any(type(w) is not int or not 0 <= w < 1 << bits for w in words):
            raise ValueError(f"expected 1024 unsigned {bits}-bit words")
    # The image cannot distinguish explicit self-jumps from assembler padding.
    return sum(w != 0x80040000 | a for a, w in enumerate(program))


def tick(n, hz=HZ):
    return n * SECOND // hz


def ceiling(ps, hz=HZ):
    return -(-ps * hz // SECOND)


def phases(mod, c):
    """Keep the original 16-point grid and straddle all four thread slots."""
    hz = c.chip_hz if mod is ether_rx else HZ
    offsets = {i * 4 * SECOND // (16 * hz) for i in range(16)}
    if mod is ether_rx:
        event = mod.first_edge(c)
    elif mod is ethernet:
        event = c.requests[0][0]
    elif mod is usb:
        # Reset start is relative to attach. Attach crosses the output pad.
        event = 100 * usb.MS + PAD
    elif mod is uart:
        event = 2 * c.rx_period
    elif mod is spi:
        event = c.period * (3 if c.role == "target" else 1)
    else:
        event = 2000000 + (c.fall if c.role == "target" else 0)
    # First RX start, CS assertion, GO or resolved SDA START at FF1.
    arrival = event + c.phase + PAD
    first = ceiling(arrival + SETUP // 2, hz)
    for n in range(first, first + 4):
        offsets.add(tick(n, hz) - arrival - SETUP // 2)
    return sorted(offsets)


def trials(mod, c, quick):
    if quick:
        yield c
        return
    for delta in phases(mod, c):
        for seed in (c.seed, c.seed + 1):
            yield replace(c, phase=c.phase + delta, seed=seed)


def idle(mod, c):
    if mod is ether_rx:
        return {"go": 0, "rd": c.idle}
    if mod is ethernet:
        return {"go": 0}
    if mod is usb:
        return {}
    if mod is uart:
        return {"rx": 1}
    if mod is spi and c.role == "target":
        return {"cs": 1, "sck": c.mode >> 1, "mosi": 0}
    if mod is spi:
        return {"go": 0, "miso": Z}
    return {"sda": 1, "scl": 1}


def driver(outputs, index):
    uo, out, oe = outputs
    if index >= 16:
        return uo >> (index - 16) & 1
    bit = index - 8
    return out >> bit & 1 if oe >> bit & 1 else Z


class Board:
    def __init__(self, mod, c, model, trace=None):
        self.model = model
        self.hz = c.chip_hz if mod is ether_rx else HZ
        self.step = trace.step if trace else model.step
        self.sim = mod.bus(c) if mod in (i2c, usb) else Sim(c.seed)
        self.rng = Random(c.seed)
        self.captures = {}
        self.mapping = PINS[settings(mod, c)[0]]
        self.ui = self.uio = 0
        self.outputs = model.uo, model.uio_out, model.uio_oe
        self.drives = [(p, i) for p, i in self.mapping.items() if i >= 8]
        for p, i in self.mapping.items():
            if i < 16:
                self.sample(i, idle(mod, c).get(p, 0))
                self.sim.listen(p, lambda v, i=i: self.input(i, v))
        for p, i in self.drives:
            self.sim.drive("dut", p, driver(self.outputs, i))

    def sample(self, i, value):
        if i < 8:
            self.ui = self.ui & ~(1 << i) | int(value == 1) << i
        else:
            self.uio = self.uio & ~(1 << (i-8)) | int(value == 1) << (i-8)

    def input(self, i, value):
        s = self.sim
        # Report rejects X in the public trace. Continue with a binary
        # sample so a contention failure still reaches the checker.
        arrival = s.now + PAD
        n = ceiling(arrival, self.hz)
        if not s.now or tick(n, self.hz) - arrival >= SETUP:
            s.after(tick(n, self.hz) - s.now, self.sample, i, value)
            return
        # A sub-clock pulse can have both edges before one sample. Use
        # one decision per flop per edge so the two cannot arrive reversed.
        if i not in self.captures or self.captures[i][0] != n:
            self.captures[i] = n, tick(n + self.rng.getrandbits(1), self.hz)
        s.after(self.captures[i][1] - s.now, self.sample, i, value)

    def run(self, end):
        # Batch only between board events. Every chip clock still executes.
        s, step = self.sim, self.step
        n, stop = 0, ceiling(end, self.hz) if end is not None else float("inf")
        outputs = self.outputs
        while n < stop:
            if s.queue and s.next_time <= tick(n, self.hz):
                s.run(tick(n, self.hz))
                if getattr(s, "finished", False):
                    self.outputs = outputs
                    return s.wave
            if end is None and not s.queue:
                raise RuntimeError("adaptive peer stalled")
            limit = min(stop, ceiling(s.next_time, self.hz)) if s.queue else stop
            ui, uio = self.ui, self.uio
            while n < limit:
                result = step(ui, uio)
                n += 1
                if result != outputs:
                    for p, i in self.drives:
                        value = driver(result, i)
                        if value != driver(outputs, i):
                            s.after(tick(n, self.hz) + PAD - s.now, s.drive, "dut", p, value)
                    outputs = result
                    break
        self.outputs = outputs
        return s.run(end)


def horizon(mod, c):
    # Include the peer's recovery/idle tail and bound a stalled peer.
    if mod is ether_rx:
        return mod.horizon(c)
    if mod is ethernet:
        return c.duration+c.phase+c.phase_span
    if mod is uart:
        bits = (len(c.words) + 7) * c.length + c.low + c.tx_break
        return round(bits * max(c.period, c.rx_period)) + 2*(c.phase + c.phase_span)
    if mod is spi:
        return (128 if c.role == "controller" else 16*len(c.words) + 64) * c.period + c.phase + c.phase_span
    periods = 360 if c.role == "controller" else 200
    return periods * SECOND // (c.khz * 1000) + (c.stretch[2] if c.stretch else 0) + c.phase + c.phase_span


def capture(mod, c, program, data, trace=None):
    model = trace.model if trace else Model(program, data)
    boot = Board(mod, c, model, trace)
    if mod is usb:
        # Keep the power-up trace. The adaptive host terminates on completion
        # or first error, including the USB attach and control timeouts.
        mod.peer(boot.sim, c)
        return boot.run(None)
    for pin, v in idle(mod, c).items():
        if pin not in boot.sim.pulls:
            boot.sim.drive("peer", pin, v)
    boot.run(tick(READY, boot.hz))
    board = Board(mod, c, model, trace)
    mod.peer(board.sim, c)
    return board.run(horizon(mod, c))


def responses(mod, c, w, report=None):
    worst = {}
    if mod is ether_rx:
        if report is None:
            report = mod.check(w, c)
        if report.worst_ps:
            return {"rx_end_to_td": report.worst_ps, "td_skew": report.skew_ps}
        return {}
    if mod is ethernet:
        if report is None:
            report = mod.check(w, c)
        return {"go_to_td": report.worst_ps, "td_skew": report.skew_ps}
    if mod is usb:
        if report is None:
            report = mod.check(w, c)
        return {"eop_to_sop": report.worst_ps} if getattr(report, "worst_ps", 0) else {}

    def record(label, start, end):
        if end >= start:
            worst[label] = max(worst.get(label, 0), end-start)

    if mod is uart:
        sources = [a for a, _, v, _ in uart.receive(w, c) if type(v) is int]
        minimum = int(2*c.length)*SECOND*1000//(2*c.baud*(1000+c.allowance))
        ready = 0
        starts = []
        for t in w.edges("tx", 0):
            if t >= ready:
                starts.append(t)
                ready = t + minimum
        for a, b in zip(sources, starts):
            record("rx_start_to_tx_start", a, b)
    elif mod is spi:
        target = c.role == "target"
        pin = "miso" if target else "mosi"
        selects = w.edges("cs", 0)
        releases = w.edges("cs", 1)
        for go, cs in zip(w.edges("go", 1), selects):
            record("go_to_cs", go, cs)
        for j, (a, b) in enumerate(zip(selects, releases)):
            edges = w.between("sck", a, b)
            for k in range(c.mode & 1, len(edges), 2):
                launch = edges[k-1][0] if k else a
                stop = edges[k+1][0] if k+1 < len(edges) else b
                for t, value in w.between(pin, launch, stop, "dut"):
                    if value in (0, 1):
                        record(("sck" if k else "cs") + "_to_" + pin, launch, t)
            if target:
                stop = selects[j+1] if j+1 < len(selects) else w.end+1
                for t, value in w.between(pin, b, stop, "dut"):
                    if value == Z:
                        record("cs_to_miso_release", b, t)
                        break
    else:
        report = Report(i2c.IDS, w, "I-1")
        clean = i2c.clean(w, c, report)
        records = i2c.decode(clean, report, c)
        for go, start in zip(w.edges("go", 1), (a for kind, a, _ in records if kind == "S")):
            record("go_to_start", go, start)
        for _, _, slots in records:
            for k, (fall, rise, value, changed) in enumerate(slots):
                drives = w.between("sda", fall, rise+1, "dut")
                if not drives:
                    continue
                t, v = drives[-1]
                if k % 9 == 8:
                    if v == 0 and value == 0:
                        record("scl_to_ack", fall, max(t, changed))
                elif value == int(v == Z):
                    record("scl_to_sda", fall, max(t, changed))
    return worst


def judge(mod, c, wave, report=None):
    if report is None:
        report = mod.check(wave, c)
    digital = exercised(mod, c) - SILICON
    missing = sorted(item for item in digital if not report[item].count)
    failures = report.failures()
    reasons = []
    if failures:
        first = min(failures, key=lambda key: failures[key].time)
        result = failures[first]
        reasons.append(f"{first} at {result.time} ps: {result.reason}")
    if missing:
        reasons.append("unmeasured " + ", ".join(missing))
    if not any(item.count for item in report.values()):
        reasons.append("zero checks")
    return reasons, missing


def scenes():
    for mod in (uart, spi, i2c):
        for c in mod.scenes():
            yield mod, c


@dataclass
class Trial:
    executed: bool
    reason: str
    missing: list
    times: dict
    clocks: int
    rtl_error: str = ""
    collision: dict | None = None
    pair: dict | None = None


def run_trial(c, program, data, rtl=None):
    mod = MODULE[type(c)]
    try:
        trace = None
        if rtl:
            from lockstep import Mismatch, REGS, ReplayTimeout, Trace
            trace = Trace(program, data)
        wave = capture(mod, c, program, data, trace)
        clocks = trace.compare(rtl, f"seed={c.seed} phase={c.phase} {c.name}", REGS) if rtl else 0
        if mod is ether_rx and c.kinds == ("echo", "echo"):
            pair = mod.measure_pair(wave, c)
            return Trial(True, "", [], {"rx_end_to_td": pair["worst_ps"]}, clocks, pair=pair)
        report = mod.check(wave, c)
        reasons, missing = judge(mod, c, wave, report)
        return Trial(True, " / ".join(reasons), missing, responses(mod, c, wave, report), clocks,
                     collision=getattr(report, "collision", None))
    except (Exception, SystemExit) as exc:
        kind = ""
        if trace is not None:
            if isinstance(exc, ReplayTimeout):
                kind = "timeout"
            elif isinstance(exc, Mismatch):
                kind = "mismatch"
        return Trial(False, f"{type(exc).__name__}: {exc}".replace(str(ROOT), "."), [], {}, 0, kind)


def maxima(worst, measurements):
    for key, value in measurements.items():
        worst[key] = max(value, worst.get(key, 0))


def run_scene(mod, c, build=assemble, *, quick=False, pool=None, variant=None, rtl=None,
              ethernet_source=None):
    role, defines = settings(mod, c)
    cases = list(trials(mod, c, quick))
    row = dict(name=c.name, grade=c.grade, role=role, defines=defines, status="FAIL",
               reason="", executed=False, words=None, worst_ps={}, unmeasured=[],
               silicon_only=sorted(exercised(mod, c) & SILICON), first_failure=None,
               trials=len(cases), failed_trials=0, executed_trials=0, rtl_clocks=0,
               rtl_timeouts=0, rtl_mismatches=0)
    try:
        if mod is uart and (c.bits != 8 or c.stop not in (1, 2)):
            raise ValueError("UART firmware contract only supports eight data bits and 1 or 2 stops")
        path = ethernet_source if mod in (ethernet, ether_rx) and ethernet_source else source(role, variant)
        row["source"] = path.name
        program, data = build(path, **defines)
        row["words"] = size(program, data)
        # Ordered map makes the first counterexample independent of worker speed.
        dispatch = pool.map if pool else map
        results = dispatch(run_trial, cases, repeat(program), repeat(data), repeat(rtl))
        missing = set()
        for case, result in zip(cases, results, strict=True):
            if result.collision is not None:
                obs = row.setdefault("collision", dict(observed=0, jam=0, retry=0, unsupported=0))
                obs["observed"] += 1
                obs["jam"] += result.collision["jam"]
                obs["retry"] += result.collision["retry"]
                obs["unsupported"] += result.collision["status"] == ether_rx.NO_CSMA
                obs["status"] = ether_rx.NO_CSMA if obs["unsupported"] else "jam/retry 관측"
            row["rtl_clocks"] += result.clocks
            row["rtl_timeouts"] += result.rtl_error == "timeout"
            row["rtl_mismatches"] += result.rtl_error == "mismatch"
            row["executed_trials"] += result.executed
            maxima(row["worst_ps"], result.times)
            missing.update(result.missing)
            if result.reason:
                row["failed_trials"] += result.rtl_error != "timeout"
                if row["first_failure"] is None:
                    row["first_failure"] = dict(phase_ps=case.phase, offset_ps=case.phase-c.phase,
                                                seed=case.seed)
                    row["reason"] = result.reason
        row["executed"] = row["executed_trials"] == len(cases)
        row["unmeasured"] = sorted(missing)
        if not row["failed_trials"] and row["rtl_timeouts"]:
            row["status"] = "TIMEOUT"
        elif not row["failed_trials"]:
            row["status"] = "SILICON_ONLY" if row["silicon_only"] else "PASS"
    except (Exception, SystemExit) as exc:
        row["reason"] = f"{type(exc).__name__}: {exc}".replace(str(ROOT), ".")
    return row


def summarize(rows, required, quick=False):
    roles = {}
    completed = set()
    for r in rows:
        role = roles.setdefault(r["role"], dict(max_words=None, worst_ps={}))
        if r["words"] is not None:
            role["max_words"] = max(role["max_words"] or 0, r["words"])
        maxima(role["worst_ps"], r["worst_ps"])
        if r["executed"]:
            completed.add(r["name"])
    silicon = sorted({i for row in rows for i in row["silicon_only"]})
    return dict(scenes=rows, roles=roles, executed=len(completed),
                mode="한 위상" if quick else "위상 훑기",
                silicon_only=silicon, silicon_count=len(silicon), silicon_label=SILICON_LABEL,
                trials=sum(r["trials"] for r in rows),
                executed_trials=sum(r["executed_trials"] for r in rows),
                failed_trials=sum(r["failed_trials"] for r in rows),
                rtl_clocks=sum(r["rtl_clocks"] for r in rows),
                rtl_timeouts=sum(r["rtl_timeouts"] for r in rows),
                rtl_mismatches=sum(r["rtl_mismatches"] for r in rows),
                failed=sum(r["status"] == "FAIL" for r in rows),
                missing_required=sorted(set(required) - completed))


def quick_scene(c, variant, rtl, ethernet_source=None):
    return run_scene(MODULE[type(c)], c, quick=True, variant=variant, rtl=rtl,
                     ethernet_source=ethernet_source)


def ethernet_limits(args, pool, rtl):
    """Opt-in RX measurements. A missed reply is data, a failed run is an error."""
    path = args.ethernet_source or source("ethernet", args.variant)
    report = dict(status="MEASURED", source=path.name, rx_window_us=args.rx_window_us,
                  chip_hz=ether_rx.CHIP_HZ, trials=0, misses=0, worst_ps={}, measurements={})

    def selected(name):
        return ("ethernet.rx."+name).startswith(tuple(args.prefix))

    def probe(name, value, **changes):
        # Stop a rejected setting early. A successful setting must pass
        # every selected phase and seed with both idle polarities.
        cases = []
        for idle_level in (0, 1):
            kinds = ("echo", "echo") if name == "pair" else ("echo",)
            c = ether_rx.Config("ethernet.rx."+name, kinds, idle=idle_level, grade=LIMIT,
                                window=args.rx_window_us*1000*NS, **changes)
            cases.extend(trials(ether_rx, c, args.quick))
        dispatch = pool.map if pool else map
        batch = args.jobs or (1 if args.quick else 12)
        for i in range(0, len(cases), batch):
            group = cases[i:i+batch]
            missed = False
            for result in dispatch(run_trial, group, repeat(program), repeat(data), repeat(rtl)):
                if not result.executed or result.rtl_error:
                    raise RuntimeError(result.reason)
                report["trials"] += 1
                if result.pair is not None:
                    obs = values.setdefault("pair", dict(replies=[0, 0, 0], invalid=0,
                                                         overlap=0, unsupported=0))
                    obs["replies"][result.pair["replies"]] += 1
                    for key in ("invalid", "overlap", "unsupported"):
                        obs[key] += result.pair[key]
                    if obs["unsupported"]:
                        obs["status"] = ether_rx.NO_CSMA
                if result.reason:
                    report["misses"] += 1
                    missed = True
                else:
                    maxima(report["worst_ps"], result.times)
            if missed:
                return False
        if not args.json:
            print("MEASURED", name, value, flush=True)
        return True

    try:
        program, data = assemble(path)
        values = report["measurements"]
        if selected("size"):
            # MTU 1500 less IPv4 and ICMP headers. A size-dependent
            # alignment or padding bug need not be monotone.
            values["max_echo_bytes"] = next((n for n in range(1472, -1, -1)
                                             if probe("size", n, size=n)), None)
        if selected("jitter"):
            passed = [ps for ps in range(0, 24001, 500)
                      if probe("jitter", ps, size=56, jitter=ps, ppm=-100)]
            values.update(jitter_step_ps=500, jitter_pass_ps=passed,
                          max_tested_jitter_ps=max(passed, default=None))
        if selected("latency"):
            values["latency_echo_bytes"] = [n for n in (4, 32, 33, 56)
                                             if probe("latency", n, size=n)]
        if selected("pair"):
            probe("pair", "96 BT")
    except (Exception, SystemExit) as exc:
        report.update(status="ERROR", reason=str(exc).replace(str(ROOT), "."))
    if not report["trials"]:
        report["status"] = "ERROR"
    print(json.dumps(report, sort_keys=True, ensure_ascii=args.json))
    return int(report["status"] == "ERROR")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("prefix", nargs="*")
    parser.add_argument("--grade", choices=(REQUIRED, RECOMMENDED, LIMIT, OPTIONAL, "usb", "ethernet"),
                        help="USB and Ethernet are opt-in grades. Use ethernet.rx --grade limit "
                             "for size, jitter, latency and two-request measurements")
    parser.add_argument("--ethernet-source", type=Path, help="Ethernet assembly file (default fw/ethernet.s)")
    parser.add_argument("--rx-window-us", type=int, default=2000,
                        help="Ethernet observation time after the last request, not an RFC deadline")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--variant", choices=("port",), help="prefer the role's _port.s when present")
    parser.add_argument("--rtl", action="store_true", help="also replay every sampled clock in Icarus")
    parser.add_argument("--rtl-rev", help="compile RTL from a local commit instead of the working tree")
    parser.add_argument("--quick", action="store_true", help="one original phase and seed per scene")
    parser.add_argument("--jobs", type=int, help="worker processes (1 for serial execution)")
    args = parser.parse_args(argv)
    limits = args.grade == LIMIT and args.prefix and all(p.startswith("ethernet") for p in args.prefix)
    if args.ethernet_source and args.grade != "ethernet" and not limits:
        parser.error("--ethernet-source requires --grade ethernet or ethernet --grade limit")
    if args.rx_window_us <= 0:
        parser.error("--rx-window-us must be positive")
    if args.rtl_rev and not args.rtl:
        parser.error("--rtl-rev requires --rtl")
    if args.jobs is not None and args.jobs < 1:
        parser.error("--jobs must be positive")
    jobs = args.jobs or (1 if args.quick and not args.rtl else min(os.cpu_count() or 1, 12))
    separate = {"usb": usb, "ethernet": ethernet}.get(args.grade)
    required = set() if separate else set(
        Path(__file__).with_name("required.txt").read_text(encoding="utf8").splitlines())
    rows = []
    if not args.json:
        print("한 위상" if args.quick else "위상 훑기", flush=True)
    with ExitStack() as stack:
        rtl = None
        if args.rtl:
            from lockstep import REGS, compile_rtl, scratch, snapshot
            work = stack.enter_context(scratch())
            rtl = compile_rtl(work, snapshot(work, args.rtl_rev), REGS)
        pool = stack.enter_context(ProcessPoolExecutor(jobs)) if jobs > 1 else None
        if limits:
            return ethernet_limits(args, pool, rtl)
        selected = []
        if separate is ethernet:
            candidates = ((m, c) for m in (ethernet, ether_rx) for c in m.scenes())
        else:
            candidates = ((separate, c) for c in separate.scenes()) if separate else scenes()
        for mod, c in candidates:
            if c.grade == REQUIRED:
                required.add(c.name)
            if args.grade and c.grade != args.grade or args.prefix and not c.name.startswith(tuple(args.prefix)):
                continue
            selected.append(replace(c, window=args.rx_window_us*1000*NS) if mod is ether_rx else c)
            if separate:
                required.add(c.name)
        if pool and args.quick:
            # A one-element map per scene would leave all other workers idle.
            results = pool.map(quick_scene, selected, repeat(args.variant), repeat(rtl),
                               repeat(args.ethernet_source))
        else:
            results = (run_scene(MODULE[type(c)], c, quick=args.quick, pool=pool,
                                 variant=args.variant, rtl=rtl, ethernet_source=args.ethernet_source)
                       for c in selected)
        for row in results:
            rows.append(row)
            if not args.json:
                first = row["first_failure"]
                detail = f"phase={first['phase_ps']}ps seed={first['seed']}" if first else ""
                print(row["status"], row["name"], f"failed {row['failed_trials']}/{row['trials']}",
                      detail, row["reason"], row.get("collision", ""), flush=True)
    report = summarize(rows, required, args.quick)
    if any(isinstance(c, ether_rx.Config) for c in selected):
        report.update(rx_window_us=args.rx_window_us, chip_hz=ether_rx.CHIP_HZ)
        if not args.json:
            print("RD observation tail (us)", args.rx_window_us, "RX chip Hz", ether_rx.CHIP_HZ)
    if args.json:
        print(json.dumps(report, sort_keys=True))
    else:
        for name, role in report["roles"].items():
            print(name, "max non-padding words", role["max_words"], "worst ps", role["worst_ps"])
        print("executed", report["executed"], "failed", report["failed"])
        if args.rtl:
            print("RTL clocks compared", report["rtl_clocks"], "mismatches", report["rtl_mismatches"],
                  "timeouts", report["rtl_timeouts"])
        print("trials", report["executed_trials"], "of", report["trials"], "failed", report["failed_trials"])
        print(SILICON_LABEL, report["silicon_count"], *report["silicon_only"])
        print("missing required", len(report["missing_required"]), *report["missing_required"])
    return int(not report["executed"] or bool(report["failed"] or report["missing_required"])
               or args.rtl and (not report["rtl_clocks"] or bool(report["rtl_timeouts"])))


if __name__ == "__main__":
    sys.exit(main())
