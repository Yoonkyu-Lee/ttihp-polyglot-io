#!/usr/bin/env python3
"""Gate checks that do not trust exit codes.

  gate.py sim  --required NAMES.txt RESULTS.xml [RESULTS.xml ...]
  gate.py chip RUN_DIR REPO_DIR [--allow-missing ITEM]

One PASS / FAIL / MISSING line per item. Exit 1 on any FAIL or any MISSING not allowed.
"""
import argparse
import json
import math
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from fnmatch import fnmatchcase
from pathlib import Path

PASS, FAIL, MISSING = "PASS", "FAIL", "MISSING"

# 자료: tt-support-tools c32fff6 pins these (.github/workflows/test-harden.yaml, test-precheck.yaml);
# the PDK name is the one in .github/workflows/gds.yaml.
LIBRELANE_VERSION = "3.1.0"
PDK = "ihp-sg13cmos5l"
PDK_VERSION = "e73adb4045731ddec21634146d536380057f6a26"
MAX_TILES = (8, 4)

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
    "power_grid": ["design__power_grid_violation__count"],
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
    *ZERO_METRICS, "corners", *CORNER_ZERO_METRICS, *CORNER_SLACK_METRICS,
    "clock", "unconstrained_paths", "tiles", "commit", "clean_tree",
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
    if not keys:
        return MISSING, "no STA corners known"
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


def check_corners(config):
    corners, libs = config.get("STA_CORNERS"), config.get("CELL_LIBS")
    if not corners or not libs:
        return [], MISSING, "STA_CORNERS or CELL_LIBS not in resolved.json"
    unused = [p for p in libs if not any(fnmatchcase(c, p) for c in corners)]
    if unused:
        return corners, FAIL, f"cell library corners never analysed: {' '.join(unused)}"
    return corners, PASS, " ".join(corners)


def check_clock(sdc, config):
    if sdc is None:
        return MISSING, "final SDC not found"
    port, period = config.get("CLOCK_PORT"), config.get("CLOCK_PERIOD")
    if not port or not is_number(period):
        return MISSING, "CLOCK_PORT or CLOCK_PERIOD not in resolved.json"
    clocks = re.findall(r"^\s*create_clock\b.*$", sdc, re.M)
    for line in clocks:
        found = re.search(r"-period\s+([\d.]+)", line)
        if found and re.search(r"get_ports\s+\{?" + re.escape(port) + r"\}?\s*\]", line):
            actual = float(found[1])
            ok = actual > 0 and math.isclose(actual, period, rel_tol=1e-4)
            return PASS if ok else FAIL, f"{port} period={actual} configured={period}"
    return FAIL, f"no create_clock on port {port} ({len(clocks)} clocks defined)"


def check_unconstrained(run, corners):
    """Any text OpenSTA prints after the check_setup banner is a complaint."""
    steps = sorted(run.glob("*-openroad-stapostpnr*"), key=lambda p: int(p.name.split("-")[0]))
    if not steps or not corners:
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

    corners, *result = check_corners(config)
    report.add("corners", *result)

    def per_corner(names):
        if not corners:
            return []
        return [pair for n in names for pair in
                [(f"{n}[total]", n), *((f"{n}[{c}]", f"{n}__corner:{c}") for c in corners)]]

    for item, names in CORNER_ZERO_METRICS.items():
        status, detail = judge_metrics(metrics, per_corner(names), judge_zero)
        if item == "unannotated_nets":
            detail += f" (before filter: {metrics.get('timing__unannotated_net__count', '<missing>')})"
        report.add(item, status, detail)
    for item, (names, no_path) in CORNER_SLACK_METRICS.items():
        keys = per_corner(names)
        status, detail = judge_metrics(metrics, keys, judge_slack)
        if any(is_number(metrics.get(k)) and metrics[k] >= 1e29 for _, k in keys):
            detail = f"{no_path}: {detail}"
        report.add(item, status, detail)

    sdc = read_text(final / "sdc" / f"{name}.sdc")
    report.add("clock", *check_clock(sdc, config))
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

    exceptions = Counter(re.findall(
        r"^\s*(set_false_path|set_multicycle_path|set_clock_groups|set_disable_timing"
        r"|set_max_delay|set_min_delay)\b", sdc or "", re.M))
    print(f"NOTE    timing exceptions in SDC, not judged: {dict(exceptions) or 'none'}")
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
    chip.set_defaults(run=run_chip)
    args = parser.parse_args(argv)
    return args.run(args)


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="backslashreplace")
    sys.exit(main())
