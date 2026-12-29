package s390x.loaders;

import java.math.BigInteger;
import java.util.*;

import ghidra.app.services.*;
import ghidra.app.util.importer.MessageLog;
import ghidra.program.disassemble.*;
import ghidra.program.model.address.*;
import ghidra.program.model.data.*;
import ghidra.program.model.lang.*;
import ghidra.program.model.listing.*;
import ghidra.program.model.listing.Function.FunctionUpdateType;
import ghidra.program.model.pcode.*;
import ghidra.program.model.symbol.*;
import ghidra.util.exception.CancelledException;
import ghidra.util.task.TaskMonitor;
import s390x.loaders.Flow.*;

/**
 * Writes into the program what {@link Flow} found: the known targets of base-displacement branches, returns, what EX executes, branches over in-line
 * data, subroutines with the registers they take and give back, and the names of machine functions and supervisor calls.
 */
public class FlowAnalyzer extends AbstractAnalyzer {
    static final long CC = 0x7fL << 16, R15 = 1L << 15;

    public FlowAnalyzer() { this("s390 Control Flow", "Follows base registers, link registers and EXECUTE before disassembly", AnalyzerType.BYTE_ANALYZER, AnalysisPriority.FORMAT_ANALYSIS.after()); }
    FlowAnalyzer(String name, String what, AnalyzerType type, AnalysisPriority when) { super(name, what, type); setPriority(when); setDefaultEnablement(true); setSupportsOneTimeAnalysis(); }

    @Override public boolean canAnalyze(Program p) { return p.getLanguage().getProcessor().toString().equals("s390x") && p.getRegister("c_known") != null; }

    @Override
    public boolean added(Program p, AddressSetView set, TaskMonitor monitor, MessageLog log) throws CancelledException {
        try {
            Limit.provoked("flow"); if (System.getProperty("s390x.break", "").equals("stop")) throw new CancelledException("provoked"); Machine.tables(); ghidra.framework.options.Options o = p.getOptions("s390x"); Set<Long> done = new TreeSet<>(); for (String s : o.getString("Entries followed", "").split(" ")) if (!s.isEmpty()) done.add(Long.parseLong(s, 16));
            if (done.isEmpty() && !p.getCompilerSpec().getCompilerSpecID().toString().equals("default")) LeEntries.declare(p);
            Set<Long> from = entries(p); if (done.containsAll(from)) return true; Set<Long> fresh = new TreeSet<>(from); fresh.removeAll(done); Commit c = new Commit(p, monitor, log); c.w.known.addAll(done); c.w.declared.addAll(from); c.write(fresh);
            done.addAll(from); for (Fn f : c.w.fns.values()) if (f.link < 0) done.add(f.entry); StringBuilder s = new StringBuilder(); for (long a : done) s.append(Long.toHexString(a)).append(' '); o.setString("Entries followed", s.toString());
        }
        catch (CancelledException e) {        // no later pass runs: the remark is written here
            p.getOptions("s390x").setString("Broke off", "the analysis was stopped"); for (ghidra.program.model.listing.Function f : p.getFunctionManager().getFunctions(true)) if (!Machine.is(f.getEntryPoint().getOffset()) && !f.isExternal()) ShapesAnalyzer.failed(f, "branches, calls, constants, types and remarks may be missing, because the analysis was stopped", null); throw e;
        }
        catch (Exception | StackOverflowError e) { log.appendMsg("s390 Control Flow", "broke off: " + e); ghidra.util.Msg.error(this, "the pass that follows the program broke off", e); p.getOptions("s390x").setString("Broke off", e.toString()); }
        return true;
    }

    /** where the loader says that code begins: entry points and functions */
    static Set<Long> entries(Program p) {
        Set<Long> out = new TreeSet<>(); Flow f = new Flow(p, false, TaskMonitor.DUMMY);
        for (AddressIterator it = p.getSymbolTable().getExternalEntryPointIterator(); it.hasNext();) { Address a = it.next(); if (a.isLoadedMemoryAddress() && f.inProgram(a.getOffset()) && (a.getOffset() & 1) == 0 && p.getMemory().getBlock(a).isExecute()) out.add(a.getOffset()); }
        for (Function g : p.getFunctionManager().getFunctions(true)) if (f.inProgram(g.getEntryPoint().getOffset()) && !Machine.is(g.getEntryPoint().getOffset()) && !g.getCallingConventionName().equals("__internal")) out.add(g.getEntryPoint().getOffset());
        return out;
    }

