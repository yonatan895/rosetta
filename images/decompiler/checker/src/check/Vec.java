package check;

/** Vector instructions with whole numbers and bytes, as compilers use them to move, compare and search storage. */
final class Vec {
    final Cpu c; Vec(Cpu c) { this.c = c; }
    private byte[] get(int x) { byte[] b = new byte[16]; World.put(b, 0, 8, c.vh[x]); World.put(b, 8, 8, c.vl[x]); return b; }
    private void set(int x, byte[] b) { c.vh[x] = World.word(b, 0, 8); c.vl[x] = World.word(b, 8, 8); if (x < 16) { c.fn[x] = 0; c.fp.fw[x] = 8; } }
    private void set(int x, long h, long l) { c.vh[x] = h; c.vl[x] = l; if (x < 16) { c.fn[x] = 0; c.fp.fw[x] = 8; } }
    private static long el(byte[] b, int i, int n) { return World.word(b, i * n, n); }
    private static long sl(byte[] b, int i, int n) { long v = World.word(b, i * n, n); int s = 64 - 8 * n; return v << s >> s; }
    private static void put(byte[] b, int i, int n, long v) { World.put(b, i * n, n, v); }

    void e7(long raw) {
        int op = (int) raw & 255, x = (int) (raw >>> 8) & 15, a = Cpu.f(raw, 36) | (x & 8) << 1, b = Cpu.f(raw, 32) | (x & 4) << 2, g = Cpu.f(raw, 28) | (x & 2) << 3, h = Cpu.f(raw, 12) | (x & 1) << 4, m = Cpu.f(raw, 12), m5 = Cpu.f(raw, 20); Mem s = c.m;
        if (op < 0x30) { load(op, raw, a, b, m); return; } if (op < 0x44) { several(op, raw, a, b, m); return; } int n = 1 << (m & 7); byte[] r = new byte[16];
        switch (op) {
            case 0x44 -> { int i = (int) (raw >>> 16) & 0xffff; for (int j = 0; j < 16; j++) r[j] = (byte) ((i & 0x8000 >> j) != 0 ? -1 : 0); }
            case 0x45 -> { long i = (short) (raw >>> 16); for (int j = 0; j < 16 / n; j++) put(r, j, n, i); }
            case 0x46 -> { int f = (int) (raw >>> 24) & 8 * n - 1, t = (int) (raw >>> 16) & 8 * n - 1; long v = 0; for (int j = 0; j < 8 * n; j++) { boolean on = f <= t ? j >= f && j <= t : j >= f || j <= t; if (on) v |= 1L << 8 * n - 1 - j; } for (int j = 0; j < 16 / n; j++) put(r, j, n, v); }
            case 0x4D -> { int i = (int) (raw >>> 16) & 0xffff; byte[] p = get(b); if (i >= 16 / n) throw Fault.check(6, c.pc); for (int j = 0; j < 16 / n; j++) put(r, j, n, el(p, i, n)); }
            default -> { if (op < 0x80) logic(op, raw, a, b, g, h, n, r); else if (op < 0xF0) { if (!pack(op, raw, a, b, g, h, n, m5, r)) return; } else arith(op, a, b, g, n, m5, r); }
        }
        set(a, r);
    }
    private void load(int op, long raw, int a, int b, int m) {
        long at = op == 0x21 || op == 0x22 ? 0 : c.addr(Cpu.f(raw, 28), Cpu.f(raw, 32), raw >>> 16 & 0xfff); Mem s = c.m;
        switch (op) {
            case 0x00, 0x01, 0x02, 0x03 -> { int n = op == 0 ? 1 : op == 1 ? 2 : op == 2 ? 8 : 4; byte[] r = get(a); if (m >= 16 / n) throw Fault.check(6, c.pc); put(r, m, n, s.load(at, n)); set(a, r); }
            case 0x04 -> { int n = 1 << (m & 3); set(a, s.load(at, n), 0); } case 0x05 -> { int n = 1 << m; long v = s.load(at, n); byte[] r = new byte[16]; for (int i = 0; i < 16 / n; i++) put(r, i, n, v); set(a, r); }
            case 0x06 -> { long h = s.load(at, 8), l = s.load(at + 8, 8); int k = c.nd(at, 8); set(a, h, l); if (a < 16) { c.fn[a] = k; c.fp.fw[a] = 8; } }
            case 0x07 -> { int z = 64 << m, n = (int) Math.min(16, z - (at & z - 1)); byte[] r = new byte[16]; System.arraycopy(s.bytes(at, n), 0, r, 0, n); set(a, r); }
            case 0x08, 0x09, 0x0A, 0x0B -> { int n = op == 8 ? 1 : op == 9 ? 2 : op == 10 ? 8 : 4; if (m >= 16 / n) throw Fault.check(6, c.pc); s.store(at, n, el(get(a), m, n), 0); }
            case 0x0E -> { s.check(at, 16); s.store(at, 8, c.vh[a], a < 16 ? c.fp.nl(a) : 0); s.store(at + 8, 8, c.vl[a], 0); }
            case 0x21 -> { int d = Cpu.f(raw, 36), i = (int) c.addr(Cpu.f(raw, 28), 0, raw >>> 16 & 0xfff), n = 1 << m; byte[] v = get(b); c.sg(d, el(v, i & 16 / n - 1, n), 0); }
            case 0x22 -> { int e = Cpu.f(raw, 32), i = (int) c.addr(Cpu.f(raw, 28), 0, raw >>> 16 & 0xfff), n = 1 << m; byte[] v = get(a); put(v, i & 16 / n - 1, n, c.r[e]); set(a, v); }
            case 0x27 -> { int z = 64 << m, n = (int) Math.min(16, z - (at & z - 1)); c.sw(Cpu.f(raw, 36), n, 0); c.cc = n == 16 ? 0 : 3; c.ck = 0; }
            default -> throw unknown(op);
        }
    }
    private static Fault unknown(int op) { return Fault.unknown("instruction E7.." + Integer.toHexString(op)); }
    private void several(int op, long raw, int a, int b, int m) {
        long at = c.addr(Cpu.f(raw, 28), 0, raw >>> 16 & 0xfff); Mem s = c.m; int n = 1 << (m & 3);
        switch (op) {
            case 0x30, 0x33, 0x38, 0x3A -> { byte[] p = get(b), r = new byte[16]; int k = (int) at & 8 * n - 1; for (int i = 0; i < 16 / n; i++) { long v = el(p, i, n); put(r, i, n, op == 0x30 ? v << k : op == 0x38 ? v >>> k : op == 0x3A ? sl(p, i, n) >> k : k == 0 ? v : v << k | v >>> 8 * n - k); } set(a, r); }
            case 0x36 -> { for (int x = a, i = 0; ; x = x + 1 & 31, i += 16) { set(x, s.load(at + i, 8), s.load(at + i + 8, 8)); if (x == b) break; } }
            case 0x3E -> { for (int x = a, i = 0; ; x = x + 1 & 31, i += 16) { s.store(at + i, 8, c.vh[x], 0); s.store(at + i + 8, 8, c.vl[x], 0); if (x == b) break; } }
            case 0x37 -> { long k = c.r[Cpu.f(raw, 32)] & 0xffffffffL; int z = (int) Math.min(16, k + 1); byte[] r = new byte[16]; System.arraycopy(s.bytes(at, z), 0, r, 0, z); set(a, r); }
            case 0x3F -> { long k = c.r[Cpu.f(raw, 32)] & 0xffffffffL; int z = (int) Math.min(16, k + 1); s.check(at, z); byte[] v = get(a); for (int i = 0; i < z; i++) s.store(at + i, 1, v[i], 0); }
            case 0x40, 0x41, 0x42, 0x43 -> { int z = op == 0x40 ? 1 : op == 0x41 ? 2 : op == 0x42 ? 8 : 4; byte[] r = get(a); if (m >= 16 / z) throw Fault.check(6, c.pc); put(r, m, z, (short) (raw >>> 16)); set(a, r); }
            default -> throw unknown(op);
        }
    }
    private void logic(int op, long raw, int a, int b, int g, int h, int n, byte[] r) {
        byte[] p = get(b), q = get(g); int c16 = 16 / n;
        switch (op) {
            case 0x50 -> { for (int i = 0; i < c16; i++) put(r, i, n, Long.bitCount(el(p, i, n))); } case 0x52 -> { for (int i = 0; i < c16; i++) { long v = el(p, i, n); put(r, i, n, v == 0 ? 8 * n : Long.numberOfTrailingZeros(v)); } } case 0x53 -> { for (int i = 0; i < c16; i++) put(r, i, n, Long.numberOfLeadingZeros(el(p, i, n)) - 64 + 8 * n); }
            case 0x56 -> System.arraycopy(p, 0, r, 0, 16); case 0x5C -> { boolean z = false; for (int i = 0; i < c16; i++) { long v = el(p, i, n); if (v == 0) z = true; put(r, i, n, z ? 0 : v); } if ((raw >>> 20 & 1) != 0) { c.cc = z ? 0 : 3; c.ck = 0; } } case 0x5F -> { put(r, 0, 8, sl(p, 8 / n - 1, n)); put(r, 1, 8, sl(p, c16 - 1, n)); }
            case 0x60, 0x61 -> { int o = op == 0x60 ? c16 / 2 : 0; for (int i = 0; i < c16 / 2; i++) { put(r, 2 * i, n, el(p, o + i, n)); put(r, 2 * i + 1, n, el(q, o + i, n)); } }
            case 0x62 -> { put(r, 0, 8, c.r[Cpu.f(raw, 32)]); put(r, 1, 8, c.r[Cpu.f(raw, 28)]); }
            case 0x64 -> { for (int i = 0; i < 4; i++) { long v = el(q, (i + 1) * 4 / n - 1, n); for (int j = i * 4 / n; j < (i + 1) * 4 / n; j++) v += el(p, j, n); put(r, i, 4, v); } } case 0x65 -> { for (int i = 0; i < 2; i++) { long v = el(q, (i + 1) * 8 / n - 1, n); for (int j = i * 8 / n; j < (i + 1) * 8 / n; j++) v += el(p, j, n); put(r, i, 8, v); } }
            case 0x68, 0x69, 0x6A, 0x6B, 0x6C, 0x6D, 0x6E, 0x6F -> { for (int i = 0; i < 16; i++) { int x = p[i], y = q[i]; r[i] = (byte) (op == 0x68 ? x & y : op == 0x69 ? x & ~y : op == 0x6A ? x | y : op == 0x6B ? ~(x | y) : op == 0x6C ? ~(x ^ y) : op == 0x6D ? x ^ y : op == 0x6E ? ~(x & y) : x | ~y); } }
            case 0x70, 0x73, 0x78, 0x7A -> { for (int i = 0; i < c16; i++) { int k = (int) el(q, i, n) & 8 * n - 1; long v = el(p, i, n); put(r, i, n, op == 0x70 ? v << k : op == 0x78 ? v >>> k : op == 0x7A ? sl(p, i, n) >> k : k == 0 ? v : v << k | v >>> 8 * n - k); } }
            case 0x74, 0x7C, 0x7E, 0x75, 0x7D, 0x7F -> { boolean by = op == 0x75 || op == 0x7D || op == 0x7F; int k = by ? 8 * (q[7] >> 3 & 15) : q[15] & 7; java.math.BigInteger v = op == 0x7E || op == 0x7F ? new java.math.BigInteger(p) : new java.math.BigInteger(1, p); v = op == 0x74 || op == 0x75 ? v.shiftLeft(k) : v.shiftRight(k); World.put(r, 8, 8, v.longValue()); World.put(r, 0, 8, v.shiftRight(64).longValue()); }
            case 0x77 -> { int k = (int) (raw >>> 16) & 15; for (int i = 0; i < 16; i++) r[i] = i + k < 16 ? p[i + k] : q[i + k - 16]; }
            default -> throw unknown(op);
        }
    }
    private boolean pack(int op, long raw, int a, int b, int g, int h, int n, int m5, byte[] r) {
        byte[] p = get(b), q = get(g); int c16 = 16 / n; boolean cs = (m5 & 1) != 0;
        switch (op) {
            case 0x80, 0x81, 0x82 -> {                                  // find element equal, not equal, any
                boolean zs = (m5 & 2) != 0; int at = 16, zero = 16; boolean low = false;
                if (op == 0x82) { boolean in = (m5 & 8) != 0, rt = (m5 & 4) != 0; for (int i = 0; i < c16; i++) { long v = el(p, i, n); boolean f = false; for (int j = 0; j < c16; j++) if (v == el(q, j, n)) f = true; f ^= in; if (rt) put(r, i, n, f ? -1 : 0); if (f && at == 16) at = i * n; if (v == 0 && zero == 16) zero = i * n; } if (!rt) put(r, 0, 8, zs ? Math.min(at, zero) : at); c.ck = 0; if (cs) c.cc = zs && zero < 16 && zero <= at ? at == zero && at < 16 ? 1 : 0 : at < 16 ? zs && zero < 16 ? 2 : 1 : 3; return true; }
                for (int i = 0; i < c16; i++) { long v = el(p, i, n), w = el(q, i, n); if (at == 16 && (op == 0x80 ? v == w : v != w)) { at = i * n; low = Long.compareUnsigned(v, w) < 0; } if (zs && v == 0 && zero == 16) zero = i * n; }
                put(r, 0, 8, Math.min(at, zero)); if (cs) { c.ck = 0; if (op == 0x80) c.cc = zero < 16 && zero <= at ? 0 : at < 16 ? zero < 16 ? 2 : 1 : 3; else c.cc = at < 16 && at < zero ? low ? 1 : 2 : at < 16 && at == zero ? low ? 1 : 2 : zero < 16 ? 0 : 3; }
            }
            case 0x84 -> { put(r, 0, 8, el(p, (raw >>> 12 & 4) != 0 ? 1 : 0, 8)); put(r, 1, 8, el(q, (raw >>> 12 & 1) != 0 ? 1 : 0, 8)); }
            case 0x8C -> { byte[] t = get(h); for (int i = 0; i < 16; i++) { int k = t[i] & 31; r[i] = k < 16 ? p[k] : q[k - 16]; } } case 0x8D -> { byte[] t = get(h); for (int i = 0; i < 16; i++) r[i] = (byte) (p[i] & t[i] | q[i] & ~t[i]); }
            case 0x94, 0x95, 0x97 -> { int k = n / 2; boolean all = true, any = false; long max = op == 0x95 ? Nodes.mask(k) : Nodes.mask(k) >>> 1; for (int i = 0; i < 2 * c16; i++) { byte[] s = i < c16 ? p : q; long v = op == 0x97 ? sl(s, i % c16, n) : el(s, i % c16, n); if (op == 0x95 && Long.compareUnsigned(v, max) > 0) { v = max; any = true; } else if (op == 0x97 && (v > max || v < -max - 1)) { v = v > 0 ? max : -max - 1; any = true; } else all = false; put(r, i, k, v); } if (op != 0x94 && (m5 & 1) != 0) { c.cc = !any ? 0 : all ? 3 : 1; c.ck = 0; } }
            case 0xA2 -> { for (int i = 0; i < c16; i++) put(r, i, n, el(p, i, n) * el(q, i, n)); } case 0xAA -> { n = 1 << (raw >>> 24 & 3); byte[] t = get(h); for (int i = 0; i < 16 / n; i++) put(r, i, n, el(p, i, n) * el(q, i, n) + el(t, i, n)); }
            case 0xA4, 0xA5, 0xA6, 0xA7 -> { int o = op & 1; for (int i = 0; i < c16 / 2; i++) { long x = op < 0xA6 ? el(p, 2 * i + o, n) : sl(p, 2 * i + o, n), y = op < 0xA6 ? el(q, 2 * i + o, n) : sl(q, 2 * i + o, n); put(r, i, 2 * n, x * y); } }
            case 0xD4, 0xD5, 0xD6, 0xD7 -> { int o = (op & 1) == 0 ? c16 / 2 : 0; for (int i = 0; i < c16 / 2; i++) put(r, i, 2 * n, op < 0xD6 ? el(p, o + i, n) : sl(p, o + i, n)); }
            case 0xD8 -> { byte[] x = get(a); boolean z = true, o = true; for (int i = 0; i < 16; i++) { if ((x[i] & p[i]) != 0) z = false; if ((~x[i] & p[i]) != 0) o = false; } c.cc = z ? 0 : o ? 3 : 1; c.ck = 0; return false; }
            case 0xD9, 0xDB -> { byte[] x = get(a); int k = 8 / n - 1; long v = op == 0xD9 ? el(x, k, n) : sl(x, k, n), w = op == 0xD9 ? el(p, k, n) : sl(p, k, n); c.cc = v == w ? 0 : (op == 0xD9 ? Long.compareUnsigned(v, w) < 0 : v < w) ? 1 : 2; c.ck = 0; return false; }
            case 0xDE -> { for (int i = 0; i < c16; i++) put(r, i, n, -el(p, i, n)); } case 0xDF -> { for (int i = 0; i < c16; i++) put(r, i, n, Math.abs(sl(p, i, n))); }
            default -> throw unknown(op);
        }
        return true;
    }
    private void arith(int op, int a, int b, int g, int n, int m5, byte[] r) {
        byte[] p = get(b), q = get(g); int c16 = 16 / n; boolean all = true, any = false; if (n > 8) { if (op == 0xF3 || op == 0xF7) { java.math.BigInteger x = new java.math.BigInteger(p), y = new java.math.BigInteger(q), z = op == 0xF3 ? x.add(y) : x.subtract(y); World.put(r, 8, 8, z.longValue()); World.put(r, 0, 8, z.shiftRight(64).longValue()); return; } throw unknown(op); }
        for (int i = 0; i < c16; i++) {
            long x = el(p, i, n), y = el(q, i, n), sx = sl(p, i, n), sy = sl(q, i, n), v;
            switch (op) {
                case 0xF0 -> v = (x >>> 1) + (y >>> 1) + ((x | y) & 1); case 0xF1 -> v = n == 8 ? Long.compareUnsigned(x + y, x) < 0 ? 1 : 0 : x + y >>> 8 * n; case 0xF2 -> v = (sx >> 1) + (sy >> 1) + ((sx | sy) & 1); case 0xF3 -> v = x + y; case 0xF5 -> v = Long.compareUnsigned(x, y) >= 0 ? 1 : 0; case 0xF7 -> v = x - y;
                case 0xF8 -> v = x == y ? -1 : 0; case 0xF9 -> v = Long.compareUnsigned(x, y) > 0 ? -1 : 0; case 0xFB -> v = sx > sy ? -1 : 0; case 0xFC -> v = Long.compareUnsigned(x, y) < 0 ? x : y; case 0xFD -> v = Long.compareUnsigned(x, y) > 0 ? x : y; case 0xFE -> v = Math.min(sx, sy); case 0xFF -> v = Math.max(sx, sy);
                default -> throw unknown(op);
            }
            put(r, i, n, v); if (v == 0) all = false; else any = true;
        }
        if ((op == 0xF8 || op == 0xF9 || op == 0xFB) && (m5 & 1) != 0) { c.cc = all ? 0 : any ? 1 : 3; c.ck = 0; }
    }
}
