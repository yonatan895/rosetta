/* integers of 32 and 64 bits, with and without sign */
int popcount(unsigned int x) { int n = 0; while (x) { x &= x - 1; n++; } return n; }
unsigned int reverse_bits(unsigned int x) { unsigned int r = 0; for (int i = 0; i < 32; i++) { r = r << 1 | (x & 1); x >>= 1; } return r; }
unsigned int rotate_left(unsigned int x, int n) { n &= 31; return n ? x << n | x >> (32 - n) : x; }
unsigned int swap_bytes(unsigned int x) { return x << 24 | (x & 0xff00) << 8 | (x >> 8 & 0xff00) | x >> 24; }
int parity(unsigned int x) { x ^= x >> 16; x ^= x >> 8; x ^= x >> 4; return 0x6996 >> (x & 15) & 1; }
int highest_bit(unsigned long x) { int n = -1; while (x) { x >>= 1; n++; } return n; }
int gcd_of(int a, int b) { unsigned int x = a < 0 ? 0u - a : a, y = b < 0 ? 0u - b : b; while (y) { unsigned int t = x % y; x = y; y = t; } return (int)x; }
int divide(int a, int b) { return b == 0 || b == -1 ? 0 : a / b; }
int remainder_of(int a, int b) { return b == 0 || b == -1 ? 0 : a % b; }
long long_divide(long a, long b) { return b == 0 || b == -1 ? 0 : a / b; }
unsigned long ulong_divide(unsigned long a, unsigned int b) { return b ? a / b : 0; }
int shift_right(int a, int n) { return a >> (n & 31); }
long shift_long(long a, int n) { return n & 1 ? a >> (n & 63) : (long)((unsigned long)a >> (n & 63)); }
int less(int a, int b) { return a < b; }
int less_unsigned(unsigned int a, unsigned int b) { return a < b; }
int between(int x, int lo, int hi) { return x >= lo && x <= hi; }
long widen(int a, unsigned int b) { return (long)a * 3 + b; }
int narrow(long a) { return (int)(a >> 8); }
int isqrt(int n) { int r = 0; if (n < 0) return -1; for (int b = 1 << 15; b; b >>= 1) { long t = r | b; if (t * t <= n) r |= b; } return r; }
int collatz(int n) { int k = 0; long x = n; if (n < 1) return -1; while (x != 1 && k < 200) { x = x & 1 ? 3 * x + 1 : x / 2; k++; } return k; }
int bits_between(unsigned int x, int from, int n) { from &= 15; n = n & 7; return (int)(x >> from & ((1u << n) - 1)); }
int sign_of(long x) { return x < 0 ? -1 : x > 0; }
int abs_diff(int a, int b) { return a > b ? a - b : b - a; }
int mid(int a, int b, int c) { return a < b ? b < c ? b : a < c ? c : a : a < c ? a : b < c ? c : b; }
unsigned int mix(unsigned int h) { h ^= h >> 16; h *= 0x85ebca6bu; h ^= h >> 13; h *= 0xc2b2ae35u; return h ^ h >> 16; }
unsigned long hash64(const unsigned char *p, int n) { unsigned long h = 0xcbf29ce484222325ul; for (int i = 0; i < n; i++) { h ^= p[i]; h *= 0x100000001b3ul; } return h; }
int days_mod(int days) { int r = days % 7; return r < 0 ? r + 7 : r; }
int saturate(long a) { return a > 2147483647L ? 2147483647 : a < -2147483647L - 1 ? -2147483647 - 1 : (int)a; }
