# rates.s: the functions of rates.c in the linkage XPLINK, 64 bits, as a z/OS compiler lays them out. Written by hand; mkgoff.py makes the object file.
# Entry marker, description (PPA1), description of the unit (PPA2). Register 4 stack, 5 static area, 6 entry, 7 return; parameters 1 2 3, then storage
# from 2176(4) of the callee's frame; floating point in 0 2 4 6; results in 3 or in floating-point register 0.
        .include "xplink.inc"
        .text
unit:   .byte 3, 0, 0x22, 4
        .long 0, 0, 0, 0, 0
        FN scale
        cdfbr %f4,%r2                  # n; its word is the second, the first belongs to a in f0
        mdbr %f0,%f4
        adbr %f0,%f2
        b 2(%r7)
        END scale 6 5 0xa2,0x83,0x81,0x93,0x85
        FN bill
        stmg %r6,%r8,1808(%r4)
        lay %r4,-256(%r4)
        larl %r8,c45
        ld %f2,0(%r8)
        brasl %r7,scale
        nopr %r0
        lmg %r7,%r8,2072(%r4)
        la %r4,256(%r4)
        b 2(%r7)
        END bill 4 4 0x82,0x89,0x93,0x93
        FN price
        stmg %r5,%r11,1800(%r4)
        lay %r4,-256(%r4)
        lgr %r8,%r5
        lgr %r9,%r1
        lgfr %r10,%r2
        larl %r11,c45
        ld %f0,0(%r11)                 # limit: f0, and register 2 stays empty
        lgr %r3,%r10                   # year: the third word
        lmg %r5,%r6,0(%r8)
        basr %r7,%r6
        nopr %r0
        ldr %f2,%f0
        adbr %f0,%f2
        lgr %r1,%r9
        lgr %r3,%r10
        lmg %r5,%r6,16(%r8)
        basr %r7,%r6
        nopr %r0
        lgfr %r3,%r3
        lmg %r7,%r11,2072(%r4)
        la %r4,256(%r4)
        b 2(%r7)
        END price 4 5 0x97,0x99,0x89,0x83,0x85
        FN fifth
        lg %r3,2200(%r4)
        msg %r3,2208(%r4)
        agr %r3,%r1
        b 2(%r7)
        END fifth 10 5 0x86,0x89,0x86,0xa3,0x88
        FN far
        stmg %r6,%r7,1808(%r4)
        lay %r4,-256(%r4)
        lghi %r2,2
        stg %r1,2200(%r4)
        mvghi 2208(%r4),5
        lghi %r3,3
        brasl %r7,fifth
        nopr %r0
        lg %r7,2072(%r4)
        la %r4,256(%r4)
        b 2(%r7)
        END far 2 3 0x86,0x81,0x99
        .balign 8
c45:    .double 4.5
