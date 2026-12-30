"""mkgoff.py ELF_OBJECT OUT LISTING : makes a z/OS object file (GOFF) of an s390x ELF object whose functions follow XPLINK, with descriptors for the functions of
other modules in its static area, and a listing. For samples of our own only; at the site the compiler writes both."""
import re, struct, subprocess, sys
elf, out, lst, *extern = sys.argv[1:]; X = "s390x-linux-gnu-"
subprocess.run([X + "ld", "-Ttext=0", "-e", "0", "-o", elf + ".x", elf], check=True); subprocess.run([X + "objcopy", "-O", "binary", "-j", ".text", elf + ".x", elf + ".b"], check=True)
code = open(elf + ".b", "rb").read(); sym = [l.split() for l in subprocess.run([X + "nm", "-n", elf + ".x"], capture_output=True, text=True, check=True).stdout.splitlines()]
E = lambda s: s.encode("cp037"); I = lambda v: struct.pack(">I", v); rec = []
def put(kind, body):
    """a record and its continuations, 80 bytes each"""
    first = True; body = bytes(body)
    while first or body: part, body = body[:77], body[77:]; rec.append(bytes([3, kind << 4 | (0 if first else 2) | (1 if body else 0), 0]) + part.ljust(77, b"\0")); first = False
def esd(t, i, parent, name, offset=0, length=0, area=0, mode=0, kind=0, scope=0, load=0, align=0):
    b = bytearray(69); b[0] = t; b[1:5] = I(i); b[5:9] = I(parent); b[13:17] = I(offset); b[21:25] = I(length); b[41:45] = I(area); b[57] = mode; b[60] = kind; b[62] = load | scope; b[63] = align
    put(0, bytes(b[:67]) + struct.pack(">H", len(name)) + E(name))
put(15, bytes(45) + I(1)); esd(0, 1, 0, "RATES#C"); esd(1, 2, 1, "C_CODE64", length=len(code), mode=4, kind=2, align=4); esd(1, 3, 1, "C_WSA64", mode=4, kind=1, load=0x40, align=4)
esd(3, 4, 3, "RATES#S", length=16 * len(extern), mode=4, kind=1, scope=1, align=4); n = 5
for v, t, s in sym:
    if t == "T" and s[0] != "_" and s not in ("unit",): esd(2, n, 2, s, offset=int(v, 16), area=4, mode=4, kind=2, scope=4); n += 1
ids = {}
for s in extern: ids[s] = n; esd(4, n, 1, s, mode=4, kind=2, scope=4); n += 1
for o in range(0, len(code), 56): d = code[o:o + 56]; put(1, bytes([0]) + I(2) + I(0) + I(o) + I(0) + struct.pack(">HH", 0, len(d)) + d)
rld = b""
for k, s in enumerate(extern):
    for kind, at in ((7, 16 * k), (0, 16 * k + 8)): rld += bytes([0, kind << 4, 1, 0, 8, 0, 0, 0]) + I(ids[s]) + I(4) + I(at)
put(2, bytes([0]) + struct.pack(">H", len(rld)) + rld if False else struct.pack(">BH", 0, len(rld)) + rld); put(4, bytes(77)); open(out, "wb").write(b"".join(rec))
d = subprocess.run([X + "objdump", "-d", "-z", "-M", "zarch", elf + ".x"], capture_output=True, text=True, check=True).stdout.split("\n"); T = {int(v, 16): s for v, t, s in sym if t == "T"}; L = []; name = None
for l in d:
    m = re.match(r"\s*([0-9a-f]+):\t((?:[0-9a-f]{2} )+)\s*(.*)", l)
    if not m: continue
    a = int(m.group(1), 16)
    if a in T and T[a] != "unit": name = T[a]; L.append(f"\n{name}")
    if name: L.append(f"  {a:06X}  {m.group(2).replace(' ', '').upper():<14}{m.group(3)}")
    if re.match(r"b\t2\(%r7\)", m.group(3)): name = None
open(lst, "w").write("Offsets of static area (register 5): " + ", ".join(f"{16 * k}: descriptor of {s}" for k, s in enumerate(extern)) + "\n" + "\n".join(L) + "\n")
