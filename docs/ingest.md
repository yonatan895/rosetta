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

How a document becomes passages (chunks), which of its text is not stored, and what a passage says
about itself. Every rule here decides stored text, so any change costs [a new embedding of the
corpus](#rules-version). None is a setting.

### Chunk key

The point id is `UUID5(NAMESPACE_URL, "source_rev|heading_path|page_start|ordinal")`. `page_start`
counts from 0, `ordinal` counts the passages of one section. This form never changes: it is why a
rerun overwrites its points instead of adding new ones. A renamed heading, a moved bookmark or an
inserted section gives new ids to the passages behind it in that section; a changed file or label
gives new ones to the whole document.

### Sizes

| Bound | Value | Why |
|---|---|---|
| `SECTION_MAX_CHARS` | 3,500 characters | Target of a passage. A statement or table row up to this length is never cut |
| `SPLIT_OVERLAP_CHARS` | 400 characters | Repeated at the start of the next passage, from a word start, or as whole rows and statements |
| Longest passage | 3,902 characters | Overlap, separator and one item at the target; the packing of prompts and the embedding request rely on it |
| `EMBED_INPUT_MAX_BYTES` | 8,191 bytes of UTF-8 | Header, title, heading path and text together. Bites only in scripts with several bytes a character |

### Sections, and what is not stored

- **The outline cuts the document:** bookmarks of a PDF, headings of a Markdown file. The text of a
  page goes once, to the deepest entry that covers it.
- **Several bookmarks on one page** cut it at their printed title lines, so that each message or
  command gets its own passage and citation. Titles that occur more than once, such as `Syntax` or
  `Examples`, do not cut, because they would make many small equal passages. When a title is not
  found on the page, the page stays whole.
- **Without an outline** a section begins at a page that starts with a heading, and after 10 pages
  at the latest.

Not stored of a PDF:

- running heads, feet and page numbers ([section 3](#3-chrome-stripping-chromepy));
- sections titled Notices, Trademarks, Copyright, Bibliography, Index or Reader's comments, wherever
  they stand;
- Contents, Figures, Tables and Summary of changes within the first 15 % of the pages (at least 2);
- a printed index, when the outline has an `Index` with at least three letter headings and its pages
  read as index lines. In doubt the text is stored. Known loss: a short list on the last index page
  that itself reads as index lines.

Any other page before the first bookmark is stored under the title of the document.

The log names a left-out index once per document:
`{"doc_id","action":"index_pages_left_out","pages","first_page","last_page"}`. The `done` line sums
`index_pages_left_out` over the documents parsed in this run.

### Code and tables

- Code is cut between statements, never within one: JCL between cards and their continuations, REXX
  at a `;` or a line end outside comments and strings, console output and in-stream data between
  lines. A paragraph that reads as sentences stays prose, whatever REXX words it holds.
- A table is cut between rows, and a passage that begins inside one repeats its header row.
- A statement or row over the target is cut at line ends, else at blanks. Every further piece of a
  JCL statement repeats its first card, which says what the cards belong to.
- The rule for a table is shared with [section 5](#5-classification-classifypy)
  (`classify.is_table_block`, `is_bar_block`), so what is cut as a table is also typed as one. Known
  limit: other text drawn with bars, such as a box, is typed `table` too; none of it is lost.

### Completion codes

- A passage stores every code it explains in `system_codes`, not only its first: `0C4` mostly stands
  behind other codes in one passage.
- Only a section counts where a line that is just a code is followed by `Explanation`. Indexes,
  return codes and value tables store none. A manual without that label stores no codes, and a
  question about one is then an ordinary search.
- Three hex digits are a completion code, or a wait code with `W` under a heading on wait states.
  The spelling that operators type (`S0C4`) never goes into `text`, because a citation shows what
  the manual prints; the [question side](retrieval.md#appendix-a--identifier-patterns) translates
  it.

### Page numbers

- `page_start` and `page_end` are pages of the PDF, from 0.
- `page_label` is the label that the PDF gives its pages, single or as a range. It is empty when a
  page has none or when the labels do not go up (`A-`, `A-`, or a count that begins again). A label
  is never invented: the citation then names the PDF pages.
- <a id="printed-page"></a>`printed_page` is the number that the pages themselves print. It stands
  beside the label, because many PDFs label every page with its PDF number. It is stored only when a
  number at the edge of the page keeps the same distance from the PDF page on at least half of the
  pages, and at least 5. [Both pages](retrieval.md#both-pages) says how a citation shows it.

### Identifiers of a passage

`message_ids` and `members` come from the text, by the [patterns that the question side uses
too](retrieval.md#appendix-a--identifier-patterns). Three more sources add what the text of a later
passage does not repeat:

- **The heading,** when it names exactly one identifier. So each passage of a converted library
  member carries the member's name. A heading with a range or two ids adds none.
- **The file name** of a text document without headings, when it names exactly one:
  `SITE-PARMLIB-IEASYS03.txt` gives `IEASYS03`. An underscore does not separate, so
  `SITE_PARMLIB_IEASYS03` gives none.
- **The running entry** (`entries.py`), only in a PDF with an outline. A manual prints the id on the
  first line of its entry; a passage that continues the entry stores the id or code too. Where the
  end of an entry is in doubt nothing is stored: a missing id costs a filter match, a wrong one
  answers about another message.

These lists never change the text, an id, the embedded text or the `chunk_type`.

## 5. Classification (`classify.py`)

Which of four types a passage gets. `chunk_type` is `message`, `syntax`, `table` or `narrative`;
search ranks and filters by it, and the four values are fixed
([AGENTS.md](../AGENTS.md#hard-boundaries)). The first rule that fits decides:

1. `message`: one of the first six lines with text begins with a message id. The pattern is narrower
   than the one that finds ids anywhere, so that a mention in a sentence does not count; an id
   without a severity letter, as in `IAT`, `HASP` and `CCN` messages, does not count either.
2. `syntax`: `::=`, a `<parameter>`, or two lines of a box or railroad diagram.
3. `table`: at least 60 % of the lines have columns (gaps of two or more blanks) or are bar rows. A
   listing in JCL or REXX is none, since its gaps are indentation.
4. `narrative`: everything else.

A wider rule moves passages between types, so measure search before and after
([evaluation](eval.md)).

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

Which names a document, a passage and a generation have, and what each of them may decide.

| Identity | Made of | What it decides |
|---|---|---|
| `doc_id` | A form number from the file name or the text, else the file name ([section 2](#2-parsing-and-metadata-ibm_pdfpy)) | Citations, filters, evaluation. Never a deletion, because two files can carry one number |
| `source_rev` | `vendor\|product\|version\|sha256`: labels trimmed and in lower case, `\` and `\|` in them escaped with `\` | Locks, deletions, markers, chunk ids. The path is no part of it, so a folder can move |
| Chunk id | A UUID5 over the [chunk key](#4-chunking-chunkpy) | The point id, and which passages a rerun overwrites |
| Representation | The fields in `representation.REEMBED_FIELDS`: extraction rules, embedding mode, model, revision and size, contextual settings, word model | Whether stored vectors fit this configuration ([outcomes](#metadata-contract)) |
| Generation | Representation, labels and walked files | The name of the collections ([builds](#what-a-publish-run-builds)) |
| Build | A random UUID, allocated once per build | The receipt and the two fixed aliases; never derived from a name, never given again |

Rules that follow:

- **The model revision is declared, not found out.** The gateway shows only a name that can change
  its meaning. So a blank `EMBED_MODEL_REVISION` refuses with real embeddings, with `--reingest`
  too.
- **The query prefix is recorded but never asks for a new embedding.** It changes questions, not
  stored vectors; evaluate search again after a change.
- **Equal bytes are one document.** The first path in sort order wins, and the others are logged
  (`action: duplicate`).
- **One `doc_id` with different bytes stops the run** before any write (`RevisionCollisionError`).
  `--vendor/--product/--version` cannot separate the files, because they apply to the whole run:
  give each file name its own form number.
- **A text document whose name a PDF has** (`text_pdf_same_stem`), or whose bytes a file of another
  name has (`text_same_bytes`), stops it too: one document would be stored twice, or one would
  vanish without a record.
- **A check of ids before parsing** must resolve them through `ibm_pdf.resolve_doc_id`, as the parse
  workers do. Otherwise the checked id and the stored one can differ.

<a id="publication-contract"></a>
## Completeness, publication and writer coordination

What must be true before a generation serves, who may write, and what stays afterwards. The
publisher is `run_ingest.py` with `publish.py`.

**Every stored passage is accounted for.** Each point of a published generation belongs to a walked
document that this run verified. Markers alone do not prove that: a point without one shows only
when all points are read. So the run reads them all before the switch. A point that nothing explains
stops the run and is kept, never deleted.

**The order before the switch** is fixed, because each step relies on the one before: documents
written and read back, contract committed, removals applied, indexes built, shards and copies
checked, every document and point verified, source catalog, content seal and receipt, then the
optional hold, the snapshot of the old generation and the alias. One request moves the serving alias
and creates the two fixed aliases `<alias>__build_<uuid>` and `<alias>__build_<uuid>__completions`.

**Shards and copies.** The three values of the [collection policy](deploy.md#collection-policy) are
used as given; a collection with others is refused, never changed. Before the switch every shard
needs all its copies active on different peers, asked of each address in `QDRANT_PEER_URLS`. What
cannot be read counts as missing. More than one copy without peer addresses refuses before the
folder is read, since the end would refuse anyway.

**One publisher per alias.** The publish lock is a file beside the inventory and works only between
runs that share that directory. A run elsewhere is noticed only when the alias has moved: it is read
again just before the switch, but Qdrant cannot compare and swap in one step. So run one ingest at a
time.

**The receipt is written last** and closes the build. It holds `build_schema` 3, the build UUID, the
names of both collections, the input fingerprints, the digest of the source catalog and the content
seal: a hash over every stored payload and vector, control records included (`seal.py`). From then
on nothing writes to the build, not even `--reingest`; a rerun only checks it. The seal shows any
change, the loss of a whole document with its marker included. It does not stop an administrator who
rewrites both.

**Source catalog** (`catalog.py`). One entry per document revision lets `GET /v1/sources` and
`sources_list` answer without reading every passage: ids, title, product, version, number of
passages, first and last page with their printed labels, pages that hold text. The fields lie under
`entry`, because readers of the control collection take a `doc_id` at the top level for a completion
marker. Writer and reader share `decode_catalog_point`.

**A published generation is never changed,** repaired or reused. The one it replaces keeps its data,
its own contract and its aliases, so that readers and a step back find it whole, until somebody
[disposes of it](#data-disposal). Builds of schema 1 and 2 stay readable, and nothing is added to
them later.

**Not supported, and refused before any write:** a collection that itself has the configured name, a
serving generation without a build record, `QDRANT_COLLECTION` naming a generation instead of the
alias, and any value in `INGEST_ALIAS_PUBLISH`. For old data, build the corpus into a new
collection.

**Repairs outside an ingest** need every writer and reader stopped first. A pending contract or an
expired cache does not end a request that is under way ([reader side](agent.md#serving-contract)).

<a id="metadata-contract"></a>
## Representation metadata outcomes

What a run and the agent do with the representation contract, the record in
`<collection>__completions` that says how the stored vectors were made (`representation.py`).

| Found | Ingest | Agent |
|---|---|---|
| `empty`: no points, no contract | Starts | Refuses questions |
| `compatible`: committed and equal | Goes on | Serves |
| `record_only_drift`: only the query prefix differs | Goes on without carry, logs `representation_drift` | Serves |
| `reembed_required`: another field differs | Only with `--reingest` | Refuses |
| `pending`: a change that never finished | Only with `--reingest` | Refuses |
| `legacy`: points without a contract | Refuses always; build a new collection | Refuses |
| `unknown`: Qdrant does not answer | Fails | Refuses |

**Changing the representation.** The run writes the new contract as `pending` before its first
deletion or write. It becomes `committed` only when no document failed, no marker under the old
contract still has points, and every point belongs to a document verified in this run. So an
interrupted change can never declare old vectors to be new ones. When `--reingest` goes on with a
pending build, it keeps the documents that this build itself finished and verified; copied or
carried markers do not count.

**Known limits.** A damaged contract reads as a missing one, and one of another schema version as
`reembed_required`. In an ingest, a failed read of the contract also reads as missing; the points
then make the run refuse.
