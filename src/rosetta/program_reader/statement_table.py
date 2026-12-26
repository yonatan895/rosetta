"""What each instruction does, as a statement, from the definitions in the Principles of Operation.

One line: instructions;operands in the order of the instruction table;statement;condition code. R1 R2 R3 the low 32 bits of a register, signed; O1 the register behind R1; P1 R1 and O1 as one number;
G1 G2 G3 GO Q1 the same with 64 bits; H1 H2 the high 32 bits; S1 S2 storage; N N1 N2 lengths; I2 the immediate; K a shift. Condition code: "sum x" 0 zero, 1 negative, 2 positive, 3 overflow; "sign x" without
overflow; "zero x" 0 zero, 1 not; "cmp a ? b" 0 equal, 1 low, 2 high; "tm x & m" 0 all zero, 1 mixed, 3 all one; "tmr" the same with 2 for a leftmost one; "carry x" bit 1 not zero, bit 2 carry; "borrow x" bit 1 not
zero, bit 2 no borrow. A statement that begins with ! is put together in statements.py."""

TABLE = """\
lr;R1 R2;R1 = R2;
l ly lrl lat;R1 S2;R1 = word(S2);
lh lhy lhrl;R1 S2;R1 = half(S2);
lhr;R1 R2;R1 = signed16(R2);
lbr;R1 R2;R1 = signed8(R2);
lb;R1 S2;R1 = sbyte(S2);
llc;R1 S2;R1 = byte(S2);
llh llhrl;R1 S2;R1 = uhalf(S2);
llcr;R1 R2;R1 = low8(R2);
llhr;R1 R2;R1 = low16(R2);
lhi;R1 I2;R1 = I2;
ic icy;R1 S2;low8(R1) = byte(S2);
icm icmy;R1 M3 S2;!icm;sign
icmh;R1 M3 S2;!icmh;sign
la lay larl;R1 S2;!la;
lae laey;R1 S2;!lae;
ltr;R1 R2;R1 = R2;sign R1
lt;R1 S2;R1 = word(S2);sign R1
lpr;R1 R2;R1 = abs(R2);sum R1
lnr;R1 R2;R1 = -abs(R2);sign R1
lcr;R1 R2;R1 = -R2;sum R1
st sty strl;R1 S2;word(S2) = R1;
sth sthy sthrl;R1 S2;half(S2) = low16(R1);
stc stcy;R1 S2;byte(S2) = low8(R1);
stcm stcmy;R1 M3 S2;!stcm;
stcmh;R1 M3 S2;!stcmh;
lm lmy;R1 R3 S2;!lm r;
lmg;R1 R3 S2;!lm g;
lmh;R1 R3 S2;!lm h;
stm stmy;R1 R3 S2;!stm r;
stmg;R1 R3 S2;!stm g;
stmh;R1 R3 S2;!stm h;
ar;R1 R2;R1 = R1 + R2;sum R1
a ay;R1 S2;R1 = R1 + word(S2);sum R1
ah ahy;R1 S2;R1 = R1 + half(S2);sum R1
ahi afi;R1 I2;R1 = R1 + I2;sum R1
alr;R1 R2;R1 = R1 + R2;carry R1
al aly;R1 S2;R1 = R1 + word(S2);carry R1
alfi;R1 I2;R1 = R1 + U2;carry R1
alcr;R1 R2;R1 = R1 + R2 + carry;carry R1
alc;R1 S2;R1 = R1 + word(S2) + carry;carry R1
ark;R1 R2 R3;R1 = R2 + R3;sum R1
ahik;R1 R3 I2;R1 = R3 + I2;sum R1
alrk;R1 R2 R3;R1 = R2 + R3;carry R1
alhsik;R1 R3 I2;R1 = R3 + I2;carry R1
asi;S1 I2;word(S1) = word(S1) + I2;sum word(S1)
alsi;S1 I2;word(S1) = word(S1) + I2;carry word(S1)
agsi;S1 I2;dword(S1) = dword(S1) + I2;sum dword(S1)
algsi;S1 I2;dword(S1) = dword(S1) + I2;carry dword(S1)
sr;R1 R2;R1 = R1 - R2;sum R1
s sy;R1 S2;R1 = R1 - word(S2);sum R1
sh shy;R1 S2;R1 = R1 - half(S2);sum R1
slr;R1 R2;R1 = R1 - R2;borrow R1
sl sly;R1 S2;R1 = R1 - word(S2);borrow R1
slfi;R1 I2;R1 = R1 - U2;borrow R1
slbr;R1 R2;R1 = R1 - R2 - borrow;borrow R1
slb;R1 S2;R1 = R1 - word(S2) - borrow;borrow R1
srk;R1 R2 R3;R1 = R2 - R3;sum R1
slrk;R1 R2 R3;R1 = R2 - R3;borrow R1
mr;R1 R2;P1 = O1 * R2;
m mfy;R1 S2;P1 = O1 * word(S2);
mh mhy;R1 S2;R1 = R1 * half(S2);
mhi msfi;R1 I2;R1 = R1 * I2;
msr;R1 R2;R1 = R1 * R2;
ms msy;R1 S2;R1 = R1 * word(S2);
msrkc;R1 R2 R3;R1 = R2 * R3;sum R1
msc;R1 S2;R1 = R1 * word(S2);sum R1
mlr;R1 R2;P1 = u(O1) * u(R2);
ml;R1 S2;P1 = u(O1) * u(word(S2));
dr;R1 R2;R1, O1 = P1 % R2, P1 / R2;
d;R1 S2;R1, O1 = P1 % word(S2), P1 / word(S2);
dlr;R1 R2;R1, O1 = u(P1) % u(R2), u(P1) / u(R2);
dl;R1 S2;R1, O1 = u(P1) % u(word(S2)), u(P1) / u(word(S2));
nr;R1 R2;R1 = R1 & R2;zero R1
n ny;R1 S2;R1 = R1 & word(S2);zero R1
nilf;R1 I2;R1 = R1 & U2;zero R1
nill;R1 I2;low16(R1) = low16(R1) & U2;zero low16(R1)
nilh;R1 I2;high16(R1) = high16(R1) & U2;zero high16(R1)
nihl;R1 I2;low16(H1) = low16(H1) & U2;zero low16(H1)
nihh;R1 I2;high16(H1) = high16(H1) & U2;zero high16(H1)
nihf;R1 I2;H1 = H1 & U2;zero H1
or;R1 R2;R1 = R1 | R2;zero R1
o oy;R1 S2;R1 = R1 | word(S2);zero R1
oilf;R1 I2;R1 = R1 | U2;zero R1
oill;R1 I2;low16(R1) = low16(R1) | U2;zero low16(R1)
oilh;R1 I2;high16(R1) = high16(R1) | U2;zero high16(R1)
oihl;R1 I2;low16(H1) = low16(H1) | U2;zero low16(H1)
oihh;R1 I2;high16(H1) = high16(H1) | U2;zero high16(H1)
oihf;R1 I2;H1 = H1 | U2;zero H1
xr;R1 R2;R1 = R1 ^ R2;zero R1
x xy;R1 S2;R1 = R1 ^ word(S2);zero R1
xilf;R1 I2;R1 = R1 ^ U2;zero R1
xihf;R1 I2;H1 = H1 ^ U2;zero H1
nrk;R1 R2 R3;R1 = R2 & R3;zero R1
ork;R1 R2 R3;R1 = R2 | R3;zero R1
xrk;R1 R2 R3;R1 = R2 ^ R3;zero R1
ngrk;R1 R2 R3;G1 = G2 & G3;zero G1
ogrk;R1 R2 R3;G1 = G2 | G3;zero G1
xgrk;R1 R2 R3;G1 = G2 ^ G3;zero G1
iill;R1 I2;low16(R1) = U2;
iilh;R1 I2;high16(R1) = U2;
iihl;R1 I2;low16(H1) = U2;
iihh;R1 I2;high16(H1) = U2;
iilf;R1 I2;R1 = U2;
iihf;R1 I2;H1 = U2;
llill llilf;R1 I2;G1 = U2;
llilh;R1 I2;G1 = U2 << 16;
llihl llihf;R1 I2;G1 = U2 << 32;
llihh;R1 I2;G1 = U2 << 48;
sll;R1 K;R1 = R1 << K;
srl;R1 K;R1 = u(R1) >> K;
sra;R1 K;R1 = R1 >> K;sign R1
sla;R1 K;R1 = shl(R1, K);sum R1
sldl;R1 K;P1 = P1 << K;
srdl;R1 K;P1 = u(P1) >> K;
srda;R1 K;P1 = P1 >> K;sign P1
slda;R1 K;P1 = shl(P1, K);sum P1
sllk;R1 R3 K;R1 = R3 << K;
srlk;R1 R3 K;R1 = u(R3) >> K;
srak;R1 R3 K;R1 = R3 >> K;sign R1
slak;R1 R3 K;R1 = shl(R3, K);sum R1
sllg;R1 R3 K;G1 = G3 << K;
srlg;R1 R3 K;G1 = u(G3) >> K;
srag;R1 R3 K;G1 = G3 >> K;sign G1
slag;R1 R3 K;G1 = shl(G3, K);sum G1
rll;R1 R3 K;R1 = rotate(R3, K);
rllg;R1 R3 K;G1 = rotate(G3, K);
cr;R1 R2;;cmp R1 ? R2
c cy crl;R1 S2;;cmp R1 ? word(S2)
ch chy chrl;R1 S2;;cmp R1 ? half(S2)
chi cfi;R1 I2;;cmp R1 ? I2
chhsi;S1 I2;;cmp half(S1) ? I2
chsi;S1 I2;;cmp word(S1) ? I2
cghsi;S1 I2;;cmp dword(S1) ? I2
clr;R1 R2;;cmp u(R1) ? u(R2)
cl cly clrl;R1 S2;;cmp u(R1) ? u(word(S2))
clfi;R1 I2;;cmp u(R1) ? U2
clhrl;R1 S2;;cmp u(R1) ? uhalf(S2)
clhhsi;S1 I2;;cmp uhalf(S1) ? U2
clfhsi;S1 I2;;cmp u(word(S1)) ? U2
clghsi;S1 I2;;cmp u(dword(S1)) ? U2
cli cliy;S1 I2;;cmp byte(S1) ? U2
clc;S1 S2;;cmp bytes(S1, N) ? bytes(S2, N)
clm clmy;R1 M3 S2;!clm;
clmh;R1 M3 S2;!clmh;
tm tmy;S1 I2;;tm byte(S1) & U2
tmll;R1 I2;;tmr low16(R1) & U2
tmlh;R1 I2;;tmr high16(R1) & U2
tmhl;R1 I2;;tmr low16(H1) & U2
tmhh;R1 I2;;tmr high16(H1) & U2
lgr;R1 R2;G1 = G2;
lg lgrl lgat;R1 S2;G1 = dword(S2);
lgfr;R1 R2;G1 = R2;
lgf lgfrl;R1 S2;G1 = word(S2);
lgh lghrl;R1 S2;G1 = half(S2);
lghr;R1 R2;G1 = signed16(R2);
lghi lgfi;R1 I2;G1 = I2;
lgb;R1 S2;G1 = sbyte(S2);
lgbr;R1 R2;G1 = signed8(R2);
llgc;R1 S2;G1 = byte(S2);
llgcr;R1 R2;G1 = low8(R2);
llgf llgfrl llgfat;R1 S2;G1 = u(word(S2));
llgfr;R1 R2;G1 = u(R2);
llgh llghrl;R1 S2;G1 = uhalf(S2);
llghr;R1 R2;G1 = low16(R2);
llgt llgtat;R1 S2;G1 = word(S2) & 0x7FFFFFFF;
llgtr;R1 R2;G1 = R2 & 0x7FFFFFFF;
ltg;R1 S2;G1 = dword(S2);sign G1
ltgr;R1 R2;G1 = G2;sign G1
ltgf;R1 S2;G1 = word(S2);sign G1
ltgfr;R1 R2;G1 = R2;sign G1
lpgr;R1 R2;G1 = abs(G2);sum G1
lngr;R1 R2;G1 = -abs(G2);sign G1
lcgr;R1 R2;G1 = -G2;sum G1
lpgfr;R1 R2;G1 = abs(R2);sign G1
lngfr;R1 R2;G1 = -abs(R2);sign G1
lcgfr;R1 R2;G1 = -R2;sign G1
stg stgrl;R1 S2;dword(S2) = G1;
lfh;R1 S2;H1 = word(S2);
stfh;R1 S2;word(S2) = H1;
lhh;R1 S2;H1 = half(S2);
llhh;R1 S2;H1 = uhalf(S2);
lbh;R1 S2;H1 = sbyte(S2);
llch;R1 S2;H1 = byte(S2);
sthh;R1 S2;half(S2) = low16(H1);
stch;R1 S2;byte(S2) = low8(H1);
aih;R1 I2;H1 = H1 + I2;sum H1
cih;R1 I2;;cmp H1 ? I2
clih;R1 I2;;cmp u(H1) ? U2
agr;R1 R2;G1 = G1 + G2;sum G1
ag;R1 S2;G1 = G1 + dword(S2);sum G1
agfr;R1 R2;G1 = G1 + R2;sum G1
agf;R1 S2;G1 = G1 + word(S2);sum G1
agh;R1 S2;G1 = G1 + half(S2);sum G1
aghi agfi;R1 I2;G1 = G1 + I2;sum G1
agrk;R1 R2 R3;G1 = G2 + G3;sum G1
aghik;R1 R3 I2;G1 = G3 + I2;sum G1
algr;R1 R2;G1 = G1 + G2;carry G1
alg;R1 S2;G1 = G1 + dword(S2);carry G1
algfr;R1 R2;G1 = G1 + u(R2);carry G1
algf;R1 S2;G1 = G1 + u(word(S2));carry G1
algfi;R1 I2;G1 = G1 + U2;carry G1
algrk;R1 R2 R3;G1 = G2 + G3;carry G1
alghsik;R1 R3 I2;G1 = G3 + I2;carry G1
alcgr;R1 R2;G1 = G1 + G2 + carry;carry G1
alcg;R1 S2;G1 = G1 + dword(S2) + carry;carry G1
sgr;R1 R2;G1 = G1 - G2;sum G1
sg;R1 S2;G1 = G1 - dword(S2);sum G1
sgfr;R1 R2;G1 = G1 - R2;sum G1
sgf;R1 S2;G1 = G1 - word(S2);sum G1
sgh;R1 S2;G1 = G1 - half(S2);sum G1
sgrk;R1 R2 R3;G1 = G2 - G3;sum G1
slgr;R1 R2;G1 = G1 - G2;borrow G1
slg;R1 S2;G1 = G1 - dword(S2);borrow G1
slgfr;R1 R2;G1 = G1 - u(R2);borrow G1
slgf;R1 S2;G1 = G1 - u(word(S2));borrow G1
slgfi;R1 I2;G1 = G1 - U2;borrow G1
slgrk;R1 R2 R3;G1 = G2 - G3;borrow G1
slbgr;R1 R2;G1 = G1 - G2 - borrow;borrow G1
slbg;R1 S2;G1 = G1 - dword(S2) - borrow;borrow G1
msgr;R1 R2;G1 = G1 * G2;
msg;R1 S2;G1 = G1 * dword(S2);
msgfr;R1 R2;G1 = G1 * R2;
msgf;R1 S2;G1 = G1 * word(S2);
mghi msgfi;R1 I2;G1 = G1 * I2;
mgh;R1 S2;G1 = G1 * half(S2);
msgrkc;R1 R2 R3;G1 = G2 * G3;sum G1
msgc;R1 S2;G1 = G1 * dword(S2);sum G1
mgrk;R1 R2 R3;Q1 = G2 * G3;
mg;R1 S2;Q1 = GO * dword(S2);
mlgr;R1 R2;Q1 = u(GO) * u(G2);
mlg;R1 S2;Q1 = u(GO) * u(dword(S2));
dsgr;R1 R2;G1, GO = GO % G2, GO / G2;
dsg;R1 S2;G1, GO = GO % dword(S2), GO / dword(S2);
dsgfr;R1 R2;G1, GO = GO % R2, GO / R2;
dsgf;R1 S2;G1, GO = GO % word(S2), GO / word(S2);
dlgr;R1 R2;G1, GO = u(Q1) % u(G2), u(Q1) / u(G2);
dlg;R1 S2;G1, GO = u(Q1) % u(dword(S2)), u(Q1) / u(dword(S2));
ngr;R1 R2;G1 = G1 & G2;zero G1
ng;R1 S2;G1 = G1 & dword(S2);zero G1
ogr;R1 R2;G1 = G1 | G2;zero G1
og;R1 S2;G1 = G1 | dword(S2);zero G1
xgr;R1 R2;G1 = G1 ^ G2;zero G1
xg;R1 S2;G1 = G1 ^ dword(S2);zero G1
ncrk;R1 R2 R3;R1 = R2 & ~R3;zero R1
ncgrk;R1 R2 R3;G1 = G2 & ~G3;zero G1
cgr;R1 R2;;cmp G1 ? G2
cg cgrl;R1 S2;;cmp G1 ? dword(S2)
cgfr;R1 R2;;cmp G1 ? R2
cgf cgfrl;R1 S2;;cmp G1 ? word(S2)
cgh cghrl;R1 S2;;cmp G1 ? half(S2)
cghi cgfi;R1 I2;;cmp G1 ? I2
clgr;R1 R2;;cmp u(G1) ? u(G2)
clg clgrl;R1 S2;;cmp u(G1) ? u(dword(S2))
clgfr;R1 R2;;cmp u(G1) ? u(R2)
clgf clgfrl;R1 S2;;cmp u(G1) ? u(word(S2))
clgfi;R1 I2;;cmp u(G1) ? U2
clghrl;R1 S2;;cmp u(G1) ? uhalf(S2)
risbg;R1 R2 I3 I4 I5;!risbg;sign
risbgn;R1 R2 I3 I4 I5;!risbg;
risbhg;R1 R2 I3 I4 I5;!risbg h;
risblg;R1 R2 I3 I4 I5;!risbg r;
rnsbg;R1 R2 I3 I4 I5;!rxsbg &;zero G1
rosbg;R1 R2 I3 I4 I5;!rxsbg |;zero G1
rxsbg;R1 R2 I3 I4 I5;!rxsbg ^;zero G1
lrv;R1 S2;R1 = reversed(word(S2));
lrvr;R1 R2;R1 = reversed(R2);
lrvg;R1 S2;G1 = reversed(dword(S2));
lrvgr;R1 R2;G1 = reversed(G2);
lrvh;R1 S2;low16(R1) = reversed(uhalf(S2));
strv;R1 S2;word(S2) = reversed(R1);
strvg;R1 S2;dword(S2) = reversed(G1);
strvh;R1 S2;half(S2) = reversed(low16(R1));
flogr;R1 R2;!flogr;
ipm;R1;high8(R1) = cc << 4 | program_mask;
spm;R1;cc, program_mask = R1 >> 28 & 3, R1 >> 24 & 15;code
cs csy;R1 R3 S2;!cs R1 word R3;code
csg;R1 R3 S2;!cs G1 dword G3;code
cds cdsy;R1 R3 S2;!cs P1 dword P3;code
cdsg;R1 R3 S2;!cs Q1 bytes Q3;code
ts;S2;!ts;code
laa;R1 R3 S2;R1, word(S2) = word(S2), word(S2) + R3;sum word(S2)
laal;R1 R3 S2;R1, word(S2) = word(S2), word(S2) + R3;carry word(S2)
lan;R1 R3 S2;R1, word(S2) = word(S2), word(S2) & R3;zero word(S2)
lao;R1 R3 S2;R1, word(S2) = word(S2), word(S2) | R3;zero word(S2)
lax;R1 R3 S2;R1, word(S2) = word(S2), word(S2) ^ R3;zero word(S2)
laag;R1 R3 S2;G1, dword(S2) = dword(S2), dword(S2) + G3;sum dword(S2)
laalg;R1 R3 S2;G1, dword(S2) = dword(S2), dword(S2) + G3;carry dword(S2)
lang;R1 R3 S2;G1, dword(S2) = dword(S2), dword(S2) & G3;zero dword(S2)
laog;R1 R3 S2;G1, dword(S2) = dword(S2), dword(S2) | G3;zero dword(S2)
laxg;R1 R3 S2;G1, dword(S2) = dword(S2), dword(S2) ^ G3;zero dword(S2)
mvc;S1 S2;!mvc;
mvn;S1 S2;digits(S1, N) = digits(S2, N);
mvz;S1 S2;zones(S1, N) = zones(S2, N);
nc;S1 S2;bytes(S1, N) = bytes(S1, N) & bytes(S2, N);zero bytes(S1, N)
oc;S1 S2;bytes(S1, N) = bytes(S1, N) | bytes(S2, N);zero bytes(S1, N)
xc;S1 S2;!xc;zero bytes(S1, N)
tr;S1 S2;bytes(S1, N) = translate(bytes(S1, N), S2);
trt;S1 S2;!trt;code
trtr;S1 S2;!trtr;code
ed edmk;S1 S2;!ed;code
mvcin;S1 S2;bytes(S1, N) = backwards(S2, N);
mvo;S1 S2;!mvo;
pack;S1 S2;bytes(S1, N1) = pack(bytes(S2, N2));
unpk;S1 S2;bytes(S1, N1) = unpack(bytes(S2, N2));
zap;S1 S2;packed(S1, N1) = packed(S2, N2);sum packed(S1, N1)
ap;S1 S2;packed(S1, N1) = packed(S1, N1) + packed(S2, N2);sum packed(S1, N1)
sp;S1 S2;packed(S1, N1) = packed(S1, N1) - packed(S2, N2);sum packed(S1, N1)
mp;S1 S2;packed(S1, N1) = packed(S1, N1) * packed(S2, N2);
dp;S1 S2;!dp;
cp;S1 S2;;cmp packed(S1, N1) ? packed(S2, N2)
srp;S1 K I3;!srp;sum packed(S1, N1)
pka;S1 S2;packed(S1, 16) = pack(bytes(S2, N2));
pku;S1 S2;packed(S1, 16) = pack_unicode(bytes(S2, N2));
unpka unpku;S1 S2;!unpka;code
tp;S1;!tp;code
cvd cvdy;R1 S2;packed(S2, 8) = R1;
cvdg;R1 S2;packed(S2, 16) = G1;
cvb cvby;R1 S2;R1 = packed(S2, 8);
cvbg;R1 S2;G1 = packed(S2, 16);
mvi mviy;S1 I2;byte(S1) = U2;
mvhi;S1 I2;word(S1) = I2;
mvhhi;S1 I2;half(S1) = I2;
mvghi;S1 I2;dword(S1) = I2;
ni niy;S1 I2;byte(S1) = byte(S1) & U2;zero byte(S1)
oi oiy;S1 I2;byte(S1) = byte(S1) | U2;zero byte(S1)
xi xiy;S1 I2;byte(S1) = byte(S1) ^ U2;zero byte(S1)
mvcl;R1 R2;!mvcl;code
clcl;R1 R2;!clcl;code
mvcle;R1 R3 S2;!mvcle;code
clcle;R1 R3 S2;!clcle;code
mvst;R1 R2;!mvst;code
clst;R1 R2;!clst;code
srst;R1 R2;!srst;code
ear;R1 A2;R1 = A2;
sar;A1 R2;A1 = R2;
cpya;A1 A2;A1 = A2;
lam lamy;R1 R3 S2;!lm a;
stam stamy;R1 R3 S2;!stm a;
stck stckf;S2;dword(S2) = clock();clock
stcke;S2;bytes(S2, 16) = extended_clock();clock
bal bas brasl;R1 S2;!call;
balr basr bassm;R1 R2;!call;
bsm;R1 R2;!bsm;
bras;R1 J;!call;
bct;R1 S2;!count R;
bctr;R1 R2;!count R;
brct;R1 J;!count R;
bctg;R1 S2;!count G;
bctgr;R1 R2;!count G;
brctg;R1 J;!count G;
brcth;R1 S2;!count H;
bxh;R1 R3 S2;!index R >;
bxle;R1 R3 S2;!index R <=;
brxh;R1 R3 J;!index R >;
brxle;R1 R3 J;!index R <=;
bxhg;R1 R3 S2;!index G >;
bxleg;R1 R3 S2;!index G <=;
brxhg;R1 R3 J;!index G >;
brxlg;R1 R3 J;!index G <=;
crj crb;R1 R2 M3 J;!cj;cmp R1 ? R2
cgrj cgrb;R1 R2 M3 J;!cj;cmp G1 ? G2
clrj clrb;R1 R2 M3 J;!cj;cmp u(R1) ? u(R2)
clgrj clgrb;R1 R2 M3 J;!cj;cmp u(G1) ? u(G2)
cij cib;R1 I2 M3 J;!cj;cmp R1 ? I2
cgij cgib;R1 I2 M3 J;!cj;cmp G1 ? I2
clij clib;R1 I2 M3 J;!cj;cmp u(R1) ? U2
clgij clgib;R1 I2 M3 J;!cj;cmp u(G1) ? U2
locr;R1 R2 M3;!if R1 = R2;
locgr;R1 R2 M3;!if G1 = G2;
loc;R1 S2 M3;!if R1 = word(S2);
locg;R1 S2 M3;!if G1 = dword(S2);
stoc;R1 S2 M3;!if word(S2) = R1;
stocg;R1 S2 M3;!if dword(S2) = G1;
lochi;R1 I2 M3;!if R1 = I2;
locghi;R1 I2 M3;!if G1 = I2;
ex exrl;R1 S2;!ex;
lpsw lpswe;S2;!lpsw;code
ldr;R1 R2;F1 = F2;
ld ldy;R1 S2;F1 = double(S2);
std stdy;R1 S2;double(S2) = F1;
ler;R1 R2;E1 = E2;
le ley;R1 S2;E1 = float(S2);
ste stey;R1 S2;float(S2) = E1;
adr;R1 R2;F1 = F1 + F2;sign F1
ad;R1 S2;F1 = F1 + double(S2);sign F1
sdr;R1 R2;F1 = F1 - F2;sign F1
sd;R1 S2;F1 = F1 - double(S2);sign F1
mdr;R1 R2;F1 = F1 * F2;
md;R1 S2;F1 = F1 * double(S2);
ddr;R1 R2;F1 = F1 / F2;
dd;R1 S2;F1 = F1 / double(S2);
cdr;R1 R2;;cmp F1 ? F2
cd;R1 S2;;cmp F1 ? double(S2)
ltdr;R1 R2;F1 = F2;sign F1
lpdr;R1 R2;F1 = abs(F2);sign F1
lndr;R1 R2;F1 = -abs(F2);sign F1
lcdr;R1 R2;F1 = -F2;sign F1
hdr;R1 R2;F1 = F2 / 2;
awr;R1 R2;F1 = unnormalized(F1 + F2);sign F1
aw;R1 S2;F1 = unnormalized(F1 + double(S2));sign F1
swr;R1 R2;F1 = unnormalized(F1 - F2);sign F1
sw;R1 S2;F1 = unnormalized(F1 - double(S2));sign F1
aer;R1 R2;E1 = E1 + E2;sign E1
ae;R1 S2;E1 = E1 + float(S2);sign E1
ser;R1 R2;E1 = E1 - E2;sign E1
se;R1 S2;E1 = E1 - float(S2);sign E1
mder;R1 R2;F1 = E1 * E2;
mde;R1 S2;F1 = E1 * float(S2);
der;R1 R2;E1 = E1 / E2;
de;R1 S2;E1 = E1 / float(S2);
cer;R1 R2;;cmp E1 ? E2
ce;R1 S2;;cmp E1 ? float(S2)
lter;R1 R2;E1 = E2;sign E1
lper;R1 R2;E1 = abs(E2);sign E1
lner;R1 R2;E1 = -abs(E2);sign E1
lcer;R1 R2;E1 = -E2;sign E1
her;R1 R2;E1 = E2 / 2;
lzer;R1;E1 = 0;
lzdr;R1;F1 = 0;
ldgr;R1 R2;F1 = float_bits(G2);
lgdr;R1 R2;G1 = bits(F2);
"""
