package check;

/**
 * The machine: general, decimal, floating-point and some vector instructions of z/Architecture, one at a time, written from the Principles of Operation and
 * compared with an emulated processor (OracleRun). Beside every value stands the node it came from, so that inputs can be aimed.
 */
final class Cpu {
    /** hears of every branch: kind says how a and b were compared, relation (0 equal, 1 low, 2 high; for bits 0 none, 1 some, 3 all) what came out, mask for which relations the branch goes */
    interface Watch { void branch(long pc, boolean taken, int kind, long a, int na, long b, int nb, int width, int relation, int mask); void jump(long pc, long target, int node); }
    static final int NOTHING = 0, SIGNED = 1, UNSIGNED = 2, ZERO = 3, CARRY = 4, BITS = 5, STORAGE = 6, FLOAT = 7, EQUAL = 8, BORROW = 9;
    static final int ADD = 0, SUB = 1, ADDL = 2, SUBL = 3, CMP = 4, CMPL = 5, AND = 6, OR = 7, XOR = 8, LOAD = 9, TEST = 10, MUL = 11, MULC = 12;
    static final int DONE = 0, SVC = 1, SYSTEM = 2;                    // what step() says: an instruction carried out, a call of the system, one that only the system knows

    final long[] r = new long[16], vh = new long[32], vl = new long[32]; final int[] rn = new int[16], ar = new int[16], fn = new int[32]; final byte[] rw = new byte[16];
    int cc, mode = 64, pm, fpc, ck, cna, cnb, cw; long ca, cb, pc, next, ia; Mem m; Nodes t; Watch watch; int code; private boolean ex;
    private final long[] qa = new long[8], qd = new long[8]; private final int[] qb = new int[8], qx = new int[8]; private int qn;
    final Dec dec = new Dec(this); final Fp fp = new Fp(this); final Vec vec = new Vec(this);
    /** whether an EXECUTE without a length runs a debugging hook of the run-time system, which does nothing */
    java.util.function.LongPredicate hook;
    private final long[] cp = new long[4096], ci = new long[4096]; boolean cached = true;

    void storage(Mem m, Nodes t) { this.m = m; this.t = t; dec.m = m; }
    void forget() { java.util.Arrays.fill(cp, -1); }

    // ---- registers with their nodes
    int w(int x) { return (int) r[x]; }
    int nw(int x) { int k = rn[x]; return k == 0 ? 0 : rw[x] == 4 ? k : t.part(k, 0, 4); }
    int ng(int x) {
        int k = rn[x]; if (k == 0 || rw[x] == 8) return k; long hi = r[x] >>> 32; if (hi == 0) return t.widen(Nodes.ZEXT, k, r[x], 8); if (hi == (w(x) < 0 ? 0xffffffffL : 0)) return t.widen(Nodes.SEXT, k, r[x], 8); return t.join(0, r[x], k, r[x], 0, 4, 8);
    }
    void sw(int x, int v, int k) { r[x] = r[x] & 0xffffffff00000000L | v & 0xffffffffL; rn[x] = k; rw[x] = 4; }
    void sg(int x, long v, int k) { r[x] = v; rn[x] = k; rw[x] = 8; }
    private void high(int x, int v, int k) { int o = ng(x); long z = r[x] & 0xffffffffL | (long) v << 32; sg(x, z, t == null ? 0 : t.join(o, r[x], k, v, 4, 4, 8)); }

    // ---- addresses
    long wrap(long a) { return mode == 64 ? a : mode == 31 ? a & 0x7fffffffL : a & 0xffffffL; }
    long addr(int b, int x, long d) { long a = wrap(d + (b == 0 ? 0 : r[b]) + (x == 0 ? 0 : r[x])); int i = qn < 8 ? qn++ : 7; qa[i] = a; qb[i] = b; qx[i] = x; qd[i] = d; return a; }
    /** an address that a register holds, register 0 as any other */
    private long held(int x) { long a = wrap(r[x]); int i = qn < 8 ? qn++ : 7; qa[i] = a; qb[i] = x == 0 ? 16 : x; qx[i] = 0; qd[i] = 0; return a; }
    /** the node of an address of this instruction */
    private int origin(int i) {
        int b = qb[i], x = qx[i]; if (b == 16) return t == null ? 0 : mode == 64 ? ng(0) : nw(0); if (t == null) return 0; int z = mode == 64 ? 8 : 4, nb = b == 0 ? 0 : z == 8 ? ng(b) : nw(b), nx = x == 0 ? 0 : z == 8 ? ng(x) : nw(x); if (nb == 0 && nx == 0) return 0;
        long vb = b == 0 ? 0 : r[b], vx = x == 0 ? 0 : r[x], s = vb + vx; int k = x == 0 || b == 0 ? nb == 0 ? nx : nb : t.bin(Nodes.ADD, nb, vb, nx, vx, s, z); return qd[i] == 0 ? k : t.bin(Nodes.ADD, k, s, 0, qd[i], s + qd[i], z);
    }
    /** the node of the address at which storage could not be reached */
    int origin(long a) { int best = -1; for (int i = 0; i < qn; i++) if (qa[i] <= a && (best < 0 || qa[i] >= qa[best])) best = i; return best < 0 ? 0 : origin(best); }
    /** the address of operand number i of the last instruction */
    long at(int i) { return qa[Math.min(i, Math.max(0, qn - 1))]; }
    boolean depends(int i) { return t != null && (qb[i] != 0 && rn[qb[i] & 15] != 0 || qx[i] != 0 && rn[qx[i]] != 0); }

    // ---- storage with nodes
    private long ld(long a, int n) { if (a < 0x2000 && a >= 0) low(a); return m.load(a, n); }
    private void low(long a) { if (m.w.kind(a) == World.SYSTEM && qn > 0 && depends(qn - 1)) throw Fault.check(4, a); }
    int nd(long a, int n) {
        if (t == null) return 0; int k = m.node(a, n); if (k != 0 || qn == 0 || !depends(qn - 1) || !m.constant(a)) return k; int q = origin(qn - 1); return q == 0 ? 0 : t.make(Nodes.TABLE, q, 0, a, m.load(a, n), n);
    }
    private void st(long a, int n, long v, int k) { if (a < 0x2000 && a >= 0) low(a); m.store(a, n, v, k); }

    // ---- condition code
    void compare(long a, int na, long b, int nb, int width, boolean signed) { cc = a == b ? 0 : (signed ? a < b : Long.compareUnsigned(a, b) < 0) ? 1 : 2; ck = signed ? SIGNED : UNSIGNED; ca = a; cb = b; cna = na; cnb = nb; cw = width; }
    private void zero(long v, int k, int width) { cc = v == 0 ? 0 : 1; ck = ZERO; ca = v; cb = 0; cna = k; cnb = 0; cw = width; }
    private void bits(long v, long mask, int k, int width, boolean three) { v &= mask; cc = v == 0 ? 0 : v == mask ? 3 : three && (v & Long.highestOneBit(mask)) != 0 ? 2 : 1; if (mask == 0) cc = 0; ck = BITS; ca = v; cb = mask; cna = k; cnb = 0; cw = width; }
    private void set(int c) { cc = c; ck = NOTHING; }

    private static int code(int op) { return switch (op) { case ADD, ADDL -> Nodes.ADD; case SUB, SUBL -> Nodes.SUB; case AND -> Nodes.AND; case OR -> Nodes.OR; default -> Nodes.XOR; }; }
    /** 32 bits: d = a op b */
    void a32(int op, int d, int a, int na, int b, int nb) {
        switch (op) {
            case ADD, SUB, ADDL, SUBL -> {
                int v = op == ADD || op == ADDL ? a + b : a - b, k = na == 0 && nb == 0 ? 0 : t.bin(code(op), na, a & 0xffffffffL, nb, b & 0xffffffffL, v, 4); sw(d, v, k);
                if (op == ADD || op == SUB) { if ((op == ADD ? (a ^ v) & (b ^ v) : (a ^ b) & (a ^ v)) < 0) overflow(); else compare(v, k, 0, 0, 4, true); }
                else if (op == ADDL) { boolean c = Integer.compareUnsigned(v, a) < 0; cc = (v != 0 ? 1 : 0) + (c ? 2 : 0); carry(CARRY, a & 0xffffffffL, na, b & 0xffffffffL, nb, 4); }
                else { cc = v == 0 ? 2 : Integer.compareUnsigned(a, b) < 0 ? 1 : 3; carry(BORROW, a & 0xffffffffL, na, b & 0xffffffffL, nb, 4); }
            }
            case CMP -> compare(a, na, b, nb, 4, true);
            case CMPL -> compare(a & 0xffffffffL, na, b & 0xffffffffL, nb, 4, false);
            case AND, OR, XOR -> { int v = op == AND ? a & b : op == OR ? a | b : a ^ b, k = na == 0 && nb == 0 ? 0 : t.bin(code(op), na, a & 0xffffffffL, nb, b & 0xffffffffL, v, 4); sw(d, v, k); zero(v, k, 4); }
            case LOAD -> sw(d, b, nb);
            case TEST -> { sw(d, b, nb); compare(b, nb, 0, 0, 4, true); }
            case MUL, MULC -> { long p = (long) a * b; int v = (int) p, k = na == 0 && nb == 0 ? 0 : t.bin(Nodes.MUL, na, a, nb, b, v, 4); sw(d, v, k); if (op == MULC) { if (p != v) set(3); else compare(v, k, 0, 0, 4, true); } }
            default -> throw Fault.unknown("operation");
        }
    }
    /** 64 bits: d = a op b */
    void a64(int op, int d, long a, int na, long b, int nb) {
        switch (op) {
            case ADD, SUB, ADDL, SUBL -> {
                long v = op == ADD || op == ADDL ? a + b : a - b; int k = na == 0 && nb == 0 ? 0 : t.bin(code(op), na, a, nb, b, v, 8); sg(d, v, k);
                if (op == ADD || op == SUB) { if ((op == ADD ? (a ^ v) & (b ^ v) : (a ^ b) & (a ^ v)) < 0) overflow(); else compare(v, k, 0, 0, 8, true); }
                else if (op == ADDL) { boolean c = Long.compareUnsigned(v, a) < 0; cc = (v != 0 ? 1 : 0) + (c ? 2 : 0); carry(CARRY, a, na, b, nb, 8); }
                else { cc = v == 0 ? 2 : Long.compareUnsigned(a, b) < 0 ? 1 : 3; carry(BORROW, a, na, b, nb, 8); }
            }
            case CMP -> compare(a, na, b, nb, 8, true);
            case CMPL -> compare(a, na, b, nb, 8, false);
            case AND, OR, XOR -> { long v = op == AND ? a & b : op == OR ? a | b : a ^ b; int k = na == 0 && nb == 0 ? 0 : t.bin(code(op), na, a, nb, b, v, 8); sg(d, v, k); zero(v, k, 8); }
            case LOAD -> sg(d, b, nb);
            case TEST -> { sg(d, b, nb); compare(b, nb, 0, 0, 8, true); }
            case MUL, MULC -> { long v = a * b; int k = na == 0 && nb == 0 ? 0 : t.bin(Nodes.MUL, na, a, nb, b, v, 8); sg(d, v, k); if (op == MULC) { if (Math.multiplyHigh(a, b) != v >> 63) set(3); else compare(v, k, 0, 0, 8, true); } }
            default -> throw Fault.unknown("operation");
        }
    }
    private void carry(int kind, long a, int na, long b, int nb, int width) { ck = kind; ca = a; cb = b; cna = na; cnb = nb; cw = width; }
    private void overflow() { set(3); if ((pm & 8) != 0) throw Fault.check(8, 0); }
    /** with the carry of before: ALC, SLB */
    private void c32(int op, int d, int b, int nb) { long a = r[d] & 0xffffffffL, y = b & 0xffffffffL; int in = cc >> 1 & 1; long s = op == ADDL ? a + y + in : a - y - (1 - in); int v = (int) s; boolean c = op == ADDL ? s >>> 32 != 0 : s >= 0; sw(d, v, t == null ? 0 : t.other(nw(d), nb, v & 0xffffffffL, 4)); set((v != 0 ? 1 : 0) + (c ? 2 : 0)); }
    private void c64(int op, int d, long b, int nb) {
        long a = r[d]; int in = cc >> 1 & 1; long v; boolean c;
        if (op == ADDL) { v = a + b + in; c = Long.compareUnsigned(v, a) < 0 || in == 1 && v == a; } else { v = a - b - (1 - in); c = in == 1 ? Long.compareUnsigned(a, b) >= 0 : Long.compareUnsigned(a, b) > 0; }
        sg(d, v, t == null ? 0 : t.other(ng(d), nb, v, 8)); set((v != 0 ? 1 : 0) + (c ? 2 : 0));
    }
    int sx(int k, long v, int width) { return k == 0 ? 0 : t.widen(Nodes.SEXT, k, v, width); }
    int zx(int k, long v, int width) { return k == 0 ? 0 : t.widen(Nodes.ZEXT, k, v, width); }

    // ---- branches
    private static boolean on(int mask, int c) { return (mask >> 3 - c & 1) != 0; }
    private void go(boolean taken, long target, int kind, long a, int na, long b, int nb, int width, int relation, int mask) { if (watch != null) watch.branch(pc, taken, kind, a, na, b, nb, width, relation, mask); if (taken) next = target; }
    private void onCode(int mask, long target) { boolean taken = on(mask, cc); if (mask != 15 && mask != 0) go(taken, target, ck, ca, cna, cb, cnb, cw, cc, mask); else if (taken) next = target; }
    private void compared(long a, int na, long b, int nb, int width, boolean signed, int mask, long target) { int c = a == b ? 0 : (signed ? a < b : Long.compareUnsigned(a, b) < 0) ? 1 : 2; go(on(mask, c), target, signed ? SIGNED : UNSIGNED, a, na, b, nb, width, c, mask); }
    private void trap(boolean yes) { if (yes) { throw Fault.check(7, pc); } }
    /** true: a return address stands without the bit for 31-bit addresses, as the text shows it */
    boolean bare;
    private long link() { return mode == 64 || bare ? next : mode == 31 ? next | 0x80000000L : next; }
    private void linked(int x) { if (mode == 64) sg(x, next, 0); else sw(x, (int) link(), 0); }
    private void jump(int x) { long a = wrap(r[x]); if (watch != null) watch.jump(pc, a, mode == 64 ? ng(x) : nw(x)); next = a; }

    static int f(long raw, int s) { return (int) (raw >>> s) & 15; }
    private static long d20(long raw) { return (raw >>> 16 & 0xfff) + ((long) (byte) (raw >>> 8) << 12); }

