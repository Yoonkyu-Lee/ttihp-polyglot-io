; USB 2.0 low-speed device: a HID boot mouse on three pins. Uses all four threads.
;   0 receives bits into bytes      1 watches for SE0 and transmits
;   2 judges packets and answers    3 enumeration and reports
; Threads talk through data memory, where a second writer only clears what it has taken, and through STOP.
; STOP is a pin because a pin can cancel a WAIT at no cost: 1 tells thread 0 that the packet is over or that
; the chip is sending.
        .equ DP, uio0
        .equ DM, uio1
        .equ PULLUP, uio2
        .equ STOP, uo7
        .equ LINES, 3                   ; D+ and D- in an OUT mask
        .equ STOPM, 1 << (STOP - uo0)
        .equ BIT, 40                    ; clocks for one bit at 1.5 Mbit/s

        ; What the transmitter drives for one bit, D- D+.
        .equ SE0, 0
        .equ K, 1
        .equ J, 2
        .equ LAST, 4                    ; after the last bit

        .equ OUT, 0xe1
        .equ IN, 0x69
        .equ SETUP, 0x2d
        .equ DATA0, 0xc3
        .equ DATA1, 0x4b
        .equ ACK, 0xd2
        .equ POLY16, 0xa001
        .equ GOOD16, 0xb001             ; what the CRC16 of data and its own CRC leaves

        ; A packet offered to the host is its address + a tag. It counts only while the tag equals the SEQ of
        ; its endpoint, which thread 2 steps on every SETUP and ACK. So an offer that comes too late is a NAK.
        .equ STEP, 0x400
        .equ NEVER, 0x8000              ; added to the tag: matches nothing

        .data 0
RX:     .space 20                       ; thread 0: byte << 8 | 1, then END. Thread 2 clears
        .equ END, 2
PACKET: .space 20                       ; the bytes after the PID
EP0:    .space 4                        ; thread 2 writes SEQ, ACKED and SENT, thread 3 OFFER
EP1:    .space 4
        .equ SEQ, 0
        .equ OFFER, 1
        .equ ACKED, 2                   ; the tag that was acknowledged last
        .equ SENT, 3                    ; the offer that was sent last
OUT0:   .space 1                        ; the answer to OUT data on endpoint 0, tagged as an offer
SEND:   .space 1                        ; address of the packet to send now
REQUEST: .space 4                       ; the last SETUP data
ARRIVED: .space 1                       ; and its tag
RESET:  .space 1
TOKEN0: .space 1                        ; the 16 bits after the PID of a token for endpoint 0
TOKEN1: .space 1                        ; and 1, or the same as TOKEN0 while that is closed
        ; below: thread 3 only
WANTED: .space 1                        ; TOKEN1 once configured
TAG0:   .space 1
DONE:   .space 1                        ; tag of the last SETUP looked at
SOURCE: .space 1
REST:   .space 1
PID0:   .space 1
LATER:  .space 1                        ; OUT0 without its tag
ADDRESS: .space 1                       ; to be set after the status stage, + 0x8000
CONFIG: .space 1
HALT:   .space 2                        ; the second word stays 0
PROTOCOL: .space 1
IDLE:   .space 1
LIMIT:  .space 1                        ; the same time in units of 2^15 clocks, 0 = for ever
AGE:    .space 1                        ; time without a report
TICK:   .space 1
REPORT: .space 3
TAG1:   .space 1
PID1:   .space 1
STATE:  .space 1                        ; inputs the offered report was made from
BUTTON: .space 1                        ; as the host knows it
SPARE:  .space 1
MADE:   .space 1
CLEARED:

        .macro sync
        .word K, J, K, J, K, J, K, K
        .endm
        ; PID 1101 0010, 0101 1010, 0001 1110, bit 0 first. SYNC leaves the line at K.
ACKED_:
        sync
        .word J, J, K, J, J, K, K, K, SE0, SE0, J, LAST
NAKED_:
        sync
        .word J, J, K, K, K, J, J, K, SE0, SE0, J, LAST
STALLED_:
        sync
        .word J, J, J, J, J, K, J, K, SE0, SE0, J, LAST
WAVE0:  sync
        .space 108
        .word 0
WAVE1:  sync                            ; the word before is the button in this report
        .space 60
        .word 0
