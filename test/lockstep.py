"""Clock-by-clock, four-state Icarus comparison. Run from the repository or test/.

python test/lockstep.py [--no-ports] [--seed 42] [--regs regs]
python test/firmware.py --rtl --grade required [--quick]
"""

import argparse
from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
from itertools import chain
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

from coincidence import collisions, open_rx, scheduled_bits
from events import IMPOSSIBLE, PAIRS
from model import Model
from port_stimulus import (config_timing, cross, gate_history, gated, guards, inactive, long_periods,
                           port_races, port_restart, priorities, routing, rx_config, sticky,
                           top_period, turnaround, words)
from stimulus import (BOUNDARIES, CORE, PORT, Observed, ResetSync, controls, core, deadlines,
                      directed, filters, flow, interleaved, links, masks, mixed, pin_conditions, ports,
                      count_loader_edges, loader_boundaries, loader_edges, open_drain_cases, page_paths,
                      reset, reset_loads, reset_pins, reset_writes,
                      resize_filter, serial, straight, wait_edges)

TEST = Path(__file__).resolve().parent
ROOT = TEST.parent
TMP = ROOT / ".tmp"
REGS = "core.rf"


class Mismatch(AssertionError):
    pass


class PinViolation(Mismatch):
    """Independent checks that do not stop subsequent pin and SRAM comparison."""

    def __init__(self, context, issues):
        self.issues = issues
        super().__init__(context + " " + " / ".join(issues.values()))


class ReplayTimeout(TimeoutError):
    pass


class SRAMViolation(AssertionError):
    pass


def replay_timeout(clocks):
    # Budget for loaded workers, not a performance requirement on the DUT.
    return 180 + (clocks+999)//1000


def project(config=ROOT / "info.yaml"):
    text = config.read_text(encoding="utf8")
    top = re.search(r'(?m)^\s*top_module:\s*["\']?(\w+)', text).group(1)
    files = text.split("source_files:", 1)[1].split("pinout:", 1)[0]
    names = re.findall(r'(?m)^\s*-\s*["\']?([\w./-]+\.s?v)\b', files)
    if not names or not re.search(rf"\b{top}\s+user_project\b", (TEST / "tb.v").read_text()):
        raise ValueError("info.yaml sources or tb.v top instance missing")
    return top, names


def snapshot(work, rev):
    """Pin all compiler inputs to one local commit during concurrent edits."""
    if not rev:
        return ROOT / "src"
    commit = invoke(["git", "rev-parse", "--verify", "--end-of-options", rev+"^{commit}"], ROOT).strip()
    def copy(path, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(subprocess.check_output(["git", "show", f"{commit}:{path}"], cwd=ROOT))
    src = work / "sources"
    copy("info.yaml", src / "info.yaml")
    for name in project(src / "info.yaml")[1]:
        if Path(name).is_absolute() or ".." in Path(name).parts:
            raise ValueError("invalid source path")
        copy("src/" + name, src / name)
    return src


@contextmanager
def scratch():
    TMP.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=TMP, prefix="lockstep-") as folder:
        yield Path(folder)


def invoke(args, cwd, timeout=180):
    env = dict(os.environ, TMPDIR=str(cwd), TEMP=str(cwd), TMP=str(cwd))
    process = subprocess.run(args, cwd=cwd, capture_output=True, text=True, errors="replace",
                             timeout=timeout, env=env)
    if process.returncode:
        raise RuntimeError((process.stdout + process.stderr)[-1800:])
    return process.stdout


def compile_rtl(work, src=ROOT / "src", regs=None, *, override=None, timeout=180):
    _, names = project(src / "info.yaml") if (src / "info.yaml").is_file() else project()
    image = work / "lockstep.vvp"
    args = ["iverilog", "-g2012", "-DSIM", "-DFUNCTIONAL", "-DLOCKSTEP",
            "-I", str(TEST), "-I", str(src), "-s", "tb", "-o", str(image)]
    if regs:
        if not re.fullmatch(r"[\w.]+", regs):
            raise ValueError("expected a hierarchical 32 x 16 register memory name")
        args.append("-DREGFILE=user_project." + regs)
    invoke(args + [str(p) for p in sorted((TEST / "sram_model").glob("*.v"))]
           + [str(override if override and name == override.name else src / name) for name in names]
           + [str(TEST / "tb.v")], work, timeout=timeout)
    return image


