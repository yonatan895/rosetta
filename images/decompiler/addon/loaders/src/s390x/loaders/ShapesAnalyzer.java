package s390x.loaders;

import java.util.*;
import ghidra.app.decompiler.*;
import ghidra.app.services.*;
import ghidra.app.util.importer.MessageLog;
import ghidra.program.model.address.*;
import ghidra.program.model.data.*;
import ghidra.program.model.lang.PrototypeModel;
import ghidra.program.model.lang.Register;
import ghidra.program.model.listing.*;
import ghidra.program.model.listing.Function.FunctionUpdateType;
import ghidra.program.model.pcode.*;
import ghidra.program.model.symbol.SourceType;
import ghidra.util.Msg;
import ghidra.util.task.TaskMonitor;

/**
 * Reads the decompiled functions once and writes down what their statements show: the types of variables in the stack frame and in static storage,
 * parameters, and results. Without this a variable stands as undefined4 or undefined8 although it is compared with a sign or holds a floating point
 * number, and the C says something else than the machine; and a function whose result is that of the last function it calls loses its result.
 */
public class ShapesAnalyzer extends AbstractAnalyzer {
    private static final String NAME = "s390 Types And Results";
    public ShapesAnalyzer() { super(NAME, "Gives variables, parameters and results the types that their use shows", AnalyzerType.FUNCTION_ANALYZER); setDefaultEnablement(true); setSupportsOneTimeAnalysis(); setPriority(AnalysisPriority.LOW_PRIORITY.after().after().after()); }
    @Override public boolean canAnalyze(Program p) { return p.getLanguage().getProcessor().toString().equalsIgnoreCase("s390x"); }
    @Override public boolean added(Program p, AddressSetView set, TaskMonitor monitor, MessageLog log) {
        // a descriptor in the static area carries the name of its function (C++): it is data
        List<Function> no = new ArrayList<>(); for (Function f : p.getFunctionManager().getFunctions(set, true)) { ghidra.program.model.mem.MemoryBlock b = p.getMemory().getBlock(f.getEntryPoint()); if (b != null && b.getName().startsWith("C_WSA") && !b.isExecute() && f.getSignatureSource() != SourceType.USER_DEFINED) no.add(f); }
        for (Function f : no) { AddressSetView body = f.getBody(); p.getFunctionManager().removeFunction(f.getEntryPoint()); p.getListing().clearCodeUnits(body.getMinAddress(), body.getMaxAddress(), false); }
        List<Function> fs = new ArrayList<>(); for (Function f : p.getFunctionManager().getFunctions(set, true)) if (!Machine.is(f.getEntryPoint().getOffset()) && !f.isThunk() && !f.isExternal() && p.getMemory().getBlock(f.getEntryPoint()) != null && p.getListing().getInstructionAt(f.getEntryPoint()) != null) fs.add(f);
        if (!fs.isEmpty()) new Run(p, monitor, log).go(fs); if (!monitor.isCancelled()) p.getOptions("s390x").setString("Remarks", "written"); return true;                  // a program that reads the text sees by this that the pass came to its end
    }

    /** a pass that broke off is seen where the reader looks, in front of the function, and in the log */
    static void failed(Function f, String what, Throwable e) {
        if (e == null) Msg.error(ShapesAnalyzer.class, f.getName() + ": " + what); else Msg.error(ShapesAnalyzer.class, f.getName() + ": " + what, e);
        String old = f.getComment(); if (old == null || !old.contains(what)) f.setComment((old == null ? "" : old + "\n") + Marks.CHECK + what);
    }
    private static final boolean DEBUG = System.getenv("S390_DEBUG") != null;
    private static final int SIGNED = 0, UNSIGNED = 1, FLOAT = 2, ADDRESS = 3, WSIGNED = 4, WUNSIGNED = 5, WFLOAT = 6, WADDRESS = 7, OTHER = 8, READ = 9, WRITTEN = 10;

    /** arithmetic with numbers in the format of S/370, which is not that of a double in C: they stay bit patterns */
    static final Set<String> HEX = Set.of("AD", "ADR", "SD", "SDR", "MD", "MDR", "DD", "DDR", "CD", "CDR", "AE", "AER", "SE", "SER", "ME", "MER", "MEE", "MEER", "MDE", "MDER", "DE", "DER", "CE", "CER", "HDR", "HER", "CDFR", "CEFR", "CDGR", "CEGR", "CFDR", "CGDR", "CFER", "CGER", "AW", "AWR", "SW", "SWR", "AU", "AUR", "SU", "SUR", "LRDR", "LEDR", "LDER", "LDE", "LXDR", "LXER", "LDXR", "LEXR", "AXR", "SXR", "MXR", "MXDR", "DXR", "CXR", "SQDR", "SQD", "FIDR");
    static class Run {
        final Program p; final TaskMonitor monitor; final MessageLog log; final DecompInterface d = new DecompInterface(); final int word; final boolean hex;
        /** what each static variable is used as, and the sizes with which it is read and written */
        final TreeMap<Address, int[]> statics = new TreeMap<>(); final Map<Address, TreeMap<Integer, Integer>> sizes = new HashMap<>();
        final Tables tables; final Set<Address> wanted = new HashSet<>();                                                                     // functions whose result a caller reads
        final Map<Function, DataType> back = new LinkedHashMap<>(); final Map<Function, Set<Function>> last = new LinkedHashMap<>();
        Run(Program p, TaskMonitor monitor, MessageLog log) {
            this.p = p; this.monitor = monitor; this.log = log; tables = new Tables(p); word = p.getDefaultPointerSize(); boolean h = false;
            for (Iterator<Instruction> i = p.getListing().getInstructions(true); !h && i.hasNext(); ) h = HEX.contains(i.next().getMnemonicString()); hex = h;
            DecompileOptions o = new DecompileOptions(); o.grabFromProgram(p); d.setOptions(o); d.toggleCCode(false); d.toggleSyntaxTree(true); d.setSimplificationStyle("decompile"); d.openProgram(p);
        }
        HighFunction read(Function f) { DecompileResults r = Limit.read(d, f, monitor); return r == null ? null : r.getHighFunction(); }

        static final String LOST = "the result and the parameters may be wrong, because the pass that writes them down broke off";
        void go(List<Function> fs) {
            try { Limit.provoked("all"); } catch (RuntimeException e) { for (Function f : fs) failed(f, "the types, parameters, the result and other remarks may be missing, because the pass that works them out broke off", e); d.dispose(); return; }
            String before = p.getOptions("s390x").getString("Broke off", ""); if (!before.isEmpty()) for (Function f : fs) failed(f, "branches, calls and constants may be missing, because the pass that follows the program broke off (" + before + ")", null);
            for (String s : p.getOptions("s390x").getString("Left out at", "").split(" ")) {
                String[] q = s.split("[@+]"); if (q.length != 3) continue; Address a = p.getAddressFactory().getDefaultAddressSpace().getAddress(Long.parseLong(q[1], 16)); AddressSet at = new AddressSet(a, a.add(Math.max(1, Long.parseLong(q[2], 16)) - 1));
                Set<Function> here = new HashSet<>(); for (AddressIterator i = p.getReferenceManager().getReferenceDestinationIterator(at, true); i.hasNext(); ) for (ghidra.program.model.symbol.Reference r : p.getReferenceManager().getReferencesTo(i.next())) here.add(p.getFunctionManager().getFunctionContaining(r.getFromAddress()));
                for (Function f : fs) if (f.getBody().intersects(at) || here.contains(f)) failed(f, q[0].equals("overlay") ? "another section of the program lies at the place of this function or of its data (overlay) and is not in this image" : q[0].equals("section") ? "a section of an unknown type to which this function belongs or refers is not in this image" : q[0].equals("text") ? "a part of the text of this function could not be written into the image" : "an address constant of this function was not understood and has the value that it has in the file", null);
            }
            try {
                try { VariableStorage o = p.getCompilerSpec().getDefaultCallingConvention().getReturnLocation(Undefined.getUndefinedDataType(word), p); if (o != null && o.isRegisterStorage()) from0 = o.getMinAddress().getOffset(); } catch (Exception x) { /* no such register */ }
                Register x = p.getRegister("f0"); if (x != null && !hex) for (Function f : fs) readAfter.addAll(new Left(f, x, false).callees);
                Register general = from0 < 0 ? null : p.getRegister(p.getAddressFactory().getRegisterSpace().getAddress(from0), word); if (general != null) for (Function f : fs) wanted.addAll(new Left(f, general, false).callees);      // the decompiler does not connect the register with a call it takes to be without a result
                wider(fs); for (Function f : fs) if (wide.contains(f.getEntryPoint())) try { if (Function.UNKNOWN_CALLING_CONVENTION_STRING.equals(f.getCallingConventionName())) f.setCallingConvention(Marks.convention(p, f)); f.setCustomVariableStorage(true); f.setReturn(LongLongDataType.dataType, both(f), SourceType.DEFAULT); if (DEBUG) System.err.println("WIDE " + f.getName() + " " + f.getSignatureSource()); real.put(f, LongLongDataType.dataType); } catch (Exception e) { wide.remove(f.getEntryPoint()); failed(f, "the result has 64 bits in two registers, the text shows one of them", e); } d.flushCache();
                int done = 0; for (Function f : fs) { if (monitor.isCancelled()) { for (Function g : fs.subList(done, fs.size())) failed(g, "the types, parameters and the result were not worked out, because the analysis was stopped", null); return; } done++; try {
                    Limit.provoked("types"); HighFunction h = read(f); if (h == null) { Limit.none(f, "the types, parameters and the result were not worked out, "); continue; } for (int k = 0; k < 3 && (single(f, h) | tables.missing(f, h, d, monitor)); k++) { d.flushCache(); HighFunction again = read(f); if (again == null) break; h = again; } DataType t = h.getFunctionPrototype().getReturnType(), r = t instanceof AbstractFloatDataType ? null : real(f, false, t == null || t instanceof VoidDataType);
                    if (r != null) {
                        // what the number is made of was not read before: the parameters are looked for again
                        real.put(f, r); boolean own = f.getSignatureSource() == SourceType.DEFAULT; if (Function.UNKNOWN_CALLING_CONVENTION_STRING.equals(f.getCallingConventionName())) f.setCallingConvention(p.getCompilerSpec().getDefaultCallingConvention().getName()); f.setReturnType(r, SourceType.ANALYSIS); d.flushCache(); HighFunction again = read(f);
                        if (own && again != null) { f.updateFunction(null, new ReturnParameterImpl(r, f.getCallingConvention().getReturnLocation(r, p), p), inputs(f, again), FunctionUpdateType.CUSTOM_STORAGE, true, SourceType.ANALYSIS); d.flushCache(); again = read(f); } if (again != null) h = again;
                    }
                    uses(f, h); signature(f, h); } catch (Exception | StackOverflowError e) { failed(f, "the types, parameters and the result were not worked out, because the pass that reads their use broke off", e); } }
                try { Limit.provoked("variables"); for (Map.Entry<Address, int[]> e : statics.entrySet()) variable(e.getKey(), e.getValue()); } catch (RuntimeException | StackOverflowError e) { for (Function f : fs) failed(f, "variables outside of the functions may have no type or a wrong one, because the pass that finds it broke off", e); }
                d.flushCache();
                try { Limit.provoked("results"); results(fs); } catch (RuntimeException | StackOverflowError e) { for (Function f : fs) failed(f, LOST, e); }
                for (Function f : maybe) if (!wide.contains(f.getEntryPoint())) f.setComment((f.getComment() == null ? "" : f.getComment() + "\n") + Marks.CHECK + "register 0 has a value at the end that nothing here reads; if the result has 64 bits, that is its right half");
                new Marks(p, d, monitor, (f, h) -> uses(f, h) | refit(f, h)).go(fs);
            } catch (RuntimeException | StackOverflowError e) { for (Function f : fs) failed(f, "the types, parameters, the result and other remarks may be missing, because the pass that works them out broke off", e); } finally { d.dispose(); }
        }

