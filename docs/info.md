## How it works

Polyglot IO is a small chip whose serial protocols are firmware. To speak a new protocol, load a new program; the hardware stays the same.

- **Four threads** share one execution unit. Each runs one instruction every 4 clocks, always on its own clock, so the time from a pin to a reaction can be counted from the program.
- **One serial port per thread** shifts words in and out on exact clocks: from a timer or from edges on any pin, with an optional gate pin, such as a chip select, that stops it and releases its `uio` pin 2 to 3 clocks after the gate pad changes.
- **Any port or thread can use any pin.** Inputs have a programmable glitch filter; `uio` pins can be open drain.
- **Memory:** two SRAM macros, 1024 instructions of 32 bits and 1024 data words of 16 bits.

The clock is 60 MHz. The instruction set, with the exact clock of every effect, is in [isa.md](isa.md).

## How to test

**Assemble.** `python fw/asm.py fw/uart.s -D BAUD=115200 -o uart.hex` writes 2048 lines: 1024 program words, then 1024 data words. Options are the `.param` lines at the top of each program.

**Load.** The memories lose their content without power, and Tiny Tapeout switches off designs that are not selected, so load after every selection:

1. Set `ui1` low. Hold `rst_n` low and `ui7` high for at least 8 clocks, release `rst_n`, and keep `ui7` for 4 more clocks.
2. Send every line as 32 bits, msb first: set `ui0`, then pulse `ui1`. Keep `ui1` high and low for at least 2 clocks each, and `ui0` stable from 1 clock before to 2 clocks after the rising edge.
3. Stop driving the `uio` pins from the board. Hold `rst_n` low and `ui7` low for at least 8 clocks, release `rst_n`, and keep `ui7` low for 4 more clocks. The program starts, and all pins belong to it.

**Run.** Programs whose name ends in `_port` do the same with the serial ports and fewer threads.

| Program | Pins | What it does |
|---|---|---|
| `uart.s`, `uart_port.s` | rx `ui2`, tx `uo0`, error `uo1`, break `uo2` | echoes every character; up to 1 Mbaud, 8 data bits, optional parity, 1 or 2 stop bits |
| `spi_target.s`, `spi_target_port.s` | cs `ui3`, sck `ui4`, mosi `ui5`, miso `uio0` | sends 0x96, then each received byte plus 1; modes 0-3, 3 MHz |
| `spi_controller.s`, `spi_controller_port.s` | go `uio5`, cs `uo3`, sck `uo4`, mosi `uo5`, miso `ui6` | on a rising edge of go, sends 4 bytes: 0x1D, then each time the byte it just received plus 1; modes 0-3, up to 3.75 MHz (7.5 MHz with the port) |
| `usb_device.s` | D+ `uio0`, D- `uio1`, pull-up `uio2`; right `ui2`, left `ui3`, down `ui4`, up `ui5`, button `ui6` | low-speed USB mouse, moved by the inputs; `uo7` carries an internal signal |
| `i2c_target.s` | sda `uio1`, scl `uio2` | 16 bytes of memory at address 0x50; 100 and 400 kHz |
| `i2c_controller.s` | go `uio6`, sda `uio3`, scl `uio4` | on a rising edge of go, reads 4 bytes from register 0 of device 0x50 and writes their complement to register 8; 100 and 400 kHz, clock stretching, several controllers |

The speeds come from simulation with the checkers in `test/`, not from silicon.

## External hardware

None for loading beyond the demo board, which has to drive `ui0`, `ui1`, `ui7` and the reset. I2C needs pull-up resistors to 3.3 V on sda and scl. USB needs a 1.5 kohm resistor from `uio2` to D- and a connector; whether the pad edges meet the USB limits without more parts is not known. The other programs need only the device to talk to.
