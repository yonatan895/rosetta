# ADR-0011: Two caller classes for the data gateways (the product as the user, improvement agents as a workload identity)

- **Status:** accepted 2026-11-13, last amended 2027-01-01. It enables nothing by itself: every gateway needs a record
  of its own. A part marked (proposed) waits for the maintainer. This shorter wording changes no decision (proposed).
- **Owners:** how a gateway checks a caller: [team tools](../team-tools.md#caller-verification). The machine of the
  coding agents: [agents VM](../agents-vm/setup-and-viewer.md).

## Context

Why one rule for all gateways.

- [ADR-0010](0010-team-tools-on-open-webui.md) defined the gateways for one caller, a signed-in user in a chat. The
  coding agents that improve the product need signals from production too, and no user is present when they run.
- Without a rule, each later gateway would decide alone whether a service may call it and what that service may read.
- The agents work on a machine outside the cluster, and their CI runs in a namespace apart from the product
  ([ADR-0009](0009-gap-fork.md)).

## Decision

Two classes may call the data gateways: the product, which gets for a signed-in user nothing that the user could not
read alone, and the coding agents, which get no production user data; neither ever uses the other's credential.

### D1. Two classes, by whose authority the caller acts

Who is behind a call (last changed 2026-12-23).

**The user class.** The product acts only as the signed-in user.

- It has no standing access of its own to a source where users' rights differ. Each call carries that user's proven
  identity.
- A shared read-only credential is allowed only where everybody who can reach its data through the product may read the
  same there. Each such case is a named exception with its condition written down (see Shared credentials).
- (proposed) "Everybody" means the members of the groups in the source's `*_TOOL_GROUPS` key, no longer everybody who
  may sign in ([ADR-0017 G11](0017-tool-directed-research.md#proposed-amendment-live-tools-are-permitted-by-group)).
- A key that reaches no stored data, such as a model key, needs no exception.

**The agent class.** The coding agents act as a narrow workload of the project team.

- **They get** the repository, the dev pod and CI jobs, telemetry without content, exports of rated answers, and a model
  key of their own.
- **They do not get** production user data, any write in production or the right to deploy. Their work reaches
  production only as a reviewed merge request and a signed release.
- **Accepted 2026-12-30, beginning with step 4 of [ADR-0036](0036-site-tools.md):** the model that writes a site's tools sees what its author reads through
  drafts, on the coding agents' machine too. Every other user's data stays away.

**Production user data** is what users or their systems made and a production source holds: Splunk, mail, z/OS, other
people's GitLab, and (proposed) the questions, answers, comments and chats that the product stores.

**The one exception: an export of rated answers** (the maintainer, 2026-11-13), with the whole question and the chat
that the model saw, by the rules of [ADR-0005](0005-answer-feedback-data-boundary.md), and never in git, merge requests,
issues or logs. Asking a case again sends that text to the model under the agents' key; this belongs to the exception.
Since then ADR-0005 keeps two kinds of export away from the agents' machine: those with live or failed turns, and those
with the earlier messages of a chat.

### D2. One layer of gateways serves both classes

- **Shared:** the code of the gateways, the protocol MCP, and one table of rights by class, source and operation.
- **Not shared:** credentials, the audiences of tokens, and policy. No entry accepts the other class's credential.
- When the agents' identity is a token of the identity provider, ADR-0010 TD6 binds it as well. The token has one
  audience, that entry's own, and the code fixes this check, not a setting. The token carries the team's group and the
  agents' group, and the entry admits the agents' group.

### D3. One gateway for each source, each with its own record

The first one for the agents is to be a read-only gateway for telemetry. It is not built.

- It passes on only searches, with limits on time range, rows, duration and number, and has one entry, for the agents'
  machine alone. The telemetry store itself gets no Route.
- It cannot be deployed before [ADR-0006](0006-openobserve-traces-metrics-backend.md) is changed for it: for a reader
  other than the operator, for the way in from outside the cluster, and for the store's network rule. Only then does the
  fence of the agents' machine let its address through.
- The dev pod and CI jobs get no entry. That would be a decision of its own.

### D4. Not adopted

- **A new layer of orchestration.** Open WebUI's own tool loop serves users, and the agents' tools serve the agents. One
  bounded stage of our own code is allowed since ([ADR-0017](0017-tool-directed-research.md#limits-of-the-stage)).
- **One model with every tool.** A text planted in one tool's result can steer only the tools that the same model has.
  So each set of tools has its own Team model. ADR-0017 D5 relaxes this for its stage: its tools only read what the same
  users may read, take narrow arguments, and every call is listed.
- **For Team models this is a default, not a lock** (2026-12-08). A user who holds both rights can bring two sets of
  tools into one chat. That is accepted, because every team tool only reads, and only what that user may read (E1, E4).
  It is looked at again before any tool that writes.
- **Without Team models** (accepted 2026-12-28, [ADR-0010](0010-team-tools-on-open-webui.md#amendment-accepted-2026-12-28-one-agent-no-team-model))
  the agent's stage is the one place where sets of tools meet, and what bounds it is in ADR-0017. The product then proves a
  person's groups in the agent, and a gateway proves only that the agent calls.
- **Agents that test with a real user's token.** They use stand-ins or development systems.

## Policy matrix

A cell is the whole right. What has no cell is refused, and a new cell needs the record of that source's gateway. Every
right is a read, except the product's own ratings and telemetry, and the agents' branches and draft merge requests.

| Source | The product, for a user | The coding agents |
|---|---|---|
| Manuals | everybody (E2) | none in production |
| z/OS | E3 | none |
| Splunk | E1 | none; the product's own logs: open point (b) |
| Telemetry | none; operators look at it with their cluster rights | production: read-only, through D3's gateway once there is one. Their own development store: directly |
| GitLab | E4 | the project's own repository, through [their broker](../agents-vm/gitlab-broker.md#gitlab-broker): `agents/*` branches, draft merge requests and a fixed list of reads |
| Mail | not approved | none |
| Feedback store | the product writes answers and ratings; users read nothing | exports of rated answers, no live query |
| Model | a key for each part of the product | their own key. Over it go replayed cases and, with the [advisor](../agents-vm/advisor.md#advisor)'s model stage on, the code and briefs of their work |

## Shared credentials

Every standing credential of the product, judged by D1.

| Credential | Judged as | What it reaches, and on what condition |
|---|---|---|
| E1. Splunk token | named exception | [ADR-0015](0015-splunk-gateway-over-splunk-mcp.md) |
| E2. Read-only key of the vector store | named exception | the manuals; every user may read every manual. Accepted 2027-01-01: a limit by group comes with [ADR-0037](0037-document-access.md). The key will still reach everything, and the agent is what limits a user. Until its switch exists, the first sentence holds |
| E3. z/OS user | named exception, pilot | [ADR-0012](0012-zos-dataset-read-pilot.md). Without it a shared z/OS user does not qualify, because rights on the mainframe differ for each user |
| E4. GitLab token | named exception | [ADR-0014](0014-gitlab-team-token-gateway.md) |
| Bearer secrets of the two gateways | a caller's credential, named exceptions | ADR-0014 B1, ADR-0015 B2. Gone without Team models (accepted 2026-12-28) |
| Model keys | reach no stored data | |
| Keys between services: feedback, telemetry, the writer of the vector store | no access to user data | the feedback service has no route that returns stored text. The telemetry key is the store's one operator account, which can also read and delete there; the store holds no such text (G5) |

## Guarantees

What holds, and who can change it.

| Guarantee | Rests on | Who can change that | Limit |
|---|---|---|---|
| G1. A call for a user runs as one verified user | the check of the user's token, with exactly one audience | the identity provider; a release | not with a bearer secret (B1, B2) |
| G2. No credential crosses the classes | an audience and a group for each entry | the identity team; a release | the code cannot tell the classes apart: a user to whom the provider gives the agents' group and audience gets in. So each gateway for agents proves that it refuses a user's token and that an entry for users refuses its credential, and the site records the provider's rule for issuing both |
| G3. The agents reach no production user data but the export | no cell and no credential; the fence of their machine; for CI the separate namespace (ADR-0009 §2) | the maintainer; the platform team; the machine's administrator | what an export holds rests on ADR-0005. The site runs the proofs of fence and namespace |
| G4. Agent work reaches production only as a reviewed merge request and a signed release | the refusal of anything unsigned (ADR-0009 §1); a protected `main` and a token that cannot approve | the gap's maintainers; holders of a signing key | GitLab's settings are the site's record |
| G5. Telemetry returns no question, answer or excerpt | the product writes none there (ADR-0005, ADR-0006) | a release; anybody else who writes to that store | the gateway adds no filter |
| G6. The telemetry gateway cannot change or overload its store | D3 (required of its record) | a release | not built |

## Open points

What the maintainer decides after an answer from the site, (a) before any entry for the agents is built.

- **(a) How the agents' identity is issued.** One way is a token of the identity provider with one audience, a name
  (`sub`) and both groups. If the provider can issue it only as client credentials, without a user, ADR-0010 TD6 must
  first be changed. The other way is a secret for each workload, with a second check in the gateways' code and a change
  of TD6 too. *Question to the identity team:* can such a token be issued to a service, with a group that no user can
  get?
- **(b) The product's own logs in Splunk, for the agents.** *Question to the owner of Splunk:* can a service get a token
  that searches only these logs? Until then the agents have no access to Splunk.

## Consequences

- Every later gateway says which class it serves with which operation, and proves G2, and for users G1.
- A new shared read-only credential needs a named exception with its condition.
- A fault that shows only in other user data of production is looked into by a person.
- A source that serves both classes has two credentials and two audiences to renew.
