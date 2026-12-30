package check;

import java.util.*;

/** Says of one function whether its text does what its machine code does. */
final class Judge {
    static final int AGREES = 0, DIFFERS = 1, NOT = 2;
    static final class Verdict { Program.Fn f; int state = NOT, inputs, done, reach, lines, of; String why = ""; Differs d; Fuzz.Case c; long ms; final Map<Integer, Integer> all = new TreeMap<>(); final Map<String, Integer> open = new LinkedHashMap<>(); boolean[] seen, missed, met; }
    final Program p; final World w; final Text.Header h; final Native n; final Types types; String half = ""; int seeds = Integer.getInteger("seeds", 32), most = Integer.getInteger("most", 1500); long time = 4_000_000_000L;
    Judge(Program p, String header) { this.p = p; w = new World(p); types = new Types(p); h = Text.header(p, header, types); n = new Native(w, h); }

    private static final java.util.regex.Pattern NUMBER = java.util.regex.Pattern.compile("(?<![A-Za-z_0-9.])(0x[0-9a-f]{1,8}|[0-9]{1,9})(?![0-9.])");
    static long[] constants(String c) { Set<Long> s = new TreeSet<>(); var m = NUMBER.matcher(c); while (m.find() && s.size() < 200) { String x = m.group(1); s.add(x.startsWith("0x") ? Long.parseLong(x.substring(2), 16) : Long.parseLong(x)); } long[] r = new long[s.size()]; int i = 0; for (long v : s) r[i++] = v; return r; }

    /** the runs of the machine code */
    Fuzz inputs(Program.Fn f) { w.function(f, constants(f.c)); w.hex = f.c.contains("hex_"); w.reals = (f.c.contains("double") || w.hex ? 1 : 0) | (f.c.contains("float") ? 2 : 0); n.function(f, f.c.contains("hex_")); Fuzz z = new Fuzz(w, n); long t0 = System.nanoTime(); if (Boolean.getBoolean("half")) z.stuck = new TreeMap<>(); z.go(seeds, most, t0 + time); if (reach(f) < 98) z.go(seeds * 20, most * 20, t0 + time); half = z.half(); return z; }
    int reach(Program.Fn f) { int have = n.covered.cardinality(), all = 0; for (long[] b : f.body) { long a = b[0], e = a + b[1]; while (a < e) { byte[] x = p.read(a, 2); if (x == null) break; a += (x[0] & 0xC0) == 0 ? 2 : (x[0] & 0xC0) == 0xC0 ? 6 : 4; all++; } } return all == 0 ? 0 : Math.min(100, (int) (100L * have / all)); }

    Verdict judge(Program.Fn f, String text) {
        byte[] first = p.read(f.entry, 2); if (first != null && first[0] == 0 && first[1] == 0) { Verdict z = new Verdict(); z.f = f; z.why = "no instructions at this place"; return z; }
        Verdict v = new Verdict(); v.f = f; long t0 = System.nanoTime(); Text.Fun g; try { g = Text.function(h, p, f, text); } catch (Lex.Bad e) { v.why = "text: " + e.getMessage() + " in line " + e.line; return v; } catch (RuntimeException e) { v.why = "text: " + e + " " + (e.getStackTrace().length > 0 ? e.getStackTrace()[0] : ""); return v; }
        Fuzz z = inputs(f); v.reach = reach(f); compare(v, g, z.cases); if (v.state == NOT && v.why.isEmpty()) v.why = z.cases.isEmpty() ? "no input runs to an end: " + top(z.why) : v.open.isEmpty() ? "no input compared to the end: " + top(z.why) : top(v.open); v.ms = (System.nanoTime() - t0) / 1000000; return v;
    }
    private static String top(Map<String, Integer> m) { String r = "?"; int k = 0; for (Map.Entry<String, Integer> e : m.entrySet()) if (e.getValue() > k) { k = e.getValue(); r = e.getKey(); } return r; }

