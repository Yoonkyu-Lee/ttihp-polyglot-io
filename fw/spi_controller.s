; SPI controller. Thread 0 makes cs and sck, thread 3 follows them on the output pins like a target.
        .param CLK, 60000000
        .param MODE, 0
        .param LSB, 0
        .param RATE, 1000000
        .assert MODE >= 0 and MODE <= 3, MODE is 0 to 3
        .assert LSB == 0 or LSB == 1, LSB is 0 or 1
        .equ GO, uio5
        .equ CS, uo3
        .equ SCK, uo4
        .equ MOSI, uo5
        .equ MISO, ui6
        .equ FIRST, 0x1D
        .equ BYTES, 4

        .equ CPOL, MODE >> 1
        .equ CPHA, MODE & 1
        .equ S, CPOL == CPHA            ; SCK level after the sampling edge

        ; A thread moves pins every 4 clocks and needs 4 slots per bit, so the period is a multiple
        ; of 4 and at least 16 clocks. Rates that do not fit become slower.
        .equ P, max(16, 4 * ceil(CLK, 4 * RATE))
        .assert P < 32768, RATE is too low
        ; The time from the shifting to the sampling edge is the longer part: the target answers in it.
        .equ HOLD, P / 8 * 4
        .equ SETUP, P - HOLD

        .data 0
NEXT:
        .rept 256, i
        .if LSB
        .word rev((rev({i}, 8) + 1) & 255, 8) << 8
        .else
        .word (({i} + 1) & 255) << 8
        .endif
        .endr

        .thread 0
        wait ONE, 1, set SCK CPOL
again:  wait GO, 0
        wait GO, 1, set CS 0
        in r7, NOW
        add r7, r7, P
        .rept 8 * BYTES
        wait TIME, 1, set SCK 1 - CPOL
        .if CPHA
        add r7, r7, SETUP
        .else
        add r7, r7, HOLD
        .endif
        wait TIME, 1, set SCK CPOL
        .if CPHA
        add r7, r7, HOLD
        .else
        add r7, r7, SETUP
        .endif
        .endr
        add r7, r7, P / 2
        wait TIME, 1, set CS 1
        add r7, r7, P
        wait TIME, 1
        jmp again

        ; Thread 3 acts 3 clocks after thread 0: it reads miso as it was 1 clock after the sampling edge.
        .thread 3
        cfg CANCEL, 1 << 5 | CS
idle:
        .if LSB
        mov r2, rev(FIRST, 8) << 8
        .else
        mov r2, FIRST << 8
        .endif
        .if CPHA
        wait CS, 0
byte:   wait SCK, 1 - S, outl MOSI r2, cancel idle
        mov r1, 0
        wait SCK, S, inl r1 MISO, cancel idle
        .rept 7
        wait SCK, 1 - S, outl MOSI r2, cancel idle
        wait SCK, S, inl r1 MISO, cancel idle
        .endr
        ld r2, r1, NEXT
        .else
        wait CS, 0, outl MOSI r2
byte:   mov r1, 0
        .rept 7
        wait SCK, S, inl r1 MISO, cancel idle
        wait SCK, 1 - S, outl MOSI r2, cancel idle
        .endr
        wait SCK, S, inl r1 MISO, cancel idle
        ld r2, r1, NEXT
        wait SCK, 1 - S, outl MOSI r2, cancel idle
        .endif
        jmp byte
