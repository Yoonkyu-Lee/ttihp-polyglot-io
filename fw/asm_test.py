"""Expected words are worked out by hand from the tables in docs/isa.md, not from asm.py."""
import os
import tempfile
import unittest

from asm import AsmError, assemble

WORDS = """
add r1, r2, r3                           02980000
sub r7, r6, 0xABCD                       0F85ABCD
and r1, r1, 7                            02460007
or r0, r5, r7                            017B0000
xor r2, r2, -1                           1484FFFF
mov r3, 0x1234                           16051234
mov r3, r4                               16210000
shl r4, r5, 8                            19460008
shr r4, r4, r1                           190B0000
crcl r1, r1, 0x1021                      22441021
crcr r1, r1, 0xA001                      2245A001
rev r2, r3                               241A0000
ld r5, r6, 1023                          3B8003FF
st r5, r6, 1                             41A80001
in r7, PINS                              5E000000
in r7, UO                                5E000001
in r7, NOW                               5E000002
in r7, STAMP                             5E000003
in r7, FLAGS                             5E000004
in r7, TID                               5E000005
out UIO, r1, 0x81                        60408100
out UO, r2, 0xFF                         6080FF01
out REL, r0, 1                           60000102
beq r1, r2, 5                            70500005
bne r1, 255, 1023                        7247FFFF
blt r0, r7, 0                            74380000
bge r3, 1, 2                             76C40402
bany r7, 0x80, 3                         79C60003
bnone r7, r0, 3                          7BC00003
bpin TIME, 1, 9                          7C310009
bpin BUSY, 0, 0                          7C3E0000
jmp 1023                                 800403FF
jmp r5                                   81400000
jal r5, 16                               8A060010
jal r1, r2                               82820000
wait ui2, 0                              90040000
nop                                      90330000
wait TIME, 1, inl r4 ui2                 93311000
wait uo0, 1, inr r1 ui7, cancel 5        94613C05
wait ONE, 1, set uo4 0                   9633A000
wait ONE, 1, set uo4 1                   9833A000
wait ONE, 1, rel uio1                    9A334800
wait ONE, 1, outl uio0 r2                9CB34000
wait ONE, 1, outr uo0 r1                 9E738000
wait RXF, 1, cancel 1023                 903707FF
cfg FILTUI, 0x0403                       A0040403
cfg FILTUIO, 0                           A0440000
cfg OD, 0                                A0840000
cfg CANCEL, 0                            A0C40000
cfg TX, 0                                A1040000
cfg RX, 0                                A1440000
cfg CTL, 0x7000                          A1847000
cfg TPER, 0                              A1C40000
cfg RPER, r3                             A2180000
put r1, 8                                A1C90000
put 0x5A, 16                             A3C5005A
sched r7, low                            A03A0000
sched 100, high                          A0460064
sched r7, rel                            A0BA0000
get r5                                   AA030000
clr tx                                   A0C30000
clr rx                                   A1430000
clr tx, rx                               A1C30000
clr flags                                A2430000
"""

REJECTED = [
    ("frob r1", "no instruction"),
    ("add r1, r2", "needs 3 operands"),
    ("add r8, r2, r3", "not a register"),
    ("add r1, 5, r3", "not a register"),
    ("mov r1, 65536", "outside"),
    ("mov r1, -32769", "outside"),
    ("shl r1, r1, 16", "outside"),
    ("mov r1, nothing", "not defined"),
    ("mov r1, 1.5", "not an integer"),
    ("mov r1, 1 / 0", "division by zero"),
    ("mov r1, (1", "cannot read"),
    ("mov r1, 1 +", "cannot read"),
    ("mov r1, round(1, 0)", "not positive"),
    ("ld r1, r2, 1024", "outside"),
    ("ld r1, r2, -1", "outside"),
    ("ld r1, r2, r3", "constant is needed"),
    ("in r1, ui0", "no source"),
    ("out PINS, r1, 1", "no group"),
    ("out UO, r1, 256", "outside"),
    ("beq r1, 256, 0", "outside"),
    ("beq r1, -1, 0", "outside"),
    ("bpin 32, 0, 0", "outside"),
    ("bpin ui0, 2, 0", "outside"),
    ("jmp 1024", "outside"),
    ("jmp nowhere", "not defined"),
    ("wait ui0", "operands"),
    ("wait ui0, 1, set ui1 0", "outside"),
    ("wait ui0, 1, set TIME 0", "outside"),
    ("wait ui0, 1, rel uo0", "outside"),
    ("wait ui0, 1, outl ui3 r1", "outside"),
    ("wait ui0, 1, jump 3", "cannot read action"),
    ("wait ui0, 1, set uo0", "cannot read action"),
    ("wait ui0, 1, cancel 3, set uo0 1", "one action"),
    ("cfg SPEED, 1", "no configuration word"),
    ("put r1, 0", "outside"),
    ("put r1, 17", "outside"),
    ("sched r1, 2", "no level"),
    ("clr", "needs"),
    ("clr tx, tx", "twice"),
    ("a: nop\na: nop", "already defined"),
    (".equ r1, 5", "reserved"),
    (".equ ui0, 5", "reserved"),
    ("break: nop", "reserved"),
    (".org 5\nnop\n.org 5\nnop", "already used by line 2"),
    (".data 5\n.word 1\n.data 5\n.word 1", "already used by line 2"),
    (".org 1023\nnop\nnop", "full"),
    (".org 1024", "outside"),
    (".thread 4", "outside"),
    (".data 0\nnop", "in data memory"),
    (".word 1", "needs .data"),
    (".data 0\n.word 65536", "outside"),
    (".data 1020\n.space 5", "full"),
    (".frob", "no directive"),
    (".if later\n.endif\nlater: nop", "not defined"),
    (".if 1\nnop", "has no .endif"),
    (".endif", "no directive"),
    (".rept 2\nnop\n.endif", "does not match"),
    (".rept -1\n.endr", "outside"),
    (".rept 2, i\nmov r1, {j}\n.endr", "nothing replaces"),
    (".macro m a\nnop\n.endm\nm", "needs 1 operands"),
    (".macro m\nm\n.endm\nm", "nested"),
    (".macro add\n.endm", "macro name"),
    (".assert 1 == 2, too slow", "too slow"),
    (".param RATE", "no default"),
]