WAVE2:  sync
        .space 60

        .macro wide A
        .word {A} & 255, {A} >> 8
        .endm
DEVICE: .word 18, 1
        wide 0x200
        .word 0, 0, 0, 8
        wide 0x1209
        wide 0x0001
        wide 0x100
        .word 0, 0, 0, 1
CONFIGURATION:
        .word 9, 2
        wide CONFIGURATION_END - CONFIGURATION
        .word 1, 1, 0, 0x80, 50         ; bus powered, 100 mA
        .word 9, 4, 0, 0, 1, 3, 1, 2, 0 ; HID, boot, mouse
HID:    .word 9, 0x21
        wide 0x111
        .word 0, 1, 0x22
        wide LAYOUT_END - LAYOUT
        .word 7, 5, 0x81, 3
        wide 8
        .word 10
CONFIGURATION_END:
LAYOUT: .word 5, 1, 9, 2, 0xa1, 1, 9, 1, 0xa1, 0        ; mouse, pointer
        .word 5, 9, 0x19, 1, 0x29, 3, 0x15, 0, 0x25, 1  ; buttons 1 to 3, one bit each
        .word 0x95, 3, 0x75, 1, 0x81, 2, 0x95, 1, 0x75, 5, 0x81, 1
        .word 5, 1, 9, 0x30, 9, 0x31, 0x15, 0x81, 0x25, 0x7f, 0x75, 8, 0x95, 2, 0x81, 6 ; relative X, Y
        .word 0xc0, 0xc0
LAYOUT_END:
ZERO:   .word 0, 0
DELTA:  .word 0, 4, 0xfc, 0             ; for two opposite inputs

        ; bmRequestType | bRequest << 8, mask for wValue, wValue, wIndex, then data and length, or the code
        ; for a request without data. Everything else is a STALL.
REQUESTS:
        .word 0x0680, 0xffff, 0x0100, 0, DEVICE, 18
        .word 0x0680, 0xffff, 0x0200, 0, CONFIGURATION, CONFIGURATION_END - CONFIGURATION
        .word 0x0681, 0xffff, 0x2100, 0, HID, 9
        .word 0x0681, 0xffff, 0x2200, 0, LAYOUT, LAYOUT_END - LAYOUT
        .word 0x0500, 0xff80, 0, 0, set_address, 0
        .word 0x0900, 0xfffe, 0, 0, set_configuration, 0
        .word 0x0880, 0xffff, 0, 0, CONFIG, 1
        .word 0x0080, 0xffff, 0, 0, ZERO, 2
        .word 0x0082, 0xffff, 0, 0, ZERO, 2
        .word 0x0082, 0xffff, 0, 0x80, ZERO, 2
        .word 0x0102, 0xffff, 0, 0, status, 0
        .word 0x0102, 0xffff, 0, 0x80, status, 0
CONFIGURED:                             ; from here on a STALL before SET_CONFIGURATION
        .word 0x0082, 0xffff, 0, 0x81, HALT, 2
        .word 0x0102, 0xffff, 0, 0x81, clear_halt, 0
        .word 0x0302, 0xffff, 0, 0x81, set_halt, 0
        .word 0x0081, 0xffff, 0, 0, ZERO, 2
        .word 0x0a81, 0xffff, 0, 0, ZERO, 1
        .word 0x0b01, 0xffff, 0, 0, clear_halt, 0
        .word 0x01a1, 0xffff, 0x0100, 0, REPORT, 3
        .word 0x02a1, 0xffff, 0, 0, IDLE, 1
        .word 0x03a1, 0xffff, 0, 0, PROTOCOL, 1
        .word 0x0a21, 0x00ff, 0, 0, set_idle, 0
        .word 0x0b21, 0xfffe, 0, 0, set_protocol, 0
        .word 0

        ; Receiver. The port only notes the time of each D- edge; a bit is sampled half a bit later. A level
        ; that changed is a 0, one that stayed a 1. No path is longer than the 10 slots of a bit.
        ; r0 byte with a 1 in front, r2 = END, r3 ones in a row, r4 position in RX, r7 time of the next sample
        .equ NEXT, BIT + BIT / 2 - 8    ; from an edge to the WAIT for the sample after next; STAMP is read
                                        ; 4 clocks after a sample and must still show the same edge
        .macro sample
        wait TIME, 1, cancel stopped
        .endm
        .macro resync
        in r7, STAMP
        add r7, r7, NEXT
        .endm

        .thread 0
        cfg RX, 1 << 15 | 1 << 13 | 2 << 11 | DM << 6 | DM
        cfg CANCEL, 1 << 5 | STOP
        mov r2, END
        jmp listen
