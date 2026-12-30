// What the checker needs of a program, after the ordinary analysis: storage as loaded, functions with their linkage, the C with the places of its variables.
// The checker's own CheckExport.java writes the same for the package beside the release.
package engine;

import ghidra.util.task.TaskMonitor;
import ghidra.app.decompiler.*;
import ghidra.program.model.address.*;
import ghidra.program.model.data.*;
import ghidra.program.model.lang.*;
import ghidra.program.model.listing.*;
import ghidra.program.model.mem.*;
import ghidra.program.model.pcode.*;
import ghidra.program.model.symbol.*;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.util.*;

final class Export {
    static String q(String s) {
        if (s == null) return "null";
        StringBuilder b = new StringBuilder("\"");
        for (char c : s.toCharArray()) {
            if (c == '"' || c == '\\') b.append('\\').append(c);
            else if (c == '\n') b.append("\\n");
            else if (c < 32 || c > 126) b.append(String.format("\\u%04x", (int) c));
            else b.append(c);
        }
        return b.append('"').toString();
    }
    static String list(List<String> l) { return "[" + String.join(",", l) + "]"; }
    static String num(Address a) { return a == null ? "null" : Long.toString(a.getOffset()); }

    /** the pieces of a variable, first the most significant: ["r2",byte,size] in a register, ["stack",offset,size], ["ram",address,size] */
    String places(VariableStorage v) {
        List<String> l = new ArrayList<>();
        if (v == null || !v.isValid()) return "[]";
        for (Varnode n : v.getVarnodes()) l.add(place(n));
        return list(l);
    }
    String place(Varnode n) {
        if (n == null) return "null";
        Address a = n.getAddress();
        if (a.isRegisterAddress()) {
            Register r = currentProgram.getRegister(a, n.getSize());
            if (r == null) r = currentProgram.getRegister(a);
            if (r == null) return "[\"?\"," + a.getOffset() + "," + n.getSize() + "]";
            Register b = r.getBaseRegister();
            return "[" + q(b.getName()) + "," + (a.getOffset() - b.getAddress().getOffset()) + "," + n.getSize() + "]";
        }
        if (a.isStackAddress()) return "[\"stack\"," + a.getOffset() + "," + n.getSize() + "]";
        if (a.isMemoryAddress()) return "[\"ram\"," + a.getOffset() + "," + n.getSize() + "]";
        return "[" + q(a.getAddressSpace().getName()) + "," + a.getOffset() + "," + n.getSize() + "]";
    }
    /** registers that the analysis has told the decompiler to be known at the entry */
    String assumed(Function f) {
        List<String> l = new ArrayList<>(); ProgramContext c = currentProgram.getProgramContext();
        for (int i = 0; i < 16; i++) { Register r = currentProgram.getRegister("r" + i); if (r == null) continue; RegisterValue v = c.getNonDefaultValue(r, f.getEntryPoint()); java.math.BigInteger x = v == null ? null : v.getUnsignedValueIgnoreMask(); if (v != null && v.hasAnyValue()) l.add("[" + i + "," + x.longValue() + "," + q(v.getValueMask().toString(16)) + "]"); }
        return list(l);
    }
    final Map<String, DataType> seen = new LinkedHashMap<>();
    /** the type as C writes it; structures are remembered, they are described at the end */
    String type(DataType t) {
        if (t == null) return "";
        remember(t);
        return t.getDisplayName();
    }
    void remember(DataType t) {
        if (t == null) return;
        if (t instanceof Pointer p) { if (p.getDataType() != null) remember(p.getDataType()); return; }
        if (t instanceof Array a) { remember(a.getDataType()); return; }
        if (seen.containsKey(t.getDisplayName())) return;
        if (t instanceof TypeDef d) { seen.put(t.getDisplayName(), t); remember(d.getDataType()); return; }
        if (t instanceof Composite c) { seen.put(t.getDisplayName(), t); for (DataTypeComponent k : c.getComponents()) remember(k.getDataType()); return; }
        if (t instanceof ghidra.program.model.data.Enum) seen.put(t.getDisplayName(), t);
        if (t instanceof FunctionDefinition) seen.put(t.getDisplayName(), t);
    }
    String signature(Function f) {
        List<String> ps = new ArrayList<>();
        for (Parameter p : f.getParameters()) ps.add("[" + q(p.getName()) + "," + q(type(p.getDataType())) + "," + p.getLength() + "," + places(p.getVariableStorage()) + "]");
        Parameter r = f.getReturn();
        return "\"params\":" + list(ps) + ",\"returns\":[" + q(type(r.getDataType())) + "," + r.getLength() + "," + places(r.getVariableStorage()) + "],\"source\":" + q(f.getSignatureSource().toString())
            + ",\"convention\":" + q(f.getCallingConventionName()) + ",\"varargs\":" + f.hasVarArgs() + ",\"noreturn\":" + f.hasNoReturn();
    }
    /** what the names in the text stand for, in the order of the text: functions with the address of the call and of the callee, texts in quotes with their address, and variables that no table of symbols has */
    void tokens(ClangNode n, List<String> funs, List<String> texts, Map<String, String> more, Set<String> known) {
        for (int i = 0; i < n.numChildren(); i++) {
            ClangNode k = n.Child(i);
            if (!(k instanceof ClangToken t)) { tokens(k, funs, texts, more, known); continue; }
            String s = t.getText(); if (s == null || s.isEmpty()) continue; PcodeOp op = t.getPcodeOp();
            if (t instanceof ClangFuncNameToken) {
                Address to = op == null ? null : op.getOpcode() == PcodeOp.CALL ? op.getInput(0).getAddress() : null;
                funs.add("[" + q(s) + "," + (op == null ? "null" : num(op.getSeqnum().getTarget())) + "," + num(to) + "]");
            } else if (s.startsWith("\"") || s.startsWith("L\"") || s.startsWith("u\"")) {
                Varnode v = t instanceof ClangVariableToken w ? w.getVarnode() : null; texts.add(v == null ? "null" : Long.toString(v.getOffset()));
            } else if (t instanceof ClangVariableToken w && Character.isJavaIdentifierStart(s.charAt(0)) && !known.contains(s) && !more.containsKey(s)) {
                Varnode v = w.getVarnode(); HighVariable h = w.getHighVariable(); DataType dt = h == null ? null : h.getDataType();
                if (v != null) more.put(s, "[" + q(s) + "," + q(type(dt)) + "," + (dt == null ? v.getSize() : dt.getLength()) + ",[" + (v.isConstant() ? "[\"const\"," + v.getOffset() + "," + v.getSize() + "]" : place(v)) + "]]");
            }
        }
    }
    final Program currentProgram; final TaskMonitor monitor; private final DecompInterface d = new DecompInterface(); private final int limit; private final SymbolTable st; private final Map<Address, String> done = new HashMap<>();
    /** limit: seconds for one function */
    Export(Program p, DecompileOptions o, int limit, TaskMonitor monitor) {
        currentProgram = p; this.monitor = monitor; this.limit = limit; st = p.getSymbolTable(); d.setOptions(o); d.toggleCCode(true); d.toggleSyntaxTree(true); d.setSimplificationStyle("decompile"); d.openProgram(p);
    }
    String block(Function f) { MemoryBlock b = currentProgram.getMemory().getBlock(f.getEntryPoint()); return b == null ? "" : b.getName(); }
    /** functions that are only names here: of other modules, and the operations of the machine */
    boolean outside(Function f) { String b = block(f); return f.isExternal() || b.equals("MACHINE") || b.equals("EXTERNAL"); }
    List<String> names(Function f) { List<String> l = new ArrayList<>(); for (Symbol s : st.getSymbols(f.getEntryPoint())) l.add(s.getName()); return l; }

