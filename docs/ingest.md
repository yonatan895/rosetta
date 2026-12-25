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

Collection + indexes-before-load + batched idempotent upsert, behind the
`ports.QdrantPoints` protocol (`query_points` takes `query_filter`, not
`filter`).

- Dense: cosine, on-disk, HNSW `m=16 ef_construct=128`, INT8 scalar
  quantization (`quantile=0.99`, `always_ram`) by default; sparse BM25 leg with IDF and
  an on-disk index, and a [second word vector](#heading-entries) configured alike; on-disk payloads. `dense_quantization` (site tunable
  `DENSE_QUANTIZATION`) selects `turboquant_bits4` instead for a data collection this
  release creates (`ensure_collection`, the staging clone); control collections keep
  INT8. `dense_quantization_form` reads a collection's form back from the server
  (`None` for any other or an unreadable config). See
  [dense quantization](deploy.md#dense-quantization).
- Payload indexes are created **before** load — including on pre-existing
  collections: keywords `vendor, product, version, doc_id, chunk_type,
  message_ids, members, system_codes, sha256, source_rev, access_label` plus integer `page_start`. An unindexed
  filter becomes a scan.
- <a id="dotted-name-phrase-index"></a>With `INGEST_TEXT_PHRASE_INDEX_ENABLED=true` (`ingest_text_phrase_index_enabled`, default
  off) the same step adds a full-text index on `text` (`qdrant_io.TEXT_PHRASE_INDEX`: word
  tokenizer, lower case, phrase matching, memory `cold`), which the dotted-name phrase match
  reads, and so does the name sweep ([retrieval](retrieval.md#dotted-name-phrase),
  [name sweep](retrieval.md#name-sweep)). It is built from the stored text: no
  re-embed, no point or payload change, outside the manifest and the generation
  fingerprint. A data generation a run creates gets it (`ensure_collection`). A steady run
  reads live's payload schema (`text_phrase_index_state`): `absent` (readable, holds the
  keyword indexes, nothing on `text`) builds a carried generation, like a
  dense-quantization change ("What a publish run builds", step 4); `present`, and
  `unknown` (unreadable, no keyword indexes, or a text index of other parameters), stay
  steady, as an unknown dense form does. The run logs `action: text_phrase_index` with
  `index`; live itself is never indexed in place. One direction: unsetting the key builds nothing and drops no
  index, and `clone_collection` recreates a full-text index with its own parameters (any
  other index from its type, as before). Creating it is a writer action of the ingest Job;
  serving credentials only read it. Local mode builds no payload index and reads as
  `unknown`. The server's read-back of the index, the clone keeping its parameters and the
  phrase match are expected from the pinned client and proved by the sim lane
  (`tests/test_integration_sim.py::test_the_text_phrase_index_on_the_pinned_server`), not
  observed on the dev host; its memory and build time on a production-size collection are
  not measured. A crash while the carried generation is being copied is finished by the
  next ordinary run, which then carries as an uninterrupted one does
  ([interrupted copy](#interrupted-copy)).
- `ensure_collection` verifies the stored dim against settings on both the
  named-vector and single-vector schemas, raising `DimMismatchError`.
- Point payload (20 fields + optional `context`, `embedded_version`, `edition` and `printed_page`): `vendor, product, version,
  doc_id, source_rev, title, heading_path, page_label, page_start, page_end,
  chunk_type, message_ids, members, system_codes, sha256, rules_v, access_label, text,
  dense_input_sha256, reading_position` (points written
  without `page_end` read as single-page); `context` only when present — never
  indexed, observability only. `embedded_version` is there when the stored `version`
  differs from the version in the embedded header ([release](#document-release)), empty when that
  header has none; whoever rebuilds the embedded string from a payload reads it through
  `embed_text.embedded_version` ([dense reuse](#dense-reuse)'s guard does). `edition` (§2) and
  `printed_page` (§4) are there when they were read. None of the three is indexed
  or embedded, and only `printed_page` is shown, in citations. Structured chunks (code/table/SYSIN) add an
  optional `units` list of `[start, end, kind]` atomic/prose spans over the
  stripped text for prompt packing — additive and unindexed;
  prose chunks omit the key, so their payloads are byte-identical to before.
  A text document whose header block is recognised adds eight keys,
  `header_kind, header_area, header_audience, header_owner, header_status,
  header_reviewed, header_review_by, header_source`, on every chunk (§2,
  "Header block fields": flat keys for the same index and filter path as the
  rest, all eight or none); unindexed, and never filtered or ranked on (the
  currency line, off by default, reads `header_version`, `header_owner` and
  `header_status` of cited chunks: [agent](agent.md#the-currency-line)).
  Every other point, every PDF's included, has none of them. Such a
  block adds `header_source_file`, `header_source_sha256` and
  `header_migrated` when its Source splits (its migration date
  `YYYY-MM-DD` or `not stated`, as the tool writes it), and each of
  `header_version`, `header_english_title` and `header_english_summary` when
  its line is in the block (§2). Every chunk of a text document carries `text_kind`
  (`markdown` or `plain_text`); no PDF's does. Point id = `chunk_id` (UUID5 over the
  revision-keyed chunk key); vectors
  `{dense, bm25, bm25_headings}`; upserts loop `batch_size` (default 128, bounds 16–256)
  with `wait=True`; idempotent by UUID5, no app-level retry — client
  timeouts bound the calls.
- <a id="heading-entries"></a>**Heading entries: the second word vector `bm25_headings`.** A
  heading that holds no text of its own (a chapter title with only topics below it) is on no
  passage by itself: only the heading paths below it repeat its words, among the words of their
  own text. Such a heading gets an entry of words alone: the manual's header line, its title and
  the heading path, weighted by BM25 as a passage without a body would be
  (`embed_text.heading_entry_input`), with no embedding and no model call.
  - **Stored on a passage, never as a point.** Every passage stores its words a second time as
    `bm25_headings`, with the weights of `bm25`. Only the first passage below such a heading, in
    reading order, differs: there each word takes the larger of its two weights
    (`embed_text.stronger_words`; when several such headings open on one passage, the deepest,
    whose path holds the others). The entry's words are all words of that passage, so none is added.
  - **What follows.** An entry has no id, no payload and no `chunk_type`, so no count, scroll,
    read by id, facet, label, catalogue or export can return one, whatever the key says, and
    point ids, expected counts and completion digests are those of the passages. Replacing,
    deleting, resuming, copying and restoring a document handle its entries because they are
    part of its points. The content seal covers every named vector, this one included; dense reuse
    takes the `dense` vector alone and the word vectors are computed again.
  - **Other searches keep their scores.** The pinned server takes the document count and the
    document frequencies of a word from the index of the vector a request names, so a second vector
    cannot move a `bm25` score. Entries as points in `bm25` would: each adds a document and
    raises the frequency of its words. A collection of their own would leave the scores alone too,
    but needs its own seal, alias switch, snapshot and disposal.
  - **Read** by the search only with `RETRIEVE_HEADING_ENTRIES_ENABLED`
    ([retrieval](retrieval.md#heading-entries)); without the key nothing reads the vector.
  - **Cost:** a second copy of the word vector and its on-disk index, about 16 to 20 bytes for each
    different word of a passage, so some 2 KB for one of 100 words, on every replica; the parse worker
    computes the entries' weights. A segment still being written holds its word indexes in memory.
  - **Collections.** Control collections are configured with the vector and leave it empty. A rules
    change (§9), so an index without it is of an earlier rules version.
- <a id="dense-input-digest"></a>`dense_input_sha256`: the SHA-256 (64 lower-case
  hex) of the UTF-8 bytes of the string the dense leg embedded for that point
  (`embed_text.dense_embed_input`: header, title, heading path, the contextual prefix
  when one was used, body; §7). `embed_text` owns the string and the digest;
  `embed_batch` sends the same string and `payload.point_payload` stores its digest,
  for every point, in every embed mode. It is a record of what was embedded, nothing
  more: never indexed, filtered, ranked on, embedded or logged, and no skip, carry,
  completion marker, manifest, generation fingerprint or serving check reads it; only
  [dense reuse](#dense-reuse) reads it, from the live generation. A
  carried point keeps the value its build wrote; the content seal covers it as part
  of the payload. It binds only the string handed to the embedder: anything the
  embedding server does after it (an instruction prefix, truncation, pooling, the
  weights behind the model name) is not bound. A point written before the field has
  none; such a generation is of an earlier rules version (§9), so ordinary ingest
  refuses it and `--reingest` rebuilds it whole. A stored vector is taken by this digest
  only with `INGEST_DENSE_REUSE=reuse` and under its conditions; otherwise a rules change
  re-embeds every chunk.
- <a id="reading-position"></a>`reading_position`: the chunk's index in its document's
  `make_chunks` output (§4), 0 to n-1 per source revision with no gap or repeat: its place in
  the document's reading order across sections and pages, a page where several sections
  start included. It is not the per-section `ordinal` of the chunk key ([identity
  contract](#identity-contract-and-proof-boundaries)), is never part of identity, and
  changes no point id, vector, `chunk_type` or other field. `make_chunks` numbers every
  chunk it returns (`Chunk.reading_position`); `payload.point_payload` stores it, and a
  chunk built outside `make_chunks` has none. It takes an INTEGER payload index beside
  `page_start` (`ensure_payload_indexes`). Only the answer path's [reading
  window](agent.md#reading-window) reads it; no skip, carry, completion marker, manifest or
  fingerprint does. A carried document keeps its points, positions included; a changed
  document is a new source revision, chunked and numbered again from 0, so its positions
  follow its own new chunk count. The field and `dense_input_sha256` are one rules-version
  change, approved by the maintainer as one: an ordinary ingest of a generation built before
  it is refused until `--reingest` rebuilds it, and a site re-embeds once for both.
- <a id="access-labels"></a>`access_label`: one label per document, on every chunk
  (`ingest/access_labels.py`). **It protects nothing: no search, answer, page read or listing looks
  at it, and every user reads every document. Restricted documents stay out of the corpus.** It is
  stored now so that a later release can limit documents per group without another rebuild.
  - **Source.** `access-labels.conf` in the corpus root, UTF-8: a `[label]` line (1 to 32 of
    `a-z`, `0-9` and `-`), then one folder per line, relative to the root; `#` starts a comment
    line. The deepest listed folder above a document decides. A document under no listed folder has
    `everyone`, which may also be written as a label to open a folder inside a listed one. The file
    is never ingested, and no operator key names it.
  - **Refused before any write** (`access_labels_refused`, with the line): a folder that is not in
    the corpus in exactly that spelling, or is a link, absolute or has `..`; a folder with no
    document below it at any depth (a document that a deeper line takes counts, a file this run does
    not ingest does not), since its documents moved away and would become `everyone`; a label of another
    form; a label or a folder written twice; a folder before the first label; a file that is a link
    or not UTF-8; identical files under two labels (they are one document).
  - **Not caught.** A misspelt label is a label, and a folder nobody listed is `everyone`. Every
    run, a dry run too, logs `action: access_labels` with the documents of every label of the file,
    0 included: read it. The line holds label names and counts, never a document's name or text. A
    dry run with `--limit` counts its prefix and does not check for folders without documents.
  - **Missing file.** Without the file every document is `everyone`. When the serving generation
    holds any other label the run refuses instead, `--reingest` too; an empty file says that no
    document has a label.
  - **A changed label is not a changed document.** The label is no input of a chunk id, the embedded
    text, a completion digest, the manifest or the generation fingerprint. A steady run asks live
    one question per label; when a walked document differs it builds a carried generation ("What a
    publish run builds", step 4): live is copied, nothing is parsed or embedded, and live is never
    relabelled in place, since its seal covers the payload. It needs room for one more generation.
  - **One writer.** `payload.point_payload` stores `everyone`; the stage `access_labels`, after the
    last document write and before the seal, sets every other label, one document per request, and
    ends only when no walked document differs. Carried, resumed and new documents take the same
    step. A candidate sealed before the file changed switches with the labels it has, logs
    `"result": "outdated"` before the switch, and the next run builds the new ones. A run that only
    finishes a switch an earlier run made (it ends `already_live`) logs the same with `live` when the
    file changed in between, and the next ordinary run builds the new labels.
  - **A missing field** means a point written before it, never "open": a later filter must refuse it.
  - Tests: `tests/test_ingest_access_labels.py`, and the access label tests of
    `tests/test_ingest_publish.py`.
- Pair-length contract: `chunks` and `vectors` must align
  exactly — a mismatch raises instead of zip-truncating.
- Bulk point copies (`clone_collection`: the staging data clone and the
  completions transfer, including its repair) read pages of
  `ingest_scan_page_size` but size each upsert request by bytes:
  1000 points at 4096 dimensions are about 52 MB of JSON, over
  Qdrant's default 32 MiB request limit. `estimate_point_bytes` bounds a
  point from its dense dimensions and sparse entry counts at worst-case
  number formatting plus its payload's bytes from the client's serializer; `byte_bounded_batches`
  packs a page, in order, under `ingest_copy_request_bytes` (default
  24 MiB, bounds 1–32 MiB). A point that cannot fit one request raises
  `PointTooLargeError` before that page is written, never a skip. The
  pipelining and the exact id-set check are unchanged.
- <a id="page-workers"></a>Page workers (site keys `INGEST_SEAL_READERS` and
  `INGEST_COPY_STREAMS`, integers 1–16, default 1; `ingest/page_workers.py`). At 1 a
  content seal read and the staging data copy run in the ingest process exactly as above.
  Above 1 the ingest process keeps its ids-only scroll and hands each page of ids to that
  many worker processes, at most twice as many pages in flight, taking results in page
  order. Each worker builds its own Qdrant client from the run's settings. A seal reader
  retrieves its page with payload and vectors and returns each point's leaf hash, computed
  by the same `seal.py` codec; the ingest process keeps every check (string ids,
  duplicates, incomplete projection, the excluded receipt, stalled pagination) and builds
  the same root, so seals and receipts are unchanged. A copy stream retrieves its page
  from the source and upserts it with `wait=True` in the same byte-bounded batches; the
  expected id set is the ingest process's own scroll of the source, so the exact id-set
  check is unchanged and a short retrieve fails it. The control-collection copy
  (`_transfer_staging_metadata`) stays in the ingest process. Readers cover the carry
  guard, the publication seal and the seal checks of a resumed or steady run; the kept-build
  seal checks of disposal keep one process. The first failure fails the whole pass with its
  own error (a worker's errors in page order); a worker that dies or cannot be started raises
  `PageWorkerLost`, which is not read as a seal mismatch, so the carry guard fails the run
  rather than disabling carry. Nothing is reported copied or sealed from a
  partial pass, and the upserts are by id, so a rerun converges. Each completed pass logs
  one line: `action` `seal_read` or `copy`, `collection`, `workers`, `points`,
  `seconds`. The Qdrant server sees up to that many reads or writes at once.
- <a id="seal-schema"></a>Seal schema (site key `INGEST_SEAL_SCHEMA`, 1 or 2, default 1;
  `ingest/seal.py`). A content seal records the schema it was computed in, and both
  schemas are accepted wherever a seal is decoded (ingest, disposal, listings, the serving
  gate and the evidence service). The key decides one thing: the schema
  `write_publication_metadata` writes a NEW seal in. Every check of a stored seal computes
  in that seal's own schema, whatever the key says: the carry guard in the schema of live's
  seal, a steady run and a resumed sealed build in the schema of the receipt they re-check,
  disposal in the schema of each kept build. So a build sealed and stopped before the
  switch is published by the rerun as it was sealed even when the key changed in between,
  retained generations of either schema keep verifying, and turning the key on or off never
  starts a build, fails a carry guard or re-embeds a document. Consequence: on the first
  publish after the key changes, the carry guard still reads the staging copy in the old
  schema (live's); only the new seal is in the new one. The saving of schema 2 on both
  passes starts with the second publish.
  Turning it on has an order: set the key to 2 only once every agent runs a release that
  has this key. An agent of an earlier release that is still running when the first
  schema 2 generation is published refuses requests once its cached gate verdict expires
  ([going back](#seal-schema-going-back)).
  Schema 1 hashes one JSON text of the id, the payload and every vector. Schema 2 covers the
  same content, with vectors as bytes; a leaf is the SHA-256 of: a fixed 19-byte tag that
  cannot begin a schema 1 leaf; the JSON of `[id, payload]` as in schema 1, behind its
  length; the number of vectors; then per vector, names in sorted order, the JSON of the
  name behind its length and one record: `D`, a count and that many little-endian IEEE 754
  32-bit values (a dense vector); `T`, a length and schema 1's JSON of the list (a dense
  vector kept as text); or `S`, a count, that many little-endian unsigned 32-bit indices
  and the values as a `D` or `T` record (a sparse vector, index order as stored). Every
  length and count is an unsigned 64-bit little-endian integer, so the bytes parse one way
  only; the root binds the schema number as before.
  Nothing is rounded. Qdrant stores 32-bit values and its REST API serves each as the
  shortest decimal that names it, which the client reads as a double that is not the
  32-bit value itself. A list goes in as a `D` record only when every value is exactly that
  reading of its 32-bit value: the codec recomputes the reading from the 32 bits alone
  (the nearest decimal of the fewest digits, nine down to the first count that no longer
  maps back, over exact powers of ten) and compares. An accepted value is therefore a
  function of its 32 bits, and two different accepted lists never share bytes. Any other
  list of numbers (a value that merely rounds to the same 32 bits, such as the widened
  32-bit value itself; an integer; a magnitude outside 1e-14 to 1e7) keeps schema 1's text
  under the `T` tag: never rounded, never refused. A pass in schema 2 adds
  `text_vectors`, the number of lists it kept as text, to its stage line (0 when every
  vector went in as bytes; a pass in schema 1 has no such field): a large count means the
  pass paid schema 1's cost, which is expected only from a store whose values are not
  served as stored 32-bit values. Non-finite values refuse the seal as in schema 1.
  Shapes without a frame (a multi-vector, a list holding anything but floats and
  integers, a sparse vector that is not the client's model, indices outside 32 bits, a
  vector name that is not a string) raise `unsupported content seal vector` and nothing is
  sealed; under the carry guard that reads as a mismatch and disables carry. The schema 2
  codec uses numpy, which the pinned Qdrant client already requires.
  <a id="seal-schema-going-back"></a>Going back to a release from before this key: it
  refuses a seal of schema 2 wherever it decodes one. The two releases before this key were
  run against generations sealed in schema 2, and both do this: the agent answers every
  search and answer request with HTTP 503, code `representation_unavailable`, message
  `the retrieval generation is not available`, and logs `representation_unavailable` with
  `outcome` `unknown`; every ingest run (steady, with a new document, or `--reingest`)
  stops with `invalid or unsupported build control record` and changes nothing; the
  generations listing shows a retained schema 2 build under `not_managed` with reason
  `INVALID_RECEIPT`, and its disposal is refused with `E_UNKNOWN_BUILD`. Nothing is
  damaged: the newer release serves and publishes again as soon as it is back. Before going
  back, with the newer release still installed: set `INGEST_SEAL_SCHEMA=1` (or remove the
  line) and publish a generation, so that the serving generation is sealed in schema 1.
  A run over an unchanged corpus builds nothing, so this needs a run that builds a
  generation: one added or changed document (the rest carries) or `--reingest`. After
  that publish the earlier release's steady run, incremental publish (it carries) and
  `--reingest` were all run and work. Retained generations sealed in schema 2 stay
  unmanaged for the earlier release: dispose of them with the newer release first, or
  leave them until it is back; they are not rollback points for the earlier release.
- <a id="seal-text"></a>Seal text (`ingest/seal.py`; no key). A schema 1 leaf is made from the
  text of the server's answer: the page is read by the request the client's retrieve sends,
  its body is cut into points as in the [copy passthrough](#copy-passthrough), the id, the
  payload and the sparse vectors are read and printed by the JSON codec, and the numbers of a
  dense vector go into the digest as the server wrote them, without being read into objects and
  printed again. The digest is the one the client's points give. A number of one digit, a point
  and up to 14 more digits, without a closing zero, is the only decimal of its length or shorter
  that reads as its double, so the codec prints it as it stands from 0.0001 up; every other
  number is read and printed by itself. An answer that is not exactly as proven (another
  envelope, another key on a point, a multi-vector, an integer among a vector's values) makes
  the reader log `{"action": "seal_text", "result": "decoded", "reason": <class>}` once
  (`client`, `envelope`, `point` or `vector`; per [seal reader](#page-workers) with readers) and
  read that page again, and every later one, as the client's points. Seals, receipts, checks and
  refusals are the same either way. A schema 2 pass always reads the client's points.
- <a id="copy-passthrough"></a>Copy passthrough (site key `INGEST_COPY_PASSTHROUGH`,
  `true`/`false`, default `false`; `ingest/copy_passthrough.py`). Off, every copy reads
  points into client objects and encodes them again to write them, as above. On, the staging
  data copy, its control copy and the finishing step of an [interrupted copy](#interrupted-copy)
  move each page as the bytes the server sent: the read is the request the client's scroll (or,
  in a copy stream, retrieve) sends, through the same client (URL, credentials, TLS, timeouts,
  pool limits, default `Accept-Encoding`), and its body is kept as bytes; a string-aware bracket
  scan cuts the points array into each point's bytes without parsing a number; the response
  around the array is parsed and must be exactly the proven envelope (`result` first, status
  `ok`, no key but `result`, `status`, `time` and a null `usage`), and each point must
  start with its id (a lower-case UUID or an unsigned integer) and hold only `id`, `payload`
  and an object `vector`. Each upsert body is those points' bytes, joined, in requests of at
  most `ingest_copy_request_bytes` by exact size, sent through the client's own upsert request
  and response parsing; each branch keeps its acknowledgement rule (`wait=False` but the last
  on an explicit 1/1/1 policy, `wait=True` otherwise and in copy streams), and the exact id-set
  check, the stage's read and write seconds and counts, and the carry guard's seal of the copy
  are unchanged. **Fallback:** what does not match exactly makes the copy log
  `{"action": "copy_passthrough", "result": "decoded", "reason": <class>}` once (per copy stream
  with streams) and read that page again, and every later one, the decoded way: `client` (no
  REST client to forward through: local mode, a gRPC client), `envelope` (another response
  shape), `point` (another key on a point, such as the `shard_key` of a collection with custom
  sharding, an id of another form, an unnamed vector), `size` (one point over the request
  budget; the decoded path then refuses it with `PointTooLargeError`, as before). The exact
  sizing can copy a point whose worst-case estimate the decoded path would refuse. Write bodies
  reach `ingest_copy_request_bytes` by exact size, so a server whose request limit is below it
  refuses passthrough writes the decoded copy got through: keep the budget under the server's
  limit. The stage line's `passthrough_fallbacks` counts the fallbacks. A transport
  or server error is raised as the client raises it, never a fallback. Same-content proof on the
  pinned image:
  `tests/test_integration_sim.py::test_the_copy_passthrough_stores_what_the_decoded_copy_stores_on_the_pinned_server`
  (one stream and copy streams, the data and the control layout: one content seal, equal points
  read back, no fallback); hermetic cases in `tests/test_qdrant_io.py`. On the pinned image the
  server answers scroll and retrieve in the proven envelope, gzip-compressed under the client's
  default `Accept-Encoding`, and a collection with custom sharding adds `shard_key` to each
  point, so it is copied decoded (`point`). Lab measurement (one host, 102,000 points of 4096
  dimensions, incremental publish, three runs each, medians): the copy stage took 219 s off and
  85 s on at one stream, 92 s and 49 s at four; the whole publish 594 s and 466 s, 219 s and
  182 s. With the key on, the copy waits mostly on the server: its read seconds stay far above the
  client's measured cost of reading a page. Setting or
  unsetting it never starts a build.
- <a id="direct-writes"></a>Direct writes (site key `INGEST_DIRECT_WRITES`, `true`/`false`,
  default `false`; `qdrant_io.upsert_points`). Before every upsert, the pinned client
  (`QdrantClient.upsert`) searches the points for documents or images to embed locally, walking
  every value of every vector, which ingest never sends; then it hands the call to its REST remote.
  Off, every write is `client.upsert`, as before. On, the ingest path's point writes call that
  remote directly, with the arguments `client.upsert` passes it, so the request (method, path,
  query, headers, body bytes), the wait flag, the acknowledgement and the errors raised are the
  client's own, without the walk. Writes covered: the new documents' points (`upsert_chunks`),
  the decoded staging copy in each branch, its control copy and the finishing step of an
  [interrupted copy](#interrupted-copy) (the [passthrough](#copy-passthrough) writes its own
  bytes and is unaffected), the per-document and carried completion markers, the publication
  receipt, the manifest (written and re-keyed) and the source catalog. Not covered: the disposal
  command's tombstone (a separate operator command, one point) and deletes (`client.delete` has
  no such walk). **Fallback:** a client with no REST remote (local mode, a gRPC client) or, after
  a client pin bump, a remote not where it was or whose upsert lacks those arguments, writes with
  `client.upsert` after one `{"action": "direct_writes", "result": "client_upsert", "reason":
  <client|pin>}` line per client; nothing raises in the middle of a publish. Byte equality
  against `client.upsert` and the fallback are hermetic cases in `tests/test_qdrant_io.py`;
  a pin bump that changes either request fails there. The `cloud_inference` client flag also
  skips the walk, but it is a client-wide switch named for Qdrant Cloud inference, which this
  product does not use, so it is not set. **What it is for** is client CPU, and its effect on a
  run has not been measured yet: an early lab profile on synthetic 4096-dimension points with
  sparse vectors suggested the walk costs about three times the write call's own client CPU (about
  0.9-1.1 ms against 0.23 ms per point). The intended effect on a run's wall time is only where
  the writing thread is its limit (the decoded staging copy); where Qdrant or the embedder limits
  it (a full re-embed) any saving would show as CPU, not time, and a publish with the
  [passthrough](#copy-passthrough) on writes few points through the client. Time a publish with
  the key off and with it on before keeping it on. Setting or unsetting it never starts a build.
- <a id="uncompressed-reads"></a>Uncompressed reads (site key `INGEST_UNCOMPRESSED_READS`,
  `true`/`false`, default `false`; `config.qdrant_ingest_headers`). Off, the ingest process's
  Qdrant clients send the client library's default `Accept-Encoding`, so Qdrant compresses every
  answer with gzip and the client decompresses it, for every point read with its vectors. The
  intended effect of the key is less CPU on both sides; that effect on a run has not been measured
  yet. On, the ingest process's
  own client and each [page worker](#page-workers)'s client are built with the agent client's
  header `Accept-Encoding: identity` (`agent/app.py`; `config.QDRANT_UNCOMPRESSED_HEADERS`), the same client
  otherwise (URL, credentials, TLS, timeouts, pool limits). The header goes on every request of
  those clients, since a client sends one set of headers: the vector reads of the staging copy,
  the carry guard's seal, the publication seal and the steady run's seal check are what it is for;
  payload-only and control reads and the answers to writes are small beside them. The clients of
  the placement gate's peers and of the generations command are unchanged. Content read is the
  same: content seals computed with the key on equal those computed with it off, in both
  [seal schemas](#seal-schema) and with one or four readers. The [passthrough](#copy-passthrough)
  reads through the same client, so it reads identity answers too and forwards them as it does
  gzip ones (same points, same seals, no fallback). The memory a page holds is unchanged: the
  client held the decompressed answer before. **Network cost:** a read with vectors moves about
  2.3 times the bytes: about 55 kB per point uncompressed against 24 kB gzip-compressed for
  synthetic 4096-dimension float vectors with sparse vectors (lab measurement on the pinned
  Qdrant); an incremental publish reads every point with its vectors in the staging copy and in
  each seal pass. Payload-only reads grow too (synthetic
  payloads about 1.7 kB against 0.3 kB per point) but stay small beside them. Time a publish with
  the key off and with it on before keeping it on: on a slow or metered path between the Job and
  Qdrant the extra bytes can make a publish slower. Setting or unsetting it never starts a build.
- <a id="server-side-copy"></a>Server-side copy (site key `INGEST_COPY_SERVER_SIDE`,
  `true`/`false`, default `false`; `ingest/server_copy.py`). Unset, and with no mark on
  record (below), every request of a publish is the one described above. On, a build that
  clones live into a staging that does not exist yet creates the staging by the same create
  calls (`qdrant_io.create_copy_target`: the collection, then live's payload indexes), then
  has the Qdrant peers fill it: for every endpoint in `QDRANT_PEER_URLS` and every shard, one
  `PUT /collections/<staging>/shards/<n>/snapshots/recover?wait=true` sent to that peer, with
  `location` that peer's own endpoint
  (`<endpoint>/collections/<live>/shards/<n>/snapshot`: a stream, no snapshot file is listed
  or kept), `priority` `no_sync`, and the writer key in the request body (`api_key`: the
  peer needs it to read its own stream; it goes to the same peer that already receives it as
  a header and is never logged). Peers work side by side, the shards of one peer one after
  another. No data point passes through the ingest process; the control records are copied
  through the points API afterwards, as before, and live is only read.
  - **Proof before use.** A recover call can leave a replica Active and empty (the Job or a
    peer stopped part way), and neither replica states nor a read through the entry URL show
    it. So the copy counts only when, asked of every peer itself: the cluster is healthy and
    made of exactly the listed peers; the peer holds an Active replica of every staging
    shard, with no transfer running; each of its local shard point counts equals live's on
    that peer; and the id set read through that peer equals live's. The run then goes on as
    after any copy (control copy, the carry guard with its seal, the gates). Each peer's
    staging replica is a copy of that peer's own replica of live, so a difference between
    live's replicas with equal ids is carried over, not evened out as by the points copy.
    The stream also carries the payload Qdrant still keeps for points deleted from live
    (a retirement's removals) into the staging's files; the points copy carries only
    the points that exist. A build that must not keep retired text is made with the key
    off ([operator procedure](install_and_ops.md#retire-and-delete), Path 5).
  - **Only the layout it was proven on.** Two or more endpoints in `QDRANT_PEER_URLS`, all
    plain `http://`; a healthy cluster of exactly those peers; every peer holding an Active
    replica of every shard of live (replication factor equal to the peer count); and a
    staging whose collection configuration and payload indexes equal live's (so not when the
    dense quantization form changes). Each of these is read before the first recover call;
    when one does not hold, the copy is made through the points API as before, and the run
    logs `{"action": "server_copy", "result": "fallback", "reason": <class>}` once:
    `peers`, `scheme`, `cluster`, `layout` or `config`. The copy stage line's
    `server_copy_fallbacks` is then 1 (0 otherwise). One condition the run cannot read: each
    peer must be able to fetch its own endpoint URL as `QDRANT_PEER_URLS` writes it. Where it
    cannot, the first call fails and the run ends as under **Failure**; the peer's own log
    has the reason.
  - **The mark, and a run that was stopped.** Just before the first recover call the publish
    state file gets `"server_copy": "started"`; the field is removed when the proof passes (a
    file with another value there is refused, like any unrecognized state). A run that finds
    the mark, whatever the key says now and forced or not, first sends every (peer, shard)
    recover again and proves the copy, before anything else touches the staging. It sends all
    of them, not only those that look different: the pinned server finishes a recover call
    whose client is gone, runs the calls for one replica in arrival order, and shows the
    replica Active with its old count meanwhile, so only an answered later call shows that an
    earlier one has ended. A marked staging that no longer exists (removed by hand) clears the
    mark with `result: absent`; that run then copies through the points API, whatever the
    key says. A run stopped after it created the staging and before the mark leaves an empty
    staging without a mark: the rerun finishes it as an
    [interrupted copy](#interrupted-copy), through the points API.
    A release from before this key does not know the mark: after a stopped server-side copy,
    finish or abandon the build with this release before going back.
  - **Failure.** A call that is not answered, or a proof that does not pass, is tried again:
    three attempts per run, 5 s apart, each sending only what is still unanswered or
    unproven. Then the run logs `result: failed` with `reason` `recover`, `proof` or
    `layout` and fails with the fixed message
    `the server-side staging copy could not be completed; nothing was deleted: run the ingest again`.
    The staging and the mark stay, and this path never deletes a collection (a rerun's
    control-copy repair may delete and recreate the staging's `__completions` collection, as
    without the key); the next run, with the key on or unset, repeats the copy. While the
    cause lasts, every later publish of the alias therefore ends with the same message, the
    key on or removed, the mark on record and the staging's shards empty, until the cause is
    gone or the build is given up (below). The recover client waits the longer of
    `QDRANT_INGEST_TIMEOUT_S` and one hour for one call.
  - **Lines and fields.** `{"action": "server_copy", "result": "copied", "peers", "shards",
    "calls", "resumed"}` on success; `call_failed` (peer, shard, error type) and
    `proof_unreadable` (peer, error type) before a retry. Stage fields:
    [stage timing](#stage-timing).
  - **Giving it up** is the [removal of an unpublished build](#unpublished-build); then run
    again. That run follows the key: with it on, it
    takes the server-side copy again. So for a cause that does not go away (peers that cannot
    fetch their own URL as `QDRANT_PEER_URLS` writes it, the one condition the run cannot
    read in advance) remove `INGEST_COPY_SERVER_SIDE` first, then the build; only then does
    that run's copy go through the points API. A recover call
    outlives the run that sent it: before the removal, wait until every peer's log shows
    its last `snapshots/recover` request answered, so that none can land in a generation
    created again under the same name (the plan says so while the mark is on record).
  Setting or unsetting the key never starts a build.
- Completion records (`ingest/completion.py`): one point
  per published document generation in `<collection>__completions`
  (same dim, dummy vectors, keyword indexes on
  `doc_id/sha256/rules_v/generation_id/target_collection`). Markers are
  per-revision: the point id scopes to
  `(target, doc_id, source_rev, generation_id)` and the payload carries
  `source_rev`, so coexisting revisions under one `doc_id` verify
  independently and a refresh retires exactly its lineage's markers. Markers
  without `source_rev` or `manifest_digest` (older records) fail validation and
  read as absent. The
  generation binds source hash + the `representation_fingerprint` projection
  (field policy owned by `representation.REEMBED_FIELDS`) + CLI source
  triple (`vendor|product|version` overrides, `source_labels()`) + target
  collection, with expected chunk count and chunk-ID/content digests.
  Written only after every batch is acknowledged and the stored points
  verify (count + per-point sha/rules/revision + recomputed digests);
  refreshes invalidate the revision's markers before deleting points, so a
  failed refresh leaves no valid completion and retries safely. This revision and every
  other one a refresh deletes (its lineage revisions, swept residue) lose their
  markers with their points, under whichever `doc_id` recorded them
  (`delete_revision_completions`): no zero-point marker is left. Zero-chunk
  docs are an explicit `empty` outcome — never published, never skippable.
- Downstream consumers: `doc_id/product/version/vendor/chunk_type/
  message_ids/members/sha256/rules_v/page_start` → filtered prefetch + keyword
  indexes (`retrieve/` — untouched by the identity migration: citations and
  filters still key on the printed family); `title/heading_path/page_label/text` →
  citations/prompt (`agent/`); `source_rev` → revision tooling (refresh
  targeting, coexistence) + keyword index; `context` → observability only.
- `stored_doc_revisions` lists the distinct source revisions under a
  `doc_id` (paginated to exhaustion via the shared `scroll_all_points`
  helper, page size `Settings.ingest_scan_page_size`, `None` for a point
  without a revision) for the refresh plan; `delete_by_revision` deletes
  exactly one revision with `wait=True`. Nothing deletes by bare `doc_id`.

Contract tests: `tests/test_qdrant_io.py`,
`tests/test_ingest_robustness.py`.

## 9. Orchestration (`run_ingest.py`, `inventory.py`)

Two stages with different parallelism for a physical reason: parse workers
embed (hash embedding is GIL-bound — a thread pool would serialize it), so
parsing runs in a `spawn` process pool while check-delete-upsert runs in a
thread pool.

- **Hidden characters in `doc_id`:** the filename-stem fallback
  bypasses the rule-module page-text sanitizer, so `walked_source_rev` also
  refuses a document whose resolved `doc_id` contains C0/C1 controls, DEL,
  bidirectional marks/overrides/isolates, zero-width characters, soft hyphen,
  U+2028/U+2029 or tag characters (NBSP and variation selectors stay allowed). The record is an
  `error` with `error_type` `DocIdRefused` and the fixed message
  `doc_id_hidden_characters: ...` (no id or path); other documents continue and the
  run exits non-zero. Refused, never rewritten, in `run_ingest.py` outside the
  rules-version modules, so no key changes and no re-embed is needed. Rename the
  file to ingest it.
- **Label delimiter escaping** (replaces the former refusal of `|` in labels):
  `|` separates the `source_rev_key` fields, so each normalized label is
  escaped first: `\` becomes `\\`, then `|` becomes `\|`. A document whose
  vendor, product or version (path layout or `--vendor/--product/--version`)
  contains `|` therefore ingests under an unambiguous key
  (`IBM/zOS|x/2.5` → `ibm|zos\|x|2.5|<sha>`). Before, `('a', 'b|c', 'd')`
  and `('a', 'b', 'c|d')` shared one key, which is why such documents were
  refused. Keys whose labels contain neither `\` nor `|` are byte-identical
  to before. The retirement check compares the walked file's escaped key.
- **Text-document bounds** (`ingest_max_text_bytes`, default 8,388,608;
  `ingest_max_text_line_chars`, default 16,384; neither has an unbounded
  value): the same typed refusal, with dimensions `text_bytes` (before the
  file is read; `ingest_max_pdf_bytes` does not apply to a text document) and
  `text_line_chars` (after sanitising, before chunking). A text line has no
  page to bound it, and a line the chunker cannot break would become one
  oversized embedding input. The pages and chunks bounds below are shared.
- **Per-document bounds** (`ingest_max_pdf_bytes`,
  `ingest_max_doc_pages`, `ingest_max_doc_chunks`, default 0 = unbounded):
  `_parse_one` refuses an over-bound document with a typed
  `DocumentTooLarge` inventory error (counts only) before the stage the bound
  protects (file size before parse, pages before text extraction, chunks
  before embedding). The document writes no points and no completion marker,
  the run exits non-zero, and — as for any failed document — the collection's
  representation contract stays pending, so the documented recovery after
  lifting the bound is a forced re-run (`--reingest`). The existing
  combined parse+upsert future window (`max(2, workers*2)`) is unchanged;
  a count of futures is not a byte ceiling, and per-document RSS/IPC
  amplification remains to be measured on the site (`docs/agent.md` §6a).
- **Bound two-level skip with verified completion** (independent — understand all three): parent
  `inventory.should_skip(rec, sha, rules_version=extraction_rules_version())`
  (zero-parse) **plus** a Qdrant completion check
  (`completion.is_doc_complete`: valid marker for this target generation
  **and** verified points) before skipping; the upsert stream skips only on
   the same verified completion. A single sampled point proves nothing —
   `stored_doc_revisions` is a revision-scoped observer (the distinct
   `source_rev` values under a `doc_id`, `None` for a point without a
   revision), not a delete probe. Partial residue and wiped or restored
   collections re-ingest, never skip. Inventory `upserted`/`skipped` lines
   carry the generation binding (`generation_id`, `chunk_ids_digest`,
   `content_digest`) and `source_rev`; lines without them never skip on their
   own and re-verify in Qdrant. A cloned publication staging adds a third
   outcome, **carry** (see the alias-publication item below):
   the document is neither parsed nor embedded, and its marker is copied
   to the staging only after the cloned points verify.
  Extraction rules version (`rules_v`) is a 16-hex SHA-256 over the 11 modules that
  produce the payload and the embedded string (`regexes.py`, `ingest/ibm_pdf.py`,
  `ingest/chrome.py`, `ingest/chunk.py`, `ingest/entries.py` (the entry a chunk
  continues), `ingest/classify.py`, `ingest/walk.py` (source labels), `ingest/identity.py` (revision keys), `ingest/payload.py` (the
  stored field mapping), `ingest/text_doc.py` (the text-document reader) and
  `ingest/embed_text.py` (the string each chunk embeds: header, title, heading path,
  optional context, body; which leg takes the context; the stored digest of the
  dense string; the words the BM25 encoder reads)). The set is
  closed under package imports: `tests/test_rules_version.py` fails if a rule module
  imports one outside it, or if any field is stored other than through
  `payload.point_payload`. Any edit to these files, comments included, changes
  `rules_v` and requires a `--reingest` of existing collections. If either the PDF SHA, `rules_v`, or the representation
  fingerprint mismatches, skip is refused: the document is re-parsed and existing
  points in Qdrant are deleted and re-upserted.
  Additionally, `run_ingest` checks `stored_rules_version(client, settings)` at startup;
  if a non-empty collection has mismatched `rules_v`, it fails closed unless `--reingest`
  is passed. Points with no `rules_v` predate rules versioning: that data is
  unsupported and is refused even under `--reingest` (build into a new collection).
- **Stale-inventory hazard (closed):** the planner re-verifies every
  inventory skip against Qdrant, so an old `inventory.jsonl` against a
  wiped collection re-ingests instead of silently doing nothing.
- **Single writer:** one ingest run per progress directory (fcntl
   `LOCK_EX|LOCK_NB` on `<progress>.lock`, fail-closed); disjoint Jobs
   against one collection must still run serially. `_DocLocks` remains the
   in-process per-revision guard only.
- **Representation manifest, enforced**
  (`ingest/representation.py`): every non-dry run ensures one fixed-ID
  manifest point in `<collection>__completions` (get-by-id, no index;
  written only when the stored contract differs, so steady-state reruns
  stay zero-write) plus an `action: representation` run-log line, and
  every completion + inventory record carries the 16-hex `manifest_digest`. The manifest is
  the stored-representation contract — extraction rules, identity schema
  (`source_rev`), dense mode/model/operator-revision/
  dim, contextual block (enabled, LLM id, prompt version, max chars),
  sparse model/weights revision — plus the record-only query prefix
  (query-side drift is an evaluation event, never a re-embed trigger).
  The gateway exposes only mutable aliases, so the dense revision is an
  operator-declared fingerprint, never an inferred weight id; vllm mode
  with a blank `EMBED_MODEL_REVISION` fails closed (hash mode exempt),
  including under `--reingest` — the force flag bypasses stored-data
  rejection, never the requirement to name the representation being
  written.
- **Migration lifecycle:** the stored contract carries an envelope-level `state`. A run
  whose wanted contract differs from the stored committed one — or that
  finds a fresh target — writes it `pending` before any
  delete/upsert and flips it `committed` only on the success path: zero
  document failures AND a read-only scope proof that (a) no completion
  marker under another `manifest_digest` remains whose revision still holds
  a point (in the staging, or, for a staging started without live's points, in
  live under an id the build did not write: [a rebuild without the copy](#rebuild-copy);
  a zero-point marker certifies no searchable vector; one left by
  the former sibling sweep therefore needs no control-collection edit —
  the next complete `--reingest` commits over it) and (b) every searchable
  point is attributable to a verified walked document of this run (a new
  contract may only be declared over vectors this run re-embedded). Unmarked old data therefore blocks the commit and
  leaves the contract pending; points an explicit, lock-validated
  `--retire-doc` plan removes before the swap audit are excused at commit
  and enforced gone downstream. Unknown data is preserved, never deleted;
  a real run refuses `--limit` outright (publication certifies the whole
  corpus), so no partial walk can reach a collection. A pending contract is never
  ordinarily skippable (`check_ingest_compatible`), servable
  (`serving_outcome`/lifespan; `/healthz` degrades), or swappable
  (`verify_all_complete`); resumption is `--reingest`. For alias publication,
  retrying the same sidecar-bound build may reuse its completed document
  checkpoints: the staging contract must exactly match the requested contract,
  and each skip verifies a revision-scoped completion targeting that staging,
  its exact manifest digest, and the actual stored point count/ID/content
  digests. Inventory alone, inherited live completions and carried markers
  (`carried_from` set) never qualify as forced checkpoints.
  Incomplete, missing or corrupt checkpoints are reprocessed. Recovery is at
  document granularity; a document interrupted before its durable checkpoint
  may be replayed. Full-corpus commit and alias-swap verification still run.
- **Generation identity:** completion ids and staging
  names derive from the versioned fingerprint `rp2:` — a digest of the
  manifest's `REEMBED_FIELDS` projection, the same field policy
  `compare_manifests` uses (one tuple, no second field list). A
  revision-only change therefore changes completion ids, staging names,
  and skip eligibility together; record-only fields (dense query prefix)
  stay out. A future fingerprint-format bump invalidates old markers
  explicitly — one fail-closed re-ingest cycle — documented in the
  changelog note below; chunk UUID5s never change.
- **Representation preflight:** before any parse worker
  spawns, the run proves the target accepts its contract
  (`check_ingest_compatible`, one rule with the serving check). Explicit
  outcomes: empty target proceeds (the run opens its contract pending);
  compatible or record-only drift proceeds (drift logs
  `action: representation_drift` — re-evaluation owed, never a re-ingest);
  re-embed drift or a pending contract raises with the `--reingest`
  remediation. A target holding points but no contract (unversioned,
  older data) is refused as unsupported even under `--reingest`
  (`reject_unversioned_target`): build the corpus into a new collection.
  Every build declares its contract `pending` before its first point, so a
  crashed current build never looks unversioned. `--reingest` is the one deliberate
  migration step (same override idiom as the rules gate, which runs
  first so its error precedence is unchanged). Skip paths share the
  contract structurally: the preflight proves run-level compatibility
  before any ordinary skip is evaluated. A forced alias-build retry uses the
  stricter checkpoint proof above, so a stale completion can never cause a
  skip under a drifted representation. For ordinary skips, marker
  `manifest_digest` values are audit (the generation identity gate is the
  fingerprint); forced-build retries require an exact digest match. The
  digest also participates in the commit-time scope proof.
- **Source-revision identity** (`ingest/identity.py` +
  revision-keyed pipeline): three identities — printed `doc_id`
  (family/citation key), `source_rev`
  (`esc(normalize(vendor))|esc(normalize(product))|esc(normalize(version))|sha256`, the
  destructive key for locks, deletes, completions, and chunk ids),
  committed generation. Planning (dry runs and the publication prewalk
  alike) gates the walked corpus before any parse worker spawns:
  byte-identical copies under several paths ingest exactly once (the
  lexicographically smallest corpus-relpath wins; losers log
  `action: duplicate` and take no inventory record, so reruns re-elect the
  same winner with no stored state), and distinct revisions claiming one
  `doc_id` abort fail-closed (`RevisionCollisionError`: doc id +
  corpus-relative paths + sha16s, never manual text or absolute paths).
  Same-`doc_id` volumes or revisions are unsupported in one corpus, with or without distinct path-layout
  versions. The refusal's fixed remediation is the one that works: rename
  the files so each filename stem starts with a distinct form number (the
  filename form number wins over the text), or ingest each into its own
  corpus and alias. `--vendor/--product/--version` labels apply to the whole
  run and cannot separate two files of one walk, and splitting one corpus
  across runs fails under alias publication (the run that walks one volume
  refuses the other as residue). Duplicate copies: keep one input.
  Unreadable files map to no key — prescan validates identity, never file
  health (the worker still error-records them per file), so a corrupt twin
  neither causes nor hides a collision. A text document's key is its file
  stem and the file is not opened for it. Two refusals come first, both
  before any parse, storage or inventory write and both naming corpus-relative
  paths only: `TextPdfSameStemError` (code `text_pdf_same_stem`) when a text
  document and a PDF anywhere in the walk share a file stem, whatever id the
  PDF resolves to (a PDF converted from the same source is the same document,
  and ingesting both would store it twice: keep one, and retire the other's
  id if it was published; a published PDF whose id is the stem is retired
  with the text file out of the walk, which is placed again in a later run
  (its publication logs it as `retired_document_returned`), because a
  walked id cannot be retired and the PDF's revision would be residue); and `TextSameBytesError` (code `text_same_bytes`)
  when a text document holds the same bytes as a walked file with another
  stem (each stem would be a document id, but equal bytes under equal labels
  are one source revision with one set of chunk ids, so the duplicate rule
  would drop one name without a record: keep one file). Text files with
  equal bytes and one stem collapse like any duplicate; text files with one
  stem and different bytes, `.md` beside `.txt` included, are the revision
  collision above. Prescan resolves through the same
  `ibm_pdf.resolve_doc_id` helper the workers use (filename-form without
  opening, else first-four-pages text), so prescan keys and worker doc ids
  cannot diverge; cost is one serial open + short text scan per file on top
  of the hashing the parent already does. Mount relocation does not change
  source-revision keys. Publication currently hashes walked path strings in
  `corpus_fingerprint`, so physical build names can change with a mount path;
  this is a distinct identity and remains an open design question.
- **Refresh lineage rule:** a refresh replaces precisely the revisions named
  by inventory lineage (`inventory.refresh_lineage`, threaded from the parent
  plan into the upsert stage), independent of the printed `doc_id`. A path's
  lineage is its latest record's `source_rev` plus every revision an
  `upserted`/`skipped` record of that path ever stamped. A failed, empty,
  unreadable or dry latest record, or a republish after a hand alias rollback,
  therefore never erases the revision the path last published. Cross-path
  guard: a history revision is left out of the lineage when another path names
  it in its records or walks its bytes in this run. Ledger lines are never
  removed, so after a corpus relocation or a rename the old path strings keep
  that claim, and a failed first attempt there still refuses as residue.
  Recover by removing the build's `publish-<alias>.json` and rerunning with
  `--retire-doc DOCID@OLDREV`, which the inventory approves. A same-path
  reissue that prints a new form number deletes the lineage revision and its
  markers under the old `doc_id` before the upsert, so the
  ordinary rerun cuts over. Committed coexisting revisions are left alone —
  replacing one needs its lineage, otherwise the write
  would be the overwrite bug. The walked revision itself is replaced under every
  `doc_id` it is stored under: other extraction rules can read another number from the
  same bytes, and what was left under the earlier one would refuse the migration
  commit after every document was embedded. A revision is committed when one of its
  markers bound to this collection, or to the live generation the staging
  was cloned from, verifies against the stored points. A marker
  bound to any other collection never certifies. The staging clone
  carries live's markers (a carry replaces only the walked
  revision's own markers), so a
  published sibling that this walk no longer ingests (for example, a
  byte-identical copy elsewhere won the duplicate election) stays in staging
  and the residue audit refuses cutover until an explicit `--retire-doc`
  names it. Completion-less residue is swept (crash-safe
  retry); a lineage-less run therefore ADDS revisions — keep the
  `--progress` file (prod `/work` persists it) so refreshes replace.
  **Recovery after a lost progress file:** a relabel then has no
  lineage and refuses as residue, and plain `--retire-doc` cannot name the
  published revision, because the inventory is the default retirement authority
  (removing a document's records revokes its approval). Restore the progress
  file if a copy exists. Otherwise remove the refused build's
  `publish-<alias>.json`, if one is recorded, and rerun the relabel with
  `--retire-doc DOCID@SOURCEREV --authorize-from-catalog`. The flag is valid only
  with `--retire-doc`. Under the target lock it also approves a requested
  revision that the inventory lacks, provided the live build's sealed source
  catalog lists it (stored entries verified against the receipt) and it is
  committed in the live generation (a completion marker whose points verify).
  Refusals carry stable codes and ids only: `retire_catalog_requires_retire_doc`,
  `retire_not_in_catalog` and `retire_not_committed`. The run logs
  `action: retire_authorized_from_catalog` with the approved ids, only when the
  catalog approved at least one revision. A new plan made without the flag
  uses the inventory alone. One exception: a flagged run that stops before
  its swap records its plan in the publish sidecar. A retry with the same
  `--retire-doc` list replays that bound plan, catalog approvals included,
  even without the flag (the ordinary bound-plan replay). Remove the sidecar
  to abandon that plan. In production, set `INGEST_AUTHORIZE_FROM_CATALOG=true`
  together with `INGEST_RETIRE_DOCS` (see below). Alternative without the flag: republish with the
  **original** labels and `--reingest` (a forced repair generation rebuilds
  the inventory records), then rerun the relabel, and lineage replaces the old
  revision. No control collection is edited on either path. Any
  point without a source revision under the document (legacy data) raises
  `UnsupportedLegacyDataError` (doc id + content ids, never text) before any
  delete: that data is never migrated; build the corpus into a new collection.
- **Refresh visibility — alias publication** (the only real-run mode; in-place
  ingest and `INGEST_ALIAS_PUBLISH` are retired — any non-empty value refuses
  via `RETIRED_KEYS`;
  `ingest/publish.py` + `qdrant_io` alias/snapshot helpers):
  readers resolve `<collection>` through a Qdrant alias. The ordinary
  distinct-staging cutover keeps the old target during preparation; one
  target-held lock serializes publishers for the same alias from staging
  resolution through cutover, and a pre-swap live recheck refuses a
  candidate overtaken by a lock-bypass writer. Each publish run derives
  a deterministic staging generation
  `<collection>__gen<genfp><corpusfp>` (representation fingerprint + CLI
   source triple + walked-corpus content); an identical rerun resumes the
   same recorded unfinished build — including a suffixed allocation from a
   rollback-by-republish collision — via the `publish-<alias>.json` sidecar
   (crash-safe resume; a record naming the now-serving generation means the
   crash landed between swap and cleanup, so the rerun finalizes through
   the read-only steady-state path instead of rebuilding). Changed inputs
   address a new build, and a record for different inputs fails closed
   ([give the recorded build up](#unpublished-build) to go on with them). A derived name
   equal to the live physical means "already published"
  (read-only re-verify, no clone, no swap — plus the representation
  read-only check for record-only drift and for a pending same-contract
  resume). Because the fingerprint embeds every re-embed-required field,
  a revision-only change derives a **distinct** staging
  generation instead of reconverging live. Staging starts as an exact copy
  of live (except [a rebuild over other extraction rules](#rebuild-copy)) made through the points API (`qdrant_io.clone_collection`: every
  point's id, named vectors and payload, AND the completion markers, into
  collections created with the selected policy and verified by exact id
  set; no node-local snapshot, so distributed generations copy
  shard-complete; with the [server-side copy](#server-side-copy) key on, each peer instead
  recovers the staging's shards from its own stream of live's, proven per peer); a
  marker certifies its own `target_collection`, and an inherited marker
  never certifies a skip. **Carry (default on, no setting):** an unchanged walked document is carried into
  the cloned staging instead of re-parsed and re-embedded when every
  condition holds. Run level, decided once under the publish lock: no
  attempt of this sidecar-bound build ran `--reingest` (the sidecar's sticky
  `forced` flag; a sidecar without it reads as forced; a forced attempt
  first removes the markers an earlier attempt carried, logging
  `action: carry_revoked`); a live generation
  exists and the staging is cloned, reused or repaired; the staging's data
  collection still equals live's sealed content, vectors included
  (`publish.clone_matches_live_seal`, one full scan with vectors, computed in the
  [schema of live's seal](#seal-schema), its pages
  read by `INGEST_SEAL_READERS` processes, see [page workers](#page-workers); a live
  build without a content seal never carries); and the staging contract,
  read before the build opens, is exactly this run's contract and committed
  (record-only drift such as a query-prefix change carries nothing).
  Per document: the inventory skip candidate has no staging-bound marker;
  exactly one live-bound marker exists for its revision and this run's
  generation id; that marker equals the record this run would write in
  every field except target, timestamp and `carried_from` (embed mode,
  model, dimension and manifest digest included); the inventory binding
  (generation id and both digests) equals the marker's; and the cloned points
  verify against it in the staging (count, ids, text digests). The planner
  stays read-only; after the contract opens (it must still be current) and
  before any worker starts, each carried document gets a staging-bound marker
  with the ancestor's count and digests and `carried_from` naming live, then
  its revision's other markers in the staging controls are removed by id.
  <a id="carry-batch"></a>Carry batch (site key `INGEST_CARRY_BATCH`, 1–256, default 1):
  at 1 each carried document is written and swept on its own, four Qdrant calls per
  document (a waited upsert of its marker, a collection check, a read by doc_id and a
  waited delete by id). Above 1 the carried documents go in chunks, in plan order: up to
  that many per chunk, fewer when the chunk's upsert body would pass
  `ingest_copy_request_bytes` by `qdrant_io.estimate_point_bytes` (each marker holds a
  dense-size dummy vector; at 4096 dimensions and the default 24 MiB about 240 markers fit).
  Per chunk the order is still write, read, delete: one waited upsert of the chunk's
  markers, then one read of the control collection restricted to the chunk's doc_ids
  (`MatchAny`, paged to exhaustion), then one waited delete of every marker of the
  chunk's (doc_id, source_rev) pairs other than the one just written for that pair;
  markers of other revisions under those doc_ids are untouched. Marker ids, payloads, the
  carry decision, the published generation and its seal are the same at every value.
  Crash story: the deterministic marker id makes a rerun idempotent. A crash between a
  document's marker write and its sweep leaves an inert ancestor marker for that revision
  (it certifies only its own target and never a skip); the rerun does not carry that
  document again (it has a staging-bound marker), publishes with the inert marker in the
  control collection, and the next carry or refresh of that revision removes it. Above 1
  the same holds per document of the interrupted chunk, so a crash after a chunk's write
  or read leaves up to one such marker per document of that chunk where one at a time
  leaves at most one; a crash between chunks leaves none. Nothing is removed by hand, at
  the same or any other value of the key.
  No inventory record is appended. The run logs `action: carry` per
  document (path, sha256, ancestor), `carried` in the `start` and `done`
  lines, and `action: carry, result: disabled` with a reason when a run-level
  condition fails. Coverage, catalog, seal and swap gates are unchanged.
  What carry inherits: vectors and non-text payload of carried documents
  come from live; the seal guard proves they equal what live's publication
  sealed. A points-API clone reads vectors back bit-identical on the pinned
  Qdrant (sim lane `test_points_api_clone_reads_vectors_back_bit_identical`,
  dimensions 32/1024/4096); that is proven for the pin and CPU it ran on, so
  a different server or host that re-normalises differently disables carry
  (every document re-embeds) rather than inheriting unequal vectors.
  `--reingest` remains the full rebuild. Rollback note: the previous
  release reads a carried marker as an ordinary marker (it ignores
  `carried_from`), so a forced checkpoint resume run by that release over a
  staging this release carried into would keep the carried documents; their
  points still verify against the marker, but their vectors are the
  inherited ones. Finish or abandon such a build with this release before
  rolling back. The manifest is
  re-keyed onto the staging id verbatim (`rekey_manifest` — the fixed
  point id embeds the collection name, so a byte copy is unreadable; the
  contract AND its pending/committed state are carried, never recomputed,
  or a drifted run would see its own wanted contract and sail through its
  preflight; the transfer is verified and repaired on reuse); the inner run then enforces the same preflight, so a cloned staging
  under a changed representation fails closed until `--reingest`. With
  `--reingest` a new build re-embeds every walked document (never carries); a changed contract
  opens `pending` on staging. A retry of that same bound build retains only
  its verified completed documents. The residue proof commits a pending
  contract, and only then does the
  alias swap. `verify_all_complete` rejects a present pending record and a
  missing/unreadable/drifted final manifest on a walked corpus, plus any
  searchable point no walked document accounts for (read-only residue
  audit — the refusal deletes nothing). Publish-mode `--reingest` never
  mutates the serving physical: an unchanged contract allocates a distinct
  repair generation (suffixed, sidecar-recorded, resumable, cloned from
  live) and a representation change derives a distinct staging via the
  fingerprint; both re-embed the walked corpus, verify, and swap, and the
  superseded generation is retained for rollback. A resolved generation
  that already serves re-verifies read-only (`already_live`) — including a
  forced rerun after a swap-before-cleanup crash, which finalizes instead
  of building again. One exception: when live's dense quantization, read from
  the server, is known and differs from `dense_quantization`, an unforced run (or
  one whose `--reingest` is spent) allocates a distinct suffixed generation instead
  (cloned in the selected form, carried, verified and swapped like any other); an
  unreadable or unknown form keeps the read-only path. The order of these decisions
  is under "What a publish run builds" below. Swap failure leaves the previous generation serving (job
  fails, staging retained for retry). `--limit` subsets and empty corpora
   are refused fail-closed. Corpus deletions are NOT swept: a file missing
   from the walk is not a removal instruction — unmarked residue (including
   a previously published document that simply was not walked) refuses
   cutover until the operator either restores the file or names an explicit
   approved removal ([before it embeds](#refused-before-embedding) where that is known at the
   start; `--retire-doc DOCID[@SOURCEREV]`, repeatable, planned
   under the target lock against the freshest approved inventory and applied
   to staging with revision-scoped deletes before verification (the aliases are
   read once first, and a target that is an alias or that an alias points at is
   refused with nothing removed); the explicit
   `--authorize-from-catalog` flag additionally accepts revisions the live
   build published and committed, see the lost-inventory recovery above). Approved
   history without a source revision is unsupported legacy data and refuses
   the plan; every refusal names the operator path (re-plan, retire the whole
   document, or build into a new collection). Retiring revision A (`--retire-doc DOCID@SOURCEREV`)
   preserves sibling revision B across planning, walked-document conflict
   checks, migration commit exclusions, deletion, and residue audits.
   Retired document revisions that reappear in the walk, also under another document id read
   from the same bytes (or whole documents reappearing when retired wholesale) in the run that retires them, and unknown
   retirement names or unapproved revisions, fail closed before any mutation. In a
   later ordinary run without the retirement, a returning file is an ordinary
   addition and is served again. The removal deletes points from a clone of live:
   Qdrant keeps their payload in that generation's files, and in snapshots of it,
   until the generation is disposed of, and a server-side copy of that generation
   carries it into the next one
   ([operator procedure](install_and_ops.md#retire-and-delete)).
   Committed retirements persist into the inventory progress log (`status: retired`)
   upon publication cutover (and recover from the in-flight publish state sidecar
   if interrupted between swap and cleanup), ensuring subsequent ordinary runs
   recognize deliberate retirements without demanding missing chunks or allocating
   redundant generations.
   A retired document whose file is put back in the corpus (wholesale, or its
   one retired revision; at its old path or another) is ingested again by the
   next ordinary run, as an ordinary addition, and the run that makes it live
   says so. Guarantee: the run that switches the alias to a generation (or
   finishes a switch a stopped run made, or switches a held build) logs, once
   that generation is live, one WARNING line
   `{"path", "doc_id", "alias", "physical", "action": "retired_document_returned"}`
   for each document a `retired` inventory record names that this
   generation serves and the generation it replaced did not, and carries
   `retired_returned` (the count) in its `publish` line, present only when
   not zero. It reads the progress log and the two generations' completion
   markers, not the run's memory, so a run that fails or is killed before the
   switch says nothing and its rerun, recovery or forced rerun says it; the
   `done` line, written before the switch, does not carry it. Once per
   generation going live: a later generation that still serves the document
   repeats nothing. Nothing is refused, stored or published differently, and
   the exit code is unchanged; retire it again to remove it. Limits: the rule
   is per document id, so a retired revision whose document still serves
   another revision is no return; a run stopped after these lines but before
   its publish state is removed has them repeated by the run that finishes
   it; without the progress log's `retired` records nothing is reported.
   A point without a source revision is never covered by the audit.
   Unexplained residue under walked, unwalked or retired docs refuses and is
   preserved. The prod Job reaches these modes through
   `scripts/airgap/ingest.sh`:
   publication is the only mode (the values mapper refuses any
   non-empty `INGEST_ALIAS_PUBLISH`, a retired key), `INGEST_REINGEST=true`
    renders `--reingest` (forced repair), `INGEST_AUTHORIZE_FROM_CATALOG=true`
    renders `--authorize-from-catalog` (chart `ingest.authorizeFromCatalog`,
    default false; the mapper, schema and template each refuse it without
    retirements), and `INGEST_RETIRE_DOCS` takes a
    **comma- or newline-separated** `DOCID[@SOURCEREV]` list rendered as
    repeated `--retire-doc` (requires alias publication; labels may carry
    `|`, `/` and interior spaces — the launcher validates structure, not an
    ASCII subset). Leading and trailing whitespace per entry is trimmed, but
    interior spaces are preserved verbatim, so a value like
    `DOC_A DOC_B` is **one entry** with an embedded space, not two entries.
    To separate two documents use a comma (`DOC_A,DOC_B`) or a newline.
    Shell/env-file example for a multi-word revision:
    `INGEST_RETIRE_DOCS="z/OS Comm Svr@v|IBM|z/OS communications server|2.5"`.
    Previous documentation described comma/space separation; operators using
    bare-space separation between entries must migrate to comma or newline
    delimiters.
   The launcher keeps one Job name and the shared `/work` progress path,
   and never flips a mode implicitly: one authorized publisher at a time,
   no distributed lock.
  During a migration retained markers block the commit until
  the operator re-ingests the complete corpus or cleans the stale
  generation. A physical collection carrying the configured name with no
  alias (the pre-publication layout) is unsupported and refuses before any
  write: build the corpus into a new collection. `QDRANT_COLLECTION` naming a
  published or retained generation's physical collection also refuses
  (publish through the logical alias). A live generation without a build
  binding (a pre-build publication) refuses the same way.
- **Retained generations are never workspace:** a derived
  staging name that collides with a committed retained (non-live)
  generation allocates a suffixed candidate instead of reusing it, so
  rollback-by-republish preserves the retained points and manifest
  byte-identically. A forced rebuild whose derived name IS live takes the
  same suffixed-allocation route, so the
  serving generation is never workspace either. At cutover, publication
  fingerprints `(gen_fp, corpus_fp)` are committed to the generation's metadata
  (`<collection>__completions`), allowing subsequent ordinary runs to recognize
  successful repair generations as steady state without allocating further staging
  generations. Subsequent ordinary runs perform zero writes
  (corpus, markers, and metadata remain completely untouched). A post-cutover
  retry retains its build sidecar and pending retirement inventory until
  representation, distribution, placement and full coverage have succeeded. A failed revalidation
  consumes neither recovery identity nor retirement authorization; after the
  underlying problem is resolved, retry finalizes that same generation before
  clearing the sidecar. The resume path deliberately checks no
  manifest state:
  staging is cloned from live, so an interrupted clone carries a COMMITTED
  manifest indistinguishable from a finished build — resume safety comes
  from the sidecar's fingerprint binding, converge re-verification before
  any swap, and never building into the serving generation. An existing
  recovery record is validated before replay: v1 requires an integer version,
  unambiguous JSON object keys, correctly typed retirement requests and complete
  `revs`/boolean `whole` plan entries (a plan entry still carrying the removed
  `legacy` field is refused). String-to-set and
  truthiness coercions are forbidden. A plan with recorded requests must match
  their document/revision/whole-document scope; the requested `--retire-doc`
  set must equal the recorded one before and after the alias swap (a changed destructive request refuses, a post-swap retry cannot drop or add
  one), compared as a set so order and repeats are not part of the request;
  corrupt entries are never
  discarded. Older v1 records without either optional retirement field remain
  readable for diagnosis, but the new writer refuses unfinished v1 builds before
  mutation. Finish with the matching old release or explicitly abandon the
  candidate; a new verified build receives a new UUID. Invalid records preserve the
  sidecar, progress and stored collections; restore the exact valid record or
  explicitly abandon the build before retrying. An existing
  staging with no matching build record fails closed (remove it explicitly
  or resume the run that recorded it). Same-alias publishers must share the
  progress directory (already required for refresh lineage) so the target
  lock serializes them; different directories or hosts are operator error,
  guarded only by the pre-swap live recheck and the swap's predecessor check
  (`swap_alias_to` re-reads the alias immediately before the atomic call and
  refuses unless it still names the planned predecessor) — there
  is no distributed lock, and Qdrant alias updates are not compare-and-swap.
  Lock filenames sanitize the alias charset: aliases differing only in
  sanitised-away characters share a lock (over-serialization, never
  concurrent publication).
- <a id="swap-index-wait"></a>**Index building before the switch** (site key
  `INGEST_SWAP_INDEX_WAIT_S`, seconds 0–172800, default 0, below the Job's own deadline): the publish path otherwise
  does not wait for Qdrant to finish building the new data collection's indexes; the
  alias switches as soon as the gates pass, while the collection may still be `yellow`. With the key above 0, a run that is about to switch (not a dry
  run, not a held build) reads the staging data collection's status immediately before
  `swap_alias_to`, every 5 s, until it reports `green`, at most that many seconds: with
  direct peer endpoints (`QDRANT_PEER_URLS`) every peer's view must be green, otherwise
  the one client's. It then switches either way: a bounded wait, never a refusal; a status
  read error counts as not ready. It logs one line, `action: swap_index_wait`, with
  `collection`, `ready`, `waited_s` and `bound_s`, and changes no guard, seal or receipt.
  At 0 no status is read and no line is logged.
- <a id="publish-state-version"></a>**Publish state version:** the publish state file is
  written as version 2, and as version 3 exactly while it holds a field that an earlier
  release must not ignore. A release from before such a field reads versions 1 and 2 only and
  refuses a version 3 record (`unrecognized publish state`) before any write and before it
  looks at the staging, for a resume, a `--reingest` and a publish alike. Each such field has its
  own name and leaves the record when its hazard is over, so the record is version 2 again.
  A version 3 record without such a field, or a version 1 or 2 record with one, is refused.
  The fields: `uncopied` (`true`), a staging created without a copy of the serving
  generation ([what the build copies](#rebuild-copy)); it is written before the staging is
  created and leaves the record when the candidate is sealed. `deferred_optimizers` (`"auto"` or a positive number), a staging whose
  optimizers a run turned off and no run has yet seen built again
  ([deferred optimizers](#deferred-optimizers)); it leaves the record at the end of the
  `index_build` stage.
- <a id="deferred-optimizers"></a>**Optimizers off while a run writes a new generation**
  (site key `INGEST_DEFER_OPTIMIZERS`, `true`/`false`, default `true`): while its
  optimizers run, a Qdrant peer's heap grows with every point a publish run writes into one
  shard of the new data collection and is given back only after the writes stop
  ([measured](#deferred-optimizers-measured)). With the key on, a run turns that
  collection's optimizers off (`max_optimization_threads: 0`) before it writes its first
  point into it, and turns them back on when its writes are over.
  - **What is turned off, and when.** Only the new generation's data collection, and only
    while it is unsealed: never the serving generation, never a control collection
    (`…__completions`; a control copy is small and keeps its optimizers). The request
    goes out immediately before the first point write of the run: the points copy of the
    serving generation (`cloned`, its fallbacks, and the finishing of an
    [interrupted copy](#interrupted-copy)), or, when nothing is copied (a first build, a
    reused staging), after `preflight` has made the collections. The
    [server-side copy](#server-side-copy) creates the staging, compares its configuration
    with the serving generation's and has the peers recover it with the staging as created;
    the optimizers go off afterwards, before the build's own writes.
  - **The record.** Before the off request the run reads the collection's own
    `max_optimization_threads` (none on a server without an override; a number where the
    server's configuration or an operator set one) and writes it into the publish state file
    as `deferred_optimizers` (`"auto"` or the number), one of the fields that make the
    record [version 3](#publish-state-version). A run finds a staging with its optimizers
    off only together with this record.
  - **Stage `index_build`.** After `documents`, `migration` and `retire`, before
    `gates`, the run sets the recorded value back and reads the collection every 5 s,
    through every peer endpoint of `QDRANT_PEER_URLS` when set and through the one client
    otherwise, until each reports `green` with its optimizers on, at most 7,200 s. A
    status read error counts as not built. A peer that restarts during the wait reports
    `grey` and builds nothing until a request reaches it (read on the pinned Qdrant); the
    wait then sends the same request again (`result: resent`). It logs `action: optimizers`
    (`result: deferred`) at the off request, `action: index_build` with
    `result: waiting` and `waited_s` once a minute while it waits, and `action: index_build`
    with `ready` and `waited_s` at the end, then removes the value from the record. Nothing is certified,
    sealed, held or switched before that. A run that sees no green in time stops with
    `the new generation's indexes were not built in time; nothing was deleted and the alias
    did not move: run the ingest again`, the optimizers on and the value still recorded; the
    rerun sends the same request again, waits again and embeds nothing again. The wait
    runs inside the ingest Job and counts against the Job's own deadline; `INGEST_TIMEOUT`
    only bounds how long the launcher watches the Job.
  - **Reruns.** A run killed while the optimizers are off leaves the staging off and the
    value recorded. Any rerun of that build restores it at `index_build`, forced or not and
    whatever the key says by then; with the key off the rerun sends no off request. With
    the key on, a rerun of an unsealed build sends the off request again before the
    restore, also when the optimizers were already back on, so index work that was running
    starts again at `index_build`. A
    recorded build whose record holds no value while the staging is off gets the
    configuration of a collection that set no number. Before a candidate is held or the
    alias switches, the run reads the candidate once more (the read that already names its
    dense quantization) and, if its optimizers are off, restores and waits the same way.
  - **Without the state file** a staging is never continued (an unrecorded
    unfinished staging is refused, or bypassed under a new name once it holds the serving
    generation's control records; [interrupted copy](#interrupted-copy)), so one left with its optimizers off stays unserved
    until it is [removed](#unpublished-build); `generations.sh list` shows it under `not_managed`.
  - **An earlier release** has no restore step: resuming a staging whose optimizers are off,
    it would seal and serve a generation that never indexes. It stops at the version 3
    record instead (`unrecognized publish state`). Finish a stopped build with this release,
    or rerun it with `INGEST_DEFER_OPTIMIZERS=false` (the rerun restores and publishes),
    before going back to one. The value leaves the record at the end of `index_build`, so a
    held candidate and a build stopped later are resumable by an earlier release as far as
    this field goes.
  - **With the key `false`** a run sends no optimizer request, records nothing and has no
    `index_build` stage: every Qdrant request of a build, a publish, a held build, its
    release and a forced rebuild is the one the release before this key sent (recorded on
    generated documents against the pinned Qdrant).
  - The published points, payloads, vectors, payload indexes and collection configuration
    are the same with the key on or off, and so is everything a seal and a receipt are
    computed from except the build's own id; the rules version does not move.
  - **What changes for every publish.** Without the key a run certifies, seals and switches
    while the new generation may still report `yellow`: its indexes are finished after
    the switch, unless the [index wait](#swap-index-wait) is set. With the key every
    building run waits for built indexes before the gates: it has one more stage
    ([measured](#deferred-optimizers-measured): 25 s to 75 s at 51,000 to 102,000 points
    in a lab, the whole run 1 s to 26 s longer in four paired runs at 51,000 points) and
    the generation it switches to is already `green`.
  - <a id="deferred-optimizers-measured"></a>**Measured** in a lab on the pinned Qdrant
    (1.19.2), 4096 dimensions, INT8 quantization, generated documents and generated
    vectors, one peer under a 3000 MiB memory limit with no swap unless said otherwise. The
    figures are the peer's anonymous memory (its cgroup's `anon`), which is what a memory
    limit kills on:
    - an ordinary publish over a 102,000-point serving generation in one shard: with the
      key off the peer was killed during the copy at 2.81 GiB; with the key on the run
      published in both of two runs, peak 1.67 and 1.75 GiB during the copy and 1.43 and
      1.44 GiB in `index_build` (45 s and 40 s), with 0.57 GiB held before the run and
      1.08 GiB after it (two generations);
    - the same over 51,000 points: peak 1.91 GiB with the key off, 1.27 GiB with it on
      (`index_build` 25 s);
    - a full build of 51,000 points: peak 1.27 GiB with the key off, 0.80 GiB with it on
      (`index_build` 35 s), and the same 0.4 GiB afterwards;
    - two peers holding one shard each as replicas, 1500 MiB each, 51,000 points: a full
      build peaked at 1.14 and 0.88 GiB with the key off, 0.80 and 0.63 GiB with it on; an
      ordinary publish with the key off lost one peer to its limit during the copy, and
      with the key on published at the same limits, peaks 1.30 and 0.98 GiB, `index_build`
      55 s, each peer reporting `yellow` until its own indexes were built and equal
      content on both afterwards; the same publish with the
      [server-side copy](#server-side-copy) on, one run each: the copy succeeded either
      way, then with the key off one peer was lost to its limit in the `documents` stage,
      and with the key on the run published, peaks 1.22 and 0.96 GiB, `index_build` 75 s;
    - the whole run, key off against key on, at 51,000 points: 456 s against 458 s (the
      publish), 201 s against 227 s and 162 s against 179 s (two full builds each), 220 s
      against 221 s (the two-peer full build); the stages that write were shorter with
      the key on and `index_build` was added;
    - optimizers off for every write, then the restore: 200,000 points in one shard held
      0.92 GiB at the end of the writes, peaked at 1.37 GiB while the indexes were built
      and held 0.99 GiB built, green 78 s after the restore; with six shards on one peer
      the shards were built side by side and the peak stayed within 0.4 GiB of what the
      built collection held;
    - searches against the serving generation while the 102,000-point publish ran (one
      dense query every 0.2 s): none failed; the median was 7 ms
      before the run and during the copy and 9 ms during `index_build`, the 95th
      percentile 12 ms before and 28 ms during `index_build`;
    - with the optimizers back on the collection reported `yellow` from the first read
      until every index was built, never `green` with indexing owed;
    - a build and an ordinary publish ended equal with the key on and off (51,000 and
      51,500 points): every point's id, payload, dense and sparse vector bytes, the
      collection configuration and payload indexes, and the exact search results of 200
      fixed queries;
    - an observed difference, cause not established: on those generated vectors, with
      identical stored content and identical exact results, the server's default
      approximate search found 0.75 of the exact top 10 in each of two builds with the key
      on and 0.68 and 0.69 in two builds with it off. Real embeddings and the serving
      search parameters were not measured.

    Not measured: real embeddings, a production-size generation, memory on more than two
    peers, and the time `index_build` takes on a site's storage and CPU.
- **Durable build identity:** new publication sidecars use version 2 and record a
  full canonical UUID plus the observed predecessor under the target lock before
  collection writes. The UUID is independent of representation and chunk UUID5
  identity and survives retries. After complete coverage and placement checks,
  the paired publication receipt records `build_schema: 3`, that UUID, logical
  corpus, physical pair and input fingerprints. This seals the candidate: retry
  re-verifies it without rewriting its stored data or controls, even with
  `--reingest`. One atomic alias operation creates
  `<alias>__build_<uuid>` and `<alias>__build_<uuid>__completions` and switches
  the serving alias. Existing build aliases are never rebound. A successor
  leaves the old pair and build aliases intact. Readers validate the binding
  and both immutable aliases; missing, redirected or unknown-version controls
  refuse instead of downgrading to legacy behavior. A generation without a
  build binding (a pre-build publication) is refused by ingest and serving;
  nothing backfills a binding onto it.
  Publication refuses a physical or build-alias target that names one of these
  builds, including retained builds (publish through the logical alias). The
  builder writes only a publication staging generation, so nothing else can
  target them. Post-cutover recovery validates the same UUID before read-only
  finalization.
  Build schema 2 additionally requires a separately versioned **content seal**.
  After the full intended-set/representation/placement proof, the writer reads
  all stored payloads and named dense/sparse vectors and records SHA-256 roots
  and counts for data and controls. Only the exact publication receipt point is
  excluded to avoid self-reference. The roots bind the build UUID, logical and
  physical corpus, recipe and corpus fingerprints. They cover actual content,
  not just completion markers: removing a whole revision and its completion
  still breaks the retained seal. The codec and schema are owned by
  `ingest/seal.py`: sorted JSON object keys, unchanged string/list contents,
  finite stored numbers, typed point IDs and deterministic sorted leaf hashes
  (seal schema 1; [seal schema 2](#seal-schema) covers the same content with each
  vector as framed 32-bit values, and a stored seal is always checked in its own schema).
  The scan retains one page of content and one ID/hash entry per point (with
  [page workers](#page-workers), up to twice their number of pages); it does
  not write corpus text to local temporary files. Unreadable projections,
  duplicate IDs, stalled pagination and resource failures prevent sealing.
  The receipt is read back and checked before cutover; sealed retry and ordinary
  steady verification compare stored bytes read-only. A scan/certificate error
  never authorizes repair of the sealed pair.
  Completed schema-1 builds and pre-build generations remain readable, but no
  seal is retroactively inferred or backfilled. An unfinished sealed schema-1
  candidate must finish with its matching release or be explicitly abandoned.
  A newly verified successor gains the capability. Deploy readers that support
  schema 2 (and, for the source catalog, schema 3) before publishing it; older
  readers fail closed on the new version.
  The seal assumes the existing single authorized writer and immutable retained
  storage boundary; it is not protection against an administrator rewriting both
  content and its certificate. It grants no rollback, access or deletion policy.
  Sidecar persistence uses atomic replacement for process-crash recovery; this
  is not qualification of power-loss or storage-device durability.
- **Source catalog (`ingest/catalog.py`):** build schema 3 adds one
  catalog entry per published source revision to the build's control
  collection, so listings read a sealed per-build index instead of
  scanning chunks. After the coverage, placement and staging checks pass, the
  writer reads the completion markers bound to the staging physical (inherited
  ancestor markers are not sources of this build) and one payload-only pass
  over the staging data (`source_rev`, `doc_id`, `sha256`, `title`, `product`,
  `version`, `page_start`, `page_end`, `page_label`; never text, headings or
  context). Each entry records the revision key and sha256, `doc_id`, `title`,
  `product`, `version`, `chunk_count` (equal to the marker's
  `expected_chunks`), `pages` (first and last physical page, 0-based
  inclusive, as stored), `page_labels` (the printed label of each end, or
  null when no chunk locates it unambiguously) and `indexed_pages` (pages
  that carry indexed text, so gaps such as skipped front matter stay
  visible). It is the indexed extent, not the PDF's page count. Publication
  refuses, alias untouched, when the stored revisions and the bound markers
  differ, a count or identity disagrees, a page span is invalid, or the
  entries do not read back. Entries are written before the receipt, so the
  content seal covers them; the receipt binds `source_catalog`
  (`schema`, `count`, `sha256` over the sorted canonical entries), and cutover,
  sealed retry and steady re-certification check the stored entries against
  it. Entries nest their fields under `entry` and carry no top-level
  `doc_id`: control readers treat a top-level `doc_id` as a completion marker.
  The staging clone's inherited entries are replaced, like its receipt.
  Publication readback and the serving-side listing (`GET /v1/sources`, MCP
  `sources_list`, [Sources profile](evidence-contract.md#sources-profile))
  share one strict point decoder, `decode_catalog_point` (exact keys, schema,
  field types, page span, point-id binding). No
  chunk payload or rule module changes, so the extraction rules version and
  stored vectors are unchanged. Schema-1 and schema-2 builds stay servable
  without a catalog and nothing backfills one; an unfinished sealed schema-2
  candidate is refused as old-format, like an unsealed one.
- **Refresh-lineage upgrade (one-time recovery):** a build that an older
  release refused as unmarked residue after a changed document's failed, empty,
  dry or rolled-back first attempt stays refused after the upgrade: its walked
  revision is already complete in the recorded staging, so the run skips it
  and never reaches the lineage delete. Remove that build's
  `publish-<alias>.json` and rerun; the new build replaces the old revision
  and cuts over.
- **Fingerprint-format upgrade (one-time, fail-closed):** the older
  fingerprint omitted the operator revision and other re-embed-required
  fields, so it cannot be trusted for skip eligibility. Existing
  collections therefore see old markers as unreachable once (`rp2:` ids
  change) and re-ingest on the first run — unchanged docs included; fail
  closed, never a silent pass. Alias-publish deployments publish the
  re-ingest as a new staging generation and swap when it verifies; the old
  physical retains its old data **and its own contract
  metadata** (`<old>__completions`), so an alias rollback selects matching
  metadata, not the new contract.
- **Hold before the switch:** with `INGEST_HOLD_BEFORE_SWITCH=true` (ingest Job, default
  false) a distinct-generation publish stops after the candidate is built, sealed and
  verified, before the safety snapshot and the alias switch, and exits 0 (`publish_held`);
  the sidecar and any approved removals stay recorded. A rerun of the same inputs with the
  key resumes the sealed candidate and holds again, building nothing; without it, the rerun
  builds nothing, verifies the seal and every document's completion again, snapshots live and
  switches. Other inputs (a changed corpus) refuse as for any recorded build. The two-step
  re-embed of [install_and_ops](install_and_ops.md#upgrade-across-a-rules-change) is built on it.
- **`--reingest` asks once:** when a forced build publishes, a record beside the sidecar on
  `ingest-work` (`publish-<alias>.forced-published.json`, written before the sidecar is removed)
  names the generation, fingerprints and build. A later `--reingest` run that finds that
  generation serving with the same representation re-certifies it read-only
  (`reingest_already_published`) and builds nothing; with a changed corpus it refuses
  before any write. The first successful ordinary run removes the record, so a deliberate
  re-embed is an ordinary run, then `--reingest`. Only this release's ingest reads the
  record: an earlier release and the generations registry never do.
<a id="what-a-publish-run-builds"></a>
- **What a publish run builds** (`resolve_publish_staging`), decided in this order:
  1. A recorded build of these inputs (the sidecar) resumes, held or not, in the dense
     quantization it was created with; a record for other inputs refuses.
  2. A `--reingest` whose forced build of these inputs serves (the record above) is spent:
     with a changed corpus it refuses; otherwise no build the run starts is forced.
  3. A live generation built from other inputs (other extraction rules, embedding
     coordinates, labels or corpus) gets the distinct staging these inputs name, cloned from
     live, and the build's own gates decide what it carries, embeds or refuses. Over a
     generation of other extraction rules an ordinary run refuses (`extraction-rules
     mismatch`) before any write: no publish state, no copy of live, no record, so the
     earlier release's own ingest still runs afterwards; only a build recorded for these
     inputs (step 1) resumes. This refusal comes before step 1's refusal of a record for
     other inputs. A live generation whose points carry no `rules_v` (before rules
     versioning) is not read here and is refused by the build's gate, after the copy. `--reingest` re-processes every document and carries nothing, so over a generation of
     other extraction rules its staging starts without live's points
     ([a rebuild without the copy](#rebuild-copy)):
     nothing is carried across a rules change, whatever the key; with `INGEST_DENSE_REUSE=reuse`
     an unchanged chunk's dense vector is taken from live instead of embedded
     ([dense reuse](#dense-reuse-take)). `dense_quantization` decides only the form that staging
     is created in, so an upgrade with the key set builds once, in the key's form.
  4. A live generation of these inputs: a real `--reingest` or retirements build a repair
     generation; otherwise a known live form that differs from `dense_quantization`, or a walked
     document whose [access label](#access-labels) differs, builds a
     generation by clone and carry; otherwise live is re-certified read-only.

  A key build started while `--reingest` is spent is unforced (clone and carry, nothing
  embedded when carry applies; the run logs `reingest_spent` with the `build`) and moves the
  record to the generation it publishes, so the flag's next rerun builds nothing; a change of
  key is never a request to re-embed. A
  candidate the key no longer asks for (held, or recorded before the key changed) switches
  in its own form: before the switch the run logs `action: dense_quantization` with
  `candidate`, its form and the selected one (a held candidate always logs it), and the next
  run builds the selected form by clone and carry, a third generation.
- <a id="rebuild-copy"></a>**A `--reingest` over other extraction rules copies no point of
  live** (`publish.RebuildCopy`, `ensure_staging` mode `uncopied`; no key). Such a build
  re-embeds every document it walks and deletes every point of a document it retires, so a
  copy of live's points was written only to be replaced. When the run creates the staging it
  reads live once: the payload fields `doc_id`, `source_rev` and `rules_v` of every point
  (no text, no vector) and live's control records. When every point names a rules version,
  a document and a revision, and every stored (document, revision) pair has a completion
  marker bound to live under those other rules, the staging is created with live's
  collection settings and payload indexes, live's control records are copied as before, and
  the build writes only its own points, each once. The run logs `action: rebuild_copy` with
  `result: skipped` and the `points` it read; `publish_stage`, the `copy` stage line and
  the `publish` line's `staging_mode` say `uncopied`, and the stage line has
  `control_points` and no `points`.
  - **A document live serves that the run neither walked nor retired still refuses:** before
    the staging exists where the start can know it ([refused before
    embedding](#refused-before-embedding)), and at the end as the last proof. Its
    copied marker is stale at the migration commit, and live still holds a point of its
    revision under an id the build did not write: the commit refuses with the message a
    copied point gave (`representation migration incomplete: N completion marker(s) remain
    under another contract`), the contract stays pending and the alias does not move
    (`completion.stale_completion_markers` with `ancestor`: for a marker bound to live
    under other rules that has no point in the staging it reads ids of live, nothing else).
    A revision whose every id the build wrote again, for example under another document
    id, does not count, as its copy would have been overwritten in place.
  - **A live generation the read cannot account for is copied as before** (`result: copied`
    with `reason` `point_without_rules_version`, `point_without_revision` or
    `unmarked_point`; the read stops at the first such point; `copy` stage `mode: cloned`),
    and the gates that read the copied points refuse as before.
  - **Every other build copies as before:** an ordinary run, a repair on unchanged rules, a
    forced build after another change (embedding revision, labels). The decision is made
    only by a forced build over a live generation whose committed contract names other
    extraction rules, and only when that run creates the staging. A forced build over a
    live generation of another fingerprint reads live's manifest record before the copy
    instead of after it (with `INGEST_COPY_SERVER_SIDE` on it reads that record again after
    the copy: two requests more); no other request is added to a build that copies.
  - **A staging that exists is not decided again.** One an earlier release left copied,
    part copied or marked by its server-side copy resumes as before (the marked copy is
    repeated and proven first); its copied points are deleted or rewritten document by
    document, and the commit check above also refuses a part copy that lacks an unwalked
    document's points.
  - **A release from before this rule refuses the build until it is sealed.** Such a
    release takes every staging for a copy of live, never reads live for a missing point,
    and would publish without a served document the corpus lacks. So the publish state file
    of a staging created without the copy carries `uncopied` and
    [version 3](#publish-state-version), from before the staging exists and through every
    rewrite. On that file the earlier release's ingest stops with `unrecognized publish
    state`, with or without `--reingest`, before it writes anything or reads the staging (it
    has read the alias and whether the live collection exists), wherever the rebuild stopped
    or was refused; its generations listing shows the file as
    `unreadable`. Finish the build with this release, or [remove it](#unpublished-build) with this
    release to go on with the earlier one. The earlier release never writes into
    an abandoned staging: its `--reingest` refuses one stopped before its migration commit
    (`exists from an unrecorded unfinished build`) and builds its own generation by copy,
    under the next free name, beside one stopped after it; once the staging is gone it
    builds its own by copy under that name. A sealed candidate is complete
    and no release rewrites it: at the seal the field leaves the record, and an earlier
    release with the same inputs holds or switches the candidate like one of its own (a run
    that died between the seal and that rewrite leaves the file guarded until this release
    runs again).
  - **The copy keys** (`INGEST_COPY_STREAMS`, `INGEST_COPY_PASSTHROUGH`,
    `INGEST_COPY_SERVER_SIDE`) act on a copy of live's points. On such a build there is
    none: the server-side copy sends no recover call and leaves no mark, copy streams start
    no worker, and the passthrough applies to the control records' copy only.
  - **An ordinary rerun of a stopped or refused rebuild** is refused as before, now always by the
    contract: `representation drift on extraction_rules` until the build's contract is
    pending, `has an unfinished representation migration` after; both name `--reingest`.
    (A staging holding copied points answered `extraction-rules mismatch` there.) A rebuild
    stopped after its contract is committed is finished by an ordinary rerun, which waits
    for the index build, seals and switches without embedding again.
- <a id="interrupted-copy"></a>**A rerun after an interrupted copy** (`finish_interrupted_copy`
  before `ensure_staging`, `qdrant_io.finish_copy`; site tunable
  `INGEST_FINISH_INTERRUPTED_COPY` of the ingest Job, default `true`). A build cloned from
  live copies live's data into the staging (`clone_collection`), then live's control
  records (`_transfer_staging_metadata`), and only then writes. A run that dies during the
  data copy (the Job, or one of its copy streams) leaves the staging with part of live's
  points and no manifest of its own. The next ordinary run resumes the recorded build (step 1
  above, publish state file in place) and, before it copies the control records again,
  finishes the data copy in place: live's payload indexes (one the staging has stays as it
  is), then every live point upserted again by id, then a comparison of the staging's ids
  with live's. The carry guard then judges the staging as it judges a fresh copy, so the build
  carries every unchanged document and embeds only new or changed ones. A crash inside that
  completion is finished the same way by the run after it. The run logs
  `action: interrupted_copy` with `staging`, `live` and `result` `finished`, `kept`
  with a `reason`, or `failed` (below).
  - **Only a provable unfinished copy.** It completes only when the key is on, the publish
    state file named this staging before the run started, no attempt of the build ran forced
    (a forced build carries nothing, and its staging may hold re-embedded points under live's
    ids), live has a manifest, the staging's control collection has no manifest point of its
    own and no record naming the staging (no build has written into it), and every staging
    point id is one of live's. Otherwise (`reason` `ingest_write` or `foreign_points`),
    or when the ids still differ after the completion (`ids_differ`), the staging is left
    as found (or as far as the completion got, only live's points) and the run goes on as
    before: the carry guard refuses and every document is re-embedded. It never creates or
    deletes a collection.
  - **An error stops the run.** An error while the run reads the leftover to establish that
    proof, or while it finishes the copy (a Qdrant error or timeout, a lost copy stream),
    logs `result` `failed` with `reason` `error:<type>` and fails the run with the fixed
    message `the interrupted staging copy could not be finished; nothing was deleted: run the ingest again`. Nothing is deleted and the leftover stays as far as the completion
    got, only live's points; the remedy is the next ordinary run, which finishes the copy.
    The reads that decide whether there is such a staging at all (its build binding, its and
    live's manifests) are `ensure_staging`'s own and fail the run as they do there.
  - **A marked server-side copy comes first.** When the publish state file carries the
    [server-side copy](#server-side-copy) mark, that copy is repeated and proven before
    anything else, with this key on or off, and this completion is not run.
  - **Parameters.** The completed staging keeps what the interrupted attempt created it with:
    its dense quantization form, as any recorded build (step 1), and its shard and replica
    policy, which the distribution gate checks before the switch as for any staging.
  - **Already converging.** A crash after the data copy (before or during the control copy,
    or before the carry decision) leaves complete data. With the key on, the rerun still
    finishes the copy: one more full pass that rewrites every data point with the same id and
    content; then the control records are copied again and the carry guard passes. With the
    key off there is no such pass.
  - **A writer of the dead run.** Copy streams exit within a second of their parent's death,
    but a request already sent, and in the explicit 1/1/1 copy the server's queue of
    unacknowledged `wait=False` writes, is still applied by Qdrant. Such a write is one of
    live's points with live's content, the same as the completion writes; the id comparison
    and the carry guard run after the completion.
  - **When the manual steps are still the answer.** The serving alias was re-pointed between
    the crash and the rerun: the run refuses (`live target no longer matches the recorded
    build predecessor`) before any write. Then [remove the recorded build](#unpublished-build)
    (with only the state file deleted, the next run refuses the staging as an unrecorded unfinished
    build); the next run copies live afresh and carries.
- <a id="dense-reuse"></a>**Dense reuse** (`ingest/dense_reuse.py`, site tunable
  `INGEST_DENSE_REUSE` of the ingest Job: `fresh`, the default, `report` or `reuse`;
  [ADR-0023](adr/0023-dense-reuse-across-rules-change.md), proposed). A change of the
  extraction rules forces a full re-embed of the corpus, though most chunks' dense inputs
  are byte-identical across it. Dense reuse lets such a rebuild take a chunk's dense vector
  from the live generation when the point id and the stored
  [`dense_input_sha256`](#dense-input-digest) equal this build's and the declared embedder
  is the same. `report` measures what it would take and stores nothing different; `reuse`
  takes it (**Reuse** below). The items up to **What it never does** describe `report`;
  `reuse` shares its eligibility, guard and lookup.
  - **When it runs.** Only in a forced build attempt (`--reingest`) with the key at
    `report`, once at the attempt's start, before planning. With `fresh`, on an
    unforced attempt (a spent `--reingest` included: "What a publish run builds", step 2)
    and on a dry run nothing is read and nothing logged. A document's lookup runs after its
    completion and is not counted in its upsert seconds.
  - **Eligibility** (`ineligible_reason`), against the live generation the build
    started from (`previous`): `no_live` (none, or no committed manifest in its control
    collection); `manifest_differs` (live's manifest differs from this run's on a
    re-embed field other than `extraction_rules`: model, revision, dimension, embed mode,
    contextual or sparse settings, schema); `rules_equal` (same extraction rules: a repair
    on unchanged rules never looks anything up); `vector_config_differs` (live's dense
    size or distance, as the server reports them, differ from the staging's). Quantisation
    is not compared: it is derived from the stored float32 originals.
  - **Drift guard** (`run_guard`): one payload scan of live, then the 100 points with the
    longest stored text and 100 drawn uniformly, seeded by the staging name, read whole.
    A sample is admitted only when its stored payload rebuilds (`embed_text.build_embed_text`)
    the string whose digest it stores; admitted strings are embedded now and compared by
    cosine with the stored vectors. `pass` needs at least 150 admitted, a median of at
    least 0.9995 and a minimum of at least 0.99; fewer admitted is `guard_unusable`, lower
    figures `guard_failed`; no point with a digest is `no_digest` (a generation written
    before the field), which looks nothing up. The thresholds are constants of the module.
  - **Lookup** (`lookup`, `Report.observe`): after each document's completion, its
    chunks' stored points are read from live by id (`retrieve`, digest and vectors),
    paired by the id the server returns, and a chunk is a hit only when live's stored digest
    equals the digest of this build's dense string. For each hit the fresh vector is
    compared with the stored one by cosine. In report mode lookups run for every eligible
    live with digests, whatever the guard found, so the hit rate is measured either way.
  - **Logs** (counts, figures and codes; never text): at the start one
    `action: dense_reuse` line with `mode`, `live`, `result` (`report` when lookups run,
    `fresh` when not), `reason` (an eligibility code, a guard result other than `pass`, or
    `error` with `error_type`; null for an eligible live whose guard passed) and `guard`
    (`sampled`, `admitted`, `median`, `minimum`; null when nothing was sampled); per
    document `action: dense_reuse_doc` with `doc_id`, `chunks`, `hits`, or `result: error`
    with `error_type`; after the attempt's documents `action: dense_reuse_done` with
    `documents`, `chunks`, `hits`, `hit_rate`, `cosine` (`min`, `p1`, `p10`, `median`,
    `max` of the hits) and `errors`. The counts are per attempt: a resumed attempt does not
    count the documents an earlier attempt completed. Existing log lines are unchanged.
  - **What it never does.** Report mode observes: a failed read of live or of the guard logs
    its code and the document and the build go on as with `fresh`. Live is only read. Every
    chunk is embedded and written exactly as with `fresh`: the stored points, markers,
    manifest, staging name, rules version and generation fingerprint are the same for both
    values (the key is in none of them), and the next ordinary run after a report build is
    as after any other. Cost: one payload scan of live, a read of up to 200 points and up to
    200 inputs embedded at the start (in requests of at most `embed_request_max_inputs`),
    then one read of each document's chunk points from live.
  - <a id="dense-reuse-take"></a>**Reuse** (`reuse`; `Reuse`, `decide`, `take`,
    `written_matches`). A forced build (`--reingest`) with the key at `reuse` decides once
    per attempt, before planning: a new build before its first publish-state record, a
    resumed one after its staging is resolved. The decision is the eligibility above, with
    live's dense size and distance compared with the ones this build creates, then the drift
    guard; it passes only when every check passes, and the build records `dense_reuse: on`
    in its publish-state record (`off` otherwise). Then:
    - Before each document is embedded, its chunks' points are read from live by id
      (`retrieve`, 256 ids per request; digest and dense vector) and a chunk whose stored
      digest equals its own takes that vector; only the misses' dense strings are sent
      (`embed_batch(reused=...)`). Sparse vectors are computed for every chunk. Vectors are
      read only from `previous`, never from the staging (whose clone of live loses the
      revision's points before the upsert) nor from another generation.
    - After the document's points are verified and before its completion marker, up to 8
      of its taken points (seeded by the source revision) are read back from the staging
      and from live and compared component for component. A difference raises: the document
      fails with no marker, the record becomes `revoking` and the run stops after it.
    - A resumed attempt of a build recorded `on` takes vectors again only if the key is
      still `reuse` and eligibility and the guard pass again; otherwise the record becomes
      `revoking`. A `revoking` record makes the attempt
      delete every completion marker bound to the staging, then record `off`, so every
      document is embedded. `off` never turns back on for that build; a new build decides
      afresh. A sealed (held) candidate switches as built whatever the key says.
    - A resumed attempt that decides nothing drops nothing (proposed 2026-12-24). When the
      check could not run (no answer from the endpoint, a failed read), the attempt stops
      before any document with `the sample check of dense reuse could not run (<error type>);
      nothing was dropped and nothing embedded: run the same ingest again, or set
      INGEST_DENSE_REUSE=fresh to embed every document`. An attempt without `--reingest` is
      refused as any unfinished rebuild is, and the record and the markers stay for the next
      one with it.
    - Counts: before each document's upsert, one line (`doc_id`, `source_rev`, `reused`,
      `embedded`) is appended to `publish-<alias>.dense-reuse.jsonl` beside the publish
      state; the last line per revision counts, so a resumed attempt counts each document
      once. A new build removes the file, and the switch removes it with the state.
    - **Receipt.** A build recorded `on` that took at least one vector writes a
      `dense_reuse` object into its publication receipt: `source` (live's physical
      collection), `source_build`, `documents`, `reused`, `embedded`, `guard` (as in the
      log) and `chain` (1, or one more than live's own `chain`: reuse builds in a row). An
      unforced build cloned from such a generation copies its object, since its carried
      points keep those vectors; a forced build that took none records none. Readers of the
      receipt read named keys only; the content seal, the build binding and the serving gate
      do not read the object. `generations.sh list --format json` shows it as `dense_reuse`
      for a generation that has one.
    - **Logs** (fixed codes, never text). At each attempt's start (not when it stops because
      the check could not run) one `action: dense_reuse` line with `mode: reuse`, `live`, `result` (`reuse` or `fresh`), `reason` (null when
      it reuses; an eligibility code, `guard_failed`, `guard_unusable`, `no_digest`, `error`
      with `error_type`, or `recorded_off` for a build already recorded `off`) and `guard`;
      INFO when it reuses, WARNING otherwise. Per document `action: dense_reuse_doc` with
      `doc_id`, `chunks`, `reused`, `embedded`, or, when live could not be read for it,
      WARNING `result: fresh`, `reason: lookup_error`, `error_type` (that document embeds
      whole and the run goes on). A revocation logs WARNING `action: dense_reuse_revoked`
      with `staging` and `reason` (`key`, a decision reason, or
      `written_differs`), and the next attempt's drop logs `action:
      dense_reuse_markers_dropped` with `staging` and `markers`. After the attempt's
      documents, `action: dense_reuse_done` with `mode: reuse`, `documents`, `chunks`,
      `reused`, `embedded` and `errors` (per attempt; the receipt has the build's totals). An
      attempt that fell back logs only the start line and this summary, with `reused` 0 and
      no document lines.
    - **Failure table.** Per run (embeds everything): not eligible, guard failed or unusable,
      any error before a new build's verdict, a resumed attempt whose key changed.
      Per attempt (stops, keeps what is done): any error before a resumed build's verdict.
      Per document (embeds that document): live unreadable for it. Per chunk (embeds that
      chunk): no point with that id in live, no digest, a different digest. Per build
      (revoked, every document embedded at the next attempt): a taken vector that does not
      read back as live holds it.
    - Cost: the guard's up to 200 inputs per attempt, one read of live per
      document and one read of up to 8 points from each of two collections per document;
      the embedding requests are the misses' plus the guard's.
- **Rollback / disposal (operator actions, never automatic):** superseded
  data/control pairs and immutable build aliases remain retained; safety
  snapshots remain until an operator deletes them with the guarded
  snapshot-only command below. The one supported re-point is going back across an
  extraction-rules change ([install_and_ops](install_and_ops.md#upgrade-across-a-rules-change)):
  `retire_legacy.sh --rollback --confirm mainframe_manuals --to <generation>` points the alias, in one atomic call, only
  at a generation published under it with a readable manifest, with no ingest running (the
  operator's precondition; it takes no publish lock), and the earlier release is deployed
  after it. Any other direct alias repointing is not a verified administrative rollback:
  the accepted [lifecycle contract](evidence-contract.md) requires target schema,
  content, executable/config compatibility and policy checks under writer
  serialization. Retained disposal additionally requires maintenance-wide
  admission stop and drain, explicit platform retention/recovery inputs, and
  persistent tombstones before data deletion while retaining required controls.
  Counts, dimensions or elapsed cache TTL alone authorize neither operation.
  Data disposal of a named superseded build is the guarded command under
  [data disposal](#data-disposal); at the site it runs through
  `sh scripts/airgap/generations.sh dispose`, which proves the deployed
  agent reader-aware, holds it at 0 replicas around the Job and restores it.
  Each stop and restore patch is conditional on the Deployment version it
  read (a refused one reads and checks again, a bounded number of times),
  and a launcher creates its Job create-only and suspended, starts it (by
  its uid) only after a final held-at-0 check, and deletes only that Job, by
  its uid ([launcher](deploy.md#data-disposal-launcher)).
  Guarded administrative rollback remains separate work. Do not delete
  retained pairs or their controls using the old manual GC recipe: a
  retained control collection, and every control collection that holds a
  retirement tombstone, is never deleted.
- <a id="retained-generations"></a>**Retained generations and their snapshots:**
  `python -m rosetta.ingest.generations list [--progress <inventory>]
  [--format json]` is read-only and lock-free, a point-in-time view. Per
  build of the configured alias it prints the data/control pair, build id,
  aliases, phase (`live`, `retained`, `sealed`, `inconsistent`,
  `data-missing`, and from a retirement tombstone, which overrides the
  alias-derived phase, `retiring`, `retired` or `tombstone-invalid`), the newest completion-marker `finished_at` and the rank
  among retained builds, point counts, whether the publish sidecar names it,
  and every snapshot of the pair on every direct peer (`QDRANT_PEER_URLS`)
  with its exact size: data-collection snapshots as `SNAPSHOT` lines,
  control-collection (`__completions`) snapshots apart as
  `CONTROL_SNAPSHOT` lines marked retained, each with its own count and
  bytes on the build line and in the `TOTAL` line. Qdrant reports no collection disk bytes (v1.19.2
  telemetry returns `disk_usage_bytes` 0 for populated segments), so data
  size is printed as not reported. Collections with the alias prefix but no
  build binding are listed as not managed. Of a build that no run published, with or without a
  receipt, the text listing says whether the next ingest finishes it (the sidecar records it) or
  [`dispose-unpublished`](#unpublished-build) removes it. Without `--progress` the sidecar
  is not read and nothing is reported disposable; with a single entry
  endpoint on a multi-peer cluster the snapshot view is marked incomplete.
  `dispose-snapshots --progress <inventory> --build-id <uuid>...` (the
  existing ingest inventory file, whose directory holds the publish lock and
  sidecar; a missing file refuses) is a dry run by default; `--execute` deletes, on each peer,
  the snapshots that peer lists under the named builds' data collections,
  including operator pre-change snapshots of them. Snapshots of the build's control collection, operator
  pre-change ones included, are never planned or deleted: the control
  collection is kept with the build (the build is the unit of disposal), so the plan
  shows them as `RETAIN` lines and `PLAN total` states the data
  snapshots and bytes to delete and the control snapshots and bytes
  retained. After `--execute` the `DONE` line states the data snapshots
  and bytes deleted, that every peer lists no data snapshot of the named
  builds, and the control snapshots and bytes that remain, all read again
  from every peer; a peer whose listing cannot be read stops the run
  (exit 3) with no `DONE` line. It takes the publish lock for the whole run (a held lock
  refuses, never waits), recomputes the plan under it, re-reads the aliases
  before each delete, decides each delete by listing that peer again (a 404
  also means "not on this peer"), and appends an audit record
  `snapshot-disposal-<alias>.jsonl` beside the lock: who ran it
  (`--operator`, else the login name, else the uid) and when, plus
  `--recovery-ref <ticket>` when given (optional), the planned data snapshots and the retained control
  snapshots, each deletion, and on `done` the data snapshots and bytes
  deleted and the snapshots that remain. A rerun converges from
  the stored state: deleted snapshots are no longer listed. A named build is
  refused, and nothing is deleted, unless it is `retained` (both immutable
  aliases consistent, serving alias elsewhere), no other alias names its
  pair, the sidecar is readable and does not name it as staging or
  previous, every peer listing was read, and it is outside the newest
  `--keep` retained builds ordered by newest marker `finished_at` (default
  1; `--allow-below-keep` lowers a larger site value to the floor 1, never
  0; a missing time or a tie at the boundary is protected). Targets are
  named by full build UUID only. Snapshots are never served, so no reader
  stop is needed; what is given up is the second on-cluster copy of that
  generation (on a distributed source the safety snapshot is node-local and
  was never a restore point, [deploy](deploy.md#distributed-recovery)); the
  retained collection stays the rollback point. Forbidden to it: deleting a
  data or control collection or any alias, and selecting by name, pattern,
  count, size or age. Deleting a collection orphans its snapshot files on
  v1.19.2 (no longer listed, still on disk, listed again if the name is
  recreated), so later data disposal must delete snapshots first.
  At the site every command of the module runs through `sh scripts/airgap/generations.sh`
  ([deploy](deploy.md#generations-job)), which fixes `--progress` to the
  ingest inventory on the ingest work volume. The Job is the ingest Job's
  shape, so `list` also runs with the writer key although it only reads.
- <a id="unpublished-build"></a>**Removal of a build that was never published** (proposed 2026-12-24):
  `python -m rosetta.ingest.generations dispose-unpublished --progress <inventory> --collection <name>`
  removes what a refused, stopped or abandoned run left: the publish state file that records the build
  (and its dense reuse counts), its data collection, its `__completions` collection and every snapshot of
  both ([steps](install_and_ops.md#remove-an-unpublished-build)). Never published means that no alias names
  either collection and the control collection holds no tombstone: a publication gives both their immutable
  aliases in the call that moves the serving alias, and a disposal keeps the control alias and a tombstone.
  - The name is the one the listing prints, one per run (`E_COLLECTION`). It refuses a pair that an alias or a
    tombstone marks (`E_PUBLISHED`), a receipt this release cannot read (`E_RECEIPT`), an unreadable sidecar or
    one that names the build as the predecessor (`E_SIDECAR`), and an incomplete peer view (`E_PEERS_INCOMPLETE`).
  - A dry run prints the plan, whether the sidecar records the build, and `PLAN DIGEST` over the points and
    snapshots it read; `--execute` needs that digest, holds the publish lock and recomputes the plan
    (`E_PLAN_CHANGED`). Aliases, tombstone, receipt and sidecar are read again before each delete.
  - Order: the state file (no run then resumes a build that is half deleted), the data, the control
    collection, each after its snapshots and confirmed absent on every peer. So what a stopped removal leaves
    still carries the build's name in the listing; a new dry run and its digest finish it.
  - Nothing serves such a build: no reader stops. Two lines in the audit record of data disposal
    (`unpublished-started`, `unpublished-removed`) say who and when.
- <a id="data-disposal"></a>**Data disposal of a superseded build:**
  `python -m rosetta.ingest.generations dispose --progress <inventory>
  --build-id <uuid>` removes one build's data unit: its data collection, its
  data build alias and every snapshot of that collection on every peer. Its
  `__completions` control collection (markers, manifest, receipt, catalog
  entries), its control build alias and a retirement tombstone stay, with no
  purge; the serving alias, the live pair, the sidecar and the inventory are
  never touched. **Where it runs:** at the site through
  `sh scripts/airgap/generations.sh dispose`
  ([deploy](deploy.md#generations-job)): the Job mounts the ingest work volume
  (the inventory, the publish lock and the sidecar) with `--progress` fixed to
  the ingest inventory, and holds the Qdrant writer key and every peer URL.
  With `--execute` the launcher does the reader stop below itself and sets
  `--readers-stopped`; the operator gives the build, `--plan-digest` and
  `--recovery-ref`. The agent is held at 0 for the run and restored
  afterwards: schedule it as a short serving outage
  ([expected outage](deploy.md#data-disposal-launcher)). It refuses while the
  scheduled site evaluation can read the corpus
  ([deploy](deploy.md#site-eval-disposal)). The module CLI on
  a host that mounts the same volume remains the development path.
  **Reader awareness and deploy order:** the agent refuses a build with a
  `retiring` or `retired` tombstone (exact reads and source-listing cursors
  answer 404 unavailable, [error contract](agent.md#2-error-contract)), also
  while both immutable aliases still resolve. `--execute` runs only in a
  release whose code says so (`build.READERS_REFUSE_TOMBSTONED_BUILDS`, a
  code constant set together with that reader, never a flag, the environment
  or a file; `E_READERS_UNAWARE` otherwise). The constant describes the
  release that runs the command, not the agent that is deployed, so the
  order is: (1) deploy this release's agent on every replica, (2) scale the
  agent to 0 and confirm no pod is left, (3) run the dry run and then
  `--execute`, (4) scale the agent back. The site launcher refuses (1) unless
  the agent container of `deployment/rag-agent` is this release's agent image
  by the registry digest it verified against the signed MANIFEST and every
  running replica runs that digest, and does (2) to (4) itself
  ([deploy](deploy.md#generations-job)); the launcher must therefore come
  from the release the deployed agent runs. If the Job has not finished when
  the launcher ends, it deletes the Job before (4): when the delete is
  accepted but the Job's pod is not seen to stop within the bound, (4) runs
  with a warning; when the delete request itself fails, the agent stays at 0
  with its replica record and a rerun does (4) once the Job has ended. An agent older than this release does not read tombstones
  (observed 2026-11-28 on the pinned server with the cc6c5aaf agent): it
  still serves a `retiring` build whose two aliases are present, and answers
  503 instead of 404 for a `retired` one; search and answers on the live
  alias are the same in both releases. Older ingest tooling lists a retired
  build as `data-missing` and publishes normally.
  Contract of the command:
  - `--progress` must be the inventory the alias was published from, for
    `dispose` and `dispose-snapshots` alike: the publish lock of the alias
    (`publish-<alias>.lock`) must already exist beside it and the path must
    be the regular file itself, not a symlink; otherwise `E_PROGRESS_UNBOUND`
    before anything is read. The lock and the sidecar are whatever sits
    beside the given file, so another existing file, a copy in another
    directory or a symlink would exclude no publisher. A whole work
    directory copied with its lock file is not detected; the site launcher
    fixes the path.
  - One build per run, named by full build UUID. Refused unless the build is
    `retained`, is not the serving target, has no foreign alias, is not named
    by a readable sidecar, every peer answered, and it is older than the kept
    set. The kept set is computed without the target: the newest `--keep`
    retained builds that carry a content seal (default 1, floor 1,
    `--allow-below-keep` lowers a larger value to 1); an unsealed schema-1
    build inside that range is protected but does not count; a missing time
    or a tie with the oldest protected build refuses. Each kept build must
    pass `verify_publication_seal`, and a schema-3 build
    `verify_build_catalog`, in the dry run and again under the lock (one full
    scan with vectors per kept build).
  - The dry run prints the plan and `PLAN DIGEST <sha256>` over the alias,
    the live target, the build, its data point count, each peer's snapshots
    (name, size, checksum, time), the kept builds, N and the override.
    `--execute` needs `--plan-digest` (recomputed under the publish lock; a
    difference refuses) and `--readers-stopped <UTC time>`, the attestation
    that every reader (the agent, scaled to 0) was confirmed stopped; the
    tool cannot observe pods and records the attestation, `--recovery-ref`
    and the operator in the tombstone. `--recovery-ref <ticket>` is required
    with `--execute` (the delete cannot be
    undone from the cluster), also on a resume, which records its own;
    without it the run refuses with `E_RECOVERY_REF_REQUIRED` before
    anything is read. It stays optional for `dispose-snapshots`. Online
    disposal is not supported.
  - Steps under the publish lock, each reading the stored state it would
    produce before acting: (S1) the serving alias re-read (when it names the
    build or resolves to nothing the run refuses with `E_LIVE` and writes no
    tombstone; a rerun once the alias is back converges), then tombstone
    `retiring` written into the control collection and read back; (S2)
    aliases re-read, data build alias deleted;
    (S3) every snapshot deleted through the peer that stores it, then every
    peer must list none; (S4) the data collection deleted and confirmed
    absent through every peer; (S5) tombstone `retired`. Snapshots go before
    the collection because a collection delete orphans its snapshot files
    (they are listed again if the name is recreated). Serving target,
    aliases, sidecar and the stored tombstone are re-read before each delete.
  - <a id="tombstoned-serving-build"></a>Recovery from a `retiring` tombstone on the serving build. S1's re-read
    and its write are two calls (Qdrant aliases have no compare-and-swap), so
    a hand move of the serving alias onto the build between them stores the
    tombstone on the serving build. S2 then refuses with `E_LIVE` and
    nothing is deleted, but the agent answers 404 for exact reads of that
    build until one of these is done. Search and answers keep serving it
    meanwhile, and the agent signals the state: the warning log event
    `serving_build_tombstoned` and `/healthz` `serving_warning` at 200
    ([serving gate](agent.md#serving-contract)); both clear once
    one of these is done:
    - The move was not meant (the disposal should go on): point the serving
      alias back at the build the dry run's `PLAN live` line named, then
      rerun the same `--execute` command. It resumes from the tombstone and
      ends `retired`.
    - The build is meant to keep serving (the disposal is abandoned): no
      command removes a tombstone. The one safe manual step deletes that
      single point, and only while `list` shows the build `retiring` and
      serving, with its data build alias and data collection present (S2
      never ran, so the tombstone is the run's only write) and no publish or
      disposal running. Never do it for a `retired` tombstone or one whose
      build lost its data build alias. `KEY` is the full-access `api-key`
      of the `<release>-apikey` Secret (never the read-only serving key), and
      `$KC -n "$NS" port-forward svc/<qdrant> 16333:6333` runs in a second
      terminal:

      ```sh
      ID=$(python3 -c 'import sys, uuid; print(uuid.uuid5(uuid.NAMESPACE_URL, "retirement-tombstone|" + sys.argv[1]))' <control>)
      curl -fsS -X POST -H "api-key: $KEY" -H 'Content-Type: application/json' \
        "http://127.0.0.1:16333/collections/<control>/points/delete?wait=true" -d "{\"points\":[\"$ID\"]}"
      ```

      `<control>` is the build's `__completions` collection from `list`.
      Afterwards `list` shows the build `live` with no tombstone, its seal
      verifies again (the seal predates the tombstone), and other disposals
      are no longer refused with `E_RETIRING_PENDING`. The audit record
      keeps the run's `started` line.
  - The tombstone (`record_type: retirement-tombstone`, one point at a
    deterministic id in the control collection) is the only resume evidence.
    A rerun of the same command after a stop at any point continues and
    converges; once a `retiring` tombstone exists the rerun is gated only by
    delete-safety (serving target, foreign alias, sidecar, every peer
    answering, the lock), never by keep-N or the kept set's seal, so a
    started disposal can always finish. A resume does check the kept builds
    the tombstone recorded: when one is no longer a retained build that
    verifies, the dry run and the run print `WARNING: W_KEPT_UNVERIFIED`
    and still finish. The `retired` update records the finishing run in
    the tombstone's `completion` (whether it was a resume, its own
    `--readers-stopped`, operator and recovery ref, and those unverified
    kept builds); every executing run also appends a line to the audit
    record `data-disposal-<alias>.jsonl` beside the lock when it starts or
    resumes, and the file gets exactly one `retired` line per disposed
    build (a run stopped after storing the `retired` tombstone leaves it to
    the next `--execute` rerun, which writes nothing else). While one build is `retiring` no
    other build is disposed of. A snapshot made after the plan is not in the
    tombstone's record: the recorded digest then refuses and the dry run
    prints a resume digest that names it. A retired build's rerun reports it
    and writes nothing to Qdrant. The tombstone is inside the build's control seal on
    purpose: a tombstoned build never passes a seal check and is never a
    rollback point. It carries ids, names, counts, sizes, times and digests,
    no per-chunk index.
  - Publication afterwards: a retired control collection reserves its name
    (a build whose derived name collides is allocated a suffix), and staging
    preparation refuses to remove a control collection that holds its own
    receipt or a tombstone. The next ordinary ingest needs no cleanup step.
- `should_skip`: exact-sha plus (`upserted` or `skipped` always — `skipped`
  records an earlier already-complete check — or `dry` only when
  the current run is also dry; a real run never skips prior `dry`).
- `load_inventory`: latest record per path; torn lines ignored; appends
  open/close per record (crash-safe — a mid-run crash keeps every completed
  record).
- `spawn` context: workers re-import the tree — never switch branches
  mid-run. Per-worker cached settings/embedder/context-client/cache/Qdrant
  (ingest timeout); env inherited under spawn.
- `resolve_workers`: capped to `[1, 2*CPU]`; `Settings.ingest_workers`
  defaults to `CPU-1`; `--workers 0` means default. For the default, CPU means
  the CPUs the process can use (`config.available_cpus`): the lowest of the affinity
  mask (`os.process_cpu_count()`) and the cgroup CPU quota (v2 `cpu.max`
  from the process's own cgroup up to the mount root, else v1
  `cfs_quota_us/cfs_period_us`), rounded down, at least 1. So a Job limited
  to 2 CPUs on a 64-core node defaults to 1 worker. Without a quota it is
  the affinity count. The `2*CPU` cap deliberately counts the node's CPUs: it
  bounds runaway values, it is not sizing, so an explicit `INGEST_WORKERS`
  above the quota is used as given. Workers wait on the embedding (and
  context) endpoints, so oversubscribing can raise throughput. Memory, not
  CPU, is the OOM risk.
- In-flight window `max(2, workers*2)` caps pending parse+upsert work so
  slow upserts never let the parent hold unbounded vectors in RAM;
  first-completed pump; upsert streams default 4 (bounds 1–8).
- `_DocLocks`: per-revision threading locks (retained, bounded by unique
  revisions) serialize same-revision check-delete-upsert sequences across
  the parallel streams — coexisting revisions under one `doc_id` take
  different locks and proceed concurrently.
- `_parse_one` traps everything and returns a plain `InventoryRecord(status="error")`
  (message capped at 500 chars, exception class name in `error_type`, doc id or filename
  stem, zero pages/chunks) plus a dummy parsed doc; the future-exception path uses an
  empty sha. One bad PDF never kills a run that has begun to parse, including a file the planner cannot read (§1); a file that is refused before its text is read [stops the run before it embeds](#refused-before-embedding). Records must stay picklable across spawn
  IPC (no exception objects — unpicklable exceptions like `httpx2.HTTPStatusError` from
  contextual LLM calls would crash `ProcessPoolExecutor` across process boundaries).
- A worker that dies (e.g. OOM-killed) breaks the pool and fails every
  in-flight parse with `BrokenProcessPool`. Those files are requeued
  (`parse_requeued` log line) and, once the broken pool has drained, re-parsed
  one at a time in a fresh pool before any new file starts. Each is resubmitted
  exactly once; the one that breaks the pool alone gets a
  `BrokenProcessPool` error record and is not retried. Like any error, it
  blocks the migration commit and exits non-zero. A worker can also die
  between a returned parse and the parent's next submit; that submit then
  raises `BrokenProcessPool`. The file being submitted never reached a
  worker: it is held, not suspected, and starts after the suspects clear,
  while the in-flight parses fail and are requeued as above. With nothing in
  flight the pool is rebuilt at once. Neither case aborts the run. If
  `max(3, window)` documents in a row (floor `_MIN_PARSE_CRASH_LIMIT`) each kill a fresh
  pool, with no parse returning in between, the run raises unpublished,
  because the workers cannot run at all.
- SIGTERM while the parse pool exists stops every parse worker before the
  run dies (escaped defect 2026-10-25: the default action killed the parent
  alone and its spawn workers and resource tracker kept running). The
  handler terminates each multiprocessing child (killed after 5 s), restores
  the default disposition and re-sends SIGTERM, so the exit status is still
  death by SIGTERM (143 as a container's PID 1) and no record is appended
  after the signal; the next run resumes from the ledger as after any crash.
  A signal inside `pool.submit` waits for it to return, so a just-spawned
  worker is never missed. A caller's own SIGTERM handler is left in place.
- Result accounting: `skipped` + `upserted` both count as files-ok; only
  `upserted` adds upserted chunks. `empty` (zero-chunk doc) and
  `error` count as failed and exit nonzero, in a `--dry-run` as in a real run:
  a dry run records `empty` with the same fixed message. The summary logs files-ok/failed/chunks/parse and
  upsert seconds/pages-per-second/elapsed-ms and warns on failures;
  exit `1` iff any failure.
- Dry-run embeds nothing (parse + chunk only); used by ingest unit tests.
- Logs are one JSON object per line — ids and counts only, never PDF text or
  secrets; parse workers return records for the parent to log. A parse
  worker starts with no logging of its own, so every pool (the first and each
  one rebuilt after a crash) runs an initializer that installs the parent's
  JSON handler on the stderr the worker inherits, at the parent's root level
  (`--log-level`). What a worker logs itself, such as the `embed`
  diagnostics of section 7, therefore reaches the ingest output once, with the
  parent's envelope (`ts`, `level`, `logger`) and without the parent's
  trace ids (spans are parent-only). The HTTP client's one INFO line per
  request (loggers `httpx2` and, for the store, `httpx`) is held at WARNING in parent and workers: contextual ingest
  sends a request per chunk, and the `embed` lines already count requests and
  report failures. Worker volume therefore grows with embedding calls, not
  with chunks. Each record is one write of one line; a pipe keeps a write of
  up to 4 KiB (PIPE_BUF) whole, and worker lines are short JSON objects of ids,
  counts and timings, far below that.

<a id="refused-before-embedding"></a>
### Refused before embedding

A publication asks the checks of its end whose inputs exist at its start, and refuses with the code
`refused_before_embedding` (`ingest/early_refusal.py`, called at the end of the `resolve` stage). It does so
under the publish lock and before the first write, the first embedding or model request (the sample of
dense reuse included) and the first parse worker. It is read-only and logs one
`action: refused_before_embedding` line per reason: ids, paths, labels and what to do, never manual text.
[Operator steps](install_and_ops.md#refused-before-embedding).

- **When.** Every run that builds: ordinary, `--reingest`, with a hold, and a resumed one. Not a run that
  only certifies live again, and not a sealed held candidate, which embeds nothing.
- **Served documents nothing replaces** (`not_in_folder`, `other_labels`). One paged read of the completion
  markers, one per document, never of the points; a marker that looks left over costs one more read of at
  most one point, and counts only when its revision has points. A revision is accounted for by
  `refresh_lineage`, by a walked file that reads as the same revision, or by the retirement plan. A resumed
  build is judged by its staging's markers, since the first attempt already replaced some documents. Ten or more
  of them, or more than half of the served documents, put the check of the folder's mount before any other advice. A
  retirement is printed only as a value that the ingest command takes.
- **Files the parse worker would refuse before it reads their text** (`file_refused`): the name of a text
  document, a document id with hidden characters, the bounds on bytes and pages, a text line over its bound, a
  skipped heading, a file that does not open. Any one of them leaves the run unpublished. Only files that these
  extraction rules have not read to their end are opened, so a rules-change rebuild opens all.
- **Collection distribution** (`settings`): an incomplete policy, or fewer peers than copies.
- **It never replaces the end.** It refuses only what the end refuses, and the end stays the proof. Left to
  the end: a document without text, the bounds on passages and on the embedding input (all need the whole
  parse; `--dry-run` shows them), points without a marker (a read of every point), the state of shard copies, a
  live build that moved meanwhile, and every read-back of what the build wrote. Files that exchanged their
  names are left to it too: such a build can end `incomplete`, and the same command run again publishes it.

<a id="stage-timing"></a>
### Stage timing

Every run (publish, full ingest, rerun of a serving generation, dry run) logs one
line as each stage starts, one as it completes, and one summary when the run ends, also
when it raises, exits non-zero or is interrupted from the keyboard. A killed run (SIGTERM,
SIGKILL, an evicted pod) logs no summary and no end line for the stage it was in: its last
`stage_start` line names that stage; no signal handler is installed. It is always on and has no key; nothing it does reads, writes or
calls anything the run would not (`ingest/stage_timing.py`). Lines carry names,
counts and seconds only, never document text, exception text or keys. Seconds are
monotonic wall seconds rounded to the millisecond.

- **Start line:** `{"action":"stage_start","stage":<name>}`, nothing else.
- **Stage line:** `{"action":"stage","stage":<name>,"seconds":<wall>,...}` with the
  stage's counts; `collection` names the collection it worked on. A stage an exception
  left logs `"failed":true` at WARNING. A stage appears only when the run reaches it.
- **Summary:** `{"action":"stages","result":"ok"|"failed","total_seconds":...,
  "unattributed_seconds":...,"stages":[{"stage":...,"seconds":...},...]}`, stages in
  run order, at WARNING when `result` is `failed`: the run raised, or exits non-zero
  (failed documents: the `done` line counts them). `failed_stage` names the stage the
  run's exception left, by name only; it is absent when the exception came between
  stages or the run failed on documents. `unattributed_seconds` is the total less the
  stages: the work between them (control reads, lock and sidecar writes, alias
  re-reads). The stages are flat, so their seconds and the unattributed rest add up to
  `total_seconds`; rank the stages by `seconds` to find where a run spends its time.
- **Inside the document stage:** `seconds` is the stage's wall time. `worker_seconds`
  sums, over every document, the time parse worker processes spent per step, and
  `stream_seconds` the time the upsert streams (threads) spent; both are sums over
  concurrent workers, so either can exceed `seconds`. A `worker_seconds` total near
  `workers × seconds` means the parse workers were busy all along; a `stream_seconds`
  total near `upsert_streams × seconds` means the writes were. Counts: `documents`
  (queued), `pages`, `chunks` (points written), `dense_requests` (POSTs to the
  embedding endpoint that answered; a document's failed call adds none; 0 with hash
  embeddings), `workers`, `upsert_streams`.
  - `worker_seconds`: `parse` (private copy, parse, chunking and bounds), `context`
    (contextual prefixes, only with `CONTEXTUAL_EMBED_ENABLED`), `dense` (waiting for
    dense vectors: the endpoint's answers, the [waits for a busy
    one](#embedding-endpoint-busy), or hash compute), `sparse` (local BM25,
    including its model load once per worker). A document that failed counts the steps
    it finished.
  - `stream_seconds`: `lock_wait` (revision lock), `check` (completion check),
    `delete` (old markers and points), `upsert` (point writes), `verify` (read-back of
    the written points, and with `INGEST_DENSE_REUSE=reuse` the read-back of reused
    vectors), `marker` (completion marker write).
- **Other parts:** `plan` has `identity_seconds` (the identity gate again) and
  `verify_seconds` when it verifies skips and carries in one payload pass; `copy` has `mode`, `points` and `control_points` (points copied into
  the data and the control collection; no `points` when no data point was copied, as in
  `uncopied`, whose one read of live's point payloads is in the stage's `seconds` and
  in none of the request counters below), `readback_seconds` (the id-set check) and the
  summed seconds and count of its requests, both collections together: `read_seconds`
  and `read_requests` (reads of live: scrolls and, in a fanned-out copy, each page's
  retrieve), `write_seconds` and `write_requests` (upserts to staging). Summed call
  seconds can exceed the stage's wall `seconds` when requests overlap (the pipelined
  copy writes one page while it reads the next; `INGEST_COPY_STREAMS` over 1 runs pages
  side by side); a `write_seconds` near `seconds` means the copy waited on writes, a
  `read_seconds` near it on reads. With `INGEST_COPY_PASSTHROUGH` on, `copy` also has
  `passthrough_fallbacks`: how many copy passes fell back to the decoded copy (each
  collection's copy with one stream, each copy stream with several; one per
  `copy_passthrough` line); the field is absent with the key off, and from a `copy` stage
  that copied no points (`fresh`, `sealed`) or failed. With `INGEST_COPY_SERVER_SIDE` on,
  a `copy` stage that creates the staging has `server_copy_fallbacks` (1 when the data copy
  fell back to the points API, else 0); when the peers made the copy, also on the run that
  repeats a marked one, it has `server_copy_calls` (answered recover calls) and
  `recover_seconds` (first call to passed proof), `readback_seconds` holds the id-set reads
  of the proof, and the read and write fields count the control copy only.
  `carry_seal` has `carry`; `carry_seal`,
  `seal` and `seal_verify` have `points` (data points read with vectors) and, when the
  pass computes in [seal schema 2](#seal-schema), `text_vectors` (value lists it kept as
  text, data and control points together; absent from a schema 1 pass); `verify`
  has `reused` (the migration's payload pass was reused).

| Stage | What it does | What makes it slow | Key that affects it |
|---|---|---|---|
| `scan` | Walks and hashes the corpus (publish; a dry run scans inside `plan`) | Corpus bytes, corpus volume read speed | — |
| `identity` | Opens every document to resolve its id; collapses byte-identical copies and refuses colliding ids (publish; `plan` repeats the gate, its `identity_seconds`) | Documents opened | — |
| `resolve` | Publish lock, live generation, sidecar, build identity, removal plan | Control reads only | — |
| `dense_reuse` | Only a new `--reingest` build with `INGEST_DENSE_REUSE=reuse`: the eligibility check and the endpoint's sample check against live, before the copy (the sample's embedding requests are not in `dense_requests`) | Endpoint speed, sample size | `INGEST_DENSE_REUSE` |
| `copy` | Prepares staging: copies live's points with vectors, and its controls, into the new generation (`mode` `cloned`); a `--reingest` over other extraction rules reads live's point payloads once and copies the controls only (`uncopied`, [a rebuild without the copy](#rebuild-copy)); `fresh`, `reused`, `repaired`, `sealed` copy nothing or only controls. On the rerun of a build whose data copy was interrupted, first finishes that copy in place (its `interrupted_copy` line; its reads, writes and readback count here) | Points × vector size, Qdrant write speed | `INGEST_COPY_STREAMS`, `INGEST_FINISH_INTERRUPTED_COPY`, `INGEST_COPY_PASSTHROUGH`, `INGEST_DIRECT_WRITES`, `INGEST_UNCOMPRESSED_READS`, `INGEST_COPY_SERVER_SIDE` |
| `carry_seal` | Decides whether the build carries: a forced build first drops earlier carried markers; a resumed dense reuse build repeats its eligibility and sample check, or drops its markers when it stops reusing; an unforced build over a copied staging reads every staging point with vectors and compares it with live's seal, in the schema of that seal | Points × vector size | `INGEST_SEAL_READERS`, `INGEST_DENSE_REUSE`, `INGEST_UNCOMPRESSED_READS`; `INGEST_SEAL_SCHEMA` of the run that published live |
| `preflight` | Run lock, collections, rules and representation gates | Control reads only | — |
| `plan` | Skip, carry or queue per document; verifies kept documents' points | Documents; one payload pass | — |
| `carry_markers` | A staging marker per carried document, then its older markers deleted, one document or a batch at a time | Carried documents × control writes | `INGEST_CARRY_BATCH`, `INGEST_DIRECT_WRITES` |
| `documents` | Parses, embeds and writes every queued document | See `worker_seconds` and `stream_seconds` | `INGEST_WORKERS`, `EMBED_REQUEST_STREAMS`, `EMBED_REQUEST_MAX_INPUTS`, `EMBED_REQUEST_MAX_CHARS`, `CONTEXTUAL_EMBED_ENABLED`, `INGEST_DENSE_REUSE`, `INGEST_DIRECT_WRITES` |
| `migration` | A new representation contract: proves every point belongs to a verified document, then commits | Points (payload, no vectors) | — |
| `retire` | Applies approved removals | Points removed | `INGEST_RETIRE_DOCS` |
| `access_labels` | Sets the [access label](#access-labels) of the documents whose stored one differs; `relabelled` counts them | Chunks of those documents | — |
| `index_build` | Turns the new data collection's optimizers back on and waits until every peer reports it green ([deferred optimizers](#deferred-optimizers)); absent when no run turned them off | Points per shard: the server builds every index at once | `INGEST_DEFER_OPTIMIZERS` |
| `gates` | Distribution and placement checks (cluster state, no point data) | Peers asked | — |
| `verify` | Payload pass (or the migration's, reused) and every walked document verified | Points (payload, no vectors) | — |
| `catalog` | Builds, writes and reads back the source catalog | Documents | — |
| `seal` | Captures the content seal (every data and control point with vectors), writes the receipt (reading live's for its `dense_reuse` object) | Points × vector size | `INGEST_SEAL_READERS`, `INGEST_SEAL_SCHEMA`, `INGEST_UNCOMPRESSED_READS` |
| `seal_verify` | Recomputes a seal and checks the catalog (a rerun of the serving generation, a resumed sealed build) | Points × vector size | `INGEST_SEAL_READERS`, `INGEST_UNCOMPRESSED_READS` |
| `index_wait` | Waits for the new collection to report green before the switch | The server's index build | `INGEST_SWAP_INDEX_WAIT_S` |
| `snapshot` | Server-side safety snapshot of the old live generation | Its size on disk | — |
| `swap` | The one atomic alias call | Nothing | — |

Not timed apart: the pages inside a fanned-out pass (its own `copy` or `seal_read`
line and its stage give the wall time; a fanned-out copy's request seconds are still
summed), the dense reuse lookups of `report` and `reuse` (inside the document stage's
wall time, in no step of it), and the server's index build after the switch,
which is outside the run. If the timing code itself fails it logs
`{"action":"stage_timing_failed"}` in place of the line it could not write and the run goes
on unchanged. To read a run's split:
`oc -n "$NAMESPACE" logs job/ingest | grep -E '"action":"stage(s|_start)?"'`.

Contract tests: `tests/test_run_ingest.py` (`main`, `resolve_workers`,
`_DocLocks`, `_parse_one`), `tests/test_ingest_robustness.py`,
`tests/test_ingest_completion.py` (failure boundaries),
`tests/test_ingest_publish.py` (alias publication, stage timing),
`tests/test_ingest_identity.py` (dedup/collision planning gate),
`tests/test_ingest_revisions.py` (revision coexistence/refresh/migration),
`testing.md` pickle round-trip.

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


