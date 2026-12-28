# ADR-0015: Splunk gateway over the site's Splunk MCP Server, templates only

- **Status:** accepted 2026-11-25, last amended 2026-12-24. The gateway and every use of it are off by default.
  "Templates only" in the title is history: since 2026-12-24 one general search stands beside the templates (D2). A part
  marked (proposed) is built and waits for the maintainer. This shorter wording changes no decision (proposed).
- **Owners:** what the gateway checks, composes and answers: [team tools](../team-tools.md#splunk-gateway). How a site
  installs it: [deploy](../deploy.md#splunk-gateway-deploy). What the agent does with it:
  [ADR-0017](0017-tool-directed-research.md#s13).

## Context

Why the gateway speaks MCP and not Splunk's REST interface.

- The first plan was a gateway that calls Splunk REST with a read-only token. A site may run Splunk's own MCP Server app
  instead. Its encrypted tokens work for MCP only, so with them REST is impossible.
- That server takes any SPL text. It fails a search that runs longer than a minute or returns more than 1000 events.
- All searches run as one Splunk user, so the quota of that user covers every caller together.
- Splunk's documentation does not say what the search tool's arguments and results look like, or whether it uses
  sessions. A site finds that out with a probe (D5).

## Decision

One read-only gateway stands between the callers and Splunk's MCP Server; it writes every search itself, from templates
of the site or from a request of checked parts, and no model ever writes SPL.

### D1. The backend is the search tool of Splunk's MCP Server

What the gateway calls.

- It is a small MCP client of our own. It opens a session, lists the tools and calls the one search tool. At start-up it
  also calls once the tool that shows macro definitions (D9). It calls nothing else, follows no redirect and ignores the
  proxy settings of its environment.
- It speaks the MCP version 2025-06-18 and accepts 2025-03-26. With any other version it does not start, because it does
  not guess a protocol that it does not know. So an update of Splunk's server can stop it.

### D2. No search text from the model

Who writes a search (last changed 2026-12-24). A second kind of search was added to "templates only"; the rule that the
model writes no SPL is as old as the record.

- **Templates of the site.** Each is one tool with typed parameters. The gateway writes the index, the time range and
  the row limit. It puts the template's own terms in parentheses, so that an `OR` in them cannot reach over the rest. A
  template names its indexes, or takes one from the allowed list, or from a macro that D9 has proven.
- **What the agent is offered.** The fixed SMF templates of the release and, of the site's templates, only those that
  their operator marked for it (proposed, ADR-0017 S13). Other callers never see the SMF templates.
- **Data set use** (2026-12-23). Two of the fixed templates say which jobs used a data set and which data sets a job
  used. They are served only when the site names the field that holds the system, because the same job name runs on
  several systems. *Refused:* changing the older data set search in place, because a site would get other rows without a
  decision.
- **Counting from the index** (2026-12-22). A second kind of template counts without reading events. It holds only
  filters and one to four fields; the gateway writes the `tstats` command. As text `tstats` stays refused, because it
  can name an index, a time range or a data model of its own. It is accepted in exactly this form and needs a security
  review of its own before it ships; anything wider is a new decision.
- **What a count proves.** A filter over a field that is not indexed finds nothing, without an error. So a missing row
  proves nothing, and the result says so. *Refused:* a check of the fields at every start, because a start must not
  depend on the data of the day.
- **An empty SMF 30 search** (proposed, wording only). When a fixed template finds no step end, the gateway looks once
  whether any arrived in the last day, and says so when none did. A wrong field name or a dead feed would otherwise
  answer every question with "not seen". *Refused:* counting step ends in the same search, which would read all of them,
  and refusing to start without one.

#### The general search

`splunk_explore` (2026-12-24). For the agent only, and only while the configuration holds a catalogue.

- **A request of checked parts.** One of six forms, sources and fields by the catalogue's names, a closed list of
  filters, values of a closed character set, times and numbers. The gateway writes everything else, with at most
  100 rows, and the finished search passes the checks of D3.
- **The catalogue is the limit of what is seen.** It is a file of the site, and a wrong one stops the start. A field is
  hidden until the site opens it, and a hidden field is answered exactly as an unknown one.
- **The price comes first.** It is the source's events a day times the time range, as if no filter narrowed it. Above
  the file's limit the search runs only after a count from the index has shown that it reads less.
- **At most ten searches in one call,** inside its own time and rate: the main one, and counts beside it. A count that
  did not fit is stated as not checked.
- **A silent system proves nothing.** A comparison leaves out and names each system that sent no event in one of its
  periods.
- **The log** has form, sources, field names, price and the number of searches, never a value.

*Refused:* SPL from the model behind a check, because a check cannot price a search or say what it left out. More
templates only: they are preferred where one fits, but they answer what somebody foresaw. Reading the fields from Splunk
at the start: what a model may see is a person's decision. *Not built, and a decision of its own:* counting by hour or
day from the index.

### D3. A value is refused, never escaped, and templates are checked

What keeps a parameter from changing a search (last changed 2026-12-24).

- Each kind of parameter takes a small set of characters, none of which has a meaning in SPL. The general search also
  takes a blank and a few signs. A value stands only inside double quotes.
- Every template is checked when the configuration is loaded: no index or time range of its own, no subsearch, no
  command that writes, starts other searches or reads elsewhere, and no macro outside the list (D9).
- The check reads text that an operator wrote and is trusted. The role of the Splunk user stays the boundary.
- (proposed) A template may also take z/OS names, of a member or a data set, but not as the argument of a macro, because
  their `$` could meet the macro's own `$arg$`. The site can check its templates with a
  command before a deploy, and run their examples ([how](../team-tools.md#splunk-check-templates)).
- One wrong template stops the start. *Refused:* skipping it and serving the rest, because the loss would show only as a
  question answered worse.

### D4. The start-up check fails closed

At each start the gateway checks the protocol version, the search tool with its arguments, and the macros. If one is not
as expected, or the server does not answer, it ends with a fixed reason and serves nothing.

### D5. A probe answers what the documentation leaves open

A command in the gateway's pod asks the site's server. It never prints the token, a row, a value, an index name, a query
or a macro's text.

### D6. Each search says who asked

- Each search ends with a comment that holds a hash of the caller and the id of the request (ADR-0010 TD5). For the
  agent the hash comes from the user's audit tag, so each search belongs to a person.
- A site whose Splunk refuses comments can switch it off. Then only the gateway's log connects a search with its caller.

### D7. Who may call

Two ways for Open WebUI, chosen by a switch, and one for the agent (last changed 2026-12-22).

- **`oidc`,** the default: the gateway checks the user's own token.
- **`bearer`,** the named exception B2: one secret that only Open WebUI holds. The gateway then sees one caller, and
  only Open WebUI's chats say who asked. Two guards come with it, as in [ADR-0014](0014-gitlab-team-token-gateway.md)
  D4: (a) a network rule that admits only the callers, (b) the groups that may use the source.
- **Guard (b)** (proposed) is `SPLUNK_TOOL_GROUPS`, required in both ways. It holds every admin role of Open WebUI,
  because an admin passes every grant. A site lists a group only after E1 was confirmed for each member; a listing for
  another source does not count. It replaces a list of approved sign-in roles.
- **The agent** is a second caller with a secret and a network rule of its own (2026-12-10). Neither secret is accepted
  for the other.
- **One caller** (accepted 2026-12-28, [ADR-0010](0010-team-tools-on-open-webui.md#amendment-accepted-2026-12-28-one-agent-no-team-model)):
  both ways for Open WebUI and B2 end, and the agent alone calls. A template that is not marked for it is offered to nobody.

### D8. Results are untrusted data

Rows are limited, cleaned of secrets and framed as untrusted. A search that failed gives a fixed code and never Splunk's
text. Logs hold ids, codes, counts and times.

### D9. Macros only from a list, checked at the start

Teams write their searches with macros, so a template may call those that the operator lists.

- At start-up the gateway reads their definitions, follows nested ones at most 5 deep, refuses a cycle, and applies D3 to
  the result. So a macro cannot
  open another index, bring in a refused command, or turn a value into an operator. Where Splunk and the check could
  read a text differently, the check refuses.
- A template may leave its index to a macro only when the check proves that the search stays inside the allowed indexes.
- When the definitions cannot be read, the gateway does not start, unless the operator sets `allow_unverified_macros`.
  Then the role of the Splunk user is the only limit.
- A macro that is changed later runs unchecked until the next start.

### D10. Limits for all callers together

Why the gateway counts everybody (last changed 2026-12-24).

- Splunk lets one user run 3 searches at once by default. So the gateway runs 3 at once and 60 a minute, for all callers
  together. The limits are counted in one pod, so there is one replica.
- One key raises the total and the agent's part with it. A free place goes to the caller with fewer searches running, so
  the agent cannot keep Open WebUI out of the places. Its rate can: its 60 a minute are the whole default total, so a site
  that raises the one raises the other too.
- A search that finds the gateway full waits for at most half of its time (ADR-0017 S15).
- Searches of an investigation take at most one place less than the total, so that they alone never fill it.

## Shared credentials

Two exceptions to the rule that each caller uses a credential of their own ([ADR-0011](0011-gateway-caller-classes.md)).

| Credential | What it reaches | On what condition |
|---|---|---|
| E1. The encrypted MCP token | MCP calls as one Splunk user with read-only access to the team's indexes | Every member of the groups can search the same indexes with their own account. If not, each user needs a token, which is a new decision |
| B2. The gateway's bearer secret | The gateway's tools, as Open WebUI | Only Open WebUI holds it, and the network admits only the callers. If not, the gateway runs in `oidc` |

## Guarantees

What holds, and who could change it.

| Guarantee | Rests on | Who can change that | Limit |
|---|---|---|---|
| G1. The gateway never writes to Splunk | One search tool, the checks of D3 and D9, the user's read-only role | A release; the operator; the owner of Splunk | |
| G2. Searches read only allowed indexes | The gateway writes the index, or D9 proves it | The operator; the owner of Splunk | The check is no proof; the role is the boundary |
| G3. Every search has a time range and a row limit | The gateway writes both | A release | |
| G4. A parameter cannot change the form of a search | D3 | A release | |
| G5. No secret and no content in logs | D8 | A release | |
| G6. A changed protocol stops the gateway | D4 | A release; an update of Splunk's server | Checked at each start only |
| G7. A macro does not widen a search | D9 | The operator; the owner of Splunk | From one start to the next, and not at all with `allow_unverified_macros` |
| G8. The gateway keeps within Splunk's quota | D10 | The operator; the owner of Splunk | In one pod |

## Open site checks (before go-live)

What a site finds out before anybody uses the gateway. The probe answers 1 to 3 and 7.

1. The search tool's arguments, and fixed ones that the site needs.
2. Where the rows stand in a result.
3. Whether Splunk accepts the comment (D6), and whether the tool adds a `search` of its own.
4. The Splunk user, its role, the token's end and renewal, the CA and the network way.
5. The condition of E1, recorded, and looked at again when the groups or the indexes change.
6. The templates, the allowed indexes and the allowed macros. None ship with a release.
7. Whether the user may read macro definitions.
8. One replica (D10).

## What this record changes in others

- [ADR-0010](0010-team-tools-on-open-webui.md): TD7's one Splunk token is E1; TD5's comment can be switched off (D6);
  its third go-live input is the list above. With `bearer` Open WebUI calls with a fixed key.
- [ADR-0011](0011-gateway-caller-classes.md): E1 as above, and B2 as a second exception.

## Consequences

- Splunk's own records show one user. Who asked stands in the comment and the gateway's log, or with `bearer` only in
  Open WebUI's chats.
- A search that needs a subsearch or a refused command must be written in another way, or a new decision widens D3.