        /** the registers for parameters whose value on entry a function reads, in the order of the calling convention */
        List<Parameter> inputs(Function f, HighFunction h) throws Exception {
            List<Parameter> l = new ArrayList<>(); Set<Varnode> in = new HashSet<>(); for (Iterator<PcodeOpAST> i = h.getPcodeOps(); i.hasNext(); ) for (Varnode v : i.next().getInputs()) if (v != null && v.isInput() && v.isRegister() && (word != 8 || number(v))) in.add(v);
            VariableStorage[] all = f.getCallingConvention().getPotentialInputRegisterStorage(p); int last = -1; boolean floats = false; boolean[] read = new boolean[all.length]; int[] size = new int[all.length];
            for (int k = 0; k < all.length; k++) { Address a = all[k].getMinAddress(); for (Varnode v : in) if (v.getOffset() < a.getOffset() + word && v.getOffset() + v.getSize() > a.getOffset()) { read[k] = true; size[k] = Math.max(size[k], v.getSize()); } if (read[k]) { if (all[k].getRegister().getName().startsWith("f")) floats = true; else last = k; } }
            for (int k = 0; k < all.length; k++) {
                boolean fr = all[k].getRegister() != null && all[k].getRegister().getName().startsWith("f"); if (!read[k] && (fr || floats || k > last)) continue; Address a = all[k].getMinAddress();             // one in the middle that is not read is a parameter all the same
                l.add(new ParameterImpl("param_" + (l.size() + 1), fr ? size[k] == 4 ? FloatDataType.dataType : DoubleDataType.dataType : Undefined.getUndefinedDataType(word), new VariableStorage(p, new Varnode(a, fr && size[k] == 4 ? 4 : fr ? 8 : word)), p, SourceType.DEFAULT));
            }
            return order(l);
        }
        /** XPLINK: a number in a floating point register leaves its place among r1, r2 and r3 empty; that shows where it stands in the list */
        List<Parameter> order(List<Parameter> l) throws Exception {
            if (word != 8) return l; List<Parameter> fp = new ArrayList<>(), rest = new ArrayList<>(), out = new ArrayList<>(); Parameter[] r = new Parameter[3];
            for (Parameter q : l) { ghidra.program.model.lang.Register g = q.getRegister(); int k = g == null ? 0 : parameter(g.getBaseRegister()); if (g != null && (g.getName().startsWith("f") || g.getBaseRegister().getName().startsWith("v"))) fp.add(q); else if (k > 0 && r[k - 1] == null) r[k - 1] = q; else rest.add(q); }
            if (fp.isEmpty()) return l; for (int k = 0; k < 3; k++) if (r[k] != null) out.add(r[k]); else if (!fp.isEmpty()) out.add(fp.remove(0)); out.addAll(fp); out.addAll(rest);
            for (int k = 0; k < out.size(); k++) out.set(k, new ParameterImpl("param_" + (k + 1), out.get(k).getDataType(), out.get(k).getVariableStorage(), p, SourceType.DEFAULT)); return out;
        }

        // ------------------------------------------------------------ evidence
        static int kind(DataType t) {
            if (t instanceof TypeDef) t = ((TypeDef) t).getBaseDataType(); if (t instanceof AbstractFloatDataType) return WFLOAT; if (t instanceof Pointer) return WADDRESS; if (t instanceof BooleanDataType || Undefined.isUndefined(t)) return -1;
            return t instanceof AbstractIntegerDataType ? ((AbstractIntegerDataType) t).isSigned() ? WSIGNED : WUNSIGNED : -1;
        }
        Map<HighSymbol, int[]> seen; Set<HighSymbol> shown;
        void see(Varnode v, int what) {
            if (v == null || what < 0) return; HighVariable x = v.getHigh(); HighSymbol s = x == null ? null : x.getSymbol(); if (s == null) return;
            seen.computeIfAbsent(s, k -> new int[11])[what]++;
            if (what == ADDRESS && v.isAddress() && v.getAddress().isMemoryAddress() && v.getSize() == word) { DataType t = x.getDataType(); if (t instanceof Pointer q) targets.computeIfAbsent(v.getAddress(), k -> new HashSet<>()).add(q.getDataType() == null || q.getDataType() instanceof VoidDataType || q.getDataType().getLength() > 8 || q.getDataType() instanceof Structure ? "" : q.getDataType().getName()); if (t instanceof Pointer q && q.getDataType() != null) pointers.put(v.getAddress(), q); }
            if (v.isAddress() && v.getAddress().isMemoryAddress() && what < READ) { statics.computeIfAbsent(v.getAddress(), k -> new int[11])[what]++; }
        }
        boolean uses(Function f, HighFunction h) throws Exception {
            seen = new LinkedHashMap<>(); parts = new HashMap<>(); Iterator<PcodeOpAST> ops = h.getPcodeOps(); Map<Long, Varnode> away = new TreeMap<>(); others.clear();
            while (ops.hasNext()) {
                PcodeOpAST o = ops.next(); Varnode out = o.getOutput(); Varnode[] in = o.getInputs(); int c = o.getOpcode();
                for (Varnode v : in) if (v != null && v.getHigh() != null && v.getHigh().getSymbol() != null && v.getHigh().getSymbol().isParameter()) parts.computeIfAbsent(v.getHigh().getSymbol(), k -> new ArrayList<>()).add(v);
                for (Varnode v : in) if (v != null) { if (c != PcodeOp.INDIRECT && c != PcodeOp.MULTIEQUAL) see(v, READ); size(v); } if (out != null) { if (c != PcodeOp.INDIRECT && c != PcodeOp.MULTIEQUAL) see(out, WRITTEN); size(out); }
                switch (c) {
                    case PcodeOp.INT_SLESS: case PcodeOp.INT_SLESSEQUAL: case PcodeOp.INT_SDIV: case PcodeOp.INT_SREM: case PcodeOp.INT_SCARRY: case PcodeOp.INT_SBORROW: for (Varnode v : in) see(v, SIGNED); if (c == PcodeOp.INT_SDIV || c == PcodeOp.INT_SREM) see(out, SIGNED); break;
                    case PcodeOp.INT_SEXT: case PcodeOp.FLOAT_INT2FLOAT: see(in[0], SIGNED); if (c == PcodeOp.INT_SEXT) see(out, WSIGNED); else see(out, FLOAT); break;
                    case PcodeOp.INT_SRIGHT: see(in[0], SIGNED); see(out, SIGNED); break;
                    case PcodeOp.INT_2COMP: see(in[0], WSIGNED); see(out, WSIGNED); break;
                    case PcodeOp.INT_LESS: case PcodeOp.INT_LESSEQUAL: case PcodeOp.INT_DIV: case PcodeOp.INT_REM: case PcodeOp.INT_CARRY: for (Varnode v : in) see(v, UNSIGNED); if (c == PcodeOp.INT_DIV || c == PcodeOp.INT_REM) see(out, UNSIGNED); break;
                    case PcodeOp.INT_ZEXT: see(in[0], UNSIGNED); see(out, WUNSIGNED); break;
                    case PcodeOp.INT_RIGHT: see(in[0], UNSIGNED); see(out, UNSIGNED); break;
                    case PcodeOp.FLOAT_ADD: case PcodeOp.FLOAT_SUB: case PcodeOp.FLOAT_MULT: case PcodeOp.FLOAT_DIV: case PcodeOp.FLOAT_NEG: case PcodeOp.FLOAT_ABS: case PcodeOp.FLOAT_SQRT: case PcodeOp.FLOAT_FLOAT2FLOAT: case PcodeOp.FLOAT_CEIL: case PcodeOp.FLOAT_FLOOR: case PcodeOp.FLOAT_ROUND: see(out, FLOAT); for (Varnode v : in) see(v, FLOAT); break;
                    case PcodeOp.FLOAT_LESS: case PcodeOp.FLOAT_LESSEQUAL: case PcodeOp.FLOAT_EQUAL: case PcodeOp.FLOAT_NOTEQUAL: case PcodeOp.FLOAT_NAN: case PcodeOp.FLOAT_TRUNC: for (Varnode v : in) see(v, FLOAT); break;
                    case PcodeOp.LOAD: see(in[1], ADDRESS); see(out, OTHER); break;
                    case PcodeOp.STORE: see(in[1], ADDRESS); see(in[2], OTHER); break;
                    case PcodeOp.COPY: case PcodeOp.CAST: case PcodeOp.MULTIEQUAL: for (Varnode v : in) { if (v.getHigh() != null && out.getHigh() != null) { see(out, kind(v.getHigh().getDataType())); see(v, kind(out.getHigh().getDataType())); } } break;
                    case PcodeOp.INT_ADD: case PcodeOp.INT_SUB: case PcodeOp.INT_MULT: case PcodeOp.INT_EQUAL: case PcodeOp.INT_NOTEQUAL: case PcodeOp.INT_AND: case PcodeOp.INT_OR: case PcodeOp.INT_XOR: case PcodeOp.INT_LEFT: for (Varnode v : in) see(v, OTHER); see(out, OTHER); break;
                    case PcodeOp.CALLOTHER: { String n = p.getLanguage() instanceof ghidra.app.plugin.processors.sleigh.SleighLanguage l ? l.getUserDefinedOpName((int) in[0].getOffset()) : null; if (n != null && n.startsWith("hex_from_") && !n.endsWith("float") && in.length > 1) see(in[1], SIGNED); break; }
                    case PcodeOp.PTRSUB: case PcodeOp.PTRADD: see(in[0], ADDRESS); if (c == PcodeOp.PTRSUB && in[0].isRegister() && in[1].isConstant() && in[0].getHigh() != null) { Varnode before = away.put(in[1].getOffset(), out); if (before != null) others.computeIfAbsent(in[1].getOffset(), k -> new ArrayList<>()).add(before); } break;
                    case PcodeOp.CALL: case PcodeOp.CALLIND:
                        Function g = c == PcodeOp.CALL ? p.getFunctionManager().getFunctionAt(in[0].getAddress()) : null; if (g != null && out != null && out.getDescendants().hasNext()) wanted.add(g.getEntryPoint()); if (g != null && !g.hasNoReturn() && never(o.getSeqnum().getTarget())) { (g.isThunk() ? g.getThunkedFunction(true) : g).setNoReturn(true); left = true; }
                        if (g != null) for (int k = 1; k < in.length && k <= g.getParameterCount(); k++) see(in[k], kind(g.getParameter(k - 1).getDataType())); break;
                    default:
                }
            }
            if (left) { left = false; d.flushCache(); } more = false; PrototypeModel model = p.getCompilerSpec().getCallingConvention(h.getFunctionPrototype().getModelName()); Long from = model == null ? null : model.getStackParameterOffset(); if (from != null) for (long o : away.keySet()) more |= o >= from && o < 0x10000; addressed = away.keySet(); boolean changed = home(f, h, away) | formats(f, h) | pointers(f, h); return frame(f, h, away) | whole(h) | changed;
        }
        private boolean left;
        /** the C compiler puts a jump into X'0088', which is no instruction, behind the call of a function that is declared never to come back */
        boolean never(Address call) {
            try { Address a = p.getListing().getInstructionAt(call).getMaxAddress().add(1); byte[] b = new byte[10]; if (p.getMemory().getBytes(a, b) != 10) return false; int k = b[0] == 7 && (b[1] & 0xf0) == 0 ? 2 : 0; return Arrays.equals(b, k, k + 8, new byte[] { (byte) 0xa7, (byte) 0xf4, 0, 3, 0x47, 0, 0, (byte) 0x88 }, 0, 8); } catch (Exception e) { return false; }
        }
        void size(Varnode v) { if (v.isAddress() && v.getAddress().isMemoryAddress() && v.getSize() <= 8) sizes.computeIfAbsent(v.getAddress(), k -> new TreeMap<>()).merge(v.getSize(), 1, Integer::sum); }

