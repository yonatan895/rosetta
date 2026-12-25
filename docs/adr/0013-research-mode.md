# ADR-0013: Research mode, a bounded model-directed search loop on the answer path

- **Status:** accepted 2026-11-20, last amended 2026-12-24. The mode is off by default; accepting this record turned
  nothing on. A part marked (proposed) is built and waits for the maintainer. This shorter wording changes no decision
  (proposed).
- **Points:** the maintainer decided 16 open points on 2026-11-20. Each stands with its number in the decision it
  belongs to; point 11 only fixed the number of this record.
- **Owners:** what a request gets, and the error codes: [agent contract](../agent.md#research-mode). Keys, limits and
  cost: [deploy](../deploy.md#owui-research-mode).

## Context

Why one answer may need more than one search.

- Ordinarily one search feeds one answer. A diagnostic question often needs a second look, once the first excerpts name
  a message, a parameter or a component.
- A second search that a weak score triggers had been measured, and it made answers worse. A further query that the
  model writes after it has read the first excerpts had never been tried.
- Search never calls a model, and the model never chooses a live read ([ADR-0003](0003-zowe-mcp-read.md)). So the loop
  cannot be part of search, and it can do nothing but search.

## Decision

In research mode the model may ask for a small, fixed number of further manual searches after the first one and before
the one answer call.

### D1. The loop is one stage of the answer; search stays free of models

Where the loop runs (last changed 2026-12-11).

- It runs after the first search and before the prompt is built: plan, screen, search, repeat. It has this one shape,
  one operation and no new dependency. The search endpoints, the MCP search, the command line and ingest never run it
  and never call a model.
- It is no "orchestration layer" in the sense of [ADR-0010](0010-team-tools-on-open-webui.md) (point 2), because it only
  searches. That reading does not stretch to tools; [ADR-0017](0017-tool-directed-research.md) has a decision of its own
  for them. A request runs this stage or the tool stage, never both.
- It takes the place of [candidate selection](../agent.md#candidate-selection) on a request (point 4), so that each
  could be measured alone.
- (proposed) With `RESEARCH_SELECT_ENABLED` on, the first search keeps candidate selection. The selected list is then
  the first round, and the selection call spends the stage's time. *Why:* a comparison on public manuals showed that
  without selection the mode loses evidence for questions that need no second look. *Refused:* a time limit of its own
  for that call, because the call's own limit is longer than the deadline of the whole request.

*Refused:* a query that the model writes inside search, because search calls no model. Open WebUI's own tool loop with
search as a tool, because the Docs model has no tools and the loop would escape our screens, the check of the citations
and the trace. An orchestration library: AGENTS.md forbids it.

### D2. The model gives one query and nothing else

What the model may decide.

- A planning call returns "done" or one query. Any other reply ends the loop (D6).
- Each further search has the request's own product and version and the server's own limits. The model cannot set a
  filter, a source, a number of hits, an effort or a number of rounds.
- The query reaches no live read and no decision that the prompt takes from the user's words. The question that the
  answer model reads stays the user's own.

*Refused:* filters or other arguments from the model, because text in a manual could then steer the scope. Several
queries in one round, so that the bound stays easy to state.

### D3. A further query is untrusted

Why the model's query is checked like a stranger's.

- The model writes it after reading manuals, so it passes the same checks as a user's query. One that fails, or repeats
  an earlier one, is dropped and the loop ends. It is never repaired, shortened or tried again.
- If the user's own question looks like an attempt to steer the model, there is no planning call.
- A query may name an identifier such as a message: that is the case the mode exists for.

*Refused:* cleaning and shortening it, as is done with the text read from an image. That text comes from the user's own
image, this one from the corpus.

### D4. Hard bounds, each with one outcome

What keeps the loop short (last changed 2026-12-10). At each bound the loop stops and the answer uses the evidence held.

- **Rounds and searches** (point 3): 2 further rounds and 3 searches, the first included. A site may raise them to 6 and
  7 (the maintainer, 2026-12-09), and the time of the stage from 30 to 900 seconds, so that the clock does not cut off the raised rounds. The other
  limits have a default and a ceiling too. A new default needs measurements.
- **No first evidence:** then there is no planning call and no further search.
- **What the planner reads** (point 16): the texts that this request searched, and the beginning of the excerpts held.
  It gets no chat history and no image; those reach it only as text that the first search used. A prompt that does not
  fit means no planning call, never an error.
- **Time** (point 12): one budget for all rounds, checked before each planning call and each search. It cuts a planning
  call off, but a search that runs is finished and its hits are kept: it cannot be interrupted, and giving it up would
  spend the time and lose the result.
- **Deadline:** the stage can therefore overrun by one search. With the mode on, the agent starts only when a request
  deadline is set and lies above the budget plus one search.
- **Evidence:** hits of the first search are never dropped or reordered. New ones are added behind them up to a limit. A
  round that adds nothing ends the loop.

*Refused:* a deadline as the only bound, because it may be unset. A loop until the model says that it is done, because
that has no bound. Limits fixed before a measurement.

### D5. The mode belongs to the answer level high

Who turns it on (last changed 2026-12-24).

- The operator's switch, off by default, is the only thing that turns the mode on at a site. No user, model or retrieved
  text can.
- While it is on, a chat turn at the [level](../agent.md#answer-levels) high uses the mode at that level's effort,
  unless the turn runs the tool stage, which searches the manuals itself. Low and medium never use it. The docs Pipe has
  no entry for the mode and does not send its field.
- API clients and evaluations have a field on the chat routes, not on `/v1/answer` (point 6). With the switch off a
  request with that field is refused with a fixed error before any work; it never gets an ordinary answer.
- A site may switch it on as a labelled pilot before the results of D9 (point 9), once a run has shown that the bounds
  hold and that trap questions and questions without an answer end as before. Until those results nobody claims that the
  mode makes answers better.
- The price: each question at high then costs at least one planning call before its first word.

This replaced an extra entry in the model picker, which answered at the standard effort (points 10 and 13).

*Refused:* the mode at every level, because every question would pay for a second look that most do not need. A word in
the question, because nobody would find it. A trigger by a score, because that is what had been measured and was worse.

### D6. A failure ends the loop, not the answer

What a user gets when a step fails (last changed 2026-12-17).

- The planning call is optional: one attempt, at the lowest effort (point 8). If it fails, takes too long or gives no
  usable reply, the answer uses the evidence held. There is no new error and no invented query.
- (proposed) With `LLM_LENGTH_RETRY_ENABLED` on, a reply that its length limit cut off is asked for once more, with
  twice the limit.
- A further search that fails is a failed search like any other (point 5): `upstream_error`, as HTTP 502, or as the
  error frame of a chat stream that has begun (2026-12-08). An expired deadline is reported in the same two ways.

*Refused:* an answer from the first evidence after a failed search. It would change a rule that holds on every path, and
it needs evidence of its own. A higher effort for the planning call.

### D7. A further hit is ordinary evidence

It keeps its stored citation and is packed under the same rules as a hit of the first search. The model's query is never
evidence and supports no citation.

### D8. The trace has counts, no text

The trace records the rounds, the searches, the hits and one reason for the stop from a fixed list. The query comes from
the text of manuals, so it is never recorded, and the user sees only how many searches there were (point 7). *Refused
for now:* showing the queries.

### D9. Measured before it becomes a default

What a decision to turn it on for everybody needs.

- A paired run with and without the mode, on questions whose passage is known. It gives the share of answers that hold
  the right passage, the calls, searches and time of an answer, the reasons for stopping, and the unchanged behaviour on
  trap questions and questions without an answer.
- Results with a stand-in model are a reason to go on, not a reason for a default. The roadmap's opening for new
  measurements let the mode be built and measured; it did not permit a site's pilot, which rests on point 9 alone (point 15).

### D10. What this does not reopen

How the mode stands to ideas that were closed.

- The roadmap had closed two ideas with "do not re-propose": a second search that a weak score triggers, and a query
  rewritten before the first search (HyDE, step-back). Both rules count for this mode too (points 1 and 14), and this
  record did not waive them. The roadmap was first opened for new measurements, and only then was the record accepted.
- The mode differs from what had failed: the first search is always the user's own query, its hits stay, and no score
  decides. That is no proof that it helps. D9 is how that is found out.
- Tools beyond search belong to ADR-0010 and ADR-0017. The graph of cross references stays closed.

## What this record changes in others

- [ADR-0007](0007-open-webui-docs-front-end.md) V2, the entries of the docs Pipe: amended by D5.
- The rule of candidate selection that it never searches again stays true, because the two exclude each other (D1).

## Consequences

- An answer in this mode costs more calls, more searches and more time. Every other answer is unchanged.
- More excerpts mean that the prompt is trimmed more often, and the hits of further searches go first.
- *Remaining risk:* without a product in the request, a further search can add excerpts from another product's manual.
  They stand behind the first ones.
- *Remaining risk:* a poisoned passage can try to steer the next query. It gets no further than a screened search inside
  the user's scope, never a read, a tool call or a filter.
