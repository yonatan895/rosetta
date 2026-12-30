package check;

import java.util.*;

/** Runs the machine code of one function on one input, and writes down what others see of it. Calls are answered with values drawn from the input; subroutines inside of a program run for real. */
final class Native implements Cpu.Watch {
    /** one instruction as far as the run needs it: link is the register that takes the return address (-1: none), reads and writes are general registers */
    private static final class Info { int length, link = -1, reads, writes, quiet; String name = "?"; Program.Fn shown; }
    private static final Map<String, String> TABLE = new HashMap<>();
    static { try (var in = Native.class.getResourceAsStream("ops.txt")) { for (String l : new String(in.readAllBytes(), java.nio.charset.StandardCharsets.US_ASCII).split("\n")) { String[] x = l.trim().split(" ", 2); if (x.length == 2) TABLE.put(x[0], x[1]); } } catch (java.io.IOException | NullPointerException e) { throw new IllegalStateException("the table of instructions is missing", e); } }

    final World w; final Program p; final Cpu c = new Cpu(); final Nodes t = new Nodes(); private final Text.Header h; private final Map<String, Program.Fn> machine = new HashMap<>(); private final Map<Integer, Program.Fn> services = new HashMap<>(); private final Map<Long, Info> infos = new HashMap<>();
    Input in; Log log; Program.Fn f; int limit = 60000; Fuzz fuzz; int depth, answers, fresh; boolean hex; private long low; private Info[] near; private boolean track; private final ArrayDeque<Frame> frames = new ArrayDeque<>(); private final ArrayDeque<long[]> linkage = new ArrayDeque<>();
    private record Frame(long back, Log.Event e, Program.Fn g) {}
    /** which instruction wrote a register last; those whose value somebody used in some run */
    final long[] by = new long[16]; final Set<Long> used = new HashSet<>();
    /** functions that the text has in place of a call */
    final Set<Long> inlined = new HashSet<>(); private static final java.util.regex.Pattern INLINED = java.util.regex.Pattern.compile("Inlined function: (\\S+)");
    BitSet covered = new BitSet(); private final int slot; private final boolean le;

    Native(World w, Text.Header h) { c.hook = a -> w0(a);
        this.w = w; p = w.p; this.h = h; slot = p.pointer; le = "__le".equals(p.convention); t.constants = p::read; c.watch = this; c.bare = true; t.address = slot;
        for (Program.Fn g : p.functions) if (g.block.equals("MACHINE")) { machine.put(g.name, g); if (g.name.startsWith("svc")) try { services.put(Integer.parseInt(g.name.substring(3).split("_")[0]), g); } catch (NumberFormatException e) { /* another name */ } }
    }
    void function(Program.Fn f, boolean hex) { this.f = f; this.hex = hex; covered.clear(); used.clear(); inlined.clear(); if (f.c != null) { var q = INLINED.matcher(f.c); while (q.find()) for (Program.Fn g : p.functions) if (g.name.equals(q.group(1)) || g.names.contains(q.group(1))) inlined.add(g.entry); } low = f.entry; long high = low; for (long[] b : f.body) { low = Math.min(low, b[0]); high = Math.max(high, b[0] + b[1]); } near = high - low < 1 << 22 ? new Info[(int) (high - low) / 2 + 1] : new Info[0]; bases(); targets.clear(); sites.clear(); for (Program.Call o : f.ops) { sites.add(o.site()); if (o.target() >= 0 && o.target() != f.entry && !inlined.contains(o.target())) targets.add(o.target()); } }
    /** whom the text calls, and from where */
    private final Set<Long> targets = new HashSet<>(), sites = new HashSet<>();

