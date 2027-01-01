"""The one way to the stored passages (ADR-0037): what a scope gets, what is refused, and who may go past it."""

import ast
import random
from inspect import isawaitable
from itertools import chain, combinations
from pathlib import Path

import pytest
from qdrant_client import AsyncQdrantClient, models

from rosetta.ingest import access_labels
from rosetta.ingest.catalog import CATALOG_RECORD_TYPE
from rosetta.retrieve.index_door import ACCESS_LABEL, IndexDoor, Scope

ROOT = Path(__file__).resolve().parents[1]
LABELS = ("everyone", "team-a", "team-b")
ROUNDS = 400


def _dense(rnd):
    return [rnd.uniform(-1, 1) for _ in range(4)]


def _words(rnd):
    return models.SparseVector(indices=sorted(rnd.sample(range(6), 3)), values=[rnd.uniform(0.1, 1) for _ in range(3)])


def _points(rnd):
    """Every fourth passage has no label."""
    return [models.PointStruct(
        id=n, vector={"dense": _dense(rnd), "bm25": _words(rnd)},
        payload={"product": rnd.choice("xyz"), "page": rnd.randrange(9),
                 **({ACCESS_LABEL: LABELS[n % 4]} if n % 4 < 3 else {})}) for n in range(1, 61)]


def _condition(rnd, deep):
    made = rnd.randrange(5 if deep else 4)
    if made == 0:
        return models.FieldCondition(key="product", match=models.MatchAny(any=rnd.sample("xyz", 2)))
    if made == 1:
        return models.FieldCondition(key="page", range=models.Range(gte=rnd.randrange(5)))
    if made == 2:
        return models.HasIdCondition(has_id=rnd.sample(range(1, 70), 25))
    if made == 3:  # a caller's own filter on the label opens nothing
        return models.FieldCondition(key=ACCESS_LABEL, match=models.MatchValue(value=rnd.choice(LABELS)))
    return _filter(rnd, False) or models.Filter()


def _filter(rnd, deep=True):
    return rnd.choice((None, models.Filter(**{
        kind: [_condition(rnd, deep) for _ in range(rnd.randint(1, 2))]
        for kind in rnd.sample(("must", "should", "must_not"), rnd.randint(1, 2))})))


def _asked(rnd, kind=models.QueryRequest, depth=2):
    """A question by vector, by words or by nothing; with what two levels of questions before it found."""
    using = rnd.choice(("dense", "bm25"))
    inner = [_asked(rnd, models.Prefetch, depth - 1) for _ in range(rnd.randint(1, 2))] if depth and rnd.random() < 0.5 else None
    by = (_dense if using == "dense" else _words)(rnd) if inner or kind is models.Prefetch or rnd.random() < 0.8 else None
    return kind(query=by, using=using if by else None, filter=_filter(rnd), prefetch=inner, limit=rnd.randint(1, 15),
                **({"with_payload": False} if kind is models.QueryRequest else {}))


async def _read(rnd, reader, name):
    """One read of a random kind, as what it gave."""
    made = rnd.randrange(5)
    if made == 0:
        return [[(p.id, round(p.score, 4)) for p in one.points] for one in await reader.query_batch_points(
            name, requests=[_asked(rnd) for _ in range(rnd.randint(1, 3))])]
    if made == 1:
        found = await reader.query_points(
            name, query=_words(rnd), using="bm25", limit=rnd.randint(1, 15), query_filter=_filter(rnd), with_payload=False)
        return [(p.id, round(p.score, 4)) for p in found.points]
    if made == 2:
        found, more = await reader.scroll(name, scroll_filter=_filter(rnd), limit=rnd.randint(1, 15), with_payload=False,
                                          offset=rnd.choice((None, rnd.randrange(1, 61))))
        return [p.id for p in found], more
    if made == 3:
        return (await reader.count(name, count_filter=_filter(rnd), exact=True)).count
    return [p.id for p in await reader.retrieve(name, rnd.sample(range(1, 70), 12), with_payload=False)]


@pytest.mark.anyio
async def test_a_scope_reads_the_index_as_if_it_held_its_passages_alone():
    """The oracle is a second index with the permitted passages and no others, read without a scope. What is closed is then
    neither given nor counted, takes no place of an open passage, and is not told from what does not exist."""
    client, points = AsyncQdrantClient(":memory:"), _points(random.Random(1))
    some = [frozenset(one) for one in chain.from_iterable(combinations(LABELS, n) for n in range(4))]
    permitted = {Scope(limited=True, labels=labels): {p.id for p in points if p.payload.get(ACCESS_LABEL) in labels} for labels in some}
    permitted[Scope(limited=True, labels=None)] = {p.id for p in points if ACCESS_LABEL in p.payload}
    permitted[Scope.no_limit()] = {p.id for p in points}
    for n, held in enumerate(permitted.values()):
        await client.create_collection(f"open-{n}", vectors_config={"dense": models.VectorParams(size=4, distance="Cosine")},
                                       sparse_vectors_config={"bm25": models.SparseVectorParams()})
        if held:
            await client.upsert(f"open-{n}", [p for p in points if p.id in held])
    everything, at_stake = f"open-{len(permitted) - 1}", 0
    for seed in range(ROUNDS):
        n, scope = list(enumerate(permitted))[seed % len(permitted)]
        got = await _read(random.Random(seed), IndexDoor(client).passages(scope), everything)
        assert got == await _read(random.Random(seed), client, f"open-{n}"), (seed, scope)
        at_stake += got != await _read(random.Random(seed), client, everything)
    assert at_stake > ROUNDS / 2


