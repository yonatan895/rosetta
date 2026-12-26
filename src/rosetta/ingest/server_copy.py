"""Server-side copy of the serving generation into a new staging generation (site key
INGEST_COPY_SERVER_SIDE, off by default; docs/ingest.md#server-side-copy).

Each Qdrant peer recovers each of its staging shards from a stream of the live shard
(`PUT /collections/<staging>/shards/<n>/snapshots/recover`, priority `no_sync`), so no
point passes through the ingest process. All peers take a shard from one and the same peer
(`_stream`), so the new replicas are equal even where live's differ. Only the layout this was
proven on is copied this way: two or more direct peer endpoints over plain HTTP, a healthy
cluster of exactly those peers, at least as many shards as peers, every peer holding an Active
replica of every shard of live and of the staging the product's own create calls made, a staging
configured exactly as live, and peers that have shown that they can fetch a shard from each
other (`NO_CHECKSUM`: requests that change nothing, before the mark). Anything else, and a run
that retires documents (copied files keep deleted text), is copied through the points API as
before, with one `server_copy` line naming the reason.

A recover call can leave a replica Active and empty (the Job or a peer killed part way), and
replica states and the entry URL do not show it. So nothing here trusts them: the copy is
proven per peer (every replica Active, every local shard count equal to live's on that peer,
the id set read through every peer equal to live's) before staging is used. The publish
state file carries a mark from just before the first recover call until that proof. A run
that finds the mark sends every recover call again before anything else: the server runs
the recover calls of one replica in arrival order, so an answered call proves that every
earlier call for that replica, also one a dead run left queued, has finished. After
`ROUNDS` attempts the run fails with `FAILED`, the mark and staging left as they are.
Nothing here deletes a collection."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import urlsplit

from qdrant_client import QdrantClient, models
from qdrant_client.http.exceptions import UnexpectedResponse

from rosetta.config import Settings
from rosetta.ingest import stage_timing
from rosetta.ingest.placement import evaluate_cluster
from rosetta.ports import QdrantPeer, QdrantPoints, QdrantReader, QdrantShardRecovery
from rosetta.qdrant_clients import new_qdrant_client

log = logging.getLogger("ingest")

# The run's error when the copy cannot be completed and proven; fixed text, no upstream detail.
FAILED = "the server-side staging copy could not be completed; nothing was deleted: run the ingest again"
# Attempts of one run: each sends the recover calls still unanswered or unproven, then proves.
ROUNDS = 3
ROUND_PAUSE_S = 5.0
# One recover call restores a whole shard before it answers. Its client waits the longer of
# the ingest Qdrant timeout and one hour; a call that outlives it is sent again in a later
# round, where the server runs it after the first one has finished.
RECOVER_TIMEOUT_S = 3600
# No snapshot has this checksum: a peer asked to recover with it fetches the stream, compares, and
# refuses before it touches its replica.
NO_CHECKSUM = "0" * 64

_ACTIVE = "ACTIVE"
Pair = tuple[str, int]  # (direct peer endpoint, shard id)


@dataclass(frozen=True)
class Peer:
    """One direct peer endpoint: `reads` with the ingest timeout, `recovers` with the long one."""

    endpoint: str
    reads: QdrantPeer
    recovers: QdrantShardRecovery


@dataclass(frozen=True)
class _View:
    """One peer's own account of one collection."""

    peer_id: int
    shard_count: int
    local: dict[int, tuple[str, int | None]]  # shard id -> (state, points on this peer)
    remote: tuple[tuple[int, int, str], ...]  # (shard id, peer id, state)
    transfers: int


@contextmanager
def peer_clients(settings: Settings) -> Iterator[list[Peer]]:
    """Two clients for every endpoint in QDRANT_PEER_URLS, closed on exit; no request."""
    built: list[QdrantClient] = []

    def build(endpoint: str, timeout: int) -> QdrantClient:
        client = new_qdrant_client(settings, url=endpoint, timeout=timeout)
        built.append(client)
        return client

    try:
        yield [
            Peer(endpoint, build(endpoint, settings.qdrant_ingest_timeout_s),
                 build(endpoint, max(settings.qdrant_ingest_timeout_s, RECOVER_TIMEOUT_S)))
            for endpoint in settings.qdrant_peer_endpoints()
        ]
    finally:
        for client in built:
            client.close()


