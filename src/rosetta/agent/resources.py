# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Application-scoped resources, passed explicitly to request code.

The app lifespan owns (creates and closes) the clients. `AgentResources` is a read-only
per-request view: it closes nothing, keeps its clients if names are republished mid-flight,
and carries no Qdrant write/admin surface.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from rosetta.agent.answer_core import AnswerCoreDeps
from rosetta.agent.core_ports import RetrievalResult
from rosetta.agent.model_adapter import ModelAdapter
from rosetta.agent.script_places import read_places
from rosetta.agent.script_request import ScriptRequest
from rosetta.agent.tokenizer import with_credential
from rosetta.config import Settings
from rosetta.ports import (
    Embedder,
    LLMClient,
    ModelCredential,
    Reranker,
    Tokenizer,
    maybe_await,
)
from rosetta.retrieve.filed import NamedIdentifier, Verdict, read_filed
from rosetta.retrieve.filters import QueryIdentifiers
from rosetta.retrieve.index_door import PassageReader
from rosetta.retrieve.query import SearchHit, identifier_lookup, retrieve_payload_fields

type SearchOutcome = tuple[list[SearchHit], str, dict[str, int]]
# Sync doubles resolve inline; the pooled production retriever is awaited.
type SearchFn = Callable[..., SearchOutcome | Awaitable[SearchOutcome]]


@dataclass(frozen=True)
class AgentResources:
    settings: Settings
    passages: PassageReader
    embedder: Embedder
    reranker: Reranker | None
    llm: LLMClient
    tokenizer: Tokenizer | None
    search: SearchFn
    # What this request's reasoning-model calls and prompt counts authenticate with.
    credential: ModelCredential | None = None

    async def retrieve(
        self, query: str, *, product: str | None, version: str | None,
        settings: Settings, limit: int | None = None, names_in_text: bool = False,
    ) -> RetrievalResult:
        """The one retrieval wiring for every route. `settings` carries the validated physical
        collection; without `limit` the hit count is `answer_hit_limit`."""
        # Asked for only with the near passages on: off, the call is as before.
        vectors: list[list[float]] = []
        kept: dict[str, Any] = {"question_vectors": vectors} if settings.answer_near_tokens else {}
        # Asked for only for a request for a script (section 7i): any other call is as before.
        if names_in_text:
            kept["names_in_text"] = True
        # A question is answered from the fused order when the reranker fails (retrieval.md section
        # 6); every other caller of the search gets the error. Asked for only with a reranker.
        if self.reranker is not None:
            kept["fused_when_rerank_fails"] = True
        hits, kind, timings = await maybe_await(self.search(
            self.passages, self.embedder, settings.qdrant_collection, query,
            product=product, version=version,
            limit=settings.answer_hit_limit if limit is None else limit, settings=settings,
            reranker=self.reranker, **kept,
        ))
        return RetrievalResult(hits, kind, timings, question_vectors=tuple(vectors))

    async def lookup(
        self, identifiers: QueryIdentifiers, text: str, *, product: str | None,
        version: str | None, settings: Settings,
    ) -> list[SearchHit]:
        """One exact identifier lookup in the validated physical collection (`settings`)."""
        # The currency fields are asked for only with the currency line on: off, the call is as before.
        if settings.answer_currency_line_enabled:
            return await identifier_lookup(
                self.passages, self.embedder, settings.qdrant_collection, identifiers, text,
                product=product, version=version, payload_fields=retrieve_payload_fields(settings),
            )
        return await identifier_lookup(
            self.passages, self.embedder, settings.qdrant_collection, identifiers, text,
            product=product, version=version,
        )

    async def filed(
        self, names: Sequence[NamedIdentifier], *, settings: Settings,
    ) -> list[Verdict]:
        """Whether the validated physical collection (`settings`) holds each identifier, whatever
        its product."""
        return await read_filed(self.passages, self.embedder, settings.qdrant_collection, names)

    async def script_places(
        self, text: str, *, request: ScriptRequest, product: str | None, version: str | None,
        settings: Settings,
    ) -> list[SearchHit]:
        """The first places of a request for a script, from the validated physical collection."""
        return await read_places(
            self.passages, self.embedder, settings.qdrant_collection, text,
            request=request, product=product, version=version, settings=settings,
        )

    def core_deps(self, settings: Settings | None = None) -> AnswerCoreDeps:
        """Answer-use-case dependencies over THIS view; the model adapter
        borrows `llm` and never closes it."""
        return AnswerCoreDeps(
            settings=settings or self.settings,
            llm=ModelAdapter(self.llm, self.credential),
            retrieve=self.retrieve,
            tokenizer=(self.tokenizer if self.tokenizer is None or self.credential is None
                       else with_credential(self.tokenizer, self.credential)),
            neighbours=self.passages,
            scope=self.passages.scope,
            lookup=self.lookup,
            filed=self.filed,
            script_places=self.script_places,
        )
