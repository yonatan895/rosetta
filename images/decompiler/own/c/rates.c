/* rates.c: sample of our own for SITE-GUIDE.md; what tests/site/rates.s says in machine instructions. */
extern double rate_of(char *key, double limit, int year);      /* in another load module */
extern int    log_line(char *text, double value, long number); /* in another load module */

double scale(double a, int n, double b)        { return a * n + b; }
double bill(double q, int n)                   { return scale(q, n, 4.5); }
int    price(char *key, int year)              { return log_line(key, rate_of(key, 4.5, year) * 2.0, year); }
long   fifth(long a, long b, long c, long d, long e) { return a + d * e; }
long   far(long a)                             { return fifth(a, 2, 3, a, 5); }
