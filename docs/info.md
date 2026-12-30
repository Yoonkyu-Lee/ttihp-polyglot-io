## How it works

A small chip whose serial protocols are defined by firmware, so new ones can be added after fabrication.

The architecture is not decided yet. The current RTL is the Tiny Tapeout template adder (`uo_out = ui_in + uio_in`), used only to check the build flow.

## How to test

Drive `ui_in` and `uio_in`; `uo_out` shows their sum. See `test/`.

## External hardware

None.
