package check;

import java.util.*;

/** Carries out the text of a function on the same input as the machine code before; every call is held against what the machine code did. */
final class Run {
    /** the lines where a comparison met two equal values */ boolean[] met;
    final World w; final Program p; final Types types; Mem m; Log log; long[] s; boolean[] set; long base, top; byte[] wide; StringBuilder tr; Native n; /** the signatures of the functions called are left out of the comparison */ boolean blind, bare; int line, steps, limit, k, inner, small, idle; boolean bits; boolean[] lines; final Map<X.V, Integer> unset = new LinkedHashMap<>(); private final boolean narrow; Text.Fun f; long result; byte[] resultw; private final Types.T one;
    /** the run ends inside of a call that does not return */
    static final class End extends RuntimeException { End() { super("end", null, false, false); } }

    Run(World w, Types types) { this.w = w; p = w.p; this.types = types; narrow = p.pointer == 4; one = types.named("byte"); }
    Types.T byteType() { return one; }

    private long wrap(long a) { return wrap(a, false); }
    private long wrap(long a, boolean put) { if (narrow) a &= 0x7fffffffL; if (put && a >= 0 && a < 0x2000 && log != null && w.kind(a) == World.SYSTEM && !log.m.pages.containsKey(a & -Mem.SIZE)) throw Fault.check(4, a); return a; }
    /** a number from storage; what is read where no storage is counts only if it is used, as the machine code may have left the reading out */
    long get(long a, Types.T t) { if (t.size > 8) throw new Lex.Bad("a value of " + t.size + " bytes", line); try { a = wrap(a); return Types.norm(t, m.load(a, t.size)); } catch (Fault e) { if (e.kind != Fault.CHECK || e.code != 4 && e.code != 5) throw e; if (++idle > 5000) throw e; return Types.norm(t, Input.mix(a, 77)); } }
    void put(long a, Types.T t, long v) { a = wrap(a, true); m.store(a, t.size, v, 0); }
    byte[] bytes(long a, int n) { try { return m.bytes(wrap(a), n); } catch (Fault e) { if (e.kind != Fault.CHECK || e.code != 4 && e.code != 5) throw e; if (++idle > 5000) throw e; return new byte[n]; } }
    void put(long a, byte[] b) { a = wrap(a, true); m.check(a, b.length); m.put(a, b); }
    void unset(X.V v, int line) { if (v.extra) throw new X.Hole("a register that something leaves behind", line); unset.putIfAbsent(v, line); }