    private static void reachable(Text.Ins[] c, boolean[] can) { ArrayDeque<Integer> q = new ArrayDeque<>(List.of(0)); while (!q.isEmpty()) { int k = q.poll(); if (k < 0 || k >= c.length || can[k]) continue; can[k] = true; Text.Ins i = c[k]; switch (i.kind) { case Text.JUMP -> q.add(i.to); case Text.EVAL -> q.add(k + 1); case Text.UNLESS, Text.WHEN -> { q.add(i.to); q.add(k + 1); } case Text.SWITCH -> { q.add(i.to); q.addAll(i.table.values()); } default -> { } } } }
    void compare(Verdict v, Text.Fun g, List<Fuzz.Case> cases) {
        Run r = new Run(w, types); r.n = n; r.blind = blind; plain = !v.f.c.contains(LAST); v.seen = new boolean[g.lines + 1]; v.met = new boolean[g.lines + 1]; v.inputs = cases.size(); int best = Integer.MAX_VALUE; Set<Integer> code = new HashSet<>(); boolean[] can = new boolean[g.code.length]; reachable(g.code, can); for (int i = 0; i < can.length; i++) if (can[i] && g.code[i].line > 0) code.add(g.code[i].line);
        for (Fuzz.Case c : cases) {
            Differs d = null;
            try { if (one(r, g, c)) v.done++; }
            catch (Differs e) { d = e; } catch (X.Hole e) { v.open.merge("the text names " + e.what, 1, Integer::sum); } catch (Lex.Bad e) { v.open.merge("text: " + e.getMessage(), 1, Integer::sum); }
            if (r.lines != null) for (int i = 0; i < v.seen.length && i < r.lines.length; i++) { v.seen[i] |= r.lines[i]; v.met[i] |= r.met[i]; }
            if (d != null) { for (X.V x : r.unset.keySet()) if (!x.assigned && !x.taken && !x.known && !d.text.contains(NOTHING)) d.text += NOTHING + x.name; v.all.merge(d.kind, 1, Integer::sum); v.state = DIFFERS; int size = c.log().steps + 50 * c.log().events.size(); if (size < best) { best = size; v.d = d; v.c = c; } }
        }
        for (int i : code) { v.of++; if (i < v.seen.length && v.seen[i]) v.lines++; } v.missed = new boolean[g.lines + 1]; for (int i : code) if (i < v.missed.length) v.missed[i] = i >= v.seen.length || !v.seen[i]; if (v.state != DIFFERS && v.done > 0 && 3 * v.done >= v.inputs) v.state = AGREES;
    }

