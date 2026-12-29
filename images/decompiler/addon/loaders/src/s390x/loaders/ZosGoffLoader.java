// Changed by the Rosetta project; the file CHANGES says how.
package s390x.loaders;

import java.io.*;
import java.util.*;

import ghidra.app.util.Option;
import ghidra.app.util.bin.ByteProvider;
import ghidra.app.util.importer.MessageLog;
import ghidra.app.util.opinion.*;
import ghidra.program.model.address.Address;
import ghidra.program.model.lang.LanguageCompilerSpecPair;
import ghidra.program.model.listing.Program;
import ghidra.program.model.symbol.*;
import ghidra.util.exception.CancelledException;

/**
 * Object files of the binder's own format (GOFF) and archives of them. An archive is opened as one program, so that calls between its members are calls by
 * name. Records have 80 bytes, X'03', type and continuation bits, then:
 *   ESD  type at 3 (0 section, 1 element of a class, 2 label, 3 part, 4 reference), identifier at 4, parent at 8, offset at 16, length at 24, the part that is
 *        the static area of a function at 44, attributes at 60 (0 addressing mode, 3 code or data, 5 loading and scope, 6 alignment), name at 70
 *   TXT  identifier at 4, offset at 12, encoding at 20, length at 22, data at 24
 *   RLD  length at 4, items from 6: flags (6, 2 reserved), then the identifiers of the target and of the place and the offset, as far as they are new
 * Classes that are not loaded (B_IDRL) are left out; parts of the deferred classes (C_WSA) lie one behind the other, those of one name in one place.
 */
public class ZosGoffLoader extends AbstractLibrarySupportLoader {
    public static final String LOADER_NAME = "z/OS GOFF Object File";
    private static final byte[] ARCHIVE = { 0x5A, 0x4C, (byte) 0x81, (byte) 0x99, (byte) 0x83, (byte) 0x88, 0x6E, 0x15 };
    private static final int SD = 0, ED = 1, LD = 2, PR = 3;

    private static final class Item {
        int id, type, parent, area; long offset, length, at = -1; String name; byte[] a; byte[] data; Item home;                 // home: the part that is its static area
        boolean deferred() { return (a[5] & 0xC0) == 0x40; }
        boolean left() { return (a[5] & 0xC0) == 0x80; }
        boolean own() { return (a[5] & 0x0F) == 1; }                                                          // known in its object only
    }
    private static final class Module { String name; final Map<Integer, Item> items = new LinkedHashMap<>(); final List<byte[]> text = new ArrayList<>(), relocations = new ArrayList<>(); }

    @Override
    public String getName() { return LOADER_NAME; }

    private static List<Module> modules(byte[] f) throws IOException {
        List<Module> out = new ArrayList<>();
        if (f.length < 8 || !Arrays.equals(Arrays.copyOf(f, 8), ARCHIVE)) { if (f.length >= 80 && f[0] == 3 && (f[1] & 0xF0) == 0xF0) out.add(module("", f, 0, f.length)); return out; }
        for (int k = 8; k + 60 <= f.length;) {
            String h = new String(f, k, 60, ZosUtil.CP037), name = h.substring(0, 16).trim(); int n; try { n = Integer.parseInt(h.substring(48, 58).trim()); } catch (NumberFormatException e) { break; }
            int from = k + 60, to = Math.min(f.length, from + n); if (name.startsWith("#1/")) { int q = Integer.parseInt(name.substring(3).trim()); name = new String(f, from, q, ZosUtil.CP037).replace('\0', ' ').trim(); from += q; }
            if (to - from >= 80 && f[from] == 3 && (f[from + 1] & 0xF0) == 0xF0) out.add(module(name.replaceAll("/$", ""), f, from, to)); k += 60 + n + (n & 1);
        }
        return out;
    }

