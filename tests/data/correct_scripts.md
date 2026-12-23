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

## jcl compile proc overrides
```jcl
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
//         JCLLIB ORDER=(IGY.V6R3.SIGYPROC,SYS1.PROCLIB)
//COMP     EXEC IGYWCL,PARM.COBOL='LIST,MAP,RENT',
//             REGION.LKED=4M
//COBOL.SYSLIB DD DSN=PAY.COPYLIB,DISP=SHR
//         DD DSN=PAY.DCLGEN,DISP=SHR
//COBOL.SYSIN DD DSN=PAY.SOURCE(PAY001),DISP=SHR
//LKED.SYSLMOD DD DSN=PAY.LOADLIB(PAY001),DISP=SHR
//LKED.SYSLIB DD
//         DD DSN=PAY.OBJLIB,DISP=SHR
//LKED.SYSIN DD *
  INCLUDE SYSLIB(DSNELI)
  NAME PAY001(R)
/*
```

## jcl parm quoted over two lines
```jcl
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
//STEP1    EXEC PGM=PAYPGM,PARM='MODE=FULL,DATE=2026-12-31,REGIONS=(NOR
//             TH,SOUTH,EAST,WEST),TRACE=OFF'
```

## jcl comments with apostrophes
```jcl
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
//S1       EXEC PGM=IEFBR14          DON'T ADD COND HERE, OPS NEEDS IT
//DD1      DD DSN=PAY.OLD,           IT'S THE 'OLD' FILE (SEE DOC
//             DISP=(OLD,DELETE),    CAN'T BE SHARED
//             UNIT=SYSDA            LAST ONE, NO MORE
//SYSPRINT DD SYSOUT=*
```

## jcl data dlm holds jcl
```jcl
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
//GEN      EXEC PGM=IEBGENER
//SYSPRINT DD SYSOUT=*
//SYSIN    DD DUMMY
//SYSUT2   DD SYSOUT=(A,INTRDR)
//SYSUT1   DD DATA,DLM='@@'
//INNER    JOB (ACCT),'INNER',CLASS=A
//S1       EXEC PGM=IEFBR14
//SYSUT1   DD DUMMY
//SYSUT1X9999 IS NOT READ
/*
@@
//S2       EXEC PGM=IEFBR14
```

## jcl dd data plain
```jcl
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
//GEN      EXEC PGM=IEBGENER
//SYSPRINT DD SYSOUT=*
//SYSIN    DD DUMMY
//SYSUT2   DD DSN=PAY.CNTL(JOB1),DISP=SHR
//SYSUT1   DD DATA
//A JOB (1),'X
// IF BROKEN
/*
//SYSUDUMP DD SYSOUT=*
```

## jcl instream proc twice
```jcl
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
//COPY     PROC IN=,OUT=,SPC='(CYL,(5,1),RLSE)'
//RUN      EXEC PGM=ICEGENER
//SYSUT1   DD DSN=&IN,DISP=SHR
//SYSUT2   DD DSN=&OUT,DISP=(NEW,CATLG,DELETE),
//             SPACE=&SPC,UNIT=SYSDA
//SYSPRINT DD SYSOUT=*
//SYSIN    DD DUMMY
//         PEND
//C1       EXEC COPY,IN='PAY.A',OUT='PAY.B'
//RUN.SYSPRINT DD SYSOUT=H
//C2       EXEC COPY,IN='PAY.C',OUT='PAY.D'
//RUN.SYSPRINT DD SYSOUT=H
```

## jcl set and symbols
```jcl
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
//         SET HLQ=PAY,ENV=TEST,
//             DT='D2026',Q=''''
//         SET EMPTY=
//S1       EXEC PGM=PAY&ENV.1,PARM='/&HLQ,&DT'
//IN       DD DSN=&HLQ..&ENV..MASTER(&DT),DISP=SHR
//TMP      DD DSN=&&WORK,DISP=(,PASS),UNIT=VIO,SPACE=(TRK,(1,1))
//OUT      DD DSN=&SYSUID..OUT.D&LYYMMDD..T&LHHMMSS,
//             DISP=(,CATLG),SPACE=(TRK,1)
```

## jcl if nested
```jcl
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
//S1       EXEC PGM=IEFBR14
//CHK      IF (S1.RC = 0 & S1.RUN) THEN
//S2       EXEC PGM=PGM2
//           IF (S2.RC > 4 OR S2.ABEND = TRUE) THEN    TEST STEP 2
//S3       EXEC PGM=PGM3
//           ELSE
//S4       EXEC PGM=PGM4
//           ENDIF
//         ELSE                          S1 FAILED, DON'T GO ON
//S5       EXEC PGM=PGM5
//CHK      ENDIF
```

## jcl if over three lines
```jcl
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
//S1       EXEC PGM=IEFBR14
//         IF (S1.RC = 0 AND
//*          a comment between
//             S1.ABENDCC NE S0C7 AND
//             NOT S1.ABEND) THEN
//S2       EXEC PGM=PGM2
//         ENDIF
```

## jcl jes2 statements
```jcl
/*PRIORITY 8
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
/*JOBPARM SYSAFF=(SYSA,SYSB),LINES=50
/*ROUTE PRINT N1.USER2
/*OUTPUT AB12 COPIES=2,FORMS=STD1
/*NOTIFY N1.USER1
/*SETUP VOL123
//S1       EXEC PGM=IEFBR14
//SYSPRINT DD SYSOUT=(A,,AB12)
/*EOF
```

## jcl jes3 statements
```jcl
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
//*MAIN SYSTEM=(SY1,SY2),LINES=(50,C),CLASS=NIGHT,
//*      ORG=N1.R5
//*FORMAT PR,DDNAME=S1.SYSPRINT,COPIES=2
//*NET NETID=PAY,RELEASE=(JOBB),NHOLD=0
//*DATASET DDNAME=S1.SYSIN,J=YES
DATA LINE 1
DATA LINE 2, WITH COMMA,
//*ENDDATASET
//S1       EXEC PGM=IEFBR14
//SYSPRINT DD SYSOUT=*
```

## jcl concatenation gdg
```jcl
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
//S1       EXEC PGM=SORT,COND=((4,LT),(8,EQ,S0),EVEN)
//SORTIN   DD DSN=PAY.DAILY(0),DISP=SHR
//         DD DSN=PAY.DAILY(-1),DISP=SHR
//         DD *
A,B
//SORTOUT  DD DSN=PAY.WEEK(+1),DISP=(NEW,CATLG,DELETE),
//             DCB=(PAY.MODEL,RECFM=FB,LRECL=80,BLKSIZE=0),
//             SPACE=(CYL,(10,5),RLSE),VOL=(,,,2,SER=(V1,V2))
//SYSOUT   DD SYSOUT=*
//SYSIN    DD *
  SORT FIELDS=(1,10,CH,A),
       SKIPREC=1
  OMIT COND=(5,1,CH,EQ,C'''')
```

## jcl include cntl schedule
```jcl
//PAYJOB2  JOB 1,'A B',CLASS=A
//SCH      SCHEDULE HOLDUNTL='+00:10',JOBGROUP=PAYGRP
//LIBS     JCLLIB ORDER=PAY.PROCLIB
//INC      INCLUDE MEMBER=STDSET
//S1       EXEC PGM=IEBGENER
//CTL      CNTL
//P1       PRINTDEV BUFNO=20,PIMSG=YES,
//             DATACK=BLOCK
//CTL      ENDCNTL
//SYSUT1   DD DSN=A.B,DISP=SHR
//SYSUT2   DD SYSOUT=A,CNTL=*.CTL
```

## jcl output statements
```jcl
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
//OUT1     OUTPUT DEFAULT=YES,JESDS=ALL,CLASS=H,
//             ADDRESS=('PAY DEPT','ROOM 5','O''HARA ST')
//OUT2     OUTPUT CLASS=B,DEST=N1.P2
//S1       EXEC PGM=IEFBR14
//OUT3     OUTPUT COPIES=3
//REP      DD SYSOUT=(,),OUTPUT=(*.OUT1,*.S1.OUT3)
```

