package check;

import java.math.BigInteger;

/** Decimal instructions: packed and zoned numbers, editing. */
final class Dec {
    /** a packed or zoned number of n bytes; null when it does not fit */
    static byte[] make(long v, int n, boolean zoned) {
        String s = v == Long.MIN_VALUE ? "9223372036854775808" : Long.toString(Math.abs(v)); byte[] b = new byte[n];
        if (zoned) { if (s.length() > n) return null; for (int i = 0; i < n; i++) { int j = s.length() - n + i; b[i] = (byte) (0xF0 | (j < 0 ? 0 : s.charAt(j) - '0')); } b[n - 1] = (byte) (b[n - 1] & 15 | (v < 0 ? 0xD0 : 0xC0)); return b; }
        if (s.length() > 2 * n - 1) return null; return put(new BigInteger(Long.toString(v)), v < 0, n);
    }
    static byte[] put(BigInteger v, boolean minus, int n) {
        byte[] b = new byte[n]; String s = v.abs().toString(); int k = s.length() - 1; b[n - 1] = (byte) ((k >= 0 ? s.charAt(k--) - '0' : 0) << 4 | (minus ? 13 : 12));
        for (int i = n - 2; i >= 0; i--) { int lo = k >= 0 ? s.charAt(k--) - '0' : 0, hi = k >= 0 ? s.charAt(k--) - '0' : 0; b[i] = (byte) (hi << 4 | lo); } return b;
    }
    /** the number in a packed field; throws a data exception; minus[0] tells the sign, also of a zero */
    static BigInteger get(byte[] b, boolean[] minus) {
        int n = b.length, g = b[n - 1] & 15; if (g < 10) throw Fault.check(7, 0); boolean m = g == 11 || g == 13; if (minus != null) minus[0] = m; long v = 0; BigInteger big = null; int c = 0;
        for (int i = 0; i < 2 * n - 1; i++) { int d = (i & 1) == 0 ? b[i >> 1] >> 4 & 15 : b[i >> 1] & 15; if (d > 9) throw Fault.check(7, 0); if (c == 18) { big = big == null ? BigInteger.valueOf(v) : big.multiply(BigInteger.TEN.pow(18)).add(BigInteger.valueOf(v)); v = 0; c = 0; } v = v * 10 + d; c++; }
        BigInteger r = big == null ? BigInteger.valueOf(v) : big.multiply(BigInteger.TEN.pow(c)).add(BigInteger.valueOf(v)); return m ? r.negate() : r;
    }
    static boolean valid(byte[] b) { int n = b.length; if ((b[n - 1] & 15) < 10) return false; for (int i = 0; i < 2 * n - 1; i++) if (((i & 1) == 0 ? b[i >> 1] >> 4 & 15 : b[i >> 1] & 15) > 9) return false; return true; }

    final Cpu c; Mem m; Dec(Cpu c) { this.c = c; }
    private static final BigInteger[] TENS = new BigInteger[40]; static { for (int i = 0; i < 40; i++) TENS[i] = BigInteger.TEN.pow(i); }
    private static int sign(byte[] b) { int g = b[b.length - 1] & 15; return g == 11 || g == 13 ? 1 : 0; }