    /** the value that lies at the places of a variable: in registers and in storage as they are now */
    private long placed(List<Program.Place> l, long[] r, long[] f, long sp) {
        if (r == null) return 0; long v = 0; for (Program.Place q : l) { long x; int n = Math.min(8, q.size()); if (q.register() >= 0) x = r[q.register()] >>> 8 * Math.max(0, 8 - (int) q.at() - q.size()); else if (q.fregister() >= 0 && q.fregister() < 16) x = f[q.fregister()] >>> 8 * Math.max(0, 8 - (int) q.at() - q.size()); else if (q.space().equals("stack")) x = m.load(sp + q.at(), n); else if (q.space().equals("ram")) x = m.load(q.at(), n); else if (q.space().equals("const")) x = q.at(); else x = 0; v = (n >= 8 ? 0 : v << 8 * n) | x & Nodes.mask(n); } return v;
    }
    /** the function from its entry; r and f are the registers there */
    void function(Text.Fun f, Input in, Log log, long[] r, long[] fr, int limit) {
        this.f = f; this.log = log; this.in = in; this.limit = limit; steps = k = inner = small = idle = 0; unset.clear(); bare = false; m = new Mem(w, in, null); for (Map.Entry<Long, byte[]> e : f.own.entrySet()) m.put(e.getKey(), e.getValue()); s = new long[f.slots]; set = new boolean[f.slots]; base = w.heap + 0x1000; top = base + f.memory; wide = null; met = new boolean[f.lines + 1]; lines = new boolean[f.lines + 1]; result = 0; resultw = null;
        for (X.V v : f.vars) {
            boolean par = f.params.contains(v), in0 = par || v.known || v.name.startsWith("in_") || v.name.startsWith("unaff_"); List<Program.Place> l = v.info == null ? List.of() : v.info.places();
            if (v.slot >= 0) { if (in0 && !l.isEmpty()) { s[v.slot] = Types.norm(v.t, placed(l, r, fr, w.sp)); set[v.slot] = true; } else if (!l.isEmpty() && l.get(0).space().equals("stack")) s[v.slot] = Types.norm(v.t, placed(l, r, fr, w.sp)); else s[v.slot] = Types.norm(v.t, in.draw(v.slot, 991) | 0x4040404040404040L); }
            else if (in0 && !v.stack && !v.global && !l.isEmpty() && v.t.size <= 8) m.store(base + v.at, v.t.size, placed(l, r, fr, w.sp), 0);
        }
        // the arguments behind ...: a function that takes any number of them finds those of the registers in the places that the linkage keeps for them
        if (f.more) { if (w.spRegister == 15) for (int i = 2; i < 7; i++) m.store(w.sp + 8 * i, 8, r[i], 0); else if (w.spRegister == 4) for (int i = 1; i < 4; i++) m.store(w.firstParameter + (long) (i - 1) * w.slot, w.slot, r[i], 0); }
        loop(f, true);
    }
    private int shown;
    private void loop(Text.Fun f, boolean outer) {
        Text.Ins[] c = f.code; int pc = 0;
        while (true) {
            Text.Ins i = c[pc++]; if (outer ? ++steps > limit : ++small > 3000000 + Math.min(60000000L, log.steps * 1000L)) throw new Fault(Fault.LIMIT, 0, 0, "the text runs too long"); if (outer) { line = i.line; lines[i.line] = true; }
            long[] old = tr != null && outer ? s.clone() : null; if (old != null && i.line != shown) tr.append("\n").append(shown = i.line); if (old != null && i.kind == Text.EVAL) { try { if (i.x.t.size > 8 && !(i.x instanceof X.Set)) i.x.w(this); else i.x.v(this); } finally { if (s.length == old.length) for (X.V v : f.vars) if (v.slot >= 0 && s[v.slot] != old[v.slot]) tr.append("  ").append(v.name).append('=').append(Long.toHexString(s[v.slot])); } continue; }
            switch (i.kind) {
                case Text.EVAL -> { if (i.x.t.size > 8 && !(i.x instanceof X.Set)) i.x.w(this); else i.x.v(this); } case Text.JUMP -> pc = i.to; case Text.UNLESS -> { if (i.x.v(this) == 0) pc = i.to; } case Text.WHEN -> { if (i.x.v(this) != 0) pc = i.to; }
                case Text.SWITCH -> { Integer to = i.table.get(i.x.v(this)); pc = to == null ? i.to : to; }
                default -> { if (i.x == null) { if (inner == 0) bare = true; if (f.result != null && f.result.kind != Types.VOID) result = 0x5A3C69F00F963CA5L; return; } if (i.x.t.size > 8 || i.x.t.kind == Types.STRUCT) { byte[] b = i.x.w(this); if (outer) resultw = b; else wide = b; } else result = i.x.v(this); return; }
            }
        }
    }
    long own(Text.Fun g, X[] a, boolean struct) {
        long[] s0 = s; boolean[] set0 = set; long base0 = base, top0 = top; int n = a.length; long[] v = new long[n]; byte[][] b = new byte[n][]; for (int i = 0; i < n; i++) if (a[i].t.kind == Types.STRUCT || a[i].t.size > 8) b[i] = a[i].w(this); else v[i] = a[i].v(this);
        s = new long[g.slots]; set = new boolean[g.slots]; Arrays.fill(set, true); base = top; top += g.memory; if (top > w.heap + 0x300000) throw new Fault(Fault.LIMIT, 0, 0, "too deep");
        for (int i = 0; i < n; i++) { X.V x = g.params.get(i); if (x.slot >= 0) s[x.slot] = v[i]; else if (b[i] != null) m.put(base + x.at, b[i]); else m.store(base + x.at, x.t.size, v[i], 0); }
        inner++; loop(g, false); inner--; s = s0; set = set0; base = base0; top = top0; return struct ? 0 : result;
    }

