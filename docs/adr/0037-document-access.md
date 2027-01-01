# ADR-0037: A reader of the index gets only what the labels of their groups allow

- **Status:** accepted 2027-01-01 by the maintainer, with the four answers marked below. It is built in steps, and **the limit cannot be switched on yet: no key for it
  exists, and every user may read every document.** The key comes last, when goals, shared chats, the nightly evaluation and the way back to an older build keep to the limit too. Without the key
  nothing changes.
- **Context:** Each stored passage has one [access label](../ingest.md#access-labels) per document, and no read uses it. Everybody who reaches the service can read every document and list
  every title ([ADR-0011](0011-gateway-caller-classes.md#shared-credentials), E2, which asks for a new decision before any limit by user or group). Groups with fewer rights are to use the same
  index. The agent already checks a signed statement of a user's groups for each chat ([ADR-0017](0017-tool-directed-research.md)).
- **Decision:** The agent's only way to the stored passages is a reader made for one scope, which adds the scope's label condition to every request, inside Qdrant. A file of the operator
  says which groups read which label. What the file does not grant is closed.

## Decisions

Built so far: 1, 2, 3, 5, 6, 8 and the drafts of 7. Except for 1 and 2 they act only once the limit can be switched on.

1. **One reader, no second way** ([`index_door.py`](../../src/rosetta/retrieve/index_door.py)). One module holds the client of Qdrant. Its reader of passages needs a scope and has no default for it. It
   knows the few read methods in use and adds the condition to each and to every nested request; a method, argument or kind of question that it does not know is an error. Its reader of control
   records refuses a collection of passages. Code that searches builds its filters as before and knows nothing of labels.
2. **The condition is positive.** A passage is returned because its label is in the scope, never because it is missing from a list of closed ones. A passage without a label is nobody's, also not
   of those who see everything. A scope without labels asks Qdrant nothing. Jobs of the operator (ingest, evaluation, replay) read everything through a named scope, which only listed modules may ask for.
3. **The scope comes from the proven groups of the request,** once a turn. No header, field or text of a request widens it. *Accepted:* a proof that fails ends the turn with one fixed text, after
   the front end has asked once more with a new statement. It is never an answer from fewer documents. A proven person without any label is told that, in other words.
4. *Accepted:* **a document that nobody has sorted** is seen only by the groups that see everything, and so is a label that the file does not name.
5. **The source listing** answers only to who sees everything: the stored catalog has no label.
6. **Only the serving build is read.** A reference or cursor of another build, a closed document and an unknown one give one answer.
7. **What is derived and kept** has the labels it was made from. *Accepted:* another person sees a goal only if they may read every document it used. No page names a label. A draft of a tool, whose
   cases others read, gets only what every group of the file may see.
8. **Words.** An absent name is then "not in the manuals you can read", for everybody, also for who sees everything. No text says that something was left out.
9. **The file is checked before it counts.** An unknown or repeated key, an empty list, a malformed name or a missing file stops the deployment and the process. Switching the limit off, and going
   back to a build in which a document would open, need a written confirmation.
10. **No new embedding, rules version, stored field or index.** A changed label is a copy of the serving build, as today; a changed grant is a new file and a restart.
11. **Operators** have no way around the proof over HTTP: smoke and runbook checks sign a statement of their own.
12. *Accepted:* **the agent is the wall,** with one read key for the whole index. A fault in the agent is a leak.

*Refused:* **one collection for each label** (scores of several searches that cannot be compared, a rebuild, a copy of documents between collections for each change);
**keys of Qdrant with limited rights** (since 1.16 they end at a collection, no longer at points with a label); **a filter after the search** (closed documents take the places of open ones, and
every count, prompt and reranker call before the filter has seen them); **a label argument at each place that builds a filter** (the next place forgets it, and a read by id has no filter).

## Consequences

Of the switched-on limit, except the first.

- A new way to read the index goes through the reader: a test lists the modules that name a client, the address of Qdrant or the scope of a job, and fails for any other Python file of the
  product that names one. It sees names alone: an address read from the environment, a borrowed private field or a hand-made scope is for the review to find.
- The read key of the vector store still reaches everything. The key, the volumes and the snapshots stay with operators.
- [ADR-0007](0007-open-webui-docs-front-end.md) calls anonymous users safe "because everybody may read the manuals". The signed groups take the place of that premise.
- The proof of groups becomes a condition of every answer: a wrong clock, a wrong key or a doubled group name stops the chat for those it hits. The log has the cause.
- Chats are not shared. What a person has received stays in their chat until it is deleted, and goes back to the model with their next question there.
- The ranking by words counts how often a word stands in all documents, also in closed ones. That can move the order of open passages; it shows no text, title or count.
- An older release knows no limit. Going back to one opens every document to everybody who can sign in, so the limited groups lose their access to the service first.
