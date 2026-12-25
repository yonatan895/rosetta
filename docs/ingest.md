# Ingest pipeline reference

Owner: this file. Design overview: `docs/architecture.md` §4.1. Runbook:
`docs/install_and_ops.md` §3.10 (collections) and §4.5 (air-gap ingest Job).
Tests: `docs/testing.md` (hermetic, claimed-path, IPC rules).

> One fact, one owner — this file owns ingest internals. Do not duplicate
> `architecture.md` (design), `install_and_ops.md` (procedure), or code
> comments (rationale lives here only when no other doc owns it).
> Code is named by module and function, never by line number.

Pipeline shape: `walk` → `parse_pdf` (+ `sanitize`) → `strip_chrome` →
`make_chunks` (+ `classify`, message/member extraction) → `embed_batch`
(+ optional contexts) → `upsert_chunks`. Orchestrated by `run_ingest.py` in
two stages: spawn-pool parse+embed, then thread-pool check-delete-upsert,
with an inventory file for resume. A text document takes `text_document` in
place of `parse_pdf` and `strip_chrome` and joins the same pipeline at
`make_chunks` (§2, Text documents).

---

## 1. Discovery and vendor inference (`walk.py`)

`walk_documents(root, text_suffixes)` returns a deterministically **sorted**
list of documents; `--limit` truncates that order, so limited dry runs plan a
stable prefix, not a sample (a real run is a publication of the whole corpus
and refuses `--limit`). `walk_pdfs(root)` is the same walk with no text
suffix, path for path.

- `suffix.lower() == ".pdf"` is always kept; `.pdx`/`.idx` catalogs are
  ignored by omission.
- **Text documents** are kept by suffix when the run asks for them:
  `.md` (Markdown) while `ingest_text_md_enabled` is true, the default, and
  `.txt` (plain text) while `ingest_text_txt_enabled` is true (default
  false). One spelling each: `.markdown`, `.rst`, `.docx` and every other
  suffix are not documents. The two suffixes are the two readers §2 has: one
  whose headings are structure and one in which no line is. `.txt` is off by
  default because corpus folders hold `.txt` files that are not documents
  (transfer logs, read-me files), and every walked file must ingest or the
  run fails. The files are UTF-8 only. `corpus_scan.text_suffixes` turns the
  two settings into suffixes for the plan, the publication prewalk and the
  readability probe alike. Turning a switch off does not retire the documents
  it stops walking: they are then missing from the walk, and publication
  refuses until they are retired (§9).
