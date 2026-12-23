# Correct scripts

Original scripts, all right in form, that look wrong to a careless rule:
the script check must find nothing in any of them.

## jcl compile, link and go
```jcl
//PAYBUILD JOB (ACCT,17),'BUILD PAYROLL',CLASS=A,MSGCLASS=X,
//             NOTIFY=&SYSUID
//*
//ASM     EXEC PGM=ASMA90,PARM='OBJECT,NODECK'
//SYSLIB   DD DISP=SHR,DSN=SYS1.MACLIB
//         DD DISP=SHR,DSN=SYS1.MODGEN
//SYSUT1   DD UNIT=SYSDA,SPACE=(CYL,(5,5))
//SYSPRINT DD SYSOUT=*
//SYSLIN   DD DSN=&&OBJ,DISP=(NEW,PASS),UNIT=SYSDA,
//            SPACE=(TRK,(5,5)),DCB=(RECFM=FB,LRECL=80,BLKSIZE=3200)
//SYSIN    DD DISP=SHR,DSN=PAY.TEST.ASM(PAYCALC)
//LKED    EXEC PGM=IEWL,PARM='LIST,MAP',COND=(4,LT,ASM)
//SYSLIN   DD DSN=&&OBJ,DISP=(OLD,DELETE)
//SYSLMOD  DD DISP=SHR,DSN=PAY.TEST.LOADLIB(PAYCALC)
//SYSPRINT DD SYSOUT=*
```

## jcl conditional steps
```jcl
//NIGHTLY  JOB ,'NIGHT RUN',CLASS=B,MSGCLASS=H
//EXTRACT EXEC PGM=EXTRACT
//OUT      DD DSN=PROD.NIGHT.EXTRACT,DISP=(NEW,CATLG,DELETE),
//            SPACE=(CYL,(50,10),RLSE)
//SYSPRINT DD SYSOUT=*
//CHECKRC  IF (EXTRACT.RC = 0 | EXTRACT.RC = 4) THEN
//LOAD    EXEC PGM=LOADIT
//IN       DD DSN=PROD.NIGHT.EXTRACT,DISP=SHR
//SYSPRINT DD SYSOUT=*
//         ELSE
//TELL    EXEC PGM=IEBGENER
//SYSUT1   DD *
THE EXTRACT ENDED WITH A HIGH RETURN CODE, THE LOAD DID NOT RUN,
//SYSUT2   DD SYSOUT=*
//SYSPRINT DD SYSOUT=*
//SYSIN    DD DUMMY
//         ENDIF
```

## jcl in-stream procedure with symbols and overrides
```jcl
//COPYJOB  JOB (TS01),'COPY TWO',CLASS=A,MSGCLASS=X
//COPY1    PROC FROM=,TO=,PRI=10
//CPY     EXEC PGM=IEBGENER
//SYSUT1   DD DISP=SHR,DSN=&FROM
//SYSUT2   DD DSN=&TO,DISP=(NEW,CATLG,DELETE),
//            SPACE=(TRK,(&PRI,5),RLSE),LIKE=&FROM
//SYSPRINT DD SYSOUT=*
//SYSIN    DD DUMMY
//         PEND
//FIRST   EXEC COPY1,FROM=TEST.A.DATA,TO=TEST.B.DATA
//CPY.SYSUT2 DD SPACE=(CYL,(1,1))
//SECOND  EXEC COPY1,FROM=TEST.C.DATA,TO=TEST.D.DATA,PRI=20
//CPY.SYSUT2 DD UNIT=SYSALLDA
```

## jcl in-stream JCL behind a delimiter
```jcl
//SUBMIT   JOB (OPS),'SUBMIT ANOTHER',CLASS=A,MSGCLASS=X
//GEN     EXEC PGM=IEBGENER
//SYSUT1   DD DATA,DLM=ZZ
//INNER    JOB (OPS),'INNER',CLASS=A
//STEP1   EXEC PGM=IEFBR14
//DD1      DD DUMMY
//DD1      DD DUMMY
/*
ZZ
//SYSUT2   DD SYSOUT=(A,INTRDR)
//SYSPRINT DD SYSOUT=*
//SYSIN    DD DUMMY
```