## jcl uss
```jcl
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
//SH       EXEC PGM=BPXBATCH,REGION=0M
//STDOUT   DD PATH='/u/pay/out.txt',PATHDISP=(KEEP,KEEP),
//             PATHOPTS=(OWRONLY,OCREAT,OTRUNC),
//             PATHMODE=(SIRUSR,SIWUSR)
//STDERR   DD SYSOUT=*
//STDENV   DD *
PATH=/bin:/usr/bin
//STDPARM  DD *
sh cd /u/pay; for f in *.c; do
echo "don't stop"; done
/*
```

## jcl parm list
```jcl
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
//S1       EXEC PGM=PGM1,PARM=('A=1','B=''X Y''',NOLIST,
//             'C=(1,2)')
//S2       EXEC PGM=PGM2,PARMDD=LONGP
//LONGP    DD *
A VERY LONG PARAMETER (WITH ( PARENTHESES
//S3       EXEC PGM=PGM3,TIME=(1,30),ACCT=(X,'Y Z'),
//  DYNAMNBR=20,
// ADDRSPC=VIRT
```

## jcl commands
```jcl
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
//         COMMAND 'S PAYSRV,PARM=''X=1'''
//         D A,L
//         F CICSP,'CEMT I TASK'
//S1       EXEC PGM=IEFBR14
```

## jcl idcams
```jcl
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
//DEF      EXEC PGM=IDCAMS
//SYSPRINT DD SYSOUT=*
//SYSIN    DD *
  DELETE PAY.KSDS CLUSTER PURGE   /* old one's gone */
  IF MAXCC = 8 THEN SET MAXCC = 0
  DEFINE CLUSTER (NAME(PAY.KSDS) -
         KEYS(10 0) RECORDSIZE(80 80) INDEXED) -
         DATA (NAME(PAY.KSDS.DATA) CYL(5 1))
/*
//REPRO    EXEC PGM=IDCAMS,COND=(4,LT,DEF)
//SYSPRINT DD SYSOUT=*
//IN       DD DSN=PAY.SEQ,DISP=OLD,AMP=('BUFND=5,BUFNI=3')
//OUT      DD DSN=PAY.KSDS,DISP=OLD
//SYSIN    DD *
  REPRO INFILE(IN) OUTFILE(OUT)
/*
```

## jcl cataloged proc
```jcl
//PAYPROC  PROC HLQ=PAY,          HIGH LEVEL QUALIFIER
//             MEM=,             MEMBER, NO DEFAULT
//             PRM='A B'
//*
//S1       EXEC PGM=PAY1,PARM='&PRM'
//STEPLIB  DD DSN=&HLQ..LOAD,DISP=SHR
//IN       DD DDNAME=SYSIN
//CHK      IF RC = 0 THEN
//S2       EXEC PGM=PAY2
//STEPLIB  DD DSN=&HLQ..LOAD,DISP=SHR
//CHK      ENDIF
//         PEND
```

## jcl two jobs
```jcl
//A JOB 1,'A',CLASS=A
//S EXEC PGM=IEFBR14
//D DD DUMMY
//
//B JOB 1,'B',CLASS=A
//S EXEC PGM=IEFBR14
//D DD DUMMY
//
```

## jcl sequence numbers
```jcl
//NUM      JOB (1),'A',CLASS=A,                                         00000100
//             MSGCLASS=H                                               00000200
//S1       EXEC PGM=IEFBR14                                             00000300
//D1       DD DSN=A.B,DISP=SHR                                          00000400
```

## jcl change tags in 73 to 80
```jcl
//NUM      JOB (1),'A',CLASS=A,                                         PAY@0012
//             MSGCLASS=H                                               PAY@0012
//S1       EXEC PGM=IEFBR14                                             PAY@0012
//D1       DD DSN=A.B,DISP=SHR                                          PAY@0012
```

## jcl comma with mark in 72
```jcl
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
//S1       EXEC PGM=IEFBR14
//D1       DD DSN=A.B,                                                 X
//             DISP=SHR
```

## jcl comment continued by column 72
```jcl
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
//S1       EXEC PGM=IEFBR14
//D1       DD DSN=A.B,DISP=SHR     THE MASTER FILE OF THE PAYROLL      X
//             SYSTEM IN TEST
```

## jcl dlm on a continued line
```jcl
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
//S1 EXEC PGM=IEBGENER
//SYSUT1   DD DATA,
//             DLM=ZZ
//X JOB
//SYSUT2 DD
ZZ
//SYSUT2   DD SYSOUT=*
```

## jcl xmit
```jcl
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
//TR       XMIT DEST=POK,DLM=AA
//REMOTE   JOB 1,'R
//S EXEC
AA
```

## jcl export symlist
```jcl
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
//E1       EXPORT SYMLIST=(HLQ,ENV)
//         SET HLQ=PAY,ENV=T
//S1       EXEC PGM=IKJEFT1B,PARM='%EXPSQL ''A'''
//SYSTSPRT DD SYSOUT=*
//SYSTSIN  DD *,SYMBOLS=(JCLONLY,LOGDD)
 LISTDS '&HLQ..A'
//LOGDD    DD SYSOUT=*
```

## jcl job libs
```jcl
//LIBJOB   JOB ,'NO ACCOUNT',CLASS=A
//JOBLIB   DD DSN=A.LOAD,DISP=SHR
//         DD DSN=B.LOAD,DISP=SHR
//S1       EXEC PGM=X
//STEPLIB  DD DSN=C.LOAD,DISP=SHR
//#1       DD DUMMY
//@A$      DD DSN=NULLFILE
```

## jcl boxed comments of 80
```jcl
//******************************************************************************
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
//*-----------------------------------------------------------------------------
//S1       EXEC PGM=IEFBR14
//*S2      EXEC PGM=OLD,
```

## jcl instream proc nested
```jcl
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
//OUTER PROC
//INNER PROC P=1
//I1 EXEC PGM=A&P
// PEND
//O1 EXEC INNER,P=2
// PEND
//GO EXEC OUTER
```

## jcl parm quoted, column 71 is a blank
```jcl
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
//STEP1    EXEC PGM=PAYPGM,PARM='MODE FULL AND TRACE OFF AND MORE TEXT
//             ALL OF IT'
```

## jcl parm quoted with a mark in 72
```jcl
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
//STEP1    EXEC PGM=PAYPGM,PARM='MODE=FULL,DATE=2026-12-31,REGIONS=(NORX
//             TH,SOUTH)'
```

## jcl comment continued with key=value
```jcl
//PAYJOB1  JOB (ACCT,'DEPT 7'),'O''BRIEN',CLASS=A,MSGCLASS=H,
//             NOTIFY=&SYSUID,REGION=0M
//S1       EXEC PGM=IEFBR14
//D1       DD DSN=A.B,DISP=SHR     THE MASTER FILE WITH                X
//             LRECL=80 AND FIXED BLOCKS
```

## rexx nested quotes
```rexx
/* REXX */
cmd = "ALLOC FI(IN) DA('PAY.DATA') SHR"
address tso cmd
say 'It''s "done"' "and 'so' ""on"""
x = ''''
y = "'"dsn"'"
say y''x
```

## rexx continuations
```rexx
/* REXX */
say 'one',
    'two' ,   /* it's a comment, */
    'three'
call sub a,,
  b,c
if a = 1 &,
   b = 2 then do
  say 'x'
end
exit
sub: return
```

## rexx nested comments
```rexx
/* REXX /* inner */ still 'outer */
/* do
   select /* don't */
*/
say 'a' /**/ 'b' /***/ 'c'
```

## rexx hex and binary strings
```rexx
/* REXX */
a = 'C1 C2'x
b = '1010'b
c = "00"X || 'FF'X
if c2x(a) = 'C1C2' then say 'ok'
parse var a 1 b +1 '05'x c
```

## rexx select with do
```rexx
/* REXX */
select
  when a = 1 then do
    do i = 1 to 3
      say i
    end i
  end
  when a = 2 then
    do
      nop
    end
  when a = 3 then select
    when b then nop
    otherwise nop
  end
  otherwise do; say 'none'; end
end /* select */
```

