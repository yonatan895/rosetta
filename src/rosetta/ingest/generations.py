"""Retained publication generations: read-only `list` and snapshot-only `dispose-snapshots`
(never a collection or alias delete), and the same deletes as the last step of an ingest
(`drop_old_snapshots`); data disposal (`dispose`) and the removal of a build that was
never published (`dispose-unpublished`) are `rosetta.ingest.disposal`.
Snapshots are node-local (Qdrant v1.19.2): every direct peer is listed and a delete is proved by
re-listing its peer. Output never carries payloads, keys or upstream error text.
Owner contract: docs/ingest.md (Rollback / disposal)."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import IO, Any
from urllib.parse import urlsplit

from pydantic import ValidationError

from rosetta.config import Settings
from rosetta.ingest import stage_timing
from rosetta.ingest.build import (
    build_aliases,
    build_phase,
    canonical_build_id,
    decode_build_binding,
    is_build_alias,
)
from rosetta.ingest.completion import (
    CompletionRecord,
    acquire_publish_lock,
    completion_collection_for,
    legacy_publish_lock_path,
    publish_lock_path,
    release_run_lock,
)
from rosetta.ingest.generation_errors import (
    EXIT_OK,
    EXIT_REFUSED,
    EXIT_UNREADABLE,
    Refused,
    Unreadable,
)
from rosetta.ingest.placement import member_peer_ids
from rosetta.ingest.publish import (
    BuildAttempt,
    is_staging_name,
    read_publication_record,
    read_publish_state,
)
from rosetta.ingest.qdrant_io import (
    dense_quantization_form,
    resolve_live_collection,
    scroll_all_points,
)
from rosetta.ingest.retirement import InvalidTombstone, read_tombstone, tombstone_matches
from rosetta.ports import QdrantSnapshotAdmin, QdrantSnapshotReader
from rosetta.qdrant_clients import new_qdrant_client

# The ingest run's own logger, as stage_timing's.
log = logging.getLogger("ingest")

KEEP_FLOOR = 1
DEFAULT_KEEP = 1
_COMPLETIONS = "__completions"
_RECOVERY_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/#-]{0,127}")
_OPERATOR = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,63}")


def default_operator() -> str:
    """Who runs the disposal when `--operator` is not given: the login name
    from the environment, else the numeric uid (an OpenShift pod's arbitrary
    uid has no passwd entry, so no lookup that can fail is made)."""
    for name in ("USER", "LOGNAME"):
        value = os.environ.get(name, "")
        if _OPERATOR.fullmatch(value):
            return value
    return f"uid:{os.getuid()}"
# Qdrant v1.19.2 telemetry reports disk_usage_bytes 0 for populated segments.
DATA_SIZE_SOURCE = "not-reported"


@dataclass(frozen=True)
class Peer:
    index: int
    label: str
    client: QdrantSnapshotReader
    reachable: bool
    peer_id: int | None


@dataclass(frozen=True)
class PeerView:
    """Every direct peer the snapshot listing reads. `complete` holds only
    when each configured endpoint answered as a distinct member and together
    they are the whole cluster (or the server is a single node)."""

    peers: tuple[Peer, ...]
    complete: bool
    problem: str | None


@dataclass(frozen=True)
class SnapshotEntry:
    peer: int
    collection: str
    name: str
    size_bytes: int | None
    creation_time: str | None
    checksum: str | None

    def as_json(self, labels: dict[int, str]) -> dict[str, Any]:
        return {
            "peer": self.peer, "peer_endpoint": labels.get(self.peer), "collection": self.collection,
            "name": self.name, "size_bytes": self.size_bytes,
            "creation_time": self.creation_time, "checksum": self.checksum,
        }


@dataclass
class Generation:
    build_id: str
    physical: str
    control: str
    # live | retained | sealed | inconsistent | data-missing, or from the
    # retirement tombstone, which overrides the alias-derived phase:
    # retiring | retired | tombstone-invalid
    phase: str
    live: bool
    build_schema: int | None
    finished_at: float | None
    points: int | None
    control_points: int
    aliases: tuple[str, ...]
    foreign_aliases: tuple[str, ...]
    sidecar_role: str | None = None
    snapshots: list[SnapshotEntry] = field(default_factory=list)
    control_snapshots: list[SnapshotEntry] = field(default_factory=list)
    rank: int | None = None
    reasons: list[str] = field(default_factory=list)
    sealed: bool = False
    data_present: bool = True
    tombstone: dict[str, Any] | None = None
    # The data collection's dense quantization as the server reports it; None: unknown.
    dense_quantization: str | None = None
    # The receipt's dense reuse record (docs/ingest.md#dense-reuse); None: the build took no
    # stored vector, and the listing then has no such key.
    dense_reuse: dict[str, Any] | None = None

    @property
    def snapshot_bytes(self) -> int:
        return sum(s.size_bytes or 0 for s in self.snapshots)

    @property
    def control_snapshot_bytes(self) -> int:
        return sum(s.size_bytes or 0 for s in self.control_snapshots)

    @property
    def disposable(self) -> bool:
        return not self.reasons


@dataclass(frozen=True)
class Unmanaged:
    collection: str
    reason: str
    points: int | None
    # A build of this alias that no run published: its name, no receipt and no alias on it.
    unpublished: bool = False


@dataclass
class Registry:
    alias: str
    live: str | None
    live_resolved: bool
    generations: list[Generation]
    unmanaged: list[Unmanaged]
    peers: PeerView
    sidecar_state: str  # absent | present | unreadable | not-read
    sidecar: BuildAttempt | None
    unreadable_listings: set[int] = field(default_factory=set)

    @property
    def snapshots_complete(self) -> bool:
        return self.peers.complete and not self.unreadable_listings


# --- peers -------------------------------------------------------------------


def endpoint_label(url: str) -> str:
    """host:port of a peer endpoint for output. Credentials, a query or a
    fragment in a configured URL are refused, never printed."""
    parts = urlsplit(url)
    if parts.username or parts.password or parts.query or parts.fragment or not parts.hostname:
        raise Refused("E_PEER_URL: a configured Qdrant endpoint is not a plain http(s) URL")
    port = parts.port or (443 if parts.scheme == "https" else 6333)
    return f"{parts.hostname}:{port}"


def _status(client: QdrantSnapshotReader) -> tuple[bool, int | None, tuple[int, ...]]:
    status = client.cluster_status()
    enabled = getattr(status, "status", None) == "enabled"
    return enabled, getattr(status, "peer_id", None), member_peer_ids(status)


def read_peer_view(
    settings: Settings,
    entry: QdrantSnapshotReader,
    connect: Callable[[str], QdrantSnapshotReader],
) -> PeerView:
    """Direct peers to list snapshots on, from `QDRANT_PEER_URLS`. Without them only a single-node
    server (or one-member cluster) is complete: through a Service each call lands on some peer."""
    try:
        enabled, _own, members = _status(entry)
    except Exception:  # noqa: BLE001 - reported with fixed text
        raise Unreadable("E_QDRANT_UNREADABLE: the cluster status could not be read") from None
    endpoints = settings.qdrant_peer_endpoints()
    if not endpoints:
        peer = Peer(0, endpoint_label(settings.qdrant_url), entry, True, None)
        if not enabled or len(members) <= 1:
            return PeerView((peer,), True, None)
        return PeerView((peer,), False, "PEERS_NOT_CONFIGURED")
    peers: list[Peer] = []
    problem: str | None = None
    for index, url in enumerate(endpoints):
        label = endpoint_label(url)
        client = connect(url)
        try:
            peer_enabled, peer_id, _ = _status(client)
        except Exception:  # noqa: BLE001 - an unreachable peer is reported, not raised
            peers.append(Peer(index, label, client, False, None))
            problem = problem or "PEER_UNREACHABLE"
            continue
        peers.append(Peer(index, label, client, True, peer_id if peer_enabled else None))
    if problem is None:
        if not enabled:
            if len(peers) != 1:
                problem = "PEERS_MISMATCH"
        else:
            ids = [p.peer_id for p in peers]
            if None in ids or len(set(ids)) != len(ids) or set(ids) != set(members):
                problem = "PEERS_MISMATCH"
    return PeerView(tuple(peers), problem is None, problem)


# --- registry ----------------------------------------------------------------


def read_sidecar(progress: Path | None, alias: str) -> tuple[str, BuildAttempt | None]:
    if progress is None:
        return "not-read", None
    try:
        state = read_publish_state(progress, alias)
    except RuntimeError:
        return "unreadable", None
    return ("absent", None) if state is None else ("present", state)


def _marker_summary(client: QdrantSnapshotReader, control: str, page_size: int) -> tuple[float | None, int]:
    """Newest completion-marker `finished_at` in a control collection and its point count; only
    payloads that validate as completion markers carry a time."""
    records = scroll_all_points(client, control, scroll_filter=None, with_payload=True, page_size=page_size)
    newest: float | None = None
    for record in records:
        try:
            marker = CompletionRecord.model_validate(record.payload or {})
        except ValidationError, ValueError:
            continue
        if newest is None or marker.finished_at > newest:
            newest = marker.finished_at
    return newest, len(records)


def _points(client: QdrantSnapshotReader, name: str) -> int | None:
    try:
        return client.get_collection(name).points_count
    except Exception:  # noqa: BLE001 - a count is display only
        return None


def _snapshots(registry: Registry, collection: str) -> list[SnapshotEntry]:
    entries: list[SnapshotEntry] = []
    for peer in registry.peers.peers:
        if not peer.reachable:
            registry.unreadable_listings.add(peer.index)
            continue
        try:
            listed = peer.client.list_snapshots(collection)
        except Exception:  # noqa: BLE001 - an unreadable listing blocks disposal
            registry.unreadable_listings.add(peer.index)
            continue
        for item in listed:
            entries.append(SnapshotEntry(
                peer=peer.index, collection=collection, name=item.name,
                size_bytes=item.size, creation_time=item.creation_time, checksum=item.checksum,
            ))
    return sorted(entries, key=lambda s: (s.peer, s.creation_time or "", s.name))


def read_registry(
    entry: QdrantSnapshotReader,
    settings: Settings,
    peers: PeerView,
    sidecar_state: str,
    sidecar: BuildAttempt | None,
) -> Registry:
    """Every publication generation of the configured logical alias, read
    through the entry endpoint; snapshots through each direct peer."""
    alias = settings.qdrant_collection
    aliases = {d.alias_name: d.collection_name for d in entry.get_aliases().aliases}
    live, legacy = resolve_live_collection(entry, settings)
    names = {c.name for c in entry.get_collections().collections}
    registry = Registry(alias, live, live is not None and not legacy, [], [], peers, sidecar_state, sidecar)
    controls: set[str] = set()
    for name, target in aliases.items():
        if name.startswith(alias + "__build_") and is_build_alias(name) and name.endswith(_COMPLETIONS):
            controls.add(target)
    controls |= {n for n in names if n.startswith(alias + "__") and n.endswith(_COMPLETIONS)}
    if registry.live_resolved and live is not None:
        controls.add(completion_collection_for(live))
    managed: set[str] = set()

    def unpublished(physical: str) -> bool:
        return is_staging_name(alias, physical) and not {physical, physical + _COMPLETIONS} & set(aliases.values())

    for control in sorted(controls):
        physical = control.removesuffix(_COMPLETIONS)
        if control not in names:
            registry.unmanaged.append(Unmanaged(physical, "NO_CONTROL", _points(entry, physical)))
            managed.add(physical)
            continue
        try:
            payload = read_publication_record(entry, control)
        except RuntimeError:
            reason = "INVALID_RECEIPT"
            payload = None
        else:
            reason = "NO_RECEIPT"
        binding = decode_build_binding(payload, control) if payload is not None else None
        if binding is None or binding.alias != alias:
            reason = reason if binding is None else "OTHER_ALIAS"
            managed |= {physical, control}
            registry.unmanaged.append(Unmanaged(physical, reason, _points(entry, physical),
                                                reason == "NO_RECEIPT" and unpublished(physical)))
            continue
        try:
            phase = build_phase(binding, aliases)
        except ValueError:
            phase = "inconsistent"
        is_live = registry.live_resolved and live == physical
        if phase == "published":
            phase = "live"
        if physical not in names:
            phase = "data-missing"
        # A tombstone overrides the alias-derived phase: both immutable aliases still resolve
        # between the tombstone write and the alias delete.
        tombstone: dict[str, Any] | None = None
        try:
            tombstone = read_tombstone(entry, control)
        except InvalidTombstone:
            phase = "tombstone-invalid"
        if tombstone is not None:
            if tombstone_matches(tombstone, binding):
                phase = build_phase(binding, aliases, tombstone_state=tombstone["state"])
            else:
                phase, tombstone = "tombstone-invalid", None
        own = set(build_aliases(alias, binding.build_id))
        targeting = tuple(sorted(n for n, t in aliases.items() if t in (physical, control)))
        foreign = tuple(n for n in targeting if n not in own and not (n == alias and is_live))
        finished_at, control_points = _marker_summary(entry, control, settings.ingest_scan_page_size)
        generation = Generation(
            build_id=binding.build_id, physical=physical, control=control, phase=phase,
            live=is_live, build_schema=payload.get("build_schema") if payload else None,
            finished_at=finished_at,
            points=_points(entry, physical) if physical in names else None,
            control_points=control_points, aliases=targeting, foreign_aliases=foreign,
            sealed=payload is not None and "content_seal" in payload, tombstone=tombstone,
            data_present=physical in names,
            dense_quantization=dense_quantization_form(entry, physical) if physical in names else None,
            dense_reuse=payload.get("dense_reuse") if payload and isinstance(payload.get("dense_reuse"), dict) else None,
        )
        if physical in names:
            generation.snapshots = _snapshots(registry, physical)
        generation.control_snapshots = _snapshots(registry, control)
        if sidecar is not None:
            if sidecar.staging == physical:
                generation.sidecar_role = "staging"
            elif sidecar.previous == physical:
                generation.sidecar_role = "previous"
        registry.generations.append(generation)
        managed |= {physical, control}
    for name in sorted(names - managed):
        if name == alias or name.startswith(alias + "_"):
            registry.unmanaged.append(Unmanaged(name, "NO_BUILD_BINDING", _points(entry, name), unpublished(name)))
    return registry


def assess(registry: Registry, keep: int) -> None:
    """Rank retained generations newest first and set each generation's
    refusal reasons. Keep-N is a guard, never a selector."""
    retained = [g for g in registry.generations if g.phase == "retained"]
    ordered = sorted((g for g in retained if g.finished_at is not None),
                     key=lambda g: g.finished_at or 0.0, reverse=True)
    for rank, generation in enumerate(ordered, start=1):
        generation.rank = rank
    kept = {id(g) for g in ordered[:keep]}
    unordered = {id(g) for g in retained if g.finished_at is None}
    if ordered and len(ordered) > keep:
        boundary = ordered[keep - 1].finished_at
        unordered |= {id(g) for g in ordered[keep:] if g.finished_at == boundary}
    for g in registry.generations:
        reasons: list[str] = []
        if g.live:
            reasons.append("LIVE")
        elif g.phase != "retained":
            reasons.append("NOT_RETAINED")
        if not registry.live_resolved:
            reasons.append("LIVE_UNRESOLVED")
        if g.foreign_aliases:
            reasons.append("FOREIGN_ALIAS")
        if registry.sidecar_state == "not-read":
            reasons.append("SIDECAR_NOT_READ")
        elif registry.sidecar_state == "unreadable":
            reasons.append("SIDECAR_UNREADABLE")
        elif g.sidecar_role == "staging":
            reasons.append("SIDECAR_STAGING")
        elif g.sidecar_role == "previous":
            reasons.append("SIDECAR_PREVIOUS")
        if id(g) in kept:
            reasons.append("KEEP_N")
        if id(g) in unordered:
            reasons.append("UNORDERED")
        if not registry.snapshots_complete:
            reasons.append("PEERS_INCOMPLETE")
        g.reasons = reasons


# --- output ------------------------------------------------------------------


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def generation_json(g: Generation, labels: dict[int, str]) -> dict[str, Any]:
    return {
        "build_id": g.build_id, "physical": g.physical, "control": g.control, "phase": g.phase,
        "live": g.live, "build_schema": g.build_schema, "finished_at": _iso(g.finished_at),
        "rank": g.rank, "points": g.points, "control_points": g.control_points,
        "aliases": list(g.aliases), "sidecar": g.sidecar_role,
        "snapshots": [s.as_json(labels) for s in g.snapshots],
        "control_snapshots": [s.as_json(labels) for s in g.control_snapshots],
        "size": {
            "data_bytes": None, "data_source": DATA_SIZE_SOURCE,
            "snapshot_bytes": g.snapshot_bytes,
            "control_snapshot_bytes": g.control_snapshot_bytes,
        },
        "disposable": g.disposable, "reasons": list(g.reasons),
        "dense_quantization": g.dense_quantization,
        "tombstone": None if g.tombstone is None else {
            key: g.tombstone[key] for key in ("state", "created_at", "retired_at", "plan_digest",
                                              "recovery_ref", "operator", "readers_stopped_at")
        },
        **({"dense_reuse": g.dense_reuse} if g.dense_reuse is not None else {}),
    }


def _labels(registry: Registry) -> dict[int, str]:
    return {p.index: p.label for p in registry.peers.peers}


def summary_json(registry: Registry, keep: int) -> dict[str, Any]:
    return {
        "alias": registry.alias, "live": registry.live if registry.live_resolved else None,
        "peers": [{"peer": p.index, "endpoint": p.label, "reachable": p.reachable}
                  for p in registry.peers.peers],
        "peers_complete": registry.snapshots_complete,
        "peers_problem": registry.peers.problem or ("LISTING_UNREADABLE" if registry.unreadable_listings else None),
        "sidecar": registry.sidecar_state, "keep": keep,
        "snapshot_bytes": sum(g.snapshot_bytes for g in registry.generations),
        "control_snapshots": sum(len(g.control_snapshots) for g in registry.generations),
        "control_snapshot_bytes": sum(g.control_snapshot_bytes for g in registry.generations),
        "data_size": "Qdrant does not report collection disk bytes; snapshot sizes are exact",
        "view": "point-in-time; dispose-snapshots --execute recomputes under the publish lock",
    }


def emit_listing(registry: Registry, keep: int, fmt: str, out: Callable[[str], None]) -> None:
    labels = _labels(registry)
    order = sorted(registry.generations, key=lambda g: (not g.live, g.phase != "retained",
                                                         g.rank or 10**9, g.physical))
    if fmt == "json":
        for g in order:
            out(json.dumps({"generation": generation_json(g, labels)}, sort_keys=True))
        out(json.dumps({"not_managed": [{"collection": u.collection, "reason": u.reason, "points": u.points}
                                        for u in registry.unmanaged]}, sort_keys=True))
        out(json.dumps({"summary": summary_json(registry, keep)}, sort_keys=True))
        return
    summary = summary_json(registry, keep)
    peers = ", ".join(f"{p['peer']}={p['endpoint']}{'' if p['reachable'] else ' (unreachable)'}"
                      for p in summary["peers"])
    out(f"GENERATIONS alias {registry.alias}; live {summary['live']}; keep {keep}; "
        f"sidecar {registry.sidecar_state}; peers {peers}; "
        f"snapshot view {'complete' if registry.snapshots_complete else 'INCOMPLETE (' + str(summary['peers_problem']) + ')'}")

    def unpublished(physical: str) -> str:
        """What becomes of a build no run published, by whether the publish state records it."""
        if registry.sidecar_state not in ("absent", "present"):
            return "never published"
        if registry.sidecar is not None and registry.sidecar.staging == physical:
            return "never published; the publish state records it: the next ingest finishes it"
        return "never published and not recorded: dispose-unpublished removes it"

    for g in order:
        verdict = "disposable" if g.disposable else "protected " + ",".join(g.reasons)
        if g.phase == "sealed" and not g.aliases:
            verdict += f" ({unpublished(g.physical)})"
        out(f"{g.phase.upper()} build {g.build_id} physical {g.physical} finished {_iso(g.finished_at)} "
            f"rank {g.rank} points {g.points} control_points {g.control_points} "
            f"snapshots {len(g.snapshots)} ({g.snapshot_bytes} bytes) control snapshots "
            f"{len(g.control_snapshots)} ({g.control_snapshot_bytes} bytes, retained) "
            f"data bytes not reported; {verdict}")
        out(f"  DENSE_QUANTIZATION {g.dense_quantization or 'unknown'}")
        if g.tombstone is not None:
            out(f"  TOMBSTONE {g.tombstone['state']} created {g.tombstone['created_at']} "
                f"retired {g.tombstone['retired_at']} plan {g.tombstone['plan_digest']}")
        for s in g.snapshots:
            out(f"  SNAPSHOT peer {s.peer} ({labels.get(s.peer)}) {s.collection} {s.name} "
                f"{s.size_bytes} bytes created {s.creation_time}")
        for s in g.control_snapshots:
            out(f"  CONTROL_SNAPSHOT peer {s.peer} ({labels.get(s.peer)}) {s.collection} {s.name} "
                f"{s.size_bytes} bytes created {s.creation_time}; retained (control collection, never disposed)")
    for u in registry.unmanaged:
        fate = unpublished(u.collection) if u.unpublished else "never disposed by this tool"
        out(f"NOT_MANAGED {u.collection} {u.reason} points {u.points} ({fate})")
    out(f"TOTAL data snapshot bytes of listed generations: {summary['snapshot_bytes']}; control snapshots "
        f"retained: {summary['control_snapshots']} ({summary['control_snapshot_bytes']} bytes), never disposed "
        "by this tool. Collection disk bytes are not reported by Qdrant. Point-in-time view.")


# --- snapshot-only disposal --------------------------------------------------


def disposal_record_path(progress: Path, alias: str) -> Path:
    """Append-only audit record beside the publish lock. Audit only: a rerun
    converges by recomputing the plan and re-listing, never from this file."""
    lock = publish_lock_path(progress, alias)
    stem = lock.name.removeprefix("publish-").removesuffix(".lock")
    return lock.with_name(f"snapshot-disposal-{stem}.jsonl")


def _record(path: Path, event: dict[str, Any]) -> None:
    line = json.dumps({"at": _iso(datetime.now(UTC).timestamp()), **event}, sort_keys=True)
    try:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except OSError:
        raise Unreadable("E_STATE_IO: the audit record beside the publish lock could not be "
                         "written; nothing more deleted") from None


def _listed(peer: Peer, collection: str) -> list[Any]:
    try:
        return list(peer.client.list_snapshots(collection))
    except Exception:  # noqa: BLE001 - fixed text
        raise Unreadable(f"E_PEER_UNREADABLE: peer {peer.index} ({peer.label}) snapshot listing of "
                         f"{collection} could not be read; rerun when every peer answers") from None


def _listed_names(peer: Peer, collection: str) -> set[str]:
    return {s.name for s in _listed(peer, collection)}


def _recheck(entry: QdrantSnapshotReader, alias: str, g: Generation) -> None:
    """Immediately before a delete: the build is still retained under its own
    immutable aliases and nothing else names its collections."""
    try:
        aliases = {d.alias_name: d.collection_name for d in entry.get_aliases().aliases}
    except Exception:  # noqa: BLE001 - fixed text
        raise Unreadable("E_QDRANT_UNREADABLE: aliases could not be re-read; nothing more deleted") from None
    data_alias, control_alias = build_aliases(alias, g.build_id)
    targeting = {n for n, t in aliases.items() if t in (g.physical, g.control)}
    if (aliases.get(data_alias) != g.physical or aliases.get(control_alias) != g.control
            or aliases.get(alias) == g.physical or targeting - {data_alias, control_alias}):
        raise Refused(f"E_CHANGED: build {g.build_id} is no longer a retained generation with only its own "
                      "aliases; nothing more deleted, list again")


def delete_snapshot_on_peer(peer: Peer, collection: str, name: str) -> None:
    """Delete one snapshot through the peer that stores it. The outcome is
    decided by listing that peer again: a 404 also means 'not on this peer'
    or 'no such collection', so the status alone proves nothing."""
    admin = peer.client
    if not isinstance(admin, QdrantSnapshotAdmin):
        raise Refused("E_NO_WRITER: this client cannot delete snapshots")
    with suppress(Exception):
        admin.delete_snapshot(collection, name, wait=True)
    if name in _listed_names(peer, collection):
        raise Unreadable(f"E_SNAPSHOT_NOT_DELETED: {name} is still listed on peer {peer.index} "
                         f"({peer.label}); a delete needs the writer key; rerun to retry")


def require_bound_inventory(progress: Path, alias: str) -> None:
    """Refuse unless `progress` is a regular file with the alias's publish lock (current or legacy
    name) beside it: the lock and sidecar are used beside it, so a copy or symlink protects nothing.
    Checked before the lock is taken, because taking it creates the file."""
    refusal = Refused(f"E_PROGRESS_UNBOUND: no publish lock of {alias} exists beside --progress, or it is "
                      "not a regular file given by its own path: this is not the inventory the alias was "
                      "published from; nothing read, nothing changed")
    try:
        if progress.is_symlink() or not progress.is_file():
            raise refusal
        locks = [publish_lock_path(progress, alias), legacy_publish_lock_path(progress, alias)]
        if not any(lock is not None and lock.is_file() and not lock.is_symlink() for lock in locks):
            raise refusal
    except (OSError, RuntimeError):
        raise refusal from None


@contextmanager
def _publish_lock(progress: Path, alias: str) -> Iterator[None]:
    try:
        handle: IO[Any] = acquire_publish_lock(progress, alias)
    except RuntimeError:
        raise Refused(f"E_LOCK_REFUSED: the publish lock for {alias} was not taken: an ingest or "
                      "disposal holds it, or a legacy publish state must be resolved first; "
                      "nothing deleted") from None
    except OSError:
        raise Refused("E_STATE_IO: the publish lock beside the ingest inventory could not be "
                      "opened; nothing deleted") from None
    try:
        yield
    finally:
        release_run_lock(handle)


def _targets(registry: Registry, build_ids: Sequence[str]) -> list[Generation]:
    by_id: dict[str, list[Generation]] = {}
    for g in registry.generations:
        by_id.setdefault(g.build_id, []).append(g)
    chosen: list[Generation] = []
    refusals: list[str] = []
    for build_id in build_ids:
        found = by_id.get(build_id, [])
        if len(found) != 1:
            raise Refused(f"E_UNKNOWN_BUILD: build {build_id} is not exactly one publication generation "
                          f"of {registry.alias}; nothing deleted")
        if found[0].reasons:
            refusals.append(f"{build_id} ({','.join(found[0].reasons)})")
        chosen.append(found[0])
    if refusals:
        raise Refused("E_NOT_DISPOSABLE: " + "; ".join(refusals) + "; nothing deleted")
    return chosen


def _delete_listed(
    entry: QdrantSnapshotReader,
    registry: Registry,
    targets: Sequence[Generation],
    progress: Path,
    plan: dict[str, Any],
    gone: Callable[[SnapshotEntry], None],
) -> dict[str, int]:
    """Delete the data snapshots that the peers listed for `targets`, each through the peer that stores
    it, and tell `gone`. The caller holds the publish lock. Stopped anywhere, it leaves only files
    that the next run lists again."""
    record = disposal_record_path(progress, registry.alias)
    peers = {p.index: p for p in registry.peers.peers}
    labels = _labels(registry)
    _record(record, {
        "event": "planned", "alias": registry.alias, **plan,
        "builds": [{"build_id": g.build_id, "physical": g.physical,
                    "snapshots": [s.as_json(labels) for s in g.snapshots],
                    "retained_control_snapshots": [s.as_json(labels) for s in g.control_snapshots]}
                   for g in targets],
    })
    deleted = deleted_bytes = 0
    for g in targets:
        for s in g.snapshots:
            _recheck(entry, registry.alias, g)
            _record(record, {"event": "deleting", "build_id": g.build_id, "peer": s.peer,
                             "collection": s.collection, "snapshot": s.name})
            delete_snapshot_on_peer(peers[s.peer], s.collection, s.name)
            deleted += 1
            deleted_bytes += s.size_bytes or 0
            _record(record, {"event": "deleted", "build_id": g.build_id, "peer": s.peer,
                             "collection": s.collection, "snapshot": s.name, "size_bytes": s.size_bytes})
            gone(s)
    # What remains is read again from every peer: nothing is claimed from the plan.
    kept_count = kept_bytes = 0
    for g in targets:
        for peer in registry.peers.peers:
            left = _listed_names(peer, g.physical)
            if left:
                raise Refused(f"E_NOT_CONVERGED: peer {peer.index} ({peer.label}) still lists "
                              f"{len(left)} snapshot(s) of {g.physical}; list again and rerun")
            control = _listed(peer, g.control)
            kept_count += len(control)
            kept_bytes += sum(s.size or 0 for s in control)
    done = {"deleted": deleted, "deleted_bytes": deleted_bytes, "data_snapshots_remaining": 0,
            "control_snapshots_remaining": kept_count, "control_snapshot_bytes_remaining": kept_bytes}
    _record(record, {"event": "done", **done})
    return done


def dispose_snapshots(
    entry: QdrantSnapshotReader,
    settings: Settings,
    connect: Callable[[str], QdrantSnapshotReader],
    *,
    progress: Path,
    build_ids: Sequence[str],
    keep: int,
    execute: bool,
    recovery_ref: str | None,
    out: Callable[[str], None],
    operator: str | None = None,
) -> None:
    alias = settings.qdrant_collection
    require_bound_inventory(progress, alias)
    with ExitStack() as stack:
        if execute:
            stack.enter_context(_publish_lock(progress, alias))
        sidecar_state, sidecar = read_sidecar(progress, alias)
        registry = read_registry(entry, settings, read_peer_view(settings, entry, connect),
                                 sidecar_state, sidecar)
        assess(registry, keep)
        targets = _targets(registry, build_ids)
        labels = _labels(registry)
        # Control snapshots belong to the kept control collection: retained, never planned.
        for g in targets:
            out(f"PLAN build {g.build_id} physical {g.physical} finished {_iso(g.finished_at)} "
                f"rank {g.rank}: delete {len(g.snapshots)} data snapshot(s), {g.snapshot_bytes} bytes; "
                f"retain {len(g.control_snapshots)} control snapshot(s) of {g.control}, "
                f"{g.control_snapshot_bytes} bytes; collections and aliases are kept")
            for s in g.snapshots:
                out(f"  DELETE peer {s.peer} ({labels.get(s.peer)}) {s.collection} {s.name} "
                    f"{s.size_bytes} bytes created {s.creation_time}")
            for s in g.control_snapshots:
                out(f"  RETAIN peer {s.peer} ({labels.get(s.peer)}) {s.collection} {s.name} "
                    f"{s.size_bytes} bytes created {s.creation_time} (control collection, never disposed)")
        out(f"PLAN total {sum(len(g.snapshots) for g in targets)} data snapshot(s), "
            f"{sum(g.snapshot_bytes for g in targets)} bytes to delete; "
            f"{sum(len(g.control_snapshots) for g in targets)} control snapshot(s), "
            f"{sum(g.control_snapshot_bytes for g in targets)} bytes, retained; keep {keep}")
        if not execute:
            out("DRY RUN: nothing deleted. Rerun with --execute (optionally --recovery-ref <ticket>) to "
                "delete exactly the data snapshots each peer lists then.")
            return
        plan: dict[str, Any] = {"keep": keep, "operator": operator or default_operator()}
        if recovery_ref is not None:
            plan["recovery_ref"] = recovery_ref
        done = _delete_listed(
            entry, registry, targets, progress, plan,
            lambda s: out(f"DELETED peer {s.peer} ({labels.get(s.peer)}) {s.collection} {s.name}"))
        out(f"DONE deleted {done['deleted']} data snapshot(s), {done['deleted_bytes']} bytes; verified on all "
            f"{len(registry.peers.peers)} peer(s): 0 data snapshots of the named builds remain; "
            f"{done['control_snapshots_remaining']} control snapshot(s), "
            f"{done['control_snapshot_bytes_remaining']} bytes, of the named builds remain "
            "(control collections are never disposed). "
            f"Record: {disposal_record_path(progress, alias).name} beside the publish lock")


# --- the last step of an ingest ----------------------------------------------

ALIAS_WAIT_S = 30.0
_LOOK_TIMEOUT_S = 5  # one look must not outlast the wait when a pod is silent


def _not_everywhere(
    settings: Settings, connect: Callable[[str], QdrantSnapshotReader], serving: str
) -> str | None:
    """Why the switch to `serving` is not proven on every pod, or None. Each pod is asked itself:
    an alias change reaches the pods one after the other."""
    view = read_peer_view(settings, connect(settings.qdrant_url), connect)
    for peer in view.peers:
        try:
            aliases = peer.client.get_aliases().aliases if peer.reachable else None
        except Exception:  # noqa: BLE001 - fixed text
            aliases = None
        if aliases is None:
            return f"peer {peer.index} ({peer.label}) does not answer"
        if (settings.qdrant_collection, serving) not in {(d.alias_name, d.collection_name) for d in aliases}:
            return f"peer {peer.index} ({peer.label}) does not name the new index"
    return None if view.complete else "QDRANT_PEER_URLS does not name every member of the cluster once"


def _drop_when_everywhere(
    settings: Settings, progress: Path, serving: str, gone: Callable[[SnapshotEntry, str], None]
) -> list[dict[str, Any]]:
    """The cleaning itself; returns the older indexes whose snapshots it leaves, with the reasons."""
    alias = settings.qdrant_collection
    deadline = time.monotonic() + ALIAS_WAIT_S
    with _closing(lambda url: _client(url, settings, _LOOK_TIMEOUT_S)) as connect:
        while why := _not_everywhere(settings, connect, serving):
            if time.monotonic() >= deadline:
                raise Refused(f"E_NOT_EVERYWHERE: {why}; nothing deleted")
            time.sleep(1)
    with _closing(lambda url: _client(url, settings)) as connect:
        entry = connect(settings.qdrant_url)
        registry = read_registry(entry, settings, read_peer_view(settings, entry, connect),
                                 *read_sidecar(progress, alias))
        labels = _labels(registry)
        if registry.live != serving:
            raise Refused("E_CHANGED: the alias no longer names the new index; nothing deleted")
        if not registry.snapshots_complete:
            unread = ", ".join(f"peer {i} ({labels[i]})" for i in sorted(registry.unreadable_listings))
            raise Unreadable(f"E_PEER_UNREADABLE: {unread or registry.peers.problem}: the snapshots could not "
                             "be listed; nothing deleted")
        assess(registry, KEEP_FLOOR)
        targets, kept = [], []
        for g in registry.generations:
            # The command's guard of the newest ones is not the ingest's: the index is the way back.
            reasons = [r for r in g.reasons if r not in ("KEEP_N", "UNORDERED")]
            if g.snapshots and not reasons:
                targets.append(g)
            elif g.snapshots and not g.live:
                kept.append({"collection": g.physical, "snapshots": len(g.snapshots), "reasons": reasons})
        if targets:
            _delete_listed(entry, registry, targets, progress, {"keep": 0, "operator": "ingest"},
                           lambda s: gone(s, labels[s.peer]))
    return kept


def drop_old_snapshots(settings: Settings, *, progress: Path, serving: str) -> None:
    """INGEST_DROP_OLD_SNAPSHOTS, the last step of a publish run, under its publish lock: once every pod
    names `serving`, delete the data snapshots of every older published index. The switch has
    happened, so nothing here fails the run: the last line says what is left and why, and the next
    run starts again from what the pods list."""
    deleted: list[int] = []

    def gone(s: SnapshotEntry, peer: str) -> None:
        deleted.append(s.size_bytes or 0)
        log.info(json.dumps({"action": "old_snapshot_deleted", "peer": peer, "collection": s.collection,
                             "snapshot": s.name, "size_bytes": s.size_bytes}))

    end: dict[str, Any] = {"result": "done"}
    with stage_timing.stage("old_snapshots"):
        try:
            if kept := _drop_when_everywhere(settings, progress, serving, gone):
                end["kept"] = kept
        except (Refused, Unreadable) as exc:
            end = {"result": "stopped", "reason": str(exc)}
        except Exception as exc:  # noqa: BLE001 - never echo upstream text
            end = {"result": "stopped", "reason": f"E_QDRANT_UNREADABLE: {type(exc).__name__}; nothing more deleted"}
    end |= {"deleted": len(deleted), "deleted_bytes": sum(deleted)}
    (log.info if end["result"] == "done" and "kept" not in end else log.warning)(
        json.dumps({"action": "old_snapshots", **end}))


# --- entry -------------------------------------------------------------------


def _client(url: str, settings: Settings, timeout: int | None = None) -> QdrantSnapshotAdmin:
    return new_qdrant_client(settings, url=url, timeout=timeout or settings.qdrant_ingest_timeout_s)


@contextmanager
def _closing(
    connect: Callable[[str], QdrantSnapshotReader],
) -> Iterator[Callable[[str], QdrantSnapshotReader]]:
    """`connect` with one client per URL, all closed at the end."""
    made: list[Any] = []

    @cache
    def tracked(url: str) -> QdrantSnapshotReader:
        made.append(connect(url))
        return made[-1]

    try:
        yield tracked
    finally:
        for client in made:
            getattr(client, "close", lambda: None)()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m rosetta.ingest.generations",
        description="List retained publication generations; delete snapshots of named retained builds.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--keep", type=int, default=DEFAULT_KEEP,
                        help="Newest retained generations whose snapshots are protected (>= 1).")
    listing = sub.add_parser("list", parents=[common], help="Read-only, lock-free listing.")
    listing.add_argument("--format", choices=("text", "json"), default="text")
    listing.add_argument("--progress", type=Path, default=None,
                         help="Ingest inventory path; its directory holds the publish sidecar.")
    dispose = sub.add_parser("dispose-snapshots", parents=[common],
                             help="Delete snapshots of named retained builds (dry run by default).")
    dispose.add_argument("--progress", type=Path, required=True)
    dispose.add_argument("--build-id", action="append", required=True, dest="build_ids")
    dispose.add_argument("--allow-below-keep", action="store_true",
                         help="Lower the keep guard to the floor of 1 for this run.")
    dispose.add_argument("--execute", action="store_true")
    dispose.add_argument("--recovery-ref", default=None,
                         help="Optional ticket or decision id recorded in the audit record with --execute.")
    dispose.add_argument("--operator", default=None,
                         help="Who runs it, for the audit record (default: the login name, else the uid).")
    data = sub.add_parser("dispose", parents=[common],
                          help="Dispose of one superseded build's data (dry run by default; "
                               "--execute needs every reader stopped and deletes data for good).")
    data.add_argument("--progress", type=Path, required=True)
    data.add_argument("--build-id", action="append", required=True, dest="build_ids",
                      help="Exactly one full build UUID per run.")
    data.add_argument("--allow-below-keep", action="store_true",
                      help="Lower the keep guard to the floor of 1 for this run.")
    data.add_argument("--execute", action="store_true")
    data.add_argument("--plan-digest", default=None,
                      help="The digest the dry run printed; required with --execute.")
    data.add_argument("--readers-stopped", default=None,
                      help="UTC time (YYYY-MM-DDTHH:MM:SSZ) at which every reader was confirmed stopped; "
                           "required with --execute and recorded in the tombstone.")
    data.add_argument("--recovery-ref", default=None,
                      help="Ticket or decision id that says how the deleted data could be recovered; "
                           "required with --execute and recorded in the tombstone.")
    data.add_argument("--operator", default=None)
    never = sub.add_parser("dispose-unpublished",
                           help="Remove one build that was never published: its publish state, collections and "
                                "snapshots (dry run by default).")
    never.set_defaults(keep=DEFAULT_KEEP, build_ids=[])
    never.add_argument("--progress", type=Path, required=True)
    never.add_argument("--collection", required=True, help="The build's data collection, as the listing prints it.")
    never.add_argument("--execute", action="store_true")
    never.add_argument("--plan-digest", default=None,
                       help="The digest the dry run printed; required with --execute.")
    never.add_argument("--recovery-ref", default=None,
                       help="Optional ticket or decision id recorded in the audit record with --execute.")
    never.add_argument("--operator", default=None)
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    connect: Callable[[str], QdrantSnapshotReader] | None = None,
    out: Callable[[str], None] = print,
) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "dispose" and args.execute:
            # Before the settings, any connection and the lock.
            from rosetta.ingest.disposal import require_reader_awareness, require_recovery_ref

            require_reader_awareness()
            require_recovery_ref(args.recovery_ref)
        if args.keep < KEEP_FLOOR:
            raise Refused(f"E_KEEP_FLOOR: --keep must be at least {KEEP_FLOOR}; keeping 0 is not supported")
        if settings is None:
            try:
                settings = Settings()
            except Exception:  # noqa: BLE001 - configuration text may carry values
                raise Refused("E_CONFIG: the Qdrant settings in the environment are invalid") from None
        if args.progress is not None and not args.progress.is_file():
            raise Refused("E_PROGRESS: --progress must name the ingest inventory file that exists; "
                          "its directory holds the publish lock and sidecar")
        with _closing(connect or (lambda url: _client(url, settings))) as tracked:
            entry = tracked(settings.qdrant_url)
            if args.command == "list":
                sidecar_state, sidecar = read_sidecar(args.progress, settings.qdrant_collection)
                registry = read_registry(entry, settings, read_peer_view(settings, entry, tracked),
                                         sidecar_state, sidecar)
                assess(registry, args.keep)
                emit_listing(registry, args.keep, args.format, out)
                return EXIT_OK
            build_ids: list[str] = []
            if args.command == "dispose" and len(args.build_ids) != 1:
                raise Refused("E_BUILD_ID: a data disposal takes exactly one --build-id per run")
            for value in args.build_ids:
                try:
                    canonical = canonical_build_id(value)
                except (TypeError, ValueError):
                    raise Refused("E_BUILD_ID: --build-id takes a full canonical build UUID") from None
                if canonical in build_ids:
                    raise Refused(f"E_BUILD_ID: build {canonical} is named twice")
                build_ids.append(canonical)
            if args.recovery_ref is not None and not _RECOVERY_REF.fullmatch(args.recovery_ref):
                raise Refused("E_RECOVERY_REF: --recovery-ref takes a ticket or decision id "
                              "([A-Za-z0-9._:/#-], at most 128 characters)")
            if args.operator is not None and not _OPERATOR.fullmatch(args.operator):
                raise Refused("E_OPERATOR: --operator takes a login name ([A-Za-z0-9._@-], at most 64 characters)")
            if args.command == "dispose-unpublished":
                from rosetta.ingest.disposal import dispose_unpublished, parse_dispose_inputs

                digest, _ = parse_dispose_inputs(False, args.plan_digest, None)
                dispose_unpublished(entry, settings, tracked, progress=args.progress, collection=args.collection,
                                    execute=args.execute, plan_digest=digest, recovery_ref=args.recovery_ref,
                                    operator=args.operator, out=out)
                return EXIT_OK
            keep = KEEP_FLOOR if args.allow_below_keep else args.keep
            if args.command == "dispose":
                from rosetta.ingest.disposal import dispose_data, parse_dispose_inputs

                digest, stopped = parse_dispose_inputs(args.execute, args.plan_digest, args.readers_stopped)
                dispose_data(entry, settings, tracked, progress=args.progress, build_id=build_ids[0],
                             keep=keep, below_keep=args.allow_below_keep, execute=args.execute,
                             plan_digest=digest, readers_stopped=stopped,
                             recovery_ref=args.recovery_ref, operator=args.operator, out=out)
                return EXIT_OK
            dispose_snapshots(entry, settings, tracked, progress=args.progress, build_ids=build_ids,
                              keep=keep, execute=args.execute, recovery_ref=args.recovery_ref, out=out,
                              operator=args.operator)
            return EXIT_OK
    except Refused as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except Unreadable as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return EXIT_UNREADABLE
    except Exception as exc:  # noqa: BLE001 - never echo upstream text
        print(f"FAIL: E_QDRANT_UNREADABLE: Qdrant could not be read ({type(exc).__name__}); "
              "nothing more deleted", file=sys.stderr)
        return EXIT_UNREADABLE


if __name__ == "__main__":
    # Run the importable module's entry, not this `__main__` copy: every
    # class and function then exists once, whoever imports the module by name.
    from rosetta.ingest.generations import main as _entry

    sys.exit(_entry())
