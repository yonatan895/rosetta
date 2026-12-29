/* What the names mean that stand in the C for one machine instruction, as C.
 *
 * The decompiler shows an instruction that C has no operator for as a call: packed_add(p, n, q, m) is AP, translate(p, n, table) is TR.
 * Lengths are numbers of bytes. Results: -1, 0 or 1 like a comparison; 2 where decimal digits are lost. The definitions are those that the
 * comparison with an emulated CPU uses (oracle/Emu.java), so a function that contains such calls can be compiled for s390x and run.
 * Supervisor calls (svc13_abend, svc35_wto ...) are defined as the instruction alone, without registers: enough to compile, not to run.
 * program_call, get, put and the functions named after an instruction in capital letters need the operating system or the real machine:
 * they are declared nowhere, a compiler names them.
 */
#ifndef S390X_OPS_H
#define S390X_OPS_H
typedef unsigned char s390_b; typedef long s390_n; typedef long long s390_ll;
#ifdef __s390__
#define S390_SVC(n) __asm__ volatile (".byte 10," #n)
#define S390_STOP() __asm__ volatile (".short 0")                                              /* an operation exception; a compiler makes no compare-and-trap of it */
#else
#define S390_SVC(n) __builtin_trap()
#define S390_STOP() __builtin_trap()
#endif

static void s390_copy(s390_b *a, const s390_b *b, s390_n n) { s390_n i; for (i = 0; i < n; i++) ((volatile s390_b *)a)[i] = b[i]; }
static void s390_fill(s390_b *a, int v, s390_n n) { s390_n i; for (i = 0; i < n; i++) ((volatile s390_b *)a)[i] = v; }
static int s390_compare(const s390_b *a, const s390_b *b, s390_n n) { s390_n i; for (i = 0; i < n; i++) if (a[i] != b[i]) return a[i] < b[i] ? -1 : 1; return 0; }
static int s390_and(s390_b *a, const s390_b *b, s390_n n) { s390_n i; int c = 0; for (i = 0; i < n; i++) c |= a[i] &= b[i]; return c != 0; }
static int s390_or(s390_b *a, const s390_b *b, s390_n n) { s390_n i; int c = 0; for (i = 0; i < n; i++) c |= a[i] |= b[i]; return c != 0; }
static int s390_xor(s390_b *a, const s390_b *b, s390_n n) { s390_n i; int c = 0; for (i = 0; i < n; i++) c |= a[i] ^= b[i]; return c != 0; }
static int s390_any(const s390_b *a, s390_n n) { s390_n i; for (i = 0; i < n; i++) if (a[i]) return 1; return 0; }
static void s390_translate(s390_b *a, s390_n n, const s390_b *t) { s390_n i; for (i = 0; i < n; i++) a[i] = t[a[i]]; }
static s390_b *s390_translate_test(s390_b *a, s390_n n, const s390_b *t) { s390_n i; for (i = 0; i < n; i++) if (t[a[i]]) return a + i; return 0; }     /* the first byte with a function byte that is not zero, or 0 */
static void s390_zones(s390_b *a, const s390_b *b, s390_n n) { s390_n i; for (i = 0; i < n; i++) a[i] = (a[i] & 15) | (b[i] & 240); }
static void s390_numerics(s390_b *a, const s390_b *b, s390_n n) { s390_n i; for (i = 0; i < n; i++) a[i] = (a[i] & 240) | (b[i] & 15); }
static void s390_inverse(s390_b *a, const s390_b *b, s390_n n) { s390_n i; for (i = 0; i < n; i++) a[i] = b[-i]; }                        /* b is the last byte of the source */
static void s390_offset(s390_b *a, s390_n n, const s390_b *b, s390_n m) { s390_n i = n - 1, j = m - 1; int lo = b[j], hi; a[i] = (a[i] & 15) | (lo & 15) << 4; while (i > 0) { i--; hi = lo >> 4; j--; lo = j >= 0 ? b[j] : 0; a[i] = hi | (lo & 15) << 4; } }
static void s390_pack(s390_b *a, s390_n n, const s390_b *b, s390_n m) { s390_n i = n - 1, j = m - 1; int x = b[j], lo, hi; a[i] = x >> 4 | (x & 15) << 4; while (i > 0) { i--; j--; lo = j >= 0 ? b[j] & 15 : 0; j--; hi = j >= 0 ? b[j] & 15 : 0; a[i] = hi << 4 | lo; } }
static void s390_unpack(s390_b *a, s390_n n, const s390_b *b, s390_n m) { s390_n i = n - 1, j = m - 1; int x = b[j]; a[i] = x >> 4 | (x & 15) << 4; while (i > 0) { j--; x = j >= 0 ? b[j] : 0; i--; a[i] = 0xF0 | (x & 15); if (i > 0) { i--; a[i] = 0xF0 | x >> 4; } } }

