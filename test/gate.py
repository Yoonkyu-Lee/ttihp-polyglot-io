#!/usr/bin/env python3
"""Gate checks that do not trust exit codes.

  gate.py sim  --required NAMES.txt RESULTS.xml [RESULTS.xml ...]
  gate.py chip RUN_DIR REPO_DIR [--allow-missing ITEM] [--fanout-exception DRIVER=LOADS]

One PASS / FAIL / MISSING line per item. Exit 1 on any FAIL or any MISSING not allowed.
"""
import argparse
import hashlib
import json
import math
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

PASS, FAIL, MISSING = "PASS", "FAIL", "MISSING"

# 자료: tt-support-tools c32fff6 pins these (.github/workflows/test-harden.yaml, test-precheck.yaml);
# the PDK name is the one in .github/workflows/gds.yaml.
LIBRELANE_VERSION = "3.1.0"
PDK = "ihp-sg13cmos5l"
PDK_VERSION = "e73adb4045731ddec21634146d536380057f6a26"
MAX_TILES = (8, 4)
FANOUT_LIMIT = 8  # 자료: default_max_fanout in the PDK's sg13cmos5l_stdcell liberty files

# 의도: the timing target is written here, not taken from the run, so loosening the configuration
# and the SDC together does not pass.
CLOCK_HZ, MAX_PERIOD_NS = 60_000_000, 16.667
MIN_UNCERTAINTY_NS, DERATE, IO_DELAY = 0.25, 0.05, 0.20
# Liberty files STA must read in each corner, below libs.ref/.
CORNERS = {f"nom_{cells}": sorted([
    f"sg13cmos5l_stdcell/lib/sg13cmos5l_stdcell_{cells}.lib",
    f"sg13cmos5l_io/lib/sg13cmos5l_io_{pads}.lib",
    f"sg13cmos5l_sram/lib/RM_IHPSG13_1P_1024x32_c2_bm_bist_{srams}.lib",
    f"sg13cmos5l_sram/lib/RM_IHPSG13_1P_1024x16_c2_bm_bist_{srams}.lib"]) for cells, pads, srams in (
        ("slow_1p08V_125C", "slow_1p08V_3p0V_125C", "slow_1p08V_125C"),
        ("typ_1p20V_25C", "typ_1p2V_3p3V_25C", "typ_1p20V_25C"),
        # 자료: the PDK has no fast SRAM library at -40 C, only at 1.32 V and -55 C.
        ("fast_1p32V_m40C", "fast_1p32V_3p6V_m40C", "fast_1p32V_m55C"))}
INPUTS = {"ena", "rst_n", *(f"{p}[{i}]" for p in ("ui_in", "uio_in") for i in range(8))}
OUTPUTS = {f"{p}[{i}]" for p in ("uo_out", "uio_out", "uio_oe") for i in range(8)}
# Commands that cannot drop or relax a check, or whose values check_constraints judges.
SDC_COMMANDS = {
    "current_design", "create_clock", "set_propagated_clock", "set_clock_transition", "set_clock_uncertainty",
    "set_timing_derate", "set_input_delay", "set_output_delay", "set_driving_cell", "set_load", "set_max_fanout"}
ALLOWED_SDC_LINES = set()  # whole lines, as write_sdc prints them; say why next to each

# Items whose metrics must all be exactly 0.
ZERO_METRICS = {
    "lint": ["design__lint_error__count", "design__lint_timing_construct__count"],
    "synthesis_checks": ["synthesis__check_error__count"],
    "inferred_latches": ["design__inferred_latch__count"],
    "unmapped_cells": ["design__instance_unmapped__count"],
    "flow_errors": ["flow__errors__count"],
    "route_drc": ["route__drc_errors"],
    "magic_drc": ["magic__drc_error__count"],
    "lvs": [
        "design__lvs_error__count",
        "design__lvs_device_difference__count",
        "design__lvs_net_difference__count",
        "design__lvs_property_fail__count",
        "design__lvs_unmatched_device__count",
        "design__lvs_unmatched_net__count",
        "design__lvs_unmatched_pin__count",
    ],
    "antenna": [
        "route__antenna_violation__count",
        "antenna__violating__nets",
        "antenna__violating__pins",
    ],
    "disconnected_pins": ["design__critical_disconnected_pin__count"],
}
# Same, but for every STA corner and the total, which also covers corners not in STA_CORNERS.
CORNER_ZERO_METRICS = {
    "setup_violations": ["timing__setup_vio__count"],
    "hold_violations": ["timing__hold_vio__count"],
    "max_slew": ["design__max_slew_violation__count"],
    "max_cap": ["design__max_cap_violation__count"],
    # 자료: LibreLane's filtered count leaves out nets that have no wire (unused ports).
    "unannotated_nets": ["timing__unannotated_net_filtered__count"],
}
CORNER_SLACK_METRICS = {
    "setup_slack": (["timing__setup__ws"], "no constrained path"),
    "hold_slack": (["timing__hold__ws"], "no constrained path"),
    "reg_to_reg": (
        ["timing__setup_r2r__ws", "timing__hold_r2r__ws"],
        "no constrained register-to-register path",
    ),
}
CHIP_ITEMS = [
    "metrics_file", "config_file", "gds", "netlist",
    *ZERO_METRICS, "power_grid", "corners", *CORNER_ZERO_METRICS, "max_fanout", *CORNER_SLACK_METRICS,
    "recovery_removal", "clock", "constraints", "timing_exceptions", "unconstrained_paths", "tiles", "commit", "clean_tree",
    "pdk_version", "librelane_version",
]


