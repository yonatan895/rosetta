package check;

import java.util.*;

/** Looks for inputs that lead the machine code of a function through all of its branches, and mends inputs that send it to storage that is not there. */
final class Fuzz {
    record Case(Input in, Log log, long[] r, long[] f) {}
    final World w; final Native n; final List<Case> cases = new ArrayList<>(); final Set<Long> sides = new HashSet<>(); private final Map<Long, Integer> tries = new HashMap<>(); private final Set<Input> had = new HashSet<>(); private final ArrayDeque<Input> flips = new ArrayDeque<>(); /** the same way through with other values, and values just on the border */ private final ArrayDeque<Input> more = new ArrayDeque<>(); private final Map<Long, Integer> borders = new HashMap<>(); private Input now; private Set<Long> local = new HashSet<>();
    private int drawn; Map<Long, String> stuck; int runs, wild, long_, cut; final Map<String, Integer> why = new HashMap<>(); boolean fresh; final Set<Long> targets = new HashSet<>();
    Fuzz(World w, Native n) { this.w = w; this.n = n; n.fuzz = this; }

    void go(int seeds, int most, long until) {
        int seed = drawn, idle = 0, plain = 0;
        while (runs < most && System.nanoTime() < until) {
            Input x = flips.poll(); if (x == null && plain >= 12) x = more.poll(); if (x == null) { if (seed >= seeds || idle > 40 && seed > seeds / 2) break; x = new Input((drawn = ++seed) * 7919L + 13); }
            if (!had.add(x)) continue; Case c = settle(x, until); if (c == null) { idle++; continue; }
            if (fresh) idle = 0; else idle++; if (fresh || x.kept || plain < 24) { if (!fresh && !x.kept) plain++; cases.add(c); }
            if (fresh && !x.kept && more.size() < 400) for (int i = 1; i < 4; i++) { Input y = c.in.copy(); y.seed = Input.mix(y.seed, i); y.kept = true; more.add(y); }
        }
    }
    /** branches that went one way only */
    String half() { StringBuilder b = new StringBuilder("runs " + runs + " wild " + wild + " long " + long_ + " cut " + cut + " " + why + "\n"); if (stuck != null) for (Map.Entry<Long, String> e : stuck.entrySet()) { boolean x = sides.contains(e.getKey() << 1), y = sides.contains(e.getKey() << 1 | 1); if (x != y) b.append(Long.toHexString(e.getKey())).append(y ? " always " : " never ").append(e.getValue()).append(" tries ").append(tries.getOrDefault(e.getKey() << 1 | (x ? 1 : 0), 0)).append("\n"); } return b.toString(); }
    /** runs an input, and mends it until the machine code comes to an end */
    private Case settle(Input x, long until) {
        fresh = false;
        for (int k = 0; k < 80; k++) {
            now = x; local.clear(); Log l = n.run(x); runs++; boolean some = false;
            if (l.end != Log.FAULT) { if (l.end == Log.CUT) { cut++; why.merge(l.cut == null ? "?" : l.cut, 1, Integer::sum); } for (long s : local) if (sides.add(s)) some = true; fresh = some; return new Case(x, l, n.entryR, n.entryF); }
            if (System.nanoTime() > until) return null; if (l.fault.kind == Fault.LIMIT) { long_++; why.merge("runs too long", 1, Integer::sum); return null; }
            Input y = mend(x, l.fault); if (y == null) { wild++; why.merge(l.fault.code == 4 || l.fault.code == 5 ? "an address out of reach" : "program check " + l.fault.code, 1, Integer::sum); return null; } x = y;
        }
        wild++; why.merge("too many wild addresses", 1, Integer::sum); return null;
    }

