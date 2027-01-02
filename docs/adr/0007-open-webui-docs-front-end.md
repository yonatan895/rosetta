# ADR-0007: Open WebUI as an optional, single-replica docs front end

- **Status:** accepted 2026-10-24, last amended 2026-12-23. "Optional" in the title is history: since
  [ADR-0008](0008-open-webui-main-docs-platform.md) Open WebUI is on by default, and every condition below is a gate for
  each release and each site. A part marked (proposed) is built and waits for the maintainer. This shorter wording
  changes no decision (proposed).
- **Owners:** how a site installs, limits and rolls it back: [deploy](../deploy.md#docs-front-end). What the docs Pipe
  sends and shows: [agent.md](../agent.md#openwebui-docs-pipe). What proves each condition: [the table of
  gates](../openwebui-dev.md#gate-map).

## Context

Why a front end from outside, and why it needs conditions.

- The maintainer wants one front end, owned by the team, with the organisation's sign-in and rights by group.
- Open WebUI gives that, but as shipped it breaks rules of this repository. It has a RAG and a vector store of its own,
  its image runs as root, and it calls home unless told not to. It keeps chats on the server without a time limit or
  encryption, and admins can read them. Its licence adds a clause on branding. Security fixes come only with its latest
  release.
- Connected to the agent like any other client, it sends fields that the agent refuses, sends its background tasks as
  questions, and loses the verification state.

## Decision

One pod of Open WebUI serves the manuals to signed-in employees as a thin client of the agent, through a Pipe of this
repository, as long as every condition below holds.

- Tools for teams run on the same pod, apart from the Docs models ([ADR-0010](0010-team-tools-on-open-webui.md)).
- There is no other front end ([ADR-0018](0018-retire-operator-console.md)).

## Conditions

What must hold. A condition is met when Open WebUI behaves as stated; that a setting exists is not enough. Every import
of a new version proves all of them again (P1).

### C1. An admin's change does not outlive a restart

The settings of the chart win at each start. Two gaps remain. A live change holds until the next restart. And Functions,
models and valves that an admin makes are no such settings; so only Functions of this repository are installed, and the
admin role is limited to the team.

### V1. No second store of vectors or files

- The image is the slim variant without a vector database. Its own RAG, knowledge, uploads, memories, notes, web search,
  code interpreter and code execution are off. It never reaches our Qdrant.
- **Chat folders** are on, for a user's own order. A folder can carry a system prompt and knowledge entries. The Pipe
  drops the prompt, and no entry can exist, because E1 refuses the routes that make one. The check of exactly this case
  is still open.
- **A pasted image** (off by default, 2026-11-17) travels inside a temporary chat only, and nothing is stored.

### V2. Answers only through the agent

- Open WebUI holds no model connection and no key. Its only models are the docs Pipe's three answer levels, which
  replaced the earlier entries by depth and for research. ADR-0010 makes one exception, for Team models, and
  [ends it](0010-team-tools-on-open-webui.md#amendment-accepted-2026-12-28-one-agent-no-team-model) (accepted 2026-12-28).
- Titles, tags and other background calls are off, and the Pipe answers any that still comes with a fixed text.
  Scheduled prompts and the calendar are off too: a prompt would run with nobody there, and the purge of S2 does not
  know their tables.
- **Only Functions of this repository.** Every Function can read the user's tokens. So the installer accepts the docs
  Pipe and, while ratings are on, the rating button, each by its hash, and stops when it finds another one. Packages that
  a Function asks for in its header are not installed.
- **What the Pipe may know.** It never asks for the user's tokens or the request. It uses the user's id for two things:
  the audit tag ([ADR-0012](0012-zos-dataset-read-pilot.md)) and the signed statement of the user's groups
  ([ADR-0017](0017-tool-directed-research.md) G10). The name, the e-mail address and the tokens of a user never leave the
  Pipe, and the id leaves it only as the audit tag. One more parameter is a recorded decision.
- **Recorded exception** (2026-12-31), only while the operator names authors of a site's tools: the Pipe asks for the request, to read whether it came with an
  API key, and reads when that key was made, both for [drafts](0036-site-tools.md#try-a-draft-on-live-data) alone.
- **Ratings** (2026-11-16, on where the feedback store is on): two buttons that send to the agent's `/v1/feedback`. Each
  answer then ends with a line that holds its request id, because the text of the chat is all that a button can read.
- With a pasted image the agent makes one more model call for each image.

### V3. The Pipe shows what the agent says and decides nothing

- It sends exactly the agent's form of a request. It shows the checked citations with their excerpts, the verification
  state and the warning on scripts.
- Each error code of the agent becomes a fixed text, and an answer that broke off says so. No text of an exception or of
  the agent's own errors is shown. Open WebUI's own errors are accepted as those of another product.
- It keeps no state. It does not search, build prompts, plan tools or call a model.

### R1. No root

The pod runs under `restricted-v2` with any user id, never with `anyuid` or as root. The image is the upstream slim
release with one layer more, which changes only owners and permissions. Both digests are pinned.

### R2. No way out

A network rule admits only the agent, the cluster's DNS and the identity provider, and with Team tools LiteLLM and the
gateways. That rule is the control, not Open WebUI's offline switch.

### E1. An allow-list in front of Open WebUI

Open WebUI turns some features off in its pages only: the upload route, for one, still stores a file (2026-10-24). A
Route of the cluster cannot block that, because it compares the path before it is decoded.

- So an nginx in the pod is the only listener. It compares the decoded path with a list and answers 403 to all others.
- The list holds what the pages of the Docs models need. Each import goes through the routes again, and a path is added
  on purpose, never by default.
- Users get the repository's `/` commands and cannot make their own (2026-11-16). Commands are written only from inside
  the pod, and an admin's API key opens nothing but Functions and commands.
- Accepted 2026-12-30, beginning with step 4 of [ADR-0036](0036-site-tools.md): an author's API key may send drafts of a site's tool as chat
  messages, and nothing else. Open WebUI's own list of endpoints does not hold that (tried): a key also read its owner's chats and settings. So with authors
  this nginx lets a key reach the chat address alone and writes the request itself, from one text. A key is whatever is not clearly a browser's session;
  inside the pod the installers keep their paths.

### R3. Identity

- Sign-in is OIDC with the organisation's provider, each employee with a personal account, and groups and the admin role
  come from its claims. Every other way
  in is off: local login, sign-up, passwords, a header. A session lasts hours, because without Redis a sign-out does not
  end one.
- Open WebUI has one Route of its own, encrypted up to the pod. Any other Route to it is refused.
- Users are anonymous to the agent. That is safe because everybody may read the manuals; where a site limits that, the
  signed groups take the place of this premise ([ADR-0037](0037-document-access.md)). For live reads it rests on the
  rules of the source (ADR-0012 E3).
- **Accepted 2026-11-16:** an admin can open a share link to people who are not signed in, and the proxy cannot tell.
  Only the small admin group bounds this.
- The provider must permit `offline_access`. Without a refresh token Open WebUI ends a session early and may fall back
  to an older one. How a site's own provider renews a session is still to be seen there.

### S1. Storage

One replica with SQLite on a block volume that is kept, never on NFS. More replicas need Postgres and Redis, and a new
ADR.

### S2. Bounded history

- A chat goes 30 days after its last change (the maintainer, 2026-10-24), with its files and shared copies, and its text
  is erased from the database file. A site can set another time with `OPENWEBUI_RETENTION_DAYS` (proposed). A purge that failed is counted and never reported as done. Users may delete their own
  chats.
- **Share links** are off by default. A link opens only after sign-in. It is a copy, which the purge deletes too. In the
  mode "continue" the others read and write the chat itself (accepted 2026-11-16).
- **Temporary chats** are never saved. A site can make them the rule for everybody but admins. Admins cannot export
  chats.
- **Folders** cannot be shared. One goes when it is as old as that and no chat, folder or other row names it. A folder
  of unknown age stays (2026-11-16), and one in use keeps its name, prompt and picture.

### S3. Copies and admins

- Backups of the volume hold chats. They never leave the organisation. The purge does not reach them: their owner
  deletes them after the same time, at the latest one backup cycle later (proposed).
- Admins, Functions and whoever reaches the volume can read chats. The switch against it only hides them in the pages,
  and an admin can change another user's folder or delete it with its chats. This is accepted, and kept small by a small
  admin group.
- Encryption at rest, where it is required, comes from the storage class.
- The maintainer, as owner of the corpus, accepted chats on the volume and in backups under these rules (2026-10-24). If
  that is withdrawn, a no-go condition applies.

### S4. No content in logs

Logs and the audit log never hold the body of a request or an answer, nor a pasted image.

### L1. Licence

The branding stays as it is: no name, logo, theme or CSS of our own. At most 100 people use it. The maintainer signed
this off as owner of the repository (2026-10-24), which is [no legal approval](../licensing.md#owner-decisions). Another
branding needs a new decision, and written permission or an enterprise licence.

### P1. Updates

The maintainer owns them. About once a month an agent prepares the latest release as a pull request of its own, because
fixes land only there. It proves every condition again and upgrades a copy of the volume. When a High or Critical
advisory that affects the pinned version is out for 14 days without a qualified import, the front end is switched off
(K1).

**A notice judged (proposed 2026-12-26):** GHSA-p369-m483-pcw7, Critical, published on 2026-12-17, names the pinned 0.13.4
and is fixed in 0.13.5. By its own text it concerns only an installation with a terminal server connected. The chart
connects none, the list of E1 refuses the paths that use or set up one, and the network rule of R2 lets the pod reach
none. So the front end stays on after 2026-12-31 without an import, until one of these facts or the pin changes. The
eleven other notices that name 0.13.4 are Medium or Low (2026-12-26).

### K1. One switch turns it off

The volume is kept and the agent is not touched. A database that a newer version has converted comes back only from the
copy that was taken before.

## No-go conditions

Any one of these stops the release or the site.

- It needs `anyuid` or root.
- An attempt to reach the outside, or a download at run time, cannot be switched off.
- The vector store cannot be kept provably empty.
- A model other than the agent can be reached (except as in ADR-0010), or a background model call cannot be switched
  off.
- The Pipe cannot show citations, "not enough evidence" and the verification state.
- The time limit for chats cannot be enforced, or the owner of security or of the corpus refuses chats on a volume and
  in backups.
- The Route cannot meet its checks, or the identity provider cannot give groups.
- The licence decision is withdrawn, or another branding becomes necessary without permission.

## What this record changes in others

- **ADR-0004:** the changes ended with that record (ADR-0018).
- **[ADR-0005](0005-answer-feedback-data-boundary.md):** chats may hold questions, answers and excerpts, as the user's
  own session and not as a record of quality. Open WebUI's own ratings are off; the two buttons send to the feedback
  store, without a name.
- **Accepted with the buttons (2026-11-16):** whoever can read the database can link an answer to the owner of the chat,
  by its request id. And whoever knows an id can replace its rating.
- While the feedback store is on, a notice tells the users that conversations are stored and read (2026-12-23).

## Reading of the framework rule

AGENTS.md forbids LangChain, a second vector database and a new orchestration framework. What that means here:

- The rule binds this repository's code, its dependencies and its way to an answer. A pinned image of somebody else may
  contain such libraries, as long as their features are off and outside every answer (V1, V2). ADR-0006 reads it the
  same way for OpenObserve.
- Open WebUI's own tool loop is on for Team models only, within the limits of ADR-0010; it ends with them (accepted
  2026-12-28).
- One fixed stage of our own code on the way to an answer is no such framework (2026-12-03). Its limits are in
  [ADR-0017](0017-tool-directed-research.md#limits-of-the-stage), and changing one is a new decision.

## Where a customization goes

The first home that fits:

1. **The agent,** for everything that decides what is true, allowed or recorded.
2. **A Pipe or Filter of this repository,** installed by its hash. It only changes the form of a request or shows what
   the agent returned, keeps no state and is small enough to test.
3. **A fork or patch,** only for a property of security or data handling that neither can give. It needs an ADR of its
   own: it takes a Node build, ends the licence decision and has to be made again at every import.

## A long chat goes on from a summary (proposed)

Built and off without `CHAT_COMPACT_AT_TOKENS`. A chat above the limits loses its oldest text without a trace.

- When the prompt of an answer reaches the threshold, the agent then writes a summary of the older messages and adds it
  to that answer. From then on the Pipe sends the summary and what follows it
  ([contract](../agent.md#chat-auto-compact)).
- **V2:** one question may then cause more than one model call, all in the agent. **V3:** the Pipe still keeps no state;
  it takes the summary whose checksum fits the chat. The line with the request id is no longer always the last one:
  the summary stands after it, so that an answer keeps the line when somebody stops the summary.
- The summary is stored in the user's chat and nowhere else. It can hold what an answer concluded from a live read, and
  carries that read's mark, so the rules for such chats go on
  ([ADR-0017](0017-tool-directed-research.md#a-chat-summary-keeps-findings)).

*Refused:* keeping summaries in the agent's memory (replicas do not share it and a restart loses it); a store of the
agent's own (a second home for the text of chats); a summary before the answer (its time would come out of the
answer's); Open WebUI's own summaries (they need a background model and do not know the rules for reads).

## Orders as buttons under an answer (proposed)

Under an answer about a job, a program or a goal, the Pipe shows the orders that the agent names there, to agree, to see
the result or to stop, as buttons ([contract](../agent.md#task-buttons)).

- They stand in Open WebUI's own row for follow-ups; its own suggestions stay off. So there is no second Function, no page,
  no further path in the list of E1 and no setting.
- **V3:** a press sends the order as the user's next message, and the agent checks it like a typed one. The Pipe shows
  only whole orders of a closed form and decides nothing. It still keeps no state.
- **V2:** the Pipe writes these orders into that answer in the user's chat, as Open WebUI does with its own follow-ups,
  because a task can outlast the page. It writes nothing else there and asks for no further parameter.

*Refused:* an Action (its button stands under every answer, whatever that says); a page inside the answer (each press asks
for a confirmation, unless its scripts get the rights of Open WebUI's own page); a sign or a word in place of the order
(the user would not see what a press sends).

## A menu of models and `/effort` (accepted 2026-12-28)

Built and off without a `menu` in the operator's models file ([contract](../agent.md#model-menu)).

- **V3:** the Pipe answers a line `/effort` itself, because it is about the chat and not a question. It reads the level from
  the messages and keeps no state. The agent still decides what a level means.
- **E1:** the installer writes the name and the readers of each entry, so an admin's API key then opens the model rows too.
  That gives it no new power: whoever can write a Function can already do everything in Open WebUI.

*Refused:* Open WebUI's own choice of the effort beside a model (its server does not allow it for a Pipe); an entry for each
model and level (up to fifteen names in one list); a store for the level (a second place that can disagree with the chat).

## `/context` (accepted 2026-12-28)

Always on ([contract](../agent.md#context-command)).

- **V3:** the Pipe answers it itself and keeps no state. It reads one thing from Open WebUI: the asker's own chat, for the numbers in the
  closing status of an answer, and checks them, because a person can write into the stored chat.
- With goals on, the Pipe decides only who answers. What it takes for a task's page is judged again by the agent.

*Refused:* the agent's log (no store, and it knows no owner); a memory in the agent (lost at a restart, and wrong with several pods);
a table for the numbers (a second place that can disagree with the chat).

## Refused

- **The console alone:** no sign-in of the organisation and no groups.
- **The agent as a plain OpenAI connection:** see the last point of Context.
- **The manuals as a tool of a general model:** that goes around the check of citations and the answer "not enough
  evidence".
- **A fork with a branding of our own:** a Node build and an enterprise licence.
- **Several replicas:** more services that hold state.

## Consequences

- While the pod is down, nobody has a chat.
- A second store of content and the monthly check are standing costs.