    static final class Commit {
        final Map<Long, LeEntries.Entry> le = new HashMap<>();
        final Program p; final Flow w; final TaskMonitor monitor; final MessageLog log; final Listing listing; final Map<Fn, Long> liveIn = new HashMap<>(), wanted = new HashMap<>(), changed = new HashMap<>(); final Map<Long, long[]> uses = new HashMap<>(); final Set<Fn> absorbed = new HashSet<>();

        Commit(Program p, TaskMonitor monitor, MessageLog log) {
            this.p = p; this.monitor = monitor; this.log = log; listing = p.getListing(); if (!p.getCompilerSpec().getCompilerSpecID().toString().equals("default")) for (LeEntries.Entry e : LeEntries.find(p)) le.put(e.at(), e); w = new Flow(p, Machine.standard(p), monitor);
        }

        void write(Set<Long> from) throws Exception {
            w.run(from); if (System.getenv("S390_DEBUG") != null) for (Fn f : w.fns.values()) for (Map.Entry<Long, State> e : f.at.entrySet()) if (System.getenv("S390_DEBUG").contains(Long.toHexString(e.getKey()))) { System.out.println("DBG " + Long.toHexString(e.getKey()) + " in " + Long.toHexString(f.entry) + " visits " + f.visits.get(e.getKey()) + " ctx " + w.context.get(e.getKey()) + " outs " + f.outs + " r " + Arrays.toString(e.getValue().r)); for (Map.Entry<?, ?> q : e.getValue().m.entrySet()) System.out.println("DBG    " + q); } for (Fn f : new ArrayList<>(w.fns.values())) if (f.link < 0) join(f, 0);
            w.fns.values().removeAll(absorbed); live(); compiled(); instructions(); AddressSet used = new AddressSet();
            for (Fn f : w.fns.values()) function(f, used);
            for (Map.Entry<Long, Set<Long>> e : w.tables.entrySet()) {
                Function f = p.getFunctionManager().getFunctionContaining(w.address(e.getKey())); if (f == null || w.plain.contains(e.getKey())) continue;
                ArrayList<Address> to = new ArrayList<>(); for (long t : e.getValue()) to.add(w.address(t)); new JumpTable(w.address(e.getKey()), to, true, 0).writeOverride(f);
            }
            references(); Tables.keep(p, w.sizes);
            for (long t : new TreeSet<>(w.machine.values())) Machine.function(p, t);
            for (Map.Entry<Long, Map<String, Long>> e : w.context.entrySet()) if (e.getValue().getOrDefault("c_exec", 0L) == 1 && w.bytes(e.getKey(), 2)[0] == (byte) 0xB2) { Machine.function(p, 0xF0000220L); break; }      // CLST whose registers are read behind it calls first_difference too
        }

        private final Set<Fn> joined = new HashSet<>();              // each routine once, also where routines call one another in a circle
        /** a subroutine that is called from one place only becomes part of its caller */
        void join(Fn f, int depth) {
            for (Map.Entry<Long, Fn> e : new ArrayList<>(f.calls.entrySet())) {
                Fn g = e.getValue(); if (joined.add(g)) join(g, depth + 1);
                if (g.sites.size() != 1 || g.opaque || g == f || g.running) continue;
                long site = e.getKey(), back = site + length(site) + g.skip; f.calls.remove(site); absorbed.add(g); w.jumps.add(site);
                for (Map.Entry<Long, State> i : g.at.entrySet()) f.at.putIfAbsent(i.getKey(), i.getValue());
                f.succ.putAll(g.succ); f.succ.put(site, new TreeSet<>(Set.of(g.entry))); f.calls.putAll(g.calls); f.opaqueCalls.addAll(g.opaqueCalls); f.outs.addAll(g.outs);
                for (long x : g.exits) { Map<String, Long> c = new HashMap<>(w.context.getOrDefault(x, Map.of())); c.remove("c_ret"); c.put("c_known", 1L); c.put("c_target", back); w.context.put(x, c); f.succ.computeIfAbsent(x, k -> new TreeSet<>()).add(back); }
            }
        }

