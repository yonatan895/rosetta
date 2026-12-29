"""Writes data/languages/s390x_gen.sinc: the general instructions that differ only in format, width and operand kind, from one table.
gen_core.py OUT. Table entry: mnemonic, format, operation code, width of the result (4, 8, h = high half), second operand, operation.
Second operand: = same width, sN/uN = N bytes sign- or zero-extended, h/l = high or low half, - none."""
import re, sys
T = """
LR RR 18 4 = mov|LGR RRE B904 8 = mov|LGFR RRE B914 8 s4 mov|LLGFR RRE B916 8 u4 mov|LBR RRE B926 4 s1 mov|LHR RRE B927 4 s2 mov|LGBR RRE B906 8 s1 mov|LGHR RRE B907 8 s2 mov|LLCR RRE B994 4 u1 mov|LLHR RRE B995 4 u2 mov|LLGCR RRE B984 8 u1 mov|LLGHR RRE B985 8 u2 mov
LTR RR 12 4 = movt|LTGR RRE B902 8 = movt|LTGFR RRE B912 8 s4 movt|LCR RR 13 4 = neg|LCGR RRE B903 8 = neg|LCGFR RRE B913 8 s4 neg|LPR RR 10 4 = abs|LPGR RRE B900 8 = abs|LPGFR RRE B910 8 s4 abs|LNR RR 11 4 = nabs|LNGR RRE B901 8 = nabs|LNGFR RRE B911 8 s4 nabs
L RX 58 4 = mov|LY RXY E358 4 = mov|LG RXY E304 8 = mov|LGF RXY E314 8 s4 mov|LGH RXY E315 8 s2 mov|LGB RXY E377 8 s1 mov|LB RXY E376 4 s1 mov|LH RX 48 4 s2 mov|LHY RXY E378 4 s2 mov|LLC RXY E394 4 u1 mov|LLH RXY E395 4 u2 mov|LLGC RXY E390 8 u1 mov|LLGH RXY E391 8 u2 mov|LLGF RXY E316 8 u4 mov
LT RXY E312 4 = movt|LTG RXY E302 8 = movt|LTGF RXY E332 8 s4 movt|LFH RXY E3CA h = mov|LBH RXY E3C0 h s1 mov|LHH RXY E3C4 h s2 mov|LLCH RXY E3C2 h u1 mov|LLHH RXY E3C6 h u2 mov
LAT RXY E39F 4 = movtrap|LGAT RXY E385 8 = movtrap|LFHAT RXY E3C8 h = movtrap|LLGFAT RXY E39D 8 u4 movtrap
ST RX 50 4 = st|STY RXY E350 4 = st|STG RXY E324 8 = st|NTSTG RXY E325 8 = st|STH RX 40 4 u2 st|STHY RXY E370 4 u2 st|STC RX 42 4 u1 st|STCY RXY E372 4 u1 st|STFH RXY E3CB h = st|STCH RXY E3C3 h u1 st|STHH RXY E3C7 h u2 st
LRL RILm C4D 4 = mov|LGRL RILm C48 8 = mov|LGFRL RILm C4C 8 s4 mov|LLGFRL RILm C4E 8 u4 mov|LHRL RILm C45 4 s2 mov|LGHRL RILm C44 8 s2 mov|LLHRL RILm C42 4 u2 mov|LLGHRL RILm C46 8 u2 mov|STRL RILm C4F 4 = st|STGRL RILm C4B 8 = st|STHRL RILm C47 4 u2 st
LHI RI A78 4 s mov|LGHI RI A79 8 s mov|LGFI RIL C01 8 s mov|IIHF RIL C08 h u mov|IILF RIL C09 4 u mov|LLILF RIL C0F 8 u mov|LLILL RI A5F 8 u mov
AR RR 1A 4 = add|AGR RRE B908 8 = add|AGFR RRE B918 8 s4 add|ARK RRF B9F8 4 = add|AGRK RRF B9E8 8 = add|A RX 5A 4 = add|AH RX 4A 4 s2 add|AY RXY E35A 4 = add|AHY RXY E37A 4 s2 add|AG RXY E308 8 = add|AGF RXY E318 8 s4 add|AGH RXY E338 8 s2 add
AHI RI A7A 4 s addi|AGHI RI A7B 8 s addi|AFI RIL C29 4 s addi|AGFI RIL C28 8 s addi|AIH RIL CC8 h s addi|AHIK RIEd ECD8 4 s addi|AGHIK RIEd ECD9 8 s addi|AHHHR RRF B9C8 h h add|AHHLR RRF B9D8 h l add
SR RR 1B 4 = sub|SGR RRE B909 8 = sub|SGFR RRE B919 8 s4 sub|SRK RRF B9F9 4 = sub|SGRK RRF B9E9 8 = sub|S RX 5B 4 = sub|SH RX 4B 4 s2 sub|SY RXY E35B 4 = sub|SHY RXY E37B 4 s2 sub|SG RXY E309 8 = sub|SGF RXY E319 8 s4 sub|SGH RXY E339 8 s2 sub|SHHHR RRF B9C9 h h sub|SHHLR RRF B9D9 h l sub
ALR RR 1E 4 = addl|ALGR RRE B90A 8 = addl|ALGFR RRE B91A 8 u4 addl|ALRK RRF B9FA 4 = addl|ALGRK RRF B9EA 8 = addl|AL RX 5E 4 = addl|ALY RXY E35E 4 = addl|ALG RXY E30A 8 = addl|ALGF RXY E31A 8 u4 addl|ALFI RIL C2B 4 u addl|ALGFI RIL C2A 8 u addl|ALHSIK RIEd ECDA 4 s addl|ALGHSIK RIEd ECDB 8 s addl|ALSIH RIL CCA h s addl|ALSIHN RIL CCB h s addn|ALHHHR RRF B9CA h h addl|ALHHLR RRF B9DA h l addl
SLR RR 1F 4 = subl|SLGR RRE B90B 8 = subl|SLGFR RRE B91B 8 u4 subl|SLRK RRF B9FB 4 = subl|SLGRK RRF B9EB 8 = subl|SL RX 5F 4 = subl|SLY RXY E35F 4 = subl|SLG RXY E30B 8 = subl|SLGF RXY E31B 8 u4 subl|SLFI RIL C25 4 u subl|SLGFI RIL C24 8 u subl|SLHHHR RRF B9CB h h subl|SLHHLR RRF B9DB h l subl
ALCR RRE B998 4 = alc4|ALCGR RRE B988 8 = alc8|ALC RXY E398 4 = alc4|ALCG RXY E388 8 = alc8|SLBR RRE B999 4 = slb4|SLBGR RRE B989 8 = slb8|SLB RXY E399 4 = slb4|SLBG RXY E389 8 = slb8
MSR RRE B252 4 = mul|MSGR RRE B90C 8 = mul|MSGFR RRE B91C 8 s4 mul|MS RX 71 4 = mul|MSY RXY E351 4 = mul|MSG RXY E30C 8 = mul|MSGF RXY E31C 8 s4 mul|MSFI RIL C21 4 s mul|MSGFI RIL C20 8 s mul|MH RX 4C 4 s2 mul|MHY RXY E37C 4 s2 mul|MGH RXY E33C 8 s2 mul|MHI RI A7C 4 s mul|MGHI RI A7D 8 s mul
MSRKC RRF B9FD 4 = mulc4|MSGRKC RRF B9ED 8 = mulc8|MSC RXY E353 4 = mulc4|MSGC RXY E383 8 = mulc8
NR RR 14 4 = land|OR RR 16 4 = lor|XR RR 17 4 = lxor|NGR RRE B980 8 = land|OGR RRE B981 8 = lor|XGR RRE B982 8 = lxor|NRK RRF B9F4 4 = land|ORK RRF B9F6 4 = lor|XRK RRF B9F7 4 = lxor|NGRK RRF B9E4 8 = land|OGRK RRF B9E6 8 = lor|XGRK RRF B9E7 8 = lxor
NCRK RRF B9F5 4 = landc|NCGRK RRF B9E5 8 = landc|OCRK RRF B975 4 = lorc|OCGRK RRF B965 8 = lorc|NNRK RRF B974 4 = lnand|NNGRK RRF B964 8 = lnand|NORK RRF B976 4 = lnor|NOGRK RRF B966 8 = lnor|NXRK RRF B977 4 = lnxor|NXGRK RRF B967 8 = lnxor
N RX 54 4 = land|O RX 56 4 = lor|X RX 57 4 = lxor|NY RXY E354 4 = land|OY RXY E356 4 = lor|XY RXY E357 4 = lxor|NG RXY E380 8 = land|OG RXY E381 8 = lor|XG RXY E382 8 = lxor|XIHF RIL C06 h u lxor|XILF RIL C07 4 u lxor|NIHF RIL C0A h u land|NILF RIL C0B 4 u land|OIHF RIL C0C h u lor|OILF RIL C0D 4 u lor
CR RR 19 4 = scmp|CGR RRE B920 8 = scmp|CGFR RRE B930 8 s4 scmp|C RX 59 4 = scmp|CH RX 49 4 s2 scmp|CY RXY E359 4 = scmp|CHY RXY E379 4 s2 scmp|CG RXY E320 8 = scmp|CGF RXY E330 8 s4 scmp|CGH RXY E334 8 s2 scmp|CHF RXY E3CD h = scmp|CHHR RRE B9CD h h scmp|CHLR RRE B9DD h l scmp|CHI RI A7E 4 s scmp|CGHI RI A7F 8 s scmp|CFI RIL C2D 4 s scmp|CGFI RIL C2C 8 s scmp|CIH RIL CCD h s scmp
CRL RILm C6D 4 = scmp|CGRL RILm C68 8 = scmp|CGFRL RILm C6C 8 s4 scmp|CHRL RILm C65 4 s2 scmp|CGHRL RILm C64 8 s2 scmp
CLR RR 15 4 = ucmp|CLGR RRE B921 8 = ucmp|CLGFR RRE B931 8 u4 ucmp|CL RX 55 4 = ucmp|CLY RXY E355 4 = ucmp|CLG RXY E321 8 = ucmp|CLGF RXY E331 8 u4 ucmp|CLHF RXY E3CF h = ucmp|CLHHR RRE B9CF h h ucmp|CLHLR RRE B9DF h l ucmp|CLFI RIL C2F 4 u ucmp|CLGFI RIL C2E 8 u ucmp|CLIH RIL CCF h u ucmp
CLRL RILm C6F 4 = ucmp|CLGRL RILm C6A 8 = ucmp|CLGFRL RILm C6E 8 u4 ucmp|CLHRL RILm C67 4 u2 ucmp|CLGHRL RILm C66 8 u2 ucmp
"""
SEM = {"mov": "D = B;", "movt": "local b:W = B; cc_sign(b); D = b;", "movtrap": "D = B; if (D != 0) goto <ok>; trap(); <ok>", "addn": "D = A + B;", "mul": "D = A * B;",
       "add": "add(D, A, B);", "sub": "sub(D, A, B);", "addl": "addl(D, A, B);", "subl": "subl(D, A, B);", "land": "D = A & B; cc_logic(D);", "lor": "D = A | B; cc_logic(D);", "lxor": "D = A ^ B; cc_logic(D);",
       "landc": "D = A & ~B; cc_logic(D);", "lorc": "D = A | ~B; cc_logic(D);", "lnand": "D = ~(A & B); cc_logic(D);", "lnor": "D = ~(A | B); cc_logic(D);", "lnxor": "D = ~(A ^ B); cc_logic(D);",
       "scmp": "local b:W = B; cc_scmp(A, b);", "ucmp": "local b:W = B; cc_ucmp(A, b);", "neg": "complement(D, B, MIN);", "abs": "positive(D, B, MIN);", "nabs": "negative(D, B);", "addi": "addi(D, A, B, MIN);"}
