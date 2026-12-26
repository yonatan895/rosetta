//GO       EXEC PGM=@PGM@,REGION=@REGION@,TIME=(0,30),
//             COND=((0,NE,OWN),(0,NE,WHERE),(0,NE,OUT0),(0,NE,SAID0),
//             @FAILED@,
//             (0,NE,BEGUN)),
//             PARM='@PARM@'
//IN       DD DISP=SHR,DSN=@WORK@.@ID@.IN
//OUT      DD DISP=OLD,DSN=@WORK@.@ID@.OUT
//PATH     DD *
@WORK@.@ID@
/*
