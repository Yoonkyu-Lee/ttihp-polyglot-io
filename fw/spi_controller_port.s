; SPI controller with one thread. The thread moves cs and sck; its port follows sck on the output pin,
; shifts mosi out and miso in. Between bytes sck rests until the next byte is known.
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

        ; A thread moves a pin every 4 clocks at most. Rates that do not fit become slower.
        .equ P, max(8, 4 * ceil(CLK, 4 * RATE))
        .assert P < 32768, RATE is too low
        ; The time from the shifting to the sampling edge is the longer part: the target answers in it.
        .equ HOLD, P / 8 * 4
        .equ SETUP, P - HOLD
        .equ LEAD, HOLD * (1 - CPHA) + SETUP * CPHA     ; from the leading to the trailing edge
        .equ TRAIL, P - LEAD

        ; Sets sck and keeps it for the given time.
        .macro edge level, time
        .if P >= 16
        wait TIME, 1, set SCK {level}
        add r7, r7, {time}
        .else
        wait ONE, 1, set SCK {level}
        .if {time} > 4
        nop
        .endif
        .endif
        .endm

        .thread 0
        wait ONE, 1, set SCK CPOL
        cfg CTL, 7 << 12 | MOSI << 7    ; no gate: the thread owns cs
        cfg TX, 1 << 15 | (1 - LSB) << 14 | 1 << 13 | (1 - S) << 11 | SCK << 6 | (1 - CPHA)
        cfg RX, 1 << 15 | (1 - LSB) << 14 | 1 << 13 | S << 11 | SCK << 6 | MISO
again:  wait GO, 0
        clr tx, rx
        mov r1, FIRST
        mov r3, BYTES
        wait GO, 1, set CS 0
        put r1, 8                       ; with CPHA 0 the first bit goes out now
        in r7, NOW
        add r7, r7, P
        .if P < 16
        wait TIME, 1
        .endif
byte:
        .rept 7
        edge 1 - CPOL, LEAD
        edge CPOL, TRAIL
        .endr
        edge 1 - CPOL, LEAD
        edge CPOL, max(TRAIL, 28)       ; 7 slots to the first edge of the next byte
        get r1
        add r1, r1, 1
        put r1, 8                       ; with CPHA 0 late for the edge that wanted it: sent at once
        sub r3, r3, 1
        bne r3, 0, byte
        in r7, NOW
        add r7, r7, P
        wait TIME, 1, set CS 1
        add r7, r7, P
        wait TIME, 1
        jmp again
