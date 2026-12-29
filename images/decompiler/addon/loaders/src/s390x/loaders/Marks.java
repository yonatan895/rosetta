package s390x.loaders;

import java.util.*;
import java.util.regex.*;
import ghidra.app.decompiler.*;
import ghidra.program.model.address.*;
import ghidra.program.model.data.*;
import ghidra.program.model.listing.*;
import ghidra.program.model.pcode.*;
import ghidra.program.model.symbol.*;
import ghidra.util.task.TaskMonitor;

/**
 * The last look at the text that a reader gets. Numbers that C reads as another number than the function has are written so that C reads the same;
 * characters of EBCDIC programs stand beside their numbers; and where the text rests on something that the machine code does not show, a comment
 * that begins with CHECK stands at the place.
 */
class Marks {
    static final String CHECK = "CHECK: "; private static final String LEFT = "remarks may be missing where the text rests on something that the machine code does not show, because ";
    private static final Pattern UNSIGNED = Pattern.compile("(0x[0-9a-f]+|[0-9]+)U"), NEGATIVE = Pattern.compile("-(0x[0-9a-f]+)");
    private static final java.nio.charset.Charset EBCDIC = java.nio.charset.Charset.forName("IBM1047");
    private final Program p; private final DecompInterface d; private final TaskMonitor monitor; private final boolean ebcdic, moved; private final String wide;

    Marks(Program p, DecompInterface d, TaskMonitor monitor, Types types) {
        this.p = p; this.d = d; this.monitor = monitor; this.types = types; wide = p.getDataTypeManager().getDataOrganization().getLongSize() == 8 ? "L" : "LL"; int e = 0, a = 0;
        if (p.getCompilerSpec().getCompilerSpecID().getIdAsString().startsWith("zos")) for (Data x : p.getListing().getDefinedData(true)) if (x.hasStringValue()) { if ("IBM1047".equals(CharsetSettingsDefinition.CHARSET.getCharset(x, ""))) e++; else a++; }
        ebcdic = e > a; moved = p.getCompilerSpec().getCompilerSpecID().getIdAsString().startsWith("zos") && p.getImageBase().getOffset() >= 0xB00000;
    }

    /** gives variables that have come up since then the types of their use; true when something changed */
    interface Types { boolean find(Function f, HighFunction h) throws Exception; }
    private final Types types;

    void go(List<Function> fs) {
        d.toggleCCode(true); d.toggleJumpLoads(true); d.flushCache();
        try { all(fs); } finally { if (whole != null) whole.dispose(); }
    }
    private static final boolean HALVES = !"repaired".equals(System.getenv("S390_DECOMPILER"));        // tools/lab/w/dpat: Ghidra's decompiler with the repair needs no such marks
    private static boolean word(Program p) { return p.getDefaultPointerSize() == 8; }
    private void all(List<Function> fs) {
        int done = 0; for (Function f : fs) { if (monitor.isCancelled()) { for (Function g : fs.subList(done, fs.size())) ShapesAnalyzer.failed(g, LEFT + "the analysis was stopped", null); return; } done++; try { Limit.provoked("marks"); one(f); } catch (Exception | StackOverflowError e) { ShapesAnalyzer.failed(f, LEFT + "the pass that writes them broke off", e); } }
        d.flushCache(); for (Map.Entry<Function, Set<Named>> e : expected.entrySet()) { if (monitor.isCancelled()) return; try { Limit.provoked("missed"); missed(e.getKey(), e.getValue()); } catch (Exception | StackOverflowError x) { ShapesAnalyzer.failed(e.getKey(), LEFT + "the pass that looks after them broke off", x); } }
    }

    private void one(Function f) throws Exception {
        DecompileResults r = Limit.read(d, f, monitor); HighFunction h = r == null ? null : r.getHighFunction(); ClangTokenGroup g = r == null ? null : r.getCCodeMarkup(); if (h == null || g == null) { Limit.none(f, LEFT.replace("because ", "")); return; }
        if (types.find(f, h)) { r = Limit.read(d, f, monitor); h = r == null ? null : r.getHighFunction(); g = r == null ? null : r.getCCodeMarkup(); if (h == null || g == null) { Limit.none(f, LEFT.replace("because ", "")); return; } }
        named.clear(); texts.clear(); for (Iterator<ClangToken> i = g.tokenIterator(true); i.hasNext(); ) if (i.next() instanceof ClangVariableToken t && t.getVarnode() != null && t.getVarnode().isConstant()) texts.put(t.getVarnode(), t.getText());
        edge(f, h); if (HALVES && word(p)) halves(f, h);
        for (Iterator<ClangToken> i = g.tokenIterator(true); i.hasNext(); ) if (i.next() instanceof ClangVariableToken t) { if (t.getText().startsWith("stack0x")) frame(h, t); else if (t.getVarnode() != null && t.getVarnode().isConstant()) { if (!plain(h, t)) number(h, t); } }
        for (Iterator<PcodeOpAST> i = h.getPcodeOps(); i.hasNext(); ) { PcodeOp o = i.next(); signs(o); kinds(h, o); more(h, o); }
        loose(g); if (ebcdic) letters(h, g);
    }

