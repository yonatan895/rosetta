package check;

import java.util.*;

/**
 * Where the values of one run of the machine code came from: every value that depends on the input is a node, an input itself (a "cell") or an operation on
 * others. With them an input can be changed so that a comparison comes out the other way, and a wild address leads back to the cell that has to be a pointer.
 */
final class Nodes {
    static final byte CELL = 1, ADD = 2, SUB = 3, AND = 4, OR = 5, XOR = 6, SHL = 7, SHR = 8, SAR = 9, ZEXT = 10, SEXT = 11, MUL = 12, PART = 13, JOIN = 14, TABLE = 15, OTHER = 16, ROT = 17, TRUNC = 18, DECIMAL = 19, PACKED = 20, DIV = 21, REM = 22;
    /** kinds of cells: storage, general register at the entry, result of a call, floating-point register at the entry, floating-point result of a call */
    static final int MEMORY = 0, REGISTER = 1, RESULT = 2, FLOATING = 3, FRESULT = 4;
    static final int LIMIT = 1 << 20;
    byte[] op = new byte[4096], w = new byte[4096]; int[] l = new int[4096], r = new int[4096]; long[] c = new long[4096], v = new long[4096]; int n = 1;

    void clear() { n = 1; }
    static long mask(int w) { return w >= 8 ? -1L : (1L << 8 * w) - 1; }
    int make(int o, int left, int right, long k, long value, int width) {
        if (n >= LIMIT) return 0;
        if (n == op.length) { int m = n * 2; op = Arrays.copyOf(op, m); w = Arrays.copyOf(w, m); l = Arrays.copyOf(l, m); r = Arrays.copyOf(r, m); c = Arrays.copyOf(c, m); v = Arrays.copyOf(v, m); }
        op[n] = (byte) o; w[n] = (byte) width; l[n] = left; r[n] = right; c[n] = k; v[n] = value & mask(width); return n++;
    }
    int cell(int kind, int epoch, long at, long value, int width) { return make(CELL, kind, epoch, at, value, width); }
    /** a op b, both of width bytes; 0 for a value that does not depend on the input */
    int bin(int o, int a, long va, int b, long vb, long value, int width) { return a == 0 && b == 0 ? 0 : a == b && (o == SUB || o == XOR) ? 0 : make(o, a, b, a == 0 ? va : b == 0 ? vb : 0, value, width); }
    int un(int o, int a, long by, long value, int width) { return a == 0 ? 0 : make(o, a, 0, by, value, width); }
    int widen(int o, int a, long value, int width) { return a == 0 ? 0 : w[a] == width ? a : make(o, a, 0, 0, value, width); }
    int other(int a, int b, long value, int width) { return a == 0 && b == 0 ? 0 : make(OTHER, a, b, 0, value, width); }
    /** width bytes of a, by bytes from the right */
    int part(int a, int by, int width) { return a == 0 ? 0 : by == 0 && w[a] == width ? a : make(PART, a, 0, by, v[a] >>> 8 * by, width); }
    /** a with the width bytes of b put in, by bytes from the right */
    int join(int a, long va, int b, long vb, int by, int bytes, int width) { return a == 0 && b == 0 ? 0 : bytes == width ? b : make(JOIN, a, b, by | bytes << 8, va & ~(mask(bytes) << 8 * by) | (vb & mask(bytes)) << 8 * by, width); }
    /** a decimal number in storage: n bytes, packed or zoned */
    int decimal(int epoch, long at, int n, boolean zoned, long value) { return make(DECIMAL, epoch, n | (zoned ? 256 : 0), at, value, 8); }

    /** one change of an input */
    record Change(int kind, int epoch, long at, byte[] value, byte[] old) {}
    interface Constants { byte[] read(long a, int n); }
    Constants constants;
    static byte[] bytes(long v, int n) { byte[] b = new byte[n]; for (int i = n - 1; i >= 0; i--) { b[i] = (byte) v; v >>= 8; } return b; }