    private static Module module(String name, byte[] f, int from, int to) {
        Module m = new Module(); m.name = name; ByteArrayOutputStream c = null; List<byte[]> all = new ArrayList<>();
        for (int k = from; k + 80 <= to && f[k] == 3; k += 80) {
            if ((f[k + 1] & 2) == 0) { if (c != null) all.add(c.toByteArray()); c = new ByteArrayOutputStream(); c.write(f, k, 80); } else if (c != null) c.write(f, k + 3, 77);
        }
        if (c != null) all.add(c.toByteArray());
        for (byte[] r : all) switch (r[1] >> 4 & 15) {
            case 0: {
                Item i = new Item(); i.type = r[3] & 255; i.id = (int) ZosUtil.u32(r, 4); i.parent = (int) ZosUtil.u32(r, 8); i.offset = ZosUtil.u32(r, 16); i.length = ZosUtil.u32(r, 24); i.area = (int) ZosUtil.u32(r, 44);
                i.a = Arrays.copyOfRange(r, 60, 70); int n = Math.min(ZosUtil.u16(r, 70), r.length - 72); i.name = ZosUtil.ebcdicName(r, 72, n); m.items.put(i.id, i); break;
            }
            case 1: m.text.add(r); break;
            case 2: m.relocations.add(r); break;
            default:
        }
        for (Item i : m.items.values()) if (i.type == LD) i.home = m.items.get(i.area);
        for (Item i : m.items.values()) if (i.length > 0x7fffffffL) { long z = 0; for (byte[] r : m.text) if ((int) ZosUtil.u32(r, 4) == i.id) z = Math.max(z, ZosUtil.u32(r, 12) + ZosUtil.u16(r, 22)); i.length = z; }
        return m;
    }

    @Override
    public Collection<LoadSpec> findSupportedLoadSpecs(ByteProvider provider) throws IOException {
        if (provider.length() < 80 || provider.length() > 1 << 28) return Collections.emptyList(); byte[] h = provider.readBytes(0, 8);
        if (!Arrays.equals(h, ARCHIVE) && !(h[0] == 3 && h[1] == (byte) 0xF0 && h[2] == 0)) return Collections.emptyList();
        List<Module> all = modules(provider.readBytes(0, provider.length())); if (all.isEmpty()) return Collections.emptyList(); boolean wide = false, below = false; String s = "zos";
        for (Module m : all) for (Item i : m.items.values()) {
            wide |= i.type != ED && i.a[0] == 4; below |= i.type != ED && i.a[0] == 1;
            if (i.type == ED && !i.left() && !i.deferred() && i.length < 1 << 26) { byte[] b = new byte[(int) i.length]; for (byte[] r : m.text) if ((int) ZosUtil.u32(r, 4) == i.id) put(b, ZosUtil.u32(r, 12), r); String q = LeEntries.linkage(b); if (q.equals("zos_xplink") || !q.equals("zos") && s.equals("zos")) s = q; }
        }
        if (wide && s.equals("zos_le")) s = "zos"; return List.of(new LoadSpec(this, below ? ZosUtil.BELOW : ZosUtil.ABOVE, new LanguageCompilerSpecPair(wide ? "s390x:BE:64:default" : "s390x:BE:32:default", s), true));
    }

    @Override
    public List<Option> getDefaultOptions(ByteProvider provider, LoadSpec spec, ghidra.framework.model.DomainObject target, boolean intoProgram, boolean mirror) {
        List<Option> l = super.getDefaultOptions(provider, spec, target, intoProgram, mirror); l.add(ZosUtil.place(spec != null && spec.getDesiredImageBase() == ZosUtil.BELOW)); return l;
    }

    private static void put(byte[] b, long at, byte[] r) { int n = Math.min(ZosUtil.u16(r, 22), r.length - 24); if (ZosUtil.u16(r, 20) == 0 && at >= 0 && at + n <= b.length) System.arraycopy(r, 24, b, (int) at, n); }
    private static long align(long a, Item i) { long n = 1L << Math.max(3, Math.min(12, i.a[6] & 31)); return a + n - 1 & -n; }