broken: wait STOP, 1
stopped: st r2, r4, RX
listen: wait STOP, 0
        mov r4, 0
        mov r0, 0x100
        mov r3, 1                       ; the last bit of SYNC counts
quiet:  wait DM, 0, cancel stopped
        in r7, STAMP
        add r7, r7, NEXT - BIT
        sample
        bpin DM, 1, quiet               ; a spike
        add r7, r7, BIT
        sample
        bpin DM, 0, broken
syncj:  resync
        sample
        bpin DM, 1, broken
        resync
        sample
        bpin DM, 1, syncj
        add r7, r7, BIT                 ; K twice: the end of SYNC
        jmp k

        .macro state NAME, LEVEL, OTHER
byte{NAME}:
        st r0, r4, RX
        mov r0, 0x100
        add r4, r4, 1
{NAME}: sample
        bpin DM, 1 - {LEVEL}, zero{OTHER}
        add r7, r7, BIT
        wait ONE, 1, inr r0 ONE
        add r3, r3, 1
        beq r3, 6, stuff{OTHER}
        bany r0, 1, byte{NAME}
        jmp {NAME}
stuff{NAME}:                            ; to this level after six ones
        sample
        bpin DM, 1 - {LEVEL}, broken
        resync
        mov r3, 0
        bany r0, 1, byte{NAME}
        jmp {NAME}
zero{NAME}:
        resync
        shr r0, r0, 1
        mov r3, 0
        bnone r0, 1, {NAME}
        jmp byte{NAME}
        .endm
        state k, 0, j
        state j, 1, k

        ; Line watcher and transmitter. r0 = 0, r2 all ones, r3 both lines, r5 when SE0 ended
        .equ GAP, 110                   ; from the end of SE0 to the answer, if that is ready. The host needs 80
        .thread 1
        cfg FILTUIO, LINES << 8 | 3
        cfg CANCEL, 1 << 5 | TIME
        mov r0, 0
        mov r2, 0xffff
        mov r3, LINES << 8
        wait STOP, 0
free:   out UO, r0, STOPM
watch:  in r1, PINS                     ; a look every 12 clocks: SE0 may last only 40
        bnone r1, r3, low
        ld r4, r0, SEND
        in r1, PINS
        bnone r1, r3, low
        beq r4, 0, watch

        st r0, r0, SEND
        out UO, r2, STOPM
        ld r1, r4, 0
        add r7, r5, GAP
        bpin TIME, 0, bit
        in r7, NOW                      ; late: the first bit must still get its full length
        add r7, r7, 8
bit:    wait TIME, 1
        out UIO, r1, LINES
        add r7, r7, BIT
        add r4, r4, 1
        ld r1, r4, 0
        bne r1, LAST, bit
        wait TIME, 1
        out REL, r0, LINES
        jmp free

low:                                    ; 16 clocks: longer than the 210 ns of a slow change between J and K
        .rept 2
        in r1, PINS
        bany r1, r3, watch
        .endr
        out UO, r2, STOPM
        in r7, NOW
        add r7, r7, 120
        wait DM, 1, cancel reset
ended:  in r5, NOW
        add r7, r5, 40                  ; thread 0 looks at STOP once in a bit
        wait TIME, 1
        jmp free
reset:  st r2, r0, RESET
        wait DM, 1
        jmp ended

        ; The rest of this page holds routines of thread 3.

        ; Takes address r1. Endpoint 1 is closed. Returns to r6
address:
        jal r5, token
        st r2, r0, TOKEN0
        st r2, r0, TOKEN1
        or r1, r1, 1 << 7
        jal r5, token
        st r2, r0, WANTED
        jmp r6
token:  xor r2, r1, 31                  ; CRC5 over 11 bits
        mov r3, 11
crc5:   crcr r2, r2, 0x14
        sub r3, r3, 1
        bne r3, 0, crc5
        xor r2, r2, 31
        shl r2, r2, 11
        or r2, r2, r1
        jmp r5

        ; Writes the packet with PID r0 and r6 bytes from r4 to the buffer r5, behind its SYNC. Returns to r1
        ; with r0 = 0. r2 line, r3 ones in a row, r7 CRC16