class Report:
    def __init__(self, allowed=()):
        self.allowed = set(allowed)
        self.counts = Counter()

    def add(self, item, status, detail):
        note = ""
        if status == MISSING and item in self.allowed:
            self.counts["allowed"] += 1
            note = " (allowed by --allow-missing)"
        else:
            self.counts[status] += 1
        print(f"{status:<7} {item}: {detail}{note}")

    def finish(self):
        c = self.counts
        ok = c[PASS] > 0 and not c[FAIL] and not c[MISSING]
        print(f"RESULT  {PASS if ok else FAIL}: pass={c[PASS]} fail={c[FAIL]} "
              f"missing={c[MISSING]} allowed_missing={c['allowed']}")
        return 0 if ok else 1


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def judge_zero(value):
    return PASS if is_number(value) and value == 0 else FAIL


def judge_slack(value):
    # OpenSTA reports "no path" as inf or 1e30.
    return PASS if is_number(value) and 0 <= value < 1e29 else FAIL


def judge_metrics(metrics, keys, judge):
    """keys: [(label, metric name)]. FAIL outranks MISSING."""
    statuses, shown = set(), []
    for label, key in keys:
        if metrics.get(key) is None:
            statuses.add(MISSING)
            shown.append(f"{label}=<missing>")
        else:
            statuses.add(judge(metrics[key]))
            shown.append(f"{label}={metrics[key]}")
    status = FAIL if FAIL in statuses else MISSING if MISSING in statuses else PASS
    return status, " ".join(shown)


