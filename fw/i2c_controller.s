; I2C controller. Thread 0 runs the transfers, thread 1 watches whether the bus is busy. With OWN, thread 2
; is also a 16-byte target at that address, as in i2c_target.s: a controller that loses the address to
; another one may be the target that one is calling (UM10204 3.1.8).
        .param ADDR, 0x50
        .param RATE, 400000
        .param OWN, -1                  ; -1 for none
        .assert ADDR >= 0 and ADDR < 128, ADDR has 7 bits
        .assert RATE == 100000 or RATE == 400000, RATE is 100000 or 400000
        .assert OWN == -1 or OWN >= 8 and OWN < 0x78, OWN is reserved
        ; Thread 2 touches sda only after its own address, and then thread 0 has lost or was idle.
        .assert OWN != ADDR, OWN and ADDR must differ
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

        .if OWN >= 0
        .macro ownfall
down{@}: wait SCL, 0
        bpin SCL, 1, down{@}
        .endm

        .data 32
MEM:    .space 16

        ; r0 = 0, r1 received bits, r2 bits to send, r3 count, r4 r5 links, r6 position
        .thread 2
        cfg CANCEL, SCL
        mov r0, 0
        mov r6, 16
clear:  sub r6, r6, 1
        st r0, r6, MEM
        bne r6, 0, clear

own_quiet:
        rise
        wait SDA, 1, cancel own_quiet
        bpin SDA, 0, own_quiet
own_free:
        wait SDA, 0, cancel own_quiet
        bpin SDA, 1, own_free
own_start:
        wait SDA, 1, cancel own_address
        bpin SDA, 0, own_start
        jmp own_free

own_address:
        bpin SCL, 1, own_start
        jal r5, own_receive
        beq r1, OWN << 1, own_write
        beq r1, OWN << 1 | 1, own_read
        jmp own_quiet

own_write:
        out UIO, r0, SDAM
        jal r4, own_acked
        jal r5, own_receive
        out UIO, r0, SDAM
        and r6, r1, 15
        jal r4, own_acked
own_store:
        jal r5, own_receive
        out UIO, r0, SDAM
        st r1, r6, MEM
        add r6, r6, 1
        and r6, r6, 15
        jal r4, own_acked
        jmp own_store

        ; Intent: change sda at least 300 ns after scl started to fall, and within 900 ns.
own_acked:
        rise
        ownfall
        nop
        nop
        out REL, r0, SDAM
        jmp r4

own_read:
        out UIO, r0, SDAM
        ld r2, r6, MEM
        shl r2, r2, 8
        rise
        ownfall
        nop
own_more:
        mov r3, 8
own_send:
        wait ONE, 1, outl SDA r2
        rise
        ownfall
        sub r3, r3, 1
        bne r3, 0, own_send
        out REL, r0, SDAM
        add r6, r6, 1
        and r6, r6, 15
        ld r2, r6, MEM
        shl r2, r2, 8
        mov r3, 1
        jal r5, own_bit
        bnone r1, 1, own_more
        jmp own_quiet

        ; Shifts r3 bits into r1 and returns with scl low. Leaves for good on START or STOP.
own_receive:
        mov r1, 0
        mov r3, 8
own_bit:
        rise
own_look:
        bpin SDA, 1, own_look1
        bpin SDA, 1, own_look
        shl r1, r1, 1
        sub r3, r3, 1
own_zero:
        wait SDA, 1, cancel own_zeroend
        bpin SDA, 0, own_zero
        jmp own_free                    ; STOP
own_zeroend:
        bpin SCL, 1, own_zero
        bne r3, 0, own_bit
        jmp r5
own_look1:
        bpin SDA, 0, own_look
        wait ONE, 1, inl r1 ONE
        sub r3, r3, 1
own_one:
        wait SDA, 0, cancel own_oneend
        bpin SDA, 1, own_one
        jmp own_start                   ; START
own_oneend:
        bpin SCL, 1, own_one
        bne r3, 0, own_bit
        jmp r5
        .endif
