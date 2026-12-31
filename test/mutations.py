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


def evaluate(faults, seed, regs, rev):
    traces = {case.name: reference(case) for _, case in cases([seed], False)}
    with scratch() as clean:
        src = snapshot(clean, rev)
        sources = ["info.yaml", *project(src / "info.yaml")[1]]
        baseline = compile_rtl(clean, src, regs)
        for case in sorted({fault.case for fault in faults}):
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
    faults = core_faults()
    names = {fault.name for fault in faults}
    missing = (CORE_RULES if args.no_ports else CORE_RULES | PORT_RULES) - names
    if not faults or missing or len(names) != len(faults):
        sys.exit(f"incomplete or duplicate fault list: missing={sorted(missing)}")
    killed = 0
    for name, details in evaluate(faults, args.seed, args.regs, args.rev):
        if details:
            killed += 1
        print("DETECTED" if details else "SURVIVED", name, details or "", flush=True)
    print(f"detected={killed}/{len(faults)}")
    return int(killed != len(faults))


if __name__ == "__main__":
    sys.exit(main())
