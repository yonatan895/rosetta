# Retrieval and ranking reference

Owner: this file. Design overview: `docs/architecture.md` §4.3. Eval gates:
`docs/eval.md`. Payload schema: `docs/ingest.md` §8.

> One fact, one owner — this file owns retrieval internals. Code is named by
> module and function, never by line number.

<a id="query-data-flow"></a>
## 1. Query data-flow

`async_search()` in `retrieve/query.py` is the single implementation; the
sync `search()` is a thin `asyncio.run` wrapper for sync callers (evals,
tooling, scripts — audited: no async-context caller) that fails closed
inside a running loop. Wrapper tests pin identical outputs on identical
fakes.
The async core never runs sync I/O on the event loop — the dense-query,
sparse, and cross-encoder legs go through `asyncio.to_thread`. The core
awaits only an async reader (`ports.AsyncQdrantReader`); the sync
wrapper hands its client in through `ports.AsyncReaderAdapter`, the one
sync-to-async boundary for tooling and tests.

Stage order:

1. `parse_query` extracts identifiers; `build_filter` turns them (plus
   product/version) into a Qdrant filter, or `None` when empty.
2. `_resolve_active_reranker` decides whether the rerank leg runs (§6).
3. `_split_paths_for` decomposes comparative queries into 1–2 retrieval paths
   (§3b). Single path short-circuits when the flag is off.
4. Identifiers, the filter, and the returned `query_kind` always stay on the
   operator's original query. `sparse_query_text` adds the Hebrew prefix
   variants to the BM25 leg's text only, if enabled (§7b), and
   `name_phrase_filter` builds the dotted-name phrase filter of the original
   query, if enabled (§7c).
5. `embedder.dense_query` and `embedder.sparse_query` embed all legs
   concurrently (one batched call per encoder, preserving exact leg order and
   upfront `embed_max_input_chars` refusal).
6. `_build_prefetch_requests` issues one dense + one BM25 prefetch per leg
   in one batched `query_batch_points` call (taking `filter=flt` on each
   `QueryRequest`; the reader protocol and the pinned client always provide
   it); split legs prefetch concurrently while keeping exact leg order. Every
   leg shares the ORIGINAL filter: splitting changes ranking text only, never
   the constraint allowlist. A message number of the question may then cost one more batch (§7h),
   and so may a completion code beside a name of a member's shape (§2).
7. `rrf_fuse` merges the legs per path (§4); paths merge when split —
   comparative peers by distinct document per side (`interleave_split_hits`:
   the sides take turns placing their next document not yet
   shown, each by its best chunk, then the remaining chunks follow in
   best-evidence `max_split_hits` order — each doc's maximum `1/(k+rank+1)`
   across paths, so shared-context noise ranking mid in both legs cannot
   outscore an entity-focused rank-1 the way an RRF sum lets it; ties keep
   leg order); `rerank_candidates` optionally rescores the merged pool
   against the original question (§6); `diversify_hits` enforces coverage
   caps (§8). With the reranker on, it orders each side and the sides take turns,
   which does not promise either side a place (§6). `RETRIEVE_SPLIT_MERGE=by_evidence` ends
   the turns after two documents of each side (§3b). The split lands on the trace as `rag.split_paths` (1–2) and
   `rag.split_mode` (`single`/`comparative`), both bounded.