    /** the instruction at a, its six bytes at the left end of 48 bits */
    long fetch(long a) {
        int i = (int) (a >>> 1) & 4095; if (cached && cp[i] == a) return ci[i]; long x = m.load(a, 2); int n = x >>> 14 == 0 ? 2 : x >>> 14 == 3 ? 6 : 4; x = x << 32; if (n > 2) x |= m.load(a + 2, 2) << 16; if (n > 4) x |= m.load(a + 4, 2); cp[i] = a; ci[i] = x; return x;
    }
    static int length(long raw) { int z = (int) (raw >>> 46) & 3; return z == 0 ? 2 : z == 3 ? 6 : 4; }

    int step() {
        long raw = fetch(pc); next = pc + length(raw); ia = pc; qn = 0; ex = false; code = 0; int s = run(raw); if (s == DONE) pc = wrap(next); return s;
    }
    private int run(long raw) {
        int op = (int) (raw >>> 40) & 255;
        switch (op >> 4) {
            case 0, 1 -> { return rr(op, raw); }
            case 2, 3 -> { fp.rr(op, f(raw, 36), f(raw, 32)); return DONE; }
            case 4, 5 -> { return rx(op, raw); }
            case 6, 7 -> { if (op == 0x71) { long a = addr(f(raw, 28), f(raw, 32), raw >>> 16 & 0xfff); int d = f(raw, 36); a32(MUL, d, w(d), nw(d), (int) ld(a, 4), nd(a, 4)); } else fp.rx(op, f(raw, 36), addr(f(raw, 28), f(raw, 32), raw >>> 16 & 0xfff)); return DONE; }
            case 8 -> { shift(op, raw); return DONE; }
            case 9 -> { return si(op, raw); }
            case 10 -> { if (op == 0xA5) ri5(raw); else if (op == 0xA7) ri7(raw); else if (op == 0xA8 || op == 0xA9) longs(op, raw); else return system(raw); return DONE; }
            case 11 -> { if (op == 0xB2) return b2(raw); if (op == 0xB3) { fp.b3(raw); return DONE; } if (op == 0xB9) return b9(raw); return rs(op, raw); }
            case 12 -> { return c0(op, raw); }
            case 13 -> { ss(op, raw); return DONE; }
            case 14 -> { switch (op) { case 0xE3: { int k = (int) raw & 255; if (k < 0x40) e3a(k, raw); else if (k < 0x80) e3b(k, raw); else e3c(k, raw); return DONE; } case 0xEB: { int k = (int) raw & 255; if (k < 0x60) eba(k, raw); else ebb(k, raw); return DONE; } case 0xEC: ec(raw); return DONE; case 0xED: fp.ed(raw); return DONE; case 0xE5: return e5(raw); case 0xE7: vec.e7(raw); return DONE; default: ssx(op, raw); return DONE; } }
            default -> { sd(op, raw); return DONE; }
        }
    }
    private int system(long raw) { return SYSTEM; }

    private int rr(int op, long raw) {
        int a = f(raw, 36), b = f(raw, 32);
        switch (op) {
            case 0x04: { int v = w(a); set(v >> 28 & 3); pm = v >> 24 & 15; break; }
            case 0x05, 0x0D: { long to = wrap(r[b]); int k = b == 0 || t == null ? 0 : mode == 64 ? ng(b) : nw(b); if (op == 0x05 && mode == 24) sw(a, (int) ((ex ? 2L : 1L) << 30 | (long) cc << 28 | (long) pm << 24 | next), 0); else linked(a); if (b != 0) { if (watch != null) watch.jump(pc, to, k); next = to; } break; }
            case 0x06: { long to = wrap(r[b]); a32(false, a, -1); int v = w(a); if (b != 0) go(v != 0, to, SIGNED, v, nw(a), 0, 0, 4, v == 0 ? 0 : v < 0 ? 1 : 2, 7); break; }
            case 0x07: { if (b == 0) break; long to = wrap(r[b]); if (a == 15) jump(b); else onCode(a, to); break; }
            case 0x0A: code = (int) (raw >>> 32) & 255; return SVC;
            case 0x0B: { long v = r[b]; int o = mode; if (b != 0) { mode = (v & 1) != 0 ? 64 : (v & 0x80000000L) != 0 ? 31 : 24; next = wrap(v & ~1L); } if (a != 0) { if (o == 64) sg(a, r[a] | 1, 0); else sw(a, o == 31 ? w(a) | 0x80000000 : w(a) & 0x7fffffff, 0); } break; }
            case 0x0C: { long v = r[b]; if (mode == 64) sg(a, next | 1, 0); else linked(a); if (b != 0) { mode = (v & 1) != 0 ? 64 : (v & 0x80000000L) != 0 ? 31 : 24; next = wrap(v & ~1L); if (watch != null) watch.jump(pc, next, 0); } break; }
            case 0x0E: mvcl(a, b); break;
            case 0x0F: clcl(a, b); break;
            case 0x10: { int v = w(b); if (v == Integer.MIN_VALUE) { sw(a, v, 0); overflow(); } else { int k = nw(b); if (v < 0 && k != 0) k = t.bin(Nodes.SUB, 0, 0, k, v, -v, 4); sw(a, Math.abs(v), k); compare(Math.abs(v), k, 0, 0, 4, true); } break; }
            case 0x11: { int v = w(b), k = nw(b); if (v > 0 && k != 0) k = t.bin(Nodes.SUB, 0, 0, k, v, -v, 4); v = v > 0 ? -v : v; sw(a, v, k); compare(v, k, 0, 0, 4, true); break; }
            case 0x12: a32(TEST, a, 0, 0, w(b), nw(b)); break;
            case 0x13: a32(SUB, a, 0, 0, w(b), nw(b)); break;
            case 0x14: a32(AND, a, w(a), nw(a), w(b), nw(b)); break;
            case 0x15: a32(CMPL, a, w(a), nw(a), w(b), nw(b)); break;
            case 0x16: a32(OR, a, w(a), nw(a), w(b), nw(b)); break;
            case 0x17: a32(XOR, a, w(a), nw(a), w(b), nw(b)); break;
            case 0x18: sw(a, w(b), nw(b)); break;
            case 0x19: a32(CMP, a, w(a), nw(a), w(b), nw(b)); break;
            case 0x1A: a32(ADD, a, w(a), nw(a), w(b), nw(b)); break;
            case 0x1B: a32(SUB, a, w(a), nw(a), w(b), nw(b)); break;
            case 0x1C: mul(a, w(b), nw(b)); break;
            case 0x1D: div(a, w(b), nw(b)); break;
            case 0x1E: a32(ADDL, a, w(a), nw(a), w(b), nw(b)); break;
            case 0x1F: a32(SUBL, a, w(a), nw(a), w(b), nw(b)); break;
            default: return system(raw);
        }
        return DONE;
    }
    /** counting without a condition code */
    private void a32(boolean wide, int d, int by) {
        if (wide) { long v = r[d] + by; int k = ng(d); sg(d, v, k == 0 ? 0 : t.bin(Nodes.ADD, k, r[d], 0, by, v, 8)); } else { int o = w(d), v = o + by, k = nw(d); sw(d, v, k == 0 ? 0 : t.bin(Nodes.ADD, k, o, 0, by, v, 4)); }
    }
    private void mul(int a, int b, int nb) { even(a); long x = w(a + 1), p = x * b; int k = t == null ? 0 : t.bin(Nodes.MUL, sx(nw(a + 1), x, 8), x, sx(nb, b, 8), b, p, 8); sw(a, (int) (p >> 32), k == 0 ? 0 : t.part(k, 4, 4)); sw(a + 1, (int) p, k == 0 ? 0 : t.part(k, 0, 4)); }
    private void even(int a) { if ((a & 1) != 0) throw Fault.check(6, pc); }
    private int pair(int a, long v) { return t == null ? 0 : rn[a] == 0 && rn[a + 1] == 0 ? 0 : v == (int) v ? sx(nw(a + 1), v, 8) : v >>> 32 == 0 ? zx(nw(a + 1), v, 8) : t.other(nw(a), nw(a + 1), v, 8); }
    private void div(int a, int b, int nb) {
        even(a); long x = (long) w(a) << 32 | w(a + 1) & 0xffffffffL; int k = pair(a, x); if (b == 0) throw Fault.check(9, pc); long q = x / b; if (q != (int) q) throw Fault.check(9, pc); long m = x % b;
        sw(a, (int) m, k == 0 && nb == 0 ? 0 : nb != 0 ? t.other(k, nb, m & 0xffffffffL, 4) : t.un(Nodes.REM, k, b, m, 4)); sw(a + 1, (int) q, k == 0 && nb == 0 ? 0 : nb != 0 ? t.other(k, nb, q & 0xffffffffL, 4) : t.un(Nodes.DIV, k, b, q, 4));
    }
    private void divl(int a, int b, int nb) {
        even(a); long x = (long) w(a) << 32 | w(a + 1) & 0xffffffffL, y = b & 0xffffffffL; int k = pair(a, x); if (y == 0) throw Fault.check(9, pc); long q = Long.divideUnsigned(x, y); if (q >>> 32 != 0) throw Fault.check(9, pc); long m = Long.remainderUnsigned(x, y);
        sw(a, (int) m, k == 0 && nb == 0 ? 0 : nb != 0 ? t.other(k, nb, m, 4) : t.un(Nodes.REM, k, y, m, 4)); sw(a + 1, (int) q, k == 0 && nb == 0 ? 0 : nb != 0 ? t.other(k, nb, q, 4) : t.un(Nodes.DIV, k, y, q, 4));
    }
    private void divg(int a, long b, int nb) { even(a); long x = r[a + 1]; int k = ng(a + 1); if (b == 0 || x == Long.MIN_VALUE && b == -1) throw Fault.check(9, pc); long q = x / b, m = x % b; sg(a, m, k == 0 && nb == 0 ? 0 : nb != 0 ? t.other(k, nb, m, 8) : t.un(Nodes.REM, k, b, m, 8)); sg(a + 1, q, k == 0 && nb == 0 ? 0 : nb != 0 ? t.other(k, nb, q, 8) : t.un(Nodes.DIV, k, b, q, 8)); }
    private void divlg(int a, long b, int nb) {
        even(a); long hi = r[a], lo = r[a + 1]; int nh = ng(a), k = ng(a + 1); if (Long.compareUnsigned(hi, b) >= 0) throw Fault.check(9, pc); long q, m;
        if (hi == 0) { q = Long.divideUnsigned(lo, b); m = Long.remainderUnsigned(lo, b); } else { java.math.BigInteger[] d = big(hi, lo).divideAndRemainder(big(0, b)); q = d[0].longValue(); m = d[1].longValue(); }
        boolean plain = hi == 0 && nh == 0 && nb == 0 && b > 0; sg(a, m, k == 0 && nb == 0 && nh == 0 ? 0 : plain ? t.un(Nodes.REM, k, b, m, 8) : t.other(k, nb, m, 8)); sg(a + 1, q, k == 0 && nb == 0 && nh == 0 ? 0 : plain ? t.un(Nodes.DIV, k, b, q, 8) : t.other(k, nb, q, 8));
    }
    static java.math.BigInteger big(long hi, long lo) { return new java.math.BigInteger(1, java.nio.ByteBuffer.allocate(16).putLong(hi).putLong(lo).array()); }
    private void mull(int a, int b, int nb) { even(a); long x = r[a + 1] & 0xffffffffL, y = b & 0xffffffffL, p = x * y; int k = t == null ? 0 : t.bin(Nodes.MUL, zx(nw(a + 1), x, 8), x, zx(nb, y, 8), y, p, 8); sw(a, (int) (p >>> 32), k == 0 ? 0 : t.part(k, 4, 4)); sw(a + 1, (int) p, k == 0 ? 0 : t.part(k, 0, 4)); }
    private void mulg(int a, long x, int nx, long b, int nb, boolean signed) { even(a); long lo = x * b, hi = signed ? Math.multiplyHigh(x, b) : Math.unsignedMultiplyHigh(x, b); int k = nx == 0 && nb == 0 ? 0 : t.bin(Nodes.MUL, nx, x, nb, b, lo, 8), h = nx == 0 && nb == 0 ? 0 : t.other(nx, nb, hi, 8); sg(a, hi, h); sg(a + 1, lo, k); }

