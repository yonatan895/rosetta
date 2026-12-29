package check;

import java.math.*;

/** Floating point: the binary kind (IEEE) and the hexadecimal one of System/360, short and long. The arithmetic of the second kind is also what the text is run with where a program uses it. */
final class Fp {
    final Cpu c; final byte[] fw = new byte[32]; Fp(Cpu c) { this.c = c; }
    private float s(int x) { return Float.intBitsToFloat((int) (c.vh[x] >>> 32)); }
    private double d(int x) { return Double.longBitsToDouble(c.vh[x]); }
    int ns(int x) { int k = c.fn[x]; return k == 0 ? 0 : fw[x] == 4 ? k : c.t.part(k, 4, 4); }
    int nl(int x) { int k = c.fn[x]; return k == 0 ? 0 : fw[x] == 8 ? k : c.t.join(0, c.vh[x], k, c.vh[x] >>> 32, 4, 4, 8); }
    void ss(int x, int bits, int k) { c.vh[x] = c.vh[x] & 0xffffffffL | (long) bits << 32; c.fn[x] = k; fw[x] = 4; }
    void sl(int x, long bits, int k) { c.vh[x] = bits; c.fn[x] = k; fw[x] = 8; }
    private int o(int a, int b, long v, int w) { return a == 0 && b == 0 ? 0 : c.t.other(a, b, v, w); }
    private void s(int x, float v, int a, int b) { int z = bits(v); ss(x, z, o(a, b, z & 0xffffffffL, 4)); }
    private void d(int x, double v, int a, int b) { long z = bits(v); sl(x, z, o(a, b, z, 8)); }
    private static int bits(float v) { return Float.isNaN(v) ? 0x7fc00000 : Float.floatToRawIntBits(v); }
    private static long bits(double v) { return Double.isNaN(v) ? 0x7ff8000000000000L : Double.doubleToRawLongBits(v); }
    private void sign(double v) { c.cc = Double.isNaN(v) ? 3 : v == 0 ? 0 : v < 0 ? 1 : 2; c.ck = Cpu.NOTHING; }
    private void compare(double a, int na, double b, int nb, int w) { c.cc = Double.isNaN(a) || Double.isNaN(b) ? 3 : a == b ? 0 : a < b ? 1 : 2; c.ck = Cpu.FLOAT; c.ca = Double.doubleToRawLongBits(a); c.cb = Double.doubleToRawLongBits(b); c.cna = na; c.cnb = nb; c.cw = w; }
    private void test(double a, int na, int w) { compare(a, na, 0.0, 0, w); }
    private static Fault unknown(String s, int op) { return Fault.unknown("instruction " + s + Integer.toHexString(op)); }

    /** rounding to a whole number: m 0 as set (nearest), 1 nearest away from zero, 3 for shorter precision, 4 nearest even, 5 to zero, 6 up, 7 down */
    static double whole(double v, int m) { if (v == 0 || Math.abs(v) >= 0x1p52) return v; return switch (m) { case 1 -> v < 0 ? -Math.floor(-v + 0.5) : Math.floor(v + 0.5); case 5 -> v < 0 ? Math.ceil(v) : Math.floor(v); case 6 -> Math.ceil(v); case 7 -> Math.floor(v); default -> Math.rint(v); }; }
    private int mode(int m) { return m != 0 ? m : switch (c.fpc & 7) { case 1 -> 5; case 2 -> 6; case 3 -> 7; default -> 4; }; }
    /** the result in cc 3 where the number does not fit */
    private long fixed(double v, int m, boolean wide, boolean unsigned) {
        double w = Double.isNaN(v) ? v : whole(v, mode(m)); double lo = unsigned ? 0 : wide ? -0x1p63 : -0x1p31, hi = unsigned ? wide ? 0x1p64 : 0x1p32 : wide ? 0x1p63 : 0x1p31; c.ck = Cpu.NOTHING;
        if (Double.isNaN(v)) { c.cc = 3; return unsigned ? 0 : wide ? Long.MIN_VALUE : Integer.MIN_VALUE; } if (w < lo) { c.cc = 3; return (long) lo; } if (w >= hi) { c.cc = 3; return unsigned ? wide ? -1L : 0xffffffffL : wide ? Long.MAX_VALUE : Integer.MAX_VALUE; }
        c.cc = v == 0 ? 0 : v < 0 ? 1 : 2; return w >= 0x1p63 ? (long) (w - 0x1p63) ^ Long.MIN_VALUE : (long) w;
    }
    static double unsigned(long v) { return v >= 0 ? v : new BigDecimal(Long.toUnsignedString(v)).doubleValue(); }
    static float unsignedf(long v) { return v >= 0 ? v : new BigDecimal(Long.toUnsignedString(v)).floatValue(); }
    private float narrow(double v) { return (float) v; }

