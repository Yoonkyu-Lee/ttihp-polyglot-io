; I2C controller. Thread 0 runs the transfers, thread 1 watches whether the bus is busy.
        .param ADDR, 0x50
        .param RATE, 400000
        .assert ADDR >= 0 and ADDR < 128, ADDR has 7 bits
        .assert RATE == 100000 or RATE == 400000, RATE is 100000 or 400000
        .equ SDA, uio3
        .equ SCL, uio4
        .equ GO, uio6
        .equ SDAM, 1 << (SDA - uio0)
        .equ SCLM, 1 << (SCL - uio0)

        ; Clocks at 60 MHz. LOW counts from driving scl low, the others from seeing the line high.
        ; Intent: the UM10204 minimum plus the slowest allowed edge.
        .if RATE == 400000
        .equ LOW, 104
        .equ HIGH, 44
        .equ FREE, 100
        .else
        .equ LOW, 332
        .equ HIGH, 268
        .equ FREE, 348
        .endif
        .equ HOLD, 28                   ; sda changes this long after scl is driven low

        ; A 50 ns pulse that an input flop catches a clock late passes the longest filter as 4 clocks,
        ; which is one slot. So every level change is looked at again in the next slot.
        .macro rise
up{@}:  wait SCL, 1
        bpin SCL, 0, up{@}
        .endm

        .data 0
BUSY_:  .word 0
RAW:    .space 4                        ; received byte and its acknowledge bit
FRAME:  .space 4                        ; byte to write back in bits 15:8

        ; r0 = 0, r1 bits to send, r2 received bits, r3 count, r4 bits where reading 0 means that
        ; another controller won, r5 link, r6 temporary
        .thread 0
        cfg FILTUIO, (SDAM | SCLM) << 8 | 3
        cfg OD, (SDAM | SCLM) << 8 | SDAM | SCLM
        cfg CANCEL, SCL                 ; cancel while scl is low
        mov r0, 0
done:   wait GO, 0
        wait GO, 1

again:  mov r1, ADDR << 9 | 0x80
        jal r5, begin
        bany r2, 1, stop
        mov r1, 0 << 8 | 0x80
        jal r5, write
        bany r2, 1, stop

        jal r6, fall                    ; repeated START
        wait TIME, 1, rel SDA
        add r7, r7, LOW - HOLD
        wait TIME, 1, rel SCL
        rise
        in r7, NOW
        add r7, r7, FREE
        mov r1, ADDR << 9 | 0x180
        bpin SDA, 1, repeat
        bpin SDA, 0, lost
repeat: wait TIME, 1, set SDA 0, cancel ended
        jal r5, hold
        bany r2, 1, stop
        .rept 4, i
        mov r1, 0xFF00 | ({i} == 3) << 7
        mov r4, ({i} == 3) << 8
        jal r5, frame
        st r2, r0, RAW + {i}
        .endr
        jal r5, finish
        .rept 4, i
        ld r1, r0, RAW + {i}
        shl r1, r1, 7
        xor r1, r1, 0xFF00
        or r1, r1, 0x80
        st r1, r0, FRAME + {i}
        .endr

        mov r1, ADDR << 9 | 0x80
        jal r5, begin
        bany r2, 1, stop
        mov r1, 8 << 8 | 0x80
        jal r5, write
        bany r2, 1, stop
        .rept 4, i
        ld r1, r0, FRAME + {i}
        jal r5, write
        bany r2, 1, stop
        .endr
stop:   jal r5, finish
        jmp done

ended:  bpin SCL, 1, repeat
lost:   out REL, r0, SDAM | SCLM
        jmp again

        ; STOP
finish: jal r6, fall
        wait TIME, 1, set SDA 0
        add r7, r7, LOW - HOLD
        wait TIME, 1, rel SCL
        rise
        in r7, NOW
        add r7, r7, HIGH
free:   wait TIME, 1, rel SDA, cancel giveup
        ; The watcher must see this STOP before the next begin looks.
over:   ld r6, r0, BUSY_
        bne r6, 0, over
        jmp r5
giveup: bpin SCL, 1, free
        out REL, r0, SDAM | SCLM
        jmp over

        ; Ends the high period of scl. r7 = when sda may change.
fall:   wait TIME, 1, set SCL 0, cancel fallen
        in r7, NOW
        add r7, r7, HOLD - 4
        jmp r6
fallen: bpin SCL, 1, fall
        out UIO, r0, SCLM
        in r7, NOW
        add r7, r7, HOLD - 20
        jmp r6

        ; START once the bus has been free long enough, then the byte in r1.
begin:  ld r6, r0, BUSY_
        bne r6, 0, begin
        in r7, NOW
        add r7, r7, FREE
        wait TIME, 1
        ld r6, r0, BUSY_
        bne r6, 0, begin
        out UIO, r0, SDAM
hold:   in r7, NOW
        add r7, r7, HIGH

        ; Eight bits and the acknowledge. Starts and returns with scl high and r7 = when to end that:
        ; the caller prepares the next byte in the high period, where there is time for it.
write:  rev r4, r1
        and r4, r4, 0xFF
frame:  mov r3, 9
bit:    wait TIME, 1, set SCL 0, cancel early
        in r7, NOW
        add r7, r7, HOLD - 4
        wait TIME, 1, outl SDA r1
        add r7, r7, LOW - HOLD
clock:  wait TIME, 1, rel SCL
        rise                            ; waits while the target stretches
        in r7, NOW
        add r7, r7, HIGH - 8
look:   bpin SDA, 1, look1
        bpin SDA, 1, look
        bany r4, 1, lost
        shl r2, r2, 1
        shr r4, r4, 1
        sub r3, r3, 1
        bne r3, 0, bit
        jmp r5
look1:  bpin SDA, 0, look
        wait ONE, 1, inl r2 ONE
        shr r4, r4, 1
        sub r3, r3, 1
        bne r3, 0, bit
        jmp r5
early:  bpin SCL, 1, bit
        out UIO, r0, SCLM               ; another controller ended the high period some slots ago
        wait ONE, 1, outl SDA r1
        in r7, NOW
        add r7, r7, LOW - 20
        jmp clock

        .thread 1
        cfg CANCEL, SCL
        mov r0, 0
        mov r1, 1
        st r0, r0, BUSY_
watch:  rise
        bpin SDA, 1, high
low1:   wait SDA, 1, cancel check1
        bpin SDA, 0, low1
        st r0, r0, BUSY_                ; STOP
high:   wait SDA, 0, cancel check2
        bpin SDA, 1, high
        st r1, r0, BUSY_                ; START
        jmp low1
check1: bpin SCL, 1, low1
        jmp watch
check2: bpin SCL, 1, high
        jmp watch