        int length(long a) { int b = w.bytes(a, 6)[0] & 255; return b < 0x40 ? 2 : b < 0xC0 ? 4 : 6; }

        void instructions() throws Exception {
            AddressSet all = new AddressSet(), start = new AddressSet(); Set<Long> at = new TreeSet<>(); for (Fn f : w.fns.values()) at.addAll(f.at.keySet());
            at.removeAll(w.bad); Set<Long> ex = new TreeSet<>(w.executed); ex.removeAll(at);
            for (Set<Long> q : List.of(at, ex)) for (long a : q) { Address x = w.address(a); start.add(x); all.add(x, w.address(a + length(a) - 1)); }
            for (AddressRange r : all) if (listing.getInstructions(new AddressSet(r), true).hasNext()) listing.clearCodeUnits(r.getMinAddress(), r.getMaxAddress(), false);
            ProgramContext c = p.getProgramContext();
            for (Map.Entry<Long, Map<String, Long>> e : w.context.entrySet()) {
                RegisterValue v = new RegisterValue(p.getLanguage().getContextBaseRegister()); for (Map.Entry<String, Long> x : e.getValue().entrySet()) v = v.combineValues(new RegisterValue(p.getRegister(x.getKey()), BigInteger.valueOf(x.getValue())));
                c.setRegisterValue(w.address(e.getKey()), w.address(e.getKey()), v);
            }
            Disassembler.getDisassembler(p, false, false, false, monitor, DisassemblerMessageListener.IGNORE).disassemble(start, all, false);
            for (long a : w.jumps) { Instruction i = listing.getInstructionAt(w.address(a)); if (i != null) i.setFlowOverride(FlowOverride.BRANCH); }
            for (Map.Entry<Long, Set<Long>> e : w.tables.entrySet()) for (long t : e.getValue()) p.getReferenceManager().addMemoryReference(w.address(e.getKey()), w.address(t), RefType.COMPUTED_JUMP, SourceType.ANALYSIS, CodeUnit.MNEMONIC);
            for (Fn f : w.fns.values()) if (f.skip != 0) for (long s : f.sites) { Instruction i = listing.getInstructionAt(w.address(s)); if (i != null) i.setFallThrough(w.address(s + length(s) + f.skip)); }
        }

        /** the text constants of a compiled program, in the characters that its compiler wrote */
        void texts() throws Exception {
            if (!Machine.isC(p) || p.getCompilerSpec().getCompilerSpecID().toString().equals("default")) return; Map<Long, Integer> found = new TreeMap<>(); int ebcdic = 0, ascii = 0;
            for (Set<Ref> r : w.refs.values()) for (Ref x : r) if (x.size() == 0 && !found.containsKey(x.to())) {
                ghidra.program.model.mem.MemoryBlock m = p.getMemory().getBlock(w.address(x.to())); if (m == null || m.isWrite() && m.isExecute() == false || w.stored.contains(x.to())) continue; int n = 0, high = 0, low = 0; byte[] b = w.bytes(x.to(), 1);
                while (b != null && b[0] != 0 && n < 4000 && printable(b[0] & 255)) { if ((b[0] & 255) > 0x80) high++; else if (b[0] >= 0x20 && b[0] < 0x7f) low++; n++; b = w.bytes(x.to() + n, 1); }
                if (b != null && b[0] == 0 && n > 0) { found.put(x.to(), n + 1); if (high > 0) ebcdic++; else if (low == n && n > 3) ascii++; }
            }
            if (ebcdic <= ascii) return; long end = 0;
            for (Map.Entry<Long, Integer> e : found.entrySet()) {
                Address a = w.address(e.getKey()), z = w.address(e.getKey() + e.getValue() - 1); if (e.getKey() < end || !listing.isUndefined(a, z)) continue; Data d = listing.createData(a, StringDataType.dataType, e.getValue());
                ghidra.docking.settings.Settings s = d; ghidra.program.model.data.CharsetSettingsDefinition.CHARSET.setCharset(s, "IBM1047"); end = e.getKey() + e.getValue();
            }
        }
        static boolean printable(int c) { return c == 0x40 || c == 0x15 || c == 0x25 || c == 0x05 || c == 0x0D || c == 0x0C || c == 0x2F || c == 0x16 || c >= 0x4A && c <= 0x50 || c >= 0x5A && c <= 0x61 || c >= 0x6A && c <= 0x6F || c >= 0x79 && c <= 0x7F || c >= 0x81 && c <= 0x89 || c >= 0x91 && c <= 0x99 || c >= 0xA1 && c <= 0xA9 || c == 0xAD || c == 0xBD || c == 0xB0 || c >= 0xC0 && c <= 0xC9 || c >= 0xD0 && c <= 0xD9 || c == 0xE0 || c >= 0xE2 && c <= 0xE9 || c >= 0xF0 && c <= 0xF9; }

