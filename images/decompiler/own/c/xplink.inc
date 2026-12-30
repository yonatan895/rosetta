# xplink.inc: entry marker and description (PPA1) of a function in XPLINK, for samples of our own: FN name ... END name words length name-in-EBCDIC
        .machine "z10"
        .macro  FN name parms
        .balign 16
m_\name: .long 0x00c300c5, 0x00c500f1, p_\name - m_\name, 0x100
        .globl \name
\name:
        .endm
        .macro  END name parms len chars:vararg
e_\name:
        .balign 8
p_\name: .byte 2, 0xce, 0, 0
        .long   unit - p_\name
        .byte   0x80, 0, 0, 0x01
        .short  \parms, 0
        .long   e_\name - \name
        .short  \len
        .byte   \chars
        .balign 4
        .endm
