# ADR-0023: Keep stored dense vectors across an extraction-rules change (off by default)

- **Status:** accepted (merged on `main`; confirmed by the maintainer 2026-12-19).
- **Context:** A change of the extraction rules forces `--reingest`, which embeds every chunk
  of the corpus again, though most chunks' dense input strings are byte-identical across the
  change. Every point stores the SHA-256 of the exact string its dense vector was embedded
  from ([dense input digest](../ingest.md#dense-input-digest)), and the `report` value of the
  site tunable `INGEST_DENSE_REUSE` already measures what keeping those vectors would save,
  storing nothing different ([dense reuse](../ingest.md#dense-reuse)). The maintainer
  approved keeping stored vectors under three conditions, off by default behind that one key.
- **Decision:** A third value, `reuse`, lets a `--reingest` build across an
  extraction-rules change take a chunk's stored dense vector instead of embedding it, and
  only when all three conditions hold:
  1. **Same point, same input.** The vector is read only from the live generation the build
     started from (the alias's physical collection recorded as `previous`), from the point
     with the same point id, and only when that point's stored `dense_input_sha256` equals
     the digest of the string this build would send. A miss, a point without a digest, or a
     failed read embeds.
  2. **The service still reproduces live.** Before the first document, a drift guard
     re-embeds 200 stored inputs (the 100 longest and 100 drawn by a seed) whose payload
     rebuilds the stored digest, and compares them with the stored vectors. Reuse is refused
     for the whole run unless at least 150 are admitted, their median cosine is at least
     0.9995 and their minimum at least 0.99. A guard that cannot run refuses reuse.
  3. **Same embedder, same shaping.** Live's committed representation manifest must equal
     this build's on every re-embed field except the extraction rules (embed mode, model,
     model revision, dense dimension, contextual settings, sparse model and weights, schema),
     and live's dense size and distance as the server reports them must equal the ones this
     build creates. The client sends no instruction and never truncates (an oversized input
     is refused), so every input-shaping setting the client has is in that comparison; what
     the server does to an input is what condition 2 measures.

  Sparse vectors are always recomputed. Chunk identity (UUID5 keys), the four chunk types,
  the representation manifest, the rules version, the generation's name and fingerprint, the
  serving compatibility gate and the default (`fresh`) do not change. A generation built with
  reuse records it in its publication receipt (a `dense_reuse` object: source generation and
  build, documents, reused and embedded counts, the guard's figures, and how many reuse builds
  in a row led to it); the representation manifest is not touched, so the serving gate reads
  such a generation as any other.
- **What forbids each counterexample:**
  - *A vector reused for a chunk whose dense input differs in any byte:* the take compares
    SHA-256 digests of the exact string, per point, and the payload of a guard sample must
    rebuild its own digest before it counts.
  - *Reuse across a different model, revision, dimension, instruction or truncation
    setting:* condition 3 compares every such field the client declares; anything the server
    applies on its own is measured by condition 2 at the run's start.
  - *A vector taken from anywhere but live:* the take reads only `previous`, never the
    staging (whose clone of live is deleted per document before its upsert) nor a half-built
    generation; a resumed attempt decides again against live.
  - *A vector written other than as read:* after each document's points are verified, up to
    eight of its taken points are read back from the staging and compared with live's
    component for component; a difference withholds that document's completion, records the
    build as revoking and stops the run. The next attempt drops every completion marker bound
    to the staging and embeds every document.
  - *A silent fallback or a silent reuse:* every decision, refusal and revocation logs one
    fixed reason code; the run ends with one summary line of counts, and the receipt carries
    them.
  - *Reuse when the guard could not run:* any error before the guard's verdict is the reason
    `error` and the run embeds everything. *Amendment, proposed 2026-12-24, pending the
    maintainer:* only for a new build. A resumed build that took vectors stops instead, before any
    document, and keeps its record and its finished documents: the endpoint that ended one
    attempt is often still away at the next, and one failed request then cost the whole embed.
- **Consequences and residual risk:**
  - A service that drifts after the guard and before the run ends is not detected by this
    run: its embedded vectors and the taken ones come from slightly different services. The
    guard runs again at every resumed attempt, so a long run that is interrupted is checked
    again; an uninterrupted one is not.
  - Two different strings with the same point id and the same SHA-256 would take the wrong
    vector. This needs a SHA-256 collision between two inputs of one chunk key; it is not
    guarded further.
  - Reused vectors are equal to live's, not to what the service returns today; the receipt's
    guard figures bound how far apart those are at the run's start.
  - A build that took vectors keeps taking them only while the key stays `reuse` and every
    attempt is `--reingest`; once refused, revoked or recorded off, it never turns back on.
    *Amendment, proposed 2026-12-24, pending the maintainer:* an attempt without `--reingest`
    is refused as before, but no longer drops the build's finished documents first.
  - Replacing a distrusted reuse-built generation costs one full embed either way.
    - In place, the reuse-built generation serves until the fully embedded one switches.
    - After going back to the previous release, the rebuild is `airgap:ingest` run directly from
      this release's workspace with `INGEST_REINGEST=true` and `INGEST_DENSE_REUSE=fresh` while the
      previous release's generation serves; no entry refuses that run.
      - With `INGEST_HOLD_BEFORE_SWITCH=true` it embeds every chunk into a new generation of this
        release's rules, seals it and stops (`publish_held`) with the previous generation still
        serving, and the same run without the hold then switches with nothing embedded.
      - Without the hold it switches as soon as the new generation is sealed.
      - Either switch lands the alias on a generation the previous release's deployed agent refuses:
        its pods answer the fixed `representation_unavailable` 503 and a restarted pod does not
        start, until this release's `airgap:deploy` replaces them. With the hold that gap is the
        operator's two short steps; without it, it begins whenever the full embed ends.
    - Both ways store the previous, the reuse-built and the new generation at once, and the keep
      rule refuses to dispose of the first two before the switch, so the vector store needs free
      memory and disk for one more generation; the operator checks it before starting.

    Accepting this limit is the maintainer's decision.
- **Rollback (operator):** set `INGEST_DENSE_REUSE` back to `fresh` (or remove it).
  - A build not yet sealed then drops its markers at its next attempt and embeds every document.
  - A build already sealed and held keeps the vectors it was built with and switches as built when the hold key is
    removed, whatever the key says;
    - to drop it, the operator abandons it by removing the publish-state file on `ingest-work` (the guide's abandon
      step; the abandoned build stays in Qdrant, which `generations.sh list` shows as `SEALED` (`NOT_RETAINED`) and
      `generations.sh dispose` refuses (`E_NOT_DISPOSABLE`), and it holds a full collection's storage until it and its
      `__completions` companion are deleted directly in Qdrant with the writer credentials; *amendment, proposed
      2026-12-24, pending the maintainer:* one command, `generations.sh dispose-unpublished`, removes the held build,
      that file and both collections) and then runs the `--reingest` build again with `fresh`, which embeds every
      document.
  - A published generation is not touched by the key. A published generation built with reuse is replaced by
    [a rebuild](../install_and_ops.md#distrusted-reuse-build), in one of two ways.
    - In place: one ordinary run (which ends the spent `--reingest` request), then `--reingest` with `fresh`, while the
      reuse-built generation keeps serving until the fully embedded one switches.
    - Or go back: the previous generation (if still retained) is put back with the previous release; then
      `airgap:ingest` from this release's workspace with `INGEST_REINGEST=true`, `fresh` and the hold key builds and
      holds a fully embedded generation while the previous release serves, and the operator switches to it with the same
      ingest without the hold key and runs this release's `airgap:deploy` at once. The same ingest without the hold key
      switches by itself when the embed ends, under the previous release's agent, which then refuses to serve until this
      release is deployed (residual risk above).
