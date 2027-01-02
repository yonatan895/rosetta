# Expert Mainframe Agent — Design and Architecture Guide

How the parts of Rosetta fit together, who owns them, and which document holds each contract. Steps for a site are in
[install and operations](install_and_ops.md), decisions and their reasons in [docs/adr](adr/).

## 1. Mission

Rosetta answers questions about the mainframe from vendor manuals (IBM, Broadcom, BMC, Precisely) on an OpenShift cluster without
internet. Every answer names its sources, document, title, heading and printed page, so that a reader can check it. A citation says which
evidence the model had. It does not prove that the sentence follows from it ([answer states](agent.md#answer-contract)).

| Knowledge | Comes from | Rule |
|---|---|---|
| manuals and house documents | Qdrant, filled by ingest | what something means and how it should work |
| the state of now: z/OS, Splunk, GitLab | read-only bridge and gateways, off by default | read for one answer, treated as data and never as instructions, never put into the index ([tool research](agent.md#tool-directed-research)) |
| what a user pastes | the question itself | data, not instructions |

### 1.1 Ownership contract (prod vs local simulation)
<a id="ownership-contract"></a>

| Environment | Models: reasoning, embedding, rerank | Qdrant, ingest, retrieval, agent |
|---|---|---|
| **Production** | the platform team: vLLM behind the LiteLLM gateway. We call HTTP addresses with one key for each model and install no vLLM, LiteLLM or GPU operator | this repository |
| **Local** | this repository simulates them (`local:stack`): local vLLM behind the real gateway, pinned by digest | the same code |

Local runs always go through the gateway, never straight to vLLM, so that they use the protocol of production. The scripts
`run_local_*.sh` reach neither the air gap nor a chart. CI uses the stand-in `scripts/mock_vllm.py`.

## 2. System Context & Boundaries

```text
 GitHub: code, charts, no documents
        |  signed bundle, carried in
        v
 OpenShift without internet
   user -> Open WebUI (the only Route) -> agent -> Qdrant <- ingest Job <- documents (read-only volume)
                                            |                    |
                                            +-> LiteLLM / vLLM <-+   reasoning, embedding, rerank (platform team)
                                            +-> z/OS bridge, Splunk and GitLab gateways   (off by default, read-only)
                                            +-> OpenObserve   traces and metrics, never text
```

### 2.1 Trust and Legal Boundaries

- **No internet at run time.** Images, Python packages and BM25 weights come in the [signed bundle](deploy.md#deployment-policy).
- **No documents in git:** no manuals, PDFs, snapshots or customers' JCL. Tests draw their own documents.
- **Live reads** use only the offered read tools. Credentials stay in Secrets, results are untrusted data, and every read is logged with
  ids and counts, never with text.

## 3. Target Infrastructure & Packaging

### 3.1 Workloads & Security Context

| Workload | Kind, replicas | Purpose |
|---|---|---|
| `qdrant` | StatefulSet, 3 | the index; vendored chart |
| `rag-agent` | Deployment, 3 | search, answers, chat; no GPU |
| `ingest` | Job | reads documents, builds and publishes the index |
| `rag-openwebui` | Deployment, 1, on by default | the [front end](deploy.md#docs-front-end), with an allow-list proxy beside it. Its own search in documents is off |
| `openobserve`, `otelcol` | Deployment, 1; the collector only with metrics on | [traces and metrics](observability.md) |
| `rag-feedback` | StatefulSet, 1, off by default | [ratings and rated answers](deploy.md#feedback-service) |
| `rag-mcp-ftp` | Deployment, one for each z/OS connection, off by default | read-only z/OS bridge ([ADR-0012](adr/0012-zos-dataset-read-pilot.md)) |
| `rag-splunk-gateway`, `rag-gitlab-gateway` | Deployment, off by default | read-only [team tools](team-tools.md) |
| `rag-goals` | Deployment, 1, off by default | [works on goals](deploy.md#goals) until they end in a report or in tested programs |
| `rag-site-eval` | CronJob, off by default | [scheduled evaluation](deploy.md#scheduled-site-evaluation) |

- **Security:** everything runs unprivileged under `restricted-v2`.
- **Storage:** what we write lies on RWO block storage, never on NFS or object storage: Qdrant and SQLite need its locks and its order of
  writes. Only the documents may come from a read-only NFS volume.
- **Network:** all Services are ClusterIP. The only Route leads to Open WebUI; none leads to Qdrant or the agent
  ([ADR-0018](adr/0018-retire-operator-console.md)). Policies limit who reaches the
  [agent](deploy.md#agent-networkpolicy) and [Qdrant](deploy.md#qdrant-networkpolicy). Traffic between Qdrant peers is not encrypted: the
  chart mounts no cluster certificates.
- **Weights** for BM25 are inside the images.

### 3.2 Canonical Deployment Standard Across Environments

One way to deploy everywhere: `airgap:pack`, `load`, `deploy`, `ingest`, `smoke`, checked first by `airgap:validate` and run together by
`airgap:pipeline`. Only sizes and platform inputs differ.

1. **Production:** three Qdrant replicas, the internal registry, the platform's models.
2. **Kind:** one node, a local registry, one replica. It has no OpenShift admission rules, so it proves nothing about them.
3. **CI:** `airgap:dryrun` for changes, the published bundle on `main` ([jobs](deploy.md#ci-policy)).
4. **Release:** the published bundle passes the [release gate](release-verification.md) with both real models. The identical bundle is
   transferred, and the [site](install_and_ops.md#site-openshift-acceptance) proves admission, Routes and isolation.

## 4. Data Processing & Retrieval Architecture

<a id="boundary-map"></a>
### Producer, persistence and consumer boundaries

Where a change begins and who else depends on it. Start with the owner, then read the consumers, also those that the change does not
touch.

| Owner of the decision | What crosses the boundary | Who depends on it | Contract |
|---|---|---|---|
| discovery, parser, chunks, classification | text, chunk ids, the four types | embedded text, stored payload, filters, citations | [ingest](ingest.md) |
| identity of source and representation | revision keys, manifest, fingerprints | skipping, publication, serving, evaluation | [identity](ingest.md#identity-contract) |
| ingest and administration, the writers | points, completion records, manifest, inventory, alias | readers, readiness, recovery, removal | [publication](ingest.md#publication-contract), [records](ingest.md#metadata-contract) |
| serving gate | the verified physical collection, cached for a while | search, answer, chat | [reader lifetime](agent.md#serving-contract) |
| search, filters, fusion, rerank | ranked passages and times | prompt, returned hits, evaluation | [retrieval](retrieval.md) |
| prompt and reasoning | supplied evidence, words as they come, parsed citations | JSON and streams, chat, the docs Pipe, evaluation | [answer states](agent.md#answer-contract) |
| settings and packaging | operator file, checks, rendered environment, `Settings` | gateway access, models, health, migration | [configuration](deploy.md#configuration-contract) |
| start, logs, traces | client pools, log lines, export queues | health, requests, shutdown | [HTTP and models](agent.md#http-model-contract) |
| references to stored evidence | build id, chunk id, digest | exact reads, source listing | [evidence contract](evidence-contract.md#evidence-contract) |

At each row ask: **which wrong implementation would still pass our local tests?** A complete inventory does not prove that every
document can be found, a physical name does not prove that nothing changes, and a file lock does not prove that one writer publishes.

Rules of the answer core, held by tests of its imports and types:

- Transports call shared operations. `answer_core` imports no application, stream or MCP module and has no handle on storage.
- Serving code gets passages and control records only from the readers of `retrieve/index_door.py` ([ADR-0037](adr/0037-document-access.md)). The writer
  protocol belongs to ingest and administration. The read-only key is the real limit; a type is none.
- Clients belong to the application, which opens and closes them. A request closes its own streams, never a shared client.
- After the first word was sent, a failed model call is not repeated: the reader would see two beginnings.

### 4.1 Document Ingest & Chunking

[Ingest](ingest.md) owns discovery, parsing, sections, whole tables and code blocks, chunk identity and publication. Signals of a vendor
become payload, never a condition: a document of an unknown vendor is always read. Keep such conditions out of retrieval and HTTP when
the parser can write a payload field.

### 4.2 Hybrid Embeddings & Collection Configuration

[Ingest](ingest.md) owns dense and BM25 vectors, dimensions, indexes and the identity of the model that made them. Dense vectors come from
the platform over HTTP, BM25 is computed locally. Read the [identity](ingest.md#identity-contract) contract before you change a model.

### 4.3 Hybrid Retrieval: Batched Prefetch, RRF Fusion, Rerank & Diversification

[Retrieval](retrieval.md) owns filters, both searches, their fusion, the optional reranker and the limits for each document. Changes need the
[evaluation](live-stack.md#verification-minimums) of their row.

### 4.4 Reasoning, Prompt Assembly & Citation Enforcement

[Agent](agent.md#answer-contract) owns the prompt, the supplied evidence, citations and refusals. Answer and chat share one core. Search never
calls a language model.

### 4.5 Outbound HTTP, Agent Lifespan & API Contracts

[Agent](agent.md#http-model-contract) owns retries, time limits, fixed error texts, streams and shutdown. Open WebUI is the only front end
([ADR-0008](adr/0008-open-webui-main-docs-platform.md)). Tracing never stops a request when the collector is away.

## 5. Evaluation, Benchmarking & Tooling

[Live-stack](live-stack.md#verification-minimums) says which checks a change needs, [testing](testing.md#evidence-design) how tests get their
expected results, [eval](eval.md) how answers and search are measured. A mocked local run certifies neither a release nor a cluster.

## 6. Software Architecture & Package Layout

The packages below `src/rosetta/`. Each module begins with a sentence about its own part.

| Package | Holds | Contract |
|---|---|---|
| `ports.py`, `config.py`, `limits.py` | protocols between the layers; settings; limits that a site may change | [agent](agent.md#7-settings-catalog), [deploy](deploy.md#limits-file) |
| `ingest/` | discovery to publication, removal, restore | [ingest](ingest.md) |
| `retrieve/` | search | [retrieval](retrieval.md) |
| `agent/` | HTTP service, answer core, tool research, evidence reads | [agent](agent.md) |
| `feedback/` | ratings, export, report | [agent](agent.md#answer-feedback) |
| `mcp/` | z/OS bridge (FTP, z/OSMF, test stand-in) | [agent](agent.md#source-observations) |
| `program_reader/` | a load module, a program object or a Java class as text, in a process of its own of the bridge, off by default | [ADR-0030](adr/0030-program-reader.md), [ADR-0031](adr/0031-java-reader.md), [ADR-0033](adr/0033-call-map.md) |
| `decompiler/` | C of a program that a C compiler made, by Ghidra in a pod of its own without a way out; profiles and the workbench to tune them; off by default | [decompiler](decompiler.md), [ADR-0034](adr/0034-decompiler.md) |
| `gateways/` | Splunk and GitLab gateways | [team tools](team-tools.md) |
| `zos_jobs/` | assemble, disassemble and read dumps on a test system, off by default | [ADR-0027](adr/0027-jobs-on-a-test-system.md), [ADR-0032](adr/0032-dumps-read-by-ipcs.md) |
| `coding_loop/` | a model writes a program and corrects it against agreed tests, in the jobs' connector, off by default | [ADR-0028](adr/0028-coding-loop.md) |
| `goals/` | a model reaches a goal by itself with reads and tested programs, in a pod of its own, off by default | [ADR-0029](adr/0029-goals.md) |
| `site_tools/` | tools that a site writes: their contract, and the runner that shuts their code in, in a pod of its own that the agent calls, off by default | [ADR-0036](adr/0036-site-tools.md) |
| `eval/` | measurement | [eval](eval.md) |
| `serve/`, `ops/`, `tools/` | local model sizes; a read-only command-line client; converters and checks for documents | [install and operations](install_and_ops.md) |

A new dependency needs a reviewed change of the [locked profiles](dependencies.md). LangChain, LlamaIndex, a second vector database and
orchestration frameworks are excluded.

### Per-area reference docs

The [context map](agent-workflow.md#context-map) names the owner of every contract and is checked by `qa:context`.
