# ADR-0027: Assemble and disassemble on a test system, on the user's order

- **Status:** accepted by the maintainer 2026-12-25, with every text that a person reads. The tests by hand
  on a z/OS system are still to come. Built and off: without a `jobs` block in the
  systems file nothing loads `src/rosetta/zos_jobs/`, and every rendered object, prompt and answer is as before.
  [Jobs over z/OSMF](#amendment-accepted-2026-12-25-jobs-over-zosmf) were accepted on the same day.
  Amended since the first draft: the JOB statement is the site's text, results can be read from the spool, a
  disassembled source needs a proof that it is whole (decisions 6 to 10); the order in the chat (decisions 11 to 15). Decided by the
  maintainer on 2026-12-25: whoever may order jobs on a system sees the results of everybody there.
- **Context:** An answer with a script says that nothing was assembled. The real messages of a site's own macros exist
  only on z/OS, and a load module can be read only after a disassembly there. Both need a job, and
  [ADR-0003](0003-zowe-mcp-read.md) forbids submitting one.
- **Decision:** A user orders an assembly or a disassembly in the chat. A job service writes the source as a new data set under one prefix,
  reads it back, submits a fixed template and reads what the job left, all over FTP. It runs in the
  [connector](0012-zos-dataset-read-pilot.md#amendment-proposed-2026-12-24-several-zos-systems) of its system, because that process holds
  the user's password and counts its refused logons, but on a route of its own (`POST /jobs`) with code of its own. The read tools
  gain no verb and no way to it, and a connector without the block has neither the route nor the code loaded.

## What changes of the earlier records

| Sentence | From now on |
|---|---|
| ADR-0003: "No submit, write, console, TSO, SPL, job control or arbitrary command." | Reversed for submit and write, for the job service only. Console, TSO, job control and an arbitrary command stay out |
| ADR-0003, rejected: "a flag flip must never widen capability; a new ADR must" | This is that record. The block is a setting that widens what one connector can do, for the system it names. Whether z/OS lets it is the profile's to say |
| [ADR-0012](0012-zos-dataset-read-pilot.md) G3: "Nothing is written or submitted" | Stays true of the read tools and of every connector without a `jobs` block |
| ADR-0012 D4: the ID "cannot submit jobs or write over FTP" | Stays for the user of a connector without the block. A user with it needs submit, and write under the prefix |
| [ADR-0017](0017-tool-directed-research.md) D3: "A fifth source is a new decision record." | Followed: jobs are no source. No planner is offered them, and no tool list names them |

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
   - A job that is waited for keeps its session. To give it back between looks would send the password again for each look, and a refusal
     in a bad moment stops the whole user. Where a site limits the sessions, a call that finds none free sends nothing and says so.
   - One process holds one user. A refused logon, or two in a row without an answer, stops every logon of that user, on
     every system, until an operator acts.
   - Sizes, times and counts: 3400 lines, one job at a time being sent to a system (sent jobs run beside one another), a day of keeping,
     30 minutes until a job is called lost, and 20 kept jobs with results in data sets or 60 on the spool, which the site can set. A kept job
     in data sets holds up to 56 tracks. Only data sets of this service's own name form are deleted.
3. **No list of jobs is kept.** An id holds the time it was made, in steps of four minutes, and whether the job assembles or disassembles, the data set names hold the day, and the job's last step writes a
   finished record. Its second character is always a digit, so that a job's name in a question is not taken for an id. An id alone finds a job after a restart. The age of a job, on which the deletion after a day and "lost" rest, is
   counted from the end of those four minutes by this service's own clock, so a clock that is wrong deletes too early or too late.
4. **A message names the user's line only when the assembler does,** by the record number of `ASMA435I`. A record of a macro is
   named as the macro's.
5. **Several systems: one block for each connector,** for one system of it. An entry without the block runs no job. There is no default system
   for jobs, also where only one is permitted: an order without a system is answered with a question that names the permitted ones. A
   job on the wrong system would be a real job there. Two blocks with one prefix are refused for one system ([ADR-0012](0012-zos-dataset-read-pilot.md), D4, item 11) and named
   for two: on systems that share disks each would list and delete the other's jobs, and the file cannot show whether they do.
6. **The JOB statement is the site's own text,** one for each block, with a place for the job's name (`@JOB@`) and one for the id
   (`@ID@`).
   - Behind it may stand the JES3 statements that say something of the job as a whole: `MAIN`, `FORMAT`, `NET`,
     `NETACCT` and `OPERATOR`.
   - Checked is only the form: one JOB statement, both places once and in it, a `MSGCLASS`, which no JES3 statement can
     name, columns and continuation; an error names the line. Values are not judged, also not one that stands in both
     places.
   - Refused are steps and other JCL, JES2 statements, operator commands, and the JES3 statements that bring data
     (`DATASET`), replace the job's processing (`PROCESS`) or need a second job (`ROUTE`).
   - The model neither sees nor sets any of it. `templates/job-statement.example` says what is recommended and why.
   - The site sets one to four characters of the job's name and the rest comes from the id, because JES lets jobs of one
     name wait for each other: with one name for all, one job that hangs would stop everybody.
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
   - Output is deleted after a day or by an explicit order, as data sets are, and never because one person has read it: the others may
     still want it. It is only ever deleted for a job that ended: for one that has not, the same command is a cancel. A refused
     delete is said once and stops nothing.
   - (Proposed 2026-12-26) After a refusal a session sends no more commands of that kind
     ([ADR-0012](0012-zos-dataset-read-pilot.md#amendment-proposed-2026-12-22-tool-groups-and-no-name-lists)). So a cleaning takes the old jobs in another
     order each time, and after a refused job it keeps the numbers of the others for the next one, for two days at most: one that may not be deleted does
     not keep the others.
   - (Proposed 2026-12-26) An order deletes old data sets before its own work but leaves the old output on the spool to the cleaning, 10 minutes after the
     connector starts and then every 6 hours: its number can be another user's job by now, and after that refusal the order could not look for its own.
8. **A disassembled source counts as whole only after return code 0 of the disassembler:** in data sets a step that runs only then
   leaves a mark, on the spool the log says it. Without it the report says that the source may be incomplete.
9. **A job that the system starts again after a failure ends as one that ran once.** Its data sets exist by then, so its first step
   deletes them. Of two outputs with one name on the spool, and of two messages about one step, the later one counts.
10. **Two calls for the operator:** the finished JCL without sending anything, and a self-test.
    - It creates, reads and deletes one data set under the prefix, then sends a job which copies one line, and reports
      each stage by itself: so a right that is missing under the prefix shows before any job is sent.
    - How the server refuses a name whose first qualifier has no catalog of its own is not in the manuals at hand; the
      test names that as a possible cause.
    - Every data set that the service or its jobs create or delete lies under the prefix, which may have several
      qualifiers; one such path is all that the service's user needs to write to.
    - It also remarks on two values of the JOB statement that are the site's to choose and cost something here: a job
      log without return codes, and `COND=`, which can end a job before its last step.
11. **Who.** A block names groups of its own. Being permitted to read on a system permits no job, and an entry without groups for jobs is refused.
    - The agent checks the signed statement of the user's groups at every order and every reading. Somebody who has it
      nowhere is told so only when ordering a job: a message with an id is a question like any other.
    - **Whoever holds the permission reads the result, listing, log and source of every job that this service sent to
      that system,** and may delete it. That holds across groups: two groups in one block see each other's jobs. An id
      is no secret and gives nobody a right.
    - One way round it stays: source and results in data sets lie under the prefix, where the read tools of the same
      connector can read them for a user who may only read there. No list of ours closes that; a site that minds gives
      jobs an entry with a z/OS user of its own.
    - The list of jobs shows id, kind, time and state, not who sent them. To show that, the Pipe would have to send a
      name and the service to store it on z/OS, which is a decision on personal data of its own.
12. **Only the user's newest message orders a job,** and only when it is the order and nothing else beside a code block: a greeting beside it is refused too, and
    a source without a code block is none. Code reads it, by a fixed grammar, and no model does. So no planner, investigation, replay, data set, manual, answer or earlier message can start one.
    - "Assemble that" takes the one code block of the last answer byte for byte; with several the user is asked.
    - Where one line of backticks or tildes is not for certain the first or last line of a complete block, nothing is
      sent: paired wrongly once, the text between two blocks would be the source.
    - "That job" is the last id of this chat, never the newest job of the system, and a delete needs the id written out.
    - No second yes is asked: the answer says what was sent, where and as which id.
13. **An order is sent once.** Each place that could repeat it does not:

    | Place | What holds |
    |---|---|
    | Docs Pipe, which asks once more after a lost agent | the step kind `job`, stated before the connector is called, is not one it repeats, and neither is a question that can be an order while no step was reported |
    | Agent to connector | one request without a retry. Refused before the work began is "not sent"; every other loss is "not known", with the way to look |
    | Connector | reads the whole request before anything runs. From the submit on, each way out gives the id |
    | Service to z/OS | decision 2: one submit for an id |

    A user who sends the message again, presses "regenerate" or asks two models side by side has given two orders.
14. **The answer is the service's own report.** No model is called for an order, so none can say that a job succeeded. A later question in the chat may
    explain messages of the listing from the manuals. The answer carries the mark of a z/OS reading, so the rules of
    live data hold: not in the feedback store, an age in later questions, a carried line in a summary.
15. **The service does not know FTP.** It talks to a protocol (`connection.py`): store a source, submit and get a job number, find a job of its own with its
    state, read a data set or one output, delete either, list its own names, with errors that say "not sent", "perhaps sent", "no space",
    "refused logon" and "not visible". FTP (`session.py`) is the one implementation.
    - The rules that hold with any connection stay above it: one submit, kind and id checked before showing or deleting,
      no end told without a proof, limits, the site's JOB statement.
    - What exists only because of FTP is named so there: the job number kept in a data set's name, and return codes read
      from the job's log. A connection that reports state and return code itself, such as z/OSMF's job interface, would
      need neither. The steps in the templates that leave a mark serve results in data sets and would stay for those.
    - Not built: any such client, or a switch for one.
    - Reads have the same seam in `mcp/backend.py`.

    ([Amended](#amendment-accepted-2026-12-25-jobs-over-zosmf), accepted 2026-12-25: z/OSMF is the second one.)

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
- Whatever this user may read for jobs, the read tools of the same connector may read too, for the groups that may read.
- Nothing under the prefix is ever in a link list, an APF list, a procedure library or the input of another job.
- An identity in z/OS UNIX without rights: some directories are often writable for all.
- How many refused reads, not only refused logons, suspend the user.

## What only a z/OS system can show

The tests run against a stand-in FTP server written from the documented replies. Not shown by them:

- that JES accepts the templates;
- the wording of a submit's reply, of a full disk and of a data set in use;
- that the server confirms every setting that is required;
- that the server's translation puts the right EBCDIC code points on disk (a wrong page reads back the same);
- whether storage rules keep the volume;
- whether `ASMA435I` stands in a listing with carriage control as the guide prints it; and
- what a job does that ends abnormally.

With results from the spool also: whether the server shows a job of its own output class at all (JCL Reference, DD
statement, `HOLD`, note 3: JES3 does not let FTP select held output), how it answers for a job it does not show, and the
exact form of the messages in the log. The self-test is there to find the first two.

## Rejected

- **Source as in-stream data.** A line that starts with `/*` or `//` can end the input, and a broken connection can leave half a job.
- **Submitting again after a lost reply.** The first job may run.
- **The spool as the only route.** It needs one more right and an output class that nothing empties, and a held class can be
  invisible to FTP. So data sets stay the default, and there a job's own log is not read: the report says where to look.
- **A write or submit tool among the read tools.** A planner chooses those. The route for jobs is apart, and only an order reaches it.
- **A pod of its own for jobs,** with the same z/OS user. Two processes would hold one password and each would count refused logons alone. A site that wants
  the two apart gives jobs an entry with a z/OS user of its own.
- **Results for the one who ordered only.** The maintainer decided for the team; z/OS sees one user for all in any case.
- **Lists of permitted libraries here.** Two places that decide would conflict; decision 1.
- **C as a third template.** It needs records of variable length and a rule for `#include`: more than a template.

## Amendment (accepted 2026-12-25): jobs over z/OSMF

- **Status:** accepted by the maintainer 2026-12-25. Built and off: it needs `connection: zosmf` and an enabled `jobs` block in one entry, which were refused together before. It has never run against a real z/OSMF, only
  against a stand-in written from IBM's books.
- **Decision.**
  1. **A second implementation of the connection,** with the client, the token and the count of refused logons of the [reads](0012-zos-dataset-read-pilot.md#amendment-proposed-2026-12-24-reading-over-zosmf): one refused logon stops both.
     The seam gains a look for a job by name and id, the end of the steps in the connection's own words, and "asked for" as a third outcome of a deletion. Over FTP none of them occurs.
  2. **One request for a submit, whatever comes of it.** z/OSMF also answers with an error when the job is in and only its status did not come in time. So "nothing was sent" is told only when the server was not reached,
     let nobody in, or says by its numbers that the reader got no job. Else the job is looked for by owner, name and the id in its own JCL. Not found stays "not known".
  3. **Return codes are z/OSMF's, for each step;** the job's log says what they leave open. A status that z/OSMF cannot tell is no answer, and never "has not ended".
  4. **A deletion is told as done when the job is gone,** because z/OSMF answers before it has deleted. Until then the user reads that it was asked for.
  5. **An output without a proven end is whole when it has as many lines as z/OSMF lists records for it.**
- **Not assumed, because no book says it:** that held output is listed, how soon a new job is, which status a job has while it is deleted, how a data set in use is answered. Each leads to "not known", "not visible" or
  "ask again"; most are in the [list for the first hour](../deploy.md#zosmf-jobs).
- **Sentences this amendment changes.** Decision 15, "FTP is the one implementation" and "not built: any such client": there are two, and the entry's `connection` chooses. The head, "all over FTP": or over z/OSMF.
  The [profile](#what-rests-on-the-sites-profile-alone), "FTP logon only; no TSO": with z/OSMF no FTP logon, but its services and a TSO segment, because it serves data sets in a TSO address space; still no logon at a terminal.
- **Rejected:** *a mark of our own sent with the job* (JES3 takes none; the id in the JCL does it everywhere); *a deletion that is done at once* (JES2 only); *jobs over FTP beside reads over z/OSMF* (two logons with one
  password, two counts of refusals); *a setting for the JES* (nothing here depends on it).
- **Owners:** `zos_jobs/zosmf_session.py`, `zos_jobs/connection.py`; [deploy](../deploy.md#zosmf-jobs) (procedure).
