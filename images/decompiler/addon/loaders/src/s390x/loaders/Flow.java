package s390x.loaders;

import java.math.BigInteger;
import java.util.*;

import ghidra.app.util.*;
import ghidra.program.model.address.*;
import ghidra.program.model.lang.*;
import ghidra.program.model.listing.Program;
import ghidra.program.model.mem.*;
import ghidra.program.model.pcode.*;
import ghidra.util.task.TaskMonitor;

/**
 * Follows a program from its entries the way the machine would, with what is known of the registers and of saved registers in storage. A value is a
 * number, or "what register n held at the entry" plus a distance, or "what this load delivered" plus a distance. That is enough to know where
 * base-displacement branches lead, which branch is a return, whether BAL calls a subroutine or only jumps over data behind it, and what EX executes.
 * Nothing is written to the program here; {@link FlowAnalyzer} does that.
 */
final class Flow {
    /** base 0: a number; 1..16: register base-1 at the entry; LINK: the return address of the subroutine being followed; OWN+n: register n at its entry */
    record Val(int base, long off) {
        Val plus(long k) { return new Val(base, off + k); }
        boolean number() { return base == 0; }
    }
    record Cell(Val v, int size) {}
    /** storage with a known address that an instruction uses; size 0: only its address */
    record Ref(long to, int size, boolean write) {}
    static final int REG = 1, LINK = 17, TABLE = 18, LOADED = 19, RELATIVE = 20, HALF = 21, OWN = 30, FRESH = 1000;

    static final class State {
        final Val[] r = new Val[16], from = new Val[16]; final Map<Val, Cell> m = new HashMap<>();              // from: the storage that a register was loaded from
        Set<Long> list = Set.of();                                                                                            // the instructions that made register 1 the address of the parameter list
        State copy() { State s = new State(); s.list = list; System.arraycopy(r, 0, s.r, 0, 16); System.arraycopy(from, 0, s.from, 0, 16); s.m.putAll(m); return s; }
        /** keeps what both know; true when this lost something */
        boolean meet(State o) {
            boolean c = false; if (!list.containsAll(o.list)) { Set<Long> q = new TreeSet<>(list); q.addAll(o.list); list = q; c = true; }
            for (int k = 0; k < 16; k++) if (r[k] != null && !r[k].equals(o.r[k])) { r[k] = null; c = true; }
            for (int k = 0; k < 16; k++) if (from[k] != null && !from[k].equals(o.from[k])) { from[k] = null; c = true; }
            for (Iterator<Map.Entry<Val, Cell>> it = m.entrySet().iterator(); it.hasNext();) { Map.Entry<Val, Cell> e = it.next(); if (!e.getValue().equals(o.m.get(e.getKey()))) { it.remove(); c = true; } }
            return c;
        }
    }

    /** a routine: a program entry (link -1) or a subroutine reached by a branch and link inside the program */
    static final class Fn {
        final long entry; final int link; State in, out; final TreeMap<Long, State> at = new TreeMap<>(); final Map<Long, Integer> visits = new HashMap<>();
        boolean returns, leaves, running, opaque; long skip; final Map<Long, Fn> calls = new TreeMap<>(); final Set<Long> exits = new TreeSet<>(), outs = new TreeSet<>(), sites = new TreeSet<>(), opaqueCalls = new TreeSet<>(); final Map<Long, Set<Long>> succ = new TreeMap<>();
        Fn(long entry, int link) { this.entry = entry; this.link = link; }
    }

    final Program program; final Memory memory; final PseudoDisassembler decoder; final AddressSpace space; final boolean os; final int A; final TaskMonitor monitor;
    final TreeMap<Long, Fn> fns = new TreeMap<>(); final Map<Long, Map<String, Long>> context = new TreeMap<>(); final TreeSet<Long> jumps = new TreeSet<>(), bad = new TreeSet<>(), taken = new TreeSet<>(), literals = new TreeSet<>(), executed = new TreeSet<>(), escaped = new TreeSet<>();
    final Map<Long, Set<Long>> tables = new TreeMap<>(); final Map<Long, Long> machine = new TreeMap<>(); final Set<Long> stored = new HashSet<>(); final Map<Long, Val> argument = new TreeMap<>(); final Map<Long, Set<Ref>> refs = new TreeMap<>(); private final Map<Long, Long> reader = new HashMap<>(); final Map<Long, Long> inline = new TreeMap<>();
    /** declared: entries of functions; known: those that an earlier run has followed */
    final TreeSet<Long> declared = new TreeSet<>(); final Set<Long> known = new HashSet<>(); private final Deque<Long> entries = new ArrayDeque<>(); private final Map<Long, PseudoInstruction> cache = new HashMap<>(); private final Map<String, Integer> names = new HashMap<>();
    private final long oneAt;
    private final Map<Long, Integer> regAt = new HashMap<>(), wideAt = new HashMap<>(); private boolean again;

    Flow(Program p, boolean os, TaskMonitor monitor) {
        program = p; memory = p.getMemory(); decoder = new PseudoDisassembler(p); decoder.setRespectExecuteFlag(false); space = p.getAddressFactory().getDefaultAddressSpace(); this.os = os; A = p.getDefaultPointerSize(); this.monitor = monitor;
        oneAt = p.getRegister("r1").getAddress().getOffset();
        for (int k = 0; k < 16; k++) { regAt.put(p.getRegister("r" + k).getAddress().getOffset(), k); Register g = p.getRegister("r" + k + "g"); if (g != null) wideAt.put(g.getAddress().getOffset(), k); }
    }

    static Val number(long v) { return new Val(0, v); }
    Address address(long a) { return space.getAddress(a); }
    boolean inProgram(long a) { if (a < 0 || A == 4 && a > 0x7fffffffL) return false; MemoryBlock b = memory.getBlock(address(a)); return b != null && b.isInitialized() && b.isLoaded(); }
    byte[] bytes(long a, int n) { byte[] b = new byte[n]; try { return memory.getBytes(address(a), b) == n || n == 6 && inProgram(a) ? b : null; } catch (Exception e) { try { return n == 6 && memory.getBytes(address(a), b, 0, 2) == 2 ? b : null; } catch (Exception f) { return null; } } }

