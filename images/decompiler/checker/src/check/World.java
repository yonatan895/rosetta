package check;

import java.util.*;

/** Where things lie while a function runs: the program as loaded, a stack, areas made on demand for pointers, and the storage of the system. The same for the machine code and for the text. */
final class World {
    static final int NONE = -1, IMAGE = 0, STACK = 1, AREA = 2, SYSTEM = 3, HEAP = 4;
    static final long STEP = 1L << 20, MIDDLE = 0x40000;
    final Program p; final boolean wide; final long areas, stackLow, sp, stackHigh, system, heap, stop, caa; final int maxAreas;
    final int spRegister, linkRegister;                       // of the program, as its compiler specification says
    final Map<Long, long[]> descriptors = new HashMap<>(); private final Map<Program.Block, BitSet> changed = new HashMap<>(); boolean ebcdic;
    // the function in hand
    Program.Fn f; int frame; long firstParameter; int slot; long[] pool = new long[0]; final List<Program.Var> parameters = new ArrayList<>(); boolean le; long environment;

    World(Program p) {
        this.p = p; wide = p.wide(); long base = wide ? 0x5000000000L : room(0x10000000L, 0x20000000L); slot = p.pointer;
        areas = base; maxAreas = wide ? 1024 : 200; stackLow = wide ? 0x6000000000L : base + 0x0c900000L; stackHigh = stackLow + 0x200000; sp = stackLow + 0x180000; system = wide ? 0x6800000000L : stackHigh + 0x100000; caa = system + 0x8000;
        heap = wide ? 0x7000000000L : system + 0x100000; p.literals = heap + 0x380000; p.ascii |= p.signedChar; stop = wide ? 0x7f00000000L : base + 0x0ff00000L;
        spRegister = p.stackPointer.equals("r4") ? 4 : p.stackPointer.equals("r13") ? 13 : 15; linkRegister = spRegister == 4 ? 7 : 14; ebcdic = spRegister != 15;
        if (spRegister == 4) descriptors();
    }
    /** a stretch of size bytes that no block of the program touches */
    private long room(long size, long from) { for (long a = from; a + size <= 0x7f000000L; a += 0x01000000L) { boolean free = true; for (Program.Block b : p.blocks) if (b.start() < a + size && b.start() + b.length() > a) free = false; if (free) return a; } return from; }
    /** pairs of environment and entry in the static area: with them a function is called */
    private void descriptors() {
        for (Program.Block b : p.blocks) {
            if (!b.writable() || b.code() || b.bytes() == null) continue; int z = p.pointer;
            for (int i = 0; i + 2 * z <= b.length(); i += z) { long e = word(b.bytes(), i + z, z); Program.Fn t = p.at.get(e); if (t != null && !t.external) descriptors.putIfAbsent(e, new long[] { b.start() + i, word(b.bytes(), i, z) }); }
        }
    }
    static long word(byte[] b, int at, int n) { long v = 0; for (int i = 0; i < n; i++) v = v << 8 | b[at + i] & 255; return v; }

