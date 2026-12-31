"""Assembler for docs/isa.md. Usage: python asm.py FILE.s [-D NAME=VALUE]... [-o OUT.hex]

One statement per line, ";" starts a comment. "NAME:" defines a label (alone or before a statement).
B is a register r0-r7 or a constant. RD, RA, RB, R are registers. T is a program address.
  add|sub|and|or|xor|shl|shr|crcl|crcr RD, RA, B     mov|rev RD, B     nop
  ld RD, RA, OFFSET     st RB, RA, OFFSET            (address RA + OFFSET; st stores RB)
  in RD, PINS|UO|NOW|STAMP|FLAGS|TID                 out UIO|UO|REL, RA, MASK
  beq|bne|blt|bge|bany|bnone RA, B, T                (constant B: 0-255)
  bpin PIN, LEVEL, T    jmp T|RA    jal RD, T|RA     (jal links)
  wait PIN, LEVEL [, ACT] [, cancel T]               ACT: inl R PIN | inr R PIN (shift in from the
      right | left), outl PIN R | outr PIN R (send r[15] | r[0]), set PIN LEVEL, rel PIN
  cfg FILTUI|FILTUIO|OD|CANCEL|TX|RX|CTL|TPER|RPER, B
  put B, BITS     sched B, low|high|rel     get RD     clr tx|rx|flags [, ...]
Constants are integer expressions with Python operators and precedence; / rounds down, comparisons
give 0 or 1. Functions: round(a, b) = a / b to nearest, ceil(a, b) = a / b up, rev(x, bits), min, max.
Predefined: ui0-7, uio0-7, uo0-7, TIME, ONE, TXE, RXF, OVF, UDF, ABT, BUSY (pin numbers).
  .param NAME [, DEFAULT]   value from -D, required if there is no default    .equ NAME, EXPR
  .thread N                 continue at 256 * N, where thread N starts        .org ADDRESS
  .data ADDRESS             continue in data memory: labels, .word A, B, ... and .space COUNT
  .if EXPR / .else / .endif               .assert EXPR, message
  .rept COUNT [, I] / .endr               repeats the lines, with {I} replaced by 0, 1, ...
  .macro NAME [A, B] / .endm              "NAME x, y" inserts the lines, with {A} replaced by x;
                                          {@} is a number unique to each use, for labels
.param, .equ, .if, .rept, .org, .space and .assert need names defined above them; operands and .word
may use later ones. Unused program words jump to themselves, unused data words are 0.
"""
import argparse
import ast
import keyword
import operator
import re
import sys

SIZE = 1024
PINS = {f"{bank}{i}": base + i for bank, base in (("ui", 0), ("uio", 8), ("uo", 16)) for i in range(8)}
PINS |= {n: 24 + i for i, n in enumerate("TIME ONE TXE RXF OVF UDF ABT BUSY".split())}
ALU = {n: (op, fn) for op, names in enumerate(("add sub and or", "xor mov shl shr", "crcl crcr rev"))
       for fn, n in enumerate(names.split())}
BRANCH = {n: i for i, n in enumerate("beq bne blt bge bany bnone".split())}
SOURCE = {n: i for i, n in enumerate("PINS UO NOW STAMP FLAGS TID".split())}
GROUP = {"UIO": 0, "UO": 1, "REL": 2}
WORD = {n: i for i, n in enumerate("FILTUI FILTUIO OD CANCEL TX RX CTL TPER RPER".split())}
LEVEL = {"low": 0, "high": 1, "rel": 2}
SIDE = {"tx": 2, "rx": 4, "flags": 8}
MNEMONICS = {*ALU, *BRANCH, *"nop ld st in out bpin jmp jal wait cfg put sched get clr".split()}
NAME = r"[A-Za-z_]\w*"
BLOCKS = {".rept": ".endr", ".macro": ".endm", ".if": ".endif"}


class AsmError(Exception):
    pass


def _ratio(a, b):
    if b <= 0:
        raise AsmError(f"divisor {b} is not positive")
    return a, b


def _round(a, b):
    a, b = _ratio(a, b)
    return (2 * a + b) // (2 * b)