encode: mov r2, K
        mov r3, 1
        mov r7, 0xffff
        add r5, r5, 8
        add r6, r6, 2
byte:   or r0, r0, 0x100
each:   bany r0, 1, one
flip:   xor r2, r2, J ^ K
        mov r3, 0
put:    st r2, r5, 0
        add r5, r5, 1
        shr r0, r0, 1
        bne r0, 1, each
        beq r6, 0, eop
        sub r6, r6, 1
        blt r6, 2, check
        ld r0, r4, 0
        add r4, r4, 1
        xor r7, r7, r0
        .rept 8
        crcr r7, r7, POLY16
        .endr
        jmp byte
check:  xor r0, r7, 255
        and r0, r0, 255
        shr r7, r7, 8
        jmp byte
one:    add r3, r3, 1
        bne r3, 6, put
        st r2, r5, 0
        add r5, r5, 1
        jmp flip
eop:    mov r0, LAST
        st r0, r5, 3
        mov r0, J
        st r0, r5, 2
        mov r0, 0
        st r0, r5, 0
        st r0, r5, 1
        jmp r1

        ; Packets. r0 = 0, r2 CRC16 or the token, r3 PID, r4 words taken from RX, r6 what the next packet may be:
        .equ NOTHING, 0
        .equ SETUP_DATA, 1
        .equ OUT_DATA, 2                ; or the address of the endpoint that waits for ACK
        .thread 2
        mov r0, 0
        mov r6, NOTHING
        wait STOP, 0
packet: mov r4, 0
        mov r3, 0
        jal r5, next
        mov r3, r1
        mov r2, 0xffff
body:   jal r5, next
        bnone r3, 2, half
        st r1, r4, PACKET - 2
        xor r2, r2, r1
        .rept 8
        crcr r2, r2, POLY16
        .endr
length: blt r4, 14, body
        mov r1, STOPM                   ; too long: ends RX before it overflows
        out UO, r1, STOPM
        jmp body
half:   shl r1, r1, 8
        shr r2, r2, 8
        or r2, r2, r1
        jmp length

next:   ld r1, r4, RX
        beq r1, 0, next
        st r0, r4, RX
        add r4, r4, 1
        beq r1, END, over
        shr r1, r1, 8
        jmp r5

over:   bany r3, 2, other
        beq r3, 0, packet               ; an EOP alone keeps the bus awake; also while the chip sends
        mov r6, NOTHING
        bne r4, 4, packet
        ld r1, r0, TOKEN0               ; comparing the whole token checks its address and CRC5 too
        beq r1, r2, control
        ld r1, r0, TOKEN1
        bne r1, r2, packet
        mov r7, EP1
        beq r3, IN, asked
        jmp packet
control: mov r7, EP0
        beq r3, IN, asked
        mov r6, OUT_DATA
        beq r3, OUT, packet
        mov r6, SETUP_DATA
        ld r1, r0, EP0 + SEQ
        add r1, r1, STEP
        st r1, r0, EP0 + SEQ
        st r7, r0, EP0 + ACKED          ; not a tag: an old one would fit again after 64 steps
        jmp packet
other:  beq r3, ACK, ack
        beq r3, DATA0, data
        beq r3, DATA1, data
        jmp drop

asked:  ld r1, r7, SEQ
        ld r2, r7, OFFER
        xor r1, r1, r2
        shr r5, r1, 10
        bne r5, 0, nak
        st r2, r7, SENT
        mov r6, r7
        st r1, r0, SEND
        jmp packet
nak:    mov r1, NAKED_
answer: st r1, r0, SEND
drop:   mov r6, NOTHING
        jmp packet

data:   mov r1, GOOD16
        bne r1, r2, drop
        beq r6, SETUP_DATA, setup
        bne r6, OUT_DATA, drop
        ld r1, r0, EP0 + SEQ
        ld r2, r0, OUT0
        xor r1, r1, r2
        shr r5, r1, 10
        bne r5, 0, nak
        jmp answer