for m in ("alc4", "alc8", "slb4", "slb8", "mulc4", "mulc8"): SEM[m] = "local b:W = B; " + m + "(D, A, b);"
# Machine functions: name, result (rc = 4 bytes, rp = address size, - = none), parameters (p = address, s = string, n = number; rp# is a number, rp$ a string). The number of the line gives
# the address, 0xF0000000 + 16 * line. Results: *_compare like memcmp; packed_* and edit the sign of the result, 2 when it overflowed.
FN = """
memcpy - ppn
copy_left - ppn
memset - pnn
memcmp rc ppn
memand rc ppn
memor rc ppn
memxor rc ppn
any_bit rc pn
translate - pnp
translate_test rp pnp
move_zones - ppn
move_numerics - ppn
move_inverse - ppn
move_with_offset - pnpn
pack - pnpn
unpack - pnpn
packed_add rc pnpn
packed_subtract rc pnpn
packed_copy rc pnpn
packed_compare rc pnpn
packed_multiply - pnpn
packed_divide - pnpn
packed_shift rc pnnn
edit rc pnp
edit_mark_position rp pnp
copy_padded - pnpnn
compare_padded rc pnpnn
search_char rp$ ssn
copy_string rp$ ssn
compare_string rc ssn
execute rc np
strlen rp# s
stpcpy rp$ ss
strcmp rc ss
first_difference rp# ss
""".strip().split("\n")
F = {l.split()[0]: "0x%X" % (0xF0000000 + 16 * i) for i, l in enumerate(FN)}
COND = {1: ("O", "CC3"), 2: ("H", "CC2"), 3: ("NLE", "!CC01"), 4: ("L", "CC1"), 5: ("NHE", "!CC02"), 6: ("LH", "!CC03"), 7: ("NE", "!CC0"), 8: ("E", "CC0"), 9: ("NLH", "CC03"), 10: ("HE", "CC02"), 11: ("NL", "!CC1"), 12: ("LE", "CC01"), 13: ("NH", "!CC2"), 14: ("NO", "!CC3")}
def conditions():
    L = ["", "# Branch masks: each reads one fact about the condition code. The names are those of the assembler after a comparison."]
    for tab, f in (("cH", "h_m1"), ("cW", "w_m1"), ("cT", "t_m1"), ("cE", "e_m3n"), ("cR", "t_r3n")):
        for m, (nm, e) in COND.items(): L.append(f'{tab}: "{nm}" is {f}={m} {{ ' + (f"local c = {e}; export c;" if e[0] == "!" else f"export {e};") + " }")
    L += ["", "# Branches on condition, load and store on condition. Mask 0 never, mask 15 always."]
    a = L.append
    for nm, pat, cond, dest, go, mk in (("BC", "w_op=0x47", "cW", "aRX", "[aRX]", "w_m1"), ("BCR", "h_op=0x07", "cH", "hA2", "[hA2]", "h_m1")):
        z = " & h_r2n!=0" if nm == "BCR" else ""; mn, r = ("B", "") if nm == "BC" else ("B", "R")
        rt = "h_r2n=14" if nm == "BCR" else "w_x2n=0 & w_b2n=7 & w_d2=2"           # BR 14; B 2(,7) is the return of XPLINK
        never = f':NOP{r} {dest} is {pat} & {mk}=0 & {dest} {{ }}'; a(never)
        if nm == "BCR": a(f':"BCR" h_m1,h_r2n is {pat} & h_m1 & h_r2n=0 {{ }}'); a(f':"BCR" h_m1,h_r2n is {pat} & h_m1=0 & h_r2n=0 {{ }}')
        for tail, act in (("", "goto [$D];"), (" & c_known=1", "goto tgt;"), (" & c_ret=1", "return [$D];"), (" & c_ret=0 & c_known=0 & " + rt, "return [$D];")):
            t = " & tgt" if "known=1" in tail else ""; act = act.replace("$D", dest); ex = tail + t
            if nm == "BCR" and "h_r2n" not in tail: ex += z
            a(f':{mn}{r} {dest} is {pat} & {mk}=15 & {dest}{ex} {{ {act} }}'); a(f':{mn}^{cond}^"{r}" {dest} is {pat} & {cond} & {dest}{ex} {{ if (!{cond}) goto inst_next; {act} }}')
    go = "local t:8 = *:8 aRXY; local u:$(A) = t:$(A); goto [u];"
    a(':"NOP" aRXY is t_op=0xE3 & t_op2=0x47 & t_m1=0 & aRXY { }'); a(':BI aRXY is t_op=0xE3 & t_op2=0x47 & t_m1=15 & aRXY { ' + go + ' }'); a(':BI^cT^"" aRXY is t_op=0xE3 & t_op2=0x47 & cT & aRXY { if (!cT) goto inst_next; ' + go + ' }')
    # never taken: the test for the end of the stack in the prolog of standard linkage
    a(':B^cW^"" aRX is w_op=0x47 & cW & aRX & c_known=1 & c_exec=1 { }'); a(':J^cW rel16 is w_op=0xA7 & w_op4=4 & cW & rel16 & c_known=1 & c_exec=1 { }')
    a(':J rel16 is w_op=0xA7 & w_op4=4 & w_m1=15 & rel16 { goto rel16; }'); a(':"JNOP" rel16 is w_op=0xA7 & w_op4=4 & w_m1=0 & rel16 { }'); a(':J^cW rel16 is w_op=0xA7 & w_op4=4 & cW & rel16 { if (cW) goto rel16; }')
    a(':JG rel32 is t_op=0xC0 & t_op4=4 & t_m1=15 & rel32 { goto rel32; }'); a(':"JGNOP" rel32 is t_op=0xC0 & t_op4=4 & t_m1=0 & rel32 { }'); a(':JG^cT rel32 is t_op=0xC0 & t_op4=4 & cT & rel32 { if (cT) goto rel32; }')
    for nm, key, r1, r2 in (("LOCR", "0xB9F2", "eR1", "eR2"), ("LOCGR", "0xB9E2", "eG1", "eG2"), ("LOCFHR", "0xB9E0", "eH1", "eH2")):
        a(f':{nm}^cE {r1},{r2} is w_op16={key} & {r1} & {r2} & cE {{ if (!cE) goto inst_next; {r1} = {r2}; }}'); a(f':{nm} {r1},{r2} is w_op16={key} & {r1} & {r2} & e_m3n=0 {{ }}'); a(f':{nm} {r1},{r2} is w_op16={key} & {r1} & {r2} & e_m3n=15 {{ {r1} = {r2}; }}')
    for nm, key, r1, r2, r3 in (("SELR", "0xB9F0", "eR1", "eR2", "eR3"), ("SELGR", "0xB9E3", "eG1", "eG2", "eG3"), ("SELFHR", "0xB9C0", "eH1", "eH2", "eH3")):
        for m, (sf, e) in COND.items(): a(f':{nm}{sf} {r1},{r2},{r3} is w_op16={key} & {r1} & {r2} & {r3} & e_m4={m} {{ local c = {e}; local x = {r2}; if (c) goto <y>; x = {r3}; <y> {r1} = x; }}')
        a(f':{nm} {r1},{r2},{r3} is w_op16={key} & {r1} & {r2} & {r3} & e_m4=0 {{ {r1} = {r3}; }}'); a(f':{nm} {r1},{r2},{r3} is w_op16={key} & {r1} & {r2} & {r3} & e_m4=15 {{ {r1} = {r2}; }}')
    for nm, op2, r1, n, st in (("LOC", "0xF2", "tR1", 4, 0), ("LOCG", "0xE2", "tG1", 8, 0), ("LOCFH", "0xE0", "tH1", 4, 0), ("STOC", "0xF3", "tR1", 4, 1), ("STOCG", "0xE3", "tG1", 8, 1), ("STOCFH", "0xE1", "tH1", 4, 1)):
        act = f"*:{n} aRSY = {r1};" if st else f"{r1} = *:{n} aRSY;"
        a(f':{nm}^cR {r1},aRSY is t_op=0xEB & t_op2={op2} & {r1} & aRSY & cR {{ if (!cR) goto inst_next; {act} }}'); a(f':{nm} {r1},aRSY is t_op=0xEB & t_op2={op2} & {r1} & aRSY & t_r3n=0 {{ }}'); a(f':{nm} {r1},aRSY is t_op=0xEB & t_op2={op2} & {r1} & aRSY & t_r3n=15 {{ {act} }}')
    for nm, op2, r1 in (("LOCHI", "0x42", "tR1"), ("LOCGHI", "0x46", "tG1"), ("LOCHHI", "0x4E", "tH1")):
        a(f':{nm}^cR {r1},t_ri4 is t_op=0xEC & t_op2={op2} & {r1} & t_ri4 & cR {{ if (!cR) goto inst_next; {r1} = t_ri4; }}'); a(f':{nm} {r1},t_ri4 is t_op=0xEC & t_op2={op2} & {r1} & t_ri4 & t_r3n=0 {{ }}'); a(f':{nm} {r1},t_ri4 is t_op=0xEC & t_op2={op2} & {r1} & t_ri4 & t_r3n=15 {{ {r1} = t_ri4; }}')
    L += ["", "# Compare and branch, compare and trap: the comparison is in the instruction, the condition code stays."]
    REL = {0: None, 2: ("H", "$b < $a"), 4: ("L", "$a < $b"), 6: ("NE", "$a != $b"), 8: ("E", "$a == $b"), 10: ("NL", "$b <= $a"), 12: ("NH", "$a <= $b"), 14: ("", None)}
    def rel(sg, m, x, y):
        s, e = REL[m]; return s, (e.replace("<", "s<") if sg else e).replace("$a", x).replace("$b", y) if e else None
    for nm, op2, r1, r2, sg in (("CRJ", "76", "tR1", "tR3", 1), ("CGRJ", "64", "tG1", "tG3", 1), ("CLRJ", "77", "tR1", "tR3", 0), ("CLGRJ", "65", "tG1", "tG3", 0), ("CRB", "F6", "tR1", "tR3", 1), ("CGRB", "E4", "tG1", "tG3", 1), ("CLRB", "F7", "tR1", "tR3", 0), ("CLGRB", "E5", "tG1", "tG3", 0),
                               ("CIJ", "7E", "tR1", "t_s8", 1), ("CGIJ", "7C", "tG1", "t_s8", 1), ("CLIJ", "7F", "tR1", "t_i8", 0), ("CLGIJ", "7D", "tG1", "t_i8", 0), ("CIB", "FE", "tR1", "t_s8", 1), ("CGIB", "FC", "tG1", "t_s8", 1), ("CLIB", "FF", "tR1", "t_i8", 0), ("CLGIB", "FD", "tG1", "t_i8", 0)):
        reg = r2 in ("tR3", "tG3"); mf = "t_m12h" if reg else "t_m3h"; b = nm[-1] == "B"; d = "aS1" if b else "relE"
        for m in REL:
            pat = f"t_op=0xEC & t_op2=0x{op2} & {mf}={m // 2}"
            if not REL[m]: a(f':{nm} {r1},{r2},{d} is {pat} & {r1} & {r2} & {d} {{ }}'); continue
            y = r2 if reg else f"{'l' if False else ''}k"; s, e = rel(sg, m, r1, y); pre = "" if reg else f"local k:{'8' if 'G' in r1 else '4'} = {r2}; "
            go = "goto [aS1];" if b else "goto relE;"
            if e is None: a(f':{nm} {r1},{r2},{d} is {pat} & {r1} & {r2} & {d} {{ {go} }}'); continue
            body = f"{pre}if (!({e})) goto inst_next; {go}" if b else f"{pre}if ({e}) {go}"
            a(f':{nm}{s} {r1},{r2},{d} is {pat} & {r1} & {r2} & {d} {{ {body} }}')
    for nm, pat, r1, r2, mf, sg in (("CRT", "w_op16=0xB972", "eR1", "eR2", "e_m3h", 1), ("CGRT", "w_op16=0xB960", "eG1", "eG2", "e_m3h", 1), ("CLRT", "w_op16=0xB973", "eR1", "eR2", "e_m3h", 0), ("CLGRT", "w_op16=0xB961", "eG1", "eG2", "e_m3h", 0),
                                   ("CIT", "t_op=0xEC & t_op2=0x72", "tR1", "t_ri4", "t_m12h", 1), ("CGIT", "t_op=0xEC & t_op2=0x70", "tG1", "t_ri4", "t_m12h", 1), ("CLFIT", "t_op=0xEC & t_op2=0x73", "tR1", "t_u16", "t_m12h", 0), ("CLGIT", "t_op=0xEC & t_op2=0x71", "tG1", "t_u16", "t_m12h", 0),
                                   ("CLT", "t_op=0xEB & t_op2=0x23", "tR1", "aRSY", "t_m3h", 0), ("CLGT", "t_op=0xEB & t_op2=0x2B", "tG1", "aRSY", "t_m3h", 0)):
        for m in REL:
            w = "8" if "G" in r1 else "4"; p2 = f"{pat} & {mf}={m // 2} & {r1} & {r2}"
            if not REL[m]: a(f':{nm} {r1},{r2} is {p2} {{ }}'); continue
            pre = "" if r2[0] == "e" else f"local k:{w} = {'*:' + w + ' aRSY' if r2 == 'aRSY' else r2}; "; s, e = rel(sg, m, r1, r2 if r2[0] == "e" else "k")
            a(f':{nm}{s} {r1},{r2} is {p2} {{ {pre}' + (f"if (!({e})) goto <ok>; trap(); <ok>" if e else "trap();") + " }")
    return L
def storage():
    """The storage-to-storage instructions: what one assignment can say is one, the rest is a machine function."""
    L = ["", "# Storage to storage. First step: how do the operands lie? The same base register and a known distance tell."]; a = L.append
    ops = "(t_op=0xD2 | t_op=0xD4 | t_op=0xD6 | t_op=0xD7)"
    a(f":^instruction is c_ph=0 & {ops} & instruction [ c_ph = 2; ] {{ build instruction; }}")
    a(f":^instruction is c_ph=0 & {ops} & t_b1n=t_b4n & t_l=0 & t_d1 & t_d4 & instruction [ c_ph = 1; c_q = 1; c_dist = t_d1 - t_d4 - 1; ] {{ build instruction; }}")
    a(f":^instruction is c_ph=0 & {ops} & t_b1n=t_b4n & t_l!=0 & t_l & t_d1 & t_d4 & instruction [ c_ph = 1; c_q = 1 - 1 / (1 + ((t_d1 - t_d4 - 1) & 0xfff) / t_l); c_dist = t_d1 - t_d4 - 1; ] {{ build instruction; }}")
    for q, dist, ph in ((1, "", 2), (1, " & c_dist=0xfff", 5), (0, "", 4), (0, " & c_dist=0", 3)): a(f":^instruction is c_ph=1 & c_q={q}{dist} & {ops} & instruction [ c_ph = {ph}; ] {{ build instruction; }}")
    ss = "aL1,aS2 is c_ph={} & t_op=0x{} & aL1 & aS2 & nL"
    call = lambda f, *q: " ".join(f"q{i + 1} = {v};" for i, v in enumerate(q)) + f" call {F[f]};"
    for n in (1, 2, 4, 8):
        k = f" & t_l={n - 1}"
        a(":MVC " + ss.format(2, "D2") + k + f" {{ *:{n} aL1 = *:{n} aS2; }}"); a(":MVC " + ss.format(5, "D2") + k + " { }")
        for nm, op, c in (("NC", "D4", "&"), ("OC", "D6", "|"), ("XC", "D7", "^")):
            a(f":{nm} " + ss.format(2, op) + k + f" {{ local r:{n} = *:{n} aL1 {c} *:{n} aS2; *:{n} aL1 = r; cc_logic(r); }}")
            a(f":{nm} " + ss.format(5, op) + k + (f" {{ *:{n} aL1 = 0; cc_zero(); }}" if nm == "XC" else f" {{ local r:{n} = *:{n} aL1; cc_logic(r); }}"))
        a(f":CLC aL1,aS2 is t_op=0xD5 & aL1 & aS2 & nL{k} {{ local a:{n} = *:{n} aL1; local b:{n} = *:{n} aS2; cc_ucmp(a, b); }}")
    a(":CLC aL1,aS2 is t_op=0xD5 & aL1 & aS2 & nL { " + call("memcmp", "aL1", "aS2", "nL") + " cc_sign(rc); }")
    a(":MVC " + ss.format(2, "D2") + " { " + call("memcpy", "aL1", "aS2", "nL") + " }"); a(":MVC " + ss.format(5, "D2") + " { }"); a(":MVC " + ss.format(4, "D2") + " { " + call("copy_left", "aL1", "aS2", "nL") + " }")
    a(":MVC " + ss.format(3, "D2") + " { " + call("memset", "aL1", "$(ZA)(*:1 aS2)", "nL") + " }")
    for nm, op, f in (("NC", "D4", "memand"), ("OC", "D6", "memor"), ("XC", "D7", "memxor")):
        for ph in (2, 3, 4): a(f":{nm} " + ss.format(ph, op) + " { " + call(f, "aL1", "aS2", "nL") + " cc_logic(rc); }")
        a(f":{nm} " + ss.format(5, op) + " { " + (call("memset", "aL1", "0", "nL") + " cc_zero();" if nm == "XC" else call("any_bit", "aL1", "nL") + " cc_logic(rc);") + " }")
    a(":MVZ aL1,aS2 is t_op=0xD3 & aL1 & aS2 & nL { " + call("move_zones", "aL1", "aS2", "nL") + " }"); a(":MVZ aL1,aS2 is t_op=0xD3 & aL1 & aS2 & nL & t_l=0 { *:1 aL1 = (*:1 aL1 & 0x0f) | (*:1 aS2 & 0xf0); }")
    a(":MVN aL1,aS2 is t_op=0xD1 & aL1 & aS2 & nL { " + call("move_numerics", "aL1", "aS2", "nL") + " }"); a(":MVN aL1,aS2 is t_op=0xD1 & aL1 & aS2 & nL & t_l=0 { *:1 aL1 = (*:1 aL1 & 0xf0) | (*:1 aS2 & 0x0f); }")
    a(":MVCIN aL1,aS2 is t_op=0xE8 & aL1 & aS2 & nL { " + call("move_inverse", "aL1", "aS2", "nL") + " }")
    a(":TR aL1,aS2 is t_op=0xDC & aL1 & aS2 & nL { " + call("translate", "aL1", "nL", "aS2") + " }"); a(":TR aL1,aS2 is t_op=0xDC & aL1 & aS2 & nL & t_l=0 { local c:1 = *:1 aL1; *:1 aL1 = *:1 (aS2 + zext(c)); }")
    a(":TRT aL1,aS2 is t_op=0xDD & aL1 & aS2 & nL { " + call("translate_test", "aL1", "nL", "aS2") + " trt_result(aL1, aS2, nL); }")
    a(":ED aL1,aS2 is t_op=0xDE & aL1 & aS2 & nL { " + call("edit", "aL1", "nL", "aS2") + " cc_sign(rc); }")
    a(":EDMK aL1,aS2 is t_op=0xDF & aL1 & aS2 & nL { " + call("edit_mark_position", "aL1", "nL", "aS2") + " if (rp == 0) goto <none>; r1 = rp; <none> " + call("edit", "aL1", "nL", "aS2") + " cc_sign(rc); }")
    for nm, op, f, cc in (("MVO", "F1", "move_with_offset", ""), ("PACK", "F2", "pack", ""), ("UNPK", "F3", "unpack", ""), ("ZAP", "F8", "packed_copy", " cc_dec(rc);"), ("CP", "F9", "packed_compare", " cc_sign(rc);"), ("AP", "FA", "packed_add", " cc_dec(rc);"), ("SP", "FB", "packed_subtract", " cc_dec(rc);"), ("MP", "FC", "packed_multiply", ""), ("DP", "FD", "packed_divide", "")):
        a(f":{nm} aN1,aN2 is t_op=0x{op} & aN1 & aN2 & nL1 & nL2 {{ {call(f, 'aN1', 'nL1', 'aN2', 'nL2')}{cc} }}")
    a(":SRP aN1,sh,t_l2 is t_op=0xF0 & aN1 & nL1 & t_l2 & t_b4n=0 & t_d4 [ sh = ((t_d4 & 63) ^ 32) - 32; ] { " + call("packed_shift", "aN1", "nL1", "sh", "t_l2") + " cc_dec(rc); }")
    a(":SRP aN1,aS2,t_l2 is t_op=0xF0 & aN1 & nL1 & t_l2 & aS2 { local sh = ((aS2 & 63) ^ 32) - 32; " + call("packed_shift", "aN1", "nL1", "sh", "t_l2") + " cc_dec(rc); }")
    return L
