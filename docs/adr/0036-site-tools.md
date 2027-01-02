# ADR-0036: A site adds its own read-only tools, and nothing they hold can break the product

- **Status:** accepted 2026-12-30 by the maintainer, with drafts sent by a personal key and a writing model that sees its author's data: "It should allow them to extend the product in useful ways, but never break the core product".
  It is built in five steps: (1) contract, runner, `new` and `check`; (2) the source in the agent; (3) chart, `deploy`, `status`; (4) `try`; (5) guide and qualification. All are built. It is [off by default](../deploy.md#site-tools):
  without the runner's address the agent has none of it. For these tools alone it reverses a limit of [ADR-0017](0017-tool-directed-research.md#limits-of-the-stage): "no registry of plugins or tools, nothing loaded at run time".
- **Unproven:** everything on OpenShift, a z/OS system or a real model. *Tried* means throwaway code in a locked container, with made-up reads; *on a cluster* means a local one of Kubernetes 1.33, with a scripted model.
- **Context:** A site's models know its data. A new tool needs a release.
- **Decision:** A site's tool is a folder in its own GitLab. Its code is a pure function: it asks for reads that Rosetta has, and makes one text of them. The agent makes the reads, with the
  user's rights. The code runs in a pod that reaches nothing. A person puts it live.

## How it works

1. **The folder:** `tool.yaml`, `tool.py`, `cases.yaml` ([contract](#the-contract)).
2. **A call.** The agent sends the arguments and the reads made so far. The code runs from its beginning and ends in a text or in "I need these reads". The agent makes them and sends all again: no
   state between two runs, about 30 ms each (*tried*).
3. **One name in our closed tables,** `site_tool`. The planner writes `site_x`; code maps it, as for a Splunk template, which wins if it has that name.
4. **One pod,** `rag-site-tools`, at most 1Gi, with the agent's image. One ConfigMap, not Helm's, holds for each tool `tool.yaml`, `tool.py` and a **receipt**: the digest of the two and the release in which the
   cases passed; at most 48 KiB a tool and 20 tools. `deploy` writes it with `create` or `replace`: `apply` would keep a copy in an annotation, which ends at 256 KiB.
5. **The cases stay in GitLab:** too large for a ConfigMap, which more people may read. `deploy` sends them to the pod, which judges and keeps nothing.
6. **Off by default:** without its key no object, prompt or log line differs. Only in chat answers, not goals or investigations.

## What a site's tool can never do to the product

Only a release of ours changes what forbids it, unless the row names somebody else. Each test must fail without its mechanism; those of the agent and the chart come with their step.

| Never | What forbids it | Test |
|---|---|---|
| **Keep the agent from starting or answering** | The agent asks for the list in a task of its own; no answer is an empty list. The rule that empties our catalogue for a missing tool skips them | Runner away, hanging, sending garbage |
| **Take down the runner, harm another call or user, or leave something behind** | Each run is a new process by exec, without the pod's environment, with limits on time, memory and output. Before it loads the code it gives up all but a few system calls: no signal, file, socket or process. Where that fails, nothing is offered. A slow or hanging tool delays others for [a stated time](#tools-that-hang) | Each hostile tool beside another call, then an ordinary one |
| **Pass for one of ours, change our prompt or close a frame** | Prefix `site_`; descriptions in a closed alphabet, without a name of ours, under a heading that says who wrote them; an own frame. The agent checks the list again | A runner that offers `dataset_read`; a result with each delimiter |
| **Crowd ours out of the prompt** | At most 20 tools, whose lines are shortened and left out first | Falling room |
| **Use up a turn** | 2 calls, 12 reads a question, 2 call maps a call, first come, counted against the fixed 20 z/OS and 30 live reads (S34) alone. So ours always keep at least 8 z/OS and 18 live reads. A call takes at most half of the time left, gives its planning step back; its text gets room after ours | A greedy tool; then ours make 8 and 18 |
| **Open names for our own tools** | Its text names nothing. Only the lines of the reads made for it do | A tool that prints computed names; the planner's read of one is refused unsent |
| **Stop z/OS reads for everybody** by guessed names | A read is ordinary only if [its name was given or read](#which-names-are-ordinary). Any other is a look, sent only while less than half of a limit on refused names is used | A name in a `text`; 50 refused names, then a user's own read |
| **Let a draft reach anyone but its author, or stay** | [A draft](#try-a-draft-on-live-data) travels in one request, runs once and is answered there. It never enters the ConfigMap, the list or a prompt; only `deploy` puts a tool live. The operator names the authors | A user who is no author; list and next prompt after a draft |
| **Read what its user may not** | The agent makes each read, with its checks, masking and audit. A tool is offered only to a user who may use every source it declares; an undeclared read is refused. The operator sets groups and lists | A user without Splunk; an undeclared read |
| **Take a failed read, or an empty cut one, for an answer** | [The contract](#a-read-that-failed-or-was-cut) ends the call | Each example with all reads failed, or cut and empty |
| **Reach a network, a credential or a model, or write** | No way out of the pod, no token, no Secret, read-only disk; no write among the reads. Who may edit the namespace can change that | Rendered pod; at its start the runner tries a socket and a file |
| **Change the core's qualification** | It [runs](../eval.md#tool-research-qualification) without the runner's address | Same model requests with and without |
| **Fail an upgrade** | The ConfigMap is optional. The runner is ready when its server is. Without a receipt for the running release a tool is not offered. Too little quota is refused before any change, but only for the pod's first coming; later, or where a figure cannot be read, it is a notice. A short quota can hold a rollout up | Deploy and `prove.sh` with broken tools; a deploy with and without room, after a broken rollout, and back |
| **Stay when it should go** | `deploy --none` empties the ConfigMap, `deploy <commit>` replaces the whole set. The agent names the version it listed, and the runner refuses any other. An upgrade brings none back. Who may edit the namespace can change that | Emptied between two calls; then an upgrade |

*Tried:* with limits alone, a tool killed another user's call and left a file in shared memory. With the filter of system calls none of 41 broken or hostile tools
did more than end its own call. The filter is for x86-64 only.

<a id="tools-that-hang"></a>**Slow tools, and tools that hang.** A run is a pure function, so it can be stopped and begun again. The runner has 2 quick places and 1 slow one; judging has one more. In a quick place every run is stopped after 1 s and
begins again in the slow place, where its version stays until its runs are short. Next in a quick place is the version with the shortest runs; next in the slow one is the version that had it least lately.

A version is paused for 15 minutes when three of its runs in 10 minutes had to be stopped (time, memory, output, form). A call to it gets a fixed sentence at once, and `status` says why; a corrected version starts afresh. What
happens before the tool's code runs, a bad request, or a machine without memory never counts.

**Promised, for any mix of tools:** a tool whose runs are all shorter than those of the others waits at most 1 s for a place in each run, its own other calls aside. Only at first, until each of *n* others has run once, is it up to (*n* + 1) / 2 + 1 s.
A tool of over 1 s a run has its share of the slow place. A call that waits 12 s is told `busy`.

**For step 2**, each held by a test:

- An `ended` that is not true of a read of the call, a read asked twice, and names with characters that cannot be seen are refused by the runner and again by the agent.
- `text` and `error` are a tool's own words, and the names of arguments and values of an `enum` too: they may hold `_`, so they can spell a name of ours. They stand in a frame, in no sentence of ours, and name nothing.
- A name that its code put together stands in no sentence or record of ours: such a read is told by tool and number ("10 of uss_read (not read: …)"). The audit names it once z/OS gave something under it; else its line has `"unnamed": true`. Of a Splunk search we name the template, or the form, sources and fields. A target takes at most 120 characters there, all reads of a call 1,200.
- A read names for our own tools only what stands in its data, `rows` and `lines`. Its text for the model also repeats the request, for example the libraries of a map that were not searched.
  Of a directory that z/OS listed, each entry may be read by its whole path, by the planner alone: nothing beside it or below it.
- Rows, `last`, `code_page` and a `why` for each code of a source come from our tools as data, the same over FTP and z/OSMF; `told` from fixed sentences of ours only. `told` in a file of cases is its author's: the page shows it as a text of the tool, and no sentence of ours repeats it.
- Recorded cases may lack a column that a read got later.
- `now` is as in `2026-01-28T09:30:00`; `outside` means call once more; a run names the version.
- Where the runner is away, hangs or sends anything else, the list is empty; all else goes on, and nothing waits for it.
- A question's prompt is chosen, and its loop ends, as without the site's tools. Their lines stand beside it as far as there is room.
- Without the runner's address one thing differs: text that spells a line of the new frame is neutralised, and a Splunk template that has one is refused, as for every frame of ours.
- Whether the address is set, not its text, is in the [settings digest](../agent.md#settings-digest).

**What remains:**

- A tool can be wrong. One of the trial lost the cents of 6,000 amounts; only a case with the total shows it.
- A description can lure the planner away from ours. `deploy --qualify` shows [the core's rows without and with them](../eval.md#site-tools-comparison); without it `deploy` says "not run".
- Looks of all tools may use half of a limit on refused names: of the default 12, others keep 6. After two refused names of a user, their tools make no look for 15 minutes.
- `deploy` and `deploy --none` hold when the ConfigMap has reached the pod, 45 to 62 s later *on a cluster*, and the agent has asked again, up to 30 s after that.
- Three calls and a judgement at their limit, with large requests beside them, took 939 MB of the pod's 1Gi *on a cluster*. Requests that hold over 36 MB together wait for room.
- Who may edit the namespace can go round the review, or replace the agent.

<a id="which-names-are-ordinary"></a>
**Which names are ordinary.** An argument of the kind `mvs_dataset`, `mvs_member`, `job_name`, `job_id` or `uss_path` that passes the loop's own naming rule, and a name in a line or row of a read of the same
call; a passage of the manuals names nothing. One from an `identifier` or a `text`, or put together by the code, is a look. So hostile text can make a tool read what it names: with the user's rights, within the 12 reads,
and at 4 refusals that user is stopped. Today's loop allows the same: its planner may read a name out of a read.

Where a question may read z/OS more often than shipped, an argument that nobody gave is a look too, such as a member that the planner made up ([ADR-0017 S57](0017-tool-directed-research.md#limits-of-the-stage)); all looks share one half of the limit.

## What the reader sees

Code writes this line, not the model: "[Site tool observation] site_last_found, version 3f9c2a1b04de: computed by a program of this site, not read from a source. It rests on:" and the reads with their outcomes.
If one was cut and the code did not read on to its end, or a part lacks something that no later part brings, such as the rest of a long line: "Part of what it read is missing, so what it does not mention may exist." The frame says it to the model.
The version is the digest in the receipt; the audit line of each read has it too. No log has a text.

## Why nobody edits the core

A new view of data that Rosetta reads needs only the folder. An error names file, line and correction, or where to go: for another Splunk search a [template](../team-tools.md#splunk-agent-templates), which a tool
can then ask for; for a refused name the operator's lists; for a new source, read or module a request to the product. Writing and sending jobs belong to the [coding loop](0028-coding-loop.md) or [goals](0029-goals.md).

## What useful means

Five tools of 5 to 14 lines, *tried* against this contract: the steps of a failed job with their SMF rows (3 reads; needs a Splunk search for them), the total of a column in a report of 6,000 rows (2), the difference of
two members (2), the key facts of a CICS dump listing (2; the connector looks through 16 MiB), one line of a log over seven generations (8; the list has no dates).

## Commands, and who approves what

By `site_tools.py`:

- **`new`, `check`** (model on site): a folder from a template, and beside it `GUIDE.md`, all that a writer needs, with its tables filled from the contract; form, imports and cases, offline, in the same walls: where the filter cannot be set, nothing runs. The pod has the last word.
- **`try`** (model): [one call on live data](#try-a-draft-on-live-data). It prints the text and writes the reads as a case into the folder; a second try replaces it only while it expects just what the tool of now says of its reads. So no try turns a failing case into a passing one.
- **Merge request** (person): reads one page, `review.md`, written by `check`, compared by the pipeline: purpose, reads, changes, result of each case, and of a recorded one its day, that its data is real, and whether it expects only the tool's own text; what the tool says when half of one read is held back, each read of a case in turn. The project's readers see the recorded reads.
- **`deploy <commit>`** (person, on the bastion): only what was the state of the default branch, so no commit from inside a merged branch (after a fast-forward git shows no difference). The pod judges each tool, in at most 120 s; those that pass go live, the others are named with the case.
- **`status`**: what is offered, what is not and why, version, commit.

**After an upgrade** no tool has a receipt. `airgap:deploy` ends with "Site tools are not offered in this release until you run" and the command with the live commit. Run it after
`prove.sh` says PROVED, also after a way back. The release never waits.

<a id="try-a-draft-on-live-data"></a>
## Try: a draft on live data

A model must write, try on real data and correct, with no person at each step and no key in its hands.

- **Chosen: a chat message through Open WebUI, with the author's own API key.** The Route, the Pipe, its signed groups and the audit tag exist.
- *Tried on the pinned images:* Open WebUI's own list of what a key opens is not enough. With it a key also read its owner's chats and the settings of the Pipe. So our proxy in the pod writes the request.
- Pasted in the browser it needs no key, but a person at each step.
- *Refused:* exec into the agent pod, which has every key; an address of the agent, a new way in; a caller class of the gateways, whose agents get [no users' data](0011-gateway-caller-classes.md).

1. The operator lists the groups of authors; unset, nobody, and nothing of this is rendered. In Open WebUI an admin lets them make API keys.
2. The author signs in, makes a key and gives it to `site_tools.py author`, which keeps it in memory and serves a socket. The model, under another account, has only the socket.
3. A draft, the arguments and the two files, is one text. **Three locks** stand before it. The *proxy* counts as a key whatever is not clearly a browser's session, lets a key reach the chat address alone,
   takes one text of letters, digits, `_` and `-`, and writes the chat request around it. The *Pipe* takes from a key only `/try`, for 8 hours after the key was made; where Open WebUI does not say that a request came with a key, or
   when that was made, there is no draft and nothing else changes. The *agent* checks the signed groups.
4. The agent treats the draft as a question of its author with one call of a tool: same pod, walls, sources, limits, names and audit. No model is asked. An author has one draft at a time, 30 an hour.

**A leaked key** opens for at most 8 hours what its author may read through the contract, 12 reads a draft, under the author's name in the audit. It can use up their refused names. It asks no
model, reads or writes no chat, makes no key, puts nothing live. Out of the group in Open WebUI, it ends at the next request. **All this holds while authors are named.** Without them the proxy's rule and the 8 hours are gone, but not the key: it then opens its
owner's settings, a personal model key among them, until an admin takes the permission from the group. That comes [first](../deploy.md#site-tool-drafts-off), and `airgap:deploy` says when it is still there.

**Groups can be 16 hours old:** they are read at sign-in, and a key can be made at the end of a session of 8 hours. The time of the sign-in cannot be counted from: Open WebUI deletes its row when the provider does not renew a token.

**This changes** [ADR-0007](0007-open-webui-docs-front-end.md) E1, the proxy, and V2, what the Pipe may ask. The model sees what its author reads, on the coding agents' machine too, which changes
[ADR-0011](0011-gateway-caller-classes.md). Not tried: a cluster's Route, a real sign-in provider.

## Reads beside data sets and jobs

UNIX files, call maps, GitLab, the manuals and the general Splunk search (2026-12-30). How the table "never" holds for them:

- **Names.** A `uss_path` is ordinary by the loop's own rule; one put together by the code is a look, also from a `uss_list`, and each refused path counts. A map is one look when one of its names is no ordinary one.
  A project or path of GitLab made up by the code blocks no account: the gateway's list of projects decides.
- **Counts.** Each read is one of the 12. A map opens up to 20 programs in one session, so a call may make 2. The site map [has a count of its own](#the-site-map-as-a-read). A general search makes up to 10 at Splunk; those of tools may use half of the 20 further ones a minute that all callers share: the gateway counts them.
- **Rights.** Offered only while the operator offers every read that the tool declares, to users of every source. GitLab's token and groups and the open fields of the catalogue stay as they are.
- **Data that goes from one source to another.** Reviewed code may make a query of what it read, as the planner may today, to the same places. Each query for `search_code` or `manuals_search` passes the screens
  that the loop has for a query written by the model; one that they refuse is `refused` and is not sent. They look at the text, not at where it came from.
- **The reader's line** adds for the manuals "what a manual says, not what this system holds"; no passage becomes a citation. For a map: "what stands in JCL and load modules, not what ran".

<a id="the-site-map-as-a-read"></a>**The [site map](../deploy.md#site-map) as a read** (2027-01-02). LPARs share one procedure, and a symbol in a DD decides what each of them reads. `site_map` gives the symbols and libraries of one system, from the operators' file.

- **Nobody is asked,** so it is none of the 12 reads, has no audit line, and is bounded by itself: 12 in a call, each with at most the 480 libraries that the file may hold.
- **Which system:** with a [systems file](../deploy.md#systems-file) those that the other reads of this user and question reach. Any other is `refused` in the same way, whether it exists or not, and also where there is no map.
  Without that file there is one connection, and who may read through it may read each library of the map: so any system of the map, and `not_readable` for another. No map is `unavailable`; a system without symbols has empty `symbols`.
- **Names:** a library of the map is ordinary for the further reads of the same call. For the planner no source showed it, so its own requests still follow the site's order of search (S28). A symbol's value, a kind and a name that the code fills in are not: that name is a look.
- **Not `whole`:** a library was left out, because a symbol of it is not defined on that system. Which kind lacks it is not said: a tool has to take each kind for a part.
- **Not given:** other names of a system, purposes, members, conventions and command replies.
- **The reader's line** adds "what the operators wrote, not what the system says".
- **Offered** to whoever is offered a read of data sets, also at a site without a map: a tool can do the rest of its work, and its text says what is missing. Left out, the same tool would come and go with a file.

**Not in the contract yet:**

- Programs and Java classes as text: prose for a reader, without fields to rely on.
- Job logs, pipelines, issues, commits and merge requests of GitLab, and its list of projects: they wait for a tool that needs them.
## Versions

A new read of Rosetta is considered for this contract in the same change. Within a number, things are only added. A new number gives one release of notice in `check` and `status`; then the old tools are left out. Tests hold each field on both connections, FTP
and z/OSMF. If a new Python breaks a tool, its cases show it at `deploy`.

`tests/test_site_tool_contract.py` holds the code to what was published of contract 1, and runs whole tools with their cases as they were:

- **Added:** a read, an argument that may be left out, a field that old cases may lack, a word, a code of `why`, a greater size, a command. It needs only the refresh that the test names.
- **Never within a number,** with or without a release note: anything taken away, renamed or narrowed. That is also a new argument that a read needs, a value that may now be unknown,
  a smaller size, or another sentence for a read that failed, which cases quote.

**Not built:** the release of notice. It must be built together with the first number 2; until then the test refuses another number.

## Refused

- **Plugins inside the agent:** one import has its keys and every user's turn.
- **A free MCP server of the site:** own credentials; reads past rights, masking, limits and audit.
- **Recipes without code:** they join and decode nothing.
- **Tools of Open WebUI:** beside its secrets, outside our screens ([ADR-0010](0010-team-tools-on-open-webui.md)).
- **The site's fork of this repository:** again at every upgrade.
- **A pod for each call, or a runner that fetches from GitLab:** more rights, a way out, a credential.

## The contract

`tool.yaml`: `contract: 1`, `name` (`site_` and up to 27 of a-z, 0-9, _), `description` (300 of letters, digits, spaces and `.,;:()/'%+=#$@-`), `reads` (those it may ask for), `arguments` (at most 6, each with `kind` and `description`, 120 characters).
**Kinds:** `identifier`, `mvs_name`, `mvs_dataset`, `enum`, `integer` as in Splunk templates, and `mvs_member` (`A.B.JCL(X1)`), `job_id`, `job_name`, `text` (1 to 64 printable characters), `system`,
`uss_path` (`/etc/profile`), `gitlab_project` (`group/project`), `gitlab_path` (`jcl/PAY.jcl`).

`tool.py`: `run(reads, …)` with the arguments by name; returns 1 to 20,000 characters. A run has 5 s of the processor, 10 s by the clock and 192 MB; over 1 s it belongs to the [slow ones](#tools-that-hang).

| `reads.` | Arguments | Fields |
|---|---|---|
| `dataset_read` | `dataset` | `lines`: texts |
| `dataset_lines` | `dataset`, `find` (1 to 3 texts) or `from_line` or both | `rows`: `number`, `text`, `hit` (holds a text; else within 3 lines of one); `last`: last line looked at, go on at `last + 1`. With `find` at most 200 rows |
| `dataset_list` | `pattern` | `rows` by name: `name`, `kind` (`library`, `sequential`, `""`; [not closed](#open-words)), `on_disk` (`None`: unknown) |
| `member_list` | `library`, `prefix`? | `rows`, newest first: `name`, `changed` (`YYYY/MM/DD HH:MM` or `""`), `lines` (or `None`) |
| `job_status` | `job_id`, or `job_name` and `owner`? | `rows`, as z/OS lists them: `job_name`, `job_id`, `status` (`INPUT`, `HELD`, `ACTIVE`, `OUTPUT`, `UNKNOWN`; [not closed](#open-words)), `completion` (`RC=0004`, `ABEND=0C7`, else as listed; `""`: none). No date or order: the last run cannot be told |
| `jes_spool_read` | `job_id`, `ddname` (`JESMSGLG`, `JESYSMSG`) | `lines`: of a long log the first and the last; `gap`: how many stand before the part left out (`None`: nothing is) |
| `splunk_search` | `template`, `parameters`: its own, with `earliest`, `latest` (`-4h`, `-1d@d`, `now`), `rows`?; of an SMF search `days` instead | `rows`: the columns of the template's search, as texts. At the row limit (at most 200) or 64 KB not `whole` |
| `splunk_explore` | `form` (`rows`, `top`, `over_time`, `seen`, `compare`, `around`) and the parts it takes in the [general search](0015-splunk-gateway-over-splunk-mcp.md) | `rows`: the columns of the search, as texts. Without a row, at its row limit or with events left out, not `whole` |
| `uss_read` | `path`, `from_line`? | `rows`: `number`, `text`; `last`: go on at `last + 1`; `code_page`. Not `whole` before the end of the file |
| `uss_list` | `path` | `rows`: `name`, `kind` (`file`, `directory`, `link`, `pipe`, `device`, `socket`, `other`), `size` (or `None`), `target` of a link. No date: FTP gives recent ones without a year. Over FTP not `whole` when no hidden name is shown |
| `zos_program_map` | `job` (`A.B.JCL(X1)`) and `step`, or `library`, `member` and `libraries`? (1 to 8 to search) | `rows`, one a call: `program` and its `library` (`""`: the step itself), `how` (`EXEC`, `CALL`, `LINK`, `CICS LINK` …), `name` as called, `to` and `to_library` as found, `certain`, `why` (`""`: `to` was read too, its calls are rows; else why not). [More](#rows-of-a-map) |
| `read_file` | `project`, `file_path`, `ref`? | `lines`. Of a long file the beginning, not `whole` |
| `list_repository_tree` | `project`, `path`?, `ref`?, `start`? | `rows` of one directory: `path`, `type` (`blob`, `tree`, `commit`); `next`: the `start` that goes on, or `None`. [Not `whole`](#pages) while `next` is a number |
| `search_code` | `project`, `query`, `ref`?, `start`? | `rows`: `path`, `text` (some lines around the match), `first_line` (the number of the first of them; which of them matches is not said); `next`. [Not `whole`](#pages) while `next` is a number |
| `manuals_search` | `query` | `rows`: `document`, `page`, `heading`, `text`. The best passages, so never `whole` |
| `site_map` | none but `system`? | `system`; `symbols`: name to value; `rows`, in search order within a kind: `kind` (the site's word), `library`. Not `whole` where a [library is left out](#the-site-map-as-a-read) |

<a id="pages"></a>**Pages.** `list_repository_tree` and `search_code` are not `whole` while `next` is a number, nor where the list ends at the last page that the gateway asks for: there `next` is `None`.
A case that gives a number and says nothing of `whole` reads as not `whole`.

<a id="rows-of-a-map"></a>**Rows of a map.** Of a call inside the same module `to` is that program itself and `name` the place in it. A program that a launcher such as IKJEFT01 starts is a row of the step with `EXEC`.

<a id="open-words"></a>**Open words.** The words of `dataset_list.kind` and `job_status.status` are no closed list: a tool has to expect another one.

Every read of z/OS, and `site_map`, also takes `system`; without it, the system of the question. A Splunk search that takes one has it among its `parameters`. `reads.several([(name, arguments), …])` makes reads together. `reads.now` is the time of the call, the
same in every run, in UTC; z/OS times are local.

<a id="a-read-that-failed-or-was-cut"></a>
**A read that failed or was cut.** Each has `ok` (it was answered), `why` (else `""`), `told` (Rosetta's or its gateway's own sentence on it, or `""`) and `whole` (nothing that was asked for is missing). Unless the code asked `.ok` before, touching any field but `why` and `told` of a read that is not `ok` ends the call with our
sentence. So does an empty `lines` or `rows` of a read that is not `whole`, unless it asked `.whole`. *Not caught:* code that asks and ignores the reply, or concludes from part of
the rows. Only the reader's line warns.

**`why`** is one of eight: `not_readable` (it does not exist, or the user may not read it), `refused` (Rosetta did not send it: a name or a value that cannot be, or that is not allowed), `wrong_kind` (something that this read does not take), `not_one` (several steps of that name),
`not_online` (or its entry does not say), `limit` (no read or no time left, or too large), `too_wide` (the search would read too many events; `told` says what may pass), `unavailable` (no answer, or none that can be used).

**One reply.** The first six reads of the table take any name of 1 to 64 characters; one that cannot be is `refused`. z/OS has one reply for "not found" and "not permitted": `ok` is false and no tool can tell which. A `dataset_list`, `job_status`, `list_repository_tree` or `manuals_search` without a row counts as that reply; an answered search
without a row is `ok`, but from `splunk_explore` not `whole`: it proves nothing.

**Modules,** loaded before the filter: re, json, datetime, calendar, time, decimal, fractions, math, statistics, collections, itertools, functools, operator, string, textwrap, unicodedata, difflib,
bisect, heapq, dataclasses, enum, typing, copy, struct, binascii, base64, hashlib, zlib, csv, io.
`check` refuses others. **Codecs:** ascii, latin-1, utf-8, utf-16, cp1252, cp1255, and EBCDIC cp037, cp273, cp424, cp500, cp1026, cp1140. Python has no cp1047.

**Example** (*tried*). With no generation shown `.rows` ends it: "there is none, or the user may not see it". In a case `question` is how a user would ask it (one line, 300 characters, may be left out); a read is `ok` and `whole` unless it says otherwise; `now` (`2026-01-28T09:30:00`) sets `reads.now`, else it is `2026-01-01T00:00:00`.

```yaml
contract: 1
name: site_last_found
description: Last line that holds a text, in each of the newest generations
reads: [dataset_list, dataset_lines]
arguments:
  base: {kind: mvs_dataset, description: Generation group}
  find: {kind: text, description: Text to look for}
  last: {kind: integer, minimum: 1, maximum: 10, description: How many generations}
```

```python
def run(reads, base, find, last):
    take = reads.dataset_list(pattern=base + ".G%%%%V%%").rows[-last:]
    out = []
    for row, read in zip(take, reads.several([("dataset_lines", {"dataset": row["name"], "find": [find]}) for row in take])):
        if not read.ok:
            out.append(row["name"] + ": not read, " + read.why)
            continue
        part = "" if read.whole else " (in the part looked at)"
        hits = [line["text"].strip() for line in read.rows if line["hit"]]
        out.append(row["name"] + ": " + (hits[-1] if hits else "not found") + part)
    return "\n".join(out)
```

```yaml
- arguments: {base: PAY.LOG, find: RECORDS READ, last: 1}
  reads:
    - read: dataset_list
      arguments: {pattern: PAY.LOG.G%%%%V%%}
      gives: {rows: [{name: PAY.LOG.G0007V00, kind: sequential, on_disk: true}]}
    - read: dataset_lines
      arguments: {dataset: PAY.LOG.G0007V00, find: [RECORDS READ]}
      gives: {rows: [{number: 9, text: RECORDS READ 120, hit: true}], last: 9}
  must_hold: ["G0007V00: RECORDS READ 120"]
```
