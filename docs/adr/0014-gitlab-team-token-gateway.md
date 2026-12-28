# ADR-0014: GitLab gateway with one read-only team token, and a bearer-mode caller exception

- **Status:** accepted 2026-12-07, last amended 2026-12-22. The gateway and every use of it are off by default. A part
  marked (proposed) is built and waits for the maintainer. This shorter wording changes no decision (proposed).
- **Owners:** the tools and their limits: [team tools](../team-tools.md#gitlab-gateway). How a site installs it:
  [deploy](../deploy.md#gitlab-gateway-deploy). What the agent does with it: [ADR-0017](0017-tool-directed-research.md).

## Context

Why the team shares one token.

- [ADR-0010](0010-team-tools-on-open-webui.md) TD4 gave each user a token of their own, kept in a Vault. That needs a
  Vault that trusts the sign-in, an enrolment of each user, and tokens for each gateway from the identity team.
- The tools serve one team that reads the same projects (the maintainer, 2026-11-21). One read-only token is simpler,
  and nobody wants tools that write.
- [ADR-0011](0011-gateway-caller-classes.md) D1 allows that only as a named exception, with the same rights for all.
- A GitLab without an MCP server of its own can be read over its REST interface.

## Decision

The gateway reads a list of GitLab projects with one read-only token of the team, for people who can all read these
projects themselves.

### D1. One team token (named exception E4)

- It is a group access token with the role Reporter and the scope `read_api` (`read_repository` only when a later tool
  needs it), kept in a Secret.
- **Condition:** everybody who can reach the tools can already read every listed project with their own account. The
  lists are cut to make this true. When a project joins that one of them cannot read, or a wider group gets the tools, a
  new decision comes first.
- A token for each user can take its place later without a change to the tools.

### D2. The token is checked at every start

- The gateway starts only when GitLab says that the token is active, holds `read_api`, and holds nothing but `read_api`
  and `read_repository`. So a scope that GitLab adds later is refused. No answer, or an unexpected one, is a refusal
  too.
- The check runs only at a start: a token's scopes cannot change in place, and a new token takes effect with the next
  start.

### D3. Tools that only read

- **What:** projects, files, code search in one project, commits, merge requests with their changes, issues with their
  comments, pipelines, jobs, and the end of a job's log. Comments on merge requests are not read. No tool writes.
- **How:** only `GET`, to the one configured GitLab, with its certificate checked, without redirects and without the proxy
  settings of its environment.
- **Where:** a project outside the lists is refused before any call. The path in GitLab's reply is checked again,
  because a moved project still answers under its old one. There is no search over the whole of GitLab.
- **How much:** every answer has a limit, and a larger file is refused. A job log is never refused for its size: its end
  is kept, and a line says how much came before (2026-11-21). A cut never leaves a part of a secret.
- **Result:** selected fields, with user names and no e-mail addresses, cleaned of secrets and framed as untrusted.

### D4. Who may call

Two ways for Open WebUI, chosen by `GITLAB_GATEWAY_AUTH_MODE`, and one for the agent (last changed 2026-12-22).

- **`oidc`,** the default: the gateway checks the user's own token, with exactly one audience, whatever the
  configuration says.
- **`bearer`,** the named exception B1 for the pilot: Open WebUI presents one secret. The gateway then knows no user, so
  its limits (4 calls at once and 120 a minute by default) hold for all together, and only Open WebUI's chats say who
  asked. When the identity team can issue tokens for one gateway, the site changes to `oidc`.
- **Guard (a):** a network rule that admits only Open WebUI's pods, and the agent's while the agent is a caller.
- **Guard (b)** (proposed): `GITLAB_TOOL_GROUPS`, required in both ways, names the groups whose members may use the
  tools. It holds every admin role of Open WebUI, because an admin passes every grant. A site lists a group only after
  E4 was confirmed for each member; a listing for another source does not count. It replaces a list of approved sign-in
  roles.
- Others may sign in without the tools. With `bearer` the grants of Open WebUI are then the only control in front of
  GitLab: an admin who makes the Team model public opens it to them. That is accepted for the pilot only.
- **The agent** (2026-12-10) is a second caller in both ways, with a secret of its own that Open WebUI never holds. It
  gets `read_file` and `read_job_log` and no other tool, under limits of its own, and each call carries the user's audit
  tag.
- **One caller** (accepted 2026-12-28, [ADR-0010](0010-team-tools-on-open-webui.md#amendment-accepted-2026-12-28-one-agent-no-team-model)):
  both ways for Open WebUI, B1 and D6 end. The agent alone calls, guard (a) admits its pods alone, and G3 rests on
  `GITLAB_TOOL_GROUPS` as the agent checks it. `get_project`, which only the Team model had, goes too, and
  `list_projects` works as described for the agent below.
<a id="proposed-amendment-2026-12-24-the-agent-searches-and-lists-in-gitlab"></a>
- **It searches and lists** (proposed). It also gets `search_code`, `list_repository_tree`, `list_pipelines` and
  `list_pipeline_jobs`, without `tail_bytes` and `recursive`, each only while `TOOL_RESEARCH_TOOLS` lists it
  ([ADR-0017](0017-tool-directed-research.md#proposed-amendment-2026-12-24-a-gitlab-code-search-and-three-lists)).
  - A user of the groups then also sees the names of branches, and of pipelines and jobs their numbers, names, states,
    times and commit ids: a site confirms E4 with these lists before it lists the tools.
  - Each call asks one project of the list. A file that nobody noticed because its path was not known is now found; E4
    never counted on that. The list of projects and the notes of merge requests stay out. A match from
    the middle of a private key is not recognised as one, as in the Team model's search.
<a id="proposed-amendment-2026-12-27-the-agent-reads-issues"></a>
- **It reads issues** (proposed 2026-12-27; until then they stayed out). It also gets `list_issues`, `get_issue` and
  `list_issue_notes`, each only while `TOOL_RESEARCH_TOOLS` lists it
  ([ADR-0017](0017-tool-directed-research.md#proposed-amendment-2026-12-27-issues-of-gitlab)).
  - E4 then also covers every issue and every comment of the listed projects, with the names of their authors. GitLab can
    keep issues for a project's members while its files are open, so a site confirms this for each member of the groups
    before it lists the tools.
  - **Confidential issues stay out,** in the list, by number and with their comments, and so do internal comments. In
    GitLab a member of a lower role does not see them, and the token does. An answer of GitLab that does not say whether
    an issue is confidential is an error. To a caller a confidential issue looks like one that is not there.
  - E-mail addresses are replaced. Labels, titles and texts are otherwise as written, after the cleaning of secrets.
  - The Team model's own three tools, which show confidential issues and internal comments, end with it.
<a id="proposed-amendment-2026-12-27-the-agent-reads-changes"></a>
- **It reads changes** (proposed 2026-12-27; until then they stayed out). It also gets `list_commits`,
  `list_merge_requests`, `get_merge_request` and `get_merge_request_diffs`, each only while `TOOL_RESEARCH_TOOLS` lists it
  ([ADR-0017](0017-tool-directed-research.md#proposed-amendment-2026-12-27-changes-of-gitlab)).
  - E4 then also covers every commit and every merge request of the listed projects, with what was deleted since. GitLab
    can keep merge requests for a project's members, so a site confirms this too before it lists the tools.
  - Comments on merge requests stay out for every caller, as D3 says. `get_project` is not among the agent's tools.
  - The names of a commit's author and committer are not given. In changed lines secrets are cleaned as in a file, and
    e-mail addresses stay, also as in a file.
<a id="proposed-amendment-2026-12-27-the-agent-finds-projects"></a>
- **It finds a project by its name** (proposed 2026-12-27; until then the list of projects stayed out). It also gets
  `list_projects`, only while `TOOL_RESEARCH_TOOLS` lists it
  ([ADR-0017](0017-tool-directed-research.md#proposed-amendment-2026-12-27-projects-of-gitlab)).
  - It gives only projects that pass D3's check of the list and that the token sees. Each row has the path, name,
    description, default branch, last activity and whether it is archived. Secrets and e-mail addresses in a description
    are replaced, and no owner or creator is given.
  - E4 then also covers that these projects exist and what their descriptions say.
- While the agent is a caller, E4 covers every file in every branch and every job log, because GitLab can give a role
  the files without the logs.

### D5. Deployment

One pod without a Route, off by default, under `restricted-v2`. In come only the callers of D4, Open WebUI only while a
Team model is on (proposed). Out go calls to the cluster's DNS and GitLab, and with `oidc` to the identity provider.

### D6. The Team model's tool loop

ADR-0010 TD3 holds unchanged. The maintainer confirmed that the served reasoning model can call tools.

## Shared credentials

What this record adds to ADR-0011's table.

| Credential | What it reaches | On what condition |
|---|---|---|
| E4. The team token | the listed projects, read-only | D1. If it does not hold, each user needs a token, and that is a new decision |
| B1. Open WebUI's bearer secret | the gateway's tools, as one service | only Open WebUI holds it, and both guards of D4 stand |
| B2. The agent's secret | `read_file` and `read_job_log`, and (proposed) the search, the lists, the issues, the changes and the projects of D4 | only the agent holds it, and the guards of ADR-0017 D4 stand |

## Guarantees

What holds, and who can change it.

| Guarantee | Rests on | Who can change that |
|---|---|---|
| G1. The gateway never writes to GitLab | D3; the token's scopes (D2) | a release; the owner of the GitLab group, who issues the token |
| G2. Only listed projects are read | D3's two checks | the operator |
| G3. Only the permitted people reach the tools | `oidc`: the user's token and group. `bearer`: the secret and D4's guards | the identity provider; the platform team; Open WebUI's admins |
| G4. No secret and no content in logs | logs hold ids, codes, counts and times | a release |

## What this record changes in others

- **ADR-0010:** TD4's token for each user becomes E4 here; the design with a Vault stays the way to go further. TD4b,
  that a token whose scopes cannot be checked is refused, holds for the team token (D2). TD6 and "the gateway checks the
  user" do not hold with `bearer`, and Open WebUI may then call with a fixed key.
- **ADR-0011:** the matrix and credentials gain E4, B1 and B2. B1 is the exception to "one verified user".
- The gateway's first requirement was to act as the user. Tools that write would still need a token for each user.

## Open site checks (before go-live)

What a site finds out before anybody uses the gateway. The [probe](../deploy.md#gitlab-gateway-deploy) answers 1 and 5.

1. The group can have such a token, and GitLab tells its scopes.
2. E4 holds for the lists, and for issues, comments and merge requests before the agent's tools for them are listed; it is recorded, and is looked at again when the lists or the groups change.
3. Whether people outside the team sign in to Open WebUI.
4. The certificate authority, the network rule, and how the token ends and is renewed.
5. GitLab accepts or ignores the filter that leaves system notes out of the comments. If it refuses it, the filter goes,
   because the gateway filters them itself as well. A long job log arrives within the limits.

The probe's exit code is 0 when no check failed, 1 when one failed, 2 when it refused to start, and 3 when an unexpected
error stopped it.

## Consequences

- The team reads GitLab without a Vault and without tokens for each gateway. The price is one standing credential, whose
  reach is the lists.
- GitLab's own audit shows the token's bot, not the person.
- Comments and job logs are text of many authors. They reach the model only cleaned and framed as data.