    private int rx(int op, long raw) {
        int d = f(raw, 36); long a = addr(f(raw, 28), f(raw, 32), raw >>> 16 & 0xfff);
        switch (op) {
            case 0x40: st(a, 2, r[d], t == null ? 0 : t.part(nw(d), 0, 2)); break;
            case 0x41, 0x51: { int k = depends(0) ? origin(0) : 0; if (mode == 64) sg(d, a, k); else sw(d, (int) a, k); break; }
            case 0x42: st(a, 1, r[d], t == null ? 0 : t.part(nw(d), 0, 1)); break;
            case 0x43: { long v = ld(a, 1); int k = nd(a, 1); insert(d, v, k); break; }
            case 0x44: { if (d == 0 && hook != null && hook.test(a)) break; if ((a & 1) != 0) throw Fault.check(6, pc); return execute(a, d); }
            case 0x45: { if (mode == 24) sw(d, (int) (2L << 30 | (long) cc << 28 | (long) pm << 24 | next), 0); else linked(d); next = a; break; }
            case 0x46: { a32(false, d, -1); int v = w(d); go(v != 0, a, SIGNED, v, nw(d), 0, 0, 4, v == 0 ? 0 : v < 0 ? 1 : 2, 7); break; }
            case 0x47: { if (d == 0) break; if (d == 15 && depends(0) && watch != null) watch.jump(pc, a, origin(0)); onCode(d, a); break; }
            case 0x48: { long v = (short) ld(a, 2); sw(d, (int) v, sx(nd(a, 2), v, 4)); break; }
            case 0x49: { long v = (short) ld(a, 2); a32(CMP, d, w(d), nw(d), (int) v, sx(nd(a, 2), v, 4)); break; }
            case 0x4A: { long v = (short) ld(a, 2); a32(ADD, d, w(d), nw(d), (int) v, sx(nd(a, 2), v, 4)); break; }
            case 0x4B: { long v = (short) ld(a, 2); a32(SUB, d, w(d), nw(d), (int) v, sx(nd(a, 2), v, 4)); break; }
            case 0x4C: { long v = (short) ld(a, 2); a32(MUL, d, w(d), nw(d), (int) v, sx(nd(a, 2), v, 4)); break; }
            case 0x4D: linked(d); next = a; break;
            case 0x4E: cvd(d, a, false); break;
            case 0x4F: cvb(d, a, false); break;
            case 0x50: st(a, 4, r[d], nw(d)); break;
            case 0x54: a32(AND, d, w(d), nw(d), (int) ld(a, 4), nd(a, 4)); break;
            case 0x55: a32(CMPL, d, w(d), nw(d), (int) ld(a, 4), nd(a, 4)); break;
            case 0x56: a32(OR, d, w(d), nw(d), (int) ld(a, 4), nd(a, 4)); break;
            case 0x57: a32(XOR, d, w(d), nw(d), (int) ld(a, 4), nd(a, 4)); break;
            case 0x58: { int v = (int) ld(a, 4); sw(d, v, nd(a, 4)); break; }
            case 0x59: a32(CMP, d, w(d), nw(d), (int) ld(a, 4), nd(a, 4)); break;
            case 0x5A: a32(ADD, d, w(d), nw(d), (int) ld(a, 4), nd(a, 4)); break;
            case 0x5B: a32(SUB, d, w(d), nw(d), (int) ld(a, 4), nd(a, 4)); break;
            case 0x5C: { even(d); int v = (int) ld(a, 4); mul(d, v, nd(a, 4)); break; }
            case 0x5D: { even(d); int v = (int) ld(a, 4); div(d, v, nd(a, 4)); break; }
            case 0x5E: a32(ADDL, d, w(d), nw(d), (int) ld(a, 4), nd(a, 4)); break;
            case 0x5F: a32(SUBL, d, w(d), nw(d), (int) ld(a, 4), nd(a, 4)); break;
            default: return system(raw);
        }
        return DONE;
    }
    private void insert(int d, long v, int k) { long z = r[d] & ~255L | v; if (rw[d] == 4) { int o = nw(d); sw(d, (int) z, t == null ? 0 : t.join(o, r[d] & 0xffffffffL, k, v, 0, 1, 4)); } else { int o = rn[d]; sg(d, z, t == null ? 0 : t.join(o, r[d], k, v, 0, 1, 8)); } }
    private int execute(long a, int d) {
        if (ex) throw Fault.check(3, pc); long raw = m.load(a, 2) << 32; int n = length(raw); if (n > 2) raw |= m.load(a + 2, 2) << 16; if (n > 4) raw |= m.load(a + 4, 2); int op = (int) (raw >>> 40); if (op == 0x44 || op == 0xC6 && f(raw, 32) == 0) throw Fault.check(3, pc);
        if (d != 0) raw |= (r[d] & 255) << 32; ex = true; ia = a; return run(raw);
    }
    void cvd(int d, long a, boolean wide) { long v = wide ? r[d] : w(d); int n = wide ? 16 : 8; m.check(a, n); m.put(a, Dec.put(java.math.BigInteger.valueOf(v), v < 0, n)); if (t != null) { int k = wide ? ng(d) : sx(nw(d), v, 8); m.mark(a, n, k == 0 ? 0 : t.make(Nodes.PACKED, k, 0, 0, 0, n)); } }
    void cvb(int d, long a, boolean wide) {
        int n = wide ? 16 : 8; java.math.BigInteger x = Dec.get(m.bytes(a, n), null); long v = x.longValue(); int k = dec.node(a, n, v, false);
        if (wide) { sg(d, v, k); if (x.bitLength() > 63) throw Fault.check(9, pc); } else { if (v != (int) v) { throw Fault.check(9, pc); } sw(d, (int) v, k == 0 ? 0 : t.un(Nodes.TRUNC, k, 0, v, 4)); }
    }

    // ---- shifts
    private void shift32(int op, int d, int a, int na, long by) {
        int s = (int) by & 63;
        switch (op) {
            case 0x88 -> { int v = s > 31 ? 0 : a >>> s; sw(d, v, s > 31 || na == 0 ? 0 : t.un(Nodes.SHR, na, s, v & 0xffffffffL, 4)); }
            case 0x89 -> { int v = s > 31 ? 0 : a << s; sw(d, v, s > 31 || na == 0 ? 0 : t.un(Nodes.SHL, na, s, v & 0xffffffffL, 4)); }
            case 0x8A -> { int v = a >> Math.min(s, 31), k = na == 0 ? 0 : t.un(Nodes.SAR, na, Math.min(s, 31), v & 0xffffffffL, 4); sw(d, v, k); compare(v, k, 0, 0, 4, true); }
            default -> { int sign = a >>> 31, v = a; boolean o = false; for (int i = 0; i < s; i++) { if ((v >>> 30 & 1) != sign) o = true; v = v << 1 & 0x7fffffff | sign << 31; } int k = o || na == 0 ? 0 : t.un(Nodes.SHL, na, s, v & 0xffffffffL, 4); sw(d, v, k); if (o) overflow(); else compare(v, k, 0, 0, 4, true); }
        }
    }
    private void shift64(int op, int d, long a, int na, long by) {
        int s = (int) by & 63;
        switch (op) {
            case 0x88 -> sg(d, a >>> s, na == 0 ? 0 : t.un(Nodes.SHR, na, s, a >>> s, 8));
            case 0x89 -> sg(d, a << s, na == 0 ? 0 : t.un(Nodes.SHL, na, s, a << s, 8));
            case 0x8A -> { long v = a >> s; int k = na == 0 ? 0 : t.un(Nodes.SAR, na, s, v, 8); sg(d, v, k); compare(v, k, 0, 0, 8, true); }
            default -> { long sign = a >>> 63, v = a; boolean o = false; for (int i = 0; i < s; i++) { if ((v >>> 62 & 1) != sign) o = true; v = v << 1 & Long.MAX_VALUE | sign << 63; } int k = o || na == 0 ? 0 : t.un(Nodes.SHL, na, s, v, 8); sg(d, v, k); if (o) overflow(); else compare(v, k, 0, 0, 8, true); }
        }
    }
    private void shift(int op, long raw) {
        int d = f(raw, 36), x = f(raw, 32), b = f(raw, 28); long i = raw >>> 16 & 0xfff;
        switch (op) {
            case 0x84, 0x85 -> index(op == 0x85, false, d, x, ia + 2L * (short) (raw >>> 16));
            case 0x86, 0x87 -> index(op == 0x87, false, d, x, addr(b, 0, i));
            case 0x88, 0x89, 0x8A, 0x8B -> shift32(op, d, w(d), nw(d), (b == 0 ? 0 : r[b]) + i);
            case 0x8C, 0x8D, 0x8E, 0x8F -> {
                even(d); int s = (int) ((b == 0 ? 0 : r[b]) + i) & 63; long v = (long) w(d) << 32 | w(d + 1) & 0xffffffffL, z; int k = pair2(d, v); boolean o = false;
                if (op == 0x8C) { z = v >>> s; k = k == 0 ? 0 : t.un(Nodes.SHR, k, s, z, 8); } else if (op == 0x8D) { z = v << s; k = k == 0 ? 0 : t.un(Nodes.SHL, k, s, z, 8); } else if (op == 0x8E) { z = v >> s; k = k == 0 ? 0 : t.un(Nodes.SAR, k, s, z, 8); }
                else { long sign = v >>> 63; z = v; for (int j = 0; j < s; j++) { if ((z >>> 62 & 1) != sign) o = true; z = z << 1 & Long.MAX_VALUE | sign << 63; } k = o || k == 0 ? 0 : t.un(Nodes.SHL, k, s, z, 8); }
                sw(d, (int) (z >> 32), k == 0 ? 0 : t.part(k, 4, 4)); sw(d + 1, (int) z, k == 0 ? 0 : t.part(k, 0, 4)); if (o) overflow(); else if (op >= 0x8E) compare(z, k, 0, 0, 8, true);
            }
            default -> throw Fault.unknown("instruction " + Integer.toHexString(op));
        }
    }
    private int pair2(int a, long v) { return t == null || rn[a] == 0 && rn[a + 1] == 0 ? 0 : t.join(t.join(0, v, nw(a + 1), v & 0xffffffffL, 0, 4, 8), v, nw(a), v >>> 32, 4, 4, 8); }
    private void index(boolean low, boolean wide, int d, int x, long target) {
        int o = (x & 1) == 0 ? x + 1 : x;
        if (wide) { long lim = r[o], v = r[d] + r[x]; int nl = ng(o), k = t == null ? 0 : t.bin(Nodes.ADD, ng(d), r[d], ng(x), r[x], v, 8); sg(d, v, k); int c = v == lim ? 0 : v < lim ? 1 : 2; go(on(low ? 12 : 2, c), target, SIGNED, v, k, lim, nl, 8, c, low ? 12 : 2); }
        else { int lim = w(o), v = w(d) + w(x), nl = nw(o), k = t == null ? 0 : t.bin(Nodes.ADD, nw(d), r[d] & 0xffffffffL, nw(x), r[x] & 0xffffffffL, v, 4); sw(d, v, k); int c = v == lim ? 0 : v < lim ? 1 : 2; go(on(low ? 12 : 2, c), target, SIGNED, v, k, lim, nl, 4, c, low ? 12 : 2); }
    }

    // ---- one byte with storage; load and store multiple
    private void byteOp(int op, long a, int i) {
        int v = (int) ld(a, 1), k = nd(a, 1);
        switch (op) {
            case 1 -> bits(v, i, k, 1, false);
            case 2 -> { }
            case 4 -> { int z = v & i; int q = k == 0 ? 0 : t.bin(Nodes.AND, k, v, 0, i, z, 1); st(a, 1, z, q); zero(z, q, 1); }
            case 5 -> compare(v, k, i, 0, 1, false);
            case 6 -> { int z = v | i; int q = k == 0 ? 0 : t.bin(Nodes.OR, k, v, 0, i, z, 1); st(a, 1, z, q); zero(z, q, 1); }
            default -> { int z = v ^ i; int q = k == 0 ? 0 : t.bin(Nodes.XOR, k, v, 0, i, z, 1); st(a, 1, z, q); zero(z, q, 1); }
        }
    }
    private int si(int op, long raw) {
        long a = addr(f(raw, 28), 0, raw >>> 16 & 0xfff); int i = (int) (raw >>> 32) & 255, d = i >> 4, e = i & 15;
        switch (op) {
            case 0x90 -> stm(d, e, a, 4); case 0x98 -> lm(d, e, a, 4);
            case 0x91, 0x94, 0x95, 0x96, 0x97 -> byteOp(op & 15, a, i); case 0x92 -> st(a, 1, i, 0); case 0x93 -> { int v = (int) ld(a, 1); st(a, 1, 255, 0); set(v >> 7); }
            case 0x9A -> { for (int x = d; ; x = x + 1 & 15, a = wrap(a + 4)) { ar[x] = (int) ld(a, 4); if (x == e) break; } }
            case 0x9B -> { m.check(a, 4 * ((e - d & 15) + 1)); for (int x = d; ; x = x + 1 & 15, a = wrap(a + 4)) { st(a, 4, ar[x], 0); if (x == e) break; } }
            default -> { return system(raw); }
        }
        return DONE;
    }
    private void stm(int d, int e, long a, int n) { int c = (e - d & 15) + 1; m.check(a, c * n); for (int i = 0; i < c; i++) { int x = d + i & 15; st(wrap(a + i * n), n, r[x], n == 8 ? ng(x) : nw(x)); } }
    private void lm(int d, int e, long a, int n) { int c = (e - d & 15) + 1; long[] v = new long[c]; int[] k = new int[c]; for (int i = 0; i < c; i++) { long q = wrap(a + i * n); v[i] = ld(q, n); k[i] = nd(q, n); } for (int i = 0; i < c; i++) { int x = d + i & 15; if (n == 8) sg(x, v[i], k[i]); else sw(x, (int) v[i], k[i]); } }
    private int rs(int op, long raw) {
        int d = f(raw, 36), e = f(raw, 32); if (op == 0xB1) return system(raw);
        switch (op) { case 0xBA, 0xBB -> swap(op == 0xBB, 4, d, e, addr(f(raw, 28), 0, raw >>> 16 & 0xfff)); case 0xBD, 0xBE, 0xBF -> masked(op, d, e, addr(f(raw, 28), 0, raw >>> 16 & 0xfff), false); default -> { return system(raw); } }
        return DONE;
    }
    private void swap(boolean two, int n, int d, int e, long a) {
        if ((a & (two ? 2 * n : n) - 1) != 0 || two && ((d | e) & 1) != 0) throw Fault.check(6, pc);
        long v = ld(a, n), z = two ? ld(a + n, n) : 0; int k = nd(a, n), j = two ? nd(a + n, n) : 0; m.check(a, two ? 2 * n : n); long mk = Nodes.mask(n); boolean same = (r[d] & mk) == (v & mk) && (!two || (r[d + 1] & mk) == (z & mk)); int nd = n == 8 ? ng(d) : nw(d); long od = r[d] & mk;
        if (same) { st(a, n, r[e], n == 8 ? ng(e) : nw(e)); if (two) st(a + n, n, r[e + 1], n == 8 ? ng(e + 1) : nw(e + 1)); } else if (n == 8) { sg(d, v, k); if (two) sg(d + 1, z, j); } else { sw(d, (int) v, k); if (two) sw(d + 1, (int) z, j); }
        cc = same ? 0 : 1; ck = two ? NOTHING : EQUAL; ca = od; cna = nd; cb = v; cnb = k; cw = n;
    }
    /** CLM STCM ICM and those for the left half: the bytes of the register under the mask */
    private void masked(int op, int d, int mask, long a, boolean left) {
        int s0 = left ? 56 : 24, n = Integer.bitCount(mask); long reg = r[d]; int k = t == null || rn[d] == 0 ? 0 : left ? t.part(ng(d), 4, 4) : nw(d); boolean run = mask == 15 || mask == 7 || mask == 3 || mask == 1 || mask == 12 || mask == 14 || mask == 6 || mask == 8 || mask == 4 || mask == 2; int low = mask == 0 ? 0 : Integer.numberOfTrailingZeros(mask);
        if (op == 0xBE) { if (n == 0) return; m.check(a, n); if (run) { st(a, n, reg >>> (left ? 32 : 0) + 8 * low, k == 0 ? 0 : t.part(k, low, n)); return; } int j = 0; for (int i = 0; i < 4; i++) if ((mask & 8 >> i) != 0) st(wrap(a + j++), 1, reg >>> s0 - 8 * i, 0); return; }
        long mem = 0, own = 0; if (n > 0) mem = ld(a, n); int q = n == 0 ? 0 : nd(a, n); for (int i = 0; i < 4; i++) if ((mask & 8 >> i) != 0) own = own << 8 | reg >>> s0 - 8 * i & 255;
        if (op == 0xBD) { compare(own, run && k != 0 ? t.part(k, low, n) : 0, mem, q, Math.max(n, 1), false); return; }
        long v = reg; int j = 0; for (int i = 0; i < 4; i++) if ((mask & 8 >> i) != 0) { int s = s0 - 8 * i; v = v & ~(255L << s) | (mem >>> 8 * (n - 1 - j++) & 255) << s; }
        if (left) { int o = ng(d); sg(d, v, t == null || !run || n == 0 ? n == 0 ? o : 0 : t.join(o, reg, q, mem, 4 + low, n, 8)); } else if (n > 0) sw(d, (int) v, t == null || !run ? 0 : t.join(k, reg & 0xffffffffL, q, mem, low, n, 4));
        if (n == 0) set(0); else { int s = 64 - 8 * n; compare(mem << s >> s, q, 0, 0, n, true); }
    }

