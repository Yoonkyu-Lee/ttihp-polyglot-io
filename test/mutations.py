"""Inject one RTL defect per build. Count mismatches and explicit SRAM assertions separately."""

import argparse
import os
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
        before, after = self.before, self.after
        # The port revision applies OD to the arbitrated drive/level buses.
        if self.name in ("open_drain", "od.release") and "port_drive" in text:
            before, after = (s.replace("drive[", "d[").replace("level[", "v[")
                             for s in (before, after))
        if not before or before == after or text.count(before) != 1:
            raise ValueError(f"{self.name}: expected exactly one distinct edit in {self.file}")
        src.write_text(text.replace(before, after), encoding="utf8")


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
        change("loader.first", "wire strobe = load & ui1",
               "reg was_reset; always @(posedge clk) was_reset <= rst;\n"
               "  wire strobe = load & ~was_reset & ui1", "loader_1_rise_0_1", "loader.v"),
        change("loader.history", "ui1_prev <= ui1;", "ui1_prev <= ~rst & ui1;",
               "loader_1_rise_-1_0", "loader.v"),
        change("loader.mode", "wire strobe = load & ui1", "wire strobe = load & ui7 & ui1",
               "loader_1_rise_2_0", "loader.v"),
    ]


def port_faults():
    def f(name, case, before, after, file="port.v"):
        return Fault(name, case, file, before, after)

    return [
        f("CFG", "rx_config", "set_rx | set_rper | set_ctl", "set_rx | set_tper | set_ctl"),
        f("PUT", "races", "put & tx_on & ~abt & ~full", "put & ~abt & ~full"),
        f("SCHED", "races", "sched & tx_on & ~abt", "sched & ~abt"),
        f("GET", "words", "y3   = port_word;", "y3   = {1'b0, port_word[14:0]};", "core.v"),
        f("CLR", "gated", "clr_flags = clr & arg[3]", "clr_flags = clr & arg[2]"),
        f("gate_close", "gated", "closing = ~open & was_open", "closing = ~open"),
        f("gate_open", "gated", "open & ~set_ctl & ~rst", "open & ~rst"),
        f("tx_edge", "ports", "tx_edge[1] | cur", "(&tx_edge) | cur"),
        f("tx_expire", "tx_period", "active & timer == 16'd0", "active & timer <= 16'd1"),
        f("tx_ask", "words", "left == 4'd0", "left <= 4'd1"),
        f("tx_back", "owed", "tx_change & ~tx_sel", "~tx_sel"),
        f("tx_load", "back", "(owed & ~back)", "owed"),
        f("tx_first", "words", "tx_msb ? buffer_len", "tx_msb ? buffer_len - 4'd1"),
        f("tx_empty", "clear_udf", "{udf, owed} <= 2'b11", "{udf, owed} <= 2'b01"),
        f("tx_shift", "words", "at + 4'd1", "at + 4'd2"),
        f("tx_countdown", "tx_period", "timer <= timer - 16'd1", "timer <= timer - 16'd2"),
        f("tx_back_clear", "expired_owed", "if (back) owed", "if (back & full) owed"),
        f("tx_scheduled", "races", "$signed(now - due) >= 16'sd0", "$signed(now - due) > 16'sd0"),
        f("tx_closed", "gated", "{active, owed} <= 2'b00", "active <= 1'b0"),
        f("tx_closing", "close_sched", "{full, scheduled, abt} <= 3'b001", "{full, abt} <= 2'b01"),
        f("rx_edge", "ports", "rx_edge[1] | cur", "(&rx_edge) | cur"),
        f("rx_start", "rx_period", "rper[15:1]", "rper[14:0]"),
        f("rx_sample", "periods", "running & rx_timer == 16'd0", "running & rx_timer <= 16'd1"),
        f("rx_first", "words", "count == 4'd0 ? 16'd0 : partial", "partial"),
        f("rx_stamp", "words", "(rx_ext & rx_sel)", "(rx_ext & rx_sel & count == 0)"),
        f("rx_false", "false", "if (false_start) running", "if (false_start & count != 0) running"),
        f("rx_bit", "words", "bit_in = cur[rx_data]", "bit_in = was[rx_data]"),
        f("rx_complete", "words", "if (count == rx_len)", "if (count[2:0] == rx_len[2:0])"),
        f("rx_drop", "overflow", "if (rx_full & ~get)", "if (rx_full & ~get & ~clr_flags)"),
        f("rx_buffer", "words", "word    <= joined;", "word    <= so_far;"),
        f("rx_countdown", "periods", "rx_timer <= rx_timer - 16'd1", "rx_timer <= rx_timer - 16'd2"),
        f("rx_closed", "rx_gate", "running <= 1'b0;\n      count   <= 4'd0;",
          "running <= 1'b0;\n      count   <= count;"),
        # Same clock: only one side of each handshake or priority is changed.
        f("put_delayed", "tx_period", "tx_on & open & full & (ask", "tx_on & open & (full | put) & (ask"),
        f("put_stall", "stall", "put & tx_on & ~abt & full)", "put & tx_on & ~abt & full & ~load)"),
        f("get_empty", "get", "get & ~rx_full)", "get & ~rx_full & ~sample)"),
        f("get_full", "get", "if (rx_full & ~get)", "if (rx_full)"),
        f("close_put", "close_put", "{full, scheduled, abt} <= 3'b001",
          "{full, scheduled, abt} <= {put, 2'b01}"),
        f("close_put_full", "close_put_full", "put & tx_on & ~abt & full)",
          "put & tx_on & ~abt & full & ~closing)"),
        f("close_sched", "close_sched", "{full, scheduled, abt} <= 3'b001",
          "{full, scheduled, abt} <= {1'b0, sched, 1'b1}"),
        f("replace_due", "schedule", "fire      = scheduled & open", "fire      = scheduled & ~sched & open"),
        f("reset_shift", "shift_reset", "load | step) & ~tx_reset", "load | step) & (~tx_reset | step)"),
        f("reset_due", "due_reset", "load | step) & ~tx_reset", "load | step) & (~tx_reset | fire)"),
        f("reset_sample", "reset_rx", "else if (~rx_reset & (start", "else if ((start"),
        f("reset_close", "close_tx", "5'd0, closing & ~set_ctl", "5'd0, 1'b0"),
        f("ctl_close", "close_ctl", "5'd0, closing & ~set_ctl", "5'd0, closing"),
        f("closed_reset", "closed_reset", "free  = ~open |", "free  = (~open & ~tx_reset) |"),
        f("clear_udf", "clear_udf", "{udf, owed} <= 2'b11", "{udf, owed} <= {~clr_flags, 1'b1}"),
        f("clear_ovf", "overflow", "ovf <= 1'b1;", "ovf <= ~clr_flags;"),
        f("clear_abt", "close_clear", "{full, scheduled, abt} <= 3'b001",
          "{full, scheduled, abt} <= {2'b00, ~clr_flags}"),
        f("clear_reset_tx", "combined_11", "set_ctl | (clr & arg[1])", "set_ctl | (clr & arg[1] & ~arg[3])"),
        f("clear_reset_rx", "combined_13", "set_ctl | (clr & arg[2])", "set_ctl | (clr & arg[2] & ~arg[3])"),
        f("timer.tx_byte", "periods", "if (set_tper) tper <= b;", "if (set_tper) tper <= b[7:0];"),
        f("timer.tx_12", "periods", "if (set_tper) tper <= b;", "if (set_tper) tper <= b[11:0];"),
        f("timer.rx_byte", "periods", "if (set_rper) rper <= b;", "if (set_rper) rper <= b[7:0];"),
        f("timer.rx_12", "periods", "if (set_rper) rper <= b;", "if (set_rper) rper <= b[11:0];"),
        f("timer.rx_reload", "periods", "rx_timer <= rper;", "rx_timer <= rper - 1;"),
        f("timer.tx_reload", "periods", "timer   <= tper;", "timer   <= tper - 1;"),
        f("timer.schedule_wrap", "wrap", "$signed(now - due) >= 16'sd0", "now >= due"),
        f("timer.schedule_clear", "races", "if (fire) scheduled", "if (fire & ~step) scheduled"),
        f("length.tx", "words", "buffer_len <= arg;", "buffer_len <= arg[2:0];"),
        f("length.tx_last", "words", "left  <= left - 4'd1", "left  <= left - 4'd2"),
        f("length.rx", "words", "count    <= count + 4'd1", "count    <= (count + 4'd1) & 4'd7"),
        f("edge.early", "early", "~tx_ext | tx_early", "~tx_ext | (tx_early & ~tx_ext)"),
        f("edge.rx_gate", "rx_config", "rx_on & open & rx_change", "rx_on & rx_change"),
        f("edge.tx_msb", "words", "tx_msb ? at - 4'd1", "tx_msb ? at + 4'd1"),
        f("edge.rx_msb", "words", "joined = rx_msb ?", "joined = tx_early ?"),
        f("gate.polarity", "gated", "cur[gate] == gate_level", "cur[gate] == 1'b1"),
        f("gate.release", "gated", "free  = ~open |", "free  = closing |"),
        f("gate.closed_word", "closed", "put & tx_on & ~abt & ~full", "put & tx_on & open & ~abt & ~full"),
        f("gate.aborted_put", "close_put", "put & tx_on & ~abt & ~full", "put & tx_on & ~full"),
        f("gate.aborted_sched", "close_sched", "sched & tx_on & ~abt", "sched & tx_on"),
        f("ownership.priority", "owners", "p = 3; p >= 0; p = p - 1", "p = 0; p < 4; p = p + 1", "pins.v"),
        f("ownership.off", "off_close", "own = port_on[p] ?", "own = (port_on[p] | port_free[p]) ?", "pins.v"),
        f("ownership.thread", "owners", "d | own : d & ~own", "d | own : d", "pins.v"),
        f("arbitration.release_reset", "races", "fire & value[1] & ~tx_reset", "fire & value[1]"),
        f("arbitration.release_shift", "races", "fire ? ~value[1] : load | step",
          "(fire & ~value[1]) | load | step"),
        f("arbitration.v", "races", "value     <= arg[1:0];", "value     <= arg[2:1];"),
        f("arbitration.reserved", "races", " & arg[1:0] != 2'd3", ""),
        f("arbitration.replace", "schedule", "if (sched & tx_on", "if (sched & ~scheduled & tx_on"),
        f("flag.txe", "races", "rx_full, ~full", "rx_full, ~(active | full)"),
        f("flag.busy", "gated", "active | full | scheduled", "active | scheduled"),
        f("flag.load_full", "words", "{active, full, owed} <= 3'b100", "{active, owed} <= 2'b10"),
        f("flag.udf_timer", "races", "if (tx_ext) {udf, owed}", "if (tx_on) {udf, owed}"),
        f("reset.stamp", "rx_config", "if (rst) stamp", "if (rst | rx_reset) stamp"),
        f("reset.rx_ctl", "rx_config", "set_rx | set_rper | set_ctl", "set_rx | set_rper"),
        f("reset.rx_rx", "rx_config", "set_rx | set_rper | set_ctl", "set_rper | set_ctl"),
        f("reset.rx_rper", "rx_config", "set_rx | set_rper | set_ctl", "set_rx | set_ctl"),
        f("reset.rx_tx", "rx_config", "set_rx | set_rper | set_ctl", "set_rx | set_rper | set_ctl | set_tx"),
        f("reset.tper", "port_restart", "tper <= 16'd0;", "tper <= tper;"),
        f("reset.rper", "port_restart", "rper <= 16'd0;", "rper <= rper;"),
        f("reset.tx_enable", "port_restart", "tx_early} <= 11'd0;", "tx_early} <= {tx_on, 10'd0};"),
        f("reset.rx_enable", "port_restart", "rx_data} <= 15'd0;", "rx_data} <= {rx_on, 14'd0};"),
        f("reset.ctl", "port_restart", "gate} <= 16'd0;", "gate} <= {4'd0, out, 7'd0};"),
    ]