    /** the changes that give node k the value want as far as they can be found; what they do is seen when the input runs */
    boolean solve(int k, long want, List<Change> out) { int size = out.size(); if (solve(k, want, out, 0)) return true; back(out, size); return false; }
    private static void back(List<Change> out, int size) { while (out.size() > size) out.remove(out.size() - 1); }
    private boolean solve(int k, long want, List<Change> out, int depth) {
        if (k == 0 || depth > 80) return false;
        want &= mask(w[k]); if (v[k] == want && op[k] != CELL && op[k] != DECIMAL) return true;
        int a = l[k], b = r[k]; long q = c[k];
        switch (op[k]) {
            case CELL: out.add(new Change(a, b, q, bytes(want, w[k]), bytes(v[k], w[k]))); return true;
            case DECIMAL: { byte[] x = Dec.make(want, b & 255, b > 255); if (x == null) return false; out.add(new Change(MEMORY, a, q, x, null)); return true; }
            case ADD: return b == 0 ? solve(a, want - q, out, depth + 1) : a == 0 ? solve(b, want - q, out, depth + 1) : either(a, want - v[b], b, want - v[a], out, depth);
            case SUB: return b == 0 ? solve(a, want + q, out, depth + 1) : a == 0 ? solve(b, q - want, out, depth + 1) : either(a, want + v[b], b, v[a] - want, out, depth);
            case AND: { if (a != 0 && b != 0) { int size = out.size(); if ((want & ~v[b]) == 0 && solve(a, v[a] & ~v[b] | want, out, depth + 1)) return true; back(out, size); return (want & ~v[a]) == 0 && solve(b, v[b] & ~v[a] | want, out, depth + 1); } int s = a == 0 ? b : a; return (want & ~q) == 0 && solve(s, v[s] & ~q | want, out, depth + 1); }
            case OR: { if (a != 0 && b != 0) { int size = out.size(); if ((v[b] & ~want) == 0 && solve(a, want & ~v[b] | v[a] & v[b], out, depth + 1)) return true; back(out, size); return (v[a] & ~want) == 0 && solve(b, want & ~v[a] | v[a] & v[b], out, depth + 1); } int s = a == 0 ? b : a; return (q & ~want & mask(w[k])) == 0 && solve(s, want & ~q | v[s] & q, out, depth + 1); }
            case XOR: return a != 0 && b != 0 ? either(a, want ^ v[b], b, want ^ v[a], out, depth) : solve(a == 0 ? b : a, want ^ q, out, depth + 1);
            case SHL: { int s = (int) q; if (s >= 64 || (want & (1L << s) - 1) != 0) return false; long keep = v[a] & ~(mask(w[k]) >>> s); return solve(a, want >>> s | keep, out, depth + 1); }
            case SHR: { int s = (int) q; if (s >= 64) return false; long x = want << s; if ((x & mask(w[a])) >>> s != want) return false; return solve(a, x | v[a] & (1L << s) - 1, out, depth + 1); }
            case SAR: { int s = (int) q; if (s >= 8 * w[k]) return false; long x = want << s | v[a] & (1L << s) - 1; return solve(a, x, out, depth + 1); }
            case ROT: { int s = (int) q, z = 8 * w[k]; long x = z == 64 ? Long.rotateRight(want, s) : Integer.rotateRight((int) want, s) & 0xffffffffL; return solve(a, x, out, depth + 1); }
            case ZEXT: return (want & ~mask(w[a])) == 0 && solve(a, want, out, depth + 1);
            case SEXT: { long x = want & mask(w[a]); int s = 64 - 8 * w[a]; return ((x << s >> s) & mask(w[k])) == want && solve(a, x, out, depth + 1); }
            case TRUNC: { int s = 64 - 8 * w[k]; return solve(a, want << s >> s, out, depth + 1); }
            case MUL: { if (a != 0 && b != 0) return either(a, v[b] != 0 && want % v[b] == 0 ? want / v[b] : v[a], b, v[a] != 0 && want % v[a] == 0 ? want / v[a] : v[b], out, depth); int s = a == 0 ? b : a; int t = 64 - 8 * w[k]; long x = want << t >> t, y = q << t >> t; return y != 0 && x % y == 0 && solve(s, x / y, out, depth + 1); }
            case DIV: { if (b != 0 || q == 0) return false; int t = 64 - 8 * w[k]; long x = want << t >> t; return solve(a, x * q, out, depth + 1); }
            case REM: { if (b != 0 || q == 0) return false; int t = 64 - 8 * w[k]; long x = want << t >> t; if (Math.abs(x) >= Math.abs(q)) return false; int u = 64 - 8 * w[a]; long y = v[a] << u >> u; return solve(a, x < 0 != y < 0 ? x : y - y % q + x, out, depth + 1); }
            case PART: { int s = 8 * (int) q; return solve(a, v[a] & ~(mask(w[k]) << s) | want << s, out, depth + 1); }
            case JOIN: {
                int s = 8 * (int) (q & 255), n = (int) (q >> 8); long m = mask(n) << s; boolean ok = true;
                if (((want ^ v[k]) & m) != 0) ok = b != 0 && solve(b, (want & m) >>> s, out, depth + 1);
                if (ok && ((want ^ v[k]) & ~m) != 0) ok = a != 0 && solve(a, want & ~m | v[a] & m, out, depth + 1);
                return ok;
            }
            case TABLE: {
                if (constants == null) return false; int z = w[k];
                for (int i = 1; i <= 512; i++) for (int s = -1; s <= 1; s += 2) {
                    long at = q + (long) s * i * z; byte[] x = constants.read(at, z); if (x == null) continue; long y = 0; for (byte t : x) y = y << 8 | t & 255;
                    if (y == want) { int size = out.size(); if (solve(a, at, out, depth + 1)) return true; back(out, size); }
                }
                return false;
            }
            default: return false;
        }
    }
    private boolean either(int a, long x, int b, long y, List<Change> out, int depth) { int size = out.size(); if (solve(a, x, out, depth + 1)) return true; back(out, size); return solve(b, y, out, depth + 1); }
    /** the size of an address: a narrower value cannot hold one */
    int address = 4;
    /** the terms of a sum (an address): the nodes that are added */
    void terms(int k, List<Integer> out, int depth) {
        if (k == 0) return; if (depth > 40) { out.add(k); return; }
        switch (op[k]) {
            case ADD -> { terms(l[k], out, depth + 1); terms(r[k], out, depth + 1); }
            case SUB -> { terms(l[k], out, depth + 1); if (l[k] == 0) out.add(r[k]); }
            case ZEXT, SEXT, TRUNC -> { if (w[l[k]] >= address) terms(l[k], out, depth + 1); else out.add(k); }
            case AND -> { long m = c[k] | ~mask(w[k]); if ((l[k] == 0 || r[k] == 0) && w[k] >= 4 && (m | 0x80000007L) == -1L) terms(l[k] == 0 ? r[k] : l[k], out, depth + 1); else out.add(k); }
            case PART -> { if (c[k] == 0 && w[k] >= address) terms(l[k], out, depth + 1); else out.add(k); }
            default -> out.add(k);
        }
    }
    /** cells below a node, at most limit */
    void leaves(int k, Set<Integer> out, int limit) {
        ArrayDeque<Integer> q = new ArrayDeque<>(); Set<Integer> seen = new HashSet<>(); q.add(k);
        while (!q.isEmpty() && out.size() < limit && seen.size() < 2000) { int x = q.poll(); if (x == 0 || !seen.add(x)) continue; if (op[x] == CELL || op[x] == DECIMAL) out.add(x); else { if (l[x] != 0) q.add(l[x]); if (r[x] != 0) q.add(r[x]); } }
    }
}
