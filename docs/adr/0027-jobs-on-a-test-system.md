# ADR-0027: Assemble and disassemble on a test system, in a service of its own

- **Status:** proposed (2026-12-24). The maintainer approved building the job library, off, before the tests by hand
  on a z/OS system. This record and every text a person reads await his acceptance. What exists is
  `src/rosetta/zos_jobs/` and its tests: no service, chart, tool, setting or image entry point uses it.
  Amended the same day, also proposed: the JOB statement is the site's text, results can be read from the spool, a
  disassembled source needs a proof that it is whole (decisions 6 to 10).
- **Context:** An answer with a script says that nothing was assembled. The real messages of a site's own macros exist
  only on z/OS, and a load module can be read only after a disassembly there. Both need a job, and
  [ADR-0003](0003-zowe-mcp-read.md) forbids submitting one.
- **Decision:** A separate service, with a z/OS user of its own, writes a source as a new data set under one prefix, reads it
  back, submits a fixed template and reads what the job left, all over FTP. The read-only bridge keeps its user and its
  verbs, and no setting of it reaches this code.

## What changes of the earlier records

| Sentence | From now on |
|---|---|
| ADR-0003: "No submit, write, console, TSO, SPL, job control or arbitrary command." | Reversed for submit and write, for this service only. Console, TSO, job control and an arbitrary command stay out |
| ADR-0003, rejected: "a flag flip must never widen capability; a new ADR must" | Followed: own record, own service, own user |
| [ADR-0012](0012-zos-dataset-read-pilot.md) G3: "Nothing is written or submitted" | Stays true of the bridge and its user, and is no longer true of the product |
| ADR-0012 D4: the ID "cannot submit jobs or write over FTP" | Stays for the read-only user |
| [ADR-0017](0017-tool-directed-research.md) D3: "A fifth source is a new decision record." | Not decided here: no tool offers this yet |

## Decisions

1. **Access on z/OS is the security product's to decide, by the service user's profile, and never ours.** The
   caller may name any library; the configured macro libraries are only what an assembly gets without one. A
   source that lands on another volume than the configured one, or on one with a hint such as "shared with another
   system", is reported with a note and runs. So does a source with `SETAF` or `SETCF`, which call a program while
   the source is assembled. The prefix is the address this service writes to, not a fence.
2. **What this code does hold,** because it is not access:
   - JCL comes only from template files and the site's JOB statement. A value goes in only in the form of its name, no line passes column 71, and
     source text and module names stay in a data set. `COPYRIGHTOK` is refused in a template.
   - A source is sent whole or not at all: 80 characters a line, only characters of the code page, read back and
     compared before the submit.
   - One submit for an id. Without a confirmation the job is looked for and never sent again, and the report says that it is
     not known whether it ran. From the submit on, every way out of the call gives the caller the id.
   - Only the finished record or JES says that a job ended: a cancelled job can leave a listing. Only an output read to its own end
     says something of the program; a read that ended early, for whatever reason, is told as a result not read. A listing
     that stops before its return code, with empty messages, is never told as "no statement flagged".
   - A sentence a person reads states what was seen, and a cause only where it was seen too.
   - The session reads and stores data sets only while the server has confirmed `FILETYPE=SEQ`: in `FILETYPE=JES` a
     read of a data set can submit it. There it sends the one submit, and otherwise only the number of a job of its own.
   - One process holds one user. A refused logon, or two in a row without an answer, stops every logon of that user, on
     every system, until an operator acts.
   - Sizes, times and counts: 3400 lines, one job at a time for a system, 20 kept jobs, a day of keeping, 30 minutes until a job
     is called lost. Only data sets of this service's own name form are deleted.
3. **No list of jobs is kept.** An id holds the time it was made and whether the job assembles or disassembles, the data set names hold the day, and the job's last step writes a
   finished record. An id alone finds a job after a restart. The age of a job, on which the deletion after a day and "lost" rest, is
   counted by this service's own clock, so a clock that is wrong deletes too early or too late.
4. **A message names the user's line only when the assembler does,** by the record number of `ASMA435I`. A record of a macro is
   named as the macro's.
5. **Several systems: open.** Each system has its own parameter object and they can share a user; how many users, services and
   prefixes a site with several test systems gets is not decided here.
6. **The JOB statement is the site's own text,** one for each system, with a place for the job's name (`@JOB@`) and one for the id
   (`@ID@`). Behind it may stand the JES3 statements that say something of the job as a whole: `MAIN`, `FORMAT`, `NET`, `NETACCT`
   and `OPERATOR`. Checked is only the form: one JOB statement, both places once and in it, a `MSGCLASS`, which no JES3 statement
   can name, columns and continuation; an error names the line. Values are not judged, also not one that stands in both places.
   Refused are steps and other JCL, JES2 statements, operator commands, and the JES3 statements that bring data (`DATASET`),
   replace the job's processing (`PROCESS`) or need a second job (`ROUTE`). The model neither sees nor sets any of it.
   `templates/job-statement.example` says what is recommended and why.