    /** gives one number of the text a name that says the same to a C compiler, or to a reader */
    private void number(HighFunction h, ClangVariableToken t) throws Exception {
        Varnode v = t.getVarnode(); String s = t.getText(), n = null; Matcher m; long x = v.getOffset(); PcodeOp o = t.getPcodeOp();
        if (v.getSize() == 8 && (m = UNSIGNED.matcher(s)).matches() && Long.compareUnsigned(x, 0xffffffffL) <= 0) n = "(" + s + wide + ")";                    // 1U is a number of 32 bits
        else if (v.getSize() == 8 && (m = NEGATIVE.matcher(s)).matches() && -x >= 0x80000000L && -x <= 0xffffffffL) n = "(" + s + wide + ")";                  // -0x80000000 is one without a sign
        else if (ebcdic && v.getSize() == 1 && o != null && (s.startsWith("'") && !s.startsWith("'\\") || compares(o.getOpcode()))) {
            char c = new String(new byte[] { (byte) x }, EBCDIC).charAt(0); boolean minus = (x & 0x80) != 0 && signed(o.getNumInputs() == 2 && compares(o.getOpcode()) ? type(o.getInput(o.getInput(0) == v ? 1 : 0)) : type(v)); if (x == 0x40 || c > ' ' && c < 127) n = String.format(minus ? "(-0x%x/*%s*/)" : "(0x%x/*%s*/)", minus ? 0x100 - (x & 0xff) : x & 0xff, c == '*' || c == '/' ? c == '*' ? "asterisk" : "slash" : "'" + c + "'");
        }
        if (n == null && v.getSize() == 1 && o != null && o.getNumInputs() == 2 && compares(o.getOpcode()) && s.startsWith("-") && unsigned(type(o.getInput(o.getInput(0) == v ? 1 : 0)))) n = String.format("(0x%x)", x & 0xff);         // a char has no sign here
        if (n == null) n = place(v, s, o);
        if (n == null) n = hexadecimal(v, s, o);
        if (n != null) name(h, v, n);
    }
    private void name(HighFunction h, Varnode v, String n) throws Exception {
        long x = v.getOffset(); DynamicHash k = new DynamicHash(v, h.getPcodeOps() == null ? null : h); if (k.getHash() == 0 || k.getAddress() == null || k.getAddress() == Address.NO_ADDRESS) return;
        long value = v.getSize() >= 8 ? x : x << 64 - 8 * v.getSize() >>> 64 - 8 * v.getSize(); EquateTable q = p.getEquateTable(); Equate e = q.getEquate(n); if (e == null) e = q.createEquate(n, value); if (e.getValue() == value) e.addReference(k.getHash(), k.getAddress());
    }
    private static final Pattern PLAIN = Pattern.compile("(-?)(?:0x[0-9a-f]+|[0-9]+)(U?)"), NAME = Pattern.compile("[A-Za-z_]\\w*");
    /** a number that is a place in the program, or the distance back from one, as the address of what stands there; null when it is a plain number. The loaders put programs where numbers seldom look like places (ZosImage). */
    private String place(Varnode v, String s, PcodeOp o) {
        Matcher m = PLAIN.matcher(s); long x = v.getOffset(); int z = v.getSize(); if (!moved || z != p.getDefaultPointerSize() && z != 4 || o == null || !m.matches()) return null;
        switch (o.getOpcode()) { case PcodeOp.INT_ADD: case PcodeOp.INT_SUB: case PcodeOp.COPY: case PcodeOp.CAST: case PcodeOp.STORE: case PcodeOp.LOAD: case PcodeOp.CALL: case PcodeOp.CALLIND: case PcodeOp.RETURN: case PcodeOp.MULTIEQUAL: case PcodeOp.INDIRECT: case PcodeOp.PTRADD: break; default: if (!compares(o.getOpcode())) return null; }
        boolean minus = !m.group(1).isEmpty(); if (minus) x = -x; if (z == 4) x &= 0xffffffffL; Address a; try { a = p.getAddressFactory().getDefaultAddressSpace().getAddress(x); } catch (AddressOutOfBoundsException e) { return null; }
        if (x < p.getImageBase().getOffset() || x > 0x7fffffffL || p.getMemory().getBlock(a) == null) return null; Listing l = p.getListing(); SymbolTable t = p.getSymbolTable(); Symbol n = t.getPrimarySymbol(a); long d = 0; String name, type = z == 4 ? "int" : wide.equals("L") ? "long" : "longlong";
        Symbol b = l.getInstructionContaining(a) == null && (n == null || n.isDynamic()) ? below(a) : null; String near = b == null || b.getName().startsWith("DAT_") ? "" : "/*" + b.getName() + " + " + a.subtract(b.getAddress()) + "*/";
        if (z != p.getDefaultPointerSize() && !(o.getOpcode() == PcodeOp.INT_ADD || o.getOpcode() == PcodeOp.INT_SUB) || z != p.getDefaultPointerSize() && !p.getReferenceManager().hasReferencesTo(a)) return null;          // the lower half of an address: only as part of a distance
        if (n == null || n.isDynamic()) { String c = text(a); if (c != null) near = "/*\"" + c + "\"*/"; }
        if (l.getInstructionContaining(a) != null) { if (p.getFunctionManager().getFunctionAt(a) == null || n == null) return null; }
        else if (n == null) {                                           // inside something that has a name, or behind it with nothing between that anybody refers to
            AddressIterator r = p.getReferenceManager().getReferenceDestinationIterator(a, false); Address q = r.hasNext() ? r.next() : null; if (b != null && (q == null || q.compareTo(b.getAddress()) <= 0)) { n = b; d = a.subtract(b.getAddress()); }
        }
        name = n != null && NAME.matcher(n.getName()).matches() && !(n.isDynamic() && n.getName().startsWith("s_")) ? n.getName() : "DAT_" + a; if (name.startsWith("DAT_")) d = 0; if (d == 0 && n != null && !n.getAddress().equals(a)) name = "DAT_" + a;
        if (name.equals("DAT_" + a) && t.getPrimarySymbol(a) == null) try { t.createLabel(a, name, SourceType.ANALYSIS); } catch (ghidra.util.exception.InvalidInputException x2) { /* the name still tells the place */ }
        String e = "(" + (m.group(2).isEmpty() ? "" : "u") + type + ")&" + name + (d == 0 ? near : " + " + d); return minus ? d == 0 ? "(-" + e + ")" : "(-(" + e + "))" : "(" + e + ")";
    }
    /** the beginning of a text that stands at a place, in characters that may stand in a comment; null when there is none */
    private String text(Address a) {
        byte[] b = new byte[64]; int n; try { n = p.getMemory().getBytes(a, b); } catch (ghidra.program.model.mem.MemoryAccessException e) { return null; }
        for (int k = 0; k < 2; k++) {
            boolean e = ebcdic == (k == 0); if (e && !ebcdic) continue; int i = 0, letters = 0; StringBuilder s = new StringBuilder();
            for (; i < n && b[i] != 0; i++) { char c = e ? new String(b, i, 1, EBCDIC).charAt(0) : (char) (b[i] & 255); if (c == '\n' || c == 0x85) c = ' '; if (c < ' ' || c > 126) break; if (Character.isLetter(c) || c == ' ') letters++; s.append(c == '*' || c == '/' || c == '"' || c == '\\' || c == '\'' ? '.' : c); }
            if (i < 4 || letters * 2 < i || i < n && b[i] != 0) continue; return s.length() > 40 ? s.substring(0, 40) + "..." : s.toString();
        }
        return null;
    }
    /** a number that is floating point in the format of S/370, with its value beside it: hex_add and its like take the bits */
    private String hexadecimal(Varnode v, String s, PcodeOp o) {
        int z = v.getSize(); long x = v.getOffset(); if (z != 8 && z != 4 || o == null || !s.startsWith("0x") || s.endsWith("U")) return null; if (z == 4) x <<= 32; long digits = x & 0xffffffffffffffL; int e = (int) (x >>> 56 & 127) - 64;
        if (o.getOpcode() != PcodeOp.CALLOTHER && (z != 8 || p.getDefaultPointerSize() != 4 || e < -16 || e > 32) || digits >>> 52 == 0 || !hex()) return null;
        double d = (double) digits * Math.pow(2, 4 * e - 56); return "(" + s + (z == 8 ? wide : "") + "/*" + ((digits & 7) == 0 ? "" : "about ") + (x < 0 ? "-" : "") + d + " in hexadecimal floating point*/)";
    }
    private Boolean hex;
    private boolean hex() { if (hex == null) { hex = false; for (InstructionIterator i = p.getListing().getInstructions(true); !hex && i.hasNext(); ) hex = ShapesAnalyzer.HEX.contains(i.next().getMnemonicString()); } return hex; }