def load_json(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, MISSING, f"{path.name} not found"
    except (OSError, ValueError) as error:
        return {}, FAIL, f"{path.name} unreadable: {error}"
    if not isinstance(data, dict) or not data:
        return {}, FAIL, f"{path.name} is empty or not an object"
    return data, PASS, f"{path.name} {len(data)} keys"


def read_text(path):
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def check_artifact(path, looks_valid):
    if not path.is_file():
        return MISSING, f"{path.name} not found"
    data = path.read_bytes()
    if not data:
        return FAIL, f"{path.name} is empty"
    if not looks_valid(data):
        return FAIL, f"{path.name} {len(data)} bytes, unexpected content"
    return PASS, f"{path.name} {len(data)} bytes"


def check_corners(run, config):
    """STA ran in exactly the target corners and read the right libraries in each."""
    corners = config.get("STA_CORNERS")
    if not corners:
        return MISSING, "STA_CORNERS not in resolved.json"
    if sorted(corners) != sorted(CORNERS):
        return FAIL, f"expected {' '.join(CORNERS)}, STA_CORNERS is {' '.join(corners)}"
    step, _, status, detail = find_step(run, "OpenROAD.STAPostPNR")
    if step is None:
        return status, detail
    for corner, expected in CORNERS.items():
        log = read_text(step / corner / "sta.log")
        if log is None:
            return MISSING, f"no sta.log for {corner}"
        read = sorted(line.removeprefix(f"-corner {corner} ").rpartition(f"/{PDK}/libs.ref/")[2]
                      for line in re.findall(r"^\+ read_liberty (.*?)\s*$", log, re.M))
        if read != expected:
            return FAIL, (f"{corner}: not read: {' '.join(sorted(set(expected) - set(read))) or 'none'}; "
                          f"unexpected: {' '.join(sorted((Counter(read) - Counter(expected)).elements())) or 'none'}")
    return PASS, f"{' '.join(CORNERS)}, {len(CORNERS)} x {len(expected)} libraries read"


def find_step(run, step_id):
    """The one step directory with this ID, and its output state. Reruns make it ambiguous."""
    slug = step_id.lower().replace(".", "-")
    found = [d for d in sorted(run.glob("[0-9]*-*")) if d.is_dir() and (
        re.fullmatch(rf"\d+-{slug}(-\d+)?", d.name)
        or (load_json(d / "config.json")[0].get("meta") or {}).get("step") == step_id)]
    if len(found) != 1:
        names = " ".join(d.name for d in found)
        return None, {}, FAIL if found else MISSING, f"{len(found)} {step_id} steps found {names}".rstrip()
    step = found[0]
    if (load_json(step / "config.json")[0].get("meta") or {}).get("step") != step_id:
        return None, {}, FAIL, f"{step.name}: config.json does not say {step_id}"
    state, *_ = load_json(step / "state_out.json")
    if not isinstance(state.get("metrics"), dict):
        return None, {}, FAIL, f"{step.name} did not finish"
    return step, state, PASS, step.name


def same_view(run, state, view):
    """The view this step left behind is the one in final/, and not empty."""
    recorded = Path(str(state.get(view)).replace("\\", "/"))
    try:
        data = (run / recorded.parent.name / recorded.name).read_bytes()
        return bool(data) and data == (run / "final" / view / recorded.name).read_bytes()
    except OSError:
        return False


def views_not_checked(run, step, views, name):
    """Views whose file in final/ is empty or not the one the step recorded (record_inputs in the plugin)."""
    seen = load_json(step / "inputs_sha256.json")[0]
    problems = []
    for view in views:
        try:
            data = (run / "final" / view / f"{name}.{view}").read_bytes()
        except OSError:
            data = b""
        if not data or seen.get(view) != hashlib.sha256(data).hexdigest():
            problems.append(f"{step.name} did not check final/{view}")
    return problems


def report_value(text, label):
    """The number in "label : 3.33e-04 V", or None."""
    found = re.search(rf"^{label}\s*:\s*(\S+) V\s*$", text, re.M)
    try:
        value = float(found[1]) if found else math.nan
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def check_power_grid(run, config, metrics, name):
    """Supply nets fully connected in the IR drop step, and both power steps belong to the final layout."""
    # 자료: design__power_grid_violation__count comes from GeneratePDN; later steps inherit it unchanged.
    # 측정: check_power_grid run by hand on the databases gives the same 11997 after GeneratePDN and
    # 0 after the next step, which powers the SRAMs. So it is shown but not judged.
    note = f"(GeneratePDN, not judged: {metrics.get('design__power_grid_violation__count', '<missing>')})"
    nets = [n for many, one in (("VDD_NETS", "VDD_PIN"), ("GND_NETS", "GND_PIN"))
            for n in config.get(many) or [config.get(one)]]
    if None in nets:
        return MISSING, f"supply nets not in resolved.json {note}"
    step, _, status, detail = find_step(run, "Project.IRDropReport")
    if step is None:
        return status, f"{detail} {note}"
    layout, _, status, detail = find_step(run, "Project.CheckPowerLayout")
    if layout is None:
        return status, f"{detail} {note}"

    problems = []
    if not read_text(step / "project-irdropreport.log"):
        problems.append("no log")
    for path in sorted(p for d in (step, layout) for e in ("*.log", "*.rpt") for p in d.glob(e)):
        problems += [f"{path.name}: {e}" for e in sorted(set(
            re.findall(r"\bERROR\b.*|\bPSM-00(?:38|39|43|69)\b", read_text(path) or "")))]
    parts = re.split(r"^\+ analyze_power_grid -net (\S+).*$", read_text(step / "irdrop.rpt") or "", flags=re.M)
    reports = dict(zip(parts[1::2], parts[2::2]))
    if sorted(parts[1::2]) != sorted(nets):
        problems.append(f"irdrop.rpt covers {parts[1::2]}")
    problems += [f"irdrop.rpt does not call {n} connected" for n in nets if not (
        f"All shapes on net {n} are connected." in reports.get(n, "")
        and re.search(rf"^Net\s*: {re.escape(n)}$", reports[n], re.M)
        and report_value(reports[n], "Worstcase IR drop") is not None)]
    # 자료: LibreLane takes these metrics from the first net in the report, which prints three digits.
    for key, label in (("ir__drop__worst", "Worstcase IR drop"), ("ir__drop__avg", "Average IR drop"),
                       ("ir__voltage__worst", "Worstcase voltage")):
        value = report_value(reports.get(nets[0], ""), label)
        if value is None or not is_number(metrics.get(key)) or not math.isclose(value, metrics[key], rel_tol=5e-3):
            problems.append(f"{key} is {metrics.get(key)}, irdrop.rpt says {value}")
    problems += views_not_checked(run, step, ["odb"], name)
    problems += views_not_checked(run, layout, ["odb", "def", "gds", "lef"], name)
    if problems:
        return FAIL, f"{step.name}: {'; '.join(problems)} {note}"
    return PASS, f"{' '.join(nets)} connected in {step.name}, layout checked in {layout.name} {note}"


def parse_netlist(text):
    """{instance: cell}, {instance/pin: net}, {net: [instance, once per pin]}"""
    cells, pins, on_net = {}, {}, {}
    for cell, inst, body in re.findall(r"^\s*(\w+)\s+\\?(\S+)\s*\(\s*(\..*?)\)\s*;", text, re.S | re.M):
        cells[inst] = cell
        for pin, nets in re.findall(r"\.(\w+)\s*\(([^()]*)\)", body):
            pins[f"{inst}/{pin}"] = nets.strip()
            for net in re.split(r"[\s,{}]+", nets):
                on_net.setdefault(net, []).append(inst)
    return cells, pins, on_net


def check_fanout(run, config, metrics, corners, allowed):
    """Every driver STA reports has no more loads than the limit STA used, antenna diodes left out."""
    metric = "design__max_fanout_violation__count"
    counts = [metrics.get(f"{metric}__corner:{c}") for c in corners]
    if not all(map(is_number, [metrics.get(metric), *counts])):
        return MISSING, f"{metric} missing"
    diode = (config.get("DIODE_CELL") or "").split("/")[0]
    if not diode:
        return MISSING, "DIODE_CELL not in resolved.json"
    step, state, status, detail = find_step(run, "OpenROAD.STAPostPNR")
    if step is None:
        return status, detail
    if not same_view(run, state, "nl"):
        return FAIL, f"{step.name} saw another or an empty netlist than final/nl"
    reported = set()
    for corner, count in zip(corners, counts):
        section = re.search(r"^max fanout$(.*?)(?:^=|\Z)", read_text(step / corner / "checks.rpt") or "", re.S | re.M)
        rows = re.findall(r"^(\S+)\s+(\d+)\s+(\d+)\s.*\(VIOLATED\)", section[1] if section else "", re.M)
        if len(rows) != count:
            return FAIL, f"{corner}: {count} violations counted, {len(rows)} listed"
        reported.update(rows)
    if metrics[metric] not in counts:
        return FAIL, f"{metrics[metric]} violations in total, {counts} per corner"

    cells, pins, on_net = parse_netlist(read_text(run / "final/nl" / Path(state["nl"].replace("\\", "/")).name))
    problems, shown = [], []
    for driver, limit, fanout in sorted(reported):
        sinks = on_net.get(pins.get(driver), [])
        loads = sum(cells[i] != diode for i in sinks) - 1
        if int(limit) > FANOUT_LIMIT:
            problems.append(f"{driver}: STA used limit {limit}, more than {FANOUT_LIMIT}")
        elif len(sinks) - 1 != int(fanout):
            problems.append(f"{driver}: STA counts {fanout} loads, the netlist {len(sinks) - 1}")
        elif loads > int(limit):
            (shown if allowed.get(driver) == loads else problems).append(f"{driver}={loads} (limit {limit})")
    problems += [f"--fanout-exception {d}={n} matches no driver over the limit" for d, n in allowed.items()
                 if not any(s.startswith(f"{d}={n} ") for s in shown)]
    if problems:
        return FAIL, "; ".join(problems)
    return PASS, (f"{len(reported)} drivers reported by STA, without {diode} within the limit except "
                  f"allowed by --fanout-exception: {' '.join(shown) or 'none'}")


def check_recovery_removal(run):
    """STA checked recovery and removal at every asynchronous reset in the netlist, and all are met."""
    step, state, status, detail = find_step(run, "OpenROAD.STAPostPNR")
    if step is None:
        return status, detail
    if not same_view(run, state, "nl"):
        return FAIL, f"{step.name} saw another or an empty netlist than final/nl"
    _, pins, _ = parse_netlist(read_text(run / "final/nl" / Path(state["nl"].replace("\\", "/")).name))
    # 자료: every flip-flop of this library has RESET_B; unused ones hang on a tiehi cell (pin L_HI).
    tied = {net for pin, net in pins.items() if pin.endswith("/L_HI")} | {"1'b1"}
    resets = {pin.rpartition("/")[0] for pin, net in pins.items()
              if pin.rpartition("/")[2] in ("RESET_B", "SET_B") and net not in tied}
    problems, worst = [], []
    for corner in CORNERS:
        for kind, name in (("recovery", "max.rpt"), ("removal", "min.rpt")):
            text = read_text(step / corner / name)
            if text is None:
                return MISSING, f"no {name} for {corner}"
            slacks = {}
            for path in re.split(r"^Startpoint: ", text, flags=re.M)[1:]:
                end = re.search(rf"^Endpoint: (\S+)\s+\({kind} check against", path, re.M)
                slack = re.search(r"^\s*(-?[\d.]+)\s+slack \((\w+)\)", path, re.M)
                if end:
                    # A small violation is printed as "-0.00 slack (VIOLATED)".
                    value = float(slack[1]) if slack else -math.inf
                    slacks.setdefault(end[1], []).append(value if slack and slack[2] == "MET" else min(value, -1e-9))
            where = f"{corner} {kind}"
            if set(slacks) != resets:
                problems.append(f"{where} checked at {len(slacks)} of {len(resets)} resets"
                                f", differs at {' '.join(sorted(set(slacks) ^ resets)[:4])}")
            problems += [f"{where} {i}={min(s)}" for i, s in sorted(slacks.items()) if min(s) < 0]
            if slacks:
                worst.append(f"{where}={min(map(min, slacks.values()))}")
    if problems:
        return FAIL, "; ".join(problems)
    return PASS, f"{len(resets)} asynchronous resets {' '.join(worst)}".rstrip()


def read_sdcs(run, name):
    """{where: SDC commands, one per line}: the final view and what STA wrote back in each corner."""
    step = find_step(run, "OpenROAD.STAPostPNR")[0]
    paths = {"final": run / "final" / "sdc" / f"{name}.sdc"}
    paths |= {c: step / c / "resolved.sdc" if step else None for c in CORNERS}
    sdcs = {}
    for where, path in paths.items():
        text = read_text(path) if path else None
        lines = [" ".join(line.split()) for line in re.sub(r"\\\r?\n", " ", text or "").splitlines()]
        sdcs[where] = None if text is None else [line for line in lines if line and not line.startswith("#")]
    return sdcs


def judge_sdcs(sdcs, find_problems, good):
    """find_problems: commands -> list of texts"""
    missing = [where for where, lines in sdcs.items() if lines is None]
    if missing:
        return MISSING, f"no SDC for {' '.join(missing)}"
    problems = [f"{where}: {p}" for where, lines in sdcs.items() for p in find_problems(lines)]
    if problems:
        return FAIL, "; ".join(problems[:6]) + (f" ({len(problems)} problems)" if len(problems) > 6 else "")
    return PASS, good


def number(text):
    try:
        return float(text)
    except ValueError:
        return math.nan


def clock_period(lines):
    """Period of the one clock, on port clk, or None."""
    clocks = [line for line in lines if line.startswith("create_clock")]
    found = re.fullmatch(r"create_clock -name clk -period (\S+) \[get_ports \{?clk\}?\]", clocks[0]) if clocks else None
    return number(found[1]) if found and len(clocks) == 1 else None


def check_clock(sdcs, config, info):
    asked = re.findall(r"^\s+clock_hz\s*:\s*[\"']?(\d+)", info or "", re.M)
    configured = config.get("CLOCK_PERIOD")
    if not asked or not is_number(configured):
        return MISSING, "clock_hz not in info.yaml or CLOCK_PERIOD not in resolved.json"
    if asked != [str(CLOCK_HZ)]:
        return FAIL, f"info.yaml clock_hz is {' '.join(asked)}, expected {CLOCK_HZ}"

    def problems(lines):
        period = clock_period(lines)
        if period is None:
            return ["not exactly one clock, named clk, on port clk"]
        found = []
        if not 0 < period <= MAX_PERIOD_NS:
            found.append(f"period {period} is not within {MAX_PERIOD_NS} ns")
        if not math.isclose(period, configured, rel_tol=1e-4):
            found.append(f"period {period}, CLOCK_PERIOD is {configured}")
        return found
    return judge_sdcs(sdcs, problems, f"clk period={configured} limit={MAX_PERIOD_NS}")


def check_constraints(sdcs):
    """Uncertainty, derates and I/O delays are no looser than the target."""
    def problems(lines):
        period, found, seen = clock_period(lines) or math.nan, [], set()
        if "set_propagated_clock [get_clocks {clk}]" not in lines:
            found.append("clock not propagated")
        for line in lines:
            if line.startswith("set_clock_uncertainty"):
                form = re.fullmatch(r"set_clock_uncertainty (?:-(setup|hold) )?(\S+) clk", line)
                ok = form and number(form[2]) >= MIN_UNCERTAINTY_NS
                seen |= {f"uncertainty {k}" for k in ([form[1]] if form and form[1] else ["setup", "hold"])}
            elif line.startswith("set_timing_derate"):
                form = re.fullmatch(r"set_timing_derate -(early|late) (\S+)", line)
                ok = form and (number(form[2]) <= 1 - DERATE if form[1] == "early" else number(form[2]) >= 1 + DERATE)
                seen.add(f"derate {form[1]}" if form else "")
            elif line.startswith(("set_input_delay", "set_output_delay")):
                # One value serves setup and hold: smaller loosens setup, larger loosens hold.
                form = re.fullmatch(r"set_(input|output)_delay (\S+) -clock \[get_clocks \{clk\}\] -add_delay "
                                    r"\[get_ports \{(\S+)\}\]", line)
                ok = form and math.isclose(number(form[2]), IO_DELAY * period, abs_tol=1e-4)
                seen.add(f"{form[1]} delay {form[3]}" if form else "")
            else:
                continue
            if not ok:
                found.append(f"looser than the target or not understood: {line}")
        expected = {"uncertainty setup", "uncertainty hold", "derate early", "derate late",
                    *(f"input delay {p}" for p in INPUTS), *(f"output delay {p}" for p in OUTPUTS)}
        return found + [f"no {e}" for e in sorted(expected - seen)]
    return judge_sdcs(sdcs, problems, f"uncertainty >= {MIN_UNCERTAINTY_NS}, derate >= {DERATE:.0%}, "
                                      f"delay {IO_DELAY:.0%} on {len(INPUTS)} inputs and {len(OUTPUTS)} outputs")


def check_exceptions(run, config, sdcs):
    """No SDC command outside the known ones, and nothing that STA reads without writing it back."""
    status, detail = judge_sdcs(sdcs, lambda lines: [
        line for line in lines if line not in ALLOWED_SDC_LINES and (line.split()[0] not in SDC_COMMANDS or ";" in line)],
        f"none, {len(ALLOWED_SDC_LINES)} allowed")
    if status != PASS:
        return status, detail
    if config.get("STA_EXTRA_CORNER_TCL_FILE"):
        return FAIL, "STA_EXTRA_CORNER_TCL_FILE runs after STA wrote its SDC back"
    step = find_step(run, "OpenROAD.STAPostPNR")[0]
    for corner in CORNERS:
        # write_sdc does not show variables such as sta_recovery_removal_checks_enabled.
        read = re.findall(r"^\+ read_sdc (.*?)\s*$", read_text(step / corner / "sta.log") or "", re.M)
        if len(read) != 1 or not read[0].endswith("/librelane/scripts/base.sdc"):
            return FAIL, f"{corner}: STA read {' '.join(read) or 'no SDC'}, expected LibreLane's base.sdc"
    return PASS, detail


def check_unconstrained(run, corners):
    """Any text OpenSTA prints after the check_setup banner is a complaint."""
    steps = sorted(run.glob("*-openroad-stapostpnr*"), key=lambda p: int(p.name.split("-")[0]))
    if not steps:
        return MISSING, "no post-PnR STA reports"
    complaints = []
    for corner in corners:
        text = read_text(steps[-1] / corner / "checks.rpt")
        banner = re.search(r"^check_setup .*-unconstrained_endpoints.*\n=+[ \t]*(?:\n|$)", text or "", re.M)
        if not banner:
            return MISSING, f"no check_setup section for {corner}"
        lines = [line.strip() for line in text[banner.end():].splitlines() if line.strip()]
        if lines:
            complaints.append(f"{corner}: {'; '.join(lines[:4])} ({len(lines)} lines)")
    if complaints:
        return FAIL, " | ".join(complaints)
    return PASS, f"check_setup clean in {len(corners)} corners"


def check_tiles(info):
    if info is None:
        return MISSING, "info.yaml not found"
    values = re.findall(r"^\s+tiles\s*:\s*([^#\n]*)", info, re.M)
    if not values:
        return MISSING, "tiles not in info.yaml"
    size = re.fullmatch(r"([\"']?)(\d+)x(\d+)\1", values[0].strip())
    if len(values) > 1 or not size:
        return FAIL, f"cannot read tiles: {values}"
    width, height = int(size[2]), int(size[3])
    ok = 1 <= width <= MAX_TILES[0] and 1 <= height <= MAX_TILES[1]
    return PASS if ok else FAIL, f"{width}x{height} limit={MAX_TILES[0]}x{MAX_TILES[1]}"


def git(repo, *args):
    try:
        done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                              encoding="utf-8", errors="replace")
    except OSError:
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def check_commit(repo, built):
    if not built:
        return MISSING, "commit not in commit_id.json"
    # An empty prefix means repo is the top of its own work tree.
    if git(repo, "rev-parse", "--show-prefix") != "":
        return MISSING, "REPO_DIR is not the top of a git work tree"
    head = git(repo, "rev-parse", "HEAD")
    if not head:
        return MISSING, "repository has no HEAD"
    return PASS if built == head else FAIL, f"built={built} HEAD={head}"