def _batch(**asked):
    return lambda door: door.passages(Scope.no_limit()).query_batch_points("c", requests=[models.QueryRequest(**asked)])


@pytest.mark.parametrize("read", [
    _batch(query=7),
    _batch(query=models.RecommendQuery(recommend=models.RecommendInput(positive=[7]))),
    _batch(query=[0.1], prefetch=models.Prefetch(query=7)),
    _batch(query=[0.1], lookup_from=models.LookupLocation(collection="other")),
    lambda door: door.passages(Scope.no_limit()).query_points(
        "c", query=7, using="dense", limit=1, query_filter=None, with_payload=False),
    lambda door: door.passages(Scope.no_limit()).scroll("c", scroll_filter=None, limit=1, with_payload=True, order_by="page"),
    lambda door: door.passages(Scope.no_limit()).scroll("c__completions", scroll_filter=None, limit=1, with_payload=True),
    lambda door: door.passages(Scope.no_limit()).search("c"),
    lambda door: door.passages(None),
    lambda door: door.passages(),
    lambda door: Scope(limited=False),
    lambda door: Scope(limited=False, labels=frozenset(LABELS)),
    lambda door: door.control().retrieve("c", ["1"], with_payload=True),
    lambda door: door.control().retrieve("c__completions", ["1"], with_payload=True),
    lambda door: door.control().scroll("c", limit=1, with_payload=True),
    lambda door: door.catalog(Scope(limited=True, labels=frozenset(LABELS)), "c__completions",
                              scroll_filter=models.Filter(), limit=1, offset=None, with_payload=["entry"]),
], ids=["stored-point", "recommend", "stored-point-nested", "other-collection", "stored-point-alone", "argument",
        "control-collection", "method", "no-scope", "no-argument", "half-a-scope", "labels-without-limit", "passage-as-control", "catalog-as-control",
        "listing-as-control", "catalog-limited"])
@pytest.mark.anyio
async def test_what_the_door_does_not_know_is_an_error(read):
    class Anything:
        def __getattr__(self, _method):
            async def given(*_args, **_kwargs):
                return [models.Record(id="1", payload={"record_type": CATALOG_RECORD_TYPE})]
            return given

    with pytest.raises((TypeError, ValueError, AttributeError, PermissionError)):
        made = read(IndexDoor(Anything()))
        if isawaitable(made):
            await made


# Who holds a client or its address, or reads everything: ingest, evaluation and the operator's commands, besides the one
# place where the agent makes its door.
JOBS = ("src/rosetta/ingest/", "src/rosetta/eval/", "scripts/", "src/rosetta/feedback/replay.py",
        "src/rosetta/tools/name_sweep_count.py", "src/rosetta/tools/text_check.py")
PAST_THE_DOOR = {
    "client": {"src/rosetta/qdrant_clients.py", "src/rosetta/agent/app.py"},
    "address": {"src/rosetta/qdrant_clients.py", "src/rosetta/agent/app.py", "src/rosetta/config.py", "src/rosetta/manifest.py"},
    # The blocking `search` of the evaluation, which takes a blocking client.
    "for_job": {"src/rosetta/retrieve/query.py"},
    "no_limit": {"src/rosetta/retrieve/index_door.py", "src/rosetta/agent/app.py"},
}


def _past_the_door(source):
    for node in ast.walk(ast.parse(source)):
        name = node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else (
            node.name if isinstance(node, ast.alias) else "")
        if name.lower().replace("_", "").endswith(("qdrantclient", "qdrantremote")):
            yield "client"
        elif name in ("qdrant_url", "qdrant_peer_urls", "QDRANT_URL"):
            yield "address"
        elif name in ("for_job", "no_limit"):
            yield name


def test_only_the_listed_modules_go_past_the_door():
    found = {kind: set() for kind in PAST_THE_DOOR}
    for path in chain.from_iterable((ROOT / tree).rglob("*.py") for tree in ("src", "scripts", "charts", "deploy")):
        name = path.relative_to(ROOT).as_posix()
        for kind in _past_the_door(path.read_text(encoding="utf-8")) if not name.startswith(JOBS) else ():
            found[kind].add(name)
    assert found == PAST_THE_DOOR
    assert ACCESS_LABEL == access_labels.FIELD