    static final String NOTHING = "; nothing sets ", LAST = "the result is that of the last function called"; private boolean plain; boolean blind;
    /** the last steps of both sides on one input */
    String trace(Program.Fn f, Text.Fun g, Fuzz.Case c) {
        n.tr = new StringBuilder(); n.run(c.in()); String a = n.tr.toString(); n.tr = null; Run r = new Run(w, types); r.n = n; r.tr = new StringBuilder(); try { one(r, g, c); } catch (Differs | X.Hole | Lex.Bad e) { r.tr.append("\n").append(e.getMessage()); } return "machine code" + end(a, 400) + "\ntext" + end(r.tr.toString(), 200);
    }
    private static String end(String s, int n) { String[] l = s.split("\n"); StringBuilder b = new StringBuilder(); for (int i = Math.max(1, l.length - n); i < l.length; i++) b.append("\n").append(l[i]); return b.toString(); }
    /** one input: true when both came to an end and nothing was different */
    boolean one(Run r, Text.Fun g, Fuzz.Case c) {
        Log l = c.log(); boolean ended = false; int limit = l.steps * 12 + 20000;
        try { r.function(g, c.in(), l, c.r(), c.f(), limit); }
        catch (Differs e) { if (e.kind == Differs.STORAGE && e.at == -1) { Log q = n.until(c.in(), r.k - 1); long at = r.m.differs(q.m, l.saved); if (at != -1) e.at(at, q.m, r.m); } throw e; }
        catch (Run.End e) { ended = true; }
        catch (Fault e) { if (l.end == Log.CUT) return false; if (e.kind == Fault.LIMIT) throw new Differs(Differs.LOOP, r.line, r.k, -1, "the text runs on where the machine code ends"); if (e.kind != Fault.CHECK) throw new X.Hole(e.getMessage(), r.line); throw new Differs(Differs.FAULT, r.line, r.k, -1, "the text ends in " + (e.code == 4 || e.code == 5 ? "storage that is not there: " + Long.toHexString(e.at) : e.getMessage()) + ", the machine code does not"); }
        if (l.end == Log.CUT) { if (!ended && r.k >= l.events.size() && l.on >= 0) throw new Differs(Differs.NO_CALL, r.line, r.k, -1, "the text ends, the machine code goes on at " + Long.toHexString(l.on)); if (!ended && r.k < l.events.size()) throw new Differs(Differs.NO_CALL, r.line, r.k, -1, "the machine code " + what(l.events.get(r.k)) + ", the text returns"); return false; }
        if (r.k < l.events.size()) throw new Differs(Differs.NO_CALL, r.line, r.k, -1, "the machine code " + what(l.events.get(r.k)) + ", the text returns"); if (l.end == Log.ENDS || ended) return true;
        if (r.m.digest() != l.m.digest()) { long at = r.m.differs(l.m, l.saved); if (at != -1) throw new Differs(Differs.STORAGE, r.line, r.k, -1, "storage is different at the end").at(at, l.m, r.m); }
        result(r, g, l); return true;
    }
    static String what(Log.Event e) { return e.fn != null ? "calls " + e.fn.name : e.name != null ? "does " + e.name : "calls " + Long.toHexString(e.target); }
    private void result(Run r, Text.Fun g, Log l) {
        Types.T t = g.result; Program.Var q = n.f.result; if (!plain) { if (t.kind != Types.VOID && r.bare) throw new Differs(Differs.LOST_RESULT, r.line, r.k, -1, "the text returns nothing, though it has a result"); if (t.kind != Types.VOID) for (Map.Entry<X.V, Integer> x : r.unset.entrySet()) if (x.getValue() == r.line && !x.getKey().assigned && !x.getKey().taken && !x.getKey().known) throw new Differs(Differs.LOST_RESULT, r.line, r.k, -1, "the text returns something that is never set"); return; } if (t.kind == Types.VOID) { if (l.dead != 0 && !n.used.contains(l.dead) && !(n.f.result != null && "void".equals(n.f.result.type()) && n.wanted(n.f) == 0)) throw new Differs(Differs.LOST_RESULT, r.line, r.k, -1, "the machine code leaves a result, the text returns nothing").with(l.r[n.result()], 0); return; }
        if (t.size > 8 || !t.scalar() || q == null || q.places().isEmpty()) return; long have = 0;
        if (q.places().get(0).fregister() >= 0) have = l.f[0] >>> 8 * (8 - Math.min(8, t.size)); else for (Program.Place k : q.places()) { if (k.register() < 0) return; have = (k.size() >= 8 ? 0 : have << 8 * k.size()) | l.r[k.register()] & Nodes.mask(k.size()); }
        long mk = Nodes.mask(t.size); if (((have ^ r.result) & mk) == 0) { if (t.size <= 4 && t.whole() && q.places().size() == 1 && l.half != 0 && !n.used.contains(l.half)) throw new Differs(Differs.LOST_RESULT, r.line, r.k, -1, "the machine code leaves a value in register " + n.second() + " too that nothing here reads, as the other half of a result of 64 bits; the text returns " + t.size + " bytes").with(l.r[n.second()], 0); return; } if (t.kind == Types.FLOAT && Double.isNaN(X.num(have & mk, t)) && Double.isNaN(X.num(r.result & mk, t))) return; throw new Differs(Differs.RESULT, r.line, r.k, -1, "the result is different").with(have & mk, r.result & mk);
    }
}