## rexx one line forms
```rexx
/* REXX */
if rc > 0 then do; say 'bad'; exit rc; end; else do; say 'good'; end
do i = 1 to 3; if i = 2 then iterate; say i; end
select; when a then nop; otherwise nop; end
do 3; nop; end
if x then if y then do; nop; end; else nop
```

## rexx address blocks
```rexx
/* REXX */
address ispexec
"CONTROL ERRORS RETURN"
"SELECT PGM(ISPEDIT)"
address tso "EXECIO * DISKR IN (STEM L. FINIS"
address mvs
'EXECIO 0 DISKW OUT (FINIS'
address value env
address linkmvs 'IEFBR14'
```

## rexx edit macro
```rexx
/* REXX */
"ISREDIT MACRO (P1,P2) NOPROCESS"
if p1 = '?' then signal help
"ISREDIT (LAST) = LINENUM .ZLAST"
do n = 1 to last
  "ISREDIT (TXT) = LINE" n
  if pos('//*',txt) = 1 then "ISREDIT XSTATUS" n "= X"
end
"ISREDIT LINE_AFTER .ZL = '/*'"
exit 0
help:
zedsmsg = "Can't"
exit 4
```

## rexx parse source
```rexx
/* REXX */
parse source . how name . . . env .
parse upper arg first '(' opts ')' rest
parse value date('S') time() with yy 5 mm 7 dd . hh ':' .
parse var line . 'DSN=' dsn ',' . 1 whole
say name
```

## rexx keywords as names
```rexx
/* REXX */
end = 5
do = 3
select = 'a'
end.1 = 2
when = 4
if end = 5 then say do
say end do select
if do = 3 then end = 6
```

## rexx leave and iterate
```rexx
/* REXX */
do forever
  pull x .
  if x = '' then leave
  do while x > 0
    x = x - 1
    if x // 2 then iterate
    else nop
  end
end
```

## rexx procedure expose
```rexx
/* REXX */
call p 1
say f(2)
exit
p: procedure expose a. b
  arg n
  return
f:
  procedure
  parse arg n
  if n = 0 then return 1
  return n * f(n-1)
```

## rexx signal traps
```rexx
/* REXX */
signal on syntax name oops
signal on novalue
call on error
trace 'O'
exit
oops: say 'Line' sigl':' sourceline(sigl)
  say errortext(rc); exit 12
novalue: exit 8
error: return
```

## rexx then on next line
```rexx
/* REXX */
if a
  then do
    nop
  end
  else do
    nop
  end
if b then

  /* a comment */
  do
  nop
end
```

## rexx queue
```rexx
/* REXX */
newstack
queue '//J JOB (A),''B'''
queue "//S EXEC PGM=IEFBR14"
queue '/*'
push ''
do queued()
  parse pull l
  say l
end
"DELSTACK"
```

## rexx stems and expressions
```rexx
/* REXX */
a.0 = 3; a.1.2 = 1
t = (a.0 + 2) ** 2 % 3 // 2
if \(t = 1) | t \= 2 && t >< 3 then t = -t
s = a || b||'c' d
if a == b then nop
if a ^= b then nop
```

## rexx interpret
```rexx
/* REXX */
interpret 'do i=1 to 3; say i; end'
interpret v "= '"val"'"
drop a b (list)
numeric digits 20
```

## rexx outtrap
```rexx
/* REXX */
x = outtrap('l.',,'NOCONCAT')
address tso "LISTCAT LEVEL('"hlq"')"
x = outtrap('OFF')
do i=1 to l.0 while l.i <> '*/'
  say l.i
end
```

## rexx shebang
```rexx
#!/bin/rexx
/* REXX uss */
call syscalls 'ON'
address syscall
'readdir /tmp d. s.'
do i=1 to d.0
  say d.i
end
```

## rexx do with label counters
```rexx
/* REXX */
outer: do i = 1 to 3 by 1
inner: do j = i for 2 until j > 2
leave i
end j
end i
```

## rexx db2
```rexx
/* REXX */
address dsnrexx
sql = "SELECT NAME FROM SYSIBM.SYSTABLES",
      "WHERE CREATOR = 'PAY'",
      "AND TYPE = 'T'"
"EXECSQL DECLARE C1 CURSOR FOR S1"
"EXECSQL PREPARE S1 FROM :SQL"
do until sqlcode <> 0
  "EXECSQL FETCH C1 INTO :N"
  select
    when sqlcode = 0 then say n
    when sqlcode = 100 then nop
    otherwise call err
  end
end
exit
err: return
```

## rexx sdsf
```rexx
/* REXX */
rc = isfcalls('ON')
isfprefix = 'PAY*'; isfowner = '*'
address sdsf "ISFEXEC ST"
do ix = 1 to JNAME.0
  if pos('PAY',JNAME.ix) = 1 then do
    address sdsf "ISFACT ST TOKEN('"TOKEN.ix"') PARM(NP SA)"
  end
end
call isfcalls 'OFF'
```

## rexx ops rule
```rexx
)MSG IEF404I
)PROC
if msg.jobname = 'PAY1' then do
  address oper 'S PAY2'
end
return 'NORMAL'
)END
```

## rexx select expression form
```rexx
/* REXX */
select
when left(x,1)='/' then say 'path'
when datatype(x,'N') then
  if x > 0 then say 'pos'
  else say 'neg'
otherwise
  say 'other'
  say 'more'
end
```

## rexx comment after comma line
```rexx
/* REXX */
x = max(1, , /* first */
        2,   /* second */
        3)
say x
```

## rexx else if chain
```rexx
/* REXX */
if a then say 1
else if b then do
  say 2
end
else if c then say 3
else do
  say 4
end
```

## rexx national names and not sign
```rexx
/* REXX */
$tot = 0; #n = 1; @x = 2
if $tot ¬= 1 then $tot = $tot + #n
if ¬(a = b) then say '¬'
say $tot @x !y ?z _u
```

## rexx say with dots
```rexx
/* REXX */
say 'Working...'
do i = 1 to 3
  say i
end
```

## hlasm move a literal with a length attribute
```hlasm
PGM1     CSECT
PGM1     AMODE 31
PGM1     RMODE ANY
         STM   R14,R12,12(R13)      SAVE THE CALLER'S REGISTERS
         LR    R12,R15
         USING PGM1,R12
         LA    R2,SAVEAREA
         ST    R13,4(,R2)
         ST    R2,8(,R13)
         LR    R13,R2
         MVC   MSG(L'MSG),=C'HELLO WORLD'
         MVC   OUT(L'OUT),=CL8'PAYROLL'
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         SR    R15,R15
         BR    R14                  THAT'S ALL
SAVEAREA DS    18F
MSG      DS    CL11
OUT      DS    CL8
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   PGM1
```

## hlasm compare with a literal
```hlasm
PGM1     CSECT
PGM1     AMODE 31
PGM1     RMODE ANY
         STM   R14,R12,12(R13)      SAVE THE CALLER'S REGISTERS
         LR    R12,R15
         USING PGM1,R12
         LA    R2,SAVEAREA
         ST    R13,4(,R2)
         ST    R2,8(,R13)
         LR    R13,R2
         CLC   KEY(L'KEY),=C'ABCD'
         BE    FOUND
FOUND    DS    0H
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         SR    R15,R15
         BR    R14                  THAT'S ALL
SAVEAREA DS    18F
KEY      DS    CL4
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   PGM1
```

## hlasm length attribute alone
```hlasm
PGM1     CSECT
PGM1     AMODE 31
PGM1     RMODE ANY
         STM   R14,R12,12(R13)      SAVE THE CALLER'S REGISTERS
         LR    R12,R15
         USING PGM1,R12
         LA    R2,SAVEAREA
         ST    R13,4(,R2)
         ST    R2,8(,R13)
         LR    R13,R2
         LA    R3,L'MSG             LENGTH OF MSG, IT'S NEEDED
         MVI   MSG,C' '
         MVC   MSG+1(L'MSG-1),MSG
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         SR    R15,R15
         BR    R14                  THAT'S ALL
SAVEAREA DS    18F
MSG      DS    CL80
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   PGM1
```

