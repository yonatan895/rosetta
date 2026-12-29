package s390x.loaders;

import java.util.*;

import ghidra.program.model.address.Address;
import ghidra.program.model.listing.Program;
import ghidra.program.model.mem.*;
import ghidra.program.model.symbol.*;

/**
 * Where Language Environment says that functions begin. Every function of a compiled program carries a description block (PPA1) with its name;
 * the way to it leads from the entry marker in front of the code (XPLINK) or from the first instructions (standard linkage). So the starts and the
 * names are known without following a single branch, also in text that was cut out of a file without a symbol table.
 */
final class LeEntries {
    /**
     * parms: bytes of the parameter list, or -1; length: bytes of code, or 0; unit: the description of the compile unit (PPA2), or 0; frame: bytes of its stack frame with standard linkage;
     * area: where the static storage of the compile unit begins in that of the program (PPA4), or -1
     */
    record Entry(long at, String name, long length, int parms, boolean xplink, boolean wide, boolean varargs, long unit, int frame, long area) {
        Entry(long at, String name, long length, int parms, boolean xplink, boolean wide, boolean varargs, long unit, int frame) { this(at, name, length, parms, xplink, wide, varargs, unit, frame, -1); }
    }

    private LeEntries() {}

    /** the compiler specification for a module: by the linkage of the compiled functions in it */
    static String linkage(byte[] f) {
        String s = "zos";
        for (int k = 0; k + 18 <= f.length; k++) {
            if (f[k] == 0 && f[k + 1] == (byte) 0xC3 && f[k + 2] == 0 && f[k + 3] == (byte) 0xC5 && f[k + 4] == 0 && f[k + 5] == (byte) 0xC5 && f[k + 6] == 0 && f[k + 7] == (byte) 0xF1) return "zos_xplink";
            if (f[k] == 0x47 && f[k + 1] == (byte) 0xF0 && (f[k + 2] & 0xF0) == 0xF0 && f[k + 4] <= 3 && f[k + 4] >= 0 && f[k + 5] == (byte) 0xC3 && f[k + 6] == (byte) 0xC5 && f[k + 7] == (byte) 0xC5) s = "zos_le";
        }
        return s;
    }

    private static final Map<Program, Map<Long, Integer>> WORDS = new WeakHashMap<>();
    /** words of the parameter list by the descriptions that the compiler left with the functions, by the address of the function; none for a list of varying length */
    static synchronized Map<Long, Integer> words(Program p) {
        return WORDS.computeIfAbsent(p, q -> { Map<Long, Integer> m = new HashMap<>(); for (Entry e : find(q)) if (e.parms() >= 0 && !e.varargs()) m.put(e.at(), e.parms() / q.getDefaultPointerSize()); return m; });
    }
    static List<Entry> find(Program p) {
        List<Entry> out = new ArrayList<>();
        for (MemoryBlock m : p.getMemory().getBlocks()) {
            if (!m.isInitialized() || !m.isLoaded() || m.isOverlay() || m.getSize() > 1 << 28) continue;
            byte[] b = new byte[(int) m.getSize()]; try { m.getBytes(m.getStart(), b); } catch (Exception e) { continue; }
            long base = m.getStart().getOffset();
            for (int k = 0; k + 16 <= b.length; k += 2) { Entry e = (b[k] == 0 && b[k + 1] == (byte) 0xC3) ? xplink(b, k, base) : b[k] == 0x47 ? standard(b, k, base) : null; if (e != null) out.add(e); }
        }
        return out;
    }

