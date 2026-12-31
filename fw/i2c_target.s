; I2C target: 16 bytes behind one address, no clock stretching. One thread.
; Cancel is set to "scl is low" for good. Waiting for an sda change with cancel then tells a START or
; STOP from an ordinary bit in one look at both pins.
        .param ADDR, 0x50
        .param RATE, 400000             ; the same code serves both rates
        .assert ADDR >= 8 and ADDR < 0x78, ADDR is reserved
        .assert RATE == 100000 or RATE == 400000, RATE is 100000 or 400000
        .equ SDA, uio1
        .equ SCL, uio2
        .equ SDAM, 1 << (SDA - uio0)
        .equ SCLM, 1 << (SCL - uio0)

        .data 0
MEM:    .space 16

        ; r0 = 0, r1 received bits, r2 bits to send, r3 count, r4 r5 links, r6 position
        .thread 0
        cfg FILTUIO, (SDAM | SCLM) << 8 | 3     ; drops pulses up to 50 ns
        cfg OD, (SDAM | SCLM) << 8 | SDAM | SCLM
        cfg CANCEL, SCL
        mov r0, 0
        mov r6, 16
clear:  sub r6, r6, 1
        st r0, r6, MEM
        bne r6, 0, clear

quiet:  wait SCL, 1
        wait SDA, 1, cancel quiet
free:   wait SDA, 0, cancel quiet
start:  wait SDA, 1, cancel address
        jmp free

address:
        jal r5, receive
        beq r1, ADDR << 1, write
        beq r1, ADDR << 1 | 1, read
        jmp quiet

write:  out UIO, r0, SDAM
        jal r4, acked
        jal r5, receive
        out UIO, r0, SDAM
        and r6, r1, 15
        jal r4, acked
store:  jal r5, receive
        out UIO, r0, SDAM
        st r1, r6, MEM
        add r6, r6, 1
        and r6, r6, 15
        jal r4, acked
        jmp store

        ; Intent: change sda at least 300 ns after scl started to fall, and within 900 ns.
acked:  wait SCL, 1
        wait SCL, 0
        nop
        nop
        nop
        out REL, r0, SDAM
        jmp r4

read:   out UIO, r0, SDAM
        ld r2, r6, MEM
        shl r2, r2, 8
        wait SCL, 1
        wait SCL, 0
        nop
        nop
more:   mov r3, 8
send:   wait ONE, 1, outl SDA r2
        wait SCL, 1
        wait SCL, 0
        nop
        sub r3, r3, 1
        bne r3, 0, send
        out REL, r0, SDAM
        add r6, r6, 1
        and r6, r6, 15
        ld r2, r6, MEM
        shl r2, r2, 8
        mov r3, 1
        jal r5, bit
        bnone r1, 1, more
        jmp quiet

        ; Shifts bits into r1 and returns with scl low. Leaves for good on START or STOP.
receive:
        mov r1, 0
        mov r3, 8
bit:    wait SCL, 1, inl r1 SDA
        bany r1, 1, one
        wait SDA, 1, cancel next
        jmp free
one:    wait SDA, 0, cancel next
        jmp start
next:   sub r3, r3, 1
        bne r3, 0, bit
        jmp r5