# docs/isa.md Reset and loading (aee6c8d). Still run each edit. A visible
# effect would disprove the classification and must fail the campaign.
EQUIVALENT = {
    "reset.write": "An extra LOGIC write during reset affects only an undefined register.",
    "reset.drain": "Dropping pending writeback under reset affects only undefined registers.",
}


def coincidence_faults():
    return [
        Fault("reset.store", "rst_ST_0_0", "core.v", "data_we   = op3 == ST;",
              "data_we   = run[2] & ir3[31:28] == ST;"),
        Fault("reset.write", "rst_MOV_3_0", "core.v", "wen4 <= wen3;",
              "wen4 <= wen3 | (rst & run[2] & ir3[31:28] == LOGIC);"),
        Fault("reset.drain", "rst_MOV_3_1", "core.v", "if (wen5) rf", "if (wen5 & ~rst) rf"),
        Fault("sched.pause", "sched_bits", "port.v", "else if (active) timer",
              "else if (active & ~fire) timer"),
        Fault("sched.restart", "sched_bits", "port.v", "else if (active) timer <= timer - 16'd1;",
              "else if (active) timer <= fire ? tper : timer - 16'd1;"),
        Fault("sched.msb", "sched_bits", "port.v", "tx_msb ? at - 4'd1",
              "tx_msb ? at - {3'd0, ~fire}"),
        Fault("open.sample", "open_rx", "port.v", "rx_ext ? rx_sel :", "rx_ext ? rx_sel & was_open :"),
        Fault("open.start", "open_rx", "port.v", "rx_sel & ~rx_ext & ~running",
              "rx_sel & was_open & ~rx_ext & ~running"),
        Fault("open.stamp", "open_rx", "port.v", "else if (~rx_reset & (start",
              "else if (was_open & ~rx_reset & (start"),
    ]


