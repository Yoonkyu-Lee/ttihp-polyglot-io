"""Break one thing at a time in a small fake run and require gate.py to notice.

  python test/gate_test.py
"""
import contextlib
import hashlib
import io
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import gate

TOP = "tt_um_example"
CORNERS = ["nom_fast_1p32V_m40C", "nom_slow_1p08V_125C", "nom_typ_1p20V_25C"]
SLOW = "__corner:" + CORNERS[1]
BANNER = "=" * 75
CHECKS = f"""
{BANNER}
check_setup -verbose -unconstrained_endpoints -multiple_clock -no_clock -no_input_delay -loops -generated_clocks
{BANNER}
"""
IRDROP, LAYOUT = "58-project-irdropreport", "66-project-checkpowerlayout"
STA = "56-openroad-stapostpnr"
FANOUT = "design__max_fanout_violation__count"
IR_METRICS = {"ir__drop__worst": 0.000333, "ir__drop__avg": 3.15e-05, "ir__voltage__worst": 1.2}
RPT = "".join(f"""+ analyze_power_grid -net {n} -voltage_file /x/{n}.csv
[INFO PSM-0040] All shapes on net {n} are connected.
########## IR report #################
Net              : {n}
Worstcase voltage: 1.20e+00 V
Average IR drop  : 3.15e-05 V
Worstcase IR drop: 3.33e-04 V
""" for n in ("VPWR", "VGND"))
SDC = "create_clock -name clk -period 20.0000 [get_ports {clk}]\n"


# drv has 9 loads and 3 diodes, big has 10 loads
CELLS = "".join(f"""\
 buf {name} (.A(clk),
    .X({name}_net));
{"".join(f" buf {name}_{i} (.A({name}_net), .X(x{i}));{chr(10)}" for i in range(loads))}\
{"".join(f" diode {name}_d{i} (.A({name}_net));{chr(10)}" for i in range(diodes))}""" for name, loads, diodes in (
    ("drv", 9, 3), ("big", 10, 0)))


def good_metrics():
    metrics = {n: 0 for names in gate.ZERO_METRICS.values() for n in names}
    metrics["timing__unannotated_net__count"] = 3
    for suffix in ["", *("__corner:" + c for c in CORNERS)]:
        for names in gate.CORNER_ZERO_METRICS.values():
            metrics.update({n + suffix: 0 for n in names})
        metrics[FANOUT + suffix] = 0
        for names, _ in gate.CORNER_SLACK_METRICS.values():
            metrics.update({n + suffix: 1.5 for n in names})
    return metrics


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
        check=True, capture_output=True, text=True).stdout.strip()


def run_gate(*argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = gate.main([str(a) for a in argv])
    text = out.getvalue()
    lines = re.findall(r"^(PASS|FAIL|MISSING)\s+(\w+): (.*)$", text, re.M)
    return code, {item: status for status, item, _ in lines}, text, [item for _, item, _ in lines]


class TempCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)

    def assert_only(self, result, expected):
        code, statuses, text, _ = result
        self.assertEqual({k: v for k, v in statuses.items() if v != "PASS"}, expected, text)
        self.assertEqual(code, 1 if expected else 0, text)


