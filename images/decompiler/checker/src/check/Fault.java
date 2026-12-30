package check;

/** Ends a run: an interruption of the machine, or something that this checker cannot do. */
final class Fault extends RuntimeException {
    static final int CHECK = 2, UNKNOWN = 3, LIMIT = 4;
    final int kind, code; final long at; int node; boolean write;
    Fault(int kind, int code, long at, String text) { super(text, null, false, false); this.kind = kind; this.code = code; this.at = at; }
    static Fault check(int code, long at) { return new Fault(CHECK, code, at, "program check " + code + " at " + Long.toHexString(at)); }
    static Fault unknown(String what) { return new Fault(UNKNOWN, 0, 0, what); }
}