    /** the nearest name below a place, within 4096 bytes and the same block; null when code stands there or the name is none that C knows */
    private Symbol below(Address a) {
        Address low = p.getMemory().getBlock(a).getStart(); if (a.equals(low)) return null; if (a.subtract(low) > 0xfff) low = a.subtract(0xfff); SymbolIterator i = p.getSymbolTable().getPrimarySymbolIterator(new AddressSet(low, a.previous()), false); Symbol b = i.hasNext() ? i.next() : null;
        Data c = b == null ? null : p.getListing().getDataAt(b.getAddress()); if (c != null && c.isDefined() && !(c.getDataType() instanceof Array) && !Undefined.isUndefined(c.getDataType()) && a.subtract(b.getAddress()) > c.getLength()) return null;        // one number or address, and this is not its end
        return b == null || b.isDynamic() || !NAME.matcher(b.getName()).matches() || p.getListing().getInstructionContaining(b.getAddress()) != null ? null : b;
    }
    private static boolean compares(int c) { return c == PcodeOp.INT_EQUAL || c == PcodeOp.INT_NOTEQUAL || c == PcodeOp.INT_LESS || c == PcodeOp.INT_LESSEQUAL || c == PcodeOp.INT_SLESS || c == PcodeOp.INT_SLESSEQUAL; }

    private static boolean signed(DataType t) { if (t instanceof TypeDef d) t = d.getBaseDataType(); return t instanceof AbstractIntegerDataType i && i.isSigned(); }
    private static DataType type(Varnode v) { return v.getHigh() == null ? null : v.getHigh().getDataType(); }