    /** everything that can be reached from these entries; again when a word taken for a constant turns out to be written */
    void run(Collection<Long> from) throws Exception {
        declared.addAll(from); if (xplink()) descriptors();
        for (int round = 0; round < 6; round++) {
            again = false; fns.clear(); context.clear(); jumps.clear(); bad.clear(); tables.clear(); machine.clear(); argument.clear(); literals.clear(); taken.clear(); executed.clear(); refs.clear(); reader.clear(); inline.clear(); escaped.clear(); lists.clear(); listUses.clear(); entries.clear(); entries.addAll(from);
            while (!entries.isEmpty()) {
                monitor.checkCancelled(); long e = entries.pop(); if (fns.containsKey(e) && fns.get(e).link < 0) continue;
                Fn f = new Fn(e, -1); f.in = new State(); for (int k = 0; k < 16; k++) f.in.r[k] = new Val(REG + k, 0); if (os) f.in.r[15] = number(e); if (env.get(e) != null) f.in.r[5] = number(env.get(e)); fns.put(e, f); follow(f);
            }
            if (xplink()) for (Fn f : fns.values()) if (f.link < 0 && env.get(f.entry) != null && !f.in.r[5].number()) { again = true; break; }
            if (!again) break;
        }
    }

    /** XPLINK: the environment (register 5) of each function, from the descriptors in the static area and from the calls; null where it is not always the same */
    final Map<Long, Long> env = new HashMap<>();
    private void environment(long fn, long e) { if (!env.containsKey(fn)) env.put(fn, e); else if (env.get(fn) != null && env.get(fn) != e) env.put(fn, null); }
    private void descriptors() {
        for (String s : program.getOptions("s390x").getString("Environments", "").split(" ")) { int k = s.indexOf(':'); if (k > 0) environment(Long.parseLong(s.substring(0, k), 16), Long.parseLong(s.substring(k + 1), 16)); }
        for (MemoryBlock m : memory.getBlocks()) {
            if (!m.isInitialized() || !m.isLoaded() || m.isExecute() || !m.isWrite() || m.getSize() > 1 << 26) continue; byte[] b = new byte[(int) m.getSize()]; try { m.getBytes(m.getStart(), b); } catch (Exception e) { continue; }
            for (int k = 0; k + 2 * A <= b.length; k += A) {
                long e = 0, c = 0; for (int j = 0; j < A; j++) { e = e << 8 | b[k + j] & 255; c = c << 8 | b[k + A + j] & 255; } if (c == 0 || e == 0 || !declared.contains(c)) continue;
                MemoryBlock x = memory.getBlock(address(e & (A == 4 ? 0x7fffffffL : -1L))); if (x != null && !x.isExecute() && x.isWrite()) environment(c, e);
            }
        }
        // the start of a C program names main and the place of its static area: X'0400000100000000', main, another function, the distance
        long whole = Long.parseLong(program.getOptions("s390x").getString("Static area", "0"), 16);
        if (A == 8 && whole != 0) for (MemoryBlock m : memory.getBlocks()) {
            if (!m.isInitialized() || !m.isLoaded() || !m.isExecute() || m.getSize() > 1 << 28) continue; byte[] b = new byte[(int) m.getSize()]; try { m.getBytes(m.getStart(), b); } catch (Exception e) { continue; }
            for (int k = 0; k + 32 <= b.length; k += 8) if (b[k] == 4 && b[k + 3] == 1 && ZosUtil.u32(b, k) == 0x04000001L && ZosUtil.u32(b, k + 4) == 0) { long to = ZosUtil.u32(b, k + 8) << 32 | ZosUtil.u32(b, k + 12), d = ZosUtil.u32(b, k + 24) << 32 | ZosUtil.u32(b, k + 28); if (declared.contains(to) && !env.containsKey(to) && d >= 0 && memory.contains(address(whole + d))) env.put(to, whole + d); }
        }
        // all functions of a compile unit have the same static area; main and static functions have no descriptor of their own
        Map<Long, Set<Long>> of = new HashMap<>(); List<LeEntries.Entry> all = LeEntries.find(program); for (LeEntries.Entry x : all) if (x.unit() != 0 && env.get(x.at()) != null) of.computeIfAbsent(x.unit(), k -> new HashSet<>()).add(env.get(x.at()));
        for (LeEntries.Entry x : all) if (x.unit() != 0 && !env.containsKey(x.at()) && of.getOrDefault(x.unit(), Set.of()).size() == 1) env.put(x.at(), of.get(x.unit()).iterator().next());
        // a unit without any descriptor (main and what only main calls) says itself where its static area is; believed where the other units say the truth
        long area = Long.parseLong(program.getOptions("s390x").getString("Static area", "0"), 16); if (area == 0) return; boolean good = true;
        for (LeEntries.Entry x : all) { Set<Long> q = of.get(x.unit()); if (x.area() >= 0 && q != null && q.size() == 1) good &= q.iterator().next() == area + x.area(); }
        if (good) for (LeEntries.Entry x : all) if (x.area() >= 0 && !env.containsKey(x.at()) && memory.contains(address(area + x.area()))) env.put(x.at(), area + x.area());
    }

    private void push(Fn f, Deque<Long> work, long a, State s) {
        if (a != f.entry || !f.at.isEmpty()) f.succ.computeIfAbsent(here, k -> new TreeSet<>()).add(a);
        State old = f.at.get(a);
        if (old == null) { if (!inProgram(a)) { bad.add(a); return; } f.at.put(a, s.copy()); work.add(a); }
        else if (lost(old, s) && f.visits.merge(a, 1, Integer::sum) < 200) work.add(a);
    }

