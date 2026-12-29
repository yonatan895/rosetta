// One program: from its bytes to the C of its functions, each with the verdict of the checker.
//
// Started ahead of a request. It says that it is ready, then reads ONE program from standard input, answers with lines of JSON on standard output
// and ends. Nothing of the program is written elsewhere than into the folder that it was given; its caller ends it with that folder.
//
// Arguments: FOLDER SETTINGS GHIDRA THREADS service|workbench [PROGRAM]. The service takes what lies in a library of z/OS; the workbench also object
// files and the ELF files of its own regression. PROGRAM is one of our own that it goes through first, so that the next one finds a warm process.
//
// In: the length of the program (4 bytes) and the program; after the event "functions" one number, the function wanted first or -1, and later
// more of them, each 4 bytes. Out: ready, phase, functions, text, verdict, end or error.
package engine;

import check.Bridge;
import ghidra.GhidraApplicationLayout;
import ghidra.app.decompiler.DecompileOptions;
import ghidra.app.plugin.core.analysis.AutoAnalysisManager;
import ghidra.app.util.importer.*;
import ghidra.app.util.opinion.*;
import ghidra.framework.*;
import ghidra.framework.options.*;
import ghidra.program.model.address.*;
import ghidra.program.model.lang.*;
import ghidra.program.model.listing.*;
import ghidra.program.model.listing.Program;
import ghidra.program.model.mem.MemoryBlock;
import ghidra.program.util.DefaultLanguageService;
import ghidra.program.util.GhidraProgramUtilities;
import ghidra.util.DefaultErrorLogger;
import ghidra.util.Msg;
import ghidra.util.task.TaskMonitor;
import ghidra.util.task.TimeoutTaskMonitor;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.util.*;
import java.util.concurrent.*;

public final class Engine {
    private static final class Ends extends Exception { final String code; Ends(String code) { this.code = code; } }
    private static final Object LOCK = new Object();
    private static PrintStream say;
    private static void event(String s) { synchronized (LOCK) { say.println(s); say.flush(); } }
    private static PrintStream out() { return new PrintStream(new BufferedOutputStream(new FileOutputStream(FileDescriptor.out), 1 << 16), false, StandardCharsets.US_ASCII); }

    private final Map<String, String> set; private final boolean all; private final int threads;
    /** numbers of functions that somebody waits for, the last one first */
    private final BlockingDeque<Integer> asked = new LinkedBlockingDeque<>();
    private Engine(Map<String, String> set, boolean all, int threads) { this.set = set; this.all = all; this.threads = threads; }
    private int limit(String n) { return Integer.parseInt(set.get("limit." + n)); }

    public static void main(String[] a) throws Exception {
        say = out(); System.setOut(System.err); long t0 = System.nanoTime(); Path folder = Path.of(a[0]); int threads = Integer.parseInt(a[3]);
        Map<String, String> set = new LinkedHashMap<>(); for (String l : Files.readAllLines(Path.of(a[1]), StandardCharsets.UTF_8)) { int k = l.indexOf('\t'); if (k > 0) set.put(l.substring(0, k), l.substring(k + 1)); }
        System.setProperty("s390x.function.seconds", set.get("limit.refine_s")); // the add-on's passes read it
        HeadlessGhidraApplicationConfiguration c = new HeadlessGhidraApplicationConfiguration(); c.setInitializeLogging(false); Application.initializeApplication(new GhidraApplicationLayout(new File(a[2])), c);
        Msg.setErrorLogger(new DefaultErrorLogger() { @Override public void error(Object who, Object what, Throwable why) { broke |= String.valueOf(what).contains("Analysis Task: "); } });
        for (String l : List.of("s390x:BE:32:default", "s390x:BE:64:default")) DefaultLanguageService.getLanguageService().getLanguage(new LanguageID(l)).getDefaultCompilerSpec();
        if (a.length > 5) { say = new PrintStream(OutputStream.nullOutputStream()); Engine w = new Engine(set, true, threads); w.asked.add(-1); w.program(Files.readAllBytes(Path.of(a[5])), folder.resolve("own")); say = out(); }
        event("{\"event\":\"ready\",\"ms\":" + (System.nanoTime() - t0) / 1000000 + "}");
        DataInputStream in = new DataInputStream(System.in); byte[] p; try { p = new byte[in.readInt()]; in.readFully(p); } catch (EOFException e) { return; }
        Engine e = new Engine(set, a[4].equals("workbench"), threads); Thread t = new Thread(() -> { try { while (true) e.asked.addFirst(in.readInt()); } catch (IOException x) { /* nobody asks any more */ } }); t.setDaemon(true); t.start();
        String code = null; try { e.program(p, folder.resolve("p")); } catch (Ends x) { code = x.code; } catch (Throwable x) { code = "damaged"; } // whatever fails here fails on this program
        event(code == null ? "{\"event\":\"end\"}" : "{\"event\":\"error\",\"code\":\"" + code + "\"}");
        Runtime.getRuntime().halt(0);
    }

