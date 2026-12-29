package s390x.loaders;

import java.io.IOException;
import java.util.*;

import generic.jar.ResourceFile;
import ghidra.framework.Application;
import ghidra.program.model.address.*;
import ghidra.program.model.data.*;
import ghidra.program.model.lang.Register;
import ghidra.program.model.listing.*;
import ghidra.program.model.listing.Function.FunctionUpdateType;
import ghidra.program.model.mem.MemoryBlock;
import ghidra.program.model.symbol.SourceType;
import ghidra.util.task.TaskMonitor;
import utilities.util.FileUtilities;

/**
 * The machine functions: what an instruction does that C has no operator for (long moves, packed decimal, translate, supervisor calls) is a call
 * to an address from 0xF0000000 on, which no program of these machines uses. This class gives those addresses a block, names, parameters and
 * results, from the tables languages/s390x.functions and languages/s390x.svc.
 */
public final class Machine {
    public static final long BASE = 0xF0000000L, SVC = 0xF0001000L, REST = 0xF0002000L, SERVICE = 0xF0005000L, END = 0xF0006000L;
    public static final String BLOCK = "MACHINE";
    private static final Map<Long, String[]> FUNCTIONS = new HashMap<>();
    private static final Map<Integer, String[]> SVCS = new HashMap<>();

    private Machine() {}

    public static boolean is(long address) { return address >= BASE && address < END; }

    static synchronized void tables() throws IOException {
        if (!SVCS.isEmpty()) return;
        for (String l : lines("s390x.functions")) { String[] p = l.split(" "); FUNCTIONS.put(Long.decode(p[0]), p); }
        for (String l : lines("s390x.svc")) { String[] p = l.split(" "); SVCS.put(Integer.parseInt(p[0]), p); }
    }

    private static List<String> lines(String name) throws IOException {
        ResourceFile f = Application.getModuleDataFile("s390x", "languages/" + name); List<String> out = new ArrayList<>();
        for (String l : FileUtilities.getLines(f)) if (!l.isBlank() && !l.startsWith("#")) out.add(l.trim());
        return out;
    }

    /** a supervisor call or a service of an access method: registers 0, 1 and 15 as the macro says */
    static boolean isService(long a) { return a >= SVC && a < REST || a >= SERVICE && a < END; }
    private static int number(long a) { return a >= SERVICE ? 1000 + (int) (a - SERVICE) / 16 : (int) (a - SVC) / 16; }
    static String kinds(long address) { String[] p = FUNCTIONS.get(address); return p == null || p[3].equals("-") ? "" : p[3]; }
    static String name(long address) { String[] p = FUNCTIONS.get(address); return p == null ? "" : p[1]; }

    /** true for a supervisor call that does not come back */
    static boolean endsProgram(long address) {
        String[] p = isService(address) ? SVCS.get(number(address)) : null; return p != null && p.length > 4;
    }

    /** z/OS code whose register 13 has the address of a save area */
    static boolean standard(Program p) { String s = p.getCompilerSpec().getCompilerSpecID().toString(); return s.equals("zos") || s.equals("zos_le"); }

    /** a compiled program: its pointers get their types from the functions they are given to. In an assembler program they are bytes. */
    static boolean isC(Program p) { return !standard(p) || p.getOptions("s390x").getInt("Functions of Language Environment", 0) > 0; }

    /** The function behind an address of this range; made at its first use. */
    static Function function(Program program, long address) throws Exception {
        tables(); Address a = program.getAddressFactory().getDefaultAddressSpace().getAddress(address); FunctionManager fm = program.getFunctionManager(); Function f = fm.getFunctionAt(a);
        if (f != null) return f;
        if (program.getMemory().getBlock(a) == null) {
            Address start = a.getNewAddress(BASE); MemoryBlock b = program.getMemory().createUninitializedBlock(BLOCK, start, END - BASE, false);
            b.setPermissions(true, false, true); b.setComment("machine functions: instructions that C has no operator for");
        }
        List<Parameter> par = new ArrayList<>(); String name, result = "-"; boolean ends = false; int w = program.getDefaultPointerSize(), k = 0;
        DataType number = w == 8 ? UnsignedLongDataType.dataType : UnsignedIntegerDataType.dataType, address_ = isC(program) ? PointerDataType.dataType : new PointerDataType(ByteDataType.dataType), bytes = new PointerDataType(ByteDataType.dataType), string = new PointerDataType(CharDataType.dataType);
        if (isService(address)) {
            int n = number(address); String[] p = SVCS.getOrDefault(n, new String[] { "" + n, "", "r15", "r0,r1,r15" }); name = n >= 1000 ? p[1] : "svc" + n + (p[1].isEmpty() ? "" : "_" + p[1]); result = p[2]; ends = p.length > 4;
            if (!p[3].equals("-")) for (String r : p[3].split(",")) { boolean at = r.startsWith("*"); String q = at ? r.substring(1) : r; par.add(new ParameterImpl(q, at ? address_ : number, program.getRegister(q), program)); }
        } else {
            String[] p = FUNCTIONS.getOrDefault(address, new String[] { "", String.format("machine_%x", address), "-", "-" }); name = p[1]; result = p[2]; int q = 0, d = 0, u = 0;
            if (!p[3].equals("-")) for (char c : p[3].toCharArray()) {
                k++;
                if (c == 'd') par.add(new ParameterImpl("f" + k, Undefined8DataType.dataType, program.getRegister("d" + ++d), program));
                else if (c == 'v') par.add(new ParameterImpl("v" + k, Undefined.getUndefinedDataType(16), program.getRegister("u" + ++u), program));
                else par.add(new ParameterImpl((c == 'n' ? "n" : "p") + k, c == 'p' ? address_ : c == 's' ? string : number, program.getRegister("q" + ++q), program));
            }
        }
        f = fm.createFunction(name, a, new AddressSet(a, a), SourceType.ANALYSIS); boolean count = result.endsWith("#"), text = result.endsWith("$"); result = result.replaceAll("[#$]", ""); Register r = result.equals("-") ? null : program.getRegister(result);
        DataType t = r == null ? VoidDataType.dataType : result.equals("rc") || result.equals("xc") || result.equals("r15") ? IntegerDataType.dataType : count ? number : text ? string : result.equals("rp") ? bytes : result.equals("rd") ? Undefined8DataType.dataType : result.equals("rv") ? Undefined.getUndefinedDataType(16) : number;
        Parameter ret = new ReturnParameterImpl(t, r == null ? VariableStorage.VOID_STORAGE : new VariableStorage(program, r), program);
        f.updateFunction(isService(address) ? "__svc" : "__machine", ret, par, FunctionUpdateType.CUSTOM_STORAGE, true, SourceType.ANALYSIS); if (ends) f.setNoReturn(true);
        return f;
    }
}
