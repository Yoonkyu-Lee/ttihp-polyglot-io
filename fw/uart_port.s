; UART echo. The port of thread 0 shifts tx; the thread checks and queues characters. At high rates the
; port also samples rx, once per bit, and the rest of the chip is free. Below, thread 1 samples rx: it
; has the time to take the majority of three samples, which a port cannot do.
        .param CLK, 60000000
        .param BAUD, 115200
        .param PARITY, 0        ; 0 none, 1 even, 2 odd
        .param STOP, 1
        .equ RX, ui2
        .equ TX, uo0
        .equ ERR, 1 << 1        ; uo1
        .equ BRK, 1 << 2        ; uo2

        .equ P, round(CLK, BAUD)
        .assert P >= 40 and P < 32768, BAUD is out of range
        .assert PARITY >= 0 and PARITY <= 2, PARITY is 0, 1 or 2
        .assert STOP == 1 or STOP == 2, STOP is 1 or 2
        ; A received word is start, d0 .. d7, parity, first stop bit, from bit 0 up.
        .equ NR, 10 + (PARITY != 0)
        .equ VOTE, P >= 256
        .equ D, round(P, 16)    ; between the three samples of a bit
        .equ RAWN, 8            ; ring thread 1 -> 0; an empty entry is 0
        .equ QN, 512

        .data 0
MAJ:    .word 0, 0, 0, 1, 0, 1, 1, 1
STOPS:  .word 0, 0, 0, 1 << (NR - 1), 0, 1 << (NR - 1), 1 << (NR - 1), 1 << (NR - 1)
RAW:    .space RAWN
QUEUE:  .space QN               ; frames to send; empty when r4 == r6

        ; r0 is where to read RAW, r3 the stop bit, r4 where to queue, r6 what to send
        .thread 0
        cfg TPER, P - 1
        cfg RPER, P - 1
        cfg CTL, (NR - 1) << 12 | TX << 7
        cfg TX, 1 << 15
        .if VOTE
        mov r0, RAWN
        mov r2, 0
clear:  sub r0, r0, 1
        st r2, r0, RAW
        bne r0, 0, clear
        .else
        cfg RX, 1 << 15 | RX << 6 | RX  ; starts at a falling edge
        .endif
        mov r3, 1 << (NR - 1)
        mov r4, 0
        mov r6, 0

loop:
        .if VOTE
        ld r1, r0, RAW
        beq r1, 0, send
        mov r2, 0
        st r2, r0, RAW
        add r0, r0, 1
        and r0, r0, RAWN - 1
        and r2, r1, 7
        ld r2, r2, STOPS
        shr r1, r1, 3           ; 1, d0 .. d7, parity becomes the word a port would give
        rev r1, r1
        shr r1, r1, 17 - NR
        xor r1, r1, 1
        or r1, r1, r2
        .else
        bpin RXF, 0, send
        get r1
        .endif
        bany r1, r3, framed
        beq r1, 0, zeros
error:  in r2, UO
        xor r2, r2, ERR
        out UO, r2, ERR
        jmp send
zeros:
        .if PARITY == 0         ; a BREAK is low for 11 bit times: look at one more
        .if VOTE
        in r7, NOW
        add r7, r7, P - D - 80  ; about 80 clocks passed since the last stop sample
        .else
        in r7, STAMP
        add r7, r7, (10 * P + P / 2) & 0xFFFF
        .endif
        wait TIME, 1
        bpin RX, 1, error
        .endif
        in r2, UO
        xor r2, r2, BRK
        out UO, r2, BRK
        jmp send
framed:
        .if PARITY
        and r2, r1, 0x3FE
        shr r5, r2, 8
        xor r2, r2, r5
        shr r5, r2, 4
        xor r2, r2, r5
        shr r5, r2, 2
        xor r2, r2, r5
        shr r5, r2, 1
        xor r2, r2, r5
        and r2, r2, 1
        bne r2, PARITY - 1, error
        .endif
        or r1, r1, 1 << NR      ; second stop bit
        st r1, r4, QUEUE
        add r4, r4, 1
        and r4, r4, QN - 1
send:   beq r4, r6, loop
        bpin TXE, 0, loop
        ld r1, r6, QUEUE
        put r1, NR - 1 + STOP
        add r6, r6, 1
        and r6, r6, QN - 1
        jmp loop

        .if VOTE
        .macro sample r
        wait TIME, 1, inl {r} RX
        add r7, r7, D
        wait TIME, 1, inl {r} RX
        add r7, r7, D
        wait TIME, 1, inl {r} RX
        .endm

        .thread 1
        mov r6, RAWN - 1
        mov r5, 1 << (NR - 2)
        jmp idle
stop:   sample r4
        st r4, r6, RAW          ; 1, d0 .. d7, parity, three stop samples
idle:   wait RX, 1              ; after a low stop bit this waits for the line to recover
        wait RX, 0
        in r7, NOW
        add r7, r7, P / 2 - D - 6       ; about 6 clocks passed between the pad edge and NOW
        sample r2
        add r7, r7, P - 2 * D
        and r2, r2, 7
        ld r2, r2, MAJ
        bne r2, 0, idle         ; false start
        mov r4, 1
        add r6, r6, 1
        and r6, r6, RAWN - 1
bit:    sample r2
        add r7, r7, P - 2 * D
        and r2, r2, 7
        ld r2, r2, MAJ
        shl r4, r4, 1
        or r4, r4, r2
        blt r4, r5, bit
        jmp stop
        .endif