setup:  bne r3, DATA0, drop
        bne r4, 12, drop
        mov r1, ACKED_
        st r1, r0, SEND
        .rept 4, i
        ld r1, r0, PACKET + 2 * {i} + 1
        shl r1, r1, 8
        ld r2, r0, PACKET + 2 * {i}
        or r1, r1, r2
        st r1, r0, REQUEST + {i}
        .endr
        ld r1, r0, EP0 + SEQ
        st r1, r0, ARRIVED
        jmp drop
ack:    blt r6, EP0, drop
        bne r4, 2, drop
        ld r1, r6, SEQ
        st r1, r6, ACKED
        add r1, r1, STEP
        st r1, r6, SEQ
        jmp drop

        ; Enumeration and reports. r0 = 0 except inside encode.
        .thread 3
        mov r0, 0
        mov r1, CLEARED                 ; the memories keep their contents through a reset
clear:  sub r1, r1, 1
        st r0, r1, 0
        bne r1, 0, clear
        mov r1, WAVE1
        st r1, r0, SPARE
        mov r1, 1 << (PULLUP - uio0)
        st r1, r0, RESET
        out UIO, r1, 1 << (PULLUP - uio0)
        out UO, r0, STOPM               ; the other threads start

main:   ld r1, r0, RESET
        bne r1, 0, restart
        ld r3, r0, ARRIVED
        ld r1, r0, DONE
        bne r1, r3, request
        ld r1, r0, EP0 + ACKED
        ld r2, r0, TAG0
        beq r1, r2, acked

        in r1, PINS
        shr r1, r1, 2
        and r1, r1, 31
        and r2, r1, 3
        ld r2, r2, DELTA
        st r2, r0, REPORT + 1
        shr r3, r1, 2
        and r3, r3, 3
        ld r3, r3, DELTA
        st r3, r0, REPORT + 2
        shr r4, r1, 4
        st r4, r0, REPORT

        in r5, NOW
        ld r6, r0, TICK
        sub r5, r5, r6
        shr r5, r5, 15
        beq r5, 0, early
        add r6, r6, 1 << 15
        st r6, r0, TICK
        ld r6, r0, AGE
        add r6, r6, 1
        st r6, r0, AGE
early:
        ld r5, r0, CONFIG
        beq r5, 0, main
        ld r5, r0, HALT
        bne r5, 0, main
        ld r5, r0, EP1 + SEQ
        ld r6, r0, TAG1
        beq r5, r6, waiting
        st r5, r0, TAG1                 ; the host has the report in SENT
        ld r6, r0, EP1 + SENT
        ld r6, r6, 1023
        st r6, r0, BUTTON
        ld r6, r0, PID1
        xor r6, r6, DATA0 ^ DATA1
        st r6, r0, PID1
        mov r6, 255
        st r6, r0, STATE
        st r0, r0, AGE
waiting:
        ld r6, r0, EP1 + SENT
        xor r7, r6, r5
        shr r7, r7, 10
        bne r7, 0, unsent
        st r6, r0, EP1 + OFFER          ; the host may have it although its ACK was lost: repeat the same one
        jmp main
unsent:
        ld r6, r0, STATE
        bne r6, r1, changed
        ld r6, r0, LIMIT
        beq r6, 0, main
        ld r5, r0, AGE
        blt r5, r6, main
        jmp report
changed:
        st r1, r0, STATE
        or r2, r2, r3
        bne r2, 0, report
        ld r6, r0, BUTTON
        bne r6, r4, report
        xor r5, r5, NEVER
        st r5, r0, EP1 + OFFER
        jmp main
        ; Thread 2 may have taken the old offer just now. So the new report goes to the other buffer, and
        ; the next one is not begun before SENT has been read again.
report: st r0, r0, AGE
        ld r5, r0, SPARE
        st r5, r0, MADE
        st r4, r5, 1023
        xor r6, r5, WAVE1 ^ WAVE2
        st r6, r0, SPARE
        mov r4, REPORT
        mov r6, 3
        ld r0, r0, PID1
        jal r1, encode
        ld r1, r0, MADE
        ld r2, r0, TAG1
        or r1, r1, r2
        st r1, r0, EP1 + OFFER
        jmp main

