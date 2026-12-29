package check;

import java.util.*;

/** Reads JSON: objects as Map, lists as List, whole numbers as Long. */
final class Json {
    private final String s; private int p;
    private Json(String s) { this.s = s; }
    static Object parse(String s) { Json j = new Json(s); Object v = j.value(); return v; }
    @SuppressWarnings("unchecked") static Map<String, Object> map(Object o) { return (Map<String, Object>) o; }
    @SuppressWarnings("unchecked") static List<Object> list(Object o) { return o == null ? List.of() : (List<Object>) o; }
    static long num(Object o) { return o instanceof Long l ? l : o instanceof Double d ? d.longValue() : 0; }
    static String str(Object o) { return o == null ? "" : o.toString(); }
    private void blank() { while (p < s.length() && s.charAt(p) <= ' ') p++; }
    private Object value() {
        blank(); char c = s.charAt(p);
        if (c == '{') {
            Map<String, Object> m = new LinkedHashMap<>(); p++; blank();
            if (s.charAt(p) == '}') { p++; return m; }
            while (true) { blank(); String k = text(); blank(); p++; m.put(k, value()); blank(); if (s.charAt(p++) == '}') return m; }
        }
        if (c == '[') {
            List<Object> l = new ArrayList<>(); p++; blank();
            if (s.charAt(p) == ']') { p++; return l; }
            while (true) { l.add(value()); blank(); if (s.charAt(p++) == ']') return l; }
        }
        if (c == '"') return text();
        if (c == 't') { p += 4; return Boolean.TRUE; }
        if (c == 'f') { p += 5; return Boolean.FALSE; }
        if (c == 'n') { p += 4; return null; }
        int q = p; while (p < s.length() && "+-0123456789.eE".indexOf(s.charAt(p)) >= 0) p++;
        String n = s.substring(q, p); return n.indexOf('.') >= 0 || n.indexOf('e') >= 0 || n.indexOf('E') >= 0 ? (Object) Double.valueOf(n) : (Object) (n.length() > 18 ? new java.math.BigInteger(n).longValue() : Long.parseLong(n));
    }
    private String text() {
        StringBuilder b = null; int q = ++p;
        while (true) {
            char c = s.charAt(p);
            if (c == '"') { String r = b == null ? s.substring(q, p) : b.append(s, q, p).toString(); p++; return r; }
            if (c == '\\') {
                if (b == null) b = new StringBuilder(); b.append(s, q, p); char e = s.charAt(p + 1); p += 2;
                switch (e) { case 'n' -> b.append('\n'); case 't' -> b.append('\t'); case 'r' -> b.append('\r'); case 'b' -> b.append('\b'); case 'f' -> b.append('\f'); case 'u' -> { b.append((char) Integer.parseInt(s.substring(p, p + 4), 16)); p += 4; } default -> b.append(e); }
                q = p;
            } else p++;
        }
    }
}
