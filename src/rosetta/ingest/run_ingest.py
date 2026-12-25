"""Ingest CLI (air-gap Job).

    python -m rosetta.ingest.run_ingest --src /corpus --progress /work/inventory.jsonl

Process pool, one PDF per worker (workers = CPU-1). Skip rules (issue #359):
- inventory says this sha256 already upserted AND a valid completion record
  tied to the actual target generation verifies in Qdrant
- Qdrant completion + point verification passes for this doc generation
Neither a single sampled point nor an unbound inventory line proves
completeness. If Qdrant holds the doc_id with a different sha256/rules
generation, invalidate its completion, delete by doc_id, then re-upsert and
verify before writing the new completion.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import fcntl
import json
import logging
import multiprocessing as mp
import os
import re
import shutil
import signal
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass, replace
from functools import cache, partial
from pathlib import Path
from typing import Any, NamedTuple, Self, TypedDict, Unpack

from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode
from qdrant_client import models
from qdrant_client.http.exceptions import UnexpectedResponse

from rosetta import limits
from rosetta.config import (
    Settings,
    StagingSettings,
    load_settings,
)
from rosetta.ingest import access_labels, dense_reuse, early_refusal, server_copy, stage_timing
from rosetta.ingest.access_labels import AccessLabels
from rosetta.ingest.bounds import (
    DocumentTooLarge,
    require_document_within,
    require_embed_inputs_within,
)
from rosetta.ingest.build import (
    BuildBinding,
    UnboundGenerationError,
    build_phase,
    require_published_binding,
)
from rosetta.ingest.catalog import (
    build_source_catalog,
    catalog_summary,
    read_source_catalog,
    write_source_catalog,
)
from rosetta.ingest.chrome import printed_page_numbers, strip_chrome
from rosetta.ingest.chunk import Chunk, index_pages_left_out, make_chunks
from rosetta.ingest.completion import (
    CompletionRecord,
    CompletionSnapshot,
    RetirePlan,
    VerificationSnapshot,
    acquire_publish_lock,
    acquire_run_lock,
    carry_marker,
    completion_collection_for,
    completion_collection_name,
    completion_point,
    completion_point_id,
    completion_record,
    delete_bound_completions,
    delete_carried_completions,
    delete_revision_completions,
    delete_superseded_completions,
    doc_generation_id,
    ensure_completion_collection,
    expected_digests,
    is_doc_complete,
    plan_refresh_deletes,
    prefetch_completions,
    prefetch_verification_state,
    release_run_lock,
    source_labels,
    stale_completion_markers,
    verify_doc_points,
    write_carried_completions,
    write_completion,
)
from rosetta.ingest.context import (
    ContextBinding,
    ContextLLMClient,
    append_context_entries,
    generate_contexts,
    load_context_cache,
    resolve_cache_path,
)
from rosetta.ingest.corpus_scan import (
    UNREADABLE_FILE_MESSAGE,
    UNREADABLE_FILE_TYPE,
    ParseScratchError,
    private_verified_copy,
    require_inside_root,
    scan_corpus,
    text_suffixes,
    unreadable_paths,
)
from rosetta.ingest.dense_reuse import DocReuse, start_report
from rosetta.ingest.dense_reuse import Report as DenseReuseReport
from rosetta.ingest.dense_reuse import Reuse as DenseReuse
from rosetta.ingest.embed import build_embedder, embed_batch, waiting_when_busy, with_heading_words
from rosetta.ingest.embed_text import chunk_embed_text
from rosetta.ingest.ibm_pdf import (
    FILENAME_DOCNO_RE,
    ParsedDoc,
    _extract_page_texts,  # noqa: F401 - re-exported: docs/ingest.md section 2 names it here
    extract_page_texts_counted,
    parse_open_pdf,
    parse_pdf,
)
from rosetta.ingest.identity import (
    RevisionCollisionError,
    corpus_relpath,
    find_collisions,
    parsed_source_rev,
    plan_duplicates,
    prescan_doc_ids,
)
from rosetta.ingest.inventory import (
    InventoryRecord,
    append_record,
    complete_revision_history,
    ever_retired_doc_ids,
    load_inventory,
    refresh_lineage,
    should_skip,
)
from rosetta.ingest.page_workers import seal_readers
from rosetta.ingest.publish import (
    OPTIMIZERS_UNSET,
    RETIRE_CATALOG_REQUIRES_RETIRE_DOC,
    BuildAttempt,
    CatalogRetirementRefused,
    RebuildCopy,
    apply_approved_removals,
    catalog_retirement_approvals,
    clear_forced_record,
    clear_publish_state,
    commit_retired_inventory,
    corpus_fingerprint,
    defer_optimizers,
    delete_publication_metadata,
    dense_reuse_counts_path,
    ensure_staging,
    finish_interrupted_copy,
    forced_record_names,
    forced_request_published,
    generation_fingerprint,
    plan_approved_removals,
    read_build_binding,
    read_forced_record,
    read_publication_record,
    read_publish_state,
    resolve_publish_staging,
    restore_optimizers,
    sealed_content,
    verify_all_complete,
    verify_build_catalog,
    verify_publication_receipt,
    verify_publication_seal,
    verify_searchable_coverage,
    verify_staging_distribution,
    verify_staging_placement,
    wait_for_index_green,
    write_forced_record,
    write_publication_metadata,
    write_publish_state,
)
from rosetta.ingest.qdrant_io import (
    before_fill,
    before_fill_scope,
    byte_bounded_batches,
    delete_by_revision,
    dense_quantization_form,
    dense_quantization_form_of,
    ensure_collection,
    optimizers_off_in,
    resolve_live_collection,
    stored_rules_version,
    swap_alias_to,
    text_phrase_index_state,
    upsert_chunks,
)
from rosetta.ingest.representation import (
    STATE_COMMITTED,
    STATE_PENDING,
    StoredManifest,
    begin_manifest,
    build_manifest,
    check_ingest_compatible,
    commit_manifest,
    manifest_digest,
    read_manifest_record,
    reject_unversioned_target,
    require_attested_revision,
)
from rosetta.ingest.rules_version import extraction_rules_version
from rosetta.ingest.seal import Carried, NotProven, data_seal
from rosetta.ingest.text_doc import TextDocument, read_header, read_text_document
from rosetta.ingest.walk import is_text_document
from rosetta.logs import configure_logging, error_type
from rosetta.ports import Embedder, QdrantPoints, QdrantReader, SparseVector
from rosetta.qdrant_clients import new_qdrant_client
from rosetta.regexes import DOCNO_RE, FRONT_MATTER_RE, SKIP_ALWAYS_RE
from rosetta.tracing import setup_tracing, shutdown_tracing, start_as_current_span, start_span

log = logging.getLogger("ingest")

_worker_qdrant = None
_worker_embedder = None
_worker_settings: Settings | None = None
_worker_context_client: ContextLLMClient | None = None
_worker_context_cache: dict[str, str] | None = None
_worker_context_cache_path: str | None = None


# A document that kills its parse worker on its own is recorded and skipped
# (#841). max(this, window) such crashes in a row, with no parse returning in
# between, mean the workers cannot run at all (OOM at spawn, broken
# interpreter), so the run stops unpublished instead of spawning a pool per
# document. One pool crash requeues at most a window of files and any good
# one resets the streak, so a few bad neighbours never reach the limit.
_MIN_PARSE_CRASH_LIMIT = 3
# How long a SIGTERM waits for terminated parse workers before killing them.
_WORKER_STOP_SECONDS = 5.0


class _WorkersDieWithRun:
    """SIGTERM ends the parse workers with the run (escaped defect
    2026-10-25). Under the default disposition SIGTERM killed the parent
    alone: its spawn workers, which hold their own queue pipe ends, and the
    resource tracker were reparented and kept running. While the pool
    exists, the handler terminates every multiprocessing child, then
    restores the default disposition and re-sends SIGTERM to this process,
    so the exit status is still death by SIGTERM (143 where the process is a
    container's PID 1) and nothing reaches the ledger after the signal. The
    tracker exits once its last holder is gone.

    Workers spawn only inside `pool.submit` on the main thread (no
    max_tasks_per_child), where the handler also runs. A signal that lands
    inside `spawning()` waits for it to return, so a child that has started
    but is not yet registered is never missed. A caller that installed its
    own SIGTERM disposition keeps it; the guard is then inactive."""

    def __init__(self) -> None:
        self.active = False
        self.in_spawn = False
        self.pending = False

    def __enter__(self) -> Self:
        if (
            threading.current_thread() is threading.main_thread()
            and signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
        ):
            signal.signal(signal.SIGTERM, self._handle)
            self.active = True
        return self

    def __exit__(self, *exc: object) -> None:
        if self.active:
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            self.active = False

    @contextmanager
    def spawning(self) -> Iterator[None]:
        self.in_spawn = True
        try:
            yield
        finally:
            self.in_spawn = False
            if self.pending:
                self._stop()

    def _handle(self, signum: int, frame: object) -> None:
        if self.in_spawn:
            self.pending = True
        else:
            self._stop()

    def _stop(self) -> None:
        log.warning(json.dumps({"action": "sigterm", "note": "stopping parse workers"}))
        deadline = time.monotonic() + _WORKER_STOP_SECONDS
        while (children := mp.active_children()) and time.monotonic() < deadline:
            for child in children:
                with suppress(Exception):
                    child.terminate()
            for child in children:
                with suppress(Exception):
                    child.join(max(0.0, min(0.5, deadline - time.monotonic())))
        for child in mp.active_children():
            with suppress(Exception):
                child.kill()
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGTERM)
        # Still alive: PID 1 of a container ignores a default-disposition
        # signal it sends itself. Exit with the shell's SIGTERM status.
        os._exit(128 + signal.SIGTERM)


class ParseTask(NamedTuple):
    """One parse-worker job (picklable across the spawn pool; a tuple). `cache_path` is the
    contextual sidecar, None when contextual ingest is off. `reuse_from` is the live
    generation's physical name when this attempt takes stored dense vectors
    (docs/ingest.md#dense-reuse), pinned by the parent; a worker never resolves the alias."""

    path: str
    vendor: str | None
    product: str | None
    version: str | None
    corpus_root: str
    sha256: str
    embed: bool
    cache_path: str | None
    reuse_from: str | None = None


@dataclass(frozen=True)
class _Carry:
    """One walked document the planner carries from the live ancestor
    (issue #1372): its verified ancestor marker, written staging-bound
    before execution, never parsed or embedded."""

    path: str
    marker: CompletionRecord


@dataclass(frozen=True)
class _Plan:
    """Planning result: the gated walk, the queued tasks, the per-path
    lineage map for refresh replacement, how many files skipped as
    already ingested (counted as ok), and the carried documents."""

    walk_entries: list[tuple[str, str]]
    tasks: list[ParseTask]
    lineage_by_path: dict[str, frozenset[str]]
    skipped_ok: int
    unreadable: tuple[str, ...] = ()
    carries: tuple[_Carry, ...] = ()


@dataclass(frozen=True)
class _StagingBuild:
    """Publisher-owned inputs for building one staging generation (issue
    #583 S5). Only `_run_publish_locked` creates it, under the target
    publish lock and after retirement planning; a real build requires one
    and dry runs have none, so nothing else can carry a pre-hashed walk,
    an approved removal plan or a checkpoint-resume grant. `staging`/`live` are the resolved physical
    names; `resume_verified` is granted only for reused staging.
    `carry_from` is the live ancestor walked documents may be carried from
    (issue #1372), None unless every run-level carry condition held.
    `before_writes` is the publisher's step that turns the staging's optimizers off
    (docs/ingest.md#deferred-optimizers); the build runs it once its collections exist and
    before it writes a point. None leaves them as they are."""

    staging: str
    live: str | None
    prewalked: list[tuple[str, str]]
    pending_removals: frozenset[str]
    retire_plan: RetirePlan
    resume_verified: bool
    carry_from: str | None = None
    before_writes: Callable[[], None] | None = None


EMPTY_DOCUMENT_MESSAGE = "document produced zero chunks; nothing published"
# Fixed text, no upstream detail.
CARRY_NOT_PROVEN = (
    "the passages taken from the serving generation are not the ones it sealed; nothing was switched and "
    "no collection was deleted: run the ingest again, it embeds those documents"
)

DOC_ID_HIDDEN_CODE = "doc_id_hidden_characters"

# C0 and C1 controls, DEL, bidirectional marks/overrides/isolates and
# zero-width characters: the display-spoofing and token-smuggling set the
# page-text sanitizer (docs/ingest.md section 2) already strips from titles.
_HIDDEN_DOC_ID_CHARS = re.compile(
    "[\x00-\x1f\x7f-\x9f\u00ad\u061c\u180e\u200b-\u200f\u202a-\u202e"
    "\u2028\u2029\u2060-\u206f\ufeff\U000e0000-\U000e007f]"
)


class DocIdRefused(ValueError):
    """The resolved `doc_id` contains control, bidirectional-override or
    zero-width characters (issue #1022). Fixed message and stable code: the
    id, path and manual text never appear in it."""

    code = DOC_ID_HIDDEN_CODE

    def __init__(self) -> None:
        super().__init__(
            f"{DOC_ID_HIDDEN_CODE}: document id contains control, bidirectional-override "
            "or zero-width characters; document refused"
        )


def require_visible_doc_id(parsed: ParsedDoc) -> None:
    """Refuse (never rewrite) a document whose resolved `doc_id` carries
    hidden characters. The filename-stem fallback bypasses the rule-module
    sanitizer, and rewriting the id would change stored keys; refusing here,
    outside the rules-version modules, changes none (no re-embed)."""
    if _HIDDEN_DOC_ID_CHARS.search(parsed.doc_id or ""):
        raise DocIdRefused


TEXT_DOC_ID_CODE = "text_doc_id_refused"
TEXT_DOC_ID_MAX_CHARS = 100
# A text document's id is its file stem. A citation recognises a filename-stem id by this
# shape (`agent.cites`), so a stem outside it would store a document no answer can cite.
_TEXT_DOC_ID_RE = re.compile(r"[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)+")


class TextDocIdRefused(ValueError):
    """A text document whose file stem cannot be its document id. Fixed message and stable
    code: the name, path and text never appear in it."""

    code = TEXT_DOC_ID_CODE

    def __init__(self) -> None:
        super().__init__(
            f"{TEXT_DOC_ID_CODE}: text document name is not a usable document id (ASCII letters "
            "and digits joined by - _ or ., at least two parts, at most "
            f"{TEXT_DOC_ID_MAX_CHARS} characters, no IBM form number); document refused"
        )


def require_text_doc_id(path: Path) -> None:
    """Refuse (never rename) a text document whose stem is not a citable document id or
    reads as an IBM form number, which would file it as that manual."""
    stem = path.stem
    if (
        len(stem) > TEXT_DOC_ID_MAX_CHARS
        or not _TEXT_DOC_ID_RE.fullmatch(stem)
        or FILENAME_DOCNO_RE.match(stem.upper())
        or DOCNO_RE.search(stem)
    ):
        raise TextDocIdRefused


TEXT_HEADING_SKIPPED_CODE = "text_heading_skipped"


class TextHeadingSkipped(ValueError):
    """A text document with headings the chunker skips by name: their text would be dropped
    or filed under another heading. Counts only; no heading text."""

    code = TEXT_HEADING_SKIPPED_CODE

    def __init__(self, count: int) -> None:
        self.count = count
        super().__init__(
            f"{TEXT_HEADING_SKIPPED_CODE}: {count} heading(s) have a name ingest skips (ending in "
            "notices, trademarks, reader's comments, bibliography, copyright or index, or exactly "
            "contents, figures, tables or summary of changes); rename them; document refused"
        )


def require_kept_headings(parsed: ParsedDoc) -> None:
    """Refuse a text document any of whose headings the outline rules skip by name
    (`chunk._named_skip`). In a PDF those are a manual's front and back matter; in a text
    document they are the author's sections, and nothing of them may be lost."""
    skipped = sum(
        1 for _, title, _ in parsed.toc if SKIP_ALWAYS_RE.search(title) or FRONT_MATTER_RE.search(title)
    )
    if skipped:
        raise TextHeadingSkipped(skipped)


TEXT_PDF_SAME_STEM_CODE = "text_pdf_same_stem"


class TextPdfSameStemError(RuntimeError):
    """Fail-closed planning refusal: a text document and a PDF in one walk share a file
    stem. The stem is the text document's id, and a PDF converted from the same source is
    the same document, so ingesting both would store it twice. Corpus-relative paths only."""

    code = TEXT_PDF_SAME_STEM_CODE

    def __init__(self, pairs: list[tuple[str, str]]) -> None:
        self.pairs = pairs
        lines = [
            (
                f"{TEXT_PDF_SAME_STEM_CODE}: a text document (.md or .txt) and a PDF (.pdf) share "
                "a file stem (refusing before any delete/upsert):"
            )
        ]
        lines.extend(f"  {text_rel} and {pdf_rel}." for text_rel, pdf_rel in pairs)
        lines.append(
            "The stem is the text document's id, and a PDF converted from that text is the same "
            "document. Keep one of the two in the corpus: move the .md or .txt file out of the "
            "corpus to keep the PDF. To keep the text document, remove the .pdf and retire the "
            "PDF's document id in that run; when that id is the stem, the text file stays out of "
            "the corpus for that run and is placed again in a later one."
        )
        super().__init__("\n".join(lines))


def find_text_pdf_same_stem(walk_entries: list[tuple[str, str]], src: Path) -> list[tuple[str, str]]:
    """(text relpath, PDF relpath) for every text document whose stem a walked PDF also has,
    sorted; pure and order-independent."""
    pdf_by_stem: dict[str, list[str]] = {}
    for path_str, _ in walk_entries:
        if not is_text_document(Path(path_str)):
            pdf_by_stem.setdefault(Path(path_str).stem, []).append(corpus_relpath(path_str, src))
    return sorted(
        (corpus_relpath(path_str, src), pdf_rel)
        for path_str, _ in walk_entries
        if is_text_document(Path(path_str))
        for pdf_rel in pdf_by_stem.get(Path(path_str).stem, ())
    )


TEXT_SAME_BYTES_CODE = "text_same_bytes"


class TextSameBytesError(RuntimeError):
    """Fail-closed planning refusal: a text document holds the same bytes as a walked file
    with another stem. Each stem would be a document id, but equal bytes under equal labels
    are one source revision with one set of chunk keys, so one name would be dropped without
    a record. Copies under one stem stay the ordinary duplicate. Corpus-relative paths only."""

    code = TEXT_SAME_BYTES_CODE

    def __init__(self, groups: list[tuple[str, ...]]) -> None:
        self.groups = groups
        lines = [
            (
                f"{TEXT_SAME_BYTES_CODE}: text documents with different names hold the same "
                "bytes (refusing before any delete/upsert):"
            )
        ]
        lines.extend("  " + " and ".join(group) + "." for group in groups)
        lines.append(
            "Each name is a document id and equal bytes can be stored once. Keep one of the "
            "files in the corpus."
        )
        super().__init__("\n".join(lines))


def _walked_text(settings: Settings) -> tuple[str, ...]:
    return text_suffixes(
        markdown=settings.ingest_text_md_enabled, plain=settings.ingest_text_txt_enabled
    )


def find_text_same_bytes(walk_entries: list[tuple[str, str]], src: Path) -> list[tuple[str, ...]]:
    """Sorted corpus-relative paths of every group of walked files with one digest, more than
    one stem and at least one text document; pure and order-independent."""
    by_sha: dict[str, list[str]] = {}
    for path_str, sha in walk_entries:
        if sha:
            by_sha.setdefault(sha, []).append(path_str)
    return sorted(
        tuple(sorted(corpus_relpath(p, src) for p in group))
        for group in by_sha.values()
        if len({Path(p).stem for p in group}) > 1 and any(is_text_document(Path(p)) for p in group)
    )


def walked_source_rev(parsed: ParsedDoc) -> str:
    """The source revision of a parsed walked document, after the hidden-
    character doc_id refusal (issue #1022): the one key the build path
    stores, locks and deletes by, and the retirement check compares (issue
    #986). The mapping is identity.parsed_source_rev (#990 item 2), which
    escapes a `|` in a label (#990 item 1)."""
    require_visible_doc_id(parsed)
    return parsed_source_rev(parsed)


def read_walked_text(
    path: Path,
    sha: str,
    *,
    vendor: str | None,
    product: str | None,
    version: str | None,
    corpus_root: Path | None,
    header: bool = True,
) -> TextDocument:
    """Read one walked text document with the run's CLI labels, its corpus root and its
    walk digest: the text counterpart of the PDF mapping in `parse_walked`, which also
    goes through it. No PDF library touches the file. header=False leaves the header block
    for `text_doc.read_header` (the parse worker reads it after the bounds)."""
    return read_text_document(
        path, vendor=vendor, product=product, version=version,
        corpus_root=corpus_root, sha256=sha, header=header,
    )


def parse_walked(
    path: Path,
    sha: str,
    *,
    vendor: str | None,
    product: str | None,
    version: str | None,
    corpus_root: Path | None,
    doc: Any = None,
) -> ParsedDoc:
    """Parse one walked document with the run's CLI labels, its corpus root and
    its walk digest: the one label/identity input mapping behind the build
    path (`_parse_one`) and the retirement-conflict check (issue #986), so a
    file cannot be labelled one way when stored and another when retired (the
    #839 drift). Its key is `walked_source_rev(parsed)`. Both only compose
    `parse_pdf` and `parsed_source_rev`, so no stored key changes. A text
    document (`walk.is_text_document`) goes to `read_walked_text`."""
    if is_text_document(Path(path)):
        return read_walked_text(
            Path(path), sha, vendor=vendor, product=product, version=version,
            corpus_root=corpus_root,
        ).parsed
    if doc is not None:
        return parse_open_pdf(
            doc, path, vendor=vendor, product=product, version=version,
            corpus_root=corpus_root, sha256=sha,
        )
    return parse_pdf(
        path, vendor=vendor, product=product, version=version,
        corpus_root=corpus_root, sha256=sha,
    )


def _require_file_within(path: Path, settings: Settings) -> None:
    """The refusals a file's name and size decide, before a byte of it is read."""
    if is_text_document(path):
        require_text_doc_id(path)
        require_document_within("text_bytes", path.stat().st_size, settings.ingest_max_text_bytes)
    else:
        require_document_within("pdf_bytes", path.stat().st_size, settings.ingest_max_pdf_bytes)


def _require_text_within(text: TextDocument, settings: Settings) -> None:
    """The refusals of a text document that was read, before its header block is."""
    require_document_within("pages", text.parsed.page_count, settings.ingest_max_doc_pages)
    require_document_within(
        "text_line_chars",
        max((len(line) for page in text.page_texts for line in page.split("\n")), default=0),
        settings.ingest_max_text_line_chars,
    )
    require_kept_headings(text.parsed)


def _look_at(
    path_str: str, sha: str, settings: Settings, *,
    vendor: str | None, product: str | None, version: str | None, src: Path,
) -> str:
    """One walked file before the build: its source revision, after every refusal its parse
    worker makes before it reads the text of a PDF's pages. Raises what the worker would."""
    path = Path(path_str)
    require_inside_root(path, str(src))
    _require_file_within(path, settings)
    if is_text_document(path):
        text = read_walked_text(
            path, sha, vendor=vendor, product=product, version=version, corpus_root=src, header=False,
        )
        source_rev = walked_source_rev(text.parsed)
        _require_text_within(text, settings)
        return source_rev
    import pymupdf

    doc = pymupdf.open(path)
    try:
        parsed = parse_walked(
            path, sha, vendor=vendor, product=product, version=version, corpus_root=src, doc=doc,
        )
        source_rev = walked_source_rev(parsed)
        require_document_within("pages", parsed.page_count, settings.ingest_max_doc_pages)
        return source_rev
    finally:
        doc.close()


_PARSE_TMP_PREFIX = "rosetta-parse-"


@contextmanager
def _parse_tmp_in_use(base: str) -> Iterator[None]:
    """Hold `base` (INGEST_PARSE_TMP_DIR) shared for the run. A run that finds it held by nobody
    first removes the private copies that killed runs left there: the kernel drops a dead run's lock.
    An empty `base` is the default temp dir, which other programs use: nothing is held or removed.
    A directory that cannot be made or locked stays as it is; the parse worker reports the first."""
    held = -1
    if base:
        with suppress(OSError):
            os.makedirs(base, mode=0o700, exist_ok=True)
            held = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                log.info(json.dumps({"action": "parse_leftovers_kept", "reason": "another_run"}))
            else:
                left = list(Path(base).glob(_PARSE_TMP_PREFIX + "*"))
                for path in left:
                    shutil.rmtree(path, ignore_errors=True)
                if left:
                    log.info(json.dumps({"action": "parse_leftovers_removed", "directories": len(left)}))
            fcntl.flock(held, fcntl.LOCK_SH)
    try:
        yield
    finally:
        if held >= 0:
            os.close(held)


def _make_parse_tmp(base: str) -> str:
    """A new 0700 per-call directory under `base` (created 0700 if missing),
    or under the default temp dir when `base` is empty."""
    if not base:
        return tempfile.mkdtemp(prefix=_PARSE_TMP_PREFIX)
    os.makedirs(base, mode=0o700, exist_ok=True)
    return tempfile.mkdtemp(prefix=_PARSE_TMP_PREFIX, dir=base)


def _parse_one(args: ParseTask) -> tuple[Any, ...]:
    """Stage 1 (parse worker): parse, chunk, and embed. Embedding lives in
    the worker because hash embed is Python/GIL-bound — in a thread pool it
    would serialize; in a process pool it scales with the parse pool.
    Dry runs embed nothing (the --dry-run contract: parse + chunk only).
    Returns (record, parsed, chunks, vectors, contexts). The contexts dict maps
    chunk_id -> situating prefix for the doc (empty when contextual ingest is off
    or on any error path); the parent merges it into the sidecar cache and the
    upsert payload. A task with `reuse_from` set returns a sixth item, the
    document's DocReuse: before embedding, every chunk is looked up in that live
    generation by point id and input digest, the hits' stored dense vectors are
    taken and only the misses' dense strings are sent; a failed lookup embeds
    the whole document (docs/ingest.md#dense-reuse)."""
    import pymupdf

    path_str, vendor, product, version, corpus_root, sha, embed, cache_path = args[:8]
    # A plain 8-tuple (callers before dense reuse) carries no reuse source.
    reuse_from = args[8] if len(args) > 8 else None
    reuse = DocReuse(frozenset()) if reuse_from is not None else None
    started = time.monotonic()
    # Per-step seconds of this document, returned on its record (docs/ingest.md#stage-timing).
    clock = stage_timing.StepClock()
    parsed: ParsedDoc | None = None
    tmp_dir: str | None = None  # per-call private dir (0700), removed in `finally`
    try:
        path = Path(path_str)
        # TOCTOU (#996): the scan confined this path once; re-check right
        # before any byte is read. The parser then reads a private copy of
        # exactly the bytes that match the walk digest, never the live path.
        require_inside_root(path, corpus_root)
        settings = _load_worker_settings()
        # Per-document bounds (issue #374): each refusal is an explicit
        # error record before the stage it bounds — no partial ingest, no
        # completion. 0 = unbounded (legacy).
        text_document = is_text_document(path)
        _require_file_within(path, settings)
        work_path, work_root = path, Path(corpus_root) if corpus_root else None
        if corpus_root and sha:
            try:
                tmp_dir = _make_parse_tmp(settings.ingest_parse_tmp_dir)
            except OSError:  # scratch dir cannot be made: fixed text, no path
                raise ParseScratchError from None
            work_path, work_root = private_verified_copy(path, corpus_root, sha, tmp_dir)
        page_labels: list[str | None] | None
        printed_pages: list[int | None] | None
        if text_document:
            # The text entry (docs/ingest.md section 2): the reader's pages go to the
            # chunker as they are. No PDF is opened, and chrome stripping is not applied
            # (a text file has no running header, footer or folio to strip).
            text = read_walked_text(
                work_path, sha, vendor=vendor, product=product, version=version,
                corpus_root=work_root, header=False,
            )
            parsed = text.parsed
            source_rev = walked_source_rev(parsed)
            _require_text_within(text, settings)
            # The header block is read only after every refusal above, so a refused file's
            # header lines are never read (docs/ingest.md section 2, "Header block fields").
            text = read_header(text)
            parsed = text.parsed
            stripped, page_labels, printed_pages = list(text.page_texts), None, None
        else:
            doc = pymupdf.open(work_path)
            try:
                parsed = parse_walked(
                    work_path,
                    sha,
                    vendor=vendor,
                    product=product,
                    version=version,
                    corpus_root=work_root,
                    doc=doc,
                )
                source_rev = walked_source_rev(parsed)
                require_document_within("pages", parsed.page_count, settings.ingest_max_doc_pages)
                page_texts, page_labels, tags = extract_page_texts_counted(doc)
                parsed = replace(parsed, tag_characters_dropped=tags)
            finally:
                doc.close()
            printed_pages = printed_page_numbers(page_texts)
            stripped = strip_chrome(page_texts)
            parsed = replace(parsed, index_pages=index_pages_left_out(parsed, stripped))
        chunks = make_chunks(parsed, stripped, page_labels, printed_pages)
        require_document_within("chunks", len(chunks), settings.ingest_max_doc_chunks)
        # Embed-input bound for the WHOLE document before any embed or
        # context-LLM call (the VllmEmbedder re-checks each remote batch).
        # The contextual prefix is not generated yet: allow its fixed cap.
        require_embed_inputs_within(
            (
                chunk_embed_text(c, parsed.product, parsed.version, parsed.title)
                for c in chunks
            ),
            settings.embed_max_input_chars,
            extra=settings.context_max_chars + 1 if settings.contextual_embed_enabled else 0,
        )
        batch = settings.batch_size
        clock.lap("parse")
        embedder = stage_timing.TimedEmbedder(_get_embedder(settings), clock) if embed else None
        vectors: list[tuple[list[float], SparseVector]] = []
        contexts: dict[str, str] = {}
        if embed and embedder is not None:
            if settings.contextual_embed_enabled:
                # Defense in depth: the parent validates before spawning the
                # pool, but a worker must never silently embed header-only
                # vectors when the flag asked for contexts.
                if settings.embed_mode == "hash":
                    raise RuntimeError("CONTEXTUAL_EMBED_ENABLED=true requires embed_mode=vllm.")
                settings.require_context_llm()
                if cache_path is None:
                    raise RuntimeError("contextual ingest requires a context cache path.")
                cache = _get_context_cache(cache_path)
                client = _get_context_client(settings)
                contexts, _ = generate_contexts(
                    chunks,
                    doc_sha256=sha,
                    product=parsed.product,
                    version=parsed.version,
                    title=parsed.title,
                    client=client,
                    cache=cache,
                    max_chars=settings.context_max_chars,
                )
                clock.lap("context")
            clock.restart()
            taken: dict[str, list[float]] = {}
            if reuse_from is not None:
                try:
                    taken = dense_reuse.take(_get_qdrant(settings), reuse_from, chunks, parsed.product,
                                             parsed.version, parsed.title, contexts or None)
                except Exception as exc:  # noqa: BLE001 - this document embeds every chunk instead
                    reuse = DocReuse(frozenset(), error_type(exc))
                else:
                    reuse = DocReuse(frozenset(taken))
            for i in range(0, len(chunks), batch):
                vectors.extend(
                    embed_batch(
                        chunks[i : i + batch],
                        parsed.product,
                        parsed.version,
                        parsed.title,
                        embedder,
                        contexts or None,
                        # Passed only when reusing: the fresh call is the one before dense reuse.
                        **({"reused": taken} if reuse_from is not None else {}),
                    )
                )
            taken.clear()
            chunks = with_heading_words(chunks, vectors, parsed.product, parsed.version, parsed.title, embedder)
        record = InventoryRecord(
            path=path_str,
            sha256=sha,
            doc_id=parsed.doc_id,
            pages=parsed.page_count,
            chunks=len(chunks),
            seconds=round(time.monotonic() - started, 3),
            rules_version=extraction_rules_version(),
            # Representation contract provenance (issue #362): computed in
            # the worker from its own settings — zero plumbing, and the
            # stamp provably equals the parent's manifest view. Additive.
            manifest_digest=manifest_digest(settings, extraction_rules_version()),
            # Source-revision provenance (issue #361): stamped now so the
            # 361B selector migration can map every committed doc without
            # re-reading the corpus. Additive — older readers ignore it.
            source_rev=source_rev,
        )
        record._timing = clock
        if reuse is not None:
            return record, parsed, chunks, vectors, contexts, reuse
        return record, parsed, chunks, vectors, contexts
    except Exception as exc:  # noqa: BLE001 — isolate worker crash from main pool
        record = InventoryRecord(
            path=path_str,
            sha256=sha,
            doc_id=parsed.doc_id if parsed is not None else Path(path_str).stem,
            pages=parsed.page_count if parsed is not None else 0,
            chunks=0,
            status="error",
            seconds=round(time.monotonic() - started, 3),
            error=str(exc)[:500],
            error_type=type(exc).__name__,
        )
        record._timing = clock
        dummy_parsed = (
            parsed
            if parsed is not None
            else ParsedDoc(
                path=Path(path_str),
                sha256=sha,
                doc_id=Path(path_str).stem,
                title="",
                product=product or "",
                version=version or "",
                vendor=vendor or "",
                toc=(),
                page_count=0,
            )
        )
        if reuse_from is not None:
            return record, dummy_parsed, [], [], {}, DocReuse(frozenset())
        return record, dummy_parsed, [], [], {}
    finally:
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)


def resolve_workers(requested: int | None, settings: Settings) -> int:
    """INGEST_WORKERS (or the CLI override) is a cap, never 'spawn unbounded':
    clamp into [1, 2*CPU]. The pool is bounded either way; this keeps a bad
    env value from fanning out beyond the box. The clamp counts the node's
    CPUs on purpose: it bounds runaway values, it is not sizing. Only the
    default (Settings.ingest_workers) follows the CPUs the process can use,
    so an operator may oversubscribe a network-bound ingest (#840)."""
    cap = max(1, 2 * (mp.cpu_count() or 2))
    base = settings.ingest_workers if requested is None else requested
    return max(1, min(int(base), cap))


# One INFO line per HTTP request: contextual ingest sends one per chunk, and the store's client
# (httpx) several per document, so these stay out of the output of an ingest; the embed
# diagnostics report requests by count and failure.
_CLIENT_LOGGERS = ("httpx", "httpx2")


def _quiet_request_lines(level: int) -> None:
    for name in _CLIENT_LOGGERS:
        logging.getLogger(name).setLevel(max(level, logging.WARNING))


def _init_worker_logging(level: int) -> None:
    """Parse-pool initializer: a spawn worker, which starts with no logging set up, installs the
    parent's JSON handler on the stderr it inherits at the parent's root level (an int, so the
    initializer cannot raise and break the pool). A record is one write of one line
    (docs/ingest.md section 9, logs)."""
    configure_logging()
    logging.getLogger().setLevel(level)
    _quiet_request_lines(level)


def _load_worker_settings() -> Settings:
    """Spawn workers start with fresh module state; env is inherited, so a
    per-worker cached Settings is correct (and built once per worker)."""
    global _worker_settings
    if _worker_settings is None:
        _worker_settings = load_settings()
    return _worker_settings


def _get_embedder(settings: Settings):
    global _worker_embedder
    if _worker_embedder is None:
        _worker_embedder = waiting_when_busy(build_embedder(settings))
    return _worker_embedder


@contextmanager
def _sample_embedder(settings: Settings) -> Iterator[Embedder]:
    """The run's own embedder for dense reuse's sample requests; its waits for a busy endpoint
    are in the run's sum."""
    embedder = waiting_when_busy(build_embedder(settings))
    try:
        yield embedder
    finally:
        stage_timing.add_embed_waits(stage_timing.embed_waits(embedder))


def _get_context_client(settings: Settings) -> ContextLLMClient:
    global _worker_context_client
    if _worker_context_client is None:
        _worker_context_client = ContextLLMClient(settings)
    return _worker_context_client


def _get_context_cache(cache_path: str) -> dict[str, str]:
    """Per-worker snapshot of the sidecar cache. A worker only ever needs
    entries for the doc it is currently processing (chunk ids embed the
    doc id, and one file is processed by exactly one worker), so a snapshot
    taken at first use plus its own misses is complete — sibling workers'
    mid-run appends are for other docs and safely invisible."""
    global _worker_context_cache, _worker_context_cache_path
    if _worker_context_cache is None or _worker_context_cache_path != cache_path:
        _worker_context_cache = load_context_cache(Path(cache_path))
        _worker_context_cache_path = cache_path
    return _worker_context_cache


def _get_qdrant(settings: Settings) -> QdrantPoints:
    global _worker_qdrant
    if _worker_qdrant is None:
        _worker_qdrant = new_qdrant_client(
            settings, timeout=settings.qdrant_ingest_timeout_s, uncompressed=settings.ingest_uncompressed_reads
        )
    return _worker_qdrant


# Fixed text of the early refusal (docs/ingest.md#publication-contract): the configuration
# names no endpoint the publish placement gate could certify through.
PEER_ENDPOINTS_REQUIRED = (
    "ingest refuses to start: the collection distribution policy is not the one-node 1/1/1 "
    "and QDRANT_PEER_URLS names no direct Qdrant peer endpoint, so publication could never "
    "certify replica placement. Set QDRANT_PEER_URLS to every Qdrant peer's direct REST URL, "
    "comma-separated (docs/deploy.md#collection-policy). Nothing was parsed, embedded or written."
)


def placement_lacks_peer_endpoints(settings: Settings) -> bool:
    """True when the publish placement gate must refuse for want of direct peer endpoints:
    an explicit distribution policy other than the one-node 1/1/1 with no endpoint in
    QDRANT_PEER_URLS. The one condition for the gate (`_placement_clients`) and for the
    refusal before a run reads the corpus (`_dispatch`); scripts/airgap/common.sh
    (refuse_policy_without_peers) refuses the same operator input."""
    if not settings.collection_distribution_kwargs() or settings.qdrant_peer_endpoints():
        return False
    selected = (
        settings.qdrant_shard_number,
        settings.qdrant_replication_factor,
        settings.qdrant_write_consistency_factor,
    )
    return selected != (1, 1, 1)


@contextmanager
def _placement_clients(
    settings: Settings, main_client: QdrantReader
) -> Iterator[dict[str, QdrantReader] | None]:
    """Endpoint -> client map for the ACTIVE-copy cutover gate (issue #360).

    Every handle is typed as the read-only protocol: the gate only reads,
    and the explicit 1/1/1 profile hands back the publisher's own client,
    so a write through the map must fail typecheck like any other write in
    a certification check.

    Yields None when no explicit distribution policy is selected (dev
    passthrough — the gate is a no-op). Otherwise every direct peer
    endpoint from QDRANT_PEER_URLS gets its own client; constructed
    clients are closed on exit, the shared publisher client never is.
    With an RF>1 policy but no configured endpoints the gate fails
    closed at the call site (unknown placement is unverifiable); the
    explicit 1/1/1 profile judges its single copy through the entry
    endpoint, mirroring the verifier's single-node claim.
    """
    if not settings.collection_distribution_kwargs():
        yield None
        return
    if placement_lacks_peer_endpoints(settings):
        raise RuntimeError(
            "collection distribution policy selects "
            f"{settings.qdrant_replication_factor or '?'}x replication but no "
            "direct Qdrant peer endpoints are configured (QDRANT_PEER_URLS is "
            "unset): placement cannot be certified through the entry endpoint "
            "— alias untouched, operator intervention required (issue #360)."
        )
    endpoints = settings.qdrant_peer_endpoints()
    if not endpoints:
        # The explicit 1/1/1 profile: its single copy is judged through the entry endpoint.
        yield {settings.qdrant_url: main_client}
        return
    mapping: dict[str, QdrantReader] = {
        endpoint: new_qdrant_client(settings, url=endpoint, timeout=settings.qdrant_ingest_timeout_s)
        for endpoint in endpoints
    }
    try:
        yield mapping
    finally:
        for peer_client in mapping.values():
            close = getattr(peer_client, "close", None)
            if callable(close):
                close()


class _DocLocks:
    """Per-revision locks for the upsert stage (issue #361). Two files may
    resolve to one printed doc_id (shared form numbers) while carrying
    different bytes; the planning gate (_gate_planned_entries) aborts such
    corpora before any delete/upsert, and coexisting revisions that passed
    planning take different locks so their check-delete-upsert sequences
    never serialize against each other by accident. A lock collision at
    this stage is a same-revision rerun, never a cross-revision overwrite:
    every holder passes its source_rev_key (vendor|product|version|sha256).

    Locks are retained in memory for the run: bounded by the unique source
    revisions in the corpus (~hundreds of entries), so eviction is unnecessary."""

    _global: threading.Lock
    _locks: dict[str, threading.Lock]

    def __init__(self) -> None:
        self._global = threading.Lock()
        self._locks = {}

    def get(self, key: str) -> threading.Lock:
        with self._global:
            return self._locks.setdefault(key, threading.Lock())


@contextmanager
def _stream_steps(clock: stage_timing.StepClock) -> Iterator[None]:
    """Add one upsert's per-step seconds to the open document stage, also when it fails."""
    try:
        yield
    finally:
        stage_timing.count(stream_seconds=clock.seconds)


def _count_worker_timing(record: InventoryRecord) -> None:
    """Add a parse worker's per-step seconds and counts to the open document stage and take
    them off the record, which then equals one built without them."""
    clock, record._timing = record._timing, None
    if clock is not None:
        stage_timing.count(worker_seconds=clock.seconds, **clock.counts)
        stage_timing.add_embed_waits(clock.embed_waits)


def _upsert_one(
    parsed: ParsedDoc,
    chunks: list[Chunk],
    vectors: list[tuple[list[float], SparseVector]],
    settings: StagingSettings,
    locks: _DocLocks,
    contexts: dict[str, str] | None = None,
    force_reingest: bool = False,
    *,
    src_labels: str,
    lineage_revs: frozenset[str] = frozenset(),
    ancestor: str | None = None,
    dense_report: DenseReuseReport | None = None,
    reused_from: str | None = None,
    reused: frozenset[str] = frozenset(),
) -> tuple[str, float]:
    """Stage 2 (upsert stream): verified-completion skip, invalidate-on-change,
    batched upsert, verify-before-mark. Vectors arrive precomputed from the
    parse worker. The revision lock keeps colliding docs from interleaving.
    Returns (status, seconds) with status in upserted | skipped | empty.
    `force_reingest` (--reingest, issue #124) bypasses the completion skip
    and re-extracts every doc. Empty (zero-chunk) docs are an explicit
    policy outcome (issue #359 req 7): nothing is deleted, upserted, or
    marked complete — the caller records `empty` and fails the run.
    src_labels binds the CLI vendor/product/version triple: overrides change
    payloads and embed headers, so a generation certified under one triple
    never satisfies a run under another. lineage_revs is the inventory
    lineage for this path (`inventory.refresh_lineage`: the revisions its
    complete records stamped plus its latest record's): the only
    keys allowed to replace another revision's points. Without lineage,
    committed coexisting revisions are left alone
    (replacement would be the overwrite bug) and only residue is swept.
    ancestor is the live generation this staging was cloned from: its
    markers certify the committed siblings the clone carries (issue #1004).
    dense_report (INGEST_DENSE_REUSE=report) looks the written document's chunks up in live
    after its completion; it only observes (dense_reuse.Report).
    `reused` are the point ids whose dense vectors the parse worker took from the live
    generation `reused_from` (INGEST_DENSE_REUSE=reuse): after the verification and before the
    marker, up to eight of them are read back from this staging and from live, and any
    difference withholds the marker and raises dense_reuse.Revoked (docs/ingest.md#dense-reuse).
    """
    started = time.perf_counter()
    # Per-step seconds summed into the document stage (docs/ingest.md#stage-timing).
    clock = stage_timing.StepClock()
    client = _get_qdrant(settings)
    rules_v = extraction_rules_version()
    revision = walked_source_rev(parsed)
    if len(chunks) == 0:
        # Explicit policy, not accidental success: no completion, no skip.
        return "empty", round(time.perf_counter() - started, 3)
    if len(chunks) != len(vectors):
        raise ValueError(
            f"chunks/vectors length mismatch for {parsed.doc_id}: "
            f"{len(chunks)} chunks vs {len(vectors)} vectors."
        )
    clock.restart()
    with locks.get(revision), _stream_steps(clock):
        clock.lap("lock_wait")
        if not force_reingest and is_doc_complete(
            client,
            settings,
            parsed.doc_id,
            sha256=parsed.sha256,
            rules_v=rules_v,
            source_labels=src_labels,
            source_rev=revision,
        ):
            clock.lap("check")
            return "skipped", round(time.perf_counter() - started, 3)
        clock.lap("check")
        # Revision delete plan (issue #361): computed BEFORE any delete —
        # raises on unsupported revision-less data instead of guessing.
        rev_deletes = plan_refresh_deletes(
            client, settings, parsed.doc_id, revision, lineage_revs, ancestor=ancestor
        )
        # Invalidate this revision's markers (plus the lineage revisions'
        # when they differ — a refresh retires the old generation's markers
        # with its points) before touching points: a failed refresh must
        # leave NO valid completion (safe retry), never a stale marker over
        # partial data. Only a 404 (collection dropped between the
        # exists-check and the delete) is tolerated — real Qdrant failures
        # propagate so the doc errors instead of publishing alongside a
        # stale marker.
        # This revision and every other one the plan deletes (lineage, swept
        # residue) loses its markers with its points, under whichever doc_id
        # they were recorded: a deleted revision must never leave a zero-point
        # marker behind, which would refuse the migration commit.
        others = (set(rev_deletes) | set(lineage_revs)) - {revision}
        try:
            for scope in (revision, *sorted(others)):
                delete_revision_completions(client, settings, scope)
        except UnexpectedResponse as exc:
            if exc.status_code != 404:
                raise
        for stale_rev in sorted(rev_deletes):
            delete_by_revision(client, settings, stale_rev)
        clock.lap("delete")
        upserted = upsert_chunks(client, settings, parsed, chunks, vectors, contexts)
        clock.lap("upsert")
        expected, ids_digest, content_digest = expected_digests(chunks)
        if upserted != expected:
            raise RuntimeError(
                f"upserted {upserted} points for {parsed.doc_id}, expected "
                f"{expected} — completion withheld, retry recovers."
            )
        if not verify_doc_points(
            client,
            settings,
            parsed.doc_id,
            sha256=parsed.sha256,
            rules_v=rules_v,
            source_rev=revision,
            expected_chunks=expected,
            chunk_ids_digest=ids_digest,
            content_digest=content_digest,
        ):
            raise RuntimeError(
                f"post-upsert verification failed for {parsed.doc_id}: "
                f"expected {expected} chunks — completion withheld, retry recovers."
            )
        if reused and reused_from is not None and not dense_reuse.written_matches(
            client, settings.qdrant_collection, reused_from, reused, seed=revision
        ):
            raise dense_reuse.Revoked(
                "a reused dense vector did not read back from the staging as live holds it: "
                "completion withheld and dense reuse revoked; rerun to embed every document."
            )
        clock.lap("verify")
        write_completion(
            client,
            settings,
            doc_id=parsed.doc_id,
            sha256=parsed.sha256,
            rules_v=rules_v,
            source_labels=src_labels,
            source_rev=revision,
            expected_chunks=expected,
            chunk_ids_digest=ids_digest,
            content_digest=content_digest,
        )
        clock.lap("marker")
    log.info(
        json.dumps(
            {
                "doc_id": parsed.doc_id,
                "pages": parsed.page_count,
                "chunks": upserted,
                "seconds": round(time.perf_counter() - started, 3),
                "action": "upsert",
            }
        )
    )
    seconds = round(time.perf_counter() - started, 3)
    if dense_report is not None:
        dense_report.observe(client, parsed, chunks, vectors, contexts)
    return "upserted", seconds


def run(
    src: Path,
    progress: Path,
    workers: int | None,
    limit: int | None,
    dry_run: bool,
    vendor: str | None = None,
    product: str | None = None,
    version: str | None = None,
    force_reingest: bool = False,
    retire_docs: tuple[str, ...] | None = None,
    authorize_from_catalog: bool = False,
) -> int:
    """Public entry: OTel tracing around the ingest body (issue #83).

    Parent-process spans only: parse workers are spawn processes that return
    records to the parent (they never inherit the log handler either), so
    per-document detail lives in the inventory/log stream. Tracing is
    default-off — with no OTEL_EXPORTER_OTLP_ENDPOINT the tracer is a no-op.
    """
    settings = load_settings()
    tracer = setup_tracing(
        settings.otel_exporter_otlp_endpoint,
        sample_ratio=settings.otel_sample_ratio,
        export_queue_size=settings.otel_export_queue_size,
        export_timeout_ms=settings.otel_export_timeout_ms,
        service_name=os.environ.get("OTEL_SERVICE_NAME") or "rosetta-ingest",
    )
    root = start_span(tracer, "ingest.run")
    token = otel_context.attach(trace.set_span_in_context(root))
    try:
        # Stage lines and the summary (docs/ingest.md#stage-timing), also for a failed run.
        with stage_timing.run_timing() as outcome:
            outcome["exit_code"] = _dispatch(
                src,
                progress,
                workers,
                limit,
                dry_run,
                settings,
                tracer,
                root,
                vendor=vendor,
                product=product,
                version=version,
                force_reingest=force_reingest,
                retire_docs=retire_docs,
                authorize_from_catalog=authorize_from_catalog,
            )
        return outcome["exit_code"]
    except Exception as exc:
        root.set_attribute("ingest.error_type", type(exc).__name__)
        root.set_status(Status(StatusCode.ERROR, type(exc).__name__))
        raise
    finally:
        otel_context.detach(token)
        root.end()
        shutdown_tracing()


def _dispatch(
    src: Path,
    progress: Path,
    workers: int | None,
    limit: int | None,
    dry_run: bool,
    settings: Settings,
    tracer: trace.Tracer,
    root: trace.Span,
    vendor: str | None = None,
    product: str | None = None,
    version: str | None = None,
    force_reingest: bool = False,
    retire_docs: tuple[str, ...] | None = None,
    authorize_from_catalog: bool = False,
) -> int:
    """Mode choice (issue #583 S5), made once per run: every real run is an
    alias publication; only a dry run (which writes nothing) reaches the
    builder directly. In-place ingest, which wrote into the serving
    collection, was retired (#360). The publisher builds its staging
    generation through `_run_impl` with a `_StagingBuild`; `_run_impl`
    itself never chooses a mode."""
    if authorize_from_catalog and not retire_docs:
        # The catalog authority only extends an explicit removal (issue #1005).
        raise CatalogRetirementRefused(
            RETIRE_CATALOG_REQUIRES_RETIRE_DOC,
            "--authorize-from-catalog is valid only together with --retire-doc",
        )
    if settings.contextual_embed_enabled and not dry_run:
        # Fail the whole run before spawning the pool: a misconfigured flag
        # must never degrade into header-only vectors doc by doc. Dry runs
        # embed nothing, so they need no context endpoint.
        if settings.embed_mode == "hash":
            raise RuntimeError(
                "CONTEXTUAL_EMBED_ENABLED=true requires embed_mode=vllm; "
                "hash mode cannot call an LLM."
            )
        settings.require_context_llm()
    if not dry_run:
        # Before the corpus walk, any lock, parse, embedding or Qdrant call: a run whose
        # publication must refuse at the placement gate never starts.
        if placement_lacks_peer_endpoints(settings):
            raise RuntimeError(PEER_ENDPOINTS_REQUIRED)
        return _run_publish(
            src,
            progress,
            workers,
            limit,
            settings,
            tracer,
            root,
            vendor=vendor,
            product=product,
            version=version,
            force_reingest=force_reingest,
            retire_docs=retire_docs,
            authorize_from_catalog=authorize_from_catalog,
        )
    if retire_docs:
        # Explicit removals are a publication operation; a dry run mutates
        # nothing.
        raise RuntimeError("--retire-doc requires a real run, not --dry-run.")
    with _parse_tmp_in_use(settings.ingest_parse_tmp_dir):
        return _run_impl(
            src,
            progress,
            workers,
            limit,
            dry_run,
            settings,
            tracer,
            root,
            vendor=vendor,
            product=product,
            version=version,
            force_reingest=force_reingest,
        )


def _gate_planned_entries(src: Path, walk_entries: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Identity planning gate (issue #361 req 3/4), shared by the dry-run
    plan span and the alias-publish prewalk: byte-identical copies collapse
    onto the deterministic winner (logged, never ingested twice), and
    distinct revisions claiming one doc_id abort fail-closed before any
    parse worker spawns, delete runs, or point upserts. Unreadable files
    never join the collision map — the parse worker owns that error. A text
    document and a PDF sharing a file stem are refused first, whatever id the
    PDF resolves to; then a text document whose bytes another name also holds."""
    same_stem = find_text_pdf_same_stem(walk_entries, src)
    if same_stem:
        raise TextPdfSameStemError(same_stem)
    same_bytes = find_text_same_bytes(walk_entries, src)
    if same_bytes:
        raise TextSameBytesError(same_bytes)
    kept, duplicates = plan_duplicates(walk_entries, src)
    for dup in duplicates:
        log.info(
            json.dumps({"path": dup.loser_rel, "winner": dup.winner_rel, "action": "duplicate"})
        )
    resolved = prescan_doc_ids([path_str for path_str, _ in kept])
    collisions = find_collisions(
        [(path_str, sha, resolved[path_str]) for path_str, sha in kept], src
    )
    if collisions:
        raise RevisionCollisionError(collisions)
    return kept


def _record_unreadable(paths: tuple[str, ...], progress: Path, stats: _RunStats) -> None:
    """One fixed `error` inventory record per unreadable source file (issue
    #1002), written in planning: by a dry run, and for a file that turns unreadable
    after the publish scan; the run exits nonzero. A publish scan that finds one
    reports it with `_report_unreadable` instead and writes nothing."""
    for path_str in paths:
        stats.files_failed += 1
        append_record(
            progress,
            InventoryRecord(
                path=path_str,
                sha256="",
                doc_id=Path(path_str).stem,
                status="error",
                error=UNREADABLE_FILE_MESSAGE,
                error_type=UNREADABLE_FILE_TYPE,
            ),
        )
        _report_unreadable(path_str)


def _report_unreadable(path_str: str) -> None:
    """The fixed `error` line for one unreadable source file."""
    log.warning(json.dumps({"path": path_str, "action": "error", "error_type": UNREADABLE_FILE_TYPE}))


def _log_record_drift(settings: Settings, record_drift: list[str]) -> None:
    """One rule for the record-only drift note (staging preflight and the
    publish read-only check share it): warn loudly, proceed — vectors are
    unaffected, re-evaluation is owed."""
    if record_drift:
        log.warning(
            json.dumps(
                {
                    "action": "representation_drift",
                    "collection": settings.qdrant_collection,
                    "fields": record_drift,
                    "result": "record_only",
                    "note": "re-evaluation owed, never a re-ingest",
                }
            )
        )


def _plan(
    src: Path,
    progress: Path,
    settings: Settings,
    *,
    client,
    prewalked: list[tuple[str, str]] | None,
    limit: int | None,
    dry_run: bool,
    rules_v: str,
    src_labels: str,
    force_reingest: bool,
    resume_checkpoints: bool,
    vendor: str | None,
    product: str | None,
    version: str | None,
    cache_path: Path | None,
    carry_from: str | None = None,
) -> _Plan:
    """Planning (issue #583 S2): walk or take the pre-hashed walk, apply the
    identity gate, and decide per file whether it skips, is carried, or is
    queued. Read-only against storage: it reads the inventory and, for bound
    skips and carries, the target's completion records and points; it never
    writes. Runs before the representation manifest opens and before any
    worker spawns.

    Carry (issue #1372): with `carry_from` set (the live ancestor, only when
    every run-level condition held), a skip candidate that did not pass the
    ordinary staging-bound skip is carried when `carry_marker` accepts the
    ancestor's marker and the cloned points verify against it here."""
    if prewalked is None:
        scanned = scan_corpus(src, limit=limit, text=_walked_text(settings))
        walk_entries, unreadable = scanned.entries, scanned.unreadable
        # A dry run checks the file and logs the counts; the prefix --limit walks proves no folder empty.
        access_labels.read(src, walk_entries, unread=unreadable, partial=bool(limit))
    else:
        if limit is not None:
            raise RuntimeError("pre-hashed walk and --limit are mutually exclusive.")
        walk_entries = prewalked
        unreadable = unreadable_paths(src, _walked_text(settings))
    # Identity gate (issue #361): dedup byte-identical copies and
    # abort on cross-revision doc_id collisions before any parse,
    # delete, or upsert. Deterministic for identical inputs.
    with stage_timing.timed("identity_seconds"):
        walk_entries = _gate_planned_entries(src, walk_entries)
    inventory = load_inventory(progress)
    # Lineage map (docs/ingest.md, refresh lineage rule): the revisions a refresh of each
    # path may replace, for precise refresh replacement in the upsert
    # stage. A path with no stamped record carries an empty set: the
    # refresh plan then treats stored history by the coexistence/residue
    # rules instead of guessing.
    lineage_by_path = refresh_lineage(
        inventory, complete_revision_history(progress), walk_entries
    )

    # Batch bound-skip completion verification (#1298): prefetch completions once
    # and verify matched candidates in one bounded scan instead of N per-doc
    # collection_exists + control/data scrolls.
    skip_candidates: dict[str, tuple[InventoryRecord, str]] = {}
    if not dry_run:
        for path_str, sha in walk_entries:
            record = inventory.get(path_str)
            if (
                record
                and should_skip(
                    record,
                    sha,
                    allow_dry=False,
                    rules_version=rules_v,
                    force_reingest=force_reingest and not resume_checkpoints,
                )
                and record.doc_id
                and record.source_rev
            ):
                skip_candidates[path_str] = (record, sha)

    verified_skips: set[str] = set()
    carries: list[_Carry] = []
    if skip_candidates:
        assert client is not None
        req_digest = manifest_digest(settings, rules_v) if resume_checkpoints else None
        comp_snap = prefetch_completions(client, settings)
        matched: list[tuple[str, InventoryRecord, str, Any]] = []
        for path_str, (record, sha) in skip_candidates.items():
            assert record.doc_id and record.source_rev
            expected_gen = doc_generation_id(settings, sha, rules_v, src_labels)
            scoped = comp_snap.find_completion(
                record.doc_id,
                source_rev=record.source_rev,
                generation_id=expected_gen,
                target_collection=settings.qdrant_collection,
            )
            if scoped is None:
                continue
            if req_digest is not None and (
                scoped.manifest_digest != req_digest or scoped.carried_from is not None
            ):
                # A forced checkpoint resume keeps only documents this build
                # embedded itself, never a carried marker (issue #1372).
                continue
            if scoped.sha256 != sha or scoped.rules_v != rules_v:
                continue
            matched.append((path_str, record, sha, scoped))
        carry_matched: list[tuple[str, CompletionRecord]] = []
        if carry_from is not None:
            matched_paths = {path_str for path_str, _, _, _ in matched}
            for path_str, (record, sha) in skip_candidates.items():
                if path_str in matched_paths:
                    continue
                assert record.doc_id and record.source_rev
                ancestor_marker = carry_marker(
                    comp_snap,
                    settings,
                    doc_id=record.doc_id,
                    source_rev=record.source_rev,
                    sha256=sha,
                    rules_v=rules_v,
                    source_labels=src_labels,
                    ancestor=carry_from,
                    witness=(record.generation_id, record.chunk_ids_digest, record.content_digest),
                )
                if ancestor_marker is not None:
                    carry_matched.append((path_str, ancestor_marker))
        to_verify = len(matched) + len(carry_matched)
        if to_verify >= 2 and to_verify * 4 >= len(walk_entries):
            target_pairs = {
                (rec.doc_id, rec.source_rev)
                for _, rec, _, _ in matched
                if rec.doc_id and rec.source_rev
            } | {(m.doc_id, m.source_rev) for _, m in carry_matched}
            with stage_timing.timed("verify_seconds"):
                ver_snap = prefetch_verification_state(
                    client,
                    settings,
                    completions=comp_snap,
                    target_pairs=target_pairs,
                )
            for path_str, record, sha, _scoped in matched:
                assert record.doc_id and record.source_rev
                if ver_snap.verify_doc(
                    client,
                    settings,
                    record.doc_id,
                    sha256=sha,
                    rules_v=rules_v,
                    source_labels=src_labels,
                    source_rev=record.source_rev,
                    required_manifest_digest=req_digest,
                ):
                    verified_skips.add(path_str)
            for path_str, ancestor_marker in carry_matched:
                if ver_snap.verify_marker(client, settings, ancestor_marker):
                    carries.append(_Carry(path_str, ancestor_marker))
        else:
            for path_str, record, sha, scoped in matched:
                assert record.doc_id and record.source_rev
                if verify_doc_points(
                    client,
                    settings,
                    record.doc_id,
                    sha256=sha,
                    rules_v=rules_v,
                    source_rev=record.source_rev,
                    expected_chunks=scoped.expected_chunks,
                    chunk_ids_digest=scoped.chunk_ids_digest,
                    content_digest=scoped.content_digest,
                ):
                    verified_skips.add(path_str)
            for path_str, ancestor_marker in carry_matched:
                if verify_doc_points(
                    client,
                    settings,
                    ancestor_marker.doc_id,
                    sha256=ancestor_marker.sha256,
                    rules_v=ancestor_marker.rules_v,
                    source_rev=ancestor_marker.source_rev,
                    expected_chunks=ancestor_marker.expected_chunks,
                    chunk_ids_digest=ancestor_marker.chunk_ids_digest,
                    content_digest=ancestor_marker.content_digest,
                ):
                    carries.append(_Carry(path_str, ancestor_marker))

    carried_paths = {c.path for c in carries}
    tasks: list[ParseTask] = []
    skipped_ok = 0
    for path_str, sha in walk_entries:
        if path_str in carried_paths:
            continue  # written staging-bound before execution (_write_carries)
        record = inventory.get(path_str)
        if record and should_skip(
            record,
            sha,
            allow_dry=dry_run,
            rules_version=rules_v,
            force_reingest=force_reingest and not resume_checkpoints,
        ):
            if dry_run:
                skipped_ok += 1  # already ingested — an ok outcome
                log.info(
                    json.dumps(
                        {"path": path_str, "sha256": record.sha256, "action": "skip"}
                    )
                )
                continue
            # Bound skip (issue #359 req 3, revision-scoped by #361):
            # an inventory line alone never proves the target holds
            # the generation. Require a valid completion for THIS
            # revision plus verified points; otherwise re-queue for
            # parse+upsert+verify. Legacy records without a doc_id
            # or revision re-ingest explicitly (one lazy-migration
            # cycle, never a wrong skip).
            if path_str in verified_skips:
                skipped_ok += 1
                log.info(
                    json.dumps(
                        {"path": path_str, "sha256": record.sha256, "action": "skip"}
                    )
                )
                continue
            log.info(
                json.dumps(
                    {
                        "path": path_str,
                        "sha256": sha[:16],
                        "action": "requeue",
                        "reason": "no_valid_completion",
                    }
                )
            )
        # sha passes through: the parent hashed for the skip check, so the
        # worker never re-reads the file for hashing. Embedding flag keeps
        # the --dry-run contract (parse + chunk only, no embeddings).
        # Cache path travels with the task because spawn workers share no
        # memory with the parent (None when contextual ingest is off).
        # The vendor is the CLI value or None: parse_pdf resolves it below
        # the corpus root, as publication does (issue #839).
        tasks.append(
            ParseTask(
                path_str,
                vendor,
                product,
                version,
                str(src),
                sha,
                not dry_run,
                str(cache_path) if cache_path is not None else None,
            )
        )
    return _Plan(
        walk_entries, tasks, lineage_by_path, skipped_ok, tuple(unreadable), tuple(carries)
    )


def _write_carries(
    client: QdrantPoints,
    settings: StagingSettings,
    carries: tuple[_Carry, ...],
    *,
    ancestor: str,
    rules_v: str,
    src_labels: str,
    stats: _RunStats,
) -> None:
    """Issue #1372: give each carried document its staging-bound marker
    (the ancestor's count and digests, `carried_from` = the ancestor), then
    remove that revision's other markers from the staging controls. Runs
    after `begin_manifest` and before any worker, under both locks; the
    deterministic marker id makes a rerun idempotent, and a crash between
    the two steps leaves an inert ancestor marker the next carry or refresh
    of that revision sweeps. Coverage re-verifies every walked document
    against its staging-bound marker before any cutover. No inventory record
    is appended (as for a planner skip).

    `ingest_carry_batch` over 1 writes the markers of up to that many carried
    documents in one request (fewer when the request's estimated bytes reach
    `ingest_copy_request_bytes`), then reads and sweeps that chunk's other
    markers in one read and one delete, chunk by chunk in plan order; a crash
    between a chunk's write and its delete leaves one inert ancestor marker per
    document of that chunk (docs/ingest.md#carry-batch)."""
    if settings.ingest_carry_batch > 1:
        _write_carry_chunks(
            client, settings, carries, ancestor=ancestor, rules_v=rules_v,
            src_labels=src_labels, stats=stats,
        )
        return
    for carry in carries:
        marker = carry.marker
        written = write_completion(
            client,
            settings,
            doc_id=marker.doc_id,
            sha256=marker.sha256,
            rules_v=rules_v,
            source_labels=src_labels,
            source_rev=marker.source_rev,
            expected_chunks=marker.expected_chunks,
            chunk_ids_digest=marker.chunk_ids_digest,
            content_digest=marker.content_digest,
            carried_from=ancestor,
        )
        delete_superseded_completions(
            client,
            settings,
            marker.doc_id,
            marker.source_rev,
            keep_id=completion_point_id(
                settings.qdrant_collection, marker.doc_id, marker.source_rev, written.generation_id
            ),
        )
        stats.files_ok += 1
        stats.carried += 1
        log.info(
            json.dumps(
                {"path": carry.path, "sha256": marker.sha256, "action": "carry", "ancestor": ancestor}
            )
        )


def _write_carry_chunks(
    client: QdrantPoints,
    settings: StagingSettings,
    carries: tuple[_Carry, ...],
    *,
    ancestor: str,
    rules_v: str,
    src_labels: str,
    stats: _RunStats,
) -> None:
    """`_write_carries` in chunks: the same markers, written, read and swept per chunk. A
    chunk is the next carries in plan order, up to the key's count and within the copy
    request budget; at most one chunk's markers are held at a time."""
    size = settings.ingest_carry_batch
    remaining = iter(carries)
    pending: list[tuple[_Carry, models.PointStruct]] = []
    while True:
        while len(pending) < size and (carry := next(remaining, None)) is not None:
            marker = carry.marker
            record = completion_record(
                settings,
                doc_id=marker.doc_id,
                sha256=marker.sha256,
                rules_v=rules_v,
                source_labels=src_labels,
                source_rev=marker.source_rev,
                expected_chunks=marker.expected_chunks,
                chunk_ids_digest=marker.chunk_ids_digest,
                content_digest=marker.content_digest,
                carried_from=ancestor,
            )
            pending.append((carry, completion_point(settings, record)))
        if not pending:
            return
        chunk = byte_bounded_batches([point for _, point in pending], settings.ingest_copy_request_bytes)[0]
        written, pending = pending[: len(chunk)], pending[len(chunk) :]
        write_carried_completions(client, settings, chunk)
        for carry, _ in written:
            stats.files_ok += 1
            stats.carried += 1
            log.info(
                json.dumps(
                    {"path": carry.path, "sha256": carry.marker.sha256, "action": "carry",
                     "ancestor": ancestor}
                )
            )


@dataclass(frozen=True)
class _Preflight:
    """What a passed preflight hands the run: the store client, the held
    single-writer lock (released by the caller's `finally`), and whether a
    forced resume may reuse verified document checkpoints. Dry runs contact no
    store and get the empty record."""

    client: Any = None
    run_lock: Any = None
    resume_checkpoints: bool = False


def _preflight(
    settings: Settings,
    progress: Path,
    *,
    rules_v: str,
    force_reingest: bool,
    staging: _StagingBuild,
) -> _Preflight:
    """Every gate before planning and before any worker spawns, in its
    established order: immutable-build guard, single-writer lock, collection
    ensure, extraction-rules gate, identity attestation, forced-resume
    checkpoint check, representation compatibility, and partial-walk migration
    refusal. A refusal raises before the parse pool exists and before any
    point, completion or manifest write."""
    resume_checkpoints = False
    # Single-writer guard (issue #359 req 6): a second concurrent run
    # sharing the progress directory fails closed before any stage runs.
    client = _get_qdrant(settings)
    run_lock = acquire_run_lock(progress)
    ensure_collection(client, settings)
    ensure_completion_collection(client, settings)
    if staging.before_writes is not None:
        staging.before_writes()
    # Extraction-rules gate (issue #124): a non-empty collection whose
    # payloads were extracted under different rules must never be
    # appended to or skipped against — identifier regexes, chunking, or
    # classify changes would silently mix rule generations in one
    # collection and desync the message_ids prefetch filter (the #120
    # failure mode). Fail closed with the remediation; --reingest is
    # the deliberate override that re-extracts every doc. Empty
    # collection (None) needs no gate. Points without rules_v predate
    # rules versioning: unsupported, refused even under --reingest.
    stored_v = stored_rules_version(client, settings)
    if stored_v == "":
        raise RuntimeError(
            f"collection {settings.qdrant_collection!r} predates extraction-rules "
            "versioning (no rules_v on its points): this data is no longer supported — "
            "build the corpus into a new collection."
        )
    if stored_v is not None and stored_v != rules_v and not force_reingest:
        raise RuntimeError(_rules_mismatch(settings.qdrant_collection, stored_v, rules_v))
    # Identity attestation is unconditional (issue #391 F2): --reingest
    # bypasses rejection of stored data, never the requirement to name
    # the representation it writes.
    require_attested_revision(settings)
    # Unversioned data (points, no contract) is refused even under
    # --reingest: it is unsupported, never migrated.
    reject_unversioned_target(client, settings, completion_collection_name(settings))
    # Force authorizes the migration; it must not discard this build's
    # durable document checkpoints on a retry. The publisher grants this
    # path only under its lock, for matching sidecar inputs and reused
    # staging. A matching stored contract is necessary but not sufficient:
    # each planner skip still verifies its target-bound completion and
    # actual stored points. Inherited live markers cannot satisfy it.
    if (
        force_reingest
        and staging.resume_verified
        and staging.staging == settings.qdrant_collection
        and staging.live != settings.qdrant_collection
    ):
        stored = read_manifest_record(client, completion_collection_name(settings))
        resume_checkpoints = (
            stored is not None
            and stored.state in (STATE_PENDING, STATE_COMMITTED)
            and stored.manifest == build_manifest(settings, rules_v)
        )
    if not force_reingest:
        # Representation preflight (issue #362): the rules gate proves
        # extraction identity; this proves embedding identity — same
        # dimension under a different model/revision must never be
        # skipped against. Runs before any parse worker spawns (req 4:
        # reject before expensive work, not in an offline report).
        # Record-only drift (query prefix) proceeds with a warning;
        # --reingest bypasses like the rules gate and re-embeds
        # everything downstream, so a bypassed run cannot mix.
        _, record_drift = check_ingest_compatible(
            client, settings, completion_collection_name(settings), rules_v
        )
        _log_record_drift(settings, record_drift)
    return _Preflight(client, run_lock, resume_checkpoints)


def _execute(
    tasks: list[ParseTask],
    stats: _RunStats,
    *,
    settings: StagingSettings,
    progress: Path,
    workers: int,
    dry_run: bool,
    rules_v: str,
    src_labels: str,
    force_reingest: bool,
    lineage_by_path: dict[str, frozenset[str]],
    cache_path: Path | None,
    ancestor: str | None = None,
    dense_report: DenseReuseReport | None = None,
    reuse: DenseReuse | None = None,
) -> None:
    """Execution (issue #583 S4): the parse process pool and the upsert
    threads under one combined in-flight window. The parent alone appends
    inventory records and updates `stats`; one bad document never stops
    the run, except a reused vector that did not read back (`reuse`,
    docs/ingest.md#dense-reuse): the build's reuse is revoked and the run
    ends with that error."""
    ctx = mp.get_context("spawn")
    # Combined in-flight budget: parse_pending + upsert_pending is capped
    # at window so slow upserts never let the parent hold unbounded
    # parsed/embedded docs and vectors in RAM.
    window = max(2, workers * 2)
    crash_limit = max(_MIN_PARSE_CRASH_LIMIT, window)
    task_iter = iter(tasks)
    locks = _DocLocks()
    # Stage 2: dedicated upsert streams (ingest_upsert_streams, bounded
    # in Settings). Embedding is done in stage-1 workers; these
    # threads are I/O-bound against Qdrant. Skipped during dry runs.
    parse_pending: dict[concurrent.futures.Future, ParseTask] = {}
    # A dead worker (e.g. OOM-killed) breaks the whole pool and fails every
    # in-flight parse with BrokenProcessPool, so the culprit is unknown
    # (#841). Those tasks become suspects: once the broken pool's futures
    # have all drained, a fresh pool re-parses them one at a time, and a
    # suspect that breaks the pool alone is the culprit. Each suspect is
    # resubmitted exactly once; new tasks wait until the suspects clear.
    suspects: deque[ParseTask] = deque()
    isolated: concurrent.futures.Future | None = None
    pool_broken = False
    consecutive_crashes = 0
    # Upsert futures carry their inventory record plus the precomputed
    # generation binding (parent has chunks before submitting; the
    # worker thread must not recompute digests divergently).
    upsert_pending: dict[
        concurrent.futures.Future,
        tuple[InventoryRecord, str | None, str | None, str | None],
    ] = {}

    log_level = logging.getLogger().level

    def new_pool() -> ProcessPoolExecutor:
        # Every pool, the first and each one rebuilt after a crash, logs as the parent does.
        return ProcessPoolExecutor(
            max_workers=workers, mp_context=ctx,
            initializer=_init_worker_logging, initargs=(log_level,),
        )

    pool = new_pool()
    workers_die = _WorkersDieWithRun()

    # A task taken from task_iter whose submit found the pool already broken.
    held: ParseTask | None = None

    def submit(task: ParseTask) -> concurrent.futures.Future:
        with workers_die.spawning():
            return pool.submit(_parse_one, task)

    def submit_parses() -> None:
        # A task leaves suspects or held only once its submit succeeds.
        nonlocal isolated, held
        if suspects or isolated is not None:
            if suspects and not parse_pending:
                isolated = submit(suspects[0])
                parse_pending[isolated] = suspects.popleft()
            return
        while len(parse_pending) + len(upsert_pending) < window:
            if held is None:
                held = next(task_iter, None)
                if held is None:
                    break
            future = submit(held)
            parse_pending[future] = held
            held = None

    def refill_parse() -> None:
        nonlocal pool, pool_broken
        if pool_broken:
            if parse_pending:
                return  # the broken pool's remaining futures fail promptly
            pool.shutdown(wait=True)
            pool = new_pool()
            pool_broken = False
        try:
            submit_parses()
        except BrokenProcessPool:
            # A worker died before this submit. The task being submitted never
            # reached a worker, so it is no suspect: it waits for the suspects.
            # The in-flight parses fail with BrokenProcessPool and are requeued
            # where their futures complete. With none in flight, rebuild now:
            # only a fresh pool's manager thread, started by its first submit,
            # marks it broken, so that submit cannot raise and this recursion
            # ends.
            pool_broken = True
            if not parse_pending:
                refill_parse()

    upsert_ctx = (
        ThreadPoolExecutor(max_workers=settings.ingest_upsert_streams)
        if not dry_run
        else nullcontext()
    )

    @contextmanager
    def parse_pool() -> Iterator[None]:
        # refill_parse replaces a broken pool; shut down whichever is current.
        try:
            yield
        finally:
            pool.shutdown(wait=True)

    with (
        workers_die,
        parse_pool(),
        upsert_ctx as upsert_pool,
    ):
        refill_parse()

        while parse_pending or upsert_pending:
            done, _ = concurrent.futures.wait(
                set(parse_pending) | set(upsert_pending),
                return_when=concurrent.futures.FIRST_COMPLETED,
            )
            for future in done:
                if future in parse_pending:
                    task = parse_pending.pop(future)
                    path_str = task.path
                    alone = future is isolated
                    if alone:
                        isolated = None
                    try:
                        result = future.result()
                        record, parsed, chunks, vectors, contexts = result[:5]
                        doc_reuse: DocReuse | None = result[5] if len(result) > 5 else None
                        consecutive_crashes = 0  # a returned parse proves workers run
                        _count_worker_timing(record)
                    except BrokenProcessPool:
                        pool_broken = True
                        if not alone:
                            # Any in-flight parse may have killed the pool.
                            suspects.append(task)
                            log.warning(json.dumps({"path": path_str, "action": "parse_requeued"}))
                            refill_parse()
                            continue
                        consecutive_crashes += 1
                        if consecutive_crashes >= crash_limit:
                            raise RuntimeError(
                                f"parse workers keep dying: {consecutive_crashes} documents in a "
                                "row each killed a fresh single-worker pool; stopping the run "
                                "unpublished."
                            ) from None
                        record = InventoryRecord(
                            path=path_str,
                            sha256=task.sha256,
                            status="error",
                            error="parse worker died while parsing this document alone; not retried",
                            error_type=BrokenProcessPool.__name__,
                        )
                    except Exception as exc:  # noqa: BLE001 — one bad PDF must not kill the run
                        record = InventoryRecord(
                            path=path_str,
                            sha256="",
                            status="error",
                            error=str(exc)[:500],
                            error_type=type(exc).__name__,
                        )
                    if record.status == "error":
                        stats.files_failed += 1
                        append_record(progress, record)
                        log.error(
                            json.dumps(
                                {
                                    "path": path_str,
                                    "action": "error",
                                    "error_type": record.error_type,
                                }
                            )
                        )
                        refill_parse()
                        continue
                    stats.pages += record.pages
                    stats.parse_seconds += record.seconds
                    if parsed.tag_characters_dropped:
                        # Tag characters the sanitizer dropped: a count only, never the text
                        # (docs/ingest.md section 2).
                        log.info(json.dumps({
                            "doc_id": record.doc_id,
                            "action": "hidden_text_dropped",
                            "tag_characters": parsed.tag_characters_dropped,
                        }))
                    if parsed.index_pages:
                        # Pages of the book's index the chunker left out: a count and page
                        # numbers, never the text (docs/ingest.md section 4).
                        stats.index_pages += len(parsed.index_pages)
                        log.info(json.dumps({
                            "doc_id": record.doc_id,
                            "action": "index_pages_left_out",
                            "pages": len(parsed.index_pages),
                            "first_page": parsed.index_pages[0],
                            "last_page": parsed.index_pages[-1],
                        }))

                    if dry_run and record.chunks == 0:
                        # Same policy as the real run (issue #1043): a
                        # zero-chunk document is `empty` and fails the run;
                        # the preflight never reports OK for a document the
                        # publication will reject.
                        record.status = "empty"
                        record.error = EMPTY_DOCUMENT_MESSAGE
                        record.error_type = "EmptyDocument"
                        stats.files_failed += 1
                        append_record(progress, record)
                        log.error(
                            json.dumps(
                                {
                                    "path": path_str,
                                    "doc_id": record.doc_id,
                                    "action": "empty",
                                    "error_type": record.error_type,
                                }
                            )
                        )
                        refill_parse()
                        continue
                    if dry_run:
                        record.status = "dry"
                        append_record(progress, record)
                        stats.files_ok += 1
                        log.info(
                            json.dumps(
                                {
                                    "path": path_str,
                                    "doc_id": record.doc_id,
                                    "chunks": record.chunks,
                                    "action": "dry",
                                }
                            )
                        )
                        refill_parse()
                        continue

                    assert upsert_pool is not None
                    if reuse is not None and chunks and (doc_reuse is not None or not reuse.takes):
                        reuse.observe(parsed, walked_source_rev(parsed), chunks, doc_reuse or DocReuse(frozenset()))
                    if contexts:
                        # Cache-first: preserve the expensive LLM work even
                        # if the upsert below fails. Non-empty contexts
                        # imply cache_path was resolved (workers only
                        # generate when the parent validated + passed it).
                        assert cache_path is not None
                        append_context_entries(
                            cache_path,
                            ContextBinding.from_settings(
                                settings,
                                doc_sha256=parsed.sha256,
                                product=parsed.product,
                                version=parsed.version,
                                title=parsed.title,
                            ),
                            chunks,
                            contexts,
                        )
                    if len(chunks) == 0:
                        binding: tuple[str | None, str | None, str | None] = (None, None, None)
                    else:
                        n, ids_d, content_d = expected_digests(chunks)
                        if n != len(chunks) or n != record.chunks:
                            raise RuntimeError(
                                f"binding digest mismatch for {record.path}: "
                                f"{n} digested vs {len(chunks)} chunks vs "
                                f"{record.chunks} recorded — refusing to bind."
                            )
                        binding = (
                            doc_generation_id(settings, parsed.sha256, rules_v, src_labels),
                            ids_d,
                            content_d,
                        )
                    upsert_pending[
                        upsert_pool.submit(
                            _upsert_one,
                            parsed,
                            chunks,
                            vectors,
                            settings,
                            locks,
                            contexts or None,
                            force_reingest,
                            src_labels=src_labels,
                            lineage_revs=lineage_by_path.get(path_str, frozenset()),
                            ancestor=ancestor,
                            dense_report=dense_report,
                            reused_from=reuse.live if reuse is not None and reuse.takes else None,
                            reused=doc_reuse.reused if doc_reuse is not None else frozenset(),
                        )
                    ] = (record, *binding)
                    refill_parse()
                else:  # upsert stream result
                    record, generation_id, ids_digest, content_digest = upsert_pending.pop(
                        future
                    )
                    revoked: dense_reuse.Revoked | None = None
                    try:
                        status, seconds = future.result()
                    except Exception as exc:  # noqa: BLE001 — one bad PDF must not kill the run
                        if isinstance(exc, dense_reuse.Revoked):
                            revoked = exc
                        stats.files_failed += 1
                        record.status = "error"
                        record.error = str(exc)[:500]
                        record.error_type = type(exc).__name__
                        log.error(
                            json.dumps(
                                {
                                    "path": record.path,
                                    "doc_id": record.doc_id,
                                    "action": "error",
                                    "error_type": record.error_type,
                                }
                            )
                        )
                    else:
                        stats.upsert_seconds += seconds
                        record.status = status
                        if status in ("upserted", "skipped"):
                            # Bind the inventory line to the committed
                            # generation (req 3); legacy lines without a
                            # binding never skip on their own.
                            record.generation_id = generation_id
                            record.chunk_ids_digest = ids_digest
                            record.content_digest = content_digest
                        elif status == "empty":
                            stats.files_failed += 1
                            record.error = EMPTY_DOCUMENT_MESSAGE
                            record.error_type = "EmptyDocument"
                            log.error(
                                json.dumps(
                                    {
                                        "path": record.path,
                                        "doc_id": record.doc_id,
                                        "action": "empty",
                                        "error_type": record.error_type,
                                    }
                                )
                            )
                    if record.status in ("upserted", "skipped"):
                        # "skipped" = verified completion for this
                        # generation already committed — still ok.
                        stats.files_ok += 1
                    if record.status == "upserted":
                        stats.chunks_upserted += record.chunks
                    append_record(progress, record)
                    if revoked is not None and reuse is not None:
                        reuse.revoke("written_differs")
                        raise revoked
                    refill_parse()


def _run_impl(
    src: Path,
    progress: Path,
    workers: int | None,
    limit: int | None,
    dry_run: bool,
    settings: Settings,
    tracer: trace.Tracer,
    root: trace.Span,
    vendor: str | None = None,
    product: str | None = None,
    version: str | None = None,
    force_reingest: bool = False,
    staging: _StagingBuild | None = None,
    *,
    verified_out: dict[str, Any] | None = None,
    reuse: DenseReuse | None = None,
) -> int:
    """One build: the publisher's staging generation (`settings` already
    name the staging physical), or a dry run (`staging` None), which writes
    nothing. A real run without a staging build is refused, so no caller can
    write into the serving collection (in-place ingest was retired, #360).
    `reuse` (the publisher's, docs/ingest.md#dense-reuse) sends every parse
    task to take stored dense vectors from that live generation."""
    workers = resolve_workers(workers, settings)
    rules_v = extraction_rules_version()
    src_labels = source_labels(vendor, product, version)
    started = time.monotonic()
    cache_path = (
        resolve_cache_path(settings, progress) if settings.contextual_embed_enabled else None
    )
    # Progress counters (issue #20 PR D): files ok / failed / chunks upserted,
    # logged once per run. Logs carry ids and counts, never PDF text.
    stats = _RunStats()
    manifest_mode: str | None = None
    if dry_run:
        pre = _Preflight()
    elif staging is None:
        raise RuntimeError(
            "ingest writes only a publication staging generation; in-place ingest "
            "was retired (#360)"
        )
    elif staging.staging != settings.qdrant_collection or staging.staging == staging.live:
        raise RuntimeError(
            f"{settings.qdrant_collection!r} is not this build's staging collection or is the served one: "
            "a build deletes and writes only in its own staging — nothing was deleted."
        )
    else:
        with stage_timing.stage("preflight"):
            pre = _preflight(
                settings,
                progress,
                rules_v=rules_v,
                force_reingest=force_reingest,
                staging=staging,
            )
    client, run_lock = pre.client, pre.run_lock
    resume_checkpoints = pre.resume_checkpoints
    # Checked above for a real run; a dry run has no client and deletes nothing.
    build_settings = StagingSettings(settings)
    try:
        carry_from = _carry_contract_gate(client, settings, staging, rules_v, force_reingest)
        dense_report = _dense_reuse_report(client, settings, staging, rules_v, force_reingest)
        with (
            start_as_current_span(tracer, "ingest.plan") as plan_span,
            stage_timing.stage("plan") as plan_stage,
        ):
            plan = _plan(
                src,
                progress,
                settings,
                client=client,
                prewalked=staging.prewalked if staging is not None else None,
                limit=limit,
                dry_run=dry_run,
                rules_v=rules_v,
                src_labels=src_labels,
                force_reingest=force_reingest,
                resume_checkpoints=resume_checkpoints,
                vendor=vendor,
                product=product,
                version=version,
                cache_path=cache_path,
                carry_from=carry_from,
            )
            plan_stage.count(documents=len(plan.walk_entries), todo=len(plan.tasks),
                             carried=len(plan.carries))
            walk_entries, tasks = plan.walk_entries, plan.tasks
            if reuse is not None and reuse.takes:
                tasks = [task._replace(reuse_from=reuse.live) for task in tasks]
            lineage_by_path = plan.lineage_by_path
            stats.files_ok += plan.skipped_ok
            _record_unreadable(plan.unreadable, progress, stats)
            plan_span.set_attribute("ingest.pdfs", len(walk_entries))
            plan_span.set_attribute("ingest.todo", len(tasks))
            plan_span.set_attribute("ingest.carried", len(plan.carries))
            root.set_attribute("ingest.workers", workers)
            root.set_attribute("ingest.pdfs", len(walk_entries))
            root.set_attribute("ingest.todo", len(tasks))

        if not dry_run:
            # Representation contract, opened AFTER the identity gate: a
            # colliding corpus aborts in planning with zero Qdrant writes,
            # and steady-state reruns stay zero-write. A re-embed-required
            # change is declared `pending` BEFORE any document is deleted or
            # re-embedded (issue #391 F2) and is flipped to `committed` only
            # on the success path below, after the residue proof — an
            # interrupted migration can never certify old vectors as the new
            # representation.
            assert client is not None
            manifest_d, manifest_mode = begin_manifest(
                client, completion_collection_name(settings), settings, rules_v
            )
            log.info(
                json.dumps(
                    {
                        "action": "representation",
                        "collection": settings.qdrant_collection,
                        "manifest_digest": manifest_d,
                        "result": manifest_mode,
                        "model_revision_attested": bool(settings.embed_model_revision),
                    }
                )
            )

        log.info(
            json.dumps(
                {
                    "action": "start",
                    "pdfs": len(walk_entries),
                    "todo": len(tasks),
                    "workers": workers,
                    "upsert_streams": settings.ingest_upsert_streams,
                    "resume_checkpoints": resume_checkpoints,
                    "carried": len(plan.carries),
                }
            )
        )
        if plan.carries:
            # The carry rule was decided against the committed staging
            # contract read before the build opened (issue #1372); any other
            # outcome means the contract moved underneath the plan.
            assert client is not None and carry_from is not None
            if manifest_mode != "already_current":
                raise RuntimeError(
                    f"staging {settings.qdrant_collection!r} contract changed between "
                    "carry planning and the build opening — nothing carried; rerun."
                )
            with stage_timing.stage("carry_markers", markers=len(plan.carries)):
                _write_carries(
                    client,
                    build_settings,
                    plan.carries,
                    ancestor=carry_from,
                    rules_v=rules_v,
                    src_labels=src_labels,
                    stats=stats,
                )
        if tasks:
            with stage_timing.stage(
                "documents", documents=len(tasks), workers=workers,
                upsert_streams=0 if dry_run else settings.ingest_upsert_streams,
            ) as docs_stage:
                pages, chunks = stats.pages, stats.chunks_upserted
                _execute(
                    tasks,
                    stats,
                    settings=build_settings,
                    progress=progress,
                    workers=workers,
                    dry_run=dry_run,
                    rules_v=rules_v,
                    src_labels=src_labels,
                    force_reingest=force_reingest,
                    lineage_by_path=lineage_by_path,
                    cache_path=cache_path,
                    ancestor=staging.live if staging is not None else None,
                    dense_report=dense_report,
                    reuse=reuse,
                )
                docs_stage.count(pages=stats.pages - pages, chunks=stats.chunks_upserted - chunks)
        if dense_report is not None:
            dense_report.log_done()
        if reuse is not None:
            reuse.log_done()
        # Commit the pending migration contract only when no document failed —
        # the scope proof runs here, before any summary claims success.
        if stats.files_failed == 0 and manifest_mode == STATE_PENDING:
            assert client is not None
            has_pending_removals = bool(staging and staging.pending_removals)
            with stage_timing.stage("migration"):
                snap = _commit_migration_representation(
                    client,
                    settings,
                    rules_v,
                    walked=walk_entries,
                    inventory=load_inventory(progress),
                    src_labels=src_labels,
                    pending_removals=(
                        staging.pending_removals if staging is not None else frozenset()
                    ),
                    retire_plan=staging.retire_plan if staging is not None else None,
                    include_catalog_fields=verified_out is not None and not has_pending_removals,
                    ancestor=staging.live if staging is not None else None,
                )
            if verified_out is not None and not has_pending_removals:
                verified_out["snapshot"] = snap
    finally:
        if run_lock is not None:
            release_run_lock(run_lock)

    return _finish_run(root, stats, settings, started, manifest_mode)


def _dense_reuse_report(
    client: Any,
    settings: Settings,
    staging: _StagingBuild | None,
    rules_v: str,
    force_reingest: bool,
) -> DenseReuseReport | None:
    """INGEST_DENSE_REUSE=report on a forced build attempt (docs/ingest.md#dense-reuse): the
    eligibility check and drift guard against live, before planning; the attempt's report when
    lookups run. None with the key at fresh, on an unforced attempt or a dry run: nothing is
    read and nothing logged."""
    if staging is None or not force_reingest or settings.ingest_dense_reuse != "report":
        return None
    with _sample_embedder(settings) as embedder:
        return start_report(
            client, settings, embedder,
            live=staging.live, staging=staging.staging, rules_v=rules_v,
        )


class _BuildChanges(TypedDict, total=False):
    """What a run changes in its record after the first write."""

    dense_reuse: str
    server_copy: bool
    uncopied: bool
    deferred_optimizers: int | str | None
    unproven_carry: bool


@dataclass
class _BuildRecord:
    """The running build's record: `state` is what the publish state file holds, and `write`,
    given only the fields that change, the one way to change either."""

    progress: Path
    state: BuildAttempt

    def write(self, **changes: Unpack[_BuildChanges]) -> None:
        self.state = replace(self.state, **changes)
        write_publish_state(self.progress, self.state)


def _dense_reuse_attempt(
    client: Any,
    settings: Settings,
    staging_settings: StagingSettings,
    *,
    record: _BuildRecord,
    wants_reuse: bool,
    live: str | None,
    rules_v: str,
    counts_path: Path,
) -> dense_reuse.Decision | None:
    """A later attempt of an unsealed build, before planning (docs/ingest.md#dense-reuse):
    a build recorded `on` keeps taking vectors only while this attempt asks for reuse and
    passes the eligibility check and the guard again; otherwise, and for a recorded
    `revoking`, every marker bound to the staging is dropped and the record becomes `off`,
    so every document is embedded. A check that could not run decides nothing: the attempt
    stops with the record and the markers as they were. `off` (or absent) never turns back on.
    The record then holds the state; returns the decision."""
    staging = staging_settings.qdrant_collection
    decision: dense_reuse.Decision | None = None
    if record.state.dense_reuse == dense_reuse.STATE_ON:
        if not wants_reuse:
            reason: str | None = "key"
        else:
            with _sample_embedder(staging_settings) as embedder:
                decision = dense_reuse.decide(client, staging_settings, embedder,
                                              live=live, staging=staging, rules_v=rules_v)
            if decision.error_type is not None:
                raise RuntimeError(
                    f"the sample check of dense reuse could not run ({decision.error_type}); nothing was "
                    "dropped and nothing embedded: run the same ingest again, or set "
                    "INGEST_DENSE_REUSE=fresh to embed every document"
                )
            dense_reuse.log_start(decision, live=live)
            reason = decision.reason
        if reason is None:
            return decision
        record.write(dense_reuse=dense_reuse.STATE_REVOKING)
        dense_reuse.log_revoked(staging, reason)
    if record.state.dense_reuse == dense_reuse.STATE_REVOKING:
        dropped = delete_bound_completions(client, staging_settings)
        counts_path.unlink(missing_ok=True)
        record.write(dense_reuse=dense_reuse.STATE_OFF)
        log.info(json.dumps({"action": "dense_reuse_markers_dropped", "staging": staging, "markers": dropped}))
    elif wants_reuse:
        dense_reuse.log_start(dense_reuse.Decision("recorded_off"), live=live)
    return None


def _dense_reuse_receipt(
    client: Any,
    *,
    live: str | None,
    reuse_state: str | None,
    forced: bool,
    decision: dense_reuse.Decision | None,
    totals: tuple[int, int, int],
) -> dict | None:
    """The receipt's `dense_reuse` object (docs/ingest.md#dense-reuse): this build's when it
    took stored vectors; live's, copied, for an unforced build cloned from it (its carried
    points keep their vectors); None for every other build, a forced full embed included."""
    if live is None:
        return None
    live_receipt = read_publication_record(client, completion_collection_for(live))
    if reuse_state == dense_reuse.STATE_ON:
        return dense_reuse.receipt_object(live=live, live_receipt=live_receipt, totals=totals,
                                          guard=decision.guard if decision is not None else None)
    if forced:
        return None
    inherited = (live_receipt or {}).get("dense_reuse")
    return inherited if isinstance(inherited, dict) else None


def _carry_contract_gate(
    client: Any,
    settings: Settings,
    staging: _StagingBuild | None,
    rules_v: str,
    force_reingest: bool,
) -> str | None:
    """Run-level carry clause 4 (issue #1372): the staging's stored contract,
    read before `begin_manifest`, must be exactly this run's contract and
    committed. Record-only drift, a pending or absent contract, or any
    forced run carries nothing (strict on the manifest, #1372 maintainer
    decision 2026-11-25). Returns the ancestor to carry from, or None."""
    if staging is None or staging.carry_from is None or force_reingest:
        return None
    stored = read_manifest_record(client, completion_collection_name(settings))
    if stored != StoredManifest(build_manifest(settings, rules_v), STATE_COMMITTED):
        log.info(
            json.dumps(
                {
                    "action": "carry",
                    "result": "disabled",
                    "reason": "contract",
                    "staging": settings.qdrant_collection,
                }
            )
        )
        return None
    return staging.carry_from


def _carry_ancestor(
    client: QdrantPoints,
    staging_settings: Settings,
    *,
    live: str | None,
    mode: str,
    forced: bool,
) -> str | None:
    """Run-level carry clauses 1-3, decided once per attempt under the publish
    lock: never for a build any attempt ran forced, never without a live
    ancestor or for a fresh or sealed staging, and only when live has a content
    seal and staging holds as many points as it covers. That the points carried
    are the sealed ones, vectors included, is proven when the new seal is made
    (_carried). The ancestor is live pinned by the sidecar's `previous`.
    Retirement-only builds may carry; excluding them would be one more condition
    here. A resumed staging to which an earlier attempt added points fails the
    count: its carries were written before that attempt's execution and skip as
    ordinary staging-bound markers."""
    if forced or live is None or mode not in ("cloned", "reused", "repaired"):
        return None
    staging = staging_settings.qdrant_collection
    try:
        content = sealed_content(client, live)
        matches = content is not None and client.count(staging, exact=True).count == content[1]["data"]["count"]
    except (RuntimeError, ValueError, TypeError):
        matches = False  # an unreadable live receipt disables carry, never the build
    if not matches:
        log.info(
            json.dumps(
                {
                    "action": "carry",
                    "result": "disabled",
                    "reason": "seal",
                    "staging": staging,
                    "live": live,
                }
            )
        )
        return None
    return live


def _carried(
    client: QdrantReader, live: str | None, staging_settings: Settings, labels: access_labels.AccessLabels
) -> Carried | None:
    """What staging holds from live by carried markers, for the proof the new seal waits for; None
    when nothing was carried."""
    if live is None:
        return None
    markers = prefetch_completions(client, staging_settings).markers_by_doc
    revisions = frozenset(marker.source_rev for of_document in markers.values() for marker in of_document
                          if marker.carried_from and marker.target_collection == staging_settings.qdrant_collection)
    if not revisions:
        return None
    content = sealed_content(client, live)
    if content is None:
        raise NotProven
    return Carried(live, *content, revisions, access_labels.replaced(client, live, labels))


def _commit_migration_representation(
    client,
    settings: Settings,
    rules_v: str,
    *,
    walked: list[tuple[str, str]],
    inventory: dict[str, InventoryRecord],
    src_labels: str,
    pending_removals: frozenset[str] = frozenset(),
    retire_plan: RetirePlan | None = None,
    include_catalog_fields: bool = False,
    ancestor: str | None = None,
) -> VerificationSnapshot:
    """Success-path commit of a pending migration contract (issue #391 F2):
    prove no marker under another contract remains AND the actual searchable
    membership is attributable to this run's verified walked documents
    (issue #391 current packet: an unmarked old-rules point must never be
    certified by a marker-only scan), then flip pending -> committed. Raises
    — leaving the contract pending — on any gap, so serving/skips stay
    blocked. Read-only: unknown points are preserved, never deleted; the
    approved-removal plan is enforced gone by the post-removal swap audit."""
    digest = manifest_digest(settings, rules_v)
    snap = prefetch_verification_state(
        client,
        settings,
        include_catalog_fields=include_catalog_fields,
    )
    count, labels = stale_completion_markers(
        client,
        settings,
        digest,
        exclude_doc_ids=pending_removals,
        retire_plan=retire_plan,
        require_stored_points=True,
        snapshot=snap,
        ancestor=ancestor,
        rules_v=rules_v,
    )
    if count:
        raise RuntimeError(
            f"representation migration incomplete: {count} completion marker(s) remain "
            f"under another contract (e.g. {', '.join(labels)}) — their vectors were not "
            "re-embedded by this run and may still be searchable. Ingest the complete "
            "corpus (or remove the stale generation deliberately) before committing the "
            "new contract; it stays pending."
        )
    problems = verify_searchable_coverage(
        client,
        settings,
        walked,
        inventory,
        rules_v,
        src_labels,
        pending_removals=pending_removals,
        retire_plan=retire_plan,
        snapshot=snap,
    )
    if problems:
        raise RuntimeError(
            f"representation migration incomplete: {len(problems)} searchable point(s) or "
            f"walked document(s) are not attributable to a verified generation under the "
            f"wanted contract (e.g. {problems[0]!r}) — their vectors were not re-embedded "
            "by this run. Restore the complete corpus, approve an explicit removal "
            "(`--retire-doc`, alias-publish mode), or resolve the residue manually before "
            "committing the new contract; it stays pending."
        )
    commit_manifest(client, completion_collection_name(settings), settings, rules_v)
    log.info(
        json.dumps(
            {
                "action": "representation",
                "collection": settings.qdrant_collection,
                "manifest_digest": digest,
                "result": "committed",
            }
        )
    )
    return snap


def _run_publish(
    src: Path,
    progress: Path,
    workers: int | None,
    limit: int | None,
    settings: Settings,
    tracer: trace.Tracer,
    root: trace.Span,
    vendor: str | None = None,
    product: str | None = None,
    version: str | None = None,
    force_reingest: bool = False,
    retire_docs: tuple[str, ...] | None = None,
    authorize_from_catalog: bool = False,
) -> int:
    """Alias-publication orchestration (issue #359 req 4/5): converge a    versioned staging generation, then atomically swap the alias to it.

    Refuses `--limit` subsets and empty corpora fail-closed (publication
    certifies the whole corpus). The inner pipeline runs unmodified against
    staging settings; only a fully verified staging swaps, and the
    superseded physical is kept for operator rollback/GC."""
    rules_v = extraction_rules_version()
    if limit is not None:
        raise RuntimeError(
            "ingest refuses --limit on a real run: publication certifies the "
            "whole corpus; rerun without --limit (a --dry-run may plan a prefix)."
        )
    with stage_timing.stage("scan") as scan_stage:
        scanned = scan_corpus(src, text=_walked_text(settings))
        scan_stage.count(documents=len(scanned.entries), unreadable=len(scanned.unreadable))
    if scanned.unreadable:
        # Any unreadable file stops the run before staging (docs/ingest.md, corpus
        # confinement): a build of the readable subset could never publish, and its
        # recorded inputs would refuse the next run once the file is readable. A fixed
        # error line per file and a nonzero exit, and nothing written: no inventory
        # record (it would supersede a published file's approved record), publish
        # state, staging or embedding.
        for path_str in scanned.unreadable:
            _report_unreadable(path_str)
        return 1
    if not scanned.entries:
        raise RuntimeError(
            "ingest refuses an empty corpus: publishing nothing "
            "would leave the alias serving an empty generation."
        )
    prewalked = scanned.entries
    # Before the copies collapse: identical files under two labels refuse.
    labels = access_labels.read(src, prewalked)
    # Identity gate (issue #361) before the corpus fingerprint and staging:
    # publication certifies the gated corpus — a colliding or duplicated
    # walk must fail here, never after a staging generation was cloned.
    with stage_timing.stage("identity", documents=len(prewalked)):
        prewalked = _gate_planned_entries(src, prewalked)
    # Writer ownership (issue #405 R2): one target-held lock spans staging
    # resolution through alias cutover — including retirement planning
    # below, so two serialized publishers sharing the progress directory
    # can never plan on stale inventory (issue #409 review).
    target_lock = acquire_publish_lock(progress, settings.qdrant_collection)
    try:
        # Under the target lock: no other publisher of this alias is alive, of any release.
        with _parse_tmp_in_use(settings.ingest_parse_tmp_dir):
            publish = partial(
                _run_publish_locked,
                src,
                progress,
                workers,
                settings,
                tracer,
                root,
                vendor=vendor,
                product=product,
                version=version,
                force_reingest=force_reingest,
                prewalked=prewalked,
                retire_docs=retire_docs,
                rules_v=rules_v,
                access=labels,
                authorize_from_catalog=authorize_from_catalog,
            )
            try:
                return publish()
            except NotProven:
                # What the next run would do with this build, done at once: another run may come
                # with other files, which refuses a build that is not finished.
                log.warning(json.dumps({"action": "carry", "result": "refused", "reason": "seal"}))
                return publish()
    finally:
        release_run_lock(target_lock)


def _run_publish_locked(
    src: Path,
    progress: Path,
    workers: int | None,
    settings: Settings,
    tracer: trace.Tracer,
    root: trace.Span,
    vendor: str | None,
    product: str | None,
    version: str | None,
    force_reingest: bool,
    prewalked: list[tuple[str, str]],
    retire_docs: tuple[str, ...] | None,
    rules_v: str,
    access: AccessLabels,
    authorize_from_catalog: bool = False,
) -> int:
    """Publication body under the target lock (see _run_publish), in three
    phases (issue #583 S6): a read-only resolution of the predecessor, build
    identity, retirement plan and staging target; then either the read-only
    re-certification of a generation that already serves, or a staging build
    that is verified and cut over."""
    client = _get_qdrant(settings)
    with stage_timing.stage("resolve"):
        res = _resolve_publication(
            client,
            src,
            progress,
            settings,
            vendor=vendor,
            product=product,
            version=version,
            force_reingest=force_reingest,
            prewalked=prewalked,
            retire_docs=retire_docs,
            rules_v=rules_v,
            access=access,
            authorize_from_catalog=authorize_from_catalog,
        )
        if res.live != res.staging:
            _refuse_before_embedding(
                res, client, src, progress, settings, vendor=vendor, product=product, version=version,
                prewalked=prewalked, rules_v=rules_v,
            )
    if res.live == res.staging:
        return _recertify_live(
            res, client, progress, settings, prewalked=prewalked, rules_v=rules_v,
            force_reingest=force_reingest,
        )
    if res.forced_published:
        # The re-embed --reingest asked for already serves; the only build left to start here
        # is an unforced one (dense quantization, phrase index, access labels): clone and carry.
        log.info(json.dumps({"action": "reingest_spent", "alias": settings.qdrant_collection,
                             "live": res.live, "build": res.staging}))
        force_reingest = False
    with before_fill_scope():
        return _build_and_cut_over(
            res,
            client,
            src,
            progress,
            workers,
            settings,
            tracer,
            root,
            vendor=vendor,
            product=product,
            version=version,
            force_reingest=force_reingest,
            prewalked=prewalked,
            retire_docs=retire_docs,
            rules_v=rules_v,
        )


@dataclass(frozen=True)
class _Resolution:
    """What publication resolved before its first write (issue #583 S6):
    the live generation, the input fingerprints, the bound publish state and live build binding,
    the observed aliases, the authorized removal plan and the staging
    target (`resumed` when an existing recorded build is continued). Every
    refusal while resolving happens before any storage, sidecar or
    inventory write."""

    labels: str
    live: str | None
    gen_fp: str
    corp_fp: str
    state: BuildAttempt | None
    live_binding: BuildBinding | None
    observed_aliases: dict[str, str]
    retire_plan: RetirePlan
    staging: str
    resumed: bool
    access: AccessLabels
    # --reingest whose forced build of these inputs already serves: spent, so a build this
    # run starts (dense quantization, phrase index, access labels) is unforced: clone and carry.
    forced_published: bool = False


def _rules_mismatch(collection: str, stored_v: str, rules_v: str) -> str:
    """The fixed extraction-rules refusal: `collection` holds payloads of other rules."""
    return (
        f"extraction-rules mismatch: collection {collection!r} holds "
        f"payloads extracted under rules {stored_v!r}, this tree computes {rules_v!r}. "
        "Re-ingest required: re-run with --reingest to re-extract every doc "
        "(never serve mixed-rule payloads)."
    )


def _resolve_publication(
    client: QdrantReader,
    src: Path,
    progress: Path,
    settings: Settings,
    *,
    vendor: str | None,
    product: str | None,
    version: str | None,
    force_reingest: bool,
    prewalked: list[tuple[str, str]],
    retire_docs: tuple[str, ...] | None,
    rules_v: str,
    access: AccessLabels,
    authorize_from_catalog: bool = False,
) -> _Resolution:
    """Read-only resolution: publish-state format and predecessor binding,
    retirement plan selection (replaying a bound plan), walked-corpus
    conflicts with that plan, and the staging target. `client` is the
    read-only protocol, so the type checker rejects a write here."""
    labels = source_labels(vendor, product, version)
    alias = settings.qdrant_collection
    live, legacy = resolve_live_collection(client, settings)
    gen_fp = generation_fingerprint(settings, rules_v, labels)
    corp_fp = corpus_fingerprint(prewalked)
    state = read_publish_state(progress, alias)
    if state is not None and state.old_format:
        raise RuntimeError(
            "unfinished old-format build: finish with the matching old release or explicitly "
            "abandon the recorded candidate before starting a new verified build"
        )
    observed_aliases = {a.alias_name: a.collection_name for a in client.get_aliases().aliases}
    if legacy:
        # A physical collection carries the configured name and no alias
        # names it. A published or retained generation addressed by its
        # physical name is an operator error; anything else is the
        # unsupported pre-publication layout. Neither is migrated.
        assert live is not None
        targeted_by = sorted(
            name for name, target in observed_aliases.items()
            if target in (live, live + "__completions")
        )
        if targeted_by or read_build_binding(client, live + "__completions") is not None:
            raise RuntimeError(
                f"{alias!r} is a published or retained generation (aliased by "
                f"{targeted_by}): publish through its logical alias, never by a "
                "generation's physical name"
            )
        raise RuntimeError(
            f"{alias!r} is a physical collection with no publication alias: the "
            "pre-publication layout is no longer supported — build the corpus into "
            "a new collection."
        )
    live_binding = None
    if live is not None:
        live_binding = read_build_binding(client, live + "__completions")
        try:
            require_published_binding(live_binding, alias, live, observed_aliases)
        except UnboundGenerationError as exc:
            raise RuntimeError(
                f"live generation {live!r} has no build binding: pre-build publications "
                "are no longer supported — build the corpus into a new collection."
            ) from exc
        except ValueError as exc:
            raise RuntimeError("live build controls or immutable aliases are inconsistent") from exc
        if state is not None and state.staging == live:
            expected = BuildBinding(state.build_id, alias, live, gen_fp, corp_fp)
            if live_binding != expected:
                raise RuntimeError(
                    "published build does not match its recorded identity; refusing finalization. If documents "
                    "or settings changed after the ingest stopped, put them back as they were and run it again: "
                    "that finishes it, and the change can follow")
        # The rules decision comes first, before any write: an ordinary run over a live
        # generation of other extraction rules is refused here, so it leaves no publish state,
        # no copy of live and no record (the preflight gate would refuse the same build only
        # after both). A build recorded for these inputs (step 1) still resumes; --reingest is
        # the deliberate override and is unchanged. A live generation of these inputs' fingerprint
        # has these rules (the fingerprint covers them), so a steady run reads nothing more.
        recorded_here = state is not None and (state.gen_fp, state.corpus_fp) == (gen_fp, corp_fp)
        if not force_reingest and not recorded_here and live_binding is not None and live_binding.gen_fp != gen_fp:
            live_v = stored_rules_version(client, settings.model_copy(update={"qdrant_collection": live}))
            if live_v and live_v != rules_v:
                raise RuntimeError(_rules_mismatch(alias, live_v, rules_v))
        access_labels.require_file(client, live, access)

    prior_inventory = load_inventory(progress)
    # Check whether an in-flight publish state binds the authorized removal plan (S424-F2):
    # If the sidecar matches these inputs and records the requested retirements,
    # reuse the bound removal plan rather than re-evaluating against a mutated inventory
    # or an already-retired inventory record on post-cutover retry.
    retire_plan = None
    if state is not None and (state.gen_fp, state.corpus_fp) == (gen_fp, corp_fp):
        recorded_retire_docs = state.retire_docs
        already_swapped = state.staging == live
        # Retirement scope is a set of documents/revisions: argument order and
        # repeats are not part of the request (issue #1027). The comparison
        # holds before AND after the alias swap (issue #1026): a retry may
        # never replace, drop or add a destructive request the recorded plan
        # was authorized for.
        requested_retirements = sorted(set(retire_docs or ()))
        if (
            recorded_retire_docs is not None or requested_retirements
        ) and requested_retirements != sorted(set(recorded_retire_docs or ())):
            remedy = (
                "rerun with the recorded retirements"
                if already_swapped
                else "rerun with the recorded retirements to finish it, or remove the state file "
                "explicitly to abandon the recorded build, then rerun"
            )
            raise RuntimeError(
                f"publish state records staging {state.staging!r} for different "
                f"retirements (recorded {sorted(set(recorded_retire_docs or ()))!r}, requested "
                f"{requested_retirements!r}): refusing a build the current "
                f"inputs cannot explain — {remedy}."
            )
        if already_swapped or recorded_retire_docs is not None or retire_docs:
            retire_plan = state.retire_plan
    if retire_plan is None:
        catalog_approved = None
        if retire_docs and authorize_from_catalog:
            # Explicit operator authority (issue #1005, option B): revisions
            # the live build published and committed, read under this lock.
            live_settings = settings.model_copy(update={"qdrant_collection": live or alias})
            catalog_approved = catalog_retirement_approvals(
                client, live_settings, retire_docs, prior_inventory
            )
            if catalog_approved:
                log.info(json.dumps({
                    "action": "retire_authorized_from_catalog",
                    "alias": alias,
                    "revisions": {doc: sorted(revs) for doc, revs in sorted(catalog_approved.items())},
                }))
        retire_plan = (
            plan_approved_removals(retire_docs, prior_inventory, catalog_approved)[0]
            if retire_docs
            else {}
        )

    conflicts: set[str] = set()
    if retire_plan:
        for path_str, sha in prewalked:
            parsed_walked = parse_walked(
                Path(path_str),
                sha,
                vendor=vendor,
                product=product,
                version=version,
                corpus_root=src,
            )
            try:
                source_rev = walked_source_rev(parsed_walked)
            except DocIdRefused:
                continue  # refused at ingest (#1022): no key exists to retire
            # The revision too, not only the id: other extraction rules can have read another
            # number from the same bytes, and the removal deletes by revision.
            for doc_id, entry in retire_plan.items():
                revs = entry.get("revs")
                walked = isinstance(revs, (set, frozenset)) and source_rev in revs
                if entry.get("whole"):
                    if walked or doc_id == parsed_walked.doc_id:
                        conflicts.add(doc_id)
                elif walked:
                    conflicts.add(f"{doc_id}@{source_rev}")
    if conflicts:
        raise RuntimeError(
            f"retired document(s) {sorted(conflicts)} still present in "
            "the walked corpus: remove their files or drop the --retire-doc flag."
        )
    # The live form comes from the server's config, never from a record: a steady run
    # whose known live form differs from the key builds a carried generation in that form.
    live_form = dense_quantization_form(client, live) if live is not None else None
    if live is not None:
        log.info(json.dumps({
            "action": "dense_quantization", "alias": alias, "live": live,
            "live_form": live_form or "unknown", "selected": settings.dense_quantization,
        }))
    # The phrase index key adds a full-text index to the generations a run creates; a live
    # generation without it gets a carried one (one direction: an unset key builds nothing).
    # Only a schema read as `absent` builds; `unknown` stays steady, like an unknown live form.
    text_index_missing = False
    if settings.ingest_text_phrase_index_enabled and live is not None:
        index_state = text_phrase_index_state(client, live)
        text_index_missing = index_state == "absent"
        log.info(json.dumps({
            "action": "text_phrase_index", "alias": alias, "live": live, "index": index_state,
        }))
    # A label changed in the file without a changed document (docs/ingest.md#access-labels). Live
    # of other inputs is built anew anyway, so it is not asked.
    labels_differ = (live is not None and live_binding is not None
                     and (live_binding.gen_fp, live_binding.corpus_fp) == (gen_fp, corp_fp)
                     and access_labels.differ(client, live, access))
    forced_record = read_forced_record(progress, alias)
    staging, resumed = resolve_publish_staging(
        client,
        settings,
        gen_fp=gen_fp,
        corpus_fp=corp_fp,
        live=live,
        force_reingest=force_reingest,
        has_retirements=bool(retire_docs),
        quantization_differs=live_form is not None and live_form != settings.dense_quantization,
        text_index_missing=text_index_missing,
        labels_differ=labels_differ,
        state=state,
        forced_record=forced_record,
    )
    return _Resolution(
        labels=labels,
        live=live,
        gen_fp=gen_fp,
        corp_fp=corp_fp,
        state=state,
        live_binding=live_binding,
        observed_aliases=observed_aliases,
        retire_plan=retire_plan,
        staging=staging,
        resumed=resumed,
        forced_published=forced_request_published(
            forced_record, live=live, gen_fp=gen_fp, corpus_fp=corp_fp, force_reingest=force_reingest,
            has_retirements=bool(retire_docs),
        ),
        access=access,
    )


def _refuse_before_embedding(
    res: _Resolution,
    client: QdrantReader,
    src: Path,
    progress: Path,
    settings: Settings,
    *,
    vendor: str | None,
    product: str | None,
    version: str | None,
    prewalked: list[tuple[str, str]],
    rules_v: str,
) -> None:
    """Stop a build that could never be published before its first write and its first
    embedding or model request (docs/ingest.md#refused-before-embedding): every reason that is
    known now, each on its own line, then one refusal. The checks after the build stay the
    proof. Runs in the parent under the publish lock, before any parse worker exists. A sealed
    candidate (a held build) embeds nothing and is not asked. `client` is the read-only
    protocol, so the type checker rejects a write here."""
    if read_build_binding(client, completion_collection_for(res.staging)) is not None:
        return
    inventory = load_inventory(progress)
    looked: dict[str, str | Exception] = {}

    def look(path_str: str, sha: str) -> str | Exception:
        if path_str not in looked:
            try:
                looked[path_str] = _look_at(
                    path_str, sha, settings, vendor=vendor, product=product, version=version, src=src)
            except Exception as exc:  # noqa: BLE001 - the worker records any error as this document's failure
                looked[path_str] = exc
        return looked[path_str]

    def revision_of(path_str: str, sha: str) -> str | None:
        found = look(path_str, sha)
        return found if isinstance(found, str) else None

    reasons = early_refusal.placement_settings(settings)
    for path_str, sha in prewalked:
        # A file these rules already read to its end is not opened again.
        if should_skip(inventory.get(path_str), sha, rules_version=rules_v):
            continue
        found = look(path_str, sha)
        if isinstance(found, Exception):
            reasons.append(early_refusal.refused_file(
                path_str, corpus_relpath(path_str, src), found,
                fixed_text=isinstance(found, (DocIdRefused, TextDocIdRefused, TextHeadingSkipped, DocumentTooLarge)),
                recorded=res.resumed,
            ))
    if res.live is not None:
        reasons += early_refusal.unreplaced_documents(
            client, settings, live=res.live, staging=res.staging, walked=prewalked,
            lineage=refresh_lineage(inventory, complete_revision_history(progress), prewalked),
            inventory=inventory, revision_of=revision_of, retire_plan=res.retire_plan, rules_v=rules_v,
            recorded=res.resumed,
        )
    early_refusal.refuse(reasons)


def _certify_live(
    res: _Resolution,
    client: QdrantReader,
    progress: Path,
    settings: Settings,
    staging_settings: Settings,
    *,
    prewalked: list[tuple[str, str]],
    rules_v: str,
) -> None:
    """Every check re-certification makes on the serving generation. `client`
    is the read-only protocol, so the type checker rejects a write here."""
    live, labels, retire_plan = res.live, res.labels, res.retire_plan
    retired = frozenset(retire_plan)

    # Steady state: the resolved generation already serves. That is a
    # plain rerun with the derived name (unforced), or a sidecar-bound
    # build that swapped before its cleanup (forced repair, issue #391
    # current packet). Either way: re-verify read-only instead of
    # cloning/building onto live. The representation read-only check
    # rides along: it is the one place record-only drift (a new dense
    # query prefix keeps the same staging name — and is never a re-embed
    # trigger) is acknowledged, and it raises on a pending contract
    # (interrupted run of the same representation). Preserve the bound
    # sidecar and uncommitted retirement inventory until every check
    # succeeds: failed certification must retain the
    # exact build and removal authorization needed for another retry.
    with stage_timing.stage("gates", collection=live):
        _, record_drift = check_ingest_compatible(
            client,
            staging_settings,
            completion_collection_name(staging_settings),
            rules_v,
        )
        _log_record_drift(staging_settings, record_drift)
        dist_problems = verify_staging_distribution(client, staging_settings)
        if dist_problems:
            raise RuntimeError(
                f"live generation {live!r} fails distribution policy for "
                f"{len(dist_problems)} check(s) "
                f"(e.g. {dist_problems[0]!r}) — alias untouched, operator "
                "intervention required (issue #360)."
            )
        with _placement_clients(settings, client) as placement_map:
            place_problems = (
                []
                if placement_map is None
                else verify_staging_placement(placement_map, staging_settings)
            )
        if place_problems:
            raise RuntimeError(
                f"live generation {live!r} fails ACTIVE-copy placement for "
                f"{len(place_problems)} check(s) "
                f"(e.g. {place_problems[0]!r}) — alias untouched, the old "
                "generation keeps serving reads, operator intervention "
                "required (issue #360)."
            )
    with stage_timing.stage("verify", collection=live, documents=len(prewalked)):
        live_snap = prefetch_verification_state(client, staging_settings)
        problems = verify_all_complete(
            client,
            staging_settings,
            prewalked,
            load_inventory(progress),
            rules_v,
            labels,
            retired,
            retire_plan,
            snapshot=live_snap,
        )
        if problems:
            raise RuntimeError(
                f"live generation {live!r} fails verification for {len(problems)} "
                f"path(s) (e.g. {problems[0]!r}) — operator intervention required."
            )
    controls = completion_collection_name(staging_settings)
    with stage_timing.stage("seal_verify", collection=live):
        verify_publication_seal(client, controls, page_size=staging_settings.ingest_scan_page_size,
                                readers=seal_readers(staging_settings))
        # A schema-3 build's catalog must still match its receipt; an older live
        # build has none and keeps serving (issue #827).
        verify_build_catalog(
            client,
            controls,
            page_size=staging_settings.ingest_scan_page_size,
            control_records=live_snap.completions.raw_records,
        )


def _say_returned(
    client: QdrantPoints,
    settings: Settings,
    progress: Path,
    prewalked: list[tuple[str, str]],
    *,
    published: str,
    previous: str | None,
    served: CompletionSnapshot | None = None,
) -> int:
    """Once per generation going live: one WARNING line for each document a retirement record
    names that `published` serves and `previous` (the generation it replaces) did not, read from
    the progress log and the two generations' completion markers, never from this process's
    memory. Returns the count. Reads nothing when no document was ever retired."""
    candidates = ever_retired_doc_ids(progress)
    if not candidates:
        return 0
    if served is None:
        served = prefetch_completions(client, settings.model_copy(update={"qdrant_collection": published}))
    returned = candidates & served.markers_by_doc.keys()
    if returned and previous is not None:
        before = prefetch_completions(client, settings.model_copy(update={"qdrant_collection": previous}))
        returned -= before.markers_by_doc.keys()
    walked = {path for path, _ in prewalked}
    paths = {rec.doc_id: path for path, rec in load_inventory(progress).items() if path in walked and rec.doc_id}
    for doc_id in sorted(returned):
        log.warning(json.dumps({
            "path": paths.get(doc_id), "doc_id": doc_id, "alias": settings.qdrant_collection,
            "physical": published, "action": "retired_document_returned",
        }))
    return len(returned)


def _recertify_live(
    res: _Resolution,
    client: QdrantPoints,
    progress: Path,
    settings: Settings,
    *,
    prewalked: list[tuple[str, str]],
    rules_v: str,
    force_reingest: bool = False,
) -> int:
    """The resolved generation already serves: re-verify it read-only
    (_certify_live), then finish the bound retirement inventory and clear
    the sidecar. A forced run keeps (or, finishing a forced build whose
    sidecar outlived its switch, writes) the forced re-embed record; an
    ordinary run ends it."""
    live, state = res.live, res.state
    alias = settings.qdrant_collection
    staging_settings = settings.model_copy(update={"qdrant_collection": res.staging})
    _certify_live(
        res, client, progress, settings, staging_settings, prewalked=prewalked, rules_v=rules_v
    )
    returned = 0
    if state is not None and state.staging == live:
        # A build whose switch ran in a run that stopped before its cleanup: this run finishes
        # the publication, so it says what came back (a stop after the lines repeats them).
        assert live is not None
        returned = _say_returned(client, settings, progress, prewalked, published=live,
                                 previous=state.previous)
        if access_labels.differ(client, live, res.access):
            # The file changed after that build was sealed. This run only finishes the switch.
            log.warning(json.dumps({"action": "access_labels", "live": live, "result": "outdated",
                                    "note": "the next ordinary run builds the labels of the file"}))
    if state is not None and state.retire_plan:
        commit_retired_inventory(progress, load_inventory(progress), state.retire_plan)
    if not force_reingest:
        if clear_forced_record(progress, alias):
            log.info(json.dumps({"action": "forced_record_cleared", "alias": alias}))
    elif state is not None and state.staging == live and (
        state.forced
        # A key build that switched from the forced build before moving the record.
        or forced_record_names(read_forced_record(progress, alias), state.previous, res.gen_fp, res.corp_fp)
    ):
        assert live is not None
        write_forced_record(progress, alias, physical=live, gen_fp=res.gen_fp,
                            corpus_fp=res.corp_fp, build_id=state.build_id)
    elif state is None:
        # INGEST_REINGEST still set after the forced build of these inputs published:
        # re-certified, nothing embedded (resolve_publish_staging).
        log.info(json.dumps({"action": "reingest_already_published", "alias": alias, "physical": live}))
    if clear_publish_state(progress, alias):
        log.info(json.dumps({"action": "publish_state_superseded", "alias": alias}))
    log.info(
        json.dumps(
            {
                "action": "publish",
                "alias": settings.qdrant_collection,
                "physical": live,
                "result": "already_live",
                "docs": len(prewalked),
                # Only when not zero, so every other publish line is unchanged.
                **({"retired_returned": returned} if returned else {}),
            }
        )
    )
    return 0


def _build_and_cut_over(
    res: _Resolution,
    client: QdrantPoints,
    src: Path,
    progress: Path,
    workers: int | None,
    settings: Settings,
    tracer: trace.Tracer,
    root: trace.Span,
    *,
    vendor: str | None,
    product: str | None,
    version: str | None,
    force_reingest: bool,
    prewalked: list[tuple[str, str]],
    retire_docs: tuple[str, ...] | None,
    rules_v: str,
) -> int:
    """A distinct staging generation: bind and record the build, prepare
    and build staging, apply approved removals, verify, then cut the alias
    over and finish the retirement inventory."""
    live, state = res.live, res.state
    labels, retire_plan, gen_fp, corp_fp = res.labels, res.retire_plan, res.gen_fp, res.corp_fp
    staging, resumed, observed_aliases = res.staging, res.resumed, res.observed_aliases
    retired = frozenset(retire_plan)
    alias = settings.qdrant_collection
    staging_settings = StagingSettings(settings.model_copy(update={"qdrant_collection": staging}))

    # Distinct staging build: record it before any mutation so an
    # interrupted run resumes this same build (issue #405 R2) instead
    # of allocating another suffix — including a forced repair build,
    # whose distinct name keeps the serving generation immutable until
    # the verified cutover (issue #391 current packet). The state
    # reaching here always matches these inputs (resolve fails a
    # foreign record closed), so this write only creates or re-affirms
    # the record.
    build_id = state.build_id if state is not None else str(uuid.uuid4())
    candidate_binding = read_build_binding(client, completion_collection_name(staging_settings))
    sealed = candidate_binding is not None
    if not sealed and any(target in (staging, staging + "__completions")
                          for target in observed_aliases.values()):
        raise RuntimeError("candidate has aliases but lacks its build control; refusing mutation")
    if sealed:
        controls = completion_collection_name(staging_settings)
        with stage_timing.stage("seal_verify", collection=staging):
            if not (verify_publication_seal(client, controls, page_size=staging_settings.ingest_scan_page_size,
                                            readers=seal_readers(staging_settings))
                    and verify_build_catalog(client, controls, page_size=staging_settings.ingest_scan_page_size)):
                raise RuntimeError("unfinished old-format build: finish with its release or explicitly abandon")
        expected = BuildBinding(build_id, alias, staging, gen_fp, corp_fp)
        if candidate_binding != expected:
            raise RuntimeError("sealed candidate does not match its recorded build identity")
        try:
            if build_phase(candidate_binding, observed_aliases) != "sealed":
                raise ValueError("candidate was already published")
        except ValueError as exc:
            raise RuntimeError("candidate immutable aliases are inconsistent; refusing mutation") from exc
    if state is not None and state.previous != live:
        raise RuntimeError("live target no longer matches the recorded build predecessor")
    # Sticky (issue #1372): once any attempt of this build ran forced, every
    # retry is treated as forced for carry; a sidecar without the field
    # (older release) reads as forced.
    forced = force_reingest or (state is not None and state.forced)
    # Dense reuse (docs/ingest.md#dense-reuse, ADR-0023): a new build decides before its first
    # record, so a kill during the clone below keeps the verdict; a recorded build keeps its own.
    reuse_state = state.dense_reuse if state is not None else None
    wants_reuse = forced and settings.ingest_dense_reuse == "reuse"
    decision: dense_reuse.Decision | None = None
    counts_path = dense_reuse_counts_path(progress, alias)
    if state is None:
        counts_path.unlink(missing_ok=True)  # a new build counts only its own documents
        if not sealed and wants_reuse:
            # Its own stage (docs/ingest.md#stage-timing): it runs before the copy, and its sample
            # check waits on the embedding endpoint.
            with stage_timing.stage("dense_reuse"):
                with _sample_embedder(staging_settings) as embedder:
                    decision = dense_reuse.decide(client, staging_settings, embedder,
                                                  live=live, staging=staging, rules_v=rules_v)
                dense_reuse.log_start(decision, live=live)
            reuse_state = dense_reuse.STATE_ON if decision.reuses else dense_reuse.STATE_OFF

    # What this attempt does not replace stays as the recorded attempt left it, so a rerun
    # finishes an unproven server-side copy and restores deferred optimizers whatever the keys
    # say by then. A sealed candidate holds every served document: its uncopied mark is over.
    record = _BuildRecord(progress, replace(
        state if state is not None else BuildAttempt(
            alias=alias, staging=staging, gen_fp=gen_fp, corpus_fp=corp_fp, build_id=build_id, previous=live,
            forced=forced, retire_docs=None, retire_plan=None, dense_reuse=reuse_state,
            server_copy=False, uncopied=False, deferred_optimizers=None, unproven_carry=False,
        ),
        forced=forced, retire_docs=tuple(retire_docs or ()), retire_plan=retire_plan,
        uncopied=state is not None and state.uncopied and not sealed,
        unproven_carry=state is not None and state.unproven_carry,
    ))

    @cache
    def defer() -> None:
        """Once per run, when staging exists and before the run writes a point into it."""
        defer_optimizers(client, staging, record.state.deferred_optimizers,
                         lambda restores: record.write(deferred_optimizers=restores))

    def build_indexes() -> None:
        """Optimizers back on and every peer green; the record then drops the restore value."""
        restores = record.state.deferred_optimizers
        with (
            stage_timing.stage("index_build", collection=staging),
            _placement_clients(settings, client) as placement_map,
        ):
            restore_optimizers(
                client, placement_map or {settings.qdrant_url: client}, staging,
                restores if restores is not None else OPTIMIZERS_UNSET,
            )
        if restores is not None:
            record.write(deferred_optimizers=None)

    def mark_server_copy(started: bool) -> None:
        record.write(server_copy=started)

    def revoke_carries() -> None:
        """Every carried document is embedded by the next plan: its marker replaced the one the copy
        brought, so none is left to carry it by."""
        dropped = delete_carried_completions(client, staging_settings)
        if dropped:
            log.info(json.dumps({"action": "carry_revoked", "staging": staging, "markers": dropped}))
        if record.state.unproven_carry:
            record.write(unproven_carry=False)

    # Every bulk copy into this staging (the staging copy, its points-API fallbacks, the
    # finishing of an interrupted copy) runs the step before its first write; the build
    # itself runs it once its collections exist (_preflight). The server-side copy's recover
    # calls come before either, with the staging configured as it was created.
    before_writes = defer if settings.ingest_defer_optimizers and not sealed else None
    before_fill(staging, before_writes)
    record.write()
    if resumed:
        log.info(json.dumps({"action": "publish_resume", "alias": alias, "staging": staging}))
    # A forced build over a live generation of another fingerprint: whether live's points are
    # copied is decided once, when this run creates the staging (docs/ingest.md#rebuild-copy).
    rebuild = None
    if forced and not sealed and live is not None and (res.live_binding is None or res.live_binding.gen_fp != gen_fp):
        rebuild = RebuildCopy(client, staging_settings, live, rules_v,
                              on_skip=lambda: record.write(uncopied=True))
    with stage_timing.stage("copy", collection=staging) as copy_stage:
        server_cloned = server_copied = False
        if record.state.server_copy:
            # Before anything else touches staging, whatever the key says now and forced or not:
            # a replica the unproven copy left empty is Active, and no later gate reads per peer.
            if sealed:
                raise RuntimeError("candidate build state changed during preparation; refusing mutation")
            server_copied = server_copy.resume(client, settings, staging_settings, live, mark=mark_server_copy)
        elif settings.ingest_copy_server_side and not sealed and live is not None:
            server_cloned = server_copy.clone(client, settings, staging_settings, live, mark=mark_server_copy,
                                              needed=rebuild.needed if rebuild is not None else None,
                                              retires=bool(retire_plan))
        if settings.ingest_finish_interrupted_copy and resumed and not forced and not server_copied:
            # Only an unforced build's own recorded copy is finished in place: a forced build never
            # carries, and its staging may hold re-embedded points under live's ids.
            finish_interrupted_copy(client, settings, staging_settings, live)
        mode = ensure_staging(client, settings, staging_settings, live, rebuild=rebuild)
        if server_cloned:
            mode = "cloned"  # this run created staging and copied live into it; the call above added the controls
        copy_stage.count(mode=mode)
    if sealed != (mode == "sealed"):
        raise RuntimeError("candidate build state changed during preparation; refusing mutation")
    verified_state: dict[str, Any] = {}
    if not sealed:
        with stage_timing.stage("carry_seal", collection=staging) as carry_stage:
            if forced:
                # A forced build re-embeds what an earlier unforced attempt of
                # it carried (issue #1372): drop those markers before planning,
                # so no later attempt, forced or not, can skip over them.
                revoke_carries()
            if state is not None:  # a new build decided above, before its first record
                decision = _dense_reuse_attempt(
                    client, settings, staging_settings, record=record, wants_reuse=wants_reuse, live=live,
                    rules_v=rules_v, counts_path=counts_path,
                )
                reuse_state = record.state.dense_reuse
            reuse = None
            if reuse_state == dense_reuse.STATE_ON:
                assert live is not None
                reuse = DenseReuse(live, counts_path=counts_path, build_id=build_id, staging=staging,
                                   on_revoke=lambda: record.write(dense_reuse=dense_reuse.STATE_REVOKING))
            elif wants_reuse:
                # Fell back (logged once at the start): nothing taken, the summary line still counts.
                reuse = DenseReuse(live, counts_path=counts_path, build_id=build_id, staging=staging,
                                   on_revoke=lambda: None, takes=False)
            carry_from = _carry_ancestor(client, staging_settings, live=live, mode=mode, forced=forced)
            carry_stage.count(carry=carry_from is not None)
            if carry_from is not None:
                record.write(unproven_carry=True)  # before the first carried marker
        log.info(
            json.dumps(
                {
                    "action": "publish_stage",
                    "alias": settings.qdrant_collection,
                    "staging": staging,
                    "live": live,
                    "mode": mode,
                }
            )
        )
        rc = _run_impl(
            src,
            progress,
            workers,
            None,
            False,
            staging_settings,
            tracer,
            root,
            vendor=vendor,
            product=product,
            version=version,
            force_reingest=force_reingest,
            staging=_StagingBuild(
                staging=staging,
                live=live,
                prewalked=prewalked,
                pending_removals=retired,
                retire_plan=retire_plan,
                resume_verified=resumed and mode == "reused",
                carry_from=carry_from,
                before_writes=before_writes,
            ),
            verified_out=verified_state,
            reuse=reuse,
        )
        if rc != 0:
            return rc
        if retire_plan:
            # Explicit removals only (issue #405 R1): a missing file never
            # deletes. Applied after the build, before verification, so the
            # read-only audit certifies the exact candidate being published.
            verified_state.clear()
            with stage_timing.stage("retire", collection=staging):
                removed = apply_approved_removals(client, staging_settings, retire_plan)
            log.info(
                json.dumps(
                    {
                        "action": "publish_retire",
                        "alias": alias,
                        "staging": staging,
                        "removed": {doc: count for doc, count in sorted(removed.items())},
                    }
                )
            )
        # Fresh, carried and resumed documents alike, after the last document write and before
        # the seal: the one place a label other than the default is written.
        with stage_timing.stage("access_labels", collection=staging) as label_stage:
            label_stage.count(relabelled=access_labels.apply(client, staging, res.access))
        if record.state.deferred_optimizers is not None:
            # The build's writes are over. Whatever the key says now, a staging a run ever
            # turned off is restored and fully built on every peer before anything certifies it.
            build_indexes()
        # Before every check that reads the passages: one that was damaged in live would stop each
        # run at that check, short of the proof that takes it out of the build.
        with stage_timing.stage("seal", collection=staging):
            try:
                sealed_data = data_seal(
                    client, staging, build_id=build_id, alias=alias, physical=staging, gen_fp=gen_fp,
                    corpus_fp=corp_fp, page_size=staging_settings.ingest_scan_page_size,
                    readers=seal_readers(staging_settings), schema=staging_settings.ingest_seal_schema,
                    carried=_carried(client, live, staging_settings, res.access),
                )
            except NotProven:
                revoke_carries()
                raise NotProven(CARRY_NOT_PROVEN) from None
        if record.state.unproven_carry:
            record.write(unproven_carry=False)
    with stage_timing.stage("gates", collection=staging):
        dist_problems = verify_staging_distribution(client, staging_settings)
        if dist_problems:
            raise RuntimeError(
                f"staging {staging!r} fails distribution policy for "
                f"{len(dist_problems)} check(s) "
                f"(e.g. {dist_problems[0]!r}) — alias untouched, {live!r} still live "
                "(issue #360)."
            )
        with _placement_clients(settings, client) as placement_map:
            place_problems = (
                []
                if placement_map is None
                else verify_staging_placement(placement_map, staging_settings)
            )
        if place_problems:
            raise RuntimeError(
                f"staging {staging!r} fails ACTIVE-copy placement for "
                f"{len(place_problems)} check(s) "
                f"(e.g. {place_problems[0]!r}) — alias untouched, {live!r} still "
                "live (issue #360)."
            )
    with stage_timing.stage("verify", collection=staging, documents=len(prewalked)) as verify_stage:
        snap: VerificationSnapshot | None = verified_state.get("snapshot")
        # A snapshot the migration commit already read is reused: no second pass.
        verify_stage.count(reused=snap is not None)
        if snap is None:
            snap = prefetch_verification_state(
                client,
                staging_settings,
                include_catalog_fields=not sealed,
            )
        problems = verify_all_complete(
            client,
            staging_settings,
            prewalked,
            load_inventory(progress),
            rules_v,
            labels,
            retired,
            retire_plan,
            snapshot=snap,
        )
        if problems:
            raise RuntimeError(
                f"staging {staging!r} incomplete for {len(problems)} path(s) "
                f"(e.g. {problems[0]!r}) — alias untouched, {live!r} still live."
            )
    # Stale-candidate guard (issue #405 R2): the alias must still resolve to
    # the live generation observed before the build. A publisher that another
    # writer (different lock path or host) overtook refuses instead of
    # switching the alias back to its older candidate.
    live_now, _ = resolve_live_collection(client, settings)
    if live_now != live:
        raise RuntimeError(
            f"live target moved during publication ({live!r} -> {live_now!r}): "
            "another publisher cut over first — alias untouched, retry against "
            "the current live generation."
        )
    controls = completion_collection_name(staging_settings)
    if not sealed:
        # Source catalog (issue #827): built from the verified staging pair,
        # written before the receipt so the seal covers it, and read back.
        # Inherited ancestor entries are replaced, like the receipt below.
        with stage_timing.stage("catalog", collection=staging):
            catalog = build_source_catalog(
                client,
                staging,
                page_size=staging_settings.ingest_scan_page_size,
                snapshot=snap,
            )
            built = catalog_summary(catalog)
            try:
                catalog_dim = staging_settings.require_dense_dim()
            except RuntimeError:
                catalog_dim = 1
            write_source_catalog(
                client,
                staging,
                catalog,
                catalog_dim,
                page_size=staging_settings.ingest_scan_page_size,
                direct=staging_settings.ingest_direct_writes,
            )
            if (
                catalog_summary(
                    read_source_catalog(
                        client, controls, page_size=staging_settings.ingest_scan_page_size
                    )
                )
                != built
            ):
                raise RuntimeError(
                    f"staging {staging!r} source catalog did not read back — alias untouched, "
                    f"{live!r} still live."
                )
        with stage_timing.stage("receipt", collection=staging):
            # Remove only staging copies of the ancestor's publication receipt.
            # The new receipt seals this exact pair; retries verify it read-only.
            delete_publication_metadata(
                client,
                controls,
                ancestor_completions=live + "__completions" if live else None,
                page_size=staging_settings.ingest_scan_page_size,
            )
            written_seal = write_publication_metadata(
                client, controls, staging_settings,
                gen_fp=gen_fp, corpus_fp=corp_fp, build_id=build_id, logical_alias=alias,
                source_catalog=built,
                data=sealed_data,
                dense_reuse=_dense_reuse_receipt(
                    client, live=live, reuse_state=reuse_state, forced=forced, decision=decision,
                    totals=dense_reuse.build_totals(counts_path, build_id),
                ),
            )
            # Verify the persisted receipt under the same publish lock without
            # repeating the full-collection vector+payload seal scan (#1298).
            expected_binding = BuildBinding(build_id, alias, staging, gen_fp, corp_fp)
            if not verify_publication_receipt(
                client,
                controls,
                expected_seal=written_seal,
                expected_binding=expected_binding,
                expected_catalog=built,
            ):
                raise RuntimeError("new publication lacks its content seal")
        if record.state.uncopied:
            # Sealed: every served document was walked or retired, and nothing rewrites a sealed
            # candidate, so an earlier release may hold or switch it like one of its own.
            record.write(uncopied=False)
    elif not verify_build_catalog(
        client,
        controls,
        page_size=staging_settings.ingest_scan_page_size,
        control_records=snap.completions.raw_records,
    ):
        raise RuntimeError("new publication lacks its source catalog")
    try:
        candidate_info = client.get_collection(staging)
    except Exception:  # noqa: BLE001 - an unreadable description names no form and decides nothing here
        candidate_info = None
    candidate_form = dense_quantization_form_of(candidate_info)
    if optimizers_off_in(candidate_info):
        # No path of this release leaves a sealed candidate like this (the build above
        # restores before its gates); one found so is restored and built before it is held
        # or switched to, never refused and never served as it is.
        build_indexes()
    if sealed and access_labels.differ(client, staging, res.access):
        # Sealed before the labels file changed: it keeps its labels, and the next run builds the
        # new ones by clone and carry, as for a changed dense quantization key.
        log.warning(json.dumps({"action": "access_labels", "candidate": staging, "result": "outdated"}))
    if settings.ingest_hold_before_switch or (
        candidate_form is not None and candidate_form != settings.dense_quantization
    ):
        # A held candidate names its form; a recorded candidate the key no longer asks for
        # switches in the form it was created with, said here before the switch, and the next
        # run builds the selected form by clone and carry (docs/ingest.md, "What a publish run
        # builds").
        log.info(json.dumps({
            "action": "dense_quantization", "alias": alias, "candidate": staging,
            "form": candidate_form or "unknown", "selected": settings.dense_quantization,
        }))
    if settings.ingest_hold_before_switch:
        # Two-step publication: the sidecar and any approved removals stay recorded, so the
        # identical rerun without the hold resumes this sealed build (no parse, no embed),
        # verifies it again, snapshots the live generation and switches. Nothing that serves
        # was changed.
        log.info(json.dumps({"action": "publish_held", "alias": alias, "staging": staging, "live": live}))
        return 0
    if settings.ingest_swap_index_wait_s:
        # A bounded wait for index building (docs/ingest.md#swap-index-wait), never a refusal:
        # the switch below runs whatever the status says.
        with (
            stage_timing.stage("index_wait", collection=staging),
            _placement_clients(settings, client) as placement_map,
        ):
            ready, waited = wait_for_index_green(
                placement_map or {settings.qdrant_url: client}, staging, settings.ingest_swap_index_wait_s
            )
        log.info(json.dumps({
            "action": "swap_index_wait", "collection": staging, "ready": ready,
            "waited_s": round(waited, 1), "bound_s": settings.ingest_swap_index_wait_s,
        }))
    summary = swap_alias_to(client, settings, staging, live, build_id=build_id)
    summary["docs"] = str(len(prewalked))
    summary["staging_mode"] = mode
    # Said after the switch and before the sidecar goes, so a run that stops in between leaves
    # the saying to the run that finishes this publication (_recertify_live).
    returned = _say_returned(client, settings, progress, prewalked, published=staging,
                             previous=live, served=snap.completions)
    if returned:
        summary["retired_returned"] = str(returned)
    if retire_plan:
        commit_retired_inventory(progress, load_inventory(progress), retire_plan)
    if forced or res.forced_published:
        # Before the sidecar goes: a rerun with INGEST_REINGEST still set finds this build
        # serving and re-certifies it instead of re-embedding again. A key build carried from
        # the forced build moves the record with it: the re-embed asked for still serves.
        write_forced_record(progress, alias, physical=staging, gen_fp=gen_fp, corpus_fp=corp_fp,
                            build_id=build_id)
    elif clear_forced_record(progress, alias):
        log.info(json.dumps({"action": "forced_record_cleared", "alias": alias}))
    clear_publish_state(progress, alias)
    counts_path.unlink(missing_ok=True)
    log.info(json.dumps({
        "action": "dense_quantization", "alias": alias, "published": staging,
        "form": dense_quantization_form(client, staging) or "unknown",
        "selected": settings.dense_quantization,
    }))
    log.info(json.dumps({"action": "publish", **{k: str(v) for k, v in summary.items()}}))
    return 0


@dataclass
class _RunStats:
    """Parent-owned run accounting (issue #20 PR D). Only the parent mutates
    it, from planning skips and the parse/upsert result handlers; workers
    return records and never see it. Every failed document is counted once
    in `files_failed`, which also decides the exit code."""

    files_ok: int = 0
    files_failed: int = 0
    chunks_upserted: int = 0
    carried: int = 0  # issue #1372: walked documents carried, included in files_ok
    parse_seconds: float = 0.0
    upsert_seconds: float = 0.0
    pages: int = 0
    index_pages: int = 0  # pages left out as a book's index, in the documents parsed


def _finish_run(
    root: trace.Span,
    stats: _RunStats,
    settings: Settings,
    started: float,
    manifest_mode: str | None,
) -> int:
    """The one end-of-run path: root-span counters, the
    pending-migration note when failures blocked the commit, the summary,
    and the exit code."""
    root.set_attribute("ingest.files_ok", stats.files_ok)
    root.set_attribute("ingest.files_failed", stats.files_failed)
    root.set_attribute("ingest.chunks_upserted", stats.chunks_upserted)
    root.set_attribute("ingest.carried", stats.carried)
    root.set_attribute("ingest.pages", stats.pages)
    if stats.files_failed:
        root.set_status(Status(StatusCode.ERROR, "document failures"))
        if manifest_mode == STATE_PENDING:
            # Scope proof needs every walked document re-embedded; failures
            # leave the contract pending (never certified over partial work).
            log.warning(
                json.dumps(
                    {
                        "action": "representation",
                        "collection": settings.qdrant_collection,
                        "result": STATE_PENDING,
                        "note": "document failures blocked the commit; resume with --reingest",
                    }
                )
            )
    _log_summary(started, stats)
    return 1 if stats.files_failed else 0


def _log_summary(started: float, stats: _RunStats) -> None:
    """One 'done' summary per run: files ok / failed /
    chunks upserted / index pages left out / phase seconds / pages_per_s / elapsed_ms. Warning
    level when anything failed."""
    wall = time.monotonic() - started
    payload = {
        "action": "done",
        "files_ok": stats.files_ok,
        "files_failed": stats.files_failed,
        "chunks_upserted": stats.chunks_upserted,
        "carried": stats.carried,
        "index_pages_left_out": stats.index_pages,
        "parse_s": round(stats.parse_seconds, 1),
        "upsert_s": round(stats.upsert_seconds, 1),
        "pages_per_s": round(stats.pages / wall, 1) if wall > 0 and stats.pages else 0.0,
        "elapsed_ms": int(wall * 1000),
    }
    if stats.files_failed:
        log.warning(json.dumps(payload))
    else:
        log.info(json.dumps(payload))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PDF ingest into Qdrant")
    parser.add_argument("--src", required=True, type=Path, help="Corpus root (read-only)")
    parser.add_argument("--progress", required=True, type=Path, help="Inventory JSONL path")
    parser.add_argument("--workers", type=int, default=None, help="Default CPU-1")
    parser.add_argument("--limit", type=int, default=None, help="Process at most N PDFs")
    parser.add_argument("--vendor", default=None)
    parser.add_argument("--product", default=None)
    parser.add_argument("--version", default=None)
    parser.add_argument(
        "--reingest",
        action="store_true",
        help="Force a complete rebuild; an interrupted alias build resumes verified document checkpoints. "
        "Required after an extraction-rules change so payloads match the "
        "current rules.",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Parse + chunk only; no Qdrant, no embeddings"
    )
    parser.add_argument(
        "--retire-doc",
        action="append",
        default=None,
        help="Repeatable: retire DOCID (all revisions) or DOCID@SOURCEREV "
        "from the published set. Validated against the last approved "
        "inventory; publish mode only.",
    )
    parser.add_argument(
        "--authorize-from-catalog",
        action="store_true",
        help="With --retire-doc only: also approve revisions the live build "
        "published and committed (sealed source catalog plus verified marker "
        "and points) when the local inventory lost them.",
    )
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    configure_logging(args.log_level)
    _quiet_request_lines(logging.getLogger().level)
    if changed := limits.startup_line("ingest", os.environ):
        log.info(changed)
    return run(
        args.src,
        args.progress,
        args.workers or None,  # --workers 0 means "default", not "1 worker"
        args.limit,
        args.dry_run,
        vendor=args.vendor,
        product=args.product,
        version=args.version,
        force_reingest=args.reingest,
        retire_docs=tuple(args.retire_doc or ()),
        authorize_from_catalog=args.authorize_from_catalog,
    )


if __name__ == "__main__":
    sys.exit(main())