## jcl in-stream data that looks like anything
```jcl
//IDCAMS   JOB (OPS),'DEFINE',CLASS=A,MSGCLASS=X
//DEFINE  EXEC PGM=IDCAMS
//SYSPRINT DD SYSOUT=*
//SYSIN    DD *
  DELETE PROD.MASTER.KSDS CLUSTER
  IF LASTCC = 8 THEN SET MAXCC = 0
  DEFINE CLUSTER (NAME(PROD.MASTER.KSDS) -
         INDEXED KEYS(12 0) RECORDSIZE(200 400) -
         CYLINDERS(20 5) FREESPACE(10 10) SHAREOPTIONS(2 3)) -
         DATA  (NAME(PROD.MASTER.KSDS.DATA)) -
         INDEX (NAME(PROD.MASTER.KSDS.INDEX)) /* DON'T ADD REUSE HERE,
                                                 THE LOAD NEEDS IT OFF */
/*
//
```

## jcl sequence numbers in 73 to 80
```jcl
//SEQNO    JOB (OPS),'NUMBERED',CLASS=A,MSGCLASS=X                      00010000
//S1      EXEC PGM=SORT,REGION=0M                                       00020000
//SYSOUT   DD SYSOUT=*                                                  00030000
//SORTIN   DD DISP=SHR,DSN=PROD.SALES.DAILY                             00040000
//SORTOUT  DD DSN=PROD.SALES.SORTED,DISP=(NEW,CATLG,DELETE),            00050000
//            SPACE=(CYL,(10,10),RLSE)                                  00060000
//SYSIN    DD *                                                         00070000
  SORT FIELDS=(1,10,CH,A,11,8,PD,D)                                     00080000
/*                                                                      00090000
```

## jcl an operand that ends in column 71 with a mark in 72
```jcl
//EDGE     JOB (OPS),'COLUMN EDGE',CLASS=A,MSGCLASS=X
//S1      EXEC PGM=IEFBR14
//D1       DD DSN=PROD.AAAAAAAA.BBBBBBBB.CCCCCCCC.DDD,DISP=(NEW,CATLG),X
//            SPACE=(TRK,1)
```

## jcl a quoted value continued in column 16
```jcl
//LONGPARM JOB (OPS),'LONG PARM',CLASS=A,MSGCLASS=X
//S1      EXEC PGM=REPORT,PARM='REGION=NORTH,PERIOD=MONTH,DETAIL=FULL,C
//             URRENCY=LOCAL,LANG=EN'
//SYSPRINT DD SYSOUT=*
```

## jcl a value list continued with a quote on each line
```jcl
//LISTPARM JOB (OPS),'LIST PARM',CLASS=A,MSGCLASS=X
//S1      EXEC PGM=REPORT,PARM=('REGION=NORTH','PERIOD=MONTH',
//             'NAME=O''BRIEN')
//SYSPRINT DD SYSOUT=*          THE REPORT, ONE COPY,
//* THE NEXT LINE IS A COMMENT THAT ENDS WITH A COMMA,
//SYSUDUMP DD SYSOUT=D
```

## jcl a comment between continued lines
```jcl
//BETWEEN  JOB (OPS),'COMMENT BETWEEN',CLASS=A,MSGCLASS=X
//S1      EXEC PGM=IEFBR14
//NEWDS    DD DSN=TEST.NEW.DATA,
//* SMALL ON PURPOSE
//            DISP=(NEW,CATLG,DELETE),       KEPT WHEN THE STEP IS GOOD
//            UNIT=SYSDA,                    ANY DISK
//            SPACE=(TRK,(1,1))
```