        DataType choose(int size, int[] t) {
            if ((size == 8 || size == 4) && !hex && (t[FLOAT] > 0 || t[WFLOAT] > 0 && t[SIGNED] + t[UNSIGNED] + t[ADDRESS] + t[WADDRESS] == 0)) return size == 8 ? DoubleDataType.dataType : FloatDataType.dataType;
            if (size == word && t[ADDRESS] + t[WADDRESS] > 0) return null; boolean s = t[SIGNED] > 0 || t[UNSIGNED] == 0 && t[WSIGNED] > 0; if (!s && t[UNSIGNED] + t[WUNSIGNED] + t[OTHER] == 0) return null;
            if (hex && size == 8) return null;
            switch (size) {
                case 8: return word == 8 ? s ? LongDataType.dataType : UnsignedLongDataType.dataType : s ? LongLongDataType.dataType : UnsignedLongLongDataType.dataType;
                case 4: return s ? IntegerDataType.dataType : UnsignedIntegerDataType.dataType; case 2: return s ? ShortDataType.dataType : UnsignedShortDataType.dataType; case 1: return s ? SignedByteDataType.dataType : ByteDataType.dataType; default: return null;
            }
        }
        // ------------------------------------------------------------ variables
        /** one variable of the frame; with XPLINK the frame goes on behind place 0, where Ghidra's own way to name a place in the frame ends */
        /** a byte of a table of mixed parts: the decompiler writes a number that is stored into a table of "byte" as one number for each byte, and into this one as it is */
        static final DataType BYTES = new TypedefDataType(new CategoryPath("/frames"), "uchar", Undefined1DataType.dataType);
        boolean place(Function f, DataType t, long at) {
            try { f.addLocalVariable(at < 0 && at + t.getLength() > 0 ? new LocalVariableImpl(null, 0, t, new VariableStorage(p, new Varnode(p.getAddressFactory().getStackSpace().getAddress(at), t.getLength())), p) : new LocalVariableImpl(null, t, (int) at, p), SourceType.ANALYSIS); return true; }
            catch (Exception e) { failed(f, "the variable at " + (at < 0 ? "-" : "") + "0x" + Long.toHexString(Math.abs(at)) + " in the stack frame has " + t.getLength() + " bytes, but stands here in parts", e); return false; }
        }
        /** a member function of a class has the linkage of all others here */
        private String linkage(HighFunction h) { String s = h.getFunctionPrototype().getModelName(); return "__thiscall".equals(s) ? p.getCompilerSpec().getDefaultCallingConvention().getName() : s; }
        /** a call through a pointer: the decompiler guesses its arguments. A register for parameters that was set on the straight way to the call and is read by nobody is one */
        boolean pointers(Function f, HighFunction h) {
            boolean changed = guessed(f, h); if (word != 8 || !"__xplink".equals(linkage(h))) { if (changed) d.flushCache(); return changed; }
            for (Iterator<PcodeOpAST> it = h.getPcodeOps(); it.hasNext(); ) {
                PcodeOpAST o = it.next(); if (o.getOpcode() != PcodeOp.CALLIND) continue; Address call = o.getSeqnum().getTarget(); int have = o.getNumInputs() - 1; if (have >= 3 || asked.contains(call)) continue;
                boolean real = false; for (int k = 1; k <= have; k++) real |= o.getInput(k).getHigh() != null && o.getInput(k).getHigh().getDataType() instanceof AbstractFloatDataType; if (real) continue;
                int n = 0; boolean[] read = new boolean[4], done = new boolean[4]; boolean object = false; Instruction i = p.getListing().getInstructionAt(call); if (i == null) continue;
                for (int steps = 0; steps < 64; steps++) {
                    if (i.getReferenceIteratorTo().hasNext() && steps > 0) { boolean joined = false; for (ghidra.program.model.symbol.ReferenceIterator r = i.getReferenceIteratorTo(); r.hasNext(); ) joined |= r.next().getReferenceType().isJump(); Instruction before = i.getPrevious(); Address only = joined ? only(i) : null; if (joined && only != null && (before == null || !before.hasFallthrough())) { i = p.getListing().getInstructionAt(only); if (i == null) break; i = i.getNext(); if (i == null) break; } else if (joined && !(have == 0 && n == 0)) break; }
                    i = i.getPrevious(); if (i == null || !f.getBody().contains(i.getAddress()) || !i.hasFallthrough() && !i.getFlowType().isJump() || i.getFlowType().isCall()) break;
                    for (Object x : i.getResultObjects()) { int k = parameter(x); if (k > 0 && !done[k]) { done[k] = true; if (!read[k]) n = Math.max(n, k); else object |= k == 1; } }
                    for (Object x : i.getInputObjects()) { int k = parameter(x); if (k > 0 && !done[k]) read[k] = true; }
                }
                if (n == 0 && have == 0) { Arguments.Ready ready = Arguments.at(p, f, call, "__xplink"); if (ready.real() == 0) n = Math.min(3, ready.count()); } if (DEBUG) System.err.println("POINTER " + call + " have " + have + " n " + n + " " + object);
                if (n == 0 && have == 0 && object) { n = 1; Marks.mark(p, call, "register 1 has this value here; whether it is an argument is not certain"); } if (n <= have) continue; asked.add(call);
                try {
                    FunctionDefinitionDataType d = new FunctionDefinitionDataType("call_" + call, p.getDataTypeManager()); ParameterDefinition[] a = new ParameterDefinition[n]; for (int k = 0; k < n; k++) a[k] = new ParameterDefinitionImpl(null, Undefined.getUndefinedDataType(8), null);
                    d.setArguments(a); d.setReturnType(Undefined.getUndefinedDataType(8)); d.setCallingConvention("__xplink"); HighFunctionDBUtil.writeOverride(f, call, d); changed = true;
                } catch (Exception e) { Marks.mark(p, call, "register " + n + " is set for this call, but is not an argument here"); }
            }
            if (changed) d.flushCache(); return changed;
        }
        /** a call of a function of which only the name is here, or with standard linkage through an address, or with any number of arguments and a format that is not in the program: the text gets every word that the machine code puts into the parameter list or into registers for it */
        private boolean guessed(Function f, HighFunction h) {
            boolean changed = false;
            for (Iterator<PcodeOpAST> it = h.getPcodeOps(); it.hasNext(); ) {
                PcodeOpAST o = it.next(); int c = o.getOpcode(); if (c != PcodeOp.CALL && c != PcodeOp.CALLIND) continue; Address call = o.getSeqnum().getTarget(); Function g = c == PcodeOp.CALL ? p.getFunctionManager().getFunctionAt(o.getInput(0).getAddress()) : null; String how = Marks.convention(p, g);
                boolean varying = g != null && g.hasVarArgs() && !Machine.is(g.getEntryPoint().getOffset()) && !told(o, g);
                if (asked.contains(call) || (c == PcodeOp.CALL ? !Runtime.unknown(g) && !varying : !how.equals("__le"))) continue; Arguments.Ready a = Arguments.at(p, f, call, how); int n = g == null || varying ? a.count() : a.guess(); if (n <= Marks.words(o, word) || a.real() != 0) continue; asked.add(call);
                try {
                    FunctionDefinitionDataType t = new FunctionDefinitionDataType(g == null ? "call_" + call : g.getName(), p.getDataTypeManager()); ParameterDefinition[] q = new ParameterDefinition[n]; for (int k = 0; k < n; k++) q[k] = new ParameterDefinitionImpl(null, varying && k < g.getParameterCount() ? g.getParameter(k).getDataType() : Undefined.getUndefinedDataType(word), null);
                    t.setArguments(q); t.setReturnType(varying ? g.getReturnType() : Undefined.getUndefinedDataType(word)); t.setCallingConvention(how); int same = Integer.numberOfTrailingZeros(~(a.through() >> 1));
                    if (f.getParameterCount() == 0 && same > 0 && !f.getSignatureSource().isHigherPriorityThan(SourceType.ANALYSIS)) { List<Parameter> own = new ArrayList<>(); for (int k = 0; k < same; k++) own.add(new ParameterImpl(null, Undefined.getUndefinedDataType(word), p)); f.replaceParameters(own, Function.FunctionUpdateType.DYNAMIC_STORAGE_FORMAL_PARAMS, true, SourceType.ANALYSIS); }
                    HighFunctionDBUtil.writeOverride(f, call, t); changed = true;
                } catch (Exception e) { /* the remark at the call says that they are missing */ }
            }
            return changed;
        }
        /** the one place from which a jump comes here */
        private Address only(Instruction i) { Address a = null; for (ghidra.program.model.symbol.ReferenceIterator r = i.getReferenceIteratorTo(); r.hasNext(); ) { ghidra.program.model.symbol.Reference x = r.next(); if (!x.getReferenceType().isJump()) continue; if (a != null) return null; a = x.getFromAddress(); } return a; }
        private static int parameter(Object x) { if (!(x instanceof ghidra.program.model.lang.Register r)) return 0; String s = r.getName(); return s.length() < 2 || s.charAt(0) != 'r' || s.length() > 2 && Character.isDigit(s.charAt(2)) ? 0 : s.charAt(1) >= '1' && s.charAt(1) <= '3' ? s.charAt(1) - '0' : 0; }
        private static final Map<String, Integer> FORMAT = Map.of("printf", 1, "fprintf", 2, "sprintf", 2, "snprintf", 3, "scanf", 1, "fscanf", 2, "sscanf", 2);
        private static Varnode origin(Varnode v) { for (int k = 0; k < 6 && v.getDef() != null; k++) { PcodeOp q = v.getDef(); if (q.getOpcode() == PcodeOp.COPY || q.getOpcode() == PcodeOp.CAST) v = q.getInput(0); else if (q.getOpcode() == PcodeOp.PTRSUB && q.getInput(0).isConstant() && q.getInput(0).getOffset() == 0) v = q.getInput(1); else break; } return v; }
        /** a call whose format text stands in the program: that says how many arguments there are */
        static boolean told(PcodeOp o, Function g) { Integer at = g == null ? null : FORMAT.get(Runtime.plain(g.getName())); if (at == null || o.getNumInputs() <= at) return false; Varnode v = origin(o.getInput(at)); return v.isConstant() || v.isAddress(); }
        private final Set<Address> asked = new HashSet<>();
        /** a call with a format text gets the arguments that the text asks for: the decompiler does not see one that stands in its register already, as the result of the call before */
        boolean formats(Function f, HighFunction h) {
            boolean changed = false;
            for (Iterator<PcodeOpAST> it = h.getPcodeOps(); it.hasNext(); ) {
                PcodeOpAST o = it.next(); if (o.getOpcode() != PcodeOp.CALL) continue; Function g = p.getFunctionManager().getFunctionAt(o.getInput(0).getAddress()); Integer at = g == null ? null : FORMAT.get(Runtime.plain(g.getName())); if (at == null || o.getNumInputs() <= at || !g.hasVarArgs()) continue;
                Varnode v = origin(o.getInput(at));
                if (!v.isConstant() && !v.isAddress()) continue; StringBuilder s = new StringBuilder(); try { byte[] b = new byte[2048]; int n = p.getMemory().getBytes(p.getAddressFactory().getDefaultAddressSpace().getAddress(v.getOffset()), b), e = 0; boolean ascii = false; while (e < n && b[e] != 0) ascii |= b[e++] == 0x25; if (e == n) continue; for (int k = 0; k < e; k++) if (!ascii) s.append(b[k] == 0x6c ? '%' : ZosUtil.ebcdicName(b, k, 1)); else s.append((char) (b[k] & 255)); if (ascii && s.indexOf("%") < 0) continue; } catch (Exception x) { continue; }
                TreeMap<Integer, DataType> places = new TreeMap<>(); int signs = 0, understood = 0; for (int k = 0; k < s.length(); k++) if (s.charAt(k) == '%') signs++; List<DataType> l = new ArrayList<>(); boolean real = false, in = Runtime.plain(g.getName()).contains("scanf"); java.util.regex.Matcher m = java.util.regex.Pattern.compile("%([0-9]+[$])?([-+ #0']*)(\\*|[0-9]*)(?:\\.(\\*|[0-9]*))?(hh|ll|[hlLqjzt])?([a-zA-Z%])").matcher(s);
                while (m.find()) { char c = m.group(6).charAt(0); understood += c == '%' ? 2 : 1; if (c == '%') continue; if (m.group(1) != null && in) { understood = -1; break; } if (in) { if (!"*".equals(m.group(3))) l.add(new PointerDataType(VoidDataType.dataType, p.getDataTypeManager())); continue; } if ("*".equals(m.group(3))) l.add(IntegerDataType.dataType); if ("*".equals(m.group(4))) l.add(IntegerDataType.dataType);
                    String w = m.group(5) == null ? "" : m.group(5); boolean wide = word == 8 && (w.startsWith("l") || w.equals("j") || w.equals("z") || w.equals("t") || w.equals("q")); real |= "fFeEgGaA".indexOf(c) >= 0; (m.group(1) == null ? l : new AbstractList<DataType>() { public DataType get(int k) { return null; } public int size() { return 0; } public boolean add(DataType t) { places.put(Integer.parseInt(m.group(1).substring(0, m.group(1).length() - 1)), t); return true; } }).add(c == 's' ? new PointerDataType(CharDataType.dataType, p.getDataTypeManager()) : c == 'p' || c == 'n' ? new PointerDataType(VoidDataType.dataType, p.getDataTypeManager()) : wide ? "di".indexOf(c) >= 0 ? LongDataType.dataType : UnsignedLongDataType.dataType : "dic".indexOf(c) >= 0 ? IntegerDataType.dataType : UnsignedIntegerDataType.dataType); }
                if (understood != signs) continue; if (!places.isEmpty()) { if (!l.isEmpty() || places.lastKey() != places.size()) continue; l.addAll(places.values()); }
                Address call = o.getSeqnum().getTarget(); int have = o.getNumInputs() - 1; if (have == at + l.size() || l.size() > 40 || real && have > at || !asked.add(call)) continue;
                if (real || word != 8 && s.indexOf("ll") >= 0) { Marks.mark(p, call, "the format asks for " + l.size() + " values, " + (have - at) + " stand here"); continue; }
                try {
                    FunctionDefinitionDataType d = new FunctionDefinitionDataType(g.getName(), p.getDataTypeManager()); List<ParameterDefinition> a = new ArrayList<>(); for (int k = 0; k < at; k++) a.add(new ParameterDefinitionImpl(null, g.getParameter(k).getDataType(), null)); for (DataType t : l) a.add(new ParameterDefinitionImpl(null, t, null));
                    d.setArguments(a.toArray(new ParameterDefinition[0])); d.setReturnType(g.getReturnType()); d.setCallingConvention(g.getCallingConventionName()); HighFunctionDBUtil.writeOverride(f, call, d); changed = true;
                } catch (Exception x) { Marks.mark(p, call, "the format asks for " + l.size() + " values, " + (have - at) + " stand here"); }
            }
            if (changed) d.flushCache(); return changed;
        }
        /** XPLINK, 64 bits: the caller keeps 8 bytes for each parameter in a register. Code that is not optimised puts the whole register there and reads the end of it, as long as the parameter is: that end becomes a number of its own, with its sign */
        private Set<Long> homes = Set.of(); private final Map<String, DataType> homeTypes = new HashMap<>();        // by function and register
        boolean home(Function f, HighFunction h, Map<Long, Varnode> away) {
            homes = new HashSet<>(); if (word != 8 || !"__xplink".equals(linkage(h))) return false; boolean changed = false;
            for (int k = 0; k < 3; k++) {
                long at = 2176 + 8 * k, register = p.getRegister("r" + (k + 1)).getOffset(); boolean stored = false, whole = false; int n = 0, signed = 0, unsigned = 0; List<Varnode> ends = new ArrayList<>();
                for (Iterator<PcodeOpAST> it = h.getPcodeOps(); it.hasNext() && !whole; ) {
                    PcodeOpAST o = it.next(); int c = o.getOpcode(); Varnode w = o.getOutput();
                    if (w != null && w.getAddress().isStackAddress() && w.getOffset() >= at && w.getOffset() < at + 8 && c != PcodeOp.INDIRECT && c != PcodeOp.MULTIEQUAL) { if (w.getOffset() + w.getSize() != at + 8) whole = true; else if (w.getSize() == 8) stored |= incoming(w, register, 0); else n = Math.max(n, w.getSize()); }
                    if (c == PcodeOp.INDIRECT && w != null && w.getAddress().isStackAddress() && w.getOffset() == at && w.getSize() == 8 && !o.getInput(0).getAddress().equals(w.getAddress())) stored |= incoming(o.getInput(0), register, 0);
                    if (c == PcodeOp.INDIRECT || c == PcodeOp.MULTIEQUAL) continue;
                    for (int q = 0; q < o.getNumInputs(); q++) {
                        Varnode v = o.getInput(q); if (v == null || !v.getAddress().isStackAddress() || v.getOffset() < at || v.getOffset() >= at + 8) continue;
                        if (v.getOffset() == at && v.getSize() == 8) { if (c != PcodeOp.SUBPIECE || q != 0 || o.getInput(1).getOffset() != 0) { whole = true; break; } n = Math.max(n, w.getSize()); ends.add(w); }
                        else if (v.getOffset() + v.getSize() == at + 8) { n = Math.max(n, v.getSize()); ends.add(v); } else { whole = true; break; }
                    }
                }
                for (long a : away.keySet()) if (a >= at && a < at + 8) { if (a == at) whole = true; else n = Math.max(n, (int) (at + 8 - a)); }
                if (whole || !stored || n != 1 && n != 2 && n != 4) continue; homes.add(at); boolean there = false; for (Variable v : f.getLocalVariables()) there |= v.isStackVariable() && v.getStackOffset() == at && v.getDataType() instanceof Structure; if (there) continue;
                Set<Varnode> done = new HashSet<>(); while (!ends.isEmpty()) { Varnode v = ends.remove(ends.size() - 1); if (!done.add(v)) continue; for (Iterator<PcodeOp> d = v.getDescendants(); d.hasNext(); ) { PcodeOp o = d.next(); switch (o.getOpcode()) {
                    case PcodeOp.COPY: case PcodeOp.CAST: ends.add(o.getOutput()); break; case PcodeOp.SUBPIECE: break;
                    case PcodeOp.INT_SEXT: case PcodeOp.INT_SLESS: case PcodeOp.INT_SLESSEQUAL: case PcodeOp.INT_SDIV: case PcodeOp.INT_SREM: case PcodeOp.INT_SRIGHT: signed++; break;
                    case PcodeOp.INT_ZEXT: case PcodeOp.INT_LESS: case PcodeOp.INT_LESSEQUAL: case PcodeOp.INT_DIV: case PcodeOp.INT_REM: case PcodeOp.INT_RIGHT: unsigned++; break; default: } } }
                boolean s = signed > 0 || unsigned == 0; DataType t = n == 4 ? s ? IntegerDataType.dataType : UnsignedIntegerDataType.dataType : n == 2 ? s ? ShortDataType.dataType : UnsignedShortDataType.dataType : signed > 0 ? SignedByteDataType.dataType : CharDataType.dataType;
                homeTypes.put(f.getEntryPoint().getOffset() + ":" + register / 8, t); StructureDataType x = new StructureDataType(new CategoryPath("/parameters"), "home_" + t.getName(), 0, p.getDataTypeManager()); x.add(Undefined.getUndefinedDataType(4), "high", "not a part of the parameter"); if (n < 4) x.add(Undefined.getUndefinedDataType(2), "mid", "not a part of the parameter"); if (n < 2) x.add(Undefined.getUndefinedDataType(1), "low", "not a part of the parameter"); x.add(t, "value", null);
                for (Variable v : f.getLocalVariables()) if (v.isStackVariable() && v.getStackOffset() >= at && v.getStackOffset() < at + 8) f.removeVariable(v);
                try { f.addLocalVariable(new LocalVariableImpl("param_" + (k + 1) + "_home", p.getDataTypeManager().resolve(x, DataTypeConflictHandler.REPLACE_HANDLER), (int) at, p), SourceType.ANALYSIS); changed = true; } catch (Exception e) { homes.remove(at); failed(f, "parameter " + (k + 1) + " in the stack frame has no type", e); }
            }
            if (changed) d.flushCache(); return changed;
        }
        /** the contents of this register at the start of the function */
        private boolean incoming(Varnode v, long register, int deep) {
            if (v.isInput()) return v.isRegister() && v.getOffset() >= register && v.getOffset() < register + 8; PcodeOp o = v.getDef(); if (o == null || deep > 6) return false;
            switch (o.getOpcode()) { case PcodeOp.COPY: case PcodeOp.CAST: case PcodeOp.INT_ZEXT: case PcodeOp.INT_SEXT: return incoming(o.getInput(0), register, deep + 1); case PcodeOp.PIECE: return incoming(o.getInput(0), register, deep + 1) && incoming(o.getInput(1), register, deep + 1); default: return false; }
        }
        /** variables in the stack frame; one that is read but written nowhere, behind one whose address went to another function, is a part of that one */
        boolean frame(Function f, HighFunction h, Map<Long, Varnode> away) throws Exception {
            flows(h); long top = "__xplink".equals(linkage(h)) ? 2048 : 0;           // the frame ends where that of the caller begins
            boolean changed = false; List<HighSymbol> own = new ArrayList<>(); Iterator<HighSymbol> it = h.getLocalSymbolMap().getSymbols();
            while (it.hasNext()) { HighSymbol s = it.next(); if (!s.isParameter() && s.getStorage().isStackStorage() && !s.isTypeLocked() && !homes.contains(s.getStorage().getStackOffset() & ~7L)) own.add(s); }
            own.sort(Comparator.comparingLong(s -> s.getStorage().getStackOffset()));
            if (DEBUG) System.err.println("FRAME " + f.getName() + " " + own.stream().map(s -> s.getName() + ":" + s.getSize()).toList() + " away " + away.keySet() + " taken " + taken + " given " + given);
            for (int k = 0; k < own.size(); k++) {
                HighSymbol s = own.get(k); int[] t = seen.getOrDefault(s, new int[11]).clone(); long at = s.getStorage().getStackOffset(); int n = s.getSize(); if (k + 1 < own.size() && own.get(k + 1).getStorage().getStackOffset() < at + n) continue;
                if (at < top && away.containsKey(at) && passed(away.get(at))) {
                    // what follows and has a value that was not set here, or is set and not read here, belongs to the thing whose address the other function got: a structure or a table
                    int parts = 1; long known = extents(at, away.get(at)); boolean equal = n <= 8; for (int i = 1; k + i < own.size(); i++) { long o = own.get(k + i).getStorage().getStackOffset(); if (known > 0) { if (o >= at + known) break; parts = i + 1; continue; } if (o >= top || away.containsKey(o) && passed(away.get(o))) break; if (inside(taken, o, own.get(k + i).getSize()) || inside(given, o, own.get(k + i).getSize())) parts = i + 1; }
                    if (parts > 1) {
                        for (int i = 1; i < parts; i++) { HighSymbol q = own.get(k + i); int[] u = seen.getOrDefault(q, new int[11]); for (int j = 0; j < t.length; j++) t[j] += u[j]; equal &= q.getSize() == n && q.getStorage().getStackOffset() == at + (long) i * n; }
                        long all = Math.min(top, k + parts < own.size() ? own.get(k + parts).getStorage().getStackOffset() : top) - at; if (known > 0) all = Math.max(known, own.get(k + parts - 1).getStorage().getStackOffset() + own.get(k + parts - 1).getSize() - at); boolean real = false; for (int i = 0; i < parts; i++) { HighSymbol q = own.get(k + i); real |= !hex && q.getSize() <= 8 && seen.getOrDefault(q, new int[11])[FLOAT] > 0; }
                        if (real && !(equal && choose(n, t) instanceof AbstractFloatDataType)) { changed |= place(f, structure(f, own.subList(k, k + parts), at, (int) all), at); k += parts - 1; continue; }
                        equal &= all % n == 0; DataType e = equal ? choose(n, t) : null; if (e == null) { equal &= n == word || n == 1; e = equal && n > 1 ? n == 8 ? UnsignedLongDataType.dataType : UnsignedIntegerDataType.dataType : ByteDataType.dataType; }    // not "undefined": such a type would be found anew every time
                        for (Variable v : f.getLocalVariables()) if (v.isStackVariable() && v.getStackOffset() + v.getLength() > at && v.getStackOffset() < at + all) f.removeVariable(v);
                        changed |= place(f, equal ? new ArrayDataType(e, (int) (all / n), n) : new ArrayDataType(BYTES, (int) all, 1), at); k += parts - 1; continue;
                    }
                }
                if (DEBUG) System.err.println("SHAPE " + f.getName() + " " + s.getName() + " " + s.getDataType() + " " + n + " " + Arrays.toString(t) + " " + choose(n, t));
                DataType is = s.getDataType(), c = choose(n, t); boolean number = is instanceof AbstractIntegerDataType || is instanceof AbstractFloatDataType; if (!Undefined.isUndefined(is) && !number) continue; if (c == null && number) c = is;
                if (c != null) changed |= put(s, c);                      // also what the decompiler has found out: it does not always find it again
            }
            if (changed) d.flushCache(); return changed;
        }
        boolean put(HighSymbol s, DataType t) { try { HighFunctionDBUtil.updateDBVariable(s, null, t, SourceType.ANALYSIS); return true; } catch (Exception e) { Msg.warn(ShapesAnalyzer.class, s.getName() + ": " + e); return false; } }
        /** a structure in the frame with a number in floating point: as a table of bytes its parts would be taken for whole numbers */
        DataType structure(Function f, List<HighSymbol> l, long at, int all) throws Exception {
            StructureDataType s = new StructureDataType(new CategoryPath("/frames"), f.getName() + String.format("_%x", Math.abs(at)), all, p.getDataTypeManager()); StringBuilder b = new StringBuilder("the variable at offset " + at + " of the frame is a structure:");
            for (HighSymbol q : l) { int n = q.getSize(), o = (int) (q.getStorage().getStackOffset() - at); if (o + n > all) break; DataType t = n <= 8 ? choose(n, seen.getOrDefault(q, new int[11])) : null; if (t == null) t = n == 1 || n == 2 || n == 4 || n == 8 ? Undefined.getUndefinedDataType(n) : new ArrayDataType(ByteDataType.dataType, n, 1); String name = String.format("f%x", o); s.replaceAtOffset(o, t, n, name, null); b.append(" ").append(o).append(" ").append(t.getName()).append(" ").append(name).append(";"); }
            f.setComment((f.getComment() == null ? "" : f.getComment() + "\n") + b); return p.getDataTypeManager().resolve(s, DataTypeConflictHandler.REPLACE_HANDLER);
        }
        /** offsets in the frame that are read although nothing here has set them, and that are set although nothing here reads them */
        Set<Long> taken, given;
        void flows(HighFunction h) {
            taken = new TreeSet<>(); given = new TreeSet<>(); Iterator<PcodeOpAST> it = h.getPcodeOps();
            while (it.hasNext()) {
                PcodeOpAST o = it.next(); Varnode w = o.getOutput(); if (o.getOpcode() == PcodeOp.INDIRECT && w != null && w.getAddress().isStackAddress() && !w.getAddress().equals(o.getInput(0).getAddress()) && !o.getInput(0).isInput() && !used(w, new HashSet<>())) given.add(w.getOffset());      // a value on its way into the frame, right before a call
                if (o.getOpcode() == PcodeOp.INDIRECT || o.getOpcode() == PcodeOp.MULTIEQUAL) continue;
                for (Varnode v : o.getInputs()) if (v != null && v.getAddress().isStackAddress() && unset(v, new HashSet<>())) taken.add(v.getOffset());
                if (w != null && w.getAddress().isStackAddress() && !used(w, new HashSet<>())) given.add(w.getOffset());
            }
        }
        /** the other places where the same address in the frame is taken */
        private final Map<Long, List<Varnode>> others = new HashMap<>();
        private long extents(long at, Varnode v) { long n = extent(v); for (Varnode x : others.getOrDefault(at, List.of())) { long m = extent(x); if (n == 0 || m == 0) return 0; n = Math.max(n, m); } return n; }
        static boolean inside(Set<Long> s, long from, int n) { for (long o : s) if (o >= from && o < from + n) return true; return false; }
        static boolean unset(Varnode v, Set<Varnode> done) {
            if (!done.add(v)) return false; PcodeOp o = v.getDef(); if (o == null) return v.isInput(); if (o.getOpcode() == PcodeOp.INDIRECT) return unset(o.getInput(0), done); if (o.getOpcode() != PcodeOp.MULTIEQUAL) return false;
            for (Varnode x : o.getInputs()) if (unset(x, done)) return true; return false;
        }
        static boolean used(Varnode v, Set<Varnode> done) { if (!done.add(v)) return false; Iterator<PcodeOp> it = v.getDescendants(); while (it.hasNext()) { PcodeOp o = it.next(); if (o.getOpcode() != PcodeOp.INDIRECT && o.getOpcode() != PcodeOp.MULTIEQUAL || used(o.getOutput(), done)) return true; } return false; }
        private static final Set<String> SPAN = Set.of("memcpy", "memmove", "memset", "memcmp", "bcopy", "bzero", "bcmp");
        /** how many bytes from an address on are used, where it goes only to functions that are told so by a number; 0 where that is not known */
        long extent(Varnode v) {
            long n = 0; Deque<Varnode> todo = new ArrayDeque<>(List.of(v)); Set<Varnode> done = new HashSet<>();
            while (!todo.isEmpty()) { Varnode x = todo.pop(); if (!done.add(x)) continue; for (Iterator<PcodeOp> it = x.getDescendants(); it.hasNext(); ) { PcodeOp o = it.next(); switch (o.getOpcode()) {
                case PcodeOp.COPY: case PcodeOp.CAST: todo.add(o.getOutput()); break; case PcodeOp.LOAD: case PcodeOp.INDIRECT: case PcodeOp.INT_EQUAL: case PcodeOp.INT_NOTEQUAL: break;
                case PcodeOp.CALL: { Function g = p.getFunctionManager().getFunctionAt(o.getInput(0).getAddress()); Varnode l = o.getNumInputs() < 3 ? null : o.getInput(o.getNumInputs() - 1); if (g == null || !SPAN.contains(g.getName()) || !l.isConstant() || l == x) return 0; n = Math.max(n, l.getOffset()); break; }
                default: return 0; } } }
            return n > 0 && n < 1 << 20 ? n : 0;
        }
        /** does an address go to another function or into storage */
        boolean passed(Varnode v) {
            Deque<Varnode> todo = new ArrayDeque<>(List.of(v)); Set<Varnode> done = new HashSet<>(), chosen = new HashSet<>();     // chosen: may be this address or another one, so that a place behind it is not seen as one in the frame
            while (!todo.isEmpty()) { Varnode x = todo.pop(); if (!done.add(x)) continue; Iterator<PcodeOp> it = x.getDescendants(); while (it.hasNext()) { PcodeOp o = it.next(); int c = o.getOpcode(); if (c == PcodeOp.CALL || c == PcodeOp.CALLIND || c == PcodeOp.STORE && o.getInput(2) == x) return true;
                if (chosen.contains(x) && (c == PcodeOp.INT_ADD || c == PcodeOp.PTRADD || c == PcodeOp.PTRSUB)) return true; if (o.getOutput() != null && (c == PcodeOp.MULTIEQUAL || chosen.contains(x))) chosen.add(o.getOutput()); if (c == PcodeOp.COPY || c == PcodeOp.CAST || c == PcodeOp.MULTIEQUAL) todo.add(o.getOutput()); } }
            return false;
        }
        Address end;
        /** a variable in static storage without a type: as wide as it is read and written most often */
        /** static variables that hold an address, and what stands there: with several answers it is an address of bytes, and each use says its width */
        final Map<Address, Set<String>> targets = new HashMap<>(); final Map<Address, Pointer> pointers = new HashMap<>();
        void variable(Address a, int[] t) {
            TreeMap<Integer, Integer> z = sizes.get(a); if (z == null || p.getMemory().getBlock(a) == null) return; int n = 0, most = 0; if (end != null && a.compareTo(end) < 0) return;
            for (Map.Entry<Integer, Integer> e : z.entrySet()) if (e.getValue() >= most) { n = e.getKey(); most = e.getValue(); } if (n > 0) end = a.add(n);
            if (DEBUG) System.err.println("STATIC " + a + " " + z + " " + Arrays.toString(t) + " " + p.getListing().getDataContaining(a));
            Data old = p.getListing().getDataContaining(a); if (n == 0 || old == null || old.isDefined() && !Undefined.isUndefined(old.getDataType())) return; DataType c = choose(n, t); if (c == null && n == word && targets.containsKey(a)) { Pointer q = pointers.get(a); c = targets.get(a).size() == 1 && !targets.get(a).contains("") && q != null ? new PointerDataType(q.getDataType(), word, p.getDataTypeManager()) : new PointerDataType(Undefined1DataType.dataType, word, p.getDataTypeManager()); } if (c == null) { if (n == 1) return; c = Undefined.getUndefinedDataType(n); }
            try { DataUtilities.createData(p, a, c, -1, DataUtilities.ClearDataMode.CLEAR_ALL_UNDEFINED_CONFLICT_DATA); if (p.getSymbolTable().getPrimarySymbol(a) == null) p.getSymbolTable().createLabel(a, "DAT_" + a, SourceType.ANALYSIS); } catch (Exception e) { /* something else stands there: it stays */ }
        }

