package check;

import java.util.*;

/** One input of a function: a number from which everything is drawn, and the cells that were chosen on purpose. */
final class Input {
    /** kind as in Nodes; epoch 0 is the entry, k the state behind call number k */
    record Key(int kind, int epoch, long at, int width) {}
    long seed; int areas; /** its case is used whether or not it shows something new */ boolean kept; final LinkedHashMap<Key, byte[]> set; String from = "";
    /** how results and parameters of four bytes fill a register of eight: 0 by the declared type, 1 with sign, 2 without */
    Input(long seed) { this.seed = seed; set = new LinkedHashMap<>(); }
    private Input(Input o) { seed = o.seed; areas = o.areas; kept = o.kept; set = new LinkedHashMap<>(o.set); from = o.from; }
    Input copy() { return new Input(this); }
    void put(int kind, int epoch, long at, int width, long value) { byte[] b = new byte[width]; for (int i = width - 1; i >= 0; i--) { b[i] = (byte) value; value >>= 8; } put(new Key(kind, epoch, at, width), b); }
    void put(Key k, byte[] b) { set.remove(k); set.put(k, b); }
    Long get(int kind, int epoch, long at, int width) { byte[] b = set.get(new Key(kind, epoch, at, width)); return b == null ? null : value(b); }
    static long value(byte[] b) { long v = 0; for (byte x : b) v = v << 8 | x & 255; return v; }
    /** a number that looks random and depends on the seed and on what it is for */
    long draw(long a, long b) { return mix(seed * 0x9E3779B97F4A7C15L + a, b); }
    static long mix(long a, long b) { long h = (a ^ 0x2545F4914F6CDD1DL) * 0xBF58476D1CE4E5B9L + (b + 0x632BE59BD9B4E019L) * 0x94D049BB133111EBL; h ^= h >>> 31; h *= 0xD6E8FEB86659FD93L; h ^= h >>> 29; h *= 0xBF58476D1CE4E5B9L; return h ^ h >>> 32; }
    @Override public boolean equals(Object o) {
        if (!(o instanceof Input i) || i.seed != seed || i.set.size() != set.size()) return false;
        for (Map.Entry<Key, byte[]> e : set.entrySet()) { byte[] b = i.set.get(e.getKey()); if (b == null || !Arrays.equals(b, e.getValue())) return false; } return true;
    }
    @Override public int hashCode() { long h = seed; for (Map.Entry<Key, byte[]> e : set.entrySet()) h += mix(e.getKey().hashCode(), Arrays.hashCode(e.getValue())); return (int) (h ^ h >>> 32); }
}
