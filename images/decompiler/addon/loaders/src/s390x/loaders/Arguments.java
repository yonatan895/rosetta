package s390x.loaders;

import java.util.*;
import ghidra.program.model.address.Address;
import ghidra.program.model.lang.Register;
import ghidra.program.model.listing.*;
import ghidra.program.model.symbol.*;

/**
 * What the machine code prepares for a call, read back from the call: registers for parameters that are set and read by nobody before it, or the words of the parameter list in the frame that register 1
 * points to. The text of a call must not have fewer arguments than that without a remark.
 */
final class Arguments {
    /** general: bits 1 to 6, registers for parameters by their place; real: the same in floating point; maybe: set, but read on the way to the call; words: of the list in storage; list: register 1 was set for this call to a place in the frame;
     * through: registers that still hold the parameters which the caller itself got */
    record Ready(int general, int real, int maybe, int words, boolean list, int through) {
        /** words of parameters that are certainly there */
        int count() { return Math.max(words, highest(general, maybe | through, real != 0)); }
        /** the same for a function of which nothing is known: when nothing is set for it, what the caller got may go on to it */
        int guess() { return count() == 0 && real == 0 && maybe == 0 ? highest(through, 0, false) : count(); }
        /** the place of the last register that counts: one behind an empty register is no parameter, unless the empty one may hold something, or numbers in floating point registers have places too */
        private static int highest(int bits, int others, boolean numbers) { int n = 0; for (int k = 1; k < 8 && ((bits | others) >> k & 1 | (numbers ? 1 : 0)) != 0; k++) if ((bits >> k & 1) != 0) n = k; return n; }
        boolean any() { return general != 0 || real != 0 || words != 0 || list; }
    }
    private static final int STEPS = 200;
    private Arguments() {}