7. **Results come from data sets, or, chosen for a system, from the spool.** On the spool:
   - Every `SYSOUT` is `*`, so `MSGCLASS` of the JOB statement is the one place for the output class.
   - The job is asked for by the number of the submit's reply only. That number is kept as the last qualifier of a small data set, so
     that an id finds it after a restart. Before anything is shown or deleted, the job's name must be the service's and the
     job's own JCL on the spool must name the id.
   - The job's log is read too: it gives each step's return code or abnormal end, a cancel, and a JCL error.
   - What the job was for is known from its id and never read from its JCL there, which `MSGLEVEL` can cut to the JOB statement.
   - An output that the job's kind makes and that is not there to read is told as not visible, never as a fault of the source or the
     program. That it can have been printed or deleted is said only where the log shows the return code of the step that writes it.
   - A job that ended without visible output is told as exactly that, with the output class as the place to look. The
     finished record is still written as a data set, because it is what shows this.
   - Output is deleted once its outcome was told without a reservation and every part that this kind of job makes was given to its
     last line (listing and messages, or source and listing), or after a day. A missing part keeps all of it, and so does a restart
     of the service, which no longer knows what was given. It is only ever deleted for a job that ended: for one that has not, the
     same command is a cancel. A refused delete is said once and stops nothing.
8. **A disassembled source counts as whole only after return code 0 of the disassembler:** in data sets a step that runs only then
   leaves a mark, on the spool the log says it. Without it the report says that the source may be incomplete.
9. **A job that the system starts again after a failure ends as one that ran once.** Its data sets exist by then, so its first step
   deletes them. Of two outputs with one name on the spool, and of two messages about one step, the later one counts.
10. **Two calls for the operator:** the finished JCL without sending anything, and a self-test. It creates, reads and
    deletes one data set under the prefix, then sends a job which copies one line, and reports each stage by itself: so a right that
    is missing under the prefix shows before any job is sent. How the server refuses a name whose first qualifier has no catalog of
    its own is not in the manuals at hand; the test names that as a possible cause. Every data set that the service or its jobs create
    or delete lies under the prefix, which may have several qualifiers; one such path is all that the service's user needs to write to.
    It also remarks on two values of the JOB statement that are the site's to choose and cost something here: a job log without return
    codes, and `COND=`, which can end a job before its last step.

## What rests on the site's profile alone

Nothing in this code prevents these. If the profile permits one, it can happen:

- a submit to, or a run on, another system than the test system (the site's JOB statement can name one with `SYSTEM=`, and JES
  obeys or not);
- a write or delete outside the prefix by a job's program or by a fault of ours;
- a read or write on a disk that is shared with another system;
- a read of a library whose content the asker may not see: z/OS sees only the service's user, not the person;
- what a program called with `SETAF` or `SETCF` does.

For the person who writes the profile, each line to be tested by hand until the refusal is seen:

- FTP logon only, from the service's address only; no TSO, no console, no operator command by any route.
- Submit only on the test system, only as itself, with the service's job names. Three ways lead to a submit: a store in `FILETYPE=JES`,
  a read of a data set there while `JESGETBYDSN` is off, and a job that submits another.
- Create, read, write and delete under the prefix; read for the libraries the site chooses; nothing else, also not what every user may
  otherwise read or write, by catalog or by volume.
- With results from the spool: list, read and delete the output of its own jobs, and of no others.
- Nothing under the prefix is ever in a link list, an APF list, a procedure library or the input of another job.
- An identity in z/OS UNIX without rights: some directories are often writable for all.
- How many refused reads, not only refused logons, suspend the user.

## What only a z/OS system can show

The tests run against a stand-in FTP server written from the documented replies. Not shown by them: that JES accepts the
templates; the wording of a submit's reply, of a full disk and of a data set in use; that the server confirms every setting
that is required; that the server's translation puts the right EBCDIC code points on disk (a wrong page reads back the same);
whether storage rules keep the volume; whether `ASMA435I` stands in a listing with carriage control as the guide prints it;
and what a job does that ends abnormally. With results from the spool also: whether the server shows a job of its own output
class at all (JCL Reference, DD statement, `HOLD`, note 3: JES3 does not let FTP select held output), how it answers for a job
it does not show, and the exact form of the messages in the log. The self-test is there to find the first two.

## Rejected

- **Source as in-stream data.** A line that starts with `/*` or `//` can end the input, and a broken connection can leave half a job.
- **Submitting again after a lost reply.** The first job may run.
- **The spool as the only route.** It needs one more right and an output class that nothing empties, and a held class can be
  invisible to FTP. So data sets stay the default, and there a job's own log is not read: the report says where to look.
- **A write or submit switch on the bridge.** See ADR-0003.
- **Lists of permitted libraries here.** Two places that decide would conflict; decision 1.
- **C as a third template.** It needs records of variable length and a rule for `#include`: more than a template.
