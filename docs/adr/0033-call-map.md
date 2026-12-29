# ADR-0033: One read gives the call map of a program

- **Status:** proposed 2026-12-27, with the texts for the model and the limits; the direction was accepted that day. Built and off. It amends
  [ADR-0012](0012-zos-dataset-read-pilot.md) D1 and uses the process and the rules of [ADR-0030](0030-program-reader.md). **No real z/OS system has answered it;** stand-ins did.
  Amended 2026-12-28 (decided by the coordinator under the maintainer's delegation): it can start at a step of a job (decision 7), and a transfer that failed closes only its library (decision 3).
- **Context:** A program that failed, or that must be understood, calls others. With `zos_program_text` the model reads them one by one, a step of its turn and a session for each,
  and nobody sees who calls whom.
- **Decision:** One more read-only operation, `zos_program_map`, starts at one load module, reads those that it calls and those that these call, and returns who calls whom, with
  what each uses. Nothing runs, and no program leaves the connector.

## Decisions

1. **A key of its own, off,** beside that of the program reader and without effect while that is off. A site that reads programs already keeps its prompts byte for byte.
2. **It opens no program that the reader could not.** Each one goes through the checks of `zos_program_text`: the connector's lists where it has them, else z/OS alone, with a caller and
   [the limit of refused names](../deploy.md#zos-no-lists). There is no list of programs or libraries that it leaves out. New is that it lists the members of the libraries named, also where
   `member_list` is not offered; the map tells of a list only whether a program that is called stands in it.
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
   its end is named. A map that was cut, by a limit, the time or a refusal over FTP, reads `truncated`. A library that z/OS did not give is named at the top, and alone does not make it so.
6. **What a program does not hold** is not guessed: DB2 tables stand in the DBRM and in DB2, so the map gives the DBRM. The run-time libraries, CICS and DB2 are named on one line and not followed.
7. **It can start at a step of a job** (decided 2026-12-28 by the coordinator under the maintainer's delegation), for that is how people name what failed. The connector reads the JCL itself, with the rules that the chat uses for
   [members read together](../agent.md#members-together), so the step, its programs, their sources and its DD statements come from one session and one moment. STEPLIB, else JOBLIB, then
   the link list as the site map names it give the libraries; the link pack area stays unknown, and the map says so. The agent adds the site map's facts of the one system, never the model.
   - **Which programs are opened.** The step's own always. The others, once the site map names `sources` for any load library, only those of libraries that have it: a vendor's modules would
     use up the 20 programs. This refuses nobody a program: the reader opens each one that is asked for.
   - **A source is found by its name,** of the section or of the program. Its dates say at most "fits, not proven", for a copy keeps an old date.
   - **What was not resolved** stands with its reason in front of the long tables, because a model can be shown the beginning of a long text only.

*Refused:* a stored map of the whole site (it would be old, and shared between people with different rights); reading in several sessions at once (the site's limit of sessions is for
everybody); a list of libraries of ours; a tool of its own for a step (two tools for one question, and a longer prompt).

## Consequences

- A map costs a transfer for each program, also the second time.
- A program object that the reader refuses is named, with its format and the reason, and not followed. A call from a transaction or from inside a REXX exec is not in a load module, so no map shows it; an exec that a step starts is named.
- With the JCL reader the connector loads about 4 MB more; what checks a name stands in a file that both sides share, so that the agent's search does not come with it.
