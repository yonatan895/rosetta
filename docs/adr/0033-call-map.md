# ADR-0033: One read gives the call map of a program

- **Status:** proposed 2026-12-27, with the texts for the model and the limits; the direction was accepted that day. Built and off. It amends
  [ADR-0012](0012-zos-dataset-read-pilot.md) D1 and uses the process and the rules of [ADR-0030](0030-program-reader.md). **No real z/OS system has answered it;** stand-ins did.
  Amended 2026-12-28 (decided by the coordinator under the maintainer's delegation): it can start at a step of a job (decision 7), and a transfer that failed closes only its library (decision 3).
- **Amended 2026-12-30:** a map is also drawn (decision 8). The maintainer: "I would like to auto-generate mermaid charts for code exploration tasks", and after a trial, asked
  whether to build it for job steps and program calls, shown automatically with every call map: "Yes, build it". The rules of decision 8 are proposed.
- **Context:** A program that failed, or that must be understood, calls others. With `zos_program_text` the model reads them one by one, a step of its turn and a session for each,
  and nobody sees who calls whom.
- **Decision:** One more read-only operation, `zos_program_map`, starts at one load module, reads those that it calls and those that these call, and returns who calls whom, with
  what each uses. Nothing runs, and no program leaves the connector.

## Decisions

1. **A key of its own, off,** beside that of the program reader and without effect while that is off. A site that reads programs already keeps its prompts byte for byte.
2. **It opens no program that the reader could not.** Each one goes through the checks of `zos_program_text`: the connector's lists where it has them, else z/OS alone, with a caller and
   [the limit of refused names](../deploy.md#zos-no-lists). There is no list of programs or libraries that it leaves out. New is that it lists the members of the libraries named, also where
   `member_list` is not offered; the map tells of a list only whether a name that it looks for stands in it, of what that is an alias, and the date of a source.
3. **Where a program is looked for.** In the first program's own library, then in those that the request names, up to 8, in their order; where the request names the first one too, in that order alone. From a program the map cannot know the STEPLIB or the link list
   of a job; from a step it does (decision 7). It names the libraries it was given and those it did not search. It lists each library once and reads only what stands in the list; of a list that was cut it asks for the one
   name, in the same session.

   Only what z/OS refused is told and counted as refused. After that no other program of that library is asked for; over FTP, after "not authorized", none in this session. After a
   transfer that failed the library's entry is asked for once more: if z/OS answers, only that library is closed, else nothing more is asked for. Each program left out for that has a reason of
   its own.
4. **Each program once,** so that loops end. At most 20 programs. No further one is begun when the time of the call is nearly over. One session, one program after the other, each in the
   process of ADR-0030, whose text for an unchanged program is given again (decision 9 there).
5. **What is told as certain** is what stands in the program: a call of an address in the module, which stays in it, and a literal name that is looked for when the program runs. The kind of
   call decides, not the name alone. `?` have a name that the binder left open, which has no address and is looked for by its name; the names that a program puts into a field; and a program
   found behind a library that could not be searched.

   "Called by" counts the programs of this map, with `?` where no certain call leads there. A call that is not followed stays in the map, with the reason, and a section that was not read to
   its end is named. A map that was cut, by a limit, the time or a refusal over FTP, reads `truncated`. A library that z/OS did not give is named at the top, and alone does not make it so;
   unread JCL, commands or execs that name what a step starts do.
   An alias is told with the program that it belongs to, and with the place where it is entered only where the program itself shows that (ADR-0030, decision 6).
6. **What a program does not hold** is not guessed: DB2 tables stand in the DBRM and in DB2, so the map gives the DBRM. The run-time libraries, CICS and DB2 are named on one line and not followed. They are known by how
   their names begin. A program of the site can begin so too: the map of a step looks for it first in those libraries of the step for which the site map names sources.
7. **It can start at a step of a job** (decided 2026-12-28 by the coordinator under the maintainer's delegation), for that is how people name what failed. The connector reads the JCL itself, with the rules that the chat uses for
   [members read together](../agent.md#members-together), so the step, its programs, their sources and its DD statements come from one session and one moment. STEPLIB, else JOBLIB, then
   what the site map names of the link list give the libraries; the link pack area, searched before the link list, stays unknown, and the map says so. The agent adds the site map's facts, never the model: those of the system that the user's messages are about. The map names that system.
   - **A step is put together as z/OS does it,** in one place, by the rules of the *MVS JCL Reference*. What stands behind the `EXEC` of a procedure changes only the operands that it codes, a
     concatenation place by place; DD statements reach one level of procedures. The first of two with one name holds. `DUMMY` and `NULLFILE` are no data set. `COND` without a step's name is
     for all steps, `PARM` for the first. A null statement ends the job. The `IF` around a step, and `COND`, `RESTART` and `TYPRUN` of its job, are named.
   - **Only a form on the reader's list is told as certain.** The operands, statements and commands that are carried out, or that change nothing of a step, are listed in the code; each other one that could change its
     program, libraries, `PARM`, data sets or whether it runs puts a line on exactly that step, "not worked out: ...; what follows may differ", and sets `truncated`. Nothing is guessed beside it.
   - **What the rules leave open is said there too,** never chosen: an override that fits no step or two, one of two equal names that is to be changed, `PARMDD`, a backward
     reference, a library on a volume of its own, and what z/OS would not accept.
   - **A search has three answers:** there, not there, or not known, because a library was not searched or a member was read in part. What was taken from behind something that is not known
     has a doubt, on exactly that step, program, exec or source. A symbol without a certain value stays as it is written.
   - **One place collects** what was cut and what is not known, and makes from it both the words and `truncated`.
   - **Which programs are opened.** The step's own always. The others, once the site map names `sources` for any load library, only those of libraries that have it: a vendor's modules would
     use up the 20 programs. This refuses nobody a program: the reader opens each one that is asked for.
   - **A source is found by its name,** of the section or of the program. Its dates say at most "fits, not proven", for a copy keeps an old date.
   - **What was not resolved** stands with its reason in front of the long tables, because a model can be shown the beginning of a long text only.
8. **A map is also drawn,** from what the connector holds of it, not from its text, and by no model. The text stays as it is, and the prompts too. The chart travels as the complete text of a
   program does (ADR-0030, decision 11): the turn takes it out of the read before a prompt, log, trace or record can see it, and the docs Pipe shows it folded and never sends it back.
   - **Each arrow is a call that was found:** solid where the map is certain, dashed with `?` where it is not. A program that was not found or not read, or whose name is not known, is red.
   - **One place decides whether it shows everything.** If not, a frame "NOT COMPLETE" stands around it with the reasons. A map that says nothing about itself counts as not complete.
   - **At most 25 boxes,** for more cannot be read: the deepest level of calls that fits as a whole. What is left out is counted, with the program to ask for next.
   - **A name from z/OS becomes a label only through a closed list of characters;** a sign stands for each other one. The agent takes a chart only if each of its lines has a form that the
     connector writes, so nothing in a program or in JCL becomes a link, a command or a line of its own.
   - **Who gets one:** the answer in a chat and that of an investigation. A goal and the coding loop have no reader beside them, and get the text alone.

*Refused:* a chart written by a model (nobody could tell which arrow it made up); a setting (the text is there without it); a stored map of the whole site (it would be old, and shared between people with different rights); reading in several sessions at once (the site's limit of sessions is for
everybody); a list of libraries of ours; a tool of its own for a step (two tools for one question, and a longer prompt).

## Consequences

- A map costs a transfer for each program, also the second time.
- A program object that the reader refuses is named, with its format and the reason, and not followed. A call from a transaction or from inside a REXX exec is not in a load module, so no map shows it; an exec that a step starts is named.
- Of two kinds of program objects a map shows less. COBOL 5 and 6 is told as instructions: its files, and a `CALL` by the name in a field, are not recognised, and the map says that
  something can be missing. C with the linkage XPLINK calls through its static data: such a call has no name there, but what the program needs from outside is listed.
- With the JCL reader the connector loads about 4 MB more; what checks a name stands in a file that both sides share, so that the agent's search does not come with it.
