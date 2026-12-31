"""Inject one RTL defect per isolated build. Only a model mismatch kills it."""

import argparse
from dataclasses import dataclass
from shutil import copyfile
import sys

from lockstep import Mismatch, REGS, cases, compile_rtl, project, reference, scratch, snapshot
from stimulus import ACT, ALU, COND

CORE_RULES = set(ALU + COND + ACT + ["LD", "ST", "IN", "OUT", "JMP"])
PORT_RULES = set("""
CFG PUT SCHED GET CLR gate_close gate_open
tx_edge tx_expire tx_ask tx_back tx_load tx_first tx_empty tx_shift tx_countdown
tx_back_clear tx_scheduled tx_closed tx_closing
rx_edge rx_start rx_sample rx_first rx_stamp rx_false rx_bit rx_complete rx_drop
rx_buffer rx_countdown rx_closed
put_delayed put_stall get_empty get_full close_put close_put_full close_sched
replace_due reset_shift reset_due reset_sample reset_close ctl_close closed_reset
clear_udf clear_ovf clear_abt clear_reset_tx clear_reset_rx
""".split())


@dataclass(frozen=True)
class Fault:
    name: str
    case: str
    file: str
    before: str
    after: str

    def edit(self, directory):
        src = directory / self.file
        text = src.read_text(encoding="utf8")
        if not self.before or self.before == self.after or text.count(self.before) != 1:
            raise ValueError(f"{self.name}: expected exactly one distinct edit in {self.file}")
        src.write_text(text.replace(self.before, self.after), encoding="utf8")


def core_faults():
    def fault(name, before, after, case="core", file="core.v"):
        return Fault(name, case, file, before, after)

    faults = []
    for name, expr in zip(ALU, [
        "a3 + b3", "a3 - b3", "a3 & b3", "a3 | b3", "a3 ^ b3", "b3",
        "a3 << b3[3:0]", "a3 >> b3[3:0]",
        "{a3[14:0], 1'b0} ^ (a3[15] ? b3 : 16'd0)",
        "{1'b0, a3[15:1]} ^ (a3[0] ? b3 : 16'd0)", "reversed",
    ], strict=True):
        faults.append(fault(name, f"y3 = {expr};", f"y3 = ({expr}) ^ 16'd1;"))
    for name, expr in zip(COND, ["a3 == b3", "a3 != b3", "a3 < b3", "a3 >= b3",
                                 "(a3 & b3) != 16'd0", "(a3 & b3) == 16'd0", "hit3"], strict=True):
        faults.append(fault(name, f"cond3 = {expr};", f"cond3 = !({expr});"))
    return faults + [
        fault("LD", "ld4  <= op3 == LD;", "ld4  <= 0;"),
        fault("ST", "data_we   = op3 == ST;", "data_we   = 0;"),
        fault("IN", "y3 = now;", "y3 = now + 1;"),
        fault("OUT", "drive[15:8] = ir3[15:8];", "drive[15:8] = 0;"),
        fault("JMP", "wen3 = ir3[17];", "wen3 = 0;"),
        fault("wait", "op3 == WAIT & ~hit3 & ~cancel3", "1'b0"),
        fault("shift_in_l", "a3[14:0], act_pin", "a3[14:0], ~act_pin", "actions"),
        fault("shift_in_r", "act_pin, a3[15:1]", "~act_pin, a3[15:1]", "actions"),
        fault("low", "act >= 3'd3", "act >= 3'd4", "actions"),
        fault("high", "act == 3'd4 |", "1'b0 |", "actions"),
        fault("release", "free = act_bit[7:0];", "free = 0;", "actions"),
        fault("shift_out_l", "3'd6 & a3[15]", "3'd6 & ~a3[15]", "actions"),
        fault("shift_out_r", "3'd7 & a3[0]", "3'd7 & ~a3[0]", "actions"),
        fault("CFG_CANCEL", "cancel[t3] <= b3[5:0]", "cancel[t3] <= 6'd0", "filter"),
        fault("filter", "count >= len", "count > len", "threshold", "inputs.v"),
        fault("open_drain", "level[7:0] & od", "level[7:0] & 8'd0", "filter", "pins.v"),
        fault("serial", "assign word    = {shift, ui0};",
              "assign word    = {shift, ~ui0};", "serial", "loader.v"),
    ]


