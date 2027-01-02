/*
 * Copyright (c) 2026 Yoonkyu Lee
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none
`timescale 1ns / 1ps

// Fills the memories from ui0 (data) and ui1 (strobe) when ui7 is 1 as reset ends.
module loader (
    input  wire        clk,
    input  wire        rst,
    input  wire        ui0,
    input  wire        ui1,
    input  wire        ui7,
    output reg         load,      // threads stay stopped until the next reset
    output wire        prog_we,
    output wire        data_we,
    output wire [9:0]  addr,
    output wire [31:0] word
);
  reg [15:0] count;               // {data memory, address, bit}
  reg [30:0] shift;
  reg        ui1_prev;

  wire strobe = load & ui1 & ~ui1_prev;
  wire last   = strobe & (count[4:0] == 5'd31) & ~rst;

  assign word    = {shift, ui0};
  assign addr    = count[14:5];
  assign prog_we = last & ~count[15];
  assign data_we = last & count[15];

  always @(posedge clk) begin
    ui1_prev <= ui1;
    if (strobe) shift <= word[30:0];
    if (rst) begin
      load  <= ui7;
      count <= 16'd0;
    end else if (strobe) count <= count + 16'd1;
  end
endmodule

`default_nettype wire