def _ceil(a, b):
    a, b = _ratio(a, b)
    return -(-a // b)


def _rev(x, bits):
    if bits < 1 or x < 0 or x >> bits:
        raise AsmError(f"rev: {x} does not fit in {bits} bits")
    return int(f"{x:0{bits}b}"[::-1], 2)


FUNCTIONS = {"round": (_round, 2), "ceil": (_ceil, 2), "rev": (_rev, 2), "min": (min, 2), "max": (max, 2)}
BINARY = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Mod: operator.mod,
          ast.Div: operator.floordiv, ast.FloorDiv: operator.floordiv, ast.LShift: operator.lshift,
          ast.RShift: operator.rshift, ast.BitAnd: operator.and_, ast.BitOr: operator.or_,
          ast.BitXor: operator.xor}
UNARY = {ast.USub: operator.neg, ast.UAdd: operator.pos, ast.Invert: operator.invert, ast.Not: operator.not_}
COMPARE = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt, ast.LtE: operator.le,
           ast.Gt: operator.gt, ast.GtE: operator.ge}


def evaluate(text, symbols):
    def walk(node):
        if isinstance(node, ast.Constant) and type(node.value) is int:
            return node.value
        if isinstance(node, ast.Name):
            if node.id in symbols:
                return symbols[node.id]
            raise AsmError(f"{node.id} is a register, a constant is needed here" if is_reg(node.id)
                           else f"{node.id} is not defined")
        if isinstance(node, ast.BinOp) and type(node.op) in BINARY:
            a, b = walk(node.left), walk(node.right)
            if isinstance(node.op, (ast.LShift, ast.RShift)) and not 0 <= b <= 64:
                raise AsmError(f"shift by {b} in '{text}'")
            if isinstance(node.op, (ast.Div, ast.FloorDiv, ast.Mod)) and b == 0:
                raise AsmError(f"division by zero in '{text}'")
            return BINARY[type(node.op)](a, b)
        if isinstance(node, ast.UnaryOp):
            return int(UNARY[type(node.op)](walk(node.operand)))
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in COMPARE:
            return int(COMPARE[type(node.ops[0])](walk(node.left), walk(node.comparators[0])))
        if isinstance(node, ast.BoolOp):
            values = [bool(walk(v)) for v in node.values]
            return int(all(values) if isinstance(node.op, ast.And) else any(values))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
            if node.func.id not in FUNCTIONS:
                raise AsmError(f"no function {node.func.id}")
            function, count = FUNCTIONS[node.func.id]
            if len(node.args) != count:
                raise AsmError(f"{node.func.id} needs {count} arguments")
            return function(*map(walk, node.args))
        raise AsmError(f"'{text}' is not an integer expression")

    if not text.strip():
        raise AsmError("empty operand")
    try:
        tree = ast.parse(text.strip(), mode="eval")
    except (SyntaxError, ValueError):
        raise AsmError(f"cannot read expression '{text.strip()}'") from None
    return walk(tree.body)


def is_reg(text):
    return re.fullmatch(r"r[0-7]", text) is not None


def split(text):
    """Split at commas outside parentheses."""
    parts, depth, start = [], 0, 0
    for i, c in enumerate(text):
        depth += (c == "(") - (c == ")")
        if c == "," and depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
    parts.append(text[start:].strip())
    return parts if text.strip() else []


