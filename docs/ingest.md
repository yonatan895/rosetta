# Ingest pipeline reference

How documents become searchable passages: what is read, what is stored, and what must hold before a
build is published. It is written for those who change this code. The steps of an installation or a
run stand in [installation and operations](install_and_ops.md), the settings in
[deployment](deploy.md), the design in [architecture](architecture.md), the rules for tests in
[testing](testing.md).

`run_ingest.py` works in two stages. Worker processes each take one document: they read it
(`ibm_pdf`, or `text_doc` for a text file), take out running heads (`chrome`), cut it into passages
(`chunk`, `classify`) and compute the vectors (`embed`). Threads then write the finished documents
to Qdrant (`qdrant_io`), and the run checks and publishes the whole build (`publish`). An inventory
file remembers which documents are done, so that a stopped run goes on.

## 1. Discovery and vendor inference (`walk.py`)

Which files belong to the corpus, and what their path says about them.

- **Documents** are `.pdf` files, `.md` files unless `INGEST_TEXT_MD_ENABLED=false`, and `.txt`
  files only with `INGEST_TEXT_TXT_ENABLED=true`: corpus folders often hold logs and read-me files
  under that suffix, and a document that cannot be ingested fails the run. Word files and member
  libraries are [converted first](install_and_ops.md#adding-documents).
- **A suffix that is switched off** removes its published documents from the corpus, so they must be
  [retired](#retired-documents).
- **Skipped:** files and folders below the root whose name begins with a dot, `__MACOSX` and
  `lost+found`.
- **Order:** sorted by path, so `--limit` takes the same first files each time. Only a dry run
  accepts it; a real run publishes the whole corpus.

<a id="files-left-out"></a>
**Files left out.** One log line for each walk counts the files with any other suffix; without the
line there were none:
`{"action": "files_left_out", "files": 4, "suffixes": {".docx": 3, ".html": 1}, "names": [...]}`. It
shows the ten most frequent suffixes (`(none)`, `(other)` for unusual ones, `(more)` for the rest)
and up to five paths. Skipped folders and `access-labels.conf` are not counted.

**Labels from the path.** Only a file at exactly `<root>/<vendor>/<product>/<version>/<file>` gets
its product and version from the path. At another depth they stay open, because the inner folders of
a vendor's delivery would be read as product and version.

The vendor is the first word of `VENDOR_MARKERS`, in the order of that table, that occurs anywhere
in the path below the root (`broadcom`, `ca-`, `bmc`, `precisely`, `ibm`, `red-hat` and variants),
otherwise `unknown`. Known limit: `ca-` and `bmc` occur in other names too. The path of the root
itself never counts, so a corpus can move without a change of its source revisions.

**Only the corpus, and all of it** (`corpus_scan.py`):

| Found | What happens |
|---|---|
| A link to a file outside the root | The run is refused before it writes anything (`corpus_symlink_outside_root`). A link inside the root is followed |
| A link to a folder | It is not entered (`symlinked_dir_skipped` in the log) |
| A folder that cannot be listed | The run is refused (`corpus_subtree_unreadable`), since part of the corpus would be missing unnoticed |
| A file that cannot be read | A real run stops before it writes anything, with an `UnreadableFile` line for each. Make it readable, or remove it, with `--retire-doc` if it was published. A dry run records it and goes on |
| A hard link to a file outside | It is not noticed: it has no path of its own |

**A document is read from a private copy.** Otherwise a file that changes between the walk and the
reading would be stored under a digest that is not its own. The worker copies the file, checks that
the copy has the digest of the walk, and reads nothing else; a difference is the document's error
(`walked_file_changed`, `walked_file_outside_root`).

The copies lie in `INGEST_PARSE_TMP_DIR`, in the Job on the scratch volume
([`INGEST_WORK_SIZE`](deploy.md#ingest-job-replacement)), and each is deleted after its document. A
full volume shows as `parse_scratch_failed`. A killed run leaves its copies of manuals behind; the
next run removes them (`parse_leftovers_removed`), unless another run is still at work there or the
key is empty and the copies lie in the default temporary folder.

## 2. Parsing and metadata (`ibm_pdf.py`)

Which document a PDF is, and what it says about itself. PyMuPDF is the only parser. What is typical
of IBM manuals is used where it is found and never required.

**The document id** is the first of these that exists:

1. an IBM form number at the start of the file name;
2. the only form number on the first page, on a line of its own, with the edition that the next
   pages add;
3. the most frequent form number of the first four pages;
4. the file name without its suffix.

Rule 2 stands before rule 3 because an edition notice also names the edition it replaces. Two files
with the same id are refused before any work
([collisions](#identity-contract-and-proof-boundaries)). Every point id depends on this id, so two
things that look redundant must stay: `FILENAME_DOCNO_RE` beside `regexes.DOCNO_RE`, and the sort
before equal counts are decided. Without the sort, two processes could choose different ids.

**Labels:**

| Label | First source that has one |
|---|---|
| Product, version | The run's options, the [folders](#1-discovery-and-vendor-inference-walkpy), the first four pages |
| Vendor | The run's options, the path, else `unknown` |
| Title | The PDF's own title, the first of the first ten lines that holds no form number, the document id |

The build, the publication and the retirement check all take a document's revision from
`run_ingest.walked_source_rev`. A second way to compute it would let a document be stored under one
revision and retired under another.

<a id="document-release"></a>
**Release and edition.** The first version in a text is often that of a required product. It stays
in the embedded header and in `source_rev`, so that no vector and no id depends on a better reading.

What readers see and filter by as `version` is a release that at least two of three places state:
the edition notice, the cover and the PDF's title. Where they disagree there is none, because a
wrong release is worse than none. A version given by the run or the folder is taken as it is.
`edition` is the printed line, such as "Ninth edition (July 2013)".

**Cleaning.** Titles, bookmarks and page labels are free text that citations repeat, so each becomes
one clean line:

| Text | Longest | A longer one |
|---|---|---|
| Title, each bookmark | 200 characters | is cut at a word |
| Heading path | 512 characters | loses its outer headings, never the innermost |
| Page label | 32 characters | is left out, since a cut label would name another page |

These characters are removed everywhere: terminal escape sequences, control characters except tab
and line end, zero-width characters, the controls that embed, override or isolate a reading
direction, and the tag characters U+E0000-E007F, which can spell a text that no reader sees.
Ligatures are spelled out, so that a typed word finds them. All else stays as printed, among it soft
hyphens, variation selectors and plain direction marks.

`{"doc_id", "action": "hidden_text_dropped", "tag_characters"}` in the log counts tag characters
that a document held in its text. There is no setting for this, because it would let hidden text in
again.

### Text documents (`text_doc.py`)

How a `.md` or `.txt` file is read. Three programs share these rules: this reader, the Word
migration tool that writes such files, and the checks `text_check` and `book_check`. The tool
restates them and never imports the reader, so change both sides together. What an author must keep
to stands in [adding documents](install_and_ops.md#adding-documents).

The text is stored as it was written, in its own order and in any script, with these changes only:

1. Some [invisible characters](#removed-characters) go, ligatures (U+FB00-FB06) are spelled out, and
   a page break character becomes a blank.
2. Every line end becomes one line feed.
3. A Markdown heading of level 1 to 3 is stored without its `#` marks.
4. One [escaping backslash](#text-escapes) goes.
5. A Markdown file starts a new page at each heading of level 1 to 3; a heading without text shares
   the page of the next one. A `.txt` file is one page.

What the document says about itself:

- **Document id:** the file stem, always. A form number in the text is never read, because a
  procedure that names a manual is not that manual.
- **Title and outline:** the first level-1 heading, if no other heading stands before it, is the
  title; without one the document id is. The other headings of level 1 to 3 are the outline. Deeper
  and underlined headings are text.
- **No heading** is read in a fenced code block, or in front matter (from `---` on the first line to
  the next `---` or `...`). Any other `# comment` line is one.
- **Product, version and vendor** come from the run and the folders ([section
  1](#1-discovery-and-vendor-inference-walkpy)), never from the text.
- **Page label:** none. A citation counts the pages of point 5 and says `p. PDF n`.

Three rules for manuals do not apply. Repeated lines at a page edge stay, because here they are
labels of the author. Nothing on the first pages names the document. A section named like a manual's
front or back matter (Contents, Index, Notices) is not skipped: the document is refused
(`text_heading_skipped`), so that no text of the author disappears.

<a id="text-escapes"></a>
**Escapes.** The migration tool puts a backslash before a mark that would turn the author's line
into structure. The reader removes exactly that one:

- **Start of a line:** after at most three spaces, one backslash before `#`, `>`, `|`, three
  backticks, three tildes or another backslash. `\# note` is stored as `# note` and is no heading.
- **Table row:** in a line that starts with a bar, every `\|` becomes a bar.
- **End of a heading:** `## C \#` is the heading `C #`. Without the backslash a final `#` is dropped
  as a closing mark.

Any other backslash is text, and so is every one in front matter, fenced code and `.txt` files. A
backslash that somebody typed by hand in one of the three places is lost too, as a Markdown viewer
hides it.

<a id="removed-characters"></a>
**Characters removed before structure is read.** The tool must decide its escapes on the text
without them, or a hidden character would hide a mark: U+0000-0008, U+000B, U+000C, U+000E-001F,
U+007F, U+200B-200D, U+202A-202E, U+2066-2069, U+FEFF, and a terminal escape sequence as a whole. A
line ends at U+000A, U+000D, U+0085, U+2028 or U+2029.

The tag characters U+E0000-E007F are removed only from what is stored, after structure is read.
Every other character stays, such as direction marks, Hebrew points and no-break spaces. A line that
starts with one of those is never a heading, a fence, a table row or an escape.

<a id="header-block-fields"></a>
**Header block fields.** A Markdown file that opens with this block stores its values as fields on
every passage, beside the text:

```text
# <title>
Document: <doc id>   Kind: <kind>   Area: <area>
Audience: <who>   Owner: <person or team>   Status: <status>
Reviewed: <date>   Review by: <date>   Source: <file name>, sha256 <hex>, migrated <date>
Version: <the document's version>
English title: <one line>
English summary: <one line>
Property <name>: <value>
Header: <running head line>
Footer: <running foot line>
```

- The first four lines must be there in this order and spelling: one space after each colon, exactly
  three between fields, and each value 1 to 512 characters, without a blank at either end. Only
  Source may hold three spaces in a row.
- Then, up to the first empty line, only the other lines may follow: the first three at most once
  and in this order, then any number of `Property`, `Header:` and `Footer:` lines, which are text
  only.
- Any other form stores none of the fields. It is never a refusal: `text_check plan` reports it
  ([adding documents](install_and_ops.md#adding-documents)).

| Field | Value |
|---|---|
| `header_kind`, `header_area`, `header_audience`, `header_owner`, `header_status`, `header_reviewed`, `header_review_by`, `header_source` | The value of that name, all eight or none |
| `header_source_file`, `header_source_sha256`, `header_migrated` | The parts of Source, when it has the form above, with 64 lower-case hex digits and a real date `YYYY-MM-DD` or `not stated`. Otherwise only the whole is stored |
| `header_version` | The document's own version. `version` stays the label of the folder or the run |
| `header_english_title`, `header_english_summary` | At most 512 and 2,048 characters. An empty or longer line loses only its own field, as does the Version line (512) |
| `text_kind` | `markdown` or `plain_text`, on every passage of a text document and never on one of a PDF |

- **Empty values.** A value of nothing but blanks, no-break spaces and direction marks is empty, so
  the block has no fields.
- **Nothing is checked or corrected:** an unknown Kind or Status is stored as it stands, and so is
  `not stated`, which a reader treats as absent.
- **No identity depends on a value.** A changed value is a changed file, so the next run stores it
  like any edit.
- **Who reads them:** [the currency line](agent.md#the-currency-line) reads version, owner and
  status, and [read whole](agent.md#read-whole) reads `text_kind`; both are off by default. No
  search filters or ranks by them.

### Page text extraction and table rows

How the text of a PDF page is put in order (`ibm_pdf.extract_page_texts_counted`;
`_extract_page_texts` gives the same without a count). The code stands in this module because the
rules version covers it: a rule elsewhere would let a resumed run mix two readings.

- **Order:** as the PDF holds the text. PyMuPDF's sorted order is not used, since it mixes the lines
  of two columns.
- **Tables:** many PDFs draw a table column by column, so that a value would lose its parameter. The
  rows are put together again where the evidence is clear: two known column headings
  (`classify.TABLE_HEADINGS`), three rows on common lines, short cells of at most eight words, and a
  column of names or numbers. Otherwise the order stays as it was, and the table is stored as lists
  of cells.
- **Change bars:** a `|` that stands alone in the margin, three or more below each other beside
  sentences, is removed. Bars in a line, a diagram, a listing or a table stay.

No word is added or lost. Whether a rebuilt table means what its author meant is not proven; that
needs a reader who knows the subject.

## 3. Chrome stripping (`chrome.py`)

Removes what a manual prints on every page: running heads, running feet and page numbers. Text
documents do not pass through it.

- **Only the edges count,** the first and last four lines of a page that hold a letter or digit. In
  the body the same words are content: `Explanation:` stands on most pages of a message manual, and
  a line `806` is a completion code.
- **Frequent lines** go when they stand at the edge of 35 % of the pages (at least 3) and hardly
  ever in a body. All pages are counted, because left and right pages differ. In a document of fewer
  than 8 pages no line goes for this reason, since ordinary text would reach the limit there.
- **One page number** goes from each page, the one nearest the bottom, else nearest the top. Any
  other number at an edge stays: it can be a value of a table or a code that begins an entry.
- **At either edge** go a range of entries (`805 • 806`, `ICH408I • ICH409I`) and a copyright line
  with its year.

Known limits: where page numbers stand only at the top, a number in the last lines of a page is
lost; of two page numbers on a page, one stays.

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

How long a passage may be, and why.

| Bound | Value | Why |
|---|---|---|
| `SECTION_MAX_CHARS` | 3,500 characters | Target of a passage. A statement or table row up to this length is never cut |
| `SPLIT_OVERLAP_CHARS` | 400 characters | Repeated at the start of the next passage, from a word start, or as whole rows and statements |
| Longest passage | 3,902 characters | Overlap, separator and one item at the target; the packing of prompts and the embedding request rely on it |
| `EMBED_INPUT_MAX_BYTES` | 8,191 bytes of UTF-8 | Header, title, heading path and text together. No token is shorter than a byte, so any script fits a window of 8,192 tokens; the contextual prefix is not counted |

### Sections, and what is not stored

Where a document is cut, and which of its text no search can find.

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
  they stand. The whole title counts, alone or after an appendix or chapter number: "Defining an
  alternate index" is a topic and is kept;
- Contents, Figures, Tables and Summary of changes within the first 15 % of the pages (at least 2);
- a printed index, when the outline has an `Index` with at least three letter headings and its pages
  read as index lines. In doubt the text is stored. Known loss: a short list on the last index page
  that itself reads as index lines.

Any other page before the first bookmark is stored under the title of the document.

The log names a left-out index once per document:
`{"doc_id","action":"index_pages_left_out","pages","first_page","last_page"}`. The `done` line sums
`index_pages_left_out` over the documents parsed in this run.

### Code and tables

What keeps a statement or a table row whole.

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

By which codes a passage is found.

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

Which page a citation names.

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

An option, off by default: a small chat model writes one or two sentences on what each passage
states, and they are embedded with the passage. `CONTEXTUAL_EMBED_ENABLED=true` changes every dense
vector, so it costs a new embedding of the corpus.

- **Model:** `CONTEXT_LLM_BASE_URL` and `CONTEXT_LLM_MODEL` are required, `CONTEXT_LLM_API_KEY`
  where the endpoint asks for a key. Never use the reasoning model: it is called once for each
  passage. `CONTEXT_LLM_TIMEOUT_S` is 30, `CONTEXT_MAX_CHARS` 500.
- **Dense vector only.** The word search keeps the words of the manual. The sentences are stored as
  `context`.
- **No silent gap:** a missing setting, hash mode or an empty answer is an error, never a passage
  without its prefix.
- **A change of the prompt** must raise `CONTEXT_PROMPT_VERSION`, the only trace of the prompt in
  the [representation contract](#metadata-contract).
- **Cache:** `CONTEXT_CACHE_PATH`, or `<inventory name>.contexts.jsonl` beside the inventory. A
  stored sentence is used again only for the same prompt version, file, passage, model name, length
  limit and exact request. Another model behind the same name is not noticed, so put its revision
  into the name or take a new file.
- **The cache only grows.** What the model wrote about a removed document stays in it until somebody
  deletes the file.

## 7. Embeddings (`embed.py`)

How a passage and a question become vectors. `build_embedder` gives one object for both sides:
`dense` and `sparse` for passages, `dense_query` and `sparse_query` for questions. Nothing else asks
which mode is on.

- **What is embedded** (`embed_text.py`): product, version and document id, title, heading path,
  contextual prefix, text, each on its own line. The word vector never gets the contextual prefix:
  it must match the words that people type, not those of a model.
- **A question differs from a passage:** its dense text begins with an
  [instruction](retrieval.md#tuning-keys), and in its word vector each word counts once.
- **Hash mode,** for development and CI, computes 256 dimensions from the words without a model. It
  shows that the parts work together, never how good a search is.

**Request bound.** Passages go in order to `POST {EMBED_BASE_URL}/embeddings`, at most 16 of them
(`EMBED_REQUEST_MAX_INPUTS`) and 48,000 characters (`EMBED_REQUEST_MAX_CHARS`) in one request; a
longer passage goes alone and whole. The time of a request grows faster than its size, and a gateway
cuts a long one. `EMBED_REQUEST_STREAMS` (1) requests run at once in each worker. No vector depends
on these [keys](deploy.md#site-tunables). A reply without exactly one vector for each passage is an
error (`EmbedReplyMismatch`), because a vector could be stored under another text.

**Input bound.** `EMBED_MAX_INPUT_CHARS` (unset: none) refuses a longer passage or question before
the request (`EmbedInputTooLarge`); nothing is ever cut to fit. It has one value for the ingest Job
and the agent. The [sizes of passages](#sizes) keep ordinary ones far below it.

<a id="embedding-endpoint-busy"></a>
**Busy endpoint.** When the endpoint answers 429, an ingest waits and asks again (`embed_busy.py`);
a question fails at once. No other status and no timeout is asked again.

- **How long:** what `Retry-After` says, at most 60 s at a time; without it 1 s, doubling up to 30
  s. After a pause one request of the process asks first, so that a pause does not end in a burst.
- **When it gives up:** after 5 minutes. The document is then an error and the run ends unpublished.
  If nothing at all was answered in that time, the next requests fail at once, so that an endpoint
  which stays closed costs each worker 5 minutes and not 5 for each document.
- **Log** (logger `embed`):
  `{"action":"embed_wait","status":429,"seconds":...,"stated":true|false,"count":...}` for each
  pause and `{"action":"embed_waits","waits":...,"worker_seconds":...,"gave_up":...}` at the end.
  [What an operator does](install_and_ops.md#ingest-endpoint-busy).

The same logger writes `embed_request` for a request that failed (`"result":"error"`, with `status`,
`inputs`, `chars`, `elapsed_ms`) or took over half of `EMBED_TIMEOUT_S` (`"slow"`), and
`embed_requests` as the sum of several requests. It never writes text.

<a id="bm25-words"></a>
**The words BM25 reads.** Passages and questions both pass through `embed_text.bm25_text`, or the
two sides would stop matching. The encoder (`BM25_MODEL`, its weights in `BM25_CACHE_DIR`) then
lower-cases, splits at everything but letters, digits and the underscore, drops English filler words
and cuts word endings. Three things are changed before it:

- `IF`, `THEN`, `WHILE`, `UNTIL`, `AND`, `OR`, `NOT`, `NO`, `ON`, `OFF`, `ALL`, `ANY` and `HAVING`
  in capitals are kept, since they are operators in JCL, REXX and commands. `DO`, `WHEN` and `WHERE`
  are not, because a question typed in capitals holds them as filler.
- "data set" and "dataset" each gain the other spelling.
- A Hebrew letter is parted from a Latin letter or digit, so `בPARMLIB` holds the word `PARMLIB`.

A change here costs a new index; [dense reuse](#dense-reuse) then saves the dense vectors.

## 8. Qdrant load (`qdrant_io.py`)

How passages become points, what a point stores and who reads it, and how the copy, the writes and
the content seal can be made faster.

### Collections and indexes

What one generation consists of in Qdrant.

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

The fields of a passage, and who reads them.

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
16 to 256), each waited for and none retried here, since a rerun writes the same ids. Up to
`ingest.upsert_streams` (4) documents are written at once ([limits file](deploy.md#limits-file)).
Copies are cut by bytes: 1,000 points of 4,096 dimensions are about 52 MB of JSON, and Qdrant
accepts 32 MiB. They stay under `ingest_copy_request_bytes` (24 MiB; 1 to 32).

<a id="dense-input-digest"></a>
**`dense_input_sha256`** is the SHA-256 of the exact text that was sent for the dense vector:
header, title, heading path, contextual prefix if any, body. Only [dense reuse](#dense-reuse) reads
it. It says nothing about what the embedding server does with the text, such as a prefix, a
truncation or other weights.

<a id="reading-position"></a>
**`reading_position`** is the place of a passage in its document, 0 to n−1 without a gap, across
sections and pages. It is not the `ordinal` of the chunk key and never part of an identity. No search
reads it, only the stages that add passages to an answer, such as the [reading
window](agent.md#reading-window). An index of a release before this field has none until it is built
again with `--reingest`.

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
lists folders under a line `[label]`, 1 to 32 characters of `a-z`, `0-9` and `-`
([example](install_and_ops.md#adding-documents)). The deepest listed folder decides, and a document
under none has `everyone`.

- A changed label is not a changed document: it is no input of an id, an embedded text, a digest or
  a fingerprint. The next ordinary run sets it in a copy of the serving generation, never in place,
  because the seal covers it.
- One writer: `payload.point_payload` stores `everyone`, and the stage `access_labels` sets every
  other label after the last document and before the seal.
- Read back after the seal, before the switch: a passage without its document's label ends the run
  with `an access label did not read back from …; run again`. The same command sets it and embeds
  nothing.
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
  text digests, `sha256`, `rules_v`, page numbers and labels).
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
workers. A worker holds one page at a time: the client lets go of each answer, and of what was sent,
as soon as it is read (`qdrant_clients.py`). One failed page fails the whole pass, and a lost worker
(`PageWorkerLost`) stops the run; it must never read as a changed seal. Each pass logs `action`
`seal_read` or `copy` with `workers`, `points`, `seconds`.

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
**`INGEST_COPY_SERVER_SIDE`** lets each peer fill its shards from a stream of the serving shard
(`PUT /collections/<new>/shards/<n>/snapshots/recover?wait=true`; `server_copy.py`).

- **One source per shard.** All peers take a shard from the same peer, and the next shard from
  another. So the new copies are equal to each other, as after a copy through the points API, also
  where one peer of the serving generation held something else.
- **Proof before use.** A stopped request can leave a replica active and empty. So the copy counts
  only when each peer, asked itself, shows a healthy cluster of exactly the listed peers, every
  shard active, and the counts and ids of the serving generation.
- **Only the proven layout:** at least two plain `http://` endpoints in `QDRANT_PEER_URLS`, every
  peer with every shard and as many points in it as the others, equal collection settings, and at
  least as many shards as peers: a peer streams a shard to one peer at a time, so with fewer some
  would only wait. Else the points API copies
  (`action: server_copy`, `result: fallback`, `reason` `peers`, `scheme`, `cluster`, `layout` or
  `config`).
- **The question before.** Each peer is asked to recover a shard of the new, still empty generation
  from each source, with a checksum that no snapshot has. A peer that reaches the source fetches the
  shard, refuses it for the checksum and changes nothing. After any other answer (`result:
  call_failed`, `peer`, `source`, `answer`: a status or the name of an error) the points API copies
  (`reason: fetch`).
- **The mark.** Before the first request the state file gets `"server_copy": "started"`, and only a
  passed proof removes it. A run that finds it sends every request again, whatever the key says: the
  server finishes a request whose sender is gone, and only the answer to a later one shows that it
  has ended.
- **Failure.** After three tries the run ends with
  `the server-side staging copy could not be completed; nothing was deleted: run the ingest again`.
  So does every later run until the cause is gone or the build is given up
  ([how](deploy.md#server-side-copy)). An earlier release does not know the mark: finish or remove
  the build first.
- **Deleted text comes along,** because files are copied. A run that retires documents therefore
  copies points (`reason: retires`); a build that must be free of text retired before is made without
  the key.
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
marker and the stored points (number, ids, text digests) must agree with it, and the source catalog
must be able to take the points (page numbers, labels). So a wiped, restored, damaged or half written
collection is ingested again.

| Outcome | When | What happens |
|---|---|---|
| skip | File bytes, `rules_v` and representation are unchanged, and a marker for this very generation verifies | Nothing |
| carry | The same, but the marker belongs to the serving generation that this one was copied from | The copied points stay; a new marker names the old generation in `carried_from` |
| embed | Anything else | Parse, embed, delete the old points, write, read back, then write the marker |

A carried document keeps vectors that this run did not compute. A run carries only when:

- no attempt of this build ran with `--reingest` (the publish state remembers it);
- the serving generation has a content seal, and the copy as many points as the seal covers;
- the representation contract is committed and equal to this run's; a changed query prefix alone
  already prevents carrying.

When the second or third fails, the log says `action: carry`, `result: disabled` with `reason`
`seal` or `contract`, and every document is embedded.

<a id="carry-proof"></a>
**The new seal is made only when what was carried is proven,** by the same read of the new
generation (`seal.py`, `Carried`). The carried passages, vectors included, and every other passage of
the serving generation, read there, must together be exactly what the seal of the serving generation
covers. An [access label](#access-labels) that this build changed is put back for the comparison. The
checks that read the passages come after this read, so what they accept is what the seal covers.

If they are not, the run reads the whole serving generation once more. While that one is what its seal
covers, each passage that differs in the new generation names its document. The run removes the markers
of these documents (`action: carry_revoked`), logs `action: carry`, `result: refused` and goes through
the build once more: it embeds them, keeps the rest and publishes. When the serving generation has
changed itself or its copies disagree, nothing says who is right: then it embeds every document that it
had carried.

A second refusal in one run, which only a stop in the middle of a marker or new damage can leave
behind, ends it with `the passages taken from the serving generation are not the ones it sealed`; the
next run publishes.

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
- Another revision of the same `doc_id` stays when a marker verifies it, and then stops the switch.
  To drop it, [remove the recorded build](#unpublished-build) and run with `--retire-doc` for it.
  Points without such a marker are what a crash left and are deleted.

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
- `kept` with `reason` `ingest_write`, `foreign_points` or `ids_differ`: left as found; with another
  number of points than the serving seal covers every document is embedded, else the
  [proof](#carry-proof) decides;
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
The state file has version 2, and a higher one while it holds a field that an earlier release must
not ignore: 3 with `uncopied` ([above](#rebuild-copy)) or `deferred_optimizers`
([below](#deferred-optimizers)), 4 with `unproven_carry`, from before the first document is carried
until the [proof](#carry-proof) has passed: an earlier release takes every carried document as
proven. A release refuses a version it does not know (`unrecognized publish state`) before any
write, but not a field, so a new field of this kind takes a new version. The field leaves the file
as soon as its danger is over.

**A run that stopped after the switch** is finished by the next one over the same files and settings:
it checks the serving build without writing to it, records the approved retirements in the inventory
and removes the state file (`already_live`). Over other files it refuses
(`published build does not match its recorded identity`), so change the folder only afterwards.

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

Every published generation and its `__completions` control collection stay until an operator removes
them. So does the snapshot taken before each switch, unless
[`INGEST_DROP_OLD_SNAPSHOTS`](#drop-old-snapshots) is on.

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

**`dispose-snapshots --build-id <uuid>`** deletes the data snapshots of a kept build, those that
somebody made by hand too: Qdrant stores nothing that tells them apart. The build stays and can still
be gone back to. The newest `--keep` kept builds are protected (default 1, never 0), and snapshots of
control collections are never deleted.

<a id="drop-old-snapshots"></a>
**[`INGEST_DROP_OLD_SNAPSHOTS`](deploy.md#drop-old-snapshots)** lets each ingest do this as its last
step, also one that found nothing to change. A switch reaches the peers one after the other, so the
run first asks each of them, for at most a minute. It spares no kept build: a snapshot is
no [restore point](deploy.md#distributed-recovery), which is why the switch then takes none. The
deletes cannot be one step, since each peer holds its own files: what a stopped run leaves goes with
the next, which reads what the peers list.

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
name taken and tell readers that the build is gone. The tombstone says who disposed of it, when, and
the ticket (`list --format json` shows it).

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
| `text_doc_id_refused`, `text_not_utf8`, `text_heading_skipped` | Only [text documents](#text-documents-text_docpy); the message says what to change |

[Files that cannot be read](#1-discovery-and-vendor-inference-walkpy) have their own codes. When the
run was also changing the representation, the contract stays pending and only `--reingest` goes on
with it.

### Workers, exit code and logs

How a run uses its machine, how it ends and what it writes down.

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
  output. The lines per request of `httpx2` and, for the store, `httpx` are left out.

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
| `copy` | Prepares the new generation. `mode`, also in the line `publish_stage`: `cloned`, `uncopied`, `fresh` (nothing served before), `reused` (a recorded build), `repaired` (an interrupted copy) or `sealed` | Points × vector size; `INGEST_COPY_STREAMS`, `INGEST_COPY_PASSTHROUGH`, `INGEST_COPY_SERVER_SIDE`, `INGEST_DIRECT_WRITES`, `INGEST_UNCOMPRESSED_READS` |
| `carry_seal` | Reads the serving seal and the number of points copied; decides carry | — |
| `preflight` | Collections, rules and representation checks | — |
| `plan` | Skip, carry or embed, per document | Documents, one payload pass |
| `carry_markers` | Writes the markers of carried documents | Carried documents; `INGEST_CARRY_BATCH` |
| `documents` | Parses, embeds and writes | `INGEST_WORKERS`, `EMBED_REQUEST_STREAMS`, `EMBED_REQUEST_MAX_INPUTS`, `EMBED_REQUEST_MAX_CHARS`, `CONTEXTUAL_EMBED_ENABLED` |
| `migration` | Proves every point and commits a new contract | Points, without vectors |
| `retire` | Applies removals | Points removed |
| `access_labels` | Sets changed [access labels](#access-labels) | Points of those documents |
| `index_build` | Turns optimizers on and waits for the indexes | Points per shard; `INGEST_DEFER_OPTIMIZERS` |
| `seal` | Seals the passages and [proves what was carried](#carry-proof) (`carried_points`; `live_points`: read from the serving generation) | Points × vector size; `INGEST_SEAL_READERS`, `INGEST_SEAL_SCHEMA`, `INGEST_UNCOMPRESSED_READS` |
| `gates` | Checks shards, copies and peers | — |
| `verify` | Verifies every walked document | Points, without vectors |
| `catalog` | Writes the source catalog and reads it back | Documents |
| `receipt` | Seals the control records and writes the receipt | Documents |
| `seal_verify` | Checks a seal again (serving generation, sealed build) | The same |
| `index_wait` | The second wait for indexes | `INGEST_SWAP_INDEX_WAIT_S` |
| `snapshot` | Snapshot of the old generation on its server | Its size on disk; not with `INGEST_DROP_OLD_SNAPSHOTS` |
| `swap` | Moves the alias | — |
| `old_snapshots` | Deletes the [snapshots of older generations](#drop-old-snapshots) | A peer that does not answer; `INGEST_DROP_OLD_SNAPSHOTS` |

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
written and read back, contract committed, removals applied, indexes built, passages sealed with the
[proof of what was carried](#carry-proof), shards and copies checked, every document and point
verified, source catalog, receipt, then the optional hold, the snapshot of the old generation
([if one is taken](#drop-old-snapshots)) and the alias. One request moves the serving alias and creates
the two fixed aliases `<alias>__build_<uuid>` and `<alias>__build_<uuid>__completions`.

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
marker. Writer and reader share `decode_catalog_point`. A document whose page numbers or labels it cannot
take counts as not complete: the run ends with the name of its file, and the same command embeds it
again.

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