def describe(trace, index, program, data, load):
    m = Model() if load else Model(program, data)
    sync = ResetSync(m)
    for i in range(index):
        at = 6*i
        sync.step(trace[at+1], trace[at+2], trace[at])
    rst, ui, uio, uo, oe, out = trace[6*index:6*index+6]
    t = (m.now-3) & 3
    pc = m.pc[t]
    word = m.program[pc]
    op = "-" if not sync.sample or m.loading or m._warmup or word is None else f"{word:08x}"
    return (f"clock={m.now} record={index} t={t} pc={pc} insn={op} "
            f"ui={ui:02x} uio={uio:02x} flags={m.ports[t].flags:02x} "
            f"model uo={uo:08b} oe={oe:08b} out={out:08b}")


def check_words(path, expected, width, context):
    lines = [s for s in path.read_text().splitlines() if s and not s.startswith("//")]
    if len(lines) != len(expected):
        raise RuntimeError(f"{path.name}: expected {len(expected)} words, got {len(lines)}")
    for i, (bits, v) in enumerate(zip(lines, expected)):
        if len(bits) != width:
            raise RuntimeError(f"{path.name}: wrong word width")
        want = f"{v & ((1 << width)-1):0{width}b}"
        if bits == want:
            continue
        # Only the reference's unknown bits are don't-cares. A DUT X on a
        # known bit is an error, including when the reference bit is zero.
        if any(x != y and not (v >> (2*width-1-k) & 1)
               for k, (x, y) in enumerate(zip(bits, want))):
            raise Mismatch(f"{context} final {path.name}[{i}] model={want} RTL={bits}")


class Trace:
    def __init__(self, program, data, load=False, observe=False, ui7="low"):
        self.program, self.data, self.load = program, data, load
        self.check_program = load
        self.records = bytearray()
        self.od_masks = bytearray()
        self.stopped = False
        cls = Observed if observe else Model
        self.model = cls([], []) if load else cls(program, data)
        self.sync = ResetSync(self.model)
        if load:
            # Change all 32 bits on wrap. Poison the unused upper half of
            # every data word so taking the wrong half is also observable.
            self.initial = [program[0] ^ 0xffffffff, *program[1:]]
            words = (v | (v ^ 0xffff) << 16 for v in data)
            self.before_wrap = self.after_wrap = None
            stream = serial(chain(self.initial, words, [program[0]]), ui7)
            levels = set()
            for n, values in enumerate(stream):
                high = values[0] >> 7
                if n >= 12:
                    levels.add(high)
                    if observe and n > 12 and high != previous:
                        self.model.hits[f"loader.ui7.edge.{high}.{n % 4}"] += 1
                previous = high
                prior = self.model.load_address
                self.step(*values)
                if self.model.load_address == prior:
                    continue
                if observe and prior in (0, 1023, 1024, 2047):
                    self.model.hits[f"loader.ui7.{ui7}.{2048 if self.before_wrap else prior}"] += 1
                if prior == 2047:
                    self.before_wrap = len(self.records)//6
                    if self.model.program != self.initial or self.model.data != data:
                        raise RuntimeError("reference image differs before loader wrap")
                elif self.before_wrap:
                    self.after_wrap = len(self.records)//6
            if levels != {"low": {0}, "high": {1}, "toggle": {0, 1}}[ui7]:
                raise RuntimeError(f"missing UI7 stimulus for {ui7}")
            if (not self.after_wrap or self.model.load_address != 1 or
                    self.model.program != program or self.model.data != data):
                raise RuntimeError("word 2048 must replace only program[0]")
            if observe:
                self.model.hits["loader_wrap"] += 1
        for values in reset():
            self.step(*values)
        self.step(0, 0, True)

    def step(self, ui, uio, rst=True):
        m = self.model
        if not rst and isinstance(m, Observed):
            if m.loading and m.load_bits == 31 and m.sync & 2 and not m.pins & 2:
                bank = "program" if m.load_address < 1024 else "data"
                when = "before" if self.sync.sample else "during"
                m.hits[f"reset.load.{bank}.{when}"] += 1
            if self.sync.sample and m.loading is False and not m._warmup:
                t = (m.now-3) & 3
                if m.program[m.pc[t]] >> 28 == 4:
                    m.hits[f"reset.store.before.{t}"] += 1
        uo, out, oe = self.sync.step(ui, uio, rst)
        self.records.extend((rst, ui, uio, uo, oe, out & oe))
        self.od_masks.append(m.od_written)
        return uo, out, oe

    def compare(self, image, context, regs=None, *, timeout=None):
        cycles = len(self.records)//6
        check_program = self.check_program or self.model.program != self.program
        with scratch() as work:
            args = ["vvp", "-n", str(image), f"+cycles={cycles}"]
            if self.stopped:
                args.append("+stopped")
            if any(self.od_masks):
                args.append("+od_trace")
                (work / "od.bin").write_bytes(self.od_masks)
            if self.load:
                args.extend(("+serial", f"+before_wrap={self.before_wrap}", f"+after_wrap={self.after_wrap}"))
            else:
                if check_program:
                    args.append("+reload")
                for name, words in (("program", self.program), ("data", self.data)):
                    (work / (name+".hex")).write_text("".join(f"{x:x}\n" for x in words))
            (work / "trace.bin").write_bytes(self.records)
            try:
                limit = replay_timeout(cycles)
                log = invoke(args, work, timeout=min(limit, timeout) if timeout is not None else limit)
            except subprocess.TimeoutExpired as error:
                raise ReplayTimeout(f"{context} {cycles} clocks exceeded {error.timeout}s") from error
            if "ERROR: A_DLY must" in log:
                raise SRAMViolation(f"{context} SRAM requires A_DLY tied high")
            fail = re.search(r"MISMATCH (\d+) (.*)", log)
            if fail:
                details = describe(self.records, int(fail[1]), self.program, self.data, self.load)
                raise Mismatch(f"{context} {details} RTL {fail[2]}")
            if f"COMPLETE {cycles} {cycles}" not in log.splitlines() or "ERROR:" in log:
                raise RuntimeError(f"{context} incomplete RTL run: {log[-500:]}")
            if self.load:
                for stage, expected in (("before", self.initial), ("after", self.program)):
                    check_words(work / (stage+".prog"), expected, 32, context)
                    check_words(work / (stage+".mem"), self.data, 16, context)
            check_words(work / "result.mem", self.model.data, 16, context)
            if check_program:
                check_words(work / "result.prog", self.model.program, 32, context)
            if regs:
                check_words(work / "result.regs", sum(self.model.regs, []), 16, context)
            issues = {line.split()[1]: line for line in log.splitlines() if line.startswith("PIN ")}
            if issues:
                raise PinViolation(context, issues)
        return cycles