class Encoder:
    """Turns one instruction into its 32-bit word."""

    def __init__(self, symbols):
        self.symbols = symbols

    def number(self, text, low, high, what):
        value = evaluate(text, self.symbols)
        if not low <= value <= high:
            raise AsmError(f"{what} {value} is outside {low} to {high}")
        return value

    def reg(self, text):
        if not is_reg(text):
            raise AsmError(f"'{text}' is not a register r0-r7")
        return int(text[1])

    def key(self, text, table, what):
        if text not in table:
            raise AsmError(f"no {what} '{text}', expected one of {' '.join(table)}")
        return table[text]

    def value(self, text, low=-32768, high=65535):
        if is_reg(text):
            return self.reg(text) << 19
        return 1 << 18 | self.number(text, low, high, "immediate") & 0xFFFF

    def target(self, text):
        return self.number(text, 0, SIZE - 1, "address")

    def pin(self, text):
        return self.number(text, 0, 31, "pin")

    def level(self, text):
        return self.number(text, 0, 1, "level")

    def encode(self, name, args):
        def need(*counts):
            if len(args) not in counts:
                raise AsmError(f"{name} needs {' or '.join(map(str, counts))} operands, got {len(args)}")

        if name in ALU:
            op, fn = ALU[name]
            if name in ("mov", "rev"):
                need(2)
                ra = 0
            else:
                need(3)
                ra = self.reg(args[1])
            shift = name in ("shl", "shr")
            b = self.value(args[-1], 0, 15) if shift else self.value(args[-1])
            return op << 28 | self.reg(args[0]) << 25 | ra << 22 | fn << 16 | b
        if name in BRANCH:
            need(3)
            if is_reg(args[1]):
                b = self.reg(args[1]) << 19
            else:
                b = 1 << 18 | self.number(args[1], 0, 255, "immediate") << 10
            return 7 << 28 | BRANCH[name] << 25 | self.reg(args[0]) << 22 | b | self.target(args[2])
        return getattr(self, "op_" + name)(args, need)

    def op_nop(self, args, need):
        need(0)
        return 9 << 28 | PINS["ONE"] << 17 | 1 << 16

    def op_ld(self, args, need):
        need(3)
        return (3 << 28 | self.reg(args[0]) << 25 | self.reg(args[1]) << 22
                | self.number(args[2], 0, SIZE - 1, "offset"))

    def op_st(self, args, need):
        need(3)
        return (4 << 28 | self.reg(args[1]) << 22 | self.reg(args[0]) << 19
                | self.number(args[2], 0, SIZE - 1, "offset"))

    def op_in(self, args, need):
        need(2)
        return 5 << 28 | self.reg(args[0]) << 25 | self.key(args[1], SOURCE, "source")

    def op_out(self, args, need):
        need(3)
        return (6 << 28 | self.reg(args[1]) << 22 | self.number(args[2], 0, 255, "mask") << 8
                | self.key(args[0], GROUP, "group"))

    def op_bpin(self, args, need):
        need(3)
        return (7 << 28 | 6 << 25 | self.pin(args[0]) << 17 | self.level(args[1]) << 16
                | self.target(args[2]))

    def jump(self, text):
        return self.reg(text) << 22 if is_reg(text) else 1 << 18 | self.target(text)

    def op_jmp(self, args, need):
        need(1)
        return 8 << 28 | self.jump(args[0])

    def op_jal(self, args, need):
        need(2)
        return 8 << 28 | self.reg(args[0]) << 25 | 1 << 17 | self.jump(args[1])

    def op_wait(self, args, need):
        need(2, 3, 4)
        word = 9 << 28 | self.pin(args[0]) << 17 | self.level(args[1]) << 16
        rest = args[2:]
        if rest and rest[-1].split()[:1] == ["cancel"]:
            word |= 1 << 10 | self.target(rest.pop().partition("cancel")[2])
        if len(rest) > 1:
            raise AsmError("wait takes one action, then cancel")
        return word | self.action(rest[0]) if rest else word

    def action(self, text):
        name, _, rest = text.partition(" ")
        first, _, second = rest.strip().partition(" ")
        if name in ("inl", "inr") and second:
            return ({"inl": 1, "inr": 2}[name] << 25 | self.reg(first) << 22
                    | self.pin(second) << 11)
        if name in ("outl", "outr") and second:
            return ({"outl": 6, "outr": 7}[name] << 25 | self.reg(second.strip()) << 22
                    | self.number(first, 8, 23, "output pin") << 11)
        if name == "set" and second:
            return (3 + self.level(second)) << 25 | self.number(first, 8, 23, "output pin") << 11
        if name == "rel" and rest.strip():
            return 5 << 25 | self.number(rest, 8, 15, "uio pin") << 11
        raise AsmError(f"cannot read action '{text}'")

    def op_cfg(self, args, need):
        need(2)
        return 10 << 28 | self.key(args[0], WORD, "configuration word") << 22 | self.value(args[1])

    def op_put(self, args, need):
        need(2)
        return (10 << 28 | self.number(args[1], 1, 16, "bit count") - 1 << 22 | 1 << 16
                | self.value(args[0]))

    def op_sched(self, args, need):
        need(2)
        return 10 << 28 | self.key(args[1], LEVEL, "level") << 22 | 2 << 16 | self.value(args[0])

    def op_get(self, args, need):
        need(1)
        return 10 << 28 | self.reg(args[0]) << 25 | 3 << 16

    def op_clr(self, args, need):
        need(1, 2, 3)
        sides = [self.key(a, SIDE, "side") for a in args]
        if len(set(sides)) != len(sides):
            raise AsmError("clr names a side twice")
        return 10 << 28 | (1 | sum(sides)) << 22 | 3 << 16


