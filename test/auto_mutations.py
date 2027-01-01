"""Single-site mutations of the synthesizable Verilog subset used by this chip."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import re
import time

from lockstep import (ROOT, Mismatch, ReplayTimeout, SRAMViolation, cases, compile_rtl,
                      invoke, project, reference, scratch, snapshot)


@dataclass(frozen=True)
class Edit:
    file: str
    line: int
    column: int
    rule: str
    before: str
    after: str

    @property
    def key(self):
        suffix = "."+self.after if self.rule == "signal" else ""
        return f"{self.file[:-2]}:{self.line}:{self.column+1}:{self.rule}{suffix}"

    def apply(self, lines):
        i, j = self.line-1, self.column
        if not self.before or lines[i][j:j+len(self.before)] != self.before:
            raise ValueError(f"stale edit {self.key}")
        result = lines.copy()
        result[i] = result[i][:j] + self.after + result[i][j+len(self.before):]
        return "".join(result)


SWAP = {"==": "!=", "!=": "==", "<": "<=", ">": ">=", ">=": ">", "<=": "<",
        "&": "|", "|": "&", "^": "|", "+": "-", "-": "+", "<<": ">>", ">>": "<<"}
OPERATORS = re.compile(r"==|!=|[<>]=|<<|>>|[<>^&|]|[+-](?!:)")
LITERAL = re.compile(r"\b(\d+'s?([bdh]))([0-9a-fA-F]+)\b")
INDEX = re.compile(r"\[([^\[\]]+)\]")
SYMBOL = re.compile(r"(?<![.\w'])\w+\b")
# Pairs have the same role in adjacent stages, banks or directions.
PAIRS = [
    "a3 b3", "ir2 ir3", "pc3 next3", "t2 t3", "rd4 rd5", "wen4 wen5", "hit3 cancel3",
    "time3 hit3", "port_stamp port_word", "load_prog load_data", "load_addr data_addr",
    "ui0 ui1", "ui1 ui1_prev", "ui7 ui0", "ui_in uio_in", "pin prev", "uo_out uo_prev",
    "cur was", "meta s", "s prev", "drive level", "port_drive port_level",
    "port_free port_drive", "d v", "uio_out uio_oe", "od_mask od_value",
    "load step", "ask tick", "tx_change tx_sel", "rx_change rx_sel", "start sample",
    "tx_clk rx_clk", "rx_clk rx_data", "rx_edge tx_edge", "tx_ext rx_ext",
    "tx_msb rx_msb", "rx_on tx_on", "rx_reset tx_reset", "put sched", "get clr",
    "set_tx set_rx", "set_tper set_rper", "timer rx_timer", "rper tper", "full rx_full",
    "active running", "udf ovf", "owed abt", "buffer sending", "source sending",
    "at next_at", "count rx_len", "left buffer_len", "word joined", "partial joined",
]
PEERS = {}
for pair in PAIRS:
    a, b = pair.split()
    PEERS.setdefault(a, []).append(b)
    PEERS.setdefault(b, []).append(a)

# These are operands in a one-bit predicate. Do not drop terms of data masks.
ATOM = r"(?:~?\b[a-zA-Z_]\w*(?:\[[^\[\]]+\])*|\d+'[bdh][a-fA-F0-9]+)"
TERM = rf"{ATOM}(?:\s*(?:==|!=|>=|<=|<|>)\s*{ATOM})?"
NBA = re.compile(r"(\{[^{};]+\}|\w+(?:\[[^\]]+\])?)\s*<=\s*[^;]+;")
COMMENT = re.compile(r"//[^\n]*|/\*.*?\*/", re.S)


def edits(file, source):
    clean = COMMENT.sub(lambda m: re.sub("[^\n]", " ", m[0]), source)
    symbols = set(SYMBOL.findall(clean))
    widths = {}
    for hi, nets in re.findall(r"\b(?:wire|reg)\s*\[(\d+):0\]\s+([^;=\n]+)", clean):
        for net in nets.split(","):
            if net.strip().isidentifier():
                widths[net.strip()] = int(hi)+1
    parameter = False
    for n, line in enumerate(clean.splitlines(), 1):
        stripped = line.strip()
        if parameter or stripped.startswith(("localparam ", "parameter ")):
            parameter = ";" not in stripped
            continue
        if not stripped or stripped.startswith(("`", "input ", "output ", "module ",
                                                "reg ", "integer ", "genvar ", "for ", "wire _unused")):
            continue
        # A net declaration with an initializer is a continuous assignment.
        if stripped.startswith("wire ") and "=" not in line:
            continue
        line = re.sub(r"\.A_BIST_\w+\([^)]*\)", lambda m: " "*len(m[0]), line)
        # Leave elaboration and loop controls intact, even in inline reset loops.
        line = re.sub(r"for\s*\([^)]*\)", lambda m: " "*len(m[0]), line)
        seen = set()
        for kind, j, before, after in sites(line, widths):
            if kind == "signal" and after not in symbols:
                continue
            changed = line[:j] + after + line[j+len(before):]
            if changed not in seen and changed != line:
                seen.add(changed)
                yield Edit(file, n, j, kind, before, after)


def sites(line, widths):
    nba = NBA.search(line)
    # A relational <= in a predicate is not a procedural assignment.
    if nba and (line[:nba.start()].count("(") != line[:nba.start()].count(")") or
                re.search(r"(?<![!<>=])=(?!=)", line[:nba.start()])):
        nba = None
    if nba:
        yield "delete", nba.start(), nba[0], ";"
    assign = re.search(r"(?<![!<>=])=(?!=)|<=", line)
    left = (nba.start() if nba else 0, assign.end() if assign else 0)
    # Separate the leading control predicate from the LHS of each assignment.
    if assign and not nba:
        last = re.search(r"(?:\{[^{};]+\}|\w+(?:\[[^\]]+\])?)\s*$", line[:assign.start()])
        if last:
            left = last.start(), assign.end()
    expr = line[:left[0]] + " "*(left[1]-left[0]) + line[left[1]:]
    expr = re.sub(r"^\s*wire\s+(?:\[[^\]]+\]\s*)?", lambda m: " "*len(m[0]), expr)
    for m in OPERATORS.finditer(expr):
        if m.start() > 0 and expr[m.start()-1] == "(" and m[0] in ("&", "|"):
            continue
        yield "operator", m.start(), m[0], SWAP[m[0]]
    for m in LITERAL.finditer(expr):
        base = {"b": 2, "h": 16, "d": 10}[m[2]]
        yield "constant", m.start(), m[0], m[1]+format(int(m[3], base) ^ 1, m[2].replace("h", "x"))
    for m in INDEX.finditer(expr):
        s = m[1]
        if re.fullmatch(r"\d+:\d+", s):
            hi, lo = map(int, s.split(":"))
            if hi > lo:
                yield "width", m.start(), m[0], f"[{hi-1}:{lo}]"
        elif "+:" in s:
            yield "index", m.start(), m[0], "[0+:"+s.split("+:")[1]+"]"
        elif ":" not in s:
            yield "index", m.start(), m[0], ("[1]" if s == "0" else "[0]")
            if widths.get(s, 0) > 1:
                yield "width", m.start(), m[0], f"[{s}[{widths[s]-2}:0]]"
    for m in re.finditer(r"\bcase\s*\((\w+)\)|(?<![.'])\b(\w+)\s*;", expr):
        group = 1 if m[1] else 2
        name = m[group]
        if widths.get(name, 0) > 1:
            yield "width", m.start(group), name, f"{name}[{widths[name]-2}:0]"
    for m in re.finditer(r"(?<![.\w'~])(\w+(?:\[\d+\])?)\s*\?", expr):
        if m[1][0].isalpha():
            yield "select", m.start(1), m[1], "!"+m[1]
    for m in SYMBOL.finditer(expr):
        for replacement in PEERS.get(m[0], []):
            if nba or not re.search(rf"\b{replacement}\b", line[left[0]:left[1]]):
                yield "signal", m.start(), m[0], replacement
    for m in re.finditer(r"~(?=[a-zA-Z_(])", expr):
        yield "invert", m.start(), "~", ""
    for m in re.finditer(r"\bif\s*\(\s*(\w+)\s*\)", expr):
        yield "invert", m.start(1), m[1], "!"+m[1]
    # Remove each atomic operand once, using the neutral value of its own
    # operator. Keep parentheses and the other operands' precedence.
    if "if (" in expr or re.match(r"\s*wire\s+\w+\s*=", line):
        for m in re.finditer(rf"(?<![\w.!~'\]])({TERM})(?![\w\[])", expr):
            j, k = m.span()
            pre, post = expr[:j].rstrip(), expr[k:].lstrip()
            if not pre:
                pre = "("
            if pre[-1] not in "(&|" or not post or post[0] not in "&|)?;":
                continue
            op = "&" if pre[-1] == "&" or post[0] == "&" else "|"
            if pre[-1] in "&|" or post[0] in "&|":
                yield "omit", j, m[0], "1'b1" if op == "&" else "1'b0"


# Only a reviewed edit on this exact source tree may be classified equivalent.
EQUIVALENT = {
    "aeedf0ef37ab8ba6dbaafbfaabbc566160a477cf": {
        "core:56:28:operator": "The thread index is modulo four, so +2 and -2 coincide.",
        "core:129:12:constant": "Every enabled write replaces y3, including LD via data4.",
        "inputs:35:20:constant": "Reset sets f=0. The first sample clears count before any CFG.",
        "pins:51:7:delete": "Reset releases UIO. A subsequent drive writes its level with OE.",
        "pins:51:18:constant": "UIO bit 0 is released until a write also sets its level.",
        "port:47:61:constant": "Early is ignored with TX off. Enabling TX rewrites early.",
        "port:48:60:constant": "The data index is unused until an RX write replaces it.",
        "port:49:49:constant": "The gate index is unused until CTL enables and rewrites it.",
        "port:80:20:omit": "Full implies TX enabled. A disabling TX write empties the buffer.",
        "port:90:31:constant": "Load starts active. Any exit to edge-idle overwrites owed before use.",
        "port:133:22:omit": "An external sample is already a matching edge or uses both edges.",
        "port:136:48:width": "Before a sample at most 15 bits are live in partial.",
        "port:144:7:delete": "A timer start follows reset, completion, gate abort or false start, all at count zero.",
        "port:149:21:width": "Bit 15 first appears on completion. The buffer takes joined directly.",
        "port:175:34:signal.owed": "Full excludes ABT. Concurrent full and owed resolve by the next clock, before another PUT.",
        "project:82:34:signal.prev": "UI0 is held from one clock before the strobe through two after.",
        "project:82:62:signal.prev": "UI7 is held throughout reset and four clocks beyond it.",
    }
}


def sources(rev, root):
    commit = invoke(["git", "rev-parse", "--verify", "--end-of-options", rev+"^{commit}"], ROOT).strip()
    tree = invoke(["git", "rev-parse", commit+":src"], ROOT).strip()
    names = invoke(["git", "ls-tree", "--name-only", commit+":src"], ROOT).splitlines()
    names = sorted(n for n in names if n.endswith(".v") and n != "sram_bb.v")
    src = snapshot(root, commit)
    missing = set(names) - set(project(src/"info.yaml")[1])
    if not names or missing:
        raise ValueError(f"empty or uncompiled source set: {missing}")
    return tree, src, {f: (src/f).read_text(encoding="utf8").splitlines(keepends=True) for f in names}


def remaining(deadline):
    seconds = deadline-time.monotonic()
    if seconds <= 0:
        raise TimeoutError("automatic mutation run reached one hour")
    return seconds


def run_edit(edit, src, lines, traces, regs, deadline):
    with scratch() as work:
        changed = work / edit.file
        changed.write_text(edit.apply(lines[edit.file]), encoding="utf8")
        try:
            image = compile_rtl(work, src, regs, override=changed, timeout=min(90, remaining(deadline)))
        except RuntimeError as error:
            return "compile", str(error).replace(str(work), ".").splitlines()[0]
        for label, trace in traces:
            try:
                limit = 30 if len(trace.records) < 6*5000 else 3600
                trace.compare(image, label, regs, timeout=min(remaining(deadline), limit))
            except SRAMViolation as error:
                return "assertion", str(error)
            except ReplayTimeout as error:
                return "timeout", str(error)
            except Mismatch as error:
                return "detected", str(error)
        return "survived", ""


def campaign(rev, seed, regs, jobs):
    started = time.monotonic()
    deadline = started + 3600
    with scratch() as root:
        tree, src, lines = sources(rev, root)
        mutants = [e for f, content in lines.items() for e in edits(f, "".join(content))]
        if not mutants or len({e.key for e in mutants}) != len(mutants):
            raise ValueError("empty or duplicate edit set")
        print(f"tree={tree} generated={len(mutants)} jobs={jobs}", flush=True)
        baseline = compile_rtl(root, src, regs)
        traces = []
        for _, case in cases([seed]):
            traces.append((case.name, reference(case)))
        first = ("interleaved", "between_edges", "ports", "mixed", "races", "gated", "core", "filters",
                 "restart", "loader_edges", "cross", "gate_history", "routing", "sticky")
        # Avoid dozens of process launches on single-instruction probes before
        # the short programs that exercise many different instructions.
        traces.sort(key=lambda pair: first.index(pair[0]) if pair[0] in first else
                    len(first)+len(pair[1].records)+6000*pair[0].startswith("rst_"))
        clean = []
        for name, trace in traces:
            try:
                trace.compare(baseline, "baseline "+name, regs, timeout=remaining(deadline))
            except Mismatch as error:
                # A discrepancy already present without the edit is not a kill.
                print("BASELINE FAIL", error, flush=True)
            else:
                clean.append((name, trace))
        failed = len(traces)-len(clean)
        print(f"baseline={len(clean)}/{len(traces)} mismatches={failed} "
              f"elapsed={time.monotonic()-started:.1f}s", flush=True)
        if not clean:
            return 1
        totals = Counter()
        counts = {}
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            pending = {pool.submit(run_edit, e, src, lines, clean, regs, deadline): e for e in mutants}
            try:
                for i, task in enumerate(as_completed(pending, timeout=remaining(deadline)), 1):
                    e = pending[task]
                    result, detail = task.result()
                    if result == "survived":
                        reason = EQUIVALENT.get(tree, {}).get(e.key)
                        if reason:
                            result, detail = "equivalent", reason
                    if result != "detected":
                        print(result.upper(), e.key, repr(e.before), "->", repr(e.after), detail, flush=True)
                    counts.setdefault(e.rule, Counter())[result] += 1
                    totals[result] += 1
                    if i % 100 == 0:
                        print(f"checked={i} elapsed={time.monotonic()-started:.1f}s", flush=True)
            finally:
                for task in pending:
                    task.cancel()
        for rule, c in sorted(counts.items()) + [("total", totals)]:
            print(rule, f"generated={c.total()} compile={c['compile']} "
                  f"detected={c['detected']+c['assertion']} sram_assertions={c['assertion']} "
                  f"equivalent={c['equivalent']} unclassified={c['survived']} timeout={c['timeout']}")
        print(f"elapsed={time.monotonic()-started:.1f}s")
        return int(failed > 0 or not totals["detected"] or totals["survived"] > 0 or totals["timeout"] > 0 or
                   totals.total() != len(mutants))
