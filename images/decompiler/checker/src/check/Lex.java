package check;

import java.util.*;

/** Tokens of C, with the macros of the header put in. */
final class Lex {
    static final int END = 0, NAME = 1, NUMBER = 2, TEXT = 3, CHARACTER = 4, SIGN = 5;
    static final class Tok { final int kind; final String s; final int line; Program.Name call; int text = -1; Tok(int kind, String s, int line) { this.kind = kind; this.s = s; this.line = line; } boolean is(String x) { return kind == SIGN && s.equals(x) || kind == NAME && s.equals(x); } @Override public String toString() { return s; } }
    record Macro(List<String> params, List<Tok> body) {}
    static final class Bad extends RuntimeException { final int line; Bad(String s, int line) { super(s, null, false, false); this.line = line; } }
    private static final String[] SIGNS = { "<<=", ">>=", "...", "->", "++", "--", "<<", ">>", "<=", ">=", "==", "!=", "&&", "||", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=" };

    /** odd: names with characters that C does not know in a name */
    static List<Tok> tokens(String s, List<String> odd, Map<String, Macro> macros) {
        List<Tok> r = new ArrayList<>(); int i = 0, n = s.length(), line = 0, texts = 0; boolean fresh = true; Deque<Boolean> on = new ArrayDeque<>(); Set<String> defined = new HashSet<>();
        outer: while (i < n) {
            char c = s.charAt(i); if (c == '\n') { line++; i++; fresh = true; continue; } if (c <= ' ') { i++; continue; }
            if (c == '/' && i + 1 < n && s.charAt(i + 1) == '*') { int e = s.indexOf("*/", i + 2); if (e < 0) throw new Bad("open comment", line); for (int k = i; k < e; k++) if (s.charAt(k) == '\n') line++; i = e + 2; continue; }
            if (c == '/' && i + 1 < n && s.charAt(i + 1) == '/') { while (i < n && s.charAt(i) != '\n') i++; continue; }
            if (c == '#' && fresh && macros != null) { int e = i; StringBuilder b = new StringBuilder(); while (e < n && s.charAt(e) != '\n') { if (s.charAt(e) == '\\' && e + 1 < n && s.charAt(e + 1) == '\n') { e += 2; line++; continue; } b.append(s.charAt(e++)); } directive(b.substring(1).trim(), macros, on, defined, line); i = e; continue; }
            fresh = false; if (on.contains(false)) { while (i < n && s.charAt(i) != '\n') i++; continue; }
            for (String o : odd) if (s.startsWith(o, i)) { r.add(new Tok(NAME, o, line)); i += o.length(); continue outer; }
            if (Character.isLetter(c) || c == '_' || c == '$') { int e = i + 1; while (e < n && (Character.isLetterOrDigit(s.charAt(e)) || s.charAt(e) == '_' || s.charAt(e) == '$' || s.charAt(e) == ':' && e + 2 < n && s.charAt(e + 1) == ':' && (Character.isLetter(s.charAt(e + 2)) || s.charAt(e + 2) == '_' || s.charAt(e + 2) == '~'))) e += s.charAt(e) == ':' ? 3 : 1; if (e == i + 1 && c == 'L' && e < n && (s.charAt(e) == '"' || s.charAt(e) == '\'')) { i++; continue; } r.add(new Tok(NAME, s.substring(i, e), line)); i = e; continue; }
            if (Character.isDigit(c) || c == '.' && i + 1 < n && Character.isDigit(s.charAt(i + 1))) { int e = i + 1; boolean hex = c == '0' && e < n && (s.charAt(e) == 'x' || s.charAt(e) == 'X'); while (e < n) { char d = s.charAt(e); if (Character.isLetterOrDigit(d) || d == '.' || (d == '+' || d == '-') && !hex && (s.charAt(e - 1) == 'e' || s.charAt(e - 1) == 'E')) e++; else break; } r.add(new Tok(NUMBER, s.substring(i, e), line)); i = e; continue; }
            if (c == '"' || c == '\'') { int e = i + 1; StringBuilder b = new StringBuilder(); while (s.charAt(e) != c) { char d = s.charAt(e++); if (d == '\n') line++; if (d != '\\') { b.append(d); continue; } d = s.charAt(e++); switch (d) { case 'n' -> b.append('\n'); case 't' -> b.append('\t'); case 'r' -> b.append('\r'); case 'b' -> b.append('\b'); case 'f' -> b.append('\f'); case 'v' -> b.append((char) 11); case 'a' -> b.append((char) 7); case 'x' -> { int v = 0, k = 0; while (k < 2 && Character.digit(s.charAt(e), 16) >= 0) { v = v * 16 + Character.digit(s.charAt(e++), 16); k++; } b.append((char) (0x100 | v)); } case '0', '1', '2', '3', '4', '5', '6', '7' -> { int v = d - '0', k = 1; while (k < 3 && s.charAt(e) >= '0' && s.charAt(e) <= '7') { v = v * 8 + s.charAt(e++) - '0'; k++; } b.append((char) (0x100 | v)); } default -> b.append(d); } } Tok t = new Tok(c == '"' ? TEXT : CHARACTER, b.toString(), line); if (c == '"') t.text = texts++; r.add(t); i = e + 1; continue; }
            for (String o : SIGNS) if (s.startsWith(o, i)) { r.add(new Tok(SIGN, o, line)); i += o.length(); continue outer; }
            r.add(new Tok(SIGN, String.valueOf(c), line)); i++;
        }
        return r;
    }
    private static void directive(String s, Map<String, Macro> macros, Deque<Boolean> on, Set<String> defined, int line) {
        String[] w = s.split("\\s+", 2); String rest = w.length > 1 ? w[1] : "";
        switch (w[0]) {
            case "ifndef" -> on.push(!defined.contains(rest.split("\\s")[0])); case "ifdef" -> on.push(defined.contains(rest.split("\\s")[0])); case "if" -> on.push(false); case "else" -> on.push(!on.pop()); case "endif" -> on.pop();
            case "define" -> {
                if (on.contains(false)) return; int e = 0; while (e < rest.length() && (Character.isLetterOrDigit(rest.charAt(e)) || rest.charAt(e) == '_')) e++; String name = rest.substring(0, e); List<String> params = null;
                if (e < rest.length() && rest.charAt(e) == '(') { int q = rest.indexOf(')', e); params = new ArrayList<>(); for (String x : rest.substring(e + 1, q).split(",")) if (!x.trim().isEmpty()) params.add(x.trim()); e = q + 1; } defined.add(name); macros.put(name, new Macro(params, tokens(rest.substring(e), List.of(), null)));
            }
            default -> { }
        }
    }
    interface Use { boolean macro(Tok t); }
    /** puts the macros in where use says so */
    static List<Tok> expand(List<Tok> in, Map<String, Macro> macros, Use use, int depth) {
        List<Tok> r = new ArrayList<>(); if (depth > 20) return in;
        for (int i = 0; i < in.size(); i++) {
            Tok t = in.get(i); Macro m = t.kind == NAME ? macros.get(t.s) : null; if (m == null || !use.macro(t) || m.params != null && (i + 1 >= in.size() || !in.get(i + 1).is("("))) { r.add(t); continue; }
            Map<String, List<Tok>> a = new HashMap<>(); int e = i;
            if (m.params != null) { int d = 0, k = 0; List<Tok> x = new ArrayList<>(); for (e = i + 1; ; e++) { if (e >= in.size()) throw new Bad("open macro " + t.s, t.line); Tok q = in.get(e); if (q.is("(")) { if (d++ > 0) x.add(q); } else if (q.is(")")) { if (--d == 0) break; x.add(q); } else if (q.is(",") && d == 1) { if (k < m.params.size()) a.put(m.params.get(k), x); k++; x = new ArrayList<>(); } else x.add(q); } if (k < m.params.size()) a.put(m.params.get(k), x); if (!m.params.isEmpty() && k + 1 != m.params.size()) throw new Bad(t.s + " with " + (k + 1) + " arguments in place of " + m.params.size(), t.line); }
            List<Tok> out = new ArrayList<>(); for (Tok b : m.body) { List<Tok> x = b.kind == NAME ? a.get(b.s) : null; if (x != null) out.addAll(expand(x, macros, use, depth + 1)); else { Tok c = new Tok(b.kind, b.s, t.line); c.text = b.text; out.add(c); } }
            r.addAll(expand(out, macros, q -> q.call == null && macros.containsKey(q.s) && !q.s.equals(t.s) && q.s.startsWith("S390"), depth + 1)); i = e;
        }
        return r;
    }
}