    /** a comparison without a sign: C takes a short number for an int, with a sign, when the other side does not say otherwise */
    private boolean plain(HighFunction h, ClangVariableToken t) throws Exception {
        PcodeOp o = t.getPcodeOp(); Varnode v = t.getVarnode(); if (o == null || o.getOpcode() != PcodeOp.INT_LESS && o.getOpcode() != PcodeOp.INT_LESSEQUAL || v.getSize() < 4 || !t.getText().matches("0x[0-9a-f]+|[0-9]+")) return false;
        Varnode x = o.getInput(0) == v ? o.getInput(1) : o.getInput(0); PcodeOp d = x.getDef(); if (x.isConstant()) return false;
        if (sign(x, 0) != Boolean.TRUE) { if (d == null || v.getSize() != 4) return false; switch (d.getOpcode()) { case PcodeOp.INT_ADD: case PcodeOp.INT_SUB: case PcodeOp.INT_MULT: case PcodeOp.INT_2COMP: case PcodeOp.INT_NEGATE: case PcodeOp.INT_LEFT: case PcodeOp.INT_XOR: case PcodeOp.INT_AND: case PcodeOp.INT_OR: case PcodeOp.INT_ZEXT: break; default: return false; } }
        expect(h, o, v, "(" + t.getText() + "U" + (v.getSize() == 8 ? wide : "") + ")"); return true;
    }

