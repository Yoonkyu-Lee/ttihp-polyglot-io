// One record per clock. Inputs at edge n, observable results at edge n+1.
`define PMEM user_project.pmem.i_SRAM_1P_behavioral_bm_bist.memory
`define DMEM user_project.dmem.i_SRAM_1P_behavioral_bm_bist.memory
integer trace_fd, cycles, i, read_count, checked, before_wrap, after_wrap;
reg [47:0] record;
reg [7:0] expected_uo, expected_oe, expected_out;

initial begin
  clk = 0;
  ena = 1;
  checked = 0;
  if (!$value$plusargs("cycles=%d", cycles) || cycles <= 0)
    $fatal(1, "empty trace");
  trace_fd = $fopen("trace.bin", "rb");
  if (!trace_fd) $fatal(1, "trace unavailable");
  before_wrap = -1;
  after_wrap = -1;
  if ($test$plusargs("serial")) begin
    if (!$value$plusargs("before_wrap=%d", before_wrap) ||
        !$value$plusargs("after_wrap=%d", after_wrap))
      $fatal(1, "missing loader checkpoints");
  end
  if (!$test$plusargs("serial")) begin
    $readmemh("program.hex", `PMEM);
    $readmemh("data.hex", `DMEM);
  end
  for (i = 0; i <= cycles; i = i + 1) begin
    if (i < cycles) begin
      read_count = $fread(record, trace_fd);
      if (read_count != 6) $fatal(1, "short record %0d", i);
      {rst_n, ui_in, uio_in} = record[40:24];
    end
    #8 clk = 1;
    #1;
    // Snapshot both arrays while loading, before firmware can overwrite a fault.
    if (i == before_wrap) begin
      $writememb("before.prog", `PMEM);
      $writememb("before.mem", `DMEM);
    end
    if (i == after_wrap) begin
      $writememb("after.prog", `PMEM);
      $writememb("after.mem", `DMEM);
    end
    if (i >= 7) begin
      checked = checked + 1;
      if (uo_out !== expected_uo || uio_oe !== expected_oe ||
          (uio_out & expected_oe) !== expected_out) begin
        $display("MISMATCH %0d uo=%b oe=%b out=%b", i-1, uo_out, uio_oe, uio_out);
        $finish;
      end
    end
    {expected_uo, expected_oe, expected_out} = record[23:0];
    #7 clk = 0;
  end
  $writememb("result.mem", `DMEM);
  if ($test$plusargs("serial") || $test$plusargs("reload")) $writememb("result.prog", `PMEM);
`ifdef REGFILE
  // Measurement: 024a705 writes rf two edges after execution. Snapshot
  // SRAM first, then retire exactly those two pending register writes.
  repeat (2) begin
    #8 clk = 1;
    #8 clk = 0;
  end
  $writememb("result.regs", `REGFILE);
`endif
  $display("COMPLETE %0d %0d", cycles, checked);
  $finish;
end
