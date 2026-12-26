# Rosetta

[![Ask DeepWiki](https://deepwiki.com/badge.svg)](https://deepwiki.com/yonatan895/rosetta)

Rosetta answers questions about a mainframe from its manuals and says where each statement stands: document, title, heading and printed
page. It runs on an OpenShift cluster without internet. Switched on by the site, it also reads the present state from z/OS, Splunk and
GitLab, and lets a small job run on a z/OS test system after a person has agreed to it.

- [Architecture](docs/architecture.md): the parts, their owners, and which document holds which contract
- [Installation and operations](docs/install_and_ops.md): the steps, local and in the air gap
- [Release notes](docs/release-notes.md), [decisions](docs/adr/)

## What it does

| Part | State when installed | More |
|---|---|---|
| Search and cited answers from PDF, Word and text documents | on | [retrieval](docs/retrieval.md), [ingest](docs/ingest.md) |
| Chat in Open WebUI, the only part that a user reaches from outside the cluster | on | [front end](docs/deploy.md#docs-front-end) |
| Traces | on | [observability](docs/observability.md) |
| Reads from z/OS (data sets, jobs, output) over FTP or z/OSMF | off | [source observations](docs/agent.md#source-observations-live-zos-state) |
| Searches in Splunk by fixed templates, reads from GitLab | off | [team tools](docs/team-tools.md) |
| Research in several steps over all sources | off | [tool research](docs/agent.md#tool-directed-research-adr-0017) |
| Jobs on a z/OS test system: assemble, disassemble, read a dump | off | [jobs](docs/deploy.md#zos-jobs) |
| Ratings of answers | off | [feedback](docs/evidence-contract.md) |

The models (reasoning, embedding, reranking) are not part of it. In production the platform team runs them behind its gateway, and
Rosetta calls them over HTTP. On a developer's machine `local:stack` simulates that side with the same gateway.

## Where things are

| Path | What |
|---|---|
| `src/rosetta/ingest`, `retrieve`, `agent` | documents to index; question to passages; passages to answer |
| `src/rosetta/mcp`, `zos_jobs`, `gateways` | the connectors to z/OS, Splunk and GitLab |
| `src/rosetta/eval`, `feedback`, `ops` | evaluation, rating store, read-only command line |
| `charts/`, `images/` | Helm charts (Qdrant is a pinned copy; never `helm repo add` in the air gap), container files |
| `scripts/airgap`, `scripts/gap` | bundle, deployment and operation; the fork inside the air gap |
| `tests/` | unit, contract and simulation tests, with documents that they write themselves |

## Start on a connected machine

```bash
sh scripts/tools/install-task.sh                      # the pinned command runner, once
sh scripts/tools/run-task.sh dev:setup PY=python3.14
sh scripts/tools/run-task.sh artifacts:bm25           # weights of the word search
sh scripts/tools/run-task.sh qa:check                 # lint, types, unit tests
sh scripts/tools/run-task.sh --list                   # every command; <name> --summary explains one
```

Next: [local work and simulation](docs/install_and_ops.md#3-local-development--simulation-workflow),
[Kind](docs/local-kind.md), [which checks a change needs](docs/live-stack.md#verification-minimums).

## Into the air gap

Images are built only by GitHub from `main`, and signed. `airgap:pack` makes the bundle; inside the gap `airgap:validate`, `airgap:load`,
`airgap:deploy`, `airgap:ingest` and `airgap:smoke` follow, or `airgap:pipeline` for all of them:
[guide](docs/install_and_ops.md#4-standard-deployment-architecture-air-gap-production--local-cluster-testing),
[policy, sizes and security](docs/deploy.md), [release check](docs/release-verification.md).

## Hard rules

- No manuals in this repository: no PDFs, no text of IBM, Broadcom, BMC or Precisely, no index or snapshot made from them, no
  customer's JCL, no credentials. Documents are ingested inside the enterprise only. Tests write their own.
- Product names appear only to name the products.
- [AGENTS.md](AGENTS.md) holds the rules for a change, [licences](docs/licensing.md) those for what is used.