    private static String key(long raw) {
        String x = String.format("%012X", raw), a = x.substring(0, 2); a = switch (a) { case "B2", "B3", "B9", "E5", "01" -> x.substring(0, 4); case "A5", "A7", "C0", "C2", "C4", "C6", "C8", "CC" -> a + x.charAt(3); case "E3", "EB", "EC", "ED", "E6", "E7" -> a + x.substring(10); default -> a; }; return TABLE.containsKey(a) ? a : null;
    }
    private static final Set<String> ONLY = Set.of("SGRK", "AGRK", "ARK", "SRK", "NGRK", "OGRK", "XGRK", "NRK", "ORK", "XRK", "ALRK", "SLRK", "ALGRK", "SLGRK", "SLLG", "SRLG", "SRAG", "SLAG", "RLL", "RLLG", "SRLK", "SLLK", "SRAK", "SLAK", "AHIK", "AGHIK", "ALHSIK", "ALGHSIK", "IPM", "EAR", "BAL", "BAS", "BALR", "BASR", "BRAS", "BRASL", "BASSM", "CGDBR", "CFDBR", "CGEBR", "CFEBR", "CVB", "CVBG", "CVBY", "MSRKC", "MSGRKC", "RISBGN", "CGDTR", "CFXBR", "MGRK", "CLFEBR", "CLFDBR", "CLGEBR", "CLGDBR", "POPCNT", "FLOGR", "EPSW");
    private Info info(long pc) {
        int i = (int) ((pc - low) >> 1); boolean in = pc >= low && i >= 0 && i < near.length; Info q = in ? near[i] : infos.get(pc); if (q != null) return q;
        q = new Info(); long raw = c.fetch(pc); q.length = Cpu.length(raw); String k = key(raw); if (in) near[i] = q; else infos.put(pc, q); if (k == null) return q;
        String[] x = TABLE.get(k).split(" "); q.name = x[1]; String n = q.name, ops = x.length > 2 ? x[2] : "-"; boolean first = true, same = false; List<Integer> regs = new ArrayList<>();
        if (n.equals("BAL") || n.equals("BAS") || n.equals("BRAS") || n.equals("BRASL") || n.equals("BASSM") && Cpu.f(raw, 32) != 0 || (n.equals("BALR") || n.equals("BASR")) && Cpu.f(raw, 32) != 0) q.link = Cpu.f(raw, 36);
        if (raw >>> 40 == 7) { if (Cpu.f(raw, 36) != 0 && Cpu.f(raw, 32) != 0) q.reads |= 1 << Cpu.f(raw, 32); return done(q, n, pc); }
        for (String o : ops.split("[,()]+")) if (o.length() == 2 && Character.isDigit(o.charAt(1))) {
            int r = Cpu.f(raw, 44 - 4 * (o.charAt(1) - '0')); char s = o.charAt(0); if (s == 'x' || s == 'b' && ops.contains("(")) { if (r != 0) q.reads |= 1 << r; continue; } if (s != 'r') continue; regs.add(r);
            if (!first) { q.reads |= 1 << r; continue; } first = false; boolean compare = n.startsWith("C") && !n.startsWith("CV") && !n.startsWith("CGD") && !n.startsWith("CFD") && !n.startsWith("CGE") && !n.startsWith("CFE") && !n.startsWith("CS") && !n.startsWith("CDS"), store = n.startsWith("ST"), many = n.equals("LM") || n.equals("LMG") || n.equals("LMY") || n.equals("STM") || n.equals("STMG") || n.equals("STMY");
            if (many) { int e = Cpu.f(raw, 32); for (int j = r; ; j = j + 1 & 15) { if (store) q.reads |= 1 << j; else q.writes |= 1 << j; if (j == e) break; } return done(q, n, pc); }
            if (store || compare) q.reads |= 1 << r; else { q.writes |= 1 << r; if (!(n.startsWith("L") && !n.equals("LOC") && !n.startsWith("LOC") || ONLY.contains(n))) q.reads |= 1 << r; }
            if (n.startsWith("D") || n.equals("MR") || n.equals("M") || n.equals("MLG") || n.equals("MLGR") || n.equals("ML") || n.equals("MLR") || n.equals("SRDL") || n.equals("SLDL") || n.equals("SRDA") || n.equals("SLDA") || n.startsWith("MVCL") || n.startsWith("CLCL")) { q.quiet |= 3 << (r & 14); if (!compare) q.writes |= 3 << (r & 14); } if (List.of("MR", "M", "ML", "MLR", "MLG", "MLGR", "DSG", "DSGR", "DSGF", "DSGFR").contains(n) && (r & 1) == 0) { q.reads |= 2 << r; q.reads &= ~(1 << r); } if (n.equals("MGRK") || n.equals("MG") || n.equals("FLOGR")) q.writes |= 3 << (r & 14); if (n.startsWith("RISB") && (raw >>> 16 & 128) != 0) q.reads &= ~(1 << r);
        }
        if (regs.size() == 2 && regs.get(0).equals(regs.get(1)) && (n.equals("XR") || n.equals("XGR") || n.equals("SR") || n.equals("SGR") || n.equals("SLR") || n.equals("SLGR"))) q.reads = 0;
        return done(q, n, pc);
    }
    private Info done(Info q, String n, long pc) { if (n.startsWith("LT") && q.reads == q.writes || jumps(pc + q.length)) { q.quiet |= q.writes; } Program.Fn g = machine.get(n); if (g != null && !h.own.containsKey(n) && !h.macros.containsKey(n)) q.shown = g; return q; }

    /** whether a jump on the condition code stands here: the instruction before was there for the code, not for its result */
    private boolean jumps(long pc) { try { long x = c.fetch(pc); int op = (int) (x >>> 40), m = Cpu.f(x, 36); return m != 0 && m != 15 && (op == 0x47 || op == 0x07 || (op == 0xA7 || op == 0xC0) && Cpu.f(x, 32) == 4); } catch (Fault e) { return false; } }
    /** the instructions from pc on, for people */
    String list(Program.Fn f) { StringBuilder b = new StringBuilder("bases " + bases + "\n"); c.storage(new Mem(w, new Input(1), null), t); c.forget(); for (long[] q : f.body) for (long a = q[0]; a < q[0] + q[1]; ) { Info i = info(a); long raw = c.fetch(a); String k = key(raw); b.append(Long.toHexString(a)).append(' ').append(String.format("%012X", raw), 0, 2 * i.length).append(' ').append(k == null ? "?" : operands(TABLE.get(k), raw, a)).append("\n"); a += i.length; } return b.toString(); }
    private static String operands(String e, long raw, long pc) {
        StringBuilder o = new StringBuilder(); String[] x = e.split(" "); o.append(x[1]).append(' '); if (x.length < 3) return o.toString(); var m = java.util.regex.Pattern.compile("([a-zA-Z])([0-9])").matcher(x[2]); int at = 0;
        while (m.find()) { o.append(x[2], at, m.start()); at = m.end(); int i = m.group(2).charAt(0) - 48; char k = m.group(1).charAt(0); long v = raw >>> Math.max(0, 44 - 4 * i); switch (k) { case 'r', 'x', 'b', 'n', 'l' -> { if (k == 'b' && !(at < x[2].length() && x[2].charAt(at) == ')')) o.append(Long.toHexString(raw >>> 40 - 4 * i & 255)); else o.append(k == 'r' ? "r" : "").append(v & 15); } case 'f', 'v' -> o.append('f').append(v & 15); case 'd' -> o.append(Long.toHexString(raw >>> 36 - 4 * i & 0xfff)); case 'y' -> o.append(((long) (byte) (raw >>> 8) << 12) + (raw >>> 16 & 0xfff)); case 'j' -> o.append(Long.toHexString(pc + 2L * (short) (raw >>> 32 - 4 * i))); case 'k' -> o.append(Long.toHexString(pc + 2L * (int) (raw >>> 16 - 4 * i + 0))); case 's' -> o.append((short) (raw >>> 32 - 4 * i)); case 'L' -> o.append(raw >>> 32 & 255); default -> o.append(m.group()); } }
        return o.append(x[2].substring(at)).toString();
    }
    // ---- values
    private boolean real(Program.Var v) { return v != null && v.type() != null && (v.type().equals("double") || v.type().startsWith("float")); }
    /** a floating-point number in a register: small ones that are easy to compute with, now and then another */
    private long number(long h, boolean single) {
        int s = (int) (h & 15); long a = h >>> 8 & 0xffff; double d = s < 6 ? a % 20 : s < 8 ? -(double) (a % 20) : s < 11 ? (a % 4000) / 4.0 : s == 11 ? 0 : s == 12 ? (a % 1000) / 7.0 : s == 13 ? a * 1000.0 : s == 14 ? -(a % 1000) / 8.0 : 1.0;
        if (hex) { long x = Fp.Hex.from(Math.round(d)); return x; } return single ? (long) Float.floatToRawIntBits((float) d) << 32 : Double.doubleToRawLongBits(d);
    }
    private void put(int kind, int epoch, int x, Program.Var v, long h) { Long y = in.get(kind, epoch, x, slot); long a = y != null ? y : w.parameter(in, v, h, x); int k = t.cell(kind, epoch, x, a & Nodes.mask(slot), slot); if (slot == 8) c.sg(x, a, k); else { c.r[x] = 0; c.sw(x, (int) a, k); } }
    private void putf(int kind, int epoch, int x, Program.Var v, long h) { Long y = in.get(kind, epoch, x, 8); long a = y != null ? y : number(h, v != null && v.length() == 4); c.fp.sl(x, a, t.cell(kind, epoch, x, a, 8)); }