def executed():
    """EXECUTE with a known target: the analyzer puts the bytes of the target into context, here they get the meaning with the length from the register."""
    L = ["", "# EXECUTE. Without a known target, or for a target without a form here, it is the call execute(register, target)."]; a = L.append
    for k in "12":  # a context field with registers attached would lose its "noflow", so the base registers stand in a table
        for n in range(1, 16): a(f"xB{k}: r{n} is x_b{k}={n} & r{n} {{ export r{n}; }}")
        a(f'xA{k}: x_d{k}"("xB{k}")" is x_d{k} & xB{k} {{ local a:$(A) = xB{k} + x_d{k}; export a; }}'); a(f'xA{k}: x_d{k} is x_d{k} & x_b{k}=0 {{ export *[const]:$(A) x_d{k}; }}')
    call = lambda f, *q: " ".join(f"q{i + 1} = {v};" for i, v in enumerate(q)) + f" call {F[f]};"
    for t, nm, head, reg, num, tg in (("W", "EX", "w_op=0x44", "w_r1", "w_r1n", "aRX"), ("T", "EXRL", "t_op=0xC6 & t_op4=0", "t_r1", "t_r1n", "rel32d")):
        a(f'xN{t}: "("{reg}")" is {reg} & x_l {{ local n:$(A) = (({reg} | x_l) & 0xff) + 1; export n; }}'); a(f'xN{t}: "("n")" is {num}=0 & x_l [ n = x_l + 1; ] {{ export *[const]:$(A) n; }}')
        a(f'xM{t}: "("{reg}"/16)" is {reg} & x_l1 {{ local n:$(A) = ((({reg} | (x_l1 << 4)) >> 4) & 15) + 1; export n; }}'); a(f'xM{t}: "("n")" is {num}=0 & x_l1 [ n = x_l1 + 1; ] {{ export *[const]:$(A) n; }}')
        a(f'xK{t}: "("{reg}"%16)" is {reg} & x_l2 {{ local n:$(A) = (({reg} | x_l2) & 15) + 1; export n; }}'); a(f'xK{t}: "("n")" is {num}=0 & x_l2 [ n = x_l2 + 1; ] {{ export *[const]:$(A) n; }}')
        a(f'xI{t}: {reg} is {reg} & x_l {{ local n:1 = {reg}:1 | x_l; export n; }}'); a(f'xI{t}: x_l is {num}=0 & x_l {{ export *[const]:1 x_l; }}')
        n, m, k, i = f"xN{t}", f"xM{t}", f"xK{t}", f"xI{t}"
        def x(op, name, body, extra="", ops="xA1^$n,xA2"):
            o = ops.replace("$n", n).replace("$m", m).replace("$k", k).replace("$i", i); ids = [w for w in re.findall(r"x[A-Z][A-Z0-9]*", o)]
            a(f'x{nm}: "{name} "^{o} is c_exec=1 & x_op=0x{op}{extra} & {" & ".join(dict.fromkeys(ids))} {{ {body} }}')
        for ph, f, args, cc in ((2, "memcpy", ("xA1", "xA2", n), ""), (4, "copy_left", ("xA1", "xA2", n), ""), (3, "memset", ("xA1", "$(ZA)(*:1 xA2)", n), "")): x("D2", "MVC", call(f, *args) + cc, f" & c_ph={ph}")
        for op, name, f in (("D4", "NC", "memand"), ("D6", "OC", "memor"), ("D7", "XC", "memxor")):
            for ph in (2, 3, 4): x(op, name, call(f, "xA1", "xA2", n) + " cc_logic(rc);", f" & c_ph={ph}")
            x(op, name, call("memset", "xA1", "0", n) + " cc_zero();" if name == "XC" else call("any_bit", "xA1", n) + " cc_logic(rc);", " & c_ph=5")
        x("D2", "MVC", "", " & c_ph=5"); x("D5", "CLC", call("memcmp", "xA1", "xA2", n) + " cc_sign(rc);"); x("D1", "MVN", call("move_numerics", "xA1", "xA2", n)); x("D3", "MVZ", call("move_zones", "xA1", "xA2", n)); x("E8", "MVCIN", call("move_inverse", "xA1", "xA2", n))
        x("DC", "TR", call("translate", "xA1", n, "xA2")); x("DD", "TRT", call("translate_test", "xA1", n, "xA2") + f" trt_result(xA1, xA2, {n});"); x("DE", "ED", call("edit", "xA1", n, "xA2") + " cc_sign(rc);")
        for op, name, f, cc in (("F1", "MVO", "move_with_offset", ""), ("F2", "PACK", "pack", ""), ("F3", "UNPK", "unpack", ""), ("F8", "ZAP", "packed_copy", " cc_dec(rc);"), ("F9", "CP", "packed_compare", " cc_sign(rc);"), ("FA", "AP", "packed_add", " cc_dec(rc);"), ("FB", "SP", "packed_subtract", " cc_dec(rc);"), ("FC", "MP", "packed_multiply", ""), ("FD", "DP", "packed_divide", "")):
            x(op, name, call(f, "xA1", m, "xA2", k) + cc, ops="xA1^$m,xA2^$k")
        x("91", "TM", f"local v:1 = *:1 xA1; cc_tm({'v'}, {i});", ops="xA1,$i"); x("92", "MVI", f"*:1 xA1 = {i};", ops="xA1,$i"); x("95", "CLI", f"local v:1 = *:1 xA1; local w:1 = {i}; cc_ucmp(v, w);", ops="xA1,$i")
        for op, name, c in (("94", "NI", "&"), ("96", "OI", "|"), ("97", "XI", "^")): x(op, name, f"local v:1 = *:1 xA1 {c} {i}; *:1 xA1 = v; cc_logic(v);", ops="xA1,$i")
        a(f':{nm} {reg},{tg} is {head} & c_exec=0 & {reg} & {tg} {{ q1 = {reg}; q2 = {tg}; call {F["execute"]}; cc_set(rc); }}'); a(f':{nm} {num},{tg} is {head} & c_exec=0 & {num} & {num}=0 & {tg} {{ q1 = 0; q2 = {tg}; call {F["execute"]}; cc_set(rc); }}')
        a(f'x{nm}: is c_exec=1 & {reg} & c_target {{ q1 = {reg}; q2 = c_target; call {F["execute"]}; cc_set(rc); }}')
        a(f':{nm} {reg},{tg}^" "^x{nm} is {head} & c_exec=1 & {reg} & {tg} & x{nm} {{ build x{nm}; }}')
    return L