    private boolean lost(State old, State s) {
        Val[] before = old.r.clone(); if (!old.meet(s)) return false;
        for (int k = 0; k < 16; k++) if (old.r[k] == null) { escape(before[k]); escape(s.r[k]); } return true;
    }
    void escape(Val v) { if (v != null && v.number() && inProgram(v.off & (A == 4 ? 0x7fffffffL : -1L))) escaped.add(v.off & (A == 4 ? 0x7fffffffL : -1L)); }

    private void follow(Fn f) throws Exception {
        if (f.running) return;
        f.running = true; f.at.clear(); f.visits.clear(); f.exits.clear(); f.outs.clear(); f.calls.clear(); f.succ.clear(); f.opaqueCalls.clear(); f.out = null; f.returns = f.leaves = false; Deque<Long> work = new ArrayDeque<>(); push(f, work, f.entry, f.in);
        while (!work.isEmpty()) { monitor.checkCancelled(); long a = work.pop(); step(f, work, a, f.at.get(a).copy()); }
        f.running = false;
    }

    // ---------------------------------------------------------------- one instruction
    PseudoInstruction decode(long a, Map<String, Long> c) {
        PseudoInstruction i = c.isEmpty() ? cache.get(a) : null; if (i != null) return i;
        try {
            PseudoDisassemblerContext x = new PseudoDisassemblerContext(program.getProgramContext()); Address ad = address(a); RegisterValue v = new RegisterValue(program.getLanguage().getContextBaseRegister(), BigInteger.ZERO);
            for (Map.Entry<String, Long> e : c.entrySet()) v = v.combineValues(new RegisterValue(program.getRegister(e.getKey()), BigInteger.valueOf(e.getValue())));
            x.setFutureRegisterValue(ad, v); x.flowStart(ad); MemBuffer m = new DumbMemBufferImpl(memory, ad);  // a value set after the start of a flow counts for the next instruction only
            i = new PseudoInstruction(program, ad, program.getLanguage().parse(m, x, false), m, x);
        } catch (Exception e) { return null; }
        if (i != null && c.isEmpty()) cache.put(a, i);
        return i;
    }

    private Map<Long, Val> temps; private State s; private long here; private boolean weak; private int loads; private Val loadedFrom;
    private Val fresh(String what) { return new Val(names.computeIfAbsent(what, k -> FRESH + names.size()), 0); }

    /** registers of the language that only hold values inside one instruction: the operands of machine functions and the address of STM and LM */
    private boolean one(Varnode v) { return v.isRegister() && v.getOffset() < oneAt + A && v.getOffset() + v.getSize() > oneAt; }
    private static boolean scratch(long r) { return r >= 0x500 && r < 0x580 || r == 0x2e0; }

    private Val value(Varnode v) {
        if (v.isConstant()) return number(v.getSize() >= 8 ? v.getOffset() : v.getOffset() << 64 - 8 * v.getSize() >> 64 - 8 * v.getSize());
        if (v.isUnique()) return temps.get(v.getOffset());
        if (v.isRegister() && scratch(v.getOffset())) return temps.get(-v.getOffset());
        if (v.isRegister()) { Integer k = v.getSize() == A ? regAt.get(v.getOffset()) : null; if (k == null && v.getSize() == 8) k = wideAt.get(v.getOffset()); return k == null ? null : s.r[k]; }
        if (v.isAddress()) return load(number(v.getOffset()), v.getSize());
        return null;
    }

    private void assign(Varnode o, Val v) {
        if (o.isUnique()) { if (weak || v == null) temps.remove(o.getOffset()); else temps.put(o.getOffset(), v); return; }
        if (o.isRegister() && scratch(o.getOffset())) { if (v == null) temps.remove(-o.getOffset()); else temps.put(-o.getOffset(), v); return; }
        if (o.isRegister()) {
            Integer k = o.getSize() == A ? regAt.get(o.getOffset()) : null; if (k == null && o.getSize() == 8) k = wideAt.get(o.getOffset());
            if (k != null) { s.r[k] = weak && !Objects.equals(s.r[k], v) ? null : v; s.from[k] = null; return; }
            for (int n = 0; n < 16; n++) { Register g = program.getRegister("r" + n); long a = g.getAddress().getOffset(); if (o.getOffset() < a + A && a < o.getOffset() + o.getSize() && o.getSize() <= 16) s.r[n] = null; }
            return;
        }
        if (o.isAddress()) store(number(o.getOffset()), o.getSize(), v);
    }

    private void refer(Val a, long size, boolean write) { if (a != null && a.number()) { long t = a.off & (A == 4 ? 0x7fffffffL : -1L); if (inProgram(t)) refs.computeIfAbsent(here, k -> new LinkedHashSet<>()).add(new Ref(t, (int) Math.min(size, 0x10000), write)); } }

    private Val load(Val a, int size) {
        refer(a, size, false);
        if (a == null) return size == A ? fresh(here + "/" + loads++) : null;
        if (a.number() && A == 4) a = number(a.off & 0x7fffffffL);
        Cell c = s.m.get(a); if (c != null && c.size == size) return c.v;
        if (a.base == TABLE && size == A) return new Val(LOADED, a.off); if (a.base == TABLE && size == 4) return new Val(HALF, a.off);
        if (a.number() && size == A && inProgram(a.off)) { literals.add(a.off); if (!written(a.off)) { byte[] b = bytes(a.off, size); if (b != null) { long v = 0; for (byte x : b) v = v << 8 | x & 255; return number(size == 4 ? (int) v : v); } } }
        return size >= A ? fresh(here + "/" + loads++) : null;
    }

    private void store(Val a, int size, Val v) {
        if (size >= A) escape(v);
        if (a == null) return;
        if (a.number() && A == 4) a = number(a.off & 0x7fffffffL);
        if (a.number()) { refer(a, size, true); wrote(a.off, size); }
        for (int k = -15; k < size; k++) { Val q = a.plus(k); Cell c = s.m.get(q); if (c != null && k + c.size > 0) s.m.remove(q); }
        if (v != null && size >= A && !weak && a.base != TABLE) s.m.put(a, new Cell(v, size));
    }

