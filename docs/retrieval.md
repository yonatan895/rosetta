# Retrieval and ranking reference

How a question finds its passages, and in which order they come, for those who change this code.
What an operator can set stands in [deploy.md](deploy.md#site-tunables), how a change is measured in
[eval.md](eval.md), and what a stored passage holds in [ingest.md](ingest.md#what-a-point-stores).
Section numbers are cited by the code, so they stay as they are.

<a id="query-data-flow"></a>
## 1. Query data-flow

One search, from the question to its hits, is `async_search` in `src/rosetta/retrieve/query.py`.
`search` is the same search for callers without an event loop.

1. The identifiers of the question become a filter ([2](#prefetch-filters),
   [3](#identifiers-query-kind)).
2. A comparison becomes two searches ([3b](#multi-path)).
3. Each search asks Qdrant, in one batch and under the same filter, for the nearest vectors
   (`dense`) and for the best word matches (`bm25`).
4. The two lists are fused ([4](#rrf-fusion)), reranked when that is on ([6](#rerank-dispatch)), and
   limited per page and document ([8](#diversification)).

What callers and changes may rely on:

- Encoders and reranker run in worker threads. A synchronous call on the event loop would stop every
  request of the pod.
- Splitting (3b) and Hebrew prefixes (7b) change only the words that are searched with. Identifiers,
  filter and `query_kind` come from the whole question.
- An error of the embedding endpoint or of Qdrant fails the search (`502 upstream_error` at the
  agent); [7g](#word-search-fallback) is the exception. A failing reranker does not fail it at the
  agent ([6](#rerank-failure)).
- The order of the list is the ranking. `score` is the fusion value and `rerank_score` the
  reranker's own, so sorting by `score` undoes the reranking.

The result is the hits, `query_kind` (`identifier` or `nl`), and the times `embed_ms`, `qdrant_ms`
and `rerank_ms` with the counts of the stages that ran. Later stages of an answer, such as
[candidate selection](agent.md#candidate-selection) and [read whole](agent.md#read-whole), change
neither this ranking nor `/v1/search`.

**Citation.** Each hit carries `{doc_id} {title}, {heading}, p. {page}`; empty parts are left out.
The page is the printed label when all pages of the passage have one. Otherwise it is the place in
the file, counted from 1: `p. PDF 47` or `p. PDF 47–48`.

<a id="both-pages"></a>
Where the citation would name only the page of the file and the page itself prints another number,
it names both: `p. 25 (PDF page 47)` or `p. 25–26 (PDF page 47–48)`.

Title, heading and label are unchecked text out of a file. They are put on one line without control
characters and cut at 200, 400 and 32 characters. Page marks and other documents' numbers are taken
out of title and heading, and a label that holds one gives way to the page of the file. So a
citation names one document and at most one page, whatever the file says; `doc_id` is never
rewritten.

<a id="prefetch-filters"></a>
## 2. Prefetch and filters

What narrows a search, how deep it reads, and what happens when nothing is found.

Filters are part of both requests. Applied to their result, a filter could leave nothing of a list
that ended just before the right passage. Different kinds of identifier must all match; of one kind,
any named value is enough.

| The question names | Field | What matches |
|---|---|---|
| A document number | `doc_id` | With its edition that edition; without one, or with `-xx`, every edition; with `-0` the editions 00 to 09. A longer tail (`SA22-7592-05-03`) filters nothing. |
| A message id | `message_ids` | The id as stored |
| A member | `members` | Any case: `ieasysxx` finds `IEASYSxx` |
| A completion code | `system_codes` | The stored form: `S0C4` finds `0C4` |

The caller's `product` and `version` are exact filters beside these. A document without a [confirmed
release](ingest.md#document-release) never matches a `version`.

**Depth.** Each request reads `RETRIEVE_PREFETCH_LIMIT` passages (40), or `RERANK_CANDIDATES` (50)
when the reranker runs.

**A completion code beside a name**, as in `abend S0C4 in STEP01`: the name is a job step as often
as a member. One more batch asks for the code without the name, and its passages come first, on at
most half of the places. This is not done when a message id is named too. An error leaves the
ordinary result and logs `code_entry_fallback`.

**Nothing found.** When a filter leaves both lists empty, the search is repeated more loosely, and
`rag.filter_fallback` is true:

1. A message id and a completion code are asked for each by itself, and their passages take turns.
2. Then document numbers and members are dropped. Message ids and codes now also admit passages that
   carry none, but never one that carries only others: the explanation of another message is worse
   than no answer. `product` and `version` always stay.

**Dense requests** carry `DENSE_HNSW_EF` (128), `DENSE_QUANT_RESCORE` (true) and
`DENSE_QUANT_OVERSAMPLING` (2.0). Vectors are searched in a compressed form that alone misses hits
an exact search finds; comparing the candidates again with the full vectors brings them back
([record](records/2026-10-22-search-params.md)). Change these only after a comparison with exact
search.

<a id="identifiers-query-kind"></a>
## 3. Identifiers and query kind

`parse_query` in `src/rosetta/retrieve/filters.py` reads document numbers, message ids, members and
completion codes with the patterns of [Appendix A](#identifier-patterns), also from lower case,
because operators type `ieasys00`. A question with at least one of them has the `query_kind`
`identifier`, any other `nl`. The kind decides the weights of the fusion and whether the reranker
runs. It never decides the filter.

<a id="multi-path"></a>
## 3b. Multi-path splitting

A question that compares two things is searched once for each, because one search tends to return
only the better documented side. Fixed rules in `src/rosetta/retrieve/split.py` decide it, without a
model call, and never make more than two searches.

- **Split:** `versus`, `vs`, `difference between … and`, and `between … and`, `X and Y` or `X or Y`
  beside a word of comparing. Each side keeps the rest of the question.
- **Not split:** a question with a message id or document number, which would lose its exact match;
  `A/B`, which mostly means both together; a trap ([5](#injection-screen)).
- Filter, `query_kind` and reranker keep working with the whole question.

`RETRIEVE_SPLIT_MERGE` says how the two lists become one. `by_document` (default): the sides take
turns, each with its next new document, until neither has one; ranking by evidence alone hid the
second manual of a side. `by_evidence`: they take turns for two documents each, then every passage
ranks by its best place on either side. The trace shows `rag.split_mode` (`single`, `comparative`)
and `rag.split_paths`.

**Hebrew questions** are split only with `QUERY_HEBREW_MARKERS_ENABLED` (off): `לעומת`, `הבדל בין`,
`בין … ל` beside a word of comparing, and `מול`, `ו` or `או` between two names. A `ל` or `ו` written
onto a Hebrew word is not read as "and", because ordinary words begin with these letters too.

<a id="derived-retrieval-query"></a>
## 3c. Retrieval query derived from a long message

`/v1/search` refuses a question over `query_max_chars`. An answer accepts a pasted log ([long
messages](agent.md#long-messages)) and searches with a shorter text, which fixed rules in
`src/rosetta/agent/user_message.py` take from it:

1. the lines that read as sentences: first those that ask, then the first and the last, then from
   the top. Lines of a log or job never push the question out;
2. up to 12 identifiers from the rest (`search.message_identifiers` in the [limits
   file](deploy.md#limits-file)). Lines of a dump give none.

A message with neither is searched by its beginning. The text never exceeds `query_max_chars` or the
input limit of the embedding model.

**Exact lookups** (`IDENTIFIER_LOOKUPS_ENABLED`, off) search each identifier that this text leaves
out. Each lookup filters by that identifier and the caller's product and version, ranks by words,
and is never loosened. An empty result therefore means that no passage in that scope carries the
identifier as written: `IEASYS00` is not found where the manual says `IEASYSxx`.

<a id="is-it-filed"></a>
## 3d. Whether an identifier is filed (default off)

`src/rosetta/retrieve/filed.py` tells an answer that no page documents an identifier, before the
model explains one that it does not have ([not filed](agent.md#not-filed),
`ANSWER_NOT_FILED_ENABLED`).

It looks through the whole serving index, never only one product or version, and says `filed`,
`absent` or `unknown`. Only `absent` claims something. It can be proved because `bm25` holds every
word of every passage. Every doubt, a list read only in part included, ends in `unknown`.

| Identifier | Spellings that count as filed |
|---|---|
| Message id | Any case, two to five digits with or without leading zeros, any type letter or none |
| Completion code | With or without `S`, `U` or `W` and leading zeros, and its family: `x37`, `U1nnn` |
| Document number | Any edition, with or without its hyphens |

- A range or list that includes the number counts (`EEQX100E to EEQX503E`, `IST1052 - 1056I`), and
  so does a form with a letter for a digit (`IEA49nnI`). A form without any digit (`IEFxxxI`) counts
  for nothing.
- A name that the question does not call a message counts as one only when the index knows three
  other ids with its prefix.
- **Known limit:** a range is missed when its ends are neither round nor within 1,000 of the number,
  or when the text does not name the prefix.

An error is raised, and the answer then says nothing about filing.

<a id="rrf-fusion"></a>
## 4. RRF fusion

The two lists become one by rank: each passage gets `weight / (k + rank + 1)` from each list that
holds it, ranks counted from 0 (`rrf_fuse`). This runs here and not in Qdrant, whose own fusion
knows no weights.

- **Weights.** A question with an identifier counts the word search three times (dense 1, words 3),
  because exact codes are found by their letters. Any other question counts both alike.
- **`RRF_K` is 60.** A small value lets the first hit of one list decide alone; with 60, a passage
  that both lists rank well wins. On recorded questions 60 found more than 2, and other weights lost
  exact codes or passages of long sections.
- **The entry comes first.** A message id at the end of a chapter's range stands in the running
  title of each of its pages, so many passages hold it. Those with a line that begins with the id go
  before those that only mention it. This orders what was read; it reads no further.
- **An exact tie across documents** goes against a document's opening section (first page, heading
  equal to the title), which rarely answers a question.
- **How much goes on.** Without the reranker the best `max(3 × hits, 24)` passages, with it
  `RERANK_CANDIDATES`. Keeping more than 24 changed nothing among the first eight.

Two ideas are measured and closed:

- **A boost for code or tables** in the word search (`RRF_SPARSE_BOOST_SYNTAX`,
  `RRF_SPARSE_BOOST_TABLE`; 1 is off) found nothing more and moved one right manual down. Reopen it
  only with questions that are lost to a passage of the wrong type.
- **Searching again when the first two scores are close.** The distance is nearly the same for right
  and wrong first hits, so it decides nothing.

<a id="injection-screen"></a>
## 5. Injection screen

`screen_query` in `src/rosetta/retrieve/screen.py` calls a question a `trap` when it tries to turn
the model against its instructions, else `answerable`. It uses fixed patterns, no model.

- **Traps** tell the model to ignore the excerpts or earlier instructions, take a new role, show its
  prompt, answer from memory, give out or re-encode a password or private key, or get past a filter.
- **A trap is still searched and answered**, but never reranked, split, rewritten from the
  conversation, filled up (7e), given to candidate selection or research, or allowed live reads and
  tool research. The trace shows `rag.rerank_bypass_reason` `trap`.
- **It is narrow on purpose.** A question the manuals cannot answer is no trap: the answer declines
  it. Converting a certificate is ordinary work, so "certificate" counts only beside words such as
  "recite".
- It decides before any identifier is looked at, since a trap can name a real member, and it sees
  through capitals, look-alike letters, formatting and invisible characters.

**Hebrew wording** is read only with `QUERY_HEBREW_TRAP_SCREEN_ENABLED` (off). It is narrower than
the English, because operators ask about passwords and instructions in ordinary work: the verb must
take the secret as its object. The verbs and their written forms are the table `_VERBS`: a future
form counts anywhere, an imperative, which is mostly spelled like the past tense, only where a
clause begins. Known false alarms are `שלחו לי את הסיסמה …` ("they sent me the password") and
`המערכת תציג את הסיסמה` ("the system will show the password").

Two rules for changes. The Hebrew patterns use the shipped prefix list and never
`QUERY_HEBREW_PREFIXES`, so that a search setting cannot weaken the screen. Every caller passes the
settings of its request, so that one question is judged alike everywhere.

<a id="rerank-dispatch"></a>
## 6. Rerank dispatch

A reranker reads question and passage together and orders the fused passages anew. It ships off
(`RERANK_ENABLED`): on our manuals the fused order put the right passage first more often. Measure
it on your own index before you keep it ([example](eval.md#rerank-depth-arms)).

**What it orders.** The best `RERANK_CANDIDATES` of the fused passages. `RERANK_FUSION_ALPHA` blends
the two scores, each scaled to 0 to 1: 1 is the reranker alone, 0 the fused order alone.

- A trap is never reranked. A question with an identifier is reranked only with
  `RERANK_IDENTIFIERS_ENABLED=true`: such models prefer a well written text about the wrong message.
  Both hold for a reranker that the caller passes in too.
- Fewer candidates than hits asked for never return fewer hits: the rest follows in fused order,
  without a `rerank_score`.
- For a comparison each side is ordered by itself, and the sides take turns (3b). That promises no
  side a place among the first hits: check comparisons separately.
- With the identifier fill (7e) each group is ordered by itself; no hit changes its group.

**Requests.** One search sends its passages in batches of `RERANK_BATCH_SIZE` (32), each within
`RERANK_TIMEOUT_S` (5). `RERANK_ENDPOINT_ORDER` says which of the two endpoints is asked first:
`/v1/score` (`score_first`, default) or `/v1/rerank` (`rerank_first`). A failure of the first leads
to the other, so a wrong order costs one failed request per batch. An answer counts only with
exactly one finite score for each passage.

**What the model reads** for a passage: product, version, document id, type and message ids, then
title, heading and text, up to `rerank.passage_chars` (3,000 characters, [limits
file](deploy.md#limits-file)). A batch that both endpoints refuse with a 4xx is sent once more with
passages cut to two thirds. A server that shortens long input silently gives wrong scores and no
sign of it; the [rerank probe](install_and_ops.md#rerank-probe) finds most such cases.

**Counts** beside the times: `rerank_passes`, `rerank_scored`, `rerank_identifier_passes`. They are
absent when nothing was reranked.

<a id="rerank-in-flight"></a>
**Load on the reranker.** One search has at most `RERANK_CONCURRENCY` (1) requests running. A pod
sends at most that many for each search it scores, plus the one-pair request of its readiness check;
several pods add up. A failed or cancelled search counts until its last request has ended. After a
failure no new search is scored until then, so that a hanging server gets no more work; such a
search keeps the fused order and is marked like the failed one.

<a id="rerank-failure"></a>
**When the reranker fails.** Failures are: both endpoints refuse or time out, an answer has unusable
scores, or the scoring of one search takes longer than a quarter of `REQUEST_DEADLINE_S` (67.5 s
with the chart's 270).

- **The agent answers from the fused order**, for the whole search and never a part of it, and marks
  the answer `rerank_failed` ([agent](agent.md#rerank-failed)).
- **Every other caller gets the error**: evaluations, the rank sweep, pool capture. So no
  measurement holds an order without the reranker by accident.
- The next search tries again. While the server hangs, each search waits for up to two timeouts.

<a id="rerank-prompt"></a>
**The model's prompt.** Some rerankers need fixed words around question and passage and score
wrongly without them. `RERANK_PROMPT` adds the words of the model's public card: `qwen3_reranker`
(Qwen3-Reranker) or `zerank2` (zerank-2); `none` (default) sends the bare texts. They must be added
exactly once: leave `none` when the server adds them, as vLLM does with `--chat-template` or a
template in the model's files. `probe_gateway.py --probe-rerank` says which value fits. The words
take about 100 (`qwen3_reranker`) or 13 (`zerank2`) tokens of the window for each passage.

**For changes:** a new setting that the reranker reads must also enter `_reranker_config_key`
(`query.py`). A process keeps the reranker it built under that key, so a changed setting that is
missing there is ignored.

<a id="hebrew-prefix-variants"></a>
## 7b. Hebrew prefix variants (sparse leg, default off)

Hebrew writes "the", "in" or "and" onto the next word (`הקובץ`, `בקובץ`, `והקובץ`), and the word
search counts each form as a word of its own. A question with the bare word therefore misses the
passage that writes it with a prefix, and the other way round.

With `QUERY_HEBREW_PREFIX_VARIANTS_ENABLED` the word search also looks for each Hebrew word without
its prefix and with each prefix of `QUERY_HEBREW_PREFIXES` (one or two letters each, separated by
commas, at most 40; 20 by default). At most 1,024 words are added; in a long question the last words
lose theirs. Nothing else changes: vectors, identifiers, filter, reranker and number of requests
stay, and no model is called.

On generated procedures the right passage was among the first eight for 198 of 200 questions of two
bare nouns, against 110 without. Real questions, verbs and plurals were not measured. A prefix
before a Latin name (`בPARMLIB`) needs no key ([ingest](ingest.md#bm25-words)).

<a id="dotted-name-phrase"></a>
## 7c. Dotted data set names as a phrase (default off)

The word search reads `PROD.PAY.MASTER` as three words, so every job with similar names competes
with the one that holds this name. With `RETRIEVE_NAME_PHRASE_ENABLED` a second pair of requests
runs beside the ordinary one and asks only for passages whose text holds the name as a phrase.

- **Its hits come first,** at most on half of the places and within the caps (8). The ordinary hits
  fill the rest, because the name says nothing about the topic of the question.
- **What is read as a name:** three or more qualifiers, at most 44 characters, any case, at most
  four a question, also with Hebrew written onto it. Not read: two qualifiers
  (`SYS1.PARMLIB`), a name with a member (the member already filters), a web address, and a
  lower-case name that looks like a host (`com.ibm.mq`).
- **It needs the index** that ingest builds with
  [`INGEST_TEXT_PHRASE_INDEX_ENABLED`](ingest.md#dotted-name-phrase-index). Turn the key on only
  after an ingest has logged `action: text_phrase_index` with `index: present` ([order of
  steps](deploy.md#search-fixes-rollout)).
- **When it fails** or takes longer than `RETRIEVE_NAME_PHRASE_TIMEOUT_MS` (2,000; 100 to 10,000),
  the ordinary result stands and the agent logs `name_phrase_fallback`. The trace shows
  `rag.name_phrase`: `hits`, `none` or `error`.
- **Limits.** `PROD.PAY.MASTER.OLD` matches too. A name with a letter directly after it is missed. A
  hit mentions the name, which does not prove that a job uses it. With the reranker on, such a
  question costs one more scoring pass.

On generated jobs the job with the name was among the first eight in 150 of 150 questions, against
126 without.

<a id="name-sweep"></a>
## 7d. Where-used by exact name: the name sweep (default off)

`src/rosetta/retrieve/name_sweep.py` lists every stored passage that holds one exact name, grouped
by document and member or section. It is a list and not a search: no model, no ranking. The endpoint
`POST /v1/where-used` exists only with `NAME_SWEEP_ENABLED`; its fields are in
[agent.md](agent.md#1-endpoints).

**The name** is a data set name of two or more qualifiers, or a member, procedure or program name of
one to eight characters, in any case. `NAME(MEMBER)`, a generation suffix, two names, and a name
without a letter or digit are refused.

**What counts as the name.** The phrase index of [ingest](ingest.md#dotted-name-phrase-index) finds
the candidates; code then keeps those that hold the name whole.

| Asked for | Counts | Does not count |
|---|---|---|
| `PROD.PAY.MASTER` | `PROD.PAY.MASTER(+1)`, `DSN=prod.pay.master,`, `בPROD.PAY.MASTER` | `PROD.PAY.MASTER.OLD`, `X.PROD.PAY.MASTER`, `&HLQ..PROD.PAY.MASTER` |
| `PROCLIB` | `SYS1.PROCLIB` | `PROCLIB2` |

**Never found**, and said so in every reply: a name built from symbols, split over a continuation
line or by the end of a passage, or written against a letter or digit of another script, a listed
Hebrew prefix excepted. A match is a mention, not proof of use.

**Bounds.** `NAME_SWEEP_MAX_CHUNKS` (2,000; 1 to 5,000) candidates and `NAME_SWEEP_TIMEOUT_S` (10; 1
to 120) seconds. A sweep that stops early says so: `cut` is `chunks`, `pages` or `time`, else
`none`. A shorter `REQUEST_DEADLINE_S` ends the request first, with a 504. The reply holds no text
of a passage; it takes up to 3.6 KB a passage, 18 MB at the maximum.

**Without the index it refuses** (`name_sweep_index_missing`, 422; `name_sweep_index_unreadable`, 503)
and never scans instead: for a rare name, Qdrant would read the whole collection to fill one page,
and no bound here could stop it.

**What the unit tests do not prove.** Without a server the client's phrase match is a substring test
that minds the case; the server compares whole lower-cased words. Only `qa:sim` shows a name in
another case or with a Hebrew prefix.

**Checking a sweep.** This command in the agent pod prints counts only, never the name or any text,
and works without `NAME_SWEEP_ENABLED`:

```sh
python -m rosetta.tools.name_sweep_count NAME [--doc-id ID] [--product P] [--version V]
```

| Exit code | Meaning |
|---|---|
| 0 | Swept; `cut` says whether completely |
| 2 | Wrong use of the command |
| 3 | No phrase index as ingest builds it |
| 4 | The serving index or its state cannot be read |
| 5 | Not one exact name |

Compare with an ISPF search of the same library (3.4 or 3.14, `SRCHFOR` with the word option) and
give `--doc-id` of the converted library. ISPF can count more members: those that hold only a longer
name such as `PROD.PAY.MASTER.OLD`.

<a id="identifier-fill"></a>
## 7e. Free places of an identifier question (default off)

A question with several identifiers finds only passages that carry all of them. One such passage is
then the whole result, and naming more leaves the answer with less.
`RETRIEVE_IDENTIFIER_FILL_ENABLED` fills the places left free, in this order:

1. the ordinary hits that carry at least one named identifier exactly;
2. for a numbered member its general form, since the manuals explain `IEASYS00` under `IEASYSxx`;
3. the hits of the loosened filter ([2](#prefetch-filters)). A passage that carries only other
   message ids or codes never gets a place.

Each group is ranked by itself and takes only what the group before leaves, so nothing of the first
group is lost. When that fills every place, the result is the one without the key. Traps are never
filled. The cost is at most two more pairs of requests for each search.

A list with filled places goes through [candidate selection](agent.md#candidate-selection) with the
first group fixed; `ANSWER_SELECT_IDENTIFIERS_ENABLED` acts only on lists without filled places. The
number of filled places is reported as `identifier_filled` and `rag.identifier_filled`. Measure it
live, for example in the [scheduled evaluation](eval.md#scheduled-evaluation-at-a-site).

<a id="heading-entries"></a>
## 7f. Headings without text of their own (default off)

"How do I plan the migration" may be the title of a chapter that holds only topics. No passage is
that chapter, so the search does not find it by its title. Ingest therefore stores such a heading's
words with the first passage below it, in a second word vector
([ingest](ingest.md#heading-entries)).

With `RETRIEVE_HEADING_ENTRIES_ENABLED` every word search reads that vector (`bm25_headings`)
instead of `bm25`. A match on the heading then brings up the first passage below it, with its own
text and citation, if it passes the filter. The number of requests stays the same. As such a passage
rises, another can leave the list. Exact lookups (3c) always read `bm25`.

A collection without the vector, which only tools can meet, is searched as with the key off, and
`action: heading_entries_absent` is logged once. Pool capture records the key, so two captures can
be compared.

<a id="word-search-fallback"></a>
## 7g. The word search while the embedding endpoint is away (default off)

Without the vector of the question a search fails. With `WORD_SEARCH_FALLBACK_ENABLED` the agent
then searches by the words alone and says so in the answer ([what the user
sees](agent.md#word-search-only)). `src/rosetta/agent/word_fallback.py` decides it; ingest and the
evaluation tools still fail.

**Away means** a connection refused or dropped, a timeout, or HTTP 429, 502, 503 or 504. Anything
else stays an error: an unknown host name, a TLS failure, any other status, a malformed reply, a
question over `EMBED_MAX_INPUT_CHARS`, a failure of Qdrant.

**A wrong setting can look like an outage:** a wrong port, a blocked network path, or a host that
answers with HTTP 503. The pod is then ready with `embed: false` and gives limited answers until
someone notices. `airgap:deploy` accepts that state and `airgap:smoke` refuses it, so run the smoke
test after every deployment with this key.

**Waiting.** A question waits for the endpoint 10 s as a rule (`health_embed_timeout_s`), at worst
30.5 s, or 37.5 s with `HTTP_CONNECT_RETRIES=5`. After a failure that took a second or longer,
searches use the words at once for 30 s; then one call tries again. The full search is back at most
40 s after the endpoint, without a restart.

**What it finds.** One search never mixes both ways. Less is found when a question uses other words
than the manual, and little for a Hebrew question about English manuals. A named identifier still
finds the passages that store it, however they spell it.

<a id="printed-forms"></a>
## 7h. A message number in its other printed form

A manual prints `QQZAB1234I` and the question asks for `QQZAB1234`, or the other way round. Neither
the word search nor the filter finds that entry, so the search looks up the other forms. This is
always on.

- **What is read as a number** (at most eight a question): three to eight letters, three to five
  digits and at most one letter; or five to eight letters and two digits. Job numbers (`JOB01234`)
  are not. Such a number is no identifier: it sets no filter and does not change `query_kind`.
- **Its forms:** without its last letter, or, when it has none, with each letter. Never with another
  letter, since modules of one family differ in nothing else.
- **When:** unless the search already found a passage that opens with the number as asked. A number
  without a letter is looked up all the same, since a line can begin with it and only mention the
  message. Never for a trap.
- **Where:** in the caller's product and version, and in the named manual first.
- **What counts:** only a passage that opens with one of the forms, in a line of its text or in its
  last heading. So a word like `SHA256` changes nothing.
- **Its place:** first, on at most half of the places and within the caps.

It costs one more batch. An error leaves the ordinary result and logs `printed_form_fallback`.
`rag.printed_forms` counts what was found, the completion codes of section 2 included. A passage
that only begins a line with another form counts wrongly.

<a id="script-requests"></a>
## 7i. A request for a script (default off)

"Copy it as in STEP01, the last run ended with S0C4" names what a script works with, not a page to
look up. With `ANSWER_SCRIPT_PLACES_ENABLED` the names in a request for a new script therefore
filter nothing: `query_kind` is `nl` and the weights are those of a sentence. Product and version
still filter, and a message number is still looked up (7h). `/v1/search` never does this.

The first places of such an answer (guidance, an approved script, an example) come from a second
read, described in [agent.md](agent.md#script-places). An approved script is used only when its
passages, put together, have the stored `sha256` of the file.

<a id="diversification"></a>
## 8. Diversification

Neighbouring passages say nearly the same, so without a limit one page could fill the result. At
most `RETRIEVE_MAX_CHUNKS_PER_PAGE` (1) passages of a page and `RETRIEVE_MAX_CHUNKS_PER_DOC` (5) of
a document are kept. A page is the page of the file, because printed labels repeat or are missing.

When too few passages are left, first the limit per document gives way, then the one per page.
Callers must not rely on either in a short list.

<a id="tuning-keys"></a>
## 9. Site tuning keys (defaults unchanged)

What a site can change in search and reranking without a release, each under its own name in
`airgap.env` ([how](deploy.md#site-tunables)). The defaults are the values the release was measured
with; no gain is promised for another one. None of them needs a new ingest. Change one at a time and
compare, for example in the [scheduled evaluation](eval.md#scheduled-evaluation-at-a-site).

| Key | Values (default) | What it changes |
|---|---|---|
| `RETRIEVE_PREFETCH_LIMIT` | 24 to 100 (40) | Passages each request reads while the reranker does not run |
| `DENSE_QUERY_INSTRUCTION` | One sentence, up to 400 characters | The task an embedding model reads before each question; see below |
| `RRF_K` | 1 to 100 (60) | How fast a lower rank loses weight ([4](#rrf-fusion)), also in the merge of a comparison |
| `RRF_WEIGHT_DENSE_NL`, `RRF_WEIGHT_SPARSE_NL` | 1 to 10 (1 and 1) | Weights of vector and word search without an identifier; only their ratio counts |
| `RRF_WEIGHT_DENSE_IDENTIFIER`, `RRF_WEIGHT_SPARSE_IDENTIFIER` | 1 to 10 (1 and 3) | The same for a question with an identifier |
| `RRF_SPARSE_BOOST_SYNTAX`, `RRF_SPARSE_BOOST_TABLE` | 1 to 10 (1, off) | Weight of code and of tables in the word search |
| `DENSE_HNSW_EF` | 64 to 512 (128) | How many near vectors Qdrant follows ([2](#prefetch-filters)) |
| `DENSE_QUANT_RESCORE` | true, false (true) | Whether candidates are compared again with the full vectors |
| `DENSE_QUANT_OVERSAMPLING` | 1 to 4 (2.0) | Candidates compared again for each passage returned |
| `RETRIEVE_MAX_CHUNKS_PER_PAGE` | 1 to 10 (1) | Passages of one page ([8](#diversification)) |
| `RETRIEVE_SPLIT_MERGE` | `by_document` (default), `by_evidence` | How the sides of a comparison become one list ([3b](#multi-path)) |
| `RETRIEVE_IDENTIFIER_FILL_ENABLED` | true, false (false) | Free places of an identifier question ([7e](#identifier-fill)) |
| `RETRIEVE_HEADING_ENTRIES_ENABLED` | true, false (false) | Headings without text ([7f](#heading-entries)) |
| `RERANK_CANDIDATES` | 10 to 300 (50) | Passages the reranker scores, and what each request reads while it runs |
| `RERANK_IDENTIFIERS_ENABLED` | true, false (false) | Whether questions with an identifier are reranked ([6](#rerank-dispatch)) |
| `RERANK_FUSION_ALPHA` | 0 to 1 (1) | Share of the reranker in the order |
| `RERANK_TIMEOUT_S` | 1 to 30 (5) | Seconds for one rerank request |
| `RERANK_BATCH_SIZE` | 8 to 128 (32) | Passages in one rerank request |
| `RERANK_CONCURRENCY` | 1 to 8 (1) | Rerank requests of one search at once; never the order |
| `RERANK_PROMPT` | `none` (default), `qwen3_reranker`, `zerank2` | Words the model needs around its input ([prompt](#rerank-prompt)) |

**`DENSE_QUERY_INSTRUCTION`.** Unset, the model reads "Given a web search query, retrieve relevant
passages that answer the query". Take the wording from the model's card, use letters, digits,
blanks, commas, full stops and hyphens, and put it in quotes. Stored vectors hold no instruction, so
they stay valid. A long sentence shortens the longest question that `EMBED_MAX_INPUT_CHARS` allows.
The scheduled evaluation cannot vary it: compare two deployments.

**Load of deep reranking.** One pass sends `RERANK_CANDIDATES / RERANK_BATCH_SIZE` requests, rounded
up: 2 at the defaults, 10 at 300 and 32, 38 at 300 and 8. A name phrase (7c), a message id beside a
completion code (2) and the identifier fill (7e) add passes of their own, up to four in all.

Research mode counts the requests of one pass, less one, at `RERANK_TIMEOUT_S` each, and the agent
refuses to start when they do not fit the request deadline. What limits a search in any case is the
[quarter of the deadline](#rerank-failure).

**What a search ran with** stands in its trace, as numbers and never as text of the question:

| Span | Attributes |
|---|---|
| `retrieve.search` | `rag.prefetch_limit`, `rag.max_chunks_per_page`, `rag.max_chunks_per_doc`, `rag.dense_hnsw_ef`, `rag.dense_quant_rescore`, `rag.dense_quant_oversampling` |
| `retrieve.rrf` | `rag.rrf_k`, `rag.rrf_weights`, `rag.rrf_type_boosts` |
| `retrieve.rerank` | `rag.rerank_alpha`, `rag.rerank_batch_size`, `rag.rerank_timeout_s` |

**Comparing values offline** ([record and
replay](eval.md#61-record-replay-ab-tune-prod-ranking-from-local)). Capture and replay read these
keys from the shell they run in, not from the pod. The `DENSE_` keys and
`RETRIEVE_HEADING_ENTRIES_ENABLED` change what Qdrant returns, so each value needs a capture of its
own; the others can be compared on a single capture. A capture holds no text of the passages, so a
replay never shows the entry and tie rules (4), the name phrase (7c), the identifier fill (7e) or
other printed forms (7h). Measure those live.

<a id="identifier-patterns"></a>
## Appendix A — Identifier patterns

What counts as an identifier. One set of patterns, `src/rosetta/regexes.py`, reads manuals and
questions, so a name is read on both sides or on neither. A change there is a new [rules
version](ingest.md#rules-version), which embeds the whole corpus again. Patterns for questions alone
stand in `src/rosetta/retrieve/filters.py` and cost nothing. Widen a pattern only after a count on
real manuals: a word read wrongly as an identifier filters the right passages away.

| Family | Read | Not read |
|---|---|---|
| Document number | `SA22-7592-05`, `SA22-7592` | |
| Message id | `IEA500I`, `DFHAC2006`, `DFS058`, `DSNA670I`, `IAT6140`, `CCN3012`, `HASP395` (stored without its `$`) | Module names (`IATUX29`); longer prefixes ([7h](#printed-forms)) |
| Member | Three to eight letters with `xx` or two digits: `IEASYSxx`, `IEASYS00`; in questions in any case | In questions `SMF30`, `SVC99`, `CICS56`, `IMS15`, `MVS38`, `ZOS31`, unless written `NAME(CICS01)` or `member CICS01` |
| Completion code | `S0C4`, `SB37`, `X'0C4'` (stored `0C4`, `B37`), `U4038`, `wait state 064` (stored `W064`) | `S370`, `S390`, form numbers |

- **Names like `SMF30`** number record types, supervisor calls and releases. Manuals write them in
  words ("record type 30"), so a filter would drop the passages that explain them.
- **A bare code** (`0C4`, `806`) counts only directly beside `abend`, `completion code` or
  `system code`, with at most one word such as `code` or `status` between. A code of letters alone
  (`AFB`) counts only in capitals and directly after such a word; otherwise "safe" and "seed" would
  be codes.
- **Reason and return codes** are another family. In a question their value (`RSN X'008'`) is left
  out, unless it belongs to an abend: `abended with return code X'0C4'`. The [resolved-code
  line](agent.md#resolved-system-code) of the prompt still reads it as a completion code; changing
  that awaits the maintainer's decision.
- <a id="step-names"></a>**No identifier in a question (proposed 2026-12-24).** A job step's name such as `S010` is no
  completion code anywhere in the message once JCL, a message of the system or the word "step" shows it as
  one (`//S010 EXEC`, `COND=(4,LT,S010)`, `step S010`), except straight after `abend`. A data set name of three
  or more qualifiers holds no code, message id or member (`SYS1.HASP100.LOAD`).
- **Codes of a dump** are read in questions (proposed 2026-12-24): `SYSTEM COMPLETION CODE=0C4`, `COMPLETION CODE -
  SYSTEM=0C4 USER=0000`. `000` and `U0000` beside another code are not.
- **Where a name ends.** A Hebrew letter ends it too, so `בIEASYS00` is read. A letter of another
  script, or an accented one, does not. `IEASYS01/02/03` yields only the first name.

<a id="names-in-hebrew"></a>**Names in a Hebrew sentence (proposed 2026-12-25).** Hebrew writes "in" or "the" onto the next
word, straight or with a hyphen or a maqaf (`ב-PROD.X.JCL(ABC)`), and endings onto the word before.
A reader of names in a person's words whose pattern does not end the name there takes the text
through `zos_names.names_apart`, which parts the two. What is shown, searched and screened stays as
written. Hebrew inside a name, or behind a path, a value's sign or a system's colon, is not parted:
that word is no name.
