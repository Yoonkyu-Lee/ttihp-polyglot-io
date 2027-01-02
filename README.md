![](../../workflows/gds/badge.svg) ![](../../workflows/docs/badge.svg) ![](../../workflows/test/badge.svg)

# Polyglot IO

A reprogrammable protocol emulator on IHP 130nm (Tiny Tapeout, 8x4 tiles), for the [Jane Street protocol emulator ASIC competition](https://blog.janestreet.com/protocol-emulator-asic-competition/). Status: the RTL and the UART, SPI and I2C firmware pass their simulations. The full design places and routes at 60 MHz without timing, DRC or LVS violations and passes the Tiny Tapeout precheck. Nothing has been measured on silicon.

```text
info.yaml       Tiny Tapeout project settings and pinout
src/            RTL and hardening config
*.py            LibreLane steps that power the SRAM macros and check the result; loaded from here only
fw/             assembler (asm.py) and protocol firmware (*.s)
test/           reference model, pin checkers (check_*.py), RTL comparison and gate checks (gate.py)
exam/           sealed exam: two protocols drawn before, and opened after, the design freeze
docs/           datasheet source (info.md), the instruction set (isa.md), verification and use of AI (verification.md)
.github/        CI: tests, GDS, precheck, gate-level test, docs
.devcontainer/  local hardening environment from the template
```

## Run the tests

```bash
pip install -r test/requirements.txt   # also needs Icarus Verilog
make -C test
python -m unittest discover -s test -p "*_test.py"   # standard library only; power_check_test.py needs LibreLane and is skipped without it
python -m unittest discover -s exam -p "*_test.py"
```

GDS and precheck run in GitHub Actions on every push. Based on [ttihp-verilog-template](https://github.com/TinyTapeout/ttihp-verilog-template) (Apache-2.0).
