package s390x.loaders;

import java.util.*;

import ghidra.app.util.PseudoInstruction;
import ghidra.program.model.address.Address;
import ghidra.program.model.listing.Program;
import ghidra.util.task.TaskMonitor;

/** Whether a routine begins at an address that a loader has a name for: a name of a control section can also stand for data. */
final class CodeStart {
    /** first operation codes of routines: branches over a name, save-area and base-register instructions, returns, and what short routines begin with */
    private static final Set<Integer> FIRST = Set.of(0x47, 0x90, 0x05, 0x0D, 0x0B, 0xB2, 0xEB, 0xC0, 0xA7, 0x18, 0x41, 0x50, 0x58, 0x07, 0x1B, 0x0A, 0xE3, 0x1F, 0xA5, 0x01, 0xB9, 0x17, 0x12, 0x45, 0x4D);

    private CodeStart() {}

    static boolean at(Program p, Address a) {
        Flow f = new Flow(p, false, TaskMonitor.DUMMY); long x = a.getOffset(); if ((x & 1) != 0) return false;
        for (int k = 0; k < 6; k++) {
            byte[] b = f.inProgram(x) ? f.bytes(x, 6) : null; if (b == null || b[0] == 0 || k == 0 && !FIRST.contains(b[0] & 255)) return false;
            PseudoInstruction i = f.decode(x, Map.of()); if (i == null) return false;
            if (!i.getFlowType().hasFallthrough()) return true;
            x += i.getLength();
        }
        return true;
    }
}
