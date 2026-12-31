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
    input  wire [15:0] drive,
    input  wire [15:0] level,
    input  wire [7:0]  free,
    output reg  [7:0]  uio_out,
    output reg  [7:0]  uio_oe,
    output reg  [7:0]  uo_out
);
  reg [7:0] od;

  always @(posedge clk)
    if (rst) begin
      od      <= 8'h00;
      uio_out <= 8'h00;
      uio_oe  <= 8'h00;
      uo_out  <= 8'hff;
    end else begin
      if (od_set) od <= (od & ~od_mask) | (od_value & od_mask);
      uio_out <= (uio_out & ~drive[7:0]) | (level[7:0] & drive[7:0]);
      uio_oe  <= (uio_oe | drive[7:0]) & ~free & ~(drive[7:0] & level[7:0] & od);
      uo_out  <= (uo_out & ~drive[15:8]) | (level[15:8] & drive[15:8]);
    end
endmodule

`default_nettype wire