## jcl concatenation, backward references and generations
```jcl
//CONCAT   JOB (OPS),'CONCAT',CLASS=A,MSGCLASS=X,TIME=(,30)
//JOBLIB   DD DISP=SHR,DSN=PROD.LOADLIB
//         DD DISP=SHR,DSN=PROD.COMMON.LOADLIB
//MERGE   EXEC PGM=ICEMAN
//SORTIN   DD DISP=SHR,DSN=PROD.TRANS.G(0)
//         DD DISP=SHR,DSN=PROD.TRANS.G(-1)
//SORTOUT  DD DSN=PROD.TRANS.WEEK(+1),DISP=(NEW,CATLG,DELETE),
//            DCB=*.MERGE.SORTIN,SPACE=(CYL,(5,5))
//SYSOUT   DD SYSOUT=*
//SYSIN    DD *
  MERGE FIELDS=COPY
/*
//PRINT   EXEC PGM=IEBGENER,COND=((0,NE,MERGE),EVEN)
//SYSUT1   DD DISP=OLD,DSN=*.MERGE.SORTOUT,VOL=REF=*.MERGE.SORTOUT
//SYSUT2   DD SYSOUT=(X,,STD1),COPIES=2
//SYSPRINT DD DUMMY
//SYSIN    DD DUMMY
```

## jcl procedure library and include
```jcl
//USEPROC  JOB (OPS),'USE A PROC',CLASS=A,MSGCLASS=X
//LIBS     JCLLIB ORDER=(PROD.PROCLIB,PROD.TEST.PROCLIB)
//         SET ENV=PROD,HLQ='PROD.V2'
//         INCLUDE MEMBER=COMMDD
//RUN     EXEC PROC=DAILY,PARM.STEP1='A=1,B=(2,3)',
//            REGION.STEP2=64M
//STEP1.INPUT DD DISP=SHR,DSN=&HLQ..INPUT
//         DD DISP=SHR,DSN=&HLQ..INPUT2
//STEP2.INPUT DD DISP=SHR,DSN=&HLQ..OTHER
//INPUT2   DD DUMMY
//STEP3.INPUT2 DD DUMMY
```

## jcl TSO in batch with REXX and SQL
```jcl
//TSOBATCH JOB (OPS),'TSO BATCH',CLASS=A,MSGCLASS=X
/*JOBPARM SYSAFF=*
//TSO     EXEC PGM=IKJEFT1B,DYNAMNBR=50,
//            PARM='%NIGHTLY PROD ''FULL RUN'''
//SYSEXEC  DD DISP=SHR,DSN=PROD.EXEC
//SYSTSPRT DD SYSOUT=*
//SYSTSIN  DD *
 DSN SYSTEM(DB2P)
 RUN PROGRAM(DSNTIAD) PLAN(DSNTIA12) -
     LIB('PROD.DB2.RUNLIB.LOAD')
 END
/*
//SYSIN    DD *
  SELECT 'IT''S', COUNT(*) FROM PROD.ORDERS
   WHERE STATUS <> 'DONE';
/*
```

## jcl a fragment of DD statements, two ways to write one
```jcl
//* EITHER A FIXED SIZE
//REPORT   DD DSN=TEST.REPORT,DISP=(NEW,CATLG),SPACE=(TRK,(5,5))
//* OR THE SYSTEM'S CHOICE
//REPORT   DD DSN=TEST.REPORT,DISP=(NEW,CATLG),DATACLAS=SMALL
```

## jcl a shortened job
```jcl
//SHORT    JOB (OPS),'SHORT',CLASS=A
//         IF (PREP.RC = 0) THEN
//WORK    EXEC PGM=WORKER
//* ... the same DD statements as before ...
```

## jcl output statements and a USS step
```jcl
//OMVSJOB  JOB (OPS),'SHELL STEP',CLASS=A,MSGCLASS=X
//OUT1     OUTPUT CLASS=A,DEST=PRT01,JESDS=ALL,DEFAULT=YES
//SH      EXEC PGM=BPXBATCH,REGION=0M
//STDOUT   DD PATH='/tmp/sh.out',PATHOPTS=(OWRONLY,OCREAT,OTRUNC),
//            PATHMODE=SIRWXU
//STDERR   DD SYSOUT=*
//STDENV   DD *,SYMBOLS=JCLONLY
PATH=/bin:/usr/lpp/java/J17.0_64/bin
//STDPARM  DD *
sh cd /u/ops && ls -l | awk '{print $5}' > sizes.txt
//REPORT   DD SYSOUT=*,OUTPUT=*.OUT1
```