    // ---- inputs from inputs
    private Input with(Input x, List<Nodes.Change> l) {
        Input y = x.copy(); Map<Input.Key, byte[]> done = new HashMap<>();
        for (Nodes.Change c : l) { Input.Key k = new Input.Key(c.kind(), c.epoch(), c.at(), c.value().length); byte[] v = c.value().clone(), o = done.get(k); if (o != null && c.old() != null) for (int i = 0; i < v.length; i++) if (v[i] == c.old()[i]) v[i] = o[i]; done.put(k, v); y.put(k, v); }
        return y;
    }
    private Input mend(Input x, Fault e) {
        Cpu c = n.c; Nodes t = n.t; List<Nodes.Change> l = new ArrayList<>();
        if (e.kind != Fault.CHECK) return null;
        if (e.code == 7) return digits(x);
        if (e.code != 4 && e.code != 5 && e.code != 6 && e.code != 10 && e.code != 11) return null;
        int q = c.origin(e.code == 6 ? Long.MAX_VALUE : e.at); if (q == 0) return null; List<Integer> s = new ArrayList<>(); t.terms(q, s, 0);
        s.removeIf(k -> k == 0 || t.op[k] == Nodes.ZEXT && t.w[t.l[k]] < 4); if (s.isEmpty()) { t.terms(q, s, 0); s.removeIf(k -> k == 0); }
        boolean based = false; for (int k : s) if (w.pointer(c.wrap(t.v[k]))) based = true;
        List<Integer> order = new ArrayList<>(s); order.sort(Comparator.comparingInt(this::rank));
        if (based) { for (int i = order.size() - 1; i >= 0; i--) { int k = order.get(i); if (w.pointer(c.wrap(t.v[k]))) continue; if (t.solve(k, x.draw(n.answers * 31L + k, 43) & (e.code == 6 ? 24 : 15), l) || t.solve(k, 0, l)) return with(x, l); } }
        for (int k : order) { if (t.w[k] < 4) continue; int a = Math.max(1, x.areas); if (a >= w.maxAreas - 1) return null; long p = w.pointer(a, x.draw(a, 41)); if (e.code == 6) p &= -16; Input y = x.copy(); y.areas = a + 1; if (t.solve(k, p, l)) { Input z = with(y, l); z.areas = a + 1; return z; } }
        return null;
    }
    /** how little a term of an address looks like the pointer in it */
    private int rank(int k) { Nodes t = n.t; int r = 0, a = k; for (int i = 0; i < 6 && a != 0; i++) { byte o = t.op[a]; if (o == Nodes.SHL || o == Nodes.MUL || o == Nodes.SEXT || o == Nodes.ROT) r += 10; if (o == Nodes.CELL) { if (t.w[a] < n.p.pointer) r += 5; if (t.l[a] == Nodes.REGISTER) { Program.Var v = w.parameter((int) t.c[a], 0); if (v != null) r += World.pointerType(v.type()) ? -6 : 1; } break; } a = t.l[a]; } return r; }
    /** makes the operands of a decimal instruction valid numbers */
    private Input digits(Input x) {
        Cpu c = n.c;
        try {
            long raw = c.fetch(c.ia); int op = (int) (raw >>> 40); List<Nodes.Change> l = new ArrayList<>(); boolean any = false; int k = (int) (raw >>> 36 & 15) + 1, j = (int) (raw >>> 32 & 15) + 1;
            if (op >= 0xF8 && op <= 0xFD) { if (op != 0xF8) any = decimal(x, c.at(0), k, l, op == 0xFC ? j : 0); any |= decimal(x, c.at(1), j, l, 0); }
            else if (op == 0xF0) any = decimal(x, c.at(0), k, l, 0); else if (op == 0x4F || op == 0xE3) any = decimal(x, c.at(0), op == 0x4F || (raw & 255) == 6 ? 8 : 16, l, op == 0x4F || (raw & 255) == 6 ? 3 : 6);
            else if (op == 0xDE || op == 0xDF) any = decimal(x, c.at(1), Math.max(1, ((int) (raw >>> 32 & 255) + 1) / 2), l, 0);
            return any ? with(x, l) : null;
        } catch (Fault e) { return null; }
    }
    private boolean decimal(Input x, long a, int k, List<Nodes.Change> l, int zeros) {
        byte[] b = n.c.m.bytes(a, k); if (Dec.valid(b) && zeros == 0) return false; long h = x.draw(a, 47); int s = (int) (h & 15); long v = s < 9 ? (h >>> 8) % 50 : s < 11 ? 0 : s < 13 ? -((h >>> 8) % 50) : (h >>> 8) % 100000; if (2 * (k - zeros) - 1 < 6) v = v % 10; byte[] z = Dec.make(v, k, false); return z != null && set(a, z, l);
    }
    /** changes the input so that these bytes stand at an address */
    private boolean set(long a, byte[] want, List<Nodes.Change> l) {
        Mem m = n.c.m; Nodes t = n.t; boolean any = false; for (int i = 0; i < want.length; i++) { if (m.b(a + i) == (want[i] & 255)) continue; int k = m.node(a + i, 1); if (k == 0 || !t.solve(k, want[i] & 255, l)) return false; any = true; } return any;
    }