def reference(case):
    trace = Trace(case.program, case.data, case.serial, observe=True, ui7=case.ui7)
    trace.stopped = case.name == "reset_stopped"
    if case.prelude:
        # Booting in run mode must not write SRAM even on a complete strobe train.
        trace.check_program = True
        count_loader_edges(case.prelude, trace.model.hits)
        for record in case.prelude:
            trace.step(*record)
        for record in reset():
            trace.step(*record)
        trace.step(0, 0, True)
    if case.restart:
        for ui, uio in case.inputs[:case.restart_at]:
            trace.step(ui, uio)
        running = trace.model.now > 0 and trace.model.uio_oe != 0
        for values in reset():
            trace.step(*values)
        trace.step(0, 0, True)
        if running and trace.model.now == 0:
            trace.model.hits["reset_running"] += 1
        before = retired_by_thread(trace.model.hits)
    for ui, uio in case.inputs:
        trace.step(ui, uio)
    if case.serial and trace.model.program != case.program:
        raise RuntimeError("reference loader did not reproduce the program")
    trace.model.count_config_edges(trace.records)
    if case.restart:
        for t, prior in enumerate(before):
            trace.model.hits[f"restarted.{t}"] = trace.model.hits[f"retired.{t}"] - prior
    return trace


def cases(seeds, no_ports=False, include_serial=True):
    for i, seed in enumerate(seeds):
        yield seed, core(seed)
        yield seed, mixed(seed)
        yield seed, interleaved(seed)
        if not no_ports:
            yield seed, ports(seed)
            for generate in (port_races, gated, rx_config, port_restart, words):
                yield seed, generate(seed)
            if i % 8 == 0:
                yield seed, long_periods(seed)
    yield seeds[0], core(seeds[0], restart=True)
    for case in page_paths():
        yield seeds[0], case
    if not no_ports:
        for case in (*guards(), priorities(), config_timing()):
            yield seeds[0], case
        for generate in (cross, routing, inactive, sticky, gate_history, turnaround, top_period):
            yield seeds[0], generate(seeds[0])
    for generate in (flow, straight, links, deadlines, controls, pin_conditions, masks, wait_edges,
                     filters, resize_filter):
        yield seeds[0], generate(seeds[0])
    for case in directed():
        if not no_ports or case.name in ("filter", "threshold", "actions"):
            yield seeds[0], case
    if include_serial:
        for case in reset_loads():
            yield seeds[0], case
        for case in loader_boundaries():
            yield seeds[0], case
        yield seeds[0], loader_edges(seeds[0])
        image = core(seeds[0], load=True)
        yield seeds[0], image
        for mode in ("high", "toggle"):
            yield seeds[0], replace(image, name="serial_"+mode, ui7=mode)
    for case in reset_writes():
        yield seeds[0], case
    for case in (*reset_pins(), *open_drain_cases(no_ports)):
        yield seeds[0], case
    if not no_ports:
        for case in (scheduled_bits(), scheduled_bits(True), open_rx(), *collisions()):
            yield seeds[0], case