    /** places where C would take another number than the machine: bits of a floating point number that go on as a whole number, and bytes with and without a sign side by side */
    /** where the types that stand in the text would give C the other kind of calculation, and no cast says so */
    private static String without(PcodeOp o, int c) {
        int n = o.getNumInputs() == 0 ? 0 : o.getInput(0).getSize(); if (n < 4) return null; Boolean a = sign(o.getInput(0), 0), b = o.getNumInputs() > 1 ? sign(o.getInput(1), 0) : null; boolean ca = o.getInput(0).isConstant(), cb = o.getNumInputs() > 1 && o.getInput(1).isConstant();
        switch (c) {
            case PcodeOp.INT_ZEXT: return !ca && a == Boolean.TRUE ? "extended without its sign here" : null; case PcodeOp.INT_SEXT: return !ca && a == Boolean.FALSE ? "extended with its sign here" : null;
            case PcodeOp.INT_RIGHT: return !ca && a == Boolean.TRUE ? "shifted without its sign here" : null; case PcodeOp.INT_SRIGHT: return !ca && a == Boolean.FALSE ? "shifted with its sign here" : null;
            case PcodeOp.INT_LESS: case PcodeOp.INT_LESSEQUAL: return !ca && !cb && a == Boolean.TRUE && b == Boolean.TRUE ? "compared without signs here" : null; case PcodeOp.INT_DIV: case PcodeOp.INT_REM: return !ca && a == Boolean.TRUE && (cb || b == Boolean.TRUE) ? "divided without signs here" : null;
            case PcodeOp.INT_SLESS: case PcodeOp.INT_SLESSEQUAL: return !ca && a == Boolean.FALSE || !cb && b == Boolean.FALSE ? "compared with signs here" : null; case PcodeOp.INT_SDIV: case PcodeOp.INT_SREM: return !ca && a == Boolean.FALSE || !cb && b == Boolean.FALSE ? "divided with signs here" : null; default: return null;
        }
    }
    private static final Set<Varnode> named = new HashSet<>(); private static final Map<Varnode, String> texts = new HashMap<>();        // of the function at hand
    private record Named(Address at, String name) {}
    private final Map<Function, Set<Named>> expected = new LinkedHashMap<>();
    private void expect(HighFunction h, PcodeOp o, Varnode v, String n) throws Exception { expected.computeIfAbsent(h.getFunction(), k -> new LinkedHashSet<>()).add(new Named(o.getSeqnum().getTarget(), n)); name(h, v, n); }
    /** the decompiler does not always take such a name: then a mark stands there */
    private void missed(Function f, Set<Named> want) throws Exception {
        DecompileResults r = Limit.read(d, f, monitor); ClangTokenGroup g = r == null ? null : r.getCCodeMarkup(); if (g == null) { Limit.none(f, LEFT.replace("because ", "")); return; } Map<String, Integer> have = new HashMap<>();
        for (Iterator<ClangToken> i = g.tokenIterator(true); i.hasNext(); ) if (i.next() instanceof ClangVariableToken t && t.getVarnode() != null && t.getVarnode().isConstant()) have.merge(t.getText(), 1, Integer::sum);
        Map<String, List<Named>> by = new LinkedHashMap<>(); for (Named n : want) by.computeIfAbsent(n.name, k -> new ArrayList<>()).add(n);
        for (Map.Entry<String, List<Named>> e : by.entrySet()) if (have.getOrDefault(e.getKey(), 0) < e.getValue().size()) for (Named n : e.getValue()) mark(p, n.at, "the machine calculates without signs here, with " + e.getKey());
    }
    /** gives a number in the expression the ending U, with which C calculates without signs; false where there is no such number */
    private boolean natural(HighFunction h, PcodeOp o) throws Exception {
        for (Varnode v : o.getInputs()) { if (v.isConstant() || sign(v, 0) != Boolean.TRUE) continue; Varnode k = number(v, 0); if (k == null) { if (o.getOpcode() == PcodeOp.INT_LESS || o.getOpcode() == PcodeOp.INT_LESSEQUAL) continue; return false; }
            long x = k.getSize() == 4 ? (int) k.getOffset() : k.getOffset(); String s = Math.abs(x) < 10 ? Long.toString(Math.abs(x)) : "0x" + Long.toHexString(Math.abs(x)); named.add(k); expect(h, o, k, "(" + (x < 0 ? "-" : "") + s + "U" + (k.getSize() == 8 ? wide : "") + ")"); if (sign(v, 0) == Boolean.FALSE) return true; }
        return false;
    }
    private static Varnode number(Varnode v, int deep) {
        PcodeOp d = v.getDef(); if (d == null || deep > 6 || v.getHigh() == null || v.getHigh().getSymbol() != null) return null;
        switch (d.getOpcode()) { case PcodeOp.INT_ADD: case PcodeOp.INT_SUB: case PcodeOp.INT_MULT: case PcodeOp.INT_AND: case PcodeOp.INT_OR: case PcodeOp.INT_XOR: for (Varnode x : d.getInputs()) if (x.isConstant() && x.getSize() >= 4) return x; for (Varnode x : d.getInputs()) { Varnode n = number(x, deep + 1); if (n != null) return n; } return null; default: return null; }
    }
    /** whether C calculates with a sign, by the way the expression stands in the text; null where its type does not say */
    private static Boolean sign(Varnode v, int deep) {
        DataType t = type(v); if (v.isConstant()) { String s = texts.get(v); return !named.contains(v) && !(s != null && s.contains("U")) && !(v.getSize() == 4 && (v.getOffset() & 0x80000000L) != 0 && s != null && s.startsWith("0x")); }  PcodeOp d = v.getDef(); Boolean own = v.getSize() < 4 ? (Boolean) (t == null || Undefined.isUndefined(t) ? null : Boolean.TRUE) : signed(t) ? Boolean.TRUE : unsigned(t) ? Boolean.FALSE : null;
        if (d == null || deep > 8 || v.getHigh() == null || v.getHigh().getSymbol() != null) return own;                       // a name with a type
        switch (d.getOpcode()) {
            case PcodeOp.INT_ADD: case PcodeOp.INT_SUB: case PcodeOp.INT_MULT: case PcodeOp.INT_AND: case PcodeOp.INT_OR: case PcodeOp.INT_XOR: case PcodeOp.INT_DIV: case PcodeOp.INT_REM: case PcodeOp.INT_SDIV: case PcodeOp.INT_SREM: { Boolean a = sign(d.getInput(0), deep + 1), b = sign(d.getInput(1), deep + 1); return a == Boolean.FALSE || b == Boolean.FALSE ? Boolean.FALSE : a == null || b == null ? null : Boolean.TRUE; }
            case PcodeOp.INT_2COMP: case PcodeOp.INT_NEGATE: case PcodeOp.INT_LEFT: case PcodeOp.INT_RIGHT: case PcodeOp.INT_SRIGHT: return sign(d.getInput(0), deep + 1);
            case PcodeOp.PIECE: return v.getSize() < 4 ? own : Boolean.FALSE;                                                    // CONCAT gives a number without a sign, whatever type the decompiler has for it
            case PcodeOp.LOAD: return type(d.getInput(1)) instanceof Pointer q && q.getDataType() != null && q.getDataType().getLength() == v.getSize() ? signed(q.getDataType()) ? Boolean.TRUE : unsigned(q.getDataType()) ? Boolean.FALSE : null : own;
            default: return own; }
    }
    private static boolean unsigned(DataType t) { if (t instanceof TypeDef d) t = d.getBaseDataType(); return t instanceof AbstractIntegerDataType i && !i.isSigned() && !(t instanceof BooleanDataType); }
    /** storage taken from the stack while the function runs (alloca) moves the stack pointer; the decompiler does not follow that */
    static String convention(Program p, Function g) { String c = g == null ? null : g.getCallingConventionName(); return c == null || c.equals(Function.UNKNOWN_CALLING_CONVENTION_STRING) || c.equals(Function.DEFAULT_CALLING_CONVENTION_STRING) ? p.getCompilerSpec().getDefaultCallingConvention().getName() : c; }
    /** how many words of parameters a call has in the text */
    static int words(PcodeOp o, int word) { int n = 0; for (int k = 1; k < o.getNumInputs(); k++) n += Math.max(1, (o.getInput(k).getSize() + word - 1) / word); return n; }
    /** a call that has fewer arguments in the text than the machine code prepares for it */
    private void prepared(HighFunction h, PcodeOp o, Function g) {
        if (g != null && (Machine.is(g.getEntryPoint().getOffset()) || "__internal".equals(g.getCallingConventionName()) || ShapesAnalyzer.Run.told(o, g) || g.getName().startsWith("__ALCAXP") || g.getSignatureSource().isHigherPriorityThan(SourceType.ANALYSIS) && !g.hasVarArgs())) return; Address at = o.getSeqnum().getTarget(); Instruction i = p.getListing().getInstructionAt(at); if (i == null || !i.getFlowType().isCall()) return;
        boolean nobody = g == null && o.getOpcode() == PcodeOp.CALL || Runtime.unknown(g); int have = words(o, p.getDefaultPointerSize()); Arguments.Ready a = Arguments.at(p, h.getFunction(), at, convention(p, g)); String name = g == null ? "this call" : g.getName(); Integer says = g == null ? null : LeEntries.words(p).get(g.getEntryPoint().getOffset());
        if (says != null && says <= have) return;                       // the compiler's own description of the function: what else stands in the registers is no argument
        if (a.count() > have) mark(p, at, "the machine code has " + a.count() + " words of arguments ready for " + name + ", the text " + (have == 0 ? "none" : "only " + have));
        else if (have == 0 && a.real() != 0) mark(p, at, "the machine code has numbers in floating point registers ready for " + name + ", the text none");
        else if (have == 0 && a.list()) mark(p, at, "register 1 points to a list of parameters for " + name + ", the text has none");
        else if (have == 0 && nobody && a.guess() > 0) mark(p, at, "parameters of this function stand in the registers for " + name + " and may go on to it, the text has no arguments");
        else if (have == 0 && a.maybe() != 0 && (g == null || Runtime.unknown(g))) mark(p, at, "register " + (Integer.numberOfTrailingZeros(a.maybe()) + (convention(p, g).equals("default") ? 1 : 0)) + " has a value for " + name + " here; whether it is an argument is not certain");
    }
    /** names of registers that stand in the text as they are: nothing in it gives them a value */
    private static final Pattern LOOSE = Pattern.compile("(extraout|unaff|in)_[rfx]\\d+\\w*");
    private void loose(ClangTokenGroup g) {
        Set<String> done = new HashSet<>(); boolean body = false; for (Iterator<ClangToken> i = g.tokenIterator(true); i.hasNext(); ) {
            ClangToken t = i.next(); String s = t.getText(); if (s == null || t.getPcodeOp() == null || !(t instanceof ClangVariableToken) || !LOOSE.matcher(s).matches() || !done.add(s)) continue; Address a = t.getPcodeOp().getSeqnum().getTarget(); int k = s.indexOf('_') + 1; String r = s.substring(k).replaceAll("_.*", "");
            if (r.startsWith("x")) mark(p, a, s + ": the place where the comparison ended; the text does not calculate it"); else mark(p, a, s + ": what register " + r.replaceAll("[a-z]+$", "") + " holds " + (s.startsWith("extraout") ? "after the call before; the text does not show where it comes from" : "when the function begins; it is not among the parameters"));
        }
    }
    private void more(HighFunction h, PcodeOp o) {
        if (o.getOpcode() == PcodeOp.CALLIND || o.getOpcode() == PcodeOp.BRANCHIND && h.getJumpTables() != null && Arrays.stream(h.getJumpTables()).noneMatch(t -> t.getSwitchAddress().equals(o.getSeqnum().getTarget()))) { Address at = o.getSeqnum().getTarget(); Instruction i = p.getListing().getInstructionAt(at); if (i != null && i.getFlowType().isJump()) mark(p, at, "this is a branch to a calculated address, and where it goes was not found: if it goes through a table of cases, they are missing in this text"); }
        // a part of a wider variable has no type in the text; when the machine takes it with its sign, the text has to say so
        if (o.getOpcode() == PcodeOp.INT_SEXT && !o.getInput(0).isConstant()) { Varnode v = o.getInput(0); HighVariable w = v.getHigh(); HighSymbol y = w == null ? null : w.getSymbol(); if (y != null && y.getSize() > v.getSize() && y.getSize() <= 8) mark(p, o.getSeqnum().getTarget(), "the part of " + y.getName() + " that is widened here is a number with a sign"); }
        if (o.getOpcode() != PcodeOp.CALL && o.getOpcode() != PcodeOp.CALLIND) return; Function g = o.getOpcode() == PcodeOp.CALL ? p.getFunctionManager().getFunctionAt(o.getInput(0).getAddress()) : null; prepared(h, o, g);
        if (g != null && Runtime.unknown(g) && !Runtime.open(g.getName()) && !g.getName().startsWith("__ALCAXP")) mark(p, o.getSeqnum().getTarget(), "nothing here says what " + g.getName() + " takes and gives back; the arguments are what the registers and the stack hold for it");
        if (g != null && Runtime.open(g.getName())) mark(p, o.getSeqnum().getTarget(), "what " + g.getName() + " takes and gives back is not known; the arguments here are a guess from the registers");
        if (g != null && g.getReturn().getVariableStorage().getVarnodeCount() == 2 && convention(p, g).equals("__le") && o.getOutput() != null) mark(p, o.getSeqnum().getTarget(), Runtime.PAIR);
        if (g != null && g.getName().startsWith("__ALCAXP")) mark(p, o.getSeqnum().getTarget(), "takes storage from the stack (alloca), new storage at each call; the variable of the frame that is named for it next has the same name for all of them");
    }
    private final Set<String> compared = new HashSet<>();
    private void kinds(HighFunction h, PcodeOp o) throws Exception {
        int c = o.getOpcode(); String as = without(o, c); if (as != null && as.contains("without") && natural(h, o)) as = null; if (as != null) mark(p, o.getSeqnum().getTarget(), as);
        if (c == PcodeOp.CAST) {
            DataType a = type(o.getInput(0)), b = type(o.getOutput()); if (a == null || b == null || a.getLength() != b.getLength()) return; boolean x = a instanceof AbstractFloatDataType, y = b instanceof AbstractFloatDataType; if (x == y || !(x ? b : a).getClass().getSimpleName().matches(".*(Integer|Long|Undefined|Short|DWord|QWord).*")) return;
            mark(p, o.getSeqnum().getTarget(), "(" + b.getName() + ") takes the bits here, it does not convert the number");
        } else if ((c == PcodeOp.INT_EQUAL || c == PcodeOp.INT_NOTEQUAL) && o.getInput(0).getSize() < 4 && !o.getInput(0).isConstant() && !o.getInput(1).isConstant()) {
            DataType a = type(o.getInput(0)), b = type(o.getInput(1)); if (a != null && b != null && signed(a) != signed(b)) { String w = o.getInput(0).getSize() == 1 ? "bytes" : "halfwords", s = "numbers of different type stand side by side in == and != here: compare them as " + w; if (compared.add(p.getFunctionManager().getFunctionContaining(o.getSeqnum().getTarget()) + w)) mark(p, o.getSeqnum().getTarget(), s); }
        }
    }