## jcl operator commands, a null name and national characters
```jcl
//#OPSCMD  JOB (OPS),OPER,CLASS=A,MSGCLASS=X
//         D T
//         COMMAND 'D A,L'
//$STEP#1 EXEC PGM=IEFBR14
//@DD      DD DISP=SHR,DSN='SYS1.PARMLIB'
// EXEC PGM=IEFBR14
//SYSPRINT DD SYSOUT=*
```

## jcl a cataloged procedure
```jcl
//DAILY    PROC HLQ='PROD',SPC='(CYL,(5,5))'
//*--------------------------------------------------------------------*
//*  THE DAILY LOAD. THE BOX REACHES COLUMN 72 AND THAT IS FINE.       *
//*--------------------------------------------------------------------*
//STEP1   EXEC PGM=LOADER,PARM='&HLQ',TIME=NOLIMIT
//STEPLIB  DD DISP=SHR,DSN=&HLQ..LOADLIB
//INPUT    DD DISP=SHR,DSN=&HLQ..INPUT
//WORK     DD DSN=&&WORK,DISP=(,PASS),SPACE=&SPC
//STEP2   EXEC PGM=REPORT,COND=(0,NE)
//WORK     DD DSN=&&WORK,DISP=(OLD,DELETE)
//SYSPRINT DD SYSOUT=*
//        PEND
```

## jcl placeholders left for the reader
```jcl
//<jobname> JOB (<account>),'<your name>',CLASS=<class>,MSGCLASS=X
//STEP1   EXEC PGM=<program>
//STEPLIB  DD DISP=SHR,DSN=<your.load.library>
//SYSPRINT DD SYSOUT=*
//* VERIFY: <the data set names>
```

## jcl a relational test over two lines
```jcl
//TWOLINES JOB (OPS),'IF OVER TWO',CLASS=A,MSGCLASS=X
//A       EXEC PGM=IEFBR14
//B       EXEC PGM=IEFBR14
//         IF (A.RC LE 4 AND
//             B.RC LE 4) THEN
//C       EXEC PGM=IEFBR14
//         IF NOT (C.ABEND) THEN
//D       EXEC PGM=IEFBR14
//         ENDIF
//         ENDIF
```

## rexx read a data set
```rexx
/* REXX - count the records of a data set */
parse arg dsn .
if dsn = '' then do
  say 'Usage: COUNTREC dsname'
  exit 8
end
"ALLOC F(INDD) DA("dsn") SHR REUSE"
if rc <> 0 then exit rc
total = 0
eof = 0
do until eof
  "EXECIO 1000 DISKR INDD (STEM line."
  if rc = 2 then eof = 1
  else if rc > 2 then do
    say 'EXECIO ended with' rc
    leave
  end
  total = total + line.0
end
"EXECIO 0 DISKR INDD (FINIS"
"FREE F(INDD)"
say dsn 'holds' total 'records'
exit 0
```

## rexx select in a loop with named ends
```rexx
/* REXX */
trace 'O'
do i = 1 to 3
  do j = 1 to 3
    select
      when i = j then iterate j
      when i > j then nop
      otherwise
        say i j
        if i + j > 5 then leave i
    end /* select */
  end j
end i
return
```

## rexx quotes and comments that try to confuse
```rexx
/* REXX it's a comment with "one quote /* and a nested do */ still in it */
say "It's fine"            /* don't stop here */
say 'He said "do"' "and 'end'"
say 'doubled '' quote' "doubled "" quote"
hex = 'C1C2'x; bin = '1010'b
line = 'a /* not a comment */ b'
parse var line first "/*" middle '*/' last
x = 10 / 2 * 3
say hex bin first middle last x
```

## rexx keywords used as names
```rexx
/* REXX */
end = 5
select = 'none'
do = 2
end.1 = 'stem'
my.end = 3
say end select do end.1 my.end
if end = 5 then say 'five'
do my.end
  say 'loop'
end
```

## rexx one line forms
```rexx
/* REXX */
do 3; say 'hi'; end
if 1 then do; say 'a'; end; else do; say 'b'; end
do forever; n = random(1, 6); if n = 6 then leave; end
select; when n = 6 then say 'six'; otherwise nop; end
do i = 1 to 2 while n > 0; n = n - 1; end i
```

