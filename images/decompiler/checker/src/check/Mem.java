package check;

import java.lang.invoke.*;
import java.nio.ByteOrder;
import java.util.*;

/** The storage of one run: what World says about its content at the entry, and every change since. Each byte knows from which value it came. */
final class Mem {
    static final int SIZE = 1024; static final byte WRITTEN = 1, KNOWN = 2, CALLEE = 4;
    static final class Page { long base; int kind; boolean writable, dirty, stale; byte[] d = new byte[SIZE], init, flag = new byte[SIZE], index; int[] node; long digest; }
    private static final VarHandle L = MethodHandles.byteArrayViewVarHandle(long[].class, ByteOrder.BIG_ENDIAN), I = MethodHandles.byteArrayViewVarHandle(int[].class, ByteOrder.BIG_ENDIAN), S = MethodHandles.byteArrayViewVarHandle(short[].class, ByteOrder.BIG_ENDIAN);
    final World w; final Input in; final Nodes t; final HashMap<Long, Page> pages = new HashMap<>(); private final Page[] near = new Page[64];
    /** address and length of every change, where somebody wants to know */
    List<long[]> journal; /** where the function itself wrote since its last call */ List<long[]> since;
    Mem(World w, Input in, Nodes t) { this.w = w; this.in = in; this.t = t; }

    Page page(long a) { Page g = near[(int) (a >>> 10) & 63]; return g != null && g.base == (a & -SIZE) ? g : find(a); }
    private Page find(long a) {
        long base = a & -SIZE; Page g = pages.get(base);
        if (g == null) {
            int kind = w.kind(a); if (kind == World.NONE) kind = w.kind(base); if (kind == World.NONE) { Fault f = Fault.check(w.wide && a >>> 42 != 0 ? 5 : 4, a); throw f; }
            g = new Page(); g.base = base; g.kind = kind; g.writable = kind != World.IMAGE || w.writable(base); w.fill(base, g.d, in);
            for (Map.Entry<Input.Key, byte[]> e : in.set.entrySet()) { Input.Key k = e.getKey(); if (k.kind() != Nodes.MEMORY || k.epoch() != 0 || k.at() >= base + SIZE || k.at() + k.width() <= base) continue; byte[] b = e.getValue(); for (int i = 0; i < b.length; i++) { long o = k.at() + i - base; if (o >= 0 && o < SIZE) g.d[(int) o] = b[i]; } }
            pages.put(base, g);
        }
        near[(int) (a >>> 10) & 63] = g; return g;
    }
    private Page change(long a) {
        Page g = page(a); if (!g.writable) { Fault f = Fault.check(4, a); f.write = true; throw f; }
        if (!g.dirty) { g.init = g.d.clone(); g.dirty = true; } g.stale = true; return g;
    }
    int b(long a) { return page(a).d[(int) a & SIZE - 1] & 255; }
    long load(long a, int n) {
        int o = (int) a & SIZE - 1;
        if (o + n <= SIZE) { byte[] d = page(a).d; switch (n) { case 1: return d[o] & 255; case 2: return (short) S.get(d, o) & 0xffff; case 4: return (int) I.get(d, o) & 0xffffffffL; case 8: return (long) L.get(d, o); default: long v = 0; for (int i = 0; i < n; i++) v = v << 8 | d[o + i] & 255; return v; } }
        long v = 0; for (int i = 0; i < n; i++) v = v << 8 | b(a + i); return v;
    }
    byte[] bytes(long a, int n) { byte[] r = new byte[n]; for (int i = 0; i < n; ) { Page g = page(a + i); int o = (int) (a + i) & SIZE - 1, k = Math.min(n - i, SIZE - o); System.arraycopy(g.d, o, r, i, k); i += k; } return r; }
    void store(long a, int n, long v, int node) {
        if (journal != null) journal.add(new long[] { a, n }); if (since != null) since.add(new long[] { a, n });
        int o = (int) a & SIZE - 1;
        if (o + n <= SIZE) {
            Page g = change(a); byte[] d = g.d; switch (n) { case 1 -> d[o] = (byte) v; case 2 -> S.set(d, o, (short) v); case 4 -> I.set(d, o, (int) v); case 8 -> L.set(d, o, v); default -> { long x = v; for (int i = n - 1; i >= 0; i--) { d[o + i] = (byte) x; x >>= 8; } } }
            mark(g, o, n, node, 0);
        } else { change(a + n - 1); for (int i = 0; i < n; i++) { int s = 8 * (n - 1 - i); Page g = change(a + i); int q = (int) (a + i) & SIZE - 1; g.d[q] = (byte) (v >>> s); mark(g, q, 1, node, n - 1 - i); } }
    }
    private void mark(Page g, int o, int n, int node, int low) {
        byte[] f = g.flag; for (int i = 0; i < n; i++) f[o + i] |= WRITTEN | KNOWN; if (t == null) return;
        if (g.node == null) { if (node == 0) return; g.node = new int[SIZE]; g.index = new byte[SIZE]; } for (int i = 0; i < n; i++) { g.node[o + i] = node; g.index[o + i] = (byte) (low + n - 1 - i); }
    }
    /** makes sure that n bytes from a can be changed */
    void check(long a, int n) { for (long x = a; x < a + n; x = (x & -SIZE) + SIZE) { Page g = page(x); if (!g.writable) { Fault f = Fault.check(4, x); f.write = true; throw f; } } }
    void put(long a, byte[] b, int from, int n, int node) { if (journal != null) journal.add(new long[] { a, n }); if (since != null) since.add(new long[] { a, n }); for (int i = 0; i < n; ) { Page g = change(a + i); int o = (int) (a + i) & SIZE - 1, k = Math.min(n - i, SIZE - o); System.arraycopy(b, from + i, g.d, o, k); mark(g, o, k, node, n - i - k); i += k; } }
    void put(long a, byte[] b) { put(a, b, 0, b.length, 0); }
    /** what another function writes: from now on a new input */
    void written(long a, byte[] b, int epoch) {
        if (journal != null) journal.add(new long[] { a, b.length });
        for (int i = 0; i < b.length; i++) { Page g = change(a + i); int o = (int) (a + i) & SIZE - 1; g.d[o] = b[i]; g.flag[o] |= KNOWN | CALLEE; }
        if (t == null) return;
        for (int i = 0; i < b.length; ) { int n = Math.min(b.length - i, 8 - (int) (a + i & 7)); int k = t.cell(Nodes.MEMORY, epoch, a + i, Input.value(Arrays.copyOfRange(b, i, i + n)), n); for (int j = 0; j < n; j++) { Page g = page(a + i + j); if (g.node == null) { g.node = new int[SIZE]; g.index = new byte[SIZE]; } int o = (int) (a + i + j) & SIZE - 1; g.node[o] = k; g.index[o] = (byte) (n - 1 - j); } i += n; }
    }