    private void program(byte[] bytes, Path base) throws Exception {
        long t = System.nanoTime(), end = t + limit("program_s") * 1_000_000_000L; Program p; Object me = new Object(); MessageLog said = new MessageLog();
        List<Class<? extends Loader>> loaders = new ArrayList<>(List.of(s390x.loaders.ZosLoadModuleLoader.class, s390x.loaders.ZosProgramObjectLoader.class)); if (all) loaders.addAll(List.of(s390x.loaders.ZosGoffLoader.class, ElfLoader.class));
        try { p = ProgramLoader.builder().source(bytes).name("program").loaders(loaders).log(said).load().getPrimaryDomainObject(me); } catch (IOException | RuntimeException e) { throw new Ends("damaged"); }
        long low = Long.MAX_VALUE; for (MemoryBlock b : p.getMemory().getBlocks()) if (ours(b)) low = Math.min(low, b.getStart().getOffset()); if (low == Long.MAX_VALUE) throw new Ends("damaged");
        long at = p.getImageBase().getOffset(); if (at < low && low - at < 1 << 24) low = at; // places count from the start of the program, also when its first section is not here
        t = phase("load", t); String lost = analyse(p); t = phase("analysis", t);
        if (lost.isEmpty() && LEFT.matcher(said.toString()).find()) lost = "damaged";
        Export x = new Export(p, decompiler(), limit("function_s"), TaskMonitor.DUMMY); List<Function> l = new ArrayList<>(); for (Function f : p.getFunctionManager().getFunctions(true)) if (!x.outside(f) && !Bridge.runtime(x.block(f)) && x.names(f).stream().noneMatch(Bridge::runtime)) l.add(f);
        if (l.isEmpty()) throw new Ends(lost.isEmpty() ? "not_c" : lost); event(listed(p, l, low, lost));
        texts = new String[l.size()]; tried = new boolean[l.size()]; judged = new boolean[l.size()]; long room = limit("text_mb") * 1_000_000L; Integer first = asked.take(); if (first >= 0) asked.addFirst(first);
        for (int next = 0; next < l.size(); ) {
            Integer w = asked.poll();
            if (w != null) { if (w < 0 || w >= l.size() || judged[w]) continue; text(x, l, w); judged[w] = true; if (texts[w] != null) { x.write(base + "-1"); verdict(new Bridge(Path.of(base + "-1.jsonl")).one(), l, w); } continue; }
            if (tried[next]) { next++; continue; }
            if (room <= 0 || System.nanoTime() > end) break; text(x, l, next); if (texts[next] != null) room -= texts[next].length();
        }
        t = phase("text", t); x.write(base.toString()); x.close(); check(new Bridge(Path.of(base + ".jsonl")), l, end); phase("check", t); p.release(me);
    }
    /** the C of the functions, null where none was got; which were tried; which have their verdict */
    private String[] texts; private boolean[] tried, judged;
    private void text(Export x, List<Function> l, int i) { if (tried[i]) return; tried[i] = true; String none = "damaged"; try { texts[i] = x.text(l.get(i)); none = x.none; } catch (RuntimeException | StackOverflowError | LinkageError e) { /* the decompiler failed on it */ } event("{\"event\":\"text\",\"i\":" + i + ",\"text\":" + Export.q(texts[i]) + ",\"code\":\"" + none + "\"}"); }
    private static boolean ours(MemoryBlock b) { return b.isLoaded() && !b.isOverlay() && !b.getName().equals("MACHINE") && !b.getName().equals("EXTERNAL"); }
    private static long phase(String n, long t) { long now = System.nanoTime(); event("{\"event\":\"phase\",\"name\":\"" + n + "\",\"ms\":" + (now - t) / 1000000 + "}"); return now; }

    /** what the loaders tell only their log: a section, a text or an address that they left out */
    private static final java.util.regex.Pattern LEFT = java.util.regex.Pattern.compile("could not |relocations: (page|kind) .*not understood|RLD apply failed");
    /** a pass of the analysis broke off: Ghidra goes on without it and tells only its log */
    private static volatile boolean broke;
    /** why it did not come to its end, timeout or damaged, else empty */
    private String analyse(Program p) throws Ends {
        AutoAnalysisManager m = AutoAnalysisManager.getAnalysisManager(p); int tx = p.startTransaction("analysis"); broke = false;
        try {
            m.initializeOptions(); Options o = p.getOptions(Program.ANALYSIS_PROPERTIES);
            for (String n : o.getOptionNames()) if (n.endsWith("Analysis Decompiler Timeout (sec)")) o.setInt(n, limit("refine_s")); // Ghidra's own passes too
            for (Map.Entry<String, String> e : set.entrySet()) if (e.getKey().startsWith("analysis.")) { String n = e.getKey().substring(9), v = e.getValue(); if (!o.contains(n)) throw new Ends("profile"); switch (o.getType(n)) { case BOOLEAN_TYPE -> o.setBoolean(n, Boolean.parseBoolean(v)); case INT_TYPE -> o.setInt(n, Integer.parseInt(v)); case LONG_TYPE -> o.setLong(n, Long.parseLong(v)); default -> throw new Ends("profile"); } }
            m.initializeOptions(); m.reAnalyzeAll(null); TimeoutTaskMonitor until = TimeoutTaskMonitor.timeoutIn(limit("analysis_s"), TimeUnit.SECONDS); m.startAnalysis(until); boolean late = until.didTimeout(); until.finished(); GhidraProgramUtilities.markProgramAnalyzed(p);
            return late ? "timeout" : broke || !p.getOptions("s390x").getString("Broke off", "").isEmpty() ? "damaged" : "";
        } finally { p.endTransaction(tx, true); }
    }