    /** words that the loader relocated, and storage behind an address that is written with a length that is not known */
    private Set<Long> relocated; private final Set<Long> perhaps = new HashSet<>();
    private boolean isRelocated(long a) { if (relocated == null) { relocated = new HashSet<>(); for (var it = program.getRelocationTable().getRelocations(); it.hasNext();) relocated.add(it.next().getAddress().getOffset()); } return relocated.contains(a); }
    /** whether the program may change this word: an address constant only where a store names it */
    boolean written(long a) { return stored.contains(a) || perhaps.contains(a) && !isRelocated(a); }
    boolean perhaps(long a) { return perhaps.contains(a); }
    private void guess(long a) { for (long k = 0; k < 256; k++) if (perhaps.add(a + k) && literals.contains(a + k) && !isRelocated(a + k)) again = true; }
    private void wrote(long a, long size) { for (long k = -3; k < Math.min(size, 4096); k++) if (stored.add(a + k) && literals.contains(a + k)) again = true; }

    private Val add(Val a, Val b, int sign) {
        if (a != null && b != null && sign > 0 && b.number() && b.off != 0 && (a.base == LOADED || a.base == HALF) && inProgram(b.off & (A == 4 ? 0x7fffffffL : -1L))) { relative.add(new long[] { a.off, b.off, a.base == HALF ? 4 : A }); return new Val(RELATIVE, (long) (relative.size() - 1) << 32); }
        if (a != null && b != null && sign > 0 && b.number() && a.base == RELATIVE) { long[] q = relative.get((int) (a.off >> 32)); relative.add(new long[] { q[0], q[1] + b.off, q[2] }); return new Val(RELATIVE, (long) (relative.size() - 1) << 32); }
        if (b != null && b.number()) { if (a == null) return sign > 0 && inProgram(b.off) ? new Val(TABLE, b.off) : null; if (a.number()) return wrap(a.off + sign * b.off); if (a.base >= FRESH && sign > 0 && inProgram(b.off)) return new Val(TABLE, b.off); return a.plus(sign * b.off); }
        if (a != null && a.number() && sign > 0) return add(b, a, 1);
        if (a != null && a.base == TABLE && b == null && sign > 0) return a;
        if (b != null && b.base == TABLE && a == null && sign > 0) return b;
        return sign < 0 && a != null && b != null && a.base == b.base && a.base < TABLE ? number(a.off - b.off) : null;
    }
    /** branches through tables of addresses or distances: the decompiler reads these itself, with the value for each place */
    final Set<Long> plain = new HashSet<>();
    /** tables of distances: {the table, what the distances count from, bytes of an entry} */
    private final List<long[]> relative = new ArrayList<>();
    /** how many entries a branch table has, from the comparison in front of the branch; 0: not known */
    private int entriesOf(Fn f, long a) {
        int k = 0; for (long q : f.at.headMap(a, false).descendingKeySet()) {
            byte[] b = bytes(q, 6); if (b == null || k++ > 14 || a - q > 96) return 0; int op = b[0] & 255, low = b[1] & 15; long n = -1;
            if (op == 0xC2 && (low == 15 || low == 14)) n = (b[2] & 255L) << 24 | (b[3] & 255) << 16 | (b[4] & 255) << 8 | b[5] & 255; else if (op == 0xEC && ((b[5] & 255) == 0x7F || (b[5] & 255) == 0x7D)) n = b[4] & 255;
            if (n >= 0) return n < 4096 ? (int) n + 1 : 0;
        }
        return 0;
    }
    private void distances(Fn f, long a, long[] q, List<Long> to) {
        Set<Long> t = new TreeSet<>(); int n = entriesOf(f, a), w = (int) q[2]; Long end = declared.higher(f.entry); if (!declared.contains(f.entry)) end = null;
        for (int k = 0; k < (n > 0 ? n : 512); k++) {
            byte[] b = bytes(q[0] + (long) k * w, w); if (b == null) break; long d = 0; for (byte x : b) d = d << 8 | x & 255; if (w == 4) d = (int) d; long at = q[1] + d & (A == 4 ? 0x7fffffffL : -1L);
            if ((at & 1) != 0 || at < f.entry || end != null && at >= end || !inProgram(at)) { if (n > 0) t.clear(); break; } t.add(at);
        }
        if (!t.isEmpty()) { tables.put(a, t); plain.add(a); to.addAll(t); if (n > 0) sizes.put(a, n); }
    }
    /** entries of the tables of distances whose end is known */
    final Map<Long, Integer> sizes = new TreeMap<>();
    private Val wrap(long v) { return number(A == 4 ? (int) v : v); }

    /** EX and EXRL: what they execute, as the context fields that the language needs */
    private void executed(long a, byte[] b, Map<String, Long> c) {
        Val t;
        if ((b[0] & 255) == 0x44) { int x = b[1] & 15, y = b[2] >> 4 & 15; t = number((b[2] & 15) << 8 | b[3] & 255); if (x != 0) t = add(s.r[x], t, 1); if (y != 0) t = t == null || s.r[y] == null ? null : t.number() || s.r[y].number() ? add(t, s.r[y], 1) : null; }
        else t = number(a + 2L * ((b[2] & 255) << 24 | (b[3] & 255) << 16 | (b[4] & 255) << 8 | b[5] & 255));
        if (t == null || !t.number()) return;
        long at = t.off & (A == 4 ? 0x7fffffffL : -1L); byte[] x = inProgram(at) ? bytes(at, 6) : null; if (x == null) return;
        long w1 = (x[2] & 255) << 8 | x[3] & 255, w2 = (x[4] & 255) << 8 | x[5] & 255, d = (w1 & 0xfff) - (w2 & 0xfff) - 1;
        c.put("c_exec", 1L); c.put("c_target", at); c.put("x_op", (long) (x[0] & 255)); c.put("x_l", (long) (x[1] & 255)); c.put("x_b1", w1 >> 12); c.put("x_d1", w1 & 0xfff); c.put("x_b2", w2 >> 12); c.put("x_d2", w2 & 0xfff);
        c.put("c_ph", w1 >> 12 != w2 >> 12 ? 2L : d == -1 ? 5L : d == 0 ? 3L : d > 0 && d < 256 ? 4L : 2L); executed.add(at);
    }