    private void ri5(long raw) {
        int d = f(raw, 36), op = f(raw, 32), s = 48 - 16 * (op & 3); long i = raw >>> 16 & 0xffff;
        if (op >= 12) { sg(d, i << s, 0); return; } boolean lowHalf = s < 32;
        if (op < 4) { if (lowHalf) { int k = nw(d); sw(d, (int) (r[d] & ~(0xffffL << s) | i << s), k == 0 ? 0 : t.join(k, r[d] & 0xffffffffL, 0, i, s / 8, 2, 4)); } else { int k = ng(d); sg(d, r[d] & ~(0xffffL << s) | i << s, k == 0 ? 0 : t.join(k, r[d], 0, i, s / 8, 2, 8)); } return; }
        boolean and = op < 8; long im = and ? i << s | ~(0xffffL << s) : i << s, v = and ? r[d] & im : r[d] | im;
        if (lowHalf) { int k = nw(d), q = k == 0 ? 0 : t.bin(and ? Nodes.AND : Nodes.OR, k, r[d], 0, im & 0xffffffffL, v, 4); boolean g = rw[d] == 8; int h = g ? rn[d] : 0; if (h != 0) { sg(d, v, t.bin(and ? Nodes.AND : Nodes.OR, h, r[d], 0, im, v, 8)); q = rn[d]; } else sw(d, (int) v, q); part(v >>> s & 0xffff, h != 0 ? t.part(q, s / 8, 2) : q == 0 ? 0 : t.part(q, s / 8, 2)); }
        else { int k = ng(d); int q = k == 0 ? 0 : t.bin(and ? Nodes.AND : Nodes.OR, k, r[d], 0, im, v, 8); sg(d, v, q); part(v >>> s & 0xffff, q == 0 ? 0 : t.part(q, s / 8, 2)); }
    }
    private void part(long v, int k) { zero(v, k, 2); }
    private void ri7(long raw) {
        int d = f(raw, 36), op = f(raw, 32); short i = (short) (raw >>> 16); long to = wrap(ia + 2L * i);
        switch (op) {
            case 0, 1, 2, 3 -> { int s = op == 0 ? 16 : op == 1 ? 0 : op == 2 ? 48 : 32; int k = t == null || rn[d] == 0 ? 0 : s < 32 ? t.part(nw(d), s / 8, 2) : t.part(ng(d), s / 8, 2); bits(r[d] >>> s & 0xffff, i & 0xffff, k, 2, true); }
            case 4 -> onCode(d, to);
            case 5 -> { linked(d); next = to; }
            case 6 -> { a32(false, d, -1); int v = w(d); go(v != 0, to, SIGNED, v, nw(d), 0, 0, 4, v == 0 ? 0 : v < 0 ? 1 : 2, 7); }
            case 7 -> { a32(true, d, -1); long v = r[d]; go(v != 0, to, SIGNED, v, ng(d), 0, 0, 8, v == 0 ? 0 : v < 0 ? 1 : 2, 7); }
            case 8 -> sw(d, i, 0); case 9 -> sg(d, i, 0);
            case 10 -> a32(ADD, d, w(d), nw(d), i, 0); case 11 -> a64(ADD, d, r[d], ng(d), i, 0);
            case 12 -> a32(MUL, d, w(d), nw(d), i, 0); case 13 -> a64(MUL, d, r[d], ng(d), i, 0);
            case 14 -> a32(CMP, d, w(d), nw(d), i, 0); default -> a64(CMP, d, r[d], ng(d), i, 0);
        }
    }
    private int c0(int op, long raw) {
        int d = f(raw, 36), x = f(raw, 32), i = (int) raw; long to = wrap(ia + 2L * i), u = i & 0xffffffffL;
        switch (op << 4 | x) {
            case 0xC00: if (mode == 64) sg(d, to, 0); else sw(d, (int) to, 0); break;
            case 0xC01: sg(d, i, 0); break; case 0xC04: onCode(d, to); break; case 0xC05: linked(d); next = to; break;
            case 0xC06: { long v = r[d] ^ u << 32; int k = ng(d); sg(d, v, k == 0 ? 0 : t.bin(Nodes.XOR, k, r[d], 0, u << 32, v, 8)); zero(v >>> 32, k == 0 ? 0 : t.part(rn[d], 4, 4), 4); break; }
            case 0xC07: a32(XOR, d, w(d), nw(d), i, 0); break;
            case 0xC08: high(d, i, 0); break; case 0xC09: sw(d, i, 0); break;
            case 0xC0A: { long im = u << 32 | 0xffffffffL, v = r[d] & im; int k = ng(d); sg(d, v, k == 0 ? 0 : t.bin(Nodes.AND, k, 0, 0, im, v, 8)); zero(v >>> 32, k == 0 ? 0 : t.part(rn[d], 4, 4), 4); break; }
            case 0xC0B: if (rw[d] == 8 && rn[d] != 0) { long im = u | 0xffffffff00000000L, v = r[d] & im; sg(d, v, t.bin(Nodes.AND, rn[d], 0, 0, im, v, 8)); zero(v & 0xffffffffL, t.part(rn[d], 0, 4), 4); } else a32(AND, d, w(d), nw(d), i, 0); break;
            case 0xC0C: { long im = u << 32, v = r[d] | im; int k = ng(d); sg(d, v, k == 0 ? 0 : t.bin(Nodes.OR, k, 0, 0, im, v, 8)); zero(v >>> 32, k == 0 ? 0 : t.part(rn[d], 4, 4), 4); break; }
            case 0xC0D: if (rw[d] == 8 && rn[d] != 0) { long v = r[d] | u; sg(d, v, t.bin(Nodes.OR, rn[d], 0, 0, u, v, 8)); zero(v & 0xffffffffL, t.part(rn[d], 0, 4), 4); } else a32(OR, d, w(d), nw(d), i, 0); break;
            case 0xC0E: sg(d, u << 32, 0); break; case 0xC0F: sg(d, u, 0); break;
            case 0xC20: a64(MUL, d, r[d], ng(d), i, 0); break; case 0xC21: a32(MUL, d, w(d), nw(d), i, 0); break;
            case 0xC24: a64(SUBL, d, r[d], ng(d), u, 0); break; case 0xC25: a32(SUBL, d, w(d), nw(d), i, 0); break; case 0xC28: a64(ADD, d, r[d], ng(d), i, 0); break; case 0xC29: a32(ADD, d, w(d), nw(d), i, 0); break;
            case 0xC2A: a64(ADDL, d, r[d], ng(d), u, 0); break; case 0xC2B: a32(ADDL, d, w(d), nw(d), i, 0); break; case 0xC2C: a64(CMP, d, r[d], ng(d), i, 0); break; case 0xC2D: a32(CMP, d, w(d), nw(d), i, 0); break; case 0xC2E: a64(CMPL, d, r[d], ng(d), u, 0); break; case 0xC2F: a32(CMPL, d, w(d), nw(d), i, 0); break;
            case 0xC42: { long v = ld(to, 2); sw(d, (int) v, zx(nd(to, 2), v, 4)); break; } case 0xC44: { long v = (short) ld(to, 2); sg(d, v, sx(nd(to, 2), v, 8)); break; } case 0xC45: { long v = (short) ld(to, 2); sw(d, (int) v, sx(nd(to, 2), v, 4)); break; } case 0xC46: { long v = ld(to, 2); sg(d, v, zx(nd(to, 2), v, 8)); break; }
            case 0xC47: st(to, 2, r[d], t == null ? 0 : t.part(nw(d), 0, 2)); break; case 0xC48: sg(d, ld(to, 8), nd(to, 8)); break; case 0xC4B: st(to, 8, r[d], ng(d)); break; case 0xC4C: { long v = (int) ld(to, 4); sg(d, v, sx(nd(to, 4), v, 8)); break; } case 0xC4D: sw(d, (int) ld(to, 4), nd(to, 4)); break; case 0xC4E: { long v = ld(to, 4); sg(d, v, zx(nd(to, 4), v, 8)); break; } case 0xC4F: st(to, 4, r[d], nw(d)); break;
            case 0xC60: { return execute(to, d); } case 0xC62: break;
            case 0xC64: { long v = (short) ld(to, 2); a64(CMP, d, r[d], ng(d), v, sx(nd(to, 2), v, 8)); break; } case 0xC65: { long v = (short) ld(to, 2); a32(CMP, d, w(d), nw(d), (int) v, sx(nd(to, 2), v, 4)); break; } case 0xC66: { long v = ld(to, 2); a64(CMPL, d, r[d], ng(d), v, zx(nd(to, 2), v, 8)); break; } case 0xC67: { long v = ld(to, 2); a32(CMPL, d, w(d), nw(d), (int) v, zx(nd(to, 2), v, 4)); break; }
            case 0xC68: a64(CMP, d, r[d], ng(d), ld(to, 8), nd(to, 8)); break; case 0xC6A: a64(CMPL, d, r[d], ng(d), ld(to, 8), nd(to, 8)); break; case 0xC6C: { long v = (int) ld(to, 4); a64(CMP, d, r[d], ng(d), v, sx(nd(to, 4), v, 8)); break; } case 0xC6D: a32(CMP, d, w(d), nw(d), (int) ld(to, 4), nd(to, 4)); break; case 0xC6E: { long v = ld(to, 4); a64(CMPL, d, r[d], ng(d), v, zx(nd(to, 4), v, 8)); break; } case 0xC6F: a32(CMPL, d, w(d), nw(d), (int) ld(to, 4), nd(to, 4)); break;
            case 0xC84, 0xC85: { int n = x == 4 ? 4 : 8; long a = addr(f(raw, 28), 0, raw >>> 16 & 0xfff), b = addr(f(raw, 12), 0, raw & 0xfff), v = ld(a, n), z = ld(b, n); int k = m.node(a, n), j = m.node(b, n); even(d); if (n == 8) { sg(d, v, k); sg(d + 1, z, j); } else { sw(d, (int) v, k); sw(d + 1, (int) z, j); } set(0); break; }
            case 0xCC6: { int v = (int) (r[d] >>> 32) - 1; high(d, v, 0); if (v != 0) next = to; break; }
            case 0xCC8: { int a = (int) (r[d] >>> 32), v = a + i; high(d, v, 0); if (((a ^ v) & (i ^ v)) < 0) overflow(); else set(v == 0 ? 0 : v < 0 ? 1 : 2); break; }
            case 0xCCA, 0xCCB: { long a = r[d] >>> 32, v = a + u; high(d, (int) v, 0); if (x == 10) set(((int) v != 0 ? 1 : 0) + (v >>> 32 != 0 ? 2 : 0)); break; }
            case 0xCCD: compare((int) (r[d] >>> 32), rn[d] == 0 ? 0 : t.part(ng(d), 4, 4), i, 0, 4, true); break; case 0xCCF: compare(r[d] >>> 32, rn[d] == 0 ? 0 : t.part(ng(d), 4, 4), u, 0, 4, false); break;
            default: if (op == 0xC5 || op == 0xC7) break; return system(raw);
        }
        return DONE;
    }
    private int b2(long raw) {
        int op = (int) (raw >>> 32) & 255, d = f(raw, 20), e = f(raw, 16);
        switch (op) {
            case 0x22 -> { int v = r(d, cc << 4 | pm); sw(d, v, 0); if (t != null && ck != NOTHING && (cna != 0 || cnb != 0)) sw(d, v, t.other(cna, cnb, v & 0xffffffffL, 4)); }
            case 0x41 -> cksm(d, e);
            case 0x4D -> ar[d] = ar[e]; case 0x4E -> ar[d] = w(e); case 0x4F -> sw(d, ar[e], 0);
            case 0x52 -> a32(MUL, d, w(d), nw(d), w(e), nw(e));
            case 0x55 -> mvst(d, e); case 0x5D -> clst(d, e); case 0x5E -> srst(d, e, 1);
            case 0x99 -> { fpc = fpc & ~3 | (int) addr(f(raw, 28), 0, raw >>> 16 & 0xfff) & 3; } case 0xB8 -> { fpc = fpc & ~7 | (int) addr(f(raw, 28), 0, raw >>> 16 & 0xfff) & 7; }
            case 0x9C -> st(addr(f(raw, 28), 0, raw >>> 16 & 0xfff), 4, fpc, 0); case 0x9D -> fpc = (int) ld(addr(f(raw, 28), 0, raw >>> 16 & 0xfff), 4);
            default -> { return system(raw); }
        }
        return DONE;
    }
    private int r(int d, int left) { return left << 24 | w(d) & 0xffffff; }
    private long left(int x) { return r[x] >>> 32; }
    private int nl(int x) { return rn[x] == 0 ? 0 : t.part(ng(x), 4, 4); }