    /** the node of n bytes from a (at most 8), 0 when they do not depend on the input */
    int node(long a, int n) {
        if (t == null) return 0; Page g = page(a); int o = (int) a & SIZE - 1;
        if (o + n <= SIZE) {
            byte[] f = g.flag; if ((f[o] & KNOWN) != 0) {
                if (g.node == null) { boolean all = true; for (int i = 1; i < n; i++) if ((f[o + i] & KNOWN) == 0) { all = false; break; } if (all) return 0; }
                else { int k = g.node[o], x = g.index[o]; boolean same = true; for (int i = 1; i < n; i++) if ((f[o + i] & KNOWN) == 0 || g.node[o + i] != k || k != 0 && g.index[o + i] != x - i) { same = false; break; } if (same) return k == 0 ? 0 : x - n + 1 < 0 ? 0 : t.part(k, x - n + 1, n); }
            } else { boolean none = true; for (int i = 1; i < n; i++) if ((f[o + i] & KNOWN) != 0) { none = false; break; } if (none) return fresh(a, n); }
        }
        long v = load(a, n); int r = 0;
        for (int i = 0; i < n; ) {
            Page h = page(a + i); int q = (int) (a + i) & SIZE - 1; int e = i + 1; int k, low;
            if ((h.flag[q] & KNOWN) == 0) { while (e < n && (page(a + e).flag[(int) (a + e) & SIZE - 1] & KNOWN) == 0) e++; k = fresh(a + i, e - i); low = 0; }
            else {
                k = h.node == null ? 0 : h.node[q]; int x = k == 0 ? 0 : h.index[q];
                while (e < n) { Page j = page(a + e); int s = (int) (a + e) & SIZE - 1; if ((j.flag[s] & KNOWN) == 0 || (j.node == null ? 0 : j.node[s]) != k || k != 0 && j.index[s] != x - (e - i)) break; e++; }
                low = x - (e - i) + 1; if (k != 0 && low >= 0) k = t.part(k, low, e - i); else k = 0;
            }
            if (k != 0) r = t.join(r, v, k, t.v[k], n - e, e - i, n); i = e;
        }
        return r;
    }
    private int fresh(long a, int n) {
        int k = w.input(a, n) ? t.cell(Nodes.MEMORY, 0, a, load(a, n), n) : 0;
        for (int i = 0; i < n; i++) { Page g = page(a + i); int o = (int) (a + i) & SIZE - 1; g.flag[o] |= KNOWN; if (k != 0 && g.node == null) { g.node = new int[SIZE]; g.index = new byte[SIZE]; } if (g.node != null) { g.node[o] = k; g.index[o] = (byte) (n - 1 - i); } }
        return k;
    }
    /** copies the origin of n bytes; whoever copies the bytes themselves does that afterwards */
    void nodes(long to, long from, int n) {
        if (t == null) return; int[] k = new int[n]; byte[] x = new byte[n]; boolean any = false;
        for (int i = 0; i < n; ) { Page g = page(from + i); int o = (int) (from + i) & SIZE - 1; if ((g.flag[o] & KNOWN) == 0) { int s = Math.min(n - i, 8 - (int) (from + i & 7)), e = 1; while (e < s && (page(from + i + e).flag[(int) (from + i + e) & SIZE - 1] & KNOWN) == 0) e++; fresh(from + i, e); } if (g.node != null) { k[i] = g.node[o]; x[i] = g.index[o]; any |= k[i] != 0; } i++; }
        for (int i = 0; i < n; i++) { Page g = change(to + i); int o = (int) (to + i) & SIZE - 1; g.flag[o] |= KNOWN | WRITTEN; if (g.node == null) { if (!any) continue; g.node = new int[SIZE]; g.index = new byte[SIZE]; } g.node[o] = k[i]; g.index[o] = x[i]; }
    }
    void raw(long a, int v) { if (journal != null) journal.add(new long[] { a, 1 }); Page g = change(a); int o = (int) a & SIZE - 1; g.d[o] = (byte) v; g.flag[o] |= WRITTEN | KNOWN; }
    void mark(long a, int n, int node) { for (int i = 0; i < n; i++) { Page g = page(a + i); mark(g, (int) (a + i) & SIZE - 1, 1, node, n - 1 - i); } }
    int nodeAt(long a) { Page g = page(a); return g.node == null ? 0 : g.node[(int) a & SIZE - 1]; }
    int indexAt(long a) { Page g = page(a); return g.node == null ? 0 : g.index[(int) a & SIZE - 1]; }
    int flag(long a) { return page(a).flag[(int) a & SIZE - 1]; }
    boolean constant(long a) { Page g = page(a); return g.kind == World.IMAGE && (g.flag[(int) a & SIZE - 1] & (WRITTEN | CALLEE)) == 0 && !w.input(a, 1); }

