# ADR-0005: Answer feedback data boundary (content only in the feedback store)

- **Status:** accepted (maintainer, 2026-10-17)
- **Context:** console answer feedback needs question and answer text,
  ratings and a telemetry snapshot for quality analysis. Telemetry backends
  were the obvious place to put it, and a ClickHouse-backed single pane
  made that tempting. But the telemetry privacy rule OBS-1A (operational
  telemetry never holds question, answer or excerpt text; see
  [observability](../observability.md)) deliberately removed content from telemetry,
  and the platform team offers Crunchy Postgres while our serving credentials
  are read-only.
- **Decision:** question, answer and comment text live **only** in a dedicated feedback store, SQLite owned by one
  service process on its own RWO block PVC with a 180-day retention window (`FEEDBACK_RETENTION_DAYS`) enforced by an
  explicit purge (scheduled in-process by the service; nothing deletes implicitly). Telemetry (metrics, traces, logs)
  never holds content; `request_id` is the only join key. Ratings surface as bounded-label metrics plus a periodic
  report from a read-only export of the store.
  - *(Amendment, ADR-0007, accepted 2026-10-24: while Open WebUI is enabled, its chat history may also hold question,
    answer and excerpt text as user session state, not quality records, under ADR-0007's storage and retention rules.)*
  - *(Amendment, [ADR-0010](0010-team-tools-on-open-webui.md), accepted 2026-11-02: that chat history may also hold tool
    output returned in Team-model chats, under the same rules.)*
  - *(Amendment, [ADR-0012](0012-zos-dataset-read-pilot.md), accepted 2026-12-09: it may also hold z/OS pilot
    observations from Docs-model chats, under the same rules; observation-bearing turns are suppressed from
    answer-record writes and omit the answer reference, so the feedback store never holds them while manual-only turns
    keep recording normally.)*
  - *(Amendment, [ADR-0012](0012-zos-dataset-read-pilot.md), maintainer decision 2026-12-10: a person may carry a
    state-of-play draft from a chat to the site repository; the product writes nothing there.)*
  - *(Amendment, [ADR-0020](0020-scheduled-site-evaluation.md), proposed; as built, awaiting the maintainer's decision:
    the scheduled site evaluation keeps generated evaluation questions on its own claim. The reasoning model writes them
    from stored manual passages; none is taken from a user, a chat or this store, so they are not feedback content and
    the rule against append-only files for feedback content is unchanged. That claim holds no answer and no excerpt
    text, and the evaluation's records are text-free. Feedback content stays out of evaluation.)*
  - *(Amendment, [ADR-0017](0017-tool-directed-research.md) C9: Docs-model chats may also hold Splunk and GitLab
    observations; answer records are suppressed for them.)*
  - *(Amendment, accepted 2026-12-23; off by default: with `FEEDBACK_LIVE_AND_FAILED_ENABLED` the store also holds
    answers of turns that read z/OS, Splunk or GitLab, answers in chats that hold such a reading, and turns that ended
    in an error. See "Live and failed turns" below.)*
  - *(Amendment, accepted 2026-12-25; off by default: with `FEEDBACK_REPLAY_ENABLED` a record also holds the chat its
    answer was made from. See "Replay of rated answers" at the end.)*
- **Consequences / rules:**
  - No observability backend choice (the SigNoz/ClickHouse or OpenObserve
    qualification) may ingest question, answer, excerpt or
    comment text. Using content for analytics means exporting from the feedback
    store under its own access control.
  - Records carry their own telemetry snapshot, so quality analysis survives
    trace expiry (14 days, ADR-0002) without raising trace retention.
  - **Single writer, best effort:** agents never write SQLite directly. A
    feedback-service outage drops records (counted) and makes ratings
    unavailable, but never affects answers.
  - **One rating per answer;** re-rating replaces it (idempotent submission).
  - The store keeps a narrow interface and portable SQL. Moving to the
    platform's Postgres needs a new ADR and is triggered by an availability
    requirement for feedback, multiple writers, live concurrent analytics, or a
    platform mandate.
  - Not adopted: content in SigNoz or ClickHouse, content in Qdrant (it would
    need write credentials on the serving path), and append-only files.
- **Amends (maintainer decision, 2026-10-17):** with `FEEDBACK_ENABLED`
  (default off) the agent originates exactly two kinds of stored-data write,
  both to the feedback service and nowhere else (never the corpus or Qdrant,
  never a source system). Its other outbound calls never carry feedback
  ratings or comments: the model gateway call is unchanged (it carries the
  question and returns the answer, as before), and OTLP telemetry gains only the
  bounded-label feedback counters (`rag.feedback.ratings`,
  `rag.feedback.records`; no text, no ids):
  1. **Answer records, outbound from the answer, chat and console routes** (never `/v1/search`). On
     every finalized answer of `/v1/answer`, `/v1/chat` (with `/v1/chat/completions`), `/ui/chat`
     and their streams, the agent sends one record carrying the question, answer, script, citations,
     supplied-evidence citations and a scalar telemetry snapshot. No rating is needed. This is the
     content flow this ADR exists for, best effort and off the answer's critical path.

     *(Amendment, maintainer decision 2026-12-22: a turn of an Open WebUI temporary chat is not
     recorded. It leaves no question, answer, rating or reference in the store. The agent cannot
     tell such a chat by itself, so it records an `/v1/chat` turn only when the caller states it as
     an ordinary chat's, which the docs Pipe does; an unstated turn, from any caller, is answered
     and not recorded ([contract](../agent.md#temporary-chats)). Records written before cannot be
     told apart and expire with the window.)*
  2. **Ratings, inbound on two new console routes.** `/ui/feedback` and
     `/ui/feedback/form` forward a bounded rating (vocabulary codes plus a
     comment of at most 2000 characters) for an already recorded answer.

  The amendments are:
  - **ADR-0003, agent-surface clause.** The agent's POST set adds the two
    rating routes. No PUT/PATCH/DELETE and no `fetch_live` reference still
    hold, and `tests/test_mcp_agent.py` pins the exact POST set. The answer,
    chat and console routes gain the outbound answer-record write above, but
    no new inbound operation; `/v1/search` is unchanged.
  - **ADR-0004, non-goal 2, scoped.** The feedback service is a separate
    single-replica deployment that the agent calls over ClusterIP. It
    is not a Backend-for-Frontend, serves no UI, and runs no process alongside
    the agent.
  - **ADR-0004, non-goal 3, scoped.** Console question and answer text is
    stored server-side, as quality records in the feedback store, for every
    finalized console answer while feedback is enabled. That is not session state: the
    console never reads it back, and dialogue history, incidents and
    preferences stay in browser `localStorage`. The agent pod keeps no
    persistent volume and no database; its existing non-persistent mounts
    (the `/tmp` emptyDir, CA, TLS and OAuth volumes) are unchanged.
- **Amends (maintainer decision, 2026-10-18):** the feedback service is deployed by the application
  chart as the single-replica StatefulSet `rag-feedback` on a kept standalone RWO claim, default
  off.
  - Its purge is scheduled in-process by the service (first attempt 30 s after start, then every 24
    h; `wal_truncated: false` and errors are retried, never success); the authenticated
    `POST /v1/purge` remains the manual action.
  - Its network boundary is its own ingress NetworkPolicy admitting agent pods only (monitoring only
    with metrics, still bearer-protected) plus the operator-created bearer token, so enabling it
    without the agent NetworkPolicy is refused.
  - Disabling it keeps the claim and its content, unpurged until the operator deletes the claim.
  - Rater attribution stays deferred (**D5**, the 2026-10-18 decision deferring rater attribution:
    ratings are stored with no rater identity).
- **Amended by [ADR-0018](0018-retire-operator-console.md) (accepted 2026-12-03):**
  the console is retired. When its removal ships, `/ui/chat` stops sending
  answer records, `/ui/feedback` and `/ui/feedback/form` are removed and
  `POST /v1/feedback` is the only rating route, with its body, codes and
  store call unchanged. The stored endpoint value `console` stays valid for
  records written before the removal. The ADR-0004 scoping notes above lapse
  with ADR-0004; the agent pod still keeps no persistent volume or database.
- **Amends (accepted, maintainer 2026-11-16): Open WebUI ratings.**
  - A third inbound rating route, `POST /v1/feedback`, takes the same bounded rating as
    `/ui/feedback` with the same validation, fixed codes and store call. It does not depend on the
    console (`UI_ENABLED`), so it is UI-agnostic. Open WebUI's repository rating Action (ADR-0007
    V2) posts to it without a credential, the same way the docs Pipe calls `/v1/chat`. The ADR-0003
    POST set gains this route.
  - The rating and its reason are stored only by the feedback service. The answer reference (the
    agent request id) is also shown in the Open WebUI message, so Open WebUI's chat history
    (ADR-0007 S2/S3) holds it next to the chat owner: an operator with database access can join a
    rating to an Open WebUI user through it. That is a de facto attribution path, and accepting it
    is part of this decision (residual, maintainer 2026-11-16: the visible reference line stays).
  - Ratings are unauthenticated, like the console's: a user who knows an answer's request id, for
    example by editing a message's reference line, can replace that answer's rating (residual,
    accepted with the same decision).
  - Open WebUI's own message ratings and evaluations stay off (`ENABLE_MESSAGE_RATING=false`,
    `/api/v1/evaluations` blocked at the proxy). The Action writes nothing to Open WebUI's database.
  - Rater attribution stays deferred (D5): the agent port cannot prove a user identity that Open
    WebUI asserts, so neither route accepts one.
- **Amends (accepted 2026-12-23; off by default): live and failed turns.** With `FEEDBACK_LIVE_AND_FAILED_ENABLED` (default off,
  needs `FEEDBACK_ENABLED`) the agent also records, on the same route and under the same
  best-effort rule:
  - *Live turns:* finished answers of a turn that read z/OS, Splunk or GitLab, or whose
    chat holds such a reading. The record is an answer record and also lists each read:
    source, tool, the target as the answer's own ledger names it, outcome, time and size.
  - *Failed turns:* the question, an empty answer, the fixed error code and the reads made.
    Not a turn the user stopped or left, not a request refused before the turn was formed,
    and never a part of an unfinished answer.

  What a source returned, planning text, excerpt text and a user's identity are never stored; an
  answer is stored with what it quotes. Temporary chats, and chat turns whose caller does not state
  the chat, stay out, as above.
  - *Accepted 2026-12-24:* An investigation's record (ADR-0017) holds the question and the report,
    with the source lines the report quotes. Its log is not recorded.
  - *Window:* these records are kept 90 days, and never longer than `FEEDBACK_RETENTION_DAYS`. The
    service's purge applies it whether the key is on or off; copies expire with it.
  - *Screening:* while the key is on, the question, answer, script and read targets of every record,
    and every rating comment, pass the product's credential screens before they leave the agent. A
    record that cannot be screened is not stored. A password that nothing announces is not found,
    and users are told not to paste one.
  - *Readers:* the project team, for every record, whichever source the answer used, although it is
    wider than the group that may search a source. Reading is by commands in the store's pod; no
    route returns stored text.
  - *Export:* an export leaves these records and their ratings out unless its operator asks for
    them, and an export that holds them never goes to the coding agents' machine
    ([ADR-0011](0011-gateway-caller-classes.md)).
  - *Users are told* by a notice in Open WebUI while the key is on.

  With the key off nothing here applies, and the suppression rules of ADR-0012 D6 and ADR-0017 D4
  stand as written.
- **Amends (accepted 2026-12-23): every saved text is screened, and users are always told.**
  Two rules of the amendment above hold whenever the feedback store is on, with or without
  `FEEDBACK_LIVE_AND_FAILED_ENABLED`:
  - *Screening:* the question, answer and script of every record, and every rating comment,
    pass the credential screens before they leave the agent. A text that cannot be screened,
    or whose screening would hold up the running turns, is not stored; a record lost so is
    counted. Citations are the manuals' own and are not screened. The stored copy can
    therefore differ from what the user saw: a manual's own example of a password operand is
    blanked too.
  - *Notice:* Open WebUI tells its users that their questions, the answers and their ratings
    are saved and read, by whom and for how long, and not to paste passwords. It names live
    and failed turns as kept only while they are, and it goes when the store is switched off.

  Records stored before are not screened; they expire with the window.
- **Amendment (accepted 2026-12-25; off by default): replay of rated answers.**
  - *Status:* accepted by the maintainer 2026-12-25. Built, and switched off as shipped.
  - *Why:* a bad rating says that an answer was wrong, not whether a later build does better. To ask
    the question again fairly, one needs what the model was given then.
  - *What is stored.* With `FEEDBACK_REPLAY_ENABLED` (default off, needs `FEEDBACK_ENABLED`) each answer
    record gains one part, `replay`, with exactly these fields:

    | Field | Holds |
    |---|---|
    | `history` | the earlier messages of the chat as they stood in the prompt (role, text) |
    | `excerpts` | for each supplied excerpt: chunk id, SHA-256 of its text, first and last character used, and the kind of first place it held in a request for a script (guidance, approved script or example); never its text |
    | `product`, `version`, `reasoning_effort`, `temperature`, `research_mode`, `tool_research` | what the request asked for |
    | `prompt_sha256` | the digest of the instructions to the model |
    | `not_kept` | why the part holds none of the above: `live_source`, `image`, `splunk_context`, `origin_unknown`, `too_long` or `not_screened` |

    *(Amendment, proposed 2026-12-25: where the request named two languages, `excerpts` also holds those in the place's label.)*
    The model, the answer level, the release and the corpus build were already in the record. Beside the part the
    store keeps `chat`, a SHA-256 of the whole chat up to and with this answer, which no export holds.
  - *Bound:* at most 64,000 characters of chat and 1,000 excerpts. A part that would hold more keeps
    only `too_long`; nothing is cut.
  - *Live sources:* a turn that used z/OS, Splunk or GitLab, or whose chat holds such a reading, keeps only
    `live_source`, also when live turns are recorded. A failed turn has no part.
  - *A chat is kept only when its origin is proven; otherwise the part holds only `origin_unknown`.* Open WebUI sends
    the earlier answers back as text, which does not say who wrote it: one can come from another model of the same chat,
    such as one that reads Splunk, or quote a reading whose turn the docs Pipe dropped to fit its limit.
    - *Proof:* the chat before the question must be, message for message, the chat of an answer that the store holds,
      with that answer. That one was held to the same rule, and so on back to the first question. An answer that used a
      live source or a caller's telemetry text is never such a base, nor is one that is not recorded, was changed since,
      or was purged.
    - *What it costs:* a chat of Rosetta's own answers is kept in full. From the first answer of another model, edited
      answer, image, error or live read on, the rest of that chat is not kept; nor is a chat once the Pipe drops its
      oldest turns, or from its first summary on. A chat that began before the key was on is not kept.
    - *What stays:* the question itself, as every record holds it. The excerpt ids go with the chat, since without it
      the prompt of then cannot be built again.
    - *What it does not prove:* text of such a source that a person pastes into a question is stored with that question,
      as before.
  - *The rules of the question and the answer hold for the part:* temporary and unstated chats are not
    recorded; its texts pass the password screens, and one that cannot be screened keeps only
    `not_screened`; the purge removes it with its answer. A message can so stay longer than its own
    record: until the window of the last answer in whose chat it stood has passed.
  - *Readers:* those of the record, the project team, by commands in the store's pod. The model provider
    of the running build sees the chat again when a case is asked again.
  - *Model key:* asking again uses the agent's own model key, the site's (`LLM_API_KEY`, or that of the case's model in the models
    file). It never uses a user's own key or a department's, so the cost is the site's, also for a question that was asked with such a key.
  - *Export:* an export leaves the parts out unless its operator asks for them, and says how many. One that
    holds them never goes to the coding agents' machine.
  - *Asking again:* an operator command reads the cases from the store and answers them in the agent's pod,
    from the excerpts of then and with a search of its own. It records nothing and reads no live
    source. Its report holds no text. The old and new answers are shown only on the operator's
    terminal or in a new private file outside any git work tree, which the operator deletes. A person
    judges; no model does, and no case enters an evaluation set.
  - *Users are told* by one more sentence of the notice in Open WebUI while the key is on.
  - *Store and going back:* the parts lie in a table of their own, made with the first part. The store's
    schema number stays 1, so the release before opens the store, leaves the table alone, and its
    purge removes a part with its answer. An export with parts has format version 2, which that
    release refuses.
- **Amends (accepted 2026-12-25): the bundled collector reads the purge counts.**
  Where the feedback service, metrics and the bundled OpenObserve are all on, the ingress policy also
  admits the collector's pod (`app: otelcol`) on 8080, and that pod mounts the service token as a file.
  *Reason:* a site without platform monitoring is otherwise never told that saved questions and answers
  are no longer deleted.
  *Consequence:* the service has one token, so whoever holds it can also store records and ratings and
  start a purge. No route returns stored text. The collector sends the token only to `rag-feedback:8080`.
  *Not chosen:* a `/metrics` without a token, and a second token for it (one more Secret key at every site).