/* Packed decimal numbers: up to 31 digits, the lowest digit first in d. */
typedef struct { signed char d[64]; int minus; } s390_dec;
static s390_dec s390_get(const s390_b *p, s390_n n) { s390_dec x; s390_n i; int k = 0, g = p[n - 1] & 15; for (i = 0; i < 64; i++) x.d[i] = 0; if (g < 10) S390_STOP(); x.minus = g == 11 || g == 13; x.d[k++] = p[n - 1] >> 4; for (i = n - 2; i >= 0; i--) { x.d[k++] = p[i] & 15; x.d[k++] = p[i] >> 4; } for (i = 0; i < k; i++) if (x.d[i] > 9) S390_STOP(); return x; }
static int s390_zero(const s390_dec *x) { int i; for (i = 0; i < 64; i++) if (x->d[i]) return 0; return 1; }
static int s390_size(const s390_dec *x, const s390_dec *y) { int i; for (i = 63; i >= 0; i--) if (x->d[i] != y->d[i]) return x->d[i] < y->d[i] ? -1 : 1; return 0; }
static int s390_put(s390_b *p, s390_n n, const s390_dec *x, int keep) { s390_n i; int k = 0, m = 2 * n - 1, lost = 0, minus = x->minus && (keep || !s390_zero(x)); for (i = m; i < 64; i++) lost |= x->d[i]; p[n - 1] = x->d[k++] << 4 | (minus ? 13 : 12); for (i = n - 2; i >= 0; i--) { p[i] = x->d[k] | x->d[k + 1] << 4; k += 2; } return lost ? 2 : s390_zero(x) ? 0 : minus ? -1 : 1; }
static s390_dec s390_sum(s390_dec x, s390_dec y) { int i, c = 0; s390_dec z = x; if (x.minus == y.minus) { for (i = 0; i < 64; i++) { c += x.d[i] + y.d[i]; z.d[i] = c % 10; c /= 10; } } else { if (s390_size(&x, &y) < 0) { z = x; x = y; y = z; } z.minus = x.minus; for (i = 0; i < 64; i++) { c = x.d[i] - y.d[i] - c; z.d[i] = c < 0 ? c + 10 : c; c = c < 0; } } return z; }
static int s390_ap(s390_b *a, s390_n n, const s390_b *b, s390_n m) { s390_dec z = s390_sum(s390_get(a, n), s390_get(b, m)); return s390_put(a, n, &z, 0); }
static int s390_sp(s390_b *a, s390_n n, const s390_b *b, s390_n m) { s390_dec y = s390_get(b, m), z; y.minus = !y.minus; z = s390_sum(s390_get(a, n), y); return s390_put(a, n, &z, 0); }
static int s390_zap(s390_b *a, s390_n n, const s390_b *b, s390_n m) { s390_dec z = s390_get(b, m); return s390_put(a, n, &z, 0); }
static int s390_cp(const s390_b *a, s390_n n, const s390_b *b, s390_n m) { s390_dec x = s390_get(a, n), y = s390_get(b, m); int c; if (s390_zero(&x)) x.minus = 0; if (s390_zero(&y)) y.minus = 0; if (x.minus != y.minus) return x.minus ? -1 : 1; c = s390_size(&x, &y); return x.minus ? -c : c; }
static void s390_mp(s390_b *a, s390_n n, const s390_b *b, s390_n m) { s390_dec x = s390_get(a, n), y = s390_get(b, m), z; int i, j, c; if (m > 8 || m >= n || s390_any(a, m)) S390_STOP(); for (i = 0; i < 64; i++) z.d[i] = 0; for (i = 0; i < 2 * m; i++) { c = 0; for (j = 0; i + j < 64; j++) { c += z.d[i + j] + x.d[j] * y.d[i]; z.d[i + j] = c % 10; c /= 10; } } z.minus = x.minus != y.minus; s390_put(a, n, &z, 1); }
static void s390_dp(s390_b *a, s390_n n, const s390_b *b, s390_n m) { s390_dec x = s390_get(a, n), y = s390_get(b, m), q, r; int i, j, c; if (m > 8 || m >= n || s390_zero(&y)) S390_STOP(); for (i = 0; i < 64; i++) q.d[i] = r.d[i] = 0; q.minus = r.minus = 0;
    for (i = 2 * n - 2; i >= 0; i--) { for (j = 63; j > 0; j--) r.d[j] = r.d[j - 1]; r.d[0] = x.d[i]; while (s390_size(&r, &y) >= 0) { c = 0; for (j = 0; j < 64; j++) { c = r.d[j] - y.d[j] - c; r.d[j] = c < 0 ? c + 10 : c; c = c < 0; } q.d[i]++; } }
    for (i = 2 * (n - m) - 1; i < 64; i++) if (q.d[i]) S390_STOP(); q.minus = x.minus != y.minus; r.minus = x.minus; s390_put(a, n - m, &q, 1); s390_put(a + n - m, m, &r, 1); }