    /** an address in the frame for which the text has no variable: most often the end of a table */
    private void frame(HighFunction h, ClangVariableToken t) {
        String s = t.getText(); long at = Long.parseUnsignedLong(s.substring(7), 16); if (s.length() == 15) at = (int) at; Address a = t.getMinAddress(); if (a == null && t.getPcodeOp() != null) a = t.getPcodeOp().getSeqnum().getTarget(); if (a == null) return; String what = "an address in the stack frame";
        for (Iterator<HighSymbol> i = h.getLocalSymbolMap().getSymbols(); i.hasNext(); ) { HighSymbol x = i.next(); if (!x.getStorage().isStackStorage()) continue; long o = x.getStorage().getStackOffset(); if (o + x.getSize() == at) { what = "the address right behind " + x.getName() + ", which has " + x.getSize() + " bytes"; break; } if (o < at && at < o + x.getSize()) what = x.getName() + " + " + (at - o) + " bytes"; }
        mark(p, a, s + " is " + what);
    }

    /** a table at the end of the part of the frame below the point that the decompiler counts from: it cannot show one that goes on above that point, and what stands there may belong to it */
    private void edge(Function f, HighFunction h) {
        String name = null; long size = 0, next = Long.MAX_VALUE; for (Iterator<HighSymbol> i = h.getLocalSymbolMap().getSymbols(); i.hasNext(); ) { HighSymbol x = i.next(); if (!x.getStorage().isStackStorage() || x.isParameter()) continue; long o = x.getStorage().getStackOffset(); if (o >= 0) next = Math.min(next, o); else if (o + x.getSize() == 0 && x.getDataType() instanceof Array) { name = x.getName(); size = x.getSize(); } }
        if (name == null || next == 0) return; String t = CHECK + name + " may be longer than the " + size + " bytes that stand here" + (next == Long.MAX_VALUE ? "" : ", by up to " + next); if (f.getComment() == null || !f.getComment().contains(t)) f.setComment((f.getComment() == null ? "" : f.getComment() + "\n") + t);
    }