    /** "go on where the processor stopped", behind an instruction whose machine function always does everything: this branch is never taken */
    private boolean resumes(long a, byte[] b, long to) {
        if (to != a - 4 || (b[0] & 0xff) != 0xA7 || b[1] != 0x14) return false; byte[] p = bytes(to, 2);
        return p != null && (p[0] & 0xff) == 0xB2 && (p[1] == 0x5E || p[1] == 0x55 || p[1] == 0x5D);
    }

    private boolean zero(int r, long mask) { return s.r[r] != null && s.r[r].number() && (s.r[r].off & mask & (A == 4 ? 0x7fffffffL : -1L)) == 0; }

    /** functions of compiled programs with standard linkage and the sizes of their stack frames; the static area that they find through register 12 */
    private Map<Long, Integer> frames; private long statics; private final Map<Long, Long> behind = new HashMap<>();     // behind the first branch: where a function calls itself
    Map<Long, Integer> frames() {
        if (frames == null) { frames = new HashMap<>(); if (os) { for (LeEntries.Entry e : LeEntries.find(program)) if (e.frame() > 0) { frames.put(e.at(), e.frame()); byte[] b = bytes(e.at(), 4); behind.put(e.at() + ((b[2] & 15) << 8 | b[3] & 255), e.at()); } statics = Long.parseLong(program.getOptions("s390x").getString("Static area", "0"), 16); } }
        return frames;
    }
    /** what the prolog and the epilog do with the chain of stack frames, and the test for the end of the stack in front of its branch */
    private void frame(Fn f, long a, byte[] b, int op, Map<String, Long> c, int size) {
        if (op == 0xA7 && (b[1] & 255) == 0x24 || op == 0x47 && (b[1] & 255) == 0x20) { byte[] p = bytes(a - 4, 4); if (p != null && (p[0] & 255) == 0x55 && p[2] == (byte) 0xC3 && p[3] == 0x14) { c.put("c_known", 1L); c.put("c_exec", 1L); } return; }
        if (op != 0x58 && op != 0x50 || (b[1] & 15) != 0) return; int base = b[2] >> 4 & 15, d = (b[2] & 15) << 8 | b[3] & 255; Val sp = f.in.r[13], x = s.r[base]; if (x == null || sp == null) return;
        boolean outer = x.equals(sp), own = x.equals(sp.plus(-size));
        if (op == 0x58 && base == 13 && outer && d == 76) { c.put("c_known", 1L); c.put("c_target", -size & 0xffffffffL); }
        else if (op == 0x58 && base == 13 && own && d == 4) { c.put("c_known", 1L); c.put("c_target", (long) size); }
        else if (op == 0x50 && own && d == 4 && sp.equals(s.r[b[1] >> 4 & 15])) c.put("c_known", 1L);
        else if (op == 0x58 && base == 12 && d == 500 && statics != 0 && x.equals(f.in.r[12])) { c.put("c_known", 1L); c.put("c_exec", 1L); c.put("c_target", statics); }
    }
    /** calls of a function by where register 1 points: {at the place in the stack frame where compilers build the list, somewhere else} */
    final Map<Long, int[]> lists = new TreeMap<>(); static final int LIST = 152;
    private void list(Fn f, long to, Map<String, Long> c) {
        Val r = s.r[1], sp = s.r[13]; for (long q : s.list) listUses.computeIfAbsent(q, k -> new TreeSet<>()).add(to);
        long d = inFrame(f, r); if (d > LIST) c.put("c_dist", (d - LIST) / 4);
        if (to != -1 && r != null && sp != null && (d >= LIST || !frames().containsKey(to) || !frames().containsKey(f.entry))) lists.computeIfAbsent(to, k -> new int[2])[d >= LIST ? 0 : 1]++;
    }
    /** the place in its stack frame where a compiled function builds a parameter list, 0 for another address */
    private long inFrame(Fn f, Val r) {
        Val sp = s.r[13]; if (r == null || sp == null || r.base != sp.base || f.link >= 0 || !frames().containsKey(f.entry)) return 0;
        long d = r.off - sp.off; return d >= LIST && (d - LIST) % 4 == 0 && d - LIST < 1 << 14 && d < frames().get(f.entry) ? d : 0;
    }

    /** what the address that a "LA 1,152(,13)" makes is used for: the functions called with it, -1 a call through a pointer, -2 anything else */
    final Map<Long, Set<Long>> listUses = new TreeMap<>();

