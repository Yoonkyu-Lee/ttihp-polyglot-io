/*
 * Copyright (c) 2026 Yoonkyu Lee
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none
`timescale 1ns / 1ps

// Four threads take turns in one pipeline, one instruction each per 4 clocks.
// The digit at the end of a name counts clocks from the one that has the fetch
// address on pc0. The instruction takes effect in clock 3; clock 4 is clock 0 of
// the thread's next instruction.
module core (
    input  wire        clk,
    input  wire        rst,
    input  wire        load,      // keep the threads stopped
    input  wire [15:0] now,
    input  wire [23:0] pin,

    output wire [9:0]  pc0,
    input  wire [31:0] prog1,

    output wire [9:0]  data_addr,
    output wire        data_re,
    output wire        data_we,
    output wire [15:0] data_out,
    input  wire [15:0] data4,

    // Pin writes: bit k is pin index 8 + k
    output reg  [15:0] drive,
    output reg  [15:0] level,
    output reg  [7:0]  free,

    output wire [2:0]  cfg,       // write configuration word 0-2
    output wire [15:0] value,

    // Port of the thread that executes in this clock
    output wire [1:0]  thread,
    output wire [8:0]  port_op,   // CLR GET SCHED PUT, CFG RPER TPER CTL RX TX
    output wire [3:0]  port_arg,
    input  wire        port_again,
    input  wire [5:0]  port_flags,
    input  wire [15:0] port_word,
    input  wire [15:0] port_stamp
);
  localparam [3:0] ARITH = 4'd0, LOGIC = 4'd1, CRC = 4'd2, LD = 4'd3, ST = 4'd4, IN = 4'd5,
                   OUT = 4'd6, BRANCH = 4'd7, JMP = 4'd8, WAIT = 4'd9, PORT = 4'd10, NONE = 4'd15;

  // After reset, bit k is 1 from clock k + 1 on.
  reg [3:0] run;
  always @(posedge clk)
    if (rst | load) run <= 4'd0;
    else run <= {run[2:0], 1'b1};

  // Thread t is in clock 0 when now[1:0] is t.
  wire [1:0] t2 = now[1:0] - 2'd2;
  wire [1:0] t3 = now[1:0] - 2'd3;
  wire [1:0] t5 = now[1:0] - 2'd1;

  // Clocks 0 and 1: fetch
  reg [9:0]  pc1, pc2, pc3, pc4;
  reg [31:0] ir2, ir3;
  assign pc0 = run[3] ? pc4 : {now[1:0], 8'd0};
  always @(posedge clk) begin
    pc1 <= pc0;
    pc2 <= pc1;
    pc3 <= pc2;
    ir2 <= prog1;
    ir3 <= ir2;
  end

  // Clock 2: read the registers. Whatever can look at TIME gets r7 as b.
  reg  [15:0] rf [0:31];
  reg  [15:0] a3, b3;
  wire [3:0]  op2   = ir2[31:28];
  wire        time2 = op2 == WAIT | (op2 == BRANCH & ir2[27:25] == 3'd6);
  wire        imm2  = ir2[18] & ~time2 & op2 != ST;
  always @(posedge clk) begin
    a3 <= rf[{t2, ir2[24:22]}];
    if (!imm2) b3 <= rf[{t2, time2 ? 3'd7 : ir2[21:19]}];
    else b3 <= op2 == BRANCH ? {8'd0, ir2[17:10]} : ir2[15:0];
  end

  // Clock 3: execute
  wire [3:0]  op3   = run[2] & ~rst ? ir3[31:28] : NONE;
  wire [1:0]  fn3   = ir3[17:16];
  wire [9:0]  next3 = pc3 + 10'd1;

  wire        time3 = $signed(now - b3) >= 16'sd0;
  wire [31:0] index = {port_flags, 1'b1, time3, pin};
  wire        hit3  = index[ir3[21:17]] == ir3[16];

  reg  [5:0]  cancel [0:3];
  wire        cancel3 = op3 == WAIT & ir3[10] & index[cancel[t3][4:0]] == cancel[t3][5];
  wire        act3    = op3 == WAIT & hit3 & ~cancel3;
  wire [2:0]  act     = ir3[27:25];
  wire        act_pin = index[ir3[15:11]];

  wire [3:0]  arg3 = ir3[25:22];
  wire [3:0]  sub3 = op3 == PORT ? 4'd1 << fn3 : 4'd0;
  wire [8:0]  cfg3 = sub3[0] ? 9'd1 << arg3 : 9'd0;
  wire        get3 = sub3[3] & ~arg3[0];
  assign cfg      = cfg3[2:0];
  assign value    = b3;
  assign thread   = t3;
  assign port_op  = {sub3[3] & arg3[0], get3, sub3[2:1], cfg3[8:4]};
  assign port_arg = arg3;
  integer t;
  always @(posedge clk)
    if (rst) for (t = 0; t < 4; t = t + 1) cancel[t] <= 6'd0;
    else if (cfg3[3]) cancel[t3] <= b3[5:0];

  assign data_addr = a3[9:0] + ir3[9:0];
  assign data_re   = op3 == LD;
  assign data_we   = op3 == ST;
  assign data_out  = b3;

  // Register result
  wire [15:0] reversed;
  genvar i;
  generate
    for (i = 0; i < 16; i = i + 1) begin : reverse
      assign reversed[i] = b3[15-i];
    end
  endgenerate
  reg  [15:0] y3;
  reg         wen3;
  always @* begin
    y3   = 16'd0;
    wen3 = 1'b1;
    case (op3)
      ARITH:
        case (fn3)
          2'd0: y3 = a3 + b3;
          2'd1: y3 = a3 - b3;
          2'd2: y3 = a3 & b3;
          default: y3 = a3 | b3;
        endcase
      LOGIC:
        case (fn3)
          2'd0: y3 = a3 ^ b3;
          2'd1: y3 = b3;
          2'd2: y3 = a3 << b3[3:0];
          default: y3 = a3 >> b3[3:0];
        endcase
      CRC:
        case (fn3)
          2'd0: y3 = {a3[14:0], 1'b0} ^ (a3[15] ? b3 : 16'd0);
          2'd1: y3 = {1'b0, a3[15:1]} ^ (a3[0] ? b3 : 16'd0);
          2'd2: y3 = reversed;
          default: wen3 = 1'b0;
        endcase
      LD: ;                       // the word arrives in clock 4
      IN:
        case (ir3[2:0])
          3'd0: y3 = pin[15:0];
          3'd1: y3 = {8'd0, pin[23:16]};
          3'd2: y3 = now;
          3'd3: y3 = port_stamp;
          3'd4: y3 = {8'd0, index[31:26], 2'd0};
          3'd5: y3 = {14'd0, t3};
          default: wen3 = 1'b0;
        endcase
      JMP: begin
        y3   = {6'd0, next3};
        wen3 = ir3[17];
      end
      WAIT: begin
        case (act)
          3'd1: y3 = {a3[14:0], act_pin};
          3'd2: y3 = {act_pin, a3[15:1]};
          3'd6: y3 = {a3[14:0], 1'b0};
          default: y3 = {1'b0, a3[15:1]};
        endcase
        wen3 = act3 & (act == 3'd1 | act == 3'd2 | act == 3'd6 | act == 3'd7);
      end
      PORT: begin
        y3   = port_word;
        wen3 = get3 & ~port_again;
      end
      default: wen3 = 1'b0;
    endcase
  end

  // Pin writes
  wire [15:0] act_bit = 16'd1 << (ir3[15:11] - 5'd8);  // 0 when the index is not 8-23
  always @* begin
    drive = 16'd0;
    free  = 8'd0;
    level = {a3[7:0], a3[7:0]};
    if (op3 == OUT)
      case (ir3[1:0])
        2'd0: drive[7:0] = ir3[15:8];
        2'd1: drive[15:8] = ir3[15:8];
        2'd2: free = ir3[15:8];
        default: ;
      endcase
    else begin
      level = {16{act == 3'd4 | (act == 3'd6 & a3[15]) | (act == 3'd7 & a3[0])}};
      if (act3 & act == 3'd5) free = act_bit[7:0];
      else if (act3 & act >= 3'd3) drive = act_bit;
    end
  end

  // Next address
  reg cond3;
  always @*
    case (ir3[27:25])
      3'd0: cond3 = a3 == b3;
      3'd1: cond3 = a3 != b3;
      3'd2: cond3 = a3 < b3;
      3'd3: cond3 = a3 >= b3;
      3'd4: cond3 = (a3 & b3) != 16'd0;
      3'd5: cond3 = (a3 & b3) == 16'd0;
      3'd6: cond3 = hit3;
      default: cond3 = 1'b0;
    endcase
  wire again3 = (op3 == WAIT & ~hit3 & ~cancel3) | port_again;
  wire jump3  = op3 == JMP | cancel3 | (op3 == BRANCH & cond3);
  always @(posedge clk)
    if (again3) pc4 <= pc3;
    else if (!jump3) pc4 <= next3;
    else pc4 <= op3 == JMP & ~ir3[18] ? a3[9:0] : ir3[9:0];

  // Clocks 4 and 5: write back
  reg [15:0] y4, y5;
  reg [2:0]  rd4, rd5;
  reg        wen4, wen5, ld4;
  always @(posedge clk) begin
    y4   <= y3;
    rd4  <= op3 == WAIT ? ir3[24:22] : ir3[27:25];
    ld4  <= op3 == LD;
    wen4 <= wen3;
    y5   <= ld4 ? data4 : y4;
    rd5  <= rd4;
    wen5 <= wen4;
    if (wen5) rf[{t5, rd5}] <= y5;
  end
endmodule

`default_nettype wire
