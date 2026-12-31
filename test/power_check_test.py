"""Break the SRAM power supply one way at a time and require the checks to notice.

  python test/power_check_test.py      (needs LibreLane's Python packages)
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

try:
    import klayout.db as kdb
    import librelane  # noqa: F401
except ImportError as missing:
    raise unittest.SkipTest(f"needs LibreLane's Python packages: {missing}") from None

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import librelane_plugin_sram_irdrop as plugin  # noqa: E402
from librelane.steps.step import StepException  # noqa: E402
from odb_sram_irview import analyse  # noqa: E402

NETS = {"VDD!": "VPWR", "VDDARRAY!": "VPWR", "VSS!": "VGND"}
EXPECT = {"nets": NETS, "columns": [2, 1, 1]}
# Power columns at x 0, 40 (left array), 80 (band), 120 (right array); ground 15 to the right of each.
ARRAY, BAND = (0, 40, 120), 80


def good_sram():
    return {
        "nets": dict(NETS),
        "pins": {
            "VDD!": [(x, 0, x + 10, 30) for x in ARRAY] + [(BAND, 0, BAND + 10, 100)],
            "VDDARRAY!": [(x, 40, x + 10, 100) for x in ARRAY],
            "VSS!": [(x + 15, 0, x + 25, 100) for x in (*ARRAY, BAND)],
        },
        "wires": {"VPWR": [(x, -50, x + 10, 200) for x in (*ARRAY, BAND)],
                  "VGND": [(x + 15, -50, x + 25, 200) for x in (*ARRAY, BAND)]},
        "vias": {},
        "obs": [(-5, 32, 15, 38), (35, 32, 55, 38), (115, 32, 135, 38)],
        "height": 100, "dbu": 2,  # the band reaches 16 beyond its power column
    }


class SupplyTest(unittest.TestCase):
    def setUp(self):
        self.sram = good_sram()

    def errors(self):
        return analyse(self.sram, EXPECT)[0]

    def test_good(self):
        errors, openings = analyse(self.sram, EXPECT)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(openings), [("VPWR", (x, 32, x + 10, 38)) for x in ARRAY])

    def test_any_stripe_missing(self):
        for net in ("VPWR", "VGND"):
            for i in range(4):
                self.sram = good_sram()
                del self.sram["wires"][net][i]
                self.assertRegex(" ".join(self.errors()), f"{net} supplies")

    def test_only_a_stripe_beside_the_pins(self):
        self.sram["wires"]["VPWR"] = [(12, -50, 18, 200)]
        self.assertRegex(self.errors()[0], r"VPWR supplies \[0, 0, 0\]")

    def test_stripe_covers_part_of_the_width(self):
        self.sram["wires"]["VPWR"][0] = (1, -50, 11, 200)
        self.assertTrue(self.errors())

    def test_stripe_cut(self):
        for low, high in ((34, 36), (60, 61), (-50, 1), (99, 200)):
            self.sram["wires"]["VPWR"][0:1] = [(0, -50, 10, low), (0, high, 10, 200)]
            self.assertTrue(self.errors(), (low, high))
            self.sram = good_sram()

    def test_touching_or_overlapping_pieces_are_one_stripe(self):
        for low, high in ((60, 60), (35, 35), (60, 50)):
            self.sram = good_sram()
            self.sram["wires"]["VPWR"][0:1] = [(0, -50, 10, low), (0, high, 10, 200)]
            errors, openings = analyse(self.sram, EXPECT)
            self.assertEqual(errors, [])
            self.assertEqual(len(openings), 3)

    def test_pin_order_does_not_matter(self):
        # as far from the left array's power column (45) as from the band's (85)
        for shape in ("pins", "wires"):
            key = "VSS!" if shape == "pins" else "VGND"
            low, high = self.sram[shape][key][1][1::2]
            self.sram[shape][key][1] = (60, low, 70, high)
        first = analyse(self.sram, EXPECT)
        for pins in self.sram["pins"].values():
            pins.reverse()
        self.assertEqual(first[0], [])
        self.assertEqual((first[0], sorted(first[1])), (analyse(self.sram, EXPECT)[0], sorted(analyse(self.sram, EXPECT)[1])))

    def test_region_boundary(self):
        # band power column centre 85, margin 16: a ground column belongs to the band up to 101
        for centre, counted in ((101, True), (102, False)):
            self.sram = good_sram()
            self.sram["pins"]["VSS!"][3] = (centre - 5, 0, centre + 5, 100)
            self.sram["wires"]["VGND"][3] = (centre - 5, -50, centre + 5, 200)
            self.assertEqual(self.errors() == [], counted, centre)

    def test_other_supply_in_an_opening(self):
        # inside, touching the edge, and as a via pad
        for kind, r in (("wires", (3, 33, 5, 34)), ("wires", (10, 33, 12, 34)), ("vias", (3, 33, 5, 34))):
            self.sram = good_sram()
            self.sram[kind].setdefault("VGND", []).append(r)
            self.assertRegex(" ".join(self.errors()), "VGND metal .* meets the VPWR opening")

    def test_terminal_unconnected_or_on_another_net(self):
        for terminal in NETS:
            for net in (None, "OTHER"):
                self.sram = good_sram()
                self.sram["nets"][terminal] = net
                self.assertRegex(self.errors()[0], f"{terminal} is on net {net}")
            self.sram = good_sram()
            del self.sram["nets"][terminal], self.sram["pins"][terminal]
            self.assertTrue(self.errors())


class ConfigTest(unittest.TestCase):
    MACROS = {"SRAM": SimpleNamespace(instances={"a": None, "b": None})}
    LINES = [f"{i} VPWR VGND {p} VSS!" for i in "ab" for p in ("VDD!", "VDDARRAY!")]
    COLUMNS = {"a": [8, 2, 9], "b": [4, 2, 3]}
    NETS = (["VPWR"], ["VGND"])

    def test_good(self):
        expect = plugin.expected_supplies(self.MACROS, self.LINES, self.COLUMNS, *self.NETS)
        self.assertEqual(expect["b"], {"nets": NETS, "columns": [4, 2, 3]})

    def test_incomplete(self):
        for macros, lines, columns in (
            ({}, self.LINES, {}),
            (None, [], {}),
            (self.MACROS, self.LINES[1:], self.COLUMNS),
            (self.MACROS, self.LINES, {"a": [8, 2, 9]}),
            (self.MACROS, self.LINES, {**self.COLUMNS, "b": [4, 0, 3]}),
            (self.MACROS, [*self.LINES, "a VGND VPWR VDD! VSS!"], self.COLUMNS),
        ):
            with self.assertRaises(StepException):
                plugin.expected_supplies(macros, lines, columns, *self.NETS)

    def test_power_and_ground_swapped(self):
        # the database agrees with the configuration, so only the names can tell
        swapped = [f"{i} VGND VPWR {p} VSS!" for i in "ab" for p in ("VDD!", "VDDARRAY!")]
        for lines in (swapped, [*self.LINES[:2], *swapped[2:]], [x.replace("VGND", "VPWR") for x in self.LINES]):
            with self.assertRaisesRegex(StepException, "PDN_MACRO_CONNECTIONS puts"):
                plugin.expected_supplies(self.MACROS, lines, self.COLUMNS, *self.NETS)

    def test_one_net_for_power_and_ground(self):
        for config in ({"VDD_NETS": None, "GND_NETS": None, "VDD_PIN": "VPWR", "GND_PIN": "VPWR"},
                       {"VDD_NETS": ["VPWR", "VX"], "GND_NETS": ["VX"], "VDD_PIN": "VPWR", "GND_PIN": "VGND"}):
            with self.assertRaisesRegex(StepException, "both power and ground"):
                plugin.supply_nets(config)

    def test_one_net_list_set(self):
        config = {"VDD_NETS": ["V1", "V2"], "GND_NETS": None, "VDD_PIN": "VPWR", "GND_PIN": "VGND"}
        self.assertEqual(plugin.supply_nets(config), (["V1", "V2"], ["VGND"]))


class LayoutTest(unittest.TestCase):
    REPORT = {"a": {"master": "TOP", "dbu_per_um": 1000,
                    "openings": [{"net": "VPWR", "master": [1000, 1000, 2000, 3000], "tile": [1000, 1000, 2000, 3000]}]}}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)

    def gds(self, *boxes, dbu=0.001, datatype=0):
        layout = kdb.Layout()
        layout.dbu = dbu
        top = layout.create_cell("TOP")
        for box in boxes:
            top.shapes(layout.layer(50, datatype)).insert(kdb.DBox(*box))
        layout.write(str(self.dir / "t.gds"))
        return self.dir / "t.gds"

    def openings(self, *boxes, **options):
        plugin.check_openings(self.REPORT, {"TOP": self.gds(*boxes, **options)})

    def test_opening_clear_of_metal(self):
        self.openings((0, 0, 0.999, 5))
        self.openings((0, 0, 0.9995, 5), dbu=0.0005)

    def test_opening_meets_metal(self):
        for box in ((1.5, 1.5, 1.51, 1.51), (0, 0, 1, 5), (2, 3, 4, 4), (0, 0, 9, 9)):
            for datatype in (0, 2):
                with self.subTest(box=box, datatype=datatype), self.assertRaises(StepException):
                    self.openings(box, datatype=datatype)

    def test_no_metal_at_all(self):
        with self.assertRaises(StepException):
            plugin.check_openings(self.REPORT, {"TOP": self.gds()})

    def test_coordinates_never_rounded(self):
        with self.assertRaisesRegex(StepException, "grid"):
            self.openings((9, 9, 12, 12), dbu=0.003)

    def overlaps(self, *polygons, count=None):
        items = "".join(
            f"<item><cell>TOP</cell><category>'x'</category><visited>false</visited><multiplicity>1</multiplicity>"
            f"<values><value>polygon: ({x0},{y0};{x1},{y0};{x1},{y1};{x0},{y1})</value><value>text: 'None'</value></values></item>"
            for x0, y0, x1, y1 in polygons)
        (self.dir / "f.xml").write_text(
            "<?xml version='1.0' encoding='utf8'?><report-database><cells><cell><name>TOP</name></cell></cells>"
            "<categories><category><name>x</name><description>x</description></category></categories>"
            f"<items>{items}</items></report-database>")
        plugin.check_overlaps(self.dir / "f.xml", len(polygons) if count is None else count, self.REPORT)

    def test_overlap_inside_the_openings(self):
        self.overlaps()
        self.overlaps((1, 1, 2, 3), (1.2, 1, 1.7, 2.5))

    def test_overlap_elsewhere(self):
        for box in ((5, 5, 6, 6), (1, 1, 2.005, 3)):
            with self.assertRaisesRegex(StepException, "outside"):
                self.overlaps((1, 1, 2, 3), box)

    def test_overlap_count_differs(self):
        self.overlaps((1, 1, 2, 3))
        for count in (0, 2, None):  # None: the metric is missing
            with self.assertRaises(StepException):
                plugin.check_overlaps(self.dir / "f.xml", count, self.REPORT)

    def lef(self, power="LAYER Metal4 ;\n RECT 1.000 0.000 3.100 9.000 ;", origin="0.000 0.000", height=9):
        text = f"MACRO TOP\n  ORIGIN {origin} ;\n  SIZE 30.000 BY {height} ;\n"
        for name, use, body in (("VPWR", "POWER", power), ("VGND", "GROUND", "LAYER Metal4 ;\n RECT 5 0 7.1 9 ;"),
                                ("clk", "SIGNAL", "LAYER Metal4 ;\n RECT 20 0 21 1 ;")):
            text += f"  PIN {name}\n    USE {use} ;\n    PORT\n {body}\n    END\n  END {name}\n"
        (self.dir / "t.lef").write_text(text + "END TOP\n")
        return self.dir / "t.lef"

    GROUND = (5, 0, 7.1, 9)

    def def_file(self, power="+ LAYER Metal4 ( -1050 -4500 ) ( 1050 4500 )", uses=("POWER", "GROUND"), net="VPWR", orient="N"):
        """origin of the shapes at the middle of the pin, as OpenROAD writes them"""
        text = "UNITS DISTANCE MICRONS 1000 ;\nPINS 3 ;\n"
        for name, on, use, body, x in (("VPWR", net, uses[0], power, 2050),
                                       ("VGND", "VGND", uses[1], "+ LAYER Metal4 ( -1050 -4500 ) ( 1050 4500 )", 6050),
                                       ("clk", "clk", "SIGNAL", "+ LAYER Metal4 ( -500 -500 ) ( 500 500 )", 20500)):
            text += (f"    - {name} + NET {on} + SPECIAL + DIRECTION INOUT + USE {use}\n      + PORT\n        {body}\n"
                     f"        + FIXED ( {x} 4500 ) {orient} ;\n")
        (self.dir / "t.def").write_text(text + "END PINS\n")
        return self.dir / "t.def"

    def pins(self, *boxes, datatype=0, placed=None, **options):
        plugin.check_lef_pins(self.lef(**options), self.def_file(**placed or {}),
                              self.gds(self.GROUND, *boxes, datatype=datatype), "TOP", ["VPWR"], ["VGND"])

    def test_lef_pins_drawn(self):
        self.pins((1, 0, 3.1, 9))
        self.pins((1, 0, 3.1, 4), (1, 4, 3.1, 9))

    def test_lef_pins_not_drawn(self):
        for boxes in ((), ((1, 0, 3.1, 8.999),), ((1, 0, 3.095, 9),), ((1, 0, 3.1, 4), (1, 4.01, 3.1, 9))):
            with self.assertRaisesRegex(StepException, "no Metal4"):
                self.pins(*boxes)

    def test_lef_pins_differ_from_the_def(self):
        # the GDS has metal under every rectangle used here, so only the comparison can fail
        wide, metal = "LAYER Metal4 ;\n RECT 1.000 0.000 3.100 9.000 ;", (0, 0, 9, 9)
        for power in ("LAYER Metal4 ;\n RECT 5 0 7.1 9 ;",                      # the other net's place
                      wide + "\n RECT 3.5 0 4 9 ;",                            # one more than the DEF
                      "LAYER Metal4 ;\n RECT 1.000 0.000 1.000 9.000 ;",       # no width
                      wide + "\n RECT 4.000 0.000 4.000 9.000 ;",
                      "LAYER Metal4 ;\n RECT 1.000 0.000 1.001 9.000 ;"):      # 1 nm
            with self.subTest(power), self.assertRaisesRegex(StepException, "only in the LEF or only in the DEF"):
                self.pins(metal, power=power)
        two = "+ LAYER Metal4 ( -1050 -4500 ) ( 1050 4500 )\n + LAYER Metal4 ( 7950 -4500 ) ( 10050 4500 )"
        with self.assertRaisesRegex(StepException, "only in the DEF"):          # one fewer than the DEF
            self.pins(metal, placed={"power": two})
        self.pins((0, 0, 13, 9), placed={"power": two}, power=wide + "\n RECT 10 0 12.1 9 ;")

    def test_lef_and_def_pins_wrong_together(self):
        # LEF and DEF agree and the GDS has metal there; the DEF is relative to x 2.05, y 4.5
        for x0, x1, text in (("1", "1", "narrow"), ("1", "1.001", "narrow"), ("1", "3.095", "narrow"),
                             ("5", "7.1", "meet"), ("7.1", "9.2", "meet"), ("2.9", "5", "meet")):
            a, b = (round(float(x) * 1000) - 2050 for x in (x0, x1))
            with self.subTest(x0=x0, x1=x1), self.assertRaisesRegex(StepException, text):
                self.pins((0, 0, 13, 9), power=f"LAYER Metal4 ;\n RECT {x0} 0 {x1} 9 ;",
                          placed={"power": f"+ LAYER Metal4 ( {a} -4500 ) ( {b} 4500 )"})

    def test_lef_pin_short_of_the_edges(self):
        self.pins((1, 0, 3.1, 9), height=19)
        with self.assertRaisesRegex(StepException, "short"):
            self.pins((1, 0, 3.1, 9), height=19.005)
        with self.assertRaisesRegex(StepException, "short"):  # starts 10.005 um above the bottom edge
            self.pins((0, 0, 9, 30), power="LAYER Metal4 ;\n RECT 1 10.005 3.1 30 ;", height=30,
                      placed={"power": "+ LAYER Metal4 ( -1050 5505 ) ( 1050 25500 )"})

    def test_recorded_inputs(self):
        (self.dir / "x.gds").write_bytes(b"abc")
        plugin.record_inputs(SimpleNamespace(step_dir=self.dir), {plugin.DesignFormat.GDS: self.dir / "x.gds"}, "gds")
        self.assertEqual(json.loads((self.dir / "inputs_sha256.json").read_text()), {
            "gds": "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"})

    def test_lef_and_def_pin_use(self):
        for placed in ({"uses": ("GROUND", "POWER")}, {"uses": ("POWER", "POWER")}, {"uses": ("SIGNAL", "GROUND")},
                       {"net": "VGND"}, {"orient": "S"}, {"power": ""}):
            with self.subTest(placed), self.assertRaises(StepException):
                self.pins((1, 0, 3.1, 9), placed=placed)
        lef = self.lef().read_text().replace("USE POWER", "USE x").replace("USE GROUND", "USE POWER").replace("USE x", "USE GROUND")
        (self.dir / "swapped.lef").write_text(lef)
        with self.assertRaisesRegex(StepException, "LEF power pins"):
            plugin.check_lef_pins(self.dir / "swapped.lef", self.def_file(), self.gds(self.GROUND, (1, 0, 3.1, 9)),
                                  "TOP", ["VPWR"], ["VGND"])

    def test_pin_layer_is_not_drawn_metal(self):
        with self.assertRaises(StepException):
            self.pins((1, 0, 3.1, 9), datatype=2)

    def test_lef_pins_unusable(self):
        for options in ({"power": ""}, {"power": "LAYER Metal3 ;\n RECT 1 0 3.1 9 ;"}, {"origin": "1 0"},
                        {"power": "LAYER Metal4 ;\n POLYGON 1 0 3 0 3 9 ;"}):
            with self.subTest(options), self.assertRaises(StepException):
                self.pins((1, 0, 3.1, 9), **options)
        with self.assertRaises(StepException):
            plugin.check_lef_pins(self.lef(), self.def_file(), self.gds(self.GROUND, (1, 0, 3.1, 9)),
                                  "TOP", ["VPWR", "VAPWR"], ["VGND"])


if __name__ == "__main__":
    unittest.main()