    private void step(Fn f, Deque<Long> work, long a, State st) throws Exception {
        byte[] b = bytes(a, 6); if (b == null) { bad.add(a); return; }
        int op = b[0] & 255, len = op < 0x40 ? 2 : op < 0xC0 ? 4 : 6; long next = a + len; Map<String, Long> c = new HashMap<>(); s = st; here = a; if (Objects.equals(reader.put(a, f.entry), f.entry)) refs.remove(a); weak = false; loads = 0; loadedFrom = null; temps = new HashMap<>();
        if (op == 0x44 || op == 0xC6 && (b[1] & 15) == 0) executed(a, b, c);
        if (op == 0xB2 && (b[1] == 0x5E || b[1] == 0x55 || b[1] == 0x5D) && zero(0, 0xff) && (b[1] != 0x5E || zero(b[3] >> 4 & 15, -1L))) c.put("c_known", 1L);
        if (f.link < 0 && frames().containsKey(f.entry)) frame(f, a, b, op, c, frames.get(f.entry));
        PseudoInstruction i = decode(a, c); if (i == null || op == 0) { bad.add(a); return; }
        boolean falls = true; int link = b[1] >> 4 & 15; List<Long> to = new ArrayList<>(); Fn back = null; Object[] call = null;
        for (PcodeOp o : i.getPcode()) {
            Varnode x = o.getNumInputs() > 0 ? o.getInput(0) : null, y = o.getNumInputs() > 1 ? o.getInput(1) : null, out = o.getOutput(); Val v = null;
            if (!s.list.isEmpty()) { for (Varnode z : o.getInputs()) if (one(z)) for (long q : s.list) listUses.computeIfAbsent(q, k -> new TreeSet<>()).add(-2L); if (out != null && one(out)) s.list = Set.of(); }
            switch (o.getOpcode()) {
                case PcodeOp.CBRANCH: if (x.isConstant()) weak = true; else if (!resumes(a, b, x.getOffset())) to.add(x.getOffset()); continue;
                case PcodeOp.BRANCH: if (x.isConstant()) weak = true; else { to.add(x.getOffset()); falls &= weak; } continue;
                case PcodeOp.BRANCHIND: case PcodeOp.RETURN: leave(f, a, value(x), o.getOpcode() == PcodeOp.RETURN, c, to); falls &= weak; continue;
                case PcodeOp.CALL:
                    if (Machine.is(x.getOffset())) { falls &= machine(a, x.getOffset()); continue; }
                    call = new Object[] { number(x.getOffset()), true }; continue;
                case PcodeOp.CALLIND: call = new Object[] { value(x), false }; continue;
                case PcodeOp.STORE: store(value(y), o.getInput(2).getSize(), value(o.getInput(2))); continue;
                case PcodeOp.LOAD: loadedFrom = value(y); v = load(loadedFrom, out.getSize()); break;
                case PcodeOp.COPY: case PcodeOp.INT_ZEXT: case PcodeOp.INT_SEXT: v = value(x); if (v != null && v.number() && o.getOpcode() == PcodeOp.INT_ZEXT && x.getSize() < 8) v = number(v.off & (1L << 8 * x.getSize()) - 1); break;
                case PcodeOp.SUBPIECE: v = y.getOffset() == 0 && out.getSize() >= A ? value(x) : null; break;
                case PcodeOp.INT_ADD: v = out.getSize() >= A ? add(value(x), value(y), 1) : null; break;
                case PcodeOp.INT_SUB: v = out.getSize() >= A ? add(value(x), value(y), -1) : null; break;
                case PcodeOp.INT_AND: { Val p = value(x), q = value(y); if (p != null && p.number() && q != null && !q.number()) { Val z = p; p = q; q = z; } v = p == null || q == null || !q.number() ? null : p.number() ? number(p.off & q.off) : (q.off & 0xffffff) == 0xffffff ? p : null; break; }
                case PcodeOp.INT_OR: { Val p = value(x), q = value(y); v = p != null && q != null && p.number() && q.number() ? number(p.off | q.off) : null; break; }
                case PcodeOp.INT_MULT: { Val p = value(x), q = value(y); v = p != null && q != null && p.number() && q.number() ? wrap(p.off * q.off) : null; break; }
                case PcodeOp.INT_LEFT: { Val p = value(x), q = value(y); v = p != null && q != null && p.number() && q.number() && q.off < 64 ? wrap(p.off << q.off) : null; break; }
                default:
            }
            if (out != null) assign(out, v);
        }
        if ((op == 0x41 || op == 0xC0 && (b[1] & 15) == 0 || op == 0xE3 && (b[5] & 255) == 0x71) && s.r[link] != null && s.r[link].number()) { taken.add(s.r[link].off & (A == 4 ? 0x7fffffffL : -1L)); refer(s.r[link], 0, false); }
        if (op == 0x41 && link == 1 && inFrame(f, s.r[1]) > 0) s.list = Set.of(a);
        if ((op == 0x58 || op == 0xE3 && (b[5] & 255) == 0x58) && loadedFrom != null) s.from[link] = loadedFrom;
        if (call != null) { falls = false; call(f, work, a, next, link, (Val) call[0], (Boolean) call[1], c); }
        if (c.isEmpty()) context.remove(a); else context.put(a, c);
        State end = s; for (long t : to) push(f, work, t, end); if (falls) push(f, work, next, end);
    }

    /** a branch to an address in a register: the way back, a known place, or a table */
    private void leave(Fn f, long a, Val v, boolean isReturn, Map<String, Long> c, List<Long> to) {
        if (v != null && v.base == LINK) { c.put("c_ret", 1L); f.returns = true; f.skip = v.off; f.exits.add(a); if (f.out == null) f.out = s.copy(); else f.out.meet(s); return; }
        if (v != null && v.number() && inProgram(v.off & (A == 4 ? 0x7fffffffL : -1L))) { long t = v.off & (A == 4 ? 0x7ffffffeL : -2L); c.put("c_known", 1L); c.put("c_target", t); to.add(t); return; }
        if (v != null && v.base == REG + (os || A == 4 ? 14 : program.getCompilerSpec().getCompilerSpecID().toString().contains("xplink") ? 7 : 14)) { c.put("c_ret", 1L); f.leaves = true; f.outs.add(a); return; }
        if (v != null && v.base == RELATIVE) { distances(f, a, relative.get((int) (v.off >> 32)), to); if (tables.containsKey(a)) return; }
        if (v != null && (v.base == TABLE || v.base == LOADED)) {
            Set<Long> t = new TreeSet<>();
            for (int k = 0; k < 512; k++) {
                byte[] b = bytes(v.off + (long) k * (v.base == TABLE ? 4 : A), v.base == TABLE ? 4 : A); if (b == null) break;
                if (v.base == TABLE) { int w = (b[0] & 255) << 8 | b[1] & 255; if ((w & 0xfff0) == 0x47F0 || w == 0xA7F4) t.add(v.off + 4L * k); else if (k > 0) break; }
                else { long w = 0; for (byte x : b) w = w << 8 | x & 255; w &= A == 4 ? 0x7fffffffL : -1L; if ((w & 1) != 0 || w == 0 || !inProgram(w)) break; t.add(w); }
            }
            if (!t.isEmpty()) { tables.put(a, t); if (v.base == LOADED) plain.add(a); to.addAll(t); return; }
        }
        if (isReturn) { f.leaves = true; f.outs.add(a); }
    }

