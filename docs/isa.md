# Instruction set

Status: draft. Frozen by the git tag `freeze`. Numbers marked *(target)* are not measured on the final design.

One rule settles everything that happens in the same clock: **in clock n every part reads the state as it was at the start of the clock, and all changes take effect at its end.** The exceptions are listed under *Same clock*.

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

After reset every `uio` pin is released and every `uo` pin is 1. Driving a pin sets level and direction in the same clock. The level bit of a released pin is not defined. Writing an input or an index above 23, and releasing a `uo` pin, do nothing. Ports read indices 24-31 as 0.

**Open drain.** On a `uio` pin set to open drain, writing 1 releases the pin, whoever writes it, and makes its level bit 0. So between writes of 0 and 1 only the direction changes and the chip never drives the line high. Set a pin to open drain before driving it: after a push-pull 1, the first write still changes both bits. Changing the setting does not change the pin until it is written again.

**Ownership.** The owner of a pin is the lowest-numbered port whose transmitter is enabled and whose output index is that pin. Only the owner changes an owned pin; writes by threads and other ports do nothing. A port changes no other pin, so a port whose transmitter is off never releases one. A pin keeps its level and direction when its owner changes.

**Edges.** A pin shows an edge in clock n when its level differs from its level in clock n - 1. The filter of a `ui` or `uio` pin with length f works on the synchronized pad `s`:

```text
if s == level:       count = 0
elif count >= f:     level = s; count = 0      # the new level is used in this same clock
else:                count = count + 1
```

Changing f keeps `count`. A pulse shorter than f clocks is removed and one of f + 1 clocks or more passes; in between, or when a sample catches an edge late, it can go either way. With f = 3 a pulse of 50 ns at 60 MHz is such a case: firmware that must ignore it looks at the level again one slot later, as the I2C programs do.

## Encoding

`op` is bits 31:28. A field with the same name has the same position in every instruction unless given again. Reserved encodings do nothing and take one slot; other unused bits are ignored. Arithmetic is modulo 2^16, instruction addresses modulo 1024, `imm8` is zero-extended. `b` is register `rb` when bit 18 is 0, or the immediate when bit 18 is 1.

| op | Mnemonic | Fields | Effect |
|---|---|---|---|
| 0 | `ADD SUB AND OR` | rd 27:25, ra 24:22, rb 21:19, imm? 18, fn 17:16, imm16 15:0 | fn 0-3. `rd = ra op b` |
| 1 | `XOR MOV SHL SHR` | same | fn 0-3. `MOV` gives `b`. Shifts are logical, by `b[3:0]` |
| 2 | `CRCL CRCR REV` | same | fn 0-2. `CRCL`: `(ra << 1) ^ (ra[15] ? b : 0)`. `CRCR`: `(ra >> 1) ^ (ra[0] ? b : 0)`. `REV`: `b` with its 16 bits reversed |
| 3 | `LD` | rd, ra, offset 9:0 | `rd = data[(ra + offset) mod 1024]` |
| 4 | `ST` | ra, rb, offset 9:0 | `data[(ra + offset) mod 1024] = rb` |
| 5 | `IN` | rd, source 2:0 | 0 `PINS` {uio, ui}; 1 `UO`; 2 `NOW`; 3 `STAMP`; 4 `FLAGS`: indices 26-31 in bits 2-7; 5 `TID` thread number. Other bits are 0 |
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
| 1 | `PUT b, n` | arg = n - 1. Hand the port a word of n bits (1-16). Discarded if `ABT` is 1 or the transmitter is off; otherwise repeats while `TXE` is 0 |
| 2 | `SCHED b, v` | at time `b`, set the port's output pin: v = arg[1:0]: 0 low, 1 high, 2 release. Replaces a waiting schedule. Discarded if `ABT` is 1 or the transmitter is off |
| 3 | `GET rd` | arg[0] = 0, rd 27:25. Take the received word. Repeats while `RXF` is 0 |
| 3 | `CLR what` | arg[0] = 1. arg[1]: reset the transmit side. arg[2]: reset the receive side. arg[3]: clear `OVF`, `UDF` and `ABT` only |

