//LIB      EXEC PGM=IEBGENER,TIME=(0,5),
//             COND=((0,NE,OWN),(0,NE,WHERE))
//SYSPRINT DD DUMMY
//SYSIN    DD DUMMY
//SYSUT2   DD DSN=&&LIB(JAVA),DISP=(NEW,PASS),UNIT=SYSALLDA,
//             SPACE=(TRK,(1,1,1)),RECFM=FB,LRECL=80
//SYSUT1   DD *
PARSE ARG A
HERE = '[]^|!'
UNIX = 'ADBD5F4F5A'X
OUT.0 = 1
OUT.1 = 'ROSETTA ACCESS'
SAID.0 = 0
R = 8
IF SYSCALLS('ON') \= 8 THEN DO
  CALL SYSCALLS 'OFF'
  OUT.0 = 0
  ENV.0 = 2
  ENV.1 = 'PATH=/bin:/usr/bin'
  ENV.2 = 'A='TRANSLATE(A, UNIX, HERE)
  'EXECIO * DISKR SH (STEM SH. FINIS'
  'EXECIO * DISKR IN (STEM IN. FINIS'
  T = ''
  DO N = 1 TO SH.0
    T = T''STRIP(TRANSLATE(SH.N, UNIX, HERE), 'T')'15'X
  END
  DO N = 1 TO IN.0
    IN.N = STRIP(TRANSLATE(IN.N, UNIX, HERE), 'T')
  END
  R = BPXWUNIX(T, 'IN.', 'OUT.', 'SAID.', 'ENV.')
  DO N = 1 TO OUT.0
    OUT.N = TRANSLATE(OUT.N, HERE, UNIX)
  END
  DO N = 1 TO SAID.0
    SAID.N = TRANSLATE(SAID.N, HERE, UNIX)
  END
END
'EXECIO' OUT.0 'DISKW OUT (STEM OUT. OPEN FINIS'
'EXECIO' SAID.0 'DISKW SAID (STEM SAID. OPEN FINIS'
EXIT R
/*
//JAVAC    EXEC PGM=IRXJCL,REGION=0M,TIME=(1,0),PARM='JAVA',
//             COND=((0,NE,OWN),(0,NE,WHERE),(0,NE,LIB))
//SYSEXEC  DD DSN=&&LIB,DISP=(OLD,PASS)
//SYSTSPRT DD SYSOUT=*
//SYSTSIN  DD DUMMY
//IN       DD DISP=SHR,DSN=@WORK@.@ID@.SRC
//OUT      DD DSN=@WORK@.@ID@.LISTING,
//             DISP=(NEW,CATLG,DELETE),UNIT=3390,VOL=SER=@VOL@,
//             SPACE=(TRK,(5,5)),RECFM=FB,LRECL=133
//SAID     DD SYSOUT=*,RECFM=FB,LRECL=133
//SH       DD *
D=@JAVA_DIRECTORY@
J=@JAVA_SDK@/bin
C=@START@
umask 077
{ ulimit -t 60; ulimit -c 0; } 2>/dev/null
cd $D && rm -rf rosetta.@ID@ && mkdir rosetta.@ID@ &&
cd rosetta.@ID@ || { echo ROSETTA DIRECTORY; exit 8; }
find ../rosetta.J??????? -prune -type d -mtime +1 \
  -exec rm -rf {} \; 2>/dev/null
if $J/java -Xmx128m -Xdump:none -Xshareclasses:none -version &&
  test -x $J/javac
then
  cat >$C.java
  $J/javac -J-Xmx128m -J-Xdump:none -J-Xshareclasses:none \
    -J-Dfile.encoding=IBM-1047 -encoding IBM-1047 -proc:none \
    $C.java >said 2>&1 && exit 0
  fold -bw 133 said | head -n 999
else
  echo ROSETTA SDK
fi
cd $D
rm -rf rosetta.@ID@
exit 8
/*
@BEGUN@
@GO@
//SYSEXEC  DD DSN=&&LIB,DISP=(OLD,DELETE)
//SYSTSPRT DD SYSOUT=*
//SYSTSIN  DD DUMMY
//SAID     DD DISP=OLD,DSN=@WORK@.@ID@.SAID
//SH       DD *
D=@JAVA_DIRECTORY@
J=@JAVA_SDK@/bin
C=@START@
export DATA_SETS=@WORK@.@ID@
umask 077
{ ulimit -t 30; ulimit -f 4096; ulimit -c 0; } 2>/dev/null
cd $D/rosetta.@ID@ || exit 1
set -f
exec 3<&0
( exec $J/java -Xmx128m -Xdump:none -Xshareclasses:none \
    -Dfile.encoding=IBM-1047 -Dstdout.encoding=IBM-1047 \
    -Dstderr.encoding=IBM-1047 -Djava.io.tmpdir=. \
    $C $A <&3 3<&- >out 2>err ) &
P=$!
( N=0
  while test $N -lt 24; do sleep 5; N=$((N+1)); done
  kill -s KILL $P ) 3<&- </dev/null >/dev/null 2>&1 &
W=$!
wait $P 2>/dev/null
R=$?
kill $W 2>/dev/null
test $R -gt 128 && S=$(kill -l $R 2>/dev/null) &&
echo "Exit status $R, as after the signal $S." >&2
fold -bw 133 out | head -n 2001
fold -bw 133 err | head -n 99 >&2
cd $D
rm -rf rosetta.@ID@
exit $R
/*