    void function(Program.Fn f, long[] pool) {
        this.f = f; this.pool = pool; Set<Integer> q = new TreeSet<>(); for (long x : pool) if (x > 0x20 && x < 256) { q.add((int) x); if (x < 0x80) q.add(256 - (int) x); } if (f.c != null) { var z = java.util.regex.Pattern.compile("'([^\\\\])'").matcher(f.c); while (z.find()) q.add(p.ascii || spRegister == 15 ? z.group(1).charAt(0) : Ebcdic.of(z.group(1).charAt(0))); } letters = q.size() < 3 ? new int[0] : q.stream().mapToInt(x -> x).toArray(); frame = 0; parameters.clear(); le = false; byte[] b = p.read(f.entry, 12);
        if (spRegister == 13 && b != null && b[0] == 0x47 && (b[1] & 255) == 0xF0 && (b[2] & 0xF0) == 0xF0 && b[5] == (byte) 0xC3 && b[6] == (byte) 0xC5 && b[7] == (byte) 0xC5) { le = true; frame = (int) word(b, 8, 4); if (frame < 0x80 || frame > 1 << 20) frame = 0x200; }
        firstParameter = sp + (spRegister == 15 ? 160 : spRegister == 13 ? 152 : wide ? 2176 : 2112);
        for (Program.Var v : f.vars) if (v.parameter() >= 0) parameters.add(v); if (parameters.isEmpty()) parameters.addAll(f.params);
        long[] d = descriptors.get(f.entry); environment = d != null ? d[1] : p.statics; for (long[] x : f.assumed) if (x[0] == 5 && spRegister == 4) environment = x[1];
    }
    int kind(long a) {
        if (a >= stackLow && a < stackHigh) return STACK;
        if (a >= areas && a < areas + maxAreas * STEP) return AREA;
        if (a >= system && a < system + 0x10000 || a >= 0 && a < 0x2000 && p.block(a) == null) return SYSTEM;
        if (a >= heap && a < heap + 0x400000) return HEAP;
        Program.Block b = p.block(a); return b == null || b.name().equals("MACHINE") ? NONE : IMAGE;
    }
    boolean stack(long a) { return a >= stackLow && a < stackHigh; }
    boolean writable(long base) { for (Program.Block b : p.blocks) if (b.writable() && b.start() < base + Mem.SIZE && b.start() + b.length() > base) return true; return false; }
    /** a pointer into area number k; h decides how it is aligned */
    long pointer(int k, long h) { int t = (int) (h >>> 40 & 15); if (!wide && t > 13) t = 13; return areas + k * STEP + MIDDLE + (t < 10 ? 0 : t < 14 ? 8 * (h >>> 20 & 15) : h >>> 20 & 255); }
    /** whether a is a good pointer already */
    boolean pointer(long a) { int k = kind(a); return k == AREA || k == STACK || k == IMAGE || k == SYSTEM && a >= system; }

    /** some function of the program changes these bytes, so their content at the entry may be anything */
    void changes(long a, int n) { Program.Block b = p.block(a); if (b == null) return; changed.computeIfAbsent(b, k -> new BitSet()).set((int) (a - b.start()), (int) (a - b.start()) + n); }
    /** whether the content of n bytes from a at the entry may be chosen */
    boolean input(long a, int n) {
        switch (kind(a)) {
            case AREA: return true;
            case STACK: return a >= firstParameter && a + n <= firstParameter + 32 * slot;
            case IMAGE: {
                Program.Block b = p.block(a); if (b == null || !b.writable()) return false; BitSet s = changed.get(b); int o = (int) (a - b.start());
                if (s != null && s.get(o)) return true; if (b.code() || b.bytes() == null) return !b.code();
                int q = o & -slot; if (q + slot <= b.length()) { long v = word(b.bytes(), q, slot); if (v != 0 && p.block(wide ? v : v & 0x7fffffffL) != null && (v > 0x2000 || p.block(v).code())) return false; } return true;
            }
            case SYSTEM: return !wide && a >= system + 0x2000 && a + n <= system + 0x7ff8;
            default: return false;
        }
    }