`PUT` and `GET` cannot be cancelled. Where the other side may stop, `WAIT` for `TXE` or `RXF` with cancel first.

| Word | Scope | Bits |
|---|---|---|
| 0 `FILTUI`, 1 `FILTUIO` | chip | 15:8 which pins to change, 1:0 filter length f |
| 2 `OD` | chip | 15:8 which `uio` pins to change, 7:0 open drain |
| 3 `CANCEL` | thread | 5 level, 4:0 index |
| 4 `TX` | port | 15 enable, 14 msb first, 13 source (0 timer, 1 edge), 12:11 edge (0 falling, 1 rising, 2-3 both), 10:6 clock index, 0 early |
| 5 `RX` | port | 15 enable, 14 msb first, 13 source, 12:11 edge, 10:6 clock index, 4:0 data index |
| 6 `CTL` | port | 15:12 receive length - 1, 11:7 output index, 6 gate enable, 5 open level, 4:0 gate index |
| 7 `TPER`, 8 `RPER` | port | bit period P in clocks - 1 (P is 1-65536) |

Every configuration word is 0 after reset. Writing `TX` or `TPER`, or `CLR` arg[1], resets the transmit side: the word being sent, the waiting word, the schedule, `owed`, `UDF` and `ABT` are gone, and the pin keeps its state. Writing `RX` or `RPER`, or `CLR` arg[2], resets the receive side: the partial word, the received word and `OVF` are gone, and `STAMP` stays. Writing `CTL` resets both. Other `CFG` and `CLR` forms do not touch the port.

## Ports

A port is one word buffer and one shifter in each direction. The text says what it is for; the code decides. In the code, the definitions use the state at the start of the clock, then the lines below them run from top to bottom.

**Bit order.** With msb first, a word of n bits is sent from bit n - 1 down to bit 0, and a received word has its first bit in bit n - 1. Otherwise bit 0 comes first. Unused high bits of a received word are 0.

**Gate.** With the gate enabled the port works only while the gate pin has the open level. When the gate closes, everything unfinished is dropped and `ABT` is set. `ABT` stays until cleared and blocks `PUT` and `SCHED`, so a word written too late for one transfer can never appear in the next. A word put in while the gate is closed and `ABT` is 0 waits for the gate.

```text
open    = gate disabled, or the gate pin has the open level
closing = not open, and it was open in the previous clock    # never in the clock after reset or a CTL write
```

**Transmit.** `TXE` = not `full`. `BUSY` = `active` or `full` or `scheduled`. `left` counts the bits after the one on the pin, so the last bit lasts until the next edge or a full period.

```text
edge   = enabled, open, source is edge, and the clock pin shows a selected edge
expire = enabled, open, source is timer, active, and timer == 0
ask    = (edge or expire) and (not active or left == 0)
back   = the clock pin shows an edge that is not selected
load   = enabled, open, full, and (ask, or not active and (source is timer, or early, or owed and not back))

if load:                  active = 1; full = 0; owed = 0; left = n - 1; timer = P - 1; drive the first bit
elif ask:                 active = 0; if edge: UDF = 1; owed = 1
elif edge or expire:      left = left - 1; timer = P - 1; drive the next bit
elif active:              timer = timer - 1
if back:                  owed = 0

if scheduled and open and signed16(now - time) >= 0:  scheduled = 0; drive the scheduled value
if not open:              active = 0; owed = 0; release the output pin
if closing:               full = 0; scheduled = 0; ABT = 1
```

A later line wins over an earlier one for the pin; a shifted bit hidden by a schedule is lost, and the shifter goes on. `owed` means that an edge has asked in vain and the clock pin has not gone back since: a word that comes a little late is still driven at once instead of one bit late.

**Receive.** `RXF` = `full`.