## hlasm two length attributes
```hlasm
PGM1     CSECT
PGM1     AMODE 31
PGM1     RMODE ANY
         STM   R14,R12,12(R13)      SAVE THE CALLER'S REGISTERS
         LR    R12,R15
         USING PGM1,R12
         LA    R2,SAVEAREA
         ST    R13,4(,R2)
         ST    R2,8(,R13)
         LR    R13,R2
         LA    R3,L'MSG+L'OUT
         MVC   OUT(L'OUT),MSG+L'MSG-L'OUT
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         SR    R15,R15
         BR    R14                  THAT'S ALL
SAVEAREA DS    18F
MSG      DS    CL80
OUT      DS    CL8
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   PGM1
```

## hlasm labelled using
```hlasm
PGM1     CSECT
PGM1     AMODE 31
PGM1     RMODE ANY
         STM   R14,R12,12(R13)      SAVE THE CALLER'S REGISTERS
         LR    R12,R15
         USING PGM1,R12
         LA    R2,SAVEAREA
         ST    R13,4(,R2)
         ST    R2,8(,R13)
         LR    R13,R2
IN       USING REC,R5
OUT      USING REC,R6
         MVC   OUT.KEY,IN.KEY
         DROP  IN,OUT
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         SR    R15,R15
         BR    R14                  THAT'S ALL
SAVEAREA DS    18F
REC      DSECT
KEY      DS    CL4
PGM1     CSECT
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   PGM1
```

## hlasm dependent using and range
```hlasm
PGM1     CSECT
PGM1     AMODE 31
PGM1     RMODE ANY
         STM   R14,R12,12(R13)      SAVE THE CALLER'S REGISTERS
         LR    R12,R15
         USING PGM1,R12
         LA    R2,SAVEAREA
         ST    R13,4(,R2)
         ST    R2,8(,R13)
         LR    R13,R2
         USING (PGM1,SAVEAREA),R12
         USING REC,BUF
         MVC   KEY,=CL4'A'
         DROP  R12
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         SR    R15,R15
         BR    R14                  THAT'S ALL
SAVEAREA DS    18F
BUF      DS    CL8
REC      DSECT
KEY      DS    CL4
PGM1     CSECT
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   PGM1
```

## hlasm pr with a remark
```hlasm
PGM2     CSECT
         BAKR  14,0
         LR    12,15
         USING PGM2,12
         SR    15,15
         PR                         RETURN TO THE CALLER
         END
```

## hlasm pr with a comma
```hlasm
PGM2     CSECT
         BAKR  14,0
         LR    12,15
         USING PGM2,12
         SR    15,15
         PR    ,                    RETURN TO THE CALLER
         LTORG ,                    THE LITERALS
         END   ,
```

## hlasm literals of many types
```hlasm
PGM1     CSECT
PGM1     AMODE 31
PGM1     RMODE ANY
         STM   R14,R12,12(R13)      SAVE THE CALLER'S REGISTERS
         LR    R12,R15
         USING PGM1,R12
         LA    R2,SAVEAREA
         ST    R13,4(,R2)
         ST    R2,8(,R13)
         LR    R13,R2
         L     R1,=F'10'
         LH    R1,=H'-1'
         L     R1,=A(MSG)
         L     R1,=X'0000FFFF'
         L     R15,=V(EXTPGM)
         AP    NUM,=P'1'
         L     R1,=A(MSG+L'MSG-1,X'80000000')
         MVC   MSG(4),=4X'00'
         LG    R1,=AD(MSG)
         CLC   MSG,=C'DON''T'
         LTORG
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         SR    R15,R15
         BR    R14                  THAT'S ALL
SAVEAREA DS    18F
MSG      DS    CL5
NUM      DC    PL4'0'
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   PGM1
```

## hlasm 64-bit v constant
```hlasm
PGM1     CSECT
PGM1     AMODE 31
PGM1     RMODE ANY
         STM   R14,R12,12(R13)      SAVE THE CALLER'S REGISTERS
         LR    R12,R15
         USING PGM1,R12
         LA    R2,SAVEAREA
         ST    R13,4(,R2)
         ST    R2,8(,R13)
         LR    R13,R2
         LG    R15,=VD(EXTPGM)
         BASR  R14,R15
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         SR    R15,R15
         BR    R14                  THAT'S ALL
SAVEAREA DS    18F
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   PGM1
```

## hlasm continued literal
```hlasm
PGM1     CSECT
PGM1     AMODE 31
PGM1     RMODE ANY
         STM   R14,R12,12(R13)      SAVE THE CALLER'S REGISTERS
         LR    R12,R15
         USING PGM1,R12
         LA    R2,SAVEAREA
         ST    R13,4(,R2)
         ST    R2,8(,R13)
         LR    R13,R2
         MVC   MSG,=C'THIS IS A LONG TEXT THAT'' S CUT IN COLUMN 71 HE X
               RE AND GOES ON'
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         SR    R15,R15
         BR    R14                  THAT'S ALL
SAVEAREA DS    18F
MSG      DS    CL62
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   PGM1
```

## hlasm continued constant with quotes
```hlasm
PGM1     CSECT
PGM1     AMODE 31
PGM1     RMODE ANY
         STM   R14,R12,12(R13)      SAVE THE CALLER'S REGISTERS
         LR    R12,R15
         USING PGM1,R12
         LA    R2,SAVEAREA
         ST    R13,4(,R2)
         ST    R2,8(,R13)
         LR    R13,R2
         NOP   0
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         SR    R15,R15
         BR    R14                  THAT'S ALL
SAVEAREA DS    18F
TXT      DC    C'IT''S A CONSTANT THAT GOES ON, AND ON, UP TO COLUMN 71X
               1 AND ENDS HERE, ISN''T IT'
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   PGM1
```

## hlasm wto continued
```hlasm
PGM1     CSECT
PGM1     AMODE 31
PGM1     RMODE ANY
         STM   R14,R12,12(R13)      SAVE THE CALLER'S REGISTERS
         LR    R12,R15
         USING PGM1,R12
         LA    R2,SAVEAREA
         ST    R13,4(,R2)
         ST    R2,8(,R13)
         LR    R13,R2
         WTO   'PAY001I THE PROGRAM HAS STARTED, DON''T CANCEL',       X
               ROUTCDE=(11),                                           X
               DESC=(7)
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         SR    R15,R15
         BR    R14                  THAT'S ALL
SAVEAREA DS    18F
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   PGM1
```

## hlasm remarks on continued operands
```hlasm
PGM1     CSECT
PGM1     AMODE 31
PGM1     RMODE ANY
         STM   R14,R12,12(R13)      SAVE THE CALLER'S REGISTERS
         LR    R12,R15
         USING PGM1,R12
         LA    R2,SAVEAREA
         ST    R13,4(,R2)
         ST    R2,8(,R13)
         LR    R13,R2
         OPEN  (INFILE,             IT'S THE INPUT                     X
               INPUT,              DON'T CHANGE                        X
               OUTFILE,OUTPUT)
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         SR    R15,R15
         BR    R14                  THAT'S ALL
SAVEAREA DS    18F
INFILE   DCB   DDNAME=IN,DSORG=PS,MACRF=GM,                            X
               EODAD=PGM1
OUTFILE  DCB   DDNAME=OUT,DSORG=PS,MACRF=PM
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   PGM1
```

## hlasm org and redefinition
```hlasm
PGM1     CSECT
PGM1     AMODE 31
PGM1     RMODE ANY
         STM   R14,R12,12(R13)      SAVE THE CALLER'S REGISTERS
         LR    R12,R15
         USING PGM1,R12
         LA    R2,SAVEAREA
         ST    R13,4(,R2)
         ST    R2,8(,R13)
         LR    R13,R2
         MVI   FLAG,X'80'
         TM    FLAG,ON+OFF
         OI    FLAG,ON
         CLI   FLAG,C''''
         MVI   FLAG,C'&&'
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         SR    R15,R15
         BR    R14                  THAT'S ALL
SAVEAREA DS    18F
AREA     DS    CL80
         ORG   AREA
FLAG     DS    X
ON       EQU   X'80'
OFF      EQU   B'01000000'
LEN      EQU   *-AREA
         ORG   ,
TAB      DC    256AL1(*-TAB)
         ORG   TAB+C'A'
         DC    C'a'
         ORG
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   PGM1
```