def _view(peer: Peer, collection: str) -> _View:
    info = peer.reads.collection_cluster_info(collection)
    return _View(
        peer_id=info.peer_id,
        shard_count=info.shard_count,
        local={s.shard_id: (_state(s.state), s.points_count) for s in info.local_shards},
        remote=tuple((s.shard_id, s.peer_id, _state(s.state)) for s in info.remote_shards),
        transfers=len(info.shard_transfers),
    )


def _state(state: object) -> str:
    return str(getattr(state, "name", state)).upper()


def _whole(view: _View, members: frozenset[int]) -> bool:
    """This peer holds an Active replica of every shard and knows an Active one on every
    other member and nowhere else, with no transfer running."""
    others = members - {view.peer_id}
    return (
        view.shard_count >= 1
        and view.peer_id in members
        and set(view.local) == set(range(view.shard_count))
        and all(state == _ACTIVE for state, _ in view.local.values())
        and not view.transfers
        and all(state == _ACTIVE for _, _, state in view.remote)
        and all({peer for shard, peer, _ in view.remote if shard == n} == others
                for n in range(view.shard_count))
        and len(view.remote) == len(others) * view.shard_count
    )


def _members(peers: list[Peer]) -> frozenset[int] | None:
    """The peer ids of a healthy cluster made of exactly the listed endpoints, else None."""
    from rosetta.ingest.publish import _placement_peer_view

    if not peers:
        return None
    views = tuple(_placement_peer_view(peer.endpoint, peer.reads) for peer in peers)
    cluster = evaluate_cluster(expected_peers=len(peers), views=views)
    return frozenset(cluster.member_ids) if cluster.state == "healthy" else None


def _stream(peers: list[Peer], collection: str, shard: int) -> str:
    """Where every peer fetches this shard: one peer's replica, another peer's for the next shard."""
    source = peers[shard % len(peers)].endpoint.rstrip("/")
    return f"{source}/collections/{collection}/shards/{shard}/snapshot"


def _shards_when_whole(peers: list[Peer], collection: str, members: frozenset[int] | None) -> int | None:
    """The shard count when every listed peer holds the whole collection (`_whole`) among
    `members`, with as many points in each shard as the others; None otherwise, without
    members, or when a peer does not answer."""
    if members is None:
        return None
    try:
        views = [_view(peer, collection) for peer in peers]
    except Exception:  # noqa: BLE001 - an unreadable peer is a layout this was not proven on
        return None
    if not all(_whole(view, members) and view.local == views[0].local for view in views):
        return None
    return views[0].shard_count


def _unproven_layout(peers: list[Peer], live: str) -> tuple[str | None, int]:
    """(why live's layout is not one the copy was proven on, live's shard count): the reason
    is None when it is such a layout, and the count is 0 otherwise. Reads only; no read at
    all for fewer than two endpoints or one that is not plain HTTP."""
    if len(peers) < 2:
        return "peers", 0
    if any(urlsplit(peer.endpoint).scheme != "http" for peer in peers):
        return "scheme", 0
    members = _members(peers)
    if members is None:
        return "cluster", 0
    shards = _shards_when_whole(peers, live, members)
    return (None, shards) if shards is not None else ("layout", 0)


def _staging_differs(client: QdrantReader, peers: list[Peer], live: str, staging: str) -> str | None:
    """Why the staging just created cannot take live's shards as they are (None when it can)."""
    src, dst = client.get_collection(live), client.get_collection(staging)

    def indexes(info: models.CollectionInfo) -> dict[str, tuple[object, object]]:
        return {field: (index.data_type, index.params) for field, index in (info.payload_schema or {}).items()}

    if src.config != dst.config or indexes(src) != indexes(dst):
        return "config"
    members = _members(peers)
    shards = _shards_when_whole(peers, staging, members)
    return None if shards is not None and shards == _shards_when_whole(peers, live, members) else "layout"


def _fallback(reason: str, live: str, staging: str) -> None:
    log.info(json.dumps({"action": "server_copy", "result": "fallback", "reason": reason,
                         "staging": staging, "live": live}))
    stage_timing.count(server_copy_fallbacks=1)


