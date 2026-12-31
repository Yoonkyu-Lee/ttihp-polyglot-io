; SPI target with one thread. The port shifts miso out and releases it with cs. The thread samples mosi
; itself: that gives the byte one slot earlier than waiting for the port's word and getting it.
        .param MODE, 0
        .param LSB, 0
        .assert MODE >= 0 and MODE <= 3, MODE is 0 to 3
        .assert LSB == 0 or LSB == 1, LSB is 0 or 1
        .equ CS, ui3
        .equ SCK, ui4
        .equ MOSI, ui5
        .equ MISO, uio0
        .equ FIRST, 0x96

        .equ CPHA, MODE & 1
        .equ S, (MODE >> 1) == CPHA     ; SCK level after the sampling edge

        .if LSB                 ; the next word for each received byte, both with bit 0 on the left
        .data 0
NEXT:
        .rept 1024, i           ; r1 keeps bits of the byte before, so the table repeats
        .word rev((rev({i} & 255, 8) + 1) & 255, 8)
        .endr
        .endif

        .thread 0
        cfg CTL, MISO << 7 | 1 << 6 | CS        ; the gate is open while cs is low
        ; With CPHA 0 the first bit goes out when the gate opens, before any clock edge.
        cfg TX, 1 << 15 | 1 << 14 | 1 << 13 | (1 - S) << 11 | SCK << 6 | (1 - CPHA)
        cfg CANCEL, 1 << 5 | ABT
        mov r1, 0
idle:   clr tx                          ; also clears ABT
        .if LSB
        put rev(FIRST, 8), 8
        .else
        put FIRST, 8
        .endif
        wait CS, 0
        .if CPHA
        wait SCK, 1 - S, cancel idle
        .endif
        wait SCK, S, inl r1 MOSI, cancel idle
        ; The jump comes after a first bit: after any other edge it could make the next one late.
byte:   wait SCK, 1 - S, cancel idle
        .rept 6
        wait SCK, S, inl r1 MOSI, cancel idle
        wait SCK, 1 - S, cancel idle
        .endr
        wait SCK, S, inl r1 MOSI, cancel idle
        .if LSB
        ld r2, r1, NEXT
        put r2, 8
        .else
        add r2, r1, 1
        put r2, 8                       ; may come after the shifting edge: the port still sends it
        .endif
        wait SCK, 1 - S, cancel idle
        wait SCK, S, inl r1 MOSI, cancel idle
        jmp byte
