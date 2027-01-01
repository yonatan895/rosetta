# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The one way from a reader to the index (docs/adr/0037-document-access.md).

`IndexDoor` holds the Qdrant client. `passages(scope)` gives the reader of the stored passages: it puts the condition
of its scope into every request and every nested one, so that Qdrant itself returns nothing else. `control()` reads
the records about builds and no passage. Code that searches builds its filters without knowing of scopes. A method,
an argument or a kind of question that a reader does not know is an error: whoever adds one adds its condition here."""

from __future__ import annotations

from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from qdrant_client import models
from qdrant_client.http.models import QueryResponse

from rosetta.ingest.catalog import CATALOG_RECORD_TYPE

if TYPE_CHECKING:
    from rosetta.ports import AsyncQdrantReader

# The payload field (docs/ingest.md#access-labels). Written here: the module that stores it loads the PDF library.
ACCESS_LABEL = "access_label"
_CONTROL = "__completions"
# What a request may hold. A lookup in another collection, a named shard or a vector in the answer is none of it.
_KNOWN = frozenset(
    {"query", "using", "filter", "prefetch", "params", "score_threshold", "limit", "offset", "with_payload"})


@dataclass(frozen=True, slots=True, kw_only=True)
class Scope:
    """Which passages a reader gets. Neither field has a default, so nobody gets a scope by leaving it out."""

    # False: no condition is added. Nobody limits readers, or a job reads for its operator.
    limited: bool
    # The access labels it may read; None: each passage that has one.
    labels: frozenset[str] | None

    def __post_init__(self) -> None:
        if self.labels is not None and not self.limited:
            raise ValueError("labels without a limit would limit nothing")

    @classmethod
    def no_limit(cls) -> Scope:
        return cls(limited=False, labels=None)

    @classmethod
    def for_job(cls) -> Scope:
        """For ingest, evaluation and operator commands alone: tests/test_index_door.py lists the modules."""
        return cls.no_limit()

    @classmethod
    def nothing(cls) -> Scope:
        """For what asks the model and reads no passage."""
        return cls(limited=True, labels=frozenset())

    def sees_everything(self) -> bool:
        return self.labels is None

    def condition(self) -> models.Condition | None:
        """Names what may be read, never what may not: a passage without a label is nobody's."""
        if not self.limited:
            return None
        if self.labels is None:
            return models.Filter(must_not=[models.IsEmptyCondition(is_empty=models.PayloadField(key=ACCESS_LABEL))])
        return models.FieldCondition(key=ACCESS_LABEL, match=models.MatchAny(any=sorted(self.labels)))


class PassageReader:
    """The stored passages that one scope may read. The functions that search take this class and no protocol, so that
    a client in its place does not type-check."""

    def __init__(self, client: AsyncQdrantReader, scope: Scope) -> None:
        if not isinstance(scope, Scope):
            raise TypeError("a reader of passages needs a scope")
        self._client = client
        self.scope = scope
        self._condition = scope.condition()
        # Such a scope asks Qdrant nothing.
        self._nothing = scope == Scope.nothing()

    def _within(self, asked: models.Filter | None) -> models.Filter | None:
        if self._condition is None:
            return asked
        # The whole filter of the caller beside the condition: its `should` and `must_not` keep their meaning.
        return models.Filter(must=[self._condition] if asked is None else [self._condition, asked])

    def _limited[R: (models.QueryRequest, models.Prefetch)](self, asked: R) -> R:
        _require_known(asked.query, {name for name in asked.model_fields_set if getattr(asked, name) is not None})
        inner = asked.prefetch or []
        nested = [self._limited(one) for one in (inner if isinstance(inner, list) else [inner])]
        if self._condition is None:
            return asked
        return asked.model_copy(update={"filter": self._within(asked.filter), **({"prefetch": nested} if nested else {})})

    async def query_batch_points(
        self, collection_name: str, *, requests: Sequence[models.QueryRequest],
    ) -> list[QueryResponse]:
        _require_data(collection_name)
        limited = [self._limited(request) for request in requests]
        if self._nothing:
            return [QueryResponse(points=[]) for _ in limited]
        return await self._client.query_batch_points(collection_name, requests=limited)

    async def query_points(
        self, collection_name: str, *, query: models.SparseVector, using: str, limit: int,
        query_filter: models.Filter | None, with_payload: bool | list[str],
    ) -> QueryResponse:
        _require_data(collection_name)
        _require_known(query)
        if self._nothing:
            return QueryResponse(points=[])
        return await self._client.query_points(
            collection_name, query=query, using=using, limit=limit, query_filter=self._within(query_filter),
            with_payload=with_payload)

    async def scroll(
        self, collection_name: str, *, scroll_filter: models.Filter | None, limit: int,
        with_payload: bool | list[str], offset: int | str | UUID | None = None,
    ) -> tuple[list[models.Record], int | str | UUID | None]:
        _require_data(collection_name)
        if self._nothing:
            return [], None
        return await self._client.scroll(
            collection_name, scroll_filter=self._within(scroll_filter), limit=limit, with_payload=with_payload,
            **({} if offset is None else {"offset": offset}))

    async def count(self, collection_name: str, *, count_filter: models.Filter | None, exact: bool) -> models.CountResult:
        _require_data(collection_name)
        if self._nothing:
            return models.CountResult(count=0)
        return await self._client.count(collection_name, count_filter=self._within(count_filter), exact=exact)

    async def retrieve(
        self, collection_name: str, ids: list[str], *, with_payload: bool | list[str],
    ) -> list[models.Record]:
        """The points of these ids in their order. A read by id takes no filter, so a limited one is a scroll with the ids
        as a condition: a point that is not there and one that is closed are the same empty place."""
        _require_data(collection_name)
        if self._condition is None:
            return await self._client.retrieve(collection_name, ids, with_payload=with_payload)
        if self._nothing or not ids:
            return []
        found, _ = await self._client.scroll(
            collection_name, scroll_filter=self._within(models.Filter(must=[models.HasIdCondition(has_id=list(ids))])),
            limit=len(ids), with_payload=with_payload)
        place = {str(one): n for n, one in enumerate(ids)}
        return sorted(found, key=lambda record: place[str(record.id)])