    /** a machine function; false when it does not come back */
    private boolean machine(long a, long t) {
        machine.put(a, t); boolean svc = Machine.isService(t); String kinds = svc ? "" : Machine.kinds(t); Val[] q = new Val[7];
        for (int k = 1; k <= Math.min(6, kinds.length()); k++) q[k] = value(program_("q" + k));
        for (int k = 1; k <= Math.min(6, kinds.length()); k++) if (kinds.charAt(k - 1) == 's') refer(q[k], 0, false); else if (kinds.charAt(k - 1) == 'p') { int n = kinds.startsWith("ppn") && k < 3 ? 3 : k + 1; Val l = n <= 6 && n <= kinds.length() && kinds.charAt(n - 1) == 'n' ? q[n] : null; refer(q[k], l != null && l.number() ? l.off : 0, k == 1 && !Machine.name(t).contains("compare") && !Machine.name(t).equals("memcmp")); }
        Val q1 = value(program_("q1")), q3 = value(program_("q3")), q2 = value(program_("q2"));
        if (!svc && q1 != null && q1.number() && !kinds.startsWith("n")) { String n = Machine.name(t); if (!n.startsWith("compare") && !n.equals("memcmp") && !n.equals("any_bit") && !n.equals("translate_test") && !n.equals("packed_compare") && !n.equals("search_char") && !n.equals("execute") && !n.equals("strlen") && !n.equals("strcmp")) { Val l = n.startsWith("mem") || n.equals("copy_left") || n.startsWith("move_") && !n.equals("move_with_offset") ? q3 : n.startsWith("pack") || n.startsWith("unpack") || n.startsWith("translate") || n.startsWith("edit") || n.equals("copy_padded") || n.equals("move_with_offset") ? q2 : null; long w = q1.off & (A == 4 ? 0x7fffffffL : -1L); if (l != null && l.number()) wrote(w, l.off); else guess(w); } }
        if (svc) { argument.put(a, s.r[1]); escape(s.r[0]); escape(s.r[1]); refer(s.r[1], 0, false); refer(s.r[0], 0, false); if (Machine.endsProgram(t)) return false; for (int k : new int[] { 0, 1, 15 }) s.r[k] = fresh(a + "r" + k); s.r[14] = null; }
        return true;
    }
    private Varnode program_(String r) { Register g = program.getRegister(r); return new Varnode(g.getAddress(), g.getMinimumByteSize()) { @Override public boolean isRegister() { return true; } }; }

    // ---------------------------------------------------------------- calls
    private void opaque() { escape(s.r[0]); escape(s.r[1]); for (int k : os || A == 4 && !xplink() ? new int[] { 0, 1, 14, 15 } : xplink() ? new int[] { 0, 1, 2, 3, 5, 6, 7 } : new int[] { 0, 1, 2, 3, 4, 5, 14 }) s.r[k] = k == 1 || k == 15 ? fresh(here + "r" + k) : null; }
    private boolean xplink() { return program.getCompilerSpec().getCompilerSpecID().toString().contains("xplink"); }

    private void call(Fn f, Deque<Long> work, long a, long next, int link, Val v, boolean direct, Map<String, Long> c) throws Exception {
        if (os && normalCall(a, link)) { long d = dcb(); if (d >= 0) { service(f, work, a, next, d, c); return; } }
        refer(s.r[1], 0, false); if (v != null && v.number() && last(v.off & (A == 4 ? 0x7ffffffeL : -2L))) { long q = v.off & (A == 4 ? 0x7ffffffeL : -2L); f.opaqueCalls.add(a); if (!frames().isEmpty()) list(f, q, c); if (!direct) { c.put("c_known", 1L); c.put("c_target", q); } if (inProgram(q) && !fns.containsKey(q) && !known.contains(q)) entries.add(q); return; }
        long t = v == null || !v.number() ? -1 : v.off & (A == 4 ? 0x7ffffffeL : -2L); State caller = s; if (!frames().isEmpty() && behind.containsKey(t)) { t = behind.get(t); direct = false; } jumps.remove(a); f.calls.remove(a); f.opaqueCalls.add(a); if (!frames().isEmpty()) list(f, t < 0 || memory.getBlock(address(t)) == null ? -1 : t, c);
        if (t < 0 || memory.getBlock(address(t)) == null) { if (v != null && v.base == LOADED) entriesFrom(v.off); opaque(); push(f, work, next, caller); return; }
        if (!direct) { c.put("c_known", 1L); c.put("c_target", t); } 
        if (xplink() && s.r[5] != null && s.r[5].number()) environment(t, s.r[5].off);
        if (!inProgram(t)) { opaque(); push(f, work, next, caller); return; }
        if (t == next) { f.opaqueCalls.remove(a); jumps.add(a); push(f, work, next, caller); return; }
        boolean normal = link == (xplink() ? 7 : 14);
        if (declared.contains(t) || normal && (!os || number(t).equals(s.r[15]) || s.r[15] != null && s.r[15].number() && (s.r[15].off & 0x7ffffffeL) == t)) { if (!fns.containsKey(t) && !known.contains(t)) entries.add(t); opaque(); push(f, work, next, caller); return; }
        if (passed.contains(t << 4 | link)) { over(f, work, a, next, t, caller); return; }
        Fn g = fns.get(t);
        if (g != null && g.link < 0) { opaque(); push(f, work, next, caller); return; }
        if (g != null && g.link != link) { g.opaque = true; for (int k = 0; k < 16; k++) if (k != 13) caller.r[k] = null; push(f, work, next, caller); return; }
        State in = caller.copy(); in.r[link] = new Val(LINK, 0); boolean run = g == null; long save = here;
        for (int k = 0; k < 16; k++) if (in.r[k] == null || in.r[k].base >= OWN && in.r[k].base < FRESH || in.r[k].base == LINK && k != link) in.r[k] = new Val(OWN + k, 0);
        if (g == null) { g = new Fn(t, link); g.in = in; fns.put(t, g); } else { run = g.in.meet(in); for (int k = 0; k < 16; k++) if (g.in.r[k] == null) g.in.r[k] = new Val(OWN + k, 0); }
        if (run && !g.running) { follow(g); s = caller; here = save; }
        if (g.running && g.out == null) { g.opaque = true; for (int k = 0; k < 16; k++) if (k != 13 && k != 12) caller.r[k] = null; g.sites.add(a); f.calls.put(a, g); push(f, work, next, caller); return; }
        if (!g.returns) { fns.remove(t); passed.add(t << 4 | link); over(f, work, a, next, t, caller); return; }
        f.opaqueCalls.remove(a);
        g.sites.add(a); f.calls.put(a, g); if (g.leaves) f.leaves = true;
        for (int k = 0; k < 16; k++) { Val e = g.in.r[k], q = g.out.r[k]; if (e.equals(q)) continue; caller.r[k] = q == null || q.base >= OWN && q.base < FRESH ? null : q.base == LINK ? number(next + q.off) : q; }
        for (Map.Entry<Val, Cell> e : g.in.m.entrySet()) if (!e.getValue().equals(g.out.m.get(e.getKey()))) caller.m.remove(e.getKey());
        for (Map.Entry<Val, Cell> e : g.out.m.entrySet()) if (!e.getValue().equals(g.in.m.get(e.getKey()))) { int w = e.getKey().base, q = e.getValue().v.base; if ((w < OWN || w >= FRESH) && (q < LINK || q >= FRESH)) caller.m.put(e.getKey(), e.getValue()); }
        push(f, work, next + g.skip, caller);
    }

