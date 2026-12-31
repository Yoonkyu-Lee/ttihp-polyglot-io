# Instruction set

Status: draft. Frozen by the git tag `freeze`. Numbers marked *(target)* are not measured on the final design.

Four threads share one execution unit. A thread executes one instruction every 4 clocks, always on its own clock. `WAIT`, `PUT` and `GET` repeat every 4 clocks until they can finish; nothing else ever takes longer. Each thread also owns one serial port that moves bits on exact clocks, without the thread.

| Resource | Size |
|---|---|
| Clock | 60 MHz *(target)* |
| Program memory | 1024 instructions of 32 bits, shared by all threads |
| Data memory | 1024 words of 16 bits, shared by all threads |
| Registers | 8 per thread, `r0` to `r7`, 16 bits. Undefined after reset. `r7` is also the time that `TIME` compares with |
| `now` | one 16-bit clock counter, 0 in the first clock after reset, wraps |

## Pins

One numbering is used everywhere.

| Index | Name | Meaning |
|---|---|---|
| 0-7 | `ui0`-`ui7` | inputs |
| 8-15 | `uio0`-`uio7` | bidirectional; reads give the real pad level |
| 16-23 | `uo0`-`uo7` | outputs; reads give the driven level |
| 24 | `TIME` | 1 when `now - r7`, as a signed number, is 0 or more |
| 25 | `ONE` | always 1 |
| 26 | `TXE` | this thread's port can take a word |
| 27 | `RXF` | this thread's port holds a received word |
| 28 | `OVF` | a received word was dropped because the previous one had not been read |
| 29 | `UDF` | a clock edge asked for a bit and there was none |
| 30 | `ABT` | the port's gate has closed |
| 31 | `BUSY` | the port is sending, or has a word or a scheduled output waiting |

After reset every `uio` pin is released and every `uo` pin is 1.

**Open drain.** On a `uio` pin set to open drain, writing 1 releases the pin. This holds for every way of writing it, and is applied when the write happens.

**Ownership.** While a port's transmitter is enabled, it owns its output pin: thread writes to that pin do nothing. If several ports name the same pin, the lowest-numbered port owns it. A pin keeps its level and direction when its owner lets go.

## Encoding

`op` is bits 31:28. Reserved encodings do nothing and take one slot. `b` is register `rb` when bit 18 is 0, or the immediate when bit 18 is 1.

| op | Mnemonic | Fields | Effect |
|---|---|---|---|
| 0 | `ADD SUB AND OR` | rd 27:25, ra 24:22, rb 21:19, imm? 18, fn 17:16, imm16 15:0 | fn 0-3. `rd = ra op b` |
| 1 | `XOR MOV SHL SHR` | same | fn 0-3. `MOV` gives `b`. Shifts are logical, by `b[3:0]` |
| 2 | `CRCL CRCR REV` | same | fn 0-2. `CRCL`: `(ra << 1) ^ (ra[15] ? b : 0)`. `CRCR`: `(ra >> 1) ^ (ra[0] ? b : 0)`. `REV`: `b` with its 16 bits reversed |
| 3 | `LD` | rd, ra, offset 9:0 | `rd = data[(ra + offset) mod 1024]` |
| 4 | `ST` | ra, rb, offset 9:0 | `data[(ra + offset) mod 1024] = rb` |
| 5 | `IN` | rd, source 2:0 | 0 `PINS` {uio, ui}; 1 `UO`; 2 `NOW`; 3 `STAMP`; 4 `FLAGS`: indices 26-31 in bits 2-7; 5 `TID` thread number |
| 6 | `OUT` | ra, mask 15:8, group 1:0 | for each mask bit k: 0 `UIO`: drive `uio[k] = ra[k]`; 1 `UO`: `uo[k] = ra[k]`; 2 `REL`: release `uio[k]` |
| 7 | `BEQ BNE BLT BGE BANY BNONE BPIN` | cond 27:25, ra 24:22, rb 21:19, imm? 18, imm8 17:10, target 9:0 | cond 0-5: jump if `ra == b`, `!=`, `<`, `>=` (unsigned), `(ra & b) != 0`, `(ra & b) == 0`. cond 6: index 21:17, level 16; jump if the pin has that level |
| 8 | `JMP` | rd 27:25, ra 24:22, imm? 18, link 17, target 9:0 | jump to `target` (bit 18 = 1) or to `ra` as it was before the instruction. With link, `rd` = address of the next instruction |
| 9 | `WAIT` | act 27:25, r 24:22, index 21:17, level 16, act pin 15:11, cancel? 10, target 9:0 | below |
| 10 | `CFG PUT SCHED GET CLR` | arg 25:22, rb 21:19, imm? 18, sub 17:16, imm16 15:0 | below |

### WAIT

Repeats until the pin at `index` has `level`, then performs the action in that same slot.

| act | Effect |
|---|---|
| 0 | nothing |
| 1, 2 | shift the act pin into `r` from the right (`r = {r[14:0], pin}`), from the left (`r = {pin, r[15:1]}`) |
| 3, 4, 5 | act pin: drive 0, drive 1, release |
| 6, 7 | drive the act pin with `r[15]` then shift `r` left, with `r[0]` then shift `r` right |

If cancel is on and the thread's cancel condition (`CFG CANCEL`) is true in a slot, the instruction jumps to `target` instead and performs no action. Cancel wins over a condition that is met in the same slot.

### Port instructions