    /** the node of the number in a packed or zoned field */
    int node(long a, int n, long value, boolean zoned) {
        Nodes t = c.t; if (t == null) return 0; m.node(a, Math.min(n, 8)); if (n > 8) m.node(a + 8, n - 8); int k = m.nodeAt(a), last = m.nodeAt(a + n - 1); if (k == 0 && last == 0) return 0;
        if (k == last && t.op[k] == Nodes.PACKED && !zoned && m.indexAt(a + n - 1) == 0 && m.indexAt(a) == n - 1) return t.v[t.l[k]] == value ? t.l[k] : t.other(t.l[k], 0, value, 8);
        long at = 0; int epoch = -1; boolean ok = true;
        for (int i = 0; i < n && ok; i++) { int x = m.nodeAt(a + i); if (x == 0 || t.op[x] != Nodes.CELL || t.l[x] != Nodes.MEMORY) { ok = false; break; } long q = t.c[x] + t.w[x] - 1 - m.indexAt(a + i); if (i == 0) { at = q; epoch = t.r[x]; } else if (q != at + i || t.r[x] != epoch) ok = false; }
        if (ok) return t.decimal(epoch, at, n, zoned, value); return t.other(k, last, value, 8);
    }
    private int result(BigInteger v) { return v.signum() == 0 ? 0 : v.signum() < 0 ? 1 : 2; }
    /** stores a sum or a moved number: cc 3 when digits are lost */
    private void store(long a, int n, BigInteger v, boolean minus, int node) {
        BigInteger r = v.abs().compareTo(TENS[2 * n - 1]) >= 0 ? v.remainder(TENS[2 * n - 1]) : v; boolean lost = r != v, neg = lost ? minus : v.signum() < 0; m.put(a, put(r, neg, n)); int k = lost ? 0 : node;
        if (c.t != null) m.mark(a, n, k == 0 ? 0 : c.t.make(Nodes.PACKED, k, 0, 0, 0, n));
        c.compare(v.longValue(), k, 0, 0, 8, true); c.cc = lost ? 3 : result(v); if (lost) c.ck = 0;
    }
    /** AP SP ZAP CP MP DP */
    void arithmetic(int op, long a, int n, long b, int k) {
        if (op == 0xFC || op == 0xFD) { if (k > 8 || k >= n) throw Fault.check(6, 0); }
        byte[] y = m.bytes(b, k); boolean[] sx = { false }, sy = { false };
        if (op == 0xF8) { BigInteger v = get(y, sy); m.check(a, n); store(a, n, v, sy[0], node(b, k, v.longValue(), false)); return; }
        byte[] x = m.bytes(a, n); BigInteger p = get(x, sx), q = get(y, sy); int np = node(a, n, p.longValue(), false), nq = node(b, k, q.longValue(), false); Nodes t = c.t;
        switch (op) {
            case 0xFA -> { BigInteger s = p.add(q); store(a, n, s, s.signum() == 0 ? sx[0] : s.signum() < 0, t == null ? 0 : t.bin(Nodes.ADD, np, p.longValue(), nq, q.longValue(), s.longValue(), 8)); }
            case 0xFB -> { BigInteger s = p.subtract(q); store(a, n, s, s.signum() == 0 ? sx[0] : s.signum() < 0, t == null ? 0 : t.bin(Nodes.SUB, np, p.longValue(), nq, q.longValue(), s.longValue(), 8)); }
            case 0xF9 -> { long u = p.longValue(), v = q.longValue(); if (p.bitLength() > 62 || q.bitLength() > 62) { int s = p.compareTo(q); c.cc = s == 0 ? 0 : s < 0 ? 1 : 2; c.ck = 0; } else c.compare(u, np, v, nq, 8, true); }
            case 0xFC -> { for (int i = 0; i < k; i++) if (x[i] != 0) throw Fault.check(7, 0); BigInteger s = p.multiply(q); m.put(a, put(s, sx[0] != sy[0], n)); if (t != null) { int z = t.bin(Nodes.MUL, np, p.longValue(), nq, q.longValue(), s.longValue(), 8); m.mark(a, n, z == 0 ? 0 : t.make(Nodes.PACKED, z, 0, 0, 0, n)); } }
            case 0xFD -> {
                if (q.signum() == 0) throw Fault.check(11, 0); BigInteger[] d = p.divideAndRemainder(q); if (d[0].abs().compareTo(TENS[2 * (n - k) - 1]) >= 0) throw Fault.check(11, 0);
                m.check(a, n); m.put(a, put(d[0], sx[0] != sy[0], n - k)); m.put(a + n - k, put(d[1], sx[0], k));
                if (t != null) { int z = nq == 0 ? t.un(Nodes.DIV, np, q.longValue(), d[0].longValue(), 8) : t.other(np, nq, d[0].longValue(), 8), z2 = nq == 0 ? t.un(Nodes.REM, np, q.longValue(), d[1].longValue(), 8) : t.other(np, nq, d[1].longValue(), 8); m.mark(a, n - k, z == 0 ? 0 : t.make(Nodes.PACKED, z, 0, 0, 0, n - k)); m.mark(a + n - k, k, z2 == 0 ? 0 : t.make(Nodes.PACKED, z2, 0, 0, 0, k)); }
            }
            default -> throw Fault.unknown("decimal");
        }
    }
    void shift(long a, int n, long by, int round) {
        int s = (int) (by << 26) >> 26; if (round > 9) throw Fault.check(7, 0); boolean[] sx = { false }; BigInteger p = get(m.bytes(a, n), sx); int np = node(a, n, p.longValue(), false); m.check(a, n);
        if (s >= 0) { BigInteger v = p.multiply(BigInteger.TEN.pow(s)); store(a, n, v, sx[0], c.t == null ? 0 : c.t.bin(Nodes.MUL, np, 0, 0, s < 19 ? TENS[s].longValue() : 0, v.longValue(), 8)); }
        else { BigInteger q = p.abs().divide(BigInteger.TEN.pow(-s - 1)).add(BigInteger.valueOf(round)).divide(BigInteger.TEN); if (sx[0]) q = q.negate(); store(a, n, q, sx[0], c.t == null ? 0 : c.t.un(Nodes.DIV, np, -s < 19 ? TENS[-s].longValue() : 0, q.longValue(), 8)); }
    }
    void pack(long a, int n, long b, int k) {
        int node = 0; if (c.t != null) { byte[] z = m.bytes(b, k); boolean ok = true; long v = 0; for (int i = 0; i < k; i++) { int d = z[i] & 15; if (d > 9) ok = false; v = v * 10 + d; } int g = z[k - 1] >> 4 & 15; if (g < 10 || k > 18) ok = false; if (g == 11 || g == 13) v = -v; if (ok) { int x = node(b, k, v, true); if (x != 0 && 2 * n - 1 >= k) node = c.t.make(Nodes.PACKED, x, 0, 0, 0, n); } }
        int i = n - 1, j = k - 1, x = m.b(b + j); m.check(a, n); m.raw(a + i, x >> 4 | (x & 15) << 4);
        while (i > 0) { i--; j--; int lo = j >= 0 ? m.b(b + j) & 15 : 0; j--; int hi = j >= 0 ? m.b(b + j) & 15 : 0; m.raw(a + i, hi << 4 | lo); }
        if (c.t != null) m.mark(a, n, node);
    }
    void unpack(long a, int n, long b, int k) {
        int node = 0; if (c.t != null) { m.node(b, Math.min(k, 8)); int x = m.nodeAt(b + k - 1); if (x != 0) node = x; }
        int i = n - 1, j = k - 1, x = m.b(b + j); m.check(a, n); m.raw(a + i, x >> 4 | (x & 15) << 4);
        while (i > 0) { j--; x = j >= 0 ? m.b(b + j) : 0; i--; m.raw(a + i, 0xF0 | x & 15); if (i > 0) { i--; m.raw(a + i, 0xF0 | x >> 4); } }
        if (c.t != null) for (i = 0; i < n; i++) m.mark(a + i, 1, c.t.other(node, 0, m.b(a + i), 1));
    }
    void offset(long a, int n, long b, int k) {
        int i = n - 1, j = k - 1, lo = m.b(b + j), hi; m.check(a, n); m.raw(a + i, m.b(a + i) & 15 | (lo & 15) << 4); while (i > 0) { i--; hi = lo >> 4; j--; lo = j >= 0 ? m.b(b + j) : 0; m.raw(a + i, hi | (lo & 15) << 4); }
        if (c.t != null) m.mark(a, n, 0);
    }
    /** ED and EDMK; where the first digit stands, or 0 */
    long edit(long a, int n, long b) {
        int fill = m.b(a), held = 0; boolean sig = false, high = false, nz = false; long where = 0, s = b; byte[] out = new byte[n];
        for (int i = 0; i < n; i++) {
            int p = m.b(a + i), res;
            if (p == 0x20 || p == 0x21) {
                int d; if (!high) { held = m.b(s++); d = held >> 4; if (d > 9) throw Fault.check(7, 0); high = true; } else { d = held & 15; high = false; }
                boolean was = sig; if (d != 0) { if (!sig) where = a + i; sig = true; nz = true; } res = was || d != 0 ? 0xF0 | d : fill; if (p == 0x21) sig = true;
                if (high && (held & 15) > 9) { int g = held & 15; high = false; if (g != 11 && g != 13) sig = false; }
            } else if (p == 0x22) { sig = false; nz = false; res = fill; } else res = i == 0 || sig ? p : fill;
            out[i] = (byte) res;
        }
        m.put(a, out); c.cc = !nz ? 0 : sig ? 1 : 2; c.ck = 0; return where;
    }
}
