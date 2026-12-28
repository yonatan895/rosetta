# ADR-0025: Several reasoning models in one agent, from the operator's list

- **Status:** proposed. The maintainer decided on 2026-12-22 that several reasoning models are
  served at once and that their settings live in one file, `models.yaml`; the text below is
  proposed until it merges.
- **Context:** The agent answered with one reasoning model. A site that tries models of different
  window, efforts and request form changed about thirty keys by hand for each trial, and its users
  could not choose between two models.
- **Decision:** One agent process serves every model of the operator's file. A request may name a
  model by its id in that file; without an id the first model answers. The list is closed: no
  request, client or endpoint can add a model, a served name or an address to it.

## Rules

| # | Rule |
|---|---|
| D1 | The operator's list designates the models, at most five, fixed at the start of a process. Five is a guard against a pasted file, not a limit of the design |
| D2 | Each model has its own complete Settings: a field it leaves out has the application default, never another model's value. Every rule between keys is checked for each model before a deployment |
| D3 | An id that is not served is refused (`model_not_served`). No model answers in the place of another, also when one is unavailable |
| D4 | Site limits stay single and shared: the total of admitted requests, and the z/OS, Splunk and GitLab limits, are held once in the agent. A model's own limit only narrows the total |
| D5 | The endpoint's `GET /v1/models` is a report. Only `max_model_len`, which the serving process states about itself, may refuse a deployment; nothing in the list adds a model, changes a setting or refuses a request |
| D6 | Every answer line, record and settings digest names the model that answered |
| D7 | A model must be in the list **and** allowed by the gateway key of the call. The list says what Rosetta offers and how each model is run; the key decides who may use it. There is no second list of people or groups in the file |
| D8 | A model's tools and modes only narrow what the site allows, when a tool is offered and when it runs. A tool qualification holds for one model; the deployment shows how to run it and never claims it |
| D9 | Search still never calls an LLM. Clients that have one model of their own (the team gateways) keep the first one |

## Rejected

- **One agent Deployment for each model.** Simple to keep apart, but it multiplies pods, Qdrant and
  embedding clients and the limits towards z/OS, Splunk and GitLab, which must hold once.
- **A free model name in the request.** Any name the gateway knows would then be reachable, with the
  wrong window and efforts.
- **Models from `/v1/models` alone.** The list has no reserves, efforts or evidence depth, and a
  gateway can fill its token fields from a table of public models.
- **A fallback to another model.** The reader would not know which model answered.
- **Groups for each model in the file.** The gateway keys already decide it; two lists could disagree.

## Change to AGENTS.md (proposed)

"answers/chat use the designated reasoning model" becomes "answers/chat use a reasoning model the
operator's list designates". It is in the same change and takes effect when the maintainer merges it.

## Consequences

With no file or one model, manifests, requests and prompts are the same as before. Users do not
choose among them: Open WebUI shows low, medium and high, and the file's `levels` block says which model answers at each
([answer levels](../agent.md#answer-levels), accepted 2026-12-24). With a `menu` in the file they choose both
([menu](../agent.md#model-menu), accepted 2026-12-28). Each further model adds one HTTP client and one token counter in
each agent replica. The behaviour is owned by [agent](../agent.md#served-models) and the file by
[deploy](../deploy.md#models-file).