static int s390_srp(s390_b *a, s390_n n, s390_n shift, int round) { s390_dec x = s390_get(a, n), z = x; int i, c; if (shift >= 0) { for (i = 63; i >= 0; i--) z.d[i] = i >= shift ? x.d[i - shift] : 0; c = s390_put(a, n, &z, 0); if (c == 2 && x.minus) s390_put(a, n, &z, 1); return c; }
    shift = -shift; c = shift <= 63 ? (x.d[shift - 1] + round) / 10 : 0; for (i = 0; i < 64; i++) { c += i + shift < 64 ? x.d[i + shift] : 0; z.d[i] = c % 10; c /= 10; } return s390_put(a, n, &z, 0); }
/* ED: the pattern p becomes the edited number; the result is the sign of the last field. With mark the pattern stays and the result of EDMK is returned: where the first digit stands. */
static s390_b *s390_edit_(s390_b *p, s390_n n, const s390_b *s, int mark, int *sign) { int fill = p[0], sig = 0, high = 0, held = 0, nz = 0, d, g, was, c, res; s390_b *where = 0; s390_n i; for (i = 0; i < n; i++) { c = p[i]; if (c == 0x20 || c == 0x21) { if (!high) { held = *s++; d = held >> 4; if (d > 9) S390_STOP(); high = 1; } else { d = held & 15; high = 0; }
    was = sig; if (d) { if (!sig) where = p + i; sig = 1; nz = 1; } res = was || d ? 0xF0 | d : fill; if (c == 0x21) sig = 1; if (high && (held & 15) > 9) { g = held & 15; high = 0; if (g != 11 && g != 13) sig = 0; } } else if (c == 0x22) { sig = 0; nz = 0; res = fill; } else res = i == 0 || sig ? c : fill; if (!mark) p[i] = res; } *sign = nz == 0 ? 0 : sig ? -1 : 1; return where; }
static int s390_edit(s390_b *p, s390_n n, const s390_b *s) { int c; s390_edit_(p, n, s, 0, &c); return c; }
static s390_b *s390_mark(s390_b *p, s390_n n, const s390_b *s) { int c; return s390_edit_(p, n, s, 1, &c); }