    private int b9(long raw) {
        int op = (int) (raw >>> 32) & 255, d = f(raw, 20), e = f(raw, 16), g = f(raw, 28), h = f(raw, 24); if (op < 0x60) return b9a(op, d, e, raw); if (op < 0xC0) return b9b(op, d, e, g, h, raw); return b9c(op, d, e, g, h, raw);
    }
    private int b9a(int op, int d, int e, long raw) {
        switch (op) {
            case 0x00, 0x10 -> { long v = op == 0 ? r[e] : w(e); int k = op == 0 ? ng(e) : sx(nw(e), v, 8); if (v == Long.MIN_VALUE) { sg(d, v, 0); overflow(); } else { if (v < 0 && k != 0) k = t.bin(Nodes.SUB, 0, 0, k, v, -v, 8); v = Math.abs(v); sg(d, v, k); compare(v, k, 0, 0, 8, true); } }
            case 0x01, 0x11 -> { long v = op == 1 ? r[e] : w(e); int k = op == 1 ? ng(e) : sx(nw(e), v, 8); if (v > 0) { if (k != 0) k = t.bin(Nodes.SUB, 0, 0, k, v, -v, 8); v = -v; } sg(d, v, k); compare(v, k, 0, 0, 8, true); }
            case 0x02 -> a64(TEST, d, 0, 0, r[e], ng(e)); case 0x03 -> a64(SUB, d, 0, 0, r[e], ng(e)); case 0x04 -> sg(d, r[e], ng(e));
            case 0x06 -> { long v = (byte) r[e]; sg(d, v, rn[e] == 0 ? 0 : sx(t.part(nw(e), 0, 1), v, 8)); } case 0x07 -> { long v = (short) r[e]; sg(d, v, rn[e] == 0 ? 0 : sx(t.part(nw(e), 0, 2), v, 8)); }
            case 0x08 -> a64(ADD, d, r[d], ng(d), r[e], ng(e)); case 0x09 -> a64(SUB, d, r[d], ng(d), r[e], ng(e)); case 0x0A -> a64(ADDL, d, r[d], ng(d), r[e], ng(e)); case 0x0B -> a64(SUBL, d, r[d], ng(d), r[e], ng(e));
            case 0x0C -> a64(MUL, d, r[d], ng(d), r[e], ng(e)); case 0x0D -> divg(d, r[e], ng(e)); case 0x0F -> { long v = Long.reverseBytes(r[e]); sg(d, v, rn[e] == 0 ? 0 : t.other(ng(e), 0, v, 8)); }
            case 0x12 -> a64(TEST, d, 0, 0, w(e), sx(nw(e), w(e), 8)); case 0x13 -> a64(SUB, d, 0, 0, w(e), sx(nw(e), w(e), 8)); case 0x14 -> sg(d, w(e), sx(nw(e), w(e), 8));
            case 0x16 -> { long v = r[e] & 0xffffffffL; sg(d, v, zx(nw(e), v, 8)); } case 0x17 -> { long v = r[e] & 0x7fffffffL; int k = nw(e); if (k != 0) k = t.bin(Nodes.AND, k, 0, 0, 0x7fffffffL, v, 4); sg(d, v, zx(k, v, 8)); }
            case 0x18 -> a64(ADD, d, r[d], ng(d), w(e), sx(nw(e), w(e), 8)); case 0x19 -> a64(SUB, d, r[d], ng(d), w(e), sx(nw(e), w(e), 8)); case 0x1A -> { long v = r[e] & 0xffffffffL; a64(ADDL, d, r[d], ng(d), v, zx(nw(e), v, 8)); } case 0x1B -> { long v = r[e] & 0xffffffffL; a64(SUBL, d, r[d], ng(d), v, zx(nw(e), v, 8)); }
            case 0x1C -> a64(MUL, d, r[d], ng(d), w(e), sx(nw(e), w(e), 8)); case 0x1D -> divg(d, w(e), sx(nw(e), w(e), 8)); case 0x1F -> { int v = Integer.reverseBytes(w(e)); sw(d, v, rn[e] == 0 ? 0 : t.other(nw(e), 0, v & 0xffffffffL, 4)); }
            case 0x20 -> a64(CMP, d, r[d], ng(d), r[e], ng(e)); case 0x21 -> a64(CMPL, d, r[d], ng(d), r[e], ng(e)); case 0x26 -> { int v = (byte) r[e]; sw(d, v, rn[e] == 0 ? 0 : sx(t.part(nw(e), 0, 1), v, 4)); } case 0x27 -> { int v = (short) r[e]; sw(d, v, rn[e] == 0 ? 0 : sx(t.part(nw(e), 0, 2), v, 4)); }
            case 0x30 -> a64(CMP, d, r[d], ng(d), w(e), sx(nw(e), w(e), 8)); case 0x31 -> { long v = r[e] & 0xffffffffL; a64(CMPL, d, r[d], ng(d), v, zx(nw(e), v, 8)); }
            case 0x46 -> { long to = wrap(r[e]); a32(true, d, -1); long v = r[d]; if (e != 0) go(v != 0, to, SIGNED, v, ng(d), 0, 0, 8, v == 0 ? 0 : v < 0 ? 1 : 2, 7); }
            default -> { if (op >= 0x41 && op <= 0x5B) { fp.b9(op, d, e, raw); return DONE; } return system(raw); }
        }
        return DONE;
    }
    private void not32(int op, int d, int a, int na, int b, int nb) { int v = op == 0 ? ~(a & b) : op == 1 ? a | ~b : op == 2 ? ~(a | b) : op == 3 ? ~(a ^ b) : a & ~b; int k = t == null ? 0 : t.other(na, nb, v & 0xffffffffL, 4); sw(d, v, k); zero(v, k, 4); }
    private void not64(int op, int d, long a, int na, long b, int nb) { long v = op == 0 ? ~(a & b) : op == 1 ? a | ~b : op == 2 ? ~(a | b) : op == 3 ? ~(a ^ b) : a & ~b; int k = t == null ? 0 : t.other(na, nb, v, 8); sg(d, v, k); zero(v, k, 8); }
    private int b9b(int op, int d, int e, int g, int h, long raw) {
        switch (op) {
            case 0x60 -> trap(on(g, order(r[d], r[e], true))); case 0x61 -> trap(on(g, order(r[d], r[e], false))); case 0x72 -> trap(on(g, order(w(d), w(e), true))); case 0x73 -> trap(on(g, order(r[d] & 0xffffffffL, r[e] & 0xffffffffL, false)));
            case 0x64, 0x65, 0x66, 0x67 -> not64(op - 0x64, d, r[e], ng(e), r[g], ng(g)); case 0x74, 0x75, 0x76, 0x77 -> not32(op - 0x74, d, w(e), nw(e), w(g), nw(g));
            case 0x80 -> a64(AND, d, r[d], ng(d), r[e], ng(e)); case 0x81 -> a64(OR, d, r[d], ng(d), r[e], ng(e)); case 0x82 -> a64(XOR, d, r[d], ng(d), r[e], ng(e));
            case 0x83 -> { long v = r[e]; int n = Long.numberOfLeadingZeros(v); even(d); int k = ng(e); sg(d, n, k == 0 ? 0 : t.other(k, 0, n, 8)); sg(d + 1, v & ~Long.highestOneBit(v), 0); set(v == 0 ? 0 : 2); }
            case 0x84 -> { long v = r[e] & 255; sg(d, v, rn[e] == 0 ? 0 : zx(t.part(nw(e), 0, 1), v, 8)); } case 0x85 -> { long v = r[e] & 0xffff; sg(d, v, rn[e] == 0 ? 0 : zx(t.part(nw(e), 0, 2), v, 8)); }
            case 0x86 -> mulg(d, r[d + 1 & 15], ng(d + 1 & 15), r[e], ng(e), false); case 0x87 -> divlg(d, r[e], ng(e)); case 0x88 -> c64(ADDL, d, r[e], ng(e)); case 0x89 -> c64(SUBL, d, r[e], ng(e));
            case 0x90, 0x91, 0x92, 0x93 -> trxx(op, d, e, (g & 1) != 0);
            case 0x94 -> { int v = w(e) & 255; sw(d, v, rn[e] == 0 ? 0 : zx(t.part(nw(e), 0, 1), v, 4)); } case 0x95 -> { int v = w(e) & 0xffff; sw(d, v, rn[e] == 0 ? 0 : zx(t.part(nw(e), 0, 2), v, 4)); }
            case 0x96 -> mull(d, w(e), nw(e)); case 0x97 -> divl(d, w(e), nw(e)); case 0x98 -> c32(ADDL, d, w(e), nw(e)); case 0x99 -> c32(SUBL, d, w(e), nw(e));
            case 0xBE -> srst(d, e, 2);
            default -> { return system(raw); }
        }
        return DONE;
    }
    private int b9c(int op, int d, int e, int g, int h, long raw) {
        switch (op) {
            case 0xC0 -> { int s = on(h, cc) ? e : g; high(d, (int) (r[s] >>> 32), nl(s)); }
            case 0xC8, 0xC9, 0xD8, 0xD9 -> { int a = (int) (r[e] >>> 32), b = op < 0xD0 ? (int) (r[g] >>> 32) : w(g); boolean add = (op & 1) == 0; int v = add ? a + b : a - b; high(d, v, 0); if ((add ? (a ^ v) & (b ^ v) : (a ^ b) & (a ^ v)) < 0) overflow(); else set(v == 0 ? 0 : v < 0 ? 1 : 2); }
            case 0xCA, 0xCB, 0xDA, 0xDB -> { long a = left(e), b = op < 0xD0 ? left(g) : r[g] & 0xffffffffL; boolean add = (op & 1) == 0; long v = add ? a + b : a - b; high(d, (int) v, 0); set(((int) v != 0 ? 1 : 0) + ((add ? v >>> 32 != 0 : v >= 0) ? 2 : 0)); }
            case 0xCD -> compare((int) left(d), nl(d), (int) left(e), nl(e), 4, true); case 0xCF -> compare(left(d), nl(d), left(e), nl(e), 4, false); case 0xDD -> compare((int) left(d), nl(d), w(e), nw(e), 4, true); case 0xDF -> compare(left(d), nl(d), r[e] & 0xffffffffL, nw(e), 4, false);
            case 0xE0 -> { if (on(g, cc)) high(d, (int) left(e), nl(e)); }
            case 0xE1 -> { long v = r[e]; long s; if ((g & 8) != 0) s = Long.bitCount(v); else { s = 0; for (int i = 56; i >= 0; i -= 8) s = s << 8 | Integer.bitCount((int) (v >>> i) & 255); } sg(d, s, rn[e] == 0 ? 0 : t.other(ng(e), 0, s, 8)); zero(s, rn[d], 8); }
            case 0xE2 -> { if (on(g, cc)) sg(d, r[e], ng(e)); } case 0xE3 -> { int s = on(h, cc) ? e : g; sg(d, r[s], ng(s)); } case 0xF0 -> { int s = on(h, cc) ? e : g; sw(d, w(s), nw(s)); } case 0xF2 -> { if (on(g, cc)) sw(d, w(e), nw(e)); }
            case 0xE4 -> a64(AND, d, r[e], ng(e), r[g], ng(g)); case 0xE5 -> not64(4, d, r[e], ng(e), r[g], ng(g)); case 0xE6 -> a64(OR, d, r[e], ng(e), r[g], ng(g)); case 0xE7 -> a64(XOR, d, r[e], ng(e), r[g], ng(g)); case 0xE8 -> a64(ADD, d, r[e], ng(e), r[g], ng(g)); case 0xE9 -> a64(SUB, d, r[e], ng(e), r[g], ng(g)); case 0xEA -> a64(ADDL, d, r[e], ng(e), r[g], ng(g)); case 0xEB -> a64(SUBL, d, r[e], ng(e), r[g], ng(g));
            case 0xEC -> mulg(d, r[e], ng(e), r[g], ng(g), true); case 0xED -> a64(MULC, d, r[e], ng(e), r[g], ng(g)); case 0xFD -> a32(MULC, d, w(e), nw(e), w(g), nw(g));
            case 0xF4 -> a32(AND, d, w(e), nw(e), w(g), nw(g)); case 0xF5 -> not32(4, d, w(e), nw(e), w(g), nw(g)); case 0xF6 -> a32(OR, d, w(e), nw(e), w(g), nw(g)); case 0xF7 -> a32(XOR, d, w(e), nw(e), w(g), nw(g)); case 0xF8 -> a32(ADD, d, w(e), nw(e), w(g), nw(g)); case 0xF9 -> a32(SUB, d, w(e), nw(e), w(g), nw(g)); case 0xFA -> a32(ADDL, d, w(e), nw(e), w(g), nw(g)); case 0xFB -> a32(SUBL, d, w(e), nw(e), w(g), nw(g));
            default -> { return system(raw); }
        }
        return DONE;
    }
    private static int order(long a, long b, boolean signed) { return a == b ? 0 : (signed ? a < b : Long.compareUnsigned(a, b) < 0) ? 1 : 2; }