        /**
         * cross references to storage, and constants: a word that nothing in the program writes, or whose address is never taken, keeps its value; in the static area
         * only the address constants that a compiler puts there: a variable stays a variable, also where the program is not seen to change it
         */
        void references() throws Exception {
            for (Iterator<ghidra.program.model.reloc.Relocation> it = p.getRelocationTable().getRelocations(); it.hasNext();) { long a = it.next().getAddress().getOffset(); if (!w.literals.contains(a)) { byte[] b = w.bytes(a, w.A); long v = 0; if (b != null) for (byte x : b) v = v << 8 | x & 255; w.escape(Flow.number(v)); } }
            Set<Long> named = new HashSet<>();
            for (Iterator<ghidra.program.model.reloc.Relocation> it = p.getRelocationTable().getRelocations(); it.hasNext();) { long a = it.next().getAddress().getOffset(); if (word(a) != 0 && !function(word(a + w.A))) named.add(word(a)); }
            for (Set<Ref> r : w.refs.values()) for (Ref x : r) if (x.size() == 0) named.add(x.to());
            ReferenceManager rm = p.getReferenceManager(); Map<Long, Integer> sizes = new TreeMap<>(); Set<Long> starts = new HashSet<>(); for (Fn f : w.fns.values()) starts.addAll(f.at.keySet());
            for (Map.Entry<Long, Set<Ref>> e : w.refs.entrySet()) for (Ref r : e.getValue()) {
                if (starts.contains(r.to()) && r.size() == 0) continue;
                rm.addMemoryReference(w.address(e.getKey()), w.address(r.to()), r.size() == 0 ? RefType.DATA : r.write() ? RefType.WRITE : RefType.READ, SourceType.ANALYSIS, CodeUnit.MNEMONIC);
                if (r.size() == 2 || r.size() == 4 || r.size() == 8) sizes.merge(r.to(), r.size(), (x, y) -> x.equals(y) ? x : 0);
            }
            texts();
            for (Map.Entry<Long, Integer> e : sizes.entrySet()) {
                long a = e.getKey(); int n = e.getValue(); boolean fixed = n > 0; for (int k = 0; k < n; k++) fixed &= !w.stored.contains(a + k) && !w.perhaps(a + k);
                Long q = w.escaped.floor(a); fixed &= q == null || a - q >= 256;
                if (n == 0 || !listing.isUndefined(w.address(a), w.address(a + n - 1))) continue;
                byte[] b = w.bytes(a, n); long v = 0; for (byte x : b) v = v << 8 | x & 255; boolean pointer = n == w.A && v > 0xfff && w.memory.getBlock(w.address(v & (n == 4 ? 0x7fffffffL : -1L))) != null;
                Data d = listing.createData(w.address(a), pointer ? PointerDataType.dataType : Undefined.getUndefinedDataType(n));
                ghidra.program.model.mem.MemoryBlock m = p.getMemory().getBlock(w.address(a)); boolean area = m != null && m.isWrite() && !m.isExecute();
                if (area ? pointer && !w.written(a) && (!named.contains(a) || function(word(a))) : fixed || pointer && !w.written(a)) MutabilitySettingsDefinition.DEF.setChoice(d, MutabilitySettingsDefinition.CONSTANT);
            }
        }
        private long word(long a) { byte[] b = w.bytes(a, w.A); long v = 0; if (b != null) for (byte x : b) v = v << 8 | x & 255; return v & (w.A == 4 ? 0x7fffffffL : -1L); }
        private boolean function(long a) { return a != 0 && p.getFunctionManager().getFunctionAt(w.address(a)) != null; }

