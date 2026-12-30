package check;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.util.*;

/** What CheckExport.java wrote about one program: its storage as loaded, its functions and what the text of each of them is about. */
final class Program {
    /** a stretch of storage; bytes is null where nothing was loaded */
    record Block(String name, long start, long length, boolean writable, boolean code, byte[] bytes) { boolean has(long a) { return a >= start && a < start + length; } }
    /** one piece of a variable: a register (byte within it), the stack (offset from the stack pointer at the entry), storage, or a constant */
    record Place(String space, long at, int size) {
        int register() { return space.length() > 1 && space.charAt(0) == 'r' && Character.isDigit(space.charAt(1)) ? Integer.parseInt(space.replaceAll("\\D", "")) : -1; }
        int fregister() { return space.length() > 1 && (space.charAt(0) == 'f' || space.charAt(0) == 'v') && Character.isDigit(space.charAt(1)) ? Integer.parseInt(space.replaceAll("\\D", "")) : -1; }
    }
    record Var(String name, String type, int length, List<Place> places, int parameter) {
        boolean stack() { return !places.isEmpty() && places.get(0).space().equals("stack"); }
        boolean ram() { return !places.isEmpty() && places.get(0).space().equals("ram"); }
    }
    /** a name of a function as it stands in the text: where the call is, whom it calls (-1: not known) */
    record Name(String text, long site, long target) {}
    record Call(long site, long target, int inputs, int output) {}
    static final class Fn {
        String name, source, block, convention, model, c, error; long entry; List<String> names = new ArrayList<>(); boolean external, varargs, noreturn, done; long thunk = -1; String thunkName;
        List<Var> params = new ArrayList<>(), vars = new ArrayList<>(), globals = new ArrayList<>(), more = new ArrayList<>(); Var returns, result; List<long[]> body = new ArrayList<>(), cover = new ArrayList<>(); List<long[]> assumed = new ArrayList<>();
        List<Name> calls = new ArrayList<>(); List<Call> ops = new ArrayList<>(); List<Long> texts = new ArrayList<>(); long[] lines = new long[0];
        boolean in(long a) { for (long[] b : body) if (a >= b[0] && a < b[0] + b[1]) return true; return false; }
        @Override public String toString() { return name + "@" + Long.toHexString(entry); }
    }
    /** where the texts are kept that stand in no block, and whether the texts of the program are ASCII */
    long literals; boolean ascii;
    record Field(int at, String type, int length, String name) {}
    record Type(String name, int length, boolean union, List<Field> fields, String is, Map<String, Long> values, boolean code) {}

    String file, name, language, cspec, convention, stackPointer, format, md5 = ""; int pointer; boolean signedChar; Map<String, String> options = new HashMap<>();
    final List<Block> blocks = new ArrayList<>(); final List<Fn> functions = new ArrayList<>(); final Map<Long, Fn> at = new HashMap<>(); final Map<String, Type> types = new LinkedHashMap<>();
    long statics;                                     // the static area, 0 where there is none

    boolean wide() { return pointer == 8; }
    Block block(long a) { for (Block b : blocks) if (b.has(a)) return b; return null; }
    /** a stretch of bytes as loaded, null where nothing was loaded */
    byte[] read(long a, int n) { Block b = block(a); if (b == null || b.bytes == null || a + n > b.start + b.length) return null; int o = (int) (a - b.start); return Arrays.copyOfRange(b.bytes, o, o + n); }

