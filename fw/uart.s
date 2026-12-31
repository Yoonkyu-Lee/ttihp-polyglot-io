; UART echo. Thread 0 samples rx, thread 1 checks characters, thread 2 sends.
        .param CLK, 60000000
        .param BAUD, 115200
        .param PARITY, 0        ; 0 none, 1 even, 2 odd
        .param STOP, 1
        .equ RX, ui2
        .equ TX, uo0
        .equ ERR, 1 << 1        ; uo1
        .equ BRK, 1 << 2        ; uo2

        .equ P, round(CLK, BAUD)
        .assert P >= 60 and P < 32768, BAUD is out of range
        .assert PARITY >= 0 and PARITY <= 2, PARITY is 0, 1 or 2
        .assert STOP == 1 or STOP == 2, STOP is 1 or 2
        .equ NB, 8 + (PARITY != 0)
        ; Each bit is the majority of three samples D apart: a pulse shorter than D cannot flip it.
        .equ D, max(8, round(P, 8))

        .equ RAWN, 8            ; ring thread 0 -> 1; an empty entry is 0
        .equ TXN, 64            ; ring thread 1 -> 2; an empty entry is 0

        .data 0
MAJ:    .word 0, 0, 0, 1, 0, 1, 1, 1
RAW:    .space RAWN
TXQ:    .space TXN

        .macro sample r
        wait TIME, 1, inl {r} RX
        add r7, r7, D
        wait TIME, 1, inl {r} RX
        add r7, r7, D
        wait TIME, 1, inl {r} RX
        .endm

        .thread 0
        mov r6, RAWN - 1
        mov r5, 1 << NB
        jmp idle
stop:   sample r4
        st r4, r6, RAW          ; 1, d0 .. d7, parity, three stop samples
idle:   wait RX, 1              ; after a low stop bit this waits for the line to recover
        wait RX, 0
        in r7, NOW
        add r7, r7, P / 2 - D - 6       ; about 6 clocks passed between the pad edge and NOW
        sample r2
        add r7, r7, P - 2 * D
        and r3, r2, 7
        ld r3, r3, MAJ
        bne r3, 0, idle         ; false start
        mov r4, 1
        add r6, r6, 1
        and r6, r6, RAWN - 1
bit:    sample r2
        add r7, r7, P - 2 * D
        and r3, r2, 7
        ld r3, r3, MAJ
        shl r4, r4, 1
        or r4, r4, r3
        blt r4, r5, bit
        jmp stop

        .thread 1
        mov r0, 0
        mov r6, RAWN
clear1: sub r6, r6, 1
        st r0, r6, RAW
        bne r6, 0, clear1
        mov r4, 0
        mov r5, 1 << NB
check:  ld r1, r6, RAW
        beq r1, 0, check
        st r0, r6, RAW
        add r6, r6, 1
        and r6, r6, RAWN - 1
        and r2, r1, 7
        ld r2, r2, MAJ
        shr r1, r1, 3
        bne r2, 0, framed
        beq r1, r5, isbreak     ; every bit was 0, stop bit included
error:  in r2, UO
        xor r2, r2, ERR
        out UO, r2, ERR
        jmp check
isbreak:
        in r2, UO
        xor r2, r2, BRK
        out UO, r2, BRK
        jmp check
framed:
        .if PARITY
        xor r3, r1, r5
        shr r2, r3, 8
        xor r3, r3, r2
        shr r2, r3, 4
        xor r3, r3, r2
        shr r2, r3, 2
        xor r3, r3, r2
        shr r2, r3, 1
        xor r3, r3, r2
        and r3, r3, 1
        bne r3, PARITY - 1, error
        .endif
        rev r1, r1              ; to start, d0 .. d7, parity, stop from bit 0 up
        shr r1, r1, 15 - NB
        xor r1, r1, 1
        or r1, r1, (0xFFFF << (NB + 1)) & 0xFFFF
        st r1, r4, TXQ
        add r4, r4, 1
        and r4, r4, TXN - 1
        jmp check

        .thread 2
        mov r0, 0
        mov r6, TXN
clear2: sub r6, r6, 1
        st r0, r6, TXQ
        bne r6, 0, clear2
empty:  ld r1, r6, TXQ
        beq r1, 0, empty
        in r7, NOW
        add r7, r7, 24          ; the slot of the first send
load:   st r0, r6, TXQ
        add r6, r6, 1
        and r6, r6, TXN - 1
        mov r3, 1 + NB + STOP
send:   wait TIME, 1, outr TX r1
        add r7, r7, P
        sub r3, r3, 1
        bne r3, 0, send
        ld r1, r6, TXQ          ; a waiting character follows without a gap
        bne r1, 0, load
        wait TIME, 1
        jmp empty