        // ------------------------------------------------------------ which registers a subroutine takes and gives back
        /** {read before written, written}: bits 0-15 registers, 16-22 the condition code, 24-39 floating point */
        long[] use(long a) {
            return uses.computeIfAbsent(a, k -> {
                long u = 0, d = 0; boolean weak = false; var i = w.decode(a, w.context.getOrDefault(a, Map.of())); if (i == null) return new long[2];
                for (PcodeOp o : i.getPcode()) {
                    for (Varnode v : o.getInputs()) u |= bits(v, false) & ~d;
                    if (o.getOutput() != null && !weak) d |= bits(o.getOutput(), true);
                    if ((o.getOpcode() == PcodeOp.CBRANCH || o.getOpcode() == PcodeOp.BRANCH) && o.getInput(0).isConstant()) weak = true;
                    if (o.getOpcode() == PcodeOp.CALL && o.getInput(0).getOffset() >= Machine.SVC && o.getInput(0).getOffset() < Machine.REST) { u |= (1L | 2L | R15) & ~d; d |= 1L | 2L | 1L << 14 | R15; }
                }
                return new long[] { u, d };
            });
        }
        long bits(Varnode v, boolean whole) {
            if (!v.isRegister()) return 0; long o = v.getOffset(), r = 0, z = o + v.getSize();
            if (o >= 0x300 && o < 0x307) return 1L << 16 + (o - 0x300);
            for (int k = 0; k < 16; k++) { Register g = p.getRegister("r" + k); long a = g.getAddress().getOffset(); if (whole ? o <= a && z >= a + w.A : o < a + w.A && z > a) r |= 1L << k; a = p.getRegister("f" + k).getAddress().getOffset(); if (whole ? o <= a && z >= a + 8 : o < a + 8 && z > a) r |= 1L << 24 + k; }
            return r;
        }
        void live() {
            boolean more = true;
            for (Fn f : w.fns.values()) for (long a : f.at.keySet()) { byte[] b = w.bytes(a, 4); if (b != null && b[0] == (byte) 0xB2 && b[1] == 0x5D && w.context.getOrDefault(a, Map.of()).getOrDefault("c_known", 0L) == 1) { Map<String, Long> c = new HashMap<>(w.context.get(a)); c.put("c_exec", behind(f, a, b[3] >> 4 & 15, b[3] & 15) ? 1L : 0L); w.context.put(a, c); } }
            for (Fn f : w.fns.values()) {
                long c = 0; if (f.link >= 0) { for (long a : f.at.keySet()) c |= use(a)[1] & ~0xffffL; for (Fn g : f.calls.values()) c |= CC; for (int k = 0; k < 16; k++) if (f.out == null || !f.in.r[k].equals(f.out.r[k])) c |= 1L << k; }
                changed.put(f, c); wanted.put(f, f.link < 0 ? R15 : 0L); liveIn.put(f, 0L);
            }
            for (int round = 0; more && round < 60; round++) {
                more = false;
                for (Fn f : w.fns.values()) {
                    Map<Long, Long> in = new HashMap<>(); boolean go = true; List<Long> order = new ArrayList<>(f.at.descendingKeySet());
                    while (go) {
                        go = false;
                        for (long a : order) {
                            long out = f.exits.contains(a) || f.outs.contains(a) ? f.outs.contains(a) ? R15 : wanted.get(f) : 0; for (long t : f.succ.getOrDefault(a, Set.of())) out |= in.getOrDefault(t, 0L);
                            Fn g = f.calls.get(a); long[] u = use(a); long i;
                            if (g != null) { long q = out & changed.getOrDefault(g, 0L); if ((wanted.getOrDefault(g, 0L) | q) != wanted.getOrDefault(g, 0L)) { wanted.merge(g, q, (x, y) -> x | y); more = true; } i = u[0] | liveIn.getOrDefault(g, 0L) | out & ~u[1] & ~changed.getOrDefault(g, 0L); }
                            else if (f.opaqueCalls.contains(a)) i = u[0] | 1L << 1 | 1L << 13 | out & ~u[1] & ~(1L | 2L | 1L << 14 | R15 | CC);
                            else i = saved(f, a, u[0]) | out & ~u[1];
                            if (i != in.getOrDefault(a, 0L)) { in.put(a, i); go = true; }
                        }
                    }
                    long e = in.getOrDefault(f.entry, 0L); if (e != liveIn.get(f)) { liveIn.put(f, e); more = true; }
                }
            }
        }
        /** whether one of these registers is read behind an instruction before anything else is put there */
        private boolean behind(Fn f, long a, int... registers) {
            for (int x : registers) {
                Deque<Long> todo = new ArrayDeque<>(f.succ.getOrDefault(a, Set.of())); Set<Long> done = new HashSet<>(Set.of(a));
                while (!todo.isEmpty()) {
                    long t = todo.pop(); if (!done.add(t)) continue; byte[] b = w.bytes(t, 6); if (b == null) continue; int op = b[0] & 255, r = b[1] >> 4 & 15, q = b[1] & 15; long[] u = use(t);
                    boolean clear = (op == 0x1F || op == 0x1B || op == 0x17) && r == q && r == x || op == 0x43 && r == x && q != x && (b[2] >> 4 & 15) != x; if (clear) continue;
                    if ((u[0] >> x & 1) != 0) return true; if ((u[1] >> x & 1) != 0 || (f.opaqueCalls.contains(t) || f.calls.containsKey(t)) && (x < 2 || x > 13)) continue; todo.addAll(f.succ.getOrDefault(t, Set.of()));
                }
            }
            return false;
        }
        /** a register that is only put away and given back unchanged is not taken from the caller */
        long saved(Fn f, long a, long u) {
            if (f.link < 0) return u; int op = w.bytes(a, 6)[0] & 255; if (op != 0x90 && op != 0x50) return u;
            byte[] b = w.bytes(a, 6); long addr = (b[2] >> 4 & 15) == 0 ? 0 : 1L << (b[2] >> 4 & 15); if (op == 0x50 && (b[1] & 15) != 0) addr |= 1L << (b[1] & 15); long keep = 0;
            for (int k = 0; k < 16; k++) if (f.out == null || !f.in.r[k].equals(f.out.r[k])) keep |= 1L << k; return u & (keep | addr);
        }

