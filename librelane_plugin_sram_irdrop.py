# SPDX-License-Identifier: Apache-2.0
"""
LibreLane plugin: power checks for the IHP SRAMs ("meta" in src/config.json).

Project.IRDropReport replaces OpenROAD.IRDropReport. It analyses a temporary
database made by odb_sram_irview.py and returns no views, so every other step
keeps using the original database and the PDK's LEF.

Project.CheckPowerLayout runs after Checker.IllegalOverlap, on the final views.
"""
import hashlib
import itertools
import json
import os
import re
import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path

import klayout.db as kdb
from librelane.config import Variable
from librelane.state import DesignFormat, State
from librelane.steps import Step
from librelane.steps.openroad import IRDropReport
from librelane.steps.step import StepException

HERE = os.path.dirname(os.path.abspath(__file__))
METAL4 = 50  # GDS layer number; datatype 0 is the drawn metal
TERMINALS = {"VDD!", "VDDARRAY!", "VSS!"}
# 자료: tt-support-tools c32fff6, precheck/tech_data.py (power_pins_min_width) and pin_check.py (distance to
# the bottom and top edge, which sets the height), in um.
PIN_MIN_WIDTH, PIN_MAX_TO_EDGE = Fraction("2.1"), 10


def record_inputs(step, state, *views):
    """sha256 of the files this step looks at; test/gate.py compares them with final/."""
    digests = {v: hashlib.sha256(Path(state[getattr(DesignFormat, v.upper())]).read_bytes()).hexdigest() for v in views}
    (Path(step.step_dir) / "inputs_sha256.json").write_text(json.dumps(digests, indent=1))


def expected_supplies(macros, connections, columns, vdd, gnd):
    """{instance: {nets: {terminal: net}, columns}} that the configuration asks for."""
    instances = {i for m in (macros or {}).values() for i in m.instances}
    if not instances or instances != set(columns):
        raise StepException(f"MACROS has {sorted(instances)}, SRAM_SUPPLY_COLUMNS has {sorted(columns)}")
    expect = {i: {"nets": {}, "columns": columns[i]} for i in instances}
    for line in connections or []:
        pattern, vdd_net, gnd_net, vdd_pin, gnd_pin = line.split()
        for i in instances:
            if re.fullmatch(pattern, i):
                for pin, net in ((vdd_pin, vdd_net), (gnd_pin, gnd_net)):
                    if expect[i]["nets"].setdefault(pin, net) != net:
                        raise StepException(f"PDN_MACRO_CONNECTIONS puts {i}/{pin} on two nets")
    for i, e in expect.items():
        if set(e["nets"]) != TERMINALS or len(e["columns"]) != 3 or min(e["columns"]) < 1:
            raise StepException(f"{i}: needs {sorted(TERMINALS)} in PDN_MACRO_CONNECTIONS and "
                                f"three column counts, has {e}")
        for pin, net in e["nets"].items():
            if net not in (gnd if pin == "VSS!" else vdd):
                raise StepException(f"PDN_MACRO_CONNECTIONS puts {i}/{pin} on {net}; power {vdd}, ground {gnd}")
    return expect


def supply_nets(config):
    """(power nets, ground nets)"""
    vdd, gnd = (config[many] or [config[one]] for many, one in (("VDD_NETS", "VDD_PIN"), ("GND_NETS", "GND_PIN")))
    if set(vdd) & set(gnd):
        raise StepException(f"a net is both power and ground: {vdd} {gnd}")
    return vdd, gnd


def to_dbu(um, dbu):
    """Micrometres to database units; refuses to round."""
    n = Fraction(str(um)) / Fraction(str(round(dbu, 12)))
    if n.denominator != 1:
        raise StepException(f"{um} um is not on the {dbu} um grid")
    return int(n)


def metal4(gds, cell, drawn_only):
    layout = kdb.Layout()
    layout.read(str(gds))
    top = layout.cell(cell)
    metal = kdb.Region()
    for index in layout.layer_indexes() if top else []:
        info = layout.get_info(index)
        if info.layer == METAL4 and (info.datatype == 0 or not drawn_only):
            metal.insert(top.begin_shapes_rec(index))  # copies: the layout is gone after the return
    if metal.is_empty():
        raise StepException(f"{gds}: no Metal4 in cell {cell}")
    return layout.dbu, metal


def check_openings(report, gds_of):
    """The macro GDS has no Metal4 shape in the openings, nor one touching them."""
    for inst, entry in report.items():
        dbu, metal = metal4(gds_of[entry["master"]], entry["master"], drawn_only=False)
        for o in entry["openings"]:
            box = kdb.Box(*(to_dbu(Fraction(v, entry["dbu_per_um"]), dbu) for v in o["master"]))
            if not metal.interacting(kdb.Region(box)).is_empty():
                raise StepException(f"{inst}: Metal4 in the GDS of {entry['master']} meets opening {o}")


