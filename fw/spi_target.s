; SPI target. Threads 0 to 2 run the same code, each with its own copy of the state. They write the same
; bits, so miso follows the first of them, at most 1 clock after an edge is seen instead of 3. Thread 3
; only releases miso: a cancelled wait would need one more slot for that.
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

        ; Next word to send, msb first, for each received byte. There is one slot between the last
        ; sampling edge and the edge that needs the first bit of the answer.
        .data 0
NEXT:
        .rept 256, i
        .if LSB
        .word rev((rev({i}, 8) + 1) & 255, 8) << 8
        .else
        .word (({i} + 1) & 255) << 8
        .endif
        .endr

        .thread 1
        jmp main
        .thread 2
        jmp main
        .thread 3
release:
        wait CS, 0
        wait CS, 1, rel MISO
        jmp release
        .thread 0
main:   cfg CANCEL, 1 << 5 | CS
idle:
        .if LSB
        mov r2, rev(FIRST, 8) << 8
        .else
        mov r2, FIRST << 8
        .endif
        .if CPHA
        wait CS, 0
byte:   wait SCK, 1 - S, outl MISO r2, cancel idle
        mov r1, 0
        wait SCK, S, inl r1 MOSI, cancel idle
        .rept 7
        wait SCK, 1 - S, outl MISO r2, cancel idle
        wait SCK, S, inl r1 MOSI, cancel idle
        .endr
        ld r2, r1, NEXT
        .else
        wait CS, 0, outl MISO r2
byte:   mov r1, 0
        .rept 7
        wait SCK, S, inl r1 MOSI, cancel idle
        wait SCK, 1 - S, outl MISO r2, cancel idle
        .endr
        wait SCK, S, inl r1 MOSI, cancel idle
        ld r2, r1, NEXT
        wait SCK, 1 - S, outl MISO r2, cancel idle
        .endif
        jmp byte
