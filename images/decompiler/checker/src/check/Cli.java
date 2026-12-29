package check;

import java.io.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.util.*;
import java.util.concurrent.*;

/** The command for people: judges every function of the exported programs and says so on one screen, in a table and beside the C. */
public final class Cli {
    record Cause(int n, String text, String repair) {}
    static final int LATE = 29, BROKEN = 30;
    static final List<Cause> CAUSES = List.of(
        new Cause(1, "text calls what the code does not", "A call in the text that the machine code does not make: often a return or a jump through a register that was taken for a call."),
        new Cause(2, "text calls another function", "The target of a call is wrong: the register that holds the address was followed to a wrong value."),
        new Cause(3, "a call or a part of the code is missing", "The text ends or goes on where the machine code still does something: a jump, a return address or a table was not followed."),
        new Cause(4, "an argument has another value", "The value that a function gets is computed differently: width, sign or an operation is lost."),
        new Cause(5, "an argument is missing", "The called function reads a register or a word that the text does not pass: the parameters of that function are not known."),
        new Cause(6, "storage has another content", "A store is lost, goes to another place or stores another value."),
        new Cause(7, "the result has another value", "The returned value is computed differently: width, sign, or the register of another instruction."),
        new Cause(8, "a result is lost", "The machine code leaves a result that callers use and the text does not return it."),
        new Cause(9, "text uses storage that is not there", "An address in the text is wrong, mostly because a register is not tied to what set it."),
        new Cause(10, "the text does not come to an end", "The condition of a loop or its counter is wrong."),
        new Cause(11, "a variable passed by address differs", "A local variable whose address is passed has another content than in the machine code: a store into the frame is lost."),
        new Cause(12, "uses a variable that nothing sets", "The text uses a register that a system service, an instruction or a call sets, without saying so."),
        new Cause(20, "no instructions at this place", "A name of data was taken for the start of a function."),
        new Cause(21, "halt_baddata in the text", "Ghidra met bytes that are no instruction or that it does not know: the end of the code or an instruction is missing."),
        new Cause(22, "a value without a type or width", "The text uses something whose width it does not tell; nobody can say what is meant."),
        new Cause(23, "the C text cannot be read", "The text is not C that means something: a name without a place, a part outside of its variable."),
        new Cause(24, "a machine function without a meaning", "The text names an operation of the machine that the checker cannot carry out."),
        new Cause(25, "the code leaves the function", "The machine code goes on in another place; the checker does not follow it."),
        new Cause(26, "an instruction the checker lacks", "Extend the checker."),
        new Cause(27, "no input runs to an end", "The checker found no storage contents with which the function works; more of its surroundings would be needed."),
        new Cause(28, "too few inputs come to an end", "As before, for most inputs."),
        new Cause(LATE, "out of time", "Run again with a larger -t, or with -f for one program."),
        new Cause(BROKEN, "an error of the checker", "Repair the checker."));

    /** the number of the cause that a verdict shows */
    static int cause(Judge.Verdict v) {
        if (v.state == Judge.AGREES) return 0; if (v.state == Judge.DIFFERS) return v.d.text.contains(Judge.NOTHING) ? 12 : v.d.kind; String s = v.why;
        if (s.startsWith("no instructions")) return 20; if (s.contains("halt_baddata")) return 21; if (s.contains("no type") || s.contains("width of a store")) return 22; if (s.startsWith("text: ")) return 23; if (s.startsWith("the text names")) return 24;
        if (s.contains("instruction ")) return 26; if (s.contains("goes on elsewhere") || s.contains("a subroutine")) return 25; if (s.startsWith("no input runs")) return 27; if (s.startsWith("no input compared")) return s.contains("address") || s.contains("long") || s.contains("program check") ? 27 : 25; if (s.startsWith("too few")) return 28; return BROKEN;
    }
    record Row(Program.Fn f, Judge.Verdict v, int cause) {}