def check_overlaps(feedback, count, report):
    """Every shape Magic complained about lies inside the openings."""
    found = kdb.Region()
    shapes = 0
    for value in ET.parse(feedback).iter("value"):
        kind, _, text = value.text.partition(": ")
        if kind == "text":
            continue
        if kind != "polygon" or not re.fullmatch(r"\([-\d.,;]+\)", text):
            raise StepException(f"{feedback}: unexpected shape {value.text}")
        found.insert(kdb.Polygon([kdb.Point(*(to_dbu(v, 0.001) for v in p.split(",")))
                                  for p in text[1:-1].split(";")]))
        shapes += 1
    if shapes != count:
        raise StepException(f"{shapes} shapes in {feedback}, but {count} illegal overlaps counted")
    allowed = kdb.Region()
    for entry in report.values():
        for o in entry["openings"]:
            allowed.insert(kdb.Box(*(to_dbu(Fraction(v, entry["dbu_per_um"]), 0.001) for v in o["tile"])))
    if not (outside := found - allowed).is_empty():
        raise StepException(f"illegal overlap outside the SRAM openings (nm): {outside.merged()}")


def lef_power_pins(text):
    """{pin: (use, {(layer, x0, y0, x1, y1)})} of the USE POWER / GROUND pins, in um."""
    if not re.search(r"^\s*ORIGIN\s+0(?:\.0*)?\s+0(?:\.0*)?\s*;", text, re.M):
        raise StepException("the LEF origin is not 0 0")
    pins = {}
    for name, body in re.findall(r"^\s*PIN\s+(\S+)\s*\n(.*?)^\s*END\s+\1\s*$", text, re.S | re.M):
        if use := re.search(r"^\s*USE\s+(POWER|GROUND)\s*;", body, re.M):
            shapes, layer = set(), None
            for words in map(str.split, body.splitlines()):
                if words[:1] == ["LAYER"]:
                    layer = words[1]
                elif words[:1] == ["RECT"] and len(words) == 6:
                    shapes.add((layer, *map(Fraction, words[1:5])))
                elif words[:1] in (["RECT"], ["POLYGON"], ["PATH"], ["VIA"]):
                    raise StepException(f"LEF pin {name}: unsupported shape {' '.join(words)}")
            pins[name] = (use[1], shapes)
    return pins


def def_power_pins(text):
    """The same from a DEF."""
    units = int(re.search(r"^UNITS DISTANCE MICRONS (\d+) ;", text, re.M)[1])
    pins = {}
    for entry in re.split(r"^\s*- ", re.search(r"^PINS \d+ ;(.*?)^END PINS", text, re.S | re.M)[1], flags=re.M)[1:]:
        if not (use := re.search(r"\+ USE (POWER|GROUND)\b", entry)):
            continue
        name, net = re.match(r"(\S+) \+ NET (\S+)", entry).groups()
        if name != net:
            raise StepException(f"DEF pin {name} is on net {net}")
        shapes = set()
        for port in entry.split("+ PORT")[1:]:
            placed = re.findall(r"\+ (?:FIXED|PLACED|COVER) \( (\S+) (\S+) \) (\w+)", port)
            if len(placed) != 1 or placed[0][2] != "N":
                raise StepException(f"DEF pin {name}: unsupported placement {placed}")
            x, y = int(placed[0][0]), int(placed[0][1])
            for layer, *r in re.findall(r"\+ LAYER (\S+) \( (\S+) (\S+) \) \( (\S+) (\S+) \)", port):
                shapes.add((layer, *(Fraction(int(v) + o, units) for v, o in zip(r, (x, y, x, y)))))
        pins[name] = (use[1], shapes)
    return pins