## rexx continued lines
```rexx
/* REXX */
msg = 'first part,' ||,
      ' second part',   /* the comma continues, the comment does not matter */
      'third part'
call report msg,
     ,
     'three arguments'
if length(msg) > 10 &,
   pos('part', msg) > 0
then do
  say msg
end
else
  do
    say 'short'
  end
exit

report:
  parse arg text, , last
  say text last
  return
```

## rexx an ISPF edit macro
```rexx
/* REXX - ISPF edit macro: exclude all lines without the word */
address isredit
"MACRO (WORD) NOPROCESS"
if word = '' then do
  zedsmsg = 'Word missing'
  zedlmsg = "Type a word after the macro's name"
  address ispexec "SETMSG MSG(ISRZ001)"
  exit 12
end
"EXCLUDE ALL"
"FIND ALL '"word"'"
if rc = 4 then "RESET"
"(LAST) = LINENUM .ZLAST"
do n = 1 to last
  "(STATUS) = XSTATUS" n
  if status = 'NX' then found = n
end
exit 1
```

## rexx outtrap and error handling
```rexx
/* REXX */
signal on syntax name failed
signal on novalue
x = outtrap('out.')
"LISTCAT LEVEL('PROD.PAY')"
lc = rc
x = outtrap('OFF')
do k = 1 to out.0
  if word(out.k, 1) = 'NONVSAM' then say word(out.k, 3)
end k
exit lc

failed:
  say 'Line' sigl':' errortext(rc)
  say sourceline(sigl)
  exit 20

novalue:
  say 'No value for' condition('D') 'in line' sigl
  exit 20
```

## rexx procedures and functions
```rexx
/* REXX */
numeric digits 20
say factorial(10) hexadd('FF', '1')
exit 0

factorial: procedure
  arg n
  if n <= 1 then return 1
  return n * factorial(n - 1)

hexadd: procedure expose limit.
  parse upper arg a, b
  sum = d2x(x2d(a) + x2d(b))
  return right(sum, max(length(a), length(b)), '0')
```

## rexx an OPS/MVS rule
```rexx
)MSG IEF450I
)PROC
/* The rule tells the operator about an abend once per job */
jobname = word(MSG.TEXT, 2)
if OPSINFO('SYSPLEX') <> 'PLEX1' then return 'NORMAL'
select
  when left(jobname, 2) = 'CI' then do
    address wto "MSGID(OPSW001) TEXT('"jobname" ENDED')"
  end
  when left(jobname, 3) = 'DB2' then
    say jobname
  otherwise nop
end
return 'NORMAL'
)END
```

## rexx data queue and stems
```rexx
/* REXX */
"NEWSTACK"
queue 'first line'
push 'last in, first out'
queue ''
"EXECIO" queued() "DISKW OUTDD (FINIS"
"DELSTACK"
line. = ''
line.1 = 'DO NOT END THIS'
line.0 = 1
do n = 1 by 1 to line.0 until line.n = ''
  parse value line.n with verb rest
  interpret 'cnt.'n '= 1'
end
```

## rexx a shortened loop
```rexx
/* REXX */
do i = 1 to line.0
  parse var line.i name value
  /* ... the checks from above ... */
```

## rexx SDSF
```rexx
/* REXX */
rc = isfcalls('ON')
isfprefix = 'PAY*'
isfowner = '*'
address sdsf "ISFEXEC ST"
if rc <> 0 then do
  say 'SDSF:' isfmsg
  do m = 1 to isfmsg2.0; say isfmsg2.m; end
end
else do row = 1 to jname.0
  say left(jname.row, 8) jobid.row queue.row
end
call isfcalls 'OFF'
```

## rexx then and else on lines of their own
```rexx
/* REXX */
parse upper arg opt .
if opt = 'A'
  then
    if datatype(opt, 'U')
      then say 'upper'
      else nop
  else do
    do while opt <> ''
      opt = substr(opt, 2)
    end
  end
```

