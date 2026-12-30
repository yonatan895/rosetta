package check;

import java.util.*;

/** The types of the text: those that every text may use, those of the program's own export and those of the header with the machine functions. */
final class Types {
    static final int VOID = 0, INT = 1, FLOAT = 2, POINTER = 3, ARRAY = 4, STRUCT = 5, CODE = 6;
    record Field(int at, T type) {}
    static final class T {
        final int kind; int size; boolean signed, unknown; T to; int count; String name; Map<String, Field> fields; private T pointer;
        T(int kind, int size, boolean signed, String name) { this.kind = kind; this.size = size; this.signed = signed; this.name = name; }
        boolean scalar() { return kind == INT || kind == FLOAT || kind == POINTER; }
        boolean whole() { return kind == INT || kind == POINTER; }
        @Override public String toString() { return kind == POINTER ? to + " *" : kind == ARRAY ? to + "[" + count + "]" : name; }
    }
    final int pointer; final boolean signedChar; private final Map<String, T> named = new HashMap<>(); private final Program p;
    final T VOIDS = new T(VOID, 0, false, "void"), CHAR, INTEGER = new T(INT, 4, true, "int"), UINT = new T(INT, 4, false, "uint"), LONG, ULONG, WIDE = new T(INT, 8, true, "longlong"), UWIDE = new T(INT, 8, false, "ulonglong"), DOUBLE = new T(FLOAT, 8, true, "double"), SINGLE = new T(FLOAT, 4, true, "float"), HUGE = new T(INT, 16, true, "int16"), UHUGE = new T(INT, 16, false, "uint16"), FUNCTION = new T(CODE, 1, false, "code");

    Types(Program p) {
        this.p = p; pointer = p.pointer; signedChar = p.signedChar; LONG = new T(INT, pointer, true, "long"); ULONG = new T(INT, pointer, false, "ulong"); CHAR = new T(INT, 1, signedChar, "char");
        for (T t : new T[] { VOIDS, CHAR, INTEGER, UINT, LONG, ULONG, WIDE, UWIDE, DOUBLE, SINGLE, HUGE, FUNCTION }) named.put(t.name, t);
        whole("sbyte", 1, true); whole("schar", 1, true); whole("signed char", 1, true); whole("byte", 1, false); whole("uchar", 1, false); whole("unsigned char", 1, false); whole("bool", 1, false); whole("short", 2, true); whole("ushort", 2, false); whole("unsigned short", 2, false); whole("word", 2, false); whole("sword", 2, true); whole("dword", 4, false); whole("sdword", 4, true); whole("qword", 8, false); whole("sqword", 8, true);
        whole("unsigned int", 4, false); whole("unsigned", 4, false); whole("signed", 4, true); whole("long long", 8, true); whole("unsigned long long", 8, false); named.put("unsigned long", ULONG); whole("wchar_t", pointer == 8 ? 4 : 2, false); whole("wchar16", 2, false); whole("wchar32", 4, false); whole("uint128", 16, false); whole("int128", 16, true);
        for (int i = 3; i < 8; i++) if (i != 4) { whole("int" + i, i, true); whole("uint" + i, i, false); } whole("uint16", 16, false); undefined("undefined", 1); undefined("BADSPACEBASE", 1); for (int i = 1; i <= 16; i++) undefined("undefined" + i, i);
        named.put("float4", SINGLE); named.put("float8", DOUBLE); for (String s : new String[] { "float16", "longdouble", "float10" }) named.put(s, new T(FLOAT, 16, true, s)); named.put("pointer", pointer(VOIDS)); named.put("addr", pointer(VOIDS)); T low = new T(POINTER, 4, false, "pointer32"); low.to = VOIDS; named.put("pointer32", low); T high = new T(POINTER, 8, false, "pointer64"); high.to = VOIDS; named.put("pointer64", high); named.put("string", CHAR); named.put("TerminatedCString", CHAR);
    }
    private void whole(String n, int size, boolean signed) { named.put(n, new T(INT, size, signed, n)); }
    private void undefined(String n, int size) { T t = new T(INT, size, false, n); t.unknown = true; named.put(n, t); }
    T pointer(T to) { if (to.pointer == null) { T t = new T(POINTER, pointer, false, null); t.to = to; to.pointer = t; } return to.pointer; }
    T array(T of, int n) { T t = new T(ARRAY, of.size * n, false, null); t.to = of; t.count = n; return t; }
    void name(String n, T t) { named.put(n, t); }

    /** a type by its name alone, null when there is none */
    T named(String n) {
        T t = named.get(n); if (t != null) return t; Program.Type x = p.types.get(n);
        if (x == null) { if (n.matches("(unkbyte|unkuint|unkint|xunknown|unkfloat)\\d+")) { int z = Integer.parseInt(n.replaceAll("\\D", "")); t = new T(INT, z, n.startsWith("unkint"), n); t.unknown = true; named.put(n, t); return t; } return null; }
        if (x.code()) { named.put(n, FUNCTION); return FUNCTION; } if (x.values() != null && !x.values().isEmpty()) { t = new T(INT, x.length(), false, n); named.put(n, t); return t; }
        if (x.is() != null) { t = parse(x.is()); if (t == null) t = new T(INT, x.length(), false, n); named.put(n, t); return t; }
        t = new T(STRUCT, x.length(), false, n); t.fields = new HashMap<>(); named.put(n, t); for (Program.Field f : x.fields()) { T k = parse(f.type()); if (k == null) { k = new T(INT, Math.max(1, f.length()), false, f.type()); k.unknown = true; } if (k.kind == ARRAY && k.size != f.length() && k.to.size > 0) k = array(k.to, f.length() / k.to.size); t.fields.put(f.name(), new Field(f.at(), k)); } return t;
    }
    /** a type as the export writes it: base, then stars and [n] from the left */
    T parse(String s) {
        int i = s.length(); while (i > 0 && (s.charAt(i - 1) == '*' || s.charAt(i - 1) == ' ' || s.charAt(i - 1) == ']')) { if (s.charAt(i - 1) == ']') i = s.lastIndexOf('[', i - 1); else i--; }
        T t = named(s.substring(0, i).trim()); if (t == null) return null; List<Integer> dims = new ArrayList<>();
        while (i < s.length()) { char c = s.charAt(i); if (c == '*') { t = arrays(t, dims); t = pointer(t); i++; } else if (c == '[') { int e = s.indexOf(']', i); dims.add(Integer.parseInt(s.substring(i + 1, e).trim())); i = e + 1; } else i++; } return arrays(t, dims);
    }
    private T arrays(T t, List<Integer> dims) { for (int k = dims.size() - 1; k >= 0; k--) t = array(t, dims.get(k)); dims.clear(); return t; }
    Long constant(String n) { for (Program.Type x : p.types.values()) if (x.values() != null) { Long v = x.values().get(n); if (v != null) return v; } return null; }

    static long norm(T t, long v) { switch (t.size) { case 8: return v; case 4: return t.signed && t.kind == INT ? (int) v : v & 0xffffffffL; case 2: return t.signed ? (short) v : v & 0xffff; case 1: return t.signed ? (byte) v : v & 255; case 0: return v; default: if (t.size > 8) return v; int s = 64 - 8 * t.size; return t.signed ? v << s >> s : v << s >>> s; } }
}
