# Owner decisions on licences and the PyMuPDF decision record, 2026-10-02

The owner decisions, the open questions and the PyMuPDF decision record as they stood in [the licensing document](../licensing.md)
until 2026-12-25, word for word. That document holds a summary; where the two differ, this record and
`licenses/inventory.json` count.

## Owner decisions

Recorded by the maintainer (owner of record: yonatan895).
Each entry in `licenses/inventory.json` carries `status`, an opaque `approval_ref`
and a `decision` object (`owner`, `date`, `disposition`, plus item-specific fields);
`decision` does not move the scope digest. The maintainer is not the qualified legal
owner: these are maintainer dispositions, not legal approvals.

| Component | Recorded state |
|---|---|
| `pymupdf` 1.28.2 | `elected: AGPL-3.0-only`, scoped to ingest and operator-run offline tools (`decision.scope`). `approved` by the maintainer's owner decision, an **explicit exception** to waiting for qualified legal confirmation: unmodified, internal, not offered to users over a network. **Withdrawn** (back to `pending-owner-decision`) if legal confirmation is refused, or the use changes (modification, distribution outside the organisation, network exposure of pymupdf itself); the release then needs a new decision or the Artifex commercial licence. Not a legal approval; the AGPL obligations below stand. |
| `flatbuffers`, `loguru`, `onnxruntime`, `tokenizers` | `approved`. Upstream license texts (locked version's tag, source URLs in the inventory) are in `licenses/texts/` and rendered into `THIRD-PARTY-NOTICES.txt`. |
| Qdrant image | `approved` on the upstream Apache-2.0 license. Layer contents are not inventoried. |
| OpenObserve OSS v1.2.0 image | `approved` (ADR-0006): AGPL-3.0 (`network-copyleft`) accepted for the unmodified upstream binary run as a separate service; it is transferred unchanged with the source reference upstream v1.2.0, and any modification or Enterprise-feature change needs a new decision. Layer contents are not inventoried. |
| otelcol-contrib 0.160.0 image | `approved` on the upstream Apache-2.0 license; NOTICE content of image layers is not enumerated. |
| UBI 9 base image | `approved` on the UBI EULA after RPM-list extraction: 116 packages (name, version, license tag) from the rpmdb of the pinned digest in `licenses/ubi9-python-314-minimal.rpms.txt` (hash-bound, rendered into the notices). License tags are declared RPM metadata; any source offer would be a separately approved packaging change. |
| Open WebUI images (optional docs front end, ADR-0007) | Recorded as a maintainer disposition (ADR-0007 L1), status `approved` (ADR-0007 and ADR-0008 accepted). `LicenseRef-Open-WebUI-License`: BSD-3-Clause terms plus a branding clause, not OSI-approved (v0.6.6 and later), so the checker classes it `proprietary`. Conditions kept in the record: branding unmodified (no custom name, logo, theme or injected CSS) and at most 100 users; any change needs a new decision. Two records: the derived image (`rosetta-openwebui`, the bundle member; the factory adds only an ownership/permission layer) and its upstream slim build base (`open-webui/open-webui`, provenance like the UBI line, shipped only as the derived image's base layers). The upstream base is pinned to the v0.13.4-slim index `sha256:0c4439e7…` (upstream LICENSE sha256 `5f1bd74c…c232`); the derived image is pinned to its registry manifest digest, to which the record is bound, `sha256:43a12b28e82d…` (the v0.13.4 build); pack skips the member while a pin reads `sha256:PENDING`. The maintainer owns patching: monthly agent-prepared upstream imports, each a dedicated pin-bump PR (ADR-0007 P1). |
| BM25 weights (`Qdrant/bm25`, rev `22b8d2af71a7`) | `approved`: the Hugging Face model card at that revision declares `license: apache-2.0` (`https://huggingface.co/api/models/Qdrant/bm25/revision/22b8d2af71a76161e18dd432d2cee0eefa66e412`, checked 2026-10-23). Re-check if the revision changes. |
| Corpus rights | Out of scope here by design; recorded as an excluded boundary. |

`python3 scripts/license_inventory.py check` prints open items as `UNRESOLVED` on every
run so they stay visible; `check --release` fails while any remain.

## What the owners must decide

These are legal or maintainer calls. Nothing here is decided by the repository.

| # | Decision | Who | Options | What each implies for the bundle |
|---|---|---|---|---|
| 1 | PyMuPDF: AGPL-3.0 or Artifex commercial (see the record below) | Qualified legal owner; maintainer recorded A, scoped to ingest and operator-run offline tools, as an owner decision (legal confirmation waived as an explicit exception; withdrawal conditions in the record below) | A: AGPL. B: commercial. C: replace the parser. D: exclude the ingest path. | A: add the AGPL-3.0 text to the notices, and a source mechanism that works offline (a hash-pinned source archive of the exact PyMuPDF and MuPDF version in the bundle, or a written offer the enterprise accepts); the owner decides which means and whether the project's own code is covered. B: no AGPL text or source; record an approval reference, change `elected`, no contract or key in git. C and D: separate approved issues. |
| 2 | Does transferring the images or bundle to the enterprise count as distribution or conveying, and does the enterprise's own operation count as network use? | Qualified legal owner | Internal use only, conveyed to a separate legal entity, or something else | If conveying: source duties of the table apply to PyMuPDF, MPL wheels and the GPL/LGPL base-layer RPMs. If not: notices only. |
| 3 | Source offer for base-layer GPL/LGPL RPMs and MPL-2.0 wheels | Qualified legal owner; packaging is a separate approved change | Carry sources or an offer; rely on the base image provider's offer; conclude no duty | Carrying sources makes the bundle larger and adds hashed members to `SHA256SUMS`; relying on a provider needs that provider's terms recorded. |
| 4 | Combination with Apache-2.0 project code | Qualified legal owner | Accept the combination under the elected license; keep ingest as a separate program boundary | No code change; the answer only sets what the notices and any offer say. |
| 5 | Final release approval for this exact inventory | Maintainer with the legal owner | Record `release_approval` with `approved_digest` | `check --release` stays failing until decisions 1 to 3 are recorded; any later change to a dependency, pin or notice voids the approval. |
| 6 | Retired 2026-12-03 (ADR-0018): the oauth-proxy image left the bundle | none | none | None. |
| 7 | Corpus rights | Corpus owner | Out of scope of this inventory | None; the corpus never enters a bundle. |
| 8 | Open WebUI License (branding clause, non-OSI) for the optional front end | Maintainer (ADR-0007 L1) | Accept for the unmodified-branding, at most 100 users pilot (recorded), or refuse | Refusing is an ADR-0007 no-go: the image leaves the bundle and `openwebui.enabled` stays false. Changing branding or exceeding 100 users needs written permission or an enterprise licence and a new decision. |

## PyMuPDF decision record

Status: **election recorded and approved as an owner decision, an explicit exception to legal confirmation.** The repository does not choose, purchase,
replace or relicense anything. This section lays out facts and options.

Observed facts (source inspection and package metadata, 2 October 2026):

- `pymupdf==1.28.2` is a runtime dependency (`pyproject.toml`, `requirements.lock.txt`),
  a native wheel installed in both application images.
- Its METADATA states "Dual Licensed - GNU AFFERO GPL 3.0 or Artifex Commercial
  License". The wheel's only license file is that one line; it contains no AGPL or
  commercial text and does not say AGPL "only" or "or later". Artifex's own terms
  were not fetched (no network) and are the authority to read.
- Import sites (re-inspected 28 November 2026): the ingest path
  (`rosetta/ingest/ibm_pdf.py`, `ingest/run_ingest.py`), two scripts
  (`scripts/gate_l1.py`, `scripts/make_synthetic_pdf.py`) and four operator-run
  offline tools: `rosetta/tools/text_to_pdf.py`,
  `rosetta/tools/text_check.py` (added 9 December 2026: it opens no PDF
  and loads PyMuPDF only through `ingest/ibm_pdf.py`, whose document record and
  sanitiser the text-document reader shares), `rosetta/tools/approved_scripts.py`
  (added 25 December 2026, the same way) and
  `rosetta/eval/page_image_arm.py`. That last module imports PyMuPDF only
  inside its `_pymupdf` helper, which two functions call: `render_page_png`
  (page rendering) and `renderer_available`, an importability check that runs
  before a run's first model call. Nothing else in the module uses PyMuPDF.
- Serving processes (28 November 2026): the long-running serving processes
  the chart starts from the agent image (the agent app `rosetta.agent.app`,
  including the Open WebUI-facing routes; the feedback service; the
  team-tool gateways), the MCP adapters, and the operator CLI and feedback
  export/report/purge tools do not import PyMuPDF when their entry module loads.
  `tests/test_answer_core.py` checks this in a fresh interpreter for every serving
  entry module. It also requires every launch target the repository names to be
  classified as serving or as ingest/offline. Statically, it pins the three
  function-level PyMuPDF import paths and the ingest-only functions that can reach
  them, apart from imports and calls resolved by `getattr` or string. The agent
  image still contains the PyMuPDF wheel and the ingest and operator-run offline
  tools that load it; running those is within the elected scope (ingest and
  operator-run offline tools).
- The project itself is Apache-2.0; the repository records no election and no
  commercial grant.

Questions only the owner can answer: does transferring the images or bundle to the
enterprise count as distribution; is the ingest job, the agent, or both a
network-facing use that the chosen license reaches; does the chosen license permit
combining PyMuPDF with Apache-2.0 code as shipped; and does an existing Artifex
agreement already cover this use.

| Option | What it involves | Cost to this repository |
|---|---|---|
| A. Rely on AGPL-3.0 | Owner confirms obligations (notices, corresponding-source availability, network-use clause, combined-work terms) for the real deployment and records the election. | Notices in the bundle (done for the declared text, see below); any source-offer mechanism the owner requires. |
| B. Artifex commercial license | Procurement and coverage check by the authorized owner. Contract and keys stay in protected records. | Record only an approval reference; no keys or terms in git. |
| C. Replace the parser | A different PDF library or a separately authorized rewrite. | Large: ingest parsing is extraction-rule code (`extraction_rules_version` change, forced re-ingest, golden/holdout re-baselining); needs its own approved issue. |
| D. Exclude or scope | Do not ship the ingest image/path to this enterprise, or ship only where the owner decides no distribution occurs. | Release scoping change; `status: excluded` with the reason. |

**Owner decision: A, scoped to ingest and operator-run offline tools.** The election
is recorded (`elected: AGPL-3.0-only`, `decision.scope`). The maintainer approved it
as an **explicit exception** to waiting for the qualified legal owner's confirmation
(`decision.legal_confirmation: waived-by-owner-decision`).
`decision.legal_confirmation` is required on every entry with an `elected` choice and must
be one of `pending`, `confirmed` or `waived-by-owner-decision`; any other value, or a
missing key, fails `check`. `check --release` refuses any entry whose value is
`pending`. The disposition is **withdrawn** and the item returns to pending if legal
confirmation is refused, or the use changes (modification, distribution outside the
organisation, network exposure of pymupdf itself); the release then needs a new
decision or option B. Not a legal approval.

The scope covers the ingest Job and tools an operator runs offline from a shell
(`tools/text_to_pdf.py`, `eval/page_image_arm.py`); the basis is unmodified,
internal use, not offered to users over a network. `tools/text_check.py` is
such a tool too: it opens no PDF, and loads PyMuPDF only because the
text-document reader shares `ingest/ibm_pdf.py`'s document record and
sanitiser. Its `stored` check is run by an operator as its own process (in the
agent pod, for the read-only key), never by the serving process. A serving process
that imports PyMuPDF, or a network-reachable renderer, is outside this scope and
needs a new decision (`decision.scope` in the inventory).