    public static void main(String[] a) throws Exception {
        String header = null, only = null; int seconds = 900, threads = Math.max(1, Math.min(4, Runtime.getRuntime().availableProcessors() - 1)); boolean names = false; List<Path> in = new ArrayList<>();
        try {
            for (int i = 0; i < a.length; i++) switch (a[i]) {
                case "--causes" -> { for (Cause c : CAUSES) System.out.println(c.n + "\t" + c.text + "\t" + c.repair); return; }
                case "--selftest" -> { System.exit(test() ? 0 : 1); }
                case "-h" -> header = Files.readString(Path.of(a[++i])); case "-f" -> only = a[++i]; case "-t" -> seconds = Integer.parseInt(a[++i]); case "-j" -> threads = Integer.parseInt(a[++i]); case "-names" -> names = true;
                default -> { if (a[i].startsWith("-")) throw new IllegalArgumentException(a[i]); in.add(Path.of(a[i])); }
            }
            if (in.size() != 1 || !Files.isDirectory(in.get(0)) || seconds < 1 || threads < 1) throw new IllegalArgumentException("one folder with exported programs is needed");
        } catch (IllegalArgumentException | ArrayIndexOutOfBoundsException | IOException e) { System.err.println("s390check: " + e.getMessage()); System.err.println("use: java -Xmx2g -jar s390check.jar FOLDER [-t SECONDS] [-j THREADS] [-f NAME] [-names] | --causes | --selftest"); System.exit(2); }
        if (header == null) header = resource("ops.h"); Path out = in.get(0); List<Path> files = new ArrayList<>(); try (var s = Files.newDirectoryStream(out, "*.jsonl")) { for (Path f : s) if (only == null || f.getFileName().toString().equals(only + ".jsonl")) files.add(f); } Collections.sort(files); boolean bad = files.isEmpty(); if (bad) System.err.println("s390check: no exported program in " + out + (only == null ? "" : " with the name " + only));
        int n = 0; for (Path f : files) {
            String name = f.getFileName().toString().replaceFirst("\\.jsonl$", ""); n++;
            try { Program p = Program.load(f); List<Row> r = judge(p, header, threads, seconds); List<String> s = screen(r, names ? name : null, n, files.size()); for (String l : s) System.out.println(l); System.out.println(); write(out.resolve(name + ".screen.txt"), String.join("\n", s) + "\n"); write(out.resolve(name + ".check.tsv"), table(r)); write(out.resolve(name + ".checked.c"), beside(p, r)); }
            catch (Exception | OutOfMemoryError e) { bad = true; System.err.println("s390check: " + name + " could not be read: " + e); }
        }
        System.exit(bad ? 1 : 0);
    }
    private static void write(Path f, String s) throws IOException { Files.write(f, s.getBytes(StandardCharsets.UTF_8)); }
    private static String resource(String n) throws IOException { try (InputStream s = Cli.class.getResourceAsStream(n)) { if (s == null) throw new IOException("missing in the jar: " + n); return new String(s.readAllBytes(), StandardCharsets.UTF_8); } }

    static List<Row> judge(Program p, String header, int threads, int seconds) throws Exception {
        long end = System.nanoTime() + seconds * 1_000_000_000L; List<Program.Fn> l = new ArrayList<>(); for (Program.Fn f : p.functions) if (f.c != null && !Main.runtime(f.block) && f.names.stream().noneMatch(Main::runtime)) l.add(f);
        Row[] r = new Row[l.size()]; int k = Math.max(1, Math.min(threads, l.size() / 8)); ConcurrentLinkedQueue<Integer> q = new ConcurrentLinkedQueue<>(); for (int i = 0; i < r.length; i++) q.add(i); ExecutorService x = Executors.newFixedThreadPool(k); List<Future<?>> w = new ArrayList<>();
        for (int t = 0; t < k; t++) w.add(x.submit(() -> {
            Judge j = new Judge(p, header); long usual = j.time; Integer i; while ((i = q.poll()) != null) {
                Program.Fn f = l.get(i); long left = end - System.nanoTime(); Judge.Verdict v; if (left <= 0) { v = new Judge.Verdict(); v.f = f; v.why = "out of time"; r[i] = new Row(f, v, LATE); continue; } j.time = Math.min(usual, left);
                try { v = j.judge(f, f.c); if (v.state == Judge.NOT && v.why.equals("?")) v.why = "too few inputs come to an end"; r[i] = new Row(f, v, cause(v)); } catch (RuntimeException | StackOverflowError e) { v = new Judge.Verdict(); v.f = f; v.why = "error of the checker: " + e; r[i] = new Row(f, v, BROKEN); }
            } }));
        for (Future<?> f : w) f.get(); x.shutdown(); return Arrays.asList(r);
    }
    static boolean whole(Judge.Verdict v) { return v.lines >= v.of || v.lines * 10 >= v.of * 9; }
    static String word(Row r) { return r.v.state == Judge.DIFFERS ? "DIFFERS" : r.v.state == Judge.NOT ? "NOT CHECKABLE" : whole(r.v) ? "AGREES" : "AGREES IN PART"; }

