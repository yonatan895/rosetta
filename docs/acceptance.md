# GitHub acceptance and verifier decisions

How GitHub decides that a pull request is technically verified, and which decisions only the maintainer makes. Read it
when a task reaches one of these steps; the way of a review stands in the
[review protocol](agent-workflow.md#review-handoff).

## Who decides what

- The maintainer `yonatan895` marks pull requests ready, reviews and merges them. "Ready" means that a review was asked
  for, not that CI passed.
- Agents post findings and evidence as comments. They never submit a formal review, mark ready, merge, or start or rerun
  the decision workflow below. Shared credentials cannot tell an agent from the maintainer, so this is a rule, not a
  technical barrier.
- The check `current-candidate-acceptance` reports technical evidence. Green is no permission to merge. Review comments
  and model-made review files neither pass nor block it.

## Native evidence

What counts as proof that a lane ran on this candidate; `scripts/acceptance.py` reads it.

- **Receipts.** Every lane runs through `scripts/ci_evidence.py`, which records candidate, base, commands and test results.
  No tests, a skip or an expected failure is no pass. After "re-run failed jobs" the latest attempt of each job counts.
- **This candidate only.** Runs count when they tested the present head merged with the present `main`
  ([merge](testing.md#native-ci-execution-evidence)). GitHub may rebuild that merge under another id: it is accepted when
  its tree is identical.
- **`main` judges.** The code of `main` chooses the lanes, holds the complete hazard catalogue, and compares the
  candidate's verifier files with its own. It reads the candidate as data and never runs it. A candidate cannot approve
  its own verifier.
- `unit_tests` needs [every shard](testing.md#unit-coverage) and a successful job `agent-models`, which leaves no receipt.
- `agent_probes` needs each of the five named tests of `tests/live_agent_probes.py` once. Their model is a stand-in:
  they show transport and refusal, not quality.
- `gate_l1` and `eval_retrieval` share one run of `scripts/gate_l1.py`, in hash mode on drawn pages. No lane measures search
  with real models: say so in a pull request that changes it.

Ask for the result yourself, from a checkout of `main` (exit 0 only when everything holds):

```bash
python -m scripts.acceptance --repository OWNER/REPO --pr NUMBER
```

| The check says | Meaning | What helps |
|---|---|---|
| in progress | a run of this candidate is queued or running | wait |
| failed, with the lanes | a lane is missing, failed, was skipped, or its receipt is not valid | repair, run again |
| `candidate_base_not_current` | `main` moved | update the branch |
| `verifier_update_requires_maintainer_decision` | a verifier file differs from `main` | [the decision](#verifier-update-decision) |
| `hazard_catalogue_requires_maintainer_decision` | texts to replace in the hazard catalogue changed | [its own decision](#catalogue-anchors) |
| `verifier_policy_change_not_supported` | something else in the catalogue changed | take it out: no decision covers it |
| `github_list_window_exceeded` | GitHub cut a list at 1,000 runs | it is no fault of the verifier files |
| `acceptance_evidence_unavailable_or_changed` | the evidence moved or could not be read | the next evaluation |

It is evaluated after every push, at the start and end of each lane, after a push to `main` and every 15 minutes
(`.github/workflows/acceptance.yml`). It is no lock: something can still change between the last reading and a merge.

<a id="verifier-update-decision"></a>
## Approving verifier implementation updates

Needed when a pull request changes a file that produces or judges evidence: the workflows of the lanes, `Taskfile.yml` and
`taskfiles/`, the task wrapper and its pin, `scripts/review_tooling.py`, `scripts/ci_evidence.py`, the hazard runner, and the
settings, shard code and locks of the unit tests (`verification_inputs` in `scripts/acceptance.py`).

After reading the changes, **only the maintainer** does one of these:

- **Comment on the pull request:** `/verifier approve <head-sha>`, with at least 7 characters of the head that was read.
  `/verifier revoke` withdraws. A reply names the recorded commit or says that nothing was recorded.
- **Actions → Verifier update decision → Run workflow** on `main`: the number of the pull request, kind `implementation`,
  `approve` or `revoke`.

What the decision means:

- It trusts exactly these bytes on this head and base. A push, a moved base or another verifier byte ends it, and so does
  editing or deleting the comment.
- The newest decision counts. While it is pending, failed, cancelled or a revocation, no older one applies.
- A decision through Actions is void when anything about the pull request, even its text, changed between the click and the
  run that records it: run it again.
- It replaces no test. Which lanes are required follows `main` until the change is merged, so a candidate cannot drop a lane
  for itself.
- It works only for branches of this repository, not for forks.

**A new number of unit shards** takes two pull requests: first `unit_producers` in `scripts/acceptance_evidence.py` learns the
layout, then the matrix in `ci.yml` changes, with a decision of its own.

<a id="catalogue-anchors"></a>
## Approving catalogue anchors

Needed when code moved and a fault in `tests/hazards/critical.json` no longer finds the text that it replaces.

- Only the strings `before` and `after` may change. Targets, tests, assertions, counts, order and membership stay.
- The maintainer comments `/verifier approve <head-sha> catalogue-anchors`, or chooses the kind `catalogue-anchors` in the
  workflow. A pull request that also changes verifier files needs both decisions.
- New reading code comes first: merge it with an unchanged catalogue, update the other pull requests, then decide about the
  new texts.

## Making the check binding

A check written with the ordinary Actions token is advisory, because another workflow can write one of the same name. This
repository uses a GitHub App of its own ([proof of 2026-09-25](records/2026-09-25-m0-enforcement-proof.md)). For another
repository the maintainer does this once:

1. Install an App for this repository only, with read access to Actions, contents and pull requests and write access to
   checks. Create the environment `acceptance-publisher`, limited to `main`, with the secret `ACCEPTANCE_APP_PRIVATE_KEY`. Set
   `ACCEPTANCE_APP_CLIENT_ID`, then the variable `ACCEPTANCE_APP_ENABLED=true`.
2. Require `current-candidate-acceptance` from that App, and set the rules for current branches and open conversations.
3. Before you call it binding, try merges that must be refused: missing evidence, old evidence, and a check of the same name
   from another source.

Keep the App's key away from workflows that run a candidate. GitLab verifies on its own: nothing here says anything about it.

## Triage a recurring baseline/environment failure once

A test that also fails on the base gets one diagnosis, not a shrug in every review.

- Record command, interpreter, locks, configuration, the candidate's result and a run of the base. Reuse the record only
  while environment and code are the same.
- Open one follow-up for its owner. It is no new defect of the pull request, and no pass either: ask for a decision where
  the test is required.
- No blanket skip, expected failure, wider ignore or extra package. Never write credentials, private paths or manual text
  into the record.
