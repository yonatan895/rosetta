package check;

import java.util.*;

/** Reads C, the decompiler's and that of the header with the machine functions, and makes of each function a list of steps. */
final class Text {
    static final int EVAL = 0, JUMP = 1, UNLESS = 2, WHEN = 3, RETURN = 4, SWITCH = 5;
    static final class Ins { final int kind; X x; int to = -1; final int line; Map<Long, Integer> table; Ins(int kind, X x, int line) { this.kind = kind; this.x = x; this.line = line; } }
    static final class Fun { String name; Types.T result; final List<X.V> params = new ArrayList<>(), vars = new ArrayList<>(); Ins[] code; int slots; long memory; boolean header, more; int lines; final List<X.Call> calls = new ArrayList<>(); final List<Long> literals = new ArrayList<>(); final List<String> literalTexts = new ArrayList<>(); final Map<Long, byte[]> own = new TreeMap<>(); int literalBytes; }
    /** the header with the machine functions, read once for a program */
    static final class Header { final Types types; final Map<String, Lex.Macro> macros = new HashMap<>(); final Map<String, Fun> own = new HashMap<>(); final Map<String, X.V> tables = new HashMap<>(); final Map<Long, byte[]> data = new HashMap<>(); Header(Types types) { this.types = types; } }

    private static final Set<String> SKIP = Set.of("const", "volatile", "static", "inline", "extern", "register", "struct", "union", "enum", "__inline", "__inline__", "__volatile__", "__thiscall"), WORDS = Set.of("unsigned", "signed", "long", "short", "int", "char");
    private final Header h; private final Types types; private final Program p; private final Program.Fn fn; private final boolean ebcdic; private List<Lex.Tok> t; private int i; private Fun f; private final Deque<Map<String, X.V>> scope = new ArrayDeque<>();
    private final List<Ins> code = new ArrayList<>(); private final Map<String, Integer> labels = new HashMap<>(); private final Map<Ins, String> open = new LinkedHashMap<>(); private List<Ins> breaks, continues; private Ins choice; private final Map<String, Program.Var> names = new HashMap<>();
    private static final class Lab { int at = -1; }

    private Text(Header h, Program p, Program.Fn fn) { this.h = h; this.types = h.types; this.p = p; this.fn = fn; ebcdic = p != null && !p.signedChar; }

    static Header header(Program p, String text, Types types) {
        Header h = new Header(types); Text x = new Text(h, p, null); x.t = Lex.expand(Lex.tokens(text, List.of(), h.macros), h.macros, q -> q.s.startsWith("S390"), 0); x.scope.push(h.tables); while (x.i < x.t.size()) x.outer(); return h;
    }
    /** a name as the printer of the text writes it: a sign that C does not know in a name becomes _ */
    static String plain(String s) { StringBuilder b = new StringBuilder(); for (int i = 0; i < s.length(); i++) { char c = s.charAt(i); b.append(Character.isLetterOrDigit(c) || c == '_' || c == '$' || c == ':' || c == '~' ? c : '_'); } return b.toString(); }
    static Fun function(Header h, Program p, Program.Fn fn, String text) {
        Text x = new Text(h, p, fn); List<String> odd = new ArrayList<>(); for (Program.Name n : fn.calls) odd(n.text(), odd); for (Program.Var v : fn.globals) odd(v.name(), odd); for (Program.Var v : fn.more) odd(v.name(), odd); for (Program.Var v : fn.vars) odd(v.name(), odd); odd.sort((a, b) -> b.length() - a.length());
        List<Lex.Tok> q = Lex.tokens(text, odd, null); int k = 0; for (Lex.Tok w : q) if (w.kind == Lex.NAME && k < fn.calls.size() && (fn.calls.get(k).text().equals(w.s) || plain(fn.calls.get(k).text()).equals(w.s) || w.s.endsWith("::" + fn.calls.get(k).text()) || w.s.endsWith("::" + plain(fn.calls.get(k).text())))) w.call = fn.calls.get(k++);
        if (k != fn.calls.size() && text.equals(fn.c)) throw new Lex.Bad("names of functions do not match the text", 0);
        x.t = Lex.expand(q, h.macros, w -> x.machine(w), 0); for (Program.Var v : fn.globals) { x.names.put(v.name(), v); x.names.putIfAbsent(plain(v.name()), v); } for (Program.Var o : fn.more) { Program.Var v = o; if (v.name().startsWith("_") && (v.places().isEmpty() || !v.places().get(0).space().equals("ram"))) for (Program.Var u : fn.globals) if (u.name().equals(v.name().substring(1)) && !u.places().isEmpty() && u.places().get(0).space().equals("ram")) v = new Program.Var(o.name(), o.type(), o.length(), List.of(new Program.Place("ram", u.places().get(0).at(), o.length())), o.parameter()); x.names.putIfAbsent(v.name(), v); x.names.putIfAbsent(plain(v.name()), v); }
        return x.whole();
    }
    private static void odd(String s, List<String> out) { if (s.startsWith("(") || s.startsWith("'") || s.startsWith("-")) return; for (int i = 0; i < s.length(); i++) { char c = s.charAt(i); if (!Character.isLetterOrDigit(c) && c != '_' && c != '$' && c != ':') { if (!out.contains(s)) out.add(s); return; } } }
    /** a name that stands for a machine instruction, not for a function of the same name */
    private boolean machine(Lex.Tok w) { if (w.call == null) return w.s.startsWith("S390") || p.types.get(w.s) == null && !fnames().contains(w.s) && scopeOf(w.s) == null; Program.Fn g = p.at.get(w.call.target()); return g != null && g.block.equals("MACHINE"); }
    private Set<String> all; private Set<String> fnames() { if (all == null) { all = new HashSet<>(); for (Program.Name n : fn.calls) all.add(n.text()); for (Program.Var v : fn.vars) all.add(v.name()); for (Program.Var v : fn.globals) all.add(v.name()); } return all; }

    // ---- tokens
    private static final Lex.Tok EOF = new Lex.Tok(Lex.END, "", 0);
    private Lex.Tok at(int k) { return k < t.size() ? t.get(k) : EOF; }
    private Lex.Tok look() { return at(i); }
    private int line() { return i < t.size() ? t.get(i).line : t.isEmpty() ? 0 : t.get(t.size() - 1).line; }
    private boolean is(String s) { Lex.Tok k = look(); return k.kind == Lex.SIGN && k.s.equals(s); }
    private boolean word(String s) { Lex.Tok k = look(); return k.kind == Lex.NAME && k.s.equals(s); }
    private boolean take(String s) { if (is(s)) { i++; return true; } return false; }
    private void need(String s) { if (!take(s)) throw bad("'" + s + "' expected, found '" + look() + "'"); }
    private Lex.Bad bad(String s) { return new Lex.Bad(s, line()); }