    /** Ghidra's decompiler (12.1.3) splits a register of 64 bits that holds two numbers and on big-endian processors may take the half that is needed for 0. An instruction that calculates and stands in the text only without that step shows the place. */
    static class Whole extends DecompileOptions {
        @Override public void encode(Encoder e, DecompInterface i) throws java.io.IOException {
            e.openElement(ElementId.ELEM_OPTIONSLIST); e.openElement(ElementId.ELEM_CURRENTACTION); ElementId[] x = { ElementId.ELEM_PARAM1, ElementId.ELEM_PARAM2, ElementId.ELEM_PARAM3 }; String[] s = { "decompile", "subvar", "off" };
            for (int k = 0; k < 3; k++) { e.openElement(x[k]); e.writeString(AttributeId.ATTRIB_CONTENT, s[k]); e.closeElement(x[k]); } e.closeElement(ElementId.ELEM_CURRENTACTION); e.closeElement(ElementId.ELEM_OPTIONSLIST);
        }
    }
    private DecompInterface whole;
    private static Map<Address, PcodeOp> places(HighFunction h) {
        Map<Address, PcodeOp> t = new TreeMap<>(); for (Iterator<PcodeOpAST> i = h.getPcodeOps(); i.hasNext(); ) { PcodeOp o = i.next(); switch (o.getOpcode()) {
            case PcodeOp.COPY: case PcodeOp.CAST: case PcodeOp.INDIRECT: case PcodeOp.MULTIEQUAL: case PcodeOp.SUBPIECE: case PcodeOp.PIECE: case PcodeOp.INT_ZEXT: case PcodeOp.INT_SEXT: case PcodeOp.INT_AND: case PcodeOp.INT_OR: case PcodeOp.INT_LEFT: case PcodeOp.INT_RIGHT: case PcodeOp.PTRSUB: break;
            default: t.put(o.getSeqnum().getTarget(), o); } } return t;
    }
    private void halves(Function f, HighFunction h) throws Exception {
        if (whole == null) { whole = new DecompInterface(); whole.setOptions(new Whole()); whole.toggleCCode(false); whole.toggleSyntaxTree(true); whole.openProgram(p); }
        DecompileResults r = whole.decompileFunction(f, Limit.SECONDS, monitor); if (r == null || r.getHighFunction() == null) { ShapesAnalyzer.failed(f, LEFT + Limit.REASON.substring(8), null); return; }
        Set<Address> here = places(h).keySet(); for (Address a : places(r.getHighFunction()).keySet()) if (!here.contains(a)) { Instruction i = p.getListing().getInstructionAt(a); if (i != null) mark(p, a, "what " + i.getMnemonicString() + " at " + a + " calculates is not in the text; the decompiler may have taken one half of a register for 0"); }
    }

