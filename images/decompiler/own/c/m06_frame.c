/* structures and tables in the stack frame that another function fills or reads through their address */
struct mixed { char code; short part; int number; long total; double price; char name[6]; };
struct three { int a, b, c; };
struct stamp { short year; char month, day; int seconds; };
__attribute__((noinline)) void set_mixed(struct mixed *p, int n) { p->code = (char)('a' + (n & 15)); p->part = (short)(n * 3); p->number = n - 7; p->total = n * 100000L; p->price = n / 8.0; for (int i = 0; i < 6; i++) p->name[i] = (char)('A' + (n + i) % 26); }
__attribute__((noinline)) long read_mixed(const struct mixed *p) { return p->code + p->part * 2L + p->number * 3L + p->total + (long)(p->price * 8) + p->name[2] + p->name[5]; }
__attribute__((noinline)) void set_three(struct three *p, int n) { p->a = n; p->b = n + 1; p->c = n * n; }
__attribute__((noinline)) int read_three(const struct three *p) { return p->a * 5 - p->b + p->c; }
__attribute__((noinline)) void set_stamp(struct stamp *p, int n) { p->year = (short)(1990 + (n & 63)); p->month = (char)(n % 12 + 1); p->day = (char)(n % 28 + 1); p->seconds = n & 0xffff; }
long filled(int n) { struct mixed m; set_mixed(&m, n & 0xfff); return m.total + m.number + m.part + m.code; }
int filled_name(int n) { struct mixed m; set_mixed(&m, n & 0xfff); return m.name[1] * 256 + m.name[4]; }
double filled_price(int n) { struct mixed m; set_mixed(&m, n & 0xfff); return m.price + m.number; }
long handed(int n, long total) { struct mixed m; m.code = 'x'; m.part = (short)n; m.number = n + 1; m.total = total >> 8; m.price = 2.5; m.name[2] = 'c'; m.name[5] = 'f'; return read_mixed(&m); }
int three_filled(int n) { struct three t; set_three(&t, n & 0x7fff); return t.a + t.b * 2 + t.c; }
int three_handed(int a, int b) { struct three t = { a & 0xffff, b & 0xffff, 9 }; return read_three(&t); }
int three_both(int n) { struct three t; set_three(&t, n & 0x7fff); t.b += 4; if (t.c > 100000) t.c = 1; return read_three(&t) + t.a; }
long stamp_of(int n) { struct stamp s; set_stamp(&s, n & 0xffffff); return ((s.year * 100L + s.month) * 100 + s.day) * 100000 + s.seconds; }
int out_values(int n) { int low, high; struct three t; set_three(&t, n & 0x3fff); low = t.a < t.b ? t.a : t.b; high = t.a < t.b ? t.b : t.a; return high * 3 - low; }
__attribute__((noinline)) void halves(int n, int *q, int *r) { *q = n / 2; *r = n % 2; }
int two_out(int n) { int q, r; halves(n, &q, &r); return q * 10 + r; }
__attribute__((noinline)) void fill_table(short *t, int n, int x) { for (int i = 0; i < n; i++) t[i] = (short)(x * i - 5); }
int table_sum(int x) { short t[12]; int s = 0; fill_table(t, 12, x & 0xff); for (int i = 0; i < 12; i++) s += t[i]; return s + t[3]; }
int text_sum(int x) { char b[24]; int n = 0, s = 0; b[0] = (char)('0' + (x & 7)); b[1] = 'q'; b[2] = 0; while (b[n]) s = s * 3 + b[n++]; return s; }