    private void e3a(int op, long raw) {
        int d = f(raw, 36); long a = addr(f(raw, 28), f(raw, 32), d20(raw));
        switch (op) {
            case 0x02 -> a64(TEST, d, 0, 0, ld(a, 8), nd(a, 8)); case 0x04 -> { long v = ld(a, 8); sg(d, v, nd(a, 8)); } case 0x06 -> cvb(d, a, false); case 0x0E -> cvb(d, a, true); case 0x26 -> cvd(d, a, false); case 0x2E -> cvd(d, a, true);
            case 0x08 -> a64(ADD, d, r[d], ng(d), ld(a, 8), nd(a, 8)); case 0x09 -> a64(SUB, d, r[d], ng(d), ld(a, 8), nd(a, 8)); case 0x0A -> a64(ADDL, d, r[d], ng(d), ld(a, 8), nd(a, 8)); case 0x0B -> a64(SUBL, d, r[d], ng(d), ld(a, 8), nd(a, 8)); case 0x0C -> a64(MUL, d, r[d], ng(d), ld(a, 8), nd(a, 8)); case 0x0D -> { even(d); long v = ld(a, 8); divg(d, v, nd(a, 8)); }
            case 0x0F -> { long v = Long.reverseBytes(ld(a, 8)); int k = nd(a, 8); sg(d, v, k == 0 ? 0 : t.other(k, 0, v, 8)); } case 0x1E -> { int v = Integer.reverseBytes((int) ld(a, 4)); int k = nd(a, 4); sw(d, v, k == 0 ? 0 : t.other(k, 0, v & 0xffffffffL, 4)); } case 0x1F -> { int v = Short.reverseBytes((short) ld(a, 2)) & 0xffff; int o = nw(d), k = nd(a, 2); sw(d, w(d) & 0xffff0000 | v, t == null ? 0 : t.join(o, r[d], k == 0 ? 0 : t.other(k, 0, v, 2), v, 0, 2, 4)); }
            case 0x2F -> st(a, 8, Long.reverseBytes(r[d]), 0); case 0x3E -> st(a, 4, Integer.reverseBytes(w(d)), 0); case 0x3F -> st(a, 2, Short.reverseBytes((short) r[d]), 0);
            case 0x12 -> a32(TEST, d, 0, 0, (int) ld(a, 4), nd(a, 4)); case 0x14 -> { long v = (int) ld(a, 4); sg(d, v, sx(nd(a, 4), v, 8)); } case 0x15 -> { long v = (short) ld(a, 2); sg(d, v, sx(nd(a, 2), v, 8)); } case 0x16 -> { long v = ld(a, 4); sg(d, v, zx(nd(a, 4), v, 8)); } case 0x17 -> thirtyone(d, a);
            case 0x18 -> { long v = (int) ld(a, 4); a64(ADD, d, r[d], ng(d), v, sx(nd(a, 4), v, 8)); } case 0x19 -> { long v = (int) ld(a, 4); a64(SUB, d, r[d], ng(d), v, sx(nd(a, 4), v, 8)); } case 0x1A -> { long v = ld(a, 4); a64(ADDL, d, r[d], ng(d), v, zx(nd(a, 4), v, 8)); } case 0x1B -> { long v = ld(a, 4); a64(SUBL, d, r[d], ng(d), v, zx(nd(a, 4), v, 8)); } case 0x1C -> { long v = (int) ld(a, 4); a64(MUL, d, r[d], ng(d), v, sx(nd(a, 4), v, 8)); } case 0x1D -> { even(d); long v = (int) ld(a, 4); divg(d, v, sx(nd(a, 4), v, 8)); }
            case 0x20 -> a64(CMP, d, r[d], ng(d), ld(a, 8), nd(a, 8)); case 0x21 -> a64(CMPL, d, r[d], ng(d), ld(a, 8), nd(a, 8)); case 0x24 -> st(a, 8, r[d], ng(d)); case 0x2A -> { long v = ld(a, 8) & ~255L; int k = nd(a, 8); sg(d, v, k == 0 ? 0 : t.bin(Nodes.AND, k, 0, 0, ~255L, v, 8)); } case 0x3A -> { long v = ld(a, 4) & 0xffffff00L; int k = nd(a, 4); sg(d, v, k == 0 ? 0 : zx(t.bin(Nodes.AND, k, 0, 0, 0xffffff00L, v, 4), v, 8)); } case 0x3B -> { int v = (int) ld(a, 4) & ~255; int k = nd(a, 4); sw(d, v, k == 0 ? 0 : t.bin(Nodes.AND, k, 0, 0, 0xffffff00L, v, 4)); }
            case 0x30 -> { long v = (int) ld(a, 4); a64(CMP, d, r[d], ng(d), v, sx(nd(a, 4), v, 8)); } case 0x31 -> { long v = ld(a, 4); a64(CMPL, d, r[d], ng(d), v, zx(nd(a, 4), v, 8)); } case 0x32 -> { long v = (int) ld(a, 4); a64(TEST, d, 0, 0, v, sx(nd(a, 4), v, 8)); } case 0x34 -> { long v = (short) ld(a, 2); a64(CMP, d, r[d], ng(d), v, sx(nd(a, 2), v, 8)); } case 0x36 -> { }
            case 0x38 -> { long v = (short) ld(a, 2); a64(ADD, d, r[d], ng(d), v, sx(nd(a, 2), v, 8)); } case 0x39 -> { long v = (short) ld(a, 2); a64(SUB, d, r[d], ng(d), v, sx(nd(a, 2), v, 8)); } case 0x3C -> { long v = (short) ld(a, 2); a64(MUL, d, r[d], ng(d), v, sx(nd(a, 2), v, 8)); }
            default -> throw Fault.unknown("instruction E3.." + Integer.toHexString(op));
        }
    }
    private void thirtyone(int d, long a) { long v = ld(a, 4) & 0x7fffffffL; int k = nd(a, 4); if (k != 0) k = t.bin(Nodes.AND, k, 0, 0, 0x7fffffffL, v, 4); sg(d, v, zx(k, v, 8)); }
    private void e3b(int op, long raw) {
        int d = f(raw, 36); long a = addr(f(raw, 28), f(raw, 32), d20(raw));
        switch (op) {
            case 0x46 -> { a32(true, d, -1); long v = r[d]; go(v != 0, a, SIGNED, v, ng(d), 0, 0, 8, v == 0 ? 0 : v < 0 ? 1 : 2, 7); }
            case 0x47 -> { if (d != 0) { long to = wrap(ld(a, 8)); if (d == 15 && watch != null) watch.jump(pc, to, nd(a, 8)); onCode(d, to); } }
            case 0x50 -> st(a, 4, r[d], nw(d)); case 0x51 -> a32(MUL, d, w(d), nw(d), (int) ld(a, 4), nd(a, 4)); case 0x53 -> a32(MULC, d, w(d), nw(d), (int) ld(a, 4), nd(a, 4)); case 0x54 -> a32(AND, d, w(d), nw(d), (int) ld(a, 4), nd(a, 4)); case 0x55 -> a32(CMPL, d, w(d), nw(d), (int) ld(a, 4), nd(a, 4)); case 0x56 -> a32(OR, d, w(d), nw(d), (int) ld(a, 4), nd(a, 4)); case 0x57 -> a32(XOR, d, w(d), nw(d), (int) ld(a, 4), nd(a, 4));
            case 0x58 -> { int v = (int) ld(a, 4); sw(d, v, nd(a, 4)); } case 0x59 -> a32(CMP, d, w(d), nw(d), (int) ld(a, 4), nd(a, 4)); case 0x5A -> a32(ADD, d, w(d), nw(d), (int) ld(a, 4), nd(a, 4)); case 0x5B -> a32(SUB, d, w(d), nw(d), (int) ld(a, 4), nd(a, 4)); case 0x5C -> { even(d); int v = (int) ld(a, 4); mul(d, v, nd(a, 4)); } case 0x5E -> a32(ADDL, d, w(d), nw(d), (int) ld(a, 4), nd(a, 4)); case 0x5F -> a32(SUBL, d, w(d), nw(d), (int) ld(a, 4), nd(a, 4));
            case 0x70 -> st(a, 2, r[d], t == null ? 0 : t.part(nw(d), 0, 2)); case 0x71, 0x75 -> { int k = depends(0) ? origin(0) : 0; if (mode == 64) sg(d, a, k); else sw(d, (int) a, k); } case 0x72 -> st(a, 1, r[d], t == null ? 0 : t.part(nw(d), 0, 1)); case 0x73 -> { long v = ld(a, 1); insert(d, v, nd(a, 1)); }
            case 0x76 -> { int v = (byte) ld(a, 1); sw(d, v, sx(nd(a, 1), v, 4)); } case 0x77 -> { long v = (byte) ld(a, 1); sg(d, v, sx(nd(a, 1), v, 8)); }
            case 0x78 -> { int v = (short) ld(a, 2); sw(d, v, sx(nd(a, 2), v, 4)); } case 0x79 -> { int v = (short) ld(a, 2); a32(CMP, d, w(d), nw(d), v, sx(nd(a, 2), v, 4)); } case 0x7A -> { int v = (short) ld(a, 2); a32(ADD, d, w(d), nw(d), v, sx(nd(a, 2), v, 4)); } case 0x7B -> { int v = (short) ld(a, 2); a32(SUB, d, w(d), nw(d), v, sx(nd(a, 2), v, 4)); } case 0x7C -> { int v = (short) ld(a, 2); a32(MUL, d, w(d), nw(d), v, sx(nd(a, 2), v, 4)); }
            default -> throw Fault.unknown("instruction E3.." + Integer.toHexString(op));
        }
    }
    private void e3c(int op, long raw) {
        int d = f(raw, 36); long a = addr(f(raw, 28), f(raw, 32), d20(raw));
        switch (op) {
            case 0x80 -> a64(AND, d, r[d], ng(d), ld(a, 8), nd(a, 8)); case 0x81 -> a64(OR, d, r[d], ng(d), ld(a, 8), nd(a, 8)); case 0x82 -> a64(XOR, d, r[d], ng(d), ld(a, 8), nd(a, 8)); case 0x83 -> a64(MULC, d, r[d], ng(d), ld(a, 8), nd(a, 8)); case 0x84 -> { even(d); long v = ld(a, 8); mulg(d, r[d + 1], ng(d + 1), v, nd(a, 8), true); }
            case 0x85 -> { long v = ld(a, 8); int k = nd(a, 8); sg(d, v, k); trap(v == 0); } case 0x9F -> { int v = (int) ld(a, 4); sw(d, v, nd(a, 4)); trap(v == 0); } case 0x9C -> { thirtyone(d, a); trap(r[d] == 0); } case 0x9D -> { long v = ld(a, 4); sg(d, v, zx(nd(a, 4), v, 8)); trap(v == 0); } case 0xC8 -> { int v = (int) ld(a, 4); high(d, v, nd(a, 4)); trap(v == 0); }
            case 0x86 -> { even(d); long v = ld(a, 8); mulg(d, r[d + 1], ng(d + 1), v, nd(a, 8), false); } case 0x87 -> { even(d); long v = ld(a, 8); divlg(d, v, nd(a, 8)); } case 0x88 -> c64(ADDL, d, ld(a, 8), nd(a, 8)); case 0x89 -> c64(SUBL, d, ld(a, 8), nd(a, 8));
            case 0x8E -> { even(d); if ((a & 15) != 0) throw Fault.check(6, pc); st(a, 8, r[d], ng(d)); st(a + 8, 8, r[d + 1], ng(d + 1)); } case 0x8F -> { even(d); if ((a & 15) != 0) throw Fault.check(6, pc); long v = ld(a, 8), z = ld(a + 8, 8); int k = nd(a, 8), j = nd(a + 8, 8); sg(d, v, k); sg(d + 1, z, j); }
            case 0x90 -> { long v = ld(a, 1); sg(d, v, zx(nd(a, 1), v, 8)); } case 0x91 -> { long v = ld(a, 2); sg(d, v, zx(nd(a, 2), v, 8)); } case 0x94 -> { int v = (int) ld(a, 1); sw(d, v, zx(nd(a, 1), v, 4)); } case 0x95 -> { int v = (int) ld(a, 2); sw(d, v, zx(nd(a, 2), v, 4)); }
            case 0x96 -> { even(d); int v = (int) ld(a, 4); mull(d, v, nd(a, 4)); } case 0x97 -> { even(d); int v = (int) ld(a, 4); divl(d, v, nd(a, 4)); } case 0x98 -> c32(ADDL, d, (int) ld(a, 4), nd(a, 4)); case 0x99 -> c32(SUBL, d, (int) ld(a, 4), nd(a, 4));
            case 0xC0 -> { int v = (byte) ld(a, 1); high(d, v, sx(nd(a, 1), v, 4)); } case 0xC2 -> { int v = (int) ld(a, 1); high(d, v, zx(nd(a, 1), v, 4)); } case 0xC4 -> { int v = (short) ld(a, 2); high(d, v, sx(nd(a, 2), v, 4)); } case 0xC6 -> { int v = (int) ld(a, 2); high(d, v, zx(nd(a, 2), v, 4)); } case 0xCA -> { int v = (int) ld(a, 4); high(d, v, nd(a, 4)); }
            case 0xC3 -> st(a, 1, left(d), t == null ? 0 : t.part(nl(d), 0, 1)); case 0xC7 -> st(a, 2, left(d), t == null ? 0 : t.part(nl(d), 0, 2)); case 0xCB -> st(a, 4, left(d), nl(d)); case 0xCD -> { int v = (int) ld(a, 4); compare((int) left(d), nl(d), v, nd(a, 4), 4, true); } case 0xCF -> { long v = ld(a, 4); compare(left(d), nl(d), v, nd(a, 4), 4, false); }
            default -> throw Fault.unknown("instruction E3.." + Integer.toHexString(op));
        }
    }
    private void eba(int op, long raw) {
        int d = f(raw, 36), e = f(raw, 32), b = f(raw, 28); long i = d20(raw);
        switch (op) {
            case 0x0A, 0x0B, 0x0C, 0x0D -> { int o = op == 0x0A ? 0x8A : op == 0x0B ? 0x8B : op == 0x0C ? 0x88 : 0x89; shift64(o, d, r[e], ng(e), (b == 0 ? 0 : r[b]) + i); }
            case 0x1C -> { int s = (int) ((b == 0 ? 0 : r[b]) + i) & 63; long v = Long.rotateLeft(r[e], s); sg(d, v, rn[e] == 0 ? 0 : t.un(Nodes.ROT, ng(e), s, v, 8)); } case 0x1D -> { int s = (int) ((b == 0 ? 0 : r[b]) + i) & 31; int v = Integer.rotateLeft(w(e), s); sw(d, v, rn[e] == 0 ? 0 : t.un(Nodes.ROT, nw(e), s, v & 0xffffffffL, 4)); }
            case 0x44, 0x45 -> index(op == 0x45, true, d, e, addr(b, 0, i));
            case 0x4C -> sg(d, 0, 0);
            default -> {
                long a = addr(b, 0, i);
                switch (op) {
                    case 0x04 -> lm(d, e, a, 8); case 0x24 -> stm(d, e, a, 8);
                    case 0x26 -> { int c = (e - d & 15) + 1; m.check(a, 4 * c); for (int j = 0; j < c; j++) st(wrap(a + 4 * j), 4, left(d + j & 15), nl(d + j & 15)); }
                    case 0x14 -> swap(false, 4, d, e, a); case 0x30 -> swap(false, 8, d, e, a); case 0x31 -> swap(true, 4, d, e, a); case 0x3E -> swap(true, 8, d, e, a);
                    case 0x20 -> masked(0xBD, d, e, a, true); case 0x21 -> masked(0xBD, d, e, a, false); case 0x2C -> masked(0xBE, d, e, a, true); case 0x2D -> masked(0xBE, d, e, a, false);
                    case 0x23 -> trap(on(e, order(r[d] & 0xffffffffL, ld(a, 4), false))); case 0x2B -> trap(on(e, order(r[d], ld(a, 8), false)));
                    case 0x51, 0x54, 0x55, 0x56, 0x57 -> byteOp(op & 15, a, (int) (raw >>> 32) & 255); case 0x52 -> st(a, 1, raw >>> 32 & 255, 0);
                    default -> throw Fault.unknown("instruction EB.." + Integer.toHexString(op));
                }
            }
        }
    }
    private void ebb(int op, long raw) {
        int d = f(raw, 36), e = f(raw, 32), b = f(raw, 28); long i = d20(raw);
        if (op >= 0xDC && op <= 0xDF) { int o = op == 0xDC ? 0x8A : op == 0xDD ? 0x8B : op == 0xDE ? 0x88 : 0x89; shift32(o, d, w(e), nw(e), (b == 0 ? 0 : r[b]) + i); return; }
        long a = addr(b, 0, i);
        switch (op) {
            case 0x6A -> { int o = (int) ld(a, 4), y = (byte) (raw >>> 32), v = o + y, k = nd(a, 4); if (k != 0) k = t.bin(Nodes.ADD, k, o, 0, y, v, 4); st(a, 4, v, k); if (((o ^ v) & (y ^ v)) < 0) overflow(); else compare(v, k, 0, 0, 4, true); }
            case 0x7A -> { long o = ld(a, 8), y = (byte) (raw >>> 32), v = o + y; int k = nd(a, 8); if (k != 0) k = t.bin(Nodes.ADD, k, o, 0, y, v, 8); st(a, 8, v, k); if (((o ^ v) & (y ^ v)) < 0) overflow(); else compare(v, k, 0, 0, 8, true); }
            case 0x6E -> { long o = ld(a, 4), y = (byte) (raw >>> 32) & 0xffffffffL, v = o + y; int k = nd(a, 4); if (k != 0) k = t.bin(Nodes.ADD, k, o, 0, y, v, 4); st(a, 4, v, k); cc = ((int) v != 0 ? 1 : 0) + (v >>> 32 != 0 ? 2 : 0); carry(CARRY, o, k == 0 ? 0 : t.l[k], y, 0, 4); }
            case 0x7E -> { long o = ld(a, 8), y = (byte) (raw >>> 32), v = o + y; int k = nd(a, 8); if (k != 0) k = t.bin(Nodes.ADD, k, o, 0, y, v, 8); st(a, 8, v, k); cc = (v != 0 ? 1 : 0) + (Long.compareUnsigned(v, o) < 0 ? 2 : 0); carry(CARRY, o, k == 0 ? 0 : t.l[k], y, 0, 8); }
            case 0x80 -> masked(0xBF, d, e, a, true); case 0x81 -> masked(0xBF, d, e, a, false); case 0x90 -> stm(d, e, a, 4); case 0x98 -> lm(d, e, a, 4);
            case 0x8E -> mvclu(d, e, a, b == 0 ? i : r[b] + i); case 0x8F -> clclu(d, e, a, b == 0 ? i : r[b] + i);
            case 0x96 -> { int c = (e - d & 15) + 1; long[] v = new long[c]; int[] k = new int[c]; for (int j = 0; j < c; j++) { v[j] = ld(wrap(a + 4 * j), 4); k[j] = nd(wrap(a + 4 * j), 4); } for (int j = 0; j < c; j++) high(d + j & 15, (int) v[j], k[j]); }
            case 0x9A -> { for (int x = d; ; x = x + 1 & 15, a = wrap(a + 4)) { ar[x] = (int) ld(a, 4); if (x == e) break; } } case 0x9B -> { for (int x = d; ; x = x + 1 & 15, a = wrap(a + 4)) { st(a, 4, ar[x], 0); if (x == e) break; } }
            case 0xC0 -> { byte[] x = m.bytes(a, d + 1); int c = (x[d] & 15) < 10 ? 1 : 0; for (int j = 0; j < 2 * d + 1; j++) if (((j & 1) == 0 ? x[j >> 1] >> 4 & 15 : x[j >> 1] & 15) > 9) { c |= 2; break; } set(c); }
            case 0xE0 -> { int v = (int) ld(a, 4); if (on(e, cc)) high(d, v, nd(a, 4)); } case 0xE1 -> { if (on(e, cc)) st(a, 4, left(d), nl(d)); }
            case 0xE2 -> { long v = ld(a, 8); if (on(e, cc)) sg(d, v, nd(a, 8)); } case 0xE3 -> { if (on(e, cc)) st(a, 8, r[d], ng(d)); } case 0xF2 -> { int v = (int) ld(a, 4); if (on(e, cc)) sw(d, v, nd(a, 4)); } case 0xF3 -> { if (on(e, cc)) st(a, 4, r[d], nw(d)); }
            case 0xE4, 0xE6, 0xE7, 0xE8, 0xEA -> { if ((a & 7) != 0) throw Fault.check(6, pc); long o = ld(a, 8), y = r[e]; int k = nd(a, 8), ny = ng(e); a64(op == 0xE4 ? AND : op == 0xE6 ? OR : op == 0xE7 ? XOR : op == 0xE8 ? ADD : ADDL, d, o, k, y, ny); long v = r[d]; st(a, 8, v, rn[d]); sg(d, o, k); }
            case 0xF4, 0xF6, 0xF7, 0xF8, 0xFA -> { if ((a & 3) != 0) throw Fault.check(6, pc); int o = (int) ld(a, 4), y = w(e), k = nd(a, 4), ny = nw(e); a32(op == 0xF4 ? AND : op == 0xF6 ? OR : op == 0xF7 ? XOR : op == 0xF8 ? ADD : ADDL, d, o, k, y, ny); long v = r[d]; st(a, 4, v, rn[d]); sw(d, o, k); }
            default -> throw Fault.unknown("instruction EB.." + Integer.toHexString(op));
        }
    }
    private void ec(long raw) {
        int op = (int) raw & 255, d = f(raw, 36), e = f(raw, 32), g = f(raw, 12); short i = (short) (raw >>> 16); long to = wrap(ia + 2L * i); long i8 = (byte) (raw >>> 8);
        switch (op) {
            case 0x42 -> { if (on(e, cc)) sw(d, i, 0); } case 0x46 -> { if (on(e, cc)) sg(d, i, 0); } case 0x4E -> { if (on(e, cc)) high(d, i, 0); }
            case 0x44, 0x45 -> index(op == 0x45, true, d, e, to);
            case 0x51, 0x54, 0x55, 0x56, 0x57, 0x59, 0x5D -> rotate(op, d, e, (int) (raw >>> 24) & 255, (int) (raw >>> 16) & 255, (int) (raw >>> 8) & 63);
            case 0x64 -> compared(r[d], ng(d), r[e], ng(e), 8, true, g, to); case 0x65 -> compared(r[d], ng(d), r[e], ng(e), 8, false, g, to); case 0x76 -> compared(w(d), nw(d), w(e), nw(e), 4, true, g, to); case 0x77 -> compared(r[d] & 0xffffffffL, nw(d), r[e] & 0xffffffffL, nw(e), 4, false, g, to);
            case 0x7C -> compared(r[d], ng(d), i8, 0, 8, true, e, to); case 0x7D -> compared(r[d], ng(d), i8 & 255, 0, 8, false, e, to); case 0x7E -> compared(w(d), nw(d), i8, 0, 4, true, e, to); case 0x7F -> compared(r[d] & 0xffffffffL, nw(d), i8 & 255, 0, 4, false, e, to);
            case 0xE4, 0xE5, 0xF6, 0xF7, 0xFC, 0xFD, 0xFE, 0xFF -> { long a = addr(f(raw, 28), 0, raw >>> 16 & 0xfff); switch (op) { case 0xE4 -> compared(r[d], ng(d), r[e], ng(e), 8, true, g, a); case 0xE5 -> compared(r[d], ng(d), r[e], ng(e), 8, false, g, a); case 0xF6 -> compared(w(d), nw(d), w(e), nw(e), 4, true, g, a); case 0xF7 -> compared(r[d] & 0xffffffffL, nw(d), r[e] & 0xffffffffL, nw(e), 4, false, g, a); case 0xFC -> compared(r[d], ng(d), i8, 0, 8, true, e, a); case 0xFD -> compared(r[d], ng(d), i8 & 255, 0, 8, false, e, a); case 0xFE -> compared(w(d), nw(d), i8, 0, 4, true, e, a); default -> compared(r[d] & 0xffffffffL, nw(d), i8 & 255, 0, 4, false, e, a); } }
            case 0x70 -> trap(on(g, order(r[d], i, true))); case 0x71 -> trap(on(g, order(r[d], i & 0xffff, false))); case 0x72 -> trap(on(g, order(w(d), i, true))); case 0x73 -> trap(on(g, order(r[d] & 0xffffffffL, i & 0xffff, false)));
            case 0xD8 -> a32(ADD, d, w(e), nw(e), i, 0); case 0xD9 -> a64(ADD, d, r[e], ng(e), i, 0); case 0xDA -> a32(ADDL, d, w(e), nw(e), i, 0); case 0xDB -> a64(ADDL, d, r[e], ng(e), i, 0);
            default -> throw Fault.unknown("instruction EC.." + Integer.toHexString(op));
        }
    }
    private static long range(int from, int to) { long a = -1L >>> from, b = -1L << 63 - to; return from <= to ? a & b : a | b; }
    private void rotate(int op, int d, int e, int i3, int i4, int s) {
        long x = Long.rotateLeft(r[e], s); int nx = rn[e] == 0 ? 0 : s == 0 ? ng(e) : t.un(Nodes.ROT, ng(e), s, x, 8);
        if (op == 0x51 || op == 0x5D) {
            int from = i3 & 31, to = i4 & 31; long hm = 0xffffffffL & (from <= to ? -1L >>> 32 + from & -1L << 31 - to : -1L >>> 32 + from | -1L << 31 - to); long mask = op == 0x5D ? hm << 32 : hm, keep = (i4 & 128) != 0 ? op == 0x5D ? 0xffffffffL : 0xffffffff00000000L : ~mask, v = r[d] & keep | x & mask;
            int k = nx == 0 && rn[d] == 0 ? 0 : t.bin(Nodes.OR, t.bin(Nodes.AND, ng(d), r[d], 0, keep, r[d] & keep, 8), r[d] & keep, t.bin(Nodes.AND, nx, x, 0, mask, x & mask, 8), x & mask, v, 8); sg(d, v, k); return;
        }
        long mask = range(i3 & 63, i4 & 63);
        if (op == 0x55 || op == 0x59) {
            boolean z = (i4 & 128) != 0; long v = z ? x & mask : r[d] & ~mask | x & mask; int k;
            if (z) k = nx == 0 ? 0 : t.bin(Nodes.AND, nx, x, 0, mask, v, 8); else k = nx == 0 && rn[d] == 0 ? 0 : t.bin(Nodes.OR, t.bin(Nodes.AND, ng(d), r[d], 0, ~mask, r[d] & ~mask, 8), r[d] & ~mask, t.bin(Nodes.AND, nx, x, 0, mask, x & mask, 8), x & mask, v, 8);
            sg(d, v, k); if (op == 0x55) compare(v, k, 0, 0, 8, true); return;
        }
        long a = r[d], sel = op == 0x54 ? a & x : op == 0x56 ? a | x : a ^ x, v = a & ~mask | sel & mask; int nd = ng(d), k = nx == 0 && nd == 0 ? 0 : t.other(nd, nx, v, 8), q = nx == 0 && nd == 0 ? 0 : t.bin(Nodes.AND, t.bin(op == 0x54 ? Nodes.AND : op == 0x56 ? Nodes.OR : Nodes.XOR, nd, a, nx, x, sel, 8), sel, 0, mask, sel & mask, 8);
        if ((i3 & 128) == 0) sg(d, v, k); zero(sel & mask, q, 8);
    }
    private int e5(long raw) {
        int op = (int) (raw >>> 32) & 255; long a = addr(f(raw, 28), 0, raw >>> 16 & 0xfff); short i = (short) raw;
        switch (op) {
            case 0x44 -> st(a, 2, i, 0); case 0x48 -> st(a, 8, i, 0); case 0x4C -> st(a, 4, i, 0);
            case 0x54 -> { long v = (short) ld(a, 2); compare(v, nd(a, 2), i, 0, 2, true); } case 0x55 -> { long v = ld(a, 2); compare(v, nd(a, 2), i & 0xffff, 0, 2, false); }
            case 0x58 -> { long v = ld(a, 8); compare(v, nd(a, 8), i, 0, 8, true); } case 0x59 -> { long v = ld(a, 8); compare(v, nd(a, 8), i & 0xffff, 0, 8, false); } case 0x5C -> { long v = (int) ld(a, 4); compare(v, nd(a, 4), i, 0, 4, true); } case 0x5D -> { long v = ld(a, 4); compare(v, nd(a, 4), i & 0xffff, 0, 4, false); }
            default -> { return system(raw); }
        }
        return DONE;
    }