    /** the same text stands in two places */
    private boolean literal(long a, long b) { if (w.kind(a) != World.IMAGE || w.kind(b) != World.IMAGE || w.input(a, 1) || w.input(b, 1)) return false; for (int i = 0; i < 400; i++) { byte[] x = p.read(a + i, 1), y = p.read(b + i, 1); if (x == null || y == null || x[0] != y[0]) return false; if (x[0] == 0) return i > 3; } return false; }
    /** whether the storage differs at this event in nothing but the kept registers of the caller */
    private boolean same(int event) { if (log.saved.isEmpty()) return false; Log q = n.until(in, event); return m.differs(q.m, log.saved) == -1; }
    private Input in;
    // ---- calls
    /** where the machine code has the k-th of these arguments: register, or f register + 100, or word of the list + 200 */
    private int[] places(X.Call c, Program.Fn g, X[] a) {
        int[] r = new int[a.length]; int n = 0, whole = 0, real = 0, slot = 0, z = p.pointer; boolean list = "__le".equals(p.convention);
        for (int i = 0; i < a.length; i++) {
            Types.T t = a[i].t; boolean fl = t.kind == Types.FLOAT; int size = Math.max(z, t.size);
            if (g != null && i < g.params.size() && !g.params.get(i).places().isEmpty()) { Program.Place q = g.params.get(i).places().get(0); if (q.register() >= 0) { r[i] = q.register(); if (w.spRegister == 15) whole += (size + z - 1) / z; } else if (q.fregister() >= 0) { r[i] = 100 + q.fregister(); real++; } else if (q.space().equals("stack")) r[i] = 200 + (int) ((q.at() - (w.firstParameter - w.sp)) / z); else r[i] = -1; slot += (size + z - 1) / z; continue; }
            if (g != null && g.block.equals("MACHINE")) { r[i] = -1; continue; }
            if (w.spRegister == 15) { if (fl) r[i] = real < 4 ? 100 + 2 * real++ : 200 + n++; else if (whole < 5) { r[i] = 2 + whole; whole += (size + z - 1) / z; } else { r[i] = 200 + n; n += (size + z - 1) / z; } }
            else if (list) { r[i] = 200 + slot; slot += (size + z - 1) / z; }
            else { if (fl) { r[i] = real < 4 ? 100 + 2 * real++ : 200 + slot; } else r[i] = slot < 3 ? 1 + slot : 200 + slot; slot += (size + z - 1) / z; }
        }
        return r;
    }
    /** whether the arguments are where these places say; a function whose parameters nobody knows may take some of them in registers of floating point */
    private boolean fits(X.Call c, Log.Event e, int[] q, long[] v) { for (int i = 0; i < q.length; i++) if (q[i] >= 0 && c.a[i].t.size <= 8 && c.a[i].t.kind != Types.STRUCT && (there(e, q[i], c.a[i].t.size) & Nodes.mask(c.a[i].t.size)) != (v[i] & Nodes.mask(c.a[i].t.size))) return false; return true; }
    private long there(Log.Event e, int q, int size) { return q >= 200 ? w.slot == 4 && size == 8 ? e.word(q - 200) << 32 | e.word(q - 199) & 0xffffffffL : e.word(q - 200) : q >= 100 ? size == 4 ? e.f[q - 100] >>> 32 : e.f[q - 100] : w.slot == 4 && size == 8 ? e.r[q] << 32 | e.r[q + 1 & 15] & 0xffffffffL : e.r[q]; }