## hlasm macro definition
```hlasm
         MACRO
&LAB     MOVE  &TO,&FROM,&LEN=
.*
         AIF   (T'&LEN EQ 'O').NOLEN
&LAB     MVC   &TO.(&LEN),&FROM
         AGO   .END
.NOLEN   ANOP
&LAB     MVC   &TO,&FROM
.END     MEND
PGM1     CSECT
PGM1     AMODE 31
PGM1     RMODE ANY
         STM   R14,R12,12(R13)      SAVE THE CALLER'S REGISTERS
         LR    R12,R15
         USING PGM1,R12
         LA    R2,SAVEAREA
         ST    R13,4(,R2)
         ST    R2,8(,R13)
         LR    R13,R2
         MOVE  MSG,TXT,LEN=4
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         SR    R15,R15
         BR    R14                  THAT'S ALL
SAVEAREA DS    18F
MSG      DS    CL4
TXT      DC    C'ABCD'
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   PGM1
```

## hlasm macro with a continued prototype
```hlasm
         MACRO
&LAB     GETIT &A,                  FIRST                              X
               &B=5,               SECOND                              X
               &C=
         LCLA  &I
&I       SETA  K'&A
         MNOTE *,'A IS &A'
         MEXIT
         MEND
X        CSECT
         GETIT 5
         END
```

## hlasm conditional assembly in open code
```hlasm
         GBLC  &SYSTEM
&SYSTEM  SETC  'TEST'
PGM3     CSECT
         AIF   ('&SYSTEM' EQ 'PROD').P
MODE     DC    C'TEST'
         AGO   .E
.P       ANOP
MODE     DC    C'PROD'
.E       ANOP
         END
```

## hlasm dsect from a macro
```hlasm
PGM1     CSECT
PGM1     AMODE 31
PGM1     RMODE ANY
         STM   R14,R12,12(R13)      SAVE THE CALLER'S REGISTERS
         LR    R12,R15
         USING PGM1,R12
         LA    R2,SAVEAREA
         ST    R13,4(,R2)
         ST    R2,8(,R13)
         LR    R13,R2
         L     R1,16
         USING CVT,R1
         MVC   SYS,CVTSNAME
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         SR    R15,R15
         BR    R14                  THAT'S ALL
SAVEAREA DS    18F
SYS      DS    CL8
         CVT   DSECT=YES
         YREGS
         END
```

## hlasm entry and extrn
```hlasm
PGM4     CSECT
         ENTRY SUB1
         EXTRN OTHER,ANOTHER
         WXTRN MAYBE
         USING *,15
         L     1,AOTH
SUB1     DS    0H
         BR    14
AOTH     DC    A(OTHER,ANOTHER,MAYBE)
VC       DC    V(FAR1,FAR2)
         END
```

## hlasm bct loop and condition forms
```hlasm
PGM1     CSECT
PGM1     AMODE 31
PGM1     RMODE ANY
         STM   R14,R12,12(R13)      SAVE THE CALLER'S REGISTERS
         LR    R12,R15
         USING PGM1,R12
         LA    R2,SAVEAREA
         ST    R13,4(,R2)
         ST    R2,8(,R13)
         LR    R13,R2
         LA    R3,10
LOOP     DS    0H
         BC    B'1000',NEXT
         B     *+8
         EX    R3,MOVE
NEXT     BCT   R3,LOOP
         J     DONE
MOVE     MVC   A(0),B
DONE     LTR   R3,R3
         JNZ   LOOP
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         SR    R15,R15
         BR    R14                  THAT'S ALL
SAVEAREA DS    18F
A        DS    CL8
B        DS    CL8
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   PGM1
```

## hlasm names like registers and types
```hlasm
PGM1     CSECT
PGM1     AMODE 31
PGM1     RMODE ANY
         STM   R14,R12,12(R13)      SAVE THE CALLER'S REGISTERS
         LR    R12,R15
         USING PGM1,R12
         LA    R2,SAVEAREA
         ST    R13,4(,R2)
         ST    R2,8(,R13)
         LR    R13,R2
         L     R1,L
         L     R1,C
         ST    R1,X
         CLC   C,X
         LA    R1,K+4
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         SR    R15,R15
         BR    R14                  THAT'S ALL
SAVEAREA DS    18F
L        DC    F'1'
C        DS    F
X        DS    F
K        DS    2F
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   PGM1
```

## hlasm literal with commas and brackets
```hlasm
PGM1     CSECT
PGM1     AMODE 31
PGM1     RMODE ANY
         STM   R14,R12,12(R13)      SAVE THE CALLER'S REGISTERS
         LR    R12,R15
         USING PGM1,R12
         LA    R2,SAVEAREA
         ST    R13,4(,R2)
         ST    R2,8(,R13)
         LR    R13,R2
         CLC   MSG(5),=C'A,(B)'
         MVC   MSG(3),=C')'')'
         MVC   MSG,=C'IT IS (OK'
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         SR    R15,R15
         BR    R14                  THAT'S ALL
SAVEAREA DS    18F
MSG      DS    CL9
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   PGM1
```

## hlasm rsect and loctr
```hlasm
CODE     RSECT
         USING *,15
         LA    1,D1
         BR    14
DATA     LOCTR
D1       DC    F'1'
CODE     LOCTR
DATA     LOCTR
         DC    F'2'
         END   CODE
```

## hlasm titles and prints
```hlasm
PAY      TITLE 'PAYROLL, IT''S ONE'
         PRINT NOGEN
PGM5     CSECT
         EJECT
         SPACE 2
         BR    14
         TITLE 'DATA'
         DC    CL8'&&SYSUID'
         END
```

## hlasm lower case
```hlasm
PGM1     CSECT
PGM1     AMODE 31
PGM1     RMODE ANY
         STM   R14,R12,12(R13)      SAVE THE CALLER'S REGISTERS
         LR    R12,R15
         USING PGM1,R12
         LA    R2,SAVEAREA
         ST    R13,4(,R2)
         ST    R2,8(,R13)
         LR    R13,R2
         MVC   Msg,=c'hello'
         la    r1,msg
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         SR    R15,R15
         BR    R14                  THAT'S ALL
SAVEAREA DS    18F
msg      ds    cl5
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   PGM1
```

## hlasm instream loop with storage macros
```hlasm
PGM1     CSECT
PGM1     AMODE 31
PGM1     RMODE ANY
         STM   R14,R12,12(R13)      SAVE THE CALLER'S REGISTERS
         LR    R12,R15
         USING PGM1,R12
         LA    R2,SAVEAREA
         ST    R13,4(,R2)
         ST    R2,8(,R13)
         LR    R13,R2
         STORAGE OBTAIN,LENGTH=WLEN,ADDR=(R10)
         USING WORK,R10
         XC    WORK(WLEN),WORK
         STORAGE RELEASE,LENGTH=WLEN,ADDR=(R10)
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         SR    R15,R15
         BR    R14                  THAT'S ALL
SAVEAREA DS    18F
WORK     DSECT
WSAVE    DS    18F
WLEN     EQU   *-WORK
PGM1     CSECT
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   PGM1
```

## hlasm type attribute equ
```hlasm
PGM1     CSECT
PGM1     AMODE 31
PGM1     RMODE ANY
         STM   R14,R12,12(R13)      SAVE THE CALLER'S REGISTERS
         LR    R12,R15
         USING PGM1,R12
         LA    R2,SAVEAREA
         ST    R13,4(,R2)
         ST    R2,8(,R13)
         LR    R13,R2
         LA    R1,LEN1
         MVC   MSG(LEN1),TXT
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         SR    R15,R15
         BR    R14                  THAT'S ALL
SAVEAREA DS    18F
TXT      DC    C'ABC'
LEN1     EQU   L'TXT
MSG      DS    CL(L'TXT)
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   PGM1
```

