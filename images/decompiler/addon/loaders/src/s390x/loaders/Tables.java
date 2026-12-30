package s390x.loaders;

import java.util.*;
import ghidra.app.decompiler.*;
import ghidra.program.model.address.Address;
import ghidra.program.model.listing.*;
import ghidra.program.model.pcode.*;
import ghidra.program.model.symbol.*;
import ghidra.util.task.TaskMonitor;

/**
 * Branch tables that the pass over the program has read in full (a table of distances with the comparison that bounds it), but the decompiler has not:
 * it then writes the branch as a call. It gets the places by name; the labels it finds itself, and they are kept only when there is one for each entry.
 */
class Tables {
    private static final String KEY = "Branch tables";
    /** place of the branch and count of entries, for later */
    static void keep(Program p, Map<Long, Integer> sizes) {
        ghidra.framework.options.Options o = p.getOptions("s390x"); StringBuilder s = new StringBuilder(o.getString(KEY, "")); for (Map.Entry<Long, Integer> e : sizes.entrySet()) s.append(Long.toHexString(e.getKey())).append(':').append(e.getValue()).append(' '); o.setString(KEY, s.toString());
    }
    private final Program p; private final Map<Address, Integer> sizes = new HashMap<>(); private final Set<Address> tried = new HashSet<>();
    Tables(Program p) { this.p = p; for (String s : p.getOptions("s390x").getString(KEY, "").split(" ")) if (!s.isEmpty()) sizes.put(p.getAddressFactory().getDefaultAddressSpace().getAddress(Long.parseLong(s.substring(0, s.indexOf(':')), 16)), Integer.parseInt(s.substring(s.indexOf(':') + 1))); }

    /** true when a branch that stood there as a call has got its cases */
    boolean missing(Function f, HighFunction h, DecompInterface d, TaskMonitor monitor) throws Exception {
        boolean changed = false; Set<Address> at = new LinkedHashSet<>(); if (sizes.isEmpty()) return false;
        for (Iterator<PcodeOpAST> i = h.getPcodeOps(); i.hasNext(); ) { PcodeOp o = i.next(); Address a = o.getSeqnum().getTarget(); if (o.getOpcode() == PcodeOp.CALLIND && sizes.containsKey(a) && tried.add(a)) at.add(a); }
        for (Address a : at) {
            Set<Address> to = new TreeSet<>(); for (Reference r : p.getReferenceManager().getReferencesFrom(a)) if (r.getReferenceType() == RefType.COMPUTED_JUMP && f.getBody().contains(r.getToAddress())) to.add(r.getToAddress());
            if (to.size() < 2) continue; new JumpTable(a, new ArrayList<>(to), true, 0).writeOverride(f); d.flushCache(); DecompileResults r = d.decompileFunction(f, Limit.SECONDS, monitor); HighFunction n = r == null ? null : r.getHighFunction(); boolean good = false;
            if (n != null) for (JumpTable t : n.getJumpTables()) if (t.getSwitchAddress().equals(a)) good = complete(t.getLabelValues(), sizes.get(a));
            if (good) changed = true; else { Namespace all = HighFunction.findOverrideSpace(f), one = all == null ? null : p.getSymbolTable().getNamespace("jmp_" + a, all); if (one != null) one.getSymbol().delete(); d.flushCache(); }
            if (r != null && r.isTimedOut()) { ShapesAnalyzer.failed(f, "cases of branch tables may be missing, " + Limit.REASON, null); break; }
        }
        return changed;
    }
    /** one label for each entry, at equal distances: of 1, or of the bytes of an entry where the text counts so */
    private static boolean complete(Integer[] labels, int size) {
        TreeSet<Integer> s = new TreeSet<>(); for (Integer l : labels) if (l != null && l != 0xbad1abe1) s.add(l); if (size < 2 || s.size() != size) return false;
        int step = s.higher(s.first()) - s.first(), last = s.first() - step; if (step != 1 && step != 2 && step != 4 && step != 8) return false; for (int l : s) { if (l - last != step) return false; last = l; } return true;
    }
}