    static List<String> screen(List<Row> r, String name, int k, int of) {
        int[] c = new int[4]; long lines = 0, all = 0, inputs = 0; Map<Integer, Integer> why = new TreeMap<>(); for (Row x : r) { c[x.v.state == Judge.DIFFERS ? 2 : x.v.state == Judge.NOT ? 3 : whole(x.v) ? 0 : 1]++; if (x.v.state == Judge.AGREES) { lines += x.v.lines; all += x.v.of; } inputs += x.v.done; if (x.cause != 0) why.merge(x.cause, 1, Integer::sum); }
        List<String> s = new ArrayList<>(); int n = Math.max(1, r.size()); s.add("S390CHECK 1  PROGRAM " + k + " OF " + of + (name == null ? "" : "  " + name)); s.add(String.format("FUNCTIONS WITH TEXT  %6d     INPUTS COMPARED %8d", r.size(), inputs));
        String[] w = { "AGREES", "AGREES IN PART", "DIFFERS", "NOT CHECKABLE" }, t = { "9 of 10 lines or more were reached", "fewer lines were reached", "the text does something else", "see the causes" }; for (int i = 0; i < 4; i++) s.add(String.format("  %-18s %6d  %3d %%  %s", w[i], c[i], Math.round(100.0 * c[i] / n), t[i])); s.add(String.format("LINES REACHED WHERE IT AGREES  %d OF %d", lines, all)); if (!why.isEmpty()) s.add("CAUSES (NUMBER, HOW OFTEN)");
        List<Map.Entry<Integer, Integer>> e = new ArrayList<>(why.entrySet()); e.sort((x, y) -> y.getValue() - x.getValue()); for (int i = 0; i < e.size() && i < 9; i++) { int m = e.get(i).getKey(); s.add(String.format("  C%02d %5d  %s", m, e.get(i).getValue(), CAUSES.stream().filter(q -> q.n == m).findFirst().get().text)); } if (e.size() > 9) s.add("  AND " + (e.size() - 9) + " MORE CAUSES");
        List<Row> d = new ArrayList<>(); for (Row x : r) if (x.v.state == Judge.DIFFERS) d.add(x); d.sort(Comparator.comparingInt(x -> x.v.of)); if (!d.isEmpty()) { s.add("SMALLEST THAT DIFFER (ADDRESS, CAUSE, LINE)"); StringBuilder b = new StringBuilder(" "); for (int i = 0; i < d.size() && s.size() < 23; i++) { Row x = d.get(i); String o = String.format(" %x C%02d %d;", x.f.entry, x.cause, x.v.d.line); if (b.length() + o.length() > 78) { s.add(b.toString()); b = new StringBuilder(" "); } b.append(o); } if (s.size() < 24 && b.length() > 1) s.add(b.toString()); }
        List<String> z = new ArrayList<>(); for (String l : s) { l = l.replaceAll("[^\\x20-\\x7e]", "?"); z.add(l.length() > 79 ? l.substring(0, 79) : l); } return z.size() > 24 ? z.subList(0, 24) : z;
    }
    private static String flat(String s) { return s.replaceAll("[\t\r\n]+", " "); }
    static String table(List<Row> r) {
        StringBuilder b = new StringBuilder("address\tname\tverdict\tcause\tinputs_compared\tinputs\tlines_reached\tlines\tinstructions_reached_percent\tms\tline\tdetail\tline_text\n");
        for (Row x : r) b.append(Long.toHexString(x.f.entry)).append('\t').append(flat(x.f.name)).append('\t').append(word(x)).append('\t').append(x.cause == 0 ? "" : String.format("C%02d", x.cause)).append('\t').append(x.v.done).append('\t').append(x.v.inputs).append('\t').append(x.v.lines).append('\t').append(x.v.of).append('\t').append(x.v.reach).append('\t').append(x.v.ms).append('\t').append(x.v.d == null ? "" : x.v.d.line).append('\t').append(flat(detail(x))).append('\t').append(x.v.d == null ? "" : flat(Main.line(x.f, x.v.d.line))).append('\n'); return b.toString();
    }
    static String detail(Row x) { Differs d = x.v.d; return d == null ? x.v.why : d.text + (d.at != -1 ? " at " + Long.toHexString(d.at) : "") + (d.values ? ", machine code " + Long.toHexString(d.machine) + ", text " + Long.toHexString(d.own) : ""); }
    /** the C with the verdict above each function, a mark at the line that differs and at the lines that no input reached */
    static String beside(Program p, List<Row> r) {
        StringBuilder b = new StringBuilder("/* " + p.name.replace("*/", "") + ": the decompiled text compared with the machine code on made-up inputs.\n   Agreeing on these inputs is no proof. Lines with \"not reached\" were never compared. */\n");
        for (Row x : r) { b.append("\n/* CHECK ").append(Long.toHexString(x.f.entry)).append(": ").append(word(x)).append(x.cause == 0 ? "" : String.format(" C%02d", x.cause)).append(", ").append(x.v.done).append(" of ").append(x.v.inputs).append(" inputs, ").append(x.v.lines).append(" of ").append(x.v.of).append(" lines").append(x.cause == 0 ? "" : ": " + flat(detail(x)).replace("*/", "* /")).append(" */\n"); String[] l = x.f.c.split("\n", -1); for (int i = 0; i < l.length; i++) { b.append(l[i]); if (x.v.d != null && x.v.d.line == i) b.append("   /* CHECK: differs here */"); else if (x.v.state == Judge.AGREES && x.v.missed != null && i < x.v.missed.length && x.v.missed[i]) b.append("   /* not reached */"); b.append("\n"); } } return b.toString();
    }

