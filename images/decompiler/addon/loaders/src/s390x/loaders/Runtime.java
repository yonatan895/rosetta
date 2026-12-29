package s390x.loaders;

import java.util.*;
import ghidra.program.model.address.Address;
import ghidra.program.model.data.*;
import ghidra.program.model.lang.Register;
import ghidra.program.model.listing.*;
import ghidra.program.model.pcode.Varnode;
import ghidra.program.model.symbol.*;

/**
 * Results and parameters of the functions of the C library and of Language Environment, from the tables data/names (of the add-on) and data/site (of a site, which
 * go before them). Ghidra's own archive of the C library describes the one of Linux: its FILE, stat or passwd do not have the fields of z/OS, so that here such
 * an object is only an address. The letters are explained at the head of data/names/functions.txt.
 */
final class Runtime {
    private Runtime() {}
    /** by the name that the text prints; the C name of a linked one; linked names that say something only for a stub of the library */
    private static final Map<String, String> TABLE = new HashMap<>(), PLAIN = new HashMap<>(), STUBS = new HashMap<>();
    private static final Set<String> OPEN = new HashSet<>(), LAST = new HashSet<>();
    private static final String KIND = "[iuhlzLUcspdfxye]", FORM = "[viuhlzLUcspdfxyeDEG]([*]?" + KIND + ")*[.]?(/r)?";
    static {
        read("names/math.txt", true); read("names/functions.txt", true);
        for (String l : lines("names/linked.txt", true)) {
            String[] q = l.split("\t"); if (q.length != 3 || !q[2].matches(FORM + "!?")) { ghidra.util.Msg.error(Runtime.class, "data/names/linked.txt: not understood: " + l); continue; }
            if (!q[0].contains("@")) { STUBS.putIfAbsent(q[0], q[1]); if (!TABLE.containsKey(q[1])) put(q[1], q[2]); continue; } String n = ZosUtil.sanitize(q[0], "EXT"); PLAIN.putIfAbsent(n, q[1]); for (String x : List.of(n, q[1])) if (!TABLE.containsKey(x)) put(x, q[2]); if (last(q[1])) LAST.add(n);
        }
        read("site/functions.txt", false);
    }
    private static List<String> lines(String file, boolean must) {
        List<String> r = new ArrayList<>();
        try { for (String l : utilities.util.FileUtilities.getLines(ghidra.framework.Application.getModuleDataFile("s390x", file))) { l = l.replaceAll("#.*", "").strip(); if (!l.isEmpty()) r.add(l); } }
        catch (java.io.IOException e) { if (must) ghidra.util.Msg.error(Runtime.class, "data/" + file + " is missing: the arguments of library functions will be missing too"); }
        return r;
    }
    private static void put(String name, String t) { if (t.endsWith("!")) { LAST.add(name); t = t.substring(0, t.length() - 1); } OPEN.remove(name); TABLE.put(name, t); }
    private static void read(String file, boolean must) {
        for (String l : lines(file, must)) {
            int k = l.lastIndexOf(':'); if (k < 1) { ghidra.util.Msg.error(Runtime.class, "data/" + file + ": not understood: " + l); continue; } String n = l.substring(0, k).trim(), t = l.substring(k + 1).trim(); if (n.contains("@")) n = ZosUtil.sanitize(n, "EXT");
            if (t.equals("?")) { OPEN.add(n); TABLE.remove(n); } else if (t.matches(FORM + "!?")) put(n, t); else ghidra.util.Msg.error(Runtime.class, "data/" + file + ": not understood: " + l);
        }
    }
    /** a function whose parameters stay unknown, as somebody at this site found */
    static boolean open(String name) { return OPEN.contains(name); }
    /** a function that does not come back */
    static boolean last(String name) { return LAST.contains(name) || ZosImage.LAST.contains(name); }
    static boolean knows(String name) { return TABLE.containsKey(name); }
    /** the C name of a function that is linked under another one, without the ending for its character set */
    static String plain(String name) { String n = PLAIN.getOrDefault(name, name); return n.startsWith("__") && n.endsWith("_a") ? n.substring(2, n.length() - 2) : n; }