## hlasm move with an edit mask
```hlasm
PGM1     CSECT
PGM1     AMODE 31
PGM1     RMODE ANY
         STM   R14,R12,12(R13)      SAVE THE CALLER'S REGISTERS
         LR    R12,R15
         USING PGM1,R12
         LA    R2,SAVEAREA
         ST    R13,4(,R2)
         ST    R2,8(,R13)
         LR    R13,R2
         MVC   WK(L'MASK),MASK
         ED    WK(L'MASK),NUM
         UNPK  WK(L'WK),NUM(L'NUM)
         OI    WK+L'WK-1,X'F0'
         OI    WK+L'WK-1,C'0'
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         SR    R15,R15
         BR    R14                  THAT'S ALL
SAVEAREA DS    18F
MASK     DC    X'402020202120'
WK       DS    CL6
NUM      DC    P'123'
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   PGM1
```

## hlasm fragment
```hlasm
         L     R1,CVTPTR
         MVC   0(L'X,R1),=C'ABC'
* don't stop,
```

## hlasm csect without end
```hlasm
PGM6     CSECT
         USING *,15
         SR    15,15
         BR    14
```

## hlasm literal continued, column 71 is a blank
```hlasm
PGM1     CSECT
PGM1     AMODE 31
PGM1     RMODE ANY
         STM   R14,R12,12(R13)      SAVE THE CALLER'S REGISTERS
         LR    R12,R15
         USING PGM1,R12
         LA    R2,SAVEAREA
         ST    R13,4(,R2)
         ST    R2,8(,R13)
         LR    R13,R2
         MVC   MSG,=C'THIS IS A LONG TEXT THAT HAS A BLANK IN COLUMN 71X
               AND GOES ON HERE'
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         SR    R15,R15
         BR    R14                  THAT'S ALL
SAVEAREA DS    18F
MSG      DS    CL65
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   PGM1
```

## c variadic
```c
#include <stdarg.h>
#include <stdio.h>
int logit(const char *fmt, ...)
{
    va_list ap;
    va_start(ap, fmt);
    vprintf(fmt, ap);
    va_end(ap);
    return 0;
}
```

## c dots in a string
```c
#include <stdio.h>
int main(void)
{
    printf("Working...\n");
    return 0;
}
```

## c include guards and extern c
```c
#ifndef PAY_H
#define PAY_H
#ifdef __cplusplus
extern "C" {
#endif
int pay(int);
#ifdef __cplusplus
}
#endif
#endif
```

## c macro opens a block
```c
#define BEGIN_CS(l) do { lock(l)
#define END_CS(l) unlock(l); } while (0)
void f(void)
{
    BEGIN_CS(1);
    g();
    END_CS(1);
}
```

## c macro opens a block, commented
```c
#define TRY(rc) if ((rc) == 0) {   /* opens a block */
#define ENDTRY }                   /* closes it */
void f(void)
{
    TRY(a())
      g();
    ENDTRY
    TRY(b())
      h();
    ENDTRY
}
```

## c macro opens only, commented
```c
#define IF_OK(rc) if ((rc) == 0) {   /* closed by the caller */
void f(void)
{
    IF_OK(a())
      g();
    }
    IF_OK(b())
      h();
    }
}
```

## c trigraph brackets
```c
??=include <stdio.h>
int main(void)
??<
    int a??(3??) = ??< 1, 2, 3 ??>;
    printf("%d??/n", a??(0??));
    return a??(1??) ??!??! 0;
??>
```

## c trigraph caret
```c
int x(int a, int b)
{
    return a ??' b;
}
```

## c digraphs
```c
%:include <stdio.h>
int main(void)
<%
    int a<:2:> = <%1, 2%>;
    return a<:0:>;
%>
```

## c strings continued
```c
char *a = "one \
two";
char *b = "it's" " {" "\"}\"";
char *c =
    "x"
    "y";
```

## c characters
```c
char a = '\'';
char b = '"';
char c = '{';
int d = 'ABCD';
char e = '\\';
char f = '\x7d';
char g = '/';
```

## c comments
```c
/* it's { a " comment */
int a; // don't ( stop
int b; /* // */ int c; /* /* */
int d = 4 / 2; /**/
```

## c metal c asm
```c
#pragma prolog(MAIN,"SAVE (14,12)")
int main(void)
{
    int rc = 0;
    __asm(" LA    15,0\n"
          " ST    15,%0\n"
          " MVC   0(4,1),=C'AB{('\n"
          : "=m"(rc)
          : "m"(rc)
          : "r15");
    return rc;
}
```

## c metal c asm on one line
```c
void wto(void)
{
  __asm(" WTO 'IT''S DONE',ROUTCDE=(11)" : : : "r0","r1","r14","r15");
  __asm volatile (" SVC 35");
}
```

## c dataset names
```c
#include <stdio.h>
int main(void)
{
  FILE *f = fopen("//'PAY.DATA(M1)'", "rb,type=record");
  FILE *g = fopen("//DD:SYSIN", "r");
  FILE *h = fopen("DD:OUT", "w"); /* DD */
  if (!f || !g || !h) return 8;
  return 0;
}
```

## c pragmas
```c
#pragma runopts(POSIX(ON),TRAP(ON,SPIE))
#pragma linkage(ASMSUB, OS)
#pragma comment(user, "it's")
#pragma csect(CODE,"PAYC")
extern void ASMSUB(int *);
```

## c error with an apostrophe
```c
#ifndef __MVS__
#error This doesn't build off z/OS (sorry
#endif
int a;
```

## c if else
```c
#if defined(A)
int f(int a) {
#else
int f(void) {
#endif
  return 1;
}
```

## c if zero
```c
#if 0
this isn't code {
#endif
int a;
```

## c define over lines
```c
#define CHECK(x) \
  do { \
    if (!(x)) \
      fail("x isn't so"); \
  } while (0)
void f(int a) { CHECK(a); }
```

## c define of quotes
```c
#define QUOTE '\''
#define DQ '"'
#define OPENB '('
#define SQ "'"
int a = QUOTE;
```

## c define of quotes, commented
```c
#define QUOTE '\''   /* the apostrophe ' */
#define OPENB '('    /* a bracket */
int a = OPENB;
```

## c struct and initialisers
```c
struct __attribute__((packed)) rec { char k[8]; int v[2][3]; };
static const struct rec t[] = { { "A", { {1,2,3}, {4,5,6} } }, { .k = "B", .v = { [1] = { 7 } } } };
```

## c function pointers
```c
int (*tab[3])(int, char *(*)(void));
int (*(*fp)(int))[5];
typedef void (*sig_t2)(int);
```

## c goto and switch
```c
int f(int a)
{
  switch (a) { case '}': return 1; case '"': return 2; default: goto out; }
out:
  return 0;
}
```

## c comment end tricks
```c
int a = 1; /***/ int b = 2; /*/ x */ int c;
int *p; int d = a/ *p; // "
int e; //
```

## c wide and octal
```c
#include <wchar.h>
wchar_t *w = L"it's"; wchar_t c = L'\0'; char o = '\101'; char u[] = u8"{";
```

## c line continuation in comment
```c
int a; // goes on \
 it's still a comment (
int b;
```

## c stringize
```c
#define STR(x) #x
#define CAT(a,b) a ## b
char *s = STR(a(b[c));
char *t = STR(it is);
```

## c system call
```c
#include <stdlib.h>
int main(int argc, char **argv) { if (argc > 1 && argv[1][0] == '-') { return system("tsocmd \"LISTC\""); } return 0; }
```

## hlasm everyday: build a message
```hlasm
BLDMSG   CSECT
         STM   R14,R12,12(R13)      CALLER'S REGISTERS
         LR    R12,R15
         USING BLDMSG,R12
         LA    R11,SAVE
         ST    R13,4(,R11)
         ST    R11,8(,R13)
         LR    R13,R11
         MVC   MSGTXT(L'MSGTXT),=CL40'JOB HAS ENDED'
         MVC   MSGID,=C'PAY001I '   THE ID, WITH A BLANK
         MVI   MSGTXT+L'MSGTXT,C' '
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         XR    R15,R15
         BR    R14
SAVE     DC    18F'0'
MSGID    DS    CL8
MSGTXT   DS    CL40
         DS    C
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   BLDMSG
```

