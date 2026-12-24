"""What a run can already know before it embeds anything (docs/ingest.md#refused-before-embedding).

The checks at the end of a build stay the proof. This module asks the ones whose inputs exist at
the start, so that a run that could never be published stops before its first embedding request
and before its first write. Read-only, and one-sided: it refuses only what the end would refuse;
what it does not see, the end still does.

Not an extraction rule: nothing here changes what is stored, so it is outside `rules_version`."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from rosetta.config import Settings
from rosetta.ingest.completion import (
    RetirePlan,
    ancestor_holds_unwritten,
    completion_collection_for,
    revision_has_points,
)
from rosetta.ingest.inventory import COMPLETE_STATUSES, InventoryRecord
from rosetta.ingest.qdrant_io import scroll_all_points
from rosetta.ingest.representation import read_manifest_record
from rosetta.ports import QdrantReader

log = logging.getLogger("ingest")

REFUSED_CODE = "refused_before_embedding"
RUNBOOK = "docs/install_and_ops.md#refused-before-embedding"

NOT_IN_FOLDER = "not_in_folder"
OTHER_LABELS = "other_labels"
FILE_REFUSED = "file_refused"
SETTINGS_REFUSED = "settings"

# What INGEST_RETIRE_DOCS cannot carry in single quotes: the settings file, the ingest command and the chart
# refuse it, or a comma splits it (scripts/airgap/env_file.py, ingest.sh, the chart's schema).
_KEY_REFUSES = re.compile(r"""[\x00-\x1f\x7f'"\\*?,]|__[A-Z0-9_]+__""")


@dataclass(frozen=True)
class Reason:
    """One thing the end of the run would refuse: `names` says what (ids and paths only, never
    manual text) and `do` what the operator changes."""

    reason: str
    example: str
    names: Mapping[str, str]
    do: str
    check_folder: bool = False


class RefusedBeforeEmbedding(RuntimeError):
    """The run could never be published. Fixed text and stable code; each reason has its own log
    line. One line: the ingest command shows an operator the last line of the Job log."""

    code = REFUSED_CODE

    def __init__(self, reasons: list[Reason]) -> None:
        self.reasons = reasons
        served = sum(r.reason in (NOT_IN_FOLDER, OTHER_LABELS) for r in reasons)
        files = sum(r.reason == FILE_REFUSED for r in reasons)
        counted = [
            f"{count} {what}" for count, what in (
                (served, "served document(s) the folder does not hold as stored"),
                (files, "file(s) that cannot be ingested"),
                (len(reasons) - served - files, "setting(s) that do not fit"),
            ) if count
        ]
        check = "first check that the document folder is mounted and complete; " if any(
            r.check_folder for r in reasons) else ""
        super().__init__(
            f"{REFUSED_CODE}: this run could not be published, so nothing was embedded or written: {check}"
            f"{', '.join(counted)} (e.g. {reasons[0].example}). The lines above name each one and "
            f"what to do; see {RUNBOOK}"
        )


def refuse(reasons: list[Reason]) -> None:
    """One log line per reason, then the refusal; nothing when there is none."""
    if not reasons:
        return
    for reason in reasons:
        do = f"first check that the document folder is mounted and complete; then {reason.do}" if (
            reason.check_folder) else reason.do
        log.error(json.dumps({"action": REFUSED_CODE, "reason": reason.reason, **reason.names, "do": do}))
    raise RefusedBeforeEmbedding(reasons)


def _abandon_first(recorded: bool) -> str:
    return f". An unfinished build is recorded: abandon it first ({RUNBOOK})" if recorded else ""


def placement_settings(settings: Settings) -> list[Reason]:
    """The part of the replica placement gate (`publish.verify_staging_placement`) that settings
    alone decide. The cluster's state is not asked: it can change until the end."""
    policy = settings.collection_distribution_kwargs()
    if not policy:
        return []
    missing = sorted({"shard_number", "replication_factor", "write_consistency_factor"} - policy.keys())
    peers = max(1, len(settings.qdrant_peer_endpoints()))
    if missing:
        error = f"the collection distribution policy is incomplete: {', '.join(missing)} not set"
        do = "set the three values together (docs/deploy.md#collection-policy)"
    elif policy["replication_factor"] > peers:
        error = f"QDRANT_PEER_URLS names {peers} peer(s) and replication_factor is {policy['replication_factor']}"
        do = "name every Qdrant peer's direct REST URL in QDRANT_PEER_URLS (docs/deploy.md#collection-policy)"
    else:
        return []
    return [Reason(SETTINGS_REFUSED, "collection distribution policy", {"error": error}, do)]


def refused_file(path: str, relpath: str, error: Exception, *, fixed_text: bool, recorded: bool) -> Reason:
    """A walked file that its parse worker would refuse. `fixed_text`: the error is one of our own
    refusals, whose message holds no path and no manual text; of any other only the type is said."""
    names = {"path": path, "error_type": type(error).__name__}
    if fixed_text:
        names["error"] = str(error)
        do = "correct the file or the bound that the error names"
        last = _abandon_first(recorded)
    else:
        # A share can fail for a moment: the same run again needs no change, and keeps a recorded build.
        abandon = f"abandon the recorded unfinished build ({RUNBOOK}) and " if recorded else ""
        do = f"run the same ingest again first; if it names this file again, {abandon}replace the file"
        last = ""
    return Reason(
        # A name with a control or bidirectional character is shown escaped, never as it is.
        FILE_REFUSED, relpath if relpath.isprintable() else ascii(relpath), names,
        f"{do}, or take the file out of the folder (and retire its document if it is served)" + last,
    )


def many_missing(missing: int, served: int) -> bool:
    """More than half of the served documents, or ten: rather a folder that is not mounted than
    files somebody took out. Nobody should retire served documents for that."""
    return missing >= 10 or 2 * missing > served


def unreplaced_documents(
    client: QdrantReader,
    settings: Settings,
    *,
    live: str,
    staging: str,
    walked: list[tuple[str, str]],
    lineage: Mapping[str, frozenset[str]],
    inventory: Mapping[str, InventoryRecord],
    revision_of: Callable[[str, str], str | None],
    retire_plan: RetirePlan,
    rules_v: str,
    recorded: bool,
) -> list[Reason]:
    """The stored documents this run would leave behind, which the end refuses as a marker under
    another contract or as unmarked residue. Read from the completion markers, one per document:
    the staging's once it holds a contract of its own (a resumed build has already replaced some
    documents), else live's, which the build copies. A stored revision goes away when a walked
    path replaces it (`lineage`, the refresh's own rule), when a walked file reads as that same
    revision, or when the retirement plan deletes it. `revision_of` is asked only about a file
    with the bytes of a revision nothing else accounts for; None there means unknown, and is left
    to the end. A marker without points certifies nothing and does not count."""
    staged = recorded and read_manifest_record(client, completion_collection_for(staging)) is not None
    source = staging if staged else live
    control = completion_collection_for(source)
    if not client.collection_exists(control):
        return []
    path_of = {sha: path for path, sha in walked}
    gone = {rev for path, _ in walked for rev in lineage.get(path, ())}
    for entry in retire_plan.values():
        revs = entry.get("revs")
        if isinstance(revs, (set, frozenset)):
            gone |= {str(rev) for rev in revs}
    scoped = settings.model_copy(update={"qdrant_collection": source})
    stored_at = {rec.source_rev: path for path, rec in inventory.items() if rec.source_rev}
    approved = {(rec.doc_id, rec.source_rev) for rec in inventory.values() if rec.status in COMPLETE_STATUSES}
    served: set[tuple[str, str]] = set()
    left: dict[tuple[str, str], Reason] = {}
    for point in scroll_all_points(
        client, control, scroll_filter=None,
        with_payload=["doc_id", "source_rev", "sha256", "target_collection", "rules_v"],
        page_size=settings.ingest_scan_page_size,
    ):
        marker: dict[str, Any] = point.payload or {}
        doc_id, rev = str(marker.get("doc_id") or ""), str(marker.get("source_rev") or "")
        if not doc_id or not rev:
            continue
        served.add((doc_id, rev))
        if rev in gone or (doc_id, rev) in left:
            continue
        path = path_of.get(str(marker.get("sha256") or ""))
        now = revision_of(path, str(marker["sha256"])) if path is not None else None
        if path is not None and now in (None, rev):
            continue
        if not revision_has_points(client, scoped, doc_id, rev) and not (
            staged and marker.get("target_collection") == live and marker.get("rules_v") != rules_v
            and ancestor_holds_unwritten(client, scoped, live, doc_id, rev)
        ):
            continue
        left[doc_id, rev] = _unreplaced(
            doc_id, rev, path=path, now=now, stored_at=stored_at.get(rev),
            approved=(doc_id, rev) in approved, recorded=recorded,
        )
    many = many_missing(len(left), len(served))
    return [replace(left[key], check_folder=many) for key in sorted(left)]


def _retirement(doc_id: str, rev: str, *, approved: bool) -> str:
    """How to retire a stored revision, as a line the settings file takes as printed. A value the
    ingest command would refuse is never printed."""
    catalog = "" if approved else " and INGEST_AUTHORIZE_FROM_CATALOG=true"
    value = f"{doc_id}@{rev}"
    if "@" in doc_id or _KEY_REFUSES.search(doc_id):
        return ". INGEST_RETIRE_DOCS does not take this document id"
    if not _KEY_REFUSES.search(rev):
        if value.isascii():
            return f", or retire the stored one in this run: INGEST_RETIRE_DOCS='{value}'{catalog}"
        return (", or retire the stored one in this run: INGEST_RETIRE_DOCS='<document id>@<revision>'"
                f"{catalog}, both copied from Check S (docs/install_and_ops.md), because this log does not show "
                "every letter as it is")
    if not doc_id.isascii():
        return ". INGEST_RETIRE_DOCS does not take this revision"
    return (", or retire the whole document, because INGEST_RETIRE_DOCS does not take this revision: take every "
            f"file of the document out of the folder and set INGEST_RETIRE_DOCS='{doc_id}'{catalog} for this run; "
            "clear the key before a file of it goes back")


def _unreplaced(
    doc_id: str, rev: str, *, path: str | None, now: str | None, stored_at: str | None, approved: bool, recorded: bool
) -> Reason:
    names = {"doc_id": doc_id, "source_rev": rev}
    if stored_at is not None:
        names["stored_from"] = stored_at
    if path is None:
        back = "put the stored file back"
    else:
        names |= {"path": path, "source_rev_now": str(now)}
        back = "put the file back into its old folder (or give the old --vendor, --product and --version)"
    return Reason(
        reason=NOT_IN_FOLDER if path is None else OTHER_LABELS,
        example=doc_id,
        names=names,
        do=back + _retirement(doc_id, rev, approved=approved) + _abandon_first(recorded),
    )