def standing(line):
    """SLEIGH does not let a printed field be constrained: the constraint goes to its twin, the same bits under the name with a k."""
    import re
    if " is " not in line: return line
    disp, rest = line.split(" is ", 1); k = min([i for i in (rest.find("["), rest.find("{")) if i >= 0] or [0])
    if not k: return line
    pat, act = rest[:k], rest[k:]
    for n in dict.fromkeys(re.findall(r"\b[hwetx]_[A-Za-z0-9]+\b", re.sub(r'"[^"]*"', " ", disp))):
        pat = re.sub(r"\b" + n + r"(!?=)", n + r"k\1", pat)
        if not re.search(r"\b" + n + r"\b", pat): pat = re.sub(r"\b" + n + "k", n + " & " + n + "k", pat, count=1)
    return disp + " is " + pat + act
def halves(line):
    """A constructor that writes the high half of a register writes the whole register: when the halves are written one by one, the decompiler can lose the value of the low half."""
    m = re.match(r"(.*?)\{(.*)\}$", line); k = m and re.search(r"\b([wet])H1\b", m.group(2))
    if k and re.search(k.group(1) + r"H1 = |(?:add|addl|addi|sub|subl)\(" + k.group(1) + "H1,", m.group(2)):
        h, g = k.group(1) + "H1", k.group(1) + "G1"; line = f"{m.group(1).rstrip()} & {g} {{ local h:4 = {h};{m.group(2).rstrip().replace(h, 'h')} {g} = (zext(h) << 32) | ({g} & 0xffffffff); }}"
    return re.sub(r"\br(\d+)h = (\*:4 \(tmpea \+ off\));", r"$(R\1G) = (zext(\2) << 32) | ($(R\1G) & 0xffffffff);", line)