        // ------------------------------------------------------------ parameters and results
        boolean open(Function f) { return !f.getCallingConventionName().equals("__internal") && !f.isInline() && (f.getSignatureSource() == SourceType.DEFAULT || f.getSignatureSource() == SourceType.ANALYSIS) && Undefined.isUndefined(f.getReturnType()) && f.getReturnType().getLength() <= 1; }
        void signature(Function f, HighFunction h) throws Exception {
            if (!open(f) && !real.containsKey(f)) return; FunctionPrototype q = h.getFunctionPrototype(); LocalSymbolMap m = h.getLocalSymbolMap(); boolean given = f.getSignatureSource() != SourceType.DEFAULT; List<Parameter> par = new ArrayList<>(); int fp = 0, gp = 0;
            Iterator<HighSymbol> it = m.getSymbols(); boolean many = false;
            if (!given) for (int k = 0; k < m.getNumParams(); k++) {
                HighSymbol x = m.getParamSymbol(k); VariableStorage s = x.getStorage(); DataType t = x.getDataType(); int n = s.size(); if (n <= 0 || s.isBadStorage() || s.isUnassignedStorage() || s.getVarnodeCount() != 1) return;
                boolean fr = s.isRegisterStorage() && s.getRegister() != null && s.getRegister().getName().startsWith("f"); if (fr && word == 8 && !parts.getOrDefault(x, List.of()).isEmpty() && parts.get(x).stream().noneMatch(v -> number(v))) continue; if (fr) fp++; else gp++;
                DataType less = fr || !s.isStackStorage() || n != 4 && n != 8 ? null : shorter(x, n), low = fr || less != null ? null : narrow(x), kept = homeTypes.get(f.getEntryPoint().getOffset() + ":" + s.getMinAddress().getOffset() / 8); if (!fr && s.isRegisterStorage() && kept != null) { t = kept; long end = s.getMinAddress().getOffset() / 8 * 8 + 8; n = kept.getLength(); s = new VariableStorage(p, new Varnode(s.getMinAddress().getNewAddress(end - n), n)); par.add(new ParameterImpl("param_" + (k + 1), t, s, p, SourceType.DEFAULT)); continue; } if (low != null) { t = low; s = s.isStackStorage() ? new VariableStorage(p, (int) s.getStackOffset() + 4, 4) : new VariableStorage(p, new Varnode(s.getMinAddress().add(4), 4)); n = 4; }
                if (less != null) { s = new VariableStorage(p, (int) s.getStackOffset() + n - less.getLength(), less.getLength()); t = less; n = less.getLength(); }
                if (low != null || less != null) { /* found */ } else if (fr && n == 8 && !hex && upper(x)) { t = FloatDataType.dataType; n = 4; s = new VariableStorage(p, new Varnode(s.getMinAddress(), 4)); } else if (fr) t = hex ? Undefined.getUndefinedDataType(n) : n == 8 ? DoubleDataType.dataType : n == 4 ? FloatDataType.dataType : Undefined.getUndefinedDataType(n); else if (!(t instanceof AbstractIntegerDataType) || n == word || t.getLength() != n) t = Undefined.getUndefinedDataType(n);
                if (!fr && n < 4 && s.isRegisterStorage()) { s = new VariableStorage(p, new Varnode(s.getMinAddress().getNewAddress(s.getMinAddress().getOffset() / word * word + word - 4), 4)); t = t instanceof AbstractIntegerDataType u && u.isSigned() ? IntegerDataType.dataType : UnsignedIntegerDataType.dataType; n = 4; }      // the caller spreads a short number over the register: a function that cuts it again gets more than that
                par.add(new ParameterImpl("param_" + (k + 1), t, s, p, SourceType.DEFAULT));
            }
            if (!given) par = joined(f, h, order(par));
            if (fp >= 3 && gp >= 4) return;                                                                     // saves all the registers that can hold parameters: any number of them
            if (more) variable.add(f); DataType r = q.getReturnType(); boolean none = r instanceof VoidDataType || r == null; DataType real = this.real.get(f); if (real != null) { back.put(f, real); pars.put(f, given ? null : par); return; } boolean part = !none && r.getLength() < Math.min(4, word); back.put(f, none || part ? null : result(f, h, r)); if (none || part) last.put(f, new HashSet<>()); if (part) wanted.add(f.getEntryPoint());         // a part of the register: what the rest holds is seen when the whole is asked for
            pars.put(f, given ? null : par); if (given) { DataType[] w = new DataType[m.getNumParams()]; for (int k = 0; k < w.length && k < f.getParameterCount(); k++) if (f.getParameter(k).getSource() != SourceType.USER_DEFINED && Undefined.isUndefined(f.getParameter(k).getDataType()) && f.getParameter(k).getLength() == 8) { HighSymbol x = m.getParamSymbol(k); w[k] = x.getStorage().isStackStorage() ? shorter(x, x.getStorage().size()) : null; if (w[k] == null) w[k] = narrow(x); } smaller.put(f, w); }
        }
        final Map<Function, List<Parameter>> pars = new HashMap<>(); final Set<Function> variable = new HashSet<>(); boolean more; // functions that take the address of the place where their caller put the parameters: any number of them