static void s390_padded(s390_b *a, unsigned long n, const s390_b *b, unsigned long m, int pad) { unsigned long i; for (i = 0; i < n; i++) ((volatile s390_b *)a)[i] = i < m ? b[i] : pad; }
static int s390_cpadded(const s390_b *a, unsigned long n, const s390_b *b, unsigned long m, int pad) { unsigned long i; int x, y; for (i = 0; i < n || i < m; i++) { x = i < n ? a[i] : pad & 255; y = i < m ? b[i] : pad & 255; if (x != y) return x < y ? -1 : 1; } return 0; }
static s390_b *s390_search(s390_b *p, s390_b *end, int c) { for (; p != end; p++) if (*p == (c & 255)) return p; return 0; }
static s390_b *s390_string(s390_b *a, const s390_b *b, int end) { int x; do { x = *b++; *a++ = x; } while (x != (end & 255)); return a - 1; }
static int s390_cstring(const s390_b *a, const s390_b *b, int end) { end &= 255; for (;; a++, b++) { if (*a == end && *b == end) return 0; if (*a != *b) return *a == end ? -1 : *b == end ? 1 : *a < *b ? -1 : 1; } }
static s390_ll s390_cvb(const s390_b *p, int n) { s390_dec x = s390_get(p, n); s390_ll v = 0; int i; for (i = 2 * n - 2; i >= 0; i--) v = v * 10 + x.d[i]; return x.minus ? -v : v; }
static int s390_cvb32(unsigned long long packed) { s390_ll v = s390_cvb((s390_b *)&packed, 8); if (v != (int)v) S390_STOP(); return (int)v; }                 /* big-endian: compile for s390x */
static unsigned long long s390_cvd32(int v) { unsigned long long r = v < 0 ? 13 : 12, u = v < 0 ? -(s390_ll)v : v; int k; for (k = 4; u; k += 4) { r |= u % 10 << k; u /= 10; } return r; }

#define memcpy(a, b, n) s390_copy((s390_b *)(a), (const s390_b *)(b), (n))                     /* MVC, MVCLE: byte by byte from the left */
#define copy_left(a, b, n) s390_copy((s390_b *)(a), (const s390_b *)(b), (n))                  /* MVC with overlapping operands: earlier bytes are copied again */
#define memset(a, v, n) s390_fill((s390_b *)(a), (v), (n))                                     /* MVC of a field over itself, one byte further; XC of a field with itself */
#define memcmp(a, b, n) s390_compare((const s390_b *)(a), (const s390_b *)(b), (n))            /* CLC */
#define memand(a, b, n) s390_and((s390_b *)(a), (const s390_b *)(b), (n))                      /* NC; not zero when a bit is left */
#define memor(a, b, n) s390_or((s390_b *)(a), (const s390_b *)(b), (n))                        /* OC */
#define memxor(a, b, n) s390_xor((s390_b *)(a), (const s390_b *)(b), (n))                      /* XC */
#define any_bit(a, n) s390_any((const s390_b *)(a), (n))                                       /* OC or NC of a field with itself */
#define translate(a, n, t) s390_translate((s390_b *)(a), (n), (const s390_b *)(t))             /* TR */
#define translate_test(a, n, t) s390_translate_test((s390_b *)(a), (n), (const s390_b *)(t))   /* TRT */
#define move_zones(a, b, n) s390_zones((s390_b *)(a), (const s390_b *)(b), (n))                /* MVZ */
#define move_numerics(a, b, n) s390_numerics((s390_b *)(a), (const s390_b *)(b), (n))          /* MVN */
#define move_inverse(a, b, n) s390_inverse((s390_b *)(a), (const s390_b *)(b), (n))            /* MVCIN */
#define move_with_offset(a, n, b, m) s390_offset((s390_b *)(a), (n), (const s390_b *)(b), (m)) /* MVO */
#define pack(a, n, b, m) s390_pack((s390_b *)(a), (n), (const s390_b *)(b), (m))
#define unpack(a, n, b, m) s390_unpack((s390_b *)(a), (n), (const s390_b *)(b), (m))
#define packed_add(a, n, b, m) s390_ap((s390_b *)(a), (n), (const s390_b *)(b), (m))
#define packed_subtract(a, n, b, m) s390_sp((s390_b *)(a), (n), (const s390_b *)(b), (m))
#define packed_copy(a, n, b, m) s390_zap((s390_b *)(a), (n), (const s390_b *)(b), (m))         /* ZAP */
#define packed_compare(a, n, b, m) s390_cp((const s390_b *)(a), (n), (const s390_b *)(b), (m))
#define packed_multiply(a, n, b, m) s390_mp((s390_b *)(a), (n), (const s390_b *)(b), (m))
#define packed_divide(a, n, b, m) s390_dp((s390_b *)(a), (n), (const s390_b *)(b), (m))        /* quotient in the first n - m bytes, remainder behind it */
#define packed_shift(a, n, shift, round) s390_srp((s390_b *)(a), (n), (int)(shift), (round))   /* SRP: to the left, or with a negative number to the right */
#define edit(a, n, b) s390_edit((s390_b *)(a), (n), (const s390_b *)(b))                       /* ED: the pattern becomes the edited number */
#define edit_mark_position(a, n, b) s390_mark((s390_b *)(a), (n), (const s390_b *)(b))         /* EDMK: where the first digit will stand, or 0 */
#define copy_padded(a, n, b, m, pad) s390_padded((s390_b *)(a), (n), (const s390_b *)(b), (m), (pad))         /* MVCL, MVCLE */
#define compare_padded(a, n, b, m, pad) s390_cpadded((const s390_b *)(a), (n), (const s390_b *)(b), (m), (pad)) /* CLCL, CLCLE */
#define search_char(a, end, c) s390_search((s390_b *)(a), (s390_b *)(end), (c))                /* SRST: where the character stands, or 0 */
#define copy_string(a, b, end) s390_string((s390_b *)(a), (const s390_b *)(b), (end))          /* MVST: where the end character went */
#define compare_string(a, b, end) s390_cstring((const s390_b *)(a), (const s390_b *)(b), (end))/* CLST */
static unsigned long s390_length(const s390_b *a) { unsigned long n = 0; while (a[n]) n++; return n; }
#define strlen(a) s390_length((const s390_b *)(a))                                             /* SRST with register 0 zero */
#define stpcpy(a, b) s390_string((s390_b *)(a), (const s390_b *)(b), 0)                        /* MVST with register 0 zero: where the last byte went */
static unsigned long s390_first(const s390_b *a, const s390_b *b) { unsigned long n = 0; while (a[n] == b[n] && a[n]) n++; return n; }
#define first_difference(a, b) s390_first((const s390_b *)(a), (const s390_b *)(b))            /* CLST: how many bytes are the same before the first that differs */
#define strcmp(a, b) s390_cstring((const s390_b *)(a), (const s390_b *)(b), 0)                 /* CLST with register 0 zero */
#define packed_to_int(p) s390_cvb32(p)                                                         /* CVB */
#define int_to_packed(v) s390_cvd32(v)                                                         /* CVD */
#define trap() S390_STOP()                                                                /* compare and trap: the data exception */
/* supervisor calls by number, made from data/languages/s390x.svc */
/* floating point to integer, with the rounding that the instruction names: 1 to the nearest, a half away from zero; 0 and 4 to the nearest, a half to
   the even one; 5 towards zero; 6 up; 7 down. A value that does not fit gives the nearest one that does, no number the smallest. */
