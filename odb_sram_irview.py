# SPDX-License-Identifier: Apache-2.0
"""
Check the SRAMs' power stripes and write a database copy for the IR drop analysis.

The LEF of the IHP SRAM blocks Metal4 between the VDD! and VDDARRAY! pins of a
power column. OpenROAD reports a stripe crossing that gap as a short, although
the macro has no Metal4 there. The copy swaps each SRAM to an in-memory master
whose Metal4 obstruction is open in the gaps of supplied columns only.

A pin column is supplied when metal of its net covers it over the full width,
from its lowest to its highest pin. The number of supplied columns per region
has to reach SRAM_SUPPLY_COLUMNS, so a stripe that is cut, missing or beside
the pins fails here even if the net stays connected through other stripes.
"""
import argparse
import json

TERMINALS = ("VDD!", "VDDARRAY!", "VSS!")
LAYER = "Metal4"
BAND_MARGIN_UM = 8  # same regions as allocate_sram() in odb_stripes.py


def clip(a, b):
    r = (max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3]))
    return r if r[0] < r[2] and r[1] < r[3] else None


def subtract(r, holes):
    """r minus holes, as vertical slabs."""
    holes = [h for h in (clip(r, h) for h in holes) if h]
    xs = sorted({r[0], r[2]} | {x for h in holes for x in (h[0], h[2])})
    out = []
    for x0, x1 in zip(xs, xs[1:]):
        y = r[1]
        for h in sorted((h for h in holes if h[0] < x1 and h[2] > x0), key=lambda h: h[1]):
            if h[1] > y:
                out.append((x0, y, x1, h[1]))
            y = max(y, h[3])
        if y < r[3]:
            out.append((x0, y, x1, r[3]))
    return out