    Log run(Input in) {
        this.in = in; t.clear(); Mem m = new Mem(w, in, t); c.storage(m, t); c.forget(); Arrays.fill(c.rn, 0); Arrays.fill(c.fn, 0); Arrays.fill(c.vl, 0); Arrays.fill(c.ar, 0); c.cc = 0; c.pm = 0; c.fpc = 0; c.ck = 0; c.mode = w.wide ? 64 : 31; log = new Log(); log.m = m; if (le && w.spRegister == 13) m.since = new ArrayList<>(); frames.clear(); linkage.clear(); depth = answers = fresh = written = 0;
        for (int i = 0; i < 16; i++) { if (i < 8) { Program.Var v = null; for (Program.Var q : w.parameters) if (!q.places().isEmpty() && q.places().get(0).fregister() == i) v = q; putf(Nodes.FLOATING, 0, i, v, in.draw(i, 21)); } else c.fp.sl(i, number(in.draw(i, 21), false), 0); put(Nodes.REGISTER, 0, i, w.parameter(i, 0), in.draw(i, 7)); }
        long stop = w.wide ? w.stop : w.stop | 0x80000000L; fix(w.spRegister, w.sp); fix(w.linkRegister, stop); if (w.spRegister == 13 && !(w.parameter(15, 0) != null && !le)) fix(15, f.entry); if (le) { fix(12, w.caa); if (f.convention.equals("__le")) fix(1, w.firstParameter); } if (w.spRegister == 4 && w.environment != 0) fix(5, w.environment); for (long[] a : f.assumed) if (a[0] != w.linkRegister) fix((int) a[0], a[1]); for (Map.Entry<Integer, Long> b : bases.entrySet()) fix(b.getKey(), b.getValue());
        if (f.convention.equals("__internal")) { int x = back(); if (x >= 0) fix(x, stop); }
        System.arraycopy(c.r, 0, log.r, 0, 16); long[] r0 = c.r.clone(), f0 = Arrays.copyOf(c.vh, 16); entryR = r0; entryF = f0; c.pc = f.entry; log.end = Log.FAULT;
        try { go(); } catch (Stop x) { /* the end is written down */ } catch (Fault x) { log.fault = x; log.end = x.kind == Fault.UNKNOWN ? Log.CUT : Log.FAULT; if (x.kind == Fault.UNKNOWN) log.cut = x.getMessage(); }
        System.arraycopy(c.r, 0, log.r, 0, 16); System.arraycopy(c.vh, 0, log.f, 0, 16); return log;
    }
    long[] entryR, entryF; private long[] before; StringBuilder tr; /** the event at which the run stops, for a look at the storage there */ int halt = -1;
    Log until(Input in, int event) { halt = event; try { return run(in); } finally { halt = -1; } }
    private void fix(int x, long v) { if (slot == 8) c.sg(x, v, 0); else { c.r[x] = 0; c.sw(x, (int) v, 0); } }
    private int known = -2; private Program.Fn knownFor;
    /** registers that point into the program at the entry, as the jumps of the function show: the analysis went where they lead */
    private final Map<Integer, Long> bases = new TreeMap<>();
    private void bases() {
        bases.clear(); if (w.spRegister != 13) return; c.storage(new Mem(w, new Input(1), null), t); c.forget(); int written = 0; Map<Integer, Set<Long>> can = new HashMap<>(); Map<Long, Long> calls = new HashMap<>(); for (Program.Call o : f.ops) if (o.target() >= 0) calls.put(o.site(), o.target()); Set<Long> starts = new HashSet<>(); for (long[] b : f.cover) starts.add(b[0]); for (long[] b : f.body) starts.add(b[0]); List<long[]> jumps = new ArrayList<>();
        try { for (long[] b : f.body) for (long a = b[0]; a < b[0] + b[1]; ) { Info i = info(a); long raw = c.fetch(a); int op = (int) (raw >>> 40), x = Cpu.f(raw, 32), y = Cpu.f(raw, 28); if ((op == 0x47 && Cpu.f(raw, 36) != 0 || op == 0x45 || op == 0x4D || op == 0x46) && (x == 0) != (y == 0)) jumps.add(new long[] { x + y, raw >>> 16 & 0xfff, calls.getOrDefault(a, -1L), a }); written |= i.writes; a += i.length; } } catch (Fault e) { return; }
        for (long[] j : jumps) { int x = (int) j[0]; if ((written >> x & 1) != 0 || x == 15) continue; Set<Long> s = new HashSet<>(); if (j[2] >= 0) s.add(j[2] - j[1]); else for (long q : starts) if (q - j[1] >= 0) s.add(q - j[1]); Set<Long> o = can.get(x); if (o == null) can.put(x, s); else { Set<Long> both = new HashSet<>(o); both.retainAll(s); if (!both.isEmpty()) can.put(x, both); } }
        for (Map.Entry<Integer, Map<Long, Integer>> q : votes().entrySet()) { int x = q.getKey(), all = 0, top = 0; long best = -1; for (Map.Entry<Long, Integer> e : q.getValue().entrySet()) { all += e.getValue(); if (e.getValue() > top) { top = e.getValue(); best = e.getKey(); } } if ((written >> x & 1) != 0 || top < 3 || top * 5 < all * 4) continue; boolean fits = true; for (long[] j : jumps) if (j[0] == x && (p.block(best + j[1]) == null || j[2] >= 0 && j[2] != best + j[1])) fits = false; if (fits) { bases.put(x, best); can.remove(x); } }
        for (Map.Entry<Integer, Set<Long>> q : can.entrySet()) { long best = -1; int most = 0; boolean two = false; for (long v : q.getValue()) { if (p.block(v) == null) continue; int z = q.getValue().size() == 1 ? 3 : known(q.getKey(), v); if (z > most) { most = z; best = v; two = false; } else if (z == most) two = true; } if (most > 0 && !two) bases.put(q.getKey(), best); }
    }
    private Map<Integer, Map<Long, Integer>> votes;
    /** the values of the registers that the calls of the whole program are made with */
    private Map<Integer, Map<Long, Integer>> votes() {
        if (votes != null) return votes; votes = new TreeMap<>(); for (Program.Fn g : p.functions) for (Program.Call o : g.ops) { if (o.target() < 0 || p.block(o.site()) == null || p.block(o.target()) == null) continue; Program.Fn h = p.at.get(o.target()); if (h != null && (h.block.equals("MACHINE") || h.block.equals("EXTERNAL"))) continue; long raw; try { raw = c.fetch(o.site()); } catch (Fault e) { continue; } int op = (int) (raw >>> 40), x = Cpu.f(raw, 32), y = Cpu.f(raw, 28); if ((op == 0x45 || op == 0x4D || op == 0x47) && (x == 0) != (y == 0)) votes.computeIfAbsent(x + y, k -> new HashMap<>()).merge(o.target() - (raw >>> 16 & 0xfff), 1, Integer::sum); } return votes;
    }
    /** how many functions are known to have this value in this register */
    private int known(int x, long v) { int n = 0; for (Program.Fn g : p.functions) { for (long[] a : g.assumed) if (a[0] == x && a[1] == v) n++; if (x == 15 && g.entry == v || g.entry == v) n++; } return n; }
    /** the register with which a subroutine goes back: the one that its callers fill */
    private int back() {
        if (knownFor == f) return known; knownFor = f; known = 14;
        for (Program.Fn g : p.functions) for (Program.Call o : g.ops) if (o.target() == f.entry) { byte[] b = p.read(o.site(), 2); if (b == null) continue; int op = b[0] & 255; if (op == 0x45 || op == 0x4D || op == 0x05 || op == 0x0D || op == 0xA7 && (b[1] & 15) == 5 || op == 0xC0 && (b[1] & 15) == 5) return known = b[1] >> 4 & 15; }
        return known;
    }