    static Program load(Path p) throws IOException {
        Program g = new Program(); g.file = p.toString(); String n = p.getFileName().toString(); g.name = n.endsWith(".jsonl") ? n.substring(0, n.length() - 6) : n;
        byte[] mem = Files.readAllBytes(p.resolveSibling(g.name + ".mem")); boolean first = true;
        for (String l : Files.readAllLines(p, StandardCharsets.UTF_8)) {
            if (l.isEmpty()) continue; Map<String, Object> m = Json.map(Json.parse(l));
            if (first) { g.head(m, mem); first = false; } else if (m.containsKey("function")) g.function(m); else if (m.containsKey("type")) g.type(m);
        }
        if (first) throw new IOException("the export is empty");
        for (Fn f : g.functions) { Fn o = g.at.get(f.entry); if (o == null || o.c == null) g.at.put(f.entry, f); }
        return g;
    }
    private void head(Map<String, Object> m, byte[] mem) {
        language = Json.str(m.get("language")); cspec = Json.str(m.get("cspec")); convention = Json.str(m.get("convention")); stackPointer = Json.str(m.get("stackpointer")); pointer = (int) Json.num(m.get("pointer")); signedChar = Boolean.TRUE.equals(m.get("signedchar"));
        format = Json.str(m.get("format")); md5 = Json.str(m.get("md5"));
        for (Object o : Json.list(m.get("options"))) { List<Object> l = Json.list(o); options.put(Json.str(l.get(0)), Json.str(l.get(1))); }
        try { statics = Long.parseUnsignedLong(options.getOrDefault("Static area", "0"), 16); } catch (NumberFormatException e) { statics = 0; }
        for (Object o : Json.list(m.get("blocks"))) {
            List<Object> l = Json.list(o); long start = Json.num(l.get(1)), len = Json.num(l.get(2)), at = Json.num(l.get(4)); byte[] b = at < 0 ? null : Arrays.copyOfRange(mem, (int) at, (int) (at + len));
            blocks.add(new Block(Json.str(l.get(0)), start, len, Json.str(l.get(3)).contains("w"), Json.str(l.get(3)).contains("x"), b));
        }
    }
    private static List<Place> places(Object o) { List<Place> r = new ArrayList<>(); for (Object x : Json.list(o)) { if (x == null) continue; List<Object> l = Json.list(x); r.add(new Place(Json.str(l.get(0)), Json.num(l.get(1)), (int) Json.num(l.get(2)))); } return r; }
    private static Var var(Object o, int k) { List<Object> l = Json.list(o); return new Var(Json.str(l.get(0)), Json.str(l.get(1)), (int) Json.num(l.get(2)), places(l.get(3)), l.size() > 4 ? (int) Json.num(l.get(4)) : k); }
    private static Var plain(Object o) { List<Object> l = Json.list(o); return l.isEmpty() ? null : new Var("", Json.str(l.get(0)), (int) Json.num(l.get(1)), places(l.get(2)), -1); }
    private static List<long[]> ranges(Object o) { List<long[]> r = new ArrayList<>(); for (Object x : Json.list(o)) { List<Object> l = Json.list(x); r.add(new long[] { Json.num(l.get(0)), Json.num(l.get(1)) }); } return r; }
    private void function(Map<String, Object> m) {
        Fn f = new Fn(); f.name = Json.str(m.get("function")); f.entry = Json.num(m.get("entry")); f.block = Json.str(m.get("block")); f.convention = Json.str(m.get("convention")); f.model = Json.str(m.get("model")); f.c = (String) m.get("c"); f.error = Json.str(m.get("error"));
        for (Object o : Json.list(m.get("names"))) f.names.add(Json.str(o)); f.external = Boolean.TRUE.equals(m.get("external")); f.varargs = Boolean.TRUE.equals(m.get("varargs")); f.noreturn = Boolean.TRUE.equals(m.get("noreturn")); f.done = Boolean.TRUE.equals(m.get("done"));
        List<Object> t = Json.list(m.get("thunk")); if (!t.isEmpty()) { f.thunkName = Json.str(t.get(0)); f.thunk = Json.num(t.get(1)); }
        int k = 0; for (Object o : Json.list(m.get("params"))) f.params.add(var(o, k++)); f.returns = plain(m.get("returns")); f.result = plain(m.get("result")); f.body = ranges(m.get("body")); f.cover = ranges(m.get("cover"));
        f.source = (String) m.get("source"); for (Object o : Json.list(m.get("variables"))) f.vars.add(var(o, -1)); if (f.params.isEmpty() && "DEFAULT".equals(f.source) && f.c != null) { List<Var> own = new ArrayList<>(); for (Var v : f.vars) if (v.parameter() >= 0) own.add(v); own.sort(Comparator.comparingInt(Var::parameter)); boolean all = true; for (int i = 0; i < own.size(); i++) all &= own.get(i).parameter() == i; if (all) f.params.addAll(own); } for (Object o : Json.list(m.get("globals"))) f.globals.add(var(o, -1)); for (Object o : Json.list(m.get("more"))) f.more.add(var(o, -1));
        for (Object o : Json.list(m.get("assumed"))) { List<Object> l = Json.list(o); f.assumed.add(new long[] { Json.num(l.get(0)), Json.num(l.get(1)) }); }
        for (Object o : Json.list(m.get("names_of_functions"))) { List<Object> l = Json.list(o); f.calls.add(new Name(Json.str(l.get(0)), l.get(1) == null ? -1 : Json.num(l.get(1)), l.get(2) == null ? -1 : Json.num(l.get(2)))); }
        for (Object o : Json.list(m.get("calls"))) { List<Object> l = Json.list(o); f.ops.add(new Call(Json.num(l.get(0)), l.get(1) == null ? -1 : Json.num(l.get(1)), (int) Json.num(l.get(2)), (int) Json.num(l.get(3)))); }
        for (Object o : Json.list(m.get("texts"))) f.texts.add(o == null ? -1L : Json.num(o)); List<Object> ln = Json.list(m.get("lines")); f.lines = new long[ln.size()]; for (int i = 0; i < f.lines.length; i++) f.lines[i] = Json.num(ln.get(i));
        functions.add(f);
    }
    private void type(Map<String, Object> m) {
        List<Field> fs = new ArrayList<>(); for (Object o : Json.list(m.get("fields"))) { List<Object> l = Json.list(o); fs.add(new Field((int) Json.num(l.get(0)), Json.str(l.get(1)), (int) Json.num(l.get(2)), Json.str(l.get(3)))); }
        Map<String, Long> vs = new LinkedHashMap<>(); for (Object o : Json.list(m.get("values"))) { List<Object> l = Json.list(o); vs.put(Json.str(l.get(0)), Json.num(l.get(1))); }
        String n = Json.str(m.get("type")); types.put(n, new Type(n, (int) Json.num(m.get("length")), Boolean.TRUE.equals(m.get("union")), fs, (String) m.get("is"), vs, Boolean.TRUE.equals(m.get("code"))));
    }
}
