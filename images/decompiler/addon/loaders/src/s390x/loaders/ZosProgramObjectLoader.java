// Changed by the Rosetta project; the file CHANGES says how.
package s390x.loaders;

import java.io.IOException;
import java.util.*;

import ghidra.app.util.Option;
import ghidra.app.util.bin.ByteProvider;
import ghidra.app.util.importer.MessageLog;
import ghidra.app.util.opinion.*;
import ghidra.program.model.address.Address;
import ghidra.program.model.lang.LanguageCompilerSpecPair;
import ghidra.program.model.listing.Program;
import ghidra.program.model.symbol.SourceType;
import ghidra.util.exception.CancelledException;

/**
 * Program objects as they lie in the files of z/OS UNIX and in the members of a PDSE. IBM describes them through the binder's interfaces only; the
 * layout below was read from program objects of versions 3 and 4 (31-bit standard linkage, 64-bit XPLINK), whose relocation tables decode to their
 * last byte and whose names agree with the description blocks in the text. In versions 1 and 2 the text is always one piece, which is part 7 as a whole:
 * version 1 has no table of segments, and in that of version 2 the first flag means "loaded", where it means "not loaded" in 3 and 4.
 *
 *   IEWPLMH   header: at 12 the version of the format, at 20 the number of parts, then for each a number, an offset and a length (12 bytes)
 *   part 3    attributes: at 4 attribute bytes (X'80' reentrant), at 7 the addressing mode, at 10 the storage, at 14 the entry point
 *   part 5    IEWPRDT: relocations by page: page (4), segment (2), 4 bytes, count (2), then groups
 *   part 6    IEWLIDX with IEWPSEGM (segments: length, offset in the file, address, flags) and IEWPDSIT (names of the deferred segments, C_WSA)
 *   part 7    the text
 *   part 8    IEWBXLF: names, classes and symbols, when the binder left them there
 */
public class ZosProgramObjectLoader extends AbstractLibrarySupportLoader {
    public static final String LOADER_NAME = "z/OS Program Object";
    static final byte[] EYE = eye("IEWPLMH ");

    static byte[] eye(String s) { byte[] b = new byte[s.length()]; java.nio.ByteBuffer x = ZosUtil.CP037.encode(s); x.get(b); return b; }

    @Override public String getName() { return LOADER_NAME; }

    static final class Segment { long length, file, flags, start = -1; String name; boolean loaded() { return (flags & 0x80) == 0; } boolean deferred() { return (flags & 0xC0) == 0x40; } }

    /** the parts of the file */
    static final class Parts {
        final byte[] f; final Map<Integer, int[]> part = new HashMap<>(); final List<Segment> segments = new ArrayList<>(); int amode, entry; boolean reentrant, xplink; String member;

        Parts(byte[] f) throws IOException {
            this.f = f; if (f.length < 0x78 || !Arrays.equals(Arrays.copyOf(f, 8), EYE)) throw new IOException("no program object"); int format = f[12] & 255; if (format < 1 || format > 4) throw new IOException("format " + format + " is not known (1 to 4 are)"); int n = (int) u(0x14); if (n < 1 || n > 32) throw new IOException("number of parts " + n);
            for (int k = 0; k < n; k++) part.put(ZosUtil.u16(f, 0x18 + 12 * k), new int[] { (int) u(0x1c + 12 * k), (int) u(0x20 + 12 * k) });
            int[] a = part.get(3), t = part.get(7), x = part.get(6), m = part.get(2); if (a == null || t == null || t[1] == 0) throw new IOException("no text");
            reentrant = (f[a[0] + 4] & 0x80) != 0; amode = switch (f[a[0] + 7] & 3) { case 1 -> 64; case 2, 3 -> 31; default -> 24; }; entry = (int) u(a[0] + 14); if (m != null) member = ZosUtil.ebcdicName(f, m[0], Math.min(m[1], 64));
            if (x != null) for (int p = x[0]; p + 16 < x[0] + x[1]; p += 4) {
                if (format > 2 && is(p, "IEWPSEGM")) { long c = u(p + 16); for (int k = 0; k < c && p + 0x24 + 16 * k <= f.length; k++) { Segment s = new Segment(); s.length = u(p + 20 + 16 * k); s.file = u(p + 24 + 16 * k); s.flags = f[p + 32 + 16 * k] & 255; segments.add(s); } }
                if (is(p, "IEWPDSIT")) { long c = u(p + 16); for (int k = 0; k < c && p + 0x34 + 0x20 * k <= f.length; k++) { int s = ZosUtil.u16(f, p + 36 + 0x20 * k); if (s > 0 && s <= segments.size()) segments.get(s - 1).name = ZosUtil.ebcdicName(f, p + 20 + 0x20 * k, 16); } }
            }
            if (segments.isEmpty()) { Segment s = new Segment(); s.length = t[1]; s.file = t[0]; segments.add(s); }
            for (int p = t[0]; p + 8 <= Math.min(f.length, t[0] + t[1]) && !xplink; p += 4) xplink = f[p] == 0 && f[p + 1] == (byte) 0xC3 && f[p + 2] == 0 && f[p + 3] == (byte) 0xC5 && f[p + 4] == 0 && f[p + 5] == (byte) 0xC5 && f[p + 6] == 0 && f[p + 7] == (byte) 0xF1;
        }
        /** whether anything of the text would be loaded */
        boolean text() { int[] t = part.get(7); for (Segment s : segments) if (s.loaded() && s.file > 0 && s.file < Math.min(f.length, (long) t[0] + t[1]) && s.file + s.length > t[0]) return true; return false; }
        static Parts read(byte[] f) throws IOException { Parts o; try { o = new Parts(f); } catch (RuntimeException e) { throw new IOException("the header or a table points behind the end of the file"); } if (!o.text()) throw new IOException("no segment that is loaded has the text"); return o; }
        long u(int a) { return ZosUtil.u32(f, a); }
        boolean is(int a, String s) { byte[] e = eye(s); return a + e.length <= f.length && Arrays.equals(Arrays.copyOfRange(f, a, a + e.length), e); }
    }