def check_clean(repo):
    changes = git(repo, "status", "--porcelain", "--untracked-files=all")
    if changes is None:
        return MISSING, "git status failed"
    lines = changes.splitlines()
    return (FAIL if lines else PASS), f"{len(lines)} changed files {' '.join(lines[:5])}".rstrip()


def check_same(expected, found):
    """found: {where: value}. Every recorded value must equal the expected one."""
    shown = f"expected={expected} " + " ".join(f"{k}={v}" for k, v in found.items())
    if any(v is not None and v != expected for v in found.values()):
        return FAIL, shown
    return (MISSING if None in found.values() else PASS), shown


def run_chip(args):
    run, repo = args.run_dir, args.repo_dir
    final = run / "final"
    report = Report(args.allow_missing)

    metrics, *result = load_json(final / "metrics.json")
    report.add("metrics_file", *result)
    config, *result = load_json(run / "resolved.json")
    report.add("config_file", *result)

    info = read_text(repo / "info.yaml")
    top = re.search(r"^\s+top_module\s*:\s*[\"']?(\w+)", info or "", re.M)
    if top:
        name = top[1]
        module = re.compile(rb"^\s*module\s+" + name.encode() + rb"\b", re.M)
        report.add("gds", *check_artifact(
            final / "gds" / f"{name}.gds", lambda d: d.startswith(b"\x00\x06\x00\x02")))
        report.add("netlist", *check_artifact(final / "nl" / f"{name}.nl.v", module.search))
    else:
        name = ""
        for item in ("gds", "netlist"):
            report.add(item, MISSING, "top_module not in info.yaml")

    for item, names in ZERO_METRICS.items():
        report.add(item, *judge_metrics(metrics, [(n, n) for n in names], judge_zero))

    report.add("power_grid", *check_power_grid(run, config, metrics, name))

    corners = list(CORNERS)
    report.add("corners", *check_corners(run, config))

    def per_corner(names):
        return [pair for n in names for pair in
                [(f"{n}[total]", n), *((f"{n}[{c}]", f"{n}__corner:{c}") for c in corners)]]

    for item, names in CORNER_ZERO_METRICS.items():
        status, detail = judge_metrics(metrics, per_corner(names), judge_zero)
        if item == "unannotated_nets":
            detail += f" (before filter: {metrics.get('timing__unannotated_net__count', '<missing>')})"
        report.add(item, status, detail)
    report.add("max_fanout", *check_fanout(run, config, metrics, corners, dict(args.fanout_exception)))
    for item, (names, no_path) in CORNER_SLACK_METRICS.items():
        keys = per_corner(names)
        status, detail = judge_metrics(metrics, keys, judge_slack)
        if any(is_number(metrics.get(k)) and metrics[k] >= 1e29 for _, k in keys):
            detail = f"{no_path}: {detail}"
        report.add(item, status, detail)

    report.add("recovery_removal", *check_recovery_removal(run))
    sdcs = read_sdcs(run, name)
    report.add("clock", *check_clock(sdcs, config, info))
    report.add("constraints", *check_constraints(sdcs))
    report.add("timing_exceptions", *check_exceptions(run, config, sdcs))
    report.add("unconstrained_paths", *check_unconstrained(run, corners))
    report.add("tiles", *check_tiles(info))
    report.add("commit", *check_commit(repo, load_json(final / "commit_id.json")[0].get("commit")))
    report.add("clean_tree", *check_clean(repo))

    pdk = load_json(run / "pdk.json")[0]
    meta = config.get("meta") or {}
    status, detail = check_same(PDK, {"pdk.json": pdk.get("PDK"), "resolved.json": config.get("PDK")})
    status2, detail2 = check_same(PDK_VERSION, {"pdk.json": pdk.get("PDK_VERSION")})
    worst = next(s for s in (FAIL, MISSING, PASS) if s in (status, status2))
    report.add("pdk_version", worst, f"{detail}; {detail2}")
    report.add("librelane_version", *check_same(LIBRELANE_VERSION, {
        "pdk.json": pdk.get("FLOW_VERSION"), "resolved.json": meta.get("librelane_version")}))

    print("NOTE    not covered here: KLayout DRC, Tiny Tapeout precheck, gate-level simulation")
    return report.finish()