class AsmTest(unittest.TestCase):
    def build(self, text, **defines):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "t.s")
            with open(path, "w", encoding="utf-8") as file:
                file.write(text)
            return assemble(path, **defines)

    def test_words(self):
        for line in WORDS.strip().splitlines():
            source, word = line[:41].strip(), line[41:]
            with self.subTest(source):
                self.assertEqual(f"{self.build(source)[0][0]:08X}", word)

    def test_rejected(self):
        for source, reason in REJECTED:
            with self.subTest(source):
                with self.assertRaises(AsmError) as caught:
                    self.build(source)
                self.assertIn(reason, str(caught.exception))
                self.assertRegex(str(caught.exception), r"t\.s:\d+: ")

    def test_line_number(self):
        with self.assertRaises(AsmError) as caught:
            self.build("nop\n; note\n.rept 2\nnop\nmov r1, 70000\n.endr\n")
        self.assertIn("t.s:5: ", str(caught.exception))

    def test_unused_words(self):
        program, data = self.build("nop")
        self.assertEqual((len(program), len(data)), (1024, 1024))
        self.assertEqual((program[1], program[1023]), (0x80040001, 0x800403FF))
        self.assertEqual(set(data), {0})

    def test_threads_data_labels(self):
        program, data = self.build(
            ".thread 2\nhere: jmp there\n.org 7\nthere:\nnop\n"
            ".data 3\n.space 1\ntable: .word 1, -1, table, there\n.thread 1\nld r1, r1, table")
        self.assertEqual(program[512], 0x80040007)
        self.assertEqual(program[7], 0x90330000)
        self.assertEqual(program[256], 0x32400004)
        self.assertEqual(data[3:9], [0, 1, 0xFFFF, 4, 7, 0])

    def test_expressions(self):
        cases = {"round(60000000, 921600)": 65, "round(5, 2)": 3, "ceil(7, 2)": 4, "7 / 2": 3, "7 % 4": 3,
                 "rev(0x96, 8)": 0x69, "min(3, 4) + max(3, 4)": 7, "(1 << 4 | 1) ^ 3": 18, "~0 & 0xFF": 255,
                 "3 == 3 and 2 < 1": 0, "not 0": 1, "uo4 - uo0": 4, "TIME": 24}
        for text, value in cases.items():
            with self.subTest(text):
                self.assertEqual(self.build(f".data 0\n.word {text}")[1][0], value)

    def test_blocks(self):
        source = """
        .param N, 2
        .macro put2 x, y
        .word {x}
skip{@}: .word {y}
        .endm
        .data 0
        .rept N, i
        .rept 2, j
        .if {i} == {j}
        .word {i} * 10 + {j}
        .else
        .word 99
        .endif
        .endr
        .endr
        put2 1, max(2, 3)
        put2 4, 5
        .word skip2
        """
        self.assertEqual(self.build(source)[1][:10], [0, 99, 99, 11, 1, 3, 4, 5, 7, 0])
        self.assertEqual(self.build(source, N=1)[1][:7], [0, 99, 1, 3, 4, 5, 5])

    def test_defines(self):
        self.assertEqual(self.build(".param A\nmov r0, A", A=5)[0][0], 0x10050005)
        for defines in ({"A": 1, "B": 2}, {"A": "1"}, {}):
            with self.assertRaises(AsmError):
                self.build(".param A\nnop", **defines)


class FirmwareTest(unittest.TestCase):
    def test_every_setting(self):
        modes = [dict(MODE=m, LSB=b) for m in range(4) for b in (0, 1)]
        settings = {
            "uart": [dict(BAUD=b, PARITY=p, STOP=s) for b in (9600, 115200, 921600, 1000000)
                     for p in range(3) for s in (1, 2)],
            "spi_target": modes,
            "spi_controller": [m | dict(RATE=r) for m in modes for r in (1000000, 3000000, 12000000)],
            "i2c_target": [dict(ADDR=0x50, RATE=r) for r in (100000, 400000)],
            "i2c_controller": [dict(ADDR=0x50, RATE=r) | own for r in (100000, 400000)
                               for own in ({}, {"OWN": 0x42})],
            "usb_device": [{}],
        }
        settings |= {name + "_port": settings[name] for name in ("uart", "spi_target", "spi_controller")}
        folder = os.path.dirname(os.path.abspath(__file__))
        self.assertEqual({name + ".s" for name in settings},
                         {name for name in os.listdir(folder) if name.endswith(".s")})
        for name, choices in settings.items():
            for defines in choices:
                with self.subTest(name, **defines):
                    assemble(os.path.join(folder, name + ".s"), **defines)


if __name__ == "__main__":
    unittest.main()
