package check;

import java.util.*;

/** What one run of the machine code did as far as others can see it: calls with everything they were given, the storage, the registers at the end. */
final class Log {
    /** words outside of the stack in which registers of the caller were kept */ final java.util.Set<Long> saved = new java.util.HashSet<>();
    static final int CALL = 0, SVC = 1, SYSTEM = 2, INTERNAL = 3;
    static final int RETURN = 0, ENDS = 1, FAULT = 2, CUT = 3;            // CUT: from here on this checker cannot follow the machine code
    record Write(long at, byte[] bytes) {}
    /** storage of the frame behind a pointer that was handed over: bytes, and which of them anybody wrote */
    record Seen(long at, byte[] bytes, byte[] flag) {}
    static final class Event {
        int kind; long site, target; String name; Program.Fn fn; final long[] r = new long[16], f = new long[16]; long sp, digest; long[] after, fafter; final List<Write> writes = new ArrayList<>(); boolean ends, linked; long[] list; final List<Seen> seen = new ArrayList<>(); long fresh, words, through; long[] by; Set<Long> used;
        /** the k-th word of the parameters in storage */
        long word(int k) { return k < list.length ? list[k] : 0; }
    }
    final List<Event> events = new ArrayList<>(); int end; Fault fault; final long[] r = new long[16], f = new long[16]; Mem m; int steps; long dead, half, on = -1; String cut;          // dead: the instruction that wrote the register of the result last, where nobody used the value before the end
}
