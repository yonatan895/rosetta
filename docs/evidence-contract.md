# Evidence, publication and access contract

What a reference to stored evidence promises, how such evidence is read back and listed, and which rules keep or remove a build.

<a id="evidence-contract"></a>
## Scope and status

- **Built:** `ep1.` references in search hits, `GET /v1/evidence/{reference}` and `GET /v1/sources` (`agent/evidence.py`), and a
  read-only MCP adapter for both (`mcp/knowledge.py`).
- **Not built (proposed):** `e1.` references that name the page of every byte, a separate answer for a removed build, access rights
  per source, a register of open readers, and automatic removal of old builds.

Fields and error codes stand in [agent.md](agent.md#2-error-contract), publication in [ingest](ingest.md#publication-contract), the
choice of the served build in the [serving contract](agent.md#serving-contract).

## Identity and retained evidence

What identifies a piece of evidence, and what never does.

- **Source revision** (`identity.source_rev_key`): labels plus the SHA-256 of the source. The printed document number and the mount
  path are no identity: two editions with one number stay apart, and a moved mount changes nothing.
- **Representation** says by which recipe a build was made. It is no build id: the same recipe over another corpus is another build.
- **Build:** a full UUID, allocated under the publication lock and saved before the first write. A resumed run keeps it, a repair gets a
  new one. An unfinished build without its saved record, or with a record of other inputs, is refused: a name proves no build.
- **Evidence** is the whole stored text of one chunk under its unchanged UUID5 `chunk_id`. A digest proves which text it is, not that the
  extraction was good. Missing or damaged text is never replaced by a new extraction or by the text of another build.

### Complete-chunk granularity and location

A reference names a whole chunk, never a span, a page or a table row. A size limit below the chunk gives 413, not a part of it.

The reserved `e1.` format (proposed) adds the page of every byte. [Three literal examples](evidence-v1-examples.md) fix it:

- **Reference:** `e1.` and the unpadded URL-safe base64 of build UUID, chunk UUID and the SHA-256 of the envelope, 89 characters.
- **Envelope keys, all required, no others:** `schema` (1), `build_id`, `chunk_id`, `source_revision`, `source_sha256`,
  `representation_sha256`, `text`, `chunk_type`, `atomic_spans` and `locations`.
- **Spans** are `start` and `end` in UTF-8 bytes, ordered, not empty, without overlap.
- **Locations** (`start`, `end`, `origin`, `page`, `printed_label`) cover every byte exactly once. `origin` is `source`, or `separator` for
  the characters that join two pages; a separator has no page. Pages count from 1; an unknown label is null; equal neighbours are merged.
- **Encoding:** JSON as UTF-8, keys sorted, compact separators, `ensure_ascii=False`, no NaN, no byte order mark, no final newline.
  Unpaired surrogates, booleans in place of integers, empty text and a range that splits a character are refused.

Ingest keeps only a chunk's page range and one display label. An `e1.` build must therefore save the map from bytes to pages at
ingest, without changing chunk ids, so every site would have to ingest its corpus again. Where the map or the limits of a table or a code block are unknown, it issues no reference: nobody
rebuilds them later from text or page labels.

## Publication and reader lifetime

Rules that hold from the first write of a build to its removal.

- **One publisher for each corpus.** Writers on several hosts are not supported: a file lock and an RWO volume are no distributed lock.
- **One switch.** Publication verifies the finished build, then sets the serving alias and the two permanent aliases of the build in one
  operation. A permanent alias never moves to another build. A run that is interrupted after the switch only completes its records.
- **Old builds stay.** Nothing removes them automatically. Deleting a build's
  [snapshots](ingest.md#retained-generations) does not retire it.
- **Going back** needs a verified old build and a program, model and configuration that fit it
  ([the supported way](install_and_ops.md#upgrade-across-a-rules-change)). A content seal alone proves neither that nor a backup.
- **Removal** is always a command of an operator ([data disposal](ingest.md#data-disposal)): stop every agent replica, wait for the last
  reader, write the tombstone, then delete the data. Control collection, control alias and tombstone stay.
- **No removal while agents serve.** An expired cache, an unfinished publication or the count of one replica does not prove that the last
  reader has ended.
- **Periods are not ours to invent.** How long builds and tombstones stay, and what a recovery must reach, is decided by the owner of
  the platform or the data. No tombstone is purged until then.

| Stored format | Rule |
|---|---|
| build without a build id | refused; never issues references |
| build schema 1 (no content seal) | readable. Never add a seal afterwards: publish a new build |
| build schema 2 (content seal) | readable; exact reads work, the source listing answers 503 |
| build schema 3 (seal and source catalog) | what this release writes; everything works |
| unfinished build of an older format | refused unchanged: finish it with the release that began it, or give it up |
| any unknown version | refused, never interpreted because its fields look alike |

An older program is not compatible because it ignores fields that it does not know: serve a retained build only with a combination of
program, configuration and format that was tested.

## Trusted caller, scope and failure disclosure

- The transport says who the caller is. Text of the model or user, product and version filters, session ids and forwarded headers
  never prove a right.
- Filters only narrow. A read that was allowed once is decided again each time, before any cached text is used.
- No decision means refusal. Before the answer leaves, the policy version is asked again; a change decides the request anew. Bytes that
  were sent cannot be taken back.
- Denied and unknown look the same to the caller. Logs hold fixed codes, ids and counts, never text, tokens or upstream bodies.
- Rights per source need an approved mapping first. Today's mode is `SharedCorpusAccess`: who reaches the Service may read every
  source and list every title.

## Public use-case boundary and compatibility

HTTP, chat and MCP check their input and translate results. They hold no rule of their own for access, references or citations, and no
tool passes free queries or commands through ([ADR-0003](adr/0003-zowe-mcp-read.md)). The `e1.` format may start only when every reader
and writer refuses versions that it does not know.

<a id="stored-payload-profile"></a>
## Stored-payload profile (implemented)

The format in use. It takes only what a point already stores, so it needed no new ingest; the prefix `ep1.` keeps it apart from `e1.`.

- **Reference:** `ep1.` and the unpadded URL-safe base64 of build UUID (16 bytes), chunk UUID (16) and the SHA-256 of the envelope (32):
  90 characters. Any other spelling is `invalid_evidence_reference`. A reference is an address, not a permission.
- **Envelope:** encoded like `e1.`. Keys: `schema` (1), `profile` (`stored-payload`), `build_id`, `chunk_id`, `generation_fingerprint`,
  `source_revision`, `source_sha256`, `doc_id`, `title`, `product`, `version`, `heading_path`, `chunk_type`, `text`, `atomic_spans`,
  `physical_page_start`, `physical_page_end`, `printed_label`. A changed key or encoding makes every issued reference unreadable.
- **Atomic spans:** tables and code blocks as UTF-8 byte ranges `[start, end)`, although points store character positions. `null` means
  "not recorded", never "none".
- **Location:** the page range of the chunk, counted from 1 (stored from 0), and the stored label, which may be a range such as
  `iii-iv`. It does not say which byte stands on which page.
- **Where references come from:** search hits only. A hit whose stored fields are incomplete has `reference: null`, and a failure there
  never fails the search.
- **Reading** finds the build through its permanent aliases, never through the serving alias, so an old build stays readable. It checks
  the tombstone, the control record and the digest, and calls no model.
- **Limits:** `max_bytes` (1 to 1 MiB) cannot exceed `EVIDENCE_MAX_BYTES` (65536); `EVIDENCE_TIMEOUT_S` (10) bounds one read. Reads share
  the agent's request limit and deadline.
- **A removed build** answers 404, also when a new collection has its old name. The code 410 `evidence_retired` is reserved, not used.

Example; its literals are the expected values of a test, and the text is `//A EXEC PGM=ONE\n\n//B µ PGM=TWO`:

```text
POST /v1/search {"query":"step"}
  -> hits[0].reference = ep1.AAAAAAAAQACAAAAAAAAACqtsrNKcnlBypQgWiWV2qE01x8NlDrvJUGFAamE2sviehLFI2sHOEVJsCJ9y1jl4Vw
GET /v1/evidence/<reference>[?max_bytes=..&product=..&version=..]
  -> 200 {"completeness":"complete","text":"...","text_bytes":32,
          "digest":"35c7c3650ebbc95061406a6136b2f89e84b148dac1ce11526c089f72d6397857",
          "atomic_spans":[{"start":0,"end":16},{"start":18,"end":32}],
          "location":{"physical_page_start":3,"physical_page_end":4,"printed_label":"iii-iv"},
          "build_id":..., "chunk_id":..., "source_revision":..., "doc_id":..., ...}
  -> 404 {"code":"evidence_unavailable","message":"the requested evidence is not available"}
```

### MCP adapter

`python -m rosetta.mcp.knowledge` (`--transport stdio`, or `http` on 127.0.0.1:8082) offers `knowledge_search`, `evidence_read` and
`sources_list` over the agent's HTTP routes. It needs `KNOWLEDGE_API_BASE_URL`; one call may take `KNOWLEDGE_API_TIMEOUT_S` (15). It
speaks with its own identity and forwards no caller's credentials. The chart does not host it: who may reach it is a decision of the
rollout.

- `initialize` over HTTP returns `Mcp-Session-Id`; send it with later calls, and `DELETE /mcp` to end the session. Calls without a session
  work, but cannot be cancelled.
- `notifications/cancelled` stops a running tool call of the same session or stdio connection; it and the cancelled call answer an
  empty 202. A lost HTTP connection alone stops nothing.

<a id="sources-profile"></a>
## Sources profile (implemented)

`GET /v1/sources` lists the documents of the served build from the [catalog](ingest.md) that publication wrote.

- **One source** is one published revision of a document: identity, labels, number of chunks, first and last page with their printed
  labels, number of indexed pages. No path and no text.
- **Which build:** the first page lists the build that is served now. The cursor keeps the listing on that build, also when another one is
  published meanwhile; if the build is removed, the next page is 404. A client cannot choose a build.
- **Cursor:** `ls1.` and the unpadded URL-safe base64 of the build UUID and the next catalog point id, 47 characters. It holds neither
  `limit` nor filters, so send them again with each page.
- **Limits:** `limit` 1 to 200 (50); at most 256 KiB for each page, and always at least one entry. A short or empty page may have a cursor:
  only `next_cursor: null` is the end. `EVIDENCE_TIMEOUT_S` bounds one page.
- **Access:** a source that the caller may not see is left out without a count or a mark, also when its entry is damaged. A damaged
  entry that the caller may see fails the page with 503.
- **Integrity:** the catalog is checked against its digest at publication, not on each request.

```text
GET /v1/sources?limit=50[&cursor=ls1....&product=..&version=..]
  -> 200 {"build_id":"00000000-0000-4000-8000-00000000000a",
          "sources":[{"source_revision":"synthetic|guide|1|aaaa...","doc_id":"SYN-0001-00",
                      "title":"Synthetic Guide","product":"synthos","version":"1",
                      "chunk_count":1,"physical_pages":{"first":3,"last":4},
                      "page_labels":{"first":"iii","last":"iv"},"indexed_pages":2, ...}],
          "next_cursor":null}
```

<a id="four-design-walks-and-implementation-witnesses"></a>
## Four design walks and implementation witnesses

What must hold when several parts meet; use them as counterexamples for a change.

| Scenario | Required result |
|---|---|
| the alias moves, a forced repair runs, the old build is removed | the old reference gives the identical old text while its build is kept, afterwards "unavailable"; never the text of a successor |
| a right is withdrawn while caches are warm | the next request is refused although text and build are cached |
| a crash between the writes of a publication | the same build is resumed; data and control records of two builds never mix; after the switch nothing is written to live data |
| a new consumer | it gets the same results through the public service, without imports of `agent.app`, Qdrant or ingest code |

## Platform and domain input record

There are no approved rules for access, retention or revocation yet. A successful login, a closed task or a local test is none. Record
approved values and their owner before the feature starts; private addresses and keys stay outside git.

| Owner | Must decide before use |
|---|---|
| identity and access | who may read which source, trusted headers and audience, who reaches the Service, how fast a withdrawal works |
| the documents | how long builds and tombstones are kept, legal holds, what happens when space runs out |
| recovery | backup and restore, time and data loss allowed, which earlier release stays usable |
| models | approved revisions, windows, certificates, deadlines and budgets |