def address_faults():
    sticky = ("reg wrapped; always @(posedge clk) if (rst) wrapped <= 1'b0; "
              "else if (strobe & (&count)) wrapped <= 1'b1;\n  ")
    return [
        Fault("pc.register_page", "pages", "core.v", "? a3[9:0] : ir3[9:0]",
              "? {pc3[9:8], a3[7:0]} : ir3[9:0]"),
        Fault("pc.thread_page", "pages", "core.v", "? a3[9:0] : ir3[9:0]",
              "? {t3, a3[7:0]} : ir3[9:0]"),
        Fault("pc.branch_page", "branches", "core.v", "? a3[9:0] : ir3[9:0]",
              "? a3[9:0] : op3 == BRANCH ? {pc3[9:8], ir3[7:0]} : ir3[9:0]"),
        Fault("pc.link_destination", "pages", "core.v", "{6'd0, next3}",
              "{6'd0, ir3[18] ? next3[9:8] : a3[9:8], next3[7:0]}"),
        Fault("pc.link_byte", "pages", "core.v", "{6'd0, next3}", "{8'd0, next3[7:0]}"),
        Fault("loader.wrap_data", "serial", "loader.v", "assign data_we = last & count[15];",
              sticky + "assign data_we = last & (count[15] | wrapped);"),
        Fault("loader.data_zero", "serial", "loader.v", "assign data_we = last & count[15];",
              "assign data_we = last & count[15] & (|addr);"),
        Fault("loader.high_first", "serial_high", "loader.v", "assign prog_we = last & ~count[15];",
              "assign prog_we = last & ~count[15] & (~ui7 | (|addr));"),
        Fault("loader.high_last", "serial_high", "loader.v", "assign data_we = last & count[15];",
              "assign data_we = last & count[15] & ~(ui7 & (&addr));"),
        Fault("loader.mode_edge", "serial_toggle", "loader.v", "wire strobe = load & ui1",
              "reg mode_prev; always @(posedge clk) mode_prev <= ui7;\n"
              "  wire strobe = load & (ui7 == mode_prev) & ui1"),
    ]


