// One record per clock. Inputs at edge n, observable results at edge n+1.
`define PMEM user_project.pmem.i_SRAM_1P_behavioral_bm_bist.memory
`define DMEM user_project.dmem.i_SRAM_1P_behavioral_bm_bist.memory
integer trace_fd, od_fd, cycles, i, read_count, checked, before_wrap, after_wrap;
reg [47:0] record;
reg [7:0] expected_uo, expected_oe, expected_out, expected_od;
reg [7:0] old_out, old_oe, old_low, mix, held_uo;
reg [7:0] reported;
reg falling_reset, rising_reset, stopped;

// Keep the first witness per rule. A power-up X must not hide a later
// open-drain violation or prevent either SRAM from being checked.
task check_release;
  input integer phase;
  begin
    if (uio_oe !== 8'h00 && !reported[phase]) begin
      case (phase)
        0: $display("PIN powerup edge=%0d clk=%b rst=%b oe=%b", i, clk, rst_n, uio_oe);
        1: $display("PIN assertion edge=%0d clk=%b stopped=%b oe=%b", i, clk, stopped, uio_oe);
        2: $display("PIN held edge=%0d clk=%b rst=%b oe=%b", i, clk, rst_n, uio_oe);
        3: $display("PIN release edge=%0d clk=%b rst=%b oe=%b", i, clk, rst_n, uio_oe);
      endcase
      reported[phase] = 1;
    end
  end
endtask

initial begin
  clk = 0;
  ena = 1;
  checked = 0;
  reported = 0;
  expected_od = 0;
  old_low = 0;
  expected_oe = 0;
  expected_out = 0;
  od_fd = 0;
  stopped = $test$plusargs("stopped");
  if ($test$plusargs("od_trace")) begin
    od_fd = $fopen("od.bin", "rb");
    if (!od_fd) $fatal(1, "missing OD masks");
  end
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
    falling_reset = 0;
    rising_reset = 0;
    if (i < cycles) begin
      read_count = $fread(record, trace_fd);
      if (read_count != 6) $fatal(1, "short record %0d", i);
      falling_reset = i > 0 && rst_n && !record[40];
      rising_reset = i > 0 && !rst_n && record[40];
    end
    held_uo = uo_out;
    if (stopped && falling_reset) #50;
    #3;
    if (i < cycles) {rst_n, ui_in, uio_in} = record[40:24];
    #1;
    if (i < 2) check_release(0);
    else if (falling_reset) check_release(1);
    else if (!rst_n) check_release(2);
    else if (rising_reset) check_release(3);
    if (falling_reset) begin
      if (stopped) begin
        #100;
        check_release(2);
      end
      if (uo_out !== held_uo) begin
        $display("MISMATCH %0d asynchronous uo=%b previous=%b", i, uo_out, held_uo);
        $finish;
      end
    end
    #4 clk = 1;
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
    if (i < 2) check_release(0);
    else if (!rst_n) check_release(2);
    else if (rising_reset) check_release(3);
    if (i > 0) begin
      checked = checked + 1;
      // The raw pin can mask the output of the preceding execution clock.
      // The core itself sees reset only through the two sampled stages.
      if ((i >= 2 && uo_out !== expected_uo) ||
          (rst_n && (uio_oe !== expected_oe || (uio_out & expected_oe) !== expected_out))) begin
        $display("MISMATCH %0d uo=%b oe=%b out=%b", i-1, uo_out, uio_oe, uio_out);
        $finish;
      end
      if ((uio_out & expected_od) !== 0 && !reported[4]) begin
        $display("PIN od_level record=%0d mask=%h oe=%h out=%h expected=00",
                 i-1, expected_od, uio_oe, uio_out);
        reported[4] = 1;
      end
      // Distributivity covers all four OUT/OE pairings, including both
      // orders of propagation. A prior push-pull HIGH is legal until written.
      mix = (old_out | uio_out) & (old_oe | uio_oe) & old_low & expected_od;
      if (mix !== 0 && !reported[5]) begin
        $display("PIN od_mix record=%0d mask=%h old_out=%h old_oe=%h out=%h oe=%h",
                 i-1, mix, old_out, old_oe, uio_out, uio_oe);
        reported[5] = 1;
      end
    end
    old_out = uio_out;
    old_oe = uio_oe;
    old_low = expected_od | (expected_oe & ~expected_out);
    {expected_uo, expected_oe, expected_out} = record[23:0];
    if (i < cycles && od_fd != 0) begin
      read_count = $fread(expected_od, od_fd);
      if (read_count != 1) $fatal(1, "short OD mask %0d", i);
    end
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
