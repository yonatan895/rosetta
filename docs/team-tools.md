# Team-tool gateways

A gateway lets the Docs chat read one team system, Splunk or GitLab, read-only. Each is a small server of this
repository in a pod of its own on the agent image, and is off by default. How to switch the
[Splunk](deploy.md#splunk-gateway-deploy) or the [GitLab](deploy.md#gitlab-gateway-deploy) gateway on, step by step, is in deploy.md.
This document says what goes into a gateway's configuration file, what a gateway answers and logs, and its limits.

Two callers reach a gateway: a Team model in Open WebUI, for the signed-in user, and the agent's
[tool research](deploy.md#owui-tool-research). [ADR-0011](adr/0011-gateway-caller-classes.md) decides who may call.

<a id="caller-verification"></a>
## Who may call

Every gateway checks its caller itself; the `X-OpenWebUI-*` headers authorize nobody. A Team model calls in the mode that
`SPLUNK_GATEWAY_AUTH_MODE` or `GITLAB_GATEWAY_AUTH_MODE` sets; the agent has a secret of its own.

**Mode `oidc`** (the default): each call carries the user's token from the identity provider, and the gateway checks its
signature, issuer, audience, expiry and groups. Its settings are the `auth` section of the configuration file:

| Key | Default | What it is |
|---|---|---|
| `issuer`, `audience` | required | Exactly as the provider writes them; a token for more than one audience is refused |
| `jwks_url` | required | The https address of the provider's public keys. `jwks_file` would name a file instead, but the deployed pod has no place for one |
| `allowed_groups` | required | The user must be in one of these groups |
| `group_claim` | `groups` | The claim that names the groups |
| `accepted_audiences` | none | Further names of this same gateway, such as an AD FS resource URI. Never Open WebUI's own client: every token issued to it would then open the gateway |
| `algorithms` | `["RS256"]` | Or `ES256` |
| `leeway_s` | 30 | Difference of clocks that is allowed, at most 300 |
| `jwks_ttl_s`, `jwks_min_refetch_s`, `jwks_max_stale_s`, `jwks_timeout_s` | 300, 30, 3600, 5 | Seconds until the keys are fetched again; shortest pause between two fetches; how long the last keys stay valid while the provider does not answer; time for one fetch |

While the identity provider does not answer, users go on for `jwks_max_stale_s`; then every call is refused. A key that the
provider withdrew stops working at the next fetch that succeeds.

The optional `token_exchange` section has the gateway exchange the user's token at the provider for one made for it, by RFC 8693; the
on-behalf-of flow of AD FS is a different one and does not work. Its keys: `token_endpoint` (https), `client_id`, `audience`, `client_secret_env` (`SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET` or `GITLAB_GATEWAY_TOKEN_EXCHANGE_SECRET`), and if needed
`subject_token_type`, `requested_token_type` and `timeout_s` (5).

| Answer | HTTP | Why |
|---|---|---|
| `unauthenticated`: "authentication is required" | 401 | No token, a wrong one, no keys from the provider, or a failed exchange |
| `token_expired`: "the token has expired" | 401 | The user has to sign in again |
| `forbidden`: "the caller is not authorized for this tool" | 403 | The user is in none of `allowed_groups` |

The log has one line for each call, `{"action": "tool_auth", "gateway", "sub", "decision"}`, whose `decision` is `allow` or the code.
`{"action": "tool_auth_jwks_stale", "gateway", "age_s"}` says that the provider does not answer and older keys are in use.

<a id="service-bearer"></a>
**Mode `bearer`:** Open WebUI sends one shared secret for all users. All users are then one caller, for rates and for searches at once,
and the log names nobody: only the chats kept in Open WebUI show who asked. [deploy.md](deploy.md#splunk-gateway-deploy) compares the two modes.

<a id="gateway-runtime"></a>
## What every gateway does

**Answers.** The model reads an answer as data in a frame that says so. Passwords, tokens, private keys and values after names such as
`password` are replaced by `[REDACTED]`, also where a value goes on behind a line that ends in `-`, `+` or `\`. This is a list of patterns and no guarantee: what protects a secret is that the gateway's own account may not read it.

**Limits** are the `limits` section of the file. A key left out has the default:

| Key | Splunk | GitLab | What it limits |
|---|---|---|---|
| `rate_per_minute` | 30; in mode `bearer` 60 | 30; in mode `bearer` 120 | Calls of one user in 60 seconds |
| `max_concurrent_per_user` | 1; in mode `bearer` 3 | 1; in mode `bearer` 4 | Calls of one user at once |
| `max_concurrent_total`, `rate_per_minute_total` | 3, 60 | none | The same for all users together |
| `tool_timeout_s` | 60 | 30 | Seconds for one call, waiting included |
| `max_result_bytes`, `max_field_chars` | 64 KiB, 4096 | 128 KiB, 32768 | One answer, and one value in it |
| `max_rows` | 200 | 200 | Rows of one answer |
| `max_request_bytes`, `max_string_arg_chars` | 64 KiB, 1024 | 64 KiB, 1024 | One call, and one argument of it |

They count for one pod, so a gateway runs as one. A call over a rate is refused at once. A call over the number at once waits up to
half its time and is then `busy`. The agent states in the header `X-Rag-Time-Left-Ms` how long it still waits, and its call ends by then. The agent has limits of its own: in Splunk 60 calls a minute and as many at once as `max_concurrent_total` (3), in GitLab
120 and 4.

**Codes** that the model reads, and that the log shows as `decision`:

| Code | Message |
|---|---|
| `invalid_arguments` | the tool arguments are not valid |
| `rate_limited` | too many tool calls; try again later |
| `busy` | other tool calls are still running; try again shortly |
| `not_found` | the requested item was not found |
| `upstream_refused` | the backend refused the gateway |
| `upstream_unavailable` | the backend is unavailable |
| `upstream_timeout` | the backend did not answer in time |
| `upstream_too_large` | the backend answer is too large |
| `upstream_error` | the backend could not answer this request |
| `upstream_protocol` | the backend did not answer in the expected protocol |
| `search_refused` | the backend refused or could not finish the search; try a narrower time range |
| `project_not_allowed` | the project is not available through this gateway |
| `binary_content` | the file is not text |
| `internal` | the tool failed |

**Log.** Each call writes `{"action": "gateway_call", "gateway", "request_id", "sub", "sub_hash", "tool", "decision", "rows", "bytes_out", "truncated", "elapsed_ms"}`. Arguments, answers and secrets are never logged; `gateway_fault` is a fault of the gateway itself.
- `decision` is `ok`, a code above, `caller_left` (the chat was closed), `unknown_tool`, or `untagged` (the agent sent no tag of the user).
- `cause` stands on a failed call to the backend: `not_connected`, `timeout`, `broken` (cut off after the request), `status` (an HTTP status), and for Splunk also `rate` (HTTP 429), `overloaded` (503), `search_quota` or `disk_quota` (its limits),
  `rpc_error` or `search_error`.
- `tries` and `pause_ms` stand on a Splunk search that was turned away before it ran and was sent again, up to three times.
- `sub_hash` stands for the caller. Splunk searches carry it in a comment, so this line tells who ran a search. In mode `bearer` it is the same for everybody. For the agent's calls it is the start of the `audit_tag` in the agent's `live_fetch` line.

**The file,** `GATEWAY_CONFIG_FILE` in the pod, is one JSON object: `gateway`, `auth`, `token_exchange`, `limits` and `backend`. An unknown key or a wrong value
stops the start with a message that names the key and never the value. Secrets do not belong in it.

<a id="gitlab-gateway"></a>
## GitLab gateway

At the start it checks the file (exit code 2, `config_error` names the rule) and the team token (exit code 3). The log then has
`{"action": "gitlab_gateway_start", "decision": …}` with the reason:

| Reason | What it means |
|---|---|
| `token_scope_too_wide` | The token may do more than read: issue one with `read_api` only. With `read_repository` beside it the gateway starts, but its site probe fails |
| `token_scope_missing` | `read_api` is missing |
| `token_inactive` | It has expired or was revoked |
| `scope_unverifiable` | GitLab did not say what the token may do |
| `upstream_…` | GitLab refused the token, did not answer, or answered wrongly |

The `backend` section:

| Key | Default | Rule |
|---|---|---|
| `base_url` | required | https, without query or user; the API is `<base_url>/api/v4` |
| `allowed_groups`, `allowed_projects` | at least one | Full paths. A group includes its subgroups; `team` does not include `team-x` |
| `ca_file` | the system's | The site's CA bundle |
| `timeout_s` | 15 | One request, up to 120 |
| `per_page`, `max_page` | 20, 10 | Rows of a page, up to 100; how many pages a list reads |
| `max_response_bytes`, `max_file_bytes` | 1 MiB | Larger answers and files are `upstream_too_large` |
| `max_job_log_read_bytes`, `max_job_log_read_s` | 64 MiB, 20 | How much of a job log is read, and for how long, less than `tool_timeout_s` |

**Tools,** all read-only: `list_projects`, `get_project`, `list_repository_tree`, `read_file`, `search_code`, `list_commits`, `list_merge_requests`,
`get_merge_request`, `get_merge_request_diffs`, `list_issues`, `get_issue`, `list_issue_notes`, `list_pipelines`, `list_pipeline_jobs` and `read_job_log`. The agent gets
`read_file`, `read_job_log`, `search_code`, `list_repository_tree` (one directory), `list_pipelines`, `list_pipeline_jobs`, `list_issues`, `get_issue`, `list_issue_notes`, `list_commits`,
`list_merge_requests`, `get_merge_request`, `get_merge_request_diffs` and `list_projects` only.

- A list that leaves rows out ends with `[gateway: <n> more <rows> not shown; call <tool> again with start=<s> and the other arguments unchanged]`. Past the last page it can read, it says that the
  request must be narrowed. Only `list_projects` does not say so: it shows one page of each group, the last active projects first; ask for more with `page` or `search`.
- `list_issue_notes` shows internal notes too, and GitLab's own notes (changes of labels and states) only with `include_system`.
- **For the agent** (proposed) the three issue tools leave out confidential issues, also when one is asked for by its number, internal comments and GitLab's own notes, and put `[e-mail address]` in the place of
  an address. Its `list_issues` finds issues in every state unless one is named, newest first, and has `order_by`. The Team model's tools show confidential issues, as the token's role may see them.
- **For the agent** (proposed) `list_commits` also takes `since` and `until` and gives no names of people. `list_merge_requests` finds them in every state unless one is named, and also takes
  `target_branch`, `order_by`, or `commit` (the merge request a commit came by; with it only `state` and `target_branch`). Each file of `get_merge_request_diffs` says whether GitLab or the gateway cut it. The Team model's tools have none of this.
- **For the agent** (proposed) `list_projects` gives one list over all groups, at most 100 projects of each, with `start` in place of `page`: the path, name, first 200 characters of the description, default
  branch, last activity and whether it is archived. GitLab matches words of three or more letters, all of them, as parts of the name, the last part of the path or the description.
- `read_job_log` shows the end of the log, by default up to half of `max_result_bytes`, and never fails for the log's size. The first line says how much of the log
  before it is left out, or that reading stopped before the end.
- Logons and passwords in files, diffs, search results and logs are hidden [as at the z/OS bridge](agent.md#source-observations), and private keys whole.

<a id="splunk-gateway"></a>
## Splunk gateway

It runs searches that you write as templates, through the Splunk MCP Server of the site and with the token of one Splunk user that can only read. [ADR-0015](adr/0015-splunk-gateway-over-splunk-mcp.md) has the
decision. At the start it checks the file (exit code 2; `config_error` names the key, or the template by its position), then the server and the macros of the templates (exit code 3). The log then has
`{"action": "splunk_gateway_start", "decision": …, "macro": …}` with the reason:

| Reason | What to do |
|---|---|
| `protocol_unsupported` | The server does not speak MCP of 2025-06-18 or 2025-03-26: ask for one that does |
| `tool_missing`, `tool_schema_unreadable` | The server has no such tool, or does not say what it takes: correct `tool_name` |
| `query_argument_missing`, `extra_argument_missing`, `required_argument_unset` | Correct `query_argument` and `extra_arguments` |
| `macros_unverifiable` | The macros' definitions could not be read: correct [`macro_source`](#splunk-macros), or set `allow_unverified_macros` |
| `macro_…`, `index_not_bounded` | [The macro](#splunk-macros) named in `macro` does what a template may not |
| `upstream_…` | Splunk refused the token, did not answer, or answered wrongly |

The `backend` section; [an example](../deploy/gateways/splunk-gateway.example.json) has invented names:

| Key | Default | Rule |
|---|---|---|
| `base_url` | required | https: the management port, such as `https://splunk.example.test:8089` |
| `mcp_path` | `/services/mcp` | |
| `ca_file` | the system's | In the pod `/etc/mainframe-rag/splunk-gateway/ca-bundle.crt` |
| `timeout_s` | 50 | Below 60 and below `limits.tool_timeout_s`, because the server ends a search after a minute |
| `tool_name`, `query_argument` | `splunk_run_query`, `query` | The server's search tool and the argument with the search |
| `extra_arguments` | none | Up to 16 fixed arguments of every search, such as a workload pool |
| `result_source`, `result_path` | `auto`, `["results"]` | Where the rows are: `structured`, `text_json`, `auto` (the first, then the second) or `text`; and the keys that lead to them |
| `search_prefix` | `true` | Begin with the word `search`; `false` when the server adds it. The site probe says which |
| `attribution_comment` | `true` | Name the caller in a comment; `false` when Splunk refuses comments, as the site probe says |
| `max_rows` | 100 | Rows of one search, up to 1000 and to `limits.max_rows` |
| `max_window_s` | 604800 | The longest time range a template may take |
| `max_response_bytes` | 4 MiB | Larger answers are `upstream_too_large` |
| `allowed_indexes` | required | The indexes that templates may name |
| `allowed_macros`, `allow_unverified_macros` | none, `false` | Up to 128 macros that templates may call; `true` starts although their definitions cannot be read, and then only the Splunk user's role limits them |
| `macro_source` | see [macros](#splunk-macros) | |
| `templates` | required | 1 to 256 |
| `catalogue` | none | The [general search](#splunk-explore) |

<a id="splunk-templates"></a>
### Templates

A template is one search that users can run with their own values. Its keys:

| Key | Rule |
|---|---|
| `name` | Lower-case letters, digits and `_`: the name of the tool |
| `description` | What the model reads of it, up to 1024 characters |
| `search` | The SPL after the index and the time, up to 4096 printable ASCII characters; may be empty |
| `tstats` | Makes it a [counting template](#splunk-counting-templates) |
| `indexes`, `index_param` or `index_from_macro` | One of them: names from `allowed_indexes`; a parameter of type `index`; or `true`, when a macro of the search sets the index |
| `params` | The parameters |
| `max_window_s` | Up to `backend.max_window_s`, the default |
| `default_earliest` | `-1h` when left out. The agent's planner is told a value written here |
| `default_rows` | Up to `backend.max_rows`, the default |
| `offer_to_agent`, `lag_s`, `example` | [Searches for the agent](#splunk-agent-templates) |

Each parameter has a lower-case name of up to 32 characters, not `earliest`, `latest` or `rows`; a `type`; a `description`; and, when it may be left out, a `default`:

| Type | Accepts |
|---|---|
| `identifier` | 1 to 64 of A-Z a-z 0-9 `_ . : -` |
| `mvs_name` | A job, step or program name, up to 8 characters |
| `mvs_dataset` | A data set name without wildcard, up to 44 characters |
| `enum` | One of `values` |
| `integer` | From `minimum` to `maximum`, within ±1,000,000,000 |
| `index` | One of `values`, else of `allowed_indexes`; for `index_param` |

What stops a template at the start; the message names its position, and the [check command](#splunk-check-templates) says what to write instead:
- `{name}` stands for a parameter, inside double quotes unless the parameter is an `integer`, and every parameter is used.
- Quotes and parentheses balance. Outside quotes there is no backslash, `[` or `]`, and a backtick only calls a macro of `allowed_macros`: `` `name(a,b)` ``, each argument a `{param}` (never an `mvs_name` or `mvs_dataset`), a word of `A-Za-z0-9_.:*-` or a
  quoted text without quote, backslash, comma, pipe, backtick or brace.
- No word sets an index or a time, such as `index`, `earliest` or `savedsearch`.
- After a pipe stands no command that writes, sends, runs something or reads elsewhere, such as `outputlookup`, `sendemail`, `map`, `inputlookup`, `tstats`, `join` or `append`.

Nothing checks this one: a field name with a dot is written `smf.JOB="{job}"`, also after `BY`, but in single quotes in `eval` and `where`: `'smf.CC'>0`. Without them the search finds nothing or something wrong, and gives no error.

A call takes the template's parameters, `earliest`, `latest` (`now`, `-4h`, `-1d@d`, `@d`, with the units `s m h d w`) and `rows`, and runs:

```text
search index="<i>" earliest=<earliest> latest=<latest> (<search up to the first pipe>) <the rest> | head <rows> ```mfr sub_hash=<16 hex> req=<request id>```
```

The time range must fit the template's `max_window_s`; rounding with `@` adds one unit, so `-1d@d` counts as two days. A result with as many rows as `rows` may lack more; the agent's searches then say so. A search that Splunk refuses or cannot finish is `search_refused`.

<a id="splunk-counting-templates"></a>
**Counting templates** count events from Splunk's index alone, without reading them, so they stay fast over a long time. They see indexed fields only: `host`, `source`, `sourcetype` and those that the Splunk owner has indexed when
the data comes in. A filter over another field finds nothing and gives no error, so the model is told that a zero is no proof.

```json
"tstats": {
  "where": [{"field": "KIND", "values": ["END"]},
            {"field": "JOB", "param": "job"}],
  "by": ["JOB", "CODE"]
},
"search": "| where CODE!=\"0000\" AND CODE!=\"0\" AND count > {least} | sort 0 - count"
```

- `where` holds up to 8 filters, all of which must hold: a `field` with 1 to 16 `values`, or with a `param`. With `"not": true` an event must hold the field with another value; events without the field are never counted. To count
  failures, count by the field and drop the good values after the pipe, as here.
- `by` names 1 to 4 fields. The number is the column `count`; `no_indexed_value` stands for events without an indexed value of the field.
- `search` is empty or begins with a pipe and calls no macro. `indexes` is required.

The [check command](#splunk-check-templates) with `--run` compares each count with an ordinary search and names the fields that are not indexed.

<a id="splunk-macros"></a>
### Macros

A template may call the macros that `allowed_macros` names. The start reads the definition of each and refuses one that does what a template may not: a call of a macro outside the list, a time, an index outside `allowed_indexes`, a refused
command, a subsearch, or a parameter outside quotes. The reason in the log says which. A macro that is an eval expression cannot be read. With `index_from_macro` the macro sets an index of the list, not after `NOT` and not in an `OR` with something else.

Definitions are read only at the start: after a macro changed in Splunk, restart the gateway. `macro_source` says where they are, with these keys and defaults: `tool_name` `splunk_get_knowledge_objects`, `type_argument` `type`, `type_value` `macros`,
`extra_arguments` none, `result_source` `auto`, `result_path` `["results"]`, and in each row `name_path` `["name"]`, `definition_path` `["definition"]`, `args_path` `["args"]` and `iseval_path` `["iseval"]`. The site probe shows what the server's tool takes.

<a id="splunk-agent-caller"></a>
### Searches for the agent

With `splunk_search` in the [tool research](deploy.md#owui-tool-research) the agent calls the gateway as a second caller, with the secret of `TOOL_RESEARCH_SPLUNK_SECRET`. It gets the searches over SMF records, the templates [marked for it](#splunk-agent-templates)
and, once set up, the [general search](#splunk-explore); a Team model never gets the SMF searches. Each call carries a tag of the asking user, which Splunk sees as `sub_hash`. A call without one is refused.

The searches of an [investigation](agent.md#investigation) start only while one more place stays free beside them; with `limits.max_concurrent_total` 1 they are always `busy`.

**The SMF searches** tell which jobs ran a program, the steps of a job, the failed steps, and which jobs used a data set. They take the site's names from `TOOL_RESEARCH_SPLUNK_SMF30` (SMF 30, step ends), `TOOL_RESEARCH_SPLUNK_SMF14_15` and `TOOL_RESEARCH_SPLUNK_SMF62_64` in
`airgap.env`, whose comments give the names: index, sourcetype, `retention_days` (the longest window, 1 to 366, but never above `backend.max_window_s`) and the field of each value. Field names are letters, digits, `_` and single dots. A search whose records are not named is not offered. `smf30` may add:
- `subtype_value`: what the `subtype` field holds for a step end, `4` when left out;
- `good_code`: the zeros that the records write for a good step. Then Splunk drops good steps before anything else, which is faster. A code written otherwise costs that speed and never a row;
- <a id="splunk-job-numbers"></a>`job_number`: the field with SMF30JNM, the job number of JES. `smf_job_steps` and `smf_failed_steps` then show it, and `smf_jobs_by_program` shows one row for each job, with `different_job_numbers` and `last_job_number`. A record without a number counts
  as `unknown`. JES uses numbers again, so a run is the name, the number and the time together.

<a id="splunk-data-set-use"></a>
**Data set use.** When both `SMF14_15` and `SMF62_64` give `system`, the field with the system's id, the search for jobs that used a data set also shows the system, and a second search tells which data sets a job used. A row says
`input`, `output`, `vsam_open` or `vsam_open_unconfirmed`. The last means only that a VSAM file was asked for; to confirm opens, `opened` names the field that says that an open worked and `opened_value` what it holds then (`1`).

All generations of a group count under its base name, and temporary data sets as `temporary`. Every answer says what it cannot see: VSAM files opened before the window, other files not closed in it, z/OS UNIX files, Db2 tables, files opened by
system tasks, and the step and program of the job. SMF 14 and 15 records hold those two (behind a driver such as IKJEFT01 that is the driver), SMF 62 records do not (wording proposed 2026-12-24). First ask for a data set and a job whose use you know: a wrong field name, or a `record_type` written otherwise than `14` or `014`, finds nothing and gives no error.

<a id="splunk-step-ends"></a>
**When a search over SMF 30 finds nothing,** the gateway asks for any step end of the last day, unless it found one in the last ten minutes. When there is none, the answer says that the names or the SMF feed need a check; when it could not ask, the answer says that.

<a id="splunk-agent-templates"></a>
**Templates for the agent** have `"offer_to_agent": true`; every member of `SPLUNK_TOOL_GROUPS` can then read what they return. The Team model sees every template, marked or not. A marked template needs:
- `example`, a set of arguments with `earliest` and `latest`, which the site probe runs;
- a `description` of up to 300 characters and descriptions of its parameters of up to 120, printable ASCII without backtick, angle or square bracket;
- at most 6 parameters, none of type `index`, an `enum` with at most 64 values, and no `index_param`;
- a name that no SMF search has, and macros whose definitions the start could read (`allow_unverified_macros` `false`).

`lag_s` (up to 604800) says how many seconds behind its slowest source can be: the agent then says that a range which ends inside it may lack events.

The agent reads the templates when it starts. Its log line `tool_research_splunk_site_templates` names in `failed_checks` those that it could not use, each with the reason.

*How many.* At most `splunk.max_templates` templates may be marked (12, or 1 to 200 in the [limits file](deploy.md#limits-file)). The agent's planner sees twelve of them whole, those most like the question first, and the others in one line each. So begin every description with a sentence that says what the
template is for, and put the templates used most first: only Latin letters, digits, `#`, `$` and `@` are compared, so a question in another script that names nothing in them gets the first twelve.

More choices are harder for a model: after adding some, run the [tool qualification](eval.md#tool-research-qualification) again and ask one question for each new template.

`airgap:validate` says how much room they take in the model's window and refuses a list that cannot fit. A step without room for them shows fewer whole, then names only, and then leaves out the last of the file; the agent's log line `tool_research_splunk_templates_do_not_fit` says in how many steps, and in `left_out` how many.

<a id="splunk-explore"></a>
### The general search

`splunk_explore` answers questions that no template answers. The model chooses a form, a source, filters and a time range; the gateway writes the search, and refuses one that would read too much. The forms are `rows`, `top` (the largest groups), `over_time`, `seen` (first and last), `compare` (two time ranges)
and `around` (what sources hold around one moment). Only the agent gets it, only when the file has a `catalogue` and `TOOL_RESEARCH_TOOLS` names `splunk_explore` beside `splunk_search`. Both are off by default.

`compare` does not notice a feed that stopped for a part of a time range, and without `system_field` (below) only one that was silent altogether. So jobs that it shows as gone may only be missing records.

**What it may read** is the catalogue and nothing else. A field that is not in it, or not `"open": true` there, cannot be shown, filtered or counted, and the answer to a request for it is the same as for a field that does not exist. A value holds letters, digits, blanks and `_ . : # $ @ / = + -` only. The gateway's log
has the form, the sources, the field names and the price, never a value.

**The price** is the number of events of the time range, as if no filter made it fewer. Above `max_events` a search runs only when filters on indexed fields, counted in the index first, make it few enough. Otherwise the answer names the time range or the filter that would do. A count over indexed fields alone reads no events
and has no such limit.

A call makes up to 10 searches, one after the other. Searches after the first count against 20 a minute for all callers, so in a busy minute a request can be refused that passes a minute later.

**The catalogue,** with invented names in [an example](../deploy/gateways/splunk-catalogue.example.json); a `note` anywhere is for people only:

| Key | Rule |
|---|---|
| `time_zone` | The zone of the site as a POSIX rule, such as `UTC0` or `EST5EDT,M3.2.0,M11.1.0` |
| `max_events` | The price that still runs, 2,000,000 when left out |
| `sources` | 1 to 12 sources, by the name that the model uses |
| `about`, `index`, `select` | What one event is, in one sentence of up to 160 characters; one of `allowed_indexes`; the `sourcetype` and up to 3 more fields, each with 1 to 8 values, that every search has |
| `events_per_day`, `kept_days`, `usual` | Measured numbers for the price; the start when the model names none (`-1d`) |
| `system_field` | The indexed field with the system. It lets an answer name a system that sent nothing |
| `summary`, `word_search` | Up to 6 fields shown when none are asked for; the text field for a search by words |
| `check` | A `field`, `value` and `earliest` that you know to be there |
| `fields` | Up to 40 fields, each with the keys below |
| `splunk_name`, `kind`, `about`, `examples` | Its name in Splunk; `name`, `number` or `text`; what the model reads of it, and up to 5 values of an open field |
| `open` | `true` shows it, only for what everybody who may search may read; left out, it is hidden |
| `indexed`, `share`, `present` | `true` when it is indexed; the part of the events that one usual value selects, and the part that hold the field, each as a number up to 1 |
| `digits` | Of an indexed number that every event writes with leading zeros: how many digits (1 to 12). Without it a filter on a number does not make the search smaller |

*Setting up the first source,* the one you ask about most:
1. In the gateway pod, `python -m rosetta.gateways.splunk --draft-catalogue` lists the indexes and sourcetypes with their events a day.
2. The same with `--index I --sourcetype S --name steps`, and `--select FIELD=VALUE` for one record type, prints a proposal: fields that look harmless, fields to look at (hidden), and fields left out. It never prints a value. `--write FILE` writes it into a new file.
3. Read every line. Write the `about` texts, correct `time_zone`, close each field that some member of the groups may not read, such as user ids and message text, add a `check`, and delete the line `delete_this_line_when_read`.
4. `--check-catalogue FILE` checks the file without Splunk and prints what the model will read. With `--run` in the gateway pod it measures the events, which fields are indexed and the known answer. Go on only when it ends with `Everything that was measured agrees.`
5. Put the file into `backend.catalogue`, deploy, and run the [tool qualification](eval.md#tool-research-qualification) with `--tools splunk_search,splunk_explore`. Then add `splunk_explore` to `TOOL_RESEARCH_TOOLS` and deploy.

*Trying it.* Ask 20 past questions whose answers you know at Rosetta – High, as a member of the group: 8 that no template answers, 4 whose answer is "nothing", 4 that are too broad, 2 about a hidden field and 2 about one moment. Take `splunk_explore` off `TOOL_RESEARCH_TOOLS` again when:
- more than 3 of the 20 are wrong, or an answer states something that its rows do not show and does not say so;
- an answer shows what the group may not read (close the field too);
- others wait for Splunk behind its searches.

When refusals for the price are common, change `usual` or `max_events` with the Splunk owner instead.

When the lines of the tool do not fit into a step's prompt, the step shows the sources with their field names only, and at last not the tool; the agent's log line `tool_research_splunk_explore_does_not_fit` says in how many steps.

<a id="splunk-check-templates"></a>
### Checking before a deploy

`python -m rosetta.gateways.splunk --check-templates FILE` checks templates without Splunk, network or secret ([the commands](deploy.md#splunk-agent-site-template)). `FILE` is a template, a list, a whole gateway file, a directory of `*.json` files, or `-` for standard input. It names every wrong template with the
place in its search and what to write instead, prints the search of each `example` ready for Splunk, and counts the templates marked for the agent.

Where the Python packages are missing, as on a bastion, `airgap:validate` checks the
whole gateway file by the same rules and names the wrong template.

The allowed indexes and macros come from `--config FILE`, else from the input, else from the pod's file; without any of them it says that they were not checked.
- With `--run`, in the gateway pod, it goes by the deployed configuration, so a new index or macro must be allowed there first. It runs each `example` once through Splunk and prints rows and seconds. These searches count for the Splunk user. A counting template needs a short range, because it makes several searches.
- With `--run --compare SLOW.json` it runs templates of the same names in a slower form that you trust, and prints the rows lost and added. Equal rows for one example prove that example only.

It ends with 0 when all is right, 1 when something is wrong, lost or did not run, 2 when the input could not be read. Rows go to the screen only and to no log; treat that screen as Splunk data.

<a id="splunk-site-probe"></a>
### The site probe

`python -m rosetta.gateways.splunk --site-probe [--receipt FILE]` in the gateway pod tests the configuration against Splunk. It prints one line for each check and one line with details of the server that may hold site names, so keep it at the site. Exit codes: 0 no check failed, 1 one failed, 2 configuration, 3 unexpected.

| Check | What it shows |
|---|---|
| `splunk.initialize`, `splunk.startup_check`, `splunk.macros` | What the start checks |
| `splunk.result_shape` | Rows are where `result_source` and `result_path` say |
| `splunk.comment` | Splunk accepts the comment; else set `attribution_comment` to `false` |
| `splunk.search_prefix` | Whether the search works with or without `search` in front; on `prefix_mismatch` set the other value of `search_prefix` |
| `splunk.composed_search` | A search such as a user's runs, and its rows are found |
| `splunk.smf_step_ends` | With SMF 30 names: the last day has a step end. `no_step_ends`: check `sourcetype`, `subtype` and `subtype_value`; `no_records`: the index has nothing |
| `splunk.agent_templates` | The `example` of every template marked for the agent runs |

When `splunk.initialize` or `splunk.startup_check` fails, the checks after it are `inconclusive` with `not_reached`.