static double s390_rounded(double x, int m) {
    double t, d, a; if (!(x > -4503599627370496.0 && x < 4503599627370496.0)) return x; t = (double)(long long)x; d = x - t; a = d < 0 ? -d : d;
    switch (m) { case 5: return t; case 6: return d > 0 ? t + 1 : t; case 7: return d < 0 ? t - 1 : t; case 1: return a >= 0.5 ? t + (d < 0 ? -1 : 1) : t; default: return a > 0.5 || (a == 0.5 && ((long long)t & 1)) ? t + (d < 0 ? -1 : 1) : t; }
}
static int float_to_int(double x, int m) { x = s390_rounded(x, m); return !(x >= -2147483648.0) ? -2147483647 - 1 : x >= 2147483648.0 ? 2147483647 : (int)x; }
static long long float_to_long(double x, int m) { x = s390_rounded(x, m); return !(x >= -9223372036854775808.0) ? -9223372036854775807LL - 1 : x >= 9223372036854775808.0 ? 9223372036854775807LL : (long long)x; }
static unsigned int float_to_uint(double x, int m) { x = s390_rounded(x, m); return !(x >= 0) ? 0 : x >= 4294967296.0 ? 4294967295u : (unsigned int)(long long)x; }
static unsigned long long float_to_ulong(double x, int m) { x = s390_rounded(x, m); return !(x >= 0) ? 0 : x >= 18446744073709551616.0 ? 18446744073709551615ULL : x < 9223372036854775808.0 ? (unsigned long long)(long long)x : (unsigned long long)(long long)(x - 9223372036854775808.0) + 9223372036854775808ULL; }
static double float_round(double x, int m) { return s390_rounded(x, m); }

