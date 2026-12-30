package check;

import java.nio.ByteBuffer;
import java.nio.file.*;
import java.util.*;

/** Plays the cases of the oracle (oracle/gen.py) on the machine of this checker: records of 1024 bytes, one instruction each. */
final class OracleRun {
    static void main(Path in, Path out) throws Exception {
        byte[] all = Files.readAllBytes(in); ByteBuffer o = ByteBuffer.allocate(all.length); Program p = new Program(); p.pointer = 8; p.stackPointer = "r15"; p.convention = "";
        p.blocks.add(new Program.Block("code", 0x30000, 0x1000, true, true, null)); p.blocks.add(new Program.Block("data", 0x40000, 0x1000, true, false, null)); World w = new World(p); w.f = new Program.Fn();
        Cpu c = new Cpu(); c.cached = false;
        for (int at = 0; at + 1024 <= all.length; at += 1024) {
            byte[] q = Arrays.copyOfRange(all, at, at + 1024); ByteBuffer b = ByteBuffer.wrap(q); Mem m = new Mem(w, new Input(0), new Nodes()); c.storage(m, m.t); Arrays.fill(c.rn, 0); Arrays.fill(c.fn, 0);
            for (int i = 0; i < 16; i++) { c.r[i] = b.getLong(8 * i); c.vh[i] = b.getLong(128 + 8 * i); }
            long mask = b.getLong(256); c.mode = (mask & 0x100000000L) != 0 ? 64 : (mask & 0x80000000L) != 0 ? 31 : 24; c.cc = (int) (mask >>> 44) & 3; c.pm = 0; c.fpc = 0; c.ck = 0;
            byte[] fill = new byte[0x1000]; for (int i = 0; i < 0x1000; i += 2) { fill[i] = 0x0A; fill[i + 1] = (byte) 254; } System.arraycopy(q, 288, fill, 0, 64); m.put(0x30000, fill); byte[] data = Arrays.copyOfRange(q, 384, 1024); m.put(0x40000, data); if (c.mode == 64 && (at / 1024 & 1) == 1) for (int i = 0; i < 16; i++) { c.rn[i] = m.t.cell(Nodes.REGISTER, 0, i, c.r[i], 8); c.rw[i] = 8; }
            c.pc = 0x30000; int kind = 1, code = 0, steps = 0;
            try { while (true) { int s = c.step(); if (s == Cpu.SVC) { code = c.code; break; } if (s == Cpu.SYSTEM) { kind = 3; break; } if (++steps > 40) { kind = 3; break; } } }
            catch (Fault f) { kind = f.kind == Fault.CHECK ? 2 : 3; code = f.code; if (f.kind == Fault.CHECK && f.code == 8) { } }
            for (int i = 0; i < 16; i++) { b.putLong(8 * i, c.r[i]); b.putLong(128 + 8 * i, c.vh[i]); } b.put(258, (byte) (c.cc << 4)); b.putLong(264, kind == 1 ? c.next : c.pc); b.putInt(272, kind); b.putInt(276, code); System.arraycopy(m.bytes(0x40000, 640), 0, q, 384, 640); o.put(q);
        }
        Files.write(out, o.array());
    }
}