def ownership_faults():
    return [
        *[Fault("ownership.thread"+str(t), "guard", "pins.v", "own = port_on[p] ?",
                f"own = port_on[p] & (p != {t} | port_drive[p] | ~(|drive)) ?") for t in range(4)],
        Fault("ownership.mask", "guard", "pins.v", "own = port_on[p] ?",
              "own = port_on[p] & (port_drive[p] | (drive & (drive-1'b1)) == 0) ?"),
        Fault("ownership.release", "guard", "pins.v", "f | own[7:0] : f & ~own[7:0]",
              "f | own[7:0] : f & ~own[7:0] | (free & 8'h0f)"),
    ]


def config_faults():
    return [
        Fault("od.early", "config", "pins.v", "d[7:0] & v[7:0] & od",
              "d[7:0] & v[7:0] & (od_set ? ((od & ~od_mask) | (od_value & od_mask)) : od)"),
        *[Fault(f"filter.early_{bank}", "config", "inputs.v", "count >= len ?",
                f"count >= (set[{bank}] & (i / 8 == {bank}) & set_mask[i % 8] ? set_len : len) ?")
          for bank in (0, 1)],
    ]


def safety_faults(no_ports=False):
    """Pins / Open drain and Reset and loading, including the last live write."""
    last = "(count[4:0] == 5'd31) & ~rst"
    level = "v[7:0] & d[7:0] & ~od"
    faults = [
        Fault("reset.clock_only", "reset_stopped", "pins.v", "posedge clk or negedge rst_n", "posedge clk"),
        Fault("reset.pad_delay", "reset_between", "project.v", ".rst_n(rst_n)", ".rst_n(~rst)"),
        Fault("reset.high_bit", "reset_stopped", "pins.v", "if (!rst_n) uio_oe <= 8'h00;",
              "if (!rst_n) uio_oe <= uio_oe & 8'h80;"),
        Fault("reset.release", "reset_between", "pins.v", "else if (rst) uio_oe <= 8'h00;",
              "else if (rst) uio_oe <= 8'h80;"),
        Fault("od.level", "od_out", "pins.v", level, "v[7:0] & d[7:0]"),
        Fault("od.retain_high", "od_wait", "pins.v", "uio_out & ~d[7:0]",
              "uio_out & ~(d[7:0] & ~(od & v[7:0]))"),
        Fault("loader.reset_program", "rst_load_program_0", "loader.v", last,
              "(count[4:0] == 5'd31) & (~rst | ~count[15])"),
        Fault("loader.reset_data", "rst_load_data_0", "loader.v", last,
              "(count[4:0] == 5'd31) & (~rst | count[15])"),
        Fault("loader.early_program", "rst_load_program_1", "project.v",
              ".A_WEN(load_prog)", ".A_WEN(load_prog & rst_sync[0])"),
        Fault("loader.early_data", "rst_load_data_1", "project.v",
              ".A_WEN(load_data | data_we)", ".A_WEN((load_data & rst_sync[0]) | data_we)"),
        Fault("reset.early_store", "rst_ST_3_1", "project.v",
              ".A_WEN(load_data | data_we)", ".A_WEN(load_data | (data_we & rst_sync[0]))"),
    ]
    if not no_ports:
        faults += [
            Fault("od.port_level", "od_shift", "pins.v", level,
                  "v[7:0] & d[7:0] & (~od | {8{|port_drive}})"),
            Fault("od.mask_msb", "od_sched", "pins.v", level,
                  "v[7:0] & d[7:0] & {1'b1, ~od[6:0]}"),
        ]
    return faults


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
    parser.add_argument("--auto", action="store_true", help="generate single-site edits from RTL at --rev")
    parser.add_argument("--auto-file", action="append", help="limit edits to this RTL file, repeatable")
    parser.add_argument("--jobs", type=int, default=min(os.cpu_count() or 1, 10))
    args = parser.parse_args(argv)
    if args.auto_file and not args.auto:
        parser.error("--auto-file requires --auto")
    if args.auto:
        if args.no_ports or args.jobs < 1:
            parser.error("--auto requires a positive worker count and the full RTL")
        from auto_mutations import campaign
        return campaign(args.rev, args.seed, args.regs, args.jobs, args.auto_file)
    faults = core_faults() + boundary_faults() + address_faults() + safety_faults(args.no_ports)
    faults += [f for f in coincidence_faults() if not args.no_ports or f.file == "core.v"]
    if not args.no_ports:
        faults += port_faults() + ownership_faults() + config_faults()
    try:
        validate(faults, args.no_ports)
    except ValueError as error:
        sys.exit(str(error))
    survivors, equivalents, unexpected = [], [], []
    for name, details in evaluate(faults, args.seed, args.regs, args.rev, args.no_ports):
        if name in EQUIVALENT:
            if details:
                unexpected.append(name)
                print("UNEXPECTED MISMATCH", name, details, flush=True)
            else:
                equivalents.append(name)
                print("EQUIVALENT", name, EQUIVALENT[name], flush=True)
            continue
        if not details:
            survivors.append(name)
        print("DETECTED" if details else "SURVIVED", name, details or "", flush=True)
    distinguishable = len(faults)-len(equivalents)-len(unexpected)
    print(f"detected={distinguishable-len(survivors)}/{distinguishable} equivalent={len(equivalents)} "
          f"survived={survivors} unexpected={unexpected}")
    return int(bool(survivors or unexpected) or not distinguishable)


if __name__ == "__main__":
    sys.exit(main())