        final Map<Function, DataType[]> smaller = new HashMap<>(); Map<HighSymbol, List<Varnode>> parts;
        /** int where a function reads only the low half of a parameter of 64 bits */
        /** a floating point register of which only the left half counts: a float */
        boolean upper(HighSymbol x) {
            List<Varnode> todo = new ArrayList<>(parts.getOrDefault(x, List.of())); Set<Varnode> done = new HashSet<>(); boolean some = false;
            while (!todo.isEmpty()) { Varnode v = todo.remove(todo.size() - 1); if (!done.add(v)) continue; if (v.getSize() != 8) { if (v.getSize() == 4) { some = true; continue; } return false; }
                for (Iterator<PcodeOp> it = v.getDescendants(); it.hasNext(); ) { PcodeOp o = it.next(); switch (o.getOpcode()) {
                    case PcodeOp.COPY: case PcodeOp.CAST: case PcodeOp.INDIRECT: case PcodeOp.MULTIEQUAL: todo.add(o.getOutput()); break; case PcodeOp.INT_RIGHT: if (!o.getInput(1).isConstant() || o.getInput(1).getOffset() != 32) return false; some = true; break;
                    case PcodeOp.SUBPIECE: if (o.getInput(1).getOffset() != 4 || o.getOutput().getSize() != 4) return false; some = true; break; default: return false; } } }
            return some;
        }
        /** a number in a floating point register that the function reads, but that did not become a parameter: only passed on, or found late */
        boolean refit(Function f, HighFunction h) throws Exception {
            if (word != 8 || f.getSignatureSource() != SourceType.ANALYSIS || f.hasVarArgs() || !fitted.add(f)) return false; boolean lost = false; Set<Varnode> known = new HashSet<>();
            for (Parameter q : f.getParameters()) known.addAll(Arrays.asList(q.getVariableStorage().getVarnodes()));
            for (VariableStorage s : f.getCallingConvention().getPotentialInputRegisterStorage(p)) if (s.getRegister() != null && s.getRegister().getName().startsWith("f"))
                for (Iterator<VarnodeAST> i = h.getVarnodes(s.getMinAddress()); i.hasNext(); ) { Varnode v = i.next(); if (!v.isInput() || !number(v)) continue; boolean is = false; for (Varnode k : known) is |= k.getAddress().equals(s.getMinAddress()); lost |= !is; }
            // one that nothing reads any more, and one in storage that was not found
            TreeMap<Integer, Integer> slots = new TreeMap<>(); boolean idle = false; for (Iterator<PcodeOpAST> i = h.getPcodeOps(); i.hasNext(); ) for (Varnode v : i.next().getInputs()) if (v != null && v.isInput() && v.getAddress().isStackAddress() && v.getOffset() >= 2200 && v.getOffset() < 2200 + 256 && (v.getOffset() - 2176) / 8 == (v.getOffset() + v.getSize() - 1 - 2176) / 8 && (v.getOffset() + v.getSize()) % 8 == 0) slots.merge((int) (v.getOffset() - 2176) / 8, v.getSize(), Math::max);
            for (Parameter q : f.getParameters()) { Varnode k = q.getVariableStorage().getFirstVarnode(); if (k == null) continue; if (k.getAddress().isStackAddress()) slots.merge((int) (k.getOffset() - 2176) / 8, k.getSize(), Math::max); else if (q.getRegister() != null && q.getRegister().getName().startsWith("f")) { boolean read = false; for (Iterator<VarnodeAST> i = h.getVarnodes(q.getRegister().getAddress()); i.hasNext(); ) { Varnode v = i.next(); read |= v.isInput() && number(v); } idle |= !read; } }
            for (int k : slots.keySet()) { boolean is = false; for (Parameter q : f.getParameters()) { Varnode x = q.getVariableStorage().getFirstVarnode(); is |= x != null && x.getAddress().isStackAddress() && (x.getOffset() - 2176) / 8 == k; } lost |= !is; }
            if (!lost && !idle) return false; List<Parameter> l = inputs(f, h); Map<Address, Parameter> old = new HashMap<>(); for (Parameter q : f.getParameters()) if (q.getVariableStorage().getFirstVarnode() != null) old.put(q.getVariableStorage().getFirstVarnode().getAddress().getNewAddress(q.getVariableStorage().getFirstVarnode().getOffset() & ~7L), q);
            if (!slots.isEmpty() && l.stream().filter(q -> q.getRegister() != null).count() < 3) { for (int k = l.size(); k < 3; k++) l.add(new ParameterImpl("param_" + (k + 1), Undefined.getUndefinedDataType(8), new VariableStorage(p, new Varnode(p.getRegister("r" + (k + 1)).getAddress(), 8)), p, SourceType.DEFAULT)); }
            for (int k = 3; !slots.isEmpty() && k <= slots.lastKey(); k++) { int n = slots.getOrDefault(k, 8); l.add(new ParameterImpl("param_" + (l.size() + 1), Undefined.getUndefinedDataType(n), new VariableStorage(p, 2176 + 8 * k + 8 - n, n), p, SourceType.DEFAULT)); }
            for (int k = 0; k < l.size(); k++) { Varnode v = l.get(k).getVariableStorage().getFirstVarnode(); Parameter q = old.get(v.getAddress().getNewAddress(v.getOffset() & ~7L)); if (q != null) l.set(k, new ParameterImpl("param_" + (k + 1), q.getDataType(), q.getVariableStorage(), p, SourceType.DEFAULT)); } if (l.isEmpty()) return false; f.updateFunction(null, f.getReturn(), l, FunctionUpdateType.CUSTOM_STORAGE, true, SourceType.ANALYSIS); d.flushCache(); return true;
        }
        /** read as a number, and not only carried along as the rest of a vector register or to another call */
        static boolean number(Varnode v) { for (Iterator<PcodeOp> i = v.getDescendants(); i.hasNext(); ) { int c = i.next().getOpcode(); if (c != PcodeOp.PIECE && c != PcodeOp.INDIRECT && c != PcodeOp.MULTIEQUAL) return true; } return false; }
        private final Set<Function> fitted = new HashSet<>(); private Set<Long> addressed = Set.of();      // offsets in the frame whose address goes somewhere
        /** short or char where a function reads only the end of a parameter in storage */
        DataType shorter(HighSymbol x, int n) {
            List<Varnode> all = parts.get(x); if (all == null) return null; long at = x.getStorage().getStackOffset(), end = at + n; int w = 0; int[] e = new int[3]; for (long a : addressed) if (a >= at && a < end) { if (a == at) return null; w = Math.max(w, (int) (end - a)); }
            for (Varnode v : all) {
                if (!v.getAddress().isStackAddress()) return null;
                if (v.getSize() == n) { for (Iterator<PcodeOp> i = v.getDescendants(); i.hasNext(); ) { PcodeOp o = i.next(); if (o.getOpcode() == PcodeOp.INDIRECT || o.getOpcode() == PcodeOp.MULTIEQUAL) continue; if (o.getOpcode() != PcodeOp.SUBPIECE || o.getInput(1).getOffset() != 0) return null; w = Math.max(w, o.getOutput().getSize()); sign(o.getOutput(), e, new HashSet<>()); } }
                else if (v.getOffset() + v.getSize() == end) { w = Math.max(w, v.getSize()); sign(v, e, new HashSet<>()); } else return null;
            }
            return w == 4 && n == 8 ? e[0] > 0 || e[1] == 0 ? IntegerDataType.dataType : UnsignedIntegerDataType.dataType : w == 2 ? e[0] > 0 || e[1] == 0 ? ShortDataType.dataType : UnsignedShortDataType.dataType : w == 1 ? e[0] > 0 ? SignedByteDataType.dataType : CharDataType.dataType : null;
        }
        DataType narrow(HighSymbol x) {
            List<Varnode> all = parts.get(x); if (word != 8 || all == null || x.getStorage().size() != 8 || x.getStorage().getVarnodeCount() != 1) return null; int[] e = new int[3]; Set<Varnode> done = new HashSet<>();
            for (Varnode v : all) if (v.getSize() == 8 ? v.isInput() && !low(v, e, done) : v.getSize() > 4 || v.isInput() && !v.getAddress().equals(x.getStorage().getMinAddress().add(8 - v.getSize()))) return null; else if (v.getSize() < 8) sign(v, e, done);
            return e[0] + e[1] + e[2] == 0 ? null : e[0] > 0 || e[1] == 0 ? IntegerDataType.dataType : UnsignedIntegerDataType.dataType;
        }
        boolean low(Varnode v, int[] e, Set<Varnode> done) {
            if (!done.add(v)) return true; Iterator<PcodeOp> it = v.getDescendants();
            while (it.hasNext()) { PcodeOp o = it.next(); switch (o.getOpcode()) {
                case PcodeOp.SUBPIECE: if (o.getInput(1).getOffset() != 0 || o.getOutput().getSize() > 4) return false; if (o.getOutput().getSize() == 4) sign(o.getOutput(), e, done); else e[2]++; break;
                case PcodeOp.COPY: case PcodeOp.CAST: case PcodeOp.MULTIEQUAL: case PcodeOp.INDIRECT: if (!low(o.getOutput(), e, done)) return false; break; default: return false; } }
            return true;
        }
        void sign(Varnode v, int[] e, Set<Varnode> done) {
            if (!done.add(v)) return; Iterator<PcodeOp> it = v.getDescendants();
            while (it.hasNext()) { PcodeOp o = it.next(); switch (o.getOpcode()) {
                case PcodeOp.INT_SLESS: case PcodeOp.INT_SLESSEQUAL: case PcodeOp.INT_SDIV: case PcodeOp.INT_SREM: case PcodeOp.INT_SRIGHT: case PcodeOp.INT_SEXT: case PcodeOp.FLOAT_INT2FLOAT: e[0]++; break;
                case PcodeOp.INT_LESS: case PcodeOp.INT_LESSEQUAL: case PcodeOp.INT_DIV: case PcodeOp.INT_REM: case PcodeOp.INT_RIGHT: case PcodeOp.INT_ZEXT: e[1]++; break;
                case PcodeOp.COPY: case PcodeOp.CAST: case PcodeOp.MULTIEQUAL: sign(o.getOutput(), e, done); break; default: e[2]++; } }
        }

