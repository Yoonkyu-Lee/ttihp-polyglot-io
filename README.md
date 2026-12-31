![](../../workflows/gds/badge.svg) ![](../../workflows/docs/badge.svg) ![](../../workflows/test/badge.svg)

# Polyglot IO

A reprogrammable protocol emulator on IHP 130nm (Tiny Tapeout, 8x4 tiles), for the [Jane Street protocol emulator ASIC competition](https://blog.janestreet.com/protocol-emulator-asic-competition/). Status: build flow setup. The RTL is still the template adder.

```text
info.yaml       Tiny Tapeout project settings and pinout
src/            RTL and hardening config
test/           cocotb tests, pin checkers (check_*.py) and gate checks (gate.py)
exam/           sealed exam: two protocols drawn before, and opened after, the design freeze
docs/           datasheet source (info.md)
.github/        CI: tests, GDS, precheck, gate-level test, docs
.devcontainer/  local hardening environment from the template
```

## Run the tests

```bash
pip install -r test/requirements.txt   # also needs Icarus Verilog
make -C test
python -m unittest discover -s test -p "*_test.py"   # the checkers check themselves; standard library only
python -m unittest discover -s exam -p "*_test.py"
```

GDS and precheck run in GitHub Actions on every push. Based on [ttihp-verilog-template](https://github.com/TinyTapeout/ttihp-verilog-template) (Apache-2.0).
