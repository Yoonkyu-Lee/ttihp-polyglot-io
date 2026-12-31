/*
 * Copyright (c) 2026 Yoonkyu Lee
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none
`timescale 1ns / 1ps

// One serial port: a word buffer and a shifter in each direction. The clocked
// blocks follow the pseudo code of docs/isa.md line by line; a later line wins.
module port (
    input  wire        clk,
    input  wire        rst,
    input  wire [15:0] now,
    input  wire [23:0] pin,       // levels in this clock
    input  wire [23:0] prev,      // levels in the previous clock

    // What the port's thread executes in this clock
    input  wire [8:0]  op,        // CLR GET SCHED PUT, CFG RPER TPER CTL RX TX
    input  wire [3:0]  arg,
    input  wire [15:0] b,
    output wire        again,     // PUT or GET has to repeat
    output wire [5:0]  flags,     // pin indices 31-26
    output reg  [15:0] word,
    output reg  [15:0] stamp,

    // Output pin
    output reg         tx_on,
    output reg  [4:0]  out,
    output wire        drive,
    output wire        level,
    output wire        free
);
  wire clr, get, sched, put, set_rper, set_tper, set_ctl, set_rx, set_tx;
  assign {clr, get, sched, put, set_rper, set_tper, set_ctl, set_rx, set_tx} = op;
  wire tx_reset  = set_tx | set_tper | set_ctl | (clr & arg[1]);
  wire rx_reset  = set_rx | set_rper | set_ctl | (clr & arg[2]);
  wire clr_flags = clr & arg[3];

  reg         tx_msb, tx_ext, tx_early, rx_on, rx_msb, rx_ext, gated, gate_level;
  reg  [1:0]  tx_edge, rx_edge;
  reg  [4:0]  tx_clk, rx_clk, rx_data, gate;
  reg  [3:0]  rx_len;             // receive length - 1
  reg  [15:0] tper, rper;
  always @(posedge clk)
    if (rst) begin
      {tx_on, tx_msb, tx_ext, tx_edge, tx_clk, tx_early} <= 11'd0;
      {rx_on, rx_msb, rx_ext, rx_edge, rx_clk, rx_data} <= 15'd0;
      {rx_len, out, gated, gate_level, gate} <= 16'd0;
      tper <= 16'd0;
      rper <= 16'd0;
    end else begin
      if (set_tx) {tx_on, tx_msb, tx_ext, tx_edge, tx_clk, tx_early} <= {b[15:6], b[0]};
      if (set_rx) {rx_on, rx_msb, rx_ext, rx_edge, rx_clk, rx_data} <= {b[15:6], b[4:0]};
      if (set_ctl) {rx_len, out, gated, gate_level, gate} <= b;
      if (set_tper) tper <= b;
      if (set_rper) rper <= b;
    end

  wire [31:0] cur = {8'd0, pin};
  wire [31:0] was = {8'd0, prev};

  // Gate
  reg  was_open;
  wire open    = ~gated | cur[gate] == gate_level;
  wire closing = ~open & was_open;
  always @(posedge clk) was_open <= open & ~set_ctl & ~rst;

  // Transmit
  reg         active, full, owed, scheduled, udf, abt;
  reg  [3:0]  left, at, buffer_len;  // at: index of the bit on the pin; length - 1
  reg  [15:0] timer, sending, buffer, due;
  reg  [1:0]  value;

  wire tx_change = cur[tx_clk] != was[tx_clk];
  wire tx_sel    = tx_change & (tx_edge[1] | cur[tx_clk] == tx_edge[0]);
  wire back      = tx_change & ~tx_sel;
  wire tick      = tx_on & open & (tx_ext ? tx_sel : active & timer == 16'd0);
  wire ask       = tick & (~active | left == 4'd0);
  wire load      = tx_on & open & full & (ask | (~active & (~tx_ext | tx_early | (owed & ~back))));
  wire step      = tick & ~ask;
  wire fire      = scheduled & open & $signed(now - due) >= 16'sd0;

  wire [3:0]  next_at = load ? (tx_msb ? buffer_len : 4'd0) : (tx_msb ? at - 4'd1 : at + 4'd1);
  wire [15:0] source  = load ? buffer : sending;

  always @(posedge clk) begin
    if (clr_flags) {udf, abt} <= 2'b00;
    if (load) begin
      {active, full, owed} <= 3'b100;
      sending <= buffer;
      left    <= buffer_len;
      timer   <= tper;
    end else if (ask) begin
      active <= 1'b0;
      if (tx_ext) {udf, owed} <= 2'b11;
    end else if (step) begin
      left  <= left - 4'd1;
      timer <= tper;
    end else if (active) timer <= timer - 16'd1;
    if (load | step) at <= next_at;
    if (back) owed <= 1'b0;
    if (fire) scheduled <= 1'b0;
    if (put & tx_on & ~abt & ~full) begin
      full       <= 1'b1;
      buffer     <= b;
      buffer_len <= arg;
    end
    if (sched & tx_on & ~abt & arg[1:0] != 2'd3) begin
      scheduled <= 1'b1;
      due       <= b;
      value     <= arg[1:0];
    end
    if (~open) {active, owed} <= 2'b00;
    if (closing) {full, scheduled, abt} <= 3'b001;
    if (tx_reset) {active, full, owed, scheduled, udf, abt} <= {5'd0, closing & ~set_ctl};
    if (rst) {active, full, owed, scheduled, udf, abt} <= 6'd0;
  end

  assign free  = ~open | (fire & value[1] & ~tx_reset);
  assign drive = (fire ? ~value[1] : load | step) & ~tx_reset;
  assign level = fire ? value[0] : source[next_at];

  // Receive
  reg         running, rx_full, ovf;
  reg  [3:0]  count;
  reg  [15:0] rx_timer, partial;

  wire rx_change = cur[rx_clk] != was[rx_clk];
  wire rx_sel    = rx_on & open & rx_change & (rx_edge[1] | cur[rx_clk] == rx_edge[0]);
  wire start     = rx_sel & ~rx_ext & ~running;
  wire sample    = rx_ext ? rx_sel : rx_on & open & running & rx_timer == 16'd0;
  wire false_start = ~rx_ext & count == 4'd0 & ~rx_edge[1] & cur[rx_clk] != rx_edge[0];

  wire        bit_in = cur[rx_data];
  wire [15:0] so_far = count == 4'd0 ? 16'd0 : partial;
  wire [15:0] joined = rx_msb ? {so_far[14:0], bit_in} : so_far | ({15'd0, bit_in} << count);

  always @(posedge clk) begin
    if (clr_flags) ovf <= 1'b0;
    if (get) rx_full <= 1'b0;
    if (start) begin
      running  <= 1'b1;
      count    <= 4'd0;
      rx_timer <= {1'b0, rper[15:1]};
    end else if (sample) begin
      if (false_start) running <= 1'b0;
      else begin
        partial  <= joined;
        count    <= count + 4'd1;
        rx_timer <= rper;
        if (count == rx_len) begin
          running <= 1'b0;
          count   <= 4'd0;
          if (rx_full & ~get) ovf <= 1'b1;
          else begin
            word    <= joined;
            rx_full <= 1'b1;
          end
        end
      end
    end else if (running) rx_timer <= rx_timer - 16'd1;
    if (~open) begin
      running <= 1'b0;
      count   <= 4'd0;
    end
    if (rst | rx_reset) begin
      {running, rx_full, ovf} <= 3'b000;
      count <= 4'd0;
    end
    if (rst) stamp <= 16'd0;
    else if (~rx_reset & (start | (rx_ext & rx_sel))) stamp <= now;
  end

  assign again = (put & tx_on & ~abt & full) | (get & ~rx_full);
  assign flags = {active | full | scheduled, abt, udf, ovf, rx_full, ~full};
endmodule

`default_nettype wire