    @Override
    protected void load(Program program, Loader.ImporterSettings settings) throws IOException, LoadException, CancelledException {
        MessageLog log = settings.log(); List<Module> all = modules(settings.provider().readBytes(0, settings.provider().length())); ZosImage image = new ZosImage(program, log); int A = program.getDefaultPointerSize();
        long base = ZosUtil.place(settings.options(), program.getCompilerSpec() != null && settings.loadSpec().getDesiredImageBase() == ZosUtil.BELOW);
        try {
            // text first, each element for itself; then the deferred classes, each in one block
            long at = base; Map<String, Item> known = new HashMap<>(); Map<String, List<Item>> later = new LinkedHashMap<>(); Map<Item, Module> of = new IdentityHashMap<>(); List<Item> blocks = new ArrayList<>(); int references = 0;
            for (Module m : all) for (Item e : m.items.values()) {
                of.put(e, m); if (e.type > PR) references++; if (e.type != ED || e.left()) continue; List<Item> parts = new ArrayList<>(); for (Item i : m.items.values()) if (i.type == PR && i.parent == e.id) parts.add(i);
                if (e.deferred()) { later.computeIfAbsent(e.name, k -> new ArrayList<>()).addAll(parts); continue; }
                at = align(at, e); e.at = at; long z = at + e.length; for (Item i : parts) { z = align(z, i); i.at = z; z += i.length; } e.data = new byte[(int) (z - at)]; at = z; if (z > e.at) blocks.add(e);
            }
            long statics = 0;
            for (Map.Entry<String, List<Item>> c : later.entrySet()) {
                at = at + 0xfff & ~0xfffL; Item b = new Item(); b.name = c.getKey(); b.at = at; b.a = new byte[10]; if (b.name.startsWith("C_WSA")) statics = at; long z = at; Map<String, Item> same = new HashMap<>();
                for (Item i : c.getValue()) { Item q = i.own() ? null : same.get(i.name); if (q != null) { i.at = q.at; continue; } z = align(z, i); i.at = z; z += i.length; same.put(i.name, i); }
                b.data = new byte[(int) (z - at)]; at = z; if (z > b.at) blocks.add(b);
            }
            for (Module m : all) for (Item i : m.items.values()) {
                if (i.type == LD) { Item e = m.items.get(i.parent); if (e != null && e.at >= 0) i.at = e.at + i.offset; }
                if ((i.type == LD || i.type == PR) && !i.own() && i.at >= 0) known.putIfAbsent(i.name, i);
            }
            for (Module m : all) for (byte[] r : m.text) {
                Item i = m.items.get((int) ZosUtil.u32(r, 4)); if (i == null || i.at < 0) continue; long to = i.at + ZosUtil.u32(r, 12);
                for (Item b : blocks) if (to >= b.at && to < b.at + b.data.length) { put(b.data, to - b.at, r); break; }
            }
            for (Item b : blocks) {
                Module m = of.get(b); boolean later_ = m == null, code = !later_ && (b.name.contains("CODE") || b.name.contains("TEXT") || b.name.startsWith("B_")); String n = b.name + (m == null || m.name.isEmpty() ? "" : " " + m.name);
                image.block(n, b.at, b.data, 0, b.data.length, b.data.length, later_, code);
            }
            image.outside(references + 1); int[] n = new int[2];
            for (Module m : all) for (byte[] r : m.relocations) relocate(m, r, known, image, A, statics, n);
            // names, and where the functions are; the static area of each
            List<LeEntries.Entry> le = LeEntries.find(program); Set<Long> marked = new HashSet<>(); for (LeEntries.Entry e : le) marked.add(e.at()); StringBuilder env = new StringBuilder(); SymbolTable t = program.getSymbolTable();
            for (Module m : all) {
                boolean compiled = false; for (Item e : m.items.values()) if (e.type == ED && e.at >= 0) for (long x : marked) compiled |= x >= e.at && x < e.at + e.length; Set<Long> named = new HashSet<>();
                for (Item i : m.items.values()) if ((i.type == LD || i.type == PR) && i.at >= 0) {
                    image.label(i.at, i.name); named.add(i.at); Item w = i.home; if (i.type == LD && w != null && w.at >= 0 && marked.contains(i.at)) env.append(Long.toHexString(i.at)).append(':').append(Long.toHexString(w.at)).append(' ');
                    if (i.type == LD && !compiled && i.a[3] != 1) t.addExternalEntryPoint(image.at(i.at));
                }
                for (Item e : m.items.values()) if (e.type == ED && e.at >= 0 && !compiled && !named.contains(e.at) && e.length > 0 && (e.name.contains("TEXT") || e.name.contains("CODE"))) { Item s = m.items.get(e.parent); image.label(e.at, s == null ? null : s.name); t.addExternalEntryPoint(image.at(e.at)); }
            }
            program.getOptions("s390x").setString("Environments", env.toString().trim()); if (statics != 0) program.getOptions("s390x").setString("Static area", Long.toHexString(statics)); int found = LeEntries.declare(program);
            log.appendMsg("object files: " + all.size() + ", functions of Language Environment " + found + ", relocated words " + n[0] + ", not understood " + n[1]);
        } catch (Exception x) { log.appendException(x); throw new LoadException("object file: " + x); }
    }

