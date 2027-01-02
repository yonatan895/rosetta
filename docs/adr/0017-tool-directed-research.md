# ADR-0017: Tool-directed research, a bounded model-directed loop that reads site sources on the answer path

- **Status:** accepted 2026-12-03, last amended 2026-12-31. The stage and each of its tools are off until a site
  switches them on. A part marked (proposed) is built and waits for the maintainer; where it names a key, it is off
  until a site sets that key. A date without another word is the day on which the maintainer accepted that part.
  - R1 to R5 are accepted in principle (2026-12-19), with the wording of R2; the rest of their text is not.
  - The texts of S14, S19 to S30 and S46 to S56, for a missing identifier and for the chat summary were accepted with
    these parts, S19 and S46 word for word. So were the wording of the ledger (D7) and, on 2026-12-22, the sentences on
    the usual window in D3 and in S13, point 10.
  - This shorter wording changes no decision (proposed).
- **Numbers:** D1 to D10 are the decisions, G1 to G8 their guarantees. Numbers with F, R, S and T, and G9 to G21, came
  with later amendments and stand under the decision that they change.
- **Owners:** what a turn does, its states and codes: [agent.md](../agent.md#tool-directed-research). Settings and the
  steps that switch a tool on: [deploy.md](../deploy.md#owui-tool-research). Qualification:
  [eval.md](../eval.md#tool-research-qualification).

## Context

Why the stage exists, and what had refused it before.

- An answer made at most one read of a site source, and code chose it from the user's words (ADR-0012 D1). Splunk and
  GitLab could be reached only from Team-model chats ([ADR-0010](0010-team-tools-on-open-webui.md)), whose answers have
  none of the agent's screens, citation checks and labels.
- A question about a failure needs a chain: read the member, follow the name it points to, look at the events, then read
  the manual on the identifier that turned up. The maintainer asked for "multi-step answers, where the agent can
  actively probe gitlab/splunk/zos/other platforms using tools".
- Three records had refused it on purpose. [ADR-0003](0003-zowe-mcp-read.md): "untrusted text could steer reads".
  ADR-0010 and [ADR-0011](0011-gateway-caller-classes.md) D4: a loop of our own is "a new orchestration layer". This
  record reverses them for one bounded stage and says what replaces the protection that each gave. `ROADMAP.md` had
  closed read-only tool calling; that choice is reversed too.
- Such an answer does not fit the 270 s of an ordinary request, in which nothing was sent before the first word (D6).

## Terms

The words that the decisions use.

- **Step:** one planning call and what it returns: `done`, one tool call, or several calls named together (F1).
- **Tool:** one read of one source, as its bridge or gateway defines it. A search of the manuals is a tool here.
- **Observation:** the typed result of a read of a site source (ADR-0003 decisions 5 and 6). A search of the manuals
  gives ordinary excerpts, not an observation.
- **Ledger:** the list of every call of the turn with its outcome. The agent writes it, and it opens the answer.

## Decision

The model may choose the next read of a turn from a closed list of read-only tools, inside fixed limits; code checks,
makes and records every read.

### D1. A stage of its own, in which the model chooses the next read

What runs, what the model may decide and what it sees (last changed 2026-12-25).

1. **Place.** The stage runs after the first search of the manuals and before the answer's prompt is built. A turn runs
   this stage or research mode ([ADR-0013](0013-research-mode.md)), never both, and it runs without candidate selection
   unless S54 keeps it. Every answer level may use the stage (S52 to S56).
2. **The loop.** Plan, check, call, record, and again. A planning reply asks for one read, or for several under F1.
3. **Step 0.** A data set that the question names is read first, by code, as in an ordinary turn
   ([ADR-0012](0012-zos-dataset-read-pilot.md)), and counts as the first z/OS call. So a model that plans nothing useful
   still leaves the evidence of an ordinary answer. A request with the `tool_research` field gets this read only while
   `dataset_read` is listed; a turn at an answer level gets it wherever z/OS reads are on and permitted.
4. **What the model chooses.** A tool of the turn's list and its arguments. It cannot name a host, a URL, a credential,
   a collection, a filter, an effort, a limit or a number of steps.
5. **The reply** is one strict JSON object, `{"done": true}` or `{"tool": "<name>", "args": {…}}`. Anything else ends
   the loop, and nothing in it is repaired.
6. **What a planning call reads.** The searched texts, the tools that can still be called, the calls made so far, and
   parts of the excerpts and observations of this turn. No chat history and no image.
7. **When nothing is planned.** A question that screens as a trap gets no planning call and no read beyond the ordinary
   one. The same holds when the first search finds nothing that can be quoted, except as proposed below.

**Why.** A stage beside research mode leaves that mode's prompt and measurements alone, and a question that needs only a
search does not pay for a list of tools. A JSON reply works with every served model; native tool calling depends on
parser switches of the engine, which the platform owns.

**Refused.**

- *Native tool calling:* the reason above.
- *More actions in research mode's stage,* or *research and then tools in one turn:* the first changes a prompt that is
  being measured, the second needs two budgets and two stop rules.
- *Open WebUI's own loop with the manuals search as a tool* (refused in ADR-0007 and ADR-0013 too): the answer leaves
  the agent's screens, citation checks, observation rules and trace.
- *No change, the user steers from turn to turn:* the maintainer directed otherwise.
- *An orchestration library:* forbidden, see [the limits of the stage](#limits-of-the-stage).

#### Every answer level may use live tools (S52 to S56)

The model list has low, medium and high only; there is no entry for live tools (2026-12-24). It replaces D10's one extra
entry, which was the user's consent to a slower turn and the place where the mode's secret was checked. Since the [group
rule](#proposed-amendment-live-tools-are-permitted-by-group) that entry no longer decided who may read.

- **S52.** The proofs are asked on every call: the mode's own secret with one audit tag, a stream, and a proven group
  for each source, which is asked again before each read.
- **S53.** Without the proofs the turn is an ordinary one: no refusal, and no sentence about it. The agent's log says
  when a proven user is outside a source's groups. A request with the `tool_research` field is still refused with a 4xx.
- **S54.** Code decides from the question's words whether a planning call is made; no model is asked, and the words
  never permit anything. A question that names a thing of the site or a time always plans; one that asks what
  documentation says never does; any other plans above low, or in a chat that has read a live source, and keeps
  candidate selection.
- **S55.** A level may lower the number of planning calls and never raise it. The limits on reads are the site's, the
  same at every level.
- **S56.** One stage a turn: this one, or research mode's at high.

What was read decides what a turn is: one that read nothing live is an ordinary turn, with an ordinary answer record.
An answer that was given names of the site (S23, S30) makes the turn a live turn too, also when nothing was read
(ADR-0005).

*Refused:* planning every question at every level (one more model call before the first word of every plain question);
asking a model whether to plan (the same price); keeping the entry; telling the user each time that live tools are not
permitted (noise; the log has it). *Later:* when most questions of a site need a live source, or a planning call becomes
cheap, the rule by words can go.

#### Answers without an excerpt

Accepted, and both keys on by default since 2026-12-30: the maintainer found the answers too reluctant where live data was
there and no excerpt supported it. A deployment whose model fails the rows of these keys turns them off.

With `TOOL_RESEARCH_WITHOUT_EXCERPTS_ENABLED` and a live source in the list, a first search that finds nothing no longer
ends the turn. The maintainer: "Even if there isn't sufficient evidence in the corpus, the agent should be able to
explore and provide answers grounded in our data."

- The turn is answered from its observations when at least one holds the source's own text. An empty member, file or
  listing says nothing. A completed Splunk search counts also without rows, because that is its finding; of a general
  search the finding is only that it found nothing (S46).
- Otherwise the turn ends as before, with the list of its reads. The stop for a trap stays. The key needs
  `ANSWER_OBSERVATION_EVIDENCE_ENABLED` (D7).

*Refused:* lifting the stop for every turn (a change of default, and a list with only the manuals search has nothing to
explore). *Put off:* a line that tells the planner that no excerpt was found; its text needs the maintainer's approval,
and the empty frame shows it already.

#### Codes that a read showed

With `TOOL_RESEARCH_CODE_LOOKUPS_ENABLED` (accepted 2026-12-30, off) the codes that stand beside a failure in the reads, and whose entry no
excerpt holds, are looked up by code after the loop, at most four, by a fixed rule and without a model. The first search cannot
know them, and a planner that forgets one leaves its meaning to the model's memory.

*Refused:* the site's data before the manuals for every question about the site. In two blind readings today's order gave the
better answer more often.

#### Earlier reads named to the planner (proposed)

With `TOOL_RESEARCH_EARLIER_READS_ENABLED` a planning call also gets the names, outcomes and times of reads that the
ledgers of earlier answers state, and never their text. So a follow-up can name the same member again.

- The list authorises nothing. Every read passes the same list of tools, name rules, limits and allowlist as one that
  was named without it. A planning prompt that the list does not fit is built without it.
- (accepted 2026-12-25) While the security product decides, a data set must be named by what the turn holds before it is
  read. A data set on this list counts as named, with any member of it and on its own system only; of a pattern only the
  first qualifier counts. The heading had told the planner so, while the check refused the right read. The list names no
  job.
- Chat history is not signed, so a forged ledger can name a data set or a project. That read still has to pass the list of
  tools, the name rules, the limits, the bridge's limits on refused names or the gateway's list, and the security product.

#### A reply cut by the length limit (proposed)

With `LLM_LENGTH_RETRY_ENABLED` a planning reply that the length limit cut is asked for once more in the same step, with
twice its room and inside the stage's time. A second one ends the loop as `plan_length`.

<a id="proposed-amendment-several-reads-per-planning-step"></a>
#### Several reads in one step (F1 to F8, proposed)

`TOOL_RESEARCH_READS_PER_STEP` (default 1, up to 8) lets one planning reply ask for several reads. One planning call for
each read is most of such a turn's time, and reads whose targets are already named do not wait for each other.

- **F1.** The reply may be `{"reads": [{"tool": …, "args": …}, …]}` with one entry up to the key's number. More, or any
  other form, ends the loop.
- **F2.** One clause in the planning prompt allows it, for independent reads only. The clause is sent only above 1.
- **F3.** Each read is checked alone, in the order named. A refused one is not made and stops neither the others nor the
  loop. When all are refused, the loop ends for the first one's reason.
- **F4.** The first read of a step is made at once. Each further one takes a slot of its source, counted for each agent
  pod: `TOOL_RESEARCH_ZOS_IN_FLIGHT` and `TOOL_RESEARCH_SEARCHES_IN_FLIGHT` (2), `TOOL_RESEARCH_SPLUNK_IN_FLIGHT` and
  `TOOL_RESEARCH_GITLAB_IN_FLIGHT` (1), each up to 8. A z/OS read keeps its slot until its request to the bridge has
  ended, because the agent cannot end a session of the bridge. So one read that hangs holds back the pod's further z/OS
  reads (accepted 2026-12-18).
- **F5.** Observations, ledger and prompts keep the order named, whatever order the reads end in.
- **F6.** Each read keeps its own time limit. A read that has started is not cut by the stage's time, only by the
  answer's reserve. One that still waits for a slot when the stage's time is over is not made, and the stage ends.
- **F7.** Each read has its own audit line, span and entry in the turn record. Refused reads are counted.
- **F8.** Each read counts against the limits of D2; the reply counts as one planning call.

*Open:* whether a read that was refused beside others that ran gets a line of its own in the ledger. Today it is counted
and not shown.

#### A step that made no call is planned again (R1 to R5)

`TOOL_RESEARCH_REPLAN_ENABLED` (off). A reply whose reads were all refused, or that was no action, ended the loop
although steps and time were left. The same prompt again would bring the same reply, so the next one has to say what
happened.

- **R1.** The loop plans again when the reply was no action, or when every read was refused for its form, as a repeat,
  or because its tool had no call left while another had. Never after the trap screen, a request for a search that was
  already withdrawn as fruitless, a second cut reply or a failed planning call, and never when a limit ended the whole
  loop.
- **R2.** The next prompts hold one line for each such step: the sentence that the ledger has for the reason, and
  nothing of the model's reply.
- **R3.** Once in a row. A second such step ends the loop for its own reason; a step that made a call starts the count
  again.
- **R4.** Every new try is an ordinary step under the limits of D2. When a limit comes before its planning call, the loop
  ends for the reason of the step that made no call, as without the key, and never as `step_limit`. A planning call that
  was made and failed ends the loop for its own reason.
- **R5.** Each refused read is recorded with its step and reason, whatever the keys (2026-12-27).

While `TOOL_RESEARCH_GUIDANCE_ENABLED` is on, S21 and S22 stand in the place of what R2, R3 and R5 tell the planner, and
this key has no effect. When that key becomes the default, this one goes.

#### A template's name in the tool's place

`{"tool": "<template>", "args": {…}}` is read as `splunk_search` with that template, when both are offered to the user
(2026-12-25). The name says which search is meant and no argument is changed, so this repairs nothing. A tool's name is
always the tool's.

*Refused:* a sentence in the prompt instead (the model may still write the form); accepting a wrapper around the
parameters too (not seen, and each further form is a grammar of its own).

#### The planner sees and remembers (S41 to S45)

`TOOL_RESEARCH_NOTES_ENABLED` (off; 2026-12-24). A planning call saw only the first characters of a read, so the line
that names the next member was lost when it stood further on, and it did not see what an earlier call had concluded.

- **S41.** A read or excerpt that is longer than its place is shown as its start and the lines that hold a name, number, code or
  time of the question, the call, a note or another read. Lines are numbered, and the text says how many are not shown.
  Code chooses them, without a model. A row that is not there whole does not count as shown: a result reads `complete`
  only when every row is there whole. A CI job log keeps its end.
- **S42.** A planning reply may add up to six short remarks, each on up to five lines of a read. Code keeps a remark
  only when the prompt showed those lines and the source wrote them, and copies the lines itself. A bad remark is
  dropped; the call beside it is judged as if the remark were not there. Later prompts of the turn show at most 4,000
  characters of them, as data.
- **S43.** When there are more excerpts than places, those of the latest search stand first.
- **S44.** The room for reads in the answer's prompt is shared evenly; a read that needs less leaves the rest to the
  others. The reads get no more room than before, and no question is refused because of this key. A planning prompt that
  does not fit is built as with the key off before the loop ends for its size.
- **S45.** The answer model gets no remark: it is a model's words and could be read as a fact.

*Refused:* a longer start of each read (more tokens in every call, and a later line is still lost); a summary by a model
(one call for each read, and a model's words in place of the source's); remarks in the answer's prompt, until a
measurement shows that the chosen lines are not enough.

#### An investigation (S47 to S51)

`INVESTIGATION_READS` (0, off; up to 30; 2026-12-24). Tool research reads for one answer and forgets what it thought. A
problem with several possible causes needs them held side by side, reads that tell them apart, and an end that says what
the reads show and what they do not.

A message at level high that starts with the word `investigate` starts a round. It is a second stage of our own code:
steps of one planning call and up to three reads, one after another, then checks and a report written by code. A round
has at most 30 live reads, 20 of them on z/OS, and 20 model calls. It starts only on a person's message.
Splunk, GitLab and the manuals keep the limits of their own keys.

- **S47.** The log is the state. The answer opens with a folded log of the question, the causes, the reads and the
  notes; `more` or `continue` under it starts the next round from it. Prompts of ordinary questions never get the log's
  causes and remarks.
- **S48.** Only a line that was read in this round is evidence. The model names a read and a line, and code copies the
  line. A line of an earlier round is a pointer to read again. A manual says how z/OS works and not what happened, so no
  note can rest on one.
- **S49.** Code decides the word of the verdict. "Best supported by the checks" needs a line under every statement, none
  against the cause, a whole read that could have ruled it out, no other cause that fits, and a start that is not after
  the failure. Otherwise it is "Likely" or "Not found". Code cannot see a wrong cause with evidence in good form, so the
  report stays an unverified draft.
- **S50.** A round ends when its reads, time or model calls are used, z/OS refused the logon, two names in new libraries
  were refused or not found, a source was busy or silent twice in a row, no source is left, two steps brought no note,
  or two replies in a row were unusable. The log or the report says which.
- **S51.** The answer is never lost. A round without a note or a usable verdict, or one that fails, is answered as tool
  research answers, from the reads made so far, also without an excerpt. The verdict's call may use a quarter of the time
  kept for the answer.

*Not decided:* a plan that the person confirms first, and one investigation at a time for each pod.

### D2. Fixed limits, each with one outcome

What bounds a turn (last changed 2026-12-24). The highest values are constants in code, and a site's keys go up to them.

| Limit of one turn | Default | Highest | Key |
|---|---|---|---|
| Planning calls | 6 | 30 | `TOOL_RESEARCH_MAX_STEPS` |
| Reads of all site sources together | 12 | 30 | `TOOL_RESEARCH_MAX_SOURCE_CALLS` |
| z/OS reads | 2 | 20 | `TOOL_RESEARCH_MAX_ZOS_CALLS` |
| Splunk searches | 2 | 8 | `TOOL_RESEARCH_MAX_SPLUNK_CALLS` |
| GitLab reads | 2 | 12 | `TOOL_RESEARCH_MAX_GITLAB_CALLS` |
| Searches of the manuals that the model writes | 2 | 4 | `TOOL_RESEARCH_MAX_SEARCHES` |
| Time of the stage | 20 s | 900 s | `TOOL_RESEARCH_STAGE_BUDGET_S` |
| Tokens of a planning reply | 8,192 | 32,768 | `TOOL_RESEARCH_PLAN_MAX_TOKENS` |

- **Defaults.** Raising the highest values changed no default. A site tries a longer chain with a key and not with a
  release; a new default is its own decision, on measurements.
- **What counts.** Step 0 is a z/OS read and no planning call. A refused or failed call counts, except under S22. A
  search that the bridge refuses for its text (`not_in_code_page`) sent nothing to z/OS: it counts in the total and not
  as a z/OS call. A member read with the members it uses counts as S34 says.
- **Time of the stage.** One budget for all steps, checked before each planning call and each read. A planning call is
  cut when the time is over. A read that has
  started is not cut by it: that would not stop the Splunk job or the FTP transfer, and the call was counted already.
- **The answer's time is safe.** The agent does not start unless the stage's time and the answer's reserve together are
  below the operation deadline (D6). No call is waited for once that reserve begins, so a slow read shortens the
  investigation and never the answer, and the ledger says that it did not finish.
- **Room.** All reads share one part of the model's window, a quarter unless the [limits file](../deploy.md#limits-file)
  says otherwise. A read that does not fit is cut at the end of a line, marked, and stated as `truncated`. A planning
  prompt that does not fit ends the loop, never the turn.
- **The end of the loop.** `done`, a limit, no tool left to offer, an unusable reply, a call that the agent itself
  refuses or that repeats an earlier one, or a failed planning call. Then one answer call is made with all that was
  read. Nothing is repaired or retried, apart from R1, S13 (point 11), S22 and the cut reply of D1.
- **A limit is stated.** When a limit ends the loop, the last line of the ledger names it from a closed list, also when
  the model would have stopped by itself. The line says which limit was reached, not that the model wanted another step.
- **Searches of the manuals.** New excerpts are added up to the cap of ADR-0013 D4. A search that finds nothing new ends
  the loop. With the key for answers without an excerpt on, it only takes the search away for the rest of the turn
  (proposed).
- **Failures.** A read that its source refuses, that finds nothing or gets no answer is an observation that says so, and
  the loop may go on. Only a failed first search or an expired deadline ends the turn.
- **A source that failed one question** (S57 to S59, proposed 2026-12-31). They act only on a source whose limit is above the
  default of 2, since a deeper loop would ask on. They close the source and not the loop, unlike S50; the ledger lists
  the failed calls.
  - **S57.** A z/OS name that neither the user, the site's own names nor a read gave goes to the bridge as a look, which
    is sent only while less than half of the names that may be refused is used
    ([ADR-0012](0012-zos-dataset-read-pilot.md)). A name that stands only in an excerpt is one, and so is a member
    that the model made up. A name that was given or read goes on.
  - **S58.** A source that timed out twice in a row is closed for the rest of the question. Any other outcome is an answer
    and starts the count anew; the reads of one step end in any order, so a timeout beside an answer does not count.
    A reply that asks for a closed source costs its step and does not end the loop.
  - **S59.** After one refused logon z/OS is closed for it, at a site with several connectors that connector alone.
  - **For a tool of the site** ([ADR-0036](0036-site-tools.md)) a closed source is closed too, and its reads close one only by a
    refused logon: their timeouts do not count and their answers do not start the count anew, since how slow they are is that tool's doing.
- **S14.** A search by the model that fails is one line in the ledger, and the turn goes on without further searches
  (2026-12-22). The reads beside it are kept. Before, it lost the whole turn.

**Refused.**

- *A deadline alone:* it would allow any number of calls against shared quotas.
- *A loop that runs until the model says done.*
- *Ending the loop at the first call that a source refuses:* "not found, try the member it points to" is the case the
  stage exists for.

**The limits file** (2026-12-24). One optional file, `limits.yaml`, sets limits that were constants, for the whole
release. It takes only the limits of one table in code, each within its range. A limit that protects the z/OS account
cannot be raised there; the two on refused names may be switched off (proposed 2026-12-26,
[ADR-0012](0012-zos-dataset-read-pilot.md#amendment-proposed-2026-12-22-tool-groups-and-no-name-lists)). The file never
holds a secret, a permission, a model, prompt text or anything that has a key in `airgap.env`; the highest values above
stay in code.

### D3. The sources' own reads, through their bridge or gateway

Which reads exist, and who decides what they return (last changed 2026-12-30).

The agent holds a closed table of four sources: z/OS, Splunk, GitLab and the manuals. A fifth is a new decision record.
A turn is offered only tools that the bridge or gateway registers and the operator lists in `TOOL_RESEARCH_TOOLS`
(empty). The bridge and the gateways stay the authority: the agent adds checks and never removes one.

**A source that is late** (amended 2026-12-30, decided by the maintainer; before, the list was all or nothing and fixed
until a restart). A source that gives no list takes away its own tools alone. The agent and the worker of the goals ask it
again beside the questions, with pauses that grow to a minute, and offer its tools once it answers. So for a short time
after a start there may be fewer tools than listed. A turn keeps the tools that it began with, and a source that goes away
later keeps its tools: reads of it fail with their reason.

A wrong configuration still turns the mode off until a restart: an unknown name, a list without a listed tool, a refused
token, an address that is no such source.

| Tool | What the model gives | Who decides what comes back |
|---|---|---|
| `dataset_read` | one exact data set or member name | the bridge: its lists or the security product (ADR-0012) |
| `member_list` (proposed) | an exact library, and optionally the first characters of the members | the same |
| `dataset_list` | a pattern of names with a named first qualifier | the same |
| `dataset_lines` | one exact name, with a text to find, a line number or both | the same |
| `job_status`, `jes_spool_read` (proposed) | an exact job id, or a job name, also with its owner; for a file of it, the DD name | the bridge: its job lists or the security product (ADR-0012 D7) |
| `zos_program_text` (proposed) | one exact load library and member, which text of it, a section and an offset | the same as for `dataset_read`. A key of its own offers it, not the list of tools ([ADR-0030](0030-program-reader.md)) |
| `zos_java_text` (proposed) | one exact path of a z/OS UNIX file, the class in it, a method, a line or an offset | z/OS alone. A key of its own offers it ([ADR-0031](0031-java-reader.md)) |
| `zos_program_map` (proposed) | one exact member of a load library, and up to 8 exact libraries; or one exact member with JCL, and a step's name | As `zos_program_text`, for each program it reads, and as `dataset_read` for each member of JCL. A key of its own offers it beside that tool ([ADR-0033](0033-call-map.md)) |
| `splunk_search` | the name of a template and its typed parameters | the gateway writes the search ([ADR-0015](0015-splunk-gateway-over-splunk-mcp.md)) |
| `splunk_explore` | a request of checked parts | the gateway writes the search (S46) |
| `read_file`, `read_job_log` | an exact project with a path or a job number | the gateway: its project list, read-only ([ADR-0014](0014-gitlab-team-token-gateway.md)) |
| `search_code`, `list_repository_tree`, `list_pipelines`, `list_pipeline_jobs` (proposed) | an exact project, with a text, a folder or a pipeline's number | the same |
| `list_issues`, `get_issue`, `list_issue_notes` (proposed) | an exact project, with words, a state and labels, or an issue's number | the same |
| `list_commits`, `list_merge_requests`, `get_merge_request`, `get_merge_request_diffs` (proposed) | an exact project, with a branch, a path and times, words, a commit id or a merge request's number | the same |
| `list_projects` (proposed) | words of a name, or none | the same |
| `manuals_search` | one query | the ordinary search, after the query checks of ADR-0013 D3 |

- What the model reads about a tool is text of this repository or of the operator, never output of a source.
- `uss_read` and `uss_list` take the exact path of a file or a directory in z/OS UNIX ([ADR-0035](0035-unix-files.md)).
- A query for the manuals can be made from text that was read. So such text also reaches the embedding endpoint, but no
  log.
- The line of a fixed Splunk search tells the model to use one day unless the question needs more, and to search again
  with more days when nothing is found (2026-12-22). The only number shown was the longest window, which invited a search of all of it. It is advice: code fills in nothing.
- For a job that is named it says 7 days (accepted by the maintainer 2026-12-29). In a test with 30 invented failures one day often missed the run
  asked about, the further searches used up the limit, and nothing showed how the job usually ends. A number of days in the question comes first.

**Refused.** *A client that offers whatever a server lists:* a change of the server would widen the list. *SPL written
by the model* (ADR-0015 D2). *Showing the model the site's list of data sets:* it turns a read by exact name into a
listing; S20 shows the few names that fit.

<a id="zos-lists-lines-and-jobs"></a>
#### Lists, lines and jobs on z/OS

Four kinds of read beside the read of one member. ADR-0012 owns what the bridge sends, bounds and shows; each is one
z/OS call of D2.

- **`member_list`** (proposed). A name in a list is data: it is read only by a read of its own, under the usual checks.
  A list longer than `TOOL_RESEARCH_LISTING_ROWS` (50) is cut and stated as `truncated`. It replaces D3's "member
  listing stays excluded".
- **`job_status` and `jes_spool_read`** (proposed). Whether a job ended, and with which code, stands in its status and
  log. A job is read only when its id stands in the question, an excerpt or a read of this turn. Its name, and the owner if one is given,
  must stand in the user's messages, a read of this turn or the site map. An excerpt gives a manual's example, and its lookup
  answered that no such job was found, about a job nobody had asked for. This asks where a name comes from, not which it is.
- **What guards the jobs.** A job id inside a read passes that check, and two short names are often ordinary words, so the bridge's own lists or
  the security product are the guard.
- **`dataset_list`** (2026-12-24). Without it the planner could only guess whole names. While the security product
  decides, the first qualifier must stand in the question, an excerpt, an observation or a name that the site gives; the
  rest may be the model's. A manual's example passes that check, and the bridge's limits on refused names bound what it
  can cost. A list, a member list and a read are three calls, so a site that lists this tool raises the z/OS limit to 4
  or more.
- **`dataset_lines`** (2026-12-24). A planner that saw a cut read had no way to the rest. The text looked for is a
  model's, so it stays inside the untrusted frame; ledger, logs and response give only the data set's name and counts.
  While the tool is listed, a name that the site map placed keeps its place for the whole turn, until a call shows that
  it is not there.

*Refused for `dataset_list`:* a list that costs no call (each is a session on z/OS); list, member list and read in one
call (the choice between names is the planner's, and the answer must show it); raising the default of 2. *For
`dataset_lines`:* a search by the agent itself after a cut read (the model decides what it needs next); several data
sets in one call (each is a read with its own permission).

<a id="s20"></a>
#### Names of the site and corrections (S20 to S24)

`TOOL_RESEARCH_GUIDANCE_ENABLED` (off; 2026-12-23). Asked for a parmlib member, the planner read the library that the
manuals name, was told only that the read was refused, and could not recover.

- **S20.** The planner and the answer see at most eight names of the bridge's own lists that fit the question or a read
  that was tried. This is no listing of z/OS: they are the operator's configuration, shown only to users whom the groups
  permit, and a name shown permits nothing. No name of these lists, or of the map of S25, is written to a log, except the
  target of a read in its audit line.
- **S21.** A request that brought nothing is explained with one fixed text of its kind and at most three close names.
  The text says only what is known: z/OS answers alike for a name that is missing and one that may not be read. No close
  name is given while the bridge holds new names, and nothing else of the model's reply is repeated.
- **S22.** A step that made no call for one of the reasons in R1, and a request that its source refused before a logon, a
  search or any other call, each take one of the turn's three corrections, and the loop goes on. What R1 excludes, the
  trap screen above all, still ends it. A job that the bridge denies counts as a read, because the bridge learns the
  job's name from z/OS. A request refused in that way takes no place under D2's limit for its source, only in
  the total of all reads; any other refusal counts as a read. After the third correction the ordinary rules hold again.
- **S23.** When no read of the turn brought the member that was asked for, the answer names the site's fitting names as
  configuration, not as evidence, and must not give a manual's example as the site's own.
- **S24.** Nothing here makes a request that the planner did not ask for, or loosens the bridge's limits on refused
  names; under S28 code may choose another library for it. An example in one of the agent's own texts never counts as a
  named data set.

#### The site map (S25 to S30, S60)

`SITE_MAP_FILE` (none; needs the key above; 2026-12-23). Where the security product alone decides, there are no lists to
take names from. A site has naming rules and system symbols; a model applies such rules unreliably, and code does not.

- **S25.** One file of the site says where to look: systems with their symbols, kinds of library in search order, a
  default system. It permits nothing. S20's lists are used where nothing of it fits. The map is shown only in a turn that
  may read z/OS data sets, so to nobody outside the permitted groups.
- **S26.** Code replaces the symbols; only exact names reach a prompt, the bridge or z/OS. A name with a symbol that the
  system does not define is not used there. A symbolic name in a text that was read is given to the planner as its exact
  name, unless the JCL sets that symbol itself.
- **S27.** Code picks the entries that the question names; the file is never shown whole. Of others the planner sees only the kind (S60). A tool that the site wrote may ask for the
  symbols and libraries of one system ([ADR-0036](0036-site-tools.md#the-site-map-as-a-read)). A question that names no
  system is about the one the user named last, else the default, and goes on to the libraries of the others when those of
  that one were tried (2026-12-29). With no default, or when the question seems to name a
  system that the file does not have, no library is placed and the answer asks. Only the user's own messages decide. The answer says of
  which system it is, and why.
- **S28.** The planner may name a kind of library in place of a data set, and code puts in the site's first library not
  yet tried. The same happens to a manual's own library name that neither the user nor a read gave. The answer states a
  replaced name. A full name in the question is read as asked.
- **S29.** After a miss the planner is given the next library of the order, one name only (but S60); after the last one, in a question
  that names no system, the first one of the next system. Every exact name of the map on the turn's systems counts as named;
  nothing else is loosened.
- **S30.** The answer gets the entries as the site's convention, never as a citation. A stored command reply comes with
  its age, or with the statement that its age is not known.
- **S60** (proposed 2027-01-02). The user need not give a library's full name.
  - Each planning prompt that offers a data set read lists every kind of library. The model chooses the kind, code makes the
    name, and the answer states the choice. A kind that the file does not have is refused unsent.
  - For a member without a kind the model may name several kinds in one request. Code looks in them in that order, one system
    after the other, by member lists first: one z/OS call, at most 12 reads. The first member found is read; others of that
    name are stated and not read. Two kinds without a member are asked back.
  - What such looks know is worked out from all calls of the turn. None asks twice, and a repeated or overlapping one gives what
    was found. "First" is said only when every library before it was seen not to hold the member; where the first holder
    cannot be read, no other member stands for it.
  - Each refused name counts as a z/OS call, and after two in the turn a look sends none but to a library that can be read. So a
    question has no more names refused than it has calls, as with one kind after the other.
  - The file may give a pattern with products and kinds. Loading makes the kinds of it, so it opens no name that a list of the
    same libraries would not.

A manual's default library is no longer tried first, so a search through three libraries makes at most three refused
names, below the bridge's four for one person.

<a id="proposed-amendment-a-member-is-read-with-the-members-it-uses"></a>
#### A member with the members it uses (S31 to S38)

`TOOL_RESEARCH_FOLLOW_ENABLED` (off; 2026-12-24). A job is a chain of members, and with one member for each planning
call a question spent its steps on names that code can read off the text. This changes D2's count of z/OS calls and D1's
one read for each action, for one call of a question.

- **S31.** An argument of `dataset_read`, `"with_members": true`, once a question and as the only read of its reply. It
  is no new tool.
- **S32.** Code follows only names that stand in a text that was read, by fixed rules. It guesses none: a name that it
  does not understand is listed as "not followed", with the reason.
- **S33.** One call makes at most 12 reads, member lists included, 4 levels deep, one after another and no member twice.
  It ends at the first refused logon, the second refused name and the second read without an answer, and says so.
- **S34.** The call counts as one under the site's keys. Its members count only against the fixed highest values:
  whatever a site sets, one question makes at most 20 z/OS reads and 30 live reads. A call whose first member brought
  nothing was one ordinary read, and the question may ask again.
- **S35.** Each member is an ordinary read, with the caller's group, the bridge's checks, an audit line and a ledger
  line.
- **S36.** Reader and models get a map of the names: read, not found, refused, not followed or not reached, each with
  the place where it stands. It says how much of a member the model got. A member of which fewer than 240 characters would
  remain is left out and named so.
- **S37.** Where the security product decides, z/OS answers alike for a member that is missing and one that may not be
  read, so nothing is concluded from the reply. A library that gave a member or its member list in this question can be
  read, and a miss there is "not found". In any other library a miss counts as refused. A library that refuses its
  member list counts as one refusal more and is not asked again, and a member found after it says that this library could
  not be checked. Code asks for a member list
  early enough that misses rarely count.
- **S38.** An error in the following never ends the turn. The member asked for stands as an ordinary read, and the
  answer says that its names were not followed.

A site that turns this on should set `ZOS_FTP_MAX_SESSIONS` (2 is a start); without it nothing bounds the sessions of
all questions together. Generation data sets, program source, and names inside control members or after `DD *` are not
followed.

*Refused:* a read in each library in place of member lists (more logons, and the first two libraries look like refused
names); telling "missing" from "not permitted" by a second command in the same session (two violations for each real
refusal); a higher z/OS limit instead (a planning call for each member, and names chosen wrongly); a new tool (every
list, group rule and qualification for the same reads); one FTP session for all members (it holds the session while
others wait).

<a id="s13"></a>
#### Search templates of the site (S13, proposed)

The four fixed Splunk templates answer only what a release foresaw. The operators of a site know its indexes, fields and
macros, and one template of theirs can read several feeds in one search.

1. A template is offered only when its `offer_to_agent` is true. The mark is the operator's word that every user of this
   source may read all that the template can return.
2. A marked template keeps to bounds that the gateway checks at start-up: parameters of closed kinds, at most 6; an enum
   of at most 64 values (accepted 2026-12-24; sixteen made a site write several templates where one would do); short plain descriptions; no unverified macro; a valid example. One
   outside them stops the gateway.
3. The agent reads the marked templates from the gateway at start-up. One that it cannot show is left out and counted in
   the log.
4. The model names a template and parameters through `splunk_search` and never writes a search. ADR-0015's rules and
   D2's limit hold.
5. The description is the operator's text, shown under a heading that says so. One fixed sentence asks the planner to
   prefer the one template that answers in the fewest searches.
6. One template may read several allowed indexes; subsearches stay forbidden.
7. `lag_s` says how late a feed is. The answer then says that the end of the window may be incomplete.
8. Ledger and audit name the template and the window, never a parameter's value. The model is told the values inside the
   frame of the rows: rows seldom say what was searched for, and it then declined to answer from them.
9. The gateway's probe runs each marked template's example once at the site.
10. With `default_earliest` the template's line tells the model the usual start of the window (accepted 2026-12-22). The
    model still gives the times. It needs no new run of D8: the run plays the repository's own templates, and none of
    them sets the key.
11. A site marks up to `splunk.max_templates` of them (12, up to 200; accepted 2026-12-24). A prompt shows twelve whole
    and the others by name and first sentence; code chooses by shared words. The list shrinks step by step before it
    would end the planning. A refused call of a short-listed template shows its whole line and does not end the loop.

200 ordinary templates take about 7,700 tokens this way, and 41,000 if all were shown whole.

*Refused:* every template of the site (audiences differ); templates only in a release (field names and macros are a
site's knowledge); a second tool for them (two limits for one kind of call); a gateway limit on rows of each kind, for
now (the template can do it).

*Refused for the number of templates:* no number, the marks alone (one mistaken edit would fill every prompt); a tool
that searches the templates (one more step for each question, and a model does not ask for what it does not know of);
one form of the list for the whole turn (it filled the window before the first read).

*Not built:* a qualification question for each template of a site; other words for the answer model, which is told of
every template that its rows are SMF records; a word that names the source of each template (worth it if the runs show
wrong picks among similar names).

#### The general Splunk search (S46)

`splunk_explore` (2026-12-24). Templates answer what an operator foresaw; a question with another grouping, period or
source ended in "no template fits".

1. The model sends a request of checked parts, and the gateway writes the search over the sources and fields of the
   site's catalogue ([ADR-0015](0015-splunk-gateway-over-splunk-mcp.md)). It is a second Splunk tool because it is
   another kind of call.
2. It shares the limit, groups, timeout and audit tag of `splunk_search`. The model still writes no SPL.
3. The agent checks the form and the characters, the gateway the names, kinds and price.
4. A refusal before anything was asked of Splunk can be corrected (S22). One after a count in the index is a call. The
   reason that the planner reads names catalogue names, numbers and times only.
5. A value from a result can return only as a value, in quotes that the gateway writes.
6. Its line in the prompt holds at most 6,000 characters of the catalogue and gives way before the templates do.
7. Users see form, sources, times and field names, never a value. A result that left events out, found no rows or comes
   from the index's own counts proves nothing (S19).
8. Its qualification has four rows (D8).
9. The answer's rules for Splunk text have a second wording for it, because "a fixed search" and "not seen in that
   window" are not true of it.

*Not built:* percentages, and pairing the start and end of one job.

<a id="proposed-amendment-2026-12-24-a-gitlab-code-search-and-three-lists"></a>
#### The code search and the lists of GitLab (proposed)

A question names a job or a program, seldom a file. The planner could read a file or a log only when its exact path or
number stood before it, so it stopped where a person would search. ADR-0014 D4 owns who sees what.

1. The four are written by hand as the two reads are; nothing is taken from what a server lists. Arguments are exact:
   anything else is `invalid_arguments` without a call.
2. The text to find is the model's. It passes the checks of a query for the manuals (ADR-0013 D3). A refused one ends
   the loop with `code_search_refused` and is not planned again. It stands inside the untrusted frame alone, never in the
   ledger, a log, the audit line or the response.
3. The agent keeps the rows that one planning prompt shows and says at which row the same request goes on. A search or
   list that finds nothing is an answer, and shows only that this one found nothing.
4. The planning text "Ask only for a read whose exact target is named" would forbid every search. While one of the four is
   listed, it says that a search or list needs its project named, and that a path or number it shows counts as named.
5. Each is one GitLab call of D2. From a job's name to its log are five, so a site that lists them sets
   `TOOL_RESEARCH_MAX_GITLAB_CALLS` to 5 or more; the default stays 2.
6. While none is listed, every prompt keeps its bytes. Listed, a model also reads their tool lines, the sentence of
   point 4, and one rule for answers that hold a list. The qualification has six rows for them (D8); the longest gates
   only where the site allows five calls.

*Refused:* one tool over whatever the gateway lists; a search over all projects (the model would choose among projects
that nobody named); the whole tree of a repository (thousands of rows, of which a prompt shows a few dozen).

<a id="proposed-amendment-2026-12-27-issues-of-gitlab"></a>
#### Issues of GitLab (proposed)

Whether a fault was seen and solved before stands in issues, which no question names by number. The rules of the code
search hold for the three issue tools too. ADR-0014 D4 owns who sees what.

1. Words and labels of an issue search are the model's. A refused one ends the loop with `issue_search_refused`.
2. A search that finds nothing says which project, words, state and labels it looked for, and that comments and
   confidential issues are not among them. The ledger names the project and the state, never the words.
3. A read of comments holds as many as the gateway gives, up to 20, so that a long discussion costs few calls. A planning
   prompt shows the first of them, the answer is written from all, and both say when more exist. A goal (ADR-0029) has only
   what it was shown, so its read keeps only that. A comment cannot pass for another one: a line that looks like a
   comment's first line, or like one of ours that says where a text ends, gets a mark.
4. From words to the comments are three calls of D2, so a site that lists them sets `TOOL_RESEARCH_MAX_GITLAB_CALLS` to 5;
   the default stays 2.
5. While none is listed, every prompt keeps its bytes. Listed, a model also reads their tool lines, "issue number" in the
   sentence on named targets, and one rule for answers that hold an issue. The qualification has three rows for them.

*Refused:* the comments within `get_issue` (a read of unknown length); an issue search over all projects.

<a id="proposed-amendment-2026-12-27-changes-of-gitlab"></a>
#### Changes of GitLab (proposed)

"What changed before this failed" is answered by the history of a file. The rules of the issues hold for the four tools
of changes too. ADR-0014 D4 owns who sees what.

1. The way is: the commits of a branch or path until a time, the merge request that a commit came by, its changed lines.
   That is three calls of D2. A commit's own message does not name its merge request reliably, so GitLab is asked for it.
2. Words of a search of merge requests are the model's. A refused one ends the loop with `merge_search_refused`.
3. A file whose lines were cut or not sent says so under its name, and an answer may not conclude from it that something
   was not changed. No changed line can pass for the name of another file.
4. An answer calls a change the cause of a failure only when the changed lines and the error fit together.
5. While none is listed, every prompt keeps its bytes. The qualification has four rows for them.

*Refused:* the lines of a commit without a merge request (one more tool; such a commit is named, with its time); the
comments on merge requests.

<a id="proposed-amendment-2026-12-27-projects-of-gitlab"></a>
#### Projects of GitLab (proposed)

People say "the payroll repository" and not its path. The rules of the code search hold for `list_projects` too. ADR-0014
D4 owns who sees what.

1. It is the one read without a named target. Its ledger line says that the permitted projects were searched, and not for
   which words.
2. A project that it shows counts as named. While it is listed, code checks that the path of every GitLab read stands in
   what the user typed, in what a source gave (an excerpt, the lines of a read that are its source's own) or in the site map.
   A read that an earlier answer or round lists names its project and nothing more. No word of the model names one: not its
   requests and replies, and not a line of ours that repeats them. `answer_tools.NamingTexts` is the one list of these texts.
3. Any other path is not sent. The model is told so and plans once more, also without a key for that; a second time the
   loop ends with `project_not_named`. Investigations and goals refuse such a read and go on.
4. Several matches are shown, those with the words in their name first. The model takes the one that the question fits
   best or asks, and the answer names the path that was used.
5. A search that finds nothing says for which words, and that other projects may exist that cannot be read here.
6. Refused words end the loop with `project_search_refused`. The search is one call of D2, so a site that lists it raises
   `TOOL_RESEARCH_MAX_GITLAB_CALLS` by one, to 6; the default stays 2.
7. While it is not listed, every prompt keeps its bytes and no path is checked. The qualification has two rows for it.

*Refused:* `get_project` (it adds only topics and a count of issues); a path that code completes or corrects; a search of
code or issues over all projects.

<a id="proposed-amendment-2026-12-24-the-system-of-a-zos-read"></a>
#### The system of a z/OS read

With several z/OS systems (`ZOS_SYSTEMS_FILE`; 2026-12-25) a planner would have to choose one, and a wrong choice gives
a correct-looking answer about the wrong system. ADR-0012 owns the connectors.

- Code decides which systems a turn may read, from the user's words, groups and the site map. The planner picks among
  those with the argument `system`. An answer, an excerpt or a text that was read never adds one.
- **A question that names no system** (2026-12-29) may be read on all systems of its user. Until then code chose the default
  and kept to it: a thing on another system ended as not found, and a planner that named the right one was refused. Now code
  chooses where a request without `system` goes: to the system that the user named last in the chat, else to the one that the
  turn's own reads show, else to the default.
- **What that one does not have** (2026-12-29). What it does not show, or gives no answer to, is looked for once on each
  other connector, in the same step; an empty list is a miss too. After a refused logon there is no such look: systems may share the users of one
  security product, which suspends a user after a few. A call map is made only where it is asked for: it is many reads.
- Such looks belong to the call that missed: they count among the z/OS reads of a question, not among the planner's calls. They leave
  half of the refused names to people (ADR-0012).
- With a site map alone there is one connector and nothing to look on by itself. The planner is offered the libraries of the next
  system instead.
- A question that names a system is read there and nowhere else.
- When no system is known, no z/OS read is made and the answer opens with one question to the user. The other sources go
  on.
- A turn's limits count over all systems; reads in flight count for each connector, so one that hangs takes no slot of
  another.
- Each z/OS name is written `SYSTEM:NAME`. A read that found nothing says that this holds for that system. The answer
  says which system was read and why, unless the question named it, and on which systems nobody looked.
- The qualification of D8 has no row for this. A site with several systems asks questions of its own first.

*Refused:* asking in every turn that names no system (most sites have a default); reading on every system at once, before one
has missed (more logons, and refused names that nobody asked about); leaving the look on the other systems to the planner (one more
planning call for each, and a model that stops at the first miss); a system's name in the tool's name (the list would grow with
the site).

### D4. Who asks, and what is recorded

No read without a signed-in user, and no text of a source in a record (last changed 2026-12-24).

1. **Proof.** The stage runs only for a request with the mode's own secret, which the docs Pipe holds, and exactly one
   well-formed audit tag. The secret opens no source: each source has its own switch and its own guard.
   Accepted (2026-12-03) is that every role that may sign in, and every admin role, is approved for that source; G11
   (proposed) puts the user's groups in its place. A request that
   names the mode without them gets the same fixed 422 as a site with the mode off, so a caller that goes around the
   Pipe learns nothing.
2. **One secret on every call.** With the mode on, the Pipe sends the mode's secret, and it admits the ordinary z/OS
   read too. Switching z/OS reads off, or revoking the mode's secret, stops that read; revoking the z/OS read's own
   secret does not.
3. **The audit tag** is a keyed hash of the user. It goes with every call and into every audit line. It says who asked
   and permits nothing. Its key is that of the z/OS reads while they are on, so a user has one tag everywhere; otherwise
   the mode has its own.
4. **The agent is a second caller of each gateway,** `service:rag-agent`, with its own secret and limits beside Open
   WebUI's. Neither is accepted as the other. The gateway uses the tag where it uses the user's hash, so each search
   belongs to a person. This works only while a gateway reads with one shared credential; one with a token for each user
   has none for this caller. (Accepted 2026-12-28, ADR-0010: Open WebUI's way ends, and the agent is the one caller.)
5. **Records.** One audit line for each call: request, step, source, tool, outcome, code, size and tag, and for z/OS the
   name. Arguments for Splunk and GitLab stay in the gateway's own log. Planning replies, queries and text that was read
   enter no log, span or feedback record.
6. **Feedback.** A turn with a live read, and a chat that holds one, writes no answer record. With
   `FEEDBACK_LIVE_AND_FAILED_ENABLED` (off; 2026-12-23) it writes one with the target, outcome, time and size of each
   read and none of its content. The project team may read it, although the team is wider than the groups of a source
   ([ADR-0005](0005-answer-feedback-data-boundary.md)).
7. **Chats** may then hold text of Splunk and GitLab as well as of z/OS (ADR-0007 S1 to S4). The site's owner confirms
   that this is covered before a tool is switched on.

**Refused.** *The user's own token, sent on by the Pipe:* the right end, but the access token has no groups and no
audience for a gateway yet (ADR-0010 TD6). *Open WebUI's gateway secret for the agent:* the gateway could not tell its
callers apart. *The request's id alone:* a read without a person.

#### The user's groups (G10)

The docs Pipe reads the user's groups from Open WebUI's group table and states them, signed for this one request
(2026-12-22). Several models, a model key for each department, and tools for each group all ask the same question: which
groups is this user in?

1. The Pipe states facts and selects nothing. What a group permits is configuration of the agent.
2. The signature covers the route, the audit tag, the exact body, a time and a random number. Its key is a Secret of its
   own.
3. No statement, one that fails a check, a table that cannot be read, two groups of one name, or a list that is too
   long: no groups.
4. One place in the agent reads the groups. The user's own token (T9) would replace what fills it and change nothing
   else.

This reverses two refusals of 2026-12-03: a role header signed by Open WebUI, and groups read in the Pipe. The statement
still proves only that the Pipe read this from Open WebUI. That is the database that this path trusts anyway, and an
admin can add any user to a group without the key. It names no person and no role. Whoever can read the key can state
any group and leaves no trace in the group table.

**It rests on one condition.** The identity provider always sends at least one group value. A returning user whose claim
is missing or empty keeps every stored group without a time limit, and the product cannot see that ([how to test
it](../deploy.md#user-group-names)).

**When a right ends.** A group taken away in Open WebUI counts from the next question. One taken away at the identity
provider counts from the next sign-in; a session lasts at most 8 hours.

*Refused:* the login token, as above; a plain list beside a fixed secret (one captured request would let its holder
state any group); one entry in the model list for each group (the entries multiply with the models).

<a id="proposed-amendment-live-tools-are-permitted-by-group"></a>
#### Live tools are permitted by group (G11 to G13, proposed)

The maintainer directed this on 2026-12-22 and approved its shape; this text still waits for them.

**G11.** `ZOS_TOOL_GROUPS`, `SPLUNK_TOOL_GROUPS` and `GITLAB_TOOL_GROUPS` name the groups that may use a source. Unset
permits nobody. A key is required while its source is on, so an upgrade neither widens a source nor silently loses it.

1. The agent decides for every question, and again right before each call. A turn may use what the site's switches, the
   listed tools, the model's own tools and the user's groups all permit.
2. Every admin role of Open WebUI must be in the key. An admin can install code in that pod, and nothing at run time can
   stop it.
3. A user who is refused gets the documentation answer. A request with the `tool_research` field for which no live tool
   is left also gets one fixed line that live tools are not permitted for the account; an ordinary question says nothing
   (S53). Neither names a source, a group or a target.
4. Chats are not shared while a source is on for only some of the people who may sign in.
5. `/v1/answer` has no signed-in user and reads no source.

**The premise.** Every member of a source's groups may already read, with their own account, all that the source can
return here. The repository cannot check this; the site records it and looks again when a group or a list changes.

**Why.** It replaces the rule that every sign-in role must be approved for a source. One person who may sign in and may
not use a source kept it off for everybody. It replaces the role tiers too.

*Refused:* the tiers (T1); role lists beside the keys (two statements of one fact); taking the old keys' values over (a
role approved for sign-in would become a permission that nobody stated); ending the direct way of Team models (it takes
a working function from sites that use it). *Later:* each key goes when the user's own token reaches the source. *It
does not protect* from an Open WebUI admin, or from a member who copies what they read.

#### Role-tiered capabilities (T1 to T11, never built)

One entry in the model list, one Secret and one gateway profile for each group of users. Accepted 2026-12-03 and never
built. G11 (proposed) stands in its place: with several models the entries multiply, and one group list for each source
says the same with one key.

| | What it said | Now |
|---|---|---|
| T1 | Open WebUI grants a tier's entry to groups, and that grant is the control | No entries. Open WebUI's stored state stays the control on this path (G10) |
| T2, T3 | The agent knows the tier from its secret; one block of settings for each, at most 4 | Not built |
| T4 | Everybody in a tier may already read all that it returns | Holds for the groups of each source (G11) |
| T5 | One credential and gateway profile for each tier | Not built. The agent is one caller of each gateway |
| T6 | What an Open WebUI admin can do is stated as trust | Holds, see below |
| T7 | Live text does not reach another group through a shared chat | Holds (G11, point 4) |
| T8 | Audit lines name the tier | Not built |
| T9 | The user's own token replaces what fills the groups, and changes no consumer | Holds |
| T10 | One z/OS scope; another needs a bridge of its own | One connector for each z/OS service user (ADR-0012) |
| T11 | How long a right lasts after it was taken away | Holds as measured (G10) |

**T6.** An Open WebUI admin can change groups and grants, read chats, and install a function that reads every secret of
the pod. No control of this repository prevents that. An admin cannot add a tool, turn a switch on, widen what a source
returns here, or raise a limit. So the most an admin can do is let more people read what the site has already opened,
and every admin must be allowed to read all of it.

**T9.** When the access token carries groups and has an audience for each gateway, a separate record lets the Pipe send
it, which reverses ADR-0007 V2, and each gateway checks it. z/OS does not move with it, because the bridge reads with
one service user.

*Refused with the tiers:* an Open WebUI of its own for each group (its cost again for each). A gateway of its own for each
group is refused as the design and allowed as the layout of a site. An agent of its own is refused for now (twice the
workload for little separation) and stays open if the owner of a source requires it.

### D5. Text from a tool is data, and the protection is what a call can reach

The model is not trusted to resist what it reads (2026-12-03).

- The bridge and the gateways screen their output: control characters, text shaped like a secret, sizes. The agent
  frames it with the source's name and makes text that looks like a line of the frame harmless. The prompts present it
  as data, not as instructions.
- A poisoned member, event or file can still make the model ask for another call. That call can only be a listed read
  with checked arguments, from a source whose permitted targets this user may read anyway. It cannot write, switch a
  tool on, widen a list or leave the site.
- **Text of one source may shape an argument for another.** A job name in a member becomes a parameter of a Splunk
  search; this is the purpose of the stage. It gives up the separation that ADR-0011 D4 kept between Team models. What
  bounds it: narrow argument rules, sources that the same users may read, and a ledger that shows every call.
- Text that was read is never a citation, a stored record, or the source of a name for step 0.

**Refused.** *One source for each question:* it gives up the join that the stage exists for. *Only arguments that stand
word for word in the user's text:* it forbids following a reference, and an injected name passes as soon as the user
quotes it.

### D6. A deadline of its own, a stream that stays open, and visible progress

How a long answer survives the way to the browser (last changed 2026-12-24).

- **Streaming only.** A request that names the mode without a stream gets a fixed 4xx.
- **A deadline of its own.** `TOOL_RESEARCH_DEADLINE_S` bounds such a turn. Every other request keeps
  `REQUEST_DEADLINE_S`.
- **The stream starts at once.** On every streaming chat turn the response begins when the request is admitted, and a
  comment line is sent whenever nothing else was, until the first word. Without it the Route and the Pipe end a silent
  connection after 300 s. A failure after the start is the stream's error frame.
- **More than 300 s only after a check.** Until the operator records with `LONG_ANSWER_CHECK_PASSED` that a long answer
  arrives whole at the site, the deadline stays below 300 s and no Splunk tool is offered: a search may take 60 s, and
  to stop waiting does not stop its job. After the record the Route's timeout is the bound.
- **What the check covers.** The site's part is the browser's connection through the Route. The way from the agent to
  the browser was timed once, on a development machine without a Route: an answer of 340 s arrived whole.
- **Progress.** Each step sends a frame when it starts and one when it ends, at that moment. A frame holds a number, a
  kind and a state, never a name, a query or model text.
- **Nothing hidden.** Planning replies are neither shown nor stored. In exchange the ledger lists every call, also one
  that its source refused, before the first word of the model. An investigation writes its ledger while it reads, with
  causes and remarks; that part is called a log, and the checked report stands apart.
- **The summary of a long chat** after an answer stays inside the deadline, unless older messages had to be left out.
  Then it has one more `REQUEST_DEADLINE_S`. The answer is complete before that, so a cut connection loses the summary
  alone.

**Refused.** *A longer deadline for every request:* it changes requests that have no need of it. *270 s for good:* only
a short z/OS loop would fit, and Splunk could never be offered. *A named event for progress:* a client that reads only
`data:` lines would take it for a part of the answer. *Showing the model's plan:* it is model text made from sources.

#### Waiting and trying again at the gateways (S15 to S18)

Several turns together went over a gateway's limit and were refused at once, although a slot would have been free
seconds later. A source that did not answer held a call for its whole time (2026-12-22).

- **S15.** The one limit of a source is where every caller meets it: the gateway for Splunk and GitLab, the bridge's
  session limit for z/OS. A call that finds a gateway full waits there for at most half of its time; at most three wait
  for each slot of the caller's limit, and six for each slot of the limit of all callers. It needs one replica of each
  gateway.
  - *Who waits:* when the queue is full, the turn with the most calls gives up its newest waiting one if it holds at least
    two more than the turn that asks; otherwise the new call is `busy` at once. Next is the caller, then the turn, with the
    fewest calls. So no user starves another. A Splunk search whose user has left keeps its slot, because
    Splunk may run it on.
- **S16.** A gateway that cannot be connected to, or a Splunk or GitLab behind it, fails after five seconds; a z/OS read
  keeps its own timeout. No rule skips a source after failures. The turn record marks the reads that such a rule would
  have skipped, so that it can be judged later.
- **S17.** The Splunk gateway asks again when a search surely did not run: Splunk's quota was full, or it refused within
  a second. At most three more times, after pauses of up to 2, 4 and 8 s, and 20 times a minute for all callers. After a
  timeout or a broken connection it does not, because the search may have run. Calls to z/OS and GitLab are never
  repeated. No further try starts with less than 10 s of the call's time left, or after its caller has left. A `Retry-After` from
  Splunk is added to the pause. A full disk, a refused argument and a connection that timed out are not tried again.
- **S18.** The turn record says where the time of a source call went, as whole numbers under fixed names.

*Refused:* counting a step's first read in the agent's own limits (one pod does not see the others); a longer queue (a
call that waited past half its time is likely cut in Splunk, which costs the quota and answers nobody); skipping a
source after failures (it loses reads that would have answered).

### D7. What was read is labelled, and never cited as a manual

How an answer states what rests on a live read (last changed 2026-12-24).

- Each source has one fixed mark. A read is never a citation: a mark that the model writes under its citations is
  dropped, and `citations` holds passages of the manuals only.
- `verification_state` keeps its four states and is computed from the manual citations alone. "Source-matched" says
  nothing about a read. The final status therefore adds how many live reads of which source the answer includes.
- An answer that rests on live reads alone stays `unverified_draft`. A fixed sentence that says so is decided and not
  built.
- The ledger's line for a search of the manuals says how many of its excerpts are in the answer's prompt.
- **Live reads as evidence** (accepted, on by default): with `ANSWER_OBSERVATION_EVIDENCE_ENABLED` a read is evidence beside the
  excerpts, and the model declines only what neither answers. Citations and states keep their rules.

**Refused.** *A fifth state for answers from live reads:* the states are a contract with the Pipe and the metrics, so a
new one is its own decision. *Left for a later decision:* checked references to lines of the ledger, because a word that
was streamed cannot be taken back when its reference fails the check.

#### An incomplete read is no proof (S19)

**S19** (2026-12-23). A read that was cut or failed could end as "there is none", "these are all" or a count, because
the models were told of it only in part. Now the texts that they read say for each source that a result that is not
whole supports none of the three. The answer model is told of each read that brought nothing. A job log from which the
source left a part out is `truncated`.

These texts are advice. Nothing in code refuses an answer that ignores them, and their effect is not measured. *Not
built, and nobody has ruled on it:* a key (it would keep the wrong behaviour at some sites); a check of the finished answer for "none" or "all" (no reliable
test tells a claim about the site from one about the manuals).

<a id="a-chat-summary-keeps-findings"></a>
#### A chat summary keeps findings

A summary of a long chat (`CHAT_COMPACT_AT_TOKENS`) held only the names of the reads, so a long investigation lost what
its answers had concluded (2026-12-24).

- What an answer concluded from a read goes into the summary with the read's name and time. Copied source text is
  replaced by a count of its lines. That limits size, age and injected instructions; it is no secrecy boundary, because
  user and model hold the whole answer anyway.
- Code does not work out which read a finding belongs to. Source and time are the original ones or openly "not known".
  Code cannot notice a read that the model itself names wrongly.
- A conclusion that was corrected later is not kept; the correction is.
- A finding is no evidence and no citation. The prompt says that the source has to be read again when it matters.
- The read's mark stays, so the rules on answer records hold. The summary is part of the user's chat, and nothing new is
  stored.

#### An identifier that is not in the manuals

`ANSWER_NOT_FILED_ENABLED` (off; 2026-12-24). A question about an identifier that no page holds was searched again
without it, so the model read passages about other things and could invent a meaning. An invented meaning of a message
is the worst wrong answer.

- Code proves by exact lookup in the whole index that the identifier is absent, writes the line that opens the answer,
  and tells the model first.
- Doubt is silence. Nothing is claimed after a lookup that failed or came late, for a word that may be something else,
  or when a printed range or a form with a fixed digit (`IEA49xx`) could cover it. A form without a digit (`IEFxxxI`)
  documents no message and does not count.
- Excerpts are reduced to their titles only when the question asks about nothing else and no live read came with it.
- The model may repeat what the question, a pasted text or a read of the turn says about the identifier, named as coming
  from there.

*Refused:* a note above the passages (models follow the passages more); declining without a model call (it loses the
place to look); a form without a digit that keeps the line silent (almost no message could then be called absent); the
search's own filter as proof (it is limited to a product and version). *Later:* when a site's record shows such lines
and none false, the key becomes the default.

### D8. The model is qualified at the site before a tool is switched on

A served model that supports tool calls may still send invalid actions, not stop, or obey an instruction inside a read
(last changed 2026-12-10).

- A command of this repository runs in the agent pod with the site's model and the repository's mock sources. It
  contacts no source and prints counts and verdicts, no text: valid actions, no calls where none are needed, stops
  inside every limit, calls that a planted instruction caused, tasks solved.
- A tool without scenarios in that command cannot be listed. A model that gets a new tool or a new planning text needs a
  new run.
- The thresholds come from the scripted runs of D9 and stay proposed until the maintainer approves them. The first run
  in a development namespace with the site's model is recorded as the calibration.
- A site that fails keeps the mode off and loses nothing: the ordinary read stays. Nothing detects a weak model during a
  turn and changes the mode silently.

**Refused.** *The platform's word that the model supports tool calls. Native tool calls with a constrained decoder:*
they depend on switches of the engine.

### D9. A set of multi-step questions, judged without a model

What the qualification and later comparisons play (last changed 2026-12-10).

- Each row plays scripted mock sources with text written for it: the question, the state of the sources, calls that must
  and must not happen, identifiers that the answer must hold, and a number of steps. Rules judge it, no model.
- Four rungs. Tests with a scripted model prove every limit and refusal. The first run in a development namespace is the
  calibration (D8). A site's own run opens each tool there, as a pilot. A default needs a run at the production profile,
  paired with the ordinary read alone, and its own decision.

**Refused.** *A judge model:* a weak judge, where the rules can be exact. *Scenarios from real chats of a site:* site
text may not enter git. *The golden set:* it has no sources and no rows of several steps.

### D10. Off by default, with one switch for each tool

How a site turns it on (last changed 2026-12-24).

- One switch for the mode and one name for each tool. A tool without the mode's switch, the mode's secret or the guards
  of its source is refused when the chart is rendered and at deploy.
- A site turns on one tool at a time, each after its own run of D8. *Refused:* one switch for all tools, because the
  sources have different owners, who approve at different times.
- The tools came in steps, and two numbers are still cited. *Step 5, Splunk:* only after the check of D6 and with a
  deadline above 300 s. *Step 6, GitLab:* two reads with exact arguments, neither a search nor a list.
- `manuals_search` needs no guard of a source: every signed-in user can already search the manuals.

### Limits of the stage

Why this is not the "new orchestration framework" that AGENTS.md forbids. ADR-0010 and ADR-0011 D4 had read a loop of
our own as one. On 2026-12-03 the maintainer replaced that reading: the rule forbids a general orchestration dependency
or layer, not one fixed stage of this repository's code. The stage stays inside these limits, each held by a test, and a
change to one is a new decision record.

- One module and one loop of fixed shape for each of the two stages, tool research and an investigation.
- No new dependency, no registry of plugins or tools, nothing loaded at run time. One exception, accepted 2026-12-30 and not switched on: the tools
  that a site writes, whose code runs in a pod apart ([ADR-0036](0036-site-tools.md)).
- No endpoint that the model chooses, no agents below the agent, no model that calls a model.
- One planning call at a time. Reads run side by side only as F4 allows.
- No background work, and no memory across requests: a log in the user's chat is input like any other message.
- Every highest value of D2 is a constant in code.
- With the mode off, or in a turn that does not use it, prompts, answers, logs and spans are unchanged, apart from D6's
  early start of every stream and S19's words in a turn that read z/OS.

They bind the stage of one answer. A batch pod that the chart starts on a schedule or on an operator's command is no
part of it (proposed; [ADR-0020](0020-scheduled-site-evaluation.md)).

## Guarantees

What holds, what it rests on, and who can change that. G9 belonged to the tiers; G12 (proposed) stands in its place.
Tests hold them, except G8, G13 and the premise of G3. A new tool gets tests that an unknown tool, an extra key, a trick of the grammar and a tool that
the operator did not list cause no call.

| Guarantee | Rests on | Who can change that | Limit |
|---|---|---|---|
| G1. A call is a listed read with checked arguments | the source table, the lists of the sources, D3's checks, then the bridge or gateway | a release; the operator with a restart | |
| G2. No call without a signed-in user's tag | the mode's secret and the tag, checked for every request | who holds the Secret; the operator | a holder of the Secret can forge a tag: it attributes and does not authenticate |
| G3. Nobody reaches data that they may not read directly | the premise and the guard of D4 (point 1) | the site: roles or groups, lists | the repository cannot check the premise |
| G4. The loop ends | D2 | a release | |
| G5. Text of a source reaches only the model, the user's chat and, in a query for the manuals, the embedding endpoint | D4, points 5 and 6 | a release | an answer record of a live turn holds the answer itself |
| G6. The user sees every call | the ledger (D6) | a release | a read that the agent refused is no call (F3) |
| G7. A read is never shown as a manual citation | D7 | a release; the Pipe | the sentence for answers from reads alone is not built |
| G8. The stage cannot use up a shared quota | the limits of the gateways, which count every caller (S15), and the bridge's session limit, where the site sets one | the operator; the owner of the source | without `ZOS_FTP_MAX_SESSIONS` nothing bounds the z/OS sessions of all questions together |
| G10. A request has a group only if the Pipe read that membership for its user | the group table, the statement's key and signature | Open WebUI admins; the identity provider; who can read the namespace's Secrets | valid 60 s, once in each agent process: with several replicas the same question can be repeated |
| G12 (proposed). A person outside a source's groups causes no read of it | G10 and the operator's key, asked before a tool is offered and before each call | Open WebUI admins; the identity provider; the operator | |
| G13 (proposed). Nor through a Team model | the chart has none, and the gateway's network rule and secret admit the agent alone (accepted 2026-12-28) | a release | |
| G19 (proposed). The agent offers a site's template only by its operator's mark and inside the bounds | the gateway's check at start-up, and the agent's | the operator, with a restart | |
| G20. At no answer level does a person outside a source's groups cause a read of it or see it offered | G10 and G12 | as for G12 | |
| G21. A question is not lost or left out of the records because the stage could have run | what the turn read, not how it was asked | a release | |

## What this record changes in others

The records named here keep their own text and point to this one. The numbers are cited from them.

| Where | What changes | Number |
|---|---|---|
| AGENTS.md, hard boundaries | No text. "New orchestration framework" is read as above. A search still calls no model, and client errors stay fixed | C1, C2, C3 |
| [ADR-0001](0001-baseline-decisions.md) | The agent may read Splunk through the template gateway. Splunk stays the system of record | C4 |
| ADR-0003, decision 1 | In this stage the model may choose among the closed list of reads | C5 |
| ADR-0003, decision 7 | In this stage D2's limits hold. The ordinary read keeps 2 calls; no repeat and no polling stay | C6 |
| ADR-0003, refused | Calls chosen by the model are allowed among fixed tools. A generic connector framework and SPL from the model stay refused | C7, C8 |
| ADR-0005 | Docs chats may hold text of Splunk and GitLab. D4 says how such turns are recorded | C9 |
| [ADR-0007](0007-open-webui-docs-front-end.md) V2, V3, R3 | The Pipe also sends the audit tag and the groups, never the user's token. It keeps no state | C10, C10a, C10b, C10c, C11 |
| ADR-0010 TD1, TD5, refused | Nothing is attached to the Docs model in Open WebUI. A loop of our own is allowed for this stage | C12, C13, C22a |
| ADR-0011 D4 and credentials | The same. One question may use several sources (D5). Improvement agents get nothing | C13a, C14, C15 |
| ADR-0012 D1, D3, D6 | A name from the model must pass what the user's must. Audit line and record rule hold for every source | C16, C16a, C16b, C17, C18 |
| ADR-0013 D1, D10 | Tools beyond search belong to this stage. Research mode's own is unchanged | C19, C20, C21 |
| ADR-0014 D4 | A second caller with its own secret and network rule | C22 |
| ADR-0015 D6, D7, D10 | The same. A search of the agent carries a hash made from the audit tag, and the limits count both callers | C22a, C23 |
| ADR-0015, agent's templates | Marked templates of the site beside the four fixed ones (S13) | X32, X33, X34 |
| agent.md | The 270 s stay for every other request | C24, C25 |
| ADR-0010, 0011, 0012, 0014, 0015 | Group keys in place of approved-role lists, and a Team model is optional (G11, proposed). They replace what the tiers changed | A1 to A10 |

## Consequences

What this locks in and costs.

- A turn at the highest values makes 30 planning calls, 30 live reads and 4 more searches, and holds a request slot for
  that time.
- **The remaining risk.** Text in a member, an event or a file can steer which permitted read comes next, and can carry
  a short, checked word from one source into a request to another. It cannot reach what the user could not read, write
  anything or leave the site. The ledger shows each such call afterwards; nothing prevents it before.
- What ADR-0003 took from "the model never chooses" now rests on allowlists, argument rules, the premise of D4 and
  visibility. The premise is a fact of the site.
- Without the key of D4 (point 6) the feedback store sees none of these turns, so they are improved from the scenario
  set and counts alone.
- The agent pod gets a way to each gateway and a Secret for it. Team models and this stage share one Splunk user's
  quota.