    /** the parameter of the text that lies in a register or at a place of the stack, null if there is none */
    Program.Var parameter(int register, long offset) {
        for (Program.Var v : parameters) for (Program.Place q : v.places()) if (register >= 0 ? q.register() == register : q.space().equals("stack") && offset >= (q.at() & -slot) && offset < q.at() + q.size()) return v; return null;
    }
    static boolean unsigned(String t, boolean signedChar) { return t != null && (t.startsWith("u") && !t.startsWith("undefined") || t.equals("byte") || t.equals("bool") || t.equals("char") && !signedChar || t.equals("undefined") || t.equals("undefined1") || t.equals("undefined2")); }
    /** a value to try for a parameter or a result: small numbers, border values, constants of the function, by the type that the text gives */
    long value(long h, String type, int size, int width) {
        boolean unsigned = unsigned(type, p.signedChar); if (size <= 0 || size > width) size = width; long a = h >>> 8 & 0xffffffffffffL, x;
        switch ((int) (h & 31)) {
            case 0, 1, 2, 3, 4, 5, 6, 7 -> x = a % 10; case 8, 9 -> x = 0; case 10 -> x = 1; case 11, 12 -> x = -1 - (a & 3); case 13, 14, 15 -> x = a % 300; case 16 -> x = (1L << (a & 31)) - 1; case 17 -> x = 1L << (a & 31);
            case 18, 19 -> x = a & 0x7fffffff; case 20, 21 -> x = (int) a; case 22, 23, 24, 25, 26 -> x = pool.length == 0 ? a & 63 : pool[(int) ((a & 0xffff) % pool.length)] + (a >>> 20) % 3 - 1; case 27 -> x = a & 0xffff; case 28 -> x = size == 8 ? h * 31 : (int) a; default -> x = a & 31;
        }
        if (unsigned && x < 0 && (h >>> 50 & 3) != 0) x = -x & 0xfff; int s = 64 - 8 * size; x = x << s; return unsigned || type != null && type.endsWith("*") ? x >>> s : x >> s;
    }
    static boolean pointerType(String t) { return t != null && (t.endsWith("*") || t.equals("pointer") || t.equals("addr") || t.equals("string")); }
    /** the value of a parameter by its type */
    long parameter(Input in, Program.Var v, long h, int number) { return v != null && pointerType(v.type()) ? pointerOrNull(in, h, number) : value(h, v == null ? null : v.type(), v == null ? slot : v.length(), slot); }
    /** parameters that the text calls pointers get areas from the start, now and then none or the one of another */
    long pointerOrNull(Input in, long h, int k) { int t = (int) (h >>> 3 & 31); if (t == 0) return 0; k = 1 + (t == 1 ? k / 2 : k) % 60; if (in.areas <= k) in.areas = k + 1; return pointer(k, h); }

    /** the content of the page from address a at the entry; places chosen on purpose are put in by the caller */
    void fill(long a, byte[] b, Input in) {
        int kind = kind(a), n = b.length; if (kind == NONE) kind = IMAGE;
        switch (kind) {
            case AREA -> area(a, b, in);
            case STACK -> {
                for (int i = 0; i < n; i += 8) put(b, i, 8, in.draw(a + i, 77));
                for (int i = 0; i < n; i += slot) { long at = a + i; if (at < firstParameter || at >= firstParameter + 32 * slot) continue; put(b, i, slot, parameter(in, parameter(-1, at - sp), in.draw(at, 5), (int) (at - firstParameter) / slot + 16)); }
                if (le) fix(a, b, sp + 76, sp - frame); if (spRegister == 13) { fix(a, b, sp + 4, 0); }
            }
            case SYSTEM -> { system(a, b, in); if (!wide) { fix(a, b, caa + 500, p.statics); fix(a, b, caa + 788, 0x7ffffff0L); } if (p.block(0x4b8) == null) { if (wide) fix(a, b, 0x4b8, system + 0x4000); } }
            case HEAP -> Arrays.fill(b, (byte) 0);
            default -> { Arrays.fill(b, (byte) 0); for (Program.Block k : p.blocks) { if (k.bytes() == null || k.start() >= a + n || k.start() + k.length() <= a) continue; int from = (int) Math.max(0, k.start() - a), to = (int) Math.min(n, k.start() + k.length() - a); System.arraycopy(k.bytes(), (int) (a + from - k.start()), b, from, to - from); } }
        }
    }
    /** control blocks of the system: words that are pointers to more of them, small numbers, or nothing, so that a word is not like the one beside it */
    private void system(long a, byte[] b, Input in) {
        if (wide) { for (int i = 0; i < b.length; i += 8) { long at = a + i, h = in.draw(at, 79); int t = (int) (h >>> 60); put(b, i, 8, at < 0x10 || t < 2 ? 0 : system + 0x2000 + ((at * 0x9E3779B1L >>> 7) & 0x5ff8)); } return; }
        for (int i = 0; i < b.length; i += 4) { long at = a + i, h = in.draw(at, 79), x; int t = (int) (h >>> 59); if (wide || at < 0x10) x = 0; else if (at >= caa && at < caa + 0x1000 || at < 0x1000) x = t < 3 ? 0 : system + 0x2000 + ((at * 0x9E3779B1L >>> 7) & 0x5ff8); else x = t < 8 ? 0 : t < 20 ? system + 0x2000 + ((h >>> 9) & 0x5ff8) : t < 28 ? h >>> 9 & 0xff : (int) (h >>> 9); put(b, i, 4, x); }
    }
    private void fix(long a, byte[] b, long at, long v) { if (at >= a && at + slot <= a + b.length) put(b, (int) (at - a), slot, v); }
    static void put(byte[] b, int at, int n, long v) { for (int i = n - 1; i >= 0; i--) { b[at + i] = (byte) v; v >>= 8; } }

