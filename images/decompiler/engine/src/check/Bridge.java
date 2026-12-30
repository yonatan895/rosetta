package check;

import java.io.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.Path;
import java.util.*;

/** The door of the checker for the engine: one program, one function at a time. */
public final class Bridge {
    /** state: agrees, partly, differs, not_checked; cause: the number of the checker's list, 0 for none; line: of the text, the first is 1, -1 for none */
    public record Verdict(String state, int cause, String why, int line, int done, int inputs, int lines, int of, long ms) {}
    private final Program p; private final String header; private final Map<Long, Program.Fn> at = new HashMap<>();
    public Bridge(Path export) throws IOException {
        p = Program.load(export); try (InputStream s = Bridge.class.getResourceAsStream("ops.h")) { header = new String(s.readAllBytes(), StandardCharsets.UTF_8); }
        for (Program.Fn f : p.functions) if (f.c != null) at.put(f.entry, f);
    }
    /** the name of a routine of the runtime system, whose text is nobody's question */
    public static boolean runtime(String name) { return Main.runtime(name); }
    /** a judge belongs to one thread */
    public final class One {
        private final Judge j = new Judge(p, header);
        public Verdict judge(long entry, long ms) {
            Program.Fn f = at.get(entry); if (f == null) return new Verdict("not_checked", 0, "the decompiler gave no text", -1, 0, 0, 0, 0, 0); j.time = ms * 1_000_000; Judge.Verdict v; int cause;
            try { v = j.judge(f, f.c); if (v.state == Judge.NOT && v.why.equals("?")) v.why = "too few inputs come to an end"; cause = Cli.cause(v); }
            catch (RuntimeException | StackOverflowError | LinkageError e) { v = new Judge.Verdict(); cause = Cli.BROKEN; }
            int n = cause; String why = n == 0 ? "" : Cli.CAUSES.stream().filter(c -> c.n() == n).findFirst().get().text();
            return new Verdict(v.state == Judge.DIFFERS ? "differs" : v.state == Judge.NOT ? "not_checked" : Cli.whole(v) ? "agrees" : "partly", n, why, v.d == null ? -1 : v.d.line + 1, v.done, v.inputs, v.lines, v.of, v.ms);
        }
    }
    public One one() { return new One(); }
}
