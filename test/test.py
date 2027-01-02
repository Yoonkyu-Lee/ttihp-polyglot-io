# SPDX-FileCopyrightText: © 2024 Tiny Tapeout
# SPDX-License-Identifier: Apache-2.0

"""The same serial bootstrap and pin-only comparison for RTL and gate netlists."""

from itertools import chain

import cocotb
from cocotb.triggers import Timer

from model import Model, ResetSync
from stimulus import IDLE, mov, out, reset, serial


def check(dut, expected, n, rst_n):
    uo, out_bits, oe = expected
    # The just-applied pad reset overrides OE immediately. UO and the core
    # still represent the execution clock that just ended.
    for port, value, mask in ((dut.uo_out, uo, 255), (dut.uio_oe, oe, 255 if rst_n else 0),
                              (dut.uio_out, out_bits, oe if rst_n else 0)):
        actual = str(port.value).lower()
        want = f"{value:08b}"
        for bit in range(8):
            if mask >> bit & 1 and actual[7-bit] != want[7-bit]:
                raise AssertionError(f"clock {n} {port._name}={actual} expected {want} mask={mask:02x}")


@cocotb.test()
async def test_project(dut):
    # A small echo loop exercises both output groups and release, using only
    # the serial pins. All four entry points must have defined instructions.
    code = IDLE[:769]
    code[:7] = [mov(0, 0x5a), out(0), 0x50000000, out(0, 0), out(0),
                out(0, 2), 0x80040002]
    model = Model()
    sync = ResetSync(model)
    # Stop after the drive in clock 115, before the release in clock 123.
    run = ((n*37 & (127 if n < 4 else 255), n ^ 0xa5, True) for n in range(121))
    dut.ena.value = 1
    dut.clk.value = 0
    expected = None
    checked = 0
    reset_errors = {}
    def released(phase):
        actual = str(dut.uio_oe.value)
        if actual != "00000000":
            reset_errors.setdefault(phase, (n, actual))

    previous = None
    interrupted = False
    release = [(0, 0, True)]
    clocks = chain(serial(code), reset(), release, run, reset(), release, [(0, 0, True)]*32)
    for n, (ui, uio, rst) in enumerate(clocks):
        if previous and not rst and expected[2]:
            assert str(dut.uio_oe.value) == "11111111"
            interrupted = True
            await Timer(50, unit="ns")
        dut.rst_n.value = int(rst)
        dut.ui_in.value = ui
        dut.uio_in.value = uio
        await Timer(8, unit="ns")
        if not rst or not previous:
            released("power" if not n else "assert" if previous else "release" if rst else "hold")
        dut.clk.value = 1
        await Timer(1, unit="ns")
        if not rst:
            released("reset edge")
        if n >= 2:
            check(dut, expected, n-1, rst)
            checked += 1
        expected = sync.step(ui, uio, rst)
        previous = rst
        await Timer(7, unit="ns")
        dut.clk.value = 0
    assert interrupted and checked > 98000 and model.program[:769] == code
    dut._log.info("Compared %d clocks including serial bootstrap", checked)
    assert not reset_errors, f"uio_oe during reset (first failure per phase): {reset_errors}"
