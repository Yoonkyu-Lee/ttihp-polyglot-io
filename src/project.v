/*
 * Copyright (c) 2026 Yoonkyu Lee
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none
`timescale 1ns / 1ps

/* verilator lint_off DECLFILENAME */  // Tiny Tapeout fixes the module name
module tt_um_yoonkyu_lee_polyglot_io (
/* verilator lint_on DECLFILENAME */
    input  wire [7:0] ui_in,    // Dedicated inputs
    output wire [7:0] uo_out,   // Dedicated outputs
    input  wire [7:0] uio_in,   // IOs: Input path
    output wire [7:0] uio_out,  // IOs: Output path
    output wire [7:0] uio_oe,   // IOs: Enable path (active high: 0=input, 1=output)
    input  wire       ena,      // always 1 when the design is powered, so you can ignore it
    input  wire       clk,      // clock
    input  wire       rst_n     // reset_n - low to reset
);
  wire _unused = &{ena, 1'b0};

  reg [1:0] rst_sync;
  always @(posedge clk) rst_sync <= {rst_sync[0], rst_n};
  wire rst = ~rst_sync[1];

  reg [15:0] now;
  always @(posedge clk)
    if (rst) now <= 16'd0;
    else now <= now + 16'd1;

  // Levels by pin index
  wire [23:0] pin;
  assign pin[23:16] = uo_out;

  wire [2:0]  cfg;
  wire [15:0] cfg_value;
  wire [15:0] drive, level;
  wire [7:0]  free;

  inputs inputs (
      .clk(clk), .rst(rst), .pad({uio_in, ui_in}), .pin(pin[15:0]),
      .set(cfg[1:0]), .set_mask(cfg_value[15:8]), .set_len(cfg_value[1:0])
  );

  pins pins (
      .clk(clk), .rst(rst),
      .od_set(cfg[2]), .od_mask(cfg_value[15:8]), .od_value(cfg_value[7:0]),
      .drive(drive), .level(level), .free(free),
      .uio_out(uio_out), .uio_oe(uio_oe), .uo_out(uo_out)
  );

  wire        load, load_prog, load_data;
  wire [9:0]  load_addr;
  wire [31:0] load_word;
  loader loader (
      .clk(clk), .rst(rst), .ui0(pin[0]), .ui1(pin[1]), .ui7(pin[7]),
      .load(load), .prog_we(load_prog), .data_we(load_data), .addr(load_addr), .word(load_word)
  );

  wire [9:0]  pc, data_addr;
  wire [31:0] prog_q;
  wire        data_re, data_we;
  wire [15:0] data_d, data_q;
  core core (
      .clk(clk), .rst(rst), .load(load), .now(now), .pin(pin),
      .pc0(pc), .prog1(prog_q),
      .data_addr(data_addr), .data_re(data_re), .data_we(data_we), .data_out(data_d), .data4(data_q),
      .drive(drive), .level(level), .free(free),
      .cfg(cfg), .cfg_value(cfg_value)
  );

  RM_IHPSG13_1P_1024x32_c2_bm_bist pmem (
      .A_CLK(clk), .A_DLY(1'b1), .A_MEN(1'b1), .A_WEN(load_prog), .A_REN(~load),
      .A_ADDR(load ? load_addr : pc), .A_DIN(load_word), .A_BM({32{1'b1}}), .A_DOUT(prog_q),
      .A_BIST_CLK(1'b0), .A_BIST_EN(1'b0), .A_BIST_MEN(1'b0), .A_BIST_WEN(1'b0), .A_BIST_REN(1'b0),
      .A_BIST_ADDR(10'd0), .A_BIST_DIN(32'd0), .A_BIST_BM(32'd0)
  );

  RM_IHPSG13_1P_1024x16_c2_bm_bist dmem (
      .A_CLK(clk), .A_DLY(1'b1), .A_MEN(1'b1), .A_WEN(load_data | data_we), .A_REN(data_re),
      .A_ADDR(load ? load_addr : data_addr), .A_DIN(load ? load_word[15:0] : data_d),
      .A_BM({16{1'b1}}), .A_DOUT(data_q),
      .A_BIST_CLK(1'b0), .A_BIST_EN(1'b0), .A_BIST_MEN(1'b0), .A_BIST_WEN(1'b0), .A_BIST_REN(1'b0),
      .A_BIST_ADDR(10'd0), .A_BIST_DIN(16'd0), .A_BIST_BM(16'd0)
  );
endmodule

`default_nettype wire