    /** own functions with known answers, and errors put into their texts */
    private static boolean test() {
        String s = ""; boolean good = false;
        try {
            Path d = Files.createTempDirectory("s390check"); int agree = 0, all = 0, put = 0, seen = 0; for (String n : new String[] { "own1", "own2" }) { for (String e : new String[] { ".jsonl", ".mem" }) try (InputStream i = Cli.class.getResourceAsStream(n + e)) { Files.copy(i, d.resolve(n + e)); } Program p = Program.load(d.resolve(n + ".jsonl")); String h = resource("ops.h"); for (Row x : judge(p, h, 2, 120)) { all++; if (x.v.state == Judge.AGREES) agree++; }
                Judge j = new Judge(p, h); for (Program.Fn f : p.functions) if (f.c != null) { String t = f.c.replaceFirst("(?m)^(\\s*)return [^;(]+;$", "$1return 77;"); if (t.equals(f.c)) continue; put++; if (j.judge(f, t).state == Judge.DIFFERS) seen++; } }
            try (var l = Files.newDirectoryStream(d)) { for (Path f : l) Files.delete(f); } Files.delete(d); good = agree == all && all > 10 && seen * 10 >= put * 9; s = agree + " of " + all + " own functions agree, " + seen + " of " + put + " planted errors noticed";
        } catch (Exception | LinkageError e) { s = e.toString().replace('\n', ' '); }
        System.out.println("s390check selftest: " + s + (good ? ": OK" : ": FAILED")); return good;
    }
}