    /** a number for all changes outside of the stack: equal numbers mean equal storage. In a program with 31-bit addresses the first bit of a word is left out: the machine code clears it or not as it likes where an address is kept */
    long digest() {
        long s = 0; for (Page g : pages.values()) { if (!g.dirty || g.kind == World.STACK || g.kind == World.HEAP) continue; if (g.stale) { long x = 0; for (int i = 0; i < SIZE; i++) { int k = w.wide || (i & 3) != 0 ? 255 : 127; if (((g.d[i] ^ g.init[i]) & k) != 0) x += Input.mix(g.base + i, g.d[i] & k); } g.digest = x; g.stale = false; } s += g.digest; } return s;
    }
    /** the lowest address outside of the stack where the two differ, -1 if there is none */
    long differs(Mem o) { return differs(o, java.util.Set.of()); }
    long differs(Mem o, java.util.Set<Long> but) { this.but = o.but = but; long r = -1; r = one(o, r); return o.one(this, r); }
    private java.util.Set<Long> but = java.util.Set.of();
    private long one(Mem o, long r) {
        for (Page g : pages.values()) { if (!g.dirty || g.kind == World.STACK || g.kind == World.HEAP) continue; Page h = o.pages.get(g.base); byte[] e = h == null ? g.init : h.d; if (Arrays.equals(g.d, e)) continue; for (int i = 0; i < SIZE; i++) if (((g.d[i] ^ e[i]) & (w.wide || (i & 3) != 0 ? 255 : 127)) != 0 && !but.contains(g.base + i & -4L)) { if (r == -1 || g.base + i < r) r = g.base + i; break; } } return r;
    }
}
