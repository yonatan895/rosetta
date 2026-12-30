"""Operation codes that a language definition does not decode. missing.py SINC... ; reads the codes from the constructors' patterns."""
import re, sys
def codes(text):
    have = set()
    for l in text.splitlines():
        if not l.startswith(":") or " is " not in l: continue
        pat = re.split(r"[\[{]", l.split(" is ", 1)[1])[0]; f = dict((m.group(1), int(m.group(2), 0)) for m in re.finditer(r"\b(h_op|h_all|w_op|w_op16|w_op4|t_op|t_op2|t_op4|t_op16)=(0x[0-9a-fA-F]+|\d+)", pat))
        if "h_all" in f: have.add(f"{f['h_all']:04X}")
        elif "w_op16" in f: have.add(f"{f['w_op16']:04X}")
        elif "t_op16" in f: have.add(f"{f['t_op16']:04X}")
        elif "h_op" in f: have.add(f"{f['h_op']:02X}")
        elif "w_op" in f: have.add(f"{f['w_op']:02X}" + (f"{f['w_op4']:X}" if "w_op4" in f else ""))
        elif "t_op" in f: have.add(f"{f['t_op']:02X}" + (f"{f['t_op4']:X}" if "t_op4" in f else f"{f['t_op2']:02X}" if "t_op2" in f else ""))
        for m in re.finditer(r"t_op=(0x[0-9A-F]{2}) \|", pat): have.add(m.group(1)[2:])
    return have
if __name__ == "__main__":
    have = set()
    for p in sys.argv[1:]: have |= codes(open(p).read())
    tab = [l.rstrip("\n").split("\t") for l in open(__file__.rsplit("/", 1)[0] + "/opcodes.tsv")]
    miss = [t for t in tab if t[0] not in have]; print(len(tab), "codes,", len(tab) - len(miss), "decoded,", len(miss), "missing"); fam = {}
    for t in miss: fam.setdefault(t[0][:2], []).append(t[2].upper())
    for k, v in sorted(fam.items()): print(k, len(v), " ".join(v))
