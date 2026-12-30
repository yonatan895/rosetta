package s390x.loaders;

import java.io.ByteArrayInputStream;
import java.util.*;

import ghidra.app.util.MemoryBlockUtils;
import ghidra.app.util.importer.MessageLog;
import ghidra.program.model.address.*;
import ghidra.program.model.listing.*;
import ghidra.program.model.mem.*;
import ghidra.program.model.reloc.Relocation;
import ghidra.program.model.symbol.SourceType;
import ghidra.util.task.TaskMonitor;

/** What the loaders of program objects and object files share: blocks, relocated words, and a place for the names that other modules define. */
final class ZosImage {
    /** functions of the C library that do not come back */
    static final Set<String> LAST = Set.of("exit", "_exit", "_Exit", "__exit", "abort", "__abort", "__assert", "__cabend", "longjmp", "siglongjmp", "_longjmp", "pthread_exit", "quick_exit", "__cxa_throw", "__cxa_rethrow", "__cxa_bad_cast");
    final Program p; final MessageLog log; final Memory mem; private final Map<String, Address> names = new LinkedHashMap<>(); private Address outside; private int slots;

    ZosImage(Program p, MessageLog log) { this.p = p; this.log = log; mem = p.getMemory(); }

    Address at(long a) { return p.getAddressFactory().getDefaultAddressSpace().getAddress(a); }

    void block(String name, long start, byte[] data, int from, long stored, long size, boolean write, boolean exec) throws Exception {
        byte[] b = new byte[(int) size]; System.arraycopy(data, from, b, 0, (int) Math.min(stored, size));
        MemoryBlock m = mem.createInitializedBlock(name, at(start), new ByteArrayInputStream(b), size, TaskMonitor.DUMMY, false); m.setPermissions(true, write, exec);
    }

    /** room for this many names; before the first call of external() */
    void outside(int many) { try { outside = MemoryBlockUtils.addExternalBlock(p, Math.max(0x1000, 16L * (many + 1)), log); } catch (Exception e) { log.appendMsg("no EXTERNAL block: " + e.getMessage()); } }

    /** the address that stands for a name of another module */
    Address external(String name) {
        Address a = names.get(name); if (a != null || outside == null) return a;
        try {
            a = outside.add(16L * slots++); names.put(name, a); Function f = p.getFunctionManager().createFunction(ZosUtil.sanitize(name, "EXT"), a, new AddressSet(a, a), SourceType.IMPORTED);
            String c = p.getCompilerSpec().getDefaultCallingConvention().getName(); if (c.equals("__le") || p.getCompilerSpec().getCompilerSpecID().toString().contains("xplink")) Runtime.declare(f, c, c.equals("__le"));
            if (Runtime.last(name)) f.setNoReturn(true);
        } catch (Exception e) { log.appendMsg("external " + name + ": " + e.getMessage()); }
        return a;
    }

    long word(long a, int size) throws MemoryAccessException { byte[] b = new byte[size]; mem.getBytes(at(a), b); long v = 0; for (byte x : b) v = v << 8 | x & 255; return v; }

    void word(long a, long v, int size, String name) {
        try {
            byte[] was = new byte[size], b = new byte[size]; mem.getBytes(at(a), was); for (int k = size - 1; k >= 0; k--, v >>= 8) b[k] = (byte) v;
            mem.setBytes(at(a), b); p.getRelocationTable().add(at(a), Relocation.Status.APPLIED, 0, new long[0], was, name);
        } catch (Exception e) { log.appendMsg("relocation at " + Long.toHexString(a) + ": " + e.getMessage()); ZosUtil.leftOut(p, "relocation", a, size); }
    }

    void label(long a, String name) { if (name != null && !name.isBlank()) try { p.getSymbolTable().createLabel(at(a), name.replace(' ', '_'), SourceType.IMPORTED); } catch (Exception e) { log.appendMsg("name " + name + ": " + e.getMessage()); } }
}
