/* characters with and without sign, short integers */
int count_high(const unsigned char *s, int n) { int k = 0; for (int i = 0; i < n; i++) if (s[i] >= 0x80) k++; return k; }
int sum_signed(const signed char *s, int n) { int t = 0; for (int i = 0; i < n; i++) t += s[i]; return t; }
int max_signed(const signed char *s, int n) { signed char m = -128; for (int i = 0; i < n; i++) if (s[i] > m) m = s[i]; return m; }
int max_unsigned(const unsigned char *s, int n) { unsigned char m = 0; for (int i = 0; i < n; i++) if (s[i] > m) m = s[i]; return m; }
void upcase(char *s) { for (; *s; s++) if (*s >= 'a' && *s <= 'z') *s -= 32; }
int words(const char *s) { int n = 0, in = 0; while (*s) { if (*s == ' ' || *s == ',') in = 0; else if (!in) { in = 1; n++; } s++; } return n; }
int number_of(const char *s) { int v = 0, neg = 0; while (*s == ' ') s++; if (*s == '-') { neg = 1; s++; } while (*s >= '0' && *s <= '9' && v < 100000000) v = v * 10 + (*s++ - '0'); return neg ? -v : v; }
int csum16(const unsigned char *p, int n) { unsigned int s = 0; for (int i = 0; i + 1 < n; i += 2) s += p[i] << 8 | p[i + 1]; if (n & 1) s += p[n - 1] << 8; while (s >> 16) s = (s & 0xffff) + (s >> 16); return (unsigned short)~s; }
int find_char(const char *s, int c) { for (int i = 0; s[i]; i++) if (s[i] == (char)c) return i; return -1; }
int palindrome(const char *s) { int n = 0; while (s[n]) n++; for (int i = 0; i < n / 2; i++) if (s[i] != s[n - 1 - i]) return 0; return 1; }
void reverse_text(char *s) { int n = 0; while (s[n]) n++; for (int i = 0, j = n - 1; i < j; i++, j--) { char t = s[i]; s[i] = s[j]; s[j] = t; } }
int hex_value(const char *s) { int v = 0; for (int i = 0; i < 7 && s[i]; i++) { char c = s[i]; int d; if (c >= '0' && c <= '9') d = c - '0'; else if (c >= 'A' && c <= 'F') d = c - 'A' + 10; else return -1; v = v << 4 | d; } return v; }
int vowels(const char *s) { int n = 0; for (; *s; s++) switch (*s) { case 'a': case 'e': case 'i': case 'o': case 'u': case 'A': case 'X': n++; break; case 'Z': n += 2; break; default: break; } return n; }
int rle(const unsigned char *in, int n, unsigned char *out) { int k = 0; for (int i = 0; i < n; ) { int r = 1; while (i + r < n && in[i + r] == in[i] && r < 9) r++; out[k++] = (unsigned char)r; out[k++] = in[i]; i += r; } return k; }
short add_short(const short *v, int n) { short s = 0; for (int i = 0; i < n; i++) s = (short)(s + v[i]); return s; }
int widest(const unsigned short *v, int n) { unsigned short m = 0; for (int i = 0; i < n; i++) if (v[i] > m) m = v[i]; return m; }
int differ(const signed char *a, const signed char *b, int n) { for (int i = 0; i < n; i++) { signed char d = a[i] - b[i]; if (d) return d; } return 0; }
void number_to_text(int v, char *out) { char t[12]; int n = 0, k = 0; unsigned int u = v < 0 ? 0u - (unsigned int)v : (unsigned int)v; if (v < 0) out[k++] = '-'; do { t[n++] = (char)('0' + u % 10); u /= 10; } while (u); while (n) out[k++] = t[--n]; out[k] = 0; }
int code_of(int which) { static const char codes[] = "XQAZR"; return which < 0 || which > 4 ? '?' : codes[which]; }
int signed_class(const signed char *p) { signed char c = *p; if (c < 0) return -1; if (c == 0) return 0; return c > 64 ? 2 : 1; }