    // ---- types
    private X.V scopeOf(String n) { for (Map<String, X.V> m : scope) { X.V v = m.get(n); if (v != null) return v; } return null; }
    private boolean typeAt(int k) { Lex.Tok w = at(k); if (w.kind != Lex.NAME || w.call != null) return false; if (SKIP.contains(w.s) || WORDS.contains(w.s)) return true; return scopeOf(w.s) == null && types.named(w.s) != null; }
    private Types.T base() {
        int un = 0, lo = 0; boolean sh = false, ch = false, in = false, any = false; Types.T n = null;
        while (look().kind == Lex.NAME) {
            String s = look().s; if (s.equals("struct") && at(i + 1).is("{")) { i++; return struct(); } if (s.equals("struct") && at(i + 2).is("{")) { i += 2; return struct(); } if (SKIP.contains(s)) { i++; continue; } if (!WORDS.contains(s)) { if (!any && n == null && (n = types.named(s)) != null) { i++; continue; } break; }
            if (n != null) break; any = true; i++; switch (s) { case "unsigned" -> un = 1; case "signed" -> un = 2; case "long" -> lo++; case "short" -> sh = true; case "char" -> ch = true; default -> in = true; }
        }
        if (n != null) return n; if (!any) throw bad("a type expected, found '" + look() + "'"); return ch ? un == 0 ? types.CHAR : types.named(un == 1 ? "uchar" : "schar") : sh ? types.named(un == 1 ? "ushort" : "short") : lo > 1 ? un == 1 ? types.UWIDE : types.WIDE : lo == 1 ? un == 1 ? types.ULONG : types.LONG : un == 1 ? types.UINT : types.INTEGER;
    }
    private Types.T struct() {
        need("{"); Types.T s = new Types.T(Types.STRUCT, 0, false, "struct"); s.fields = new HashMap<>(); int at = 0, al = 1; while (!take("}")) { Types.T b = base(); do { Decl d = declarator(b); int z = align(d.t); at = (at + z - 1) / z * z; al = Math.max(al, z); s.fields.put(d.name, new Types.Field(at, d.t)); at += d.t.size; } while (take(",")); need(";"); } s.size = (at + al - 1) / al * al; return s;
    }
    private static int align(Types.T t) { return t.kind == Types.ARRAY ? align(t.to) : t.kind == Types.STRUCT ? 8 : Math.max(1, Integer.highestOneBit(t.size)); }
    private record Decl(String name, Types.T t, Lex.Tok tok, int params, Types.T back) {}
    private Decl declarator(Types.T b) {
        while (true) { if (take("*")) b = types.pointer(b); else if (look().kind == Lex.NAME && (word("const") || word("volatile"))) i++; else break; }
        if (is("(") && (at(i + 1).is("*") || at(i + 1).is("("))) { int from = i; skip(); b = suffix(b); int end = i; i = from + 1; Decl d = declarator(b); need(")"); i = end; return d; }
        String n = null; Lex.Tok w = null; if (look().kind == Lex.NAME) { w = look(); n = w.s; i++; } int params = is("(") ? i : -1; return new Decl(n, suffix(b), w, params, b);
    }
    private void skip() { int d = 0; do { if (is("(")) d++; else if (is(")")) d--; if (i++ >= t.size()) throw bad("open bracket"); } while (d > 0); }
    private Types.T suffix(Types.T b) {
        if (is("(")) { skip(); return types.FUNCTION; } List<Integer> n = new ArrayList<>(); while (take("[")) { if (take("]")) { n.add(0); continue; } X x = conditional(); if (!(x instanceof X.Const c)) throw bad("size of an array"); n.add((int) c.c); need("]"); } for (int k = n.size() - 1; k >= 0; k--) b = types.array(b, n.get(k)); return b;
    }