# Keep the fault categories separate from the edit sites. A port or core
# suite missing a category must fail even when every listed edit was caught.
CORE_FAMILIES = set("alu branch memory decode time pc cancel wait filter od loader".split())
PORT_FAMILIES = set("timer length edge gate ownership arbitration flag reset".split())


def boundary_faults():
    def change(name, before, after, case="mixed", file="core.v"):
        return Fault(name, case, file, before, after)

    def compare(name, expr, changed):
        return change("branch."+name, f"cond3 = {expr};", f"cond3 = {changed};")

    def timing(name, expr):
        return change("time."+name, "$signed(now - b3) >= 16'sd0", expr, "time")

    def filt(name, before, after, case="filters"):
        return change("filter."+name, before, after, case, "inputs.v")

    def od(name, expr):
        return change("od."+name, "(od & ~od_mask) | (od_value & od_mask)", expr, "masks", "pins.v")

    return [
        change("alu.add_carry", "y3 = a3 + b3;",
               "y3 = {a3[15:8]+b3[15:8], a3[7:0]+b3[7:0]};"),
        change("alu.sub_borrow", "y3 = a3 - b3;",
               "y3 = {a3[15:8]-b3[15:8], a3[7:0]-b3[7:0]};"),
        change("alu.and_width", "y3 = a3 & b3;", "y3 = a3 & b3[14:0];"),
        change("alu.or_width", "y3 = a3 | b3;", "y3 = a3[14:0] | b3;"),
        change("alu.xor_width", "y3 = a3 ^ b3;", "y3 = a3 ^ b3[14:0];"),
        change("alu.mov_upper", "y3 = b3;", "y3 = {a3[15:8], b3[7:0]};"),
        change("alu.shl_width", "a3 << b3[3:0]", "a3 << b3[2:0]"),
        change("alu.shr_sign", "a3 >> b3[3:0]", "$signed(a3) >>> b3[3:0]"),
        change("alu.crcl_tap", "a3[15] ? b3", "a3[14] ? b3"),
        change("alu.crcr_tap", "a3[0] ? b3", "a3[1] ? b3"),
        change("alu.reverse_bytes", "b3[15-i]", "b3[(15-i)^8]"),
        change("alu.rd_width", "rd5  <= rd4;", "rd5  <= {1'b0, rd4[1:0]};"),
        change("alu.write_thread", "rf[{t5, rd5}]", "rf[{t5[0], t5[1], rd5}]"),
        compare("eq_width", "a3 == b3", "a3[14:0] == b3[14:0]"),
        compare("ne_width", "a3 != b3", "a3[7:0] != b3[7:0]"),
        compare("lt_signed", "a3 < b3", "$signed(a3) < $signed(b3)"),
        compare("ge_signed", "a3 >= b3", "$signed(a3) >= $signed(b3)"),
        compare("lt_equal", "a3 < b3", "a3 <= b3"),
        compare("ge_equal", "a3 >= b3", "a3 > b3"),
        compare("any_width", "(a3 & b3) != 16'd0", "|(a3[14:0] & b3[14:0])"),
        compare("none_width", "(a3 & b3) == 16'd0", "~|(a3[7:0] & b3[7:0])"),
        change("branch.imm_sign", "{8'd0, ir2[17:10]}", "{{8{ir2[17]}}, ir2[17:10]}"),
        change("branch.imm_width", "{8'd0, ir2[17:10]}", "{9'd0, ir2[16:10]}"),
        change("branch.rb", "3'd7 : ir2[21:19]", "3'd7 : (op2 == BRANCH ? ir2[24:22] : ir2[21:19])"),
        change("branch.imm_select", "ir2[18] & ~time2", "(ir2[18] | op2 == BRANCH) & ~time2"),
        change("memory.base", "a3[9:0] + ir3[9:0]", "a3[8:0] + ir3[9:0]"),
        change("memory.offset", "a3[9:0] + ir3[9:0]", "a3[9:0] + ir3[8:0]"),
        change("memory.store_rb", "~time2 & op2 != ST", "~time2"),
        change("memory.load_width", "ld4 ? data4 : y4", "ld4 ? data4[14:0] : y4"),
        change("decode.tid", "{14'd0, t3}", "{15'd0, t3[0]}", "core"),
        change("decode.uio", "y3 = pin[15:0];", "y3 = {pin[7:0], pin[15:8]};", "filters"),
        change("decode.reserved_in", "3'd5: y3 = {14'd0, t3};",
               "3'd5, 3'd6: y3 = {14'd0, t3};", "straight"),
        change("decode.reserved_cond", "default: cond3 = 1'b0;", "default: cond3 = hit3;", "straight"),
        change("decode.out_mask", "drive[15:8] = ir3[15:8];", "drive[15:8] = ir3[14:8];", "masks"),
        change("decode.rel_mask", "free = ir3[15:8];", "free = {ir3[15:9], 1'b0};", "masks"),
        timing("equal", "$signed(now - b3) > 16'sd0"),
        timing("half_range", "$signed(b3 - now) <= 16'sd0"),
        timing("absolute", "now >= b3"),
        timing("width", "((now - b3) & 16'h4000) == 0"),
        change("time.bpin_rb", "op2 == WAIT | (op2 == BRANCH & ir2[27:25] == 3'd6)",
               "op2 == WAIT", "time"),
        change("time.wait_imm", "ir2[18] & ~time2", "ir2[18] & (~time2 | op2 == WAIT)", "conditions"),
        change("pc.page", "pc3 + 10'd1", "{pc3[9:8], pc3[7:0] + 8'd1}", "straight"),
        change("pc.wrap", "pc3 + 10'd1", "pc3 == 1023 ? pc3 : pc3 + 10'd1", "straight"),
        change("pc.link_wrap", "{6'd0, next3}", "{6'd0, pc3} + 16'd1", "links"),
        change("pc.indirect", "? a3[9:0] : ir3[9:0]", "? a3[8:0] : ir3[9:0]", "flow"),
        change("pc.backward", "(op3 == BRANCH & cond3)",
               "(op3 == BRANCH & cond3 & ir3[9:0] > pc3)", "flow"),
        change("cancel.writer", "cancel[t3] <= b3[5:0]", "cancel[t3[0]] <= b3[5:0]", "controls"),
        change("cancel.reader", "index[cancel[t3][4:0]]", "index[cancel[t3 ^ 2'd1][4:0]]", "controls"),
        change("cancel.polarity", "== cancel[t3][5]", "== 1'b1", "controls"),
        change("cancel.reset", "cancel[t] <= 6'd0", "cancel[t] <= t == 3 ? cancel[t] : 6'd0", "controls"),
        change("cancel.priority", "act3    = op3 == WAIT & hit3 & ~cancel3;",
               "act3    = op3 == WAIT & hit3;", "controls"),
        change("cancel.width", "index[cancel[t3][4:0]]", "index[cancel[t3][3:0]]", "conditions"),
        change("wait.ui", "16'd1 << (ir3[15:11] - 5'd8)",
               "16'd1 << (ir3[15:11] < 8 ? ir3[15:11] : ir3[15:11] - 5'd8)", "conditions"),
        change("wait.flags", "16'd1 << (ir3[15:11] - 5'd8)",
               "16'd1 << (ir3[15:11] >= 24 ? ir3[13:11] : ir3[15:11] - 5'd8)", "conditions"),
        change("wait.release_uo", "free = act_bit[7:0];",
               "free = act_bit[7:0] | act_bit[15:8];", "conditions"),
        change("wait.shift_out", "3'd6 & a3[15]", "3'd6 & a3[14]", "core"),
        change("wait.index", "index[ir3[21:17]]", "index[ir3[20:17]]", "conditions"),
        change("wait.action", "act_pin = index[ir3[15:11]]", "act_pin = index[ir3[14:11]]", "time"),
        *[filt(f"length_{n}", "count >= len",
               f"count >= len || (len == {n} && count == {n-1})") for n in (1, 2, 3)],
        filt("resize", "count >= len", "count == len", "resize"),
        filt("clear_on_set", "count <= pin[i]", "count <= set[i / 8] ? 2'd0 : pin[i]", "resize"),
        filt("mask", "set[i / 8] & set_mask[i % 8]", "set[i / 8]"),
        filt("bank", "set[i / 8]", "set[0]"),
        filt("accumulate", "pin[i] == s[i] ? 2'd0", "pin[i] == s[i] ? (count < len ? count : 2'd0)"),
        filt("reset", "len   <= 2'd0;", "len   <= i < 8 ? 2'd0 : len;"),
        od("overwrite", "od_value"),
        od("preserve", "od_value & od_mask"),
        od("unselected", "(od & ~od_mask) | od_value"),
        od("sticky", "od | (od_value & od_mask)"),
        change("od.reset", "od      <= 8'h00;", "od      <= od;", "masks", "pins.v"),
        change("od.release", "~(drive[7:0] & level[7:0] & od)", "~(level[7:0] & od)", "masks", "pins.v"),
        change("loader.bit", "count[4:0] == 5'd31", "count[4:0] == 5'd30", "serial", "loader.v"),
        change("loader.wrap", "count <= count + 16'd1;",
               "count <= count == 65535 ? count : count + 16'd1;", "serial", "loader.v"),
    ]