## rexx symbols with national characters and exponents
```rexx
/* REXX */
#cards = 12; $cost = 1.5e+3; @ptr = '00000000'x; _x = .5
who? = 'me'
say #cards $cost c2x(@ptr) _x who?
if #cards \= 12 | $cost ¬= 1500 then exit 4
say 7//2 7%2 2**8
upper who?
```

## rexx a call that spans lines inside a comment
```rexx
/*********************************************************************/
/* REXX  Purpose: show the time left.                                */
/*       Notes:   do / select / end in a comment change nothing      */
/*********************************************************************/
call time 'R'
do label = 1 to 1
  /* one comment
     over two lines, with an apostrophe: don't */ say 'after the comment'
end label
```

## hlasm a whole program with standard linkage
```hlasm
HELLO    CSECT
HELLO    AMODE 31
HELLO    RMODE ANY
R0       EQU   0
R1       EQU   1
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         STM   R14,R12,12(R13)
         LR    R12,R15
         USING HELLO,R12
         LA    R14,SAVEAREA
         ST    R13,4(,R14)
         ST    R14,8(,R13)
         LR    R13,R14
         WTO   'HELLO, IT''S RUNNING',ROUTCDE=(11),DESC=(7)
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         XR    R15,R15
         BR    R14
SAVEAREA DC    18F'0'
         LTORG
         END   HELLO
```

## hlasm a macro call over three lines
```hlasm
COPYREC  CSECT
         STM   14,12,12(13)
         BALR  12,0
         USING *,12
         ST    13,SAVE+4
         LA    13,SAVE
         OPEN  (IN,(INPUT),OUT,(OUTPUT))
LOOP     GET   IN,REC
         PUT   OUT,REC
         B     LOOP
DONE     CLOSE (IN,,OUT)
         L     13,SAVE+4
         LM    14,12,12(13)
         SLR   15,15
         BR    14
SAVE     DS    18F
REC      DS    CL80
IN       DCB   DDNAME=INDD,DSORG=PS,MACRF=GM,                          X
               RECFM=FB,LRECL=80,                                      X
               EODAD=DONE
OUT      DCB   DDNAME=OUTDD,DSORG=PS,MACRF=PM,RECFM=FB,LRECL=80
         END
```

## hlasm sequence numbers and a remark near column 71
```hlasm
NUMBERED CSECT                                                          00010000
         BAKR  14,0               SAVE THE CALLER'S REGISTERS           00020000
         LR    12,15              THIS REMARK STOPS JUST BEFORE COL 72  00030000
         USING NUMBERED,12                                              00040000
         SR    15,15                                                    00050000
         PR                                                             00060000
         END                                                            00070000
```

## hlasm comment boxes
```hlasm
***********************************************************************
*        A BOX THAT ENDS IN COLUMN 71 CONTINUES NOTHING               *
***********************************************************************
BOXED    RSECT
         BR    14                 RETURN
         END   BOXED
```

## hlasm a comment continued on purpose
```hlasm
* THIS COMMENT IS MARKED IN COLUMN 72                                  *
               AND GOES ON HERE
CMT      CSECT
         BR    14
         END
```

## hlasm literals, attributes and self-defining terms
```hlasm
TERMS    CSECT
         USING *,15
         L     1,=F'100'
         LA    2,L'TEXT
         MVC   TEXT(3),=C'AB'''
         CLI   TEXT,C','
         CLI   TEXT,X'40'
         TM    FLAG,B'10000000'+BIT1
         MVI   FLAG,FLAGON
         LA    3,=A(TEXT,TABLE+4)
         IC    4,=CL8'NOTASYM'
         BR    14
TEXT     DC    CL20'A,B (C) ''D'' &&'
FLAG     DC    X'00'
FLAGON   EQU   X'80'
BIT1     EQU   B'1'
TABLE    DC    A(TERMS),AL4(*-TABLE),2H'1,2',(L'TEXT)X'00'
         LTORG ,
         END   TERMS
```

## hlasm two control sections and a dummy section
```hlasm
MAIN     CSECT
         USING MAIN,12
         USING WORK,11
         L     3,COUNT
         BR    14
WORK     DSECT
COUNT    DS    F
NAME     DS    CL8
WORKLEN  EQU   *-WORK
MAIN     CSECT
         LA    0,WORKLEN
SUBR     CSECT
         BR    14
         END   MAIN
```