        /** int instead of long where every way out has a value of 32 bits with its sign spread; double where it is in a floating point register */
        DataType result(Function f, HighFunction h, DataType r) {
            Iterator<PcodeOpAST> ops = h.getPcodeOps(); boolean small = r.getLength() == 8 && word == 8, fr = false, any = false;
            while (ops.hasNext()) { PcodeOpAST o = ops.next(); if (o.getOpcode() != PcodeOp.RETURN || o.getNumInputs() < 2) continue; any = true; Varnode v = o.getInput(1); small &= spread(v, new HashSet<>()); }
            VariableStorage s = h.getFunctionPrototype().getReturnStorage(); if (s != null && s.isRegisterStorage() && s.getRegister() != null) fr = s.getRegister().getName().startsWith("f") && !s.getRegister().getName().equals("fpc");
            if (fr) return r.getLength() == 8 ? hex ? Undefined.getUndefinedDataType(8) : DoubleDataType.dataType : r.getLength() == 4 ? FloatDataType.dataType : null;
            if (any && small) return IntegerDataType.dataType; return Undefined.isUndefined(r) || r instanceof AbstractIntegerDataType || r instanceof Pointer ? r : Undefined.getUndefinedDataType(r.getLength());
        }
        boolean spread(Varnode v, Set<Varnode> done) {
            if (!done.add(v)) return true; if (v.isConstant()) return v.getOffset() == (int) v.getOffset(); PcodeOp o = v.getDef(); if (o == null) return false;
            switch (o.getOpcode()) { case PcodeOp.INT_SEXT: return o.getInput(0).getSize() <= 4; case PcodeOp.COPY: case PcodeOp.CAST: return o.getInput(0).getSize() == v.getSize() && spread(o.getInput(0), done); case PcodeOp.MULTIEQUAL: for (Varnode x : o.getInputs()) if (!spread(x, done)) return false; return true; case PcodeOp.INT_ZEXT: return o.getInput(0).getSize() <= 2;
                case PcodeOp.PIECE: { PcodeOp low = o.getInput(1).getDef(), high = o.getInput(0).getDef(); return low != null && (low.getOpcode() == PcodeOp.CALL || low.getOpcode() == PcodeOp.CALLIND) && o.getInput(1).getSize() == 4 && high != null && high.getOpcode() == PcodeOp.INDIRECT; }   // a function that gives an int back spreads its sign
                default: return false; }
        }