    private static final String LETTERS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 .,;:-+*/=()'\"%\\\n\t_";
    private void area(long a, byte[] b, Input in) {
        long number = (a - areas) / STEP; int n = b.length, style = (int) ((in.draw(number, 3) >>> 5) % 12); if (letters.length > 0 && (in.draw(number, 8) & 3) == 0) style = 21; if (reals != 0 && (in.draw(number, 4) & 3) != 0) style = 20;
        for (int i = 0; i < n; i += 8) {
            long h = in.draw(a + i, 11), x; int s = style == 0 || style == 11 ? (int) (h >>> 60) % 7 + 1 : style;
            switch (s) {
                case 1, 8 -> x = small(h) << 32 | small(h * 77 + 5) & 0xffffffffL;
                case 2, 9 -> x = text(h, 0);
                case 3 -> x = h * 0x9E3779B97F4A7C15L;
                case 4 -> x = small(h);
                case 5 -> x = (small(h) & 0xffff) << 48 | (small(h * 3 + 1) & 0xffff) << 32 | (small(h * 5 + 1) & 0xffff) << 16 | small(h * 7 + 1) & 0xffff;
                case 6 -> x = text(h, 1);
                case 20 -> x = reals == 3 && (in.draw(number, 6) & 1) == 0 || reals == 1 ? real(h, false) : real(h, true) << 32 | real(h * 77 + 5, true) & 0xffffffffL;
                case 21 -> { x = 0; long g = h * 0xD6E8FEB86659FD93L; for (int j = 0; j < 8; j++) { int t = (int) (g >>> 8 * j) & 255; x = x << 8 | (t < 150 ? letters[t % letters.length] : t < 170 ? 0 : (int) (text(h * 31 + j, t & 1) >>> 24 & 255)) & 255; } }
                case 7 -> x = (h & 7) == 0 ? h : 0;
                default -> { x = 0; for (int j = 0; j < 8; j++) x = x << 8 | (h >>> 7 * j & 127) % 12; }
            }
            put(b, i, 8, x);
        }
    }
    /** single characters that the text of the function compares with */
    int[] letters = new int[0];
    /** 1: the function works with double numbers, 2: with float ones, 3: with both */
    int reals; boolean hex;
    private long real(long h, boolean single) { long a = h >>> 9 & 0xffff; double d = (h >>> 58) < 32 ? a % 20 : (h >>> 58) < 40 ? 0 : (h >>> 58) < 52 ? -(double) (a % 50) : (a % 4000) / 8.0; if (hex) { long x = Fp.Hex.from(Math.round(d)); return single ? x >>> 32 : x; } return single ? Float.floatToRawIntBits((float) d) & 0xffffffffL : Double.doubleToRawLongBits(d); }
    private long small(long h) { int t = (int) (h >>> 58); long a = h >>> 9 & 0xffffffffffffL; return t < 40 ? a % 12 : t < 46 ? 0 : t < 50 ? -(a & 15) : t < 54 ? a & 0xff : t < 57 ? a & 0xffff : t < 60 && pool.length > 0 ? pool[(int) ((a & 0xffff) % pool.length)] : (int) a; }
    /** eight characters, digits or letters; one in twenty ends the text */
    private long text(long h, int digits) {
        long x = 0; h = h * 0xD6E8FEB86659FD93L; for (int j = 0; j < 8; j++) { int t = (int) (h >>> 8 * j) & 255; char c = digits == 1 ? "0123456789 -+.,x".charAt(t & 15) : LETTERS.charAt(t % LETTERS.length()); int e = t >= 243 ? 0 : ebcdic ? Ebcdic.of(c) : c; x = x << 8 | e; } return x;
    }
}