| sub | Mnemonic | Effect |
|---|---|---|
| 0 | `CFG arg, b` | write configuration word `arg` |
| 1 | `PUT b, n` | arg = n - 1. Hand the port a word of n bits (1-16). Repeats while `TXE` is 0. While `ABT` is 1 the word is discarded at once |
| 2 | `SCHED b, v` | at time `b`, set the port's output pin: v = arg[1:0]: 0 low, 1 high, 2 release. Replaces a waiting schedule. Discarded while `ABT` is 1 or the transmitter is off |
| 3 | `GET rd` | arg[0] = 0, rd 27:25. Take the received word. Repeats while `RXF` is 0 |
| 3 | `CLR what` | arg[0] = 1. arg[1]: reset the transmit side. arg[2]: reset the receive side. arg[3]: clear `OVF`, `UDF` and `ABT` only |

`PUT` and `GET` cannot be cancelled. Where the other side may stop, `WAIT` for `TXE` or `RXF` with cancel first.

| Word | Scope | Bits |
|---|---|---|
| 0 `FILTUI`, 1 `FILTUIO` | chip | 15:8 which pins to change, 1:0 filter length n. A level counts only after n + 1 equal clocks; this delays the pin by n clocks |
| 2 `OD` | chip | 15:8 which `uio` pins to change, 7:0 open drain |
| 3 `CANCEL` | thread | 5 level, 4:0 index |
| 4 `TX` | port | 15 enable, 14 msb first, 13 source (0 timer, 1 edge), 12:11 edge (0 falling, 1 rising, 2 both), 10:6 clock index, 1:0 first bit |
| 5 `RX` | port | 15 enable, 14 msb first, 13 source, 12:11 edge, 10:6 clock index, 4:0 data index |
| 6 `CTL` | port | 15:12 receive length - 1, 11:7 output pin (8-23), 6 gate enable, 5 open level, 4:0 gate index |
| 7 `TPER`, 8 `RPER` | port | bit period in clocks - 1 |

Every configuration word is 0 after reset. Clock, data and gate indices must be 0-23. Writing `TX` or `TPER` resets the transmit side, `RX` or `RPER` the receive side, `CTL` both. Resetting the transmit side drops the word being sent, the waiting word and the schedule, and clears `UDF` and `ABT`; the pin keeps its state. Resetting the receive side drops the partial word and the received word, and clears `OVF`.

## Ports

**Bit order.** With msb first, a word of n bits is sent from bit n - 1 down to bit 0, and a received word has its first bit in bit n - 1. Otherwise bit 0 comes first. Unused high bits of a received word are 0.

**Transmit, edge source.** Each selected edge of the clock pin moves to the next bit. After the last bit, the edge starts the waiting word; if there is none, `UDF` is set, the port is idle and the pin keeps its last level. An idle port treats a new word by the *first bit* setting: 0, wait for the next edge; 1, drive the first bit at once; 2, drive it at once and ignore the next edge.

**Transmit, timer source.** An idle port drives the first bit at once, then moves on every bit period. A waiting word follows the last bit without a gap. `UDF` is not used.

**Receive, edge source.** Each selected edge samples the data pin as it is in the clock that shows the edge. The last bit of a word moves it to the buffer. If the buffer is still full, the new word is dropped and `OVF` is set; a `GET` in the same clock makes room.

**Receive, timer source.** The selected edge of the clock pin starts a word. The first sample is half a bit period later, the others follow every bit period. With a single edge selected, if the clock pin has gone back to its old level at the first sample, the word is abandoned. Edges are ignored until the word ends.

`STAMP` is `now` in the clock that showed the latest selected receive edge.

**Gate.** With the gate enabled the port works only while the gate pin has the open level. In the clock that shows the gate closed, the port releases its output pin (a `uo` pin keeps its level), drops the word being sent, the waiting word, the schedule and the partial received word, and sets `ABT`. A complete received word stays. The pin stays released until the gate is open and a new bit or schedule drives it. `ABT` stays until cleared, so a word written too late for one transfer can never appear in the next. A gate that is already closed when `CTL` is written does not set `ABT`. A word may be put in while the gate is closed; it waits for the gate.

**Same clock.** For the output pin: gate closed, then schedule, then shifted bit. For flags: setting wins over clearing. For `PUT` against a closing gate: the word is discarded. For a word that arrives in the clock of the edge that needed it: `UDF` is set and the word is treated as new to an idle port.

## Exact clocks

"Clock n" is the clock in which `now` = n.

| Event | Clock |
|---|---|
| Thread t executes | n = 3 + t + 4k |
| Pad level seen in clock n | the pad at the rising edge that starts clock n - 1, plus the filter length |
| Thread writes a pin in clock n | pad changes at the edge that ends clock n |
| Register or data memory written in clock n | visible to the next instruction of any thread |
| Edge or closed gate seen in clock n | port output changes at the edge that ends clock n |
| `PUT` in clock n, idle port, first bit "at once" | pad changes at the edge that ends clock n + 1 |
| `SCHED` in clock n for time t | pad changes at the edge that ends clock max(t, n + 1); a time up to 32767 clocks in the past counts as now |
| Start edge seen in clock n, period P | samples in clocks n + 1 + floor((P - 1) / 2) + iP |

So an external edge reaches a port output after 2 to 3 clocks, plus one if the synchronizer resolves late, and a thread output 0 to 3 clocks after that.

## Reset and loading

`rst_n` low resets everything except the memories and registers. If `ui7` is 0 when reset ends, thread t starts at address 256t. The memories are undefined after power-up, so the first reset must have `ui7` = 1.

If `ui7` is 1 when reset ends, the threads stay stopped and the chip loads: each rising edge of `ui1` shifts in `ui0`, msb first, 32 bits per word. Words 0-1023 go to program memory, words 1024-2047 to data memory (low 16 bits). Loading may stop after any word. Hold `ui0` from 1 clock before to 2 clocks after the edge, and `ui1` high and low for at least 2 clocks each. Then reset again with `ui7` = 0. After reset all pins, including `ui0`, `ui1` and `ui7`, belong to the firmware.