    private void go() {
        long stop = w.stop;
        while (true) {
            long pc = c.pc; if (depth > 0 && pc == frames.peek().back && pc >= stop && pc < stop + 16) { Frame q = frames.pop(); if (--depth == 0) { finish(q); fresh = 0; } }
            if (depth == 0 && pc != f.entry && targets.contains(pc) && pc != after) { Program.Fn g = p.at.get(pc); if (g != null && f.in(pc) && !g.block.equals("EXTERNAL") && (site(prev, pc) || !shown(pc))) { after = pc; tail(prev, pc, g); continue; } } after = -1; prev = pc;
            if (pc >= stop && pc < stop + 16) { log.end = depth > 0 ? Log.CUT : Log.RETURN; if (depth > 0) log.cut = "a subroutine leaves the function"; log.dead = (fresh >> result() & 1) != 0 ? by[result()] : 0; log.half = 0; if (depth == 0 && second() >= 0 && (fresh >> second() & 1) != 0 && PUT.matcher(info(by[second()]).name).matches()) log.half = by[second()]; if (depth == 0 && f.result != null && !"void".equals(f.result.type())) used.add(by[result()]); return; }
            if (depth > 0 && pc == frames.peek().back) { Frame q = frames.pop(); if (--depth == 0) { finish(q); fresh = 0; } }
            if (++log.steps > limit) throw new Fault(Fault.LIMIT, 0, 0, "too many steps"); Info q = info(pc); if (depth == 0) { int i = (int) ((pc - low) >> 1); if (i >= 0) covered.set(i); }
            Log.Event e = null; if (q.shown != null && depth == 0) { e = event(Log.SYSTEM, pc, q.shown.entry, q.shown); c.m.journal = new ArrayList<>(); }
            if (depth == 0) { if (q.name.startsWith("ST")) saved(c.fetch(pc)); written |= q.writes; } if (tr != null && depth == 0) before = c.r.clone(); int s = c.step(); if (tr != null && depth == 0) { tr.append("\n").append(Long.toHexString(pc)).append(' ').append(operands(TABLE.getOrDefault(String.valueOf(key(c.fetch(pc))), "? ?"), c.fetch(pc), pc)); for (int i = 0; i < 16; i++) if (c.r[i] != before[i]) tr.append("  r").append(i).append('=').append(Long.toHexString(c.r[i])); } if (depth == 0) { if (q.name.startsWith("LT") || q.name.startsWith("ICM")) used.add(pc); int z = fresh & q.reads; while (z != 0) { int x = Integer.numberOfTrailingZeros(z); z &= z - 1; used.add(by[x]); } fresh = (fresh | q.writes) & ~(q.reads & ~q.writes | q.quiet); z = q.writes; while (z != 0) { int x = Integer.numberOfTrailingZeros(z); z &= z - 1; by[x] = pc; } }
            if (s == Cpu.SVC) { Program.Fn g = services.get(c.code); Log.Event x = event(Log.SVC, pc, g == null ? -1 : g.entry, g); x.name = "svc " + c.code; if (depth == 0) log.events.add(x); if (c.code == 13 || c.code == 3) { x.ends = true; if (depth > 0) { log.end = Log.CUT; log.cut = "a subroutine ends the program"; } else log.end = Log.ENDS; return; } answer(x, g); c.pc = c.wrap(c.next); continue; }
            if (s == Cpu.SYSTEM && q.name.equals("BAKR")) { long raw = c.fetch(pc); int a = Cpu.f(raw, 20), b = Cpu.f(raw, 16); long[] z = Arrays.copyOf(c.r, 17); z[16] = a == 0 ? c.next : c.r[a]; linkage.push(z); c.pc = c.wrap(b == 0 ? c.next : c.r[b]); continue; }
            if (s == Cpu.SYSTEM && q.name.equals("PR") && !linkage.isEmpty()) { long[] z = linkage.pop(); for (int i = 2; i < 15; i++) { c.r[i] = z[i]; c.rn[i] = 0; } c.pc = c.wrap(z[16]); continue; }
            if (s == Cpu.SYSTEM) { Program.Fn g = q.name.equals("PC") ? machine.get("program_call") : null; if (g == null) { log.cut = "instruction " + q.name; log.end = Log.CUT; return; } Log.Event x = event(Log.SYSTEM, pc, g.entry, g); x.name = q.name; if (depth == 0) log.events.add(x); answer(x, g); c.pc = c.wrap(c.next); continue; }
            if (e != null) { finish(new Frame(0, e, null)); log.events.add(e); }
            long n = c.wrap(pc + q.length); if (c.pc != n) transfer(pc, n, q);
        }
    }
    /** registers of the caller kept somewhere outside of the stack: the text leaves that out */
    private void saved(long raw) {
        int op = (int) (raw >>> 40), a = Cpu.f(raw, 36), e = op == 0x90 ? Cpu.f(raw, 32) : a, b = Cpu.f(raw, 28), x = op == 0x50 ? Cpu.f(raw, 32) : 0; if (op != 0x90 && op != 0x50) return; long to = c.wrap((b == 0 ? 0 : c.r[b]) + (x == 0 ? 0 : c.r[x]) + (raw >>> 16 & 0xfff)); if (w.stack(to)) return;
        for (int r = a; ; r = r + 1 & 15) { if ((written >> r & 1) == 0 && r != 15) log.saved.add(to); to += 4; if (r == e) break; }
    }
    /** whether the text was made from the instruction at this address as well */
    private boolean shown(long a) { for (long[] b : f.cover) if (a >= b[0] && a < b[0] + b[1]) return true; return false; }
    private boolean w0(long a) { return w.kind(a) == World.SYSTEM; }
    private boolean inside(long a) { if ((a & 1) != 0 || w.kind(a) != World.IMAGE || Main.runtime(p.block(a).name())) return false; for (Program.Fn g : p.functions) if (g.in(a)) return !g.block.equals("EXTERNAL"); return p.block(a).code() && p.block(a).name().equals(f.block); }
    /** the text calls the function from this very place */
    private boolean site(long from, long to) { for (Program.Call o : f.ops) if (o.site() == from && o.target() == to) return true; return false; }
    private long prev, after; private int written;
    /** another function begins here, and the text calls it: the machine code just goes on into it */
    private void tail(long pc, long to, Program.Fn g) {
        long back = c.r[w.linkRegister]; if (g.convention.equals("__internal")) { Log.Event e = event(Log.INTERNAL, pc, to, g); log.events.add(e); c.m.journal = new ArrayList<>(); frames.push(new Frame(c.wrap(w.stop), e, g)); depth++; return; }
        after = -1; Log.Event e = event(Log.CALL, pc, to, g); log.events.add(e); if (noreturn(g)) { e.ends = true; end(); return; } answer(e, g); c.pc = c.wrap(back); if (!(c.pc >= w.stop && c.pc < w.stop + 16)) { log.end = Log.CUT; if (inside(c.pc)) log.on = c.pc; log.cut = "goes on elsewhere behind " + g.name; throw new Stop(); }
    }
    private void finish(Frame q) {
        List<long[]> j = c.m.journal; c.m.journal = null; if (c.m.since != null) c.m.since.clear(); TreeMap<Long, Long> u = new TreeMap<>(); if (j != null) for (long[] x : j) u.merge(x[0], x[1], Math::max);
        for (Map.Entry<Long, Long> x : u.entrySet()) q.e.writes.add(new Log.Write(x.getKey(), c.m.bytes(x.getKey(), (int) (long) x.getValue()))); q.e.after = c.r.clone(); q.e.fafter = Arrays.copyOf(c.vh, 16);
    }
    private void transfer(long pc, long n, Info q) {
        long to = c.pc; if (to >= w.stop && to < w.stop + 16) return; Program.Fn g = p.at.get(to);
        if (q.link >= 0) {
            boolean inner = g != null && g.convention.equals("__internal") && g.block != null && !g.external; int kind = w.kind(to); if (g != null && inlined.contains(to)) return;
            if (g != null && g != f && depth == 0 && !targets.contains(to) && shown(to) && !g.block.equals("EXTERNAL")) return;
            if (g == null && kind == World.IMAGE && (f.in(to) || depth == 0 && !targets.contains(to))) return;
            if (inner || depth > 0 && g == null && kind == World.IMAGE) { if (depth == 0) { Log.Event e = event(Log.INTERNAL, pc, to, g); log.events.add(e); c.m.journal = new ArrayList<>(); frames.push(new Frame(n, e, g)); } else frames.push(new Frame(n, null, g)); if (++depth > 40) throw new Fault(Fault.LIMIT, 0, 0, "too deep"); return; }
            Log.Event e = event(Log.CALL, pc, to, g); e.linked = true; if (depth == 0) log.events.add(e); if (g != null && noreturn(g)) { e.ends = true; end(); return; } answer(e, g); c.pc = n; return;
        }
        if (to >= w.stop && to < w.stop + 16 || depth > 0 && w.kind(to) == World.IMAGE && (g == null || !g.block.equals("EXTERNAL"))) return;
        if (depth == 0 && g == null && w.kind(to) != World.IMAGE && !sites.contains(pc)) { c.pc = w.stop; return; }
        if (g == null && w.kind(to) == World.IMAGE || g == f) return; if (g != null && (f.in(to) || shown(to) && !targets.contains(to)) && !g.block.equals("EXTERNAL")) return;
        if (inlined.contains(to)) return; Log.Event e = event(Log.CALL, pc, to, g); if (depth == 0) log.events.add(e); if (g != null && noreturn(g)) { e.ends = true; end(); return; } long back = c.r[w.linkRegister]; answer(e, g); c.pc = c.wrap(back); if (depth == 0 && !(c.pc >= w.stop && c.pc < w.stop + 16)) { log.end = Log.CUT; if (inside(c.pc)) log.on = c.pc; log.cut = "goes on elsewhere behind " + (g == null ? "a call" : g.name); throw new Stop(); }
    }
    private void end() { if (depth > 0) { log.end = Log.CUT; log.cut = "a subroutine ends the program"; } else log.end = Log.ENDS; throw new Stop(); }
    static final class Stop extends RuntimeException { Stop() { super(null, null, false, false); } }
    private boolean noreturn(Program.Fn g) { for (int i = 0; i < 4 && g != null; i++) { if (g.noreturn) return true; g = g.thunk < 0 ? null : p.at.get(g.thunk); } return false; }
    /** whether a function reads this register as it gets it, or somebody has to assume so */
    /** whether a function has no more to it than the way into another module */
    boolean stub(Program.Fn g) { int n = 0; try { for (long[] b : g.body) for (long a = b[0]; a < b[0] + b[1]; ) { Info i = info(a); if (i.name == null || ++n > 12) return false; if (away(i, a)) return true; a += i.length; } } catch (Fault e) { return true; } return false; }
    /** goes on through a register that is not the one for the way back: into another module */
    private boolean away(Info i, long a) { long raw = c.fetch(a); return raw >>> 40 == 0x07 && (raw >>> 36 & 15) == 15 && (raw >>> 32 & 15) != w.linkRegister && (raw >>> 32 & 15) != 0; }
    boolean reads(Program.Fn g, int x, boolean told) {
        if (told) for (Program.Var v : g.params) for (Program.Place q : v.places()) if (q.register() == x) return true; Boolean known = reads.get(g.entry * 16 + x); if (known != null) return known; boolean r = g.body.isEmpty(), done = false;
        try { for (long[] b : g.body) for (long a = b[0]; a < b[0] + b[1] && !done; ) { Info i = info(a); if (i.name == null) { r = done = true; break; } if (x == 2 && i.name.equals("TRT")) { done = true; break; } if ((i.reads >> x & 1) != 0 && idle(i, a, x)) done = true; else if ((i.reads >> x & 1) != 0 && !(i.name.startsWith("STM") && w.spRegister == 15)) r = done = true; else if ((i.writes >> x & 1) != 0 || i.link >= 0 && x < 4 && w.spRegister == 4) done = true; if (!done && away(i, a)) r = done = true; a += i.length; } } catch (Fault e) { r = true; } reads.put(g.entry * 16 + x, r); return r;
    }
    private final Map<Long, Long> words = new HashMap<>();
    /** the words of its parameter list that a function reads, as bits: register 1 points to it, and whatever that is copied to */
    long taken(Program.Fn g) {
        Long known = words.get(g.entry); if (known != null) return known; long r = 0; int at = 2;
        try { for (long[] b : g.body) for (long a = b[0]; a < b[0] + b[1]; ) { Info i = info(a); if (i.name == null) break; long raw = c.fetch(a); int op = (int) (raw >>> 40), x = Cpu.f(raw, 36), y = Cpu.f(raw, 32), z = Cpu.f(raw, 28), d = (int) (raw >>> 16 & 0xfff); String n = i.name;
            if (op == 0x18 && (at >> y & 1) != 0) { at |= 1 << x; a += i.length; continue; }
            if ((op == 0x58 || op == 0x48 || op == 0x68 || op == 0x78 || op == 0x54 || op == 0x59 || op == 0x5A || op == 0x5B) && z != 0 && (at >> z & 1) != 0 && y == 0 && d < 160) r |= 1L << d / 4; if (op == 0x68 && z != 0 && (at >> z & 1) != 0 && y == 0 && d < 160) r |= 1L << d / 4 + 1;
            if (op == 0x98 && z != 0 && (at >> z & 1) != 0 && d < 160) for (int k = 0; k <= (y - x & 15); k++) r |= 1L << Math.min(47, d / 4 + k);
            if (op == 0xD2) { int s = (int) (raw >>> 12 & 15), e = (int) (raw & 0xfff); if (s != 0 && (at >> s & 1) != 0 && e < 160) for (int k = 0; k <= (int) (raw >>> 32 & 255); k += 4) r |= 1L << Math.min(47, (e + k) / 4); }
            at &= ~i.writes; a += i.length; if (at == 0) break; } } catch (Fault e) { /* what is known so far */ } words.put(g.entry, r); return r;
    }
    /** the instruction takes the register only because it works on a pair or on a part of it, as compilers write it when the old content does not matter */
    private boolean idle(Info i, long a, int x) { long raw = c.fetch(a); return (i.name.equals("IILF") || i.name.equals("IIHF")) && Cpu.f(raw, 36) == x || (i.name.equals("IC") || i.name.equals("ICY")) && Cpu.f(raw, 36) == x && Cpu.f(raw, 28) != x && Cpu.f(raw, 32) != x || i.name.startsWith("RISB") && Cpu.f(raw, 36) == x && Cpu.f(raw, 32) != x || (i.name.startsWith("SRD") || i.name.startsWith("SLD")) && (Cpu.f(raw, 36) | 1) == x && (x & 1) == 1; }
    /** the registers in which arguments go */
    int passing() { return w.spRegister == 15 ? 0x3c : w.spRegister == 4 ? 0xe : 0; }
    /** whether a function works with the content of this register before anything else is put there; only keeping it does not count */
    boolean takes(Program.Fn g, int x) {
        long k = g.entry * 16 + x + (1L << 60); Boolean known = reads.get(k); if (known != null) return known; boolean r = false, done = false; int m = 1 << x;
        try { for (long[] b : g.body) for (long a = b[0]; a < b[0] + b[1] && !done; ) { Info i = info(a); if (i.name == null || i.name.equals("?") || i.link >= 0 || x == 2 && i.name.equals("TRT")) { done = true; break; } if ((i.reads & m) != 0) { if (idle(i, a, x)) { done = true; break; } if (!i.name.startsWith("ST")) { r = done = true; break; } long raw = c.fetch(a); if ((i.reads & m) != 0 && (raw >>> 40 == 0x90 || raw >>> 40 == 0xEB) && Cpu.f(raw, 28) != x) { done = true; break; } r = done = true; break; } if ((i.writes & m) != 0 || i.name.startsWith("B") && !i.name.startsWith("BR") || i.name.startsWith("BR")) { done = true; break; } a += i.length; } } catch (Fault e) { r = false; } reads.put(k, r); return r;
    }
    private final Map<Long, Boolean> reads = new HashMap<>();
    /** whether the callers use the result of this function: 1 one does, 0 nobody known does, -1 there are no callers to ask */
    int wanted(Program.Fn f) {
        int n = -1, x = result(); for (Program.Fn g : p.functions) for (Program.Call o : g.ops) if (o.target() == f.entry) { n = Math.max(n, 0); try { long a = o.site() + info(o.site()).length; for (int k = 0; k < 16; k++) { Info i = info(a); if (i.name == null || i.link >= 0) break; if ((i.reads >> x & 1) != 0) return 1; if ((i.writes >> x & 1) != 0 || i.name.startsWith("BR") || i.name.equals("BC") && (c.fetch(a) >>> 36 & 15) == 15) break; a += i.length; } } catch (Fault e) { /* no code there */ } } return n;
    }
    /** 31 bits: the register with the other half of a result of 64 bits; -1 where nothing says that there is one */
    int second() { return w.slot != 4 ? -1 : w.spRegister == 15 ? 3 : w.spRegister == 4 ? 2 : -1; }
    /** instructions that put a value into a register for its own sake, not beside another one and not to compare */
    private static final java.util.regex.Pattern PUT = java.util.regex.Pattern.compile("L[RGHAYF]?|L[GHAYF][RYIFH]*|LL.*|S[RL][LA][GK]?|RISB.*|MS.*");
    int result() { return w.spRegister == 15 ? 2 : w.spRegister == 4 ? 3 : 15; }

