/* loops, tables of branches, recursion, functions as values, many parameters */
#include <stdarg.h>
int day_kind(int d) { switch (d) { case 1: return 10; case 2: return 20; case 3: return 35; case 4: return 41; case 5: return 57; case 6: case 7: return 99; default: return -1; } }
int cost(int which, int v) { int r = v; switch (which) { case 0: r += 7; case 1: r *= 2; break; case 2: r -= 3; break; case 3: r = -r; break; case 4: r ^= 0x55; break; case 5: r = r > 0 ? r : 0; break; } return r; }
int factorial(int n) { return n <= 1 ? 1 : n < 13 ? n * factorial(n - 1) : 0; }
int ackermann(int m, int n) { if (m <= 0) return n + 1; if (n <= 0) return ackermann(m - 1, 1); return ackermann(m - 1, ackermann(m, n - 1)); }
int small_ackermann(int a, int b) { return ackermann(a & 1, b & 7); }
int bsearch_int(const int *v, int n, int key) { int lo = 0, hi = n - 1; while (lo <= hi) { int m = (lo + hi) / 2; if (v[m] == key) return m; if (v[m] < key) lo = m + 1; else hi = m - 1; } return -lo - 1; }
void sort_ints(int *v, int n) { for (int i = 1; i < n; i++) { int x = v[i], j = i; while (j > 0 && v[j - 1] > x) { v[j] = v[j - 1]; j--; } v[j] = x; } }
int count_pairs(const int *v, int n) { int k = 0; for (int i = 0; i < n; i++) for (int j = i + 1; j < n; j++) { if (v[i] == v[j]) { k++; break; } if (v[j] < 0) continue; if (v[i] + v[j] == 0) goto out; } return k; out: return -k; }
long sum_of(int n, ...) { va_list a; long s = 0; va_start(a, n); for (int i = 0; i < n; i++) s += va_arg(a, int); va_end(a); return s; }
long three_sums(int a, int b, int c) { return sum_of(2, a, b) * 100 + sum_of(3, a, b, c) + sum_of(0); }
long many(int a, int b, int c, int d, int e, long f, int g, int h) { return a - b + c * 2 - d + e * 3 - f + g - h * 5; }
long use_many(int a, int b) { return many(a, b, a + 1, b + 1, a + 2, b + 2, a + 3, b + 3); }
static int twice(int x) { return x * 2; } static int next(int x) { return x + 1; } static int negate(int x) { return -x; }
static int (*const steps[])(int) = { twice, next, negate, next, twice };
int run_steps(const unsigned char *p, int n, int x) { for (int i = 0; i < n; i++) x = steps[p[i] % 5](x & 0xffff); return x; }
int matrix_trace(const int *m, int n) { int t[4][4], s = 0; for (int i = 0; i < 4; i++) for (int j = 0; j < 4; j++) t[j][i] = m[i * 4 + j]; for (int i = 0; i < n && i < 4; i++) s += t[i][i] * 2 + t[0][i]; return s; }
int longest_run(const int *v, int n) { int best = 0, now = 0; for (int i = 0; i < n; i++) { now = i && v[i] >= v[i - 1] ? now + 1 : 1; if (now > best) best = now; } return best; }
int steps_down(int n) { int k = 0; do { n = n > 10 ? n - 7 : n - 1; k++; } while (n > 0 && k < 1000); return k; }
int prefix(const int *v, int n, int *out) { int s = 0; for (int i = 0; i < n; i++) out[i] = s += v[i]; return s; }
const char *name_of(int which) { static const char *const names[] = { "none", "first", "second", "third" }; return which < 0 || which > 3 ? "other" : names[which]; }
int name_first(int which) { return name_of(which)[0]; }
int middle(int a, int b, int c) { int t; if (a > b) { t = a; a = b; b = t; } if (b > c) { t = b; b = c; c = t; } if (a > b) b = a; return b; }
