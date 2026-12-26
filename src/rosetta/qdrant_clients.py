"""The product's Qdrant clients: every module of src gets its client from here.

check_compatibility=False: a release brings client and server together, and deploy proves the server's
image. The library's own check asks the server from a thread that nobody waits for, and what that
thread prints about an unreachable server can abort a short command while it ends.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from rosetta.config import QDRANT_UNCOMPRESSED_HEADERS, Settings, qdrant_pool_limits

if TYPE_CHECKING:
    import httpx
    import httpx2
    from qdrant_client import AsyncQdrantClient, QdrantClient


def _arguments(
    settings: Settings, url: str | None, timeout: int | None, limits: httpx2.Limits | None, uncompressed: bool
) -> dict[str, Any]:
    url = settings.qdrant_url if url is None else url
    return {
        "url": url,
        "api_key": settings.qdrant_api_key,
        "timeout": settings.qdrant_timeout_s if timeout is None else timeout,
        "limits": qdrant_pool_limits(url) if limits is None else limits,
        "check_compatibility": False,
        **({"headers": dict(QDRANT_UNCOMPRESSED_HEADERS)} if uncompressed else {}),
    }


def new_qdrant_client(
    settings: Settings, *, url: str | None = None, timeout: int | None = None, uncompressed: bool = False
) -> QdrantClient:
    """A blocking client of QDRANT_URL with the search timeout, or of another address (one peer) or
    timeout (the ingest's). Uncompressed: it asks for answers without gzip."""
    import qdrant_client

    return qdrant_client.QdrantClient(
        **_arguments(settings, url, timeout, None, uncompressed), event_hooks={"response": [_let_go]})


def _let_go(response: httpx.Response) -> None:
    """Read the answer and cut it from its stream. The library lets the two point at each other, so a dropped
    answer, and the request it holds, stayed in memory until Python looked for cycles. A process that only
    moves pages makes few objects and lets that wait: it held 1.5 GB of pages it was done with."""
    from httpx import ByteStream

    response.read()
    response.stream = ByteStream(b"")


def new_async_qdrant_client(
    settings: Settings, *, limits: httpx2.Limits | None = None, uncompressed: bool = False
) -> AsyncQdrantClient:
    """The same for async callers; the agent brings the limits of its own pool."""
    import qdrant_client

    return qdrant_client.AsyncQdrantClient(**_arguments(settings, None, None, limits, uncompressed))