static unsigned long svc0_excp() { S390_SVC(0); }
static unsigned long svc1_wait() { S390_SVC(1); }
static unsigned long svc2_post() { S390_SVC(2); }
static unsigned long svc3_exit() { S390_SVC(3); }
static unsigned long svc4_getmain() { S390_SVC(4); }
static unsigned long svc5_freemain() { S390_SVC(5); }
static unsigned long svc6_link() { S390_SVC(6); }
static unsigned long svc7_xctl() { S390_SVC(7); }
static unsigned long svc8_load() { S390_SVC(8); }
static unsigned long svc9_delete() { S390_SVC(9); }
static unsigned long svc10_getmain_or_freemain() { S390_SVC(10); }
static unsigned long svc11_time() { S390_SVC(11); }
static unsigned long svc12_synch() { S390_SVC(12); }
static unsigned long svc13_abend() { S390_SVC(13); }
static unsigned long svc14_spie() { S390_SVC(14); }
static unsigned long svc18_bldl_or_find() { S390_SVC(18); }
static unsigned long svc19_open() { S390_SVC(19); }
static unsigned long svc20_close() { S390_SVC(20); }
static unsigned long svc21_stow() { S390_SVC(21); }
static unsigned long svc22_open_jfcb() { S390_SVC(22); }
static unsigned long svc23_close_temporary() { S390_SVC(23); }
static unsigned long svc24_devtype() { S390_SVC(24); }
static unsigned long svc25_trkbal() { S390_SVC(25); }
static unsigned long svc26_catalog() { S390_SVC(26); }
static unsigned long svc27_obtain() { S390_SVC(27); }
static unsigned long svc29_scratch() { S390_SVC(29); }
static unsigned long svc30_rename() { S390_SVC(30); }
static unsigned long svc31_feov() { S390_SVC(31); }
static unsigned long svc34_mgcr_or_qedit() { S390_SVC(34); }
static unsigned long svc35_wto() { S390_SVC(35); }
static unsigned long svc36_wtl() { S390_SVC(36); }
static unsigned long svc40_extract() { S390_SVC(40); }
static unsigned long svc41_identify() { S390_SVC(41); }
static unsigned long svc42_attach() { S390_SVC(42); }
static unsigned long svc44_chap() { S390_SVC(44); }
static unsigned long svc46_ttimer() { S390_SVC(46); }
static unsigned long svc47_stimer() { S390_SVC(47); }
static unsigned long svc48_deq() { S390_SVC(48); }
static unsigned long svc51_snap() { S390_SVC(51); }
static unsigned long svc56_enq() { S390_SVC(56); }
static unsigned long svc60_estae() { S390_SVC(60); }
static unsigned long svc62_detach() { S390_SVC(62); }
static unsigned long svc63_chkpt() { S390_SVC(63); }
static unsigned long svc64_rdjfcb() { S390_SVC(64); }
static unsigned long svc68_synadaf() { S390_SVC(68); }
static unsigned long svc69_bsp() { S390_SVC(69); }
static unsigned long svc78_lspace() { S390_SVC(78); }
static unsigned long svc83_smfwtm() { S390_SVC(83); }
static unsigned long svc87_dom() { S390_SVC(87); }
static unsigned long svc93_tget_or_tput() { S390_SVC(93); }
static unsigned long svc94_terminal_control() { S390_SVC(94); }
static unsigned long svc95_sysevent() { S390_SVC(95); }
static unsigned long svc96_stax() { S390_SVC(96); }
static unsigned long svc99_dynalloc() { S390_SVC(99); }
static unsigned long svc103_xlate() { S390_SVC(103); }
static unsigned long svc107_modeset() { S390_SVC(107); }
static unsigned long svc109_extended_109() { S390_SVC(109); }
static unsigned long svc116_extended_116() { S390_SVC(116); }
static unsigned long svc119_testauth() { S390_SVC(119); }
static unsigned long svc120_getmain_or_freemain_rc() { S390_SVC(120); }
static unsigned long svc121_vsam() { S390_SVC(121); }
static unsigned long svc122_extended_122() { S390_SVC(122); }
static unsigned long svc125_events() { S390_SVC(125); }
static unsigned long svc130_racheck() { S390_SVC(130); }
static unsigned long svc131_racinit() { S390_SVC(131); }
static unsigned long svc132_raclist() { S390_SVC(132); }
static unsigned long svc133_racdef() { S390_SVC(133); }
static unsigned long svc137_extended_137() { S390_SVC(137); }
static unsigned long svc138_pgser() { S390_SVC(138); }
static unsigned long svc139_cvaf() { S390_SVC(139); }
#endif