```text
edge   = enabled, open, and the clock pin shows a selected edge
start  = edge, source is timer, not active
sample = edge if the source is edge; otherwise enabled, open, active, and timer == 0

if start:                 active = 1; count = 0; timer = floor((P - 1) / 2); STAMP = now
elif sample:
    if source is edge:    STAMP = now
    if source is timer, count == 0, one edge selected, and the clock pin is back at its level before that edge:
                          active = 0                                    # false start
    else:                 store the data pin as the next bit; count = count + 1; timer = P - 1
        if count == n:    active = 0; count = 0      # this sample was the last bit of the word
                          if full and no GET takes it in this clock:  OVF = 1    # the new word is dropped
                          else:  buffer = the word with this last bit; full = 1
elif active:              timer = timer - 1
if not open:              active = 0; count = 0
```

`STAMP` is the time of the latest edge, not of the word in the buffer: with an edge source it moves on with every further bit, also while that word waits for a `GET`.

**Same clock.** Only one thread executes in a clock, so port instructions never meet each other. Against the port's own events in clock n:

- `PUT` and `GET` look at `TXE`, `RXF` and `ABT` at the start of the clock. A word put in clock n can be loaded from clock n + 1 on.
- A `PUT` or `SCHED` that would take effect in the clock of a closing gate is discarded. A `PUT` that finds `TXE` 0 repeats as usual and meets `ABT` in its next slot.
- A schedule that is due in the clock of a new `SCHED` still happens; the new one counts from clock n + 1 on.
- A reset of a side wins over all other changes of that side in that clock, including a shifted or scheduled bit. A gate that is not open still releases the pin, and a closing gate still sets `ABT` unless the reset came from writing `CTL`.
- With `CLR` arg[3], an event that sets a flag wins, unless the same `CLR` resets that side.

## Exact clocks

"Clock n" is the clock in which `now` = n.

| Event | Clock |
|---|---|
| Thread t executes | n = 3 + t + 4k |
| Pad level seen in clock n, filter length f | for a level that stays: the pad at the rising edge that starts clock n - 1 - f. The filter code decides for short pulses |
| Thread writes a pin in clock n | pad changes at the edge that ends clock n |
| Register or data memory written in clock n | the next instruction of any thread sees it; a load right after a store gives the stored value |
| Edge or closed gate seen in clock n | port output changes at the edge that ends clock n |
| `CFG` word written in clock n | used from clock n + 1 on; a reset it causes on the port acts in clock n |
| `PUT` in clock n, idle port that loads at once | first bit at the edge that ends clock n + 1; with the timer source, bit i follows iP clocks later |
| `SCHED` in clock n for time t | pad changes at the edge that ends the first clock m after n with `signed16(m - t) >= 0` |
| Start edge seen in clock n, period P | samples in clocks n + 1 + floor((P - 1) / 2) + iP |

So, without a filter, an external edge reaches a port output after 2 to 3 clocks, plus one if the synchronizer resolves late, and a thread output 0 to 3 clocks after that.

## Reset and loading

`rst_n` low resets everything except the memories, which keep their contents, and the registers, which are undefined afterwards. It passes two flip-flops: clock 0 starts one clock after the rising edge that first samples it high (one more if the first flip-flop resolves late), and a reset begins with the same delay. Only the `uio` pins do not wait for the clock: they are released as soon as `rst_n` is low and stay released until clock 0. From the first clock of the reset on, nothing is written to the memories. Hold it, and `ui7`, for at least 8 clocks, and keep `ui7` for 4 clocks after it. If `ui7` is 0 when reset ends, thread t starts at address 256t. The memories are undefined after power-up, so the first reset must have `ui7` = 1.

If `ui7` is 1 when reset ends, the threads stay stopped and the chip loads: each rising edge of `ui1` shifts in `ui0`, msb first, 32 bits per word. Words 0-1023 go to program memory, words 1024-2047 to data memory (low 16 bits). Loading may stop after any word; word 2048 would be word 0 again. Words that are not loaded keep what they had, and all four threads start at the next reset, so the image needs at least one instruction at 0, 256, 512 and 768; a jump to itself stops a thread. The assembler fills unused words with that. Hold `ui0` from 1 clock before to 2 clocks after the edge, and `ui1` high and low for at least 2 clocks each. Then reset again with `ui7` = 0. After reset all pins, including `ui0`, `ui1` and `ui7`, belong to the firmware.
