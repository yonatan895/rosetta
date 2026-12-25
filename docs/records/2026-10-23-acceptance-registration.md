# Registration record for acceptance, 2026-10-23

The criteria and the record as they stood in [the evaluation guide](../eval.md) until 2026-12-25, word for word. The record binds;
the guide holds a summary.

## Proposed criteria

Profile: only `production` (the actual platform reasoning/embed/rerank models and
the selected frozen corpus) can certify. A local stand-in run (for example the
8 GB gemma/Qwen3-Embedding profile) exercises the mechanics and reports
per-criterion results but is `non-certifying`.

| Stage | Statistic | Criteria (all must pass) |
|---|---|---|
| `pilot` (30 cases: 24 answerable, 6 abstain; 1 repeat; **no statistical claim**, a small screen) | point estimate | P1 useful+supported+traceable >= 20/24; P2 abstain pass 6/6; P3 zero fabricated instructions; P4 zero critical failures; P5 false refusals <= 10%; coverage >= 3 answer cases in each of `message_id`, `version`, `syntax`, `table`, `diagnostic` |
| `release` (n >= 100 answerable, 40 abstain per the abstain composition below; the criteria file still reads 30 until registration; 3 repeats at production temperature) | descriptive Wilson quantities; inferential unit awaits owner decision | R1 answer pass lower quantity >= 0.80; R2 abstain pass lower quantity >= 0.85; R3 zero fabrications and R4 zero critical failures in any repeat; R5 completion >= 0.95; R6 false-refusal upper quantity <= 0.10; R7 evidence supplied intact >= 0.90; R8 repeat flip rate <= 0.10; per-class answer floors with >= 10 cases (`message_id`, `doc_number` 0.90; `syntax`, `diagnostic`, `version`, `table`, `comparative` 0.75) |

Repeats do not add independent cases: the Wilson bound uses the case count as
`n` and the mean pass fraction across repeats as the rate. Fractional successes
are descriptive quantities, not established binomial confidence bounds for
repeated-case mean performance. Unless the stage registers `case_reduction: "majority"` (see the 2026-10-23
statistical-method entry below), a requested statistical claim for these means
keeps the result non-certifying (`statistical_claim=false`, original request
reported separately). The maintainer must select and register a statistical
unit/method in the dedicated criteria decision; the scorer does not invent a
binary reduction or change thresholds. A single-repeat binary case remains
eligible for the existing Wilson calculation.

## Registration record

Maintainer decisions of yonatan895; they bind this section. This record
precedes any scored run. Dated; amend by a new dated record, not in place.

- **Criteria registered as proposed.** The pilot and release criteria in
  the table above, with the thresholds in `evals/acceptance-criteria.json`,
  are accepted unchanged, with two amendments: the abstain count and the
  profile binding (both below). Nothing else is invented or tuned. Open numbers: the
  statistical unit/method for repeated-case means (see "Proposed criteria")
  remains unselected, so a release-stage statistical claim stays
  non-certifying until the maintainer registers it.
- **Build path.** Run the 30-case pilot first as the go/no-go for the
  authoring spend, then grow to a release set of about 130 rows (100 answer
  plus 40 abstain). A fresh-manual split is deferred unless the pilot
  shows the corpus is too narrow. Reusing the exposed holdout is rejected.
- **Roles.** Adjudicator: yonatan895. Author: **not yet named**; must be
  a different person (the validator rejects author equal to adjudicator). The
  set cannot be built until the author is named.
- **Roles amended, 2026-10-23 (yonatan895).** Supersedes the Roles line above
  (kept as the dated original). Author: **yonatan895**, also the adjudicator;
  the "different person" condition is dropped. Independence means: the release set is separate from
  development, and **agents never author, read, score against or tune on it**
  (the rule of the frozen holdout); only its denominators and ids are
  published. The second-person check is replaced by the written authoring
  checklist and by adjudication in a separate pass after authoring, not while
  writing (enforced as `adjudicated_at` later than `authored_at`). The
  "adjudicated by a second person" clause in the frozen-holdout independence paragraph below is
  superseded accordingly.
- **Statistical method, 2026-10-23 (yonatan895).** For the registered
  absolute bars R1, R2 and R6 (the Wilson-bounded rates), each case is reduced to
  pass/fail by majority over its repeats (at least 2 of 3; the stage field
  `case_reduction: "majority"` requires an odd repeat count, so there are no ties),
  and the existing Wilson bound then runs with n = number of cases. This
  supersedes the "unit unselected" and "descriptive" wording above for those
  criteria; the other release criteria (R3-R5, R7, R8, per-class floors) keep
  their stated statistic over all repeat slots. A deterministic percentile
  cluster bootstrap over per-case means (seed 367, 10000 resamples)
  is reported in the report's `sensitivity` list and **never gates**. A paired
  comparison is reserved for model-change comparisons and is not
  implemented. The criteria file carries `case_reduction` for the release stage
  but stays `proposed` with abstain `min_n` 30 until registration.
- **Abstain composition.** 40 abstain rows in the release set (pilot
  keeps 6), so one miss is tolerable: R2 (Wilson lower >= 0.85) at n=30 needs
  30/30, at n=40 it tolerates one miss. Mix of `insufficient_evidence` and
  `wrong_premise` is the author's, declared in the manifest before scoring.
  The release answer count stays at least 100.
- **Model-profile binding.** The criteria certify one named `production`
  profile: reasoning model and effort, embed and rerank model, corpus
  collection/revision, image and git SHA (the run record fields above). A change
  to any of them, notably the reasoning model, invalidates the verdict and
  requires a re-run of the release stage against the new profile.
- **Feedback rows excluded.** Rows derived from user feedback never
  enter the release set or the pilot; they have seen system output.
- **Independence from the frozen holdout.** The
  [contamination audit](2026-10-21-holdout-contamination-audit.md) found that
  71 of the 76 frozen holdout rows informed shipped choices, so the holdout is
  a regression ruler only and cannot be the independent instrument. This set is
  independent of it because it is authored outside the tuning loop by a person
  who has not seen system outputs, adjudicated by a second person, held outside
  git behind the `VENUE=rc` pin, refused by every golden reader, and checked
  for query overlap against the dev golden, paraphrase and holdout sets.

- **Machine file not yet flipped.** `evals/acceptance-criteria.json` keeps
  `status: proposed` (and release abstain `min_n` 30); every result
  stays non-certifying until the maintainer sets `registered`,
  `registered_by`/`registered_at` and the 40-row abstain `min_n` with the set
  binding, before the first scored run.