    void b9(int op, int a, int b, long raw) {
        int m = Cpu.f(raw, 28); Nodes t = c.t;
        switch (op) {
            case 0x41 -> throw unknown("B9", op);
            default -> throw unknown("B9", op);
        }
    }
    void b3(long raw) { int op = (int) (raw >>> 32) & 255; if (op < 0x20) b3a(op, Cpu.f(raw, 20), Cpu.f(raw, 16), Cpu.f(raw, 28)); else if (op < 0x60) b3b(op, Cpu.f(raw, 20), Cpu.f(raw, 16), Cpu.f(raw, 28)); else b3c(op, Cpu.f(raw, 20), Cpu.f(raw, 16), Cpu.f(raw, 28)); }
    private void b3a(int op, int a, int b, int g) {
        switch (op) {
            case 0x00 -> { float v = Math.abs(s(b)); if (Float.isNaN(s(b))) { ss(a, (int) (c.vh[b] >>> 32) & 0x7fffffff, ns(b)); c.cc = 3; c.ck = 0; } else { s(a, v, ns(b), 0); sign(v); } }
            case 0x01 -> { int z = (int) (c.vh[b] >>> 32) | 0x80000000; ss(a, z, o(ns(b), 0, z & 0xffffffffL, 4)); sign(Float.intBitsToFloat(z)); }
            case 0x02 -> { float v = s(b); ss(a, bits(v), ns(b)); test(v, ns(b), 4); }
            case 0x03 -> { int z = (int) (c.vh[b] >>> 32) ^ 0x80000000; ss(a, z, o(ns(b), 0, z & 0xffffffffL, 4)); sign(Float.intBitsToFloat(z)); }
            case 0x04 -> d(a, s(b), ns(b), 0);
            case 0x08, 0x09 -> compare(s(a), ns(a), s(b), ns(b), 4);
            case 0x0A -> { float v = s(a) + s(b); s(a, v, ns(a), ns(b)); sign(v); } case 0x0B -> { float v = s(a) - s(b); s(a, v, ns(a), ns(b)); sign(v); } case 0x0C -> d(a, (double) s(a) * s(b), ns(a), ns(b)); case 0x0D -> s(a, s(a) / s(b), ns(a), ns(b)); case 0x17 -> s(a, s(a) * s(b), ns(a), ns(b));
            case 0x0E -> s(g, Math.fma(s(a), s(b), s(g)), ns(a), ns(b)); case 0x0F -> s(g, Math.fma(s(a), s(b), -s(g)), ns(a), ns(b));
            case 0x10 -> { long z = c.vh[b] & Long.MAX_VALUE; sl(a, z, o(nl(b), 0, z, 8)); sign(Double.longBitsToDouble(z)); } case 0x11 -> { long z = c.vh[b] | Long.MIN_VALUE; sl(a, z, o(nl(b), 0, z, 8)); sign(Double.longBitsToDouble(z)); } case 0x12 -> { double v = d(b); int k = nl(b); sl(a, bits(v), k); test(v, k, 8); } case 0x13 -> { long z = c.vh[b] ^ Long.MIN_VALUE; int k = nl(b); sl(a, z, k == 0 ? 0 : c.t.bin(Nodes.XOR, k, 0, 0, Long.MIN_VALUE, z, 8)); sign(Double.longBitsToDouble(z)); }
            case 0x14 -> s(a, (float) Math.sqrt(s(b)), ns(b), 0); case 0x15 -> d(a, Math.sqrt(d(b)), nl(b), 0);
            case 0x18, 0x19 -> compare(d(a), nl(a), d(b), nl(b), 8);
            case 0x1A -> { double v = d(a) + d(b); d(a, v, nl(a), nl(b)); sign(v); } case 0x1B -> { double v = d(a) - d(b); d(a, v, nl(a), nl(b)); sign(v); } case 0x1C -> d(a, d(a) * d(b), nl(a), nl(b)); case 0x1D -> d(a, d(a) / d(b), nl(a), nl(b));
            case 0x1E -> d(g, Math.fma(d(a), d(b), d(g)), nl(a), nl(b)); case 0x1F -> d(g, Math.fma(d(a), d(b), -d(g)), nl(a), nl(b));
            default -> throw unknown("B3", op);
        }
    }
    private void b3b(int op, int a, int b, int g) {
        switch (op) {
            case 0x24 -> sl(a, c.vh[b] & 0xffffffff00000000L, ns(b) == 0 ? 0 : c.t.join(0, 0, ns(b), c.vh[b] >>> 32, 4, 4, 8));
            case 0x37 -> { long z = Hex.mul(c.vh[a] & ~0xffffffffL, c.vh[b] & ~0xffffffffL); ss(a, (int) (z >>> 32), o(ns(a), ns(b), z >>> 32, 4)); }
            case 0x3E, 0x3F -> { long z = Hex.muladd(c.vh[a], c.vh[b], op == 0x3E ? c.vh[g] : c.vh[g] ^ Long.MIN_VALUE); sl(g, z, o(nl(a), nl(b), z, 8)); }
            case 0x44 -> { float v = narrow(d(b)); s(a, v, nl(b), 0); }
            case 0x57 -> { double v = whole(s(b), mode(g)); s(a, (float) v, ns(b), 0); } case 0x5F -> { double v = whole(d(b), mode(g)); d(a, v, nl(b), 0); }
            default -> throw unknown("B3", op);
        }
    }
    private void b3c(int op, int a, int b, int g) {
        switch (op) {
            case 0x70 -> { long z = c.vh[b] & Long.MAX_VALUE; sl(a, z, o(nl(b), 0, z, 8)); } case 0x71 -> { long z = c.vh[b] | Long.MIN_VALUE; sl(a, z, o(nl(b), 0, z, 8)); } case 0x72 -> { long z = c.vh[b] & Long.MAX_VALUE | c.vh[g] & Long.MIN_VALUE; sl(a, z, o(nl(b), nl(g), z, 8)); } case 0x73 -> { long z = c.vh[b] ^ Long.MIN_VALUE; int k = nl(b); sl(a, z, k == 0 ? 0 : c.t.bin(Nodes.XOR, k, 0, 0, Long.MIN_VALUE, z, 8)); }
            case 0x74 -> ss(a, 0, 0); case 0x75 -> sl(a, 0, 0);
            case 0x77 -> { long z = Hex.whole(c.vh[b] & ~0xffffffffL, 5); ss(a, (int) (z >>> 32), o(ns(b), 0, z >>> 32, 4)); } case 0x7F -> { long z = Hex.whole(c.vh[b], 5); sl(a, z, o(nl(b), 0, z, 8)); }
            case 0x84 -> c.fpc = c.w(a); case 0x8C -> c.sw(a, c.fpc, 0);
            case 0x90 -> s(a, unsignedf(c.r[b] & 0xffffffffL), c.nw(b), 0); case 0x91 -> d(a, c.r[b] & 0xffffffffL, c.nw(b), 0); case 0x94 -> s(a, c.w(b), c.nw(b), 0); case 0x95 -> d(a, c.w(b), c.nw(b), 0);
            case 0x98, 0x99, 0x9C, 0x9D -> { boolean l = (op & 1) != 0; int k = l ? nl(b) : ns(b); double v = l ? d(b) : s(b); long z = fixed(v, g, false, op >= 0x9C); c.sw(a, (int) z, o(k, 0, z & 0xffffffffL, 4)); }
            case 0xA0 -> s(a, unsignedf(c.r[b]), c.ng(b), 0); case 0xA1 -> d(a, unsigned(c.r[b]), c.ng(b), 0); case 0xA4 -> s(a, c.r[b], c.ng(b), 0); case 0xA5 -> d(a, c.r[b], c.ng(b), 0);
            case 0xA8, 0xA9, 0xAC, 0xAD -> { boolean l = (op & 1) != 0; int k = l ? nl(b) : ns(b); double v = l ? d(b) : s(b); long z = fixed(v, g, true, op >= 0xAC); c.sg(a, z, o(k, 0, z, 8)); }
            case 0xB4 -> { long z = Hex.from(c.w(b)); ss(a, (int) (z >>> 32), o(c.nw(b), 0, z >>> 32, 4)); } case 0xB5 -> { long z = Hex.from(c.w(b)); sl(a, z, o(c.nw(b), 0, z, 8)); } case 0xC4 -> { long z = Hex.from(c.r[b]); ss(a, (int) (z >>> 32), o(c.ng(b), 0, z >>> 32, 4)); } case 0xC5 -> { long z = Hex.from(c.r[b]); sl(a, z, o(c.ng(b), 0, z, 8)); }
            case 0xB8, 0xB9, 0xC8, 0xC9 -> { boolean l = (op & 1) != 0, w = op >= 0xC0; long v = l ? c.vh[b] : c.vh[b] & ~0xffffffffL; int k = l ? nl(b) : ns(b); BigInteger z = Hex.integer(v, g == 0 ? 5 : g); int lim = w ? 63 : 31; boolean fits = z.bitLength() <= lim; long x = fits ? z.longValue() : z.signum() < 0 ? w ? Long.MIN_VALUE : Integer.MIN_VALUE : w ? Long.MAX_VALUE : Integer.MAX_VALUE; if (w) c.sg(a, x, o(k, 0, x, 8)); else c.sw(a, (int) x, o(k, 0, x & 0xffffffffL, 4)); c.cc = !fits ? 3 : (v << 8) == 0 ? 0 : v < 0 ? 1 : 2; c.ck = 0; }
            case 0xC1 -> sl(a, c.r[b], c.ng(b)); case 0xCD -> c.sg(a, c.vh[b], nl(b));
            default -> throw unknown("B3", op);
        }
    }
    private long hs(int x) { return c.vh[x] & ~0xffffffffL; }
    private void hsign(long v) { c.cc = (v << 8) == 0 ? 0 : v < 0 ? 1 : 2; c.ck = Cpu.NOTHING; }
    private void hcompare(long a, int na, long b, int nb, int w) { int x = Hex.compare(a, b, w == 4 ? 32 : 0); c.cc = x == 0 ? 0 : x < 0 ? 1 : 2; c.ck = Cpu.FLOAT; c.ca = Double.doubleToRawLongBits(Hex.value(a)); c.cb = Double.doubleToRawLongBits(Hex.value(b)); c.cna = na; c.cnb = nb; c.cw = -w; }
    void rr(int op, int a, int b) {
        long x = c.vh[a], y = c.vh[b]; int k;
        switch (op) {
            case 0x20 -> { long z = y & Long.MAX_VALUE; sl(a, z, o(nl(b), 0, z, 8)); hsign(z); } case 0x21 -> { long z = y | Long.MIN_VALUE; sl(a, z, o(nl(b), 0, z, 8)); hsign(z); } case 0x22 -> { k = nl(b); sl(a, y, k); hcompare(y, k, 0, 0, 8); hsign2(y); } case 0x23 -> { long z = y ^ Long.MIN_VALUE; k = nl(b); sl(a, z, k == 0 ? 0 : c.t.bin(Nodes.XOR, k, 0, 0, Long.MIN_VALUE, z, 8)); hsign(z); }
            case 0x24 -> { long z = Hex.half(y); sl(a, z, o(nl(b), 0, z, 8)); } case 0x28 -> sl(a, y, nl(b)); case 0x29 -> hcompare(x, nl(a), y, nl(b), 8);
            case 0x2A -> { long z = Hex.add(x, y, true); sl(a, z, o(nl(a), nl(b), z, 8)); hsign(z); } case 0x2B -> { long z = Hex.add(x, y ^ Long.MIN_VALUE, true); sl(a, z, o(nl(a), nl(b), z, 8)); hsign(z); } case 0x2C -> { long z = Hex.mul(x, y); sl(a, z, o(nl(a), nl(b), z, 8)); } case 0x2D -> { long z = Hex.div(x, y); sl(a, z, o(nl(a), nl(b), z, 8)); }
            case 0x2E -> { long z = Hex.add(x, y, false); sl(a, z, o(nl(a), nl(b), z, 8)); hsign(z); } case 0x2F -> { long z = Hex.add(x, y ^ Long.MIN_VALUE, false); sl(a, z, o(nl(a), nl(b), z, 8)); hsign(z); }
            case 0x30 -> { long z = y & Long.MAX_VALUE; ss(a, (int) (z >>> 32), o(ns(b), 0, z >>> 32, 4)); hsign(z & ~0xffffffffL); } case 0x31 -> { long z = y | Long.MIN_VALUE; ss(a, (int) (z >>> 32), o(ns(b), 0, z >>> 32, 4)); hsign(z & ~0xffffffffL); } case 0x32 -> { k = ns(b); ss(a, (int) (y >>> 32), k); hcompare(hs(b), k, 0, 0, 4); hsign2(hs(b)); } case 0x33 -> { long z = y ^ Long.MIN_VALUE; ss(a, (int) (z >>> 32), o(ns(b), 0, z >>> 32, 4)); hsign(z & ~0xffffffffL); }
            case 0x34 -> { long z = Hex.shorter(Hex.half(hs(b))); ss(a, (int) (z >>> 32), o(ns(b), 0, z >>> 32, 4)); } case 0x35 -> { long z = Hex.round(y); ss(a, (int) (z >>> 32), o(nl(b), 0, z >>> 32, 4)); } case 0x38 -> ss(a, (int) (y >>> 32), ns(b)); case 0x39 -> hcompare(hs(a), ns(a), hs(b), ns(b), 4);
            case 0x3A -> { long z = Hex.adds(hs(a), hs(b), true); ss(a, (int) (z >>> 32), o(ns(a), ns(b), z >>> 32, 4)); hsign(z); } case 0x3B -> { long z = Hex.adds(hs(a), hs(b) ^ Long.MIN_VALUE, true); ss(a, (int) (z >>> 32), o(ns(a), ns(b), z >>> 32, 4)); hsign(z); } case 0x3C -> { long z = Hex.mul(hs(a), hs(b)); sl(a, z, o(ns(a), ns(b), z, 8)); } case 0x3D -> { long z = Hex.shorter(Hex.divs(hs(a), hs(b))); ss(a, (int) (z >>> 32), o(ns(a), ns(b), z >>> 32, 4)); }
            case 0x3E -> { long z = Hex.adds(hs(a), hs(b), false); ss(a, (int) (z >>> 32), o(ns(a), ns(b), z >>> 32, 4)); hsign(z); } case 0x3F -> { long z = Hex.adds(hs(a), hs(b) ^ Long.MIN_VALUE, false); ss(a, (int) (z >>> 32), o(ns(a), ns(b), z >>> 32, 4)); hsign(z); }
            default -> throw unknown("", op);
        }
    }
    private void hsign2(long v) { c.cc = (v << 8) == 0 ? 0 : v < 0 ? 1 : 2; }
    void rx(int op, int a, long at) {
        Mem m = c.m; boolean l = op < 0x70; int w = l ? 8 : 4;
        switch (op) { case 0x60 -> { m.store(at, 8, c.vh[a], nl(a)); return; } case 0x70 -> { m.store(at, 4, c.vh[a] >>> 32, ns(a)); return; } case 0x68 -> { sl(a, m.load(at, 8), c.nd(at, 8)); return; } case 0x78 -> { ss(a, (int) m.load(at, 4), c.nd(at, 4)); return; } default -> { } }
        long y = l ? m.load(at, 8) : m.load(at, 4) << 32, x = l ? c.vh[a] : hs(a); int k = c.nd(at, w), n = l ? nl(a) : ns(a); long z;
        switch (op) {
            case 0x69, 0x79 -> { hcompare(x, n, y, k, w); return; }
            case 0x6A -> z = Hex.add(x, y, true); case 0x6B -> z = Hex.add(x, y ^ Long.MIN_VALUE, true); case 0x6C -> z = Hex.mul(x, y); case 0x6D -> z = Hex.div(x, y); case 0x6E -> z = Hex.add(x, y, false); case 0x6F -> z = Hex.add(x, y ^ Long.MIN_VALUE, false);
            case 0x7A -> z = Hex.adds(x, y, true); case 0x7B -> z = Hex.adds(x, y ^ Long.MIN_VALUE, true); case 0x7C -> { z = Hex.mul(x, y); sl(a, z, o(n, k, z, 8)); return; } case 0x7D -> z = Hex.shorter(Hex.divs(x, y)); case 0x7E -> z = Hex.adds(x, y, false); case 0x7F -> z = Hex.adds(x, y ^ Long.MIN_VALUE, false);
            default -> throw unknown("", op);
        }
        if (l) sl(a, z, o(n, k, z, 8)); else ss(a, (int) (z >>> 32), o(n, k, z >>> 32, 4)); int q = op & 15; if (q == 10 || q == 11 || q >= 14) hsign(z);
    }
    void ed(long raw) {
        int op = (int) raw & 255, a = Cpu.f(raw, 36), g = Cpu.f(raw, 12); long disp = raw >>> 16 & 0xfff; if (op >= 0x64) disp += (long) (byte) (raw >>> 8) << 12; long at = c.addr(Cpu.f(raw, 28), Cpu.f(raw, 32), disp); Mem m = c.m;
        switch (op) {
            case 0x64 -> ss(a, (int) m.load(at, 4), c.nd(at, 4)); case 0x65 -> sl(a, m.load(at, 8), c.nd(at, 8)); case 0x66 -> m.store(at, 4, c.vh[a] >>> 32, ns(a)); case 0x67 -> m.store(at, 8, c.vh[a], nl(a));
            case 0x10 -> { int z = (int) (c.vh[a] >>> 32); classify(Float.intBitsToFloat(z), z < 0, (z & 0x400000) != 0, Math.abs(Float.intBitsToFloat(z)) < Float.MIN_NORMAL, at); } case 0x11 -> { long z = c.vh[a]; classify(Double.longBitsToDouble(z), z < 0, (z & 1L << 51) != 0, Math.abs(Double.longBitsToDouble(z)) < Double.MIN_NORMAL, at); }
            case 0x24 -> { long z = m.load(at, 4) << 32; int k = c.nd(at, 4); sl(a, z, k == 0 ? 0 : c.t.join(0, 0, k, z >>> 32, 4, 4, 8)); } case 0x37 -> { long z = Hex.mul(hs(a), m.load(at, 4) << 32); ss(a, (int) (z >>> 32), o(ns(a), c.nd(at, 4), z >>> 32, 4)); }
            case 0x3E, 0x3F -> { long y = m.load(at, 8); int k = c.nd(at, 8); long z = Hex.muladd(c.vh[a], y, op == 0x3E ? c.vh[g] : c.vh[g] ^ Long.MIN_VALUE); sl(g, z, o(nl(a), k, z, 8)); }
            case 0x04, 0x08, 0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x0E, 0x0F, 0x14, 0x17 -> { float y = Float.intBitsToFloat((int) m.load(at, 4)); int k = c.nd(at, 4), n = ns(a); switch (op) { case 0x04 -> d(a, y, k, 0); case 0x08, 0x09 -> compare(s(a), n, y, k, 4); case 0x0A -> { float v = s(a) + y; s(a, v, n, k); sign(v); } case 0x0B -> { float v = s(a) - y; s(a, v, n, k); sign(v); } case 0x0C -> d(a, (double) s(a) * y, n, k); case 0x0D -> s(a, s(a) / y, n, k); case 0x14 -> s(a, (float) Math.sqrt(y), k, 0); case 0x17 -> s(a, s(a) * y, n, k); case 0x0E -> s(g, Math.fma(s(a), y, s(g)), n, k); default -> s(g, Math.fma(s(a), y, -s(g)), n, k); } }
            case 0x15, 0x18, 0x19, 0x1A, 0x1B, 0x1C, 0x1D, 0x1E, 0x1F -> { double y = Double.longBitsToDouble(m.load(at, 8)); int k = c.nd(at, 8), n = nl(a); switch (op) { case 0x15 -> d(a, Math.sqrt(y), k, 0); case 0x18, 0x19 -> compare(d(a), n, y, k, 8); case 0x1A -> { double v = d(a) + y; d(a, v, n, k); sign(v); } case 0x1B -> { double v = d(a) - y; d(a, v, n, k); sign(v); } case 0x1C -> d(a, d(a) * y, n, k); case 0x1D -> d(a, d(a) / y, n, k); case 0x1E -> d(g, Math.fma(d(a), y, d(g)), n, k); default -> d(g, Math.fma(d(a), y, -d(g)), n, k); } }
            default -> throw unknown("ED..", op);
        }
    }
    private void classify(double v, boolean minus, boolean quiet, boolean tiny, long mask) { int k = v == 0 ? 0 : Double.isNaN(v) ? quiet ? 4 : 5 : Double.isInfinite(v) ? 3 : tiny ? 2 : 1; c.cc = (mask >>> 11 - 2 * k - (minus ? 1 : 0) & 1) != 0 ? 1 : 0; c.ck = Cpu.NOTHING; }