def retired_by_thread(hits):
    return [hits[f"retired.{t}"] for t in range(4)]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, action="append", help="repeatable, default 1..64")
    parser.add_argument("--no-ports", action="store_true")
    parser.add_argument("--rev", help="compile a committed local RTL revision")
    parser.add_argument("--regs", default=REGS, help="flat register memory below the project instance")
    parser.add_argument("--sources", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.sources:
        print(*project()[1])
        return 0
    hits, total, count = Counter(), 0, 0
    mixed_counts = []
    restarted = []
    failures = []
    pin_issues = Counter()
    pin_only = 0
    power_only = 0
    with scratch() as work:
        image = compile_rtl(work, snapshot(work, args.rev), args.regs)
        for seed, case in cases(args.seed or range(1, 65), args.no_ports):
            trace = reference(case)
            label = f"seed={seed} case={case.name}"
            try:
                clocks = trace.compare(image, label, args.regs)
            except PinViolation as error:
                failures.append(label)
                pin_only += 1
                power_only += error.issues.keys() == {"powerup"}
                for key, issue in error.issues.items():
                    if not pin_issues[key] or case.name.startswith(("reset_", "od_")):
                        print(f"FAIL {label} {issue}", flush=True)
                    pin_issues[key] += 1
                continue
            except Mismatch as error:
                print(f"FAIL {error}", flush=True)
                failures.append(label)
                continue
            hits.update(trace.model.hits)
            count += 1
            total += clocks
            completed = retired_by_thread(trace.model.hits)
            if case.name == "mixed":
                # Each 250-word stream can skip at most one marker per branch.
                if min(completed) < 200:
                    raise RuntimeError(f"{label} insufficient progress: {completed}")
                mixed_counts.extend(completed)
            if case.name == "interleaved":
                progress = [trace.model.hits[f"restarted.{t}"] for t in range(4)]
                if min(progress) < 232:
                    raise RuntimeError(f"{label} insufficient progress after reset: {progress}")
                restarted.extend(progress)
            print(f"PASS {label} clocks={clocks} retired={completed}", flush=True)
    required = CORE | BOUNDARIES
    if not args.no_ports:
        required |= PORT
    missing = sorted(k for k in required if not hits[k])
    if not args.no_ports:
        print(f"pairs={sum(bool(hits[k]) for k in PAIRS)}/{len(PAIRS)} "
              f"impossible={len(IMPOSSIBLE)}")
    print("coverage", " ".join(f"{k}={hits[k]}" for k in sorted(required)))
    print(f"issued={hits['issued']} retired={hits['retired']} per_thread={retired_by_thread(hits)} "
          f"mixed_retired={sum(mixed_counts)} mixed_min_per_thread={min(mixed_counts, default=0)} "
          f"restart_min_per_thread={min(restarted, default=0)}")
    if pin_only:
        print(f"pin_only={pin_only} powerup_only={power_only} by_rule={dict(pin_issues)}")
    print(f"cases={count+len(failures)} passed={count} mismatches={len(failures)} "
          f"passed_clocks={total} registers={args.regs or 'not probed'} zero={missing}")
    return int(bool(missing or failures) or not count or not total)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (Mismatch, RuntimeError, OSError, subprocess.TimeoutExpired) as error:
        sys.exit(f"FAIL {error}")