        /** functions with standard linkage whose callers build the parameter list where compilers do: its words are parameters, on the stack */
        final Set<Long> le31 = new HashSet<>(); boolean byDefault;
        void compiled() {
            byDefault = p.getCompilerSpec().getDefaultCallingConvention().getName().equals("__le"); if (w.frames().isEmpty()) return;
            for (Fn f : w.fns.values()) {
                int[] n = w.lists.get(f.entry); boolean own = w.frames().containsKey(f.entry), list = (liveIn.getOrDefault(f, 0L) >> 1 & 1) != 0; boolean stub = !own && f.at.size() <= 8 && !f.outs.isEmpty();
                if (f.link >= 0 || (n == null ? !own && !stub : n[1] > n[0] && (own ? list : !stub))) continue;
                le31.add(f.entry); if (!own) continue; byte[] b = w.bytes(f.entry, 4); long to = f.entry + ((b[2] & 15) << 8 | b[3] & 255); Map<String, Long> c = new HashMap<>(); c.put("c_known", 1L); c.put("c_exec", 1L); c.put("c_target", to); w.context.put(f.entry, c);
            }
            // the address of the list is not needed where all that get it are such functions
            for (Map.Entry<Long, Set<Long>> e : w.listUses.entrySet()) { boolean all = true; for (long t : e.getValue()) all &= t == -1 ? byDefault : le31.contains(t) || byDefault && t >= 0 && !w.fns.containsKey(t) && !w.known.contains(t); if (all) w.context.put(e.getKey(), Map.of("c_known", 1L)); }
        }

