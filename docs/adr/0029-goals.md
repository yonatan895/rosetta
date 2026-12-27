# ADR-0029: A worker reaches a goal with tools, and ends in tested programs

- **Status:** proposed (2026-12-26). Built and off: without a `goals` block in the systems file nothing of `src/rosetta/goals/` is deployed, and
  every rendered object and prompt is as before; what changes in the loop for single programs stands in [its contract](../agent.md#goals). Its texts, limits and defaults await the maintainer. **No real model and no real z/OS
  system has run it;** scripted models show what the code holds, not what a model can do.
- **Context:** A person of the team has a goal, such as a report from a log, and it takes several programs in several languages. To reach it one
  reads manuals and the system, writes, tries and corrects. The [coding loop](0028-coding-loop.md) writes one program from a text and reads nothing;
  [tool-directed research](0017-tool-directed-research.md) reads and ends in an answer.
- **Decision:** One loop for all of it. The model chooses what to read, write and try. Code holds what may not depend on it: the user's yes, the runs, the
  judgement, the limits and the last words. The work ends in programs that passed agreed tests. People take them into use themselves.

## What changes of the earlier records

| Sentence | For this worker |
|---|---|
| ADR-0017, D1: "The reply is one strict JSON object", and "Refused: native tool calling", because it depends on switches of the engine | Native calls: a hundred steps need several calls in one reply, each result bound to its call, and the model's thinking between them. That the engine gives them is not taken on trust: the worker first makes one call there and back, and no task begins until that works. The chat keeps its JSON |
| ADR-0017, D8: a model is qualified before a tool is switched on | The operator's list of tools and the checks of each read hold here too. A qualification for this loop does not exist: until one does, or the maintainer accepts a measurement, it is a trial |
| ADR-0028, decision 5: a job is never sent again | After a lost answer the same run is asked for again. One that had begun and whose end cannot be found is made once more under a new id. So a test program can run twice (decision 1, and the amendment of that record) |
| ADR-0028, decision 15: nobody is shown a held-back test after the yes, and a task is the group's | Its owner is shown one that failed twice (decision 4). A task is shown to fewer people (decision 8) |
| ADR-0028, decision 16: the loop runs in the connector | It runs in a pod of its own (decision 9). The connector only runs files and says what came |
| ADR-0003, decision 5, and ADR-0012, D6: nothing is cached across requests | With decision 11 a file is kept with its task and shown with the time of its read (proposed 2026-12-27) |

The coding loop stays. It goes when this worker is not worse on the same tasks, with the same model and tests, at a stated price.

## Decisions

1. **One log is the only state.** Orders, calls, files, runs and their evidence are rows that are only added. What the model is sent is computed from them, so
   a worker that was killed goes on by reading them, and an order that comes twice does nothing twice. A piece of work has one run, asked for again under the same id
   after a lost answer. It gets a new id once, and its program can run twice, when a run had begun on z/OS and no end of it can be found: also because the connector got other
   settings or another release meanwhile, and cannot read the end of a job that it would now write otherwise.
2. **Nothing runs before the yes,** and the yes names the checksum of all that was shown: what the user must decide, with an answer proposed for each point, what the model
   assumed, what is built, the files, every test, what the programs may change, the limits. Each field is short, because a person must read all of it. Another proposal needs another yes, also when an earlier one comes back, and so does a wish once all has passed. The same yes sent again changes nothing. A bare "yes" is none. Where two tests get the same and expect different results, no yes is taken.
3. **The model does not judge itself.** Its own tests are shown to it. A second call writes others, at least one of them held back from the first; or the user
   brings them, with the goal or an answer, where the model did not think of the same case. Code puts the latter into the proposal. The second writer hears the user's words, what was read of the site, and of the first only
   the point that the user answers by its number. *The price:* it hears an answer without its question, and its test can be wrong, so the page names its tests. Programs
   without input have one case, so the page says that none is new.
4. **Only the last check says "passed".** When the model hands in, code runs every agreed test anew on exactly these files, each in new data sets of its own, the held-back ones
   once all others passed. It hands in only complete files, and none that were checked since its user's last words. An earlier run never counts, a later change of a file ends the pass, and a run whose place had a fault tested nothing. Of a held-back
   test the model hears once that it failed. When it fails again, either the programs or the test is wrong, and the user sees both and says which.
5. **What is held back has one door.** No text of such a test, its run or the second writer reaches the model, whoever brings it: a read, a program that kept what it was
   given, or the facts and the summary with which a compacted conversation goes on. Every request is made of rows that passed this door, so a text that is added later passes it too. Data sets
   and jobs of runs are refused, and before a run the data of the last one are deleted.

   *What the door takes out:* each line that names a held-back run, speaks of such a test by its name, or holds words of it that the model did not know before: an input or
   argument of four characters, an output of eight, or a shorter one that is the whole line. *What it cannot see:* a copy in another form, a shorter record, and what the user
   writes about it. *What the count of these lines tells:* that such words stood there, so a program that prints many made-up words can find some of them. *The price:* a line of
   a manual that holds them by chance is missing too.
6. **Work is counted, not time:** calls and runs, to which the user agrees, and hand-ins and tokens. Runs for the last check are kept back. At a limit
   the model writes once more what is shown and what is open. "It cannot be done, because" and "I need this from you" are good ends. Before that only a person's
   stop ends a task. What lets it wait, and when a model that gets nowhere ends its turn, stands in [the contract](../agent.md#goals).
7. **A read is the chat's read:** the same tools, checks and audit line, with the groups that the user had at the newest order. After 24 hours without an order the task waits, because it
   acts with a person's rights. Code makes three steps itself, since a model forgets them: a first look for the words of the goal; after a failure the manuals' words on its
   messages, its code and each refused statement; and the form that a language needs.
8. **Few see a task,** because a goal may hold what is not for everybody, and what its user typed is quoted to nobody else as a source. After the first yes others of the same
   rights see it, because its programs run on a system that they share, and may stop it. Who exactly, and what the rest see, stands in [the contract](../agent.md#goals).
9. **A pod of its own.** The connector holds the z/OS password, and a model that chooses its reads does not belong beside it; the agent restarts with every release and has replicas.
   The worker has one replica, one claim, its own key of the model, and takes orders from the agent alone. It has the bearers of the live sources and no z/OS user.
10. **The page is written by code** from the rows, and what was not tested stands first. The model's words are marked as its own. What an expected output rests on is a piece of text
    that code finds in the sources or in the user's words. So a source cannot be made up, but it can be misread, and the page says so.

11. **What was read of a file stays with its task** (proposed 2026-12-27, off by default). Another look would take another transfer, and in the conversation the text is paid for with every request. So it goes into the log, and the
    model looks things up in it. *Who may look:* each look passes the checks of a read, with the groups of the newest order. *How old:* each look says when the file was read. After a run no copy of z/OS counts but the log of an ended
    job, and none after a failed read. *The price:* what others change, or a right taken away at the source itself, is seen only when the file is read anew.

12. **A long conversation is compacted once it must be** (proposed 2026-12-27): when the longest answer, the results of one step and the request for a summary would no longer fit behind the next request. Then the newest steps stay word for word,
    up to 40,000 tokens. Before them stands what code reads from the rows, and the model's summary, marked as unchecked. Behind them stand what may be changed and all that the user said, because models break rules that stand far back.
    *Never more than three quarters:* each part has a bound, so there is room for the next steps. *No other trimming,* because it would cost the prompt cache at every step.

    *When what the model needs at once does not fit,* it would read, forget and read again for ever. So a turn ends when through two compactions nothing was done but reads that had been made before. *When the task meets a smaller window,*
    the summary is made from the beginning and the newest steps that fit, and the page says so.

## What is promised, and what is not

"Passed" means: on that system, at that time, each agreed test gave the agreed output with exactly the files shown. It does not mean that a program is right, that it changed nothing else, or that a second
run on the same data does the same; the page says so. Each run has new data sets of its own: what a program left elsewhere stays, and a later test can meet it. The user of the jobs has all its rights, as [ADR-0028](0028-coding-loop.md#what-rests-on-the-sites-profile-alone) says.

The store holds goals, programs, passages of manuals and what was read of the site (with decision 11 whole files), on the worker's claim. A task goes 30 days after its last order, or when its owner deletes it.

## Rejected

- **A shell in a closed box, with copies of the site's files.** Typed tools that can run a program do as well in the studies we know, names with `$` break in a shell, and a copy
  of z/OS judges wrongly in both directions. It would be an image and a pod more.
- **The loop in the agent,** or in the connector: decision 9.
- **A store of its own for copies, or a tool that opens them:** a second place for the checks, the deletion and the restart.
- **A list of names that may be read.** The security product decides. After a refused logon the task waits, and no other is tried before its user says so.
- **A tool that opens a whole section of a manual.** Useful, but it needs new code in the retrieval. The search gives passages whole, and other headings to ask for.