def _recover_peer(
    peers: list[Peer], peer: Peer, live: str, staging: str, shards: list[int], api_key: str | None,
    checksum: str | None,
) -> set[Pair]:
    """One peer's recover calls, one shard after another; the pairs answered as they should be:
    with success or, when `checksum` is `NO_CHECKSUM`, with the refusal for it. It stops at the
    first other answer: the rest wait for the next round."""
    answered: set[Pair] = set()
    for shard in shards:
        source = _stream(peers, live, shard)
        answer: object
        try:
            # A question waits one ingest timeout; a copy, which restores a whole shard, the long one.
            answer = (peer.recovers if checksum is None else peer.reads).recover_shard_snapshot(
                staging, shard, source, api_key=api_key, checksum=checksum,
                priority=models.SnapshotPriority.NO_SYNC, wait=True)
            good = answer is True and checksum is None
        except UnexpectedResponse as exc:
            answer = exc.status_code
            good = checksum is not None and answer == 400 and b"checksum mismatch" in exc.content
        except Exception as exc:  # noqa: BLE001 - unanswered; type only, never its text
            answer, good = type(exc).__name__, False
        if not good:
            log.info(json.dumps({"action": "server_copy", "result": "call_failed", "peer": peer.endpoint,
                                 "source": source, "answer": answer}))
            break
        answered.add((peer.endpoint, shard))
    return answered


def _recover(
    peers: list[Peer], live: str, staging: str, pending: set[Pair], api_key: str | None,
    checksum: str | None = None,
) -> set[Pair]:
    """The pending recover calls, the peers side by side; the pairs answered as they should be
    (`_recover_peer`). A peer streams one shard to one asker at a time (the server locks it), so
    each peer begins at another source, and at no step do two of them ask for the same shard."""
    work = []
    for at, peer in enumerate(peers):
        turns = sorted(((shard + at) % len(peers), shard) for endpoint, shard in pending if endpoint == peer.endpoint)
        if turns:
            work.append((peer, [shard for _, shard in turns]))
    with ThreadPoolExecutor(max_workers=len(work)) as pool:
        futures = [pool.submit(_recover_peer, peers, peer, live, staging, shards, api_key, checksum)
                   for peer, shards in work]
        return set().union(*(future.result() for future in futures))


def _unproven(
    client: QdrantReader, settings: Settings, peers: list[Peer], live: str, staging: str, shards: int,
    want: set[str],
) -> set[Pair]:
    """The (peer, shard) pairs whose staging replica is not shown equal to live's on that
    peer: not Active, a different local point count, a replica where none belongs, or (every
    pair of the peer) an id set read through it that is not live's. An unreadable peer
    proves nothing: all its pairs."""
    from rosetta.ingest.qdrant_io import _point_ids

    members = _members(peers)
    every = {(peer.endpoint, shard) for peer in peers for shard in range(shards)}
    if members is None:
        return every
    unproven: set[Pair] = set()
    for peer in peers:
        mine = {(peer.endpoint, shard) for shard in range(shards)}
        try:
            src, dst = _view(peer, live), _view(peer, staging)
            if not (_whole(src, members) and dst.shard_count == shards == src.shard_count
                    and set(dst.local) == set(range(shards)) and dst.peer_id in members
                    and {peer_id for _, peer_id, _ in dst.remote} == members - {dst.peer_id}
                    and len(dst.remote) == (len(members) - 1) * shards
                    and all(state == _ACTIVE for _, _, state in dst.remote) and not dst.transfers):
                unproven |= mine
                continue
            differing = {(peer.endpoint, shard) for shard in range(shards)
                         if dst.local[shard][0] != _ACTIVE or dst.local[shard][1] is None
                         or dst.local[shard][1] != src.local[shard][1]}
            if not differing:
                with stage_timing.timed("readback_seconds"):
                    if _point_ids(peer.reads, settings, staging) != want:
                        differing = mine
            unproven |= differing
        except Exception as exc:  # noqa: BLE001 - an unreadable peer proves nothing
            log.info(json.dumps({"action": "server_copy", "result": "proof_unreadable", "peer": peer.endpoint,
                                 "error": type(exc).__name__}))
            unproven |= mine
    return unproven


