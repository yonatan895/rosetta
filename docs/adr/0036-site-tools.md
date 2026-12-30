# ADR-0036: A site adds its own read-only tools, and nothing they hold can break the product

- **Status:** proposed 2026-12-30, revised after an independent review. Nothing is built. The maintainer: "It should allow them to extend the product in
  useful ways, but never break the core product". For these tools alone it reverses one limit of [ADR-0017](0017-tool-directed-research.md#limits-of-the-stage): "no registry of plugins or
  tools, nothing loaded at run time".
- **Unproven:** everything on a real cluster, z/OS system or model. *Tried* means: throwaway code in a locked container, with made-up reads.
- **Context:** The models inside a site know its data. A new tool needs a release.
- **Decision:** A site's tool is a folder in its own GitLab. Its code is a pure function: it asks for reads that Rosetta has, and makes one text of them. The agent makes the reads, with the
  user's rights. The code runs in a pod that reaches nothing. A person puts it live.

## How it works

1. **The folder:** `tool.yaml`, `tool.py`, `cases.yaml`, by the [contract](#the-contract).
2. **A call.** The agent sends the arguments and the reads made so far. The code runs from its beginning and ends in a text or in "I need these reads". The agent makes them and sends all again, so no
   state exists between two runs. *Tried:* a run takes about 30 ms.
3. **One name in our closed tables,** `site_tool`. The planner writes `site_x` and code maps it, as for a Splunk template. If a template has that name, it wins and the tool is left out.
4. **One pod,** `rag-site-tools`, at most 1Gi, with the agent's image. One ConfigMap, not Helm's, holds for each tool `tool.yaml`, `tool.py` and a **receipt**: the digest of the two and the release in which the
   cases passed. The three together have at most 48 KiB a tool, for at most 20 tools. An author over it reads "site_x: 51,200 bytes of 49,152. Shorten tool.py or make two tools".
5. **The cases stay in GitLab.** Recorded reads are too large for a ConfigMap, and more people may read that. `deploy` sends them to the pod, which judges and keeps nothing.
6. **Off by default:** without its one key no object, prompt or log line differs. Only in chat answers, not goals or investigations.

## What a site's tool can never do to the product

"Code" means a release of ours. The tests are still to be written; each must fail without its mechanism.

| Never | What forbids it | Who can change that | Test |
|---|---|---|---|
| **Keep the agent from starting or answering** | The agent asks for the list in a task of its own; no answer is an empty list. The rule that empties our catalogue for a missing tool does not see site tools | Code | Runner away, hanging, sending garbage |
| **Take down the runner** | Each run is a new process with limits on time, memory and output. YAML is parsed in one too | Code | Each hostile tool, then an ordinary call |
| **Harm another tool, call or user, or leave something behind** | The process is started by exec, with nothing of the pod's environment. Before it loads the code it gives up all but a few system calls: no signal, file, socket or process. Where that fails, nothing is offered | Code | A tool that kills all processes beside another call; one that marks shared memory |
| **Pass for one of ours, change our prompt or close a frame** | Prefix `site_`; descriptions in a closed alphabet, without a name of ours, under a heading that says who wrote them; an own frame. The agent checks the pod's list again | Code | A runner that offers `dataset_read`; our lines byte for byte; a result with each delimiter |
| **Crowd ours out of the prompt** | At most 20 tools. Their lines are shortened first and left out first (`ToolLines`) | Code | Falling room: ours stay whole |
| **Use up a turn** | Constants: 2 calls and 12 reads, inside the 20 z/OS and 30 live reads of a question (S34); what ours may still use of those is kept free. A call takes at most half of the time left, gives its planning step back, and its text gets room after ours | Code | A greedy tool; then ours up to their limits |
| **Open names for our own tools** | Its text names nothing. Only the lines of the reads made for it do | Code | A tool that prints computed names; the planner's read of one is refused unsent |
| **Stop z/OS reads for everybody** by guessed names | An argument that names a data set or a job passes the loop's own naming rule. A read of exactly that argument is an ordinary read. Any other is a look that nobody asked for, sent only while less than half of a limit on refused names is used | Code; the limits: operator | A guessed argument; 50 refused names, then a user's own read is sent |
| **Read what its user may not** | The agent makes each read, with its checks, masking and audit. A tool is offered only to a user who may use every source it declares; an undeclared read is refused | Groups and lists: operator | A user without Splunk; an undeclared read |
| **Take a failed read, or an empty cut one, for an answer** | [The contract](#a-read-that-failed-or-was-cut) ends the call | Code | Each example with every read failed, and with every read cut and empty |
| **Reach a network, a credential or a model, or write** | No way out of the pod, no token, no Secret, read-only; no write among the reads | Chart, or who may edit the namespace | Rendered pod; at its start the runner tries a socket and a file |
| **Change the core's qualification** | It [runs](../eval.md#tool-research-qualification) without the runner's address | Code | Same requests to the model with and without |
| **Fail an upgrade** | The ConfigMap is optional. The runner is ready when its server is. Without a receipt for the running release a tool is not offered | Code | Deploy and `prove.sh` with broken tools |
| **Stay when it should go** | `deploy --none` empties the ConfigMap, `deploy <commit>` replaces the whole set. The agent names the version it listed, and the runner refuses any other. An upgrade brings none back | Who may edit the namespace | Emptied between two calls of a turn; then an upgrade |

*Tried:* with limits on processes, files and memory alone, a tool killed another user's call and left a file in shared memory. With the filter of system calls none of 28 broken or hostile tools
did more than end its own call, nor did 13 more of the review. The filter is for x86-64; elsewhere nothing is offered.

**What remains:**

- A tool can be wrong. One of the trial lost the cents of 6,000 amounts; only a case with the total shows that.
- A description can lure the planner away from our tools. `deploy` shows the core's rows with the site's tools offered, or "not run"; they may fail.
- All tools together may use half of a limit on refused names: of the default 12, others keep 6. After two refused names of a user, tools read no new name for them for 15 minutes.
- A site whose own z/OS limit is 20 leaves the tools none.
- `deploy` holds once the ConfigMap has reached the pod: about a minute, not tried.
- Who may edit the namespace can go round the review, but can replace the agent too.

## What the reader sees

Code writes this line, not the model: "[Site tool observation] site_last_found, version 3f9c2a1b04de: computed by a program of this site, not read from a source. It rests on:" and then the reads with their outcomes.
If one was cut, it goes on: "Part of what it read is missing, so what it does not mention may exist." The frame tells the model the same.
The version is the digest in the receipt; the audit line of each read has it too. The log never has a text.

## Why nobody edits the core

A new view of data that Rosetta reads needs only the folder. An error names file, line and correction, or a row here:

| Wanted | Then |
|---|---|
| Another Splunk search | A [template](../team-tools.md#splunk-agent-templates); a tool can then ask for it |
| A data set or job that is refused | The operator's lists |
| A new source, read or module; GitLab; a spool file other than the two job logs | A request to the product, with the failing case |
| Writing, sending a job, a schedule, memory, a call to a model | Not as a tool: [coding loop](0028-coding-loop.md), [goals](0029-goals.md) or the site's pipeline |

## What useful means

Five tools of 5 to 14 lines, *tried* against this contract:

| Tool | Reads | Limits |
|---|---|---|
| Steps of a failed job with their SMF rows | 3 | Needs a Splunk search for them |
| Total of a column in a report of 6,000 rows | 2 | One read brings up to 256 KB |
| Difference of two members | 2 | The same |
| Key facts of a CICS dump listing of 60,000 lines | 2 | The connector looks through 16 MiB. An unformatted dump needs [IPCS](0032-dumps-read-by-ipcs.md) |
| One line of a log over seven generations | 8 | The list has no dates: the last seven, not seven days |

With the turn's own two z/OS calls the last could not end, and the others would leave our tools none: hence an allowance. A tool also gets whole lists: with the planner's 50 rows it took the wrong seven of
90 generations.

## Commands, and who approves what

One script on the bastion, `site_tools.py`:

| Step | Who | What |
|---|---|---|
| `new`, `check` | Model on site | A folder from a template; form, imports and cases, offline. Not the last word: older Python, no filter |
| `try` | Model or person who may exec into the agent pod | One call on live data. The agent pod makes the reads, with the service users of every read, an audit tag of its own and the rules above. It writes a case into the folder on the bastion, nothing in the cluster |
| Merge request | Person | Reads one page, `review.md`, which `check` writes and the pipeline compares: purpose, reads, changes since the live version (without a cluster: the default branch), result of each case, what to look at. Whoever may read the project sees the recorded reads |
| `deploy <commit>` | Person | Only from the default branch. The pod judges each tool; those that pass go live together, the others are named with the case |
| `status` | Anyone with the namespace | What is offered, what is not and why, version, commit |

**After an upgrade** no tool has a receipt. `airgap:deploy` ends with "Site tools are not offered in this release until you run" and the command with the live commit; `status` says the same. Run it once
`prove.sh` says PROVED, and after a way back. Until then the tools are away; the release never waits.

## Versions

Within a number, things are only added. A new number gives one release of notice: `check` and `status` name the old tools and what to change. Then they are left out and named. Tests hold
each field on both connections, FTP and z/OSMF. A new Python can still break a tool; its cases show that at `deploy`.

## Refused

- **Plugins inside the agent:** one import has its keys and every user's turn.
- **A free MCP server of the site:** credentials of its own, and reads past the user's rights, masking, limits and audit.
- **Recipes without code:** they join and decode nothing.
- **Tools of Open WebUI:** beside its secrets, outside our screens ([ADR-0010](0010-team-tools-on-open-webui.md)).
- **The site's fork of this repository:** every upgrade meets it again.
- **A pod for each call:** something must hold the right to create pods.
- **A runner that fetches from GitLab:** a way out and a credential.
- **Code written and run within a turn:** nobody has read it.

## The contract

`tool.yaml`: `contract: 1`, `name` (`site_` and up to 27 of a-z, 0-9, _), `description` (300 characters), `reads` (those it may ask for), `arguments` (at most 6, each with `kind` and `description`, 120 characters).
**Kinds:** `identifier`, `mvs_name`, `mvs_dataset`, `enum`, `integer` as in Splunk templates, and `mvs_member` (`A.B.JCL(X1)`), `job_id`, `job_name`, `text` (1 to 64 printable characters), `system`.

`tool.py`: `run(reads, …)` with the arguments by name, and returns a text of 1 to 20,000 characters. A run has 5 s and 256 MB.

| `reads.` | Arguments | Fields |
|---|---|---|
| `dataset_read` | `dataset` | `lines`: texts |
| `dataset_lines` | `dataset`, `find` (1 to 3 texts) or `from_line` or both | `rows`: `number`, `text`, `hit` (holds a text; else it stands within 3 lines of one); `last`: last line looked at, go on at `last + 1`. With `find` at most 200 rows |
| `dataset_list` | `pattern` | `rows` by name: `name`, `kind` (`library`, `sequential`, `""`), `on_disk` (`None`: unknown) |
| `member_list` | `library`, `prefix`? | `rows`, newest first: `name`, `changed` (`YYYY/MM/DD HH:MM` or `""`), `lines` (or `None`) |
| `job_status` | `job_id`, or `job_name` and `owner`? | `rows`: `job_name`, `job_id`, `status` (`INPUT`, `HELD`, `ACTIVE`, `OUTPUT`, `UNKNOWN`), `completion` (`RC=0004`, `ABEND=0C7`, else as listed; `""`: none) |
| `jes_spool_read` | `job_id`, `ddname` (`JESMSGLG`, `JESYSMSG`) | `lines`: of a long log the first and the last |
| `splunk_search` | `template`, `parameters` | `rows`: the columns of the search, each a text |

Every read also takes `system`, at a site with several; without it, the system of the question. `reads.several([(name, arguments), …])` makes reads together. `reads.now` is the time of the call, the
same in every run. It and the pod's clock are UTC; z/OS times are local.

<a id="a-read-that-failed-or-was-cut"></a>
**A read that failed or was cut.** Each has `ok` (it was answered), `why` (a code, else `""`) and `whole` (nothing that was asked for is missing). Touching another field of a read that is not `ok` ends the call with our
sentence, unless the code asked `.ok` before. So does an empty `lines` or `rows` of a read that is not `whole`, unless it asked `.whole`. *Not caught:* a conclusion
from part of the rows, such as "no ended run" when a cut list shows others. Only the reader's line warns.

**Modules,** loaded before the filter: re, json, datetime, calendar, time, decimal, fractions, math, statistics, collections, itertools, functools, operator, string, textwrap, unicodedata, difflib,
bisect, heapq, dataclasses, enum, typing, copy, struct, binascii, base64, hashlib, zlib, csv, io.
`check` refuses any other: "tool.py line 3: socket is not in the contract". **Codecs:** ascii, latin-1, utf-8, utf-16, cp1252, cp1255, and EBCDIC cp037, cp273, cp424, cp500, cp1026, cp1140. Python has no cp1047.

**Example** (*tried*). In a case a read is answered and whole unless it says otherwise (`ok`, `why`, `whole`).

```yaml
contract: 1
name: site_last_found
description: Finds the last line that holds a text in each of the newest generations of a data set
reads: [dataset_list, dataset_lines]
arguments:
  base: {kind: mvs_dataset, description: The name of the generation group}
  find: {kind: text, description: The text to look for}
  last: {kind: integer, minimum: 1, maximum: 10, description: How many generations}
```

```python
def run(reads, base, find, last):
    names = reads.dataset_list(pattern=base + ".G%%%%V%%")
    take = names.rows[-last:]
    if not take:
        return "No generation of " + base + " is in the catalog."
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
  must_not_hold: ["not found"]
```