    /** X'00C300C500C500F1', the distance to the description, the size of the stack frame, then the code */
    private static Entry xplink(byte[] b, int k, long base) {
        if (b[k + 2] != 0 || b[k + 3] != (byte) 0xC5 || b[k + 4] != 0 || b[k + 5] != (byte) 0xC5 || b[k + 6] != 0) return null;
        if (b[k + 7] == (byte) 0xF4) return b[k + 8] != 0 ? new Entry(base + k + 8, null, 0, -1, true, false, false, 0, 0) : null;       // a stub: no description, no frame
        if (b[k + 7] != (byte) 0xF1 || k + 18 > b.length || b[k + 16] == 0) return null;
        long q = k + (long) (int) ZosUtil.u32(b, k + 8); int x = (int) q;
        if (q < 0 || q + 0x14 > b.length || b[x] != 2 || b[x + 1] != (byte) 0xCE) return new Entry(base + k + 16, null, 0, -1, true, false, false, 0, 0);
        int f1 = b[x + 8] & 255, f3 = b[x + 10] & 255, f4 = b[x + 11] & 255, n = x + 0x14; boolean wide = (f1 & 0x80) != 0;
        if ((f3 & 0x80) != 0) n += 4; if ((f3 & 0x40) != 0) n += 4; if ((f3 & 0x20) != 0) n += 8; if ((f3 & 0x10) != 0) n += 4; if ((f3 & 0x08) != 0) n += wide ? 8 : 4; if ((f3 & 0x04) != 0) n += 4; if ((f3 & 0x02) != 0) n += 4;
        if ((f4 & 0x20) != 0) n += 8; if ((f4 & 0x10) != 0) n += wide ? 16 : 8;
        String s = (f4 & 1) == 0 ? null : name(b, n); for (int t = x + 0x14; s == null && (f4 & 1) != 0 && t < x + 0x50; t += 2) s = name(b, t);
        return new Entry(base + k + 16, s, ZosUtil.u32(b, x + 16), ZosUtil.u16(b, x + 12) * 4, true, wide, (f1 & 1) != 0, base + x + (int) ZosUtil.u32(b, x + 4), 0, wide ? area(b, x + (int) ZosUtil.u32(b, x + 4)) : -1);
    }

    private static long area(byte[] b, int unit) {
        if (unit < 0 || unit + 12 > b.length || b[unit] != 3) return -1; int d = (int) ZosUtil.u32(b, unit + 8); long q = (long) unit + d; if (d == 0 || q < 0 || q + 24 > b.length) return -1;
        long a = ZosUtil.u32(b, (int) q + 16) << 32 | ZosUtil.u32(b, (int) q + 20); return a >= 0 && a < 1 << 28 ? a : -1;
    }

    /** B xx(,15), a type byte, C'CEE', the size of the save area, the distance to the description */
    private static Entry standard(byte[] b, int k, long base) {
        if (b[k + 1] != (byte) 0xF0 || (b[k + 2] & 0xF0) != 0xF0 || b[k + 5] != (byte) 0xC3 || b[k + 6] != (byte) 0xC5 || b[k + 7] != (byte) 0xC5 || (b[k + 3] & 1) != 0) return null;
        long q = k + (long) (int) ZosUtil.u32(b, k + 12); String s = null;
        if (q >= 0 && q + 16 <= b.length && b[(int) q + 1] == (byte) 0xCE) s = name(b, (int) q + 2 * (b[(int) q] & 255));
        else if ((b[k + 4] & 255) > 3) return null;                                                                                 // the letters stand there by chance
        int frame = (int) ZosUtil.u32(b, k + 8); return new Entry(base + k, s, 0, -1, false, false, false, 0, frame >= 0x80 && frame < 1 << 24 ? frame : 0);
    }

    /** a name with its length in front, in the characters that names have */
    static String name(byte[] b, int at) {
        if (at < 0 || at + 2 > b.length) return null; int n = ZosUtil.u16(b, at); if (n == 0 || n > 1024 || at + 2 + n > b.length) return null; String s = ZosUtil.ebcdicName(b, at + 2, n); if (s.length() != n) return null;
        for (int k = 0; k < n; k++) { char c = s.charAt(k); if (c <= ' ' || c > '~') return null; } return s;
    }

    /** makes them entry points with their names */
    static int declare(Program p) {
        int n = 0; SymbolTable t = p.getSymbolTable();
        List<Entry> all = find(p); for (Entry e : all) {
            Address a = p.getAddressFactory().getDefaultAddressSpace().getAddress(e.at()); Symbol s = t.getPrimarySymbol(a);
            try { if (e.name() != null && (s == null || !s.getName().equals(e.name().replace(' ', '_')) && s.getSource() != SourceType.USER_DEFINED)) { Symbol x = t.createLabel(a, e.name().replace(' ', '_'), SourceType.IMPORTED); x.setPrimary(); } } catch (Exception x) { /* the address keeps the name it had */ }
            if (!t.isExternalEntryPoint(a)) { t.addExternalEntryPoint(a); n++; }
        }
        p.getOptions("s390x").setInt("Functions of Language Environment", all.size());
        return all.size();
    }
}
