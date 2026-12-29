// Changed by the Rosetta project; the file CHANGES says how.
// ZosUtil.java -- shared parsing helpers for the z/OS loaders.
// EBCDIC (Cp037) name decoding and big-endian readers.
package s390x.loaders;

import java.nio.charset.Charset;

public class ZosUtil {

    public static final Charset CP037 = Charset.forName("Cp037");

    /** Decode an EBCDIC blank-padded name field, trimming trailing blanks. */
    public static String ebcdicName(byte[] buf, int off, int len) {
        String s = new String(buf, off, len, CP037);
        int end = s.length();
        while (end > 0 && (s.charAt(end - 1) == ' ' || s.charAt(end - 1) == '\0')) {
            end--;
        }
        return s.substring(0, end);
    }

    public static int u16(byte[] b, int off) {
        return ((b[off] & 0xff) << 8) | (b[off + 1] & 0xff);
    }

    public static int u24(byte[] b, int off) {
        return ((b[off] & 0xff) << 16) | ((b[off + 1] & 0xff) << 8) | (b[off + 2] & 0xff);
    }

    public static long u32(byte[] b, int off) {
        return ((long) (b[off] & 0xff) << 24) | ((b[off + 1] & 0xff) << 16) |
               ((b[off + 2] & 0xff) << 8) | (b[off + 3] & 0xff);
    }

    /** Make a string safe for use as a Ghidra memory-block / symbol name. */
    public static String sanitize(String name, String fallback) {
        if (name == null || name.isEmpty()) {
            return fallback;
        }
        StringBuilder sb = new StringBuilder();
        for (int i = 0; i < name.length(); i++) {
            char c = name.charAt(i);
            if ((c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') ||
                (c >= '0' && c <= '9') || c == '_' || c == '$' || c == '#') {
                sb.append(c);
            } else {
                sb.append('_');
            }
        }
        String s = sb.toString();
        return s.isEmpty() ? fallback : s;
    }

    /**
     * notes for a program that reads the result what of the module is not in Ghidra's image: "Left out" has the number for each kind (overlay=2 relocation=1), "Left out at" the first
     * hundred places (overlay@b01000+1a0). Kinds: overlay (a section at the place of another one), section (its type is not known), text (it could not be written or belongs to no section), relocation (an address
     * constant that was not understood keeps its value from the file).
     */
    static void leftOut(ghidra.program.model.listing.Program p, String kind, long at, long size) {
        ghidra.framework.options.Options o = p.getOptions("s390x"); java.util.Map<String, Integer> n = new java.util.TreeMap<>(); int all = 0;
        for (String s : o.getString("Left out", "").split(" ")) { int k = s.indexOf('='); if (k > 0) { int c = Integer.parseInt(s.substring(k + 1)); n.put(s.substring(0, k), c); all += c; } }
        n.merge(kind, 1, Integer::sum); StringBuilder b = new StringBuilder(); n.forEach((k, c) -> b.append(b.length() == 0 ? "" : " ").append(k).append('=').append(c)); o.setString("Left out", b.toString());
        if (all < 100) o.setString("Left out at", (o.getString("Left out at", "") + " " + kind + "@" + Long.toHexString(at) + "+" + Long.toHexString(size)).trim());
    }

    /** Parse a hex ("0x...") or decimal image-base option value. */
    /**
     * where a program is loaded when nobody names a place. The numbers of a program must not look like places in it: from 64 KB on lie a buffer's size,
     * 100000 and the seconds of a day, and the decompiler shows a number that hits the program as the name of what lies there. An address never stands in an
     * instruction as a number (programs can be loaded anywhere), so with these two places a number in this range is an address. The low digits are the offset in the program.
     */
    public static final long ABOVE = 0x2A300000L, BELOW = 0xB00000L;
    public static final String IMAGE_BASE_OPTION = "Image Base (hex)";
    public static ghidra.app.util.Option place(boolean below) { return new ghidra.app.util.Option(IMAGE_BASE_OPTION, "0x" + Long.toHexString(below ? BELOW : ABOVE), String.class, ghidra.app.util.opinion.Loader.COMMAND_LINE_ARG_PREFIX + "-imageBase"); }
    public static long place(java.util.List<ghidra.app.util.Option> options, boolean below) { for (ghidra.app.util.Option o : options) if (o.getName().equals(IMAGE_BASE_OPTION) && o.getValue() != null) return parseBase(o.getValue().toString(), below ? BELOW : ABOVE); return below ? BELOW : ABOVE; }

    public static long parseBase(String s, long dflt) {
        if (s == null) {
            return dflt;
        }
        s = s.trim();
        try {
            if (s.startsWith("0x") || s.startsWith("0X")) {
                return Long.parseLong(s.substring(2), 16);
            }
            return Long.parseLong(s, 16);
        } catch (NumberFormatException e) {
            return dflt;
        }
    }
}