## hlasm everyday: table lookup
```hlasm
LOOKUP   CSECT
         STM   R14,R12,12(R13)      CALLER'S REGISTERS
         LR    R12,R15
         USING LOOKUP,R12
         LA    R11,SAVE
         ST    R13,4(,R11)
         ST    R11,8(,R13)
         LR    R13,R11
         LA    R3,TABLE
         LA    R4,(TABEND-TABLE)/L'TABLE
NEXT     CLC   0(L'KEY,R3),KEY
         BE    HIT
         LA    R3,L'TABLE(,R3)
         BCT   R4,NEXT
         MVC   RESULT,=C'NONE'
         B     DONE
HIT      MVC   RESULT,4(R3)
DONE     DS    0H
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         XR    R15,R15
         BR    R14
SAVE     DC    18F'0'
KEY      DC    C'A002'
RESULT   DS    CL4
TABLE    DC    CL8'A001ONE'
         DC    CL8'A002TWO'
TABEND   EQU   *
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   LOOKUP
```

## hlasm everyday: packed arithmetic
```hlasm
ADDUP    CSECT
         STM   R14,R12,12(R13)      CALLER'S REGISTERS
         LR    R12,R15
         USING ADDUP,R12
         LA    R11,SAVE
         ST    R13,4(,R11)
         ST    R11,8(,R13)
         LR    R13,R11
         PACK  DBL,IN(L'IN)
         AP    TOTAL,DBL
         ZAP   AVG,=PL8'0'
         SRP   TOTAL,64-2,5         ROUND TO WHOLE UNITS
         CP    TOTAL,=P'1000'
         BNH   SMALL
         MVI   FLAG,C'Y'
SMALL    EQU   *
         CVB   R2,DBL
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         XR    R15,R15
         BR    R14
SAVE     DC    18F'0'
DBL      DS    D
TOTAL    DC    PL5'0'
AVG      DS    PL8
IN       DC    CL5'00012'
FLAG     DC    C'N'
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   ADDUP
```

## hlasm everyday: edit a number
```hlasm
EDITNUM  CSECT
         STM   R14,R12,12(R13)      CALLER'S REGISTERS
         LR    R12,R15
         USING EDITNUM,R12
         LA    R11,SAVE
         ST    R13,4(,R11)
         ST    R11,8(,R13)
         LR    R13,R11
         CVD   R2,DBL
         MVC   OUT(L'PATTERN),PATTERN
         ED    OUT(L'PATTERN),DBL+4
         OI    OUT+L'OUT-1,C'0'
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         XR    R15,R15
         BR    R14
SAVE     DC    18F'0'
DBL      DS    D
PATTERN  DC    X'4020202020202120'
OUT      DS    CL(L'PATTERN)
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   EDITNUM
```

## hlasm everyday: translate to upper case
```hlasm
UPPER    CSECT
         STM   R14,R12,12(R13)      CALLER'S REGISTERS
         LR    R12,R15
         USING UPPER,R12
         LA    R11,SAVE
         ST    R13,4(,R11)
         ST    R11,8(,R13)
         LR    R13,R11
         LA    R3,L'TEXT-1
         EX    R3,DOTR
         OC    TEXT,=CL20' '        BLANKS TURN IT TO UPPER CASE
         B     OVER
DOTR     TR    TEXT(0),UPTAB
OVER     DS    0H
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         XR    R15,R15
         BR    R14
SAVE     DC    18F'0'
TEXT     DC    CL20'it''s lower case'
UPTAB    DC    256AL1(*-UPTAB)
         ORG   UPTAB+C'a'
         DC    C'ABCDEFGHI'
         ORG   UPTAB+X'91'
         DC    C'JKLMNOPQR'
         ORG   ,
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   UPPER
```

## hlasm everyday: read a file to its end
```hlasm
READIN   CSECT
         STM   R14,R12,12(R13)      CALLER'S REGISTERS
         LR    R12,R15
         USING READIN,R12
         LA    R11,SAVE
         ST    R13,4(,R11)
         ST    R11,8(,R13)
         LR    R13,R11
         OPEN  (INFILE,INPUT)
LOOP     GET   INFILE,RECORD
         CLI   RECORD,C'*'          DON'T COUNT COMMENTS
         BE    LOOP
         AP    COUNT,=P'1'
         B     LOOP
ATEND    CLOSE (INFILE)
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         XR    R15,R15
         BR    R14
SAVE     DC    18F'0'
COUNT    DC    PL4'0'
RECORD   DS    CL80
INFILE   DCB   DDNAME=INFILE,DSORG=PS,MACRF=GM,                        X
               EODAD=ATEND,RECFM=FB,LRECL=80
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   READIN
```

## hlasm everyday: write lines
```hlasm
WRITEIT  CSECT
         STM   R14,R12,12(R13)      CALLER'S REGISTERS
         LR    R12,R15
         USING WRITEIT,R12
         LA    R11,SAVE
         ST    R13,4(,R11)
         ST    R11,8(,R13)
         LR    R13,R11
         OPEN  (PRINT,(OUTPUT))
         MVC   LINE,=CL133'1PAYROLL REPORT'
         PUT   PRINT,LINE
         MVI   LINE,C' '
         MVC   LINE+1(L'LINE-1),LINE
         PUT   PRINT,LINE
         CLOSE PRINT
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         XR    R15,R15
         BR    R14
SAVE     DC    18F'0'
LINE     DS    CL133
PRINT    DCB   DDNAME=PRINT,        THE REPORT                         X
               DSORG=PS,            IT IS PRINTED                      X
               MACRF=PM,RECFM=FBA,LRECL=133
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   WRITEIT
```

## hlasm everyday: message in two lines
```hlasm
TELLOP   CSECT
         STM   R14,R12,12(R13)      CALLER'S REGISTERS
         LR    R12,R15
         USING TELLOP,R12
         LA    R11,SAVE
         ST    R13,4(,R11)
         ST    R11,8(,R13)
         LR    R13,R11
         WTO   'PAY010I THE MASTER FILE IS EMPTY, NOTHING WAS DONE',   *
               ROUTCDE=(2,11),DESC=(6)
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         XR    R15,R15
         BR    R14
SAVE     DC    18F'0'
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   TELLOP
```

## hlasm everyday: long constant over two lines
```hlasm
TEXTS    CSECT
         USING *,15
         LA    1,LONGTXT
         BR    14
LONGTXT  DC    C'THIS TEXT IS LONGER THAN ONE LINE AND SO IT GOES ON INX
                THE NEXT ONE, IT''S ONE CONSTANT'
         END
```

## hlasm everyday: move a long literal over two lines
```hlasm
MOVELIT  CSECT
         USING *,15
         MVC   TARGET(L'TARGET),=C'A LITERAL THAT DOES NOT FIT INTO ONEX
                LINE, CUT BEFORE A BLANK'
         BR    14
TARGET   DS    CL62
         END   MOVELIT
```

## hlasm everyday: record mapped twice
```hlasm
TWOREC   CSECT
         STM   R14,R12,12(R13)      CALLER'S REGISTERS
         LR    R12,R15
         USING TWOREC,R12
         LA    R11,SAVE
         ST    R13,4(,R11)
         ST    R11,8(,R13)
         LR    R13,R11
         LA    R5,OLDREC
         LA    R6,NEWREC
OLD      USING CUST,R5
NEW      USING CUST,R6
         MVC   NEW.CUSTNO,OLD.CUSTNO
         MVC   NEW.CUSTNAME(L'CUSTNAME),OLD.CUSTNAME
         DROP  OLD,NEW
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         XR    R15,R15
         BR    R14
SAVE     DC    18F'0'
OLDREC   DS    CL28
NEWREC   DS    CL28
CUST     DSECT
CUSTNO   DS    CL8
CUSTNAME DS    CL20
CUSTLEN  EQU   *-CUST
TWOREC   CSECT
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   TWOREC
```