        void set(Function f, DataType r) throws Exception {
            List<Parameter> par = pars.get(f); if (Function.UNKNOWN_CALLING_CONVENTION_STRING.equals(f.getCallingConventionName())) f.setCallingConvention(p.getCompilerSpec().getDefaultCallingConvention().getName());
            if (par == null) { DataType[] w = smaller.remove(f); for (int k = 0; w != null && k < w.length; k++) if (w[k] != null) f.getParameter(k).setDataType(w[k], SourceType.ANALYSIS); f.setReturnType(r, SourceType.ANALYSIS); return; }
            if (wide.contains(f.getEntryPoint())) { f.updateFunction(null, new ReturnParameterImpl(r, both(f), p), par, FunctionUpdateType.CUSTOM_STORAGE, true, SourceType.ANALYSIS); return; }
            List<Parameter> plain = new ArrayList<>(); for (Parameter x : par) plain.add(new ParameterImpl(x.getName(), x.getDataType(), p, SourceType.DEFAULT));
            f.updateFunction(null, new ReturnParameterImpl(r, p), plain, FunctionUpdateType.DYNAMIC_STORAGE_FORMAL_PARAMS, true, SourceType.ANALYSIS); boolean same = f.getParameterCount() == par.size();
            for (int k = 0; same && k < par.size(); k++) same = f.getParameter(k).getVariableStorage().equals(par.get(k).getVariableStorage());
            if (variable.contains(f)) f.setVarArgs(true); else if (!same) f.updateFunction(null, new ReturnParameterImpl(r, f.getReturn().getVariableStorage(), p), par, FunctionUpdateType.CUSTOM_STORAGE, true, SourceType.ANALYSIS);
        }
        /** a branch through a table with a number that is known here (inlined code) goes to one place: true when there was one. The decompiler keeps such a table with cases that nothing chooses. */
        boolean single(Function f, HighFunction h) throws Exception {
            boolean changed = false;
            for (Iterator<PcodeOpAST> i = h.getPcodeOps(); i.hasNext(); ) {
                PcodeOpAST o = i.next(); if (o.getOpcode() != PcodeOp.BRANCHIND || !o.getInput(0).isConstant()) continue; Address at = o.getSeqnum().getTarget(), to; try { to = at.getAddressSpace().getAddress(o.getInput(0).getOffset()); } catch (AddressOutOfBoundsException e) { continue; }
                if (!f.getBody().contains(to) || p.getListing().getInstructionAt(to) == null) continue;
                new JumpTable(at, new ArrayList<>(List.of(to)), true, EquateSymbol.FORMAT_DEFAULT).writeOverride(f); changed = true;
            }
            return changed;
        }
        /** a result taken for 4 bytes, of which a caller uses all 8: true when one was made longer */
        boolean whole(HighFunction h) throws Exception {
            if (word != 8 || from0 < 0) return false; Register general = p.getRegister(p.getAddressFactory().getRegisterSpace().getAddress(from0), word); boolean changed = false; if (general == null) return false;
            for (Iterator<PcodeOpAST> i = h.getPcodeOps(); i.hasNext(); ) {
                PcodeOpAST o = i.next(); Varnode w = o.getOutput(); if (o.getOpcode() != PcodeOp.INDIRECT || w == null || !w.isRegister() || w.getOffset() != from0 || w.getSize() != 4 || !o.getInput(0).isConstant()) continue;
                boolean used = false; for (Iterator<PcodeOp> u = w.getDescendants(); u.hasNext(); ) used |= u.next().getOpcode() != PcodeOp.INDIRECT; PcodeOp c = h.getOpRef((int) o.getInput(1).getOffset()); if (!used || c == null || c.getOpcode() != PcodeOp.CALL) continue;
                Function g = p.getFunctionManager().getFunctionAt(c.getInput(0).getAddress()); if (g == null || g.isThunk() || g.isExternal() || g.getReturnType().getLength() != 4 || g.getReturnType() instanceof AbstractFloatDataType || g.getSignatureSource().isHigherPriorityThan(SourceType.ANALYSIS) || new Left(g, general, false).size != 8) continue;
                g.setReturnType(g.getReturnType() instanceof AbstractIntegerDataType t && !t.isSigned() ? UnsignedLongDataType.dataType : LongDataType.dataType, SourceType.ANALYSIS); changed = true;
            }
            if (changed) d.flushCache(); return changed;
        }
        void results(List<Function> fs) {
            // functions with a result of their own first, then those that may hand on the result of the last call
            for (Map.Entry<Function, DataType> e : back.entrySet()) try { if (e.getValue() != null) set(e.getKey(), e.getValue()); } catch (Exception x) { failed(e.getKey(), LOST, x); }
            for (boolean go = true; go; ) { go = false; for (Function f : new ArrayList<>(last.keySet())) { DataType r = real(f, true, false); if (r != null) try { last.remove(f); set(f, r); go = true; } catch (Exception x) { failed(f, LOST, x); } } }
            DataType any = Undefined.getUndefinedDataType(word); for (Function f : last.keySet()) try { set(f, any); } catch (Exception x) { failed(f, LOST, x); }
            d.flushCache(); Map<Function, Integer> state = new HashMap<>();                                       // 1 nothing, 2 a result, 3 the results of the functions in "last"
            for (Function f : last.keySet()) { HighFunction h = read(f); int s = 1; if (h != null) { s = 0; Iterator<PcodeOpAST> ops = h.getPcodeOps(); while (ops.hasNext()) { PcodeOpAST o = ops.next(); if (o.getOpcode() == PcodeOp.RETURN && o.getNumInputs() > 1) s = worse(s, ways(o.getInput(1), last.get(f), new HashSet<>())); } if (s == 0) s = 1; } state.put(f, s); }
            for (boolean go = true; go; ) { go = false; for (Function f : last.keySet()) if (state.get(f) == 3) { boolean none = false; for (Function g : last.get(f)) none |= g.getReturnType() instanceof VoidDataType || state.getOrDefault(g, 2) == 1; if (none && !wanted.contains(f.getEntryPoint())) { state.put(f, 1); go = true; } } }
            // who hands on a result needs one from the functions it takes it from
            Set<Address> handed = new HashSet<>(); for (boolean go = true; go; ) { go = false; for (Function f : last.keySet()) if (state.get(f) == 3) for (Function g : last.get(f)) if (last.containsKey(g) && state.get(g) != 1) { go |= handed.add(g.getEntryPoint()); if (wanted.contains(f.getEntryPoint())) go |= wanted.add(g.getEntryPoint()); } }
            for (Function f : last.keySet()) try {
                int s = state.get(f); boolean read = wanted.contains(f.getEntryPoint()); if (System.getenv("S390_DEBUG") != null) Msg.info(this, "RESULT " + f.getName() + " " + s + " " + read + " " + handed.contains(f.getEntryPoint())); if (s == 1 || s == 2 && !read && !handed.contains(f.getEntryPoint())) { set(f, VoidDataType.dataType); continue; }
                HighFunction h = read(f); DataType t = null; if (h != null) t = result(f, h, any); if (t == null) t = any; if (s == 3 && !read && t.getLength() > 4 && !last.get(f).isEmpty()) { boolean half = true; for (Function g : last.get(f)) half &= g.getReturnType().getLength() <= 4; if (half) t = IntegerDataType.dataType; } if (t != any) set(f, t);
                if (s == 3 && !read) f.setComment((f.getComment() == null ? "" : f.getComment() + "\n") + "the result is that of the last function called; nothing here shows whether a caller gets it");
            } catch (Exception x) { failed(f, LOST, x); }
        }
        long from0 = -1;                                                                                                       // where the result register stands
        /** what a function leaves in a register at its end */
        class Left {
            boolean only, always, every, plain; int size; final Set<Address> callees = new HashSet<>();                                      // set for nobody here; set on every way to the end; functions after whose call the register is read
            /** "handed": what a called function gives back in the register counts as set here */
            Left(Function f, Register x, boolean handed) {
                long at = x.getOffset(); List<Instruction> l = new ArrayList<>(); Map<Address, Integer> where = new HashMap<>(); for (Instruction i : p.getListing().getInstructions(f.getBody(), true)) { where.put(i.getAddress(), l.size()); l.add(i); }
                int n = l.size(); boolean[] reads = new boolean[n], sets = new boolean[n], call = new boolean[n], end = new boolean[n]; boolean[] kept = new boolean[n]; boolean moved = false; int[] width = new int[n]; int[][] next = new int[n][]; boolean any = false; Address start = f.getEntryPoint();
                for (int k = 0; k < n; k++) {
                    Instruction i = l.get(k); ghidra.program.model.symbol.FlowType t = i.getFlowType(); List<Integer> to = new ArrayList<>(); call[k] = t.isCall(); if (i.getFallThrough() != null && where.containsKey(i.getFallThrough())) to.add(where.get(i.getFallThrough()));
                    for (Address a : i.getFlows()) if (Machine.is(a.getOffset())) call[k] = false;
                    if (call[k]) { if (handed) for (Address a : i.getFlows()) { Function g = p.getFunctionManager().getFunctionAt(a); if (g != null && g.getReturnType() instanceof AbstractFloatDataType) { sets[k] = true; width[k] = g.getReturnType().getLength(); } else if (wide.contains(a) && at < 0x80) { sets[k] = true; width[k] = 4; } } }
                    else {
                        for (Address a : i.getFlows()) if (where.containsKey(a)) to.add(where.get(a)); else if (!Machine.is(a.getOffset())) reads[k] = true;
                        boolean zero = CLEARS.contains(i.getMnemonicString()) && i.getRegister(0) != null && i.getRegister(0).equals(i.getRegister(1)) || i.getMnemonicString().matches("ICY?") && Arrays.stream(i.getOpObjects(1)).noneMatch(q -> q instanceof Register b && b.getBaseRegister().getOffset() == (at & ~7L)); for (PcodeOp o : i.getPcode()) { for (Varnode v : o.getInputs()) if (!zero && v.isRegister() && v.getOffset() < at + 8 && v.getOffset() + v.getSize() > at && !sets[k]) reads[k] = true; Varnode w = o.getOutput(); if (w != null && w.isRegister() && w.getOffset() < at + x.getNumBytes() && w.getOffset() + w.getSize() > at) { sets[k] = true; width[k] = w.getSize(); moved |= o.getOpcode() == PcodeOp.COPY && o.getInput(0).isRegister() && o.getInput(0).getOffset() < 0x80; } if (o.getOpcode() == PcodeOp.STORE && o.getInput(2).isRegister() && o.getInput(2).getOffset() == at) kept[k] = true; }
                    }
                    end[k] = !t.isCall() && (t.isTerminal() || t.isJump() && t.isComputed() && i.getFlows().length == 0); any |= sets[k]; next[k] = to.stream().mapToInt(Integer::intValue).toArray();
                }
                boolean[] own = new boolean[n], all = new boolean[n], sure = new boolean[n], after = new boolean[n]; Arrays.fill(sure, true);         // read later here; or by a caller; set on every way from the start; read after a call
                for (boolean go = true; go; ) { go = false; for (int k = n - 1; k >= 0; k--) {
                    boolean a = false, b = end[k], c = false; for (int q : next[k]) { a |= own[q]; b |= all[q]; c |= after[q]; } boolean s = sets[k] || call[k], r = reads[k] || call[k]; a = r || !s && a; b = r || !s && b; c = reads[k] || !s && c;
                    if (a != own[k] || b != all[k] || c != after[k]) { own[k] = a; all[k] = b; after[k] = c; go = true; } } }
                for (int k = 0; k < n; k++) { boolean a = false, b = end[k], c = false; for (int q : next[k]) { a |= own[q]; b |= all[q]; c |= after[q]; } if (sets[k] && !a && b) { only = true; plain |= call[k] || deliberate(l.get(k)); size = Math.max(size, width[k]); } if (call[k] && c) for (Address q : l.get(k).getFlows()) callees.add(q); }
                boolean[] in = new boolean[n]; Arrays.fill(in, true); Integer first = where.get(start); if (first == null || !any) { always = false; return; } in[first] = false;
                for (boolean go = true; go; ) { go = false; for (int k = 0; k < n; k++) { boolean o = sets[k] || in[k] && !call[k]; for (int q : next[k]) if (in[q] && !o) { in[q] = false; go = true; } } }
                if (at < 0x80) {                                                                                            // a function that nobody describes may have set it
                    boolean[] on = new boolean[n], may = new boolean[n]; Arrays.fill(on, true); on[first] = false; for (int k = 0; k < n; k++) if (call[k]) { may[k] = true; for (Address q : l.get(k).getFlows()) { Function g = p.getFunctionManager().getFunctionAt(q); may[k] &= g == null || Runtime.unknown(g); } }
                    for (boolean go = true; go; ) { go = false; for (int k = 0; k < n; k++) { boolean o = sets[k] || may[k] || on[k] && !call[k]; for (int q : next[k]) if (on[q] && !o) { on[q] = false; go = true; } } }
                    every = true; for (int k = 0; k < n; k++) if (end[k]) every &= sets[k] || on[k];
                }
                always = true; boolean ends = false; for (int k = 0; k < n; k++) if (end[k]) { ends = true; always &= sets[k] || in[k]; } boolean[] out = new boolean[n]; for (boolean go = true; go; ) { go = false; for (int k = n - 1; k >= 0; k--) { boolean b = end[k]; for (int q : next[k]) b |= out[q] && !sets[q] && !call[q]; if (b != out[k]) { out[k] = b; go = true; } } } for (int k = 0; k < n; k++) if (kept[k] && out[k]) moved = true;       // the way to the end is free after k
                every &= ends; always &= ends && !moved;                                                                          // a place to keep a general register, or a number on its way into storage: no result if (size == 0 && always) for (int k = 0; k < n; k++) if (sets[k]) size = Math.max(size, width[k]);
            }
        }
        /** not an instruction that fills the register beside another one, or only to set the condition code */
        private boolean deliberate(Instruction i) {
            if (BESIDE.contains(i.getMnemonicString()) || i.getMnemonicString().equals("LR") && i.getRegister(1) != null && i.getRegister(1).getBaseRegister().getName().startsWith("r13")) return false; boolean sets = false; for (PcodeOp o : i.getPcode()) sets |= condition(o.getOutput()); if (!sets) return true;
            Instruction n = i.getNext(); for (int k = 0; k < 6 && n != null; k++, n = n.getNext()) { if (n.getFlowType().isJump() && n.getFlowType().isConditional()) return false; boolean again = false; for (PcodeOp o : n.getPcode()) { for (Varnode v : o.getInputs()) if (!again && condition(v)) return false; again |= condition(o.getOutput()); } if (again || !n.hasFallthrough()) return true; } return true;
        }
        /** with the same register twice these make a zero and do not read it; IC puts a byte into what is left there */
        private static final Set<String> CLEARS = Set.of("SR", "SLR", "XR", "SGR", "SLGR", "XGR");
        private boolean condition(Varnode v) { Register r = v == null || !v.isRegister() ? null : p.getRegister(v.getAddress(), v.getSize()); return r != null && r.getName().startsWith("CC"); }
        /** the left half of a register of 64 bits is put into the left register of the result right before the end, and the right register is that one: one number of 64 bits */
        private boolean divided(Function f, Register l, Register r) {
            for (Instruction i : p.getListing().getInstructions(f.getBody(), true)) {
                String m = i.getMnemonicString(); boolean s = m.equals("SRLG") && i.getNumOperands() == 3; if (!s && !m.startsWith("RISBG")) continue; if (!same(i, 0, l) || !same(i, 1, r)) continue;
                if (s ? !(i.getOpObjects(2).length == 1 && i.getScalar(2) != null && i.getScalar(2).getUnsignedValue() == 32) : !(number(i, 2) == 32 && (number(i, 3) & 63) == 63 && (m.endsWith("Z") || (number(i, 3) & 128) != 0) && number(i, 4) == 32)) continue;
                Instruction n = i; for (int k = 0; k < 24; k++) { ghidra.program.model.symbol.FlowType t = n.getFlowType(); if (t.isTerminal() || t.isJump() && t.isComputed() && n.getFlows().length == 0) return true; if (t.isCall() || t.isConditional()) break; n = p.getListing().getInstructionAt(t.isJump() ? n.getFlows()[0] : n.getMaxAddress().add(1)); if (n == null) break; boolean set = false; for (Object x : n.getResultObjects()) if (x instanceof Register q) set |= q.getBaseRegister().equals(l.getBaseRegister()) || q.getBaseRegister().equals(r.getBaseRegister()); if (set) break; }
            }
            return false;
        }
        private static long number(Instruction i, int k) { return k < i.getNumOperands() && i.getScalar(k) != null ? i.getScalar(k).getUnsignedValue() : -1; }
        private static boolean same(Instruction i, int k, Register r) { return i.getRegister(k) != null && i.getRegister(k).getBaseRegister().equals(r.getBaseRegister()); }
        private static final Set<String> BESIDE = Set.of("D", "DR", "DL", "DLR", "M", "MR", "MFY", "ML", "MLR", "DSG", "DSGR", "DSGF", "DSGFR", "DLG", "DLGR", "MLG", "MLGR", "TRT", "TRTR", "TRTE", "MVCL", "MVCLE", "MVCLU", "CLCL", "CLCLE", "CLCLU", "MVST", "CLST", "SRST", "CUSE", "CKSM", "CFC", "BCT", "BCTR", "BRCT", "BXH", "BXLE", "BRXH", "BRXLE", "LTR", "LT", "ICM");