    /** a variable without a type that the machine takes as a number with a sign or as a floating point number: the text does not say so */
    private void signs(PcodeOp o) {
        String what; switch (o.getOpcode()) {
            case PcodeOp.INT_SLESS: case PcodeOp.INT_SLESSEQUAL: what = "compared as numbers with a sign"; break; case PcodeOp.INT_SDIV: case PcodeOp.INT_SREM: what = "divided as numbers with a sign"; break; case PcodeOp.INT_SRIGHT: what = "shifted with its sign"; break;
            case PcodeOp.INT_SEXT: what = "a number with a sign"; break; case PcodeOp.FLOAT_ADD: case PcodeOp.FLOAT_SUB: case PcodeOp.FLOAT_MULT: case PcodeOp.FLOAT_DIV: case PcodeOp.FLOAT_LESS: case PcodeOp.FLOAT_LESSEQUAL: case PcodeOp.FLOAT_EQUAL: case PcodeOp.FLOAT_NOTEQUAL: what = "floating point numbers"; break;
            default: return;
        }
        for (Varnode v : o.getInputs()) { HighVariable x = v.getHigh(); if (v.isConstant() || x == null || x.getSymbol() == null || v.getSize() < 4 || !Undefined.isUndefined(x.getDataType())) continue; mark(p, o.getSeqnum().getTarget(), x.getSymbol().getName() + ": " + what); }
    }

    /** the labels of a branch table that are characters of an EBCDIC program, as characters: the decompiler writes labels as numbers and takes no names for them */
    private void letters(HighFunction h, ClangTokenGroup g) {
        Set<String> signed = new HashSet<>(); for (Iterator<ClangToken> i = g.tokenIterator(true); i.hasNext(); ) { String s = i.next().getText(); if (s != null && s.startsWith("-0x")) signed.add(s); }
        for (JumpTable t : h.getJumpTables()) {
            Address[] to = t.getCases(); Integer[] l = t.getLabelValues(); int n = Math.min(to.length, l.length), good = 0, all = 0; Set<Address> other = new HashSet<>(); Map<Address, Integer> same = new HashMap<>();        // where the labels lead that no case of the source had
            for (int i = 0; i < to.length; i++) if (i >= l.length || l[i] == null || l[i] == 0xbad1abe1) other.add(to[i]); else same.merge(to[i], 1, Integer::sum); for (Address x : same.keySet()) if (same.get(x) > 9 && same.get(x) * 3 > n) other.add(x);
            StringBuilder b = new StringBuilder(); for (int i = 0; i < n; i++) { if (l[i] == null || l[i] == 0xbad1abe1 || other.contains(to[i])) continue; all++; if (l[i] < -128 || l[i] > 255) { all = 1 << 20; break; } char c = new String(new byte[] { (byte) (int) l[i] }, EBCDIC).charAt(0); if (c <= ' ' || c >= 127) continue; good++; b.append(b.length() == 0 ? "" : ", ").append(l[i] < 0 ? "-0x" + Integer.toHexString(-l[i]) : l[i] > 127 && signed.contains("-0x" + Integer.toHexString(256 - l[i])) ? "-0x" + Integer.toHexString(256 - l[i]) : "0x" + Integer.toHexString(l[i])).append(c == '*' ? " asterisk" : c == '/' ? " slash" : " '" + c + "'"); }
            if (good >= 2 && good * 4 >= all * 3) note(p, t.getSwitchAddress(), "labels as characters: " + b);
        }
    }

    /** a comment that the reader of the C sees at the statement */
    static void mark(Program p, Address at, String text) { String old = p.getListing().getComment(CommentType.PRE, at); note(p, at, old == null || !old.contains(CHECK) ? CHECK + text : text); }
    private static void note(Program p, Address at, String text) {
        Listing l = p.getListing(); String old = l.getComment(CommentType.PRE, at); if (old != null && old.contains(text)) return; l.setComment(at, CommentType.PRE, old == null ? text : old + "; " + text);
    }
}