def _copy(
    client: QdrantReader, settings: Settings, peers: list[Peer], live: str, staging: str,
    mark: Callable[[bool], None], *, resumed: bool,
) -> None:
    """Mark, recover every (peer, shard), prove, unmark; `ROUNDS` attempts, then `FAILED`
    with the mark and staging as they are. A resumed copy sends every call again, whatever
    the replicas show (the module docstring says why)."""
    from rosetta.ingest.qdrant_io import _point_ids

    mark(True)
    started = time.monotonic()
    pending: set[Pair] | None = None
    want: set[str] | None = None
    calls = 0
    reason = "layout"
    for attempt in range(ROUNDS):
        if attempt:
            time.sleep(ROUND_PAUSE_S)
        unproven_layout, shards = _unproven_layout(peers, live)
        if unproven_layout is not None:
            reason = "layout"
            continue
        if pending is None:
            pending = {(peer.endpoint, shard) for peer in peers for shard in range(shards)}
        answered = _recover(peers, live, staging, pending, settings.qdrant_api_key)
        calls += len(answered)
        pending -= answered
        if pending:
            reason = "recover"
            continue
        try:
            if want is None:
                with stage_timing.timed("readback_seconds"):
                    want = _point_ids(client, settings, live)
            pending = _unproven(client, settings, peers, live, staging, shards, want)
        except Exception:  # noqa: BLE001 - live's ids unreadable: nothing proven this round
            pending = {(peer.endpoint, shard) for peer in peers for shard in range(shards)}
        if not pending:
            mark(False)
            stage_timing.count(points=len(want or ()), server_copy_calls=calls,
                               recover_seconds=time.monotonic() - started)
            log.info(json.dumps({"action": "server_copy", "result": "copied", "staging": staging, "live": live,
                                 "peers": len(peers), "shards": shards, "calls": calls, "resumed": resumed}))
            return
        reason = "proof"
    stage_timing.count(server_copy_calls=calls)
    log.info(json.dumps({"action": "server_copy", "result": "failed", "reason": reason, "staging": staging,
                         "live": live, "resumed": resumed}))
    raise RuntimeError(FAILED) from None


def clone(
    client: QdrantPoints, settings: Settings, staging_settings: Settings, live: str,
    *, mark: Callable[[bool], None], needed: Callable[[], bool] | None = None, retires: bool = False,
) -> bool:
    """With the key on, the data copy `publish.ensure_staging` would make for a staging that
    does not exist yet: staging created by `qdrant_io.create_copy_target`, then filled by the
    peers and proven, or by the points API when the run `retires` documents or a precondition
    asked before the first recover call fails (one `fallback` line, `server_copy_fallbacks` in
    the open stage). False, after one existence read, when staging already exists: the caller's
    ordinary path decides; also False, with nothing created, when `needed`
    (publish.RebuildCopy.needed, asked after that read) says this build copies no point of live.
    `mark(True)` precedes the first recover call and `mark(False)` follows the proof."""
    from rosetta.ingest.qdrant_io import clone_collection, create_copy_target, fill_copy_target

    staging = staging_settings.qdrant_collection
    if client.collection_exists(staging):
        return False
    if needed is not None and not needed():
        return False
    stage_timing.count(server_copy_fallbacks=0)
    with peer_clients(settings) as peers:
        reason, shards = ("retires", 0) if retires else _unproven_layout(peers, live)
        if reason is None and shards < len(peers):
            reason = "layout"  # some peers would wait for the same shard (`_recover`): no faster
        if reason is None:
            create_copy_target(client, settings, live, staging, quantization=settings.dense_quantization)
            reason = _staging_differs(client, peers, live, staging)
            # One shard of every source, taken from the still empty staging: nothing is changed, and
            # no backup or copy that streams a serving shard holds the answer up.
            asked = {(peer.endpoint, shard) for peer in peers for shard in range(len(peers))}
            if reason is None and _recover(peers, staging, staging, asked, settings.qdrant_api_key, NO_CHECKSUM) != asked:
                reason = "fetch"
            if reason is None:
                _copy(client, settings, peers, live, staging, mark, resumed=False)
            else:
                _fallback(reason, live, staging)
                fill_copy_target(client, settings, live, staging, streams=settings.ingest_copy_streams)
            return True
    _fallback(reason, live, staging)
    clone_collection(client, settings, live, staging, quantization=settings.dense_quantization,
                     streams=settings.ingest_copy_streams)
    return True


def resume(
    client: QdrantPoints, settings: Settings, staging_settings: Settings, live: str | None,
    *, mark: Callable[[bool], None],
) -> bool:
    """For a run that finds the mark, whatever the key says now: send every recover call
    again and prove the copy before anything else touches staging (True), or fail the run
    with `FAILED`. False, the mark cleared, when the marked staging no longer exists: there
    is nothing to finish and the caller's ordinary path builds it."""
    staging = staging_settings.qdrant_collection
    if live is None:
        raise RuntimeError(FAILED)
    if not client.collection_exists(staging):
        mark(False)
        log.info(json.dumps({"action": "server_copy", "result": "absent", "staging": staging, "live": live}))
        return False
    with peer_clients(settings) as peers:
        _copy(client, settings, peers, live, staging, mark, resumed=True)
    return True