    /** a function that is no more than the way into another module: a few instructions, the last one a branch through a register that is not the one for the way back */
    static boolean stub(Function f) {
        try {
            long n = f.getBody().getNumAddresses(); if (n < 2 || n > 16 || f.getBody().getNumAddressRanges() != 1) return false; byte[] b = new byte[2]; if (f.getProgram().getMemory().getBytes(f.getBody().getMaxAddress().subtract(1), b) != 2) return false;
            int r = b[1] & 15; return b[0] == 7 && (b[1] & 0xf0) == 0xf0 && r != 0 && r != (Machine.standard(f.getProgram()) ? 14 : f.getProgram().getCompilerSpec().getCompilerSpecID().toString().contains("xplink") ? 7 : 14);
        } catch (Exception e) { return false; }
    }
    /** a function of which only the name is here: nothing in the program and in the tables says what it takes */
    static boolean unknown(Function f) {
        if (f == null || Machine.is(f.getEntryPoint().getOffset()) || f.getSignatureSource().isHigherPriorityThan(SourceType.ANALYSIS) || "__internal".equals(f.getCallingConventionName())) return false; ghidra.program.model.mem.MemoryBlock b = f.getProgram().getMemory().getBlock(f.getEntryPoint());
        for (Symbol s : f.getProgram().getSymbolTable().getSymbols(f.getEntryPoint())) if (s.getName().startsWith("_Z")) return false;      // the name itself says the parameters
        return f.isExternal() || b == null || b.getName().equals("EXTERNAL") || stub(f);
    }

    private static DataType type(char c, DataTypeManager m) {
        switch (c) {
            case 'v': return VoidDataType.dataType; case 'i': return IntegerDataType.dataType; case 'u': return UnsignedIntegerDataType.dataType; case 'h': return ShortDataType.dataType;
            case 'l': return LongDataType.dataType; case 'z': return UnsignedLongDataType.dataType; case 'c': return CharDataType.dataType; case 's': return new PointerDataType(CharDataType.dataType, m);
            case 'L': return m.getDataOrganization().getLongSize() == 8 ? LongDataType.dataType : LongLongDataType.dataType; case 'U': return m.getDataOrganization().getLongSize() == 8 ? UnsignedLongDataType.dataType : UnsignedLongLongDataType.dataType;
            case 'd': return DoubleDataType.dataType; case 'f': return FloatDataType.dataType; case 'x': return Undefined8DataType.dataType; case 'y': return Undefined4DataType.dataType; case 'e': return Undefined.getUndefinedDataType(16);
            case 'D': return pair("div_t", IntegerDataType.dataType, m); case 'E': return pair("ldiv_t", LongDataType.dataType, m); case 'G': return pair("lldiv_t", type('L', m), m);
            default: return new PointerDataType(VoidDataType.dataType, m);
        }
    }
    private static DataType pair(String name, DataType t, DataTypeManager m) { StructureDataType s = new StructureDataType(new CategoryPath("/library"), name, 0, m); t = t.clone(m); s.add(t, "quot", null); s.add(t, "rem", null); return s; }
    static final String PAIR = "the result of 64 bits is taken from registers 15 and 0; compare with the instructions behind the call";