        // ------------------------------------------------------------ numbers of 64 bits in 31-bit programs
        /** functions that give back 64 bits in two registers */
        final Set<Address> wide = new HashSet<>(); private final Set<Function> maybe = new HashSet<>();
        /** the register with the other half of such a result: its left one with XPLINK, else the right one; null where there is none */
        private Register second(Function f) { String c = Marks.convention(p, f); return word != 4 ? null : p.getRegister(c.equals("__xplink") ? "r2" : c.equals("__le") ? "r0" : c.equals("default") ? "r3" : "none"); }
        private Register half(Function f, boolean left) { boolean le = Marks.convention(p, f).equals("__le"); return p.getRegister(left ? le ? "r15" : "r2" : le ? "r0" : "r3"); }
        private VariableStorage both(Function f) throws Exception { return new VariableStorage(p, half(f, true), half(f, false)); }
        /** the second register is set on every way to the end and nobody here reads it: a caller does, or the instruction would not be there */
        private void wider(List<Function> fs) {
            if (word != 4) return; Set<Address> read = new HashSet<>(); Map<Function, Register> of = new LinkedHashMap<>();
            for (Function f : fs) { Register r = second(f); if (r == null) continue; Set<Address> q = new Left(f, r, false).callees; if (DEBUG && !q.isEmpty()) System.err.println("SECOND " + f.getName() + " reads it after " + q); read.addAll(q); if (open(f)) of.put(f, r); }
            for (boolean go = true; go; ) { go = false; for (Map.Entry<Function, Register> e : of.entrySet()) { Function f = e.getKey(); if (wide.contains(f.getEntryPoint())) continue; Left x = new Left(f, e.getValue(), true); boolean le = Marks.convention(p, f).equals("__le"); if (le && x.every && x.only && x.plain && !read.contains(f.getEntryPoint())) maybe.add(f);        // no program says that this linkage uses register 0 for the right half: a caller has to show it
                if (x.every && (!le && x.only && x.plain || read.contains(f.getEntryPoint()) || divided(f, half(f, true), half(f, false)))) { go |= wide.add(f.getEntryPoint()); if (DEBUG) System.err.println("WIDE " + f.getName() + " " + x.only + " " + x.plain + " " + read.contains(f.getEntryPoint())); } } }
        }
        /** two registers for parameters that the function puts together to one number */
        private List<Parameter> joined(Function f, HighFunction h, List<Parameter> l) throws Exception {
            if (word != 4) return l; List<Address> r = new ArrayList<>(); for (VariableStorage s : f.getCallingConvention() == null ? p.getCompilerSpec().getDefaultCallingConvention().getPotentialInputRegisterStorage(p) : f.getCallingConvention().getPotentialInputRegisterStorage(p)) if (s.getRegister() != null && s.getRegister().getName().startsWith("r")) r.add(s.getMinAddress());
            TreeMap<Integer, DataType> two = new TreeMap<>();
            for (Iterator<PcodeOpAST> i = h.getPcodeOps(); i.hasNext(); ) {
                PcodeOpAST o = i.next(); int c = o.getOpcode(), a = -1, b = -1; if (o.getOutput() == null || o.getOutput().getSize() != 8) continue; Varnode x = o.getInput(0), y = o.getNumInputs() > 1 ? o.getInput(1) : null;
                if (c == PcodeOp.PIECE && x.getSize() == 4) { a = entry(r, x); b = entry(r, y); } else if (c == PcodeOp.INT_OR || c == PcodeOp.INT_ADD || c == PcodeOp.INT_XOR) { a = left(r, x); b = right(r, y); if (a < 0 || b < 0) { a = left(r, y); b = right(r, x); } }
                if (a < 0 || b != a + 1 || two.containsKey(a - 1) || two.containsKey(b)) continue; int[] e = new int[3]; sign(o.getOutput(), e, new HashSet<>()); two.merge(a, e[0] > 0 || e[1] == 0 ? LongLongDataType.dataType : UnsignedLongLongDataType.dataType, (u, v) -> u instanceof LongLongDataType ? u : v);
            }
            if (two.isEmpty()) return l; Parameter[] at = new Parameter[r.size()]; List<Parameter> rest = new ArrayList<>(), out = new ArrayList<>(); int last = two.lastKey() + 1; for (Parameter q : l) { int k = r.indexOf(q.getVariableStorage().getMinAddress()); if (k < 0) rest.add(q); else { at[k] = q; last = Math.max(last, k); } }
            for (int k = 0; k <= last; k++) { DataType t = two.get(k); String n = "param_" + (out.size() + 1); if (t != null) { out.add(new ParameterImpl(n, t, new VariableStorage(p, new Varnode(r.get(k), 4), new Varnode(r.get(k + 1), 4)), p, SourceType.DEFAULT)); k++; } else out.add(new ParameterImpl(n, at[k] == null ? Undefined.getUndefinedDataType(4) : at[k].getDataType(), at[k] == null ? new VariableStorage(p, new Varnode(r.get(k), 4)) : at[k].getVariableStorage(), p, SourceType.DEFAULT)); }
            for (Parameter q : rest) out.add(new ParameterImpl("param_" + (out.size() + 1), q.getDataType(), q.getVariableStorage(), p, SourceType.DEFAULT)); return out;
        }
        /** which of these registers has this value on entry, or -1; a register of 64 bits counts by its right half */
        private int entry(List<Address> r, Varnode v) {
            for (int k = 0; k < 6; k++) { if (v.isInput()) return !v.isRegister() ? -1 : r.indexOf(v.getSize() == 8 ? v.getAddress().add(4) : v.getAddress()); PcodeOp o = v.getDef(); if (o == null) return -1; int c = o.getOpcode(); if (c != PcodeOp.COPY && c != PcodeOp.CAST && !(c == PcodeOp.SUBPIECE && o.getInput(1).getOffset() == 0 && v.getSize() == 4)) return -1; v = o.getInput(0); }
            return -1;
        }
        private int left(List<Address> r, Varnode v) { PcodeOp o = v == null ? null : v.getDef(); if (o == null || o.getOpcode() != PcodeOp.INT_LEFT || !o.getInput(1).isConstant() || o.getInput(1).getOffset() != 32) return -1; PcodeOp q = o.getInput(0).getDef(); return entry(r, q != null && (q.getOpcode() == PcodeOp.INT_ZEXT || q.getOpcode() == PcodeOp.INT_SEXT) ? q.getInput(0) : o.getInput(0)); }
        private int right(List<Address> r, Varnode v) { PcodeOp o = v == null ? null : v.getDef(); if (o == null) return -1; return o.getOpcode() == PcodeOp.INT_AND && o.getInput(1).isConstant() && o.getInput(1).getOffset() == 0xffffffffL || o.getOpcode() == PcodeOp.INT_ZEXT && o.getInput(0).getSize() == 4 ? entry(r, o.getInput(0)) : -1; }

        final Map<Function, DataType> real = new HashMap<>(); final Set<Address> readAfter = new HashSet<>(); static final String REAL = "f0 holds this number at the end; nothing here shows that a caller takes it as the result";
        /** a floating point number as the result, or null */
        DataType real(Function f, boolean handed, boolean nothing) {
            if (hex || !open(f) || "__le".equals(f.getCallingConventionName())) return null; Register x = p.getRegister("f0"), g = from0 < 0 ? null : p.getRegister(p.getAddressFactory().getRegisterSpace().getAddress(from0), word); if (x == null || g == null) return null;
            Left a = new Left(f, x, handed); DataType t = a.size == 4 ? FloatDataType.dataType : DoubleDataType.dataType; if (a.only) return t; if (!a.always || new Left(f, g, false).only) return null;
            if (readAfter.contains(f.getEntryPoint())) return t; if (!nothing) return null; f.setComment((f.getComment() == null ? "" : f.getComment() + "\n") + Marks.CHECK + REAL); return t;
        }
        static int worse(int a, int b) { return a == 0 ? b : b == 0 ? a : a == 1 || b == 1 ? 1 : a == 3 || b == 3 ? 3 : 2; }
        /** where the value in the result register comes from: 1 it is what the function got from its caller, 2 calculated here, 3 a function that was called */
        int ways(Varnode v, Set<Function> from, Set<Varnode> done) {
            if (!done.add(v)) return 0; if (v.isConstant()) return 2; PcodeOp o = v.getDef(); if (o == null) return !v.isRegister() || v.getOffset() / word != from0 / word ? 2 : 1;                 // from another register or from storage: it was put there
            switch (o.getOpcode()) {
                case PcodeOp.COPY: case PcodeOp.CAST: case PcodeOp.SUBPIECE: case PcodeOp.INT_SEXT: case PcodeOp.INT_ZEXT: return ways(o.getInput(0), from, done);
                case PcodeOp.PIECE: return ways(o.getInput(1), from, done);
                case PcodeOp.MULTIEQUAL: { int s = 0; for (Varnode x : o.getInputs()) s = worse(s, ways(x, from, done)); return s; }
                case PcodeOp.CALL: { Function g = p.getFunctionManager().getFunctionAt(o.getInput(0).getAddress()); if (g != null) from.add(g); return 3; }
                case PcodeOp.CALLIND: return 3;
                case PcodeOp.INDIRECT: { PcodeOp by = v.getDef(); Varnode x = o.getInput(0); if (x.isConstant()) { Function g = called(v); if (g != null) from.add(g); return 3; } return ways(x, from, done); }
                default: return 2;
            }
        }
        /** the call that leaves a value in a register without giving it back as its result */
        Function called(Varnode v) { PcodeOp o = v.getDef(); Function g = null; Iterator<Instruction> it = null; Address a = o.getSeqnum().getTarget(); Instruction i = p.getListing().getInstructionAt(a); if (i != null) for (Address t : i.getFlows()) if (p.getFunctionManager().getFunctionAt(t) != null) g = p.getFunctionManager().getFunctionAt(t); return g; }
    }
}