def check_lef_pins(lef, def_file, gds, top, vdd, gnd):
    """The power pins of the final LEF are those of the final DEF, and drawn Metal4 in the final GDS."""
    text = Path(lef).read_text()
    pins, placed = lef_power_pins(text), def_power_pins(Path(def_file).read_text())
    top_edge = Fraction(re.search(r"^\s*SIZE\s+\S+\s+BY\s+(\S+)\s*;", text, re.M)[1])
    uses = {**{n: "POWER" for n in vdd}, **{n: "GROUND" for n in gnd}}
    for where, found in (("LEF", pins), ("DEF", placed)):
        if {n: use for n, (use, shapes) in found.items() if shapes} != uses:
            raise StepException(f"{where} power pins {({n: (u, len(s)) for n, (u, s) in found.items()})}, expected {uses}")
    dbu, metal = metal4(gds, top, drawn_only=True)
    for name, (_, shapes) in pins.items():
        if differ := shapes ^ placed[name][1]:
            shown = [f"{layer} {' '.join(str(float(v)) for v in r)}" for layer, *r in sorted(differ)]
            raise StepException(f"pin {name}: {len(shown)} shapes are only in the LEF or only in the DEF: {shown[:4]}")
        if any(layer != "Metal4" for layer, *_ in shapes):
            raise StepException(f"LEF pin {name} is not only on Metal4")
        region = kdb.Region()
        for _, *r in shapes:
            if r[2] - r[0] < PIN_MIN_WIDTH or r[1] > PIN_MAX_TO_EDGE or top_edge - r[3] > PIN_MAX_TO_EDGE:
                raise StepException(f"pin {name} is too narrow or too short: {[float(v) for v in r]}")
            region.insert(kdb.Box(*(to_dbu(v, dbu) for v in r)))
        if not (bare := region - metal).is_empty():
            raise StepException(f"LEF pin {name} has no Metal4 in the GDS at (dbu): {bare.merged()}")
    for (a, (_, of_a)), (b, (_, of_b)) in itertools.combinations(pins.items(), 2):
        for (la, ax0, ay0, ax1, ay1), (lb, bx0, by0, bx1, by1) in itertools.product(of_a, of_b):
            if la == lb and ax0 <= bx1 and bx0 <= ax1 and ay0 <= by1 and by0 <= ay1:
                raise StepException(f"pins {a} and {b} meet at x {float(max(ax0, bx0))}")


@Step.factory.register()
class IRDropReportSRAM(IRDropReport):
    id = "Project.IRDropReport"
    name = "IR Drop Report (SRAM)"
    long_name = "Generate IR Drop Report with the SRAM's Real Metal4"

    config_vars = IRDropReport.config_vars + [
        Variable("SRAM_SUPPLY_COLUMNS", dict[str, list[int]],
                 "Per SRAM instance: how many pin columns of each supply net have to be under a stripe, "
                 "in the left array, the band and the right array."),
    ]

    def run(self, state_in, **kwargs):
        macros = self.config["MACROS"] or {}
        vdd, gnd = supply_nets(self.config)
        record_inputs(self, state_in, "odb")
        paths = {n: os.path.join(self.step_dir, n) for n in ("irview.odb", "sram_expected.json", "sram_openings.json")}
        with open(paths["sram_expected.json"], "w") as f:
            json.dump(expected_supplies(macros, self.config["PDN_MACRO_CONNECTIONS"],
                                        self.config["SRAM_SUPPLY_COLUMNS"], vdd, gnd), f, indent=1)
        try:
            made = self.run_subprocess(
                [*self.get_python_launch_info().args, os.path.join(HERE, "odb_sram_irview.py"),
                 "--expect", paths["sram_expected.json"], "--openings", paths["sram_openings.json"],
                 str(state_in[DesignFormat.ODB]), paths["irview.odb"]],
                log_to=os.path.join(self.step_dir, "irview.log"),
                check=False,
            )
            if made["returncode"] != 0 or not os.path.exists(paths["irview.odb"]):
                raise StepException(f"odb_sram_irview.py failed, see {made['log_path']}")
            with open(paths["sram_openings.json"]) as f:
                check_openings(json.load(f), {name: m.gds[0] for name, m in macros.items()})
            result = super().run(State(state_in, overrides={DesignFormat.ODB: paths["irview.odb"]}), **kwargs)
        finally:
            if os.path.exists(paths["irview.odb"]):
                os.unlink(paths["irview.odb"])
        report = (Path(self.step_dir) / "irdrop.rpt").read_text()
        for net in vdd + gnd:
            if f"All shapes on net {net} are connected." not in report:
                raise StepException(f"{net} is not reported as fully connected")
        return result


@Step.factory.register()
class CheckPowerLayout(Step):
    id = "Project.CheckPowerLayout"
    name = "Check Power Layout"
    long_name = "Check Illegal Overlaps and Power Pins against the SRAM Openings, the DEF and the GDS"

    inputs = [DesignFormat.ODB, DesignFormat.DEF, DesignFormat.GDS, DesignFormat.LEF]
    outputs = []

    def run(self, state_in, **kwargs):
        def only(pattern):
            found = list(Path(self.step_dir).parent.glob(pattern))
            if len(found) != 1:
                raise StepException(f"{len(found)} files match {pattern}, expected one")
            return found[0]

        record_inputs(self, state_in, "odb", "def", "gds", "lef")
        report = json.loads(only("*-project-irdropreport/sram_openings.json").read_text())
        check_overlaps(only("*-magic-spiceextraction/feedback.xml"),
                       state_in.metrics.get("magic__illegal_overlap__count"), report)
        check_lef_pins(state_in[DesignFormat.LEF], state_in[DesignFormat.DEF], state_in[DesignFormat.GDS],
                       self.config["DESIGN_NAME"], *supply_nets(self.config))
        return {}, {}