    /** gives a function of the library its result and parameters; convention: null to leave it; hidden: a result in floating point or a structure comes back through an address in front of the parameters */
    static boolean declare(Function f, String convention, boolean hidden) {
        // a function without a name of its own is linked under its C name in capitals
        String n = f.getName(), t = TABLE.get(n); if (t == null && !OPEN.contains(n) && STUBS.containsKey(n) && stub(f)) t = TABLE.get(STUBS.get(n)); if (t == null && !OPEN.contains(n) && n.length() <= 8 && n.equals(n.toUpperCase()) && stub(f)) t = TABLE.get(n.toLowerCase()); if (t == null || f.getSignatureSource() == SourceType.USER_DEFINED) return false;
        try {
            Program p = f.getProgram(); DataTypeManager m = p.getDataTypeManager(); int word = p.getDefaultPointerSize(); boolean registers = t.endsWith("/r"); if (registers) t = t.substring(0, t.length() - 2); boolean more = t.endsWith("."); if (more) t = t.substring(0, t.length() - 1);
            List<DataType> in = new ArrayList<>(); char b = t.charAt(0); DataType back = type(b, m).clone(m); String own = convention != null ? convention : f.getCallingConventionName(); StringBuilder kinds = new StringBuilder();
            if (hidden && !registers && "dfxyeDEG".indexOf(b) >= 0 || !hidden && word == 4 && own.contains("xplink") && b == 'G') { in.add(new PointerDataType(back, m)); kinds.append('p'); back = VoidDataType.dataType; b = 'v'; }
            for (int k = 1; k < t.length(); k++) { boolean at = t.charAt(k) == '*'; if (at) k++; DataType x = type(t.charAt(k), m).clone(m); in.add(at ? new PointerDataType(x, m) : x); kinds.append(at ? 'p' : t.charAt(k)); }
            boolean xplink = own.contains("xplink"), custom = registers || hidden && "LU".indexOf(b) >= 0 && word == 4 || xplink && (b + kinds.toString()).chars().anyMatch(c -> (word == 4 ? "LUxyeDEG" : "xyeDEG").indexOf(c) >= 0);
            List<Parameter> par = new ArrayList<>(); Place place = new Place(p, xplink, registers); for (int k = 0; k < in.size(); k++) { String name = k == 0 && back instanceof VoidDataType && t.charAt(0) != 'v' ? "result" : null; par.add(custom ? new ParameterImpl(name, in.get(k), place.next(in.get(k), kinds.charAt(k)), p) : new ParameterImpl(name, in.get(k), p)); }
            if (custom) f.updateFunction(convention, new ReturnParameterImpl(back, place.back(back, b), p), par, Function.FunctionUpdateType.CUSTOM_STORAGE, true, SourceType.IMPORTED);
            else f.updateFunction(convention, new ReturnParameterImpl(back, p), par, Function.FunctionUpdateType.DYNAMIC_STORAGE_FORMAL_PARAMS, true, SourceType.IMPORTED);
            f.setVarArgs(more); return true;
        } catch (Exception e) { ghidra.util.Msg.error(Runtime.class, "the parameters of " + n + " (" + t + ") could not be set", e); return false; }
    }
    /**
     * Where parameters and results stand that the conventions of the languages cannot say (z/OS Language Environment Vendor Interfaces, "CALL linkage conventions"): the list of parameters has words;
     * a number of 64 bits takes two of them in a 31-bit program, without a gap. XPLINK has the first three words in registers 1 to 3 and floating point in 0, 2, 4, 6, which leaves its words empty.
     */
    private static final class Place {
        final Program p; final boolean xplink, registers; final int word; int at, real;
        Place(Program p, boolean xplink, boolean registers) { this.p = p; this.xplink = xplink; this.registers = registers; word = p.getDefaultPointerSize(); }
        private Varnode register(String n, int size) { Register r = p.getRegister(n); Address a = r.getAddress(); return new Varnode(a, size); }
        VariableStorage next(DataType t, char c) throws Exception {
            int z = t.getLength(), n = Math.max(1, (z + word - 1) / word), from = at; at += n; if (registers) return new VariableStorage(p, register("r" + (from + 1), word));
            if (xplink && "dfxy".indexOf(c) >= 0 && real < 4) return new VariableStorage(p, register("f" + 2 * real++, z));
            if (xplink && c == 'e' && real < 3) { real += 2; return new VariableStorage(p, register("f" + (2 * real - 4), 8), register("f" + (2 * real - 2), 8)); }
            int base = xplink ? word == 8 ? 2176 : 2112 : 152; if (!xplink || from >= 3) return new VariableStorage(p, base + word * (from + n) - (n == 1 ? z : word * n), z);
            List<Varnode> v = new ArrayList<>(); for (int k = from; k < from + n; k++) v.add(k < 3 ? register("r" + (k + 1), word) : new Varnode(p.getAddressFactory().getStackSpace().getAddress(base + word * k), word)); if (n == 1 && z < word) v.set(0, new Varnode(v.get(0).getAddress().add(word - z), z)); return new VariableStorage(p, v);
        }
        VariableStorage back(DataType t, char c) throws Exception {
            int z = t.getLength(); if (t instanceof VoidDataType) return VariableStorage.VOID_STORAGE;
            if ("dfxy".indexOf(c) >= 0) return new VariableStorage(p, register("f0", z)); if (c == 'e') return new VariableStorage(p, register("f0", 8), register("f2", 8));
            if ("LU".indexOf(c) >= 0 && word == 4) return xplink ? new VariableStorage(p, register("r2", 4), register("r3", 4)) : new VariableStorage(p, register("r15", 4), register("r0", 4));
            if ("DEG".indexOf(c) >= 0) { List<Varnode> v = new ArrayList<>(); for (int k = 0; k * word < z; k++) { if (k == 3) throw new IllegalArgumentException("a structure of " + z + " bytes comes back in storage"); v.add(register("r" + (k + 1), word)); } return new VariableStorage(p, v); }
            Register r = p.getRegister(registers ? "r0" : xplink ? "r3" : "r15"); return new VariableStorage(p, z < word ? new Varnode(r.getAddress().add(word - z), z) : new Varnode(r.getAddress(), z));
        }
    }
}