class ControlReader:
    """The aliases and the records about builds. It reads no passage and no entry of the source catalog."""

    def __init__(self, client: AsyncQdrantReader) -> None:
        self._client = client

    async def get_aliases(self) -> models.CollectionsAliasesResponse:
        return await self._client.get_aliases()

    async def collection_exists(self, collection_name: str) -> bool:
        return await self._client.collection_exists(collection_name)

    async def get_collection(self, collection_name: str) -> models.CollectionInfo:
        return await self._client.get_collection(collection_name)

    async def retrieve(
        self, collection_name: str, ids: list[str], *, with_payload: Literal[True],
    ) -> list[models.Record]:
        _require_control(collection_name)
        records = await self._client.retrieve(collection_name, ids=ids, with_payload=with_payload)
        if any((record.payload or {}).get("record_type") == CATALOG_RECORD_TYPE for record in records):
            raise ValueError("an entry of the source catalog is no control record")
        return records

    async def scroll(
        self, collection_name: str, *, limit: Literal[1], with_payload: Literal[False],
    ) -> tuple[list[models.Record], int | str | UUID | None]:
        """Whether a collection of any kind holds a point."""
        if limit != 1 or with_payload is not False:
            raise ValueError("the reader of control records lists nothing")
        return await self._client.scroll(collection_name, limit=limit, with_payload=with_payload)


class IndexDoor:
    """Holds the client and gives it to nobody."""

    def __init__(self, client: AsyncQdrantReader) -> None:
        self._client = client

    def passages(self, scope: Scope) -> PassageReader:
        return PassageReader(self._client, scope)

    def control(self) -> ControlReader:
        return ControlReader(self._client)

    async def catalog(
        self, scope: Scope, collection_name: str, *, scroll_filter: models.Filter, limit: int,
        offset: int | str | UUID | None, with_payload: list[str],
    ) -> tuple[list[models.Record], int | str | UUID | None]:
        """Entries of a build's source catalog. They have no label, so they are for a scope that reads everything."""
        _require_control(collection_name)
        if not scope.sees_everything():
            raise PermissionError("the source catalog is for a scope that reads everything")
        return await self._client.scroll(
            collection_name, scroll_filter=scroll_filter, limit=limit, offset=offset, with_payload=with_payload)


def _require_data(collection_name: str) -> None:
    if collection_name.endswith(_CONTROL):
        raise ValueError("a control collection holds no passages")


def _require_known(query: object, holds: AbstractSet[str] = frozenset()) -> None:
    # A question by the id of a stored point would be answered with what is like it, whoever may read that.
    if holds - _KNOWN or not (query is None or isinstance(query, list | models.SparseVector)):
        raise ValueError("the reader of passages does not know this kind of request")


def _require_control(collection_name: str) -> None:
    if not collection_name.endswith(_CONTROL):
        raise ValueError("a control record stands in a control collection")