## hlasm symbols that come from a macro or a copy member
```hlasm
USESCVT  CSECT
         USING USESCVT,15
         L     1,CVTPTR
         USING CVT,1
         TM    CVTDCB,CVTMVSE
         MVC   OUT(8),SITEFLD
         BR    14
OUT      DS    CL8
         COPY  SITEDEFS
         CVT   DSECT=YES
         END
```

## hlasm a fragment
```hlasm
         L     R3,COUNTER
         LA    R3,1(,R3)
         ST    R3,COUNTER
         B     NEXTREC
```

## hlasm two modules in one file
```hlasm
FIRST    CSECT
LOOP     BR    14
         END
SECOND   CSECT
LOOP     BR    14
         END
```

## hlasm a macro definition and its use
```hlasm
         MACRO
&LAB     ZERO  &REG
.*       CLEAR A REGISTER, DON'T TOUCH THE CONDITION CODE
         AIF   ('&REG' EQ '').ERR
&LAB     LA    &REG,0
         MEXIT
.ERR     MNOTE 8,'REGISTER MISSING'
         MEND
CLEARS   CSECT
         ZERO  3
AGAIN    ZERO  4
         BR    14
         END
```

## hlasm register equates from a macro
```hlasm
WITHREGS CSECT
         YREGS
         STM   R14,R12,12(R13)
         LARL  R12,WITHREGS
         USING WITHREGS,R12
         LHI   R15,0
         L     R14,12(,R13)
         LM    R0,R12,20(R13)
         BR    R14
         END
```

## hlasm branch table, equates and an origin
```hlasm
BRANCHES START 0
         BALR  10,0
         USING *,10
HERE     SLL   1,2
         B     TAB(1)
TAB      B     ZERO
         B     ONE
ZERO     LA    15,0
         BR    14
ONE      LA    15,4
         BR    14
BUFFER   DS    0CL80
BUFKEY   DS    CL8
         DS    CL72
         ORG   BUFFER
BUFCHAR  DS    C
         ORG   ,
END      EQU   *-BRANCHES
         END   BRANCHES
```

## hlasm external names
```hlasm
CALLER   CSECT
         EXTRN HELPER
         ENTRY INSIDE
         STM   14,12,12(13)
         LR    12,15
         USING CALLER,12
         L     15,=V(OTHER)
         BASR  14,15
         L     15,=A(HELPER)
         BASR  14,15
INSIDE   LM    14,12,12(13)
         BR    14
         LTORG
         END
```

## hlasm a long constant over two lines
```hlasm
MESSAGE  CSECT
         BR    14
TEXT     DC    C'THIS TEXT IS LONG ENOUGH TO REACH THE LAST COLUMN OF TX
               HE STATEMENT AND GOES ON IN COLUMN 16'
         END
```

## hlasm a shortened module
```hlasm
PARTS    CSECT
         STM   14,12,12(13)
         BAL   14,INIT
*        ... processing as before ...
         BR    14
         END   PARTS
```

## c a whole program
```c
#include <stdio.h>
#include <stdlib.h>

/* Count the lines of a data set: //DD:INDD or a name */
int main(int argc, char *argv[])
{
    const char *name = argc > 1 ? argv[1] : "DD:INDD";
    char line[256];
    long count = 0;
    FILE *in = fopen(name, "r");

    if (in == NULL) {
        fprintf(stderr, "cannot open %s\n", name);
        return EXIT_FAILURE;
    }
    while (fgets(line, sizeof line, in) != NULL) {
        count++;
    }
    fclose(in);
    printf("%ld lines\n", count);
    return 0;
}
```

## c characters that look like brackets and quotes
```c
static int classify(char c)
{
    switch (c) {
    case '{': case '(': case '[': return 1;
    case '}': case ')': case ']': return -1;
    case '"': case '\'': case '\\': return 2;
    default: return 0;
    }
}
static const char *odd = "} ) ] /* not a comment */ // not one \" either";
```

