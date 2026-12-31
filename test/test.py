# SPDX-FileCopyrightText: © 2024 Tiny Tapeout
# SPDX-License-Identifier: Apache-2.0

"""The same serial bootstrap and pin-only comparison for RTL and gate netlists."""

from itertools import chain

import cocotb
from cocotb.triggers import Timer

from model import Model
from stimulus import IDLE, mov, out, reset, serial


def check(dut, expected, n):
    uo, out_bits, oe = expected
    for port, value, mask in ((dut.uo_out, uo, 255), (dut.uio_oe, oe, 255),
                              (dut.uio_out, out_bits, oe)):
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
    run = ((n*37 & (127 if n < 4 else 255), n ^ 0xa5, True) for n in range(128))
    dut.ena.value = 1
    dut.clk.value = 0
    expected = None
    low = checked = 0
    for n, (ui, uio, rst) in enumerate(chain(serial(code), reset(), run, [(0, 0, True)])):
        dut.rst_n.value = int(rst)
        dut.ui_in.value = ui
        dut.uio_in.value = uio
        await Timer(8, unit="ns")
        dut.clk.value = 1
        await Timer(1, unit="ns")
        low = 0 if rst else low + 1
        if expected is not None and (rst or low >= 8):
            check(dut, expected, n-1)
            checked += 1
        expected = model.step(ui, uio, rst)
        await Timer(7, unit="ns")
        dut.clk.value = 0
    assert checked > 98000 and model.program[:769] == code
    dut._log.info("Compared %d clocks including serial bootstrap", checked)