    private String head(Function f) {
        List<String> names = new ArrayList<>(); for (String s : names(f)) names.add(q(s));
        List<String> body = new ArrayList<>(); for (AddressRange r : f.getBody()) body.add("[" + num(r.getMinAddress()) + "," + r.getLength() + "]"); Function th = f.getThunkedFunction(true);
        return "{\"function\":" + q(f.getName()) + ",\"entry\":" + num(f.getEntryPoint()) + ",\"block\":" + q(block(f)) + ",\"names\":" + list(names) + ",\"thunk\":" + (th == null ? "null" : "[" + q(th.getName()) + "," + num(th.getEntryPoint()) + "]")
            + ",\"external\":" + f.isExternal() + "," + signature(f) + ",\"assumed\":" + assumed(f) + ",\"body\":" + list(body);
    }
    /** why the last function has no text: timeout, too_large or damaged; empty when it has one. The decompiler proper dies of its limits of storage and stack */
    String none = ""; private static final java.util.regex.Pattern LARGE = java.util.regex.Pattern.compile("process died|buffer size exceeded|maximum allowable instructions");
    /** the C of one function, null where the decompiler gives none; `write` will write it */
    String text(Function f) {
        long t = System.nanoTime(); DecompileResults r = d.decompileFunction(f, limit, monitor); long ms = (System.nanoTime() - t) / 1000000;
        DecompiledFunction c = r.getDecompiledFunction(); none = c != null ? "" : r.isTimedOut() ? "timeout" : LARGE.matcher(String.valueOf(r.getErrorMessage())).find() ? "too_large" : "damaged"; HighFunction h = r.getHighFunction(); StringBuilder x = new StringBuilder();
        if (h != null) {
            List<String> vs = new ArrayList<>(), gs = new ArrayList<>(), calls = new ArrayList<>(), cover = new ArrayList<>();
            Iterator<HighSymbol> it = h.getLocalSymbolMap().getSymbols();
            while (it.hasNext()) { HighSymbol s = it.next(); DataType dt = s.getDataType(); vs.add("[" + q(s.getName()) + "," + q(type(dt)) + "," + (dt == null ? 0 : dt.getLength()) + "," + places(s.getStorage()) + "," + (s.isParameter() ? s.getCategoryIndex() : -1) + "]"); }
            it = h.getGlobalSymbolMap().getSymbols();
            while (it.hasNext()) { HighSymbol s = it.next(); DataType dt = s.getDataType(); VariableStorage v = s.getStorage(); gs.add("[" + q(s.getName()) + "," + q(type(dt)) + "," + (dt == null ? 0 : dt.getLength()) + "," + places(v) + "]"); }
            Iterator<PcodeOpAST> ops = h.getPcodeOps();
            while (ops.hasNext()) { PcodeOpAST p = ops.next(); if (p.getOpcode() == PcodeOp.CALL || p.getOpcode() == PcodeOp.CALLIND || p.getOpcode() == PcodeOp.CALLOTHER)
                calls.add("[" + num(p.getSeqnum().getTarget()) + "," + (p.getOpcode() == PcodeOp.CALL ? num(p.getInput(0).getAddress()) : "null") + "," + (p.getNumInputs() - 1) + "," + (p.getOutput() == null ? 0 : p.getOutput().getSize()) + "]"); }
            for (PcodeBlockBasic b : h.getBasicBlocks()) if (b.getStart() != null && b.getStop() != null && b.getStart().getAddressSpace().isLoadedMemorySpace() && b.getStop().getOffset() >= b.getStart().getOffset())
                cover.add("[" + num(b.getStart()) + "," + (b.getStop().subtract(b.getStart()) + 2) + "]");
            FunctionPrototype fp = h.getFunctionPrototype();
            x.append(",\"variables\":" + list(vs) + ",\"globals\":" + list(gs) + ",\"calls\":" + list(calls) + ",\"cover\":" + list(cover) + ",\"result\":[" + q(type(fp.getReturnType())) + "," + (fp.getReturnType() == null ? 0 : fp.getReturnType().getLength()) + "," + places(fp.getReturnStorage()) + "],\"model\":" + q(fp.getModelName()));
        }
        if (c != null && r.getCCodeMarkup() != null) {
            List<String> ls = new ArrayList<>();
            for (ClangLine line : new PrettyPrinter(f, r.getCCodeMarkup(), null).getLines()) { long lo = Long.MAX_VALUE; for (ClangToken k : line.getAllTokens()) if (k.getMinAddress() != null) lo = Math.min(lo, k.getMinAddress().getOffset()); ls.add(lo == Long.MAX_VALUE ? "0" : Long.toString(lo)); }
            Set<String> known = new HashSet<>(); List<String> funs = new ArrayList<>(), texts = new ArrayList<>(); Map<String, String> more = new LinkedHashMap<>();
            if (h != null) { Iterator<HighSymbol> it = h.getLocalSymbolMap().getSymbols(); while (it.hasNext()) known.add(it.next().getName()); it = h.getGlobalSymbolMap().getSymbols(); while (it.hasNext()) known.add(it.next().getName()); }
            tokens(r.getCCodeMarkup(), funs, texts, more, known);
            x.append(",\"lines\":" + list(ls) + ",\"names_of_functions\":" + list(funs) + ",\"texts\":" + list(texts) + ",\"more\":" + list(new ArrayList<>(more.values())));
        }
        done.put(f.getEntryPoint(), head(f) + ",\"done\":" + r.decompileCompleted() + ",\"error\":" + q(r.getErrorMessage()) + ",\"ms\":" + ms + x + ",\"c\":" + q(c == null ? null : c.getC()) + "}"); return c == null ? null : c.getC();
    }
    void close() { d.dispose(); }
    /** writes BASE.jsonl and BASE.mem: all functions in the order of their places, with their C where `text` was asked for it */
    void write(String base) throws Exception {
        try (PrintWriter w = new PrintWriter(new OutputStreamWriter(new BufferedOutputStream(new FileOutputStream(base + ".jsonl")), StandardCharsets.UTF_8));
             OutputStream m = new BufferedOutputStream(new FileOutputStream(base + ".mem"))) {
            List<String> blocks = new ArrayList<>(); long at = 0;
            for (MemoryBlock b : currentProgram.getMemory().getBlocks()) {
                if (!b.getStart().isMemoryAddress() || !b.getStart().getAddressSpace().isLoadedMemorySpace() || b.isOverlay()) continue;
                long n = b.getSize(); boolean have = b.isInitialized() && n <= 1L << 28;
                blocks.add("[" + q(b.getName()) + "," + num(b.getStart()) + "," + n + "," + q((b.isRead() ? "r" : "-") + (b.isWrite() ? "w" : "-") + (b.isExecute() ? "x" : "-")) + "," + (have ? at : -1) + "]");
                if (have) { byte[] d = new byte[(int) n]; b.getBytes(b.getStart(), d); m.write(d); at += n; }
            }
            Language l = currentProgram.getLanguage(); CompilerSpec cs = currentProgram.getCompilerSpec(); ghidra.framework.options.Options po = currentProgram.getOptions("s390x"); List<String> opts = new ArrayList<>();
            for (String n : po.getOptionNames()) { Object v = po.getObject(n, null); String s = String.valueOf(v); if (s.length() < 200) opts.add("[" + q(n) + "," + q(s) + "]"); }
            w.println("{\"program\":" + q(currentProgram.getName()) + ",\"signedchar\":" + currentProgram.getDataTypeManager().getDataOrganization().isSignedChar() + ",\"options\":" + list(opts) + ",\"md5\":" + q(currentProgram.getExecutableMD5()) + ",\"format\":" + q(currentProgram.getExecutableFormat()) + ",\"language\":" + q(currentProgram.getLanguageID().toString()) + ",\"cspec\":" + q(cs.getCompilerSpecID().toString())
                + ",\"pointer\":" + currentProgram.getDefaultPointerSize() + ",\"stackpointer\":" + q(cs.getStackPointer() == null ? "" : cs.getStackPointer().getName()) + ",\"convention\":" + q(cs.getDefaultCallingConvention().getName()) + ",\"blocks\":" + list(blocks) + "}");
            for (Function f : currentProgram.getFunctionManager().getFunctions(true)) w.println(done.getOrDefault(f.getEntryPoint(), head(f) + "}"));
            List<DataType> types = new ArrayList<>(seen.values());
            for (int i = 0; i < types.size(); i++) {
                DataType t = types.get(i); String s = "{\"type\":" + q(t.getDisplayName()) + ",\"length\":" + t.getLength();
                if (t instanceof TypeDef td) s += ",\"is\":" + q(td.getDataType().getDisplayName());
                else if (t instanceof Composite k) { List<String> fs = new ArrayList<>(); for (DataTypeComponent e : k.getDefinedComponents()) fs.add("[" + e.getOffset() + "," + q(e.getDataType().getDisplayName()) + "," + e.getLength() + "," + q(e.getFieldName() == null ? e.getDefaultFieldName() : e.getFieldName()) + "]"); s += ",\"union\":" + (t instanceof Union) + ",\"fields\":" + list(fs); }
                else if (t instanceof ghidra.program.model.data.Enum e) { List<String> fs = new ArrayList<>(); for (String n : e.getNames()) fs.add("[" + q(n) + "," + e.getValue(n) + "]"); s += ",\"values\":" + list(fs); }
                else if (t instanceof FunctionDefinition) s += ",\"code\":true";
                w.println(s + "}");
            }
        }
    }
}