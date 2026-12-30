package check;

import java.math.BigInteger;

/** Expressions of C as they are carried out. A value of at most eight bytes is a long: whole numbers extended by their type, floating point as its bits. */
abstract class X {
    Types.T t; int line; X(Types.T t) { this.t = t; }
    abstract long v(Run r);
    /** the bytes of the value, for types of more than eight */
    byte[] w(Run r) { return Nodes.bytes(v(r), t.size); }
    boolean place() { return false; }
    long a(Run r) { throw new Lex.Bad("no address", line); }
    void set(Run r, long v) { throw new Lex.Bad("cannot be assigned to", line); }
    void setw(Run r, byte[] b) { set(r, Input.value(b)); }

    static final class V { final String name; final Types.T t; boolean taken, assigned, known, extra, global; int slot = -1, bound = -3; long at; boolean stack; Program.Var info; int line; V(String name, Types.T t) { this.name = name; this.t = t; } boolean memory() { return slot < 0; } }

    static final class Const extends X { final long c; final boolean letter; Const(Types.T t, long c) { this(t, c, false); } Const(Types.T t, long c, boolean letter) { super(t); this.c = c; this.letter = letter; } long v(Run r) { return c; } }
    static final class Var extends X {
        final V x; Var(V x) { super(x.t); this.x = x; } boolean place() { return true; }
        long v(Run r) { if (x.slot >= 0) { if (!r.set[x.slot]) r.unset(x, line); return r.s[x.slot]; } return r.get(a(r), t); }
        long a(Run r) { return x.global ? x.at : x.stack ? r.w.sp + x.at : r.base + x.at; }
        void set(Run r, long v) { if (x.slot >= 0) { r.s[x.slot] = v; r.set[x.slot] = true; } else r.put(a(r), t, v); }
        byte[] w(Run r) { return x.slot >= 0 ? super.w(r) : r.bytes(a(r), t.size); } void setw(Run r, byte[] b) { if (x.slot >= 0) super.setw(r, b); else r.put(a(r), b); }
    }
    static final class Deref extends X {
        final X p; Deref(X p, Types.T t) { super(t); this.p = p; } boolean place() { return true; } long a(Run r) { return p.v(r); }
        long v(Run r) { return t.kind == Types.CODE ? p.v(r) : r.get(p.v(r), t); } void set(Run r, long v) { r.put(p.v(r), t, v); } byte[] w(Run r) { return r.bytes(p.v(r), t.size); } void setw(Run r, byte[] b) { r.put(p.v(r), b); }
    }
    /** bytes at a fixed distance in a place, or in a variable that is no place */
    static final class Part extends X {
        final X b; final int at; Part(X b, int at, Types.T t) { super(t); this.b = b; this.at = at; } boolean place() { return b.place(); } private boolean slot() { return b instanceof Var q && q.x.slot >= 0 || b instanceof Part p && p.slot(); }
        long a(Run r) { return b.a(r) + at; }
        long v(Run r) { if (!b.place()) { byte[] x = b.w(r); return Types.norm(t, World.word(x, at, Math.min(8, t.size))); } if (slot()) { if (b instanceof Var q && !r.set[q.x.slot]) { r.unset(q.x, line); } return Types.norm(t, raw(r) >>> 8 * (b.t.size - at - t.size)); } return r.get(a(r), t); }
        private long raw(Run r) { return b instanceof Var q ? r.s[q.x.slot] : b.v(r); }
        void set(Run r, long v) { if (slot()) { int s = 8 * (b.t.size - at - t.size); long m = Nodes.mask(t.size) << s; b.set(r, Types.norm(b.t, raw(r) & ~m | v << s & m)); } else r.put(a(r), t, v); }
        byte[] w(Run r) { if (!b.place()) return java.util.Arrays.copyOfRange(b.w(r), at, at + t.size); return slot() ? super.w(r) : r.bytes(a(r), t.size); } void setw(Run r, byte[] x) { if (slot()) super.setw(r, x); else r.put(a(r), x); }
    }
    /** the address of a place; also what an array is as a value */
    static final class Addr extends X { final X p; Addr(X p, Types.T t) { super(t); this.p = p; } long v(Run r) { return p.a(r); } }
    /** a place whose address was found once, for a op= b */
    static final class Held extends X { final int slot; Held(int slot, Types.T t) { super(t); this.slot = slot; } boolean place() { return true; } long a(Run r) { return r.s[slot]; } long v(Run r) { return r.get(r.s[slot], t); } void set(Run r, long v) { r.put(r.s[slot], t, v); } byte[] w(Run r) { return r.bytes(r.s[slot], t.size); } void setw(Run r, byte[] b) { r.put(r.s[slot], b); } }
    static final class Hold extends X { final X p, then; final int slot; Hold(X p, int slot, X then) { super(then.t); this.p = p; this.slot = slot; this.then = then; } long v(Run r) { r.s[slot] = p.a(r); return then.v(r); } }
    static final class Set extends X {
        final X l, e; final boolean old; Set(X l, X e, boolean old) { super(l.t); this.l = l; this.e = e; this.old = old; }
        long v(Run r) { if (r.inner == 0) r.line = line; if (t.size > 8 || t.kind == Types.STRUCT || t.kind == Types.ARRAY) { l.setw(r, e.w(r)); return 0; } long o = old ? l.v(r) : 0, x = e.v(r); l.set(r, x); return old ? o : x; }
        byte[] w(Run r) { byte[] b = e.w(r); l.setw(r, b); return b; }
    }
    static final class Seq extends X { final X a, b; Seq(X a, X b) { super(b.t); this.a = a; this.b = b; } long v(Run r) { a.v(r); return b.v(r); } }
    static final class If extends X { final X c, a, b; If(X c, X a, X b) { super(a.t); this.c = c; this.a = a; this.b = b; } long v(Run r) { return c.v(r) != 0 ? a.v(r) : b.v(r); } byte[] w(Run r) { return c.v(r) != 0 ? a.w(r) : b.w(r); } }
    static final class Logic extends X { final X a, b; final boolean and; Logic(X a, X b, boolean and, Types.T t) { super(t); this.a = a; this.b = b; this.and = and; } long v(Run r) { return and ? a.v(r) != 0 && b.v(r) != 0 ? 1 : 0 : a.v(r) != 0 || b.v(r) != 0 ? 1 : 0; } }
    /** a truth value of a floating-point number */
    static final class Truth extends X { final X a; Truth(X a, Types.T t) { super(t); this.a = a; } long v(Run r) { if (a.t.size > 8) { for (byte b : a.w(r)) if (b != 0) return 1; return 0; } return num(a.v(r), a.t) != 0 ? 1 : 0; } }

    /** whole number to whole number, floating point to and from: the conversions of C */
    static final class Conv extends X {
        final X a; final boolean raw; Conv(X a, Types.T t) { super(t); this.a = a; raw = a.t.size == t.size && a.t.unknown | t.unknown; }
        long v(Run r) {
            Types.T f = a.t; if (f.size > 8 || f.kind == Types.STRUCT) { byte[] b = a.w(r); if (t.kind == Types.FLOAT) return bits(big(b, f.signed).doubleValue(), t); int n = Math.min(8, b.length); return Types.norm(t, World.word(b, b.length - n, n)); } long v = a.v(r);
            if (f.kind == Types.FLOAT) { if (t.kind == Types.FLOAT) return f.size == t.size ? v : bits(num(v, f), t); if (raw && r.bits) return Types.norm(t, v); return Types.norm(t, whole(num(v, f), t)); }
            if (t.kind == Types.FLOAT) { if (raw && r.bits) return v; if (t.size == 4) return Float.floatToRawIntBits(f.signed || v >= 0 ? (float) v : Fp.unsignedf(v)) & 0xffffffffL; return Double.doubleToRawLongBits(f.signed || v >= 0 ? (double) v : Fp.unsigned(v)); }
            return Types.norm(t, v);
        }
        byte[] w(Run r) { if (a.t.size > 8 && a.t.size == t.size) return a.w(r); if (t.size <= 8) return super.w(r); byte[] b = a.t.size > 8 ? a.w(r) : Nodes.bytes(a.v(r), a.t.size), z = new byte[t.size]; byte s = a.t.signed && b[0] < 0 ? (byte) -1 : 0; for (int i = 0; i < z.length; i++) { int j = b.length - z.length + i; z[i] = j < 0 ? s : b[j]; } return z; }
    }
    static double num(long v, Types.T t) { return t.kind == Types.FLOAT ? t.size == 4 ? Float.intBitsToFloat((int) v) : Double.longBitsToDouble(v) : v; }
    static long bits(double d, Types.T t) { if (Double.isNaN(d)) return t.size == 4 ? 0x7fc00000L : 0x7ff8000000000000L; return t.size == 4 ? Float.floatToRawIntBits((float) d) & 0xffffffffL : Double.doubleToRawLongBits(d); }
    /** as the machine converts: too large numbers become the largest */
    static long whole(double d, Types.T t) { if (Double.isNaN(d)) return t.size == 8 ? t.signed ? Long.MIN_VALUE : 0 : t.signed ? Integer.MIN_VALUE : 0; if (!t.signed) { if (d < 0) return t.size == 8 ? (long) d : (long) d; if (t.size == 8 && d >= 0x1p63) return d >= 0x1p64 ? -1 : (long) (d - 0x1p63) ^ Long.MIN_VALUE; return (long) d; } if (t.size == 4) return (int) d; return (long) d; }
    static BigInteger big(byte[] b, boolean signed) { return signed ? new BigInteger(b) : new BigInteger(1, b); }
    static byte[] bytes(BigInteger v, int n) { byte[] b = v.toByteArray(), z = new byte[n]; byte s = v.signum() < 0 ? (byte) -1 : 0; for (int i = 0; i < n; i++) { int j = b.length - n + i; z[i] = j < 0 ? s : b[j]; } return z; }

    static final int ADD = 0, SUB = 1, MUL = 2, DIV = 3, REM = 4, AND = 5, OR = 6, XOR = 7, SHL = 8, SHR = 9, EQ = 10, NE = 11, LT = 12, LE = 13, GT = 14, GE = 15;
    /** a op b: both already of the type c in which the work is done (a shift: only a) */
    static final class Bin extends X {
        final int op; final X a, b; final Types.T c; Bin(int op, X a, X b, Types.T c, Types.T t) { super(t); this.op = op; this.a = a; this.b = b; this.c = c; }
        long v(Run r) {
            if (c.size > 8) { if (op < EQ) return Input.value(w(r)); int k = big(a.w(r), c.signed).compareTo(big(b.w(r), c.signed)); return order(k); }
            long x = a.v(r), y = b.v(r); if (x == y && op >= LT && r.inner == 0 && r.met != null) r.met[r.line] = true;
            if (c.kind == Types.FLOAT) { double p = num(x, c), q = num(y, c); switch (op) { case ADD: return bits(c.size == 4 ? (float) p + (float) q : p + q, c); case SUB: return bits(c.size == 4 ? (float) p - (float) q : p - q, c); case MUL: return bits(c.size == 4 ? (float) p * (float) q : p * q, c); case DIV: return bits(c.size == 4 ? (float) p / (float) q : p / q, c); case EQ: return p == q ? 1 : 0; case NE: return p != q ? 1 : 0; case LT: return p < q ? 1 : 0; case LE: return p <= q ? 1 : 0; case GT: return p > q ? 1 : 0; case GE: return p >= q ? 1 : 0; default: throw new Lex.Bad("operator on floating point", line); } }
            switch (op) {
                case ADD: return Types.norm(t, x + y); case SUB: return Types.norm(t, x - y); case MUL: return Types.norm(t, x * y); case AND: return Types.norm(t, x & y); case OR: return Types.norm(t, x | y); case XOR: return Types.norm(t, x ^ y);
                case DIV, REM: if (y == 0) throw Fault.check(9, 0); if (c.signed && y == -1) return op == DIV ? Types.norm(t, -x) : 0; return Types.norm(t, op == DIV ? c.signed || c.size < 8 ? x / y : Long.divideUnsigned(x, y) : c.signed || c.size < 8 ? x % y : Long.remainderUnsigned(x, y));
                case SHL: return y < 0 || y >= 8 * c.size ? 0 : Types.norm(t, x << y); case SHR: return c.signed ? x >> (y < 0 || y > 63 ? 63 : y) : y < 0 || y >= 8 * c.size ? 0 : x >>> y;
                case EQ: return x == y ? 1 : 0; case NE: return x != y ? 1 : 0; default: return order(c.signed ? Long.compare(x, y) : Long.compareUnsigned(x, y));
            }
        }
        private long order(int k) { return switch (op) { case EQ -> k == 0; case NE -> k != 0; case LT -> k < 0; case LE -> k <= 0; case GT -> k > 0; default -> k >= 0; } ? 1 : 0; }
        byte[] w(Run r) {
            if (c.size <= 8 || op >= EQ) return super.w(r); BigInteger x = big(a.w(r), c.signed); if (op == SHL || op == SHR) { long n = b.v(r); return bytes(n < 0 || n > 8 * c.size ? BigInteger.ZERO : op == SHL ? x.shiftLeft((int) n) : x.shiftRight((int) n), t.size); }
            BigInteger y = big(b.w(r), c.signed); if ((op == DIV || op == REM) && y.signum() == 0) throw Fault.check(9, 0); return bytes(switch (op) { case ADD -> x.add(y); case SUB -> x.subtract(y); case MUL -> x.multiply(y); case DIV -> x.divide(y); case REM -> x.remainder(y); case AND -> x.and(y); case OR -> x.or(y); default -> x.xor(y); }, t.size);
        }
    }
    static final class Neg extends X { final X a; final boolean not; Neg(X a, boolean not, Types.T t) { super(t); this.a = a; this.not = not; } long v(Run r) { long x = a.v(r); if (t.kind == Types.FLOAT) return x ^ (t.size == 4 ? 0x80000000L : Long.MIN_VALUE); return Types.norm(t, not ? ~x : -x); } byte[] w(Run r) { if (t.size <= 8) return super.w(r); BigInteger x = big(a.w(r), t.signed); return bytes(not ? x.not() : x.negate(), t.size); } }
    /** a pointer moved by a number of things */
    static final class Move extends X { final X p, i; final long z; Move(X p, X i, long z) { super(p.t); this.p = p; this.i = i; this.z = z; } long v(Run r) { long x = p.v(r); return Types.norm(t, x + i.v(r) * z); } }
    static final class Distance extends X { final X a, b; final int z; Distance(X a, X b, int z, Types.T t) { super(t); this.a = a; this.b = b; this.z = z; } long v(Run r) { long d = a.v(r) - b.v(r); if (t.size == 4) d = (int) d; return Types.norm(t, z <= 1 ? d : d / z); } }
    static final class As extends X { final X a; As(X a, Types.T t) { super(t); this.a = a; } long v(Run r) { long x = a.v(r); return t.kind == Types.INT && t.size < 8 && t.size > 0 && a.t.signed != t.signed ? Types.norm(t, x) : x; } byte[] w(Run r) { byte[] b = a.w(r); if (b.length > t.size && t.size > 0 && a.t.scalar()) return java.util.Arrays.copyOfRange(b, b.length - t.size, b.length); if (b.length >= t.size || t.kind == Types.CODE) return b; byte[] z = new byte[t.size]; System.arraycopy(b, 0, z, z.length - b.length, b.length); return z; } }

