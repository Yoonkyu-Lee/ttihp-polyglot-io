/*
 * Copyright (c) 2026 Yoonkyu Lee
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none
`timescale 1ns / 1ps

// Level and direction of the output pins. Bit k of a 16-bit bus is pin index 8 + k.
module pins (
    input  wire        clk,
    input  wire        rst,
    input  wire        od_set,    // CFG OD
    input  wire [7:0]  od_mask,
    input  wire [7:0]  od_value,
    // The thread that executes in this clock
    input  wire [15:0] drive,
    input  wire [15:0] level,
    input  wire [7:0]  free,
    // Ports 3-0
    input  wire [3:0]  port_on,
    input  wire [19:0] port_out,
    input  wire [3:0]  port_drive,
    input  wire [3:0]  port_level,
    input  wire [3:0]  port_free,
    output reg  [7:0]  uio_out,
    output reg  [7:0]  uio_oe,
    output reg  [7:0]  uo_out
);
  // An enabled port owns the pin of its output index; the lowest port comes last and wins.
  reg [15:0] d, v, own;
  reg [7:0]  f;
  integer p;
  always @* begin
    d = drive;
    v = level;
    f = free;
    for (p = 3; p >= 0; p = p - 1) begin
      own = port_on[p] ? 16'd1 << (port_out[5*p+:5] - 5'd8) : 16'd0;
      d = port_drive[p] ? d | own : d & ~own;
      v = port_level[p] ? v | own : v & ~own;
      f = port_free[p] ? f | own[7:0] : f & ~own[7:0];
    end
  end

  reg [7:0] od;

  always @(posedge clk)
    if (rst) begin
      od      <= 8'h00;
      uio_out <= 8'h00;
      uio_oe  <= 8'h00;
      uo_out  <= 8'hff;
    end else begin
      if (od_set) od <= (od & ~od_mask) | (od_value & od_mask);
      uio_out <= (uio_out & ~d[7:0]) | (v[7:0] & d[7:0]);
      uio_oe  <= (uio_oe | d[7:0]) & ~f & ~(d[7:0] & v[7:0] & od);
      uo_out  <= (uo_out & ~d[15:8]) | (v[15:8] & d[15:8]);
    end
endmodule

`default_nettype wire