    private Log.Event event(int kind, long site, long target, Program.Fn g) {
        Log.Event e = new Log.Event(); if (tr != null && depth == 0) tr.append("\n-- event ").append(log.events.size() + 1); e.kind = kind; e.site = site; e.target = target; e.fn = g; System.arraycopy(c.r, 0, e.r, 0, 16); System.arraycopy(c.vh, 0, e.f, 0, 16); e.sp = c.r[w.spRegister]; e.list = new long[0]; if (depth > 0) return e; e.digest = c.m.digest();
        long at = w.spRegister == 13 ? c.wrap(c.r[1]) : w.spRegister == 15 ? e.sp + 160 : e.sp + (w.wide ? 2176 : 2112); long[] l = new long[24]; int k = 0; try { for (; k < l.length; k++) l[k] = c.m.load(at + (long) k * slot, slot); } catch (Fault x) { /* the storage ends here */ } e.list = Arrays.copyOf(l, k);
        Set<Long> had = new HashSet<>(); for (int i = 0; i < 16 + k; i++) { long a = c.wrap(i < 16 ? c.r[i] : l[i - 16]); if (!w.stack(a) || !had.add(a)) continue; int n = (int) Math.min(256, w.stackHigh - a); byte[] fl = new byte[n]; for (int j = 0; j < n; j++) fl[j] = (byte) c.m.flag(a + j); e.seen.add(new Log.Seen(a, c.m.bytes(a, n), fl)); }
        e.fresh = kind == Log.CALL ? fresh & (w.spRegister == 15 ? 0x3c : w.spRegister == 4 ? 0xe : 0) : 0; e.by = by.clone(); e.used = used; if (kind == Log.CALL && g != null && "IMPORTED".equals(g.source)) for (Program.Var v : g.params) for (Program.Place q : v.places()) if (q.register() >= 0) used.add(by[q.register()]);
        // standard linkage: register 1 was set for this call and points to words of the frame that were stored for it, one after the other
        if (c.m.since != null) { if (kind == Log.CALL && (fresh >> 1 & 1) != 0 && w.stack(at)) for (int i = 0; i < 16; i++) { boolean in = false; for (long[] x : c.m.since) if (x[0] <= at + 4 * i && x[0] + x[1] >= at + 4 * i + 4) { in = true; break; } if (!in) break; e.words |= 1L << i; } c.m.since.clear(); }
        // the first call: registers for parameters that nobody has changed since the start still hold what the caller gave
        if (kind == Log.CALL && w.spRegister != 13 && log.events.stream().noneMatch(x -> x.kind == Log.CALL)) for (Program.Var v : f.params) for (Program.Place q : v.places()) if (q.register() > 0 && q.register() < 7 && (written >> q.register() & 1) == 0) e.through |= 1L << q.register();
        fresh = 0; if (kind == Log.CALL && g != null && !"__internal".equals(g.convention) && !"MACHINE".equals(g.block)) by[result()] = -1; return e;             // the result comes from there, not from what was set in its register before
    }
    /** what comes back: a result that suits the type of the callee, and values that nobody should use in the registers that a call may change */
    private void answer(Log.Event e, Program.Fn g) {
        if (halt >= 0 && !log.events.isEmpty() && log.events.size() - 1 == halt && log.events.get(halt) == e) throw new Stop(); int k = ++answers; int[] gone = e.kind != Log.CALL ? new int[] { 0, 1, 14, 15 } : w.spRegister == 15 ? new int[] { 0, 1, 2, 3, 4, 5, 14 } : w.spRegister == 4 ? new int[] { 0, 1, 2, 3, 5, 6, 7 } : new int[] { 0, 1, 14, 15 };
        int real = -1; Program.Var back = null; if (g != null && g.returns != null && !g.returns.places().isEmpty()) { Program.Place q = g.returns.places().get(0); if (q.register() >= 0) { real = q.register(); back = g.returns; } }
        for (int x : gone) { long d = in.draw(k * 64L + x, 31); if (x == real) put(Nodes.RESULT, k, x, back, d); else if (x == result()) put(Nodes.RESULT, k, x, null, d); else put(Nodes.RESULT, k, x, null, d | 28); }
        if (e.kind == Log.CALL) for (int x = 0; x < 8; x++) putf(Nodes.FRESULT, k, x, x == 0 && real(g == null ? null : g.returns) ? g.returns : null, in.draw(k * 64L + 32 + x, 31)); c.cc = (int) (in.draw(k, 33) >>> 9) & 3; c.ck = Cpu.NOTHING;
        if (e.kind == Log.CALL && depth == 0) handed(e, g, k); if (depth == 0 && w.spRegister == 13 && !le && (in.draw(k, 61) & 3) != 0) served(e, k);
        e.after = c.r.clone(); e.fafter = Arrays.copyOf(c.vh, 16);
    }
    /** what the system or another program may have put into the control blocks and buffers that it was shown: only variables that the text has names for */
    private void served(Log.Event e, int k) {
        Set<Long> l = new TreeSet<>(); for (int i = -2; i < 6 && i < e.list.length; i++) { long v = i == -2 ? e.r[0] : i == -1 ? e.r[1] : e.list[i], a = v & 0x7fffffffL; if (w.kind(a) != World.IMAGE) a = v & 0xffffffL; if (w.kind(a) == World.IMAGE) l.add(a); } if (l.isEmpty()) return;
        for (Program.Var v : f.globals) for (Program.Place q : v.places()) { if (!q.space().equals("ram") || q.size() > 256) continue; boolean near = false; for (long a : l) if (q.at() >= a && q.at() < a + 256) near = true; long at = q.at(); int n = q.size(); if (!near || n <= 0 || f.in(at) || p.at.containsKey(at) || w.kind(at) != World.IMAGE || w.kind(at + n - 1) != World.IMAGE || (in.draw(at, 63 + k) & 1) == 0) continue; boolean own = true; for (int i = 0; i + 4 <= n; i += 4) { long x = World.word(c.m.bytes(at + i, 4), 0, 4) & 0x7fffffffL; if (x > 0x2000 && p.block(x) != null) own = false; } if (!own) continue;
            byte[] b = new byte[n]; for (int i = 0; i < n; ) { int z = n >= 4 && (n & 3) == 0 ? 4 : n == 2 ? 2 : 1; World.put(b, i, z, w.value(in.draw(k * 1000L + at + i, 59), v.type(), z, z)); i += z; } c.m.written(at, b, k); e.writes.add(new Log.Write(at, b)); }
    }
    /** variables of the frame whose address the callee got have another content afterwards */
    private void handed(Log.Event e, Program.Fn g, int k) {
        List<Long> l = new ArrayList<>(); if (w.spRegister == 13) { int n = g != null && !g.params.isEmpty() ? g.params.size() : 1; if (!le) n = 0; for (int i = 0; i < n && i < e.list.length; i++) l.add(c.wrap(e.list[i])); } else for (int i = 1; i < 6; i++) if ((passing() >> i & 1) != 0) { boolean in = false; if (g != null && !g.params.isEmpty()) { for (Program.Var v : g.params) for (Program.Place q : v.places()) if (q.register() == i) in = true; } else in = (e.fresh >> i & 1) != 0; if (in) l.add(e.r[i]); }
        for (long a : l) if (w.stack(a)) for (Program.Var v : f.vars) if (v.parameter() < 0 && v.places().size() == 1 && v.places().get(0).space().equals("stack") && v.places().get(0).at() == a - w.sp && a < w.sp) {
            int n = Math.min(v.length(), 64); if (n <= 0) continue; byte[] b = new byte[n]; for (int i = 0; i < n; ) { int z = n >= 8 && (n & 7) == 0 ? 8 : n >= 4 && (n & 3) == 0 ? 4 : 1; long h = in.draw(k * 1000L + i, 57); long y = real(v) ? number(h, v.length() == 4) >>> (v.length() == 4 ? 32 : 0) : z == slot ? w.parameter(in, v, h, 40 + k % 16) : w.value(h, v.type(), z, z); World.put(b, i, z, y); i += z; }
            c.m.written(a, b, k); e.writes.add(new Log.Write(a, b)); break;
        }
    }
    @Override public void branch(long pc, boolean taken, int kind, long a, int na, long b, int nb, int width, int relation, int mask) { if (depth == 0 && fuzz != null) fuzz.branch(this, pc, taken, kind, a, na, b, nb, width, relation, mask); }
    @Override public void jump(long pc, long target, int node) { if (depth == 0 && fuzz != null && node != 0) fuzz.jump(this, pc, target, node); }
}