class Assembler:
    def __init__(self, name, defines):
        self.name = name
        self.defines = dict(defines)
        self.symbols = dict(PINS)
        self.macros = {}
        self.at = {"program": 0, "data": 0}
        self.section = "program"
        self.later = {"program": {}, "data": {}}      # address -> (line, operands), encoded last
        self.uses = 0
        self.line = 0

    def run(self, text):
        try:
            self.block(list(enumerate(text.splitlines(), 1)), 0)
            self.line = 0
            extra = sorted(self.defines)
            if extra:
                raise AsmError(f"no .param for {', '.join(extra)}")
            encoder = Encoder(self.symbols)
            program = [8 << 28 | 1 << 18 | a for a in range(SIZE)]
            data = [0] * SIZE
            for address, (self.line, (op, args)) in self.later["program"].items():
                program[address] = encoder.encode(op, args)
            for address, (self.line, expr) in self.later["data"].items():
                data[address] = encoder.number(expr, -32768, 65535, "word") & 0xFFFF
            return program, data
        except AsmError as error:
            where = f"{self.name}:{self.line}" if self.line else self.name
            raise AsmError(f"{where}: {error}") from None

    def define(self, name, value):
        if not re.fullmatch(NAME, name):
            raise AsmError(f"'{name}' is not a name")
        if is_reg(name) or name in PINS or name in FUNCTIONS or keyword.iskeyword(name):
            raise AsmError(f"{name} is reserved")
        if name in self.symbols:
            raise AsmError(f"{name} is already defined")
        self.symbols[name] = value

    def place(self, item):
        address = self.at[self.section]
        if address >= SIZE:
            raise AsmError(f"{self.section} memory is full")
        if address in self.later[self.section]:
            raise AsmError(f"{self.section} address {address} is already used by line "
                           f"{self.later[self.section][address][0]}")
        self.later[self.section][address] = self.line, item
        self.at[self.section] += 1

    def body(self, lines, i):
        """The lines up to the end that matches the block opened on line i, and that end's index."""
        opener = lines[i][1].split(";")[0].split()[0]
        stack = [BLOCKS[opener]]
        for j in range(i + 1, len(lines)):
            word = (lines[j][1].split(";")[0].split() or [""])[0]
            if word in BLOCKS:
                stack.append(BLOCKS[word])
            elif word in BLOCKS.values():
                if word != stack.pop():
                    self.line = lines[j][0]
                    raise AsmError(f"{word} does not match the open block")
                if not stack:
                    return lines[i + 1:j], j
        raise AsmError(f"{opener} has no {BLOCKS[opener]}")

    def block(self, lines, depth):
        if depth > 20:
            raise AsmError("blocks nested more than 20 deep")
        i = 0
        while i < len(lines):
            self.line, text = lines[i]
            text = text.split(";")[0].strip()
            label = re.match(rf"({NAME})\s*:", text)
            if label:
                self.define(label[1], self.at[self.section])
                text = text[label.end():].strip()
            word, _, rest = text.partition(" ")
            rest = rest.strip()
            if word in BLOCKS:
                if label:
                    raise AsmError(f"put the label on its own line before {word}")
                body, i = self.body(lines, i)
                self.open(word, rest, body, depth)
            elif word:
                self.statement(word, rest, depth)
            i += 1

    def open(self, word, rest, body, depth):
        args = split(rest)
        if word == ".if":
            chosen, level = [[], []], 0
            side = 0
            for number, text in body:
                first = (text.split(";")[0].split() or [""])[0]
                level += (first in BLOCKS) - (first in BLOCKS.values())
                if first == ".else" and level == 0:
                    if side:
                        self.line = number
                        raise AsmError("second .else")
                    side = 1
                else:
                    chosen[side].append((number, text))
            self.block(chosen[0 if evaluate(rest, self.symbols) else 1], depth + 1)
        elif word == ".rept":
            if len(args) not in (1, 2):
                raise AsmError(".rept needs a count and at most one name")
            count = evaluate(args[0], self.symbols)
            if not 0 <= count <= SIZE:
                raise AsmError(f"count {count} is outside 0 to {SIZE}")
            for n in range(count):
                self.block(self.fill(body, dict([(args[1], n)] if args[1:] else [])), depth + 1)
        else:
            name, _, params = rest.partition(" ")
            if not re.fullmatch(NAME, name) or name in MNEMONICS or name in self.macros:
                raise AsmError(f"macro name '{name}' is not a name or is already used")
            self.macros[name] = split(params), body

    @staticmethod
    def fill(body, values):
        for name, value in values.items():
            body = [(n, text.replace("{%s}" % name, str(value))) for n, text in body]
        return body

    def statement(self, word, rest, depth):
        left = re.search(r"\{.*?\}", rest)
        if left and word != ".assert":
            raise AsmError(f"nothing replaces {left[0]}")
        args = split(rest)
        if word in self.macros:
            params, body = self.macros[word]
            if len(args) != len(params):
                raise AsmError(f"{word} needs {len(params)} operands, got {len(args)}")
            self.uses += 1
            self.block(self.fill(body, dict(zip(params, args)) | {"@": self.uses}), depth + 1)
        elif word in MNEMONICS:
            if self.section != "program":
                raise AsmError("instruction in data memory, use .thread or .org first")
            self.place((word, args))
        elif word.startswith("."):
            self.directive(word, args, rest)
        else:
            raise AsmError(f"no instruction or macro '{word}'")

    def directive(self, word, args, rest):
        counts = {".param": (1, 2), ".equ": (2,), ".thread": (1,), ".org": (1,), ".data": (1,),
                  ".space": (1,), ".word": range(1, SIZE + 1), ".assert": range(1, 100)}
        if word not in counts:
            raise AsmError(f"no directive '{word}'")
        if len(args) not in counts[word]:
            raise AsmError(f"wrong number of operands for {word}")

        def number(text, high, what):
            value = evaluate(text, self.symbols)
            if not 0 <= value <= high:
                raise AsmError(f"{what} {value} is outside 0 to {high}")
            return value

        if word == ".param":
            if args[0] in self.defines:
                self.define(args[0], self.defines.pop(args[0]))
            elif len(args) == 1:
                raise AsmError(f"{args[0]} has no default, give -D {args[0]}=VALUE")
            else:
                self.define(args[0], evaluate(args[1], self.symbols))
        elif word == ".equ":
            self.define(args[0], evaluate(args[1], self.symbols))
        elif word == ".assert":
            if not evaluate(args[0], self.symbols):
                raise AsmError(rest.partition(",")[2].strip() or f"assertion failed: {args[0]}")
        elif word == ".thread":
            self.section, self.at["program"] = "program", 256 * number(args[0], 3, "thread")
        elif word == ".org":
            self.section, self.at["program"] = "program", number(args[0], SIZE - 1, "address")
        elif word == ".data":
            self.section, self.at["data"] = "data", number(args[0], SIZE - 1, "address")
        elif self.section != "data":
            raise AsmError(f"{word} needs .data first")
        elif word == ".word":
            for arg in args:
                self.place(arg)
        else:
            for _ in range(number(args[0], SIZE, "count")):
                self.place("0")