restart:
        st r0, r0, RESET
        st r0, r0, CONFIG
        st r0, r0, ADDRESS
        st r0, r0, IDLE
        st r0, r0, LIMIT
        mov r1, 1
        st r1, r0, PROTOCOL
        st r1, r0, TAG0                 ; no tag is odd
        ld r1, r0, ARRIVED
        st r1, r0, DONE
        ld r1, r0, EP0 + SEQ
        xor r1, r1, NEVER
        st r1, r0, EP0 + OFFER
        st r1, r0, OUT0
        mov r1, 0
        jal r6, address
        jmp main

request:
        st r3, r0, DONE
        st r3, r0, TAG0
        st r0, r0, ADDRESS
        ld r5, r0, EP0 + SEQ
        bne r5, r3, main                ; the next SETUP is on its way and will change REQUEST
        ld r1, r0, REQUEST + 1
        ld r2, r0, REQUEST + 2
        ld r7, r0, REQUEST + 3
        ld r3, r0, REQUEST
        mov r4, REQUESTS - 6
find:   add r4, r4, 6
        ld r5, r4, 0
        beq r5, 0, stall
        bne r5, r3, find
        ld r5, r4, 1
        and r5, r5, r1
        ld r6, r4, 2
        bne r5, r6, find
        ld r5, r4, 3
        bne r5, r2, find
        mov r5, CONFIGURED
        blt r4, r5, known
        ld r5, r0, CONFIG
        beq r5, 0, stall
known:  ld r5, r4, 4
        bany r3, 0x80, read
        bne r7, 0, stall
        jmp r5

stall:  mov r1, STALLED_
        st r1, r0, LATER
        jmp offer

read:   ld r4, r4, 5
        bge r7, r4, whole
        mov r4, r7
whole:  st r5, r0, SOURCE
        st r4, r0, REST
        mov r1, ACKED_
        jmp first
status: st r0, r0, REST
        mov r1, STALLED_
first:  st r1, r0, LATER
        mov r1, DATA1
        st r1, r0, PID0
send:   ld r4, r0, SOURCE
        ld r1, r0, REST
        mov r6, 8
        bge r1, 8, full
        mov r6, r1
full:   sub r1, r1, r6
        st r1, r0, REST
        add r1, r4, r6
        st r1, r0, SOURCE
        ld r1, r0, PID0
        xor r2, r1, DATA0 ^ DATA1
        st r2, r0, PID0
        mov r5, WAVE0
        mov r0, r1
        jal r1, encode
        mov r1, WAVE0
offer:  ld r2, r0, TAG0                 ; r1 for IN, LATER for OUT
        or r1, r1, r2
        st r1, r0, EP0 + OFFER
        ld r1, r0, LATER
        or r1, r1, r2
        st r1, r0, OUT0
        jmp main

acked:  add r2, r2, STEP
        st r2, r0, TAG0
        ld r1, r0, REST
        bne r1, 0, send
        ld r1, r0, ADDRESS
        beq r1, 0, finished
        and r1, r1, 127
        jal r6, address
finished:
        mov r1, STALLED_                ; more IN than asked for
        jmp offer

        ; Requests without data. r1 wValue
set_address:
        or r1, r1, 0x8000
        st r1, r0, ADDRESS
        jmp status
set_configuration:
        st r1, r0, CONFIG
        st r0, r0, BUTTON
        ld r2, r0, TOKEN0
        beq r1, 0, closed
        ld r2, r0, WANTED
closed: st r2, r0, TOKEN1
clear_halt:
        st r0, r0, HALT
        mov r2, DATA0
        st r2, r0, PID1
        mov r2, 255
        st r2, r0, STATE
        ld r2, r0, EP1 + SEQ
        st r2, r0, TAG1
        xor r2, r2, NEVER
        st r2, r0, EP1 + OFFER
        st r2, r0, EP1 + SENT           ; the host asks for no report during a control transfer
        jmp status
set_halt:
        mov r2, 1
        st r2, r0, HALT
        ld r2, r0, EP1 + SEQ
        or r2, r2, STALLED_
        st r2, r0, EP1 + OFFER
        jmp status
set_idle:
        shr r1, r1, 8                   ; in units of 4 ms = 7.3 * 2^15 clocks
        st r1, r0, IDLE
        shl r2, r1, 3
        shr r1, r1, 1
        sub r2, r2, r1
        st r2, r0, LIMIT
        st r0, r0, AGE
        jmp status
set_protocol:
        st r1, r0, PROTOCOL
        jmp status