def port_faults():
    # Filled with isolated edit sites after the port RTL baseline is available.
    return []


def validate(faults, no_ports):
    names = {fault.name for fault in faults}
    rules = CORE_RULES if no_ports else CORE_RULES | PORT_RULES
    required = CORE_FAMILIES if no_ports else CORE_FAMILIES | PORT_FAMILIES
    families = {name.split(".")[0] for name in names if "." in name}
    missing = (rules - names) | (required - families)
    if not faults or missing or len(names) != len(faults):
        raise ValueError(f"incomplete or duplicate fault list: missing={sorted(missing)}")


def evaluate(faults, seed, regs, rev, no_ports=False):
    needed = {fault.case for fault in faults}
    traces = {c.name: reference(c) for _, c in cases([seed], no_ports) if c.name in needed}
    if needed - traces.keys():
        raise ValueError(f"missing traces: {sorted(needed - traces.keys())}")
    with scratch() as clean:
        src = snapshot(clean, rev)
        sources = ["info.yaml", *project(src / "info.yaml")[1]]
        baseline = compile_rtl(clean, src, regs)
        for case in sorted(needed):
            traces[case].compare(baseline, f"baseline seed={seed} case={case}", regs)
        for fault in faults:
            with scratch() as work:
                for name in sources:
                    (work / name).parent.mkdir(parents=True, exist_ok=True)
                    copyfile(src / name, work / name)
                fault.edit(work)
                image = compile_rtl(work, work, regs)
                try:
                    traces[fault.case].compare(image, f"seed={seed} case={fault.case}", regs)
                except Mismatch as error:
                    yield fault.name, str(error)
                else:
                    yield fault.name, None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--regs", default=REGS)
    parser.add_argument("--rev", default="HEAD")
    parser.add_argument("--no-ports", action="store_true")
    args = parser.parse_args(argv)
    faults = core_faults() + boundary_faults()
    if not args.no_ports:
        faults += port_faults()
    try:
        validate(faults, args.no_ports)
    except ValueError as error:
        sys.exit(str(error))
    survivors = []
    for name, details in evaluate(faults, args.seed, args.regs, args.rev, args.no_ports):
        if not details:
            survivors.append(name)
        print("DETECTED" if details else "SURVIVED", name, details or "", flush=True)
    print(f"detected={len(faults)-len(survivors)}/{len(faults)} equivalent=0 survived={survivors}")
    return int(bool(survivors))


if __name__ == "__main__":
    sys.exit(main())
