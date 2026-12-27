# ADR-0033: One read gives the call map of a program

- **Status:** proposed 2026-12-27, with the texts for the model and the limits; the direction was accepted that day. Built and off. It amends
  [ADR-0012](0012-zos-dataset-read-pilot.md) D1 and uses the process and the rules of [ADR-0030](0030-program-reader.md). **No real z/OS system has answered it;** stand-ins did.
- **Context:** A program that failed, or that must be understood, calls others. With `zos_program_text` the model reads them one by one, a step of its turn and a session for each,
  and nobody sees who calls whom.
- **Decision:** One more read-only operation, `zos_program_map`, starts at one load module, reads those that it calls and those that these call, and returns who calls whom, with
  what each uses. Nothing runs, and no program leaves the connector.

## Decisions

1. **A key of its own, off,** beside that of the program reader and without effect while that is off. A site that reads programs already keeps its prompts byte for byte.
2. **It opens no program that the reader could not.** Each one goes through the checks of `zos_program_text`: the connector's lists where it has them, else z/OS alone, with a caller and
   [the limit of refused names](../deploy.md#zos-no-lists). There is no list of programs or libraries that it leaves out. New is that it lists the members of the libraries named, also where
   `member_list` is not offered; the map tells of a list only whether a program that is called stands in it.
3. **Where a program is looked for.** In the libraries that the request names, up to 8, and in the first program's own, in that order. The map cannot know the STEPLIB or the link list
   of a job, and names the libraries it searched. It lists each library once and reads only what stands in the list; of a list that was cut it asks for the one name. After one program that
   z/OS refuses, no other one of that library is asked for, and after a session that broke nothing at all.
4. **Each program once,** so that loops end. At most 20 programs. No further one is begun when the time of the call is nearly over. One session, one program after the other, each in the
   process of ADR-0030, whose text for an unchanged program is given again (decision 9 there).
5. **What is told as certain** is what stands in the program: a call by an address constant, a literal. Of a call by a field only the names are told that the program itself puts there, with
   `?`. "Called by" counts the programs of this map, and the map says so. A call that is not followed stays in it, with the reason.
6. **What a program does not hold** is not guessed: DB2 tables stand in the DBRM and in DB2, so the map gives the DBRM. The run-time libraries, CICS and DB2 are named on one line and not followed.

*Refused:* a stored map of the whole site (it would be old, and shared between people with different rights); reading in several sessions at once (the site's limit of sessions is for
everybody); a list of libraries of ours.

## Consequences

- A map costs a transfer for each program, also the second time.
- Program objects are named and not followed. A call of a job step, a transaction or a REXX exec is not in a load module, so no map shows it.
