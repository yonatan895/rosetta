# Testing reference

How to write, place and remove tests, and what each lane is for. Which checks a change needs stands in
[verification minimums](live-stack.md#verification-minimums); how to measure answers and search, in [eval.md](eval.md).

Sections: [writing tests](#writing-effective-tests) · [unit tests](#unit-tests-are-hermetic) ·
[fakes](#shared-doubles-share-builders-pin-behavior) · [claimed path](#tests-must-lock-the-claimed-path) ·
[lanes](#tiers) · [evidence](#evidence-design) · [admission](#test-admission) · [specs](#executable-specs) ·
[Helm](#helm-coverage) · [hazards](#critical-historical-hazard-sensitivity) · [GitLab](#gitlab-lanes) ·
[native evidence](#native-ci-execution-evidence)

- `sh scripts/tools/run-task.sh qa:check` runs what CI runs: ruff, both mypy passes and the unit tests.
- Modules named under `[[tool.mypy.overrides]]` in `pyproject.toml` are held to mypy's strict rules. Add a module when
  it is clean; never remove one to get green.
- Tests draw their PDFs when they run (`scripts/make_synthetic_pdf.py`). Git holds no binary fixture, and CI refuses
  `.pdf`, `.pdx` and `.idx`.
- Cover IBM-like documents (form number, message id, outline) and plain ones (no outline, no form number, unknown
  vendor). A test about page headers needs at least 8 pages: a shorter document keeps them.

<a id="writing-effective-tests"></a>
## Writing effective tests

Rules for the shape of a single test.

- One case per branch, boundary or outcome, as a parameter, not in a loop. Same branch and same asserted outcome are
  one case; no cross products.
- Never wait on a clock that the test can replace: inject the time, the deadline or the event. A wait that must stay
  says why in one line. Fake servers and workers stop at once, not on a default tick.
- Shared test settings switch off retries toward hosts that do not exist.
- Pin what a unit does, not how its source is spelled or ordered: no list to edit for each new file. Policy scans over the repository (citations,
  imports, extension surface) are the exception.
- The proof of one change, a reviewer's probe included, belongs in the pull request. A probe that found a defect joins
  the suite that owns the behavior, never a file named after an agent or a round.
- A test over 5 seconds in CI says why in its docstring.
- To remove a case, first break the code in the way it detects and see a remaining test fail; the mapping goes into
  the pull request.
- **Never merge or remove** cases that guard security, data loss, stored identity or a refusal before a change. Every
  test named in `tests/hazards/critical.json` keeps its node id.
- **One exception:** a refusal case, or a script's repetition of a security refusal that its owner tests, may go when
  two lists of planted faults lose no catch: the author's, and a blind one by the reviewer. Both go into the pull
  request. The script keeps cases for its own rules and one per check of the owner, which fails when the script skips
  that check, runs it after a change, or drops its exit status or message.

## Unit tests are hermetic

What a unit test may touch: nothing outside its process and its temporary folder.

- No live Qdrant, no model, no internet. Patch `httpx2.get`, `httpx2.post` and `httpx2.stream` wherever they can be
  reached; a test that passes because the connection failed is invalid.
- Set or delete every environment key with `monkeypatch` **before** the code runs. Requesting the fixture alone does
  nothing.
- Leave no global state behind (routes, environment). Counters live as long as the process: compare a metric before and
  after the request, never with an absolute number.
- `--dry-run` is enough for tests of parsing. Tests of storing and publishing must take the real path against faithful
  fakes.

**CI shards.** The jobs of `.github/workflows/ci.yml` split the suite by recorded test time, each over four processes. Run one of them here, in one process:

```bash
sh scripts/tools/run-task.sh qa:unit -- -p tests.ci_shard --unit-shards=8 --unit-shard=N --unit-durations=tests/unit-durations.json
```

When the jobs' times drift apart by more than about 15 %, or after large changes to tests, record the times again.
A test without a recorded time still runs, so an old file costs balance only:

```bash
gh run download <green ci run id> -p 'evidence-unit-*' -D "$DIR"
python scripts/unit_durations.py "$DIR" > tests/unit-durations.json
```

## Shared doubles: share builders, pin behavior

Which fakes to use, and what a fake must do like the real thing.

- Builders live in `tests/fakes.py` (hits, points, Qdrant, tokenizer, streams, settings) and
  `tests/helpers_airgap.py` (script trees, signing, `skopeo`, Helm). Look there first.
- State a case's behavior in the call's arguments, not in a subclass. A change to a shared helper must never turn a
  test of a fallback into a test of success without a word.
- A fake keeps the client's defaults that the code relies on: `retrieve` returns vectors only with
  `with_vectors=True`, an upsert overwrites the same id, an alias resolves to its physical collection. A method that
  the client lacks is missing, not raising.
- Serving code awaits asynchronous readers: wrap a synchronous fake in `ports.AsyncReaderAdapter`.
- Endpoint tests ask for `servable_representation_gate`; tests of the gate itself install the real one.
- Tests of tools import no serving application.

## Tests must lock the claimed path

A test of a claim must fail when only the fallback works.

- Force the success path with fakes, and never assert an outcome that the fallback would also give.
- A change to an authentication header is tested both ways: sent when the key is set, absent (not empty) when it is
  not.
- **Every helper that detects or resolves a value** has these cases: the explicit value matches a served id; it
  matches none of several (keep it or refuse with a message, never fall back silently); no value and exactly one
  served id; connection refused or timed out (the documented fallback only; hash mode needs
  `allow_hash_mode=True`); HTTP 200 without JSON or without `data`, which must not raise.
- **Parsers of citations and code fences:** citations at the top without a blank line, `CITATIONS:` in capitals,
  `z/OS (3.1)` which is no excerpt number, a number out of range, fences with and without a language, a cited excerpt
  that was found but not supplied. Check the prompt that was sent, so that the case is real.
- **End to end:** `/v1/answer` fails without citations, and an identifier asked for exists in the drawn document.
- **Worker processes:** pass the error record through `pickle.dumps`.
- **Collection dimension:** missing, equal and different, for a named vector and for a single one, also with
  `--skip-ingest`.

## Tiers

Each lane, what it proves and what it needs.

| Lane | Proves | Needs |
|---|---|---|
| `qa:local` | the changed behavior, before a push | the prepared environment |
| `qa:unit`, CI `unit` | everything that needs no service | the same, with Task and Helm |
| `qa:sim` | drawn PDFs through the real ingest, a real Qdrant and the real app; only the model is a mock | Docker, BM25 weights |
| `qa:load` | what must hold under load | Docker |
| `qa:ha` | placement and loss of a peer with three Qdrant peers | Docker |
| `qa:hazards` | that planted historical faults are still caught | a committed tree |
| `airgap:dryrun`, `tests/test_airgap_*.py` | the operator's scripts and rendered objects | Helm |
| `qa:coverage` | nothing; it measures | the unit environment |

<a id="local-verification"></a>
### Local verification (`sh scripts/tools/run-task.sh qa:local`)

The fast check of a change. Without arguments it compares with `origin/main` plus uncommitted files, runs ruff and mypy
on the changed files, then the tests it selects (`scripts/local_selection.py`).

- **Selected (T1):** tests that import a changed module, that name a changed file in a string, or that the
  [context map](agent-workflow.md#context-map) lists for it.
- **All unit modules (T2)** when a shared test input, a lock or a Task file changes, or with `--t2`;
  `test_ingest_publish` runs only when it is selected.
- **Not mapped:** a changed file under `src/` or `scripts/` that no test reaches is refused until
  `-- --select tests/<file>` covers it. `qa:local -- tests/<file>[::node]` runs exactly that.
- `tests/test_local_verify.py` is always refused, because it starts `qa:local` itself: run it with pytest.
- Exit 0 passed, 1 failed or incomplete (a skip counts as incomplete), 2 refused: wrong interpreter, output inside the
  repository or in memory, pytest already running in this tree.
- Only listed variables reach the tests; `--pass-env NAME` adds one.

The receipt is `$XDG_STATE_HOME/mainframe-rag/local-verify/<run>/receipt.json`. It speaks for the selection only, and
for nothing when files are uncommitted. CI's unit lane decides.

<a id="advisory-coverage"></a>
### Advisory branch coverage (`sh scripts/tools/run-task.sh qa:coverage`, `.github/workflows/coverage.yml`)

Shows which branches of `src/rosetta` the unit tests run through. A covered branch is not a verified one, and no
percentage replaces a check: nothing gates on it.

- Reports go to `OUT`, by default `~/.local/state/mainframe-rag/coverage`, never inside the repository. The workflow
  runs nightly and keeps them as artifact `coverage-report`.
- Tests that depend on timing can fail under tracing; they are listed and do not fail the task. A selection
  (`-- tests/test_x.py`) gives low numbers by nature.
- `scripts/`, `tests/` and the other lanes are not measured. Coverage per package:

```sh
python3 -I - "$OUT/coverage.json" <<'PY'
import collections, json, sys
total = collections.defaultdict(lambda: [0, 0])
for path, entry in json.load(open(sys.argv[1]))["files"].items():
    parts = path.split("/")[2:]
    row = total[parts[0] if len(parts) > 1 else "(top level)"]
    row[0] += entry["summary"]["covered_branches"]
    row[1] += entry["summary"]["num_branches"]
for name, (covered, all_) in sorted(total.items(), key=lambda kv: kv[1][0] / max(kv[1][1], 1)):
    print(f"{name:16} {covered:6}/{all_:6}  {100 * covered / max(all_, 1):5.1f}%")
PY
```

<a id="reference-build"></a>
### Reference build (`sh scripts/build_reference.sh <site-root>/reference`, `.github/workflows/pages.yml`)

Builds the project site: the pages of `site/`, the pages made from the repository's own files (decisions, settings, HTTP
API, release notes; `scripts/site_build.py`), and the Sphinx reference, where a warning is an error.

- It fails on a missing source, a broken link, anchor or asset, and on anything loaded from another origin.
- Build into a scratch folder, with a scratch environment from
  `site-src/reference/requirements.docs.lock.txt` (`--require-hashes`). Generated pages are never committed.
- Third-party packages are mocked, so importing a module must not read an attribute of a mocked class
  (`Settings.model_fields`).

<a id="airgap-tier"></a>
### Air-gap deployment tier (`sh scripts/tools/run-task.sh airgap:dryrun`, `tests/test_airgap_*.py`)

Checks the operator's way `airgap:validate`, `airgap:load`, `airgap:deploy`, `airgap:ingest`, `airgap:smoke` at three depths.

1. **Unit tests** run the real scripts with real Helm and stand-ins for `kubectl`, `oc` and `skopeo`: refusals before
   any change, quoting of numbers and booleans, Secret references, and a failed health check.
2. **`airgap:dryrun`** renders the production templates and refuses a leftover `__PLACEHOLDER__`. CI runs it when
   packaging files change.
3. **Rehearsal:** the whole way with a real archive, on a local Kind cluster with a registry at `localhost:5000`, and on
   `main` in the lab OpenShift cluster (`airgap-rehearsal`).

<a id="simulation-tier"></a>
### Simulation tier (marker `integration`, `sh scripts/tools/run-task.sh qa:sim`)

The real ingest, a real Qdrant (the image of `images.txt`, or `QDRANT_SIM_URL`) and the real app; only the model is
`scripts/mock_vllm.py`. Plain `pytest` leaves these tests out.

- It fails without Docker, with any skipped test and with no passed test. The load and HA files run in their own lanes,
  so every `integration` test runs in exactly one.
- Images are prepared beforehand, never pulled by a test: Qdrant with `python scripts/qdrant_pin.py --prepare`, the
  nginx image of `images.txt` with `docker pull`.
- Drawn documents must differ in their **text**, not only in metadata. Do not pin the first hit among chunks of equal
  text: assert scope, presence, and the same order twice.
- A new test helper that only this lane uses belongs in `SIMULATION_TEST_INPUTS` of `scripts/review_tooling.py`, or a
  change to it does not select the lane.

<a id="load-tier"></a>
### Load tier (marker `integration`, `sh scripts/tools/run-task.sh qa:load`, `.github/workflows/load.yml`)

What must hold at any speed, against a real agent process with `LLM_STREAM=true`. Times of different machines are never
compared. It runs on pull requests that touch serving or ingest, and nightly.

- No error and no missing `Server-Timing`. JSON and stream give the same citations, all of them hits of the search. After
  the load, one search gives the same result twice.
- Every stream carries text and then exactly one `final` and no `error`. Fixed error bodies show nothing internal.
- When the model breaks off about half of the streams, each one is either complete or ends with `error`, and every broken
  one leaves one `stream_truncated` alert.
- With a mock that holds the first byte for 500 ms, the reported time to first token is at least 400 ms.
- `LOAD_SEARCH_CONCURRENCY`, `LOAD_SEARCH_DURATION_S`, `LOAD_ANSWER_CONCURRENCY`, `LOAD_ANSWER_DURATION_S`, `LOAD_STREAMS`
  and `LOAD_STREAM_WORKERS` set the load.

Its reader of chat streams serves `tests/live_agent_probes.py` too. `: keepalive` lines and the agent's progress frames are
skipped, an error frame under HTTP 200 fails with its code, any other line fails as malformed. It also counts the time
itself, because a keepalive resets the transport's timeout: without an answer chunk within the read timeout the test fails.

### Evaluation lanes

[eval.md](eval.md) owns them; three rules matter for tests.

- <a id="evaluation"></a>**Search** (`eval:retrieval`): a hit is right when its document is right. The simulation lane runs
  it on drawn pages.
- <a id="paraphrase-instrument"></a>**Paraphrases** (`eval:paraphrase`): the question must not repeat the text of the page
  (`tests/test_paraphrase.py` holds this). [Details](eval.md#paraphrase).
- <a id="answer-tier"></a>**Answers** (`eval:answers`): failures in structure gate, rates show a trend, because a model
  does not answer the same way twice. [How a row is judged](eval.md#answer-eval).

<a id="benchmarks"></a>
### Benchmarks and baselines

Rules for everything that compares a run with a recorded one. The lanes are in
[eval.md](eval.md#benchmarks) and its [layered harness](eval.md#layered-harness).

1. **One gate, one baseline file, one environment.** Never put numbers of two tools or machines into one file. A run in
   another environment is refused with its own message; it is not a regression.
2. **Record where the gate runs,** at least three times, in a pull request of its own. For `benchmarks/baseline.json` that
   is `.github/workflows/bench.yml` with `update_baseline`, never a developer's machine. GitLab has no benchmark.
3. **Refuse to score** when a baseline, pin, header or judge's label is missing or a stream is empty. Never catch an
   error and go on as if it had passed.
4. **Do not change a response body in order to measure.** Headers (`Server-Timing`) and log lines are the probes.
5. A change under `src/` for the sake of measuring is a production change: off by default, with tests of its own path.
6. A live run that is known to be red is named as debt of the release candidate; the gate stays.
7. Say in every report of the benchmark that the model was a mock.

`python scripts/qdrant_pin.py --prepare` (or `sh scripts/tools/run-task.sh artifacts:qdrant`) fetches the image first; a
measurement never pulls. `scripts/qdrant_sim.py` and `scripts/qdrant_pin.py` are the only way to start or name it.
<a id="evidence-design"></a>
## Counterexamples, evidence and consolidation

How to show that a claim holds.

- Keep an expected result that does not come from the code under test. Ask which wrong implementation would still pass,
  and test that boundary.
- Counts and digests prove only the membership that they cover: read the stored content.
- Consider missing and corrupt data, interruption, retry, readers beside writers, warm caches, going back, and
  configuration. Say in the pull request why one of them does not apply.
- Say that CI checks something only when it does.
- `scripts/review_tooling.py profile` turns the [verification minimums](live-stack.md#verification-minimums) into lanes for
  the changed paths; a path that it does not know selects everything. It waives nothing. Preview:
  `python3 scripts/review_tooling.py profile --files <changed paths> --out <file outside the repo>`.

### A. Producer-to-consumer round trips

For an identifier or a setting that travels, use the real producer and read what the real consumer received:

```text
source_rev_key(a product of several words) -> the operator's documented input
  -> the launcher and the rendered object -> parsed arguments -> the selector over an invented inventory
```

Assert the exact value and the number of arguments against an expectation written by hand, with a blank or a delimiter in
the value. A substring, valid YAML, or the changed serializer on both sides prove nothing. Pairs of limits, timeouts,
headers and envelopes between two programs stand in `tests/test_cross_process_contracts.py`. Never narrow a supported
range to the documents at hand.

### B. One action after successful cleanup

A change to a lifecycle needs a test of the next ordinary run, not only of failure and retry:

```text
publish -> forced repair -> switch -> cleanup -> the same run -> the same run again
```

Assert identity, exact membership, and that nothing was written, embedded or allocated needlessly: count, do not time. A
crash before the cleanup is a second test, not a substitute. The suites to extend:

| Suite | Holds |
|---|---|
| `test_ingest_publish.py` | every order of replacing, repairing and retiring a document, interrupted just before and after the switch |
| `test_integration_sim.py` | the same against a real Qdrant; a request in flight while the next build is published; the publisher killed after each step |
| `test_ha_cluster.py` | the operator's ingest into a cluster of three peers |

They do not show loss of power, several hosts, restore of a distributed snapshot, or the quality of a real model.

### C. Equivalent validation; explicit emission/commit boundaries

Where two paths apply one rule (buffered and streamed, synchronous and not), use one table of cases for both, with verdicts
written by hand: an error beside a field that looks like success, wrong types, and a healthy control.

Keep apart what was received, validated and emitted; built, verified and published; the identity of a source and a check of
the stored content. For a stream, assert the emitted events and the number of repeated calls through the real iterator; for
storage, read the records. A flag `complete` proves nothing.

<a id="test-admission"></a>
### D. Admitting, changing and removing tests

A test earns its place:

1. **Owner first.** Extend the test that owns the guarantee (index: the [context map](agent-workflow.md#context-map)). Add a
   test or a file only when none exists, and say so.
2. **Prove it.** Name the line it protects and show that it fails when that line is mutated. A test that survives, or names
   no line, protects nothing. Note equivalent mutants.
3. **Contract at the public boundary.** Take the cases from the owner document and assert what callers see: stable codes,
   exit codes, stored content; not message text. Every new handler, branch and error shape gets a case that reaches it.
   Inputs of a parser cover empty, several digits, wrapped (quotes, brackets, bold, links), inline, first line, no blank
   line, and other capitals.
4. **Deletion is a coverage event.** Follow [the rules](#writing-effective-tests), and cover or justify each line that loses
   its cover. Never delete or weaken a failing product test to get green; a test that forbids a behavior goes only with a
   change of the contract.
5. **No suites for test tools.** The lanes that use a mock prove it. Test one directly only when a gate's verdict depends on
   it unnoticed.
6. **Findings name the owning test to extend.**
7. **Property tests** (Hypothesis, dev profile only) sit in the parser's own suite
   with `derandomize=True, database=None`, a stated example budget and a
   justified `deadline`; a found counterexample is kept as an `@example`.
   **Generated inputs.** One test may play many generated inputs or turns
   against a model or a grammar when an independent oracle judges each and
   the test pins how many it played, so a shrink shows as a diff. This is
   not a loop over hand-listed cases, which stay one case each.
8. **Ceiling.** `tests/suite-ceiling.json` limits what the suite may cost: its
   recorded seconds, and its bytes per byte of code. A cut lowers the numbers,
   only the maintainer raises one. Every GitHub unit job also refuses more than
   40 seconds of new tests that the record does not know. To record a green run:
   `gh run download RUN -p 'evidence-unit-*' -D DIR`, then
   `python scripts/suite_ceiling.py refresh DIR`. The same file limits the
   documents: the bytes of `docs/` per 100 bytes of code, without release notes
   and dated records. A cut of documents lowers that number with
   `python scripts/suite_ceiling.py refresh`, and only the maintainer raises it.

Read-only contracts assert that nothing was written. Tests of tools use temporary trees and stand-ins for programs. An old
green run is no evidence for today's code ([review and handoff](agent-workflow.md#review-handoff)).

<a id="executable-specs"></a>
### E. Executable specs

`tests/specs/` holds models of hidden state machines, checked completely within small bounds and against traces of the real
code. Its `__init__.py` owns the rules.

- A change to a modelled machine changes its model, its Broken flags and its tests in the same pull request. What a model
  finds wrong is reported, never bent away in the model. Models and `checker.py` never import `rosetta`.
- The agents VM's four models (`tests/specs_agent_*.py`) are not unit tests: `python scripts/agent_models.py run` runs them.
  CI runs them when a change reaches them, and always without a base (main, nightly, dispatched, tag and release runs).
  `SKIPPED, not run` is no pass.
- The models of the agent's serving gate and of the disposal launcher are retired: `test_serving_gate.py`,
  `test_agent_api.py`, `test_airgap_generations_sh.py` and `test_ingest_disposal.py` hold their properties. No test tries
  every order of these steps; what stays open stands in the [serving contract](agent.md#serving-contract) and the
  [disposal launcher](deploy.md#data-disposal-launcher).

<a id="helm-coverage"></a>
## Helm deployment coverage

`tests/test_helm_chart_contracts.py` renders the charts with real Helm and compares every workload with expectations written
by hand; `tests/helpers_helm.py` holds inputs only.

- A new optional part is tested switched off (no object changes), switched on (the exact workload, its policy, its refusals),
  and along the operator's way: `test_map_values.py`, `test_airgap_operator_config.py`, `test_airgap_validate_sh.py`,
  `test_airgap_deploy_sh.py` and `test_check_pod_images.py`.
- A render test cannot show that OpenShift admits an object, or how a site's GitLab and registry behave. Say so in the pull
  request.
- Which test took over which check of the retired manifests: `git show 51abc480:docs/testing.md`, same heading.

<a id="chart-options"></a>
### Every chart option against an API server

A render test accepts an object that a server refuses, so the `kind-lifecycle-chart` lane first runs
`scripts/ci/chart_options.py admit`: every object of both releases in a strict dry run of a real server, in an empty namespace
and again over an installed release.

- `python scripts/ci/chart_options.py coverage` needs no cluster and also runs as a unit test. It fails when no option set
  reaches a branch of a template.
- After adding an optional field or template, switch it on in the first set of `scripts/ci/chart-options/` that accepts it.
  Add a set only for options that exclude each other. A volume claim keeps one size in all sets.
- Not covered: entries of a list one by one, what it prints as `NOT CHECKED`, OpenShift's own admission, and an upgrade from
  an older release.

### Critical historical hazard sensitivity

Shows that ten faults of the past would be caught again. `tests/hazards/critical.json` names each fault, the test that must
catch it and the assertion that must fail; the runner plants one after the other in a copy of the commit.

```sh
sh scripts/tools/run-task.sh qa:hazards OUT=/tmp/critical-hazards-candidate
```

- It needs committed files, the prepared environment and a new folder `OUT`, which receives the report and logs.
  `WORKERS=4` runs four pairs at a time.
- A fault counts as caught only when the unchanged copy passes and the planted one fails at the named assertion. A compile
  error, a timeout, a skip, another failing test or a process left behind does not count.
- `scripts/check_hazard_sensitivity.py --hazard ID` is for diagnosis; its report says that it is partial.
- When a fault survives, repair the test or the code in its own suite. A change to the catalogue needs the maintainer's
  [own decision](acceptance.md#catalogue-anchors).
- The catalogue names the package by its old path `src/mainframe_rag/`; the runner reads it as `src/rosetta/`.

<a id="gitlab-lanes"></a>
## GitLab lanes

The offline GitLab runs the same suites from `.gitlab-ci.yml`, with these differences.

- `test` is four shards, each in as many processes as the job has CPUs
  ([setting](runbooks/gitlab-pipeline.md#7-the-tests-take-long)). The first also checks the size of the suite, the
  third runs the agents VM's models.
- Qdrant and OpenObserve are mirrored services instead of containers. `sim` therefore leaves out `test_qdrant_auth.py` and
  `test_openwebui_proxy_nginx.py`, which need Docker.
- Skipped and expected-to-fail tests fail every lane (`scripts/check_junit_clean.py`). `load` and `agent-probes` must hold
  exactly the tests that their selection collects, and options from `PYTEST_ADDOPTS` or `PYTEST_PLUGINS` are refused.
- Merge requests and tags run every lane; a branch runs the lanes that its changed files select.
- The kit image has neither dash nor a C compiler, so the tests that need them run on GitHub only.

<a id="native-ci-execution-evidence"></a>
## Native CI execution evidence

What a GitHub run proves. [Acceptance](acceptance.md) reads its records and decides.

- Jobs test the merge of the pull request with its base, not the head alone. GitHub makes that merge from the base it last saw,
  so it can be older than `main`; acceptance refuses such a run as stale.
- Jobs run on `ubuntu-26.04` with CPython 3.14.8, the version of the product's image. `runner-canary` follows `ubuntu-latest` and
  must never become a required check.
- A lane without tests, with a skip or with an expected failure is no pass.

<a id="unit-coverage"></a>
### Required unit collection and shard union

How it is shown that the shards together ran every unit test exactly once.

- Beside the processes that run a shard, one more only collects. The record holds every node id, and acceptance requires that all
  shards saw the same collection and that their parts neither overlap nor leave a gap. No count is kept by hand.
- Only pytest, AnyIO and `tests.ci_shard` are loaded. A hook that drops, repeats or re-marks a test is refused.
- `--unit-durations` puts the slowest test first onto the lightest shard. The file decides where a test runs, never whether.
- A test that runs for four minutes ends its process; the log names it and shows every stack.
- Changing pytest's settings, `tests/conftest.py`, the shard code or the locks needs a
  [verifier decision](acceptance.md#verifier-update-decision). Another number of shards must be 2, 4 or 8, and acceptance must
  know it first.
- None of this shows that an assertion is good.