def assemble(path, **defines):
    """Return (program, data), two lists of 1024 integers."""
    for name, value in defines.items():
        if type(value) is not int:
            raise AsmError(f"{name}={value!r} is not an integer")
    with open(path, encoding="utf-8") as source:
        return Assembler(str(path), defines).run(source.read())


def main():
    parser = argparse.ArgumentParser(description="Assemble one program for docs/isa.md.")
    parser.add_argument("file")
    parser.add_argument("-D", metavar="NAME=VALUE", action="append", default=[])
    parser.add_argument("-o", metavar="OUT.hex", help="2048 lines: program, then data")
    options = parser.parse_args()
    try:
        defines = {}
        for item in options.D:
            name, _, value = item.partition("=")
            if name in defines:
                raise AsmError(f"-D {name} is given twice")
            defines[name] = evaluate(value, {})
        program, data = assemble(options.file, **defines)
    except (AsmError, OSError) as error:
        sys.exit(f"error: {error}")
    if options.o:
        with open(options.o, "w", encoding="ascii", newline="\n") as out:
            out.writelines(f"{word:08x}\n" for word in program + data)
    used = sum(word != (8 << 28 | 1 << 18 | a) for a, word in enumerate(program))
    print(f"{options.file}: {used} instructions")


if __name__ == "__main__":
    main()
