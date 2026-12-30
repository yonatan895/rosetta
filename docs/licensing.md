# Third-party licensing and release obligations

What a release must carry for the software of others, what the maintainer has decided about it, and what is still a question
for the organisation's legal owner. **This is not legal advice and not a legal approval:** a declared licence, a list of parts
or a green check never settles whether something may be passed on.

The record is [`licenses/inventory.json`](../licenses/inventory.json): one entry for each Python package, image, tool, model
file and document set that ships, with its licence, its obligation, the decision and who took it.
[`scripts/license_inventory.py`](../scripts/license_inventory.py) compares it with the pins and writes the notices.

| You want to | Go to |
|---|---|
| Hand over a release | [What a release must satisfy](#what-a-release-must-satisfy) |
| Change a dependency, an image or a pin | [Refresh](#refresh) |
| Change or pack the dev kit | [Dev kit](#dev-kit) |
| Know what was decided, and what would undo it | [Owner decisions](#owner-decisions), [PyMuPDF](#pymupdf) |
| Prepare the talk with the legal owner | [Obligations](#obligations-by-license-class), [what the owners must decide](#what-the-owners-must-decide) |

## What is covered

- **This repository's code** is Apache-2.0. That licence does not cover the dependencies.
- **What a release hands over:** both application images with their packages and the BM25 files, the images of Qdrant,
  OpenObserve, the collector, Open WebUI and [the decompiler](#decompiler-image), the Qdrant chart, Task, the code and the
  reference documents.
- **Not handed over, so not our duty:** the platform's models (the platform team and its agreement), models that a developer
  downloads for local work (that developer), and the manuals, which never enter Git or a bundle (the corpus owner). Build
  tools and those of the public API pages do not ship and are not listed.

## What a release must satisfy

1. `python3 scripts/license_inventory.py check` passes. CI and `pack.sh` run it: a changed dependency, image, chart or notice
   without a record stops the pack before any image is pulled. With `--wheelhouse DIR` or `--site-packages DIR` it also reads
   the licences out of the real packages again.
2. `python3 scripts/license_inventory.py check --release` passes on the packed commit: no decision is open, and the
   maintainer's approval (`release_approval`) names exactly this inventory. Any later change of a dependency, pin or notice
   voids the approval. `pack.sh` does not run this, so that a draft can be built: run it at the handover and write the result
   into [the record](release-record.md#sign-off-and-handoff).
3. The bundle carries `THIRD-PARTY-NOTICES.txt`, signed with the rest: every part with its licence and status, the open
   decisions, the approval, and the licence texts that no image or archive carries itself. The licences of the Python packages
   are inside the images, those of the reference documents beside the documents.
4. Contracts, licence keys and the papers behind an approval stay in protected records. Only the outcome is published.

**To record a decision:** set the entry's `status` to `approved` or `excluded` with an `approval_ref`, and `elected` where a
licence had to be chosen. Then set `release_approval.approval_ref` and `approved_digest`: the line `Inventory scope digest` in
the file that `python3 scripts/license_inventory.py notices --output FILE` writes. Never write a decision for the owner.

## Refresh

After a change of a dependency or a pin, on a computer that has the new packages:

1. Run `python3 scripts/license_inventory.py generate --wheelhouse DIR [--site-packages DIR]` and read the difference. It
   keeps decisions and approves nothing: a new package is `UNRECORDED`, a changed licence gives a warning.
2. Ask the owner again about every changed part.
3. Run `check` again.

## Owner decisions

The maintainer (yonatan895) has decided every restricted entry; the inventory holds each decision with its date. They are the
maintainer's dispositions, not legal approvals. This is a summary: [the record](records/2026-10-02-licence-owner-decisions.md)
has the full text and counts where the two differ. `check` prints what is open as `UNRESOLVED`, and these conditions can be
broken by a later change:

| Component | Decided | Ask again when |
|---|---|---|
| PyMuPDF | AGPL-3.0, for the ingest and tools that an operator runs offline ([record](#pymupdf)) | it is modified, leaves the organisation, can be reached over a network, or the legal owner refuses |
| OpenObserve | AGPL-3.0 accepted for the unmodified upstream program, run as a service of its own ([ADR-0006](adr/0006-openobserve-traces-metrics-backend.md)) | it is modified, or an Enterprise feature is changed |
| Open WebUI, and the slim image it is built from | Its own licence: BSD-3-Clause plus a clause on branding, not an OSI-approved one ([ADR-0007](adr/0007-open-webui-docs-front-end.md)) | its name, logo, theme or styles change, or more than 100 people use it: that needs written permission or an enterprise licence |
| Java and JavaHelp in [the decompiler's image](#decompiler-image) | GPL-2.0 with the Classpath Exception, no code of either changed, with the address and digest of their sources and no offer | the version changes, one is modified, or the legal owner answers question 3 |
| UBI 9 base image | Red Hat's UBI terms, with [the list of its packages](../licenses/ubi9-python-314-minimal.rpms.txt) | a source offer is wanted |
| BM25 files | Apache-2.0, as the model card says at the pinned revision; no licence file ships with them | the revision changes |
| Qdrant and the collector | Apache-2.0, the upstream project's licence | |
| `flatbuffers`, `loguru`, `onnxruntime`, `tokenizers` | Approved. Their packages hold no licence file, so the texts are in `licenses/texts/` and in the notices | the version changes |

**What nobody has looked at:** the licences of the parts inside the images' layers, and of the libraries that a compiled
Python package brings along. The record names the licence that the project declares.

## Obligations by license class

What the licence texts ask of somebody who passes a copy on, and what the bundle has today. Whether a delivery triggers a duty
is [a decision of the owners](#what-the-owners-must-decide).

| Class | The text asks for | The bundle carries |
|---|---|---|
| Permissive (MIT, BSD, PSF and others) | The copyright notice and the licence text with each copy | Both, inside the images or in the notices |
| Apache-2.0 | A copy of the licence, the notices, the text of a `NOTICE` file, and a mark on changed files (section 4) | The licence and `NOTICE` files of the packages; those of image layers are not listed |
| MPL-2.0 (`certifi`, part of `tqdm`, the lists of domains and of trusted certificates in Java) | Tell the receiver how to get the source, promptly and at no more than cost (section 3.2) | Unmodified, with their licence; **a pointer to the source** only for the two lists in Java |
| LGPL (packages of the UBI base) | Licence text, the source or an offer, and the ability to exchange the library (sections 4 to 6) | Names, versions and licence tags; **neither texts nor source** |
| GPL (packages of the UBI base, such as `bash`) | The source with the copy, or a written offer (GPL-2.0 section 3, GPL-3.0 section 6) | The same list; **no source, no offer** |
| AGPL-3.0 (PyMuPDF, OpenObserve) | As the GPL; and a modified program that people use over a network must offer them its source (section 13) | PyMuPDF's one-line declaration; **no AGPL text and no source** |
| Terms of a company (UBI, Artifex) | What the agreement says | The name of the licence; contracts stay in protected records |

## What the owners must decide

The repository decides none of these. The numbers are those of [the
record](records/2026-10-02-licence-owner-decisions.md#what-the-owners-must-decide), which lists the options in full.

| # | Question | Who | What follows |
|---|---|---|---|
| 1 | PyMuPDF under AGPL-3.0 or the Artifex licence? | Legal owner | The maintainer chose AGPL-3.0 without waiting for the legal owner; see [the record](#pymupdf) |
| 2 | Is handing the bundle to the enterprise a distribution, and is its own use a use over a network? | Legal owner | If yes, the duties on source apply to PyMuPDF, the MPL packages and the GPL and LGPL packages of the base. If no, the notices are enough |
| 3 | Is a source offer needed for the GPL, LGPL and MPL parts? | Legal owner | Carry the sources (a larger bundle), rely on the image provider's offer (record its terms), or find no duty. No mechanism delivers source today; it would be a change of its own |
| 4 | May AGPL code run together with this project's Apache-2.0 code? | Legal owner | No change of code; it settles what the notices say |
| 5 | Is this exact inventory approved? | Maintainer with the legal owner | `release_approval`, without which `check --release` fails |
| 6 | Retired (an image that no longer ships) | | |
| 7 | Rights to hold and process the manuals | Corpus owner | Outside this inventory |
| 8 | Open WebUI's licence | Maintainer | Accepted under the conditions above. A refusal takes the image out of the bundle |

<a id="pymupdf"></a>
## PyMuPDF decision record

PyMuPDF reads the PDF files in the ingest. Its maker offers it under AGPL-3.0 **or** a paid Artifex licence; the package holds
one line that says so, and no licence text. This is a summary of [the dated
record](records/2026-10-02-licence-owner-decisions.md#pymupdf-decision-record).

- **Decided by the maintainer: AGPL-3.0**, for the ingest Job and tools that an operator runs offline from a shell
  (`text_to_pdf`, `text_check`, `approved_scripts`, `page_image_arm`). The basis: unmodified, internal, not offered to users
  over a network.
- **It is an explicit exception** to waiting for the legal owner's confirmation.
- **It is withdrawn** when the legal owner refuses, or when PyMuPDF is modified, passed on outside the organisation or can be
  reached over a network. A release then needs a new decision or the Artifex licence.
- **So no serving process may load it.** The package lies in the agent image, but the agent, the feedback service, the
  gateways and the z/OS bridge do not import it. A serving process that does, or a page renderer that can be reached over the
  network, needs a new decision first.

| Option | What it takes |
|---|---|
| A: AGPL-3.0 (chosen) | The owner confirms the duties; if asked for, the AGPL text in the notices and a source archive or a written offer that works offline |
| B: Artifex licence | Purchase by the authorised owner. Only a reference goes into the inventory, never a key or a term |
| C: another PDF library | Large: it changes the extraction rules, so every document is read again and the evaluation needs new baselines |
| D: ship without the ingest | Set the entry to `excluded`, with the reason |

The legal owner must say whether the hand-over is a distribution, whether the ingest or the agent counts as use over a
network, whether AGPL and Apache-2.0 code may be combined as shipped, and whether an existing Artifex agreement covers this.

<a id="decompiler-image"></a>
## Decompiler image

`decompiler-image.tar` stands on the UBI base of the application images, under the same record. It adds a part of Java and a part
of Ghidra as their makers publish them, and the add-on for z/Architecture, which we changed. `images/decompiler/pins.txt` names
both archives, and `images/decompiler/NOTICE` what we took, left out and changed; a change of either voids the release approval.

| Part | Licence | The text asks for | Texts, below `/opt/decompiler` |
|---|---|---|---|
| Ghidra and most of its libraries | Apache-2.0, BSD-3-Clause, MIT, zlib | The licences and notices | `ghidra/LICENSE`, `ghidra/licenses/` |
| JDOM, a library of Ghidra | A licence of its own, with the words of Saxpath | Its notice; no product with the name JDOM | `ghidra/licenses/` |
| JavaHelp, a library of Ghidra | GPL-2.0 with the Classpath Exception | The source of JavaHelp with the copy, or an offer | `ghidra/licenses/` |
| Java (Eclipse Temurin) | GPL-2.0 with the Classpath Exception; in it the lists of domains and of trusted certificates under MPL-2.0, and libraries of GCC under GPL-3.0 with their Runtime Library Exception | The source of Java with the copy, or an offer; for the lists, where their source is | `jre/legal/` |
| The add-on | Apache-2.0 | The licence, `NOTICE`, a mark on each changed file | `addon/source/` |

The exception lets a program that uses such a library keep its own licence. Ghidra's GPL programs, its pictures under LGPL and
each library that the service never asks for are not in the image. The bundle carries no source and no offer for JavaHelp and
Java: that is question 3 above. `NOTICE` names the makers' source archives with address and digest.

<a id="reference-docs"></a>
## Reference docs

The bundle's `reference-docs.tar.gz` ([what is in it](deploy.md#reference-docs)) holds documents of other projects. Each set
has an entry bound to its archive and licence files, so a new version voids the release approval.

- **What the archive does for the licences:** the documents are an unmodified part of the source, each set lies beside its
  licence and notice files, and the CC-BY-4.0 sets (Kubernetes, OpenTelemetry, Helm) name work, authors, source and licence in
  `INDEX.md` and the notices.
- **A set without a licence is refused.** That is why the manuals of Qdrant, Open WebUI and OpenObserve are not in it;
  `INDEX.md` points to their API descriptions and README files.

<a id="dev-kit"></a>
## Dev kit

The dev kit is signed and handed over on its own, so it has records and an approval of its own (`devkit` in the inventory). A
change of the shared base image voids both approvals.

**The gate.** `scripts/devkit/pack.sh` runs `python3 scripts/license_inventory.py check --kit` before it pulls anything. The
check fails when a package, RPM or tool has no record or another one than its pin, when a decision is open, or when
`devkit.approval` does not name the kit's digest. A kit that passed says `license_gate: enforced` in its `MANIFEST.txt`, and
`install.sh` refuses a kit without that line. `--license-rehearsal` and `--rehearsal` are for the CI proof only.

**When you add or change a part:**

| Part | Where its licence comes from |
|---|---|
| Python package of the dev lock | The package file: run `python3 scripts/dependency_lock.py prepare --profile dev`, then `python3 scripts/license_inventory.py generate --kit --wheelhouse DIR`. Use that folder, not installed packages, which give other fields |
| RPM (`images/devkit-packages.txt`) | The tag in the image: `rpm -qa --qf '%{NAME}-%{EPOCHNUM}:%{VERSION}-%{RELEASE}.%{ARCH}\t%{LICENSE}\n'` into a file, then add `--rpm-licenses FILE` |
| Tool | Its pin file: `license`, `license-sha256` and, for a second text, `license-also`. The committed text must match |

Then ask the owner, and set `devkit.approval.approval_ref` and `approved_digest` to the digest that the check prints. A tag
that can mean several licences (such as `BSD` or `MIT` on an RPM) stays open until the owner decides.

**Decided:** GPL packages are accepted in the kit's image, and all licences of the kit are approved as recorded. The kit
carries no source and no offer for GPL and LGPL packages: that is question 3 above.