    // ---- storage with storage
    private void move(long a, long b, int n) {
        m.check(a, n); m.page(b); if (a > b && a < b + n) { for (int i = 0; i < n; i++) { int v = m.b(wrap(b + i)); if (t != null) { int k = m.node(wrap(b + i), 1); m.store(wrap(a + i), 1, v, k); } else m.store(wrap(a + i), 1, v, 0); } return; }
        byte[] x = m.bytes(b, n); if (n <= 8 && (n & n - 1) == 0) { m.store(a, n, Input.value(x), nd(b, n)); return; } m.nodes(a, b, n); for (int i = 0; i < n; i++) m.raw(a + i, x[i]);
    }
    private void ss(int op, long raw) {
        int n = ((int) (raw >>> 32) & 255) + 1; long a = addr(f(raw, 28), 0, raw >>> 16 & 0xfff), b = addr(f(raw, 12), 0, raw & 0xfff);
        switch (op) {
            case 0xD2 -> move(a, b, n);
            case 0xD5 -> storage(a, b, n);
            case 0xD1, 0xD3 -> { m.check(a, n); int k = op == 0xD1 ? 15 : 240; for (int i = 0; i < n; i++) { int v = m.b(a + i) & ~k | m.b(b + i) & k; int q = t == null ? 0 : t.other(m.node(a + i, 1), m.node(b + i, 1), v, 1); m.store(a + i, 1, v, q); } }
            case 0xD4, 0xD6, 0xD7 -> {
                m.check(a, n); if (op == 0xD7 && a == b) { m.put(a, new byte[n]); set(0); break; } int any = 0, k = 0;
                for (int i = 0; i < n; i++) { int x = m.b(a + i), y = m.b(b + i), v = op == 0xD4 ? x & y : op == 0xD6 ? x | y : x ^ y; int q = t == null ? 0 : t.bin(op == 0xD4 ? Nodes.AND : op == 0xD6 ? Nodes.OR : Nodes.XOR, m.node(a + i, 1), x, m.node(b + i, 1), y, v, 1); m.store(a + i, 1, v, q); any |= v; if (q != 0) k = q; }
                zero(any, k, 1);
            }
            case 0xDC -> { m.check(a, n); for (int i = 0; i < n; i++) { int x = m.b(a + i), q = t == null ? 0 : m.node(a + i, 1), v = m.b(wrap(b + x)); if (t != null) { int k = m.node(wrap(b + x), 1); if (q != 0) k = k == 0 && m.constant(wrap(b + x)) ? t.make(Nodes.TABLE, t.bin(Nodes.ADD, t.widen(Nodes.ZEXT, q, x, 8), x, 0, b, b + x, 8), 0, wrap(b + x), v, 1) : t.other(q, k, v, 1); m.store(a + i, 1, v, k); } else m.store(a + i, 1, v, 0); } }
            case 0xDD, 0xD0 -> {
                int step = op == 0xDD ? 1 : -1; set(0); for (int i = 0; i < n; i++) { long p = wrap(a + step * i); int x = m.b(p), v = m.b(wrap(b + x)); if (v == 0) continue; int q = t == null ? 0 : m.node(p, 1); address(1, p); insert(2, v, q == 0 ? 0 : t.other(q, 0, v, 1)); set(i == n - 1 ? 2 : 1); break; }
            }
            case 0xDE, 0xDF -> { m.check(a, n); long p = dec.edit(a, n, b); if (op == 0xDF && p != 0) address(1, p); }
            default -> throw Fault.unknown("instruction " + Integer.toHexString(op));
        }
    }
    /** an address put into a register by an instruction that leaves the rest of the register alone */
    private void address(int x, long a) { if (mode == 64) sg(x, a, 0); else if (mode == 31) sw(x, (int) a, 0); else sw(x, w(x) & 0xff000000 | (int) a, 0); }
    private void storage(long a, long b, int n) {
        int i = 0, x = 0, y = 0; for (; i < n; i++) { x = m.b(a + i); y = m.b(b + i); if (x != y) break; } cc = i == n ? 0 : x < y ? 1 : 2; ck = STORAGE; ca = a; cb = b; cw = n; cna = t == null ? 0 : i == n ? m.node(a, 1) : m.node(a + i, 1); cnb = t == null ? 0 : i == n ? m.node(b, 1) : m.node(b + i, 1);
        if (n <= 8 && t != null) { int k = m.node(a, n), q = m.node(b, n); if (qn > 0 && q == 0 && depends(1)) q = nd(b, n); compare(m.load(a, n), k, m.load(b, n), q, n, false); }
    }
    private void sd(int op, long raw) {
        int l = (int) (raw >>> 32) & 255, n = (l >> 4) + 1, k = (l & 15) + 1; long a = addr(f(raw, 28), 0, raw >>> 16 & 0xfff);
        if (op == 0xF0) { dec.shift(a, n, (f(raw, 12) == 0 ? 0 : r[f(raw, 12)]) + (raw & 0xfff), k - 1); return; } long b = addr(f(raw, 12), 0, raw & 0xfff);
        switch (op) { case 0xF1 -> dec.offset(a, n, b, k); case 0xF2 -> dec.pack(a, n, b, k); case 0xF3 -> dec.unpack(a, n, b, k); case 0xF8, 0xF9, 0xFA, 0xFB, 0xFC, 0xFD -> dec.arithmetic(op, a, n, b, k); default -> throw Fault.unknown("instruction " + Integer.toHexString(op)); }
    }
    private void ssx(int op, long raw) {
        int n = ((int) (raw >>> 32) & 255) + 1; long a = addr(f(raw, 28), 0, raw >>> 16 & 0xfff), b = addr(f(raw, 12), 0, raw & 0xfff);
        switch (op) {
            case 0xE8 -> { m.check(a, n); for (int i = 0; i < n; i++) m.store(wrap(a + i), 1, m.b(wrap(b - i)), t == null ? 0 : m.node(wrap(b - i), 1)); }
            case 0xE9 -> { if (n > 32) throw Fault.check(6, pc); byte[] z = m.bytes(b, n), x = new byte[16]; x[15] = 0x0C; int p = 30; for (int i = n - 1; i >= 0 && p >= 0; i--, p--) { int d = z[i] & 15; x[p >> 1] |= (p & 1) == 0 ? d << 4 : d; } m.check(a, 16); m.put(a, x); }
            case 0xE1 -> { if (n > 64 || (n & 1) != 0) throw Fault.check(6, pc); byte[] z = m.bytes(b, n), x = new byte[16]; x[15] = 0x0C; int p = 30; for (int i = n - 1; i >= 0 && p >= 0; i -= 2, p--) { int d = z[i] & 15; x[p >> 1] |= (p & 1) == 0 ? d << 4 : d; } m.check(a, 16); m.put(a, x); }
            case 0xEA, 0xE2 -> { boolean u = op == 0xE2; if (n > (u ? 64 : 32) || u && (n & 1) != 0) throw Fault.check(6, pc); byte[] x = m.bytes(b, 16); int c = u ? n / 2 : n; byte[] z = new byte[n]; for (int i = c - 1, p = 30; i >= 0; i--, p--) { int d = p < 0 ? 0 : (p & 1) == 0 ? x[p >> 1] >> 4 & 15 : x[p >> 1] & 15; z[u ? 2 * i + 1 : i] = (byte) (0x30 | d); } m.check(a, n); m.put(a, z); int g = x[15] & 15; set(g < 10 ? 3 : g == 11 || g == 13 ? 1 : 0); }
            default -> throw Fault.unknown("instruction " + Integer.toHexString(op));
        }
    }