## c comments with apostrophes and brackets
```c
// don't count this { or this (
/* it's "fine" to leave ( and { open
   // over several lines */
int answer(void) { return 42; } // }
/* a path such as "//'HLQ.DATA'" in a comment */
```

## c macros that open and close blocks
```c
#define BEGIN_LOCK(m)  do { lock(m);
#define END_LOCK(m)    unlock(m); } while (0)
#define STR(x) #x
#define LONG_ONE(a, b) \
    ((a) + \
     (b))
void work(int *m)
{
    BEGIN_LOCK(m)
        (*m)++;
    END_LOCK(m);
}
```

## c two forms chosen by the preprocessor
```c
#ifdef __MVS__
int put(const char *s) {
#else
int put(const char *s, int n) {
#endif
    return s[0];
}
#if 0
this isn't C at all, so it's not read (
#endif
#error don't build this on another system
```

## c strings joined and continued
```c
#include <stdio.h>
static const char usage[] =
    "usage: copy <from> <to>\n"
    "  \"from\" is a data set, for example //'PROD.DATA'\n";
static const char one[] = "a string that goes on \
in the next line";
int main(void) { puts(usage); puts(one); return 0; }
```

## c Metal C with embedded assembler
```metalc
#include <metal.h>
#pragma prolog(getjob,"SAVE (14,12)")
int getjob(char name[8])
{
    void *tiot = 0;
    __asm(" L   1,16           CVT, don't move\n"
          " L   1,0(,1)        TCBs\n"
          " ST  1,%0"
          : "=m"(tiot)
          :
          : "r1");
    return tiot == 0 ? 8 : 0;
}
```

## c trigraphs and digraphs
```c
int first(int a??(??)) ??<
    return a??(0??);
??>
int second(int a<::>) <%
    return a<:1:>;
%>
```

## c structures, initialisers and casts
```c
#include <string.h>
typedef struct rec { char key[8]; struct { int a, b; } pair[2]; } rec_t;
static rec_t table[] = {
    { "ONE", { { 1, 2 }, { 3, 4 } } },
    { "TWO", { [1] = { 5, 6 } } },
};
static int (*handlers[3])(const rec_t *, void (*)(int)) = { 0 };
int find(const char *key)
{
    for (size_t i = 0; i < sizeof table / sizeof table[0]; i++)
        if (memcmp(table[i].key, key, strlen(key)) == 0) return (int)i;
    return -1;
}
```

## c a fragment of a function
```c
rc = getaddrinfo(host, "21", &hints, &res);
if (rc != 0) {
    printf("lookup: %s\n", gai_strerror(rc));
    return rc;
}
```

## c a shortened function
```c
int main(void)
{
    if (init() != 0) {
        /* ... report and leave ... */
    for (;;) {
```

## c wide characters, escapes and octal
```c
#include <wchar.h>
char nl = '\n', nul = '\0', hex = '\x15', oct = '\047', two = '\"';
wchar_t w = L'\'';
const wchar_t *ws = L"wide \"text\"";
unsigned int code = 'ABCD';
char q = '?', esc[] = "what?\?!";
```

## c pragmas and linkage
```c
#pragma linkage(ASMSUB, OS)
#pragma comment(user, "it's built here")
#pragma runopts(POSIX(ON),STACK(64K,64K,ANY,KEEP))
extern int ASMSUB(int *, char *);
int call_it(int n) { char b[4]; return ASMSUB(&n, b) ? 1 : 0; }
```

## c a signal handler and a jump
```c
#include <setjmp.h>
#include <signal.h>
static jmp_buf back;
static void on_abend(int sig) { (void)sig; longjmp(back, 1); }
int guarded(int (*f)(void))
{
    if (setjmp(back)) { return -1; }
    signal(SIGABRT, on_abend);
    do { if (f()) break; } while (1);
    return 0;
}
```

## c division beside a pointer
```c
double mean(const double *v, int n)
{
    double s = 0;
    int i = 0;
    while (i < n) s += v[i++];
    return n ? s / n /* never by zero */ : 0.0;
}
int half(int *p) { return 8 / *p; }
```