    // ---- outside of functions
    private void outer() {
        if (take(";")) return; boolean def = word("typedef"); if (def) i++; Types.T b = base(); if (take(";")) return; Decl d = declarator(b); if (def) { d.t.name = d.t.name == null || d.t.kind == Types.STRUCT ? d.name : d.t.name; types.name(d.name, d.t); need(";"); return; }
        if (d.params >= 0 && is("{")) { int end = i; f = new Fun(); f.header = true; f.name = d.name; f.result = d.back; scope.push(new HashMap<>()); i = d.params; params(); i = end; h.own.put(f.name, f); body(); scope.pop(); return; }
        if (is("=")) { i++; List<Long> v = new ArrayList<>(); table(v); Types.T e = d.t.kind == Types.ARRAY ? d.t.to : d.t, w = d.t.kind == Types.ARRAY && d.t.count == 0 ? types.array(e, v.size()) : d.t; X.V x = new X.V(d.name, w); x.global = true; x.at = 0x100 + h.data.size() * 0x1000L; byte[] z = new byte[w.size]; for (int k = 0; k < v.size() && (k + 1) * e.size <= z.length; k++) World.put(z, k * e.size, e.size, v.get(k)); h.data.put(x.at, z); h.tables.put(d.name, x); }
        need(";");
    }
    private void table(List<Long> v) { if (take("{")) { while (!take("}")) { table(v); take(","); } } else { X x = conditional(); if (!(x instanceof X.Const c)) throw bad("a constant expected"); v.add(c.c); } }
    private void params() {
        need("("); if (word("void") && at(i + 1).is(")")) i++; int k = 0; while (!take(")")) { if (take("...")) { f.more = true; continue; } Types.T b = base(); Decl d = declarator(b); Types.T u = d.t.kind == Types.ARRAY ? types.pointer(d.t.to) : d.t; X.V v = new X.V(d.name == null ? "?" + k : d.name, u); v.line = line(); f.params.add(v); f.vars.add(v); scope.peek().put(v.name, v); k++; if (!is(")") && !is("...")) need(","); }
    }
    private Fun whole() {
        f = new Fun(); f.name = fn.name; scope.push(new HashMap<>()); Types.T b = base(); while (true) { if (take("*")) b = types.pointer(b); else break; }
        while (look().kind == Lex.NAME && at(i + 1).kind == Lex.NAME) i++;                       // the linkage by name
        if (look().kind != Lex.NAME) throw bad("the function's name expected"); i++; f.result = b; params(); for (int k = 0; k < f.params.size(); k++) { X.V v = f.params.get(k); for (Program.Var q : fn.vars) if (q.parameter() == k) v.info = q; if (v.info == null && k < fn.params.size()) v.info = fn.params.get(k); }
        body(); f.lines = fn.c.split("\n", -1).length; return f;
    }
    private static final java.util.regex.Pattern RAM = java.util.regex.Pattern.compile("[a-z]*Ram([0-9a-f]{8,16})");
    private static void assigned(X x) { if (x instanceof X.Var v) v.x.assigned = true; else if (x instanceof X.Part q) assigned(q.b); }
    private static boolean inStack(X.V v) { return v.info != null && !v.info.places().isEmpty() && v.info.places().get(0).space().equals("stack"); }
    /** variables beside one whose address is used are kept in storage as well: the address may lead to them */
    private void body() {
        code.clear(); labels.clear(); open.clear(); breaks = continues = null; choice = null; block(); emit(new Ins(RETURN, null, Math.max(0, at(i - 1).line)));
        for (Map.Entry<Ins, String> e : open.entrySet()) { Integer q = labels.get(e.getValue()); if (q == null) throw bad("no label " + e.getValue()); e.getKey().to = q; } f.code = code.toArray(new Ins[0]); int slot = f.slots; long mem = 0;
        if (!f.header) for (X.V v : f.vars) { var m = RAM.matcher(v.name); if (m.matches()) { v.global = v.taken = true; v.at = Long.parseUnsignedLong(m.group(1), 16); } }
        boolean near = false; if (!f.header) for (X.V v : f.vars) if ((v.taken || !v.t.scalar() || v.t.size > 8) && inStack(v)) near = true;
        for (X.V v : f.vars) {
            if (v.global) continue; if ((near || v.name.startsWith("in_stack_")) && !f.params.contains(v) && inStack(v)) v.taken = true;
            if (!v.taken && v.t.scalar() && v.t.size <= 8) { v.slot = slot++; continue; } Program.Place q = v.info == null || v.info.places().isEmpty() ? null : v.info.places().get(0); if (!f.header && q != null && q.space().equals("stack")) { v.stack = true; v.at = q.at() + (v.info.places().size() == 1 ? Math.max(0, q.size() - v.t.size) * 0 : 0); continue; } mem = mem + 15 & ~15; v.at = mem; mem += Math.max(1, v.t.size);
        }
        f.slots = slot; f.memory = mem + 15 & ~15;
    }
    private Ins emit(Ins x) { code.add(x); return x; }
    private void to(Ins x, int at) { x.to = at; }

    // ---- statements
    private void block() { need("{"); scope.push(new HashMap<>()); while (!take("}")) { if (i >= t.size()) throw bad("open block"); if (typeAt(i) && !at(i + 1).is(":")) declare(); else statement(); } scope.pop(); }
    private void declare() {
        Types.T b = base(); if (take(";")) return;
        do { Decl d = declarator(b); if (d.name == null) throw bad("a name expected"); X.V v = new X.V(d.name, d.t.kind == Types.CODE ? types.CHAR : d.t); v.line = d.tok.line; if (fn != null) for (Program.Var q : fn.vars) if ((q.name().equals(d.name) || plain(q.name()).equals(d.name)) && q.parameter() < 0) v.info = placed(q); v.known = d.name.startsWith("in_") || d.name.startsWith("unaff_"); v.extra = d.name.startsWith("extraout"); f.vars.add(v); scope.peek().put(d.name, v); if (is("=")) { int ln = line(); i++; if (is("{")) throw bad("a table in a function"); X x = assign(); emit(new Ins(EVAL, at(set(var(v), x), ln), ln)); } } while (take(",")); need(";");
    }
    /** the place that a name tells where the export has none: in_stack_0000083c, in_r0, unaff_r7 */
    private Program.Var placed(Program.Var q) {
        if (!q.places().isEmpty() && !q.places().get(0).space().equals("HASH") && !q.places().get(0).space().equals("unique")) return q; var m = java.util.regex.Pattern.compile("in_stack_([0-9a-f]{8,16})|(?:in|unaff)_r([0-9]+)").matcher(q.name()); if (!m.matches()) return q;
        Program.Place s = m.group(1) != null ? new Program.Place("stack", m.group(1).length() == 8 ? (int) Long.parseLong(m.group(1), 16) : Long.parseUnsignedLong(m.group(1), 16), q.length()) : new Program.Place("r" + m.group(2), Math.max(0, 8 - q.length()), q.length()); return new Program.Var(q.name(), q.type(), q.length(), List.of(s), q.parameter());
    }
    private static X at(X x, int line) { x.line = line; return x; }
    private void statement() {
        Lex.Tok w = look(); int ln = w.line;
        if (is("{")) { block(); return; } if (take(";")) return;
        if (w.kind == Lex.NAME && at(i + 1).is(":")) { if (w.s.equals("default")) { choice.to = code.size(); i += 2; return; } labels.put(w.s, code.size()); i += 2; if (!is("}")) statement(); return; }
        if (w.kind == Lex.NAME && w.call == null) switch (w.s) {
            case "if" -> { i++; need("("); X c = truth(expr()); need(")"); if (word("goto")) { i++; Ins j = emit(new Ins(WHEN, c, ln)); open.put(j, name()); need(";"); if (word("else")) { i++; statement(); } return; } Ins j = emit(new Ins(UNLESS, c, ln)); statement(); if (word("else")) { i++; Ins k = emit(new Ins(JUMP, null, ln)); j.to = code.size(); statement(); k.to = code.size(); } else j.to = code.size(); return; }
            case "while" -> { i++; List<Ins> b = breaks, c = continues; breaks = new ArrayList<>(); continues = new ArrayList<>(); int top = code.size(); need("("); X x = truth(expr()); need(")"); Ins j = emit(new Ins(UNLESS, x, ln)); statement(); emit(new Ins(JUMP, null, ln)).to = top; j.to = code.size(); done(top); breaks = b; continues = c; return; }
            case "do" -> { i++; List<Ins> b = breaks, c = continues; breaks = new ArrayList<>(); continues = new ArrayList<>(); int top = code.size(); statement(); int test = code.size(); if (!word("while")) throw bad("while expected"); int l2 = line(); i++; need("("); X x = truth(expr()); need(")"); need(";"); emit(new Ins(WHEN, x, l2)).to = top; done(test); breaks = b; continues = c; return; }
            case "for" -> {
                i++; need("("); scope.push(new HashMap<>()); if (!take(";")) { if (typeAt(i)) declare(); else { emit(new Ins(EVAL, expr(), ln)); need(";"); } } List<Ins> b = breaks, c = continues; breaks = new ArrayList<>(); continues = new ArrayList<>(); int top = code.size(); Ins j = null; if (!is(";")) j = emit(new Ins(UNLESS, truth(expr()), ln)); need(";"); X step = is(")") ? null : expr(); need(")");
                statement(); int next = code.size(); if (step != null) emit(new Ins(EVAL, step, ln)); emit(new Ins(JUMP, null, ln)).to = top; if (j != null) j.to = code.size(); done(next); breaks = b; continues = c; scope.pop(); return;
            }
            case "switch" -> {
                i++; need("("); X x = val(expr()); need(")"); Ins s = emit(new Ins(SWITCH, x, ln)); s.table = new HashMap<>(); Ins old = choice; List<Ins> b = breaks; choice = s; breaks = new ArrayList<>(); statement(); if (s.to < 0) s.to = code.size(); for (Ins k : breaks) k.to = code.size(); breaks = b; choice = old; return;
            }
            case "case" -> { i++; X x = conditional(); if (!(x instanceof X.Const c)) throw bad("a constant expected"); need(":"); choice.table.put(Types.norm(choice.x.t, c.c), code.size()); if (!is("}")) statement(); return; }
            case "goto" -> { i++; Ins j = emit(new Ins(JUMP, null, ln)); open.put(j, name()); need(";"); return; }
            case "break" -> { i++; need(";"); if (breaks == null) throw bad("break outside"); breaks.add(emit(new Ins(JUMP, null, ln))); return; }
            case "continue" -> { i++; need(";"); if (continues == null) throw bad("continue outside"); continues.add(emit(new Ins(JUMP, null, ln))); return; }
            case "return" -> { i++; X x = null; if (!is(";")) { x = expr(); x = f.result.kind == Types.VOID ? x : convert(val(x), f.result); } need(";"); emit(new Ins(RETURN, x, ln)); return; }
            default -> { }
        }
        X x = expr(); need(";"); emit(new Ins(EVAL, x, ln));
    }
    private void done(int next) { for (Ins k : breaks) k.to = code.size(); for (Ins k : continues) k.to = next; }
    private String name() { Lex.Tok w = look(); if (w.kind != Lex.NAME) throw bad("a label expected"); i++; return w.s; }

