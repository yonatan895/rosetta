/* floating point numbers in parameters, results, local variables and tables */
double mean(const double *v, int n) { double s = 0; for (int i = 0; i < n; i++) s += v[i]; return n > 0 ? s / n : 0.0; }
double variance(const double *v, int n) { double m = mean(v, n), s = 0; for (int i = 0; i < n; i++) { double d = v[i] - m; s += d * d; } return n > 1 ? s / (n - 1) : 0.0; }
double horner(double x, const double *c, int n) { double r = 0; for (int i = n - 1; i >= 0; i--) r = r * x + c[i]; return r; }
double compound(double amount, double rate, int years) { double f = 1.0; if (years < 0) return -1.0; while (years-- > 0) f *= 1.0 + rate / 100.0; return amount * f; }
double absmax(const double *v, int n) { double m = 0; for (int i = 0; i < n; i++) { double a = v[i] < 0 ? -v[i] : v[i]; if (a > m) m = a; } return m; }
int round_half(double x) { return x < 0 ? (int)(x - 0.5) : (int)(x + 0.5); }
double cents(long amount) { return amount / 100.0; }
double clampd(double x, double lo, double hi) { if (x < lo) return lo; if (x > hi) return hi; return x; }
double fsum(const double *v, int n) { float s = 0; for (int i = 0; i < n; i++) s += (float)v[i]; return s; }
int cmpd(double a, double b) { return a < b ? -1 : a > b ? 1 : 0; }
void scale(double *v, int n, double f) { for (int i = 0; i < n; i++) v[i] *= f; }
long to_cents(double x) { return (long)(x * 100.0); }
double newton(double x) { double r = x > 1 ? x : 1; if (x <= 0) return 0; for (int i = 0; i < 20; i++) r = (r + x / r) / 2; return r; }
static const double rates[5] = { 0.0, 1.5, 2.25, 3.75, 5.0 };
double rate_for(int which) { return which < 0 || which > 4 ? -1.0 : rates[which]; }
double weighted(const double *v, const int *w, int n) { double s = 0; long t = 0; for (int i = 0; i < n; i++) { s += v[i] * w[i]; t += w[i]; } return t ? s / t : s; }
int above(const double *v, int n, double limit) { int k = 0; for (int i = 0; i < n; i++) if (v[i] > limit) k++; return k; }
double lerp(double a, double b, double t) { return a + (b - a) * t; }
unsigned int as_uint(double x) { return x < 0 ? 0 : (unsigned int)x; }
double uint_mean(unsigned int a, unsigned int b) { return ((double)a + (double)b) / 2; }
double tax(double income) { static const double lim[3] = { 100.0, 300.0, 700.0 }, r[4] = { 0.0, 0.1, 0.25, 0.4 }; double t = 0, last = 0; int i; for (i = 0; i < 3 && income > lim[i]; i++) { t += (lim[i] - last) * r[i]; last = lim[i]; } return t + (income - last) * r[i]; }
