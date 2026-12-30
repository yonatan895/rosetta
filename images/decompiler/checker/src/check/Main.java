package check;

import java.nio.file.*;
import java.util.*;
import java.util.concurrent.*;

public final class Main {
    public static void main(String[] a) throws Exception {
        List<Path> files = new ArrayList<>(); String header = null, name = null; int threads = 4; boolean show = false;
        for (int i = 0; i < a.length; i++) switch (a[i]) { case "-h" -> header = Files.readString(Path.of(a[++i])); case "-f" -> name = a[++i]; case "-j" -> threads = Integer.parseInt(a[++i]); case "-v" -> show = true; default -> { Path p = Path.of(a[i]); if (Files.isDirectory(p)) try (var s = Files.newDirectoryStream(p, "*.jsonl")) { for (Path f : s) files.add(f); } else files.add(p); } }
        Collections.sort(files); String head = header, only = name; boolean verbose = show; ExecutorService x = Executors.newFixedThreadPool(threads); List<Future<List<String>>> r = new ArrayList<>();
        for (Path f : files) { Program p = Program.load(f); int parts = Math.max(1, Math.min(threads, p.functions.size() / 12)); for (int k = 0; k < parts; k++) { int part = k; r.add(x.submit(() -> some(p, head, only, part, parts, verbose))); } }
        for (Future<List<String>> f : r) for (String s : f.get()) System.out.println(s); x.shutdown();
    }
    private static List<String> some(Program p, String header, String only, int part, int parts, boolean verbose) {
        List<String> out = new ArrayList<>(); Judge j = new Judge(p, header); int k = 0;
        for (Program.Fn f : p.functions) {
            if (f.c == null || k++ % parts != part || only != null && !f.name.equals(only) && !Long.toHexString(f.entry).equals(only)) continue; if (runtime(f.block) || f.names.stream().anyMatch(Main::runtime)) continue; String start = p.name + "\t" + Long.toHexString(f.entry) + "\t" + f.name + "\t";
            Judge.Verdict v; try { v = j.judge(f, f.c); } catch (RuntimeException | StackOverflowError e) { StringBuilder b = new StringBuilder(start + "ERROR\t\t\t\t\t" + e); for (int i = 0; i < Math.min(4, e.getStackTrace().length); i++) b.append(' ').append(e.getStackTrace()[i]); out.add(b.toString()); continue; }
            String s = start + new String[] { "AGREES", "DIFFERS", "NOT" }[v.state] + "\t" + v.done + "/" + v.inputs + "\t" + v.reach + "%\t" + v.lines + "/" + v.of + "\t" + v.ms + "\t";
            if (v.d != null) s += "kind " + v.d.kind + " line " + v.d.line + ": " + v.d.text + (v.d.at != -1 ? " at " + Long.toHexString(v.d.at) : "") + (v.d.values ? " machine " + Long.toHexString(v.d.machine) + " text " + Long.toHexString(v.d.own) : "") + " | " + line(f, v.d.line) + " | " + v.all; else s += v.why; out.add(s); if (verbose) { out.add(j.half); out.add(f.c); if (v.c != null) { out.add("input " + v.c.in().seed + " " + show(v.c)); try { out.add(j.trace(f, Text.function(j.h, p, f, f.c), v.c)); } catch (Lex.Bad e) { /* it was read before */ } } }
        }
        return out;
    }
    /** parts of the runtime system of the compilers, which are none of ours */
    static boolean runtime(String n) { return n != null && (n.startsWith("IGZ") || n.startsWith("CEE") || n.startsWith("EDC") || n.startsWith("CELQ")); }
    private static String show(Fuzz.Case c) { StringBuilder b = new StringBuilder(); for (int i = 0; i < 16; i++) b.append(" r").append(i).append('=').append(Long.toHexString(c.r()[i])); for (var e : c.in().set.entrySet()) b.append("\n  ").append(e.getKey()).append(" = ").append(Long.toHexString(Input.value(e.getValue()))); for (Log.Event e : c.log().events) { b.append("\n  event ").append(Judge.what(e)).append(" from ").append(Long.toHexString(e.site)).append(" r"); for (int i = 0; i < 16; i++) b.append(' ').append(Long.toHexString(e.r[i])); if (e.after != null) b.append(" -> ").append(Long.toHexString(e.after[2])).append(' ').append(Long.toHexString(e.after[3])).append(' ').append(Long.toHexString(e.after[15])); } b.append("\n  end ").append(c.log().end).append(" steps ").append(c.log().steps); return b.toString(); }
    static String line(Program.Fn f, int n) { String[] l = f.c.split("\n", -1); return n >= 0 && n < l.length ? l[n].trim() : ""; }
}