    /** Hexadecimal floating point as 64 bits: sign, characteristic (excess 64), 14 digits; short numbers in the left half. */
    static final class Hex {
        private static final long F = (1L << 56) - 1;
        private static int e(long x) { return (int) (x >>> 56) & 127; }
        private static long pack(boolean minus, int e, long f) { if (f == 0) return 0; while (f >>> 52 == 0) { f <<= 4; e--; } if (e < 0) return 0; if (e > 127) throw Fault.check(12, 0); return (minus ? Long.MIN_VALUE : 0) | (long) e << 56 | f; }
        static long add(long x, long y, boolean normal) { return add(x, y, normal, 4); }
        /** short: 6 digits and one guard digit */
        static long adds(long x, long y, boolean normal) { return add(x, y, normal, 36); }
        /** g: how many bits lie behind the last digit that is kept, with the guard digit in front of them */
        private static long add(long x, long y, boolean normal, int g) {
            int a = e(x), b = e(y), e = Math.max(a, b); long f = x & F, h = y & F; int keep = g - 4;                       // fractions with 4 bits more at the right: 60 bits
            long p = shift(f, e - a, keep), q = shift(h, e - b, keep); boolean mx = x < 0, my = y < 0, minus; long s; if (mx == my) { s = p + q; minus = mx; } else if (p >= q) { s = p - q; minus = mx; } else { s = q - p; minus = my; }
            if (s >>> 60 != 0) { s >>>= 4; e++; if (e > 127) throw Fault.check(12, 0); s = s >>> g << g; return (minus ? Long.MIN_VALUE : 0) | (long) e << 56 | s >>> 4; }
            if (normal) { if (s == 0) return 0; while (s >>> 56 == 0) { s <<= 4; e--; } if (e < 0) return 0; s = s >>> g << g; return (minus ? Long.MIN_VALUE : 0) | (long) e << 56 | s >>> 4; }
            s = s >>> g << g; return s == 0 ? 0 : (minus ? Long.MIN_VALUE : 0) | (long) e << 56 | s >>> 4;
        }
        /** a fraction moved right by digits, one more digit kept */
        private static long shift(long f, int digits, int keep) { long v = f << 4; if (digits > 15) return 0; v = digits >= 16 ? 0 : v >>> 4 * digits; return v >>> keep << keep; }
        static long mul(long x, long y) {
            long f = x & F, h = y & F; if (f == 0 || h == 0) return 0; int e = e(x) + e(y) - 64; while (f >>> 52 == 0) { f <<= 4; e--; } while (h >>> 52 == 0) { h <<= 4; e--; }
            long hi = Math.multiplyHigh(f, h), lo = f * h; long p = hi << 8 | lo >>> 56; if (p >>> 52 == 0) { p = hi << 12 | lo >>> 52; e--; } if (e < 0) return 0; if (e > 127) throw Fault.check(12, 0); return (x ^ y) & Long.MIN_VALUE | (long) e << 56 | p & F;
        }
        /** x times y plus z: the product is cut to 14 digits first, as Hercules does it */
        static long muladd(long x, long y, long z) { return add(mul(x, y), z, true); }
        static long div(long x, long y) { return div(x, y, 56); }
        static long divs(long x, long y) { return div(x, y, 24); }
        private static long div(long x, long y, int bits) {
            long f = x & F, h = y & F; if (h == 0) throw Fault.check(15, 0); if (f == 0) return 0; int e = e(x) - e(y) + 64; while (f >>> 52 == 0) { f <<= 4; e--; } while (h >>> 52 == 0) { h <<= 4; e++; } if (f >= h) { e++; } else f <<= 4;
            BigInteger q = BigInteger.valueOf(f).shiftLeft(bits - 4).divide(BigInteger.valueOf(h)); long r = q.longValue() << 56 - bits; if (e < 0) return 0; if (e > 127) throw Fault.check(12, 0); return (x ^ y) & Long.MIN_VALUE | (long) e << 56 | r & F;
        }
        static long half(long x) { long f = x & F; if (f == 0) return 0; int e = e(x); f <<= 3; while (f >>> 56 == 0) { f <<= 4; e--; } if (e < 0) return 0; return x & Long.MIN_VALUE | (long) e << 56 | f >>> 4; }
        static long shorter(long x) { return x & ~0xffffffffL; }
        static long round(long x) { long f = (x & F) + 0x80000000L; int e = e(x); if (f >>> 56 != 0) { f >>>= 4; e++; if (e > 127) throw Fault.check(12, 0); } return (x & Long.MIN_VALUE | (long) e << 56 | f) & ~0xffffffffL; }
        static int compare(long x, long y, int keep) { int a = e(x), b = e(y), e = Math.max(a, b); long p = shift(x & F, e - a, keep), q = shift(y & F, e - b, keep); if (x < 0) p = -p; if (y < 0) q = -q; return Long.compare(p, q); }
        static long from(long v) { if (v == 0) return 0; boolean minus = v < 0; BigInteger b = BigInteger.valueOf(v).abs(); int e = 64 + 16; long f; BigInteger s = b; while (s.bitLength() > 56) { s = s.shiftRight(4); e++; } f = s.longValue(); return pack(minus, e - 2, f); }
        static double value(long x) { double v = Math.scalb((double) (x & F), 4 * (e(x) - 64) - 56); return x < 0 ? -v : v; }
        static long of(double v) { if (v == 0 || Double.isNaN(v) || Double.isInfinite(v)) return 0; BigDecimal b = new BigDecimal(Math.abs(v)); int x = Math.getExponent(v) + 1, e = Math.floorDiv(x + 3, 4); BigInteger f = 56 - 4 * e >= 0 ? b.multiply(new BigDecimal(BigInteger.ONE.shiftLeft(56 - 4 * e))).toBigInteger() : b.divide(new BigDecimal(BigInteger.ONE.shiftLeft(4 * e - 56))).toBigInteger(); if (e < -64) return 0; if (e > 63) return (v < 0 ? Long.MIN_VALUE : 0) | Long.MAX_VALUE; return pack(v < 0, e + 64, f.longValue()); }
        /** the whole number, m as for the binary kind: 1 nearest away from zero, 4 nearest even, 5 to zero, 6 up, 7 down */
        static BigInteger integer(long x, int m) {
            BigInteger f = BigInteger.valueOf(x & F); int s = 4 * (e(x) - 64) - 56; if (s >= 0) f = f.shiftLeft(s); else { BigInteger w = f.shiftRight(-s), rest = f.subtract(w.shiftLeft(-s)); int c = rest.shiftLeft(1).compareTo(BigInteger.ONE.shiftLeft(-s)); boolean up = rest.signum() != 0 && (m == 1 ? c >= 0 : m == 4 ? c > 0 || c == 0 && w.testBit(0) : m == 6 ? x > 0 : m == 7 && x < 0); f = up ? w.add(BigInteger.ONE) : w; }
            return x < 0 ? f.negate() : f;
        }
        static long whole(long x, int m) { int e = e(x); if (e >= 78) return pack(x < 0, e, x & F); BigInteger b = integer(x, m); if (b.signum() == 0) return 0; return pack(b.signum() < 0, 78, b.abs().longValue()); }
    }
}