    private static String listed(Program p, List<Function> l, long low, String lost) {
        List<String> blocks = new ArrayList<>(), fs = new ArrayList<>(); for (MemoryBlock b : p.getMemory().getBlocks()) if (ours(b)) blocks.add("[" + Export.q(b.getName()) + "," + (b.getStart().getOffset() - low) + "," + b.getSize() + "]");
        for (Function f : l) { List<String> body = new ArrayList<>(); for (AddressRange r : f.getBody()) body.add("[" + (r.getMinAddress().getOffset() - low) + "," + r.getLength() + "]"); fs.add("[" + Export.q(f.getName()) + "," + (f.getEntryPoint().getOffset() - low) + "," + Export.list(body) + "]"); }
        return "{\"event\":\"functions\",\"compiled\":" + Export.q(p.getLanguageID() + " " + p.getCompilerSpec().getCompilerSpecID()) + ",\"lost\":\"" + lost + "\",\"base\":" + low + ",\"sections\":" + Export.list(blocks) + ",\"list\":" + Export.list(fs) + "}";
    }

    /** the function that somebody waits for, else the next one that is left; -1 when none is or the time is over */
    private int next(long end) {
        synchronized (judged) {
            for (Integer w; (w = asked.poll()) != null;) if (w >= 0 && w < judged.length && !judged[w] && texts[w] != null) { judged[w] = true; return w; }
            if (System.nanoTime() < end) for (int i = 0; i < judged.length; i++) if (!judged[i] && texts[i] != null) { judged[i] = true; return i; }
            return -1;
        }
    }
    private void check(Bridge b, List<Function> l, long end) throws Exception {
        ExecutorService x = Executors.newFixedThreadPool(threads); List<java.util.concurrent.Future<?>> w = new ArrayList<>();
        for (int k = 0; k < threads; k++) w.add(x.submit(() -> { Bridge.One j = b.one(); for (int i; (i = next(end)) >= 0;) verdict(j, l, i); return null; }));
        for (java.util.concurrent.Future<?> f : w) f.get(); x.shutdown();
    }
    private void verdict(Bridge.One j, List<Function> l, int i) {
        Bridge.Verdict v = j.judge(l.get(i).getEntryPoint().getOffset(), limit("check_ms"));
        event("{\"event\":\"verdict\",\"i\":" + i + ",\"state\":\"" + v.state() + "\",\"why\":" + Export.q(v.why()) + ",\"line\":" + v.line() + ",\"inputs\":" + v.done() + ",\"lines\":" + v.lines() + ",\"of\":" + v.of() + ",\"ms\":" + v.ms() + "}");
    }

    private DecompileOptions decompiler() throws Ends {
        DecompileOptions d = new DecompileOptions();
        for (Map.Entry<String, String> e : set.entrySet()) if (e.getKey().startsWith("decompiler.")) { String v = e.getValue(); boolean b = Boolean.parseBoolean(v); switch (e.getKey().substring(11)) {
            case "eliminate_unreachable" -> d.setEliminateUnreachable(b); case "respect_readonly" -> d.setRespectReadOnly(b); case "simplify_double_precision" -> d.setSimplifyDoublePrecision(b); case "ignore_unimplemented" -> d.setIgnoreUnimplemented(b);
            case "infer_constant_pointers" -> d.setInferConstantPointers(b); case "recover_for_loops" -> d.setAnalyzeForLoops(b); case "split_structures" -> d.setSplitStructures(b); case "split_arrays" -> d.setSplitArrays(b); case "split_pointers" -> d.setSplitPointers(b);
            case "simplify_predicates" -> d.setPredicate(b); case "bitfields" -> d.setBitfieldAccess(b); case "print_null" -> d.setNullToken(b); case "max_instructions" -> d.setMaxInstructions(Integer.parseInt(v)); case "max_payload_mb" -> d.setMaxPayloadMBytes(Integer.parseInt(v));
            case "max_jump_table" -> d.setMaxJumpTableEntries(Integer.parseInt(v)); case "line_width" -> d.setMaxWidth(Integer.parseInt(v)); default -> throw new Ends("profile"); } }
        return d;
    }
}