    /** address constants, distances, and the addresses of static areas that function descriptors have */
    private static void relocate(Module m, byte[] r, Map<String, Item> known, ZosImage image, int A, long statics, int[] n) {
        int k = 6, end = Math.min(r.length, 6 + ZosUtil.u16(r, 4)), target = 0, place = 0; long offset = 0;
        while (k + 8 <= end) {
            int f = r[k] & 255, kind = r[k + 1] >> 4 & 15, action = r[k + 2] >> 1 & 127, size = r[k + 4] & 255; boolean store = (r[k + 2] & 1) != 0; k += 8;
            if ((f & 0x80) == 0) { target = (int) ZosUtil.u32(r, k); k += 4; } if ((f & 0x40) == 0) { place = (int) ZosUtil.u32(r, k); k += 4; }
            if ((f & 0x20) == 0) { offset = ZosUtil.u32(r, k); k += 4; if ((f & 2) != 0) { offset = offset << 32 | ZosUtil.u32(r, k); k += 4; } }
            Item to = m.items.get(target), at = m.items.get(place); if (to == null || at == null) { n[1]++; ZosUtil.leftOut(image.p, "relocation", at == null || at.at < 0 ? 0 : at.at + offset, size); continue; } if (at.at < 0) continue; long p = at.at + offset, v; String name = to.name; Item here = to;
            if (to.type > PR) here = known.get(to.name);
            if (here == null || here.at < 0) { Address x = to.type > PR ? image.external(to.name) : null; if (x == null) { n[1]++; ZosUtil.leftOut(image.p, "relocation", p, size); continue; } v = kind == 7 ? 0 : x.getOffset(); }
            else if (kind == 7) v = here.home == null || here.home.at < 0 ? 0 : here.home.at;
            else if (kind == 1) v = here.at - statics; else if (kind == 0) v = here.at; else if (kind == 6) { v = here.at - p >> 1; } else { n[1]++; ZosUtil.leftOut(image.p, "relocation", p, size); continue; }
            if (size != 2 && size != 3 && size != 4 && size != 8 || action > 1) { n[1]++; ZosUtil.leftOut(image.p, "relocation", p, size); continue; }
            try { long was = store ? 0 : image.word(p, size); image.word(p, action == 1 ? was - v : was + v, size, name); n[0]++; } catch (Exception e) { n[1]++; ZosUtil.leftOut(image.p, "relocation", p, size); }
        }
    }
}
