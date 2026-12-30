package check;

/** Code page 1047, the one that C programs on z/OS are compiled with. */
final class Ebcdic {
    private static final String TABLE = ""
        + "000102039c09867f978d8e0b0c0d0e0f101112139d0a08871819928f1c1d1e1f808182838485171b88898a8b8c050607909116939495960498999a9b14159e1a"
        + "20a0e2e4e0e1e3e5e7f1a22e3c282b7c26e9eaebe8edeeefecdf21242a293b5e2d2fc2c4c0c1c3c5c7d1a62c255f3e3ff8c9cacbc8cdcecfcc603a2340273d22"
        + "d8616263646566676869abbbf0fdfeb1b06a6b6c6d6e6f707172aabae6b8c6a4b57e737475767778797aa1bfd05bdeaeaca3a5b7a9a7b6bcbdbedda8af5db4d7"
        + "7b414243444546474849adf4f6f2f3f57d4a4b4c4d4e4f505152b9fbfcf9faff5cf7535455565758595ab2d4d6d2d3d530313233343536373839b3dbdcd9da9f";
    private static final int[] TO = new int[256]; private static final char[] FROM = new char[256];
    static { for (int i = 0; i < 256; i++) { int c = Integer.parseInt(TABLE.substring(2 * i, 2 * i + 2), 16); FROM[i] = (char) c; TO[c] = i; } }
    static int of(char c) { return c < 256 ? TO[c] : 0x6F; }
    static char to(int b) { return FROM[b & 255]; }
}