    @Override
    public Collection<LoadSpec> findSupportedLoadSpecs(ByteProvider provider) throws IOException {
        if (provider.length() < 0x100 || !Arrays.equals(provider.readBytes(0, 8), EYE)) return Collections.emptyList();
        Parts o; try { o = Parts.read(provider.readBytes(0, provider.length())); } catch (IOException e) { return List.of(new LoadSpec(this, ZosUtil.ABOVE, new LanguageCompilerSpecPair("s390x:BE:32:default", "default"), true)); }          // load says why it is refused
        return List.of(new LoadSpec(this, o.amode == 24 ? ZosUtil.BELOW : ZosUtil.ABOVE, new LanguageCompilerSpecPair(o.amode == 64 ? "s390x:BE:64:default" : "s390x:BE:32:default", o.amode == 64 && !o.xplink ? "zos" : LeEntries.linkage(o.f)), true));
    }

    @Override
    public List<Option> getDefaultOptions(ByteProvider provider, LoadSpec spec, ghidra.framework.model.DomainObject target, boolean intoProgram, boolean mirror) {
        List<Option> l = super.getDefaultOptions(provider, spec, target, intoProgram, mirror); l.add(ZosUtil.place(spec != null && spec.getDesiredImageBase() == ZosUtil.BELOW)); return l;
    }

    @Override
    protected void load(Program program, Loader.ImporterSettings settings) throws IOException, LoadException, CancelledException {
        MessageLog log = settings.log(); byte[] f = settings.provider().readBytes(0, settings.provider().length()); Parts o; try { o = Parts.read(f); } catch (IOException e) { String s = "program object is refused: " + e.getMessage(); ghidra.util.Msg.error(ZosProgramObjectLoader.class, s); throw new LoadException(s); }         // Ghidra without a window does not print the reason of a refusal
        ZosImage image = new ZosImage(program, log); int A = program.getDefaultPointerSize();
        long base = ZosUtil.place(settings.options(), o.amode == 24);
        try {
            long at = base; int k = 0;
            for (Segment s : o.segments) {
                k++; if (!s.loaded() || s.length == 0) continue; s.start = at; long stored = s.file == 0 ? 0 : Math.max(0, Math.min(s.length, f.length - s.file));
                image.block(k == 1 ? "TEXT" : s.name != null && !s.name.isEmpty() ? s.name : "SEGMENT" + k, at, f, (int) s.file, stored, s.length, s.deferred() || !o.reentrant, !s.deferred()); at = at + s.length + 0xfff & ~0xfffL;
            }
            for (Segment s : o.segments) if (s.start >= base && s.name != null && s.name.startsWith("C_WSA")) program.getOptions("s390x").setString("Static area", Long.toHexString(s.start));
            relocate(o, image); Map<String, Long> imports = imports(o, image, A); image.outside(imports.size() + 1);
            for (Map.Entry<String, Long> e : imports.entrySet()) { Address x = image.external(e.getKey().substring(e.getKey().indexOf(' ') + 1)); if (x != null) image.word(e.getValue(), x.getOffset(), A, e.getKey()); }
            int named = names(o, image), found = LeEntries.declare(program); Address e = image.at(base + o.entry);
            if (program.getSymbolTable().getPrimarySymbol(e) == null) program.getSymbolTable().createLabel(e, "entry", SourceType.IMPORTED); program.getSymbolTable().addExternalEntryPoint(e);
            log.appendMsg("program object: AMODE " + o.amode + (o.xplink ? ", XPLINK" : "") + ", names " + named + ", functions of Language Environment " + found + ", names of other modules " + imports.size());
        } catch (CancelledException | IOException x) { throw x; }
        catch (Exception x) { log.appendException(x); throw new LoadException("program object: " + x.getMessage()); }
    }