    // ---- values
    private X var(X.V v) { return at(new X.Var(v), line()); }
    private X val(X x) {
        if (x.t.kind == Types.ARRAY) { if (!x.place()) return x; taken(x); return at(new X.Addr(x, types.pointer(x.t.to)), x.line); }
        if (x.t.kind == Types.CODE && x instanceof X.Deref d) return at(new X.Deref(d.p, types.CHAR), x.line); return designator(x);
    }
    /** the name of a function, or a pointer to one, as what a call goes to; read as a value, a thing of type code is a byte */
    private X designator(X x) {
        if (x.t.kind == Types.CODE) { if (x instanceof X.Deref d) return at(new X.As(d.p, types.pointer(types.FUNCTION)), x.line); if (x instanceof X.Const c) return at(new X.Const(types.pointer(types.FUNCTION), c.c), x.line); taken(x); return at(new X.Addr(x, types.pointer(types.FUNCTION)), x.line); } return x;
    }
    private void taken(X x) { if (x instanceof X.Var v) v.x.taken = true; else if (x instanceof X.Part q) taken(q.b); }
    private X truth(X x) { x = val(x); return x.t.kind == Types.FLOAT || x.t.size > 8 ? at(new X.Truth(x, types.INTEGER), x.line) : x; }
    /** without a cast, a floating-point number in something of no known type stays the bits that it is */
    private static boolean bits(Types.T a, Types.T b) { return a.size == b.size && a.size <= 8 && (a.kind == Types.FLOAT && b.unknown && b.kind == Types.INT || b.kind == Types.FLOAT && a.unknown && a.kind == Types.INT); }
    private X convert(X x, Types.T to) {
        x = val(x); Types.T a = x.t; if (a == to || to.kind == Types.VOID) return to.kind == Types.VOID ? at(new X.As(x, to), x.line) : x; if (a.kind == Types.STRUCT && to.kind == Types.STRUCT || a.kind == Types.ARRAY || to.kind == Types.ARRAY || to.kind == Types.STRUCT) { if (a.size == to.size) return at(new X.As(x, to), x.line); if (a.kind == Types.STRUCT || a.kind == Types.ARRAY) return at(new X.Conv(x, to), x.line); }
        if (bits(a, to) && !(x instanceof X.Call)) return at(new X.As(x, to), x.line);
        if (to.kind == Types.CODE) return x; if (a.kind == Types.VOID && x instanceof X.Deref d && to.scalar() && to.kind != Types.VOID) return at(new X.Deref(d.p, to), x.line); if (a.kind == Types.VOID) throw new Lex.Bad("a value of no type is used", x.line); if (x instanceof X.Call c && to.kind == Types.FLOAT && a.unknown) { c.want = to; c.t = to; return c; }
        if (x instanceof X.Const c && a.size <= 8 && to.size <= 8 && a.whole() && to.whole()) return at(new X.Const(to, Types.norm(to, c.c)), x.line);
        if (a.whole() && to.whole() && a.size == to.size && a.size <= 8 && (a.signed && a.kind == Types.INT) == (to.signed && to.kind == Types.INT)) return at(new X.As(x, to), x.line); return at(new X.Conv(x, to), x.line);
    }
    private Types.T promote(Types.T a) { if (a.kind == Types.POINTER) return types.ULONG; if (a.kind == Types.FLOAT || a.size >= 8 || a.size == 4) return a; if (a.size < 4) return types.INTEGER; return a.signed ? types.WIDE : types.UWIDE; }
    private Types.T common(Types.T a, Types.T b) {
        if (a.kind == Types.FLOAT || b.kind == Types.FLOAT) return a.kind == Types.FLOAT && b.kind == Types.FLOAT ? a.size >= b.size ? a : b : a.kind == Types.FLOAT ? a : b; a = promote(a); b = promote(b); if (a.size != b.size) return a.size > b.size ? a : b; return !a.signed ? a : !b.signed ? b : a;
    }
    private int size(Types.T p) { return p.to.kind == Types.VOID || p.to.kind == Types.CODE ? 1 : Math.max(1, p.to.size); }
    private X number(X x) { return x.t.kind == Types.ARRAY && x.t.size > 0 && x.t.size <= 32 && x.t.to.unknown ? at(new X.As(x, x.t.size == 16 ? types.UHUGE : new Types.T(Types.INT, x.t.size, false, "undefined" + x.t.size)), x.line) : x; }
    private X binary(int op, X a, X b, int ln) {
        if (a.t.size > 8 && b.t.size > 8 && a.t.kind != Types.FLOAT && b.t.kind != Types.FLOAT) { a = number(a); b = number(b); }
        a = val(a); b = val(b); if (a.t.kind == Types.VOID || b.t.kind == Types.VOID) throw new Lex.Bad("a value of no type is used", ln); boolean pa = a.t.kind == Types.POINTER, pb = b.t.kind == Types.POINTER;
        if (op == X.ADD && (pa || pb) && !(pa && pb)) { X q = pa ? a : b, n = pa ? b : a; return at(new X.Move(q, n, size(q.t)), ln); } if (op == X.SUB && pa && !pb) return at(new X.Move(a, b, -size(a.t)), ln); if (op == X.SUB && pa) return at(new X.Distance(a, b, size(a.t), types.LONG), ln);
        if (op == X.SHL || op == X.SHR) { Types.T c = promote(a.t); if (c.kind == Types.FLOAT) throw new Lex.Bad("shift of a floating-point number", ln); return at(new X.Bin(op, convert(a, c), b.t.size > 8 ? convert(b, types.UWIDE) : b, c, c), ln); }
        if (op >= X.LT) { if (piece(a) && b.t.kind == Types.INT && b.t.signed) a = at(new X.As(a, signed(a.t)), a.line); else if (piece(b) && a.t.kind == Types.INT && a.t.signed) b = at(new X.As(b, signed(b.t)), b.line); } Types.T c = pa || pb ? types.ULONG : common(a.t, b.t); X x = new X.Bin(op, convert(a, c), convert(b, c), c, op >= X.EQ ? types.INTEGER : c); x = at(x, ln); if (a instanceof X.Const && b instanceof X.Const && c.whole() && c.size <= 8) return at(new X.Const(x.t, x.v(null)), ln); return x;
    }
    /** what a pointer to nothing in particular points to is as wide as the other side */
    /** functions of the header that stand for instructions which change registers besides: what they leave there the text does not tell */
    private static final java.util.regex.Pattern LEAVES = java.util.regex.Pattern.compile("^str|^stp|^copy_padded|search|translate_and|compare_padded|compare_long|checksum|convert"); private boolean leaves;
    private int letter;
    private X width(X x, X other) { if (x instanceof X.Deref d && x.t.kind == Types.VOID && other instanceof X.Const c) { if (c.letter) return at(new X.Deref(d.p, types.CHAR), x.line); throw new Lex.Bad("the width of a store is not told", x.line); } return x instanceof X.Deref d && x.t.kind == Types.VOID && other.t.kind != Types.VOID && other.t.scalar() ? at(new X.Deref(d.p, other.t), x.line) : x; }
    private static boolean piece(X x) { return x instanceof X.Part && x.t.unknown && x.t.size <= 8; }
    private Types.T signed(Types.T t) { return switch (t.size) { case 1 -> types.named("sbyte"); case 2 -> types.named("short"); case 4 -> types.INTEGER; case 8 -> types.WIDE; default -> t; }; }
    private X set(X l, X r) {
        if (!l.place()) throw new Lex.Bad("cannot be assigned to", line()); if (l.t.kind == Types.CODE && l instanceof X.Deref d) l = at(new X.Deref(d.p, types.CHAR), l.line); l = width(l, r); r = width(r, l); assigned(l); if (l.t.kind == Types.ARRAY || l.t.kind == Types.STRUCT) { if (r.t.kind == Types.ARRAY && r.place() || r.t.size == l.t.size) return new X.Set(l, r.t.size == l.t.size ? new X.As(r, l.t) : new X.Conv(r, l.t), false); return new X.Set(l, new X.Conv(val(r), l.t), false); } return new X.Set(l, convert(r, l.t), false);
    }
    private X change(X l, int op, X r, boolean old, int ln) {
        if (l instanceof X.Var) { X.Set s = (X.Set) set(l, binary(op, l, r, ln)); return at(old ? new X.Set(l, s.e, true) : s, ln); } if (l instanceof X.Part q && q.b instanceof X.Var) { X.Set s = (X.Set) set(l, binary(op, l, r, ln)); return at(old ? new X.Set(l, s.e, true) : s, ln); }
        X.Held held = new X.Held(f.slots++, l.t); X.Set s = (X.Set) set(held, binary(op, held, r, ln)); s.line = ln; return at(new X.Hold(l, held.slot, old ? at(new X.Set(held, s.e, true), ln) : s), ln);
    }
    private X expr() { X x = assign(); while (is(",")) { int ln = line(); i++; x = at(new X.Seq(x, assign()), ln); } return x; }
    private X assign() {
        X l = conditional(); Lex.Tok w = look(); if (w.kind != Lex.SIGN) return l; int ln = w.line;
        switch (w.s) { case "=" -> { i++; X r = assign(); return at(set(l, r), ln); } case "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>=" -> { i++; X r = assign(); return change(l, switch (w.s) { case "+=" -> X.ADD; case "-=" -> X.SUB; case "*=" -> X.MUL; case "/=" -> X.DIV; case "%=" -> X.REM; case "&=" -> X.AND; case "|=" -> X.OR; case "^=" -> X.XOR; case "<<=" -> X.SHL; default -> X.SHR; }, r, false, ln); } default -> { return l; } }
    }
    private X conditional() {
        X c = level(0); if (!is("?")) return c; int ln = line(); i++; X a = val(expr()); need(":"); X b = val(conditional()); if (c instanceof X.Const k) return k.c != 0 ? a : b; Types.T u = a.t.kind == Types.POINTER ? a.t : b.t.kind == Types.POINTER ? b.t : a.t.scalar() && b.t.scalar() ? common(a.t, b.t) : a.t; return at(new X.If(truth(c), u.scalar() ? convert(a, u) : a, u.scalar() ? convert(b, u) : b), ln);
    }
    private static final String[][] LEVELS = { { "||" }, { "&&" }, { "|" }, { "^" }, { "&" }, { "==", "!=" }, { "<", "<=", ">", ">=" }, { "<<", ">>" }, { "+", "-" }, { "*", "/", "%" } };
    private X level(int k) {
        if (k == LEVELS.length) return unary(); X a = level(k + 1);
        while (look().kind == Lex.SIGN) {
            String s = look().s; boolean on = false; for (String o : LEVELS[k]) if (o.equals(s)) on = true; if (!on) break; int ln = line(); i++; X b = level(k + 1);
            if (k < 2) { a = at(new X.Logic(truth(a), truth(b), k == 1, types.INTEGER), ln); continue; }
            a = binary(switch (s) { case "|" -> X.OR; case "^" -> X.XOR; case "&" -> X.AND; case "==" -> X.EQ; case "!=" -> X.NE; case "<" -> X.LT; case "<=" -> X.LE; case ">" -> X.GT; case ">=" -> X.GE; case "<<" -> X.SHL; case ">>" -> X.SHR; case "+" -> X.ADD; case "-" -> X.SUB; case "*" -> X.MUL; case "/" -> X.DIV; default -> X.REM; }, a, b, ln);
        }
        return a;
    }
    private X unary() {
        Lex.Tok w = look(); int ln = w.line; if (w.kind == Lex.SIGN) switch (w.s) {
            case "!" -> { i++; X x = truth(unary()); return x instanceof X.Const c ? at(new X.Const(types.INTEGER, c.c == 0 ? 1 : 0), ln) : at(new X.Bin(X.EQ, x, new X.Const(x.t, 0), x.t, types.INTEGER), ln); }
            case "~", "-", "+" -> { i++; X x = val(unary()); Types.T c = promote(x.t); x = convert(x, c); if (w.s.equals("+")) return x; X n = at(new X.Neg(x, w.s.equals("~"), c), ln); return x instanceof X.Const && c.size <= 8 ? at(new X.Const(c, n.v(null)), ln) : n; }
            case "*" -> { i++; X x = val(unary()); if (x.t.unknown && x.t.kind == Types.INT && x.t.size == p.pointer) x = at(new X.As(x, types.pointer(types.VOIDS)), ln); if (x.t.kind != Types.POINTER) throw new Lex.Bad("* of something that is no pointer", ln); return at(new X.Deref(x, x.t.to), ln); }
            case "&" -> { i++; X x = unary(); if (x.t.kind == Types.CODE || x instanceof X.Const && x.t.kind == Types.POINTER) return designator(x); if (!x.place()) throw new Lex.Bad("& of something that has no address", ln); taken(x); return x instanceof X.Deref d ? at(new X.As(d.p, types.pointer(x.t)), ln) : at(new X.Addr(x, types.pointer(x.t)), ln); }
            case "++", "--" -> { i++; X x = unary(); return change(x, w.s.equals("++") ? X.ADD : X.SUB, new X.Const(types.INTEGER, 1), false, ln); }
            case "(" -> { if (typeAt(i + 1)) { i++; Types.T b = base(); Decl d = declarator(b); if (d.t.kind == Types.CODE) d = new Decl(d.name, types.CHAR, d.tok, d.params, d.back); need(")"); X x = unary(); if (d.t.kind == Types.STRUCT || d.t.kind == Types.ARRAY) return at(new X.As(x, d.t), ln); x = val(x); return at(bits(x.t, d.t) ? new X.Conv(x, d.t) : convert(x, d.t), ln); } }
            default -> { }
        }
        if (w.kind == Lex.NAME && w.s.equals("sizeof")) { i++; if (is("(") && typeAt(i + 1)) { i++; Types.T b = base(); Decl d = declarator(b); need(")"); return at(new X.Const(types.ULONG, d.t.size), ln); } return at(new X.Const(types.ULONG, unary().t.size), ln); }
        return postfix(primary());
    }
    private X postfix(X x) {
        while (look().kind == Lex.SIGN) {
            int ln = line();
            if (take("[")) { X k = expr(); need("]"); X q = binary(X.ADD, x, k, ln); if (q.t.kind != Types.POINTER) throw new Lex.Bad("[] of something that is no pointer", ln); x = at(new X.Deref(q, q.t.to), ln); }
            else if (take(".")) x = member(x, ln); else if (take("->")) { X q = val(x); if (q.t.kind != Types.POINTER) throw new Lex.Bad("-> of something that is no pointer", ln); x = member(at(new X.Deref(q, q.t.to), ln), ln); }
            else if (is("(")) x = call(null, null, x, ln);
            else if (take("++")) x = change(x, X.ADD, new X.Const(types.INTEGER, 1), true, ln); else if (take("--")) x = change(x, X.SUB, new X.Const(types.INTEGER, 1), true, ln); else break;
        }
        return x;
    }
    private X member(X x, int ln) {
        String n = name(); Types.Field q = x.t.fields == null ? null : x.t.fields.get(n); if (q != null) return at(new X.Part(x, q.at(), q.type()), ln);
        if (n.matches("_\\d+_\\d+_")) { String[] s = n.split("_"); int o = Integer.parseInt(s[1]), z = Integer.parseInt(s[2]); if (o + z > x.t.size && x.t.size > 0) throw new Lex.Bad("a part outside of its variable: " + n, ln); Types.T u = types.named("undefined" + z); return at(new X.Part(x, o, u != null ? u : types.array(types.named("undefined"), z)), ln); } throw new Lex.Bad("no field " + n + " in " + x.t, ln);
    }
    private X primary() {
        Lex.Tok w = look(); int ln = w.line; i++;
        switch (w.kind) {
            case Lex.NUMBER -> { return at(number(w.s), ln); }
            case Lex.CHARACTER -> { letter = i; char c = w.s.isEmpty() ? 0 : w.s.charAt(0); int v = c & 255; return at(new X.Const(types.INTEGER, types.signedChar ? (byte) v : v & 255, true), ln); }
            case Lex.TEXT -> { long a = w.text >= 0 && w.text < fn.texts.size() ? fn.texts.get(w.text) : -1; while (look().kind == Lex.TEXT) i++; if (a != -1 && p.literals != 0 && p.block(a) == null) { a = p.literals + f.literalBytes; byte[] b = new byte[w.s.length() + 1]; for (int k = 0; k < w.s.length(); k++) b[k] = (byte) (p.ascii ? w.s.charAt(k) : Ebcdic.of(w.s.charAt(k))); f.literalBytes += b.length; f.own.put(a, b); return at(new X.Const(types.pointer(types.CHAR), a), ln); } if (a == -1) { if (look().is(",") || look().is(")")) return at(new X.Gap("text without address: " + w.s, types.pointer(types.CHAR)), ln); throw new Lex.Bad("a text without address", ln); } if (!p.ascii && w.s.length() > 1 && p.block(a) != null) { byte[] b = p.read(a, 2); if (b != null && b[0] == w.s.charAt(0) && b[1] == w.s.charAt(1)) p.ascii = true; } f.literals.add(a); f.literalTexts.add(w.s); return at(new X.Const(types.pointer(types.CHAR), a), ln); }
            case Lex.SIGN -> { if (w.s.equals("(")) { X x = expr(); need(")"); return x; } }
            case Lex.NAME -> { return named(w, ln); }
            default -> { }
        }
        i--; throw bad("found '" + w + "'");
    }
    private X number(String s) {
        int e = s.length(); boolean u = false, l = false, f = false; boolean hex = s.startsWith("0x") || s.startsWith("0X"); boolean real = !hex && (s.indexOf('.') >= 0 || s.indexOf('e') >= 0 || s.indexOf('E') >= 0);
        while (e > 1) { char c = s.charAt(e - 1); if (c == 'U' || c == 'u') { u = true; e--; } else if (c == 'L' || c == 'l') { l = true; e--; } else if (real && (c == 'f' || c == 'F')) { f = true; e--; } else break; } s = s.substring(0, e);
        if (real) return f ? new X.Const(types.SINGLE, Float.floatToRawIntBits(Float.parseFloat(s)) & 0xffffffffL) : new X.Const(types.DOUBLE, Double.doubleToRawLongBits(Double.parseDouble(s)));
        java.math.BigInteger b = hex ? new java.math.BigInteger(s.substring(2), 16) : s.length() > 1 && s.charAt(0) == '0' ? new java.math.BigInteger(s, 8) : new java.math.BigInteger(s); int n = b.bitLength(); long v = b.longValue(); Types.T big = types.pointer == 8 ? types.LONG : types.WIDE, ubig = types.pointer == 8 ? types.ULONG : types.UWIDE;
        if (n <= 31 && !l) return new X.Const(u ? types.UINT : types.INTEGER, v); if (n == 32 && !l && (hex || u)) return new X.Const(types.UINT, v); if (n <= 63) return new X.Const(u ? ubig : big, v); return new X.Const(ubig, v);
    }
    private X global(Program.Var g, int ln) {
        if (g.ram() && (g.name().matches("(thunk_)*FUN_[0-9a-f]+") || p.at.get(g.places().get(0).at()) != null && p.at.get(g.places().get(0).at()).names.contains(g.name()))) return at(new X.Const(types.FUNCTION, g.places().get(0).at()), ln); Types.T u = types.parse(g.type()); String low = g.name().replaceAll("_[0-9a-f]{8,16}$", "").toLowerCase(); if ((u == null || u.size == 1 && u.unknown) && !low.equals(g.name()) && !low.startsWith("undefined") && types.named(low) != null && g.name().startsWith(low.toUpperCase())) u = types.named(low); if (g.type().equals("string") || g.type().equals("TerminatedCString")) u = types.array(types.CHAR, g.places().isEmpty() ? 1 : Math.max(1, g.places().get(0).size())); if (u == null || u.kind == Types.VOID) { u = types.named("undefined" + Math.max(1, Math.min(8, g.length()))); } if (u.kind == Types.CODE && g.places().isEmpty()) throw new Lex.Bad("no place for " + g.name(), ln); if (u.kind == Types.ARRAY && u.size == 0 || u.size == 0) u = types.array(types.named("undefined"), Math.max(1, g.length()));
        if (g.places().isEmpty()) throw new Lex.Bad("no place for " + g.name(), ln); Program.Place q = g.places().get(0); X.V v = scopeOf("\0" + g.name()); if (v == null) { v = new X.V(g.name(), u); v.info = g; if (q.space().equals("ram")) { v.global = true; v.taken = true; v.at = q.at(); } else if (q.space().equals("stack")) { v.stack = true; v.taken = true; v.at = q.at(); } else { v.known = true; f.vars.add(v); } scope.peekLast().put("\0" + g.name(), v); } return at(new X.Var(v), ln);
    }
    private X named(Lex.Tok w, int ln) {
        X.V v = w.call != null ? null : scopeOf(w.s); if (v != null) { if (v.extra && v.bound == -3) v.bound = leaves ? -2 : f.calls.size() - 1; return at(new X.Var(v), ln); }
        if (w.s.matches("stack0x[0-9a-f]+")) { long a = w.s.length() == 15 ? (int) Long.parseLong(w.s.substring(7), 16) : Long.parseUnsignedLong(w.s.substring(7), 16); return at(new X.Var(own(w.s, new Program.Place("stack", a, 1), types.named("undefined"))), ln); }
        if (w.s.matches("register0x[0-9a-f]+")) { int a = Integer.parseInt(w.s.substring(10), 16); if (a < 128) return at(new X.Var(own(w.s, new Program.Place("r" + a / 8, a % 8, types.pointer), types.pointer(types.named("undefined")))), ln); }
        if (w.call != null) { if (is("(")) return call(w, w.s, null, ln); long a = w.call.target(); Program.Var g = names.get(w.s); if (a < 0 && g != null) return global(g, ln); if (a < 0) throw new Lex.Bad("no address for " + w.s, ln); return at(new X.Const(types.FUNCTION, a), ln); }
        if (is("(")) return call(w, w.s, null, ln); Program.Var g = names.get(w.s); if (g != null) return global(g, ln); Long c = types.constant(w.s); if (c != null) return at(new X.Const(types.INTEGER, c), ln);
        switch (w.s) { case "true" -> { return at(new X.Const(types.named("bool"), 1), ln); } case "false" -> { return at(new X.Const(types.named("bool"), 0), ln); } case "NULL" -> { return at(new X.Const(types.pointer(types.VOIDS), 0), ln); } case "INFINITY" -> { return at(new X.Const(types.DOUBLE, Double.doubleToRawLongBits(Double.POSITIVE_INFINITY)), ln); } case "NAN" -> { return at(new X.Const(types.DOUBLE, 0x7ff8000000000000L), ln); } default -> { } }
        throw new Lex.Bad("unknown name " + w.s, ln);
    }
    /** a variable that the text does not declare */
    private X.V own(String n, Program.Place q, Types.T t) { X.V v = scopeOf("\0" + n); if (v == null) { v = new X.V(n, t); v.info = new Program.Var(n, "", q.size(), List.of(q), -1); if (q.space().equals("stack")) { v.stack = true; v.taken = true; v.at = q.at(); } else { v.known = true; f.vars.add(v); } scope.peekLast().put("\0" + n, v); } return v; }
    private X call(Lex.Tok w, String n, X to, int ln) {
        need("("); List<X> a = new ArrayList<>(); boolean pieces = w != null && w.call == null && SIZES.matcher(n).matches(); while (!take(")")) { X q = assign(); a.add(val(pieces ? number(q) : q)); if (!is(")")) need(","); } X[] x = a.toArray(new X[0]);
        if (w != null && w.call == null) { X q = special(n, x, ln); if (q != null) return at(q, ln); Fun own = h.own.get(n); if (own != null) { if (own.params.size() != x.length) throw new Lex.Bad(n + " with " + x.length + " arguments in place of " + own.params.size(), ln); for (int k = 0; k < x.length; k++) x[k] = convert(x[k], own.params.get(k).t); if (LEAVES.matcher(n).find()) leaves = true; return at(new X.Own(own, x), ln); } if (names.get(n) != null) { to = val(global(names.get(n), ln)); } else return at(new X.Gap(n, result(null, ln)), ln); }
        Program.Name nm = w == null ? null : w.call; Types.T u = result(nm, ln); X.Call c = new X.Call(nm, n, to == null ? null : designator(to), x, u); c.line = ln; c.index = f.calls.size(); f.calls.add(c); leaves = false; Program.Fn g = nm == null ? null : p.at.get(nm.target());
        if (g != null) for (int k = 0; k < x.length && k < g.params.size(); k++) { Types.T pt = types.parse(g.params.get(k).type()); if (pt != null && pt.scalar() && x[k].t.scalar() && pt.size <= 8 && x[k].t.size <= 8) { x[k] = convert(x[k], pt); } } return c;
    }
    /** the type of a call's result: by the callee's own prototype, or by the size that the decompiler took */
    private Types.T result(Program.Name n, int ln) {
        Program.Fn g = n == null ? null : p.at.get(n.target()); Types.T u = g == null || g.returns == null ? null : types.parse(g.returns.type()); if (u != null && !(u.unknown && u.name.equals("undefined"))) return u;
        if (n != null) for (Program.Call c : fn.ops) if (c.site() == n.site() && c.output() > 0) { u = types.named("undefined" + c.output()); if (u != null) return u; } return types.named(types.pointer == 8 ? "undefined8" : "undefined4");
    }
    private static final java.util.regex.Pattern SIZES = java.util.regex.Pattern.compile("(CONCAT|SUB|ZEXT|SEXT|SBORROW|SCARRY|CARRY)(\\d+)");
    private X special(String n, X[] a, int ln) {
        if (n.equals("push_linkage_stack") || n.equals("pop_linkage_stack")) return new X.Const(types.INTEGER, 0);
        java.util.regex.Matcher m = SIZES.matcher(n);
        if (m.matches()) {
            String k = m.group(1), d = m.group(2); boolean one = k.endsWith("ORROW") || k.endsWith("CARRY"); if (a.length != (k.equals("ZEXT") || k.equals("SEXT") ? 1 : 2)) throw new Lex.Bad(n + " with " + a.length + " arguments", ln); if (one) return new X.Special(k, a, Integer.parseInt(d), 0, types.named("bool"));
            int p = 0, q = 0; for (int c = 1; c < d.length(); c++) { if (d.charAt(c) == '0') continue; int x = Integer.parseInt(d.substring(0, c)), y = Integer.parseInt(d.substring(c)); boolean good = x == a[0].t.size && (!k.equals("CONCAT") || y == a[1].t.size); if (p == 0 || good) { p = x; q = y; } if (good) break; }
            int z = k.equals("CONCAT") ? p + q : q; Types.T u = types.named(k.equals("SEXT") ? "int" + z : "uint" + z); if (z == 1 || z == 2 || z == 4 || z == 8 || u == null) u = z == 1 ? types.named(k.equals("SEXT") ? "sbyte" : "byte") : z == 2 ? types.named(k.equals("SEXT") ? "short" : "ushort") : z == 4 ? k.equals("SEXT") ? types.INTEGER : types.UINT : z == 8 ? k.equals("SEXT") ? types.WIDE : types.UWIDE : types.array(types.named("undefined"), z);
            if (u.kind == Types.ARRAY) { Types.T b = new Types.T(Types.INT, z, false, "undefined" + z); b.unknown = true; u = b; } return new X.Special(k, a, p, q, u);
        }
        switch (n) {
            case "POPCOUNT", "LZCOUNT" -> { return new X.Special(n, a, 0, 0, types.INTEGER); } case "NAN" -> { return a.length == 0 ? new X.Const(types.DOUBLE, 0x7ff8000000000000L) : new X.Special(n, a, 0, 0, types.named("bool")); } case "ABS", "SQRT", "FLOOR", "CEIL", "ROUND" -> { return new X.Special(n, a, 0, 0, a[0].t); }
            case "__builtin_trap", "trap" -> { return new X.Special("trap", a, 0, 0, types.VOIDS); } case "builtin_strncpy" -> { return new X.Special("copy", new X[] { a[0], a[1], a[2] }, 0, 1, a[0].t); } case "builtin_memcpy" -> { return new X.Special("copy", a, 0, 0, a[0].t); } case "long_to_packed" -> { return new X.Special("packed16", a, 0, 0, types.named("undefined16")); }
            case "hex_add", "hex_subtract", "hex_add_unnormalized", "hex_subtract_unnormalized", "hex_multiply", "hex_divide" -> { int z = Math.max(a[0].t.size, a[1].t.size); boolean s = z == 4 && !(a[0] instanceof X.Const && a[1] instanceof X.Const); return new X.Special(n, a, 0, s ? 4 : 8, types.named(s ? "undefined4" : "undefined8")); } case "hex_compare" -> { X big = a[0] instanceof X.Const ? a[1] : a[0]; return new X.Special(n, a, 0, big.t.size == 4 ? 4 : 8, types.INTEGER); }
            case "hex_multiply_long" -> { return new X.Special(n, a, 0, 4, types.named("undefined8")); } case "hex_halve", "hex_integer" -> { return new X.Special(n, a, 0, a[0].t.size == 4 ? 4 : 8, types.named(a[0].t.size == 4 ? "undefined4" : "undefined8")); } case "hex_from_int", "hex_from_long" -> { return new X.Special(n, a, 0, 8, types.named("undefined8")); } case "hex_round" -> { return new X.Special(n, a, 0, 8, types.named("undefined4")); } case "hex_to_int" -> { return new X.Special(n, a, 0, a[0].t.size == 4 ? 4 : 8, types.INTEGER); } case "hex_to_long" -> { return new X.Special(n, a, 0, a[0].t.size == 4 ? 4 : 8, types.WIDE); }
            default -> { return null; }
        }
    }
}