    private void turn(List<Nodes.Change> l, long side) { tries.merge(side, 1, Integer::sum); if (flips.size() < 4000) flips.add(with(now, l)); }
    void branch(Native z, long pc, boolean taken, int kind, long a, int na, long b, int nb, int width, int relation, int mask) {
        if (relation != 0 && (kind == Cpu.SIGNED || kind == Cpu.UNSIGNED || kind == Cpu.ZERO || kind == Cpu.FLOAT) && (na != 0 || nb != 0) && more.size() < 400 && borders.merge(pc, 1, Integer::sum) <= 3) for (int off = 0; off < (kind == Cpu.FLOAT ? 1 : 3); off++) { int d = off == 2 ? -1 : off; List<Nodes.Change> l = new ArrayList<>(); if (kind == Cpu.ZERO ? z.t.solve(na, d, l) : na != 0 && z.t.solve(na, kind == Cpu.FLOAT ? number(Double.longBitsToDouble(b), width, z.t.w[na]) : b + d, l) || nb != 0 && z.t.solve(nb, kind == Cpu.FLOAT ? number(Double.longBitsToDouble(a), width, z.t.w[nb]) : a + d, l)) { if (!l.isEmpty()) { Input y = with(now, l); y.kept = true; more.add(y); } } }
        long side = pc << 1 | (taken ? 1 : 0), other = side ^ 1; local.add(side); if (stuck != null) stuck.put(pc, kind + (na == 0 && nb == 0 ? " fixed" : " open") + " " + Long.toHexString(a) + " " + Long.toHexString(b) + " w" + width); if (sides.contains(other) || local.contains(other) || na == 0 && nb == 0 && kind != Cpu.STORAGE || tries.getOrDefault(other, 0) >= 24) return; Nodes t = z.t; Mem m = z.c.m; int before = tries.getOrDefault(other, 0);
        for (int r = 0; r < 4; r++) {
            if (r == relation || (mask >> 3 - r & 1) != 0 == taken) continue; List<Nodes.Change> l = new ArrayList<>(); long d = (before & 3) < 2 ? 1 : 1 + (now.draw(pc, before + 50) & 63); boolean ok = false;
            switch (kind) {
                case Cpu.SIGNED, Cpu.UNSIGNED, Cpu.BORROW -> {
                    if (r == 3 && kind != Cpu.BORROW || r == 0 && kind == Cpu.BORROW) continue; long e = kind == Cpu.BORROW ? r == 2 ? 0 : r == 1 ? -d : d : r == 0 ? 0 : r == 1 ? -d : d; ok = (before & 1) == 0 ? t.solve(na, b + e, l) || t.solve(nb, a - e, l) : t.solve(nb, a - e, l) || t.solve(na, b + e, l);
                    if (!ok && e != 0) for (int i = 0; i < 9 && !ok; i++) { long u = Long.signum(e) * (1L << i); ok = t.solve(na, b + u, l) || t.solve(nb, a - u, l); }
                }
                case Cpu.ZERO -> { if (r > 1) continue; ok = t.solve(na, r == 0 ? 0 : d, l); for (int i = 0; i < 16 && !ok && r == 1; i++) ok = t.solve(na, 1L << i, l); }
                case Cpu.EQUAL -> ok = r == 0 ? t.solve(na, b, l) || t.solve(nb, a, l) : r == 1 && (t.solve(na, b + d, l) || t.solve(nb, a + d, l));
                case Cpu.BITS -> { if (na == 0) continue; long v = t.v[na], x = r == 0 ? 0 : r == 3 ? b : r == 1 ? Long.lowestOneBit(b) : Long.highestOneBit(b); if ((r == 1 || r == 2) && Long.bitCount(b) < 2) continue; ok = t.solve(na, v & ~b | x, l); }
                case Cpu.CARRY -> { long mk = Nodes.mask(width); ok = r == 0 ? t.solve(na, 0, l) & t.solve(nb, 0, l) : r == 1 ? t.solve(na, 1, l) || t.solve(nb, 1, l) : r == 2 ? t.solve(na, -b & mk, l) || t.solve(nb, -a & mk, l) : t.solve(na, -b + d & mk, l) || t.solve(nb, -a + d & mk, l); }
                case Cpu.FLOAT -> { if (r == 3) continue; double x = Double.longBitsToDouble(a), y = Double.longBitsToDouble(b), e = r == 0 ? 0 : r == 1 ? -d : d; ok = na != 0 && t.solve(na, number(y + e, width, t.w[na]), l) || nb != 0 && t.solve(nb, number(x - e, width, t.w[nb]), l); }
                case Cpu.STORAGE -> {
                    int k = (int) Math.min(width, 64); if (r == 0) { byte[] x = m.bytes(a, k), y = m.bytes(b, k); ok = set(a, y, l); if (!ok) { l.clear(); ok = set(b, x, l); } }
                    else for (int i = 0; i < k && !ok; i++) { int x = m.b(a + i), y = m.b(b + i); if (x != y && i > 0) break; ok = t.solve(m.node(a + i, 1), r == 1 ? Math.max(0, y - 1) : Math.min(255, y + 1), l); if (!ok) ok = t.solve(m.node(b + i, 1), r == 1 ? Math.min(255, x + 1) : Math.max(0, x - 1), l); }
                }
                default -> { }
            }
            if (ok && !l.isEmpty()) turn(l, other);
        }
        if (tries.getOrDefault(other, 0) == before) tries.merge(other, 1, Integer::sum);
    }
    private static long number(double v, int width, int nodes) { if (width < 0) { long x = Fp.Hex.from(Math.round(v)); return nodes == 4 ? x >>> 32 : x; } return nodes == 4 ? Float.floatToRawIntBits((float) v) & 0xffffffffL : Double.doubleToRawLongBits(v); }
    /** the other targets of a jump through a table */
    void jump(Native z, long pc, long target, int node) {
        targets.add(pc << 20 ^ target); Nodes t = z.t; int k = node; for (int i = 0; i < 12 && k != 0 && t.op[k] != Nodes.TABLE; i++) k = t.l[k] != 0 ? t.l[k] : t.r[k]; if (k == 0 || t.op[k] != Nodes.TABLE) return; long at = t.c[k]; int s = t.w[k]; long v = sx(t.v[k], s);
        for (int d = -1; d <= 1; d += 2) for (int i = 1; i < 300; i++) { long q = at + (long) d * i * s; byte[] b = z.p.read(q, s); if (b == null) break; long to = z.c.wrap(target + sx(Input.value(b), s) - v); if ((to & 1) != 0 || !z.f.in(to)) break; if (targets.contains(pc << 20 ^ to)) continue; List<Nodes.Change> l = new ArrayList<>(); if (t.solve(t.l[k], q, l) && !l.isEmpty()) { targets.add(pc << 20 ^ to); turn(l, pc << 1); } }
    }
    private static long sx(long v, int n) { int s = 64 - 8 * n; return v << s >> s; }
}