## hlasm everyday: linkage stack
```hlasm
STACKED  CSECT
STACKED  AMODE 31
STACKED  RMODE ANY
         BAKR  14,0                 SAVE EVERYTHING
         LR    12,15
         USING STACKED,12
         L     15,=V(SUBPGM)
         BASR  14,15
         XR    15,15
         PR                        RETURN, REGISTERS COME BACK
         LTORG                      SUBPGM'S ADDRESS, AND MORE
         END
```

## hlasm everyday: flags by name
```hlasm
FLAGS    CSECT
         STM   R14,R12,12(R13)      CALLER'S REGISTERS
         LR    R12,R15
         USING FLAGS,R12
         LA    R11,SAVE
         ST    R13,4(,R11)
         ST    R11,8(,R13)
         LR    R13,R11
         OI    FLAG,OPENED+EMPTY
         NI    FLAG,255-EMPTY
         NI    FLAG,X'FF'-OPENED
         TM    FLAG,OPENED
         BO    ISOPEN
         XI    FLAG,B'00000001'
ISOPEN   DS    0H
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         XR    R15,R15
         BR    R14
SAVE     DC    18F'0'
FLAG     DC    X'00'
OPENED   EQU   X'80'
EMPTY    EQU   X'40'
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   FLAGS
```

## hlasm everyday: call with parameters
```hlasm
CALLER   CSECT
         STM   R14,R12,12(R13)      CALLER'S REGISTERS
         LR    R12,R15
         USING CALLER,R12
         LA    R11,SAVE
         ST    R13,4(,R11)
         ST    R11,8(,R13)
         LR    R13,R11
         LA    R1,PLIST
         L     R15,=V(DATECONV)
         BALR  R14,R15
         LTR   R15,R15
         BNZ   FAILED
         CALL  LOGIT,(DATE,RC),VL
FAILED   ST    R15,RC
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         XR    R15,R15
         BR    R14
SAVE     DC    18F'0'
PLIST    DC    A(DATE,X'80000000'+RC)
DATE     DC    CL8'20261223'
RC       DC    F'0'
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   CALLER
```

## hlasm everyday: relative branches and long constants
```hlasm
RELBR    CSECT
         STMG  14,12,8(13)
         LARL  12,DATA
         USING DATA,12
         LG    3,=FD'5'
AGAIN    AGHI  3,-1
         JNZ   AGAIN
         LG    4,=AD(DATA)
         LLGT  5,=A(DATA)
         LMG   14,12,8(13)
         BR    14
DATA     DS    0D
         DC    FD'1',AD(DATA),XL8'00',4X'FF',2CL3'AB'
         DC    H'-1',E'1.5E3',P'-12.5',Z'7'
         LTORG
         END
```

## hlasm everyday: address constants of all kinds
```hlasm
ADCONS   CSECT
         EXTRN OUTSIDE
         USING *,15
         L     1,ACONS
         BR    14
ACONS    DC    A(ADCONS,ACONS+4,OUTSIDE,*),AL3(ACONS),AL1(LEN)
         DC    S(ACONS),V(FAR,AWAY),VD(FARTHER),Y(LEN)
         DC    AL2(L'NAME,*-ACONS)
NAME     DC    C'NAME'
LEN      EQU   *-NAME
SHAPE    EQU   NAME,L'NAME,C'C'
GREG     EQU   5,,,,GR32
         END   ADCONS
```

## hlasm everyday: subroutine and equ star
```hlasm
SUBS     CSECT
         STM   R14,R12,12(R13)      CALLER'S REGISTERS
         LR    R12,R15
         USING SUBS,R12
         LA    R11,SAVE
         ST    R13,4(,R11)
         ST    R11,8(,R13)
         LR    R13,R11
         BAL   R10,INIT             GO AND SET UP
         BAS   R10,WORK
         B     OUT
INIT     EQU   *
         SLR   R7,R7
         BR    R10
WORK     DS    0H
         LA    R7,1(R7)
         C     R7,=F'100'
         BL    WORK
         BR    R10
OUT      DS    0H
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         XR    R15,R15
         BR    R14
SAVE     DC    18F'0'
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   SUBS
```

## hlasm everyday: storage for a record
```hlasm
GETSTOR  CSECT
         STM   R14,R12,12(R13)      CALLER'S REGISTERS
         LR    R12,R15
         USING GETSTOR,R12
         LA    R11,SAVE
         ST    R13,4(,R11)
         ST    R11,8(,R13)
         LR    R13,R11
         GETMAIN R,LV=RECLEN
         LR    R9,R1
         USING REC,R9
         XC    REC(RECLEN),REC
         MVC   RECID,=C'IT''S'
         DROP  R9
         FREEMAIN R,LV=RECLEN,A=(R9)
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         XR    R15,R15
         BR    R14
SAVE     DC    18F'0'
REC      DSECT
RECID    DS    CL4
RECDATA  DS    XL60
RECLEN   EQU   *-REC
GETSTOR  CSECT
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   GETSTOR
```

## hlasm everyday: long move and compare
```hlasm
LONGMV   CSECT
         STM   R14,R12,12(R13)      CALLER'S REGISTERS
         LR    R12,R15
         USING LONGMV,R12
         LA    R11,SAVE
         ST    R13,4(,R11)
         ST    R11,8(,R13)
         LR    R13,R11
         LA    R2,TO
         LA    R3,L'TO
         LA    R4,FROM
         LA    R5,L'FROM
         ICM   R5,B'1000',=C' '     PAD WITH BLANKS
         MVCL  R2,R4
         CLC   TO(L'FROM),FROM
         BNE   *+4
         L     R13,4(,R13)
         LM    R14,R12,12(R13)
         XR    R15,R15
         BR    R14
SAVE     DC    18F'0'
FROM     DC    C'A(B,C)=''D'''
TO       DS    CL200
R0       EQU   0
R1       EQU   1
R2       EQU   2
R3       EQU   3
R4       EQU   4
R5       EQU   5
R6       EQU   6
R7       EQU   7
R8       EQU   8
R9       EQU   9
R10      EQU   10
R11      EQU   11
R12      EQU   12
R13      EQU   13
R14      EQU   14
R15      EQU   15
         END   LONGMV
```

## hlasm everyday: comments, boxes and titles
```hlasm
***********************************************************************
* PROGRAM: BOXES                                                      *
* IT DOESN'T DO MUCH ... YET, 'QUOTED (OR NOT                         *
***********************************************************************
         TITLE 'BOXES - IT''S A TITLE'
BOXES    CSECT
         PRINT NOGEN
         SR    15,15                RC=0 ... ALWAYS
         BR    14
         EJECT                      THE NEXT PAGE
DOTS     DC    C'WAIT...'
         END   BOXES                THE END, THAT IS ALL
```

## jcl remarks on statements without operands
```jcl
//REMARKS  JOB (ACCT),'REMARKS',CLASS=A
//P1       PROC
//PS1     EXEC PGM=IEFBR14
//P1       PEND    DON'T CHANGE (OLD
//S1      EXEC P1
//CHK      IF (S1.PS1.RC = 0) THEN
//S2      EXEC PGM=IEFBR14
//         ELSE    IT DIDN'T RUN (SEE S1
//S3      EXEC PGM=IEFBR14
//         ENDIF   STEP'S END (1) AND 2)
//S4      EXEC PGM=IEFBR14
```

## rexx groups after a continued THEN, ELSE, WHEN and OTHERWISE
```rexx
/* REXX */
parse arg n
do i = 1 to n
  if i > 4 then,
    do
      say 'too big'
      leave
    end
  else, /* the usual case */
    select
      when i = 1 then,
        do
          say 'first'
        end
      otherwise,
        do
          say i
        end
    end
end
exit 0
```

## c a brace opened under one of two conditions
```c
int check(int a, int b)
{
#ifdef DEBUG
  if (a) {
#endif
#ifndef DEBUG
  if (b) {
#endif
    return 1;
  }
  return 0;
}
```