    long call(X.Call c, boolean want) {
        long to = c.to == null ? 0 : c.to.v(this); int n = c.a.length; long[] v = new long[n]; for (int i = 0; i < n; i++) v[i] = c.a[i].t.size > 8 || c.a[i].t.kind == Types.STRUCT ? Input.value(c.a[i].w(this)) : c.a[i].v(this); int at = c.line; line = at; if ("execute".equals(c.s) && n == 2 && v[0] == 0 && w.kind(narrow ? v[1] & 0x7fffffffL : v[1]) == World.SYSTEM) return 0;
        if (k >= log.events.size() && log.end == Log.CUT) throw new End(); if (k >= log.events.size()) throw new Differs(Differs.EXTRA_CALL, at, k, -1, "the text calls " + title(c) + ", the machine code calls nothing more"); Log.Event e = log.events.get(k++); if (tr != null) tr.append("\n-- event ").append(k); Program.Fn g = null;
        if (c.name == null && c.to == null) { if (e.kind != Log.SYSTEM || !c.s.equals(e.name)) throw new Differs(Differs.OTHER_CALL, at, k - 1, -1, "the text does " + c.s + ", the machine code " + what(e)); }
        else if (c.name != null) { long t = c.name.target(); g = p.at.get(t); if (t >= 0 && !same(t, e)) throw new Differs(Differs.OTHER_CALL, at, k - 1, -1, "the text calls " + title(c) + ", the machine code " + what(e)); }
        else { long t = narrow ? to & 0x7fffffffL : to; if ((narrow ? (t & 0x7ffffffeL) != (e.target & 0x7ffffffeL) : t != e.target) && !same(t, e)) throw new Differs(Differs.OTHER_CALL, at, k - 1, -1, "the text calls through a pointer to " + Long.toHexString(t) + ", the machine code " + what(e)).with(e.target, t); g = e.fn; }
        long d = m.digest(); if (d != e.digest && !same(k - 1)) throw new Differs(Differs.STORAGE, at, k - 1, -1, "storage is different at the call of " + title(c));
        int[] q = places(c, c.name == null ? null : g, c.a); if (g != null && "DEFAULT".equals(g.source) && w.spRegister != 13 && !fits(c, e, q, v)) { int[] o = q.clone(); int real = 0, slot = 0; for (int i = 0; i < n; i++) if (c.a[i].t.size == 8 && real < 4 && v[i] == e.f[2 * real]) o[i] = 100 + 2 * real++; else { o[i] = w.spRegister == 15 ? slot < 5 ? 2 + slot : 195 + slot : slot < 3 ? 1 + slot : 200 + slot; slot++; } if (fits(c, e, o, v)) q = o; }
        for (int i = 0; i < n; i++) {
            if (q[i] < 0) continue; Types.T t = c.a[i].t; if (t.size > 8 || t.kind == Types.STRUCT) continue; int z = t.size; long x = there(e, q[i], z), y = v[i]; boolean good;
            if (t.kind == Types.FLOAT) good = x == y || (z == 4 ? ((int) x == (int) y) : false) || Double.isNaN(X.num(y, t)) && Double.isNaN(X.num(z == 4 ? x & 0xffffffffL : x, t)); else { long mk = Nodes.mask(z); good = (x & mk) == (y & mk); if (!good && z == 4 && narrow) good = (x & 0x7fffffffL) == (y & 0x7fffffffL); }
            if (!good && z == 8 && t.whole() && (short) x == (short) y) { int pr = printed(c, i); good = pr == 2 || pr == 4 && (int) x == (int) y; } if (!good && t.kind == Types.POINTER && literal(narrow ? x & 0x7fffffffL : x, narrow ? y & 0x7fffffffL : y)) good = true; if (!good) throw new Differs(Differs.ARGUMENT, at, k - 1, i, "argument " + (i + 1) + " of " + title(c) + " is different").with(x & Nodes.mask(z), y & Nodes.mask(z));
            if (t.whole() && z == w.slot) pointee(e, narrow ? y & 0x7fffffffL : y, at, i, c);
        }
        if ((!blind || g != null && (g.c == null || "IMPORTED".equals(g.source))) && g != null && !g.varargs && c.name != null && n < g.params.size()) throw new Differs(Differs.MISSING, at, k - 1, n, title(c) + " gets " + n + " of " + g.params.size() + " arguments");
        if (e.kind == Log.CALL && (c.name != null || (e.fresh | e.words) != 0 && c.to != null)) missing(c, e, q, n, at);
        for (Log.Write x : e.writes) m.written(x.at(), x.bytes(), k); if (e.ends) throw new End();
        for (X.V x : f.vars) if (x.extra && (x.bound == c.index || x.bound == -1) && x.info != null && !x.info.places().isEmpty()) { long y = placed(x.info.places(), e.after, e.fafter, w.sp); if (x.slot >= 0) { s[x.slot] = Types.norm(x.t, y); set[x.slot] = true; } else if (x.t.size <= 8 && !x.stack && !x.global) m.store((base) + x.at, x.t.size, y, 0); }
        if (want) { wide = result16(c, g, e); return 0; } Types.T t = c.t; if (t.kind == Types.VOID) return 0;
        if (c.name != null && g != null && g.returns != null && !g.returns.places().isEmpty() && g.returns.places().get(0).size() <= 8 && t.kind != Types.FLOAT | g.returns.places().get(0).fregister() >= 0) { long y = placed(g.returns.places(), e.after, e.fafter, w.sp); return Types.norm(t, y); }
        if (t.kind == Types.FLOAT) return t.size == 4 ? e.fafter[0] >>> 32 : e.fafter[0]; int rr = resultRegister(); return Types.norm(t, narrow && t.size == 8 ? pair(e, rr) : e.after[rr]);
    }
    private long pair(Log.Event e, int rr) { return rr == 15 ? e.after[15] << 32 | e.after[0] & 0xffffffffL : e.after[rr - 1] << 32 | e.after[rr] & 0xffffffffL; }
    private byte[] result16(X.Call c, Program.Fn g, Log.Event e) { byte[] z = new byte[c.t.size]; int at = 0; if (g != null && g.returns != null) for (Program.Place q : g.returns.places()) { long x = placed(List.of(q), e.after, e.fafter, w.sp); int n = Math.min(q.size(), z.length - at); if (n <= 0) break; World.put(z, at, Math.min(8, n), x); at += n; } return z; }
    int resultRegister() { return w.spRegister == 15 ? 2 : w.spRegister == 4 ? 3 : 15; }
    /** a function of which only the name is there: no text or a stub, and nobody said what it takes */
    private boolean unknown(Program.Fn g) { return g == null || !"IMPORTED".equals(g.source) && !"USER_DEFINED".equals(g.source) && !g.block.equals("MACHINE") && !g.convention.equals("__internal") && (g.external || g.block.equals("EXTERNAL") || g.body.isEmpty() || n.stub(g)); }
    private void missing(X.Call c, Log.Event e, int[] q, int n, int at) {
        int told = c.name == null ? -1 : wants(c, p.at.get(c.name.target())); if (told >= 0 && n < told) throw new Differs(Differs.MISSING, at, k - 1, n, title(c) + " gets " + n + " arguments, its text asks for " + told); if (told >= 0) return; boolean list = false; long have = 0; for (int i = 0; i < n; i++) if (q[i] >= 200 && q[i] < 239 && c.a[i].t.size > w.slot) for (int j = 1; j < Math.min(8, (c.a[i].t.size + w.slot - 1) / w.slot); j++) have |= 1L << Math.min(63, q[i] - 200 + 16 + j); if (w.slot == 4) for (int i = 0; i < n; i++) if (q[i] >= 0 && q[i] < 15 && c.a[i].t.size > 4) for (int j = 1; j < Math.min(3, (c.a[i].t.size + 3) / 4); j++) have |= 1L << q[i] + j; for (int x : q) if (x >= 0 && x < 16) have |= 1L << x; else if (x >= 200 && x < 240) have |= 1L << x - 200 + 16; long more = e.fresh & ~have, sure = 0; Program.Fn y0 = c.name == null ? null : p.at.get(canonical(c.name.target())); if (e.kind == Log.CALL && y0 != null && !y0.varargs && !y0.body.isEmpty() && !y0.convention.equals("__internal") && !y0.block.equals("MACHINE")) for (int i = 1; i < 6; i++) if ((this.n.passing() >> i & 1) != 0 && (have >> i & 1) == 0 && this.n.takes(y0, i)) sure |= 1L << i; if (sure == 0 && y0 != null && e.kind == Log.CALL && "__le".equals(y0.convention) && !y0.varargs && !y0.body.isEmpty()) sure = this.n.taken(y0) << 16 & ~have; for (int i = 0; i < 16; i++) if ((more >> i & 1) != 0 && e.used.contains(e.by[i])) more &= ~(1L << i); if (sure != 0) more = sure; if (e.words != 0 && sure == 0 && (unknown(c.name == null ? e.fn : y0) || y0 != null && y0.varargs)) more |= e.words << 16 & ~have;
        // nothing is set for a function of which only the name is here: what the caller got itself goes on to it
        if (more == 0 && c.name != null && unknown(y0) && (e.fresh & this.n.passing()) == 0 && (e.through & ~have) != 0) { int i = Long.numberOfTrailingZeros(e.through & ~have); throw new Differs(Differs.MISSING, at, k - 1, n, title(c) + " gets " + (n == 0 ? "nothing" : "only " + n + " arguments") + " in the text, but a parameter of the function still stands in register " + i).with(e.r[i], 0); }
        if (more == 0) return;
        int first = -1; for (int i = 0; i < 64 && first < 0; i++) if ((more >> i & 1) != 0) first = i; Program.Fn g = c.name == null ? e.fn : p.at.get(c.name.target()); if (g != null && (g.block.equals("MACHINE") || g.convention.equals("__internal"))) return; if (g != null && sure == 0 && !g.varargs && "IMPORTED".equals(g.source) && n >= g.params.size()) return; if (sure == 0 && first < 16 && g != null && g.c != null && (blind || n >= g.params.size())) { Program.Fn y = p.at.getOrDefault(canonical(g.entry), g); boolean any = false; for (int i = 0; i < 16; i++) if ((more >> i & 1) != 0 && this.n.reads(y, i, !blind)) { any = true; first = i; break; } if (!any) return; }
        throw new Differs(Differs.MISSING, at, k - 1, n, title(c) + " gets more in the machine code: " + (first < 16 ? "register " + first : "word " + (first - 15) + " of the parameters") + (first < 16 ? " set at " + Long.toHexString(e.by[first]) : "")).with(first < 16 ? e.r[first] : e.word(first - 16), 0);
    }
    /** how many arguments the text with percent signs asks for that a function of printf's kind gets, -1 if there is none */
    /** how many bytes of an argument count that a format text before it prints as an int, 0 for all */
    private int printed(X.Call c, int arg) {
        for (int f = 0; f < arg && f < 5; f++) if (c.a[f] instanceof X.Const s && s.t.kind == Types.POINTER && w.kind(narrow ? s.c & 0x7fffffffL : s.c) == World.IMAGE) {
            long a = narrow ? s.c & 0x7fffffffL : s.c; int r = f, pc = p.ascii ? 37 : 0x6c; boolean open = false, big = false, half = false; for (int i = 0; i < 2000; i++) { byte[] q = p.read(a + i, 1); if (q == null) break; int x = q[0] & 255; if (x == 0) break; if (!open) { open = x == pc; big = half = false; continue; } if (x == pc) { open = false; continue; } char h = p.ascii ? (char) x : Ebcdic.to(x); if (h == '*' && ++r == arg) return 4; half |= h == 'h'; if ("lLqjztD".indexOf(h) >= 0) big = true; else if (Character.isLetter(h) && h != 'h') { if (++r == arg) return big || "diouxXc".indexOf(h) < 0 ? 0 : half ? 2 : 4; open = false; } }
        }
        return 0;
    }
    private int wants(X.Call c, Program.Fn g) {
        if (g == null || !g.varargs || g.params.isEmpty() || c.a.length < g.params.size()) return -1; int f = g.params.size() - 1; if (!(c.a[f] instanceof X.Const s) || s.t.kind != Types.POINTER || w.kind(narrow ? s.c & 0x7fffffffL : s.c) != World.IMAGE) return -1; long a = narrow ? s.c & 0x7fffffffL : s.c; int r = f + 1, pc = p.ascii ? 37 : 0x6c; boolean open = false;
        for (int i = 0; i < 2000; i++) { byte[] q = p.read(a + i, 1); if (q == null) return -1; int x = q[0] & 255; if (x == 0) return open ? -1 : r; if (!open) { open = x == pc; continue; } if (x == pc) { open = false; continue; } char h = p.ascii ? (char) x : Ebcdic.to(x); if (h == '*') r++; if (Character.isLetter(h) && "hlLqjztDH".indexOf(h) < 0) { r++; open = false; } else if (!(Character.isDigit(h) || "hlLqjztDH-+ #.*'".indexOf(h) >= 0)) return -1; } return -1;
    }
    /** the content behind a pointer into the frame, as far as the variable of the text reaches */
    private void pointee(Log.Event e, long a, int at, int arg, X.Call c) {
        if (!w.stack(a)) return; for (Log.Seen x : e.seen) if (x.at() == a) {
            long o = a - w.sp; int n = 0; for (X.V v : f.vars) if (v.stack && o >= v.at && o < v.at + v.t.size) n = (int) (v.at + v.t.size - o); n = Math.min(n, x.bytes().length);
            for (int i = 0; i < n; i++) { boolean mw = (x.flag()[i] & (Mem.WRITTEN | Mem.CALLEE)) != 0; int fl = m.flag(a + i); boolean cw = (fl & (Mem.WRITTEN | Mem.CALLEE)) != 0; if ((mw || cw) && m.b(a + i) != (x.bytes()[i] & 255)) throw new Differs(Differs.POINTEE, at, k - 1, arg, "what argument " + (arg + 1) + " of " + title(c) + " points to is different at byte " + i).with(x.bytes()[i] & 255, m.b(a + i)); } return;
        }
    }
    private boolean same(long t, Log.Event e) { Program.Fn g = p.at.get(t); if (g != null && e.kind == Log.CALL && (e.target == 0 && (g.block.equals("EXTERNAL") || g.external) || g.block.equals("MACHINE") && !g.name.startsWith("svc"))) return true; return canonical(t) == canonical(e.target) || e.kind != Log.CALL && t == e.target; }
    long canonical(long a) { for (int i = 0; i < 5; i++) { Program.Fn g = p.at.get(a); if (g == null || g.thunk < 0 || g.thunk == a) break; a = g.thunk; } return a; }
    static String title(X.Call c) { return c.s != null ? c.s : "a function by its address"; }
    private String what(Log.Event e) { return e.fn != null ? "calls " + e.fn.name : e.name != null ? "does " + e.name : "calls " + Long.toHexString(e.target); }
}
