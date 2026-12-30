# ADR-0036: A site adds its own read-only tools, and nothing they hold can break the product

- **Status:** proposed 2026-12-30. Nothing of it is built; this record is to be reviewed first. The maintainer: "The main thing for me is to be able to extend the tool loop on site", and "It should
  allow them to extend the product in useful ways, but never break the core product". For these tools alone it reverses one limit of [ADR-0017](0017-tool-directed-research.md#limits-of-the-stage):
  "no registry of plugins or tools, nothing loaded at run time".
- **Unproven:** everything on a real cluster, a real z/OS system and a real model. Where the text says *tried*, throwaway code ran in a locked container of the Python 3.14 base image, on one development
  host, with made-up reads.
- **Context:** The models inside a site sit beside its data and know its reports, naming and habits. We do not. Today a new tool needs a release of ours and a transfer.
- **Decision:** A site's tool is a folder of three files in the site's own GitLab. Its code is a pure function: it asks for reads that Rosetta already has, and makes one text of them. The agent makes
  the reads, with the user's rights. The code runs in a pod that holds nothing and reaches nothing. A person puts it live.

## How it works

1. **The folder.** `tool.yaml`: name (`site_…`), contract number, one description, arguments of the closed kinds that [Splunk templates](../team-tools.md#splunk-agent-templates) have, the reads it may ask
   for, the groups that may use it. `tool.py`: `run(reads, …)`. `cases.yaml`: arguments, recorded reads, what the result must and must not hold.
2. **A call.** The agent sends arguments and the reads made so far. The code runs from its beginning and ends in a result or in "I need these reads". The agent checks and makes them, and sends all
   again. So no state exists between two runs. *Tried:* one run takes about 30 ms, so running again costs less than keeping a session would.
3. **The reads** are a closed list: the z/OS data set, member and job reads, Splunk templates and GitLab reads. Each comes back as typed fields (`lines`, `numbers`, `rows`, `whole`), not as our prose. The
   manuals, programs, free Splunk searches and other site tools are not in it.
4. **One tool in our closed tables.** Loop, logs and metrics know one new name, `site_tool`. The planner writes `site_x`, and code maps it, as it does for a Splunk template.
5. **One pod,** `rag-site-tools`, with the agent's image. It gets the folders from one ConfigMap that Helm does not own, so an upgrade neither needs nor changes it. Off by default: without the site's key no
   object, prompt or log line differs.
6. **Where:** in answers of the chat only. Goals and investigations do not get site tools yet.

## What a site's tool can never do to the product

"Code" in the third column means a release of ours. The tests do not exist yet; each is to fail when its mechanism is taken out, and that is shown once for each.

| Never | What forbids it | Who can change that | Test |
|---|---|---|---|
| **Keep the agent from starting or answering**, by broken YAML, code that does not import or a pod that is away | The agent asks for the list in a task of its own, never at start or in a turn. No answer means an empty list. The rule that empties our catalogue for a missing tool does not see site tools | Code | Agent with a runner that is away, hangs, or sends garbage: start, answer and own reads as without |
| **Take down the runner** by a loop, all memory or huge output | Each run is a new process with limits on time, memory and output, killed from outside. YAML is parsed in such a process too; the server handles the site's files as bytes only | Code | Each hostile tool, then an ordinary call |
| **Flood** by 200 tools | The runner takes at most 100 folders, by name, and names the rest as left out. The agent reads a list of bounded size | Code | 200 folders: 100 judged, the others named |
| **Harm another tool or another user's call** | The process forbids itself every system call but a short list, before it loads the code: no signal, file, socket, process or look into another process. If that cannot be set, nothing is offered | Code | A tool that kills all processes while another runs; a start without the filter |
| **Leave something for the next call** | New process each time, no file can be opened, no state in the protocol | Code | A tool that marks modules, files and shared memory, called twice |
| **Pass for one of ours** | The prefix `site_` is required, and a test keeps our names off it. The agent checks the whole list again and does not trust the pod | Code | A runner that offers `dataset_read`; a tool of ours named `site_…` |
| **Change our prompt text or close a frame** | Descriptions: 300 printable characters without backticks, angle or square brackets or a name of our tools, under a heading that says the site wrote them. Results have a frame of their own and the neutralising of every frame | Code | Our lines byte for byte with and without; a result that spells each delimiter |
| **Crowd ours out of the planning prompt** | Its lines are shortened first and left out first (`ToolLines`) | Code | 200 tools at falling room: ours stay whole |
| **Use up the limits of a turn** | Own allowance: 2 calls and 12 reads a turn; ours keep theirs. A site call gives its planning step back, takes at most half of the time left, and its text gets window space after ours | Calls and reads: operator, up to a constant. Rest: code | A turn whose site tool takes everything; then each of our tools up to its own limit |
| **Stop z/OS reads for everybody** by guessed names | Its reads are marked as looks that nobody asked for. The connector sends those only while less than half of a limit on refused names is used | Code; the limit: operator | A tool that asks for 50 refused names; then a user's own read is sent |
| **Read what its user may not** | It cannot read. The agent makes each read through the checks, limits, masking and audit of its own reads. Offered only to a user who may use every source it declares; an undeclared read is refused | Groups and lists: operator. Rest: code | A user without Splunk; an undeclared read; a name outside the lists |
| **Reach a network, a credential or a model, or write** | Pod: no way out, not even name lookup; no Kubernetes token, no Secret, read-only. Process: see above. No write is in the list of reads | Chart: a release, or who may edit the namespace | Rendered pod and policy; at start the runner tries to open a socket and a file |
| **Change the core's qualification or tests** | The [qualification](../eval.md#tool-research-qualification) removes the runner's address from its environment. Cases of the site have a receipt of their own | Code | Same rows and same requests to the model, with and without |
| **Fail an upgrade** | The ConfigMap is optional and not Helm's. The runner is ready when its server is, whatever the tools do. After the upgrade every case runs again, and a tool that fails is left out | Code | Deploy and `prove` with a folder of broken tools |
| **Stay when it should go** | `off` and `remove` change the ConfigMap. The agent names the version that it listed, and the runner refuses one that it no longer has, also within a turn. An upgrade does not switch it on again | Who may edit the namespace | Off between two calls of a turn; then an upgrade |

*Tried, and it changed the design:* with limits on processes, files and memory alone, one tool killed the call of another user in the same pod and left a file in shared memory. All processes of a pod have
one user here, and a second one is not to be had. With the filter of system calls both failed, the call beside them ended well, and none of 28 broken or hostile tools did more than
end its own call. The filter is about 20 lines for x86-64; on another processor nothing is offered.

**What remains.** These are not forbidden, only made small or visible:

- A tool can be wrong. Its frame says that a program of the site made the text, and the answer names tool and version.
- A description can lure the planner away from our tools. A person reads it, and the core's rows can be run with the site's tools offered, to see whether they still pass.
- A tool takes time and adds load: up to 12 reads a turn beyond ours, in the slots that a turn's further reads already share.
- At most three runs go on at once. A fourth waits up to 10 s and is then told that the runner is busy.
- `off`, `remove` and `deploy` need no restart, but hold only when the cluster has brought the ConfigMap into the pod: about a minute, not tried. Scaling the pod to 0 is at once, until the next upgrade.
- Who may edit the namespace can go round the review. That person can replace the agent too.

## Why nobody has to edit the core

A new view of data that Rosetta can read lies wholly in the folder, with its limits, groups, cases and texts. What it cannot do, and what to do then:

| Wanted | Then |
|---|---|
| Another Splunk search | A [template](../team-tools.md#splunk-agent-templates) in the site's gateway file; a tool can then ask for it |
| A data set, DD name or project that is refused | The operator's lists; never a tool |
| A new source, a new kind of read, a library that Python does not bring | A request to the product, with the case that failed for want of it |
| Writing, sending a job, a schedule, memory between calls, a call to a model | Not as a tool. Programs belong in the [coding loop](0028-coding-loop.md) or [goals](0029-goals.md), jobs on a schedule in the site's own pipeline |

An error names the file, the line and the correction, or says that the contract does not allow it and which row of this table applies. So the dead end is told, not found by trying to change the core.

## What useful means

Five tools, written against a trial of the contract, each 5 to 11 lines, with made-up reads:

| Tool | Reads | Carried? |
|---|---|---|
| Steps of a failed job with their SMF rows | 3: two job logs, one Splunk template | Yes, where the site has a template for the SMF rows |
| Total of a column in a printed report | 4 for 500 rows, 200 lines each | Yes. A report on the spool only where its DD name is listed |
| Difference of two members | 2, of 5,000 lines each | Yes |
| Key facts of a CICS dump listing | 3 in 60,000 lines | Yes, within the part that the connector looks through (16 MiB and a few seconds). An unformatted dump is work for [IPCS](0032-dumps-read-by-ipcs.md) |
| One line of a log over seven generations | 8: one list, seven searches | Yes, by absolute generation names. The list gives no dates, so "seven days" means the last seven |

**The first contract was too narrow, and was changed.** It counted a tool's reads against the turn's own limits. With the shipped two z/OS calls three of the five could not end, and the first left no z/OS read
for anything else. So tools have an allowance of their own. It also gave them a list as the planner sees it, at most 50 rows: of 90 generations the tool then took the wrong seven. So a tool gets
a read up to the connector's bounds, and a result made from a cut read is marked as not whole, whatever the code says.

## Versions of the contract

- `contract: 1` stands in every `tool.yaml`. It fixes the reads with their fields, the arguments, the limits, the modules at hand and the rules of the cases. Within a number things are only added.
- **What we promise:** a new number does not end the old one. The old one is carried for at least 12 months and two releases after it, whichever is longer. Recorded tools of every carried
  number run in our tests, so we cannot break one unseen.
- **What we do not promise:** a new Python or changed words in a text. That is why every tool's cases run again after each upgrade.
- **What an author sees:** from the first release with a successor, `check` and `status` name the tools with the old number, the release that ends it and what to change. `check` of the new release runs before
  the upgrade against the same folder. After the end the tool is left out with that sentence, and the rest goes on.

## Who approves what

| Step | Who | What |
|---|---|---|
| Write | Model on site | The folder, from a template. `check` runs the cases offline; `try` runs one call on live data and records its reads as a case |
| Check | Machine, in the site's pipeline and again in the pod | Form, declared reads, each case, and each case once more with every read unavailable: the tool must say so and not fail. The pod decides |
| Decide | Person, on the merge request | The whole diff; description and groups; the reads it may ask for; the result text of each case. Recorded reads are data of the site: everyone who may read the project sees them |
| Go live | Person, `deploy` | Takes only a clean commit on the default branch, shows what is new, changed and gone, then what is offered and what is not and why |

*Later:* the version of a tool is a digest of its three files. It stands in the answer's list of reads, in the audit line of each read and in `status`;
`which <version>` finds the commit in the site's repository. The log names tool, version and a code, never a text of the tool, its cases or its result.

What makes the merge a person's is the protection of the site's default branch. `deploy` only checks that the commit is there.

## Refused

- **Plugins inside the agent.** One import has the agent's keys, its memory and every user's turn. No check of code undoes that.
- **A free MCP server of the site.** It would need credentials of its own, and would read with its rights and not the user's, past masking, limits and audit. It would also be a service that somebody must run.
- **Recipes without code.** A list of reads with a pattern for the output joins nothing and decodes nothing: none of the five tools fits. Extended until they fit, it is a programming language that no model knows.
- **Tools or functions of Open WebUI.** They run beside its secrets, and their answers leave the agent's screens and citation checks ([ADR-0010](0010-team-tools-on-open-webui.md)).
- **Changes in the site's fork of this repository.** An image is built outside the gap, and every upgrade would meet them again.
- **A pod or Job for each call.** Stronger walls, but something must then hold the right to create pods, and a start takes seconds.
- **The runner fetches from GitLab.** It would need a way out and a credential.
- **Code that the model writes and runs within a turn.** Nobody would have read it.

## Consequences

- One pod more, with at most 1Gi, and one key that names the site's folder. No new image and no new dependency.
- The typed fields of the reads become a promise to others. A change of a read must keep them for each carried contract.
- The filter of system calls is security code of ours. It belongs in one small file with the hostile tools as its tests.
- To be decided by the maintainer: the allowance of 2 calls and 12 reads; the 12 months; whether the core's rows with the site's tools offered must pass before `deploy`, or are only shown.