def run_sim(args):
    report = Report()
    executed, skipped, failed, problems, missing_files = [], [], [], [], []
    for path in args.results:
        try:
            root = ET.parse(path).getroot()
        except FileNotFoundError:
            missing_files.append(str(path))
            continue
        except (OSError, ET.ParseError, ValueError, LookupError) as error:
            problems.append(f"{path}: {error}")
            continue
        if root.tag not in ("testsuites", "testsuite"):
            problems.append(f"{path}: root element is <{root.tag}>")
            continue
        for suite in root.iter("testsuite"):
            declared, actual = suite.get("tests"), len(suite.findall("testcase"))
            if declared is not None and declared != str(actual):
                problems.append(f"{path}: declares {declared} tests, contains {actual}")
            for kind in ("failures", "errors"):
                if suite.get(kind, "0") != "0":
                    failed.append(f"{suite.get('name')}:{kind}={suite.get(kind)}")
        cases = list(root.iter("testcase"))
        for case in cases:
            name = case.get("name")
            if not name:
                problems.append(f"{path}: testcase without a name")
                continue
            (skipped if case.find("skipped") is not None else executed).append(name)
            if case.find("failure") is not None or case.find("error") is not None:
                failed.append(name)
        inside = sum(len(case.findall(tag)) for case in cases for tag in ("failure", "error"))
        total = sum(1 for tag in ("failure", "error") for _ in root.iter(tag))
        if total > inside:
            failed.append(f"{path}: {total - inside} suite-level errors")

    required, required_result = [], (PASS, "")
    try:
        lines = args.required.read_text(encoding="utf-8-sig").splitlines()
        required = [s for s in map(str.strip, lines) if s and not s.startswith("#")]
        repeated = [n for n, k in Counter(required).items() if k > 1]
        status = PASS if required and not repeated else FAIL
        required_result = status, f"{len(required)} required" + (
            f", listed twice: {' '.join(repeated)}" if repeated else "")
    except FileNotFoundError:
        required_result = MISSING, f"{args.required} not found"
    except (OSError, ValueError) as error:
        required_result = FAIL, f"{args.required} unreadable: {error}"

    def none_of(item, found):
        report.add(item, FAIL if found else PASS, f"{len(found)} {' '.join(found)}".rstrip())

    report.add("results_file", MISSING if missing_files else PASS,
               f"not found: {' '.join(missing_files)}" if missing_files else f"{len(args.results)} files")
    report.add("results_xml", FAIL if problems else PASS, "; ".join(problems) or "well formed")
    report.add("tests_executed", PASS if executed else FAIL, len(executed))
    none_of("failed", failed)
    none_of("skipped", skipped)
    none_of("duplicate_names", [n for n, k in Counter(executed + skipped).items() if k > 1])
    report.add("required_list", *required_result)
    if required:
        none_of("required_not_executed", sorted(set(required) - set(executed)))
    else:
        report.add("required_not_executed", MISSING, "nothing to compare")
    return report.finish()


def fanout_exception(text):
    driver, _, loads = text.rpartition("=")
    if not driver:
        raise ValueError(text)
    return driver, int(loads)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    sim = commands.add_parser("sim", help="check cocotb results")
    sim.add_argument("results", nargs="+", type=Path)
    sim.add_argument("--required", required=True, type=Path,
                     help="required test names, one per line, # for comments")
    sim.set_defaults(run=run_sim)
    chip = commands.add_parser("chip", help="check a LibreLane run")
    chip.add_argument("run_dir", type=Path)
    chip.add_argument("repo_dir", type=Path)
    chip.add_argument("--allow-missing", action="append", default=[], choices=CHIP_ITEMS, metavar="ITEM",
                      help="accept MISSING (never FAIL) for this item: " + " ".join(CHIP_ITEMS))
    chip.add_argument("--fanout-exception", action="append", default=[], type=fanout_exception, metavar="DRIVER=LOADS",
                      help="accept this driver over the fanout limit with exactly this many loads (diodes not counted)")
    chip.set_defaults(run=run_chip)
    args = parser.parse_args(argv)
    return args.run(args)


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="backslashreplace")
    sys.exit(main())
