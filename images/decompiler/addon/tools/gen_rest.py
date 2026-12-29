"""Writes data/languages/s390x_rest.sinc: floating point and vector instructions, and a visible form for every other operation code that binutils
knows. gen_rest.py DIRECTORY (reads tools/opcodes.tsv, s390x_core.sinc and s390x_gen.sinc; appends to s390x.functions).
An instruction without a meaning here is a call with its name and operands. When it reads or writes storage or sets the condition code it is a
machine function (a call, so that the decompiler keeps the storage around it honest), else an operation with a result."""
import os, re, sys
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
from missing import codes
SETS_CC = set("""UPT PTFF PFPO TAM SCK SIGP LRA LRAG LRAY TPROT STSI ESTA IAC STFLE PLO CSP CSPG CSST RRBE SSKE TB CSCH HSCH MSCH SSCH STSCH TSCH TPI RSCH RCHP XSCH SIE CFC TEND TBEGIN TBEGINC LPD LPDG
CUSE CMPSC TRE CU21 CU12 CU14 CU24 CU41 CU42 TRTT TRTO TROT TROO TRTR TRTRE TRTE SRSTU MVPG MVCLU CLCLU MVCK MVCP MVCS MVCOS TP UNPKA UNPKU KM KMC KMF KMO KMCTR KMA KMAC KIMD KLMD PRNO PCC PCKMO SORTL DFLTCC KDSA NNPA
ADTRA AXTRA SDTRA SXTRA CDTR CXTR KDTR KXTR CEDTR CEXTR LTDTR LTXTR CFDTR CFXTR CGDTRA CGXTRA CLFDTR CLFXTR CLGDTR CLGXTR TDCET TDCDT TDCXT TDGET TDGDT TDGXT AXBR SXBR CXBR KXBR LTXBR LCXBR LNXBR LPXBR AXR SXR CXR LTXR LCXR LNXR LPXR CFXR CGXR
CFXBRA CGXBRA CLFXBR CLGXBR TCXB VTM VISTR VFEE VFENE VFAE VCEQ VCH VCHL VPKS VPKLS VTP VCP VAP VSP VMP VMSP VDP VRP VSDP VSRP VSRPR VPSOP VCVB VCVBG VCVD VCVDG VCVDQ VCVBQ WFC WFK VFCE VFCHE VFCH VFTCI VSTRC VSTRS VEC VECL VTZ VPKZ VPKZR VSCHP VSCSHP LASP STCRW TABORT CLGIT EREG EREGG PT PTI PC QSI LSCTL QPACI SPCTR LCCTL LPCTL ECPGA RP PGIN PGOUT LPTEA PTF IRBM""".split())
PAIR = set("CUSE CMPSC TRE CU21 CU12 CU14 CU24 CU41 CU42 TRTT TRTO TROT TROO TRTRE TRTE KM KMC KMF KMO KMAC KIMD KLMD PRNO SORTL".split())
NOTE = set("STFPC".split())                                     # stores: the first register is an operand, not a result
STORES = re.compile(r"^(ST|VST|VSCE|SPT|SCK|SPX|SSM|MSTA|SSAR|TAR|SPKA|SAC|SIGA|LCTL|TRAC|LMD|LPSW|SRNM|LFAS|LPP|CS|PLO|TB|SSKE|PTLB|IVSK|BSG|BSA|STURA|STURG|PPA|EREG|LASP|TPROT|TS|CLFI|TDC|TDG|TCXB|C[DX]TR|K[DX]TR|CE[DX]TR|CXBR|KXBR|CXR|VTM|VTP|VTZ|VCP|WF[CK]|VEC|VSTR[LS]|VUPKZ|CPDT|CPXT|CZDT|CZXT|PFCR|MVPG|CDSTR)")
FIELDS = {"H": "", "W": "", "T": ""}                             # nibbles by name, included into the token definitions
def fp():
    L = ["", "# ---------------------------------------------------------------- floating point", "# Registers are doubles in their left half of a vector register, shorts in the left half of that. Hexadecimal floating point (the format of",
         "# S/370 and of C programs compiled without FLOAT(IEEE)) has no counterpart in C: its arithmetic is a named operation, hex_add(a, b), and its",
         "# constants stay bit patterns."]
    a = L.append
    a('aRXE: t_d1"("t_x2","t_b1")" is t_d1 & t_x2 & t_b1 { local a:$(A) = t_b1 + t_x2 + t_d1; export a; }'); a('aRXE: t_d1"(,"t_b1")" is t_d1 & t_x2n=0 & t_b1 { local a:$(A) = t_b1 + t_d1; export a; }')
    a('aRXE: t_d1"("t_x2")" is t_d1 & t_x2 & t_b1n=0 { local a:$(A) = t_x2 + t_d1; export a; }'); a('aRXE: t_d1 is t_d1 & t_x2n=0 & t_b1n=0 { export *[const]:$(A) t_d1; }')
    a("macro cc_fsign(r) { CC0 = r f== 0; CC1 = r f< 0; CC2 = 0 f< r; CC3 = nan(r); CC01 = r f<= 0; CC02 = 0 f<= r; CC03 = nan(r) || r f== 0; }")
    a("macro cc_fcmp(a, b) { CC0 = a f== b; CC1 = a f< b; CC2 = b f< a; CC3 = nan(a) || nan(b); CC01 = a f<= b; CC02 = b f<= a; CC03 = nan(a) || nan(b) || a f== b; }")
    for o in ("hex_add hex_subtract hex_multiply hex_multiply_long hex_divide hex_compare hex_halve hex_sqrt hex_round hex_to_int hex_to_long hex_from_int hex_from_long hex_to_float hex_from_float hex_add_unnormalized hex_subtract_unnormalized hex_integer float_class float_round float_to_int float_to_long float_to_uint float_to_ulong checksum".split()): a(f"define pcodeop {o};")
    for s, w, z in (("s", 4, "0x80000000"), ("", 8, "0x8000000000000000")):
        f1, f2, t1, ea = "e_f1" + s, "e_f2" + s, "t_f1" + s, "aRXE"; hi = "0" if w == 4 else "1"; E = "E" if w == 4 else "D"
        r = lambda nm, code, body, ops=None: a(f":{nm} {ops or f'{f1},{f2}'} is w_op16=0x{code} & {' & '.join((ops or f'{f1},{f2}').split(','))} {{ {body} }}")
        m = lambda nm, op2, body: a(f":{nm} {t1},{ea} is t_op=0xED & t_op2=0x{op2} & {t1} & {ea} {{ local b:{w} = *:{w} {ea}; {body} }}")
        r(f"LP{E}BR", f"B3{hi}0", f"{f1} = abs({f2}); cc_fsign({f1});"); r(f"LN{E}BR", f"B3{hi}1", f"{f1} = f- abs({f2}); cc_fsign({f1});"); r(f"LT{E}BR", f"B3{hi}2", f"{f1} = {f2}; cc_fsign({f1});"); r(f"LC{E}BR", f"B3{hi}3", f"{f1} = f- {f2}; cc_fsign({f1});")
        for nm, d, body in (("K", "8", "cc_fcmp(D, b);"), ("C", "9", "cc_fcmp(D, b);"), ("A", "A", "D = D f+ b; cc_fsign(D);"), ("S", "B", "D = D f- b; cc_fsign(D);"), ("D", "D", "D = D f/ b;")):
            r(f"{nm}{E}BR", f"B3{hi}{d}", f"local b = {f2}; " + body.replace("D", f1)); m(f"{nm}{E}B", f"{hi}{d}", body.replace("D", t1))
        r("MEEBR" if w == 4 else "MDBR", "B317" if w == 4 else "B31C", f"{f1} = {f1} f* {f2};"); m("MEEB" if w == 4 else "MDB", "17" if w == 4 else "1C", f"{t1} = {t1} f* b;"); r(f"SQ{E}BR", "B314" if w == 4 else "B315", f"{f1} = sqrt({f2});"); m(f"SQ{E}B", "14" if w == 4 else "15", f"{t1} = sqrt(b);")
        for nm, d, sg in (("MA", "E", "f+"), ("MS", "F", "f-")):
            a(f":{nm}{E}BR e_f3{s},{f1},{f2} is w_op16=0xB3{hi}{d} & e_f3{s} & {f1} & {f2} {{ e_f3{s} = ({f1} f* {f2}) {sg} e_f3{s}; }}"); a(f":{nm}{E}B t_fr1{s},t_f1{s},aRXE is t_op=0xED & t_op2=0x{hi}{d} & t_fr1{s} & t_f1{s} & aRXE {{ t_fr1{s} = (t_f1{s} f* *:{w} aRXE) {sg} t_fr1{s}; }}")
        a(f":TC{E}B {t1},aRXE is t_op=0xED & t_op2=0x{'10' if w == 4 else '11'} & {t1} & aRXE {{ local c:1 = float_class({t1}, aRXE & 0xfff); cc_logic(c); }}")
        # conversions between binary floating point and integers; e_m3 is the rounding mode, 5 is the cast of C
        for nm, code, src, un in ((f"C{E}FBR", "4" if w == 4 else "5", "eR2", 0), (f"C{E}GBR", "4" if w == 4 else "5", "eG2", 0)):
            hx = "9" if src == "eR2" else "A"; a(f":{nm} {f1},{src} is w_op16=0xB3{hx}{code} & {f1} & {src} {{ {f1} = int2float({src}); }}"); lx = "0" if w == 4 else "1"
            a(f":{nm.replace('FBR', 'LFBR').replace('GBR', 'LGBR')} {f1},{src} is w_op16=0xB3{hx}{lx} & {f1} & {src} {{ local u:{'8' if src == 'eR2' else '9'} = zext({src}); {f1} = int2float(u); }}")
        for nm, hx, d, iw, un in ((f"CF{E}BR", "9", "8" if w == 4 else "9", 4, 0), (f"CG{E}BR", "A", "8" if w == 4 else "9", 8, 0), (f"CLF{E}BR", "9", "C" if w == 4 else "D", 4, 1), (f"CLG{E}BR", "A", "C" if w == 4 else "D", 8, 1)):
            R = "eR1" if iw == 4 else "eG1"; fn = "float_to_" + ("u" if un else "") + ("int" if iw == 4 else "long")
            a(f":{nm} {R},e_m3,{f2} is w_op16=0xB3{hx}{d} & {R} & e_m3 & {f2} {{ local v = {f2}; cc_fsign(v); local m:1 = e_m3; {R} = {fn}(v, m); }}")
            if not un: a(f":{nm} {R},e_m3,{f2} is w_op16=0xB3{hx}{d} & {R} & e_m3 & e_m3n=5 & {f2} {{ local v = {f2}; cc_fsign(v); {R} = trunc(v); }}")
        a(f":FI{E}BR {f1},e_m3,{f2} is w_op16=0xB35{'7' if w == 4 else 'F'} & {f1} & e_m3 & {f2} {{ local m:1 = e_m3; {f1} = float_round({f2}, m); }}")
        for k, fn in ((6, "ceil"), (7, "floor"), (0, "round")): a(f":FI{E}BR {f1},e_m3,{f2} is w_op16=0xB35{'7' if w == 4 else 'F'} & {f1} & e_m3 & e_m3n={k} & {f2} {{ {f1} = {fn}({f2}); }}")
        # hexadecimal
        b = "3" if w == 4 else "2"; c = "7" if w == 4 else "6"
        h = lambda nm, d, body, rr=True: (a(f":{nm}R h_f1{s},h_f2{s} is h_op=0x{b}{d} & h_f1{s} & h_f2{s} {{ local b:{w} = h_f2{s}; {body.replace('D', 'h_f1' + s)} }}") if rr else None)
        x = lambda nm, d, body: a(f":{nm} w_f1{s},aRX is w_op=0x{c}{d} & w_f1{s} & aRX {{ local b:{w} = *:{w} aRX; {body.replace('D', 'w_f1' + s)} }}")
        cc = f"local z:{w} = 0; local c:4 = hex_compare(D, z); cc_sign(c);"
        h(f"LP{E}", "0", f"D = b & ~{z}; " + cc); h(f"LN{E}", "1", f"D = b | {z}; " + cc); h(f"LT{E}", "2", "D = b; " + cc); h(f"LC{E}", "3", f"D = b ^ {z}; " + cc); h("H" + E, "4", "D = hex_halve(b);"); h("L" + E, "8", "D = b;")
        for nm, d, body in ((f"C{E}", "9", "local c:4 = hex_compare(D, b); cc_sign(c);"), (f"A{E}", "A", "D = hex_add(D, b); " + cc), (f"S{E}", "B", "D = hex_subtract(D, b); " + cc), (f"D{E}", "D", "D = hex_divide(D, b);"), ("AU" if w == 4 else "AW", "E", "D = hex_add_unnormalized(D, b); " + cc), ("SU" if w == 4 else "SW", "F", "D = hex_subtract_unnormalized(D, b); " + cc)): h(nm, d, body); x(nm, d, body)
        r(f"SQ{E}R", "B245" if w == 4 else "B244", f"{f1} = hex_sqrt({f2});"); m(f"SQ{E}", "34" if w == 4 else "35", f"{t1} = hex_sqrt(b);"); r(f"FI{E}R", "B377" if w == 4 else "B37F", f"{f1} = hex_integer({f2});")
        for nm, d in (("MA", "E"), ("MS", "F")):
            g = "hex_add" if nm == "MA" else "hex_subtract"; k = "2" if w == 4 else "3"
            a(f":{nm}{E}R e_f3{s},{f1},{f2} is w_op16=0xB3{k}{d} & e_f3{s} & {f1} & {f2} {{ local p:{w} = hex_multiply({f1}, {f2}); e_f3{s} = {g}(p, e_f3{s}); }}"); a(f":{nm}{E} t_fr1{s},t_f1{s},aRXE is t_op=0xED & t_op2=0x{k}{d} & t_fr1{s} & t_f1{s} & aRXE {{ local p:{w} = hex_multiply(t_f1{s}, *:{w} aRXE); t_fr1{s} = {g}(p, t_fr1{s}); }}")
        for nm, d, R, fn in ((f"C{E}FR", "B3B4" if w == 4 else "B3B5", "eR2", "hex_from_int"), (f"C{E}GR", "B3C4" if w == 4 else "B3C5", "eG2", "hex_from_long")): a(f":{nm} {f1},{R} is w_op16=0x{d} & {f1} & {R} {{ {f1} = {fn}({R}); }}")
        for nm, d, R, fn in ((f"CF{E}R", "B3B8" if w == 4 else "B3B9", "eR1", "hex_to_int"), (f"CG{E}R", "B3C8" if w == 4 else "B3C9", "eG1", "hex_to_long")): a(f":{nm} {R},e_m3,{f2} is w_op16=0x{d} & {R} & e_m3 & {f2} {{ local m:1 = e_m3; local v = {f2}; {R} = {fn}(v, m); local z:{w} = 0; local c:4 = hex_compare(v, z); cc_sign(c); }}")
    a(":MDR h_f1,h_f2 is h_op=0x2C & h_f1 & h_f2 { h_f1 = hex_multiply(h_f1, h_f2); }"); a(":MD w_f1,aRX is w_op=0x6C & w_f1 & aRX { w_f1 = hex_multiply(w_f1, *:8 aRX); }")
    a(":MDER h_f1,h_f2s is h_op=0x3C & h_f1 & h_f1s & h_f2s { h_f1 = hex_multiply_long(h_f1s, h_f2s); }"); a(":MDE w_f1,aRX is w_op=0x7C & w_f1 & w_f1s & aRX { w_f1 = hex_multiply_long(w_f1s, *:4 aRX); }")
    a(":MEER e_f1s,e_f2s is w_op16=0xB337 & e_f1s & e_f2s { e_f1s = hex_multiply(e_f1s, e_f2s); }"); a(":MEE t_f1s,aRXE is t_op=0xED & t_op2=0x37 & t_f1s & aRXE { t_f1s = hex_multiply(t_f1s, *:4 aRXE); }")
    a(":LEDR h_f1s,h_f2 is h_op=0x35 & h_f1s & h_f2 { h_f1s = hex_round(h_f2); }"); a(":LDER e_f1,e_f2s is w_op16=0xB324 & e_f1 & e_f2s { e_f1 = zext(e_f2s) << 32; }"); a(":LDE t_f1,aRXE is t_op=0xED & t_op2=0x24 & t_f1 & aRXE { t_f1 = zext(*:4 aRXE) << 32; }")
    a(":THDR e_f1,e_f2 is w_op16=0xB359 & e_f1 & e_f2 { e_f1 = hex_from_float(e_f2); local z:8 = 0; local c:4 = hex_compare(e_f1, z); cc_sign(c); }"); a(":TBDR e_f1,e_m3,e_f2 is w_op16=0xB351 & e_f1 & e_m3 & e_f2 { local m:1 = e_m3; e_f1 = hex_to_float(e_f2, m); cc_fsign(e_f1); }")
    a(":LDEBR e_f1,e_f2s is w_op16=0xB304 & e_f1 & e_f2s { e_f1 = float2float(e_f2s); }"); a(":LDEB t_f1,aRXE is t_op=0xED & t_op2=0x04 & t_f1 & aRXE { t_f1 = float2float(*:4 aRXE); }"); a(":LEDBR e_f1s,e_f2 is w_op16=0xB344 & e_f1s & e_f2 { e_f1s = float2float(e_f2); }")
    a(":MDEBR e_f1,e_f2s is w_op16=0xB30C & e_f1 & e_f1s & e_f2s { local x:8 = float2float(e_f1s); local y:8 = float2float(e_f2s); e_f1 = x f* y; }"); a(":MDEB t_f1,aRXE is t_op=0xED & t_op2=0x0C & t_f1 & t_f1s & aRXE { local x:8 = float2float(t_f1s); local y:8 = float2float(*:4 aRXE); t_f1 = x f* y; }")
    for nm, op, f, n in (("LE", "78", "w_f1s", 4), ("LD", "68", "w_f1", 8)): a(f":{nm} {f},aRX is w_op=0x{op} & {f} & aRX {{ {f} = *:{n} aRX; }}")
    for nm, op, f, n in (("STE", "70", "w_f1s", 4), ("STD", "60", "w_f1", 8)): a(f":{nm} {f},aRX is w_op=0x{op} & {f} & aRX {{ *:{n} aRX = {f}; }}")
    for nm, op, f, n, st in (("LEY", "64", "t_f1s", 4, 0), ("LDY", "65", "t_f1", 8, 0), ("STEY", "66", "t_f1s", 4, 1), ("STDY", "67", "t_f1", 8, 1)): a(f":{nm} {f},aRXY is t_op=0xED & t_op2=0x{op} & {f} & aRXY {{ " + (f"*:{n} aRXY = {f};" if st else f"{f} = *:{n} aRXY;") + " }")
    a(":LZER e_f1s is w_op16=0xB374 & e_f1s { e_f1s = 0; }"); a(":LZDR e_f1 is w_op16=0xB375 & e_f1 { e_f1 = 0; }"); a(":LZXR e_f1 is w_op16=0xB376 & e_f1 & e_f1x { e_f1 = 0; e_f1x = 0; }"); a(":LXR e_f1,e_f2 is w_op16=0xB365 & e_f1 & e_f2 & e_f1x & e_f2x { local h = e_f2; local l = e_f2x; e_f1 = h; e_f1x = l; }")
    # 16 bytes: two registers whose numbers are two apart. Binary: the number of 16 bytes that C has as long double; hexadecimal: named operations on 16 bytes
    x1, x2 = "((zext(e_f1) << 64) | zext(e_f1x))", "((zext(e_f2) << 64) | zext(e_f2x))"; put = "e_f1 = v(8); e_f1x = v:8;"; H = lambda s: s.replace("e_f", "h_f")
    E = lambda nm, code, body, ops="e_f1,e_f2", more=" & e_f1x & e_f2x": a(f":{nm} {ops} is w_op16=0x{code} & {' & '.join(ops.split(','))}{more} {{ {body} }}")
    for o in "hex_to_extended hex_add_extended hex_subtract_extended hex_multiply_extended hex_divide_extended hex_compare_extended hex_sqrt_extended hex_integer_extended hex_extended_to_long hex_extended_to_int hex_from_extended float_extended_round".split(): a(f"define pcodeop {o};")
    E("LXDBR", "B305", f"local v:16 = float2float(e_f2); {put}", more=" & e_f1x"); E("LXEBR", "B306", f"local v:16 = float2float(e_f2s); {put}", "e_f1,e_f2s", " & e_f1x"); E("LDXBR", "B345", f"local x:16 = {x2}; e_f1 = float2float(x);", more=" & e_f2x"); E("LEXBR", "B346", f"local x:16 = {x2}; e_f1s = float2float(x);", "e_f1s,e_f2", " & e_f2x")
    for nm, d, s in (("AXBR", "4A", "f+"), ("SXBR", "4B", "f-"), ("MXBR", "4C", "f*"), ("DXBR", "4D", "f/")): E(nm, "B3" + d, f"local x:16 = {x1}; local y:16 = {x2}; local v:16 = x {s} y; {'cc_fsign(v); ' if d in ('4A', '4B') else ''}{put}")
    E("CXBR", "B349", f"local x:16 = {x1}; local y:16 = {x2}; cc_fcmp(x, y);"); E("KXBR", "B348", f"local x:16 = {x1}; local y:16 = {x2}; cc_fcmp(x, y);"); E("LTXBR", "B342", f"local v:16 = {x2}; cc_fsign(v); {put}"); E("SQXBR", "B316", f"local x:16 = {x2}; local v:16 = sqrt(x); {put}")
    E("LCXBR", "B343", f"local x:16 = {x2}; local v:16 = f- x; cc_fsign(v); {put}"); E("LPXBR", "B340", f"local x:16 = {x2}; local v:16 = abs(x); cc_fsign(v); {put}"); E("LNXBR", "B341", f"local x:16 = {x2}; local v:16 = f- abs(x); cc_fsign(v); {put}")
    E("MXDBR", "B307", f"local x:16 = float2float(e_f1); local y:16 = float2float(e_f2); local v:16 = x f* y; {put}", more=" & e_f1x")
    for nm, c1, c2, R in (("CXFBR", "B396", "B3B6", "eR2"), ("CXGBR", "B3A6", "B3C6", "eG2")): E(nm, c1, f"local v:16 = int2float({R}); {put}", "e_f1," + R, " & e_f1x"); E(nm.replace("BR", "R"), c2, f"local d:8 = {'hex_from_int' if R == 'eR2' else 'hex_from_long'}({R}); local v:16 = hex_to_extended(d); {put}", "e_f1," + R, " & e_f1x")
    for nm, c1, c2, R, k in (("CFXBR", "B39A", "B3BA", "eR1", "int"), ("CGXBR", "B3AA", "B3CA", "eG1", "long")):
        E(nm, c1, f"local x:16 = {x2}; local m:1 = e_m3; cc_fsign(x); {R} = float_to_{k}(x, m);", R + ",e_m3,e_f2", " & e_f2x"); E(nm, c1, f"local x:16 = {x2}; cc_fsign(x); {R} = trunc(x);", R + ",e_m3,e_f2", " & e_f2x & e_m3n=5")
        E(nm.replace("BR", "R"), c2, f"local x:16 = {x2}; local m:1 = e_m3; local h:8 = e_f2; local z:8 = 0; {R} = hex_extended_to_{k}(x, m); local c:4 = hex_compare(h, z); cc_sign(c);", R + ",e_m3,e_f2", " & e_f2x")
    E("FIXBR", "B347", f"local x:16 = {x2}; local m:1 = e_m3; local v:16 = float_extended_round(x, m); {put}", "e_f1,e_m3,e_f2")
    sign = "local z:8 = 0; local c:4 = hex_compare(e_f1, z); cc_sign(c);"
    E("LXDR", "B325", f"local v:16 = hex_to_extended(e_f2); {put}", more=" & e_f1x"); E("LXER", "B326", f"local v:16 = hex_to_extended(e_f2s); {put}", "e_f1,e_f2s", " & e_f1x"); E("LEXR", "B366", f"local x:16 = {x2}; e_f1s = hex_from_extended(x);", "e_f1s,e_f2", " & e_f2x"); E("DXR", "B22D", f"local x:16 = {x1}; local y:16 = {x2}; local v:16 = hex_divide_extended(x, y); {put}"); E("SQXR", "B336", f"local x:16 = {x2}; local v:16 = hex_sqrt_extended(x); {put}"); E("FIXR", "B367", f"local x:16 = {x2}; local v:16 = hex_integer_extended(x); {put}")
    E("CXR", "B369", f"local x:16 = {x1}; local y:16 = {x2}; local c:4 = hex_compare_extended(x, y); cc_sign(c);"); m = "0x8000000000000000"
    for nm, c, s in (("LPXR", "B360", f"& ~{m}"), ("LNXR", "B361", f"| {m}"), ("LTXR", "B362", ""), ("LCXR", "B363", f"^ {m}")): E(nm, c, f"local h = e_f2; local l = e_f2x; e_f1 = h {s}; e_f1x = l {s}; {sign}")
    P = lambda nm, op, body, more=" & h_f1x & h_f2x": a(f":{nm} h_f1,h_f2 is h_op=0x{op} & h_f1 & h_f2{more} {{ {H(body)} }}")
    P("AXR", "36", f"local x:16 = {x1}; local y:16 = {x2}; local v:16 = hex_add_extended(x, y); {put} {sign}"); P("SXR", "37", f"local x:16 = {x1}; local y:16 = {x2}; local v:16 = hex_subtract_extended(x, y); {put} {sign}"); P("MXR", "26", f"local x:16 = {x1}; local y:16 = {x2}; local v:16 = hex_multiply_extended(x, y); {put}")
    P("MXDR", "27", f"local v:16 = hex_multiply_extended(e_f1, e_f2); {put}", " & h_f1x"); P("LDXR", "25", f"local x:16 = {x2}; e_f1 = hex_from_extended(x);", " & h_f2x")
    a(":LDGR e_f1,eG2 is w_op16=0xB3C1 & e_f1 & eG2 { e_f1 = eG2; }"); a(":LGDR eG1,e_f2 is w_op16=0xB3CD & eG1 & e_f2 { eG1 = e_f2; }"); z = "0x8000000000000000"
    a(f":LPDFR e_f1,e_f2 is w_op16=0xB370 & e_f1 & e_f2 {{ e_f1 = e_f2 & ~{z}; }}"); a(f":LNDFR e_f1,e_f2 is w_op16=0xB371 & e_f1 & e_f2 {{ e_f1 = e_f2 | {z}; }}"); a(f":LCDFR e_f1,e_f2 is w_op16=0xB373 & e_f1 & e_f2 {{ e_f1 = e_f2 ^ {z}; }}"); a(f":CPSDR e_f1,e_f3,e_f2 is w_op16=0xB372 & e_f1 & e_f3 & e_f2 {{ e_f1 = (e_f2 & ~{z}) | (e_f3 & {z}); }}")
    a(":SFPC eR1 is w_op16=0xB384 & eR1 { fpc = eR1; }"); a(":EFPC eR1 is w_op16=0xB38C & eR1 { eR1 = fpc; }"); a(":STFPC aRS is w_op16=0xB29C & aRS { *:4 aRS = fpc; }"); a(":LFPC aRS is w_op16=0xB29D & aRS { fpc = *:4 aRS; }")
    a(":CKSM e_r1,e_r2 is w_op16=0xB241 & e_r1 & eR1 & e_r2 & e_r2oa { eR1 = checksum(eR1, e_r2, e_r2oa); e_r2 = e_r2 + e_r2oa; e_r2oa = 0; cc_zero(); }")
    return L
