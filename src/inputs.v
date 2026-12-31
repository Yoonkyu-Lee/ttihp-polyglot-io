/*
 * Copyright (c) 2026 Yoonkyu Lee
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none
`timescale 1ns / 1ps

// Synchronizers and glitch filters of the 16 input pads.
module inputs (
    input  wire        clk,
    input  wire        rst,
    input  wire [15:0] pad,       // {uio, ui}
    input  wire [1:0]  set,       // CFG FILTUIO, CFG FILTUI
    input  wire [7:0]  set_mask,
    input  wire [1:0]  set_len,
    output wire [15:0] pin,       // filtered level, valid in this same clock
    output reg  [15:0] prev       // level in the previous clock
);
  reg [15:0] meta, s;
  always @(posedge clk) begin
    meta <= pad;
    s    <= meta;
    prev <= pin;
  end

  genvar i;
  generate
    for (i = 0; i < 16; i = i + 1) begin : filter
      reg [1:0] len, count;
      assign pin[i] = count >= len ? s[i] : prev[i];
      always @(posedge clk)
        if (rst) begin
          len   <= 2'd0;
          count <= 2'd0;
        end else begin
          if (set[i / 8] & set_mask[i % 8]) len <= set_len;
          count <= pin[i] == s[i] ? 2'd0 : count + 2'd1;
        end
    end
  endgenerate
endmodule

`default_nettype wire
