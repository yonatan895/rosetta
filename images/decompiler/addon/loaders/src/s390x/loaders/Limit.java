package s390x.loaders;

import java.util.*;
import ghidra.app.decompiler.*;
import ghidra.program.model.address.Address;
import ghidra.program.model.listing.*;
import ghidra.util.task.TaskMonitor;

/**
 * How long the passes of this add-on wait for the decompiler: 60 seconds for each function, or what the system property s390x.function.seconds says.
 * A function that ran into the limit is not tried again by a later pass over the same program, and carries a remark.
 */
final class Limit {
    static final int SECONDS = Math.max(1, Integer.getInteger("s390x.function.seconds", 60));
    static final String REASON = "because the decompiler gave no answer within " + SECONDS + " seconds";
    private static final Map<Program, Set<Address>> SLOW = new WeakHashMap<>();
    private Limit() {}
    private static final String PROVOKED = System.getProperty("s390x.break", "");
    /** for the test of the remarks (tests/own/broken.sh): the system property s390x.break names the pass that is to break off, "stack" behind it by a recursion without end */
    static void provoked(String pass) { if (PROVOKED.equals(pass)) throw new IllegalStateException("provoked"); if (PROVOKED.equals(pass + " stack")) throw new StackOverflowError(); }

    static synchronized boolean slow(Function f) { Set<Address> s = SLOW.get(f.getProgram()); return s != null && s.contains(f.getEntryPoint()); }
    private static synchronized void remember(Function f) { SLOW.computeIfAbsent(f.getProgram(), p -> new HashSet<>()).add(f.getEntryPoint()); }

    /** the text and the tree of a function; null when it is known to take too long */
    static DecompileResults read(DecompInterface d, Function f, TaskMonitor monitor) {
        if (slow(f)) return null; DecompileResults r = d.decompileFunction(f, SECONDS, monitor); if (r == null || !r.isTimedOut()) return r;
        remember(f); ShapesAnalyzer.failed(f, "types, parameters, the result and remarks may be missing or wrong, " + REASON + "; no later pass tried it again", null); return null;
    }
    /** a remark for a function without an answer, when it does not carry the one about the time yet */
    static void none(Function f, String what) { if (!slow(f)) ShapesAnalyzer.failed(f, what + "because the decompiler gave no answer", null); }
}