    /** what the decompiler writes for operations that C has no sign for, and instructions of floating point in the hexadecimal kind */
    static final class Special extends X {
        final String n; final X[] a; final int p, q; Special(String n, X[] a, int p, int q, Types.T t) { super(t); this.n = n; this.a = a; this.p = p; this.q = q; }
        long v(Run r) {
            if (t.size > 8 && !n.equals("SUB")) return Input.value(w(r));
            switch (n) {
                case "CONCAT": { long x = a[0].v(r), y = a[1].v(r); return x << 8 * q | y & Nodes.mask(q); }
                case "SUB": { long s = a[1].v(r); if (a[0].t.size > 8) { byte[] b = a[0].w(r); int e = b.length - (int) s; if (q > 8) return 0; return World.word(b, Math.max(0, e - q), Math.min(q, e)); } return s >= 8 ? 0 : (a[0].v(r) & Nodes.mask(p)) >>> 8 * s & Nodes.mask(q); }
                case "ZEXT": return a[0].v(r) & Nodes.mask(p); case "SEXT": { int s = 64 - 8 * p; return a[0].v(r) << s >> s; }
                case "SBORROW": { int s = 64 - 8 * p; long x = a[0].v(r) << s, y = a[1].v(r) << s, d = x - y; return ((x ^ y) & (x ^ d)) < 0 ? 1 : 0; } case "SCARRY": { int s = 64 - 8 * p; long x = a[0].v(r) << s, y = a[1].v(r) << s, d = x + y; return ((x ^ d) & (y ^ d)) < 0 ? 1 : 0; } case "CARRY": { int s = 64 - 8 * p; long x = a[0].v(r) << s, y = a[1].v(r) << s; return Long.compareUnsigned(x + y, x) < 0 ? 1 : 0; }
                case "POPCOUNT": return Long.bitCount(a[0].v(r) & Nodes.mask(a[0].t.size)); case "LZCOUNT": return Long.numberOfLeadingZeros(a[0].v(r) & Nodes.mask(a[0].t.size)) - 64 + 8 * a[0].t.size;
                case "NAN": return Double.isNaN(num(a[0].v(r), a[0].t)) ? 1 : 0; case "ABS": return a[0].t.kind == Types.FLOAT ? a[0].v(r) & (t.size == 4 ? 0x7fffffffL : Long.MAX_VALUE) : Math.abs(a[0].v(r)); case "SQRT": return bits(Math.sqrt(num(a[0].v(r), a[0].t)), t); case "FLOOR": return bits(Math.floor(num(a[0].v(r), a[0].t)), t); case "CEIL": return bits(Math.ceil(num(a[0].v(r), a[0].t)), t); case "ROUND": return bits(Math.rint(num(a[0].v(r), a[0].t)), t);
                case "trap": throw Fault.check(7, 0); case "copy": { long d = a[0].v(r), s = a[1].v(r); int c = (int) a[2].v(r); if (n.length() == 4) { boolean end = false; for (int i = 0; i < c; i++) { int b = end ? 0 : (int) r.get(s + i, r.byteType()); if (q == 1 && b == 0) end = true; r.put(d + i, r.byteType(), b); } } return d; }
                case "packed16": return 0;
                default: return hexadecimal(r);
            }
        }
        byte[] w(Run r) {
            if (t.size <= 8) return super.w(r);
            switch (n) {
                case "CONCAT" -> { byte[] x = a[0].t.size > 8 ? a[0].w(r) : Nodes.bytes(a[0].v(r), p), y = a[1].t.size > 8 ? a[1].w(r) : Nodes.bytes(a[1].v(r), q), z = new byte[p + q]; System.arraycopy(x, x.length - p, z, 0, p); System.arraycopy(y, y.length - q, z, p, q); return z; }
                case "ZEXT", "SEXT" -> { byte[] x = a[0].t.size > 8 ? a[0].w(r) : Nodes.bytes(a[0].v(r), p), z = new byte[t.size]; byte s = n.equals("SEXT") && x[0] < 0 ? (byte) -1 : 0; for (int i = 0; i < z.length; i++) { int j = x.length - z.length + i; z[i] = j < 0 ? s : x[j]; } return z; }
                case "SUB" -> { byte[] x = a[0].w(r), z = new byte[t.size]; int e = x.length - (int) a[1].v(r); for (int i = 0; i < z.length; i++) { int j = e - z.length + i; z[i] = j < 0 || j >= x.length ? 0 : x[j]; } return z; }
                case "packed16" -> { long x = a[0].v(r); return Dec.put(BigInteger.valueOf(x), x < 0, 16); }
                default -> throw new Lex.Bad(n + " of " + t.size + " bytes", line);
            }
        }
        private long hex(Run r, int i) { long x = a[i].v(r); return a[i].t.size == 4 ? x << 32 : a[i] instanceof Const && q == 4 ? x << 32 : x; }
        private long back(long x) { return t.size == 4 ? x >>> 32 : x; }
        private long hexadecimal(Run r) {
            boolean s = q == 4; long x = n.startsWith("hex_from") ? 0 : hex(r, 0), y = a.length > 1 && !n.contains("_to_") ? hex(r, 1) : 0;
            switch (n) {
                case "hex_add": return back(s ? Fp.Hex.adds(x, y, true) : Fp.Hex.add(x, y, true)); case "hex_subtract": return back(s ? Fp.Hex.adds(x, y ^ Long.MIN_VALUE, true) : Fp.Hex.add(x, y ^ Long.MIN_VALUE, true)); case "hex_add_unnormalized": return back(s ? Fp.Hex.adds(x, y, false) : Fp.Hex.add(x, y, false)); case "hex_subtract_unnormalized": return back(s ? Fp.Hex.adds(x, y ^ Long.MIN_VALUE, false) : Fp.Hex.add(x, y ^ Long.MIN_VALUE, false));
                case "hex_multiply": { long z = Fp.Hex.mul(x, y); return back(s ? Fp.Hex.shorter(z) : z); } case "hex_multiply_long": return Fp.Hex.mul(x, y); case "hex_divide": return back(s ? Fp.Hex.shorter(Fp.Hex.divs(x, y)) : Fp.Hex.div(x, y)); case "hex_compare": return Fp.Hex.compare(x, y, s ? 32 : 0); case "hex_halve": { long z = Fp.Hex.half(x); return back(s ? Fp.Hex.shorter(z) : z); }
                case "hex_from_int": return back(Fp.Hex.from((int) a[0].v(r))); case "hex_from_long": return back(Fp.Hex.from(a[0].v(r)));          // the first one takes an int, whatever the text calls the variable case "hex_integer": return back(Fp.Hex.whole(x, a.length > 1 ? (int) a[1].v(r) : 5)); case "hex_round": return Fp.Hex.round(x) >>> 32;
                case "hex_to_int", "hex_to_long": { int m = a.length > 1 ? (int) a[1].v(r) : 5; BigInteger z = Fp.Hex.integer(x, m == 0 ? 5 : m); int lim = n.endsWith("int") ? 31 : 63; long max = lim == 31 ? Integer.MAX_VALUE : Long.MAX_VALUE; return z.bitLength() <= lim ? z.longValue() : z.signum() < 0 ? -max - 1 : max; }
                default: throw new Hole(n, line);
            }
        }
    }
    /** the text names something here that nobody can carry out */
    static final class Hole extends RuntimeException { final String what; final int line; Hole(String what, int line) { super(what, null, false, false); this.what = what; this.line = line; } }
    static final class Gap extends X { final String what; Gap(String what, Types.T t) { super(t); this.what = what; } long v(Run r) { throw new Hole(what, line); } byte[] w(Run r) { throw new Hole(what, line); } }
    /** a function of the header */
    static final class Own extends X { final Text.Fun f; final X[] a; Own(Text.Fun f, X[] a) { super(f.result); this.f = f; this.a = a; } long v(Run r) { return r.own(f, a, false); } byte[] w(Run r) { if (t.kind != Types.STRUCT) return super.w(r); r.own(f, a, true); return r.wide; } }
    /** a call that leaves the function */
    static final class Call extends X { final Program.Name name; final String s; final X to; final X[] a; Types.T want; int index; Call(Program.Name name, String s, X to, X[] a, Types.T t) { super(t); this.name = name; this.s = s; this.to = to; this.a = a; } long v(Run r) { return r.call(this, false); } byte[] w(Run r) { if (t.size <= 8 && t.kind != Types.STRUCT) return super.w(r); r.call(this, true); return r.wide; } }
}