def vector():
    L = ["", "# ---------------------------------------------------------------- vector: moves, logic and single elements; lane arithmetic is a named operation"]; a = L.append
    lo, hi = " ".join(f"v{i}" for i in range(16)), " ".join(f"v{i}" for i in range(16, 32))
    for k, bit in ((1, 11), (2, 10), (3, 9), (4, 8)): a(f"tV{k}: t_v{k}a is t_v{k}a & t_rx{k}=0 {{ export t_v{k}a; }}"); a(f"tV{k}: t_v{k}b is t_v{k}b & t_rx{k}=1 {{ export t_v{k}b; }}")
    v = lambda nm, op2, ops, body, extra="", op="E7": a(f":{nm} {ops} is t_op=0x{op} & t_op2=0x{op2}{extra} & {' & '.join(re.findall(r'[A-Za-z_][A-Za-z_0-9]*', ops))} {{ {body} }}")
    v("VL", "06", "tV1,aRXE", "tV1 = *:16 aRXE;"); v("VST", "0E", "tV1,aRXE", "*:16 aRXE = tV1;"); v("VLR", "56", "tV1,tV2", "tV1 = tV2;"); v("VLVGP", "62", "tV1,t_v2r,t_v3r", "tV1 = (zext(t_v2r) << 64) | zext(t_v3r);")
    for nm, op2, e in (("VN", "68", "tV2 & tV3"), ("VNC", "69", "tV2 & ~tV3"), ("VO", "6A", "tV2 | tV3"), ("VNO", "6B", "~(tV2 | tV3)"), ("VNX", "6C", "~(tV2 ^ tV3)"), ("VX", "6D", "tV2 ^ tV3"), ("VNN", "6E", "~(tV2 & tV3)"), ("VOC", "6F", "tV2 | ~tV3")): v(nm, op2, "tV1,tV2,tV3", f"tV1 = {e};")
    v("VX", "6D", "tV1,tV2,tV3", "tV1 = 0;", " & t_v2a=t_v3a & t_rx2=0 & t_rx3=0") if False else None
    v("VSEL", "8D", "tV1,tV2,tV3,tV4", "tV1 = (tV2 & tV4) | (tV3 & ~tV4);"); a(':VGBM tV1,t_i16h is t_op=0xE7 & t_op2=0x44 & tV1 & t_i16h & t_i16h=0 { tV1 = 0; }'.replace("t_i16h & t_i16h=0", "t_i16h=0").replace("tV1,t_i16h", 'tV1,"0"')); a(':VGBM tV1,"65535" is t_op=0xE7 & t_op2=0x44 & tV1 & t_i16h=0xffff { tV1 = ~0; }')
    half = lambda top: " | ".join(f"((((t_i16h >> {top - i}) & 1) * 0xff) << {56 - 8 * i})" for i in range(8))
    a(f'maskH: n is t_i16h [ n = {half(15)}; ] {{ export *[const]:8 n; }}'); a(f'maskL: n is t_i16h [ n = {half(7)}; ] {{ export *[const]:8 n; }}')      # one bit of the operand for each byte of the register
    a(':VGBM tV1,maskH,maskL is t_op=0xE7 & t_op2=0x44 & tV1 & maskH & maskL { tV1 = (zext(maskH) << 64) | zext(maskL); }')
    for nm, n, l, s in (("B", 1, "00", "08"), ("H", 2, "01", "09"), ("F", 4, "03", "0B"), ("G", 8, "02", "0A")):
        k = {1: 0, 2: 1, 4: 2, 8: 3}[n]; W = "t_v2g" if n == 8 else "t_v2w"; last = 16 // n - 1; lane = f"local i:$(A) = aS1 & {last}; local s:$(A) = ({last} - i) * {8 * n}; "      # an element whose number is known only at run time
        v(f"VLGV{nm}", "21", "tG1,tV2,aS1", lane + "local x:16 = tV2 >> s; tG1 = " + ("x:8;" if n == 8 else f"zext(x:{n});"), f" & t_m12={k}")
        v(f"VLVG{nm}", "22", f"tV1,{W},aS1", lane + f"local m:16 = {hex((1 << 8 * n) - 1)}; m = ~(m << s); " + (f"local x:16 = zext({W});" if n >= 4 else f"local y:{n} = {W}:{n}; local x:16 = zext(y);") + " tV1 = (tV1 & m) | (x << s);", f" & t_m12={k}")
        for i in range(16 // n):                                  # one element: its place in the register is a constant
            sh = 8 * (16 - n * (i + 1)); mask = f"local m:16 = {hex((1 << 8 * n) - 1)}; m = ~(m << {sh}); "
            v(f"VLE{nm}", l, f"tV1,aRXE,{i}", mask + f"local x:16 = zext(*:{n} aRXE); tV1 = (tV1 & m) | (x << {sh});", f" & t_m12={i}"); v(f"VSTE{nm}", s, f"tV1,aRXE,{i}", f"local x:16 = tV1 >> {sh}; *:{n} aRXE = x:{n};", f" & t_m12={i}")
            k = {1: 0, 2: 1, 4: 2, 8: 3}[n]; W = "t_v2g" if n == 8 else "t_v2w"; R = "tG1" if True else ""
            v(f"VLVG{nm}", "22", f"tV1,{W},{i}", mask + (f"local x:16 = zext({W});" if n >= 4 else f"local y:{n} = {W}:{n}; local x:16 = zext(y);") + f" tV1 = (tV1 & m) | (x << {sh});", f" & t_m12={k} & t_b1n=0 & t_d1={i}"); v(f"VLGV{nm}", "21", f"tG1,tV2,{i}", f"local x:16 = tV2 >> {sh}; tG1 = " + ("x:8;" if n == 8 else f"zext(x:{n});"), f" & t_m12={k} & t_b1n=0 & t_d1={i}")
    return [x for x in L if x]
def rest(have, functions):
    """Everything else, from the table of binutils."""
    L = ["", "# ---------------------------------------------------------------- the rest by name"]; a = L.append; fields = {}; ops = set(); fns = []
    def fld(ln, s, n, kind):                                        # digits s..s+n-1 of the instruction as a field
        nm = f"{ {2: 'H', 4: 'W', 6: 'T'}[ln]}{kind}{s}" + (f"_{n}" if n > 1 else ""); hi = 8 * ln - 4 * s - 1; fields.setdefault(ln, {})[nm] = (hi - 4 * n + 1, hi, kind); return nm
    for key, ln, mn, args, h in [l.rstrip("\n").split("\t") for l in open(HERE + "/opcodes.tsv")]:
        if key in have: continue
        ln = int(ln); mn = mn.upper(); two = len(key); vec = key[:2] in ("E6", "E7")
        pat = {(2, 2): f"h_op=0x{key}", (2, 4): f"h_all=0x{key}", (4, 2): f"w_op=0x{key}", (4, 4): f"w_op16=0x{key}", (6, 2): f"t_op=0x{key}"}.get((ln, two)) or (f"t_op=0x{key[:2]} & t_op4=0x{key[2]}" if two == 3 else f"t_op16=0x{key}" if key[:2] == "E5" else f"t_op=0x{key[:2]} & t_op2=0x{key[2:]}")
        digits = h; skip = 4 if key[:2] in ("B2", "B3", "B9", "E5", "01") else 2; free = [i for i in range(skip, len(h)) if not (two == 3 and i == 3) and not (ln == 6 and two == 4 and key[:2] != "E5" and i >= 10) and not (vec and i == 9)]
        def digit(v):
            for i in free:
                if int(digits[i], 16) == v and v: return i
        def imm(v):
            for n in (1, 2, 3, 4, 8):
                t = f"{v & (16 ** n - 1):0{n}x}"
                if v >= 16 ** n: continue
                for i in free:
                    if digits[i:i + n] == t and all(j in free for j in range(i, i + n)): return i, n
        shown, syms, vals, kinds, first = [], [], [], "", None; ok = True
        for o in [x for x in re.split(r",(?![^(]*\))", args) if x]:
            m = re.match(r"%([rfavc])(\d+)$", o); s = re.match(r"(-?\d+)?\(?(?:(?:%([rv])(\d+)|(\d+))?,)?(?:%r(\d+))?\)?$", o)
            if m:
                k, i = m.group(1), digit(int(m.group(2)))
                if i is None: ok = False; break
                if k == "v": sy = {2: "tV1", 3: "tV2", 4: "tV3", 8: "tV4"}.get(i); ok = ok and sy is not None and ln == 6
                else: sy = fld(ln, i, 1, {"r": "G", "f": "F", "a": "A", "c": "N"}[k])
                if not ok: break
                shown.append(sy); syms.append(sy); first = first or (k, sy)
                if k != "a": vals.append(sy); kinds += {"r": "n", "f": "d", "v": "v", "c": "n"}[k]
            elif "(" in o and s:
                d = int(s.group(1)); x = s.group(3); l = s.group(4); long = d > 4095 or d < 0
                if ln == 4: ea = "aRX" if x else "aRS"
                elif long: ea = "aRXY" if x else "aRSY"
                elif s.group(2) == "v": ok = False; break
                elif d == int(digits[5:8], 16): ea = "aRXE" if x and digit(int(x)) == 3 else "aS1"
                else: ea = "aS2"
                shown.append(ea); syms.append(ea); vals.append(ea); kinds += "p"
                if l or (x and ea in ("aS1",)):                    # D(L,B) or D(R,B)
                    i = digit(int(x)) if x else imm(int(l) - 1) or imm(int(l)); sy = fld(ln, i, 1, "G") if x else fld(ln, i[0], i[1], "N"); shown.append(sy); syms.append(sy); vals.append(sy); kinds += "n"
                first = first or ("m", ea)
            elif re.match(r"-?\d+$", o):
                i = imm(int(o))
                if i is None: ok = False; break
                sy = fld(ln, i[0], i[1], "N"); shown.append(sy); syms.append(sy); vals.append(sy); kinds += "n"; first = first or ("i", sy)
            else: ok = False; break
        if not ok: shown, syms, vals, kinds, first = [], [], [], "", None
        res = first and first[0] in "rfv" and not STORES.match(mn); call = "p" in kinds or mn in SETS_CC or not res or not ok
        cond = f"{pat}" + "".join(f" & {s}" for s in dict.fromkeys(syms)); disp = ",".join(shown)
        if call:
            # registers of the call by kind: numbers and addresses q1.., doubles d1.., vectors u1..
            n = {"q": 0, "d": 0, "u": 0}; body = ""; par = ""
            for v, k in zip(vals, kinds):
                g = {"n": "q", "p": "q", "d": "d", "v": "u"}[k]
                if n[g] == {"q": 6, "d": 3, "u": 4}[g]: continue
                n[g] += 1; par += k; body += f"{g}{n[g]} = {v}; "
            ret = {"r": "rp", "a": "rp", "f": "rd", "v": "rv"}[first[0]] if res else "-"; addr = 0xF0002000 + 16 * len(fns); fns.append((addr, mn, ret, par or "-"))
            body += f"call 0x{addr:X}; "
            if mn in PAIR: p1, p2 = fld(4, 6, 1, "G"), fld(4, 7, 1, "G"); body += f"{p1} = x1; {p2} = x2; e_r1oa = x3; e_r2oa = x4; "; cond += " & e_r1oa & e_r2oa"
            elif res: body += f"{first[1]} = {ret}; "
            if mn in SETS_CC:
                body += "cc_set(xc); "
                if ret == "-": fns[-1] = fns[-1][:2] + ("xc",) + fns[-1][3:]
        else:
            ops.add(mn); body = "".join(f"local n{i}:4 = {v}; " for i, v in enumerate(vals) if "N" in v and v[1] == "N"); body += f"{first[1]} = {mn}({', '.join(f'n{i}' if 'N' in v and v[1] == 'N' else v for i, v in enumerate(vals))}); "
        a(f":{mn} {disp} is {cond} {{ {body}}}")
    T = []
    for ln, fs in fields.items():
        t = {2: "H", 4: "W", 6: "T"}[ln]; FIELDS[t] = " ".join(f"{n}=({lo},{hi})" for n, (lo, hi, k) in sorted(fs.items()))
        for k, regs in (("G", "$(SHOWN)"), ("F", " ".join(f"f{i}" for i in range(16))), ("A", " ".join(f"a{i}" for i in range(16)))):
            ns = [n for n, (_, _, q) in sorted(fs.items()) if q == k]
            if ns: T.append(f"attach variables [ {' '.join(ns)} ] [ {regs} ];")
    functions += [f"0x{a_:X} {n} {r} {p}" for a_, n, r, p in fns]
    return T + [f"define pcodeop {o};" for o in sorted(ops)] + L
def site():
    """The constructors of data/site/instructions.sinc: they take the place of all others with the same operation code."""
    f = os.path.join(HERE, "..", "data", "site", "instructions.sinc")
    L = [x.rstrip() for x in open(f)] if os.path.exists(f) else []; return [x for x in L if x.startswith(":")]
def without(lines, gone): return [x for x in lines if not (x.startswith(":") and codes(x) and codes(x) <= gone)]
if __name__ == "__main__":
    d = sys.argv[1]; own = site(); gone = codes("\n".join(own)); mine = without(fp() + vector(), gone) + own
    if gone:
        for n in ("s390x_core.sinc", "s390x_gen.sinc"): t = open(d + "/" + n).read().split("\n"); open(d + "/" + n, "w").write("\n".join(without(t, gone)))
    text = "\n".join(mine); have = codes(open(d + "/s390x_core.sinc").read() + open(d + "/s390x_gen.sinc").read() + text); functions = []
    from gen_core import standing, halves
    lines = ["# GENERATED by tools/gen_rest.py - do not edit."] + [standing(x) for x in without(mine + rest(have - gone, functions), gone)] + [halves(standing(x)) for x in own]
    for t, s in FIELDS.items(): open(d + f"/s390x_fields_{t}.sinc", "w").write("# GENERATED by tools/gen_rest.py - do not edit.\n    " + s + "\n")
    open(d + "/s390x_rest.sinc", "w").write("\n".join(lines) + "\n"); open(d + "/s390x.functions", "a").write("\n".join(functions) + "\n"); print(len(functions), "machine functions for the rest")