    /**
     * The relocation table: address constants of the segment itself (1; 2 with three bytes; 3 single ones, with flags, which stand on places that are no multiple of their length), and of another segment (4). The value
     * replaces what is in the text. Flags of kind 3: X'80' the address of the segment is subtracted, X'40' another entry for the same place follows, so that the addresses cancel and the sum of both values is a distance;
     * X'20' the constant goes on in the next page, X'10' the same entry again in the group of that page, with a negative offset. What does not fit this is left out and said.
     */
    private static void relocate(Parts o, ZosImage image) {
        int[] r = o.part.get(5); if (r == null || r[1] < 0x20) return; int p = r[0] + 0x14, end = r[0] + r[1], n = o.segments.size(); long[] first = new long[n + 1]; for (int k = 0; k < n; k++) first[k + 1] = first[k] + (o.segments.get(k).length + 0xfff) / 0x1000;
        int done = 0; Map<Long, Single> single = new TreeMap<>();
        while (p + 12 <= end) {
            long page = o.u(p); int seg = ZosUtil.u16(o.f, p + 4), all = ZosUtil.u16(o.f, p + 10); p += 12; if (seg < 1 || seg > n || all == 0) { write(image, single); image.log.appendMsg("relocations: page " + page + " not understood, " + done + " done"); Segment q = o.segments.get(0); ZosUtil.leftOut(image.p, "relocation", q.start, q.length); return; }
            Segment s = o.segments.get(seg - 1); long at = s.start + (page - first[seg - 1]) * 0x1000;
            for (int k = 0; k < all;) {
                int t = o.f[p] & 255, z = (t & 0x80) != 0 ? 8 : 4;
                if ((t & 0x7f) == 1 || t == 2) { int c = ZosUtil.u16(o.f, p + 2); p += 4; for (int j = 0; j < c; j++, p += 2 + z) { long a = at + ZosUtil.u16(o.f, p), v = s.start + value(o, p + 2, z); if (t != 2) image.word(a, v, z, null); else if (v >>> 24 == 0) image.word(a, v, 3, null); else ZosUtil.leftOut(image.p, "relocation", a, 3); done++; } k += Math.max(1, c); }
                else if ((t & 0x7f) == 4) { int g = ZosUtil.u16(o.f, p + 2); long b = g >= 1 && g <= n ? o.segments.get(g - 1).start : -1, a = at + ZosUtil.u16(o.f, p + 4); if (b >= 0) image.word(a, b + value(o, p + 6, z), z, null); else ZosUtil.leftOut(image.p, "relocation", a, z); p += 6 + z; k++; done++; }
                else if ((t & 0x7f) == 3) { long a = at + (short) ZosUtil.u16(o.f, p + 2); single.computeIfAbsent(a, q -> new Single(z, s.start)).entry(o.f[p + 1], value(o, p + 4, z)); p += 4 + z; k++; done++; }
                else if ((t & 0x7f) == 5) { p += 4; k++; }
                else { write(image, single); image.log.appendMsg("relocations: kind " + Integer.toHexString(t) + " in page " + page + " not understood, " + done + " done"); ZosUtil.leftOut(image.p, "relocation", at, Math.max(1, s.start + s.length - at)); return; }
            }
            p += (r[0] - p) & 3;
        }
        write(image, single);
    }
    /** the entries of kind 3 for one place */
    private static final class Single {
        final int size; final long segment; private long sum, addresses; private int entries; private boolean more, goesOn, bad;
        Single(int size, long segment) { this.size = size; this.segment = segment; }
        void entry(int flags, long v) {
            if ((flags & 0x10) != 0) { bad |= !goesOn; return; }                    // it was read in the page before
            entries++; bad |= entries > 1 && !more; more = (flags & 0x40) != 0; goesOn |= (flags & 0x20) != 0; sum += v; addresses += (flags & 0x80) != 0 ? -1 : 1;
        }
        boolean good() { return !bad && !more && (entries == 1 && addresses == 1 || entries == 2 && addresses == 0); }
    }
    private static void write(ZosImage image, Map<Long, Single> l) { for (Map.Entry<Long, Single> x : l.entrySet()) { Single e = x.getValue(); if (e.good()) image.word(x.getKey(), e.sum + e.addresses * e.segment, e.size, null); else ZosUtil.leftOut(image.p, "relocation", x.getKey(), e.size); } }
    private static long value(Parts o, int a, int size) { return size == 4 ? (int) o.u(a) : o.u(a) << 32 | o.u(a + 4); }

