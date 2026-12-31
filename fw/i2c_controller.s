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

        .data 0
BUSY_:  .word 0
RAW:    .space 4                        ; received byte and its acknowledge bit
FRAME:  .space 4                        ; byte to write back in bits 15:8

        ; r0 = 0, r1 bits to send, r2 received bits, r3 count, r4 bits where reading 0 means that
        ; another controller won, r5 link, r6 temporary
        .thread 0
        cfg FILTUIO, (SDAM | SCLM) << 8 | 3     ; drops pulses up to 50 ns
        cfg OD, (SDAM | SCLM) << 8 | SDAM | SCLM
        cfg CANCEL, SCL                 ; cancel while scl is low
        mov r0, 0
done:   wait GO, 0
        wait GO, 1

again:  jal r5, begin
        mov r1, ADDR << 9 | 0x80
        jal r5, write
        bany r2, 1, stop
        mov r1, 0 << 8 | 0x80
        jal r5, write
        bany r2, 1, stop

        wait TIME, 1, rel SDA           ; repeated START
        add r7, r7, LOW - HOLD
        wait TIME, 1, rel SCL
        wait SCL, 1
        bpin SDA, 0, lost
        in r7, NOW
        add r7, r7, FREE
        wait TIME, 1, set SDA 0, cancel lost
        jal r5, hold

        mov r1, ADDR << 9 | 0x180
        jal r5, write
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

        jal r5, begin
        mov r1, ADDR << 9 | 0x80
        jal r5, write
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

lost:   out REL, r0, SDAM | SCLM
        jmp again

        ; START once the bus has been free long enough. Returns like frame.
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
        jmp fall

        ; STOP
finish: wait TIME, 1, set SDA 0
        add r7, r7, LOW - HOLD
        wait TIME, 1, rel SCL
        wait SCL, 1
        in r7, NOW
        add r7, r7, HIGH
        wait TIME, 1, rel SDA, cancel giveup
        ; The watcher must see this STOP before the next begin looks.
over:   ld r6, r0, BUSY_
        bne r6, 0, over
        jmp r5
giveup: out REL, r0, SDAM | SCLM
        jmp over

        ; Eight bits and the acknowledge. Starts and returns with scl low and r7 = when sda may change.
write:  rev r4, r1
        and r4, r4, 0xFF
frame:  mov r3, 9
bit:    wait TIME, 1, outl SDA r1
        add r7, r7, LOW - HOLD
        wait TIME, 1, rel SCL
        wait SCL, 1, inl r2 SDA         ; waits while the target stretches
        in r7, NOW
        add r7, r7, HIGH - 4
        bany r2, 1, kept
        bany r4, 1, lost
kept:   shr r4, r4, 1
        sub r3, r3, 1
        bne r3, 0, fallbit
fall:   wait TIME, 1, set SCL 0, cancel early
low:    in r7, NOW
        add r7, r7, HOLD - 4
        jmp r5
early:  out UIO, r0, SCLM               ; another controller ended the high period first
        jmp low
fallbit:
        wait TIME, 1, set SCL 0, cancel early2
lowbit: in r7, NOW
        add r7, r7, HOLD - 4
        jmp bit
early2: out UIO, r0, SCLM
        jmp lowbit

        .thread 1
        cfg CANCEL, SCL
        mov r0, 0
        mov r1, 1
        st r0, r0, BUSY_
watch:  wait SCL, 1
        bpin SDA, 1, high
low1:   wait SDA, 1, cancel watch
        st r0, r0, BUSY_
high:   wait SDA, 0, cancel watch
        st r1, r0, BUSY_
        jmp low1