        /** the description of an XPLINK function says how many words its parameter list has; not used where a register speaks against it */
        void described(Fn f, Function g) throws Exception {
            LeEntries.Entry d = le.get(f.entry); if (d == null || d.parms() < 0 || d.varargs() || g.getSignatureSource().isHigherPriorityThan(SourceType.ANALYSIS)) return;
            int n = d.parms() / w.A, floats = 0; long in = liveIn.get(f); if (n > 60) return; for (int k = n + 1; k <= 3; k++) if ((in >> k & 1) != 0) return;
            for (int k = 0; k < 4; k++) if ((in >> 24 + 2 * k & 1) != 0) floats = k + 1; if (floats > 0 && (w.A != 8 || !d.xplink())) return;
            // a number in a floating point register has a place in the list all the same: a word that the function does not read
            boolean[] number = new boolean[n + 1]; for (int k = 1; k <= n && floats > 0; k++) if (k <= 3 ? (in >> k & 1) == 0 : !stacked(f, 2176 + 8 * (k - 1) + d.frame())) { number[k] = true; floats--; } if (floats > 0) return;
            List<Parameter> par = new ArrayList<>(); for (int k = 1; k <= n; k++) par.add(new ParameterImpl("param_" + k, number[k] ? DoubleDataType.dataType : Undefined.getUndefinedDataType(w.A), p, SourceType.DEFAULT));
            g.replaceParameters(par, FunctionUpdateType.DYNAMIC_STORAGE_FORMAL_PARAMS, true, SourceType.ANALYSIS); g.setCallingConvention(p.getCompilerSpec().getDefaultCallingConvention().getName());
        }

        /** does the function read a word of its stack frame */
        boolean stacked(Fn f, long at) {
            Register base = p.getRegister("r4");
            for (long a : f.at.keySet()) { Instruction i = listing.getInstructionAt(w.address(a)); if (i == null) continue; for (int k = 0; k < i.getNumOperands(); k++) { boolean r = false, s = false; for (Object o : i.getOpObjects(k)) { r |= base.equals(o); s |= o instanceof ghidra.program.model.scalar.Scalar x && x.getUnsignedValue() == at; } if (r && s) return true; } }
            return false;
        }

