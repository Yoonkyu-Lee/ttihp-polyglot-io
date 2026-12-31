"""Break one thing at a time in a small fake run and require gate.py to notice.

  python test/gate_test.py
"""
import contextlib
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
SDC = "create_clock -name clk -period 20.0000 [get_ports {clk}]\n"


def good_metrics():
    metrics = {n: 0 for names in gate.ZERO_METRICS.values() for n in names}
    metrics["timing__unannotated_net__count"] = 3
    for suffix in ["", *("__corner:" + c for c in CORNERS)]:
        for names in gate.CORNER_ZERO_METRICS.values():
            metrics.update({n + suffix: 0 for n in names})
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
        (run / "final/nl" / f"{TOP}.nl.v").write_text(f"module {TOP} (clk);\nendmodule\n")
        (run / "final/sdc" / f"{TOP}.sdc").write_text(SDC)
        for corner in CORNERS:
            report = run / "56-openroad-stapostpnr" / corner / "checks.rpt"
            report.parent.mkdir(parents=True)
            report.write_text(CHECKS)
        for path, data in {
            "final/metrics.json": good_metrics(),
            "final/commit_id.json": {"commit": git(repo, "rev-parse", "HEAD")},
            "pdk.json": {"FLOW_VERSION": gate.LIBRELANE_VERSION, "PDK": gate.PDK,
                         "PDK_VERSION": gate.PDK_VERSION},
            "resolved.json": {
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
        items = ["metrics_file", *gate.ZERO_METRICS, *gate.CORNER_ZERO_METRICS, *gate.CORNER_SLACK_METRICS]
        self.assert_only(self.chip(), {i: "MISSING" for i in items})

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
                    self.assert_only(self.chip(), {item: status})
            path.write_bytes(good)

    def test_top_module_missing(self):
        self.patch("final/commit_id.json", commit=self.commit_info("project:\n  tiles: '1x1'\n"))
        self.assert_only(self.chip(), {"gds": "MISSING", "netlist": "MISSING", "clock": "MISSING"})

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
        self.assert_only(self.chip(), {"unconstrained_paths": "MISSING"})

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
