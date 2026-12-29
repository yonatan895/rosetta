/* structures by address and by value, tables of structures, bit fields */
struct item { char code; signed char level; short quantity; int number; double price; long total; char name[8]; };
struct pair { long low, high; };
struct flags { unsigned int kind : 3, used : 1, count : 12, rest : 16; };
void fill_item(struct item *p, int number, long total) { p->code = 'K'; p->level = -3; p->quantity = (short)(number & 0x7ff); p->number = number; p->price = number / 4.0; p->total = total; for (int i = 0; i < 7; i++) p->name[i] = (char)('A' + (number >> i & 7)); p->name[7] = 0; }
long item_sum(const struct item *p, int n) { long s = 0; for (int i = 0; i < (n & 1) + 1; i++) s += p[i].quantity * (long)p[i].level + p[i].code; return s; }
__attribute__((noinline)) static struct pair range_of(const int *v, int n) { struct pair r = { 0, 0 }; for (int i = 0; i < n; i++) { if (i == 0 || v[i] < r.low) r.low = v[i]; if (i == 0 || v[i] > r.high) r.high = v[i]; } return r; }
long spread(const int *v, int n) { struct pair p = range_of(v, n); return p.high - p.low; }
void pack_flags(struct flags *f, int kind, int count) { f->kind = kind & 7; f->used = count > 0; f->count = count & 0xfff; f->rest = 0x55; }
int flags_count(const struct flags *f) { return f->used ? (int)f->count : -(int)f->kind; }
struct entry { int key; const char *text; int weight; };
static const struct entry table[] = { { 3, "three", 30 }, { 5, "five", -50 }, { 8, "eight", 80 }, { 13, "thirteen", 130 } };
int weight_of(int key) { for (unsigned int i = 0; i < sizeof table / sizeof *table; i++) if (table[i].key == key) return table[i].weight; return -1; }
int text_length(int key) { for (int i = 0; i < 4; i++) if (table[i].key == key) { const char *s = table[i].text; int n = 0; while (s[n]) n++; return n; } return 0; }
struct account { int number; short kind, bonus; long balance; };
long total_balance(const struct account *a, int n) { long t = 0; for (int i = 0; i < n; i++) if (a[i].kind != 2) t += a[i].balance; return t; }
int best_account(const struct account *a, int n) { int b = -1; long m = 0; for (int i = 0; i < n; i++) if (b < 0 || a[i].balance > m) { b = a[i].number; m = a[i].balance; } return b; }
void swap_accounts(struct account *a, struct account *b) { struct account t = *a; *a = *b; *b = t; }
struct counter { int calls; long sum; } state;
long remember(int v) { state.calls++; state.sum += v; return state.sum * 10 + state.calls; }