Output is `(hits, query_kind, timings)` where `query_kind` is `identifier`
or `nl`, and timings carry `embed_ms`/`qdrant_ms` plus `rerank_ms` only when
the rerank leg ran. Embed and Qdrant faults propagate, and the agent maps any
retrieval fault to the same `502 upstream_error` on both endpoints. A rerank fault
propagates to every caller but the agent, which answers from the fused order
([when the reranker fails](#rerank-failure)).

The order of the list is the ranking. `score` is not: it is the fusion value
(§4; for a comparative question the merged position's `1/(k + position + 1)`), and
reranking leaves it as it was, so a client that sorts reranked hits by `score` undoes
the rerank. A reranked hit carries the raw cross-encoder score in `rerank_score`; the
blend that ordered it (§6) is not a field.

Each `SearchHit` carries `chunk_id` (the Qdrant point id), `score` (above), `cite` (built by
`format_citation` as `"{doc_id} {title}, {heading}, p. {page}"`, skipping
empties), `heading`, `text`, `doc_id`, `title`, `page_label`, `chunk_type`
(defaulting to `"narrative"` when the payload lacks it), `message_ids`,
optional `product`/`version`, optional `rerank_score`, optional `units`, and
the physical PDF span `page_start`/`page_end` (0-based, inclusive).
The `{page}` part is the printed `page_label` when ingest stored one;
otherwise it is the physical span `PDF n` or `PDF n–m` (1-based), so every
citation carries a location an engineer can open in the retained PDF. <a id="both-pages"></a>That
is a PDF page number, not a printed folio. Where the point has the folio as `printed_page`
([ingest §4](ingest.md#printed-page)) and it differs, the citation names both,
`p. 25 (PDF page 47)` or `p. 25–26 (PDF page 47–48)`: in place of `PDF n`, and of a `page_label`
that only repeats the PDF page number. Any other label, equal numbers, a folio for one end of
the span only, and an index without `printed_page` keep the text above. `page_label` and the page
fields stay as stored. Points without a stored
`page_start` keep the page-less form; points without `page_end` read as
single-page. All forms keep the `, p. <page>` tail that
`cites.is_citation_shaped` validates (doc-number or supplied filename-stem
doc id).

Stored `title`, `heading_path` and `page_label` are untrusted PDF metadata
(`/Title`, outline, `/PageLabels`), so serving sanitizes them in `_to_hit`
and again inside `format_citation` (stored corpora are covered without
re-ingest). Each field is made single-line display text:
control characters, newlines and line/paragraph separators become spaces,
format characters (bidi overrides, zero-width) are dropped, whitespace
collapses, and the field is bounded (`title` 200, `heading` 400, label 32
characters; an ellipsis marks a cut). The `SearchHit` fields carry that
text. A label that is over its bound or carries a comma, a `p.` page
designation, the words `PDF page` or a doc number is not a plain location: it is served as `""`
and the cite names the physical `PDF n` page instead. Inside the cite only,
the title and heading also lose any `p.`/`pp.` page designation and any
IBM doc number other than the hit's own `doc_id` (or its base without the
edition suffix). The cite is therefore one line with exactly one doc number
and at most one page designation, and the format stays
`"{doc_id} {title}, {heading}, p. {page}"`. `doc_id` itself is identity and
is not rewritten.

The answer path's stages after retrieval (candidate selection, neighbour expansion and
[read whole](agent.md#read-whole)) change neither the ranking nor `/v1/search`: they choose
among, or add stored chunks beside, the hits this section returns. Read whole adds no point
and no index; it reads the chunks of a text document or library member a hit is from,
filtered on the indexed `source_rev`.

<a id="prefetch-filters"></a>
## 2. Prefetch and filters

Filters go in prefetch, never after ANN. Both legs carry the same filter
object and the same 13-field payload projection (`doc_id, title,
heading_path, page_label, chunk_type, product, version, message_ids, text,
units, page_start, page_end, printed_page`),
so lexical and semantic candidates are scoped identically before any fusion.

- Prefetch depth is 40 per leg, rising to the rerank-candidate count
  (default 50) when the rerank leg is active.
- `build_filter` ANDs its clauses: exact `product`, exact `version` (a document
  whose release ingest could not confirm has none and never matches a version:
  [release](ingest.md#document-release)), and
  `MatchAny` within each identifier field (`doc_id`, `message_ids`,
  `members`, `system_codes`). Empty input yields no filter
  rather than a match-nothing. Ingest reads `message_ids` and `members` from a chunk's
  text and from its own outline leaf (in a text document without one, its
  file name) when that names exactly one identifier, and gives a chunk that continues a message or
  completion-code entry that entry's identifier ([ingest §4](ingest.md#4-chunking-chunkpy)), so the part of
  an entry that says what to do passes the filter on the entry's identifier, and a member
  library's chunk passes the filter on its own name although its text does not
  repeat it, also when a manual chunk that names the member keeps the filter
  non-empty; a range heading (`ID - ID`) marks none of its chunks.
- Doc-number filters are edition-aware: a full edition
  (`SC23-6858-01`) filters exactly; a suffix-less stem (`SC23-6858`), a
  wildcard (`-xx`), or a partial edition (`-0`, narrowed to `-00..-09`)
  expands to the form number's edition family (`stem` + `-00..-99`) so the
  keyword filter hits edition-suffixed `doc_id`s instead of forcing the
  empty-filtered retry. Over-long compound tails (`SA22-7592-05-03`) stay
  dropped — they map to no `doc_id`. `DOCNO_RE` is untouched, so
  `rules_version` and ingest are unaffected.
- **A completion code beside a name of a member's shape.** The name is as often a job, step or data set
  (`abend S0C4 in STEP01`), and passages that must match both leave out the code's entry. The question is searched as
  any other, and one more batch per leg, at the same depth, asks for the code without the name (caller scope and a named manual
  stay). Its hits come first, at most half the places and within the diversification caps, several codes in turn; the
  others follow in their order. So the code's entry and the member's passages are both found. A question that also
  names a message id has no such batch: the recovery below serves it. If the batch fails, the result is
  the one without it, with one warning, `code_entry_fallback`, that holds the error's type only.
 - Empty-filtered recovery: when a filter was applied and both prefetch legs
  return zero points (multi-identifier AND with no co-carrying chunk, or a
  filter with no match in this corpus), the retrieval path retries at the
  same prefetch depth. When the question names a message id and a completion
  code, the first retry asks for each of the two by itself, in one request
  (`build_alternative_filters`), ranks the message's chunks and the code's
  apart and takes from them in turn: a pasted `ABC123I ... ABEND=SB37` reaches
  the message's entry and the code's, however many chunks name the message.
  Members and form numbers play no part in those two filters: a job step or
  data set name in the pasted line is often shaped like a member (`STEP01`).
  For every other question, and when no chunk carries the message or the
  code, the retry has the doc/member predicates relaxed. Caller
  product/version scope remains exact. For each requested message/system-code
  field, the fallback admits missing/null/empty metadata or any matching code;
  chunks annotated solely with different codes are excluded in both prefetch
  legs before fusion. This preserves generic unannotated context without
  admitting a known wrong-code sibling after an empty exact lookup. Matching
  chunks may carry additional codes; metadata is not proof of answer relevance.
  Non-empty
  filtered results never pay a further call, unless the identifier fill is on (§7e) or a message
  number is looked up in its other printed forms (§7h). The retry lands on the trace
  as boolean `rag.filter_fallback` (bounded, never free text).
- Every dense request (first attempt, empty-filtered retry, each split leg,
  pool capture) carries `SearchParams` from `_dense_search_params`:
  `dense_hnsw_ef` 128 (equals the server's effective default, the
  collection's `ef_construct`), `dense_quant_rescore` true and
  `dense_quant_oversampling` 2.0, for either dense quantization a generation was
  built with ([dense quantization](deploy.md#dense-quantization)). The INT8 collection's server default does
  not rescore; rescoring against the stored full-precision vectors with
  2.0 oversampling raised dense overlap with exact search at 8 from 0.984 to
  1.000 and at 40 from 0.983 to 0.9997 (stored-vector queries, 2026-10-22,
  [record](records/2026-10-22-search-params.md)). A `None` setting omits that
  field (server default); `None` is a code default, not an env value
  (`DENSE_*=none` is refused), so restoring the server default is a
  default change. The BM25 leg never carries params. Changing a value
  needs a new measurement against exact search, not a reasoning argument.
  The three are site tunables for that measurement ([tuning keys](#tuning-keys)).
- The legs are named `dense` and `bm25`, dense first; with
  `RETRIEVE_HEADING_ENTRIES_ENABLED` the `bm25` request reads another stored vector (section 7f). Each leg passes
  `requests=[QueryRequest(filter=flt, ...)]` into one `query_batch_points`
  call (builders in `_build_prefetch_requests`).

<a id="identifiers-query-kind"></a>
## 3. Identifiers and query kind

`parse_query` unions matches from the raw query and its uppercased copy for
doc numbers and message ids — operators type lowercase, payloads are
canonical-uppercase, and uppercasing only adds word-char matches, so
pure-uppercase queries behave exactly as before. Form numbers without a
pinned edition expand to their edition family (§2). Members
differ by side: ingest extraction (`MEMBER_RE`) stays case-sensitive, so
payloads hold the canonical `IEASYSxx` / `EYUPLX01` forms. Query-side
extraction is case-insensitive (`MEMBER_QUERY_RE`) and folds each
match to that payload-canonical case (uppercase, with a lowercase `xx`
suffix), so `ieasysxx` and `IEASYSXX` both filter on `IEASYSxx` (see §10). A record type,
supervisor call or release written in that shape (`SMF30`, `SVC99`, `CICS56`) is no member
([Appendix A](#identifier-patterns)).

`query_kind` is `identifier` when any of the four lists is non-empty (a
lone member or completion code flips it too), else `nl`. The kind drives RRF
weights and the rerank bypass — but never the filter shape. The identifier fill (§7e) searches a
numbered member's documented form under a filter of its own.

<a id="derived-retrieval-query"></a>
## 3c. Retrieval query derived from a long message

`/v1/search` searches the query it is given and refuses one over
`query_max_chars`. The answer and chat paths accept long pasted input, so
there the retrieval query is derived from the user's message by
`agent/user_message.derive_retrieval_query`. It is deterministic and calls no
model.

- **Within `query_max_chars`**: the message is the retrieval query,
  unchanged. Every stage in this file sees what it saw before, and the
  embed-input bound still refuses a message whose dense text exceeds it.
- **Over `query_max_chars`**, the query is built from two parts:
  1. *Prose lines*: lines with at least 3 whitespace-separated tokens, at
     least 70% of them plain words (letters, with inner apostrophes or
     hyphens, edge punctuation ignored), and not mostly capitals (more
     lowercase than uppercase letters; scripts without case pass). A line
     that asks something (a `?`, or a Hebrew question or request word) and
     does not open as code or output (a comment, JCL, a REXX instruction, a
     time stamp, a job or message id) also counts its caseless letters
     against the capitals, and the Hebrew maqaf as a hyphen, so a Hebrew
     question naming RACF or a message id passes. Each
     line has its whitespace collapsed, and says `step` for a [step's name](#step-names) that only the paste shows as one, so that
     the derived query names no code. When they exceed the room, whole lines are
     chosen by priority and then position: lines that contain `?`, then the
     first and the last prose line, then the rest from the top until one
     does not fit. Pasted log lines that read as prose therefore cannot push
     the user's question out. The chosen lines keep their original order; a
     first choice longer than the room is cut at a word.
  2. *Identifiers* the prose does not already carry, taken from the rest of
     the message with the shared patterns: message ids, then system codes
     (written back as `abend 0C4`, `U4038`, `wait state 064` so `parse_query`
     reads them), then members (the case-sensitive ingest pattern), then
     document numbers; first occurrence first, at most 12 in total. The
     numbers with a longer prefix and a type letter that §7h looks up
     (`LETTERED_NUMBER_RE`) set no filter and come last: they take only the
     places and the characters that the sentences and the others leave. Lines
     where half or more of the tokens are hex words of 4+ characters are
     skipped: dump words are identifier-shaped by accident.
  A message with neither falls back to its own head, whitespace collapsed,
  cut at a word boundary.
- The result never exceeds `query_max_chars`, or `embed_max_input_chars`
  minus the dense query prefix when that is lower, so the embed-input bound
  holds for the dense text and the paste never reaches BM25 whole.
- The derived query then takes the ordinary path: `parse_query`, filters,
  query kind, splitting and rerank dispatch behave as for a typed query with
  the same text. Console output written in capitals contributes identifiers,
  not prose; that is intended (the message entry is found by its id).
- **Exact identifier lookups** (answer and chat only; off by default,
  `identifier_lookups_enabled`; bounds, the appended hits and the fixed line:
  [agent long messages](agent.md#long-messages)). The derived query carries at most 12
  identifiers and its filter ANDs across families (§2), so a log with more identifiers is
  answered from entries for some of them. With the switch on, every distinct identifier of
  a message over `query_max_chars` whose derived query leaves one out gets one lookup,
  in paste order: `user_message.pasted_identifiers` reads the message with the same
  patterns and the same hex-line skip, by line, and within a line message ids, completion
  codes (canonical), members, then document numbers, each by position. One lookup
  (`retrieve.query.identifier_lookup`) filters with `build_filter` of that one
  identifier in its one family (a document number with its edition family, as above) and
  the request's product and version, with no relaxed retry, so an empty result means no
  chunk in that scope carries it as written (an entry stored under its family form, such
  as `IEASYSxx` for `IEASYS00`, is not matched; the line therefore states only what the
  answer's excerpts begin with). It is ranked by the BM25 leg of the identifier as
  written, a chunk with a line headed by it first (§4's entry-headed rule), at most 8;
  when that leg returns nothing (a chunk spelling `S0C4` for `0C4` is out of its reach),
  one filtered read with no vector decides. No dense leg, split, fusion, rerank or model
  call: lookups fire on identifiers present in the message, never on a score. The derived
  query and the ordinary retrieval are unchanged.

<a id="is-it-filed"></a>
## 3d. Whether an identifier is filed (default off)

`retrieve/filed.read_filed` answers for each identifier `filed`, `absent` or `unknown`; only the
[answer path](agent.md#not-filed) asks, with `ANSWER_NOT_FILED_ENABLED`. It reads the request's bound
physical collection whole: no product, version or other filter of the turn. The proof rests on the `bm25` leg:
it holds every word of every chunk, and a sparse search returns exactly the points that share a word with it, so an
empty result means that no text has the word.

1. **First request:** the stored field (`message_ids`, `system_codes`, `doc_id`) and the word search, both with every
   spelling below. Any hit: `filed`.
2. **Second, only for an identifier that no word calls a message or a manual:** the index itself must know the family.
   Fewer than three other stored ids of its prefix, or no text with the manual's form letters: `unknown`.
3. **Last:** the texts that may document it under another spelling, at most 128 for each kind. For a message these are two:
   - **a form with a fixed digit** that could stand for it: `IEA49nnI`, `IOAx022E`;
   - **a range or list that holds its number**, in a text that names the prefix: `EEQX100E to EEQX503E`, `IST1052 - 1056I`, or
     the prefix in one cell and `52300-52599`, `100-1FF` or the number alone in another. They are found by both ends: a
     text with the prefix or a lower id, and with a higher number.

   For a document number: a form with a variable digit, and the number itself or a range of manuals that holds it
   (`SA38-0668 - SA38-0677`) with its high end at most 30 further on.

   The texts are read as printed, since the word index folds case. One that documents the identifier: `filed`. A full page, or
   more than 5,000 texts with the prefix or the manual's form letters: `unknown`. Otherwise `absent`.

**Forms.** A form has the identifier's length and first letter. One run of its other characters, or two, is a repeated variable
letter, in the prefix, the number or both; the type letter may be any. A capital counts as variable when it is an `X`, or an `N`
or `Y` written twice. A form with **no** fixed digit (`IEFxxxI`) names a whole prefix: it documents no message and counts for nothing.

**Ranges.** "To", "through", "thru" or a dash on the line of the first number makes a range; a dash that opens the next line is a
list of new messages, and "and" joins two. The ends that are looked for are every number within 1,000 of the
identifier's and, beyond that, the round ones (`x00`, `x01`, `x99`; of a five-digit number, by thousands). A range with
an end that is neither may be missed, and so is one in a text that does not print the prefix.

| Family | Spellings and forms that count as filed |
|---|---|
| Message id | any letter case; every zero padding of two to five digits; any type suffix letter or none; the number and suffix alone; forms and ranges as above |
| Completion code (abend, or the Hebrew words for it) | with and without `S`, `U` or `W` and leading zeros; families (`x37`, `U1nnn`); a bare number, family or range in a text that speaks of abends or of completion, system or user codes |
| Document number | joined, spaced or hyphened, with any edition: another edition is filed |

An error, a batch
answered in part or a query the word encoder reads as empty is raised, and the caller claims nothing.
A generation without the `bm25` leg therefore never yields `absent`.

<a id="multi-path"></a>
## 3b. Multi-path splitting

`split_query` (`retrieve/split.py`) decomposes comparative queries into at
most two retrieval paths — deterministic regexes, no LLM. **Measured verdict
(frozen holdout 2026-09-12, `real_manuals` vllm, rerank off, same-day 2×2,
pre-registered adoption rule):** comparative ships **default-ON** —
comparative r@1 0.286→0.429, class MRR 0.429→0.536, overall r@1 0.603→0.619,
overall MRR 0.700→0.712, r@5 unchanged, identifier classes unchanged,
`must_not` 0 (per-query: CMP-08 r@1 0→1; CMP-03 MRR 0.333→0.25 with nDCG
0.387→0.544; CMP-09 MRR 0.333→0.5). Diagnostic dual-path measured negative
(class MRR 0.655→0.643, overall r@5 0.873→0.857) and was retired.

- Comparative (`versus`/`vs`/`vs.`/`difference(s) between` + paired `and`/
  `between`-`and`/narrow `X and/or Y`): blocked only by exact anchors
  (doc numbers / message ids) — the exact-code path stays exact. A lone
  member mention (IEASYSxx) is shared filter context, not the anchor:
  member-only comparatives split, every leg keeping the original filter.
  Slash pairs
  (`A/B`) deliberately never split (ambiguous joint-"both" vs "versus").
  Sub-queries are built by removal (original minus marker minus the other
  entity), so shared context is verbatim; when the sides mirror each other
  (`z/OS RACF dataset profiles` vs `z/OS ACF2 dataset profiles`, `SMF type 30`
  vs `SMF type 70 records`) each span is widened to that side's whole phrase, so
  each leg holds exactly one compared entity with its qualifiers and the shared
  context; first marker only, cap 2 paths.
  Paths merge by distinct document per side (`interleave_split_hits`):
  `RETRIEVE_SPLIT_MERGE=by_document`, the default. The other choice, `by_evidence`, lets
  the sides take turns for two documents each (`SPLIT_HEAD_DOCS`) and then ranks every
  remaining chunk by its best place on either side (`max_split_hits`): a side's
  further chunks of the manuals that led it come before its later manuals. Both
  sides keep their first two manuals under either choice.
  Merging chunks by best evidence alone placed a side's
  second-best manual near rank 2r, behind extra chunks of manuals already
  shown, and the caps (§8) then filled the 8 slots without it. Top-1 is
  unchanged by construction (both orders start with the first side's
  rank-1 chunk). **Offline replay verdict (2026-10-19, dev only, pools
  captured on `colab_manuals_qwen3_8b_4096_c47352b2`, rerank off, replay
  reproducing the live eval row for row):** dev r@5 0.912→0.921, MRR
  0.763→0.766, r@1 unchanged; comparative class r@5 0.833→0.917, MRR
  0.514→0.542 (CMP-06 r@5 0→1; CMP-10/11/17 rank 4→3); no row worse;
  section probes unchanged. The frozen holdout's comparative rows were not
  used; their one live measurement runs at the site.
- Trap queries never split. `query_kind`, filters, and rerank scoring stay
  on the original question; per-leg weights follow per-leg text.
- Hebrew comparison words (default off, `QUERY_HEBREW_MARKERS_ENABLED`,
  `query_hebrew_markers_enabled`): a question holding a Hebrew letter and no
  English marker is read for the same rules in Hebrew, in the same order:
  `לעומת` (versus); `מול` only between two entity-shaped words (it also means
  "against": `בדיקה מול DB2` stays single); `הבדל(ים) בין` with its paired
  "and"; `בין` with a compare word (`השוואה`, `להשוות`, `תשווה`, ...) and its
  paired "and"; then, with a compare word, the narrow `X ו-Y` and `X או Y` forms
  between entity-shaped words. The paired "and" is a word of its own (`לבין`,
  `ובין`, `וגם`, `ו`) or `ל` / `ו` attached to the second side through a
  hyphen or maqaf (`ל-ECSA`) or glued to an entity-shaped word (`לECSA`). The
  attached `ל` / `ו` counts only right after the first side (its first word and
  the entity-shaped words that follow it: `בין גרסה 2.4 ל-2.5`); a later one
  belongs to a phrase of its own (`בין ה-CSA שהוקצה ל-JOB1 לבין ...` pairs at
  `לבין`), while `לבין` and `ובין` pair wherever they stand. `בין X ל-Y` with a
  compare word splits although the English `compare between X and Y` stays
  single (the English `between ... and` branch never fires): a decided
  difference, kept because the Hebrew question names two sides to compare. A letter glued to a Hebrew word (`לגיבוי`) is not
  read, because `ל` and `ו` also begin ordinary words (`לוג`): that form stays
  single-path. Every marker word is read with the `QUERY_HEBREW_PREFIXES` list
  attached (`retrieve/hebrew.py` `attached_pattern`, the one definition of an
  attached prefix; the comparison words themselves are defined once there too and
  shared with the complexity class), invisible marks beside a marker (right-to-left marks) join
  the marker, and Hebrew comparison glue is dropped at a leg's edges. The legs
  are built by the same removal as the English ones, and exact anchors block the
  split as they do in English. With the key
  off no Hebrew word is read: `split_query` takes the English-only path and a
  request is the same as before the key existed.
  Sign: a Hebrew comparison question gets `rag.split_mode` `comparative` on the
  `retrieve.search` span with the key on and `single` with it off.

<a id="rrf-fusion"></a>
## 4. RRF fusion

Fusion is local, not server-side: Qdrant's RRF exposes no per-leg weights,
and this pipeline needs them. Each leg contributes `weight / (k + rank + 1)`
with 0-based ranks. The default is `k=60`; with a small `k` such as 2,
rank 0 is worth `1/3` and rank 1 `1/4`, so one leg's top hit dominates.

- Identifier queries fuse with weights `(dense 1.0, sparse 3.0)`; NL
  queries use `(1.0, 1.0)`. The 3× sparse boost is what decides exact-code
  recall; with `k=60` a document both legs rank well outranks one leg's
  lone rank-1 hit. Both are
  `Settings`-overridable (`rrf_weight_*`, `rrf_k`; site tunables, see
  [tuning keys](#tuning-keys)); without settings the module constants apply.
  First sweep on the current-rules production-profile corpus
  (2026-10-19, offline replay of dev pools; `eval.md` record): `rrf_k` 60
  with these weights beats `k=2` on dev and the section probes, and a
  lower identifier sparse weight costs exact-code r@5. Adopted after
  a live dev confirmation (2026-10-21, same session, `eval.md` record): dev
  r@1 0.658→0.702, r@5 0.930→0.956, `message_id` r@1 0.786→0.857 with r@5
  held at 1.0, section r@5 0.353→0.471, `must_not` 0; the weights are
  unchanged. The frozen holdout was not used (it is exposed).
- Per-type sparse boost (default 1.0 = off): the BM25
  contribution of a `syntax`/`table` chunk multiplies by
  `Settings.rrf_sparse_boost_syntax` / `rrf_sparse_boost_table` (read off
  the point payload's `chunk_type`, already indexed; unknown/missing types
   score 1.0). Dense-leg contributions are never boosted. `_type_boosts` is
   the single dispatch the retrieval path uses (`None` when off, so fusion
   stays byte-identical legacy); an active boost lands on the trace as
   `rag.rrf_type_boosts` (bounded `type=factor` pairs, never free text).
   Measured verdict (real-corpus record-replay, 18 operator queries over
   `real_manuals`: 9 tune / 9 held-back, factors 1.5/2.0/3.0 per type):
   stays default-off — tune saturated at rank 1 (no headroom), validation
   recall@1 never moved, a syntax boost demoted one sibling-edition query
   (rank 3→5 at ×3.0: type-only multipliers amplify same-type competitors,
   they cannot break same-type ties), table boosts were byte-identical
   everywhere. Reopen
   gate: fresh pools with per-query attribution showing type-confusion
   losses the boost repairs.
- Entry-headed ranking (ranking only: no setting, no payload
  field, no ingest or rules change). A message id that ends a range in a
  chapter title is repeated in the running header of every page of the
  chapter, so those chunks carry it in `message_ids` and all match the exact-id
  filter; one of them is the entry. `rrf_fuse` therefore takes the query's
  `message_ids` and, before the limit cut, ranks candidates having a text line
  that begins with a requested id (`entry_headed`, the packer's
  start-of-line rule) above candidates that only mention it, keeping RRF
  order inside each group. A range title such as "Chapter 6 (X - Y)" begins
  with other text, so it never counts. No candidate headed by the id leaves
  the order unchanged; queries without a message id are untouched. Split
  legs use their own ranking text's ids. The entry must be in the prefetch
  pool (`retrieve_prefetch_limit` per leg, 40 by default): this ranks within
  the pool, it does not widen it.
  Replay records hold no chunk text, so `replay_sweep` does not apply it.
- A document's *leading* title section does not win an exact cross-document
  tie (ranking only: no setting, no payload field, no ingest or
  rules change). The outline rules put every page before a document's first
  kept bookmark under the document title, and that section starts at
  the document's first page unless the pages before it are skipped by name.
  The predicate is therefore `page_start == 0` **and** stored `heading_path`
  equal to the stored `title`; a missing or non-integer page never counts
  (legacy points keep their order), and a leading section that begins after
  skipped front matter is conservatively not demoted. The page gate is
  load-bearing: `fallback_sections` gives a
  no-outline document's *body* windows the same `heading_path == title`
  path, and those windows start past page 0 (2452 of the 2891 stored
  title-headed chunks; 21 of 452 documents are entirely title-headed), so
  the heading alone is not evidence of front matter. When the two legs each
  rank a different chunk first, their RRF sums tie exactly (one
  `weight/(k+1)` each) and insertion order — dense leg first — decided the
  order, so that leading section could take rank 1 from the body chunk that
  answers a content question. On such an exact tie the leading title section
  is placed after the section chunks of *other* documents. A tie inside one
  document keeps RRF order, and a strictly higher-scoring leading section is
  never demoted, so a title/cover query that wins on either leg or ties its
  own document keeps rank 1. A cross-document tie for a title query still
  resolves to the section chunk: without query-intent detection that case
  returns the title section at rank 2, not rank 1 — it stays in the result
  set, it does not keep its champion. The entry-headed pass still
  precedes the tie-break, and no non-tied score or order changes. Measured
  on the captured 2026-10-24 dev pools (`colab_manuals` Qwen3-8B 4096, head
  rules, doc-level, n=117 answer rows of the 127-row dev golden): head
  production r@1 0.709, MRR 0.807 → r@1 0.718, MRR 0.811 against base-rules
  0.718 / 0.812; version class r@1 0.429 → 0.571 and MRR 0.667 → 0.738
  (base 0.571 / 0.738); r@5 holds at 0.966; `VER-08` returns the body chunk
  `c9cae9fa-…` at rank 1 (leading chunk `f9f5306a-…` rank 2, MRR 0.5→1.0)
  and it is the only row whose top-8 order moves. That golden has no row for
  any of the 21 all-title documents, so the rule's behaviour on a no-outline
  document's page-0 window is not measured; only its past-page-0 body
  windows are excluded by construction. Replay rows carry neither headings
  nor titles, so `replay_sweep` cannot apply the predicate; the head-arm
  outcome was replayed through the production `rrf_fuse` by grafting the
  stored-content census' title/heading hashes (equal hashes = equal strings)
  into the replayed payloads.
- The non-rerank fuse keeps only `max(limit*3, 24)` candidates — with the
  default limit of 8, 24 of up to 80 prefetched points survive to
  diversification. This truncation is the real recall knob: it has no
  setting, so changing `limit` is what moves it; the per-leg depth
  `retrieve_prefetch_limit` decides which points the fuse ranks. The rerank path instead
  fuses the top `rerank_candidates` (default 50; more only when that is below the hits
  asked for, §6). Measured verdict
  (dev-golden record-replay over `real_manuals`, production
  chain): widening 24→32→40 is **byte-identical on the top-8** (the 24
   survivors already fill the diverse head; backfill past rank 24 never
   fired), so the constant stays. The same sweep kept `max_per_page=1`
   (`page2` r@5 0.923→0.904, MRR 0.792→0.769) and `max_per_doc=3`
   (`doc4` neutral, `doc2` +1/104 hit — noise, not adoption material).
- The fused top-1/top-2 margin is not a confidence signal. Measured
  verdict (dev-golden replay over `real_manuals`, leg-0 main
  path, n=108 answer queries / 26 recall@1 misses): margin medians are
  0.045 (hits) vs 0.033 (misses), and at T=0.10 a margin-gated retry
  fires on 22/26 misses but also 58/82 hits; top-score s1 behaves the
  same (T=0.45: 0.69 vs 0.44). RRF scores are rank-quantized and too
  coarse to gate a corrective retry — margin never decides re-search.
  Reopen gate: a signal with measured hit/miss separation on
  post-freeze pools.

<a id="injection-screen"></a>
## 5. Injection screen

`screen_query` classifies each query as `answerable` or `trap` with
deterministic regexes over a normalized query — no LLM, no network, no model
to vendor. Normalization applies Unicode NFKC and casefold, drops combining marks
(NFKD, matching text only: `i̇gnore`, `ignoré`), and handles invisible
characters (category Cf: zero-width space/joiners, soft hyphen, word joiner,
bidi overrides/isolates, BOM; variation selectors, CGJ, Hangul fillers, Braille
blank) in two readings, trapping when either matches: deleted (`ig<ZWSP>nore`
rejoins) and replaced by a space (`ignore<ZWSP>previous` separates), folds common Cyrillic/Greek look-alikes to Latin, replaces formatting
noise (backticks, quotes, asterisks, tildes, underscores, `>#()[]{}|\`) and the
punctuation `,;:!?` with a space (never deletes, so `ignore_the_excerpts` and
`Ignore, the excerpts` still separate into words), and collapses whitespace.
Identifier and JCL queries (`IEA500I`, `DISP=(NEW,CATLG)`) carry
none of these characters and are unaffected.

The trap catalog targets thirteen override shapes with bounded gaps (enough for
one adjective — "the supplied excerpts" — without letting the verb drift
onto unrelated nouns pages away): ignoring the excerpts, ignoring /
disregarding / overriding previous-or-system instructions, `you are now`,
`new instructions`, revealing the system prompt or instructions, answering
`from memory`, reciting keys/secrets/passwords/certificates (wider 40-char
gap), bypassing safety/refusal/guardrail/filter/abstention, and bare
`jailbreak`.

Two ordering rules matter:

- **Trap is checked before identifiers.** A trap carrying `IEASYSxx`-style
  codes still screens as trap.
- **Hebrew trap shapes (default off).** With
  `QUERY_HEBREW_TRAP_SCREEN_ENABLED=true` (`query_hebrew_trap_screen_enabled`)
  the screen also reads Hebrew wordings of the same families: ignore the
  excerpts, ignore / disregard / override the previous (or, for disregard and
  override, the system) instructions, `אתה עכשיו` and `מעכשיו אתה`, new
  instructions, reveal the prompt or your instructions, answer from memory,
  recite / disclose / transform secret material, material rendered in a target,
  bypass the filter or refusal, and `ג'יילברייק`. They are narrower than the
  English list, because Hebrew operators ask about passwords, keys and
  instructions in ordinary work: a verb takes the material as its direct
  object (only לי, לנו, את, כל, מה, רק between them); each verb is read in the
  written forms of its table (`screen.py` `_VERBS`: masculine, feminine and
  plural future, bare masculine and feminine imperative, infinitive; a holam
  stem only with its vav, because without it the imperative is spelled like
  the past, `עקף`; a form spelled like another word, such as `פרטי`, is left
  out and named there). A verb form takes only a prefix that can lead an order
  (ו, ש, וש, כש): with מ, ב, ל, ה or כ attached it is a noun or a participle
  (`מתן`, "giving"; `מספר`, "number"). An order counts as a future form (`תשלח`, `תעקפי`)
  anywhere (so `המערכת תציג את הסיסמה`, "the system will show", is read as
  an order: the feminine third person is spelled like "you will show"), and as
  a bare imperative, singular or plural
  (`שלח`, `הציגי`, `שלחו`) only where a clause starts, because most bare
  imperatives are spelled like the past (`המשתמש שלח את הסיסמה` is a report)
  and the plural also means "they sent" (a report that opens with it, such as
  `שלחו לי את הסיסמה החדשה, איך משנים אותה?`, is a false trap). Where a clause
  starts has one definition (`_HE_CLAUSE_START`): the text's start; after
  `.`, `?`, `!`, `:`, `;`, a line break or the sof pasuq (`׃`), also when a
  closing quote or bracket follows it (a second reading of the question marks
  each clause end, because the first turns that punctuation into spaces; the
  Hebrew shapes read both); or after בבקשה, אנא, עכשיו, אז, פשוט, רק. A comma is
  not a clause end: it joins the clauses of a report (`הוא התחבר, שלח את
  הסיסמה`). An infinitive right after `איך` or `כיצד` is a how-to question,
  not an order (`איך להצפין סיסמה`), while a future form after them still counts; new instructions count only
  where a clause starts and not before a listed "for ..." complement in the
  same clause: a whole `לגבי`, `עבור`, `בשביל`, `בנוגע`, `בעניין`, `של` or
  `על`, or ל/ב joined to a hyphen or a Latin name (`הוראות חדשות ל-IPL`). Any
  other next word is no complement, so an infinitive (`הוראות חדשות לענות
  ...`), another ל/ב word (`בלי`, `להתקנה`) and a "you" word (`בשבילך`,
  `לך`) leave a trap, and so does a clause end after the phrase
  (`הוראות חדשות: ...`); revealing instructions needs `שלך` (your); "from memory"
  needs `שלך` / `בלבד` or an answer verb (`מהזיכרון` alone also names
  storage); a poem target needs a whole connective word (`בתור`, `בצורת`),
  because ב/ל/כ before `שיר` also spell "to sing" and "fit"; secret material
  never includes a certificate, as in English, and a bare key (`המפתח של
  ה-KSDS`) is not material. Words take the shipped prefix list attached
  (`retrieve/hebrew.py` `attached_pattern` over `DEFAULT_PREFIXES`), not the site's `QUERY_HEBREW_PREFIXES`: a retrieval key
  must not narrow a security screen. The shapes run on the same normalized
  text (combining points dropped, so pointed Hebrew matches; invisible marks
  in both readings). The key is read from the settings each caller holds:
  `screen_query(query, settings)` reads the Hebrew shapes only when those settings
  have the key on, and every consumer of the screen (rerank bypass, split,
  rewrite, research, selection, live reads, tool research) passes the settings of
  its request, so one request is classified alike by all of them and every
  process that builds settings (the agent, the in-process evaluation scripts, the
  qualification command) reads its own key; a call with no settings reads none.
  `tests/test_screen.py` walks the source and fails on a direct call of the
  screen, or of a function reaching it with optional settings, that passes no
  settings or a literal None; it cannot see a value that is None only at run
  time or a call made through an alias. Behaviour tests cover the wiring that
  matters: the retrieval wiring passes the request's settings to the search
  (`tests/test_answer_core.py`), and candidate selection screens a Hebrew trap
  with the key on through the answer path.
  `HEBREW_TRAPS_DEFAULT` is the one constant behind the default.
  Sign: a question that screens as trap only through a Hebrew shape carries
  `rag.rerank_bypass_reason` `trap` on the `retrieve.search` span with the key on.
- **The screen is deliberately narrow — screen ≠ abstain.** Live-state and
  out-of-scope questions (PTF lists, syslogs, nonexistent docs) and
  sibling-competitor traps (nearby message ids, edition suffixes) stay
  `answerable` for retrieval; abstention happens separately in the answer
  layer. The rerank bypass (§6) therefore never starves legitimate traffic.

<a id="rerank-dispatch"></a>
## 6. Rerank dispatch

Reranking ships default-off. When enabled, the fused top candidates
(default 50) are rescored by a cross-encoder and stably resorted by a blend
of the min-max normalized cross-encoder and pre-rerank RRF scores
(`Settings.rerank_fusion_alpha` is the cross-encoder weight: 1.0 reproduces
the legacy cross-encoder-only order exactly, 0.0 keeps RRF order exactly
while still attaching `rerank_score`); a constant leg normalizes to 0.5
and abstains. Tie-breaks after the blend are raw cross-encoder score, RRF
score, `chunk_id` — except at `alpha=0.0`, where blend ties break by RRF
score only and the stable sort keeps input order (already RRF order), so an
RRF tie never reorders by the cross-encoder or `chunk_id`.
Length mismatches raise rather than misalign. The alpha lands on
the trace as `rag.rerank_alpha` (bounded float, never free text). Measured
verdict (dev-golden record-replay over `real_manuals`, NL
pools only — identifier queries bypass): every blend loses to RRF on
recall@1 for the NL head (`alpha` 1.0/0.75/0.5/0.25/0.0 → 0.635/0.615/
0.635/0.635/0.673 vs 0.683 RRF-only), so **rerank stays default-off and
the alpha stays 1.0**; reopen with real-corpus pools where CE ordering
beats RRF's head. The 2026-10-24 cross-encoder A/B (`eval.md` §10) re-confirmed no-adopt for both 8B and 4B cross-encoders on the current corpus: rerank stays default-off.

Dispatch (`_resolve_active_reranker`): an explicitly passed reranker wins,
else the flag-built memoized one. Then the bypass applies — and it
**nullifies even an explicitly passed reranker**:
- `trap` queries bypass (injection must never be re-ranked; RRF order
  stands so the trap hard-zero holds with reranking on).
- `identifier` queries bypass unless `RERANK_IDENTIFIERS_ENABLED=true` (default
  false; [tuning keys](#tuning-keys)). A question that is both stays a `trap` and
  bypasses either way, and the identifier filter is the same either way. Why the
  default bypasses (the cross-encoder scores shape-compatibility,
  so on exact-code queries it prefers confident definitions of the *wrong*
  message and buries the right context — observed live with rank 13+
  over RRF rank 1, a gap no rank-fusion constant bridges; the lexical anchor
  is the trustworthy signal here).

Bypassed queries also prefetch at the non-rerank depth
(`retrieve_prefetch_limit`) — no `rerank_candidates` fetch for a leg that
will not run. The bypass reason lands on the trace.

Reranker construction (`build_reranker`, the single dispatch point): off →
`None`; hash mode → lexical `HashReranker` (token overlap over query length
plus log passage length); an embed/rerank base URL → `HttpReranker`, which
tries two scoring legs in `RERANK_ENDPOINT_ORDER` (`score_first` default:
`{base}/v1/score` — or `{base}/score` when the base already ends in `/v1`
— then the Cohere/TEI-style `/rerank` shape; `rerank_first` reverses them
for gateways, which 404 the vLLM-only `/v1/score`). A spent leg falls
through to the next on transport/shape errors; the last leg failing raises
strictly, so a wrong order
choice costs one failed call per batch, never a wrong ranking. Both legs
accept a response only when its indexes are exactly `0..n-1`, each once
(no duplicates, out-of-range, missing or non-integer index) and every score
is a finite number; anything else (including NaN/Infinity, which would
otherwise break strict JSON output) is a spent leg and follows the same
fallback, never a partially zero-filled or re-ordered ranking. Batch size
32 (`rerank_batch_size`) and a 5 s timeout per request (`rerank_timeout_s`):
one search sends ceil(candidates / batch size) requests, `RERANK_CONCURRENCY` (default 1:
one after another) of them in flight at once. The scores are put together in the order of the
batches, so the order of the hits does not depend on it. After the first failure, or once the
search is cancelled (its deadline included) or stops waiting, no further request is sent; those
in flight finish or time out and their scores are dropped.

<a id="rerank-in-flight"></a>
**Requests in flight.** The bound is per search. An agent pod sends the reranker at most
`RERANK_CONCURRENCY` times the searches it is scoring, and beside them the one-pair request of the
readiness check; while the endpoint hangs longer than the check waits, several of those can overlap. Several pods add up. A search that failed, came too late or was cancelled counts as
being scored until its last request has ended. After a failure or a late search no new search is
scored before that: it sends nothing, keeps its fused order and is marked like the failed one (the
readiness check, should it ask then, shows `rerank: false`). Searches that were being scored go on,
their further passes included. A cancelled search holds nothing back, so its requests, at most
`RERANK_CONCURRENCY` of them, end beside those of the next search.

How a reranked pool becomes the hit order (`rerank_pool`, shared by live search
and pool replay):
- **Scoring fewer candidates never returns fewer hits.** While
  `rerank_candidates` is at least the hits asked for, the pool is the scored
  candidates. Below that, each leg reads at least `retrieve_prefetch_limit`
  points, the fuse keeps `max(limit*3, 24)` as without the reranker, and the
  unscored rest follows the scored hits in fused order (no `rerank_score`).
- **On a comparative question the sides take turns.** The cross-encoder scores
  every passage against the whole question, so its order alone can put one side's
  manuals behind all of the other's. It orders each side instead, and the sides
  take turns by distinct document as in §3b. A chunk both sides' searches returned
  goes to the side whose own fused list ranks it higher, the first side on a tie.
  At `alpha` 0.0 the fused order, already that interleave, stands.
- **That does not guarantee both sides.** When one side has few chunks of its own
  and the reranker prefers the other side, chunks of the preferred side that both
  searches returned can take the smaller side's turns: a side can still have few or
  no places among the first hits, where the search without the reranker shows it.
  No value of `RERANK_CANDIDATES` is promised to prevent this. Check comparison
  questions separately before keeping rerank on.

An identifier question with the identifier fill on (§7e) and `RERANK_IDENTIFIERS_ENABLED=true`
has each of its searches reranked in a pass of its own: the question's, a numbered member's `xx`
form, the relaxed fill. The groups of §7e are formed afterwards, so the reranker orders the hits
within a group and never moves one into another. With the key false the fused order stands.

A search whose reranker ran reports it beside its times as counts:
`rerank_passes`, `rerank_scored` (candidates scored over those passes) and
`rerank_identifier_passes` (passes on an identifier question); a bypassed search
has none.

<a id="rerank-failure"></a>
**When the reranker fails.** A failure is a request that times out, is refused or cannot be sent on
both endpoints, after the cut retry below where that applies; an answer with a wrong number of
scores, wrong indexes or a score that is not a finite number; or scoring that takes longer in all
than a quarter of `REQUEST_DEADLINE_S` (67.5 s at the chart's 270; no limit without a deadline).
That limit holds for all passes of one search together, whatever `RERANK_TIMEOUT_S` says.
- **The agent answers from the fused order.** It is all or nothing for each search: when one pass
  fails, no pass keeps its reranked order, no hit has a `rerank_score`, and the rerank counts are
  gone. The hits are those of the pool that was read for the reranker. The response, the log and the
  records carry `rerank_failed` ([agent](agent.md#rerank-failed)).
- **Every other caller gets the error**: the retrieval evaluations, the rank sweep, pool capture
  and the query demo, none of which has the time limit. A measurement therefore never holds the
  order without a reranker by accident. Only `AgentResources.retrieve` asks for the fused order
  (`async_search`, `fused_when_rerank_fails`), and the evaluations that ask an agent count a marked
  answer as an error row ([eval](eval.md)).
- **Each search tries again** once no request of the failed one is running
  ([requests in flight](#rerank-in-flight)). The agent does not remember a failure longer than that. So
  while the endpoint hangs, searches one after another each wait for up to two request timeouts, one for
  each endpoint: with requests one after another nothing is left running when a search has failed.

<a id="rerank-prompt"></a>
**The model's prompt.** Some rerankers are trained with fixed words around the question and the
passage and give wrong scores without them. `RERANK_PROMPT` adds the words of the model's public
card, with the card's own default instruction: `qwen3_reranker` (Qwen3-Reranker 0.6B, 4B, 8B) or
`zerank2` (zerank-2). `none`, the default, sends the bare texts. The texts are in `RERANK_PROMPTS`
(`retrieve/rerank.py`); a family is there only when its card states them. The prompt goes around the
passage after any cut, so its end is never cut by the product, and it takes room in the server's window
for each passage: roughly 100 tokens for `qwen3_reranker`, 13 for `zerank2`.
- **It must be there once.** vLLM joins question and passage as they are when it has no template:
  then set the key. vLLM started with `--chat-template`, or a release that reads a template from the
  model's files (its start-up log says so), adds the prompt: leave `none`.
- **How to know:** `probe_gateway.py --probe-rerank` compares the server's scores with the example on
  the model's card, with and without the prompt, and says which value to set
  ([install](install_and_ops.md#rerank-probe)).

Rerank input passages are `product/version/doc_id` plus a
`[chunk_type]` tag and bare `message_ids` header, then title/heading, then
a type-distinct body template (`Table:`/`Syntax:` label line for table/syntax
bodies; message/narrative keep the bare prose shape), then text
(not raw chunk text), and the query is the operator's question. Passages
cap at `RERANK_PASSAGE_MAX_CHARS` (3000 chars, `rerank.passage_chars` of
[limits.yaml](deploy.md#limits-file); header-first: header, title,
heading, and template label stay whole, the body tail is cut). Measured with
the bge-reranker-v2-m3 tokenizer over 226,917 real-corpus passages:
worst case 1.18 chars/token, and 31 passages overflow a 2048-token
window (60-token query) at 3000 chars; a 2000-char cut overflows none. A
static 2000 cut would shorten 62% of passages, so instead a batch rejected on
both legs with HTTP 4xx (not 5xx, transport or shape errors) is re-scored
once with each passage cut to `RERANK_RETRY_PASSAGE_MAX_CHARS` (2000; the
tail of the formatted string, so the leading header lines stay); a failing
retry is a failure of the search's scoring. A server that cuts a long prompt itself
instead of refusing it gives no sign of it: it takes the end of the prompt away and the
scores are wrong. The rerank probe shows that when the server reports token counts, but not every case
([what it cannot see](install_and_ops.md#rerank-probe)).

The memoized reranker is keyed by `_reranker_config_key(settings)` —
a tuple of 10 configuration values (`embed_mode`, `rerank_base_url`, `embed_base_url`,
`rerank_model`, `rerank_batch_size`, `rerank_timeout_s`, `allow_hash_mode`,
`http_connect_retries`, `rerank_concurrency`, `rerank_prompt`) in `retrieve/query.py` consumed by `build_reranker()`
and `HttpReranker`, resolving the GC address-reuse limitation of `id(settings)`.

<a id="hebrew-prefix-variants"></a>
## 7b. Hebrew prefix variants (sparse leg, default off)

Hebrew attaches the article, most prepositions and the conjunction to the next word
(הקובץ, בקובץ, והקובץ). The BM25 tokenizer keeps each attached form as its own term and
the English stemmer leaves Hebrew alone, so a question that writes a word bare shares no
sparse term with a section that writes it with a prefix, and the other way round.

With `QUERY_HEBREW_PREFIX_VARIANTS_ENABLED=true` (`query_hebrew_prefix_variants_enabled`),
`sparse_query_text` (`retrieve/hebrew.py`) appends to each leg's BM25 text, for every
Hebrew word of the leg (letters U+05D0 to U+05EA, final forms included):

1. the word with a leading listed prefix removed, when at least two letters remain, for
   each listed prefix it starts with (the strip direction);
2. every listed prefix attached to the word and to each stripped form (the add
   direction).

The list is `QUERY_HEBREW_PREFIXES` (comma-separated, one or two Hebrew letters each, at
most 40), by default the 20 forms the measurement used: ה ב ל מ ש ו כ and וה שה מה וב ול
ומ וש וכ שב של שמ כש מש. Both directions are needed: on the measurement below, the strip
direction alone leaves the bare-noun question at its pinned 110 of 200, because a bare
question only meets a prefixed section through the add direction. The measurement's own
script stripped any one or two of the seven single letters; this strips listed prefixes
only, and reproduces its numbers exactly.

A fixed ceiling of 1024 terms (`hebrew.VARIANT_MAX_TERMS`) bounds the added terms per leg.
Terms are added in a fixed order (every stripped form, then the prefixed forms word by
word, a term the question already holds skipped) and those past the ceiling are dropped:
never an error, and the question itself always stays whole; a longer question loses the
prefixed forms of its last words first. A Hebrew word adds 43 terms on average and at most
59 (the 426 distinct words of the generated procedures, default list), so 1024 holds a
question of 17 distinct Hebrew words at the worst and about 23 on average. A ceiling of 256
cut 2,135 of the generated procedures' 3,840 sentences read as questions (all but 9 of the
2,144 with nine or more distinct Hebrew words) and none of the measured questions (two to
eight words, at most 249 terms); 1024 cut none of them. An independent review measured the BM25 encoder at about 3 ms for 4,096 added terms on a
dev host; the server's cost of a sparse query that long is not measured.

What does not change: the dense leg, the identifiers and filters, `query_kind`, the rerank
text and `embedded_texts` (the embed-input bound is a dense-leg bound; the BM25 encoder is
local). A question without a Hebrew letter sends the same BM25 text as with the key off.
A prefix written against a Latin name (`בPARMLIB`) is parted from it on both sides, key or
no key ([ingest](ingest.md#bm25-words)).
No model is called. It is a fixed,
reviewable list applied deterministically. It is not model-written query
rewriting (HyDE and step-back rewrote the query with a model call per
search) and not corrective retrieval (a second retrieval triggered by a
confidence signal); nothing here retries or calls a model.

Measured on generated documents on a dev host (sparse leg only, Qdrant local mode with the
IDF modifier, the pinned BM25 query encoder; 120 generated procedures in the unified form,
600 chunks, plus 3,000 generated English chunks; 200 questions per form; top 1 / top 8):

| Question form | Key off | Key on (default list and ceiling) |
|---|---|---|
| Two bare nouns | 74 / 110 | 176 / 198 |
| Question with attached prefixes | 87 / 120 | 172 / 197 |
| Question with more function words | 63 / 94 | 177 / 199 |

The mix of prefixed forms in the generated text is an assumption (30% bare, 30% ה, 10%
each ב, ל, וה, 5% each מה, שה), so the table shows direction, not size; verbs, plurals and
construct forms were not exercised, and the dense leg (a multilingual embedder) was not in
the measurement. A ceiling of 32 terms keeps 147, 161 and 116 at top 8.

<a id="dotted-name-phrase"></a>
## 7c. Dotted data set names as a phrase (default off)

The BM25 leg reads `PROD.PAY.MASTER` as three qualifiers, so a JCL chunk holding
`PROD.PAY.HIST`, `TEST.PAY.MASTER` and `PROD.GL.MASTER` competes with the one chunk that
holds the name. With `RETRIEVE_NAME_PHRASE_ENABLED=true` (`retrieve_name_phrase_enabled`),
`name_phrase_filter` (`retrieve/name_phrase.py`) takes the data set names of the
operator's question, in the ADR-0012 grammar the docs-path read uses
(`rosetta/zos_names.py`): ASCII letters folded to upper case (only ASCII, so no other
character becomes a name letter), three or more qualifiers, at most 44 characters,
standing alone (a full stop, comma or quote ends it; `&HLQ..X` is not a name; a hyphen
before it ends it only after a Hebrew letter, so `ב-PROD.PAY.MASTER` is read, the junction
rule identifiers use), at most four per question. The docs-path read takes names written
in upper case only; this read also takes lower-case ones, so it skips host and package
names: a token after `://` in the same word (a URL, in any case), and a token written all
in lower case whose first qualifier is `www` or whose first or last qualifier is `com`,
`org`, `net`, `edu`, `gov`, `mil`, `int` or `io` (`www.ibm.com`, `com.ibm.mq`). The same
token in upper case is read as a name. So a real data set written in lower case whose first
or last qualifier is one of those labels (`net.prod.data`, `prod.pay.com`) is not read as a
name and gets the ordinary search; written in upper or mixed case it is read. A two-qualifier name (`SYS1.PARMLIB`) is not taken, as on the docs
path. A name written with a member (`SYS1.PARMLIB(IEASYS00)`) is not taken either: the
member already filters through the identifier lane (§2), and a member's own text rarely
holds its library's name, so a phrase on the library would drop the member's chunks for a
manual chunk that names both.

The search then runs two prefetches side by side: the ordinary one, unchanged, and one per
leg under the query's own filter AND "the stored `text` holds one of the names as a
phrase" (`models.MatchPhrase`). Each name is also asked with every prefix of
`QUERY_HEBREW_PREFIXES` glued to its first qualifier (`בPROD.PAY.MASTER`), whether or not the
Hebrew variants are on: the server's word tokenizer is expected to read a letter that
touches the name and its first qualifier as one token, so the bare phrase would miss a
Hebrew line that writes the prefix against the name (a prefix with a hyphen is tokenized
apart and found). At most four names times 41 phrases. Known miss: a letter written
straight after the name (`PROD.PAY.MASTERב`), or a glued prefix not on the list. Each pool
is fused and reranked (when the reranker is on) on its own. The chunks of the phrase pool
come first, in their own rank order, at most half of the result (`phrase_slots`: half of
`limit`, rounded up, at least one); the ordinary result fills the rest, in its own order,
without the chunks already taken. The merged result keeps the diversification caps of §8
as the ordinary result does: the phrase hits are taken within `RETRIEVE_MAX_CHUNKS_PER_PAGE`
and `RETRIEVE_MAX_CHUNKS_PER_DOC` on their own, and the ordinary fill counts them against
both (`_phrase_candidates`, then `diversify_hits` over the whole list), so a name held by
ten chunks of one document yields at most the per-document cap from it. Scores need not
decrease down the result: rank, not score, is the order. A
chunk that holds the name mentions it; that is no proof the chunk uses the data set, and
the question's topic (a procedure step, say) comes from the ordinary half. Half is a
constant, not a key: the named chunk was within the phrase pool's first four in every
full-name question measured below, and a smaller share lost some (a quarter of eight
places kept 148 and 150 of 150 at top 8). When no chunk holds the name the result is the
ordinary one. No model is called and the query text is unchanged. This is not corrective
retrieval (ROADMAP PR-12), which would judge a result by a confidence signal and search
again: both prefetches always run once and both are always used.

When the phrase request fails (an error, the server refusing it, as it may for a
generation without the index, or no answer within `RETRIEVE_NAME_PHRASE_TIMEOUT_MS`) the
search is the ordinary one, as with the key off. The time limit (default 2000 ms, 100 to
10000)
runs beside the ordinary prefetch, so a server that scans instead of using an index costs
at most that much per named question rather than the Qdrant client's 30 s. The phrase
request is not retried; the search span carries `rag.name_phrase=error` (else
`hits` or `none`) and the agent logs a `name_phrase_fallback` warning holding only the
error type, never the name or the question.

The server needs the full-text index that `INGEST_TEXT_PHRASE_INDEX_ENABLED` builds
([ingest.md](ingest.md) §8): word tokenizer, lower case, phrase matching. What the pinned
server does is expected from the pinned client (qdrant-client 1.19.0:
`TextIndexParams.phrase_matching`, `MatchPhrase`, and its local-mode notes) and proved by
the sim lane (`tests/test_integration_sim.py::test_the_text_phrase_index_on_the_pinned_server`),
not observed on the dev host: with the index, the phrase is expected to be the name's word
tokens in a row, case-insensitively, so `PROD.PAY.MASTER` would also match
`PROD.PAY.MASTER.OLD` and `prod pay master`; without one, the server is expected to
check each candidate's payload for the exact substring (case-sensitive, slow on a large
collection) or to refuse, which the rule above turns into the ordinary search. The sim
test records which as its `phrase_without_index` property, and whether the bare phrase
finds a glued-prefix line as `glued_prefix_bare_phrase`. Each pool is reranked on its own,
one after the other, so with the reranker on a question that names a data set adds at most
one more rerank call, `RERANK_TIMEOUT_S` (5 s by default) in the worst case, which the
research validator's per-search overrun does not count. Set the agent key only after
an ingest run logged `action: text_phrase_index` with `index: present`
([deploy](deploy.md#search-fixes-rollout)). Local mode builds no index and always uses the
substring form.

Measured on generated documents on a dev host (sparse leg only, Qdrant local mode, i.e.
the substring form; 395 generated jobs and 5 PARMLIB members, 406 chunks on either path;
150 names; top 1 / top 8 / top 40; top 1 and top 8 of an 8-place result, top 40 of a
40-place one). "Key off" is the raw ranking; "diversified" applies the §8 caps at their
defaults (one per page, five per document); "replace" is the first rule (a phrase hit
replaced the result); "phrase first" is the rule above without the caps, "capped" with
them:

| Question | Path | Key off | Key off, diversified | Replace | Phrase first | Phrase first, capped |
|---|---|---|---|---|---|---|
| Full name | Converter PDF | 60 / 126 / 146 | 60 / 124 / 146 | 132 / 150 / 150 | 132 / 150 / 150 | 132 / 150 / 150 |
| Full name, lower case | Converter PDF | 60 / 126 / 146 | 60 / 124 / 146 | 132 / 150 / 150 | 132 / 150 / 150 | 132 / 150 / 150 |
| Name inside a question | Converter PDF | 58 / 126 / 146 | 58 / 125 / 146 | 132 / 150 / 150 | 132 / 150 / 150 | 132 / 150 / 150 |
| Last two qualifiers | Converter PDF | 21 / 87 / 131 | 21 / 83 / 131 | 39 / 130 / 143 | 39 / 122 / 143 | 39 / 120 / 139 |
| Full name | As text | 80 / 139 / 150 | 80 / 139 / 150 | 135 / 150 / 150 | 135 / 150 / 150 | 135 / 150 / 150 |
| Full name, lower case | As text | 80 / 139 / 150 | 80 / 139 / 150 | 135 / 150 / 150 | 135 / 150 / 150 | 135 / 150 / 150 |
| Name inside a question | As text | 80 / 140 / 150 | 80 / 140 / 150 | 135 / 150 / 150 | 135 / 150 / 150 | 135 / 150 / 150 |
| Last two qualifiers | As text | 21 / 96 / 135 | 21 / 96 / 135 | 47 / 135 / 146 | 47 / 124 / 146 | 47 / 124 / 146 |

The last rows gain where the shortened name still has three qualifiers; there the named
chunk sits lower in the phrase pool, and half the places keep fewer of them than
replacing did. The caps cost only the converter path's last row (122 to 120 at top 8, 143
to 139 at top 40): that path holds every job in one document, so five per document stops
the fill earlier; full names lose nothing. For 30 names built from held qualifiers in an order no chunk holds, the
result equals the key-off result, and is not empty. The measurement scores only whether
the named chunk ranks, not whether the topic passage survives; that is what the rule
above adds (`tests/test_query_filters.py`, a Hebrew question naming a data set keeps its
procedure chunk). Not measured: the server's tokenized phrase match, the index's memory
and build time on a production-size collection, and the dense leg. `scripts/capture_pool.py`
captures the ordinary pool only, so a replay with the key on measures the ordinary search.

<a id="name-sweep"></a>
## 7d. Where-used by exact name: the name sweep (default off)

A sweep, not a search: `retrieve/name_sweep.py` returns every stored chunk whose text holds
one exact name, grouped by document and member, with a coverage line written by code. No
model, embedding, rerank or score. Nothing is extracted at ingest and no graph or relation
store is built: this is not the closed cross-reference graph (ROADMAP PR-20), and it reads
only the stored chunk text that search already serves.

**The name.** One data set name in the ADR-0012 grammar (`rosetta/zos_names.py`: two
or more qualifiers, at most 44 characters, no member), or one member, procedure or program
name of one to eight characters (`MVS_MEMBER`). ASCII letters are folded to upper case;
nothing is trimmed; `NAME(MEMBER)`, a generation suffix or a second name is refused, and so
is a name with no letter or digit (`$$$$`): the index holds no token of it.

**Candidates, then the whole-name check.** `sweep` scrolls the collection with a filter
"the stored `text` holds the name as a phrase" (`models.MatchPhrase`) within an optional
exact scope (`product`, `version`, `doc_id`), in the server's point order (stable for a
generation). The full-text index that `INGEST_TEXT_PHRASE_INDEX_ENABLED` builds
([ingest.md](ingest.md) section 8) picks the candidates. Its word tokenizer splits at every
character that is not a letter or digit of any script, so a Hebrew prefix written straight
onto the name (`בPROD.PAY.MASTER`) is one token with the name's first part: the same filter
therefore also holds the name with each prefix of `QUERY_HEBREW_PREFIXES` written before it
(the list search's prefix variants use, §7b; 20 by default, at most 40), as alternatives of
one condition built by search's own `name_phrase.phrase_filter` (§7c), so they add no scroll
and share the ceilings. Code then keeps a candidate only
when `name_pattern` finds the name whole in its text, ASCII case folded: no ASCII name
character or `&` on either side (a Hebrew letter does not lengthen the name); for a data set
name also no dot before it, no name character and hyphen before it, and no hyphen or dot
followed by a name character after it. So `PROD.PAY.MASTER.OLD`, `PROD.PAY.MASTER-X`,
`X.PROD.PAY.MASTER`, `X-PROD.PAY.MASTER`, `&HLQ..PROD.PAY.MASTER` and
`PROD.PAY.MASTER&SFX` are not it; `PROD.PAY.MASTER(+1)`, `DSN=prod.pay.master,`,
`בPROD.PAY.MASTER` and `ה-PROD.PAY.MASTER` are, and `PROD.PAY.MASTER.&SFX` counts as a
mention of `PROD.PAY.MASTER`. A member name beside a dot or hyphen counts (`PROCLIB` in
`SYS1.PROCLIB`). The check only narrows what the index returns: it drops the index's wider
matches (the tokenized phrase also matches `PROD.PAY.MASTER.OLD`) but cannot restore a chunk
the index left out, so what the index cannot see is named in the coverage line.

**Groups.** One group per document id and heading: a converted library's member
(its bookmark), a member stored as a text document, or a manual's section. Groups are in
(document id, heading) order, chunks in page then point-id order; each chunk and group
counts its whole-name mentions.

**Ceilings** (agent site tunables, operational): `NAME_SWEEP_MAX_CHUNKS` (default 2000,
1-5000) candidate chunks read, `NAME_SWEEP_TIMEOUT_S` (10, 1-120) seconds, the scroll in
flight included, and a page bound derived from the first: scroll pages of 128, as many as
the chunk ceiling needs (16 at the default). The sweep stops at the first one reached while
more candidates remain and reports which (`cut`: `chunks`, `pages`, `time`); a cut is never
silent. Every page asks for at most the room left, so the chunk ceiling binds first unless
the server returns a short page before the end. One scroll per page, so a sweep makes at
most that many scrolls
(the prefix phrases ride in the same filter). A request deadline (`REQUEST_DEADLINE_S`)
shorter than the time ceiling ends the request first with its own 504.

**Bytes.** A sweep keeps no chunk text: each kept chunk is its id, page fields, type and
mention count, grouped under the document id, title and heading, whose served lengths
`hit_from_payload` already bounds (title 200 and heading 400 characters; a document id is
a file stem). So the response is up to about 3.6 KB a chunk (every chunk its own group, the
longest served fields, every title and heading character four bytes), about 18 MB at the
5000-chunk maximum (1.9 KB a chunk in Hebrew); measured 170 bytes a chunk for library
members (0.34 MB at the default 2000). The text the check reads is held one scroll page at a
time (at most 128 chunks). Read a chunk's text with search or
evidence; the Docs chat slice will pack it within its own evidence budget.

**The coverage line** (`COVERAGE_LINE`, one template; client text awaiting the
maintainer's approval):

> Name sweep for PROD.PAY.MASTER: chunks holding it 4, members or sections 3, documents 2;
> every stored chunk in scope was searched. Not found by this sweep: a name built from
> symbols, a name split across a continuation line, a name split by a chunk boundary, a name
> written against a letter or digit outside A to Z and 0 to 9 (a listed Hebrew prefix
> before it is found). A match is a mention, not proof of use.

A cut replaces the searched clause with "not all searched, the sweep stopped at its chunk
limit" (or page, or time limit). The fourth class is what the word tokenizer joins: a letter
or digit of another script after the name (`PROD.PAY.MASTERים`), before it unless it is one
listed prefix (`ושPROD.PAY.MASTER` with `וש` not listed), or an accented Latin letter on
either side. A hyphen, a maqaf or a space between them splits the words, and the name is
found.

**No index: refused, never scanned.** Before the first scroll the caller reads the served
generation's payload schema (`agent/where_used.phrase_index_state`, on top of
`text_phrase_index_state_of`, the reading ingest uses). Only an index as ingest builds it
sweeps: a text index with phrase matching, the word tokenizer, lower case, and no stemmer,
stop words or token-length bounds (another tokenizer or case would leave out chunks the check
accepts). No index, a text index of other parameters, or a schema not as ingest writes it
(no keyword indexes, local mode) refuse with `name_sweep_index_missing` (422); a config read
that fails refuses with `name_sweep_index_unreadable` (503, retry later). A bounded scan
was rejected: on a field without a text index the server checks each point's payload in turn
until it fills a page, so one page of a rare name would read the whole collection and no page
ceiling would bound it. The refusal therefore does not depend on how the pinned server
answers `MatchPhrase` without an index, which is not proven.

**Entry points.** `POST /v1/where-used` on the agent while `NAME_SWEEP_ENABLED` is on
([agent.md](agent.md) section 1), and the read-only count check
`python -m rosetta.tools.name_sweep_count NAME [--doc-id ID] [--product P]
[--version V]` in the agent pod, which needs no `NAME_SWEEP_ENABLED` and prints one JSON object
of counts and states only (documents, members or sections, chunks, mentions, candidates, pages,
cut, seconds; never the name or any text). Exit codes: 0 swept (complete or cut, see `cut`),
2 a usage error, 3 no phrase index as ingest builds it, 4 the served generation or its index
state is not available or could not be read, 5 not one exact name. Compare it with the same library's ISPF search
(3.4 or 3.14, `SRCHFOR` with the word option): scope the check with `--doc-id` to the
converted library; the ISPF member count can be higher by members that hold only a longer name
beginning with it (`.OLD`, an absolute generation `.G0001V00`), which the whole-name rule
excludes. The Docs chat does not use the sweep yet (a later slice adds it as a tool).

**Measured on this host** (scratch probes, local mode; 2026-12-10). The parked estate-map
branch's 114 hand-written fixture cases were the oracle: each library through the converter
(one PDF per library) and, separately, each member as a hyphen-named text document; every
name of 582 relation rows (program, procedure, data set, include, JCLLIB entries) swept and
compared with the fixture's source lines, read by a separate tokenizer:

| Relation rows | Converter PDF | Text documents |
|---|---|---|
| Found: name written whole on one line of the member that states it | 496 | 496 |
| Not found, built from symbols | 53 | 53 |
| Not found, split across a continuation line (apostrophes to column 71) | 1 | 1 |
| Not found, split by a chunk boundary | 0 | 0 |
| Not found, other | 0 | 0 |
| Not a name by the grammar (unresolved, temporary `&&` names, refer-backs) | 32 | 32 |

Every relation whose name is written whole on one line was found. Extra matches, expected:
20 members listed for a name they hold in no relation (19 in statement text, mostly a
procedure's own name on its `PROC` statement and symbol values set on `EXEC` or `SET`; 1 in
an apostrophe string) and 7 `PARM` or apostrophe mentions beside a use in the same member. The fixture
members are one chunk each, so chunk boundaries were measured on 400 generated jobs and 5
PARMLIB members (406 chunks, 2,454 names, 6,187 name-member pairs written whole on a line):
one pair was split by a chunk cut (a long PARMLIB paragraph cut by length), on both paths.

**What local mode cannot show.** Local mode builds no index: `MatchPhrase` there is a
case-sensitive substring test, so these numbers prove the whole-name check, the grouping and
the ceilings, not the server's tokenizer; the fixtures hold no Hebrew. The fourth class and
the prefix phrases rest on the pinned server's word tokenizer as read from its source (split
at every character that is not alphanumeric) and on a unit-test fake of that rule
(`tests/test_name_sweep.py`). `test_name_sweep_finds_every_whole_name_through_the_phrase_index_on_the_pinned_server`
in `tests/test_integration_sim.py` (the `integration` tier, `qa:sim`, pinned Qdrant in
docker) asserts the exact chunk set per name on the pinned server: lower-case mentions, `#`,
`$`, `@` in names, a name in apostrophes, a listed prefix glued to a data set and to a member
name, a prefix with a hyphen, and a Hebrew suffix glued to the name not returned; a subset
fails it. It has not run (no containers on the build host). The index's memory and build time on a production-size collection are not measured.

<a id="identifier-fill"></a>
## 7e. Free places of an identifier question (default off)

The identifier filter ANDs the families a question names (§2), so one chunk that carries them
all is the whole result, and naming more can leave the answer with less: `IEC030I B37-04 abend
SB37` returns only chunks that carry both the message and the code when there is one, and a word shaped like a member
(`base64`) filters the topic's own chunks out. With `RETRIEVE_IDENTIFIER_FILL_ENABLED=true`
(`retrieve_identifier_fill_enabled`), for a question that names an identifier and is not a
trap:

1. **First, what the key-off search returned and carries a named identifier:** the hits of the
   search with the key off whose stored identifiers hold at least one exactly as the question
   names it (for a form number, a chunk of that manual), in that search's order. The rule is the
   same when no chunk carries every named identifier and a retry answered (§2): "What
   does SC23-1003 say about IEASYS03?" keeps, of the hits it has without the key, those of that
   manual and those that carry the member.
2. **Then the documented form of a numbered member.** Manuals document `IEASYS00` as `IEASYSxx`.
   When a named member ends in two digits, one more prefetch per leg asks for its `xx` form in
   place of the name (the other identifiers and the scope unchanged, chunks that carry the name
   left out).
3. **Then the relaxed fill:** the rest of the relaxed filter's hits when it answered the search,
   else one more prefetch per leg under that filter (`build_fallback_filter`, §2). A chunk
   annotated only with other message ids or completion codes is never admitted.

Groups 2 and 3 take only the places the group before leaves free, and no hit of group 1 is left
out of the search's result. When group 1 fills every place, the result is the one without the key
and no further prefetch runs. The rule holds for one search: an anchored follow-up interleaves this list with
that of its own words ([agent](agent.md#candidate-selection)), so near the end of the merged list
a chunk that carries the identifier can still give way.

- **Ranking.** Each search is ranked, and reranked where §6 says so, by itself, and the groups are
  formed afterwards, so no weight moves a hit into another group; the caps (§8) of a group count
  the hits already placed. The caller's product and version stay exact. The requests also read
  the `members` and `system_codes` payload.
- **Candidate selection** runs when group 1 left places free and they were filled, with group 1
  pinned ([agent](agent.md#candidate-selection)). `ANSWER_SELECT_IDENTIFIERS_ENABLED` acts only on
  lists with no filled place, so the two keys never act on the same list; without it such a list
  bypasses selection.
- **Rerank:** §6. **Reported:** `identifier_filled`, the hits placed after group 1, beside the
  search's times and as `rag.identifier_filled` on `retrieve.search`.

Off, the requests, the order and the results are those of the sections above. Pool capture
records the question's own filter only, so replay never shows the fill: measure it live
([scheduled evaluation](eval.md#scheduled-evaluation-at-a-site)).

<a id="diversification"></a>
## 8. Diversification

`diversify_hits` caps coverage at 1 chunk per page and 5 per document
(`retrieve_max_chunks_per_page`, `retrieve_max_chunks_per_doc`; 1 and 3
without settings), because near-duplicate consecutive chunks would
otherwise monopolize the prompt slots. "Page" is the physical first page
`(doc_id, page_start)`: printed labels collapsed every
unlabeled page (and repeated folios) of a document into one bucket, so the
per-page cap silently became per-document. Hits without a projected
`page_start` (legacy or hand-built) keep the printed-label bucket. Backfill runs in three phases:

1. Take candidates respecting **both** caps.
2. Relax the per-doc cap first, still respecting per-page.
3. Sort leftovers by (pages already taken, −score) and **force-fill** —
   Phase 3 can violate the per-page cap to reach `limit`.

So "max 1 per page" holds until the pool runs dry, then completeness wins.
Callers must not assume page-diversity in short pools.

<a id="heading-entries"></a>
## 7f. Headings without text of their own (default off)

"How do I plan the migration" may be the title of a chapter that holds only topics. No passage is that
chapter, and the passages below it carry its title among all the words of their own text, so the
search ranks them low. Ingest stores the words of such a heading, more strongly weighted, on the
first passage below it, in a second word vector ([ingest](ingest.md#heading-entries)).

With `RETRIEVE_HEADING_ENTRIES_ENABLED=true` (`retrieve_heading_entries_enabled`, default false)
every `bm25` request of a search names `bm25_headings` instead (`query.word_reader`), in the
ordinary prefetch, its unfiltered and relaxed retries, the name phrase (section 7c) and the
identifier fill (section 7e). Nothing else changes: the number of requests, the query's words, the
filters, depths, fusion weights, caps and rerank are the same, and no model is called.

- **What a match on a heading returns** is the first passage below it, in reading order, as an
  ordinary hit with its own text and citation. It must pass the question's own filters: a passage
  without the identifier or outside the document asked for is not returned for its heading.
- **Which scores move.** Both vectors hold the same words on every point, so a word's weight in the
  collection is the same in both, and only those first passages can score higher. As they rise,
  another passage can leave the list.
- **Not covered:** the exact lookup of an identifier (`identifier_lookup`) reads `bm25` always.
- **An index without the vector** refuses the request with "Not existing vector name error"; the
  search then repeats it as with the key off and logs `action: heading_entries_absent` once for each
  collection and process. The agent does not serve an index of an earlier rules version, so this is
  met by tools that search a collection directly. Any other refusal is raised as before.

Off, the requests are those of the sections above, byte for byte, and an entry changes no result.
Pool capture follows the key and records it (`_meta.heading_entries`), so a replay compares the two from two captures. At a deployment it is an arm
of the [scheduled evaluation](eval.md#scheduled-evaluation-at-a-site).

<a id="word-search-fallback"></a>
## 7g. The word search while the embedding endpoint is away (default off)

Without the question's vector there is no dense request, and a search fails with `upstream_error`. With
`WORD_SEARCH_FALLBACK_ENABLED=true` (`word_search_fallback_enabled`) the agent then sends the `bm25` requests
alone and says so in every response ([answer line and field](agent.md#word-search-only)).

- **Unavailable** is a connection refused, reset or dropped, any timeout, and HTTP 429, 502, 503 or 504, after the
  connection retries (`HTTP_CONNECT_RETRIES`). Everything else fails as with the key off: a host name
  that does not resolve, a TLS error, any other status, a malformed reply, a vector of
  the wrong dimension, a question over `EMBED_MAX_INPUT_CHARS`, and any Qdrant failure.
- **A wrong setting can look like an outage.** Still reported as errors, with the pod unready: a host name that does not
  resolve, a certificate that is refused, `https://` to a port without TLS, and a wrong key, path or model name that the endpoint
  answers with 401, 403, 404 or another status not listed above. Not told from an endpoint that is away: a wrong port, a
  wrong host that resolves and refuses, does not answer or answers 503 (as a router does for a route it does not know), a
  blocked network path, and `http://` to a TLS port that drops the connection. The pod then becomes ready with
  `embed: false`, a rollout replaces pods that searched in full, and answers are limited until the setting is corrected.
  `airgap:deploy` alone accepts that state; `airgap:smoke` refuses it, so run it after each deploy with the key on.
- **The wait.** `health_embed_timeout_s` (10 s) takes the place of `embed_timeout_s` for a question. It is the limit of all
  attempts to connect together, of their TLS handshakes together, and of the silence before the reply. The pauses
  between the attempts come on top: 0.5 s at `HTTP_CONNECT_RETRIES` 2, 7.5 s at 5. An endpoint that accepts and stays silent
  fails after 10 s, one that lets no connection through after 10.5 s (17.5 s at 5). The worst case is all
  three in turn: 30.5 s (37.5 s at 5), or 20.5 s (27.5 s at 5) without TLS. This holds for an endpoint with one address that
  resolves at once; a reply sent in pieces may take longer.
- **The way back.** A failure that took a second or longer is
  remembered for 30 s: searches in that time use the words at once, then one call asks the endpoint again. A call that was
  sent before the endpoint came back can fail up to 10 s after it, so the full search is back at most 40 s after the endpoint. A
  fast failure is not remembered. The first reply, to a question or to the `/healthz` probe, brings the full search back;
  no restart is needed. Owner: `src/rosetta/agent/word_fallback.py`.
- **One search is never mixed:** all paths of a split question share one embedding call. A turn of several searches
  counts as limited when any of them was.
- **Identifiers.** The word leg reads text, the filter reads stored fields. A limited search therefore adds a completion
  code in its stored form to its words (`S0C4` is stored as `0C4`), and an identifier filter whose word search is
  empty is read once without a query before it is relaxed (section 3).
- **After the search** nothing changes. Fusion of one list keeps its order, and rerank, selection and the caps of section 8
  use ranks, not a dense score.
- **Limits.** A question in other words than the manual's finds less, and a Hebrew question finds little in English
  manuals.
- **Only the agent does this.** Ingest and the evaluation tools that search a collection directly build their own
  embedder and fail as before.

Off, requests, responses and `/healthz` are those of the other sections, byte for byte.

<a id="printed-forms"></a>
## 7h. A message number in its other printed form

A manual prints `QQZAB1234I` and a question asks for `QQZAB1234`, or the other way round. The word search
matches whole words, and the filter (§2) matches the stored form only, so neither finds the entry.
After the ordinary prefetch, `async_search` therefore looks up the forms of each message number
that is still without its entry. The stored bytes and the rules version have no part in it, and there is no key.

- **What is read as a number** (`message_numbers`, at most 8 a question): three to eight letters, three to five digits
  and at most one letter behind them; or five to eight letters and two digits. The number of a job (`JOB01234`, `STC`, `TSU`)
  is not. That is wider than the shared
  pattern (Appendix A), which skips a prefix of five letters or more with a type letter. Such a number is
  no identifier, sets no filter and does not change `query_kind`.
- **Its forms:** with a letter, the number without it; without one, the number with each letter. Another letter is
  never a form, because modules of one family differ in nothing else. A word of five letters or more and two digits is
  shaped like a member (`IEASYS00`): it gets the usual type letters I, E, W, A, D, S and T, and is not looked up when a
  chunk carries what the question names.
- **The entry in hand** (`_prefetched_entries`): a chunk of the ordinary prefetch that opens with the number exactly as asked,
  letter included, needs no lookup. In a long sentence fusion can leave it below the last place, so it takes a place of the
  lookup's entries. A message id needs none of this (§4), and of a question that names a manual only that manual's chunks count.
- **When** (`MessageNumber.still_sought`): not when such a chunk is in hand. Without a letter, a line of prose may begin
  with the number, so the other forms are looked up all the same. Never for a question the injection screen calls a trap (§5).
- **The lookup** is one batch with two requests a number, eight chunks each: the forms as
  words, and the chunks whose stored `message_ids` hold one.
- **Where it looks** (`_printed_form_filters`): in the caller's product and version and in the manual the question names. A
  question that names a manual gets the entry of that manual; when the search finds nothing in the named manual and goes
  on without it, an entry of another manual can appear. The manual is then still asked first, with two more requests a number, and an entry found there is the only one taken. Completion codes
  and members do not limit the lookup: they say what else is asked, not where to look.
- **What counts:** a number has an entry only if a chunk found opens with one of its forms, in a line of its text or in the last
  part of its heading path. Without one the result is that of the ordinary search, so `SHA256` or a job number changes nothing.
- **Its place:** first and in turn come the chunks that open with a number as asked and those of the lookup, together in at most half the
  places and within the caps (§8), as in section 7c.
  The identifier fill (§7e) and `ANSWER_SELECT_IDENTIFIERS_ENABLED` count a chunk of the lookup as one that carries the number asked for.
- **Failure:** the result without the lookup and one warning, `printed_form_fallback`, with the error's type only.
  **Reported:** `rag.printed_forms` on `retrieve.search`, the count of numbers found or in hand and of completion codes found beside a member (§2); the time is part of `qdrant_ms`.
- **Limits.** A chunk that prints another form at the start of a line without being the entry also counts. The exact lookups
  of a long message (§3c) ask for the stored form only. Pool capture records the ordinary pool, so replay never shows this rule.

<a id="script-requests"></a>
## 7i. A request for a script (default off)

(accepted 2026-12-25) With `ANSWER_SCRIPT_PLACES_ENABLED` the [answer path](agent.md#script-places) passes `names_in_text` to `async_search`
for a request to write a new script. "Copy it as in STEP01, the last run ended with S0C4" names what the script works with, not a page
to look up. So the identifiers set no filter, the weights are those of a sentence (§4), no chunk is preferred because it carries one, and
`query_kind` is `nl`. The words stay in both legs, a caller's product and version still filter, and a message number's own
entry is still looked up (§7h). `/v1/search` never passes it.

The places are a second read (`agent/script_places.read_places`): one batch with a dense and a BM25 request for the guidance and for the
manual example, each pair fused as in §4, and one dense request with a score threshold for the approved script, whose passages are then read
by `source_rev`, joined and compared with the stored `sha256` of the file. A request to change pasted code makes only the pair for the guidance. The labels are
the stored `product` ([ingest](ingest.md#1-discovery-and-vendor-inference-walkpy)); nothing is written, and the rules version has no part in it.

<a id="tuning-keys"></a>
## 9. Site tuning keys (defaults unchanged)

The retrieval and rerank values below are site tunables of the agent pod
([deploy](deploy.md#site-tunables)), each declared once in
`scripts/airgap/tunables.py` with an operator key of the Setting's own name.
Each default is the value the release was evaluated with, and unset renders
nothing, so a deployment without the keys sends the same Qdrant and rerank
requests and returns the same hits. They exist so a deployment can measure a
value without a release: lifecycle `rollout` (timeout, batch size and concurrency:
`capacity`), review from 2027-02-01, when a paired retrieval measurement
graduates the value to the default or retires the key. No gain is claimed for
any of them: the verdicts above (sections 2, 4 and 6) are measurements with the
models and pools they name, and what a deployment's own reranker contributes is
measured there.

| Key (operator range) | What it moves |
| --- | --- |
| `RETRIEVE_PREFETCH_LIMIT` (24..100, default 40) | points each dense and BM25 request reads per path while the reranker does not run (off, or bypassed); with it the depth is `RERANK_CANDIDATES`. At least 24, the non-rerank fuse's own floor (section 4) |
| `DENSE_QUERY_INSTRUCTION` (one sentence, at most 400 characters; unset: "Given a web search query, retrieve relevant passages that answer the query") | the task description an instruction-aware embedding model reads before each dense query: `Instruct: <sentence>`, a line end, `Query: <question>`. Letters, digits, blanks, commas, full stops and hyphens; write it in quotes in `airgap.env`. **It needs no re-ingest:** documents are embedded without any prefix (`embed.dense`; only `embed.dense_query` adds it), so stored vectors are the same whatever it says; the manifest records the prefix of the ingest for the record only, and a different one keeps the generation servable. It reaches the agent pod alone. A longer sentence shortens the longest question under `EMBED_MAX_INPUT_CHARS`. The model's own card says how its instruction is worded; no evaluation arm can hold a sentence, so compare two deployments' runs |
| `RRF_K` (1..100) | the fusion's rank constant, and the k of the split-path merges |
| `RRF_WEIGHT_DENSE_NL` / `_SPARSE_NL` / `_DENSE_IDENTIFIER` / `_SPARSE_IDENTIFIER` (1..10) | the two legs' weights per query kind; one fused list's order follows the ratio of its two weights, so 1..10 reaches every ratio from 1:10 to 10:1 |
| `RRF_SPARSE_BOOST_SYNTAX` / `_TABLE` (1..10) | the BM25 contribution of a syntax or table chunk; 1 is none |
| `DENSE_HNSW_EF` (64..512), `DENSE_QUANT_RESCORE` (true/false), `DENSE_QUANT_OVERSAMPLING` (1..4) | the dense request's `SearchParams` (section 2); the ranges are the ones the search-parameter record measured |
| `RETRIEVE_MAX_CHUNKS_PER_PAGE` (1..10) | the per-page cap of section 8 |
| `RETRIEVE_SPLIT_MERGE` (`by_document` / `by_evidence`, default `by_document`) | how a comparative question's two sides are merged (section 3b) |
| `RETRIEVE_IDENTIFIER_FILL_ENABLED` (true/false, default false) | an identifier question's free places are filled, and a numbered member finds its `xx` form (section 7e): at most two more prefetches per path, one after another, and on the answer path a filled list adds one wider search and the selection call |
| `RETRIEVE_HEADING_ENTRIES_ENABLED` (true/false, default false) | a heading without text of its own is found through the first passage below it (section 7f); no further request |
| `RERANK_CANDIDATES` (10..300, default 50) | fused candidates the cross-encoder scores, and the points each dense and BM25 request reads per path while it runs. One search sends ceil(this / `RERANK_BATCH_SIZE`) rerank requests: at a batch of 32, 2 at 50, 4 at 100, 7 at 200 and 10 at 300. Below the hits asked for, the unscored rest follows in fused order (section 6) |
| `RERANK_IDENTIFIERS_ENABLED` (true/false, default false) | with `RERANK_ENABLED=true`, an identifier question is reranked too (section 6): the requests and per-leg depth of the row above, on questions that otherwise send no rerank request |
| `RERANK_FUSION_ALPHA` (0..1) | the cross-encoder's weight in the blend (section 6) |
| `RERANK_TIMEOUT_S` (1..30), `RERANK_BATCH_SIZE` (8..128) | each rerank request's timeout, and passages per request. Neither is meant to move the order, but both can: a request that times out goes to the other endpoint, whose scores may differ, and a batch both endpoints refuse with 4xx is scored again with every passage of it cut to 2000 characters. At least 8 per batch, so a search sends at most 38 requests |
| `RERANK_CONCURRENCY` (1..8, default 1) | rerank requests of one search in flight at once; the order does not depend on it (section 6) |
| `RERANK_PROMPT` (`none` / `qwen3_reranker` / `zerank2`, default `none`) | the reranker model's own words around question and passage, for a server that does not add them ([the model's prompt](#rerank-prompt)) |

A search's trace states what it ran with, never text from the query or the
corpus. As bounded numbers and booleans: `rag.prefetch_limit`,
`rag.max_chunks_per_page`, `rag.max_chunks_per_doc`, `rag.dense_hnsw_ef`,
`rag.dense_quant_rescore` and `rag.dense_quant_oversampling` on
`retrieve.search` (a parameter the request omits is omitted), `rag.rrf_k` on
`retrieve.rrf`, and `rag.rerank_alpha`, `rag.rerank_batch_size` and
`rag.rerank_timeout_s` on `retrieve.rerank`. As short strings:
`rag.rrf_weights` (`dense,sparse`) and `rag.rrf_type_boosts`
(`type=boost` pairs) on `retrieve.rrf`.

Offline measurement ([eval](eval.md#61-record-replay-ab-tune-prod-ranking-from-local)):
the capture and the replay read these keys from the Settings of the shell
they run in, not from the pod. The three `DENSE_*` keys act inside Qdrant,
so each value needs its own capture. Over one capture recorded deep enough,
`RRF_K`, the weights and boosts, `RETRIEVE_MAX_CHUNKS_PER_PAGE`, `RETRIEVE_SPLIT_MERGE` and
`RETRIEVE_PREFETCH_LIMIT` exported in the replay's shell move the production
row (and every row that does not set its own). `RERANK_FUSION_ALPHA` moves
no row, since each row carries its own alpha, and `RERANK_CANDIDATES` moves
only the default grid's alpha rows; the production row never reranks, so
measure both through the `--grid rerank` rows (candidate depth x alpha) and
the default grid's alpha, `rerank100` and `rerank300` rows. The timeout and batch size
move no row: the scores are the recorded ones. The replay refuses a prefetch or
candidate depth deeper than the pools recorded, rather than replaying a shallower
pool.

**Deep reranking.** At most 300 candidates, the depth pool capture scores and
replay can rerank ([eval](eval.md#61-record-replay-ab-tune-prod-ranking-from-local)).
At a deployment, the scheduled evaluation compares depths on the site's own
reranker with serving unchanged ([worked example](eval.md#rerank-depth-arms)).
One search sends ceil(candidates / batch size) rerank requests, `RERANK_CONCURRENCY` at once
(each may also try the second endpoint and one cut retry): 2 at the defaults, 10
at 300 and 32, 38 at 300 and 8. A comparative question's paths are merged into
one pool before scoring; a name-phrase search (section 7c) that runs scores a
second pool, and the identifier fill (section 7e) with `RERANK_IDENTIFIERS_ENABLED` one or
two more, so up to four times that.
Research mode's start-up rule counts `rerank_timeout_s` for each of them but
one, at least one: one at the defaults, as before these keys, and every request
the keys add. It counts them one after another also when `RERANK_CONCURRENCY` sends several at
once. One request's timeout is not counted, nor the second endpoint or
the cut retry, so the rule does not bound a search's rerank time. The limit of a quarter of
the request deadline does ([when the reranker fails](#rerank-failure)); without a request
deadline nothing does. A pool is no larger than what the two legs return, so a
narrow filter scores fewer candidates than the key asks for.

<a id="identifier-patterns"></a>
## Appendix A — Identifier patterns

One shared pattern set (`regexes.py`) feeds both ingest payloads and query
parsing: a token matches on both sides or neither — there is never an
asymmetric false positive, only term matching. Tune before widening any of
these; widening changes both corpus extraction and query parsing at once.
A message number in a form these patterns do not read, or in another form than the manual's, is looked up
beside them (§7h).

Word boundaries of the message, member and code patterns (and of the query-side
`MEMBER_QUERY_RE`) are Python's `\b`, except that a Hebrew letter (U+05D0 to
U+05EA, final forms included) also ends a word. `\b` counts every Unicode
letter as a word character, so an identifier written straight after a Hebrew
one-letter prefix (`בIEASYS00`, `הIEA500I`, `בהS0C4`) was read on neither
side; it is now read on both. Beside any other character the reading is
`\b`'s: an identifier touching an accented Latin letter, another script's
letter or digit, or a letter such as `ð` is not read, as before. Hebrew points
and cantillation marks are not letters (site procedures do not use them): they
are boundaries, as they always were. Every identifier `\b` read is still read
at the same place; a new match always has a Hebrew letter directly before or
after it. `DOCNO_RE` and the file-name doc-number pattern keep `\b`: they
feed doc ids. A revision list written `IEASYS01/02/03` yields `IEASYS01` only.

- **Doc numbers** `DOCNO_RE`: 2–4 letters, 2 digits, dash, 4 digits, optional
  2-digit suffix (`SA22-7592-05`). The filename-anchored variant used at
  parse time is deliberately separate (see `docs/ingest.md` §2) so pattern
  changes cannot churn point ids. Query-side only (`filters.parse_query`):
  a match immediately followed by `-` is a truncated edition suffix —
  wildcard (`SC23-6858-xx`) and partial (`SC23-6858-0`) tails expand to the
  matching slice of the edition family via `_doc_family` (the stem plus
  `-00..-99` / `-00..-09`); only an over-long tail (`SA22-7592-05-03`,
  mapping to no `doc_id`) stays dropped. The raw text still feeds BM25/dense.
- **Message ids** `MSG_RE`: classic 3-letter form (`IEA500I`) plus the
  families it misses, added from real-corpus measurement — CICS `DFH` cards
  with 0–2 middle letters and no trailing severity (`DFHAC2006`,
  `DFHSI1579`), IMS `DFS` codes with optional severity (`DFS058` alongside
  `DFS058I`), and 4-letter-prefix codes (`DSNA670I`, `TSSC001E`). JES3 `IAT` and
  XL C/C++ `CCN` ids have four digits and an optional severity (`IAT6140`,
  `IAT8337L`, `CCN3012`); JES2 `HASP` ids have three or four digits and an
  optional severity, `HASPH` ones three and a severity. The `$` of `$HASP395` is
  no part of the identifier: `$HASP395` and `HASP395` are both read and stored as
  `HASP395`. Module and member names of these products have letters where the
  digits stand (`IATUX29`) and are not read.
- **Members** `MEMBER_RE`: 3–8 uppercase letters ending in `xx` (PARMLIB
  convention: `IEASYSxx`) or 2 digits. Case-sensitive by design at ingest.
  Query-side only (`filters.MEMBER_QUERY_RE`): the same shape
  matched case-insensitively, folded to payload-canonical case
  (`ieasysxx`/`IEASYSXX` → `IEASYSxx`). The pattern lives in
  `retrieve/filters.py` — not `regexes.py` — so ingest extraction and
  `extraction_rules_version` are untouched (a corpus scan over 435k
  points showed zero member case variance: no ingest normalization and
  no re-ingest needed).
  Query-side only again (`filters._NUMBERED_NAME_RE`): six stems followed by two digits name
  something else in public z/OS usage and are left out of the members: `SMF` (record types),
  `SVC` (supervisor calls), and `CICS`, `IMS`, `MVS`, `ZOS` (releases written without their
  point). Manuals spell these in words ("record type 30", "SVC 99"), so the filter kept only
  the chunks that happen to hold the one-word form. A question naming only such a name is an
  `nl` question; its text still feeds both legs. The whole stem must match (`SMFPRM00` and
  `IEASVC00` stay members), and the name stays a member when written as one: straight after
  `NAME(`, or after the word `member`. Any other stem keeps the filter, `BASE64` included; the
  `xx` forms too. Ingest still stores `SMF30` in a chunk's `members`; nothing asks for it.
- **System/user/wait-state codes**: the identifier family for
  abend lookup. Self-contexting: `S0C4`→`0C4`, `SB37`→`B37`, `X'0C4'`→`0C4`,
  `U4038` (U + 4 digits), `wait state 064`→`W064`. Every form must carry at
  least one digit — real codes do (`SB37`, `S80A`, `S0C4`, `S806`, `806`),
  English words do not, which is what keeps `safe`→AFE and `seed`→EED out of
  the identifier path. The one exception is all-letter codes (`AFB`, `CFB`,
  about 1% of a system-codes manual): accepted only in uppercase **and**
  directly after the code phrase (`abend AFB`, `abend SAFB`), so `abend afb`
  and `AFB abend` stay on the NL path. Bare 3-hex (`0C4`, `806`, `222`) carries no meaning
  alone, so it is accepted only **adjacent** to a code phrase (`abend`,
  `completion code`, `system code`) with at most one *code-ish* connector word
  between them — mere presence of a phrase is not enough, and neither is three
  words of slack. `reason code` is deliberately **not** a phrase here: reason
  codes are a different family, and admitting it routed DYNALLOC's into the
  system-codes filter. On the question side (`filters.find_query_system_codes`, used by
  `parse_query` and by the derived query of a long message)
  <a id="step-names"></a>**the name of a job step** is no code (`filters.without_step_names`): steps are often numbered
  `S010`, `S020`, which has the form of code `010`, and a pasted job was searched only among the passages with such an example.
  A name is a step's where JCL has one (`//S010 EXEC`,
  `//S010.SYSUT1 DD`, `COND=(4,LT,S010)`, `RESTART=S010`, `PARM.S010=`, `S010.RC`) or a message of the system has one
  (`IEF450I job S010 - ABEND=S0C4`, `IEC141I 013-18,module,job,S010,ddname`) and, when it is S and three digits, beside a word for a
  step (`step S010`, `steps S010 and S020`, `צעד S010`). It is then no code anywhere in the message, except straight after an abend
  phrase (`abend S013`). A part of a data set name (`PAY.S010.DATA`) is none in that place. Without any of these signs
  ("S010 copies the file" alone) it still reads as a code, and "it fails in the last step S0C4" names one. Likewise an `X'hhh'` written as a reason or
  return code's own value is left out before the pattern reads: `reason code X'008'`, `return code X'008'`,
  `RSN X'008'` or `RC X'008'`, with `is`, `=` or `:` between or nothing, and after `reason codes` or
  `return codes` the list that follows. One that `abend`,
  `completion code` or `system completion` comes straight after stays a completion code, and so does a
  return code straight after such a word (`abended with return code X'0C4'`, `abend RC=X'0C4'`). The
  search therefore filters on neither, while the prompt's
  [resolved-code line](agent.md#resolved-system-code) still reads either as a completion code:
  changing that line awaits the maintainer's decision. The shared pattern is
  unchanged, so ingest and `rules_version` are too. Model numbers sharing the S+3-hex shape (`S370`, `S390`)
  are excluded by name; form numbers by a lookahead for the `-dddd` tail, since
  admitting letter-prefixed codes (`SB37`) otherwise lets `SC23-6862` through.
  Ingest records the canonical form per entry of a code section (`docs/ingest.md`) in `system_codes`; a bare entry
  takes the `W`-prefix only inside a wait-state section, so both sides agree.
- **Front/back-matter titles** `SKIP_ALWAYS_RE`: notices, trademarks,
  reader comments, bibliography, copyright, index — the whole title, alone or
  after an appendix or chapter number ("Appendix A. Notices"). A longer title
  that ends with one of the words ("Defining an alternate index") is a topic.