        void function(Fn f, AddressSet used) throws Exception {
            AddressSet body = new AddressSet(); for (long a : f.at.keySet()) if (!w.bad.contains(a)) body.add(w.address(a), w.address(a + length(a) - 1));
            body = body.subtract(used); Address e = w.address(f.entry); if (!body.contains(e) || !w.inProgram(f.entry)) return;
            FunctionManager fm = p.getFunctionManager(); Function g = fm.getFunctionAt(e); Function other = fm.getFunctionContaining(e);
            if (g == null && other != null) return;
            try { if (g == null) { Symbol n = p.getSymbolTable().getPrimarySymbol(e); boolean named = n != null && !n.isDynamic(); g = fm.createFunction(named ? n.getName() : null, e, body, named ? n.getSource() : SourceType.DEFAULT); } else g.setBody(body); } catch (Exception x) { log.appendMsg("s390 Control Flow", "function at " + e + ": " + x.getMessage()); Marks.mark(p, e, "the extent of this function could not be set (" + x.getMessage() + "); code may be missing in the text"); return; }
            used.add(body); ProgramContext c = p.getProgramContext();
            for (int k = 0; k < 16; k++) if (f.in.r[k] != null && f.in.r[k].number()) c.setValue(p.getRegister("r" + k), e, e, BigInteger.valueOf(f.in.r[k].off()).and(BigInteger.ONE.shiftLeft(8 * w.A).subtract(BigInteger.ONE)));
            if (le31.contains(f.entry)) g.setCallingConvention("__le"); else if (f.link < 0) { described(f, g); if (byDefault) g.setCallingConvention("__os"); }
            String spec = p.getCompilerSpec().getCompilerSpecID().toString(); LeEntries.Entry own = le.get(f.entry);
            if (f.link < 0 && (spec.contains("xplink") || Machine.standard(p) && Machine.isC(p)) && !w.frames().containsKey(f.entry) && (own == null || own.length() == 0)) Runtime.declare(g, null, g.getCallingConventionName().equals("__le"));
            if (f.link < 0 && Machine.standard(p) && Runtime.last(g.getName()) && !w.frames().containsKey(f.entry)) g.setNoReturn(true);
            if (f.link < 0) return;
            long in = liveIn.get(f) & ~(1L << f.link) & ~CC, out = wanted.get(f) & changed.get(f); List<Parameter> par = new ArrayList<>(); DataType word = w.A == 8 ? UnsignedLongDataType.dataType : UnsignedIntegerDataType.dataType; List<Varnode> res = new ArrayList<>(); int size = 0;
            for (int k = 0; k < 16; k++) if ((in >> k & 1) != 0 && !f.in.r[k].number() && k != 13) par.add(new ParameterImpl("r" + k, word, p.getRegister("r" + k), p));
            for (int k = 0; k < 16; k++) if ((in >> 24 + k & 1) != 0) par.add(new ParameterImpl("f" + k, DoubleDataType.dataType, p.getRegister("f" + k), p));
            for (int k = 0; k < 16; k++) if ((out >> k & 1) != 0) { Register r = p.getRegister("r" + k); res.add(new Varnode(r.getAddress(), w.A)); size += w.A; }
            for (int k = 0; k < 7; k++) if ((out >> 16 + k & 1) != 0) { res.add(new Varnode(p.getRegister("CC0").getAddress().getNewAddress(0x300 + k), 1)); size++; }
            for (int k = 0; k < 16; k++) if ((out >> 24 + k & 1) != 0) { res.add(new Varnode(p.getRegister("f" + k).getAddress(), 8)); size += 8; }
            DataType t = size == 0 ? VoidDataType.dataType : size == w.A ? word : size <= 8 ? Undefined.getUndefinedDataType(size) : fields(res);
            Parameter ret = new ReturnParameterImpl(t, size == 0 ? VariableStorage.VOID_STORAGE : new VariableStorage(p, res), p);
            g.updateFunction("__internal", ret, par, FunctionUpdateType.CUSTOM_STORAGE, true, SourceType.ANALYSIS);
            g.setInline(straight(f)); g.setComment("internal subroutine, link register r" + f.link + ", called from " + f.sites.size() + " places" + (f.leaves ? "; it can also leave the program" : "") + (f.opaque ? "; not followed completely" : ""));
        }
        DataType fields(List<Varnode> res) {
            StringBuilder n = new StringBuilder("regs"); StructureDataType s = new StructureDataType("regs", 0);
            for (Varnode v : res) { Register r = p.getRegister(v.getAddress(), v.getSize()); String q = r == null ? "x" + v.getOffset() : r.getName(); n.append("_").append(q); s.add(v.getSize() == 1 ? ByteDataType.dataType : v.getSize() == 8 ? w.A == 8 ? UnsignedLongDataType.dataType : Undefined8DataType.dataType : UnsignedIntegerDataType.dataType, q, null); }
            try { s.setName(n.toString()); } catch (Exception e) { /* keeps the short name */ } return s;
        }
        /** one straight line without a branch or a call: the decompiler can show it at every place that calls it */
        boolean straight(Fn f) {
            for (long a : f.at.keySet()) { var i = w.decode(a, w.context.getOrDefault(a, Map.of())); if (i == null) return false; for (PcodeOp o : i.getPcode()) if (o.getOpcode() >= PcodeOp.BRANCH && o.getOpcode() <= PcodeOp.CALLIND) return false; } return true;
        }
    }
}