    static Ready at(Program p, Function f, Address call, String convention) {
        boolean le = "__le".equals(convention) || "__os".equals(convention), xplink = "__xplink".equals(convention); int first = le || xplink ? 1 : 2, many = le ? 1 : xplink ? 3 : 5, general = 0, real = 0, maybe = 0; int[] state = new int[16], fstate = new int[16];                     // 1 set, 2 read, by the instruction nearest to the call
        Set<Address> seen = new HashSet<>(); Listing l = p.getListing(); Instruction i = l.getInstructionAt(call); if (i == null) return new Ready(0, 0, 0, 0, false, 0); long base = -1; List<long[]> stored = new ArrayList<>(); boolean list = false, done = false;
        for (int steps = 0; steps < STEPS; steps++) {
            Instruction before = i.getPrevious(); boolean falls = before != null && before.hasFallthrough() && i.getAddress().equals(before.getFallThrough()); Address from = null; int joins = 0;
            for (ReferenceIterator r = i.getReferenceIteratorTo(); steps > 0 && r.hasNext(); ) { Reference x = r.next(); if (x.getReferenceType().isJump()) { joins++; from = x.getFromAddress(); } }
            if (joins > 0) { if (falls || joins > 1) break; before = l.getInstructionAt(from); } else if (!falls) break; i = before; if (i == null || !f.getBody().contains(i.getAddress()) || !seen.add(i.getAddress())) break;
            if (i.getFlowType().isCall()) { boolean machine = i.getFlows().length > 0; for (Address a : i.getFlows()) machine &= Machine.is(a.getOffset()); if (!machine) break; }
            Set<Integer> sets = new HashSet<>(), reads = new HashSet<>(); for (Object x : i.getResultObjects()) number(x, sets); for (Object x : i.getInputObjects()) number(x, reads);
            for (int k = first; k < first + many; k++) if (sets.contains(k) && state[k] != 1 && state[k] != 3) state[k] = state[k] == 2 ? 3 : 1; for (int k = first; k < first + many; k++) if (reads.contains(k) && state[k] == 0) state[k] = 2;
            for (int k = 0; k < 8; k += 2) { if (sets.contains(100 + k) && fstate[k] == 0) fstate[k] = 1; if (reads.contains(100 + k) && fstate[k] == 0) fstate[k] = 2; }
            if (!le || done) continue; byte[] b; try { b = i.getBytes(); } catch (Exception e) { break; }
            // where the analysis knows the list, the instruction that sets register 1 has no meaning of its own: so by its bytes
            long la = (b[0] & 255) == 0x41 && b[1] == 0x10 && (b[2] >> 4 & 15) == 13 ? (b[2] & 15) << 8 | b[3] & 255 : (b[0] & 255) == 0xe3 && b[5] == 0x71 && b[1] == 0x10 && (b[2] >> 4 & 15) == 13 ? b[4] << 12 | (b[2] & 15) << 8 | b[3] & 255 : -1;
            if (base < 0 && la >= 0) { base = la; list = true; } else if (base < 0 && sets.contains(1)) done = true;
            long[] s = store(b); if (s != null) stored.add(s);
        }
        for (int k = 0; k < many; k++) { if (state[first + k] == 1 && !le) general |= 1 << k + 1; if (state[first + k] == 3 && !le) maybe |= 1 << k + 1; } if (!le) for (int k = 0; k < 4; k++) if (fstate[2 * k] == 1) real |= 1 << k + 1;
        int words = 0; if (list) while (words < 60) { boolean in = false; for (long[] s : stored) in |= s[0] <= base + 4L * words && s[0] + s[1] >= base + 4L * words + 4; if (!in) break; words++; } return new Ready(general, real, maybe, words, list, le || general != 0 && (general >> 1 & (general >> 1) + 1) == 0 ? 0 : through(p, f, call, first, many));
    }
    /** registers of the caller's own parameters that nothing on any way from its start to this call has changed */
    private static int through(Program p, Function f, Address call, int first, int many) {
        int r = 0; Listing l = p.getListing(); Set<Integer> own = new HashSet<>(); for (Parameter q : f.getParameters()) for (ghidra.program.model.pcode.Varnode v : q.getVariableStorage().getVarnodes()) if (v.isRegister()) { Register x = p.getRegister(v.getAddress(), v.getSize()); if (x != null) number(x, own); }
        Integer said = LeEntries.words(p).get(f.getEntryPoint().getOffset()); if (said != null && f.getParameterCount() == 0) for (int k = 0; k < Math.min(said, many); k++) own.add(first + k);             // the decompiler drops parameters that nothing uses
        for (int k = 0; k < many; k++) {
            int n = first + k; if (!own.contains(n)) break; Set<Address> dirty = new HashSet<>(); Deque<Address> work = new ArrayDeque<>();
            for (Instruction i : l.getInstructions(f.getBody(), true)) { boolean kills = false; if (i.getFlowType().isCall()) { boolean machine = i.getFlows().length > 0; for (Address a : i.getFlows()) machine &= Machine.is(a.getOffset()); kills = !machine; } if (!kills) { Set<Integer> s = new HashSet<>(); for (Object x : i.getResultObjects()) number(x, s); kills = s.contains(n); } if (kills) next(i, work); }
            while (!work.isEmpty()) { Address a = work.pop(); if (!f.getBody().contains(a) || !dirty.add(a)) continue; Instruction i = l.getInstructionAt(a); if (i != null) next(i, work); }
            if (dirty.contains(call)) break; r |= 1 << k + 1;
        }
        return r;
    }
    private static void next(Instruction i, Deque<Address> to) { if (i.getFallThrough() != null) to.add(i.getFallThrough()); if (!i.getFlowType().isCall()) to.addAll(Arrays.asList(i.getFlows())); }
    /** general registers by their number, floating point registers + 100 */
    private static void number(Object x, Set<Integer> to) {
        if (!(x instanceof Register r)) return; String s = r.getName(); int k = 1; while (k < s.length() && Character.isDigit(s.charAt(k))) k++; if (k == 1) return; int n = Integer.parseInt(s.substring(1, k)); if (n < 16 && (s.charAt(0) == 'r' || s.charAt(0) == 'f')) to.add(n + (s.charAt(0) == 'f' ? 100 : 0));
    }
    /** offset in the frame (register 13) and length of what an instruction stores there; null for others */
    private static long[] store(byte[] b) {
        int o = b[0] & 255, n; if (b.length < 4 || o != 0xd2 && o != 0xd7 && o != 0x92 && o != 0xe5 && o != 0xe3 && o != 0xeb && (o < 0x40 || o > 0x90)) return null; boolean rx = o < 0x80 || o == 0xe3; if ((b[2] >> 4 & 15) != 13 || rx && (b[1] & 15) != 0) return null; long at = (b[2] & 15) << 8 | b[3] & 255; int r = (b[1] & 15) - (b[1] >> 4 & 15) & 15;
        switch (o) {
            case 0x50: case 0x70: n = 4; break; case 0x60: n = 8; break; case 0x40: n = 2; break; case 0x42: case 0x92: n = 1; break; case 0x90: n = 4 * (r + 1); break; case 0xd2: case 0xd7: n = (b[1] & 255) + 1; break;
            case 0xe5: { int q = b[1] & 255; if (q == 0x4c) n = 4; else if (q == 0x48) n = 8; else if (q == 0x44) n = 2; else return null; break; }
            case 0xe3: case 0xeb: { int q = b[5] & 255; at |= (long) b[4] << 12; if (o == 0xe3 && q == 0x50) n = 4; else if (o == 0xe3 && q == 0x24) n = 8; else if (o == 0xe3 && q == 0x70) n = 2; else if (o == 0xe3 && q == 0x72) n = 1; else if (o == 0xeb && q == 0x90) n = 4 * (r + 1); else if (o == 0xeb && q == 0x24) n = 8 * (r + 1); else return null; break; }
            default: return null;
        }
        return new long[] { at, n };
    }
}