    /** function descriptors in the static area whose code address is the routine that binds a DLL at the first call: name and place of the code address */
    private static Map<String, Long> imports(Parts o, ZosImage image, int A) {
        Map<String, Long> out = new LinkedHashMap<>(); long t = o.segments.get(0).start, z = t + o.segments.get(0).length;
        for (Segment s : o.segments) if (s.deferred() && s.start >= 0) for (long a = s.start; a + 2 * A <= s.start + s.length; a += A) try {
            long e = image.word(a, A), c = image.word(a + A, A); if (e < t || e + 28 > z || c < t || c >= z || (c & 1) != 0) continue;
            long q = image.word(e + 8, 4) & 0x7fffffffL, d = image.word(e + 12, 4) & 0x7fffffffL; if (q < t || q + 2 > z || d < t || d >= z || image.word(e, 8) != 0) continue;
            int off = (int) (o.segments.get(0).file + q - t); String n = LeEntries.name(o.f, off); if (n != null) out.put(out.size() + " " + n, a + A);
        } catch (Exception x) { /* no descriptor */ }
        return out;
    }

    /** the binder's symbols: labels in the text and names of the variables in the static area */
    private static int names(Parts o, ZosImage image) {
        int[] x = o.part.get(8); int done = 0; if (x == null || x[1] < 0x40 || !o.is(x[0], "IEWBXLF ")) return 0; int list = (int) o.u(x[0] + 20), classes = (int) o.u(x[0] + 24);
        if (list <= 0 || list + 24 > o.f.length || !o.is(list + 16, "NAME") || classes <= 0 || classes + 24 > o.f.length || !o.is(classes + 16, "PCLS")) return 0;
        int many = (int) o.u(list + 20); String[] name = new String[many + 1]; for (int k = 1; k <= many && list + 24 + 4 * k <= o.f.length; k++) { int a = (int) o.u(list + 20 + 4 * k); name[k] = a > 0 && a + 3 < o.f.length ? LeEntries.name(o.f, a + 1) : null; }
        Map<Long, long[]> place = new HashMap<>(); int cn = (int) o.u(classes + 20); for (int k = 0; k < cn && classes + 24 + 38 * (k + 1) <= o.f.length; k++) { int a = classes + 24 + 38 * k; place.putIfAbsent(o.u(a + 4), new long[] { ZosUtil.u16(o.f, a + 20), o.u(a + 8) }); }
        Segment table = null; for (Segment s : o.segments) if (!s.loaded() && s.file > 0 && s.length >= 72 && s.length % 72 == 0 && s.file + s.length <= o.f.length && o.is((int) s.file + 52, "SDSD")) { table = s; break; }
        if (table == null) return 0; int rows = (int) (table.length / 72), from = (int) table.file; Map<Long, Long> size = new HashMap<>();
        for (int k = 0; k < rows; k++) { int a = from + 72 * k; if (o.is(a + 52, "ED")) size.merge(o.u(a + 12), o.u(a + 24) + o.u(a + 32), Math::max); }
        for (int k = 0; k < rows; k++) {
            int a = from + 72 * k; boolean ld = o.is(a + 52, "LDLD"), pr = o.is(a + 52, "PRPR"); if (!ld && !pr) continue; long i = o.u(a); if (i <= 0 || i > many || name[(int) i] == null) continue;
            long[] c = place.get(size.getOrDefault(o.u(a + 12), -1L)); Segment s = null; long at = 0;
            if (c != null && c[0] >= 1 && c[0] <= o.segments.size()) { s = o.segments.get((int) c[0] - 1); long before = 0; for (int j = 0; j < c[0] - 1; j++) before += o.segments.get(j).length; at = c[0] == 1 ? c[1] : c[1] - before; }
            if (s == null || s.start < 0 || at + o.u(a + 32) >= s.length || at < 0) continue; long v = s.start + at + o.u(a + 32); image.label(v, name[(int) i]); done++;
            if (ld && c[0] == 1 && CodeStart.at(image.p, image.at(v))) image.p.getSymbolTable().addExternalEntryPoint(image.at(v));
        }
        return done;
    }
}