class ChipTest(TempCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.addClassCleanup(temp.cleanup)
        cls.template = Path(temp.name) / "good"
        repo, run = cls.template / "repo", cls.template / "run"
        repo.mkdir(parents=True)
        (repo / "info.yaml").write_text(
            f'project:\n  tiles: "8x4"  # Valid values: 1x1 or 8x4\n  top_module: "{TOP}"\n')
        git(repo, "init", "-q")
        git(repo, "add", "info.yaml")
        git(repo, "commit", "-qm", "x")
        for folder in ("gds", "nl", "sdc"):
            (run / "final" / folder).mkdir(parents=True)
        (run / "final/gds" / f"{TOP}.gds").write_bytes(b"\x00\x06\x00\x02\x02\x58")
        (run / "final/nl" / f"{TOP}.nl.v").write_text(f"module {TOP} (clk);\n{CELLS}endmodule\n")
        (run / "final/sdc" / f"{TOP}.sdc").write_text(SDC)
        for corner in CORNERS:
            report = run / STA / corner / "checks.rpt"
            report.parent.mkdir(parents=True)
            report.write_text(CHECKS)
        for folder in ("odb", "lef", "def"):
            (run / "final" / folder).mkdir()
            (run / "final" / folder / f"{TOP}.{folder}").write_text(folder)
        (run / "55-views").mkdir()
        for view in ("odb", "gds", "lef", "def", "nl"):
            shutil.copy(next((run / "final" / view).iterdir()), run / "55-views")
        state = {v: f"/elsewhere/runs/wokwi/55-views/{TOP}.{v}" for v in ("odb", "gds", "lef", "def")}
        state["nl"] = f"/elsewhere/runs/wokwi/55-views/{TOP}.nl.v"
        for folder, step in ((IRDROP, "Project.IRDropReport"), (LAYOUT, "Project.CheckPowerLayout"),
                             (STA, "OpenROAD.STAPostPNR")):
            (run / folder).mkdir(exist_ok=True)
            (run / folder / "config.json").write_text(json.dumps({"meta": {"step": step}}))
            (run / folder / "state_out.json").write_text(json.dumps({**state, "metrics": IR_METRICS}))
        for folder, views in ((IRDROP, ["odb"]), (LAYOUT, ["odb", "def", "gds", "lef"])):
            (run / folder / "inputs_sha256.json").write_text(json.dumps(
                {v: hashlib.sha256((run / "final" / v / f"{TOP}.{v}").read_bytes()).hexdigest() for v in views}))
        (run / IRDROP / "irdrop.rpt").write_text(RPT)
        (run / IRDROP / "project-irdropreport.log").write_text(RPT)
        for path, data in {
            "final/metrics.json": good_metrics() | IR_METRICS,
            "final/commit_id.json": {"commit": git(repo, "rev-parse", "HEAD")},
            "pdk.json": {"FLOW_VERSION": gate.LIBRELANE_VERSION, "PDK": gate.PDK,
                         "PDK_VERSION": gate.PDK_VERSION},
            "resolved.json": {
                "VDD_PIN": "VPWR", "GND_PIN": "VGND", "DIODE_CELL": "diode/A",
                "STA_CORNERS": CORNERS, "PDK": gate.PDK, "CLOCK_PORT": "clk", "CLOCK_PERIOD": 20,
                "CELL_LIBS": {"*" + c.removeprefix("nom"): ["x.lib"] for c in CORNERS},
                "meta": {"librelane_version": gate.LIBRELANE_VERSION}},
        }.items():
            (run / path).write_text(json.dumps(data))

    def setUp(self):
        super().setUp()
        shutil.copytree(self.template, self.dir / "w")
        self.run_dir, self.repo = self.dir / "w/run", self.dir / "w/repo"

    def chip(self, *extra):
        return run_gate("chip", self.run_dir, self.repo, *extra)

    def patch(self, name, **changes):
        path = self.run_dir / name
        data = json.loads(path.read_text())
        for key, value in changes.items():
            if value is None:
                del data[key]
            else:
                data[key] = value
        path.write_text(json.dumps(data))

    def test_good_run_passes_and_reports_every_item_once(self):
        result = self.chip()
        self.assert_only(result, {})
        self.assertEqual(sorted(result[3]), sorted(gate.CHIP_ITEMS))

    def test_no_reg_to_reg_path(self):
        self.patch("final/metrics.json", **{
            f"timing__{k}_r2r__ws__corner:{c}": float("inf") for k in ("setup", "hold") for c in CORNERS})
        result = self.chip()
        self.assert_only(result, {"reg_to_reg": "FAIL"})
        self.assertIn("no constrained register-to-register path", result[2])

    def test_metrics_file_missing(self):
        (self.run_dir / "final/metrics.json").unlink()
        items = ["metrics_file", *gate.ZERO_METRICS, *gate.CORNER_ZERO_METRICS, "max_fanout", *gate.CORNER_SLACK_METRICS]
        self.assert_only(self.chip(), {**{i: "MISSING" for i in items}, "power_grid": "FAIL"})

    def test_metrics_file_broken(self):
        (self.run_dir / "final/metrics.json").write_text('{"route__drc_errors": 0,')
        self.assertEqual(self.chip()[1]["metrics_file"], "FAIL")

    def test_config_file_missing(self):
        (self.run_dir / "resolved.json").unlink()
        code, statuses, _, _ = self.chip()
        self.assertEqual(code, 1)
        for item in ("config_file", "corners", "setup_slack", "clock", "unconstrained_paths"):
            self.assertEqual(statuses[item], "MISSING")

    def test_run_dir_missing(self):
        shutil.rmtree(self.run_dir)
        self.assertEqual(self.chip()[0], 1)

    def test_artifacts(self):
        for item, name in (("gds", f"gds/{TOP}.gds"), ("netlist", f"nl/{TOP}.nl.v")):
            path = self.run_dir / "final" / name
            good = path.read_bytes()
            for content, status in ((b"", "FAIL"), (b"garbage", "FAIL"), (None, "MISSING")):
                with self.subTest(item=item, content=content):
                    path.unlink() if content is None else path.write_bytes(content)
                    # without the final view the steps that used it cannot be tied to it
                    tied = {"power_grid": "FAIL"} if item == "gds" else {"max_fanout": "FAIL"}
                    self.assert_only(self.chip(), {item: status, **tied})
            path.write_bytes(good)

    def test_top_module_missing(self):
        self.patch("final/commit_id.json", commit=self.commit_info("project:\n  tiles: '1x1'\n"))
        self.assert_only(self.chip(), {
            "gds": "MISSING", "netlist": "MISSING", "clock": "MISSING", "power_grid": "FAIL"})

    def commit_info(self, text):
        (self.repo / "info.yaml").write_text(text)
        git(self.repo, "commit", "-qam", "y")
        return git(self.repo, "rev-parse", "HEAD")

    def test_dropped_corner(self):
        self.patch("resolved.json", STA_CORNERS=CORNERS[2:])
        self.assert_only(self.chip(), {"corners": "FAIL"})

    def test_no_corners(self):
        self.patch("resolved.json", STA_CORNERS=[])
        code, statuses, _, _ = self.chip()
        self.assertEqual((code, statuses["corners"], statuses["setup_violations"]), (1, "MISSING", "MISSING"))

    def test_clock(self):
        path = self.run_dir / "final/sdc" / f"{TOP}.sdc"
        for text, status in (
            ("", "FAIL"),
            ("# " + SDC, "FAIL"),
            ("create_clock -name clk -period 20.0\n", "FAIL"),
            (SDC.replace("{clk}", "{clk2}"), "FAIL"),
            (SDC.replace("20.0000", "200.0000"), "FAIL"),
            (None, "MISSING"),
        ):
            with self.subTest(text=text):
                path.unlink() if text is None else path.write_text(text)
                self.assert_only(self.chip(), {"clock": status})

    def test_unconstrained_endpoint_in_one_corner(self):
        path = self.run_dir / "56-openroad-stapostpnr" / CORNERS[1] / "checks.rpt"
        path.write_text(CHECKS + "Warning: There is 1 unconstrained endpoint.\n  _1_/D\n")
        self.assert_only(self.chip(), {"unconstrained_paths": "FAIL"})

    def test_check_setup_section_missing(self):
        (self.run_dir / "56-openroad-stapostpnr" / CORNERS[1] / "checks.rpt").write_text("report_checks\n")
        self.assert_only(self.chip(), {"unconstrained_paths": "MISSING"})

    def test_sta_reports_missing(self):
        shutil.rmtree(self.run_dir / "56-openroad-stapostpnr")
        self.assert_only(self.chip(), {"unconstrained_paths": "MISSING", "max_fanout": "MISSING"})

    def fanout(self, status, *drivers, exceptions=(), corners=CORNERS, text="", limit=8):
        """drivers: (name, fanout) rows STA lists; the counts follow them"""
        rows = "".join(f"{n}/X {limit:20} {k:6} {str(limit - k) if k != limit + 1 else '':>6} (VIOLATED)\n" for n, k in drivers)
        for corner in corners:
            (self.run_dir / STA / corner / "checks.rpt").write_text(
                f"max fanout\n\nPin   Limit Fanout  Slack\n-----\n{rows}\n\n{BANNER}\n{CHECKS}")
            self.patch("final/metrics.json", **{f"{FANOUT}__corner:{corner}": len(drivers), FANOUT: len(drivers)})
        result = self.chip(*(a for e in exceptions for a in ("--fanout-exception", e)))
        self.assert_only(result, {} if status == "PASS" else {"max_fanout": status})
        self.assertIn(text, result[2])

    def test_fanout_diodes_are_not_loads(self):
        self.rewrite("final/nl/" + TOP + ".nl.v", " buf drv_8 ", " diode drv_8 ")
        shutil.copy(self.run_dir / f"final/nl/{TOP}.nl.v", self.run_dir / "55-views")
        self.fanout("PASS", ("drv", 12), text="except allowed by --fanout-exception: none")

    def test_fanout_over_the_limit(self):
        self.fanout("FAIL", ("drv", 12), text="drv/X=9 (limit 8)")
        self.fanout("FAIL", ("drv", 12), ("big", 10), exceptions=["big/X=10"], text="drv/X=9 (limit 8)")

    def test_fanout_one_corner_only(self):
        self.fanout("FAIL", ("big", 10), corners=CORNERS[1:2], text="big/X=10")

    def test_fanout_named_exception(self):
        self.fanout("PASS", ("big", 10), exceptions=["big/X=10"], text="allowed by --fanout-exception: big/X=10 (limit 8)")
        for wrong in ("big/X=9", "big/X=11", "drv/X=10"):
            self.fanout("FAIL", ("big", 10), exceptions=[wrong], text="big/X=10 (limit 8)")
        self.fanout("FAIL", exceptions=["big/X=10"], text="matches no driver")

    def test_fanout_limit_of_sta(self):
        self.fanout("FAIL", ("big", 10), limit=9, exceptions=["big/X=10"], text="STA used limit 9, more than 8")
        self.fanout("FAIL", ("big", 10), limit=10, text="STA used limit 10, more than 8")
        self.fanout("FAIL", ("big", 10), limit=7, text="big/X=10 (limit 7)")

    def test_fanout_line_break_after_the_parenthesis(self):
        self.rewrite("final/nl/" + TOP + ".nl.v", " (.", " (\n    .")
        self.rewrite("final/nl/" + TOP + ".nl.v", "));", ")\n  );")
        shutil.copy(self.run_dir / f"final/nl/{TOP}.nl.v", self.run_dir / "55-views")
        self.fanout("PASS", ("big", 10), exceptions=["big/X=10"])

    def test_fanout_list_unreadable(self):
        self.fanout("FAIL", ("big", 11), exceptions=["big/X=10"], text="STA counts 11 loads, the netlist 10")
        self.fanout("FAIL", ("gone", 10), text="gone/X: STA counts 10")
        self.patch("final/metrics.json", **{FANOUT + SLOW: 2})
        self.assert_only(self.chip(), {"max_fanout": "FAIL"})

    def test_fanout_other_corner_in_the_total(self):
        self.patch("final/metrics.json", **{FANOUT: 1})
        self.assert_only(self.chip(), {"max_fanout": "FAIL"})

    def test_fanout_nothing_to_judge(self):
        for name, key in (("resolved.json", "DIODE_CELL"), ("final/metrics.json", FANOUT), ("final/metrics.json", FANOUT + SLOW)):
            good = (self.run_dir / name).read_text()
            self.patch(name, **{key: None})
            self.assert_only(self.chip(), {"max_fanout": "MISSING"})
            (self.run_dir / name).write_text(good)

    def test_fanout_other_netlist(self):
        (self.run_dir / "55-views" / f"{TOP}.nl.v").write_text("module x;\n")
        self.assert_only(self.chip(), {"max_fanout": "FAIL"})

    def test_fanout_exception_malformed(self):
        for text in ("big/X", "big/X=", "=3", "big/X=ten"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.chip("--fanout-exception", text)

    def power_grid(self, status, text=""):
        result = self.chip()
        self.assert_only(result, {"power_grid": status})
        self.assertIn(text, result[2])

    def rewrite(self, name, old, new):
        path = self.run_dir / name
        text = path.read_text()
        self.assertIn(old, text)
        path.write_text(text.replace(old, new))

    def test_power_grid_unrelated_step(self):
        # the success lines of a step that only sounds alike must not count
        fake = self.run_dir / "01-unrelated-irdropreport"
        (self.run_dir / IRDROP).rename(fake)
        (fake / "config.json").write_text('{"meta": {"step": "Unrelated.IRDropReport"}}')
        (fake / "unrelated-irdropreport.log").write_text(RPT + "[ERROR XYZ-0001] something else\n")
        self.power_grid("MISSING")

    def test_power_grid_rerun(self):
        shutil.copytree(self.run_dir / IRDROP, self.run_dir / "59-project-irdropreport-1")
        self.power_grid("FAIL", "2 Project.IRDropReport steps")

    def test_power_grid_name_without_step_id(self):
        (self.run_dir / IRDROP / "config.json").write_text("{}")
        self.power_grid("FAIL", "does not say")

    def test_power_grid_state_not_valid(self):
        for text in ("{}", "", '{"metrics": 1}'):
            (self.run_dir / IRDROP / "state_out.json").write_text(text)
            self.power_grid("FAIL", "did not finish")

    def test_power_grid_any_error_in_log(self):
        for line in ("[ERROR XYZ-0001] something else", "[WARNING PSM-0038] x", "[WARNING PSM-0043] x"):
            for name in (f"{IRDROP}/project-irdropreport.log", f"{IRDROP}/irdrop.rpt", f"{LAYOUT}/x.log"):
                path = self.run_dir / name
                good = path.read_text() if path.exists() else ""
                path.write_text(good + line)
                self.power_grid("FAIL", path.name)
                path.write_text(good)

    def test_power_grid_no_log(self):
        (self.run_dir / IRDROP / "project-irdropreport.log").write_text("")
        self.power_grid("FAIL", "no log")

    def test_power_grid_report_per_net(self):
        second = RPT.index("+ analyze", 1)
        connected = "[INFO PSM-0040] All shapes on net VGND are connected.\n"
        for text in ("", RPT[:second], RPT.replace(connected, ""), RPT + RPT[second:],
                     connected + RPT.replace(connected, ""), RPT[:second] + RPT[second:].replace("Worstcase", "x")):
            (self.run_dir / IRDROP / "irdrop.rpt").write_text(text)
            self.power_grid("FAIL")

    def test_power_grid_all_nets_of_the_config(self):
        # one list set, the other left to the default pin
        self.patch("resolved.json", VDD_NETS=["VPWR", "VAPWR"])
        self.power_grid("FAIL")

    def test_power_grid_nets_unknown(self):
        self.patch("resolved.json", GND_PIN=None)
        self.power_grid("MISSING")

    def test_power_grid_other_layout(self):
        for step, view in ((IRDROP, "odb"), *((LAYOUT, v) for v in ("odb", "def", "gds", "lef"))):
            path = self.run_dir / step / "inputs_sha256.json"
            good = path.read_text()
            for digest in ("0" * 64, None):
                self.patch(f"{step}/inputs_sha256.json", **{view: digest})
                self.power_grid("FAIL", f"{step} did not check final/{view}")
                path.write_text(good)
            path.unlink()
            self.power_grid("FAIL", f"{step} did not check final/{view}")
            path.write_text(good)

    def test_power_grid_view_rewritten_after_the_check(self):
        # the paths in state_out.json still lead to the files in final/, but those are newer
        for view in ("odb", "def", "gds", "lef"):
            paths = [self.run_dir / d / f"{TOP}.{view}" for d in ("55-views", f"final/{view}")]
            good = paths[0].read_bytes()
            for path in paths:
                path.write_bytes(good + b"x")
            self.power_grid("FAIL", f"{LAYOUT} did not check final/{view}")
            for path in paths:
                path.write_bytes(good)

    def test_power_grid_empty_views(self):
        empty = hashlib.sha256(b"").hexdigest()
        for view in ("odb", "def", "lef"):
            for path in (f"55-views/{TOP}.{view}", f"final/{view}/{TOP}.{view}"):
                (self.run_dir / path).write_bytes(b"")
            self.patch(f"{LAYOUT}/inputs_sha256.json", **{view: empty})
            self.power_grid("FAIL", f"{LAYOUT} did not check final/{view}")

    def test_power_grid_ir_values(self):
        for key, value in (("ir__drop__worst", 0.000336), ("ir__drop__worst", 0.1), ("ir__drop__avg", 3.2e-05),
                           ("ir__voltage__worst", 1.1), ("ir__voltage__worst", None)):
            good = (self.run_dir / "final/metrics.json").read_text()
            self.patch("final/metrics.json", **{key: value})
            self.power_grid("FAIL", f"{key} is {value}, irdrop.rpt says")
            (self.run_dir / "final/metrics.json").write_text(good)

    def test_power_grid_ir_number_formats(self):
        for text, status in (("0.000333", "PASS"), ("3.33E-4", "PASS"), ("+.333e-03", "PASS"),
                             ("3.33e+04", "FAIL"), ("3.33", "FAIL"), ("1.2.3", "FAIL"), ("nan", "FAIL"), ("inf", "FAIL")):
            (self.run_dir / IRDROP / "irdrop.rpt").write_text(RPT.replace("3.33e-04", text))
            self.assertEqual(self.chip()[1]["power_grid"], status, text)

    def test_power_grid_layout_check_skipped(self):
        shutil.rmtree(self.run_dir / LAYOUT)
        self.power_grid("MISSING", "0 Project.CheckPowerLayout steps")

    def test_shown_but_not_judged(self):
        self.patch("final/metrics.json", design__power_grid_violation__count=11997)
        result = self.chip()
        self.assert_only(result, {})
        self.assertIn("not judged: 11997", result[2])

    def test_tiles(self):
        for line, status in (('tiles: "8x5"', "FAIL"), ('tiles: "9x4"', "FAIL"), ('tiles: "0x1"', "FAIL"),
                             ("tiles: big", "FAIL"), ('tiles: "1x1"\n  tiles: "8x4"', "FAIL"),
                             ('# tiles: "8x4"', "MISSING")):
            with self.subTest(line=line):
                head = self.commit_info(f"project:\n  {line}\n  top_module: {TOP}\n")
                self.patch("final/commit_id.json", commit=head)
                self.assert_only(self.chip(), {"tiles": status})

    def test_other_commit(self):
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "later")
        self.assert_only(self.chip(), {"commit": "FAIL"})

    def test_commit_not_recorded(self):
        (self.run_dir / "final/commit_id.json").unlink()
        self.assert_only(self.chip(), {"commit": "MISSING"})

    def test_modified_tracked_file(self):
        with (self.repo / "info.yaml").open("a") as f:
            f.write("# edit\n")
        self.assert_only(self.chip(), {"clean_tree": "FAIL"})

    def test_untracked_file(self):
        git(self.repo, "config", "status.showUntrackedFiles", "no")
        (self.repo / "extra.v").write_text("x")
        self.assert_only(self.chip(), {"clean_tree": "FAIL"})

    def test_versions(self):
        for file, change, item in (
            ("pdk.json", {"PDK": "ihp-sg13g2"}, "pdk_version"),
            ("pdk.json", {"PDK_VERSION": "0" * 40}, "pdk_version"),
            ("resolved.json", {"PDK": "ihp-sg13g2"}, "pdk_version"),
            ("pdk.json", {"FLOW_VERSION": "3.0.0"}, "librelane_version"),
            ("resolved.json", {"meta": {"librelane_version": "3.0.0"}}, "librelane_version"),
        ):
            with self.subTest(file=file, change=change):
                good = (self.run_dir / file).read_text()
                self.patch(file, **change)
                self.assert_only(self.chip(), {item: "FAIL"})
                (self.run_dir / file).write_text(good)
        (self.run_dir / "pdk.json").unlink()
        self.assert_only(self.chip(), {"pdk_version": "MISSING", "librelane_version": "MISSING"})

    def test_allow_missing_magic_drc(self):
        self.patch("final/metrics.json", magic__drc_error__count=None)
        self.assert_only(self.chip(), {"magic_drc": "MISSING"})
        code, statuses, text, _ = self.chip("--allow-missing", "magic_drc")
        self.assertEqual((code, statuses["magic_drc"]), (0, "MISSING"), text)
        self.assertIn("allowed_missing=1", text)
        self.assertEqual(self.chip("--allow-missing", "lvs")[0], 1)

    def test_allow_missing_does_not_hide_fail(self):
        self.patch("final/metrics.json", magic__drc_error__count=1)
        self.assert_only(self.chip("--allow-missing", "magic_drc"), {"magic_drc": "FAIL"})

    def test_allow_missing_unknown_item(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.chip("--allow-missing", "magicdrc")


def add_metric_test(item, metric, label, value, status):
    def test(self):
        self.patch("final/metrics.json", **{metric: value})
        self.assert_only(self.chip(), {item: status})
    name = re.sub(r"\W+", "_", f"test_{item}__{metric}__{label}")
    setattr(ChipTest, name, test)


for _item, _names in gate.ZERO_METRICS.items():
    for _name in _names:
        add_metric_test(_item, _name, "one", 1, "FAIL")
        add_metric_test(_item, _name, "missing", None, "MISSING")
for _item, _names in gate.CORNER_ZERO_METRICS.items():
    for _name in (n + suffix for n in _names for suffix in ("", SLOW)):
        add_metric_test(_item, _name, "one", 1, "FAIL")
        add_metric_test(_item, _name, "text", "0", "FAIL")
        add_metric_test(_item, _name, "missing", None, "MISSING")
for _item, (_names, _) in gate.CORNER_SLACK_METRICS.items():
    for _name in (n + suffix for n in _names for suffix in ("", SLOW)):
        for _label, _value in (("negative", -0.01), ("inf", float("inf")), ("1e30", 1e30), ("nan", float("nan"))):
            add_metric_test(_item, _name, _label, _value, "FAIL")
        add_metric_test(_item, _name, "missing", None, "MISSING")


def case(name, body=""):
    return f'<testcase classname="test" name="{name}">{body}</testcase>'


def suite(*cases, attributes=""):
    return f'<testsuites><testsuite name="test" {attributes}>{"".join(cases)}</testsuite></testsuites>'


class SimTest(TempCase):
    def sim(self, *xmls, required="a\nb\n"):
        paths = []
        for i, xml in enumerate(xmls):
            paths.append(self.dir / f"r{i}.xml")
            if xml is not None:
                paths[-1].write_text(xml)
        names = self.dir / "required.txt"
        names.unlink(missing_ok=True)
        if required is not None:
            names.write_text(required)
        return run_gate("sim", "--required", names, *paths)

    def test_good(self):
        result = self.sim(suite(case("a"), case("b"), attributes='tests="2" failures="0" errors="0"'),
                          required="# comment\n\na\nb\n")
        self.assert_only(result, {})
        self.assertIn("tests_executed: 2", result[2])
        self.assertIn("required_list: 2 required", result[2])

    def test_two_files(self):
        self.assert_only(self.sim(suite(case("a")), suite(case("b"))), {})

    def test_file_missing(self):
        self.assert_only(self.sim(suite(case("a"), case("b")), None), {"results_file": "MISSING"})

    def test_broken_xml(self):
        self.assert_only(self.sim(suite(case("a"), case("b")), "<testsuites><testsuite>"), {"results_xml": "FAIL"})

    def test_other_xml(self):
        self.assert_only(self.sim(suite(case("a"), case("b")), "<html/>"), {"results_xml": "FAIL"})

    def test_declared_count_differs(self):
        self.assert_only(self.sim(suite(case("a"), case("b"), attributes='tests="3"')), {"results_xml": "FAIL"})

    def test_unnamed_case(self):
        self.assert_only(self.sim(suite(case("a"), case("b"), "<testcase/>")), {"results_xml": "FAIL"})

    def test_zero_tests(self):
        self.assert_only(self.sim(suite()), {"tests_executed": "FAIL", "required_not_executed": "FAIL"})

    def test_failure_and_error(self):
        for tag in ("failure", "error"):
            with self.subTest(tag=tag):
                self.assert_only(self.sim(suite(case("a", f"<{tag}/>"), case("b"))), {"failed": "FAIL"})

    def test_suite_level_error(self):
        self.assert_only(self.sim(suite(case("a"), case("b"), "<error/>")), {"failed": "FAIL"})
        self.assert_only(self.sim(suite(case("a"), case("b"), attributes='errors="1"')), {"failed": "FAIL"})

    def test_skipped(self):
        self.assert_only(self.sim(suite(case("a"), case("b"), case("c", "<skipped/>"))), {"skipped": "FAIL"})

    def test_skipped_required_is_not_executed(self):
        self.assert_only(self.sim(suite(case("a"), case("b", "<skipped/>"))),
                         {"skipped": "FAIL", "required_not_executed": "FAIL"})

    def test_required_absent(self):
        result = self.sim(suite(case("a")))
        self.assert_only(result, {"required_not_executed": "FAIL"})
        self.assertIn("required_not_executed: 1 b", result[2])

    def test_duplicate_name(self):
        self.assert_only(self.sim(suite(case("a"), case("b"), case("a"))), {"duplicate_names": "FAIL"})

    def test_duplicate_across_files(self):
        self.assert_only(self.sim(suite(case("a"), case("b")), suite(case("a"))), {"duplicate_names": "FAIL"})

    def test_required_list_empty(self):
        self.assert_only(self.sim(suite(case("a")), required="# none\n"),
                         {"required_list": "FAIL", "required_not_executed": "MISSING"})

    def test_required_list_missing(self):
        self.assert_only(self.sim(suite(case("a")), required=None),
                         {"required_list": "MISSING", "required_not_executed": "MISSING"})

    def test_required_list_repeats(self):
        self.assert_only(self.sim(suite(case("a")), required="a\na\n"), {"required_list": "FAIL"})


if __name__ == "__main__":
    unittest.main()
