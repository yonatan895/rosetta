package check;

/** The text did something else than the machine code. */
final class Differs extends RuntimeException {
    /** what is different */
    static final int EXTRA_CALL = 1, OTHER_CALL = 2, NO_CALL = 3, ARGUMENT = 4, MISSING = 5, STORAGE = 6, RESULT = 7, LOST_RESULT = 8, FAULT = 9, LOOP = 10, POINTEE = 11, LITERAL = 12;
    final int kind, line, event, argument; String text; long at = -1, machine, own; boolean values;
    Differs(int kind, int line, int event, int argument, String text) { super(text, null, false, false); this.kind = kind; this.line = line; this.event = event; this.argument = argument; this.text = text; }
    Differs at(long at, Mem machine, Mem own) { this.at = at; this.machine = machine.b(at); this.own = own.b(at); values = true; return this; }
    Differs with(long machine, long own) { this.machine = machine; this.own = own; values = true; return this; }
}