- <a id="files-left-out"></a>**Files left out.** Files the walk passes over because of
  their suffix are counted in one info line per walk, in the plan (a dry run's too) and in the
  readability probe: `{"action": "files_left_out", "files": 4, "suffixes": {".docx": 3,
  ".html": 1}, "names": [...]}`. It shows the ten most frequent suffixes (`(none)`: no
  suffix, `(other)`: not a plain one, `(more)`: the rest) and up to five paths, one of each suffix
  first, a path over 100 characters by its end. No line means that nothing was left
  out. Hidden files, the skipped folders below and `access-labels.conf` are not
  counted. The line changes neither the exit code nor what is stored
  (`corpus_scan.py`, not a rule module).
- Member libraries and Word documents are converted outside ingest
  ([adding documents](install_and_ops.md#adding-documents)).
- Any path component starting with `.`, plus `__MACOSX` and `lost+found` at
  any depth **below `root`**, is skipped. Dot-directories above
  the corpus root never exclude the corpus itself.
- `VENDOR_MARKERS` is a substring table checked **first-match in dict order**:
  `broadcom`, `ca-`, `/ca/` → Broadcom; `bmc` → BMC; `precisely`; `ibm`;
  `red-hat`, `redhat`. Order matters: a path containing both `ca-` and `ibm`
  reports Broadcom. `bmc`/`ca-` can false-positive on unrelated names —
  known limitation, reason unknown.
- `detect_vendor(path, root)` searches only the path **below the corpus
  root**, prefixed with `/` so `/ca/` matches a top-level directory; with no
  root, only the file name. It lowercases, normalizes `\` → `/`, and defaults
  to `"unknown"` (also for a path outside the root). The mount's own name
  never decides a vendor, so moving the corpus keeps every source revision.
- `infer_from_path` requires the layout `root/vendor/product/version/<file>`
  (exactly 4 path parts after resolving against the root); anything else —
  deeper trees, shallower paths and unresolvable paths — yields
  `("unknown", "unknown", "")`. Deeper trees used to count too, which read
  an IBM kit's folder names as product and version. Note
  the empty-string (not `None`) version.

**Corpus confinement.** `walk_pdfs` is the corpus
definition but does not check where a path leads or whether a subtree could be
listed, so the planner (`corpus_scan.py`, called from `_plan` and the
publication prewalk; `walk.py` is unchanged) enforces three rules:

- A file symlink whose target resolves outside the corpus root is refused with
  `OutOfRootLinkError` (code `corpus_symlink_outside_root`) before any parse,
  storage or inventory write. A symlink resolving inside the root is walked.
- A **symlinked directory is never traversed**, in-root or out: its PDFs are
  not part of the corpus. The skip is logged as `symlinked_dir_skipped`.
- A directory that cannot be listed (or a PDF name that cannot be stat'ed
  because its directory has no search permission) makes the walk partial and
  fails closed with `UnreadableSubtreeError` (code `corpus_subtree_unreadable`);
  no alias can be published over it.
- An unreadable file (open/read `OSError`) stops a publish run before staging:
  the run logs one fixed `error` line per such file (`path`, `error_type`
  `UnreadableFile`) and exits nonzero, and writes nothing: no inventory record,
  publish state, staging collection or embedding request. A build of the readable
  part could never publish, and its recorded inputs would refuse the run after the
  file is fixed; an inventory record would supersede a published file's approved
  record. Make the file readable, or remove it (with `--retire-doc` when it was
  published), and run again (§9). A dry run writes a fixed `error` inventory record
  per such file (fixed message, empty sha), still plans the readable files and exits
  nonzero. A file that turns unreadable after the publish scan gets the same record
  in planning, and that run continues and does not publish, as for any other failed
  document.
- **Parse-time re-check (TOCTOU).** The scan confines a path once. The worker
  re-checks that it still resolves inside the corpus root, then copies the file
  once into a private 0700 directory, hashing the same bytes while copying
  (an in-root symlink keeps its lexical path as a link to the copy, so layout,
  stem and vendor-marker labels derive exactly as from the live path). The
  parser and the page-text read use only that copy, and only if its sha256
  equals the walk digest; otherwise the record is a fixed `error`
  (`WalkedFileMovedError`, `WalkedFileChangedError`). The inventory keeps the
  original path.
- **Private copy location.** Each call makes its `rosetta-parse-*`
  directory (0700) under `ingest_parse_tmp_dir` (`INGEST_PARSE_TMP_DIR`),
  created 0700 if missing; empty (the default) means the default temp dir, so
  local and CLI runs need no setting. The ingest Job sets `/work/parse-tmp`,
  on the sized `ingest-work` volume, not node ephemeral `/tmp`. The directory
  is removed in the worker's `finally` on every path. Any `OSError` on the
  scratch side (making the directory, opening or writing the copy: scratch
  full, I/O error) is that
  document's `error` record: `error_type` `ParseScratchError`, fixed message
  `parse_scratch_failed: ...` (no errno text or path); other documents
  continue and the run exits non-zero. A failure reading the source keeps
  its own type (e.g. `PermissionError`). A killed run or worker (SIGKILL,
  OOM) leaves its copies there, and the ingest Job's volume outlives the pod. The next
  run that uses the directory removes them before it parses (`parse_leftovers_removed` with
  their number in the log), unless another run is alive: each run holds a lock on the directory.
  Until then they are private copies of manuals on `ingest-work`. In the default temp
  dir nothing is removed.
- **Residual:** hardlinks to files outside the root have no path to detect
  and are out of scope; only symlinks are confined.

Contract tests: `tests/test_generic_pdf.py` (`detect_vendor`,
`infer_from_path`), `tests/test_parser_ibm_shape.py` (walker filtering),
`tests/test_ingest_revisions.py` (one source revision on both ingest paths
and under any mount name).

## 2. Parsing and metadata (`ibm_pdf.py`)

PyMuPDF is the only parser. `parse_pdf` returns a frozen, slots `ParsedDoc`.

`doc_id` precedence:
1. `FILENAME_DOCNO_RE` on `stem.upper()` — the filename wins.
2. The number the cover states: the only `DOCNO_RE` number on the first page,
   on a line of its own. One without an edition (`SC99-0002`) takes the full form
   of the same number when the first 4 pages give it.
3. Without one (no number there, several, or one inside a sentence), the
   most frequent `DOCNO_RE` match in the first 4 pages (or fewer for short
   docs).
4. Fallback: `path.stem`.

Rule 2 is there because an edition notice names the edition it replaces: by
frequency alone the older number, equal in count and lower in sort order,
won, and the manual was cited under it. Two files whose covers state one
number are refused while the run is planned, before any document is parsed
or embedded, with both file names
([collisions](#identity-contract-and-proof-boundaries)); `--dry-run`
plans the same way and writes nothing.

- `FILENAME_DOCNO_RE` is anchored with a trailing guard and is deliberately
  **not** `regexes.DOCNO_RE`: sharing the pattern would churn UUID5 point
  ids.
- `_doc_id_from_pages` breaks equal-count ties with `max` over the
  **sorted** set of matches. The sort is load-bearing: `PYTHONHASHSEED`
  differs per spawn worker, so an unsorted tie-break flips `doc_id` between
  runs (found on a real z/OS corpus — DCF books carry several form numbers
  with equal counts). Never "clean up" the sort.
- Product/version and title scan the first pages only (4 for product/version,
  first 10 lines for title); `z/OS` normalizes via `lower().replace("/","")`;
  a generic version returns `(None, "X.Y")`; title prefers the PDF metadata
  title, then the first non-identifier line of the first 10 lines, then
  `doc_id`, then `"Untitled"`.
- <a id="document-release"></a>**Release and edition.** The version read from
  the text is the first the first 4 pages name, often that of a required
  product. It stays the label that the embedded header and `source_rev`
  hold, so correcting a release moves no vector and no point id; what
  is stored as `version` for readers and filters is `extract_release`.
  `V2R5`, `Version 2 Release 5` and `2.5` are one release. The pointed form is easily a
  section, a date or another product's level, so it counts only after `Version` or `Release`, beside the
  product (`z/OS 3.1`, `3.1 of z/OS`, not `requires z/OS 2.4` or `2.4 or later`), or as the cover's one line that is only such a
  number.
  It takes a release only when two of three places state it (the edition
  notice, "This edition applies to ...", the cover and the metadata title),
  none states another as often, the cover does not state a different one, and,
  when the product was read from the text too, the pages state it as a release
  of that product. Otherwise the document has none: a wrong release is worse than
  none. A version from the command line or the folder layout is stored as it is
  and the text is not asked. `edition` is the one line of the first 4 pages
  that is an edition and nothing else ("Ninth edition (July 2013)"), as printed.
  A document that states none of this is ingested as before.
- Final precedence for product/version/title:
  CLI > path layout (when not `unknown`/`""`) > text detection >
  `unknown`/`None`. Vendor: CLI > `detect_vendor` below the corpus root >
  `"unknown"`; the layout's vendor segment is not used. `parse_open_pdf`
  (which `parse_pdf` calls) is the one place that resolves it, for the build workers and for publication's
  retirement check alike (the build path used to match markers
  against the absolute path while publication took the layout's vendor, so
  the two could compute different source revisions). Both paths reach it
  through `run_ingest.parse_walked` (the run's CLI labels, corpus root and walk
  digest) and take the key from `walked_source_rev`, which `_upsert_one`'s
  locks and deletes use too. `walked_source_rev`, the chunk-id
  revision in `chunk.make_chunks` and the stored payload `source_rev` all
  come from one mapping, `identity.parsed_source_rev` (before,
  `chunk.py` and `payload.py` each spelled it). Empty version becomes
  `None`, empty vendor becomes `"unknown"`; the TOC comes from `get_toc(simple=True)`;
  the document is closed in a `finally`.
- Metadata sanitizing: `/Title`, bookmark titles and
  `/PageLabels` are free-form strings that citations repeat, so none is
  stored raw. The title (metadata or first-page line) is one line:
  `sanitize_page_text`, then every whitespace run (newlines, tabs) collapsed
  to one space, stripped, and cut at a word boundary to `TITLE_MAX_CHARS =
  200`. A metadata title that sanitizes to nothing falls through to the
  first-page line. Bookmark titles (each `heading_path` element) are made
  one line and cut at a word boundary to the same 200 chars, so a cut title
  is still a title-line prefix for same-page splitting; the joined
  `heading_path` is capped at `chunk.HEADING_PATH_MAX_CHARS = 512` by
  dropping the outermost ancestors whole, keeping the leaf (a 5,000-char
  bookmark used to store a 5,000-char `heading_path`). Both bounds plus the
  maximal context prefix and the body bound bound the embedded string
  (`tests/test_embed_budget.py`): no body passes
  `SECTION_MAX_CHARS + SPLIT_OVERLAP_CHARS + 2` = 3,902 chars on any input
  (§4), so with header labels at the 255-char name bound a dense input is at
  most 5,885 chars. Under the embedder's byte-level tokenizer (an assumption
  the test names) that is at most 5,886 tokens for ASCII text, inside an
  8,192-token window. Whatever the script, the chunker also holds every dense
  input without the contextual prefix to `EMBED_INPUT_MAX_BYTES` = 8,191
  bytes once NFC normalized, as the tokenizer reads it (`_cap_input_bytes`,
  §4), so it takes at most 8,191 tokens and the end token. Not covered: the
  contextual prefix (off by default) on text outside ASCII, and the local
  development profile's 4,096-token window.
  A page label is decoded,
  sanitized and collapsed the same way; one longer than
  `PAGE_LABEL_MAX_CHARS = 32` is absent rather than truncated, since a cut
  label would name another page. Printable content is otherwise kept as
  written: ingest does not judge a `, p.` or doc number inside a title or
  label; the citation builder owns that refusal ([retrieval](retrieval.md)).
- `sanitize_page_text` drops CSI sequences, C0 controls, bidi marks, and
  zero-width chars **in that order**, preserving `\t` and `\n` (a form feed or
  vertical tab between two words becomes a space, so they stay two words), then spells
  the typographic ligatures U+FB00–FB06 out as letters (`ﬁ` → `fi`) so
  typed queries match, then drops the tag block U+E0000-E007F (invisible, and
  able to spell text no reader sees); all other printable bytes (including JCL padding,
  full-width forms and private-use glyphs) are byte-identical. Not covered,
  and kept as written: the variation selectors (U+FE00-FE0F, U+E0100-E01EF),
  the soft hyphen U+00AD, the direction marks U+200E, U+200F and U+061C, the
  word joiner and invisible operators U+2060-2064, and every other character.
  The tag rule applies to every caller: page text, the metadata title, bookmark
  titles, page labels and text documents (where structure is read before the
  tags go: Text documents, below). Sanitizing
  happens **before** chrome stripping — fractured control bytes would
  otherwise break line matching. The parse worker counts the tag characters
  dropped from a document's page text (a text document: from the whole file);
  when the count is above zero, ingest logs one line
  `{"doc_id", "action": "hidden_text_dropped", "tag_characters"}`, a count
  only, never the text. The tags in a PDF's title, bookmarks and labels are
  dropped but not counted. The rule is fixed, not a site key: a key that let a
  site store hidden text would reopen what the rule closes, and changing the
  rule changes the rules version anyway.
- `sha256_file` reads in 1 MiB chunks. The parent hashes each PDF once for
  the inventory skip-check and passes the digest through
  `parse_pdf(sha256=...)` so workers never re-read the file.

### Text documents (`text_doc.py`)

A Markdown (`.md`) or plain-text (`.txt`) file in the corpus is read by
`text_doc.text_document` and its pages go to the same `make_chunks`. No PDF
is rendered and none is extracted: `run_ingest.parse_walked` and the parse
worker send a file to this reader by its suffix alone
(`walk.is_text_document`), before the PDF library is touched (PyMuPDF opens
a text file as a document of its own, with pages, so a missed dispatch would
not fail).

What is stored is the file's text in the order it was written (logical order,
in any script). The reader changes five things and nothing else:

1. **Extract-time sanitising, the PDF path's own** (`sanitize_page_text`):
   terminal escape sequences, C0 controls except tab and line ends (a form feed
   or vertical tab between two words becomes a space), DEL, the
   bidirectional embedding, override and isolate controls (U+202A-202E,
   U+2066-2069), zero-width characters (U+200B-200D) and every U+FEFF
   (a leading byte-order mark and the same character anywhere else in the
   text) are removed; ligatures U+FB00-FB06 are spelled out. The tag block
   U+E0000-E007F is removed from what is stored (page text, title, outline and
   header values) but not before structure is read ("Characters removed before
   structure is read", below). The direction marks
   U+200E, U+200F and U+061C are kept, as are combining marks, Hebrew points,
   no-break spaces and every other character.
2. **Line ends**: CR LF, CR, NEL, LS and PS each become one LF.
3. **Heading lines**: in Markdown, an ATX heading line of level 1 to 3 is
   stored as its words, without the `#` marks (and without a closing run of
   `#`). The words are also the title or an element of the heading path, and
   the chunker finds a section on a shared page by the line that opens with
   them.
4. **Escapes** (Markdown only, outside front matter and fenced code blocks;
   `text_doc.markdown_lines`): one backslash that keeps a line from being read
   as structure is removed, so a line of the unified Markdown form (the Word
   migration tool's output) is stored as its author wrote it. The rule is the
   exact inverse of that tool's writer and is defined below ("Escapes").
5. **Pages**: a Markdown file starts a new page at each heading of level 1
   to 3, unless the page so far holds only headings and blank lines (a
   heading with no text of its own shares the page of the next one). A
   plain-text file is one page.

The chunker then treats the pages as it treats a PDF's (§4), so a stored
excerpt differs from the page text in blanks only: a paragraph loses its
leading and trailing blanks (the first line of a column listing loses its
indent), a run of blank lines is one, code lines are grouped by statement and
a paragraph longer than a chunk is cut by length, where the next chunk may
repeat the end of the one before it. No visible character is added, dropped or
moved.

Structure:

- **Document id** is the file stem, always. No form number is read from the
  text, so a procedure that names an IBM manual is not filed as that manual.
- **Title** is the first level-1 heading outside front matter when no other
  heading precedes it, else the document id. No front-matter key is read (a
  `title:` key is text). **Outline**: every other heading of level 1 to 3, at
  its own level. Level 4 and deeper, underlined (setext) headings, list
  markers, emphasis, links, tables and thematic breaks are text and are
  stored as written. No heading is read inside a fenced code block
  (three or more backticks or tildes); an indented line is text. Any other
  line of the form `# words` is a level-1 heading, a comment line included:
  outside front matter and fences, `# comment` becomes the title or an
  outline entry, and the sections after it are filed under it.
- **Front matter** is recognised only when the file's first line is `---`
  and a later line is `---` or `...` (trailing blanks allowed); the lines
  from the first to that closing line are text, stored as written, and none is
  a heading or an escape. A first line `---` that nothing closes is an
  ordinary line, and a document whose first and a later line are both `---`
  is read as front matter up to that later line.
- **Plain text** has no structure: its title and its one heading are the
  document id, and every chunk cites page 1.
- **Product, version and vendor** come from the run's labels, then the corpus
  layout (§1); never from the text.
- **Page label** is empty: a text document has no printed folio. Its
  citations read `<doc id> <title>, <heading path>, p. PDF n`, where n is
  the reader's page (5. above), not a page of a PDF. The citation string is
  `retrieve.query.format_citation`'s, unchanged.

Escapes. The Word migration tool writes a unified Markdown form; on a body
line, a sub-step line and an unwrapped table cell it puts one backslash before
a leading mark that would otherwise make the line structure, and on a table row
one before every `|` in a cell. The reader removes exactly those backslashes,
so the stored line is the author's line (`text_doc.markdown_lines`, restated
here, never imported from the tool; the contract tests hold the tool's own
escaped lines, Hebrew and mixed-direction lines among them):

| The tool writes | Reader rule | Stored |
|---|---|---|
| `\# note`, `\#5`, `\#######` | line start | `# note`, `#5`, `#######` |
| `\> quote`, `\>>> READY` | line start | `> quote`, `>>> READY` |
| `` \```jcl ``, `\~~~ end` | line start | `` ```jcl ``, `~~~ end` |
| `\\# x`, `\\\server` (the author typed `\# x`, `\\server`) | line start | `\# x`, `\\server` |
| three spaces, then any of these (a sub-step) | line start | the three spaces and the line without that backslash |
| `## C \#` (not written by the tool today) | heading end | the heading `C #` |

Vertical bars, kept out of the table above: a paragraph the tool writes as
`\| text \| more` is stored as `| text \| more` (line start only), and a
table row the tool writes as `| REXX | say a \|\| b |` is stored as
`| REXX | say a || b |` (table row).

- **Line start:** after at most three spaces, one backslash followed by `#`,
  `>`, `|`, three backticks, three tildes or another backslash is removed;
  the rest of the line stays. The line is read before the backslash goes:
  `\# note` is not a heading and an escaped fence opens nothing. A backslash
  before any other character is text (`\server\share`, `\*`, `\-`).
- **Table row:** a line whose first mark is an unescaped `|`. Every `\|` in
  it is `|`, so a cell's stored text is the author's cell text; the stored row
  then does not mark where cells meet when a cell holds a bar. The chunker
  reads a stored line that opens this way and ends with `|` as a table row
  (`classify.is_bar_row`; section 4, table regions), so the closing bar keeps
  an escaped `\| text \| more` paragraph prose; an author's `| a | b |`
  paragraph reads as a row.
- **Heading end:** in a heading of level 1 to 3 whose words end in a blank,
  then backslashes and a run of `#`, one backslash is removed and the run is
  part of the words instead of the closing marks. The tool does not escape
  headings today, so a heading whose words end in a blank and `#` (`C #`)
  loses that run, and one ending in `\#` loses its backslash; the tool's
  side of this rule is one backslash before such a final run.
- Nowhere else: a backslash in the middle of any other line, in front matter,
  inside a fenced code block and in a `.txt` file is text.

Characters removed before structure is read. The reader sanitises the whole
file first (1. above) and reads headings, fences, front matter, table rows and
escapes on what is left, so the tool must decide each escape on its text
without these characters. Removed before structure is read: U+0000-0008,
U+000B, U+000C, U+000E-001F, U+007F, U+200B-200D, U+202A-202E, U+2066-2069,
U+FEFF, and a terminal escape sequence (ESC `[`, parameter bytes, one final
byte) as a whole. Line ends: U+000A, U+000D, U+0085, U+2028 and U+2029 each
end a line before structure is read, wherever they stand in a paragraph.
Every other character stays and is read as written; a line that starts with
one (the direction marks U+200E, U+200F and U+061C, U+00A0, a tab) is never a
heading, a fence, a table row or an escape. A ligature U+FB00-FB06 is spelled
out, which never makes or unmakes a mark. The tag block U+E0000-E007F is read
as written too and removed only from what is stored: a line that starts with a
mark only once its tag characters are gone is text, stored with its mark, as a
reader of the Word file and a Markdown renderer both see it. A comment in a
Markdown file (`<!-- -->`, `[//]: # (note)`) is stored as text, like any
other line: a converted Word paragraph can hold those marks as visible text.

The tool does not escape heading, label or note lines. A heading's words are
read as above; a label line (`#### ...`) is level-4 text, stored as written;
a note paragraph after the first one of its note is written without its
`[^n]:` prefix, so one that starts with `#` is read as a heading.

A Markdown file written by hand follows the same rules: a backslash typed at
a line start before one of those marks or another backslash, before a bar in
a table row or before a heading's final `#` run is removed, as a Markdown
viewer hides it (`\# x` typed by hand is stored as `# x`, `\\server\share`
as `\server\share`).

Header block fields (`text_doc.header_fields`). The Word migration tool
writes a header block under the title line (it can fill a field from the Word
document's properties; the read-only [site book check](install_and_ops.md#site-book-check)
reads a folder of such documents before ingest; ingest reads neither and
gates on neither). Its form, restated from the
tool's documented unified form (the tool is never imported):

```text
# <title>
Document: <doc id>   Kind: <procedure | runbook | reference | form>   Area: <area>
Audience: <who>   Owner: <named person or team>   Status: <current | superseded | unknown>
Reviewed: <date>   Review by: <date>   Source: <file name>, sha256 <hex>, migrated <date>
Version: <the document's version>
English title: <one line>
English summary: <one line>
Property <name>: <value>
Header: <running head line>
Footer: <running foot line>

<the body>
```

The tool writes a value it was not given as `not stated`, a date as
`YYYY-MM-DD` or `not stated`, Kind and Status from its closed lists (or
`not stated`), and no value that is empty, longer than 200 characters, has a
blank at either end, holds a run of three spaces or a character Python does
not print (a no-break space included). The Source file name takes the same
check and never holds `, sha256 ` or `, migrated `. It escapes no header
line.

The rule: a Markdown file has header fields when, on the lines the reader
reads structure from (after 1. and 2. above, in the same order of operations
as every other structure rule), its first line is a level-1 heading and its
next three lines are the three field lines above in this form: the labels in
this order and letter case, each followed by a colon, one space and its
value; a value with no blank at either end, not empty, at most 512
characters and, except Source (the rest of its line), free of a run of three
spaces; the fields of a line joined by exactly three spaces; blanks at the
end of the line ignored. The lines after them up to the first blank line or
the end of the file are only a line starting `Version:`, then a line starting
`English title:`, then a line starting `English summary:` (each optional, at
most once, in that order),
then any number of lines starting `Header:`, `Footer:` (with or without a
space after the colon), or `Property ` and a character that is not white
space. In this section a space is U+0020 and a blank is a space or a tab.
Any other file has none of the fields. In a recognised block, Source adds its
three parts when it splits, and the Version line and each English line add
their own field (below).
Recognition is never a gate.

| Payload key | Value of | State |
|---|---|---|
| `header_kind` | Kind | built; names approved |
| `header_area` | Area | built; names approved |
| `header_audience` | Audience | built; names approved |
| `header_owner` | Owner | built; names approved |
| `header_status` | Status | built; names approved |
| `header_reviewed` | Reviewed | built; names approved |
| `header_review_by` | Review by | built; names approved |
| `header_source` | Source, whole: the file name, digest and migration date as one string | built; names approved |
| `header_source_file` | the Source file name, when Source splits | built; approved |
| `header_source_sha256` | the Source digest, when Source splits | built; approved |
| `header_migrated` | the Source migration date (`YYYY-MM-DD` or `not stated`), when Source splits | built; approved |
| `header_version` | Version, the document's own version, when the line is in the block (never the layout `version` label) | built; name approved |
| `header_english_title` | English title, when the line is in the block | built; names approved |
| `header_english_summary` | English summary, when the line is in the block | built; names approved |
| `text_kind` | `markdown` or `plain_text`: how the text document was read, on every chunk of every text document; never on a PDF's | built; approved |

- **Three spaces, exactly.** The fields of a line are joined by three
  spaces; four, a tab, two spaces after a colon, or a blank at either end of
  a value, is not the form and stores no field. A tab inside a value is kept
  as written (`Area: a<TAB><TAB><TAB>b` stores `a<TAB><TAB><TAB>b`). Blanks
  at the end of a field line are ignored.
- **Empty values.** A value made only of blanks, no-break spaces (U+00A0,
  U+2007, U+202F) and direction marks (U+200E, U+200F, U+061C) is empty: the
  block stores no field. Otherwise a value is stored as written, after the
  reader's sanitising; no backslash is removed (a header line starts with a
  label, never a mark).
- **Bounds, and their asymmetry.** One of the eight values over 512
  characters stores no field at all; an English line over its own bound (512
  for the title, 2,048 for the summary) or without a value loses only its own
  key. The tool writes at most 200. Neither ever refuses the document.
- **The Version line** is read as the English lines are (`Version: <value>`,
  `Version: ` and `Version:`, the value trimmed of blanks, at most 512
  characters, else no key of its own) and stored as written. A block written
  before the line existed has none and keeps its other fields. It is the
  document's own version; the payload's `version` stays the corpus layout's
  label. The value is stored as written, a run of blanks included: a
  hand-written `Version: 3.2   Status: superseded` stores all of that text as
  the version and sets no other field, so write the version alone on its
  line. An ingest release that predates the line reads a block holding it as
  out of form and stores none of its fields: render with this release's tool
  only for this release's ingest, and run `text_check plan` from the release
  that will ingest.
- **English lines in any documented form.** `English title: <value>`,
  `English title: ` and `English title:` (an editor trimmed the blank of an
  emptied line) are each the English title line, and likewise for the
  summary: the value is the rest of the line, trimmed of blanks. None costs
  the eight fields or the other English line.
- **Running lines with or without the space.** `Header: <line>` and
  `Header:<line>` (an editor trimmed the space, or the line is empty) are
  both a running head line, and likewise `Footer:`: the label and its colon,
  then anything. They are text only, so either form stores the same fields.
- **Kind and Status are free strings.** They are stored as written, also
  outside the tool's closed lists (a Hebrew Kind, `draft`); never a gate.
- **The Document value is not compared** with the file name, and not stored:
  the doc id is the file stem. It must hold a value.
- **`not stated` is stored as written**, in every field and English line.
  A later reader treats `not stated` as absent.
- **Source split.** Source is read from the right, as the tool documents it:
  `, migrated <date>`, then `, sha256 <64 lowercase hex digits>`; the file
  name is what is left and may hold a comma. It splits only when the date is
  one the tool writes: `YYYY-MM-DD` in ASCII digits naming a real calendar
  date, or `not stated`. The three parts are then stored as written. Any
  other Source (other text after `, migrated `, such as a two-digit year,
  month 13, other separators, digits of another script, or text after the
  date; a digest of another length or letter case; the parts out of order;
  no file name) stores `header_source` whole and no split key, and the other
  fields are stored, never a refusal: the whole value keeps every character,
  where not recognising the block would lose the other fields. Only the
  migration date gates the split; Reviewed and Review by are stored as
  written, never checked. `text_check plan` says which: `header_source_form`
  is `split`, `whole` or `none` (no fields).
- **`text_kind`** lets a later citation form for documents without pages
  tell a text document's chunks from a PDF's: no other stored key does
  (`page_label` is empty on PDFs without printed labels as well).
- **All eight or none.** No block, part of a block, an unknown or duplicated
  line anywhere in the block (under the field lines too), lines or labels out
  of order, an empty value, a block not directly under a first-line title (a
  blank line, text or front matter before it), a near form (other
  separators, letter case or punctuation), a `.txt` file and every PDF store
  none of the `header_` keys: they are absent, never empty or null.
  `text_check plan` reads `near_form` for a block that one space added, or
  one blank removed, on one line would put in the form, and
  `not_recognised` for any other Markdown file without fields.
- **Cost.** A field line longer than its longest form (three values at 512,
  1,571 characters; blanks at its end not counted) is not the form, and
  nothing in it but those end blanks is read; every other header line is
  read in a fixed number of passes, so reading the block costs no more than
  reading its lines. The ingest parse worker and `text_check plan` read the
  block only after the file's size, pages and line bounds and the
  heading-name refusal: a file one of them refuses is never read for its
  block. The retirement check and `text_check stored` read it with no bound,
  at the same linear cost. Plan's near-form check reads the head a bounded
  number of times.
- **Flat keys with a common prefix:** every payload index, filter and
  `with_payload` list of this repository names flat top-level keys (§8), so a
  later index or filter on `header_status` is the same change as one on
  `doc_id`; the prefix keeps them apart from `chunk_type`, `source_rev` and
  `title` and lets an allowlist name them as one family. The English lines
  are fields; the carried `Property`, `Header:` and `Footer:` lines are
  text only, whatever their length.
- **What a later change costs.** Every key and value here is produced by a
  rule module (`text_doc.py`, `payload.py`), so changing a name, a form, a
  value, a bound or the recognition, or folding values, is a re-embed of
  every corpus; there is no payload-only rewrite. A payload index on these
  keys, read-side aliasing of a name, and read-side parsing need none.
- **What is not done with them.** The lines stay in the chunk text exactly as
  before: title, pages, outline, chunks and every stored character are
  unchanged. No identity input reads a value: doc id, document hash, source
  revision and chunk keys are computed as for a file without the block. No
  payload index, filter, boost, rerank, selection, prompt, citation, evidence
  reference, API field, UI, log line, audit line, metric label or receipt
  reads or carries them or `text_kind`: retrieval fetches
  `RETRIEVE_PAYLOAD_FIELDS`, the neighbour read `IDENTITY_FIELDS`, and the
  hit conversion and the evidence envelope name their fields; none names a
  `header_` key or `text_kind`.
- **Lifecycle.** A changed value changes the file's bytes, so it is a new
  revision like any edit: the next ordinary run replaces every chunk, and the
  stored values are the new ones on every point; retirement removes them with
  the points.

Rules of the PDF path that are **not** applied, and why:

- **Chrome stripping (§3).** A text file has no running header, footer or
  folio. Applied to these pages, the rule would delete a label repeated under
  several headings and a bare number at a page edge.
- **Form-number, product and title scans of the first pages.** They exist to
  identify a manual that does not say what it is; a text document's name
  says it.
- **Named-heading skips.** `outline_sections` drops or re-files sections whose
  heading reads as a manual's front or back matter (Contents, Figures,
  Tables, Summary of changes, Notices, Trademarks, Index, Copyright ...). In a
  text document those are the author's sections, so the worker refuses the
  document (`text_heading_skipped`, below) instead of losing them.