    // ---- long moves and compares
    private long len(int x) { return mode == 64 ? r[x] : r[x] & 0xffffffffL; }
    private void setlen(int x, long v) { if (mode == 64) sg(x, v, 0); else sw(x, (int) v, 0); }
    private void setadr(int x, long a) { if (mode == 64) sg(x, a, 0); else sw(x, (int) wrap(a), 0); }
    private void mvcl(int d, int e) {
        even(d); even(e); long a = held(d), b = held(e); int la = w(d + 1) & 0xffffff, lb = w(e + 1) & 0xffffff, pad = w(e + 1) >>> 24, n = Math.min(la, lb); int c = la == lb ? 0 : la < lb ? 1 : 2; int na = nw(d + 1), nb = nw(e + 1);
        if (n > 1 && a > b && a < b + n) { set(3); return; } if (la > 1 << 22) throw new Fault(Fault.LIMIT, 0, 0, "long move");
        if (la > 0) m.check(a, la); if (n > 0) { byte[] x = m.bytes(b, n); m.nodes(a, b, n); for (int i = 0; i < n; i++) m.raw(a + i, x[i]); } if (la > n) { byte[] x = new byte[la - n]; java.util.Arrays.fill(x, (byte) pad); m.put(a + n, x); }
        setadr(d, a + la); setadr(e, b + n); sw(d + 1, w(d + 1) & 0xff000000, 0); sw(e + 1, w(e + 1) & 0xff000000 | lb - n, 0); compare(la, na, lb, nb, 4, false); cc = c;
    }
    private void clcl(int d, int e) {
        even(d); even(e); long a = held(d), b = held(e); int la = w(d + 1) & 0xffffff, lb = w(e + 1) & 0xffffff, pad = w(e + 1) >>> 24, n = Math.max(la, lb), i = 0, x = 0, y = 0;
        for (; i < n; i++) { x = i < la ? m.b(wrap(a + i)) : pad; y = i < lb ? m.b(wrap(b + i)) : pad; if (x != y) break; } int ka = t == null || i >= n || i >= la ? 0 : m.node(wrap(a + i), 1), kb = t == null || i >= n || i >= lb ? 0 : m.node(wrap(b + i), 1);
        int p = Math.min(i, la), q = Math.min(i, lb); setadr(d, a + p); setadr(e, b + q); sw(d + 1, w(d + 1) & 0xff000000 | la - p, 0); sw(e + 1, w(e + 1) & 0xff000000 | lb - q, 0); if (i == n) set(0); else compare(x, ka, y, kb, 1, false);
    }
    private void longs(int op, long raw) {
        int d = f(raw, 36), e = f(raw, 32), b = f(raw, 28); int pad = (int) ((b == 0 ? 0 : r[b]) + (raw >>> 16 & 0xfff)) & 255; even(d); even(e); long a = held(d), s = held(e), la = len(d + 1), lb = len(e + 1);
        if (op == 0xA8) { long n = Long.compareUnsigned(la, lb) < 0 ? la : lb; if (Long.compareUnsigned(la, 1 << 22) > 0) throw new Fault(Fault.LIMIT, 0, 0, "long move"); int c = la == lb ? 0 : Long.compareUnsigned(la, lb) < 0 ? 1 : 2; if (la > 0) m.check(a, (int) la); for (int i = 0; i < n; i++) m.store(wrap(a + i), 1, m.b(wrap(s + i)), t == null ? 0 : m.node(wrap(s + i), 1)); if (la > n) { byte[] x = new byte[(int) (la - n)]; java.util.Arrays.fill(x, (byte) pad); m.put(a + n, x); } setadr(d, a + la); setadr(e, s + n); setlen(d + 1, 0); setlen(e + 1, lb - n); set(c); return; }
        long n = Long.compareUnsigned(la, lb) > 0 ? la : lb, i = 0; int x = 0, y = 0; for (; i != n; i++) { if (i > 1 << 22) throw new Fault(Fault.LIMIT, 0, 0, "long compare"); x = Long.compareUnsigned(i, la) < 0 ? m.b(wrap(a + i)) : pad; y = Long.compareUnsigned(i, lb) < 0 ? m.b(wrap(s + i)) : pad; if (x != y) break; }
        long p = Long.compareUnsigned(i, la) < 0 ? i : la, q = Long.compareUnsigned(i, lb) < 0 ? i : lb; setadr(d, a + p); setadr(e, s + q); setlen(d + 1, la - p); setlen(e + 1, lb - q); set(i == n ? 0 : x < y ? 1 : 2);
    }
    private void mvclu(int d, int e, long a2, long pad) {
        even(d); even(e); long a = held(d), s = held(e), la = len(d + 1), lb = len(e + 1); if (((la | lb) & 1) != 0) throw Fault.check(6, pc); if (Long.compareUnsigned(la, 1 << 22) > 0) throw new Fault(Fault.LIMIT, 0, 0, "long move"); long n = Long.compareUnsigned(la, lb) < 0 ? la : lb;
        for (long i = 0; i < la; i += 2) st(wrap(a + i), 2, i < n ? m.load(wrap(s + i), 2) : pad & 0xffff, 0); int c = la == lb ? 0 : Long.compareUnsigned(la, lb) < 0 ? 1 : 2; setadr(d, a + la); setadr(e, s + n); setlen(d + 1, 0); setlen(e + 1, lb - n); set(c);
    }
    private void clclu(int d, int e, long a2, long pad) {
        even(d); even(e); long a = held(d), s = held(e), la = len(d + 1), lb = len(e + 1); if (((la | lb) & 1) != 0) throw Fault.check(6, pc); long n = Long.compareUnsigned(la, lb) > 0 ? la : lb, i = 0, x = 0, y = 0;
        for (; i != n; i += 2) { if (i > 1 << 22) throw new Fault(Fault.LIMIT, 0, 0, "long compare"); x = Long.compareUnsigned(i, la) < 0 ? m.load(wrap(a + i), 2) : pad & 0xffff; y = Long.compareUnsigned(i, lb) < 0 ? m.load(wrap(s + i), 2) : pad & 0xffff; if (x != y) break; }
        long p = Long.compareUnsigned(i, la) < 0 ? i : la, q = Long.compareUnsigned(i, lb) < 0 ? i : lb; setadr(d, a + p); setadr(e, s + q); setlen(d + 1, la - p); setlen(e + 1, lb - q); set(i == n ? 0 : x < y ? 1 : 2);
    }
    private void srst(int d, int e, int z) {
        long end = wrap(r[d]), a = held(e); int c = w(0); if ((c & (z == 1 ? 0xffffff00 : 0xffff0000)) != 0) throw Fault.check(6, pc);
        for (int i = 0; i < 1 << 20; i++) { if (a == end) { set(2); return; } if ((int) m.load(a, z) == c) { address(d, a); set(1); return; } a = wrap(a + z); } throw new Fault(Fault.LIMIT, 0, 0, "long search");
    }
    private void mvst(int d, int e) { long a = held(d), b = held(e); int c = w(0); if ((c & 0xffffff00) != 0) throw Fault.check(6, pc); for (int i = 0; i < 1 << 20; i++) { int v = m.b(b); m.store(a, 1, v, t == null ? 0 : m.node(b, 1)); if (v == c) { address(d, a); set(1); return; } a = wrap(a + 1); b = wrap(b + 1); } throw new Fault(Fault.LIMIT, 0, 0, "long move"); }
    private void clst(int d, int e) {
        long a = held(d), b = held(e); int c = w(0); if ((c & 0xffffff00) != 0) throw Fault.check(6, pc);
        for (int i = 0; i < 1 << 20; i++) { int x = m.b(a), y = m.b(b); if (x == c && y == c) { set(0); return; } if (x != y) { int ka = t == null ? 0 : m.node(a, 1), kb = t == null ? 0 : m.node(b, 1); address(d, a); address(e, b); compare(x, ka, y, kb, 1, false); cc = x == c ? 1 : y == c ? 2 : x < y ? 1 : 2; return; } a = wrap(a + 1); b = wrap(b + 1); } throw new Fault(Fault.LIMIT, 0, 0, "long compare");
    }
    private void cksm(int d, int e) {
        even(e); long a = held(e), n = len(e + 1), s = r[d] & 0xffffffffL; if (Long.compareUnsigned(n, 1 << 22) > 0) throw new Fault(Fault.LIMIT, 0, 0, "long sum"); long i = 0;
        for (; i < n; i += 4) { long v = 0; for (int j = 0; j < 4; j++) v = v << 8 | (i + j < n ? m.b(wrap(a + i + j)) : 0); s += v; if (s >>> 32 != 0) s = (s & 0xffffffffL) + 1; } sw(d, (int) s, 0); setadr(e, a + n); setlen(e + 1, 0); set(0);
    }
    /** TRTT TRTO TROT TROO */
    private void trxx(int op, int d, int e, boolean free) {
        even(d); int in = op <= 0x91 ? 2 : 1, out = op == 0x90 || op == 0x92 ? 2 : 1; long a = held(d), b = held(e), n = len(d + 1), table = wrap(r[1]) & ~7L; int stop = w(0) & (out == 2 ? 0xffff : 255); if (Long.compareUnsigned(n, 1 << 22) > 0) throw new Fault(Fault.LIMIT, 0, 0, "long translation"); int c = 0;
        while (n > 0) { long x = m.load(b, in), v = m.load(wrap(table + x * out), out); if (!free && (int) v == stop) { c = 1; break; } st(a, out, v, 0); a = wrap(a + out); b = wrap(b + in); n -= in; } setadr(d, a); setadr(e, b); setlen(d + 1, n); set(c);
    }
}