def analyse(sram, expect):
    """(errors, [(net, opening)]) of one SRAM. Rectangles are in master coordinates.

    sram: nets {terminal: net}, pins {terminal: rects}, wires and vias {net: rects}, obs rects, height, dbu
    expect: nets {terminal: net}, columns [left array, band, right array]
    """
    want = expect["nets"]
    errors = [f"{t} is on net {sram['nets'].get(t)}, expected {want[t]}"
              for t in TERMINALS if sram["nets"].get(t) != want[t]]
    errors += [f"{t} has no {LAYER} pin" for t in TERMINALS if not sram["pins"].get(t)]
    if want["VDD!"] != want["VDDARRAY!"]:
        errors.append("VDD! and VDDARRAY! share columns and need the same net")
    if errors:
        return errors, []

    power, ground = {}, {}
    for t in TERMINALS:
        for x0, y0, x1, y1 in sram["pins"][t]:
            (ground if t == "VSS!" else power).setdefault((x0, x1), []).append((y0, y1, t))
    # The band between the two bit-cell arrays has full-height VDD! columns.
    band = [(x0 + x1) // 2 for x0, y0, x1, y1 in sram["pins"]["VDD!"] if y1 - y0 >= 0.9 * sram["height"]]
    if not band:
        return ["no full-height VDD! column between the arrays"], []
    margin = BAND_MARGIN_UM * sram["dbu"]

    openings = []
    for net, other, columns in ((want["VDD!"], want["VSS!"], power), (want["VSS!"], want["VDD!"], ground)):
        count = [0, 0, 0]
        for x, pins in sorted(columns.items()):
            pins.sort()
            if subtract((x[0], pins[0][0], x[1], max(p[1] for p in pins)), sram["wires"].get(net, [])):
                continue
            at = (x[0] + x[1]) // 2
            count[0 if at < min(band) - margin else 1 if at <= max(band) + margin else 2] += 1
            for low, high in zip(pins, pins[1:]):
                gap = (x[0], low[1], x[1], high[0])
                for c in filter(None, (clip(o, gap) for o in sram["obs"])):
                    openings.append((net, c))
                    errors += [f"{other} metal {r} meets the {net} opening {c}"
                               for r in sram["wires"].get(other, []) + sram["vias"].get(other, [])
                               if r[0] <= c[2] and r[2] >= c[0] and r[1] <= c[3] and r[3] >= c[1]]
        if any(have < need for have, need in zip(count, expect["columns"])):
            errors.append(f"{net} supplies {count} pin columns (left array, band, right array), "
                          f"expected {expect['columns']}")
    return errors, openings


def rects(owner, boxes):
    """{layer name: [rect]}"""
    out = {}
    for b in boxes:
        if b.getTechLayer() is None:
            raise SystemExit(f"{owner}: via shape in the abstract is not supported")
        out.setdefault(b.getTechLayer().getName(), []).append((b.xMin(), b.yMin(), b.xMax(), b.yMax()))
    return out


def flip(inst, r, to_tile):
    """Rectangle from tile to master coordinates, or back."""
    box, h = inst.getBBox(), inst.getMaster().getHeight()
    x, y = (box.xMin(), box.yMin()) if to_tile else (-box.xMin(), -box.yMin())
    if to_tile and inst.getOrient() == "MX":
        r = (r[0], h - r[3], r[2], h - r[1])
    r = (r[0] + x, r[1] + y, r[2] + x, r[3] + y)
    if not to_tile and inst.getOrient() == "MX":
        r = (r[0], h - r[3], r[2], h - r[1])
    return r


def on_layer(box):
    via = box.getTechVia() or box.getBlockVia()
    return LAYER in (via.getBottomLayer().getName(), via.getTopLayer().getName())


def read_sram(inst):
    if inst.getOrient() not in ("R0", "MX"):
        raise SystemExit(f"{inst.getName()}: orientation {inst.getOrient()} is not supported")
    nets, pins, wires, vias = {}, {}, {}, {}
    for it in inst.getITerms():
        name, net = it.getMTerm().getName(), it.getNet()
        if name not in TERMINALS:
            continue
        nets[name] = net and net.getName()
        for mpin in it.getMTerm().getMPins():
            pins.setdefault(name, []).extend(rects(name, mpin.getGeometry()).get(LAYER, []))
        if net and net.getName() not in wires:
            shapes = [w for sw in net.getSWires() for w in sw.getWires()]
            wires[net.getName()] = [flip(inst, r, False) for r in rects(
                name, [w for w in shapes if w.getTechLayer() is not None]).get(LAYER, [])]
            vias[net.getName()] = [flip(inst, (w.xMin(), w.yMin(), w.xMax(), w.yMax()), False)
                                   for w in shapes if w.getTechLayer() is None and on_layer(w)]
    master = inst.getMaster()
    return {"nets": nets, "pins": pins, "wires": wires, "vias": vias,
            "obs": rects(master.getName(), master.getObstructions()).get(LAYER, []),
            "height": master.getHeight(), "dbu": inst.getBlock().getDefUnits()}


def swap_to_copy(odb, inst, holes):
    """Same master under the same name (it links the macro to its liberty cell), with the holes."""
    master = inst.getMaster()
    lib = odb.dbLib_create(inst.getBlock().getDb(), f"irview_{inst.getName()}", inst.getBlock().getTech())
    new = odb.dbMaster_create(lib, master.getName())
    new.setType(master.getType())
    new.setWidth(master.getWidth())
    new.setHeight(master.getHeight())
    new.setOrigin(*master.getOrigin())
    if master.getSymmetryX():
        new.setSymmetryX()
    if master.getSymmetryY():
        new.setSymmetryY()
    for mt in master.getMTerms():
        term = odb.dbMTerm_create(new, mt.getName(), mt.getIoType(), mt.getSigType())
        for mpin in mt.getMPins():
            pin = odb.dbMPin_create(term)
            for b in mpin.getGeometry():
                odb.dbBox_create(pin, b.getTechLayer(), b.xMin(), b.yMin(), b.xMax(), b.yMax())
    for b in master.getObstructions():
        r = (b.xMin(), b.yMin(), b.xMax(), b.yMax())
        for part in subtract(r, holes) if b.getTechLayer().getName() == LAYER else [r]:
            odb.dbBox_create(new, b.getTechLayer(), *part)
    new.setFrozen()

    def view():
        box = inst.getBBox()
        return ({i.getMTerm().getName(): i.getNet() and i.getNet().getName() for i in inst.getITerms()},
                (box.xMin(), box.yMin(), box.xMax(), box.yMax()))
    before = view()
    if not inst.swapMaster(new) or view() != before:
        raise SystemExit(f"{inst.getName()}: the analysis copy changed connections or placement")


def main():
    import odb

    ap = argparse.ArgumentParser()
    ap.add_argument("--expect", required=True)
    ap.add_argument("--openings", required=True)
    ap.add_argument("odb_in")
    ap.add_argument("odb_out")
    args = ap.parse_args()
    with open(args.expect) as f:
        expect = json.load(f)

    db = odb.dbDatabase.create()
    odb.read_db(db, args.odb_in)
    block = db.getChip().getBlock()
    macros = {i.getName(): i for i in block.getInsts() if i.getMaster().isBlock()}
    if not expect or set(macros) != set(expect):
        raise SystemExit(f"macros in the design: {sorted(macros)}, expected: {sorted(expect)}")

    report, failed = {}, False
    for name, inst in sorted(macros.items()):
        errors, openings = analyse(read_sram(inst), expect[name])
        for e in errors:
            print(f"[ERROR] {name}: {e}")
        failed = failed or bool(errors)
        print(f"[INFO] {name}: {len(openings)} openings in the {LAYER} obstruction")
        report[name] = {
            "master": inst.getMaster().getName(),
            "dbu_per_um": block.getDefUnits(),
            "openings": [{"net": n, "master": r, "tile": flip(inst, r, True)} for n, r in openings],
        }
        if not errors and openings:
            swap_to_copy(odb, inst, [r for _, r in openings])
    if failed:
        raise SystemExit("the SRAM power supply is not as configured")
    with open(args.openings, "w") as f:
        json.dump(report, f, indent=1)
    odb.write_db(db, args.odb_out)


if __name__ == "__main__":
    main()