def out():
    L = ["# GENERATED by tools/gen_core.py - do not edit.", ""]
    L += [f'@define F_{k} "{v}"' for k, v in F.items()] + ['@include "s390x_core.sinc"', ""]
    for line in T.strip().split("\n"):
        for item in line.split("|"):
            name, fmt, op, w, src, sem = item.split(); W = "8" if w == "8" else "4"; r = {"4": "R", "8": "G", "h": "H"}[w]; mn = {"4": "0x80000000", "8": "0x8000000000000000", "h": "0x80000000"}[w]
            o1 = int(op[:2], 16)
            if fmt == "RR": d, b, pat = "h" + r + "1", "h" + r + "2", f"h_op=0x{op}"; ops = [d, b]; a = d
            elif fmt in ("RRE", "RRF"):
                d = "e" + r + "1"; k = "3" if fmt == "RRF" else "2"; a = "e" + r + "2" if fmt == "RRF" else d
                sr = {"h": "H", "l": "R", "s4": "R", "u4": "R"}.get(src, r); b = "e" + sr + k; pat = f"w_op16=0x{op}"; ops = [d, a, b] if fmt == "RRF" else [d, b]
            elif fmt == "RX": d, b, pat = "w" + r + "1", "aRX", f"w_op=0x{op}"; ops = [d, b]; a = d
            elif fmt == "RXY": d, b, pat = "t" + r + "1", "aRXY", f"t_op=0x{op[:2]} & t_op2=0x{op[2:]}"; ops = [d, b]; a = d
            elif fmt == "RILm": d, b, pat = "t" + r + "1", "rel32d", f"t_op=0x{op[:2]} & t_op4=0x{op[2]}"; ops = [d, b]; a = d
            elif fmt == "RI": d, b, pat = "w" + r + "1", {"s": "w_s16", "u": "w_i16"}[src], f"w_op=0x{op[:2]} & w_op4=0x{op[2]}"; ops = [d, b]; a = d
            elif fmt == "RIL": d, b, pat = "t" + r + "1", {"s": "t_s32", "u": "t_i32"}[src], f"t_op=0x{op[:2]} & t_op4=0x{op[2]}"; ops = [d, b]; a = d
            elif fmt == "RIEd": d, a, b, pat = "t" + r + "1", "t" + r + "3", "t_ri4", f"t_op=0x{op[:2]} & t_op2=0x{op[2:]}"; ops = [d, a, b]
            mem = fmt in ("RX", "RXY", "RILm"); at = b
            n = {"=": W, "h": "4", "l": "4"}.get(src, src[1:] if len(src) > 1 else W)
            if sem == "st": body = f"*:{n} {at} = {d}{'' if n == W else ':' + n};"
            else:
                e = f"*:{n} {at}" if mem else (b if n == W or src in ("s4", "u4", "h", "l") else f"{b}:{n}")
                if fmt in ("RI", "RIL", "RIEd"):                       # constants: give them the width of the operation
                    e = "c"; pre = f"local c:{W} = {b}; "
                else: pre = ""; e = f"sext({e})" if src[0] == "s" and n != W else (f"zext({e})" if src[0] == "u" and n != W else e)
                body = pre + "".join({"D": d, "A": a, "B": e, "W": W}.get(t, t) if len(t) == 1 else (mn if t == "MIN" else t) for t in __import__("re").findall(r"\w+|\W", SEM[sem]))
                if sem == "mov" and pre: body = f"{d} = {b};"
            L.append(f":{name} {','.join(ops)} is {pat} & {' & '.join(ops)} {{ {body} }}")
            if name in ("SR", "XR", "SLR", "LTR"):                     # the same register twice: clear, or test only
                z = {"SR": "hR1 = 0; cc_zero();", "XR": "hR1 = 0; cc_zero();", "SLR": "hR1 = 0; cc_set(2:1);", "LTR": "cc_sign(hR1);"}[name]
                L.append(f":{name} hR1,hR2 is {pat} & hR1 & hR2 & h_r1n=h_r2n {{ {z} }}")
            if name in ("SGR", "XGR", "LTGR"):
                z = "cc_sign(eG1);" if name == "LTGR" else "eG1 = 0; cc_zero();"
                L.append(f":{name} eG1,eG2 is {pat} & eG1 & eG2 & e_r1n=e_r2n {{ {z} }}")
            if name in ("SLBR", "SLBGR"):
                L.append(f":{name} {d},{b} is {pat} & {d} & {b} & e_r1n=e_r2n {{ local bo = CC01; {d} = -zext(bo); cc_carry({d}, !bo); }}")
    # register ranges: LM, STM and their relatives. tmpea is the address of the first register.
    L += ["", "# Register-range instructions: table xA_n is register n of a range that does not wrap, xB_n and xC_n are the parts up to and from register 0."]
    ops = [("LM", "w", "w_op=0x98", 4, "l", 0, "wR1", "wR3", "aRS"), ("STM", "w", "w_op=0x90", 4, "l", 1, "wR1", "wR3", "aRS"), ("LAM", "w", "w_op=0x9A", 4, "a", 0, "w_a1", "w_a3", "aRS"), ("STAM", "w", "w_op=0x9B", 4, "a", 1, "w_a1", "w_a3", "aRS"),
           ("LMY", "t", "t_op=0xEB & t_op2=0x98", 4, "l", 0, "tR1", "tR3", "aRSY"), ("STMY", "t", "t_op=0xEB & t_op2=0x90", 4, "l", 1, "tR1", "tR3", "aRSY"), ("LMG", "t", "t_op=0xEB & t_op2=0x04", 8, "g", 0, "tG1", "tG3", "aRSY"), ("STMG", "t", "t_op=0xEB & t_op2=0x24", 8, "g", 1, "tG1", "tG3", "aRSY"),
           ("LMH", "t", "t_op=0xEB & t_op2=0x96", 4, "h", 0, "tH1", "tH3", "aRSY"), ("STMH", "t", "t_op=0xEB & t_op2=0x26", 4, "h", 1, "tH1", "tH3", "aRSY"), ("LAMY", "t", "t_op=0xEB & t_op2=0x9A", 4, "a", 0, "t_a1", "t_a3", "aRSY"), ("STAMY", "t", "t_op=0xEB & t_op2=0x9B", 4, "a", 1, "t_a1", "t_a3", "aRSY")]
    done = set()
    for name, tk, pat, n, kind, store, o1, o3, ea in ops:
        key = tk + kind + ("s" if store else "l")
        if key not in done:
            done.add(key)
            for part, inr, off in (("A", "{t}_r1n<={i} & {t}_r3n>={i}", "({i} - {t}_r1n) * {n}"), ("B", "{t}_r1n<={i}", "({i} - {t}_r1n) * {n}"), ("C", "{t}_r3n>={i}", "(16 - {t}_r1n + {i}) * {n}")):
                for i in range(16):
                    reg = f"$(R{i}{'G' if kind == 'g' else 'L'})" if kind in "gl" else (f"r{i}h" if kind == "h" else f"a{i}")
                    act = f"*:{n} (tmpea + off) = {reg};" if store else f"{reg} = *:{n} (tmpea + off);"
                    L.append(f"{key}{part}{i}: off is {inr.format(t=tk, i=i).replace('n<', 'nk<').replace('n>', 'nk>')} & {tk}_r1n [ off = {off.format(t=tk, i=i, n=n)}; ] {{ {act} }}")
                    L.append(f"{key}{part}{i}: is {tk}_op {{ }}")
        al = " & ".join(f"{key}A{i}" for i in range(16)); bl = " & ".join([f"{key}B{i}" for i in range(16)] + [f"{key}C{i}" for i in range(16)])
        ba = " ".join(f"build {key}A{i};" for i in range(16)); bb = " ".join([f"build {key}B{i};" for i in range(16)] + [f"build {key}C{i};" for i in range(16)])
        L.append(f":{name} {o1},{o3},{ea} is {pat} & {o1} & {o3} & {ea} & {tk}_r1n<={tk}_r3n & {al} {{ tmpea = {ea}; {ba} }}")
        L.append(f":{name} {o1},{o3},{ea} is {pat} & {o1} & {o3} & {ea} & {tk}_r3n<{tk}_r1n & {bl} {{ tmpea = {ea}; {bb} }}")
    # insert, store and compare characters under mask
    L += ["", "# Characters under mask: contiguous masks as one 1-4 byte access."]
    for name, fmt, regs in (("ICM", "w_op=0xBF", ("wR1", "w_m3", "aRS", "wR1")), ("STCM", "w_op=0xBE", ("wR1", "w_m3", "aRS", "wR1")), ("CLM", "w_op=0xBD", ("wR1", "w_m3", "aRS", "wR1")),
                            ("ICMY", "t_op=0xEB & t_op2=0x81", ("tR1", "t_m3", "aRSY", "tR1")), ("STCMY", "t_op=0xEB & t_op2=0x2D", ("tR1", "t_m3", "aRSY", "tR1")), ("CLMY", "t_op=0xEB & t_op2=0x21", ("tR1", "t_m3", "aRSY", "tR1")),
                            ("ICMH", "t_op=0xEB & t_op2=0x80", ("tH1", "t_m3", "aRSY", "tH1")), ("STCMH", "t_op=0xEB & t_op2=0x2C", ("tH1", "t_m3", "aRSY", "tH1")), ("CLMH", "t_op=0xEB & t_op2=0x20", ("tH1", "t_m3", "aRSY", "tH1"))):
        r, mf, ea, _ = regs; kind = name.rstrip("YH") if name not in ("ICMH", "ICMY") else "ICM"
        for m in range(16):
            by = [i for i in range(4) if m & (8 >> i)]; n = len(by)
            if m == 0: body = "cc_zero();" if kind != "STCM" else ""
            elif by == list(range(by[0], by[-1] + 1)):
                sh = 8 * (3 - by[-1]); mask = ((1 << 8 * n) - 1) << sh; val = f"({r} >> {sh}):{n}" if sh else (f"{r}:{n}" if n < 4 else r)
                if kind == "ICM":
                    new = "v" if n == 4 else (f"(zext(v) << {sh})" if sh else "zext(v)")
                    body = f"local v:{n} = *:{n} {ea}; cc_sign(v); {r} = {new if n == 4 else f'({r} & 0x{0xFFFFFFFF ^ mask:x}) | {new}'};"
                elif kind == "STCM": body = f"*:{n} {ea} = {val};" if not sh else f"local v:4 = {r} >> {sh}; *:{n} {ea} = v:{n};"
                else: body = (f"local v:4 = {r} >> {sh}; local a:{n} = v:{n}; " if n < 4 else f"local a:4 = {r}; ") + f"local b:{n} = *:{n} {ea}; cc_ucmp(a, b);"
            else:                                                      # split masks, byte by byte
                g = "local g:4 = 0; " + "".join(f"g = g | (((({r} >> {8 * (3 - b)}) & 0xff)) << {8 * (n - 1 - k)}); " for k, b in enumerate(by))
                if kind == "ICM":
                    keep = 0xFFFFFFFF
                    for b in by: keep &= ~(0xFF << 8 * (3 - b))
                    body = f"local v:{n} = *:{n} {ea}; cc_sign(v); local x:4 = zext(v); {r} = ({r} & 0x{keep:x})" + "".join(f" | (((x >> {8 * (n - 1 - k)}) & 0xff) << {8 * (3 - b)})" for k, b in enumerate(by)) + ";"
                elif kind == "STCM": body = g + f"*:{n} {ea} = g:{n};"
                else: body = g + f"local a:{n} = g:{n}; local b:{n} = *:{n} {ea}; cc_ucmp(a, b);"
            L.append(f":{name} {r},{mf},{ea} is {fmt} & {r} & {mf} & {mf[0]}_x2n={m} & {ea} {{ {body} }}")
    L += conditions() + storage() + executed()
    return "\n".join(halves(standing(x)) for x in L if x is not None) + "\n"
if __name__ == "__main__":
    open(sys.argv[1], "w").write(out())
    with open(sys.argv[1].replace("s390x_gen.sinc", "s390x.functions"), "w") as f:
        f.write("# Machine functions: address, name, result, parameters. GENERATED by tools/gen_core.py.\n")
        for l in FN: f.write(F[l.split()[0]] + " " + l + "\n")