    /** targets, with the link register, that never come back: found once, because everything behind such a branch is followed to find it, and a program has many of them in a row */
    private final Set<Long> passed = new HashSet<>();
    /** a branch and link that only jumps, mostly over data in line */
    private void over(Fn f, Deque<Long> work, long a, long next, long t, State caller) {
        f.opaqueCalls.remove(a); jumps.add(a); if (t > next && t - next < 0x1000) { inline.put(next, t); refer(number(next), 0, false); } push(f, work, t, caller);
    }

    /** a function that ends the program: nothing comes back */
    private boolean last(long t) {
        ghidra.program.model.listing.Function g = program.getFunctionManager().getFunctionAt(address(t)); if (g != null && g.hasNoReturn()) return true; if (Machine.is(t) || !os && !xplink()) return false;
        ghidra.program.model.symbol.Symbol n = program.getSymbolTable().getPrimarySymbol(address(t)); return n != null && !n.isDynamic() && ZosImage.LAST.contains(n.getName()) && !frames().containsKey(t);
    }

    private boolean normalCall(long a, int link) { byte[] b = bytes(a, 2); return link == 14 && b != null && (b[0] == 5 || b[0] == 13) && (b[1] & 15) == 15; }

    /** the data control block whose access-method routine is in register 15, or -1: L 15,48(,1) for GET, PUT, READ and WRITE, L 15,52(,x) for CHECK */
    private long dcb() {
        Val o = s.from[15]; if (o == null || !o.number()) return -1;
        for (int k : new int[] { 48, 52 }) { long d = (o.off & 0x7fffffffL) - k; if (isDcb(d)) return d; }
        return -1;
    }
    private boolean isDcb(long d) {
        byte[] b = d > 0 && inProgram(d) ? bytes(d + 40, 8) : null; if (b == null) return false; boolean blank = false;
        for (int k = 0; k < 8; k++) { char c = ZosUtil.CP037.decode(java.nio.ByteBuffer.wrap(b, k, 1)).charAt(0); if (c == ' ') { if (k == 0) return false; blank = true; } else if (blank || !(c >= 'A' && c <= 'Z' || k > 0 && c >= '0' && c <= '9' || "$#@".indexOf(c) >= 0)) return false; }
        return true;
    }
    /** GET, PUT, READ, WRITE, CHECK: a named call; where the block has an end-of-data routine, the way there is a branch behind the call */
    private void service(Fn f, Deque<Long> work, long a, long next, long d, Map<String, Long> c) {
        byte[] m = bytes(d + 50, 2), e = bytes(d + 32, 4); boolean check = (s.from[15].off & 0x7fffffffL) == d + 52; int kind = check ? 4 : (m[0] & 0x40) != 0 ? 0 : (m[1] & 0x40) != 0 ? 1 : (m[0] & 0x20) != 0 ? 2 : 3;
        long eod = (e[1] & 255) << 16 | (e[2] & 255) << 8 | e[3] & 255; boolean ends = (kind == 0 || kind == 4) && eod > 1 && inProgram(eod) && (eod & 1) == 0; long t = Machine.SERVICE + 16 * kind;
        jumps.remove(a); f.calls.remove(a); f.opaqueCalls.add(a); machine.put(a, t); refer(s.r[1], 0, false); refer(s.r[0], 0, false); c.put("c_known", 1L);
        if (ends) { c.put("c_exec", 1L); c.put("x_op", (long) kind); c.put("c_target", eod); } else c.put("c_target", t);
        opaque(); if (ends) push(f, work, eod, s); push(f, work, next, s);
    }

    /** routines called through a table of addresses */
    private void entriesFrom(long at) { for (int k = 0; k < 512; k++) { byte[] b = bytes(at + (long) k * A, A); if (b == null) return; long w = 0; for (byte x : b) w = w << 8 | x & 255; w &= A == 4 ? 0x7fffffffL : -1L; if ((w & 1) != 0 || w == 0 || !inProgram(w)) return; if (!fns.containsKey(w) && !known.contains(w)) entries.add(w); } }
}
