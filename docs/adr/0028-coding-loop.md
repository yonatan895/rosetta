# ADR-0028: A program is written, run and corrected against agreed tests

- **Status:** accepted by the maintainer, with the prompts and every text that a person reads: REXX and HLASM on 2026-12-25; JCL, CLIST
  and programs over z/OSMF on 2026-12-26. The first stage is one test system, tests that the user confirms, off by default, the site's
  model key with a limit for each user. Built and off: without `programs` in the `jobs` block of a system nothing loads `src/rosetta/coding_loop/` there, and every
  rendered object, prompt and answer is as before. No real z/OS system has run it.
- **Context:** An answer with a program says that nothing was run. A model corrects a program well from a precise finding, and
  only a run on z/OS gives one. [ADR-0027](0027-jobs-on-a-test-system.md) gives jobs on a test system for fixed templates.
- **Decision:** A person agrees to tests. Then code, not the model, asks for a program, runs it once for each test, compares, returns the
  finding and ends by counted limits. The model gives text and nothing else.

## What changes of the earlier records

| Sentence | From now on |
|---|---|
| ADR-0027: "Console, TSO, job control and an arbitrary command stay out" | Reversed for this loop: a program that the model wrote runs in a batch job, also in batch TSO/E, with every right of the job's user. Still no console, no TSO session, and no tool with which the model reaches any of it |
| ADR-0027, decision 2: "source text and module names stay in a data set" | Followed. The JCL also gets the agreed argument, whose form is checked |
| [ADR-0012](0012-zos-dataset-read-pilot.md#amendment-proposed-2026-12-24-several-zos-systems), D4: "each rule admits its own host only" | A connector with programs also reaches the model gateway, by one address or a list of at most four, and has a claim for their store |

## Decisions

1. **The user's yes is bound to what was shown.** A task holds the request, the tests and the limits as one text. The yes names the
   first 12 digits of its checksum, which stand under the text; another word is no yes. Triggers of the database refuse any later change of that text, of the owner, of a program, of what a run left and of the fact
   that it was sent; the worker compares the checksum again at each step. Other tests are another task.

   Tests that cannot tell a right program from one that does nothing or always writes the same are refused, by their content and before
   the model is asked:
   - a shown test must expect an output;
   - the tests must not all expect one result;
   - a held-back test must not have the input and the argument of a shown one, and at least one held-back result must
     differ from every shown one.

   Then the comparison itself is put to a program that writes nothing and to those that always write what one shown test
   expects. If one of them would pass, there is no agreement.
2. **At least one test is held back.** The prompt says how many there are. Of a failed one it says that it failed and whether the program
   ended abnormally: no name, input, output, return code or message. The agreed output of every test stays in this store and never stands on z/OS.
   The model reads the whole request, so no test may stand in it. In doubt code refuses: a request with a line that looks like one of a
   test, or that says "held back"; tests with a line that it cannot read; and a held-back test whose input and result the request gives.
   The answer says which line or test to change, and nothing is passed on.
3. **One prompt a round, no conversation:** the request, the shown tests, the last program, the last finding. One exception (2026-12-29): where the server cut an answer at the
   length limit, the prompts for that version hold what the model had thought by then, and it goes on from there. With the same limit a fresh start was cut again.
4. **Code ends the loop.** 6 versions, 40 jobs, 8 model calls, 30 minutes; the same finding twice, the same program again, or two
   versions no better than the best before; two answers in a row without a usable program. What the model says of its
   own success is not read.
   - An answer that the server cut before its program was whole says nothing of what the model can write, so it is no answer without a program
     (2026-12-29). Two of them for one version end the task too, and the user is told which setting gives more room.
   - The best version is the one with the most tests passed in the agreed order, then the one that came further in the
     next test, then the later one.
   - What a version passed is read from the stored evidence each time: by the loop, and for the sentence at the end.
   - Evidence that is there is judged before a stop or a limit ends the task, so a program that passed is told as one.
5. **An act is a row before it is done.** A model call counts before it is made. A run is marked as sent before the submit and is never
   sent again. A run without evidence is always looked for first, also when the worker comes back after the task's
   time or the user said stop. Only a look after that time that finds no end, three failed attempts to look, or a refused logon make the task
   "not known", with the id and the job number to look for.
6. **A finished run is known by what the job's other steps wrote,** each line with a random number of that run. The first
   steps make a data set that must be new, so a job that the system starts again ends before the program. A record that is missing beside
   others, doubled or different makes the run "not known", never a pass.
   - With data sets the program's return code comes from which of the later steps ran.
   - On the spool it is the one in the job's log, and of a program of several steps the highest, those of its procedures
     included, also when two of them have one name or one has none. A program can write such a line there too. In the
     job log MVS puts a sign before it, and in the file of the system's messages the system's own line comes after it.
     So the system must write its own (decision 9).
   - If there are no codes all the same, or if the log is longer than 2 MiB or cannot be read, the run is "not known",
     and the texts name that. The same holds after an operator's cancel.
   - If a row in the list of the job's files cannot be read or lacks its step, or the server cut the list, the run is "not
     known" too: an output that is not found there would pass for an empty one.
   - A program that used up the time of the whole job ended abnormally.
   - If only the mark of the program's start is missing, the task ends with the words that there is no sign of that
     start.
   - A file of the program's own that cannot be read costs its lines in the finding, and no more.

   Decisions 6 and 7 are two proofs, for a connection that states no return code of a step. The loop, the store and the
   comparison know neither them nor the connection: they get what a run left as one record. A connection that states return codes
   gets its own proof and its own steps around the program.

   Each proof owes five things: the job's end was seen, the job is this run's, the agreed system had it, program and
   input are unchanged, and the output was read to its end or to the agreed limit. After an abnormal end the output may
   be missing, because nothing passes then. One test puts all of them to it, with every language. Each proof owes a
   sixth (proposed 2026-12-26): where the system can refuse a part of a program and go on, all that it said was read, or no test passes.
7. **Data sets or spool, as ADR-0027 has them.** On the spool a file counts only under the step that wrote it, and the program under
   test runs in steps of its own only, so it cannot write the record. It also cannot change a finished output, only delete it. The spool is therefore the safer
   of the two; data sets need no further right.
8. **One loop for every language, and a record for each.** The record says what differs: the steps that make a program ready and start it,
   what is wrong with a text for certain, what the system said against a program or a part of it, what it lacks for the language, what a job
   left that says where and why a program ended, and what the model is told. The loop, the job around the program, the proofs, the limits and
   the texts name no language, so what is corrected there is right for all.

   A record comes from a module (HLASM, JCL and Java need code) or a file (the others; proposed 2026-12-26). A
   site describes a language of its own, or what differs in one of ours, in its systems file, trusted as before. The description has no part
   in the proofs, the held-back test, the limits or the steps around the program. Nothing is agreed to, written or run in that language before
   its self-test has passed with the description, whose checksum the store keeps. What the site describes replaces ours in later releases
   too, and changes of our code close nothing. At most seven steps make a program ready, none calls a procedure, and each language takes a
   test's argument.

   The record also says how the form of an answer is put right before it becomes a version (proposed 2026-12-26), as far as it can be read
   in one way: [columns, marks, labels and long lines](../agent.md#script-check). It costs no model call, and the repaired text is the
   program that is stored, run and shown to the model. From JCL also go a JOB statement that says nothing of a step, with a `//*MAIN` behind it
   that only names a system, a `//` at the end and empty lines between statements: the job around the program has the first two, would end at
   the third, and reads the others as data.

   The site names the languages of each system, and a release adds none by itself. An order names one too, and it is a part of what the
   user agrees to. A program that the system refuses, because it does not assemble for example, is a finding with the system's messages.
   It costs a version, as any other does. Settings that a language needs, such as Java's paths, stand in one table (`PATHS`).

   In REXX `IRXJCL` runs a program, `IKJEFT1B` one that needs TSO/E. Fixed code decides from the program's text: `ADDRESS TSO`, or a call of
   an external function that exists only in TSO/E. The model influences this only by what it writes. A wrong choice fails a test and
   gives no right, because both run as the same user.

   In HLASM (accepted 2026-12-25) the assembler and the binder make a program ready, and a third step starts it from a library that lasts as
   long as the job. The finding on a refused program holds the errors of the step that failed, each with the program's own line where it is
   known; for one inside a macro that is the line that called it. After an abnormal end the system's dump is a data set of the run, with
   results on the spool too. From its head come the code, which nothing else tells with data sets, and the statement that failed.

   In JCL (accepted 2026-12-26) a program is steps that stand between those of the job, so its end can be proven from the log only. Refused
   before any job is what would end the job around it, change it or hide its end: a JOB, JOBLIB, JCLLIB, INCLUDE or JES statement, a line with
   `//` alone, data or an `IF` without an end, and a step without a name of its own. No rule names a program, a data set or a library.
   What the system says against a statement, before the job or at a step, is a finding with the program's own line. A data set that is
   not there is such a case.

   In CLIST (accepted 2026-12-26) `IKJEFT01` runs a program: other forms of batch TSO/E hide its return code. TSO/E goes on behind most of
   what it does not take, and a faulty program can end with 0. So its messages are read, by their numbers: no test passes with one on an
   unknown command or a faulty statement. The job asks for the numbers, and the self-test tries a fault. What a program hides is not
   seen. A line of its own that begins with such a number looks like a message and fails the test too: the finding says so. Refused before a
   job: `REXX` in the first line, a statement beyond column 72, `PROFILE NOMSGID`, such a `WRITE`.

   In COBOL (proposed 2026-12-25) the compiler and the binder make a program ready, as in HLASM. Severity E refuses it: the compiler then
   changed or left out something, so what ran would not be what one reads. The messages of the step that failed stand under the program's
   own lines. While the program runs, those of Language Environment go to a data set of their own, apart from what it displays. After an
   abnormal end they give the reason and the line; the code U4038 alone gives neither. The compiler's release is not asked for: only what
   releases 4 and 6 share is used. Its file names the binder's libraries: the binder does not look in the link list.

   In C (proposed 2026-12-26) the compiler reads all 80 columns as C99. By itself it leaves out what stands behind column 72 and says nothing,
   so what ran would not be what one reads. An error refuses a program, and so does the warning on a function that nothing declares: C takes
   its result for an `int`, and the program goes on with a wrong one.

   The file of a language can name a listing of its compiler (proposed 2026-12-26). That of C shows the source and the instructions made of it,
   for users who want to compare. It is read once for each version and kept with the task. No test depends on it, so one that cannot be read
   is only logged.

   In Java (proposed 2026-12-25) `javac` compiles a program in a z/OS UNIX directory of its run, and the next step starts it. A REXX exec
   of ours gives both to the shell with `BPXWUNIX`. `BPXBATCH` returns an exit status times 256 and does not say that a user has no access
   to z/OS UNIX; the JZOS launcher needs a load module of the SDK's level. Missing access, directory or SDK end the task and count against
   no version. The exec puts the characters that differ between code pages where Java has them. The shell limits processor time and files,
   and ends a program that waits. The run deletes its directory; a later run deletes what a cancelled job left.
9. **The JOB statement is the site's text** as in ADR-0027, and the same one. `COND` on it is refused: a return code would end the
   job before the result is written down. It must hold `//*MAIN FAILURE=CANCEL`, and with results on the spool `MSGLEVEL=(1,1)`, or the
   configuration is refused. JES3 obeys the first. JES2 takes it for a comment, and the job's class decides there; decision 6 holds under both.

   It is the site's word to its system and no part of what a user agrees to (decision 1): one that is changed after the yes, to another class
   or user for example, holds for every run sent from then on, and no text says so.

   A statement that names no system is not refused, but the deployment says so, and the job finds out for itself where it is: before
   anything else a small exec of ours compares the system's own name with `sysname`. That setting is required, because the name of an entry in
   the systems file is the site's word and need not be the system's own.

   On another system the program is not started. The job writes there the line that names the system, with data sets
   also the one that marks the job's end, and no more. The task then ends with both names. If that cannot be read from
   the agreed system, the run is "not known" (decision 5). A comparison after the run would come too late.
10. **One user is enough.** It reads what the site lets it read and writes under one path. The programs may run as another user
    than the one that submits, if the JOB statement names one; nothing here needs or checks that.
11. **A run's data sets stand under `<prefix>.<id>`,** and the program learns that name from a DD, in JCL from a symbol. Once the run's evidence is stored they
    are deleted: the program and the input first, so that a job that still waits or is started again finds nothing to run, and the rest
    when neither is left or the job is known to have ended.
    - Only paths of ids in the store are deleted. A task at work touches only what its own runs left.
    - What ended tasks left is looked after between tasks, each minute while a job may still go on, and by the daily
      cleaning. Each run has a session of its own there (proposed 2026-12-26), because after a refusal a session deletes
      nothing more: one that may not be deleted keeps only those of the same run behind it ([ADR-0012](0012-zos-dataset-read-pilot.md#amendment-proposed-2026-12-22-tool-groups-and-no-name-lists)).
    - On the spool the job's output is deleted too, but not that of a run that is "not known" or whose program was not
      started: its log can say why. That is tried once: an output whose deletion is refused, or during which the
      connection breaks, stays until JES deletes it by its own rules.
12. **Nothing that one task leaves or does changes another one:** not what is told of it, not how it goes on, not whether it may start.
    There are two exceptions and one wait.
    - The first exception: data sets whose deletion was tried after their run had ended, and failed. When 5 tasks have left such, no new one
      starts, and the refusal names the data sets. They are named in the log and in their task's sentence, and after 24 hours an operator
      is asked for.
    - The second exception: two tasks that hold back the same input, with at least one line. While a run of the one with that input
      may still have data sets on the system, the other one's finding does not say what its program wrote, because the program could
      have read the input there.
      - Its user and the model read instead: "What the program wrote is not shown, because input of a test that is held
        back may still be on the system." They are still told which test failed, how it failed and what was agreed. The
        model has less to correct the program with, so the task can end differently.
      - This lasts until all data sets of that run are deleted: about a minute after its job has ended, or, if one
        cannot be deleted, until an operator deletes it.
      - An input without a line holds nothing back and has no such effect; one blank line is a line.
    - The wait: there is one worker, so tasks run one after another. A run that may still go on and holds something keeps the place of its
      own ended task, so only its user waits for it.
    - What a program wrote is left out of the finding while an input that is held back in this task may still be on the system, from a run
      of this task or of another one with the same held-back input, or while a run of this task may have left an argument that is held back.
      Whether two versions had the same fault is decided from the whole fault, which is never told.
13. **No limit of ours on names, libraries or commands in a program.** The security product decides. A refused access is a finding
    like any other. The prompt gives hints.
14. **Compared are the return code and every record of OUT,** without blanks at its end. One of more than 133 characters is cut there and
    ends with `…`, so it never passes. Columns that the user named as not compared are blanked on both sides, and the test shows them. What
    is written with `SAY` is not compared. The return codes that a test can agree on are 0, 4, 8, 12, 16 and 20.
15. **A proposal is its owner's, and from the yes on the task is the group's,** as a job is (ADR-0027, decision 11): who may order programs
    on a system sees every task there with its result, and may stop or delete it. The proposal says so.
    - Only the owner agrees, and the limit of a day is each owner's: a task that was deleted still counts.
    - The proposal shows its owner the test that is held back, because the yes is bound to all that was shown. From then
      until the end nobody is shown it, its owner included.
    - A task at work is not deleted, nor one that may still have something on the system, which only its rows name.
    - While a run lasts its data sets stand on the system, and who may read there with the same connector can read them,
      input that is held back too.
    - One worker holds the store. Its clock never goes back.
    - Tasks are deleted 30 days after their last act, but not while something of theirs may be left on the system.
16. **The loop runs in the job service of its test system,** the [connector](0027-jobs-on-a-test-system.md), as one thread beside that
    service's own work.
    - That process has the only password of the system's user, the count of its refused logons and its limit of sessions. A second process
      would need the password too and would count apart.
    - The store is one file on a claim of that pod. There is one replica, replaced and never doubled, and the lock of decision 15 as well.
      A pod that is killed at any step goes on from the store.
    - The model is the one that answers in the chat, called by the same settings through the same gateway, with a key of this work's own.
      The connector may reach the gateway's address too, on the gateway's port. Where its URL has a host name the operator sets the address,
      or a list of at most four, because a network rule takes no names. What is sent there is the prompt of decision 3.
    - A fault of the store, the model or the loop ends no read and no job. It is logged by its kind and place, and the work is tried again.
    - Two costs stay. A run that is waited for keeps one session, so a system with one session cannot have this. A pod whose claim is not
      there does not start, reads included.
17. **The chat orders, and holds nothing.** Code reads fixed orders from the user's newest message, as in ADR-0027: propose, agree,
    status, result, stop, delete.
    - From the yes on a program is everybody's (decision 15), so the status is that of the user's own programs or of
      all, and result, stop and delete take the code of any; without a code they mean the user's own.
    - The connector answers each from its store at once, so each can be sent twice and does nothing twice.
    - If a proposal has no tests, the agent asks the chat's model for some, twice at most, and puts them to the same
      checks as a person's. The answer says who wrote them. The user agrees to them as to their own.

## What is promised, and what is not

Promised, whatever a program does:

- no run is sent twice by this code;
- the agreed tests and stored evidence are not on z/OS, so no program changes them;
- "passes" means that for each agreed test an output with the agreed content was read from the data set or the spool file of that
  test's own run.

"Passes" does not say that a program is right, or that it did nothing else.

**With one user for everything, a program under test has all the rights of the service.** This is given up:

- It can change its own source, input or output. Changed source or input is seen and fails the test. The input is written new for each run.
- It can delete or change what other runs, and other services with the same prefix, keep there. The run it hits fails or ends as "not known". A
  prefix for this loop alone keeps the assembly service's sources out of its reach by accident, not by right.
- It can submit jobs, and in Java start processes. They run on after the task, and this code neither counts nor ends them.
- It can copy the input of a held-back test to a place that this code does not know. A later program that prints it in a shown test would
  bring it to the model. The agreed output is not there to be copied.
- Whoever has the random number can write a finished record. It stands in the job's own input, which a user may be able to read on the
  spool. With results from data sets, a program or a second job of that user could so hide an abnormal end or a wrong
  return code. It cannot hide a wrong output, because it does not know the agreed one. With results from the spool it can write neither the record nor the system's own line in the log.
- A second job of that user could also write an output for a later run whose name it learns. That needs a job that waits for it.

With another user for the programs, one that cannot write the service's data sets or read its spool output, most of these end. It costs
the site a second user and a right to submit for it.

## What rests on the site's profile alone

Everything a program may read, write, delete, submit or command. ADR-0027 lists what to check. Added by this loop: the user's programs
are not known beforehand, so the profile is the only fence. Processor time and output are limited for each step by the job, the time of a
program in JCL by `TIME` of the JOB statement alone; storage under the prefix and in the directory for Java, and what further jobs use,
by the site.

## What only a z/OS system can show

The tests run the JCL in a stand-in that follows the JCL Reference. Not shown by them: that JES and SMS let a later step find a data set
made earlier in the same job; the return code of `IKJEFT1B` after a syntax error; what `EXECIO` does at a full data set; the end of
file of a data set that no step wrote; that `MVSVAR('SYSNAME')` gives the system's own name in `IRXJCL`; the sign before what a program
writes into the job's log; the forms of the assembler's listing, the binder's messages, a dump, the lists of a job's files and statements
with their messages, which the tests take from IBM's books; and the points that ADR-0027 names.

Nor do they show whether `STMT n` in a message of TSO/E counts the lines of a CLIST, as a finding takes it, or its statements.

Not shown either: that the messages of the COBOL compiler and of Language Environment have the form of the books and name the line in every
release, and that what a program displayed just before an abnormal end is kept.

For C also: how a message of the compiler names a source that is a data set, how Language Environment names a function in it, and whether the
binder shortens a name of more than 16 characters in a message, as it does in its reports. IBM's books do not show these.

For Java also: that `SYSCALLS` and `BPXWUNIX` work in `IRXJCL`, and what the shell of z/OS and IBM's SDK make of the texts that ran on Linux only.

## Rejected

- **A tool with which the model submits.** It would decide what runs, how often and when it is done. Counting, and "never again after a
  lost reply", would rest on its obedience.
- **A loop for each language.** A fault of the job or of a proof would be corrected in one and stay in the others.
- **A list of forbidden commands.** REXX builds commands at run time, so a list stops nobody and refuses good programs. It would also
  be a second place that decides beside the security product.
- **A loop that only assembles or checks syntax.** It says that a program is well formed, not that it does what was asked.
- **The model's own tests as proof.** It would agree with itself. It may propose tests; a person confirms them.
- **Sending a lost run again.** The first one may have run.
- **Files on the system as the task's memory.** The program under test could change them.
- **A service of its own for the loop.** It would hold the z/OS password a second time (decision 16). A site that wants the two apart gives
  programs an entry with a z/OS user of its own.

## Amendment (accepted 2026-12-26): programs over z/OSMF

- **Status:** accepted by the maintainer 2026-12-26. Built and off. **It has never run against a real z/OSMF,** only against the stand-in that the tests of the jobs use.
- **Decision.** Programs go over the connection of the entry's [jobs](0027-jobs-on-a-test-system.md#amendment-accepted-2026-12-25-jobs-over-zosmf). The loop, the store and both proofs stay as they are. z/OSMF
  states return codes too, but the proof reads the job's log anyway, so it has none of its own. A run whose job number did not come is looked for by name and id, and a lost answer then ends no program.
- **What this changes.** Decision 16, "a system with one session cannot have this": over z/OSMF a run that is waited for holds no session.
  A program in JCL stands in the text of its job. Which characters beyond ASCII the request for a job takes, only a real z/OSMF can show, so there a program with one is a finding before any job.
- **Never tried,** because only a real z/OSMF can show it: that each file is listed under the step that wrote it and the step of its procedure, also after a restart; how soon a new job is listed (it is looked for during 30 seconds);
  that a logon renewed during a run goes unnoticed; and what a look every 2 seconds for up to 30 minutes costs that server. Where one is otherwise, a run ends as "not known" and never as passed.

## Amendment (proposed 2026-12-26): runs that another service orders

- **Status:** proposed. Built, and there wherever programs are on; nothing happens until a service with the connector's token asks. Tested with the stand-ins of both connections, never with a real z/OS.
- **Context.** A service in a pod of its own writes programs that belong together. It must not hold the z/OS password (decision 16).
- **Decision.** The connector runs files for it ([contract](../agent.md#runs)) and says what came, in the record of decision 6. It judges nothing and keeps nothing: the order, the tests and the log of the work are that service's.
  Languages, proofs and the job around a program are those of the loop, and one file gives the same job as there.
- **Several files.** One job makes each ready by the steps of its language, puts it under its name into a library of the run and starts one, which can start the others. A program in JCL or Java stands in no library, so only the run that starts it has it.
- **What this changes: "never sent again" (decision 5).** The same order may come until it has an answer, and its job is sent again when nobody can say whether the first one came. Its first steps make a data set that must be new, so z/OS ends a second job before any
  program. The number with which a job proves its end is made of the whole order and of the finished job. So another order under this id, or a job from before the settings changed, is seen and never read as this one.
- **What stays open.** A program can run twice under one id if it deletes all that its own job made, and a second job is there already, or JES shows nothing of the first and the connector was restarted.
- **Afterwards** the service deletes the run, before it starts the next one: a held-back input stands there. The data sets of a run have its id in their names (`run_ids.py`), and the service knows its jobs, so it can refuse both to a model.
- **How files start each other** was tried on an older MVS, not on z/OS: a JCL step and an exec a load module, a CLIST and an exec another exec, a module another one. From IBM's books alone: the return code that a CLIST has of an exec, an exec that starts a CLIST, `CALL` in COBOL, and in C `system()` and a function of another file.