The converter's refusals (`tools/text_to_pdf.py`) that are not ingest rules
here: characters outside Latin-1 and typographic folding (the text is stored
as written), underlined headings (stored as text), cite-field checks on the
title and headings (serving cleans a stored title and heading for the cite,
as it does a PDF's metadata: `retrieve.query.clean_cite_field`), and lines
that look like literal credentials. Ingest does not look for credentials in
any document; `python -m rosetta.tools.text_check plan` reports their
line numbers with the converter's pattern before a file is placed
([adding documents](install_and_ops.md#adding-documents)).

The query screen (`retrieve/screen.py`) reads the question, not the stored
text, so it has no document-format branch; excerpts of either format reach
the model as retrieved data.

Refusals, each one fixed `error` inventory record with a stable code and no
name, path or text of the document (`run_ingest.py`; other documents
continue and the run exits non-zero):

| Code / type | When |
|---|---|
| `text_doc_id_refused` (`TextDocIdRefused`) | the stem is not letters and digits joined by `-`, `_` or `.` with at least two parts and at most 100 characters, or holds an IBM form number (the converter's `check_stem` rule; the citation parser's generic stem). Checked before the file is read |
| `DocumentTooLarge` `text_bytes` | the file is larger than `ingest_max_text_bytes` (default 8 MiB). Checked before the file is read |
| `text_not_utf8` (`TextDocumentNotUtf8`) | the bytes are not UTF-8 (UTF-16, a legacy code page, a cut sequence). Nothing is guessed or replaced |
| `DocumentTooLarge` `pages`, `chunks` | the shared per-document bounds (§9) |
| `DocumentTooLarge` `text_line_chars` | a line is longer than `ingest_max_text_line_chars` (default 16,384) |
| `text_heading_skipped` (`TextHeadingSkipped`) | a heading has a name the outline rules skip; the count only |

A `DocumentTooLarge` record's `error` reads `document exceeds ingest bound: <dimension> <actual> > <limit>` (numbers only), and `text_check plan` reports the two text bounds as `result` `refused` with `refusal` `over_bound_text_bytes` or `over_bound_text_line_chars`.

A file with no text gives zero chunks and fails as an empty document does (§9).
The run's `start` log line and its trace attribute keep their names (`pdfs`,
`ingest.pdfs`) and count every walked document.

Contract tests: `tests/test_text_doc.py` (structure, every code point of the
Basic Multilingual Plane against the declared set, Hebrew and mixed lines code
point for code point, the unified form's escapes and front matter, the header
block's literal forms and every input that stores no field, the Source split,
the cost of a long field line and the heading reader against the pattern it
replaced, generated documents through the chunker, each refusal and the
bounds read before the header block,
the citation round trip, the checks of `tools/text_check.py`),
`tests/test_ingest_publish.py` (publication, replacement, retirement, a
changed header block, and the planning refusals of §9) and
`tests/test_agent_api.py` (header fields reach no response, prompt, citation
or evidence reference).

### Page text extraction and table rows

`ibm_pdf.extract_page_texts_counted` (re-exported to `run_ingest`, where the
parse worker calls it; `_extract_page_texts` is the same without the
tag-character count) owns page text extraction. It lives in `ibm_pdf.py` deliberately: that module is hashed
into `extraction_rules_version`, so any payload-changing extraction rule
here moves the version and forces a distinct-generation re-ingest. A rule
left in `run_ingest.py` would not, and resumed ingests would keep stale
payloads. **This change alters extracted payload text; existing
collections need a re-ingest.**

- Plain `page.get_text()` follows content-stream order, so a table drawn
  column by column (or whose cells MuPDF emits one per line) extracts as
  column lists and the row/value association is gone before chunking.
- `get_text(sort=True)` was evaluated and rejected: in current PyMuPDF it
  simulates layout (space padding, blank lines, words from different
  columns on one line) and interleaves two-column prose.
- `extract_page_text` therefore keeps plain extraction and corrects only
  positively supported table regions. Consecutive text blocks that are *cell-like* (mean
  <= 5 and max <= 8 words per line) and vertically adjacent (gap <= 1.5
  line heights) form candidates. Admission requires at least two aligned
  recognized table headings, three shared baselines and a consistently compact
  key/value column. Centered headings may have different starts from their
  data: repeated data starts beneath each heading's horizontal span establish
  distinct ordered column alignment; headings that infer the same data column
  keep stream order. Only blocks aligned to those columns become row lines,
  cells ordered by x and joined by two blanks, the rows a paragraph of their
  own (a blank line before and after), so the chunker reads them as a column
  table (section 4, table regions); a wrapped continuation follows its row. Captions and adjacent prose retain their original block
  positions. Short independent procedures alone do not establish a table.
  Ambiguous regions and pages whose blocks do not exactly reproduce plain text
  stay in stream order, including whitespace-only blocks.
- A standalone `|` is removed only as part of a repeated aligned run in
  whitespace (a page margin or a column gutter: no text on the bar's own
  row within half a line height), paired with at least three
  nonmonospaced prose sentences. Monospaced glyphs, bars within a line,
  short-label diagram walls, bars beside table cells and lone margin glyphs
  retain content. These geometry/typography signals are heuristic: they do
  not establish the author's semantic intent or guarantee every diagram
  shape. Source-fidelity qualification still needs SME review.
- Known limits: unrecognized headings, prose-length cells (more
  than 8 words per line), mixed prose/table blocks or no compact column keep
  stream order. Wrapped cells use line baselines, not semantic cell objects;
  ruling lines are not consulted. These conservative controls are not a
  universal table/prose classifier. Chunk ids and the four-type vocabulary
  retain their existing contract; the extraction hash changes and re-ingest
  remains mandatory.
- Historical census for the original PR rule, before the review correction,
  on five local manuals (parse + chunk only, counts; z/OS 2.2
  MVS Init & Tuning Reference, Principles of Operation, Program Management,
  Device Validation Support, one CICS book; 3,799 pages): 1,470 pages
  changed by the table rule, 0 pages gained or lost a word (the rebuild
  only reorders), 0 prose lines of 9+ words disturbed, 0 duplicate chunk
  texts before and after, chunk counts 4,144 -> 4,136 and chunk text 10.27M
  -> 10.25M chars (change bars and merged cell lines). Word retention alone
  did not establish source associations; this is not current-rule acceptance.

Contract tests: `tests/test_parser_ibm_shape.py`,
`tests/test_generic_pdf.py`, `tests/test_sanitize.py`.

## 3. Chrome stripping (`chrome.py`)

Frequency-based running header/footer removal, computed **once per document**
(`strip_chrome`). PDFs only: a text document's pages skip it (§2, Text
documents).

- Chrome and folios live at page edges only. Only the first and last
  `EDGE_LINES` (4) text lines of a page are considered; lines with no letter or
  digit (change bars, rules) do not count. A bare number or a structural label
  (`Explanation:`) in the page body is content, never chrome (a
  bare completion-code line such as `806` was deleted as a folio, and
  repeating labels as running chrome).
- A line becomes chrome when it appears in the edge lines of at least
  `max(3, int(0.35 * n_pages))` pages. Documents under 8 pages skip
  chrome removal entirely — a minimum-1 threshold would wipe short PDFs.
- Every page is counted. The earlier fixed-step sample of 64
  pages took only even pages whenever its step was an even integer (128, 384
  or 640 pages), so a running footer on alternate pages, the usual book
  layout, was never counted.
- Each page votes once per line (per-page deduped set before counting), so a
  line repeated 50× on one page counts once.
- Matching is case- and whitespace-insensitive (whitespace collapsed,
  stripped, lowercased).
- Page numbers are stripped even when infrequent, but only in the edge lines:
  ASCII decimals (no inner dot, so `1.2` survives) or strict roman numerals. A
  loose roman match once deleted words like `XML`, `civil`, `dim` — the strict
  form is a regression fix; `mix=1009`/`di=501` stay numerals by design.
- An entry range (the page's first and last entry around a bullet) is stripped
  at either edge, even above a footer folio: codes (`805 • 806`, `AC8 • AFB`),
  families with a lowercase placeholder (`0BB • 0Cx`) and message IDs
  (`ICH408I • ICH409I`, `U901 • U902`, `$HASP458 • $HASP460`). Tokens are
  case-sensitive hex, or letters then a digit (a `$` may lead), so `Yes • No` stays. In the footer it counts as the
  page's folio. Message manuals print it as a header, which the one-folio
  rule below used to keep on most pages.
- A page has one folio: the number nearest the page's bottom end within the
  bottom edge, else, when that edge carries no folio, the number nearest the
  top. Every other bare number in the edge lines is content, so a table's last
  values and an entry code line that starts a page survive. Known limits: a
  manual with header folios only still loses a number in its bottom edge, and a page
  that prints two folios keeps the inner one.
- `strip_page` keeps blank lines, drops edge chrome or page-number lines, and
  strips newlines only (not spaces) from the joined result.

Contract tests: `tests/test_classify_messages.py`, `tests/test_code_entries.py`; `testing.md` mandates a
≥8-page chrome fixture.

## 4. Chunking (`chunk.py`)

Section-outline chunking with per-statement code protection. Point id =
`UUID5(NAMESPACE_URL, "source_rev|heading_path|page_start|ordinal")`
where `source_rev` is `esc(normalize(vendor))|esc(normalize(product))|esc(normalize(version))|sha256`
(`esc`: `\` → `\\`, then `|` → `\|`):
same-form-number revisions mint disjoint point ids, so
different revisions do not collide; same-revision writers still need coordination. The UUID5-of-key
scheme never changes; the payload `doc_id` stays the printed family key
for citations and filters.

- Budgets: `SECTION_MAX_CHARS = 3500` with a 400-char overlap. No chunk
  body passes `SECTION_MAX_CHARS + SPLIT_OVERLAP_CHARS + 2` (3,902 chars:
  an overlap seed, its separator and an item at the cap) on any input; the
  property test in `tests/test_chunk_ibm_shape.py` holds every emission
  path to it, and `tests/test_embed_budget.py` bounds the embedded string
  from it (§2).
- **Id-stability warning:** the ordinal resets per section and `page_start`
  is a 0-based index, not the printed label. Renaming a heading, reordering
  the TOC, or inserting a section re-IDs every later chunk in that section
  (full re-embed; stale points are removed only via the revision delete in
  §9). Relabeling a file (vendor/product/version) or changing its bytes
  likewise re-IDs the whole document — that is the 361B migration churn,
  a one-time event, not ongoing instability.
- No TOC → windowed fallback sections (`fallback_sections`),
  not one whole-document blob: a new section opens at a heading-like page
  lead (numbered headings, Chapter/Appendix/Section leads) or every
  `FALLBACK_MAX_PAGES = 10` pages, whichever comes first. Deterministic in
  the input (same pages → same sections and ordinals).
- Front matter: the limit is `max(2, int(0.15 * page_count))`. Always-skipped
  sections (notices, trademarks, reader comments, bibliography, copyright,
  index: the whole title, alone or after an appendix or chapter number) skip at any position; contents/figures/tables/summary-of-changes
  skip only at or before the limit — a mid-book same-named section is kept
  by design. A skipped heading drops pages only before the first kept
  entry, where no kept section can absorb them, and only inside the limit;
  after it the section before absorbs them.
- Not stored of a PDF's text: running heads, feet and page numbers (section 3),
  the skipped front-matter pages above, and a book's printed index. For the
  index every condition must hold, and in doubt the text is stored:
  - the outline has a heading `Index` (or one that rule skips and that ends in
    `index`) with at least three letter headings (one letter, `Numerics`,
    `Numbers`, `Symbols`, `Special characters`) right below it;
  - the page prints the title directly above the first letter heading, once. A
    column head `Index` in a table is not that line. When no such line is found,
    that page stays whole with the section before it and the index starts on the
    next page;
  - at least a fifth of a page's lines name pages (`7`, `9, 12`, `xi`, `3-14`,
    `alloc, 7`) or point to another entry (`See ...`). A page after the one of
    the last letter heading must also begin with that letter and follow a page
    of the index.

  What is left out runs from the title line to the end of the last line that
  names pages. All other text up to the next kept heading is stored under the
  index's own heading path: notices, comment forms, an appendix without a
  bookmark, on the index's last page (from the first sentence, or after more
  than ten lines without a page) as well as on the pages after it. When a later
  heading's title is printed above the index's, the page stays whole under that
  heading. A document without an outline, an outline without the letter headings
  and every text document keep their index text. Still lost is short text that
  reads as index lines itself: a list of numbers without a sentence on the
  index's last page, or a page of them that begins with the last letter.
  Ingest logs one line per document with such pages,
  `{"doc_id", "action": "index_pages_left_out", "pages", "first_page", "last_page"}`:
  the number of PDF pages with text left out, all or part of it, and the first
  and last of them, never the text. The run's `done` line has the total over
  the documents it parsed, `index_pages_left_out`; carried and skipped documents
  are not parsed and not counted.
- Pages before the first kept entry: every page there that is
  not under a named skip heading inside the front-matter limit is chunked
  under the document title. That covers un-bookmarked covers, a partial or
  late outline (one `Appendix A -> 5` bookmark used to store page 5 only),
  pages under an empty-titled bookmark, and an outline whose entries are
  all skipped (the document used to store nothing). Pages past the limit
  are body even under a leading `Contents` or `Notices` bookmark.
- Outline build: entries stable-sorted by page only (bookmarks sharing a page keep outline
  order), a stack popping
  deeper-or-equal levels, `heading_path` joined with `" > "`, each kept section
  running to the next kept entry of any level (else end of doc); empty ranges
  dropped. Skipped headings (empty, always-skipped, front-matter) produce no
  section and never bound a kept section, so a skipped child cannot cut its
  parent. Each page's text is therefore chunked once under the deepest
  covering entry; ancestor text before the first child stays under the
  ancestor, while a same-page parent's intro moves into the child's section.
  Measured: deep-TOC manuals previously stored 31–64% byte-identical
  duplicate chunks; the covered-page union is unchanged.
- Same-page bookmarks (message manuals bookmark every message, several per
  page): a page shared by kept entries is cut at each later entry's own
  title line — the first line, after the previous cut, that equals the
  bookmark title or starts with it followed by a space (whitespace-collapsed,
  case-insensitive) — so each entry gets its own sub-page section, heading
  path and citation. On a page without such a line, the place where
  consecutive whole lines are together exactly the title counts (a long title
  wraps), when it is the only such place and its first line has 20 characters
  or more: the cells of a table heading are shorter. Only a bookmark whose title occurs once in the outline
  cuts: message, command and macro names are entries, while recurring
  subsection titles ("Restrictions", "Syntax", "Examples") stay with the
  entry before them (cutting on them made tiny, byte-identical chunks). A piece folds
  into the next entry when that entry is deeper (the parent-intro
  rule above), when it holds only its own title line, or never splits at
  all when any later title line is missing or out of order, or when two
  pieces would share a heading path (one chunk key). Without page text
  (`outline_sections(parsed)`), sections stay page-granular. Every byte of
  the shared page lands in exactly one piece. The text above the first title
  is the end of the section before it and stays in that section, which then
  ends on this page, so a message's last lines are not stored and cited
  under the next message. When a title skipped by name is printed above that
  first title, the section before ends at the skipped one, and the text under
  it stays with this page's first piece, unless that is a book's index. The
  title must stand alone on its line or lines (an identifier's line may go on
  after it). The page keeps its text whole from the top when the title is not
  found, when the title is only the page's last line (the running foot repeats
  it), when lines above it read as the title too, when the pages before it are
  skipped, or when the section before it has the heading path of a piece of
  this page (one chunk key). The cut between entries, measured on all 452 corpus
  PDFs when it was introduced: message chunks titled by the single message they define
  10/976 → 3,919/5,027, duplicate-text excess 276 → 274, chunks +19%, no
  content lines lost, no chunk-key collisions.
- Code regions (`detect_code_region`): JCL-dominant at 0.6 on left-stripped
  lines (PDFs left-pad code), a `DD DATA/*` single-card override, REXX via a
  `/* rexx` header, unbalanced `/*` vs `*/`, or a keyword
  fallback — ≥2 line-initial REXX keywords plus an assignment or `;`, so
  balanced samples without headers still detect while "Do not"/"If" prose
  without code signals stays prose. The two headerless triggers (an
  unbalanced `/*`, the keyword fallback) are vetoed for a paragraph that
  reads as prose (`_reads_as_prose`): with closed comments, a comment
  opened at a line start, any other `/*` and same-line literals removed, it
  has a sentence break, at least 85% letters and blanks, no assignment line
  and no mid-line statement `;`. The veto is off when two or more lines read
  as code in any language (braces, a comment delimiter at a line edge, a
  CLIST `&VAR`, a `//` card, `||`, `==`, `¬=`, or a line of six words or
  fewer ending in `;`), so code inside prose stays line-atomic; a `/* REXX`
  header is never vetoed. A vetoed paragraph moves whole, or is cut at line
  ends when oversize, and takes a word-start overlap. Console via indent;
  precedence JCL > REXX > console; empty input yields no region.
- JCL splitting: `//`-cards open a statement, deeply-indented `//` lines
  continue it; a bare `//` rejoins the next line when that line contains `=`
  and no `/`. Non-card lines stay single-line units (a 20k-line SYSIN block
  is never glued).
- REXX splitting: `;` and line splits that skip nested `/* */` (TSO/E-safe),
  honor quoted strings with `''` escapes, and follow `,` continuations;
  an unterminated comment swallows to the end (fail-safe toward larger,
  never split). A string literal ends at its line end, as REXX literals
  cannot span lines, so a quote left open (an apostrophe in a word, common
  in prose a keyword rule reads as REXX) splits at the line end instead of
  swallowing the rest of the region.
- Table regions (`detect_table_region`): column blocks per the
  shared `classify.is_table_block` rule (one rule, one helper) that are NOT
  code (JCL continuations carry wide indents that read as columns, so code
  wins), and paragraphs of two or more bar rows (`classify.is_bar_block`),
  which win over code (a cell may hold `/*` or `;`). A bar row alone in its
  paragraph takes the column rule only and is otherwise chunked as any
  paragraph, except that a code rule never cuts it. Rows are atomic like
  code statements: overflow splits at row boundaries (one line is one row)
  and the overlap backs off to whole rows. A row within `SECTION_MAX_CHARS`
  is never split; a longer one is cut in order as a long line is (see
  oversize statements below), since a whole row over the answer packing cap
  could never be packed. Known limit: the bar-row rule also
  takes bar text that is not a table (long ASCII boxes, in-stream records
  delimited by bars, shell pipelines with a bar at a line's start and
  end), typing it `table` and, for a run of two or more such lines,
  carrying its first line as a header; no text is lost.
- Table headers (`_table_headers`): a blank line ends a table; nothing
  joins across paragraphs. Consecutive bar rows are one table whose header
  is its first row; a row alone in its paragraph (the Word tool writes a
  step table one row per paragraph) carries none. A column table's header
  is its paragraph's first row when that row names two or more
  `classify.TABLE_HEADINGS` cells (the row the PDF extractor admits a
  table under). Any other table has none, and none is invented. A chunk
  that opens inside a table with a header opens with that row, unless one
  of its lines already is it; the overlap never opens a chunk with rows of
  a table with a header that the chunk's own first item is not part of. The carried row takes the
  next row's page, so pages and the chunk key stay the rows' own. When the
  header and the overlap seed would pass
  `SECTION_MAX_CHARS + SPLIT_OVERLAP_CHARS`, the seed goes. Each piece of
  an oversize data row opens with its table's header when the two fit that
  bound; otherwise the piece stands alone.
- These are ingest rules, not site settings: they decide stored chunks, so a
  change moves the rules version and every corpus re-embeds.
- Mixed prose+JCL paragraphs (`_mixed_jcl_items`): runs of `//`
  cards expand to atomic statements while prose runs stay blobs — but only
  with ≥2 statement-starts, so one `//see`-style mention passes through
  byte-identical.
- Code-entry detection: a line that is exactly a completion code
  (`0C4`, or `U4038` with its U prefix), followed within two lines by
  description text rather than another bare code, opens a new atomic block.
  This excludes index runs (consecutive bare codes). A block usually holds
  several entries, so the payload records **every** entry the block carries,
  not just the one it opens with — reading only the first line captured 16% of
  the codes in a real system-codes manual and missed `0C4` entirely. A bare 3-hex
  entry is a completion code, except in a section whose heading names wait
  states, where it takes the `W`-prefix the query parser emits for it. The
  operator spelling (`S0C4`) is deliberately **not** added to `text`: it would
  shift every unit span and put a line in the cited text that the
  manual does not contain. `system_codes` plus the prefilter carry the lookup.
  Only a **code section** records codes: an outline section in
  which some code line is directly followed by its `Explanation` label (read
  across paragraph and page breaks). Within it every entry start counts,
  including unlabelled sub-entries such as `0C4` inside the `0Cx` entry.
  Index pages, code-to-module tables, return-code tables and other manuals'
  numeric cells store `[]`. The same gate decides entry splitting: outside a
  code section, code-shaped lines (a dump listing's `255`, a table value) do
  not open atomic entries, so they chunk as ordinary prose or table rows. A
  code entry longer than `SECTION_MAX_CHARS` is cut at line boundaries, with
  the code line kept in the first piece: an entry is an explanation, not a
  statement, and emitted whole a dump-listing "entry" overflowed the
  4096-token embed window. A single line over the cap is cut as any long
  line is (oversize statements below). A manual without the label stores no codes, and
  those lookups take the NL path. The value is written to
  the point payload on every upsert — indexing the field without writing it
  leaves the index empty and every code query silently falling back.
- SYSIN adjacency: data paragraphs following a `DD *`/`DD DATA`
  card keep splitting between records across page/paragraph boundaries
  (line-atomic units). The chain ends at sentence punctuation (data records
  do not end lines with `.`/`?`/`!`/`:`; prose explanations do) or at a
  code/table paragraph — a missed break only makes prose line-atomic (text
  preserved), a   false break restores the status-quo slice.
- Console blocks stay per-line atomic.
- Joining: adjacent atomic items share one newline, else two, and the
  first row of a bar-table paragraph keeps two, so two bar tables stay
  parted; offsets tracked; prose-only joins stay byte-identical to the
  legacy path.
- Overlap: the next chunk restarts from the block's last 400 chars, taken
  from the first word start at or after that tail's start (at most one
  partial word, and the blanks after it, leave the overlap; a tail holding
  no word start stays as it is), **unless** the tail's start lands inside an
  atomic (code/table) item — then it backs off to whole trailing items,
  possibly empty. A prose paragraph longer than
  `SECTION_MAX_CHARS` (a page that extracts without blank lines, a member
  read as prose) is cut after its last line end in the second half of each
  window, else as a long line is (oversize statements, below), so no line is
  cut in two where one ends there; its pieces store no unit spans. A last
  piece shorter than the overlap (400) joins the piece before it (at most
  3,899 chars) rather than standing alone as a fragment.
- A block no longer than the overlap (400) before an item that does not fit
  beside it is not stored alone and then again, whole, as the next block's
  overlap: it takes the item instead (at most 400 + 2 + 3,500 = 3,902
  chars), so its text is stored once. The rule applies only when the
  overlap would in fact repeat the whole block: a small table before prose
  is not carried into it (the overlap drops other tables' rows), so it keeps
  its own chunk and type.
- Oversize statements (`_cut_atomic`): a code statement longer than
  `SECTION_MAX_CHARS` is cut between its lines, never inside one (a JCL
  statement at card ends, a REXX statement at line ends), into pieces of at
  most `SECTION_MAX_CHARS`; the overlap restarts after the last piece. Each
  piece of a JCL statement after the first opens with a copy of the
  statement's first card (`//STEPLIB DD`, `//STEP01 EXEC`), which names
  what the cards continue, when that card is at most a quarter of the cap and
  fits beside the piece's first line; that copy is the only repeated text.
  Each piece stores one atomic unit span per line over its stripped text, the
  carried card first, so packing keeps whole cards (past
  `_MAX_STORED_SPANS` it redetects). A line longer than the cap (`_cut_line`:
  a JCL card, a REXX literal, a console line, a SYSIN record, a code entry's
  line, alone or inside a statement, and a table row) is cut in the second
  half of each window, after its last run of blanks there, else after the
  last of `, ; ) ( = |` there, else at the cap; its pieces are the line in
  order and store no unit spans (a piece of a line is no whole unit).
- Byte cap (`_cap_input_bytes`): after the blocks of a section are built,
  a block whose dense embed input (header, title, heading path and body,
  without the contextual prefix) would pass `EMBED_INPUT_MAX_BYTES` = 8,191
  UTF-8 bytes once NFC normalized is cut into pieces that fit: in the second
  half of the longest prefix that fits, after its last line end, else as a
  long line is, never between a letter and its marks unless a run of marks
  without a letter fills that half. Pieces keep the
  block's pages and the parts of its unit spans they hold, and take the
  next ordinals. It bites only on text of more than one byte a character
  under long titles and headings (pointed Hebrew, presentation forms); no
  chunk of the local manuals changes. Labels too long for any body (only
  command-line labels are unbounded) leave the body whole: the dense input
  goes to the embedding endpoint whole, as before this rule. The input bound
  (`EMBED_MAX_INPUT_CHARS`, `embed_max_input_chars`, off by default)
  refuses such a document before any embed call when it is set below the
  input's length.
- Paragraphs split on blank lines; empties dropped with page tracking. Each
  block tracks its page span (min/max over composing items) and stores it as
  physical PDF pages `page_start`/`page_end` (0-based, inclusive),
  while the UUID pins the span start — the `doc|heading|page|ordinal` key
  contract is unchanged. `page_label` is the printed-label range over every
  touched page (`_page_label_range`): single, or `first–last` with an
  en-dash, and **empty** whenever the printed labels cannot locate the whole
  span — any page in the span unlabeled, or any page whose label does not
  advance on the page before it. Advancing means the same
  shape of digit, letter and separator runs, with the first differing run a
  larger decimal number, one-case roman numeral or single letter (`1-12` →
  `2-1`, `ix` → `x`, `A-9` → `B-1`). A repeated folio (`A-`, `A-`), a
  restarted `/PageLabels` rule (`1,2,3,1,2,3` stored `2–1`, or `1–2` for
  five pages) and a style change (`xii` → `1-1`) all store empty. A printed
  label is never invented. Citations then fall back to the physical span (`p. PDF n` /
  `p. PDF n–m`, see [retrieval §1](retrieval.md)). A `/PageLabels` tree whose
  first rule starts after page 0 makes PyMuPDF's `get_label()` raise
  `IndexError` on the earlier pages; extraction treats those labels as absent
  (`ibm_pdf._page_label`) instead of failing the document; labels are one
  bounded, sanitized line (§2). <a id="printed-page"></a>`printed_page` is the number
  the pages themselves print, in the same single or range form, stored beside the label
  and the PDF pages and never in their place: many PDFs label every page with its PDF number.
  `chrome.printed_page_numbers` reads it before chrome stripping: a number of up to 4 digits
  that starts or ends an edge line and lies as far from the page's place in the file as on at
  least half of the document's pages (and at least 5). A page that does not show its own
  number has none, a chunk has one only when all its pages do, and a document with two such
  countings, roman folios or folios like `2-14` has none. A citation names it beside the PDF page
  where the two differ ([both pages](retrieval.md#both-pages)). A rule prefix
  written as a PDF hex string comes back verbatim (`<FEFF0033002D>1`) and is
  decoded to the printed label (`3-1`): UTF-16BE after the `FEFF`
  byte-order mark, or an even-length string that decodes to printable ASCII.
  Any other `<…>` prefix is kept as printed, and undecodable UTF-16 is absent.
- Per chunk, `classify` (§5) plus message/member extraction run and land in
  the payload (§8). `message_ids` and `members` are read from the chunk's text
  and, when the section is headed by an outline leaf (a PDF bookmark or a
  Markdown heading of level 1 to 3, the deepest entry over the section) that
  names exactly one identifier, from that leaf as well. So a converted member
  library's chunk carries its member's name, and a message entry's later
  chunks, which do not repeat the id, carry the entry's id. A leaf naming two
  or more identifiers (a range such as `IEE messages (IEE400I - IEE699I)`, a
  pair, a cross-reference) heads many entries and adds none. A chunk with no
  outline leaf of its own in a text document (a plain-text file, or a Markdown
  file's text before its first heading or without headings) takes the title
  instead when the title is the file name (`ParsedDoc.title_from_name`, set
  by `text_doc.py`: no leading level-1 heading) and names exactly one
  identifier, so a member stored as its own text file
  (`SITE-PARMLIB-IEASYS03.txt`) carries its name. As built, a name gives its
  identifier when it holds exactly one, set off by non-word characters:
  `SITE-PARMLIB-IEASYS03`, `SYS1.PARMLIB.IEASYS03` and `PROD.JCLLIB.IEASYS03` give
  `IEASYS03` and `SITE-IEF450I` gives `IEF450I`. These give none: an
  underscore-joined name (`SITE_PARMLIB_IEASYS03`: the underscore is a word
  character, so no boundary sets the identifier off) and a name with a second
  identifier-shaped part (`SITE-PARMLIB-IEASYS03.COMMND00`,
  `SITE-IEASYS03-COMMND00`). A bare eight-character name (`IEASYS03.txt`) is
  not ingested at all: ingest's file-name rule refuses a one-part name, which
  cannot be a document id. When both exist, the chunk's
  own outline leaf applies, else the file-name title. A file name is never cut
  (a longer one is refused). No other name counts, as its owner stored it: a
  parent heading, a PDF's title, a Markdown title taken from its first
  heading, and a page's lead line that stands in for a heading in a PDF
  without an outline add nothing, and neither does a title cut at the
  200-character title bound (`ParsedDoc.toc_cut`, set where the title is
  bounded), so a cut never stores half a range or a truncated identifier. A
  chunk whose text continues an entry also carries that entry's identifier
  (next bullet). Every identifier a chunk stores is therefore in its text, or
  is the one identifier its own outline leaf, or else its text document's file
  name, names, or is that of the entry its text continues. The patterns are the shared ones
  ([retrieval Appendix A](retrieval.md#appendix-a--identifier-patterns)), with
  a Hebrew letter also ending a word, so an identifier written straight after a Hebrew
  letter (`בIEASYS00`) is read. Text, chunk ids, ordinals, embedding inputs
  and `chunk_type` do not depend on the lists.
- Running entries (`entries.py`): a manual prints an entry's identifier once,
  on its first line, and the parts that say what to do may start in a later
  chunk, on another page or under the next page's heading. Such a chunk stores
  the message id (`message_ids`) or completion code (`system_codes`) of the
  entry running where its own new text starts; an overlap with the chunk before
  continues nothing. A message entry starts at a line that begins with a message
  id and is followed within 20 lines by the entry's opening label (`Explanation:`,
  or `Reason:` in a document that uses that one more), in a section that lists at least
  two of them and says what to do for one (a command's examples do not), or at
  an outline title that names exactly one message id. A
  completion-code entry starts at a code line directly followed by
  `Explanation:` in a code section whose heading names abends, wait states or
  completion, system or user codes; the members of a family (`0C4` in `0Cx`)
  start at their own line and end at the family's next label. A reason code with an
  explanation of its own (two or eight digits, or in a table headed `Code` and
  `Explanation:`) stays part of the entry. An entry runs only in a PDF with an outline;
  in a text document or without an outline nothing says where a list of entries ends.
  An entry ends where the next begins, at any outline title, and wherever the
  text may no longer be its own: a second opening label under a first line the
  patterns do not read, a label that opens entries in other books (`Meaning:`, `Cause:`) or any
  Hebrew label, the same advice label a second time, a line shaped like an identifier of any
  family that no wording shows to be a cross-reference, any code line in a section of
  completion codes, a line standing alone that reads as a heading, a page whose outline title is not
  found on it, and a skipped page. Where the next entry's own first line or title does not close it, it
  counts only up to its last label; where one does, only up to a line after that label that may be a heading
  or another entry's first line. Beyond, no identifier is stored: a missing one costs a filter match, a wrong
  one answers about another message. Entries whose labels carry no colon run
  only under an outline title that names them, and of two identifiers that head
  one entry on separate lines the last one runs.

Contract tests: `tests/test_chunk_ibm_shape.py` (outline, detectors,
splitters, section max), `tests/test_embed_budget.py`.

## 5. Classification (`classify.py`)

Fixed vocabulary — `message` / `syntax` / `table` / `narrative`. Adding a
value breaks the payload contract and the retrieval filters, so it is
forbidden. Precedence is message > syntax > table > narrative.

- `message`: a line-anchored id pattern matched against the first
  `MESSAGE_SCAN_LINES = 6` non-blank lines (1-2 explanation
  lines may sit above the id card). The pattern covers the `MSG_RE`
  families — classic `XXXnnnY`, CICS `DFH` cards, IMS `DFS` codes with
  optional severity, 4-letter prefixes; not the `IAT`, `CCN` and `HASP` ids
  without one — but stays line-anchored, so a bare
  mid-line mention never flips a chunk. Widening it further changes
  `chunk_type` distribution — needs an eval, not a cleanup.
- `syntax`: `"::="` anywhere, or ≥2 box-drawing lines, or ≥2 syntax-marker
  lines, or a `<parm>` token anywhere.
- `table`: fraction of columnish lines (2+-space-separated columns, or bar
  rows `| a | b |`) ≥ 0.6 via `is_table_block` — the same helper `chunk.detect_table_region` uses
  for atomic row splitting (one rule per concept). A JCL or REXX listing
  (`chunk.detect_code_region` on the chunk's text, which `make_chunks` passes
  in as `code`) is never typed `table` by the column rule: its column gaps
  are continuation indents and aligned operands, and splitting already rules
  that code wins over columns. A block of bar rows is still a table before
  any code rule, and console-indented text keeps the column rule (an indented
  table reads as console for splitting, and is a table).
- Empty text → `narrative`.

Contract tests: `tests/test_classify_messages.py`.

## 6. Contextual prefixes (`context.py`)

Opt-in via `CONTEXTUAL_EMBED_ENABLED` (default off).
**Enabling changes every dense vector: recreate the collection on first use.**

- Per-chunk 1–2 sentence gist from a cheap chat model (never the reasoning
  model): `CONTEXT_LLM_BASE_URL` / `CONTEXT_LLM_MODEL` with a short,
  dedicated timeout (`CONTEXT_LLM_TIMEOUT_S`, 30.0s) distinct from the 300s
  answer timeout. `CONTEXT_LLM_API_KEY` (unset = keyless) rides the gist
  calls as a Bearer virtual key behind a gateway.
- Prompt template `CONTEXT_PROMPT_VERSION = "v2"` (v1 duplicated the header
  and echoed instructions). The representation manifest records only this
  version, so a template edit (system prompt, message builder or completion
  cap) must bump it: `tests/test_contextual.py` pins the template digest per
  version and fails until the bump and its new pin land.
- Cache identity: `ContextBinding` in `context.py` is the one
  owner of the sidecar key and record. A cached gist is reused only when ALL
  of these match: prompt version, doc sha256, chunk id, the contextual model
  name (`CONTEXT_LLM_MODEL`), the `CONTEXT_MAX_CHARS` cap, and a sha256 of the
  exact messages sent to the model (system prompt, header, section path, body).
  Any change is a miss that calls the model; the same exact input is a hit
  with zero calls. Entries for other models/caps stay valid under their own
  identity, so switching back hits again. Not bound: the endpoint behind a
  model name and any revision the operator does not put in the name — use a
  revision-qualified `CONTEXT_LLM_MODEL` or a fresh `CONTEXT_CACHE_PATH`.
  Records are `schema: 2` JSON lines (`v`, `doc_sha256`, `chunk_id`, `model`,
  `max_chars`, `input_sha256`, `context`); the loader recomputes the key from
  those fields and rejects wrong types or a context longer than its own cap.
  Records without the current `schema` (including lines from older releases) and malformed
  lines are misses, each logged as `context_cache_skip_line`; the file is
  append-only and is never rewritten or required to be deleted. A hit that is not already whitespace-collapsed and
  within the cap is regenerated.
  An append that finds a torn last line (parent killed mid-write) starts on a
  fresh line, so the partial fragment is a skipped line and the new record
  still loads. A worker that fails partway through a document returns an error
  record and nothing from that document reaches the sidecar; a restarted worker
  regenerates it, while a live worker retrying the same document reuses the
  gists it already completed (identity unchanged).
- Preflight (`model_config.validate_model_config`, run by `validate.sh` and the
  values mapper): `CONTEXTUAL_EMBED_ENABLED` is a strict boolean, and
  `true` requires both `CONTEXT_LLM_BASE_URL` and `CONTEXT_LLM_MODEL`; the
  ingest parent and each worker re-check (`require_context_llm`). Enabling the
  flag is supported with the identity above; it stays default-off.
- Model budget 256 completion tokens; deterministic `CONTEXT_MAX_CHARS`
  (500) cap with collapse-and-rstrip normalization; empty gists raise
  (never stored silent-empty).
- Cache file: explicit `CONTEXT_CACHE_PATH` (unset = sibling
  `<stem>.contexts.jsonl`); last-wins load, corrupt lines warn and
  regenerate; the parent is the single-writer appender (no lock); workers
  take a snapshot (sibling docs invisible by design); chunks scored
  sequentially.
- Fail-fast twice (parent pre-pool + worker defense-in-depth): hash mode
  with the flag on raises, missing context LLM raises, missing cache path
  raises.
- Stored in payload `context` (unindexed, observability only) and embedded
  **dense-only** — sparse stays raw terms (§7).

Contract tests: `tests/test_contextual.py`.

## 7. Embeddings (`embed.py`)

One `Embedder` (`dense`, `dense_query`, `sparse`, `sparse_query`) built once by
`build_embedder` — callers never branch on `embed_mode`. `dense` and `sparse`
encode documents; retrieval encodes queries only with `dense_query` and
`sparse_query`.

- Embed text: a header of product/version/doc_id, then title, heading path,
  optional context, and body, joined by newlines with falsy parts dropped.
  The contextual prefix sits between heading and body so chunk terms keep
  the tail position.
- **Asymmetry contract:** the **dense** leg takes the context
  (`embed_text.dense_embed_input`); sparse embeds the raw header/title/heading/body
  (`embed_text.sparse_embed_input`) — BM25 must match the terms operators type, never
  LLM prose. `embed_batch` sends exactly these strings, and the leg rule is under the
  rules version (§9).
- Hash leg (CI/dev): `[A-Za-z0-9]{2,}` tokens lowercased (1-char tokens
  dropped); `blake2b` buckets with `dense`/`spars` domain separators; dense
  `1.0+log(count)` L2-normalized, sparse raw counts with sorted indices and
  buckets mod 2³¹ (Qdrant applies IDF). `dense_query` is identical to
  `dense` — no prefix — and `sparse_query` to `sparse`. The hash dim is
  fixed at 256 so CI never depends on a vLLM dim.
- vLLM leg: lazy endpoint validation; 60s client timeout (operator key
  `EMBED_TIMEOUT_S`, 10..600, ingest Job only) with connect
  retries only (no POST retry); `POST {base}/embeddings` with `{model,
  input}`, results resorted by `index`.
- **Request bound:** `VllmEmbedder.dense` packs its inputs,
  in order, into POSTs of at most `embed_request_max_inputs` (16) inputs and
  `embed_request_max_chars` (48,000) total characters; an input longer than
  the character bound goes alone and whole. Request time grows faster than
  linearly with size at the site: a 128-chunk request (~396k chars)
  outlived the gateway's 95 s backend cut while 16 chunks took ~5 s with 4
  workers. Independent of `batch_size` (the upsert loop below); vectors,
  identity and `rules_version` are unchanged. Operator keys
  `EMBED_REQUEST_MAX_CHARS` / `EMBED_REQUEST_MAX_INPUTS` reach the ingest Job.
  Diagnostics (logger `embed`, counts and timings only, never text): a
  failed request logs `embed_request` / `error` at WARNING with its
  `inputs`, `chars`, HTTP `status` and `elapsed_ms`; one slower than half
  of `embed_timeout_s` logs `slow`; a call split into several requests logs
  one INFO `embed_requests` summary (`requests`, `max_request_ms`).
  A reply that does not hold exactly one vector for each input fails with
  `EmbedReplyMismatch` (counts only), in ingest and for a question: a vector
  is never stored or searched under another text.
- **Request streams:** `embed_request_streams` (1, operator key
  `EMBED_REQUEST_STREAMS`, 1..16, a site tunable of the ingest Job) is how
  many of one call's requests are in flight at once; at 1 they are sent one
  at a time, as before. Above 1 a thread pool owned by the call sends them
  over the worker's one HTTP client, and the vectors are put back in input
  order whatever order the responses arrive in. A failed request fails the
  call as before: no request starts after it, the requests in flight end,
  and the error of the first failed request in input order is raised, with
  no partial result. Above 1 the failure is reported only after the
  requests already in flight finish, and an interrupt waits for them too:
  both waits are bounded by the request timeout (`embed_timeout_s`); a wait
  for a busy endpoint (below) ends at once on an interrupt. Each
  request keeps its own diagnostics, and the
  summary gains `streams` (absent at 1; `elapsed_ms` is wall time). The
  endpoint sees up to `INGEST_WORKERS` times this many requests, and fewer
  when a call has fewer requests: one upsert batch (`batch_size`, 128) at
  the default bounds is about eight. The request bounds, the vectors,
  chunk identity and `rules_version` are unchanged.
<a id="embedding-endpoint-busy"></a>
- **Busy endpoint (429), ingest only** (`ingest/embed_busy.py`): an ingest's embedder waits and
  sends the same request again when the endpoint answers 429. The agent's embedder does not: a
  question fails at once. No other status, and no timeout, is asked again.
  - *How long:* what `Retry-After` asks for, as seconds or as a date (read against the pod's
    clock), 60 s at most at a time. Without a usable statement (absent, unreadable, zero, past)
    1 s, doubling to 30 s with each refusal of that request. A wait is up to a quarter longer
    than that, within the same limits, so that processes do not ask in step.
  - *Who waits:* every request stream of the process. After the pause one request asks; the
    others go when it is answered, and wait on when it is refused, so a pause never ends in a
    burst. Parse workers are processes and pause each on its own: at most `INGEST_WORKERS`
    requests ask after a pause.
  - *How long in all:* a request that has waited 5 minutes asks a last time and then fails as
    before: its document is an `error` record, the run goes on and ends unpublished. If the
    endpoint answered none of the process's requests in that time, its next requests fail at
    their first 429, until one is answered: an endpoint that refuses for good costs each worker
    5 minutes, not 5 minutes per document up to the Job's deadline.
  - *Meanwhile:* the upsert streams go on writing, the publish lock stays held (a file lock
    without an expiry), and no timeout runs: `embed_timeout_s` bounds one POST, not the wait
    between two. SIGTERM (a deleted Job, its deadline) and an interrupt end the wait at once.
  - *Logs* (logger `embed`, WARNING): one `{"action":"embed_wait","status":429,"seconds":...,
    "stated":true|false,"count":...}` per pause, `count` numbering the pauses of that process.
    A run that waited logs one sum before its `stages` line: `{"action":"embed_waits","waits":...,
    "worker_seconds":...,"gave_up":...}`, the pauses and their seconds summed over the
    processes, and the requests that failed on a 429. The seconds are also inside
    `worker_seconds.dense`. The sum lacks a document whose worker died.
  - Vectors, stored bytes, chunk identity and `rules_version` are unchanged: only the moment a
    request is sent moves. Fewer requests at once (`INGEST_WORKERS`, `EMBED_REQUEST_STREAMS`)
    is the remedy for an endpoint that is often busy.
- `dense_query` prepends `Settings.dense_query_prefix` when set — query
  vectors only, never document chunks.
- **Input bound:** `embed_max_input_chars` (default 0 =
  unbounded, the legacy behaviour — a 43k-character JCL statement is embedded
  whole). When set, `VllmEmbedder.dense` refuses a batch containing any
  over-bound text *before* the POST (`EmbedInputTooLarge`, counts only, no
  truncation), and `_parse_one` pre-checks the whole document before any
  context-LLM or embed call (allowing `context_max_chars` for a contextual
  prefix), so the refusal is the explicit per-document error of §9, never a
  partial or falsely complete ingest. Not an extraction rule; outside
  `rules_version` and the manifest. The operator key `EMBED_MAX_INPUT_CHARS`
  (1000..1000000) renders the same value into the ingest Job and the
  agent; unset keeps 0.
- The sparse BM25 model is a process-wide single (one-entry cache) loaded
  from `BM25_MODEL` (`Qdrant/bm25`); `BM25_CACHE_DIR` overrides the weight
  location (images set it to the baked `/opt/bm25`, unset = library
  default cache). `sparse` is FastEmbed's BM25 document encoder
  (term-frequency saturation, length normalization); `sparse_query` is its
  query encoder (each distinct term at weight 1; Qdrant applies IDF), so a
  repeated query term is not weighted like a document's. Weights and lengths
  are the library's defaults (k 1.2, b 0.75, average length 256).
- <a id="bm25-words"></a>**The words BM25 reads.** Both encoders get their text through
  `embed_text.bm25_text`, for stored chunks and for questions alike. The encoder
  lower-cases, splits at everything but letters, digits and the underscore, drops
  English filler words and cuts word endings. Three things are changed before it:
  - `IF`, `THEN`, `WHILE`, `UNTIL`, `AND`, `OR`, `NOT`, `NO`, `ON`, `OFF`, `ALL`,
    `ANY` and `HAVING` written in capitals are kept as terms of their own (they are
    operators and conditions in JCL, REXX and commands); in small letters they are
    dropped as filler. `DO`, `WHEN` and `WHERE` are dropped in both, because a
    question typed in capitals holds them as filler;
  - "data set" (also with a hyphen or a line end, and in the plural) and "dataset" each
    gain the other spelling;
  - a Hebrew letter that touches a Latin letter or a digit is parted from it, so
    `בPARMLIB` holds the term `PARMLIB`.
  The dense leg, the stored `text` and hash mode are not touched, so a change here embeds
  nothing again and moves no chunk id. The function is under the rules version: the
  contract's `extraction_rules` field refuses an index made with other words
  (`sparse_model` and `sparse_weights_revision` do not name them).
- Timeouts: embed calls 60s (`embed_timeout_s`); ingest-side Qdrant calls
  use a 120s timeout vs 30s on the query side — split because the call
  shapes differ.

Contract tests: `tests/test_hash_embed.py`, `tests/test_contextual.py`
(dense-only), `tests/test_embed_budget.py`, `tests/test_failfast.py`.

## 8. Qdrant load (`qdrant_io.py`)

How passages become points, what a point stores and who reads it, and how the copy, the writes and
the content seal can be made faster.

### Collections and indexes

- A data collection has three vectors: `dense` (cosine, on disk, HNSW `m=16` and `ef_construct=128`,
  with a [quantized copy](deploy.md#dense-quantization) in memory), `bm25` and
  [`bm25_headings`](#heading-entries) (IDF, index on disk). Its control collection
  `<collection>__completions` is configured alike, always with INT8, and holds dummy vectors.
- Payload indexes are created before the first point, because a filter without one reads every
  point. Keywords: `vendor`, `product`, `version`, `doc_id`, `chunk_type`, `message_ids`, `members`,
  `system_codes`, `sha256`, `source_rev`, `access_label`. Integers: `page_start`,
  `reading_position`.
- <a id="dotted-name-phrase-index"></a>`INGEST_TEXT_PHRASE_INDEX_ENABLED=true` (default off) adds a
  full-text index on `text` (words, lower case, phrases), which the [dotted-name
  phrase](retrieval.md#dotted-name-phrase) and the [name sweep](retrieval.md#name-sweep) need. A
  serving generation without it is copied into one that has it; nothing is embedded. Unsetting the
  key removes no index.

### What a point stores

| Field | What it is for |
|---|---|
| `vendor`, `product`, `version`, `doc_id`, `chunk_type`, `message_ids`, `members`, `system_codes` | Search filters and citations |
| `title`, `heading_path`, `page_label`, `page_start`, `page_end`, `text` | Citations and the prompt. Pages count from 0, `page_end` is included; a point without it covers one page |
| `source_rev`, `sha256`, `rules_v` | [Identity](#identity-contract): refresh, skip, deletion |
| `dense_input_sha256`, `reading_position`, `access_label` | Below |
| `printed_page`, `edition` | Only when read from the manual (sections 2 and 4); the citation shows `printed_page` |
| `embedded_version` | Only when the embedded header names another version than `version`; empty for none. Read it through `embed_text.embedded_version` when rebuilding the embedded text |
| `units` | Only for code, tables and control statements: `[start, end, kind]` spans of `text` that a prompt must not cut |
| `context` | Only with [contextual prefixes](#6-contextual-prefixes-contextpy); never searched or shown |
| `text_kind`, `header_*` | Only for [text documents](#text-documents-text_docpy) |

A new field belongs into `payload.point_payload`. That is a rules module, so the field costs every
installation one new embedding of its whole corpus: put several such changes into one release.

The point id is the [chunk id](#4-chunking-chunkpy). Points go out in batches of `batch_size` (128;
16 to 256), each waited for and none retried here, since a rerun writes the same ids. Copies are cut
by bytes: 1,000 points of 4,096 dimensions are about 52 MB of JSON, and Qdrant accepts 32 MiB. They
stay under `ingest_copy_request_bytes` (24 MiB; 1 to 32).

<a id="dense-input-digest"></a>
**`dense_input_sha256`** is the SHA-256 of the exact text that was sent for the dense vector:
header, title, heading path, contextual prefix if any, body. Only [dense reuse](#dense-reuse) reads
it. It says nothing about what the embedding server does with the text, such as a prefix, a
truncation or other weights.

<a id="reading-position"></a>
**`reading_position`** is the place of a passage in its document, 0 to n−1 without a gap, across
sections and pages. It is not the `ordinal` of the chunk key and never part of an identity. The
[reading window](agent.md#reading-window) of an answer reads it.

<a id="heading-entries"></a>
**`bm25_headings`, for headings without text.** A chapter title with only topics below it stands in
no passage of its own, so its words are lost among those of the topics. Each passage therefore
stores its words a second time. In that copy, the first passage below such a heading gives the words
of the heading the weight they would have in a passage that holds nothing else.

- It is never a point. An entry has no id and no payload, so no count, listing or export can return
  it, and it is replaced, copied, sealed and deleted with its passage.
- It is a vector of its own, because Qdrant counts words per vector name: inside `bm25` the entries
  would move every score.
- Only a search with `RETRIEVE_HEADING_ENTRIES_ENABLED` reads it
  ([retrieval](retrieval.md#heading-entries)). It costs about 2 KB for a passage of 100 words, on
  every replica.

<a id="access-labels"></a>
**`access_label`** is one label per document, stored so that a later release can limit documents per
group without a rebuild. **It protects nothing: no search, answer, page read or listing looks at it.
Keep restricted documents out of the corpus.** The file `access-labels.conf` in the corpus root
names folders ([how to write it](install_and_ops.md#adding-documents)); the deepest listed one
decides, and a document under none has `everyone`.

- A changed label is not a changed document: it is no input of an id, an embedded text, a digest or
  a fingerprint. The next ordinary run sets it in a copy of the serving generation, never in place,
  because the seal covers it.
- One writer: `payload.point_payload` stores `everyone`, and the stage `access_labels` sets every
  other label after the last document and before the seal.
- A point without the field is older than the field, never open to all. A later filter must refuse
  it.
- The run refuses (`access_labels_refused`) where documents would become `everyone` unnoticed: a
  listed folder is missing or holds no document, equal files have two labels, or the file is gone
  while the serving generation holds labels.
- Not noticed: a misspelt label, a folder that nobody listed. So every run, a dry run too, logs
  `action: access_labels` with the number of documents per label.
- A generation sealed before the file changed switches with its old labels and logs
  `result: outdated`; the next run corrects them.

### Completion markers

The control collection holds one marker per published revision of a document: the proof that all its
passages are stored (`completion.py`). It also holds the representation contract, the publication
receipt with the content seal, the source catalog and a tombstone.

- Written last: after every batch is acknowledged and the stored points are read back (number, ids,
  text digests, `sha256`, `rules_v`).
- Deleted first: a refresh removes the markers of every revision it will delete, and then the
  points. A stop in between leaves a document to be ingested again, never a marker over half of it.
- Bound to one collection, document, revision and generation. A marker copied into a new generation
  still names the old one and certifies nothing there.

### Faster copies, writes and seals

These keys change how bytes move, never what is stored: points, seals and checks are the same at
every value, and setting one never starts a build. [deploy.md](deploy.md#page-workers) says what
each does, what it costs and how to go back. A change to the code must keep the following.

<a id="page-workers"></a>
**`INGEST_SEAL_READERS`, `INGEST_COPY_STREAMS`:** worker processes read or copy pages. The ingest
process alone lists the ids, keeps their order and checks them, so the seal does not depend on the
workers. One failed page fails the whole pass, and a lost worker (`PageWorkerLost`) stops the run;
it must never read as a changed seal. Each pass logs `action` `seal_read` or `copy` with `workers`,
`points`, `seconds`.

<a id="seal-schema"></a>
**`INGEST_SEAL_SCHEMA`:** a new seal hashes vectors as JSON text (1) or as 32-bit values (2). A
stored seal is always checked in its own schema, so kept generations stay valid. In schema 2 a
vector goes in as 32-bit values only when these alone give back every number that Qdrant sent; any
other stays text and is counted in `text_vectors`. So nothing is rounded and no two contents share a
seal. `seal.py` owns the byte layout, which may not change under the same number.

<a id="seal-schema-going-back"></a>
Set 2 only when every agent runs a release that knows the key. Before going back to a release that
does not, set 1 and publish once with a run that builds (a changed document or `--reingest`). Over a
serving generation sealed in 2 that release answers 503 `representation_unavailable` and its ingest
stops with `invalid or unsupported build control record`. Nothing is damaged. Kept generations
sealed in 2 are no way back for it.

<a id="seal-text"></a>
**Seals in schema 1 (no key)** hash the numbers of a dense vector as the server wrote them, without
parsing. Whatever does not have exactly the proven form is read again through the client, and so is
the rest of the pass: `action: seal_text`, `result: decoded` with `reason` `client`, `envelope`,
`point` or `vector`. The seal is the same either way.

<a id="copy-passthrough"></a>
**`INGEST_COPY_PASSTHROUGH`** copies each page as the bytes that Qdrant sent, with the same rule for
anything else (`action: copy_passthrough`, `reason` `client`, `envelope`, `point` or `size`). An
error is raised, never a reason to fall back. Requests are filled up to `ingest_copy_request_bytes`,
which must stay below the request limit of the server.

<a id="direct-writes"></a>
**`INGEST_DIRECT_WRITES`** sends the request that the client's `upsert` sends, without its search
through every vector value for texts to embed. When a new client version changes that request a test
fails, and a run falls back to `upsert` (`action: direct_writes`, `result: client_upsert`, `reason`
`client` or `pin`).

<a id="uncompressed-reads"></a>
**`INGEST_UNCOMPRESSED_READS`** asks for answers without gzip, as the agent always does. It holds
for every request of the ingest process and its page workers, not for the peers' placement check or
the generations command.

<a id="server-side-copy"></a>
**`INGEST_COPY_SERVER_SIDE`** lets each peer fill its shards from its own stream of the serving
shard (`PUT /collections/<new>/shards/<n>/snapshots/recover?wait=true`; `server_copy.py`).

- **Proof before use.** A stopped request can leave a replica active and empty. So the copy counts
  only when each peer, asked itself, shows a healthy cluster of exactly the listed peers, every
  shard active, and the counts and ids of the serving generation.
- **Only the proven layout:** at least two plain `http://` endpoints in `QDRANT_PEER_URLS`, every
  peer with every shard, equal collection settings. Else the points API copies
  (`action: server_copy`, `result: fallback`, `reason` `peers`, `scheme`, `cluster`, `layout` or
  `config`).
- **The mark.** Before the first request the state file gets `"server_copy": "started"`, and only a
  passed proof removes it. A run that finds it sends every request again, whatever the key says: the
  server finishes a request whose sender is gone, and only the answer to a later one shows that it
  has ended.
- **Failure.** After three tries the run ends with
  `the server-side staging copy could not be completed; nothing was deleted: run the ingest again`.
  So does every later run until the cause is gone or the build is given up
  ([how](deploy.md#server-side-copy)). An earlier release does not know the mark: finish or remove
  the build first.
- **Deleted text comes along,** because files are copied. A build that must be free of retired text
  is made without the key.
- The writer key travels in the request body, to the peer that already receives it, and is never
  logged.

## 9. Orchestration (`run_ingest.py`, `inventory.py`)

How one run decides what each document needs, builds a new generation beside the serving one and
switches to it.

Every real run is a publication: it writes a new collection (a generation) and moves the alias to it
at the end, so search never sees half a change. What must be true at every switch is the
[publication contract](#publication-contract).

`--dry-run` only parses and chunks: no embedding, no Qdrant. Only it takes `--limit`, since a
publication answers for the whole folder. Parsing and embedding run in a `spawn` process pool,
because hash embedding holds the interpreter lock and threads would run it one after another;
checks, deletes and writes run in threads.

### Rules version

`rules_v` says which extraction rules made a stored point: the first 16 hex digits of a SHA-256 over
the bytes of `regexes.py` and of `ibm_pdf.py`, `chrome.py`, `chunk.py`, `entries.py`, `classify.py`,
`walk.py`, `identity.py`, `payload.py`, `text_doc.py` and `embed_text.py` in `ingest/`.

- Any edit to one of these files, a comment included, changes it, and the whole corpus must then be
  read and embedded again (`--reingest`).
- What decides which text or field is stored or embedded belongs into one of them, and they import
  no other module of the package. Elsewhere a change would leave the points of unchanged files as
  they were, and nothing would report it.
- An ordinary run over a generation of other rules stops with `extraction-rules mismatch` before any
  write. Points without `rules_v` or without a source revision are refused with `--reingest` too:
  build that corpus into a new collection.

### Skip, carry or embed

The plan gives each document one of three outcomes. None rests on the inventory alone: a completion
marker and the stored points (number, ids, text digests) must agree with it, so a wiped, restored or
half written collection is ingested again.

| Outcome | When | What happens |
|---|---|---|
| skip | File bytes, `rules_v` and representation are unchanged, and a marker for this very generation verifies | Nothing |
| carry | The same, but the marker belongs to the serving generation that this one was copied from | The copied points stay; a new marker names the old generation in `carried_from` |
| embed | Anything else | Parse, embed, delete the old points, write, read back, then write the marker |

A carried document keeps vectors that this run did not compute. So carry needs proof for the whole
copy first:

- no attempt of this build ran with `--reingest` (the publish state remembers it);
- the copied data equals what the content seal of the serving generation covers, vectors included;
- the representation contract is committed and equal to this run's; a changed query prefix alone
  already prevents carrying.

When the second or third fails, the log says `action: carry`, `result: disabled` with `reason`
`seal` or `contract`, and every document is embedded.

<a id="carry-batch"></a>
[`INGEST_CARRY_BATCH`](deploy.md#carry-batch) writes the markers of that many carried documents in
one request. A crash can leave one old marker per document of the batch; it certifies nothing, and
the next carry or refresh of the document removes it.

### Refresh lineage rule

A changed file replaces exactly the revisions that the inventory names for its path, whatever
`doc_id` they are stored under.

- A path's lineage is the `source_rev` of its latest record and of every `upserted` or `skipped`
  record, less those that another path names or holds in this run. So keep the `--progress` file:
  without it a run adds revisions and replaces none.
- The revision being written is replaced under every `doc_id`, because other extraction rules can
  read another number from the same bytes.
- Another revision of the same `doc_id` stays when a marker verifies it, and then stops the switch
  until `--retire-doc` names it. Points without such a marker are what a crash left and are deleted.

**After a lost progress file** a document that now has other labels has no lineage, so its old
revision stops the switch. Restore the file if a copy exists. Otherwise [remove the recorded
build](#unpublished-build) and run with `--retire-doc DOCID@SOURCEREV --authorize-from-catalog` (in
the Job `INGEST_AUTHORIZE_FROM_CATALOG=true` beside `INGEST_RETIRE_DOCS`). That accepts a revision
which the sealed catalog of the serving build lists and a marker verifies. Refusals:
`retire_catalog_requires_retire_doc`, `retire_not_in_catalog`, `retire_not_committed`.

<a id="what-a-publish-run-builds"></a>
### What a publish run builds

The run decides under the publish lock, in this order:

1. **A build that is already recorded** for the same inputs goes on, held or not, in the form it was
   created with. One recorded for other inputs refuses: finish it or [remove
   it](#unpublished-build).
2. **`--reingest` asks once.** When the build it forced is published, a record beside the inventory
   says so. A next run with the flag still set builds nothing (`reingest_already_published`) or,
   over a changed corpus, refuses. The first successful ordinary run clears the record.
3. **The serving generation has other inputs:** a new generation is built. Over other extraction
   rules that takes `--reingest`; an ordinary run refuses before any write, so that the earlier
   release can still ingest.
4. **The serving generation has the same inputs:** `--reingest` or a retirement builds a repair
   generation beside it. A changed `DENSE_QUANTIZATION`, a missing phrase index or a changed [access
   label](#access-labels) builds one by copy and carry, embedding nothing. Otherwise the run checks
   the serving generation, writes nothing and ends with `already_live`.

A change of key never asks for a new embedding: such a build is unforced even while a spent
`--reingest` is still set (`reingest_spent`).

The inputs are two fingerprints in the generation's name: the representation with the
`--vendor/--product/--version` labels, and the walked files. The second covers path strings, so the
same folder under another mount path makes another generation. When a kept or retired generation
already has the name, a number is added: a published generation is never written again.

With `INGEST_HOLD_BEFORE_SWITCH=true` the run stops with exit 0 once the new generation is sealed
and checked (`publish_held`). The same run without the key switches to it and builds nothing.

### Copying the serving generation

A new generation starts as a copy of the serving one, points and control records, so that unchanged
documents need no embedding. The copy goes through Qdrant's points API and compares the ids
afterwards, because a snapshot of one peer does not hold every shard; with
[`INGEST_COPY_SERVER_SIDE`](#server-side-copy) the peers copy instead. The representation contract
is copied with its state (pending or committed) and never computed again: a run under a changed
representation would otherwise certify copied vectors as its own.

<a id="rebuild-copy"></a>
**A `--reingest` over other extraction rules copies no point**, since it would replace each one. It
first reads `doc_id`, `source_rev` and `rules_v` of every serving point. When a marker accounts for
each, only settings, payload indexes and control records are copied (`action: rebuild_copy`,
`result: skipped`, `staging_mode: uncopied`). Otherwise the points are copied too (`result: copied`,
`reason` `point_without_rules_version`, `point_without_revision` or `unmarked_point`).

- A served document that the run neither read nor retired still stops it: at the start where that is
  [known then](#refused-before-embedding), else when the contract is committed, through the copied
  marker.
- Until such a build is sealed, the publish state holds `uncopied`. An earlier release takes every
  new generation for a full copy and would publish it with documents missing; on that field it
  refuses.

<a id="interrupted-copy"></a>
**A copy that a stopped run left unfinished** is finished by the next ordinary run
([`INGEST_FINISH_INTERRUPTED_COPY`](deploy.md#interrupted-copy), on by default), so the build still
carries. It writes every serving point again by id, but only when nothing else can have written into
the new generation: no ingest marker there, and every id one of the serving generation's. The log
says `action: interrupted_copy` with `result`:

- `finished`;
- `kept` with `reason` `ingest_write`, `foreign_points` or `ids_differ`: left as found, and every
  document is embedded;
- `failed`: the run ends with
  `the interrupted staging copy could not be finished; nothing was deleted: run the ingest again`.

When someone moved the serving alias since the crash, the run refuses with
`live target no longer matches the recorded build predecessor`: [remove the recorded
build](#unpublished-build) and run again.

### The publish state file

Which files beside the inventory (`--progress`) carry a publication from one run to the next. All
publishers of an alias must use the same directory: the lock works only there.

| File | Holds |
|---|---|
| `publish-<alias>.lock` | The publish lock; a second publisher refuses. A dead process holds none |
| `publish-<alias>.json` | The unfinished build: its inputs, predecessor, approved retirements |
| `publish-<alias>.forced-published.json` | The build that a `--reingest` already published |
| `publish-<alias>.dense-reuse.jsonl` | Reused and embedded passages per document |
| `<progress>.lock` | One ingest per inventory |
| `snapshot-disposal-<alias>.jsonl`, `data-disposal-<alias>.jsonl` | Who removed what, and when |

<a id="publish-state-version"></a>
The state file has version 2, and version 3 while it holds a field that an earlier release must not
ignore: `uncopied` ([above](#rebuild-copy)) or `deferred_optimizers`
([below](#deferred-optimizers)). An earlier release refuses version 3 (`unrecognized publish state`)
before any write. The field leaves the file as soon as its danger is over. A new field of this kind
must do the same.

A rerun must ask for the retirements of the recorded attempt, because they authorise a deletion. A
damaged record refuses and stays as it is. A generation in Qdrant that no state file records is
never continued: [remove it](#unpublished-build).

### Optimizers and index building

<a id="deferred-optimizers"></a>
While Qdrant builds indexes during a load, the memory of a peer grows with every point written and
is given back only when the writing stops, which has killed peers at their limit. So the run turns
the optimizers of the new data collection off before its first write and on again after its last
([`INGEST_DEFER_OPTIMIZERS`](deploy.md#deferred-optimizers), on by default).

- Only the new, unsealed data collection: never the serving one, never a control collection.
- The old `max_optimization_threads` goes into the state file (`deferred_optimizers`: `"auto"` or
  the number) before the request that turns them off. So every rerun can restore it, with the key
  off too.
- The stage `index_build` restores the value and waits until every peer reports `green`, at most
  `ingest.index_build_wait_s` (default 7,200 s). Nothing is checked, sealed, held or switched
  before, because a generation left without optimizers would never get its indexes.
- When the time is over the run ends with
  `the new generation's indexes were not built in time; nothing was deleted and the alias did not move: run the ingest again`.
  The rerun waits again and embeds nothing.
- Log: `action: optimizers` (`result: deferred`), then `action: index_build`, once a minute with
  `result: waiting` and at the end with `ready` and `waited_s`. A peer that restarted gets the
  request again (`resent`).

<a id="deferred-optimizers-measured"></a>
Measured once, on generated vectors with one peer under a 3,000 MiB limit: a publish of 102,000
points into one shard was killed at 2.81 GiB with the key off and peaked at 1.75 GiB with it on. Not
measured: real embeddings, production sizes, more than two peers.

<a id="swap-index-wait"></a>
[`INGEST_SWAP_INDEX_WAIT_S`](deploy.md#swap-index-wait) waits once more just before the switch,
until every peer is `green` or the time is over, and then switches either way
(`action: swap_index_wait` with `ready`, `waited_s`, `bound_s`). It is a wait, never a refusal.

<a id="dense-reuse"></a>
### Dense reuse

After a change of the extraction rules everything is embedded again, although most passages give the
model the same text as before. With [`INGEST_DENSE_REUSE`](deploy.md#dense-reuse) at `reuse` the
rebuild takes such a vector from the serving generation instead; `report` only counts what it could
take. Decision and limits: [ADR-0023](adr/0023-dense-reuse-across-rules-change.md).

Only a run with `--reingest` does this. It takes a vector when the point id and the stored
[`dense_input_sha256`](#dense-input-digest) equal its own, and only after two checks at its start:

1. The serving generation has the same embedding recipe, dense size and distance, but other
   extraction rules. Else: `no_live`, `manifest_differs`, `vector_config_differs`, `rules_equal`.
2. The endpoint still gives the stored vectors. 200 stored inputs, the 100 longest and 100 at
   random, are embedded again; at least 150 must be usable, their median cosine at least 0.9995 and
   their minimum 0.99. Else: `no_digest`, `guard_unusable`, `guard_failed`.

When a check fails, every document is embedded. Sparse vectors are always computed.

<a id="dense-reuse-take"></a>
- After each document up to 8 taken vectors are read back and compared. A difference, or a resumed
  attempt that may no longer reuse, revokes reuse: the next attempt deletes the build's markers and
  embeds every document. That build never reuses again.
- When a resumed attempt cannot run its check (no answer from the endpoint), it stops and keeps what
  is done (proposed): one failed request must not cost the whole embedding.
- Log: `action: dense_reuse` (`mode`, `live`, `result`, `reason`, `guard`), `dense_reuse_doc` per
  document, `dense_reuse_done` with the counts, `dense_reuse_revoked`,
  `dense_reuse_markers_dropped`.
- The publication receipt keeps an object `dense_reuse` (`source`, `source_build`, `documents`,
  `reused`, `embedded`, `guard`, and `chain`, the number of such builds in a row).
  `generations.sh list --format json` shows it.

### Retired documents

Corpus deletions are NOT swept: a missing file is no request to remove its document, because a
folder can be incomplete by accident. The run refuses until the file is back or `INGEST_RETIRE_DOCS`
(`--retire-doc DOCID[@SOURCEREV]`) names the document. [Operator
steps](install_and_ops.md#retire-and-delete).

- Separate entries by commas or newlines, never by spaces: a revision can hold spaces.
- A retirement is planned from the inventory under the publish lock and applied to the new
  generation only. A file still in the folder, an unknown id or a revision the inventory does not
  know refuses before any write. Retiring one revision leaves the others.
- The text remains in older generations, in snapshots and in the files of the new generation until
  these are disposed of. A server-side copy carries it on.

A retired document whose file comes back is served again by the next ordinary run. The run that
makes it live says so once: a WARNING line with `path`, `doc_id`, `alias`, `physical` and
`action: retired_document_returned`, and `retired_returned` in its `publish` line. Not reported: a
retired revision whose document still serves another one, and any return after the inventory was
lost.

### Rollback / disposal

Nothing old is deleted by itself. Every published generation, its `__completions` control collection
and the snapshot taken before each switch stay until an operator removes them.

- **Going back:**
  `sh scripts/airgap/retire_legacy.sh --rollback --confirm mainframe_manuals --to <generation>` is
  the one supported way to point the alias back, while no ingest runs
  ([steps](install_and_ops.md#going-back)).
- **The commands below** run at the site as `sh scripts/airgap/generations.sh <command>`
  ([launcher](deploy.md#generations-job)) and on a development host as
  `python -m rosetta.ingest.generations <command> --progress <inventory>`. `--progress` must be the
  inventory the alias was published from: the lock and the state file lie beside it.
- Everything that deletes is a dry run without `--execute` and takes the publish lock with it. Exit
  0: done; 4: refused, with a code `E_...` and what to do; 3: Qdrant or a file could not be read.

<a id="retained-generations"></a>
**`list`** only reads. It shows each build with its phase, id, points and every snapshot on every
peer, and for a build that was never published whether the next ingest finishes it or
`dispose-unpublished` removes it. Phases: `live`, `retained`, `sealed` (held or stopped),
`retiring`, `retired`, and for damage `inconsistent`, `data-missing`, `tombstone-invalid`. Qdrant
reports no disk size of a collection, so none is shown.

**`dispose-snapshots --build-id <uuid>`** deletes the data snapshots of a kept build. The build
stays and can still be gone back to. The newest `--keep` kept builds are protected (default 1, never
0), and snapshots of control collections are never deleted.

<a id="unpublished-build"></a>
**`dispose-unpublished --collection <name>`** (proposed) removes what a refused, stopped or
abandoned run left: the state file, the data, the control collection and their snapshots
([steps](install_and_ops.md#remove-an-unpublished-build)). Never published means that no alias names
the collections and no tombstone is stored; a publication creates both aliases in the call that
moves the serving one. The state file goes first, so that no run continues half a build. The control
collection goes last, so that `list` still names what is left.

<a id="data-disposal"></a>
**`dispose --build-id <uuid>`** deletes the data of one superseded build: data collection, data
alias, data snapshots. Its control collection, control alias and a tombstone stay; they keep the
name taken and tell readers that the build is gone.

- It refuses the serving build, the newest kept ones and any that the state file names. Each kept
  build must still match its content seal, or it would be no way back.
- Every reader is stopped meanwhile, because Qdrant has no lock a reader could hold. The launcher
  does that and passes `--readers-stopped <UTC time>` ([expected
  outage](deploy.md#data-disposal-launcher)). `--execute` also needs `--plan-digest` from the dry
  run and `--recovery-ref <ticket>`, because nothing brings the data back.
- Deploy order: an agent that refuses tombstoned builds first, then the disposal. The constant
  `READERS_REFUSE_TOMBSTONED_BUILDS` states that for this release's agent (else
  `E_READERS_UNAWARE`); it is set only together with that reader.

| Step | What it does |
|---|---|
| S1 | Reads the serving alias again, then stores the tombstone `retiring` |
| S2 | Reads the aliases again and deletes the data alias |
| S3 | Deletes each data snapshot on the peer that holds it; a deleted collection would leave the files behind, unlisted |
| S4 | Deletes the data collection; every peer must confirm |
| S5 | Sets the tombstone to `retired` |

The tombstone alone decides how a stopped disposal goes on: the same command continues from it, and
the keep rule no longer applies. Until then no other build is disposed of (`E_RETIRING_PENDING`). A
kept build that has stopped matching its seal is only a warning then (`W_KEPT_UNVERIFIED`). The
tombstone breaks the seal of the control collection on purpose: such a build is never a way back.

<a id="tombstoned-serving-build"></a>
**A `retiring` tombstone on the serving build** appears only when someone moves the alias between
the read and the write of S1. S2 then refuses (`E_LIVE`) and nothing is deleted. Search and answers
go on; exact reads of the build answer 404, the agent logs `serving_build_tombstoned` and `/healthz`
shows `serving_warning` ([serving gate](agent.md#serving-contract)). Do one of these:

- **The move was a mistake:** point the alias back at the build in the dry run's `PLAN live` line
  and run the same `--execute` command again.
- **The build is to keep serving:** delete the tombstone by hand. Do it only while `list` shows the
  build `retiring` and serving, with its data alias and data collection present, and while nothing
  publishes or disposes. Never do it for a `retired` one. `KEY` is the full-access `api-key` of the
  `<release>-apikey` Secret, `<control>` the build's `__completions` collection, and
  `$KC -n "$NS" port-forward svc/<qdrant> 16333:6333` runs in a second terminal. Afterwards `list`
  shows `live` and no tombstone.

  ```sh
  ID=$(python3 -c 'import sys, uuid; print(uuid.uuid5(uuid.NAMESPACE_URL, "retirement-tombstone|" + sys.argv[1]))' <control>)
  curl -fsS -X POST -H "api-key: $KEY" -H 'Content-Type: application/json' \
    "http://127.0.0.1:16333/collections/<control>/points/delete?wait=true" -d "{\"points\":[\"$ID\"]}"
  ```

### Documents that are refused

One bad document never stops the others. It gets an `error` record with a fixed text, the run ends
with exit 1, and nothing is switched.

| Record | Cause and remedy |
|---|---|
| `doc_id_hidden_characters` (`DocIdRefused`) | The file name holds control, direction, zero-width or tag characters. Rename the file; it is not cleaned, because the name is the document's identity |
| `DocumentTooLarge`: `pdf_bytes`, `pages`, `chunks` | Over `ingest_max_pdf_bytes`, `ingest_max_doc_pages` or `ingest_max_doc_chunks` (0: no bound), each checked before the work it limits |
| `DocumentTooLarge`: `text_bytes`, `text_line_chars` | A text document over `ingest_max_text_bytes` (8,388,608), or a line over `ingest_max_text_line_chars` (16,384), which would become one oversized embedding input |
| `EmbedInputTooLarge` | A passage over `EMBED_MAX_INPUT_CHARS` ([section 7](#7-embeddings-embedpy)) |
| `empty` | No text was found, as in a scan without recognised text |

[Reading problems](#1-discovery-and-vendor-inference-walkpy) and [text
documents](#text-documents-text_docpy) have their own codes. When the run was also changing the
representation, the contract stays pending and only `--reingest` goes on with it.

### Workers, exit code and logs

- **Workers:** `INGEST_WORKERS`, by default the usable CPUs less one (affinity and cgroup quota
  counted), at most twice the CPUs of the node. More workers than CPUs can help, because they wait
  for the embedding endpoint; memory is the limit. At most `max(2, 2 × workers)` documents are in
  work, so that slow writes never pile up vectors.
- **A worker that dies**, mostly for lack of memory, breaks the pool. The documents in work are
  parsed again one at a time (`parse_requeued`); the one that kills its worker alone gets the error
  record. When a whole window of them (at least three) does so in a row, the run gives up.
- **SIGTERM** stops the workers first, then the run (exit 143). The next run goes on from the
  inventory, which is only appended to: the latest record of a path counts, a torn line is ignored.
- **Records cross a process boundary**, so they hold plain values, never exception objects. Do not
  switch branches during a run: `spawn` imports the code again.
- **Exit code:** 1 when any document failed or was empty, with `--dry-run` too, else 0.
- **Logs** are JSON lines with ids, counts and times, never text or keys. Workers write to the same
  output, without `httpx2`'s line per request.

<a id="refused-before-embedding"></a>
### Refused before embedding

A run that its own end would refuse stops at its start with `refused_before_embedding`, before the
first write and the first embedding request, so that hours of embedding are not lost
(`early_refusal.py`). The log has one line per `reason`: `not_in_folder`, `other_labels`,
`file_refused`, `settings` ([what to do](install_and_ops.md#refused-before-embedding)).

- It applies to every run that builds, a resumed one included, not to a check of the serving
  generation nor to a sealed build.
- It only reads, and markers rather than points. It refuses nothing that the end would accept, and
  never replaces the checks of the end.
- Only the end finds: a document without text, the bounds on passages and embedding inputs, points
  without a marker, shard copies that are not active.

<a id="stage-timing"></a>
### Stage timing

Every run logs where its time went (`stage_timing.py`; always on; names, counts and seconds only).

- `{"action":"stage_start","stage":<name>}`: the last such line of a killed run names the stage it
  was in.
- `{"action":"stage","stage":<name>,"seconds":...}` with `collection` and the counts of the stage;
  `"failed":true` when an error left it.
- `{"action":"stages","result":"ok"|"failed","total_seconds":...,"unattributed_seconds":...,"stages":[...]}`
  at the end, with `failed_stage` after an error. The stages and the unattributed rest add up to the
  total.

```sh
oc -n "$NAMESPACE" logs job/ingest | grep -E '"action":"stage(s|_start)?"'
```

`documents` also sums the time of all its workers: `worker_seconds` (`parse`, `context`, `dense`,
`sparse`) and `stream_seconds` (`lock_wait`, `check`, `delete`, `upsert`, `verify`, `marker`). A sum
near workers × `seconds` means that these were busy all along: `dense` alone near it means that the
embedding endpoint is the limit. `dense_requests` counts its answers.

`copy` has `mode`, `points`, `control_points`, `readback_seconds` (the id check) and the summed
`read_seconds`, `read_requests`, `write_seconds`, `write_requests`. With the passthrough it adds
`passthrough_fallbacks`, with the server-side copy `server_copy_calls`, `recover_seconds` and
`server_copy_fallbacks`. The seal stages have `points` and, in seal schema 2, `text_vectors`.

| Stage | What it does | Grows with; keys |
|---|---|---|
| `scan` | Walks and hashes the folder | Bytes, volume speed |
| `identity` | Resolves every document id, refuses collisions | Documents opened |
| `resolve` | Lock, serving generation, state file, removals, early refusal | Files opened for the early refusal |
| `dense_reuse` | A new reuse build: the two start checks | Endpoint speed; `INGEST_DENSE_REUSE` |
| `copy` | Prepares the new generation; `mode` is `cloned`, `uncopied`, `fresh`, `reused`, `repaired` or `sealed` | Points × vector size; `INGEST_COPY_STREAMS`, `INGEST_COPY_PASSTHROUGH`, `INGEST_COPY_SERVER_SIDE`, `INGEST_DIRECT_WRITES`, `INGEST_UNCOMPRESSED_READS` |
| `carry_seal` | Compares the copy with the serving seal; decides carry | Points × vector size; `INGEST_SEAL_READERS`, `INGEST_UNCOMPRESSED_READS` |
| `preflight` | Collections, rules and representation checks | — |
| `plan` | Skip, carry or embed, per document | Documents, one payload pass |
| `carry_markers` | Writes the markers of carried documents | Carried documents; `INGEST_CARRY_BATCH` |
| `documents` | Parses, embeds and writes | `INGEST_WORKERS`, `EMBED_REQUEST_STREAMS`, `EMBED_REQUEST_MAX_INPUTS`, `EMBED_REQUEST_MAX_CHARS`, `CONTEXTUAL_EMBED_ENABLED` |
| `migration` | Proves every point and commits a new contract | Points, without vectors |
| `retire` | Applies removals | Points removed |
| `access_labels` | Sets changed [access labels](#access-labels) | Points of those documents |
| `index_build` | Turns optimizers on and waits for the indexes | Points per shard; `INGEST_DEFER_OPTIMIZERS` |
| `gates` | Checks shards, copies and peers | — |
| `verify` | Verifies every walked document | Points, without vectors |
| `catalog` | Writes the source catalog and reads it back | Documents |
| `seal` | Seals all content, writes the receipt | Points × vector size; `INGEST_SEAL_READERS`, `INGEST_SEAL_SCHEMA` |
| `seal_verify` | Checks a seal again (serving generation, sealed build) | The same |
| `index_wait` | The second wait for indexes | `INGEST_SWAP_INDEX_WAIT_S` |
| `snapshot` | Snapshot of the old generation on its server | Its size on disk |
| `swap` | Moves the alias | — |

<a id="identity-contract"></a>
## Identity contract and proof boundaries

Future full build IDs and retained exact references are proposed in the
[exact-evidence contract](evidence-contract.md#evidence-contract). They do not
change the existing identity formats described below in this documentation PR.

**Status:** implemented with unit evidence for the named identity functions;
complete publication safety remains partial.
**Decision owners:** `identity.source_rev_key`, `ibm_pdf.resolve_doc_id`,
`chunk.make_chunks`, `completion.representation_fingerprint` and
`publish.staging_name_for`.

| Identity / input | Producer → persisted state → consumers | Lifetime / distinction |
|---|---|---|
| Printed document identity | Parser → payload `doc_id` → citation formatting, family filters, eval | A printed family key is not a destructive revision selector. A text document's id is its file stem (§2, Text documents); its source revision, chunk ids and stored fields use the same mappings as a PDF's (a text document adds `text_kind` and its header-block fields), and neither is an input to any of them |
| Source revision | `source_rev_key` → chunk payload, inventory, completion → locks/deletes/refresh planning | Normalized labels and source content; mount location is not identity; labels containing `\|` are refused at ingest (§9) |
| Representation | `representation.build_manifest` and `compare_manifests` → fixed-ID contract and completion digest → ingest preflight, serving | `REEMBED_FIELDS` in code is the authoritative field policy; no second hash-field list here |
| Physical build/publication | `doc_generation_id`, publication fingerprints → physical collection, its completion collection, alias → reader gate | Deterministic naming binds inputs; it neither makes storage immutable nor serializes publishers |
| Query-only configuration | `compare_manifests` record-only classification → manifest/log evidence → query embedding/evaluation | Query-only drift can require evaluation without re-embedding stored documents |

**Preconditions/failures:** identity attestation is supplied by the model owner;
blank vLLM revision must fail even with force. Deduplication and collision checks
precede destructive work; revision-less (legacy) points fail rather than
deleting a sibling. Revision-separated UUIDs prevent cross-revision collisions, but two
writers of the same revision can still target the same points.
**Evidence:** `tests/test_ingest_identity.py`, `tests/test_ingest_revisions.py`
(including the closure pins: exact product/version filter partition plus
family-citation round-trip over coexisting revisions, and an event-ordered
threaded lock test proving same-revision exclusion with unblocked coexisting
revisions), `tests/test_representation.py::test_fingerprint_identity_policy`
pins identity behavior (revision, dimension and rules; record-only prefix), and
`tests/test_integration_sim.py::test_snapshot_restore_keeps_coexisting_revisions`
proves coexistence, server-side revision scoping, and snapshot-restore
rollback against a real server. They do not prove corpus-wide coverage or
concurrent publication safety; publication and lifetime gaps are
covered under [Completeness, publication and writer coordination](#publication-contract).

<a id="publication-contract"></a>
## Completeness, publication and writer coordination

**Status: partially implemented.** **Decision owner:**
`completion` verification, `run_ingest._commit_migration_representation`,
`publish.verify_searchable_coverage`, `publish.verify_all_complete`,
`run_ingest._run_publish`. Static inspection below was at
`d8d9ecb7a9a6f426529c715368b513926f6c5a96`; a later audit re-checked
`ff5ccba` and its commit-scope/legacy-attribution findings are
implemented with the tests named under Existing evidence.

**Required invariant:** all searchable points in a published generation are
attributable to verified generation coverage. A scan finding no stale completion
markers does **not** establish coverage of unmarked points. Per-walked-document
success does not establish coverage of retained, removed or unwalked data.

**Inputs and transitions:** source walk + wanted representation + prior physical
and inventory → resolve → prepare staging/metadata → ingest and verify documents
→ verify complete target and contract → publish alias → retain old target for
rollback. Producers are ingest/admin writers; persistent boundaries are data,
completion records, manifest, inventory and alias; consumers include serving,
readiness, retrieval, answer/chat/console, recovery tools and evaluation.

**Current behavior and limits:**

- `is_doc_complete` checks marker binding plus stored point counts/digests;
  vector/chunk length mismatches fail before load; zero chunks are explicit
  `empty`, never a successful document publication.
- Collection distribution: the corpus and completion
  constructors carry the explicitly selected policy
  (`QDRANT_SHARD_NUMBER` / `QDRANT_REPLICATION_FACTOR` /
  `QDRANT_WRITE_CONSISTENCY_FACTOR`) to creation verbatim. The air-gap
  production default is the checked-in 6/3/2 tuple, and the loader validates
  the complete effective tuple after explicit caller > operator file >
  `scripts/airgap/collection-policy.env` precedence; a partial override
  inherits the remaining preset values and local/one-node lanes select 1/1/1
  explicitly. An existing collection
  whose configured values differ from the selected policy refuses before
  load — examined read-only, never recreated or mutated. Unreadable live
  values are unknown, not mismatches, at this compatibility check; the
  strict production verifier (`scripts/verify_placement.py`,
  [deploy policy](deploy.md#collection-policy)) refuses unknown placement
  and checks actual per-shard active copies for the corpus plus control
  collection. Publication additionally re-checks the exact staging
  candidate's configured policy for both collections immediately before
  cutover (`publish.verify_staging_distribution`, also applied to the
  already-live re-verify): a missing, unreadable, or mismatched value
  refuses with the alias untouched and names the snapshot-gated migration,
  never a policy downgrade. Publication then enforces per-shard ACTIVE
  copies in process (`publish.verify_staging_placement`, same two call
  sites): every required shard of the staging corpus and control pair must
  hold RF ACTIVE copies on distinct peers observed through direct peer
  endpoints (`QDRANT_PEER_URLS`), with a healthy cluster verdict —
  degraded, recovering, unverifiable and unservable all refuse with the
  alias untouched while the old generation keeps serving. Zero observations
  never certify (RF>1 without peer endpoints fails closed); the explicit
  1/1/1 profile judges its single copy through its one endpoint. Because
  that refusal would come only after the whole build, a real run checks the
  same condition first (`run_ingest.placement_lacks_peer_endpoints`: an
  explicit policy other than 1/1/1 and no endpoint in `QDRANT_PEER_URLS`)
  and refuses before the corpus walk, any lock, parse, embedding request or
  Qdrant call, with a fixed message naming the key; nothing is written. A
  dry run publishes nothing and is not refused. Moving
  replicas to repair an under-replicated candidate remains the
  snapshot-gated migration slice, never automatic.
  Update staging preparation copies through the points API and is not
  limited by topology (with the [server-side copy](#server-side-copy) key on, each
  peer recovers the staging's shards from its own stream of live's, only on the
  layout that copy was proven on and the points API otherwise); no node-local
  snapshot is a restore point ([deploy](deploy.md#distributed-recovery)).
  Supply the comma-separated non-secret URLs via the operator env file or
  caller environment/Task variable (caller takes precedence). The launcher
  maps this to chart `ingest.peerUrls` and the ingest Job environment;
  runtime trims entry whitespace and uses the existing ingest credential.
  No endpoints are inferred; duplicate identities cannot establish RF copies.
- Representation migration writes `pending`, then commits after no document
  failures, `stale_completion_markers` finds no differently stamped markers,
  and the read-only scope proof attributes every searchable point to a verified
  walked document of this run (`verify_searchable_coverage`). This detects marked residue AND unmarked data. An
  explicitly approved removal planned under the target lock is excused at
  commit and enforced gone before the swap.
- `verify_all_complete` checks the walked inventory, rejects a present pending
  contract, a missing/unreadable/drifted final manifest on a walked corpus,
  and any searchable point no verified walked generation accounts for — a
  revision-less point never counts (read-only residue audit; explicit `--retire-doc` removals are the only
  deletions and are applied before verification).
- Distinct staging plus the alias update isolates ordinary cutover and forced
  repair under the coverage and writer assumptions below; the serving
  generation is never mutated in publish mode.
- Corpus deletion is not automatic garbage collection. On a disposable synthetic
  regenerated corpus, use an isolated fresh target; a delete-and-rebuild is
  destructive and is never an instruction to delete a live collection.
  Real-corpus recovery follows [its runbook](local-real-corpus.md).

**Coordination/lifetime assumptions:** serialize the **entire** resolve/prepare/
ingest/verify/publish interval across every writer/admin actor to the same target.
Publish mode holds one target-identified advisory file lock
(`publish-<alias>.lock` beside the progress file; an alias outside
`[A-Za-z0-9_.-]` gets a digest of the full alias appended, so distinct aliases
never share a lock or the `.json` build sidecar; the acquire also
takes the legacy sanitized-name lock after it, and refuses while a legacy
`.json` state exists: resume with the previous release or remove it explicitly) from staging resolution
through cutover; a second live publisher for the same target fails closed
(fcntl releases on process death, so a held lock means a live holder — locks
are never stolen). Same-alias runs must share the progress directory; a
pre-swap live recheck refuses a candidate overtaken by a lock-bypass writer
(different directory or host), without which the alias could swing back to
an older generation. The swap itself repeats that check after the
catalog/seal phase, immediately before its atomic alias call,
so a writer overtaken there refuses too; only the read-to-call gap remains.
Different progress directories stay unsupported. The inner build keeps its own progress lock; `_DocLocks`
only serializes revisions inside one process. Supported operation requires
operator-serialized jobs, not a claim of distributed lock enforcement. No HA
claim follows from a single-node run.

**Maintenance and rollback:** in-place ingest and `INGEST_ALIAS_PUBLISH` are
retired: every real run is a publication, any non-empty `INGEST_ALIAS_PUBLISH`
refuses via `RETIRED_KEYS`, and the builder refuses a real run without
a publication staging generation. A pre-publication collection that still
carries the logical name is unsupported and refused, never migrated. Any
operator repair outside ingest still requires quiescing writers and draining
affected readers first; setting a manifest pending or waiting a TTL alone does
not drain in-flight requests. Alias-mode repair is a normal
distinct-generation publish: the old physical keeps serving until the
verified atomic swap, and is retained afterward. Preserve a restorable backup
and the old physical **and its own metadata**. Alias rollback still needs
compatible settings and reader revalidation. Retain old state until readers
have drained; GC is an explicit operator action, never automatic. See
[serving lifetime](agent.md#serving-contract)
and [release recovery](release-verification.md#kind-acceptance).

**Existing evidence:** `tests/test_ingest_completion.py` checks per-document failure
boundaries; `tests/test_qdrant_io.py` checks corpus-constructor forwarding and
read-only distribution examination; completion-constructor policy checks live
beside the generation-scoping tests in `tests/test_ingest_completion.py`; `tests/test_ingest_publish.py` includes staging visibility, failed
swap recovery, pending/missing/drifted-manifest refusal, forced same-contract
repair as a distinct generation (no live mutation, resumable, reader-compatible
mid-build: `test_publish_force_same_contract_repairs_distinct_generation`,
`test_forced_repair_never_touches_live_during_build`,
`test_interrupted_same_contract_repair_resumes_recorded_build`,
`test_partial_walk_refuses_and_preserves_unretired_doc`) and rollback,
plus the retained-generation lifecycle: partial-walk refusal with
preservation, explicit retirement with rollback history, fail-closed unknown
and contradictory retirements, read-only residue audit, same-target writer
serialization, overtaken-publisher refusal, same-staging resume, retained
generation immutability, and the physical-target refusal
(`test_publication_refuses_a_generation_targeted_by_name`). The commit-scope
proof adds `tests/test_run_ingest.py::test_unmarked_searchable_point_blocks_migration_commit`
(a walk that does not account for an unmarked old-rules point refuses and preserves it) and
`test_ingest_publish.py::test_walked_doc_revision_less_point_refuses_without_deletion`
(attribution needs a verified revision, not a printed-doc_id match), plus the migration-with-retirement pair
(`test_publish_migration_with_explicit_retire_single_run`,
`test_publish_migration_retire_unapproved_stray_refuses`). Warm-cache mutation and
serving-reader draining remain open acceptance counterexamples; retain
independent expected membership and real client projection semantics.

<a id="metadata-contract"></a>
## Representation metadata outcomes

**Status: partially implemented.**
**Decision owner:** `representation.read_manifest_record`, its async counterpart,
`check_ingest_compatible`, `serving_outcome`, and the final publication check.
**Inputs/producers:** operator-attested wanted contract and ingest-written
manifest envelope → `<physical>__completions` → ingest, publication, reader gate.

| State / observation | Required decision and currently visible distinction |
|---|---|
| Explicitly empty/bootstrap | Establish no searchable data; readiness may allow bootstrap, requests still refuse |
| Compatible committed | Eligible under the coverage/lifetime preconditions, not proof of those preconditions |
| Record-only drift | Existing policy permits reads; record and evaluate query behavior |
| Pending | Refuse serving/ordinary skips/publication; a forced retry of the same bound alias build can verify completed document checkpoints, never promote merely on startup |
| Missing on a populated target | Must refuse certification; serving classifies legacy; final publication guard has the gap above |
| Corrupt | Must not authorize a populated target; decoder folds malformed records into absent/legacy |
| Unsupported schema/state | No dedicated unsupported outcome: a schema-version mismatch compares as re-embed drift; an unfamiliar envelope state is noncommitted/pending |
| Unreadable store | Must not authorize a populated target; sync manifest retrieval folds fetch errors into absent (existence-check errors can propagate), async serving reports unknown |
| Representation drift | Refuse until approved re-embedding migration; force never supplies missing model attestation |

The desired distinctions above are not new implemented enum values. Missing,
corrupt, unsupported and unreadable must stay separate in diagnosis even where
current helpers collapse them. No new schema or defaults are introduced here.
`begin_manifest` can retain an already committed same-contract record during
forced repair; pending is not a universal mutation barrier. Cached validation
has the [reader contract's limits](agent.md#serving-contract).

**Evidence:** `tests/test_representation_gate.py` covers empty, compatible, drift,
corrupt-as-legacy, pending and unreadable-serving paths; `tests/test_serving_gate.py`
checks physical metadata binding. These do not close the final-verifier or
whole-data coverage gaps. Observability has a separate bounded fail-open
policy ([agent logging/tracing](agent.md)); do not copy it into required metadata.


