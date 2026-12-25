"""Copy passthrough: the staging copy's pages forwarded as the server's own JSON bytes
(site key INGEST_COPY_PASSTHROUGH, off by default; docs/ingest.md#copy-passthrough).

A page is read with the request the client's scroll or retrieve sends, through that client's
own REST client (base URL, api-key and other headers, TLS, timeouts, pool limits, middleware,
default Accept-Encoding), and its body is kept as bytes. split_points finds each point's bytes in
the points array with a string-aware bracket scan that never parses a number; json parses the
envelope around the array, which must be exactly the proven shape, and each point must start
with its id and hold only the proven keys. A write sends those points' bytes, joined, as the
upsert body through the client's own request path and response parsing, so an upsert is
acknowledged exactly as the client's is. Requests are sized by exact bytes.

Anything not exactly as proven makes the read return None: the caller logs the reason class
once and copies the rest with the decoded client calls. Transport and server errors are raised
as the client raises them, never a fallback.

The content seal reads its pages through the same retrieve, whatever the key says
(docs/ingest.md#seal-text)."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin

log = logging.getLogger("ingest")

# The keys a stored point may carry for its bytes to be forwarded as an upsert's point.
PROVEN_POINT_KEYS = frozenset({"id", "payload", "vector"})
# The proven response envelopes: the points array opens right after these bytes.
_SCROLL_PREFIX = b'{"result":{"points":['
_RETRIEVE_PREFIX = b'{"result":['
_ENVELOPE_KEYS = frozenset({"result", "status", "time", "usage"})
_REQUEST_OPEN = b'{"points":['
_REQUEST_CLOSE = b"]}"
# A JSON string token (escapes kept inside it) or one bracket.
_TOKEN = re.compile(rb'"[^"\\]*(?:\\.[^"\\]*)*"|[\[\]{}]', re.DOTALL)
# A point's id, first in its object: a hyphenated lower-case UUID string or an unsigned integer.
_POINT_ID = re.compile(
    rb'\{"id":(?:"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"|(0|[1-9][0-9]*))[,}]'
)
_OPEN_BRACKET, _OPEN_BRACE, _CLOSE_BRACKET, _CLOSE_BRACE, _QUOTE, _COMMA = b'[{]}",'


class Unproven(Exception):
    """The bytes are not exactly a shape the passthrough was proven on; `reason` names the class."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class RawBatch:
    """One upsert request body, the number of points in it and the last point's bytes."""

    body: bytes
    count: int
    last: bytes

    @classmethod
    def of(cls, points: list[memoryview]) -> RawBatch:
        return cls(_REQUEST_OPEN + b",".join(points) + _REQUEST_CLOSE, len(points), bytes(points[-1]))

    def tail(self) -> RawBatch:
        """A request holding only this batch's last point."""
        return RawBatch(_REQUEST_OPEN + self.last + _REQUEST_CLOSE, 1, self.last)


@dataclass(frozen=True)
class RawPage:
    """One page of points as the server's bytes: each point's span in `body`, its id as the
    client reports it (str of the id), and the scroll's next offset (None for a retrieve)."""

    body: bytes
    spans: list[tuple[int, int]]
    ids: list[str]
    next_offset: int | str | None

    def batches(self, budget: int) -> list[RawBatch] | None:
        """The page's points, in order, in requests of at most `budget` bytes; None when one
        point alone does not fit (the decoded path then refuses it as it always has)."""
        overhead = len(_REQUEST_OPEN) + len(_REQUEST_CLOSE)
        if any(end - start + overhead > budget for start, end in self.spans):
            return None
        view = memoryview(self.body)
        batches: list[RawBatch] = []
        group: list[memoryview] = []
        size = overhead
        for start, end in self.spans:
            need = end - start + (1 if group else 0)
            if group and size + need > budget:
                batches.append(RawBatch.of(group))
                group, size, need = [], overhead, end - start
            group.append(view[start:end])
            size += need
        if group:
            batches.append(RawBatch.of(group))
        return batches


def split_points(body: bytes, open_at: int) -> tuple[list[tuple[int, int]], list[str], int]:
    """The points array opening at body[open_at] ('['): each element's (start, end) span, its
    id, and the index after the closing ']'. Raises Unproven unless the array is compact
    (elements joined by a bare ','), every element is an object whose first key is its id,
    whose top-level keys are PROVEN_POINT_KEYS members including id and vector, and whose
    vector is an object. Numbers are never parsed: a '[' whose first following ']' comes
    before any quote, bracket or brace closes a run of plain values and is skipped whole."""
    if body[open_at] != _OPEN_BRACKET:
        raise Unproven("envelope")
    spans: list[tuple[int, int]] = []
    ids: list[str] = []
    keys: set[str] = set()
    depth = 1
    start = 0
    pos = open_at + 1
    search, find = _TOKEN.search, body.find
    if body[pos:pos + 1] == b"]":
        return spans, ids, pos + 1
    while True:
        match = search(body, pos)
        if match is None:
            raise Unproven("envelope")
        at = match.start()
        char = body[at]
        pos = match.end()
        if char == _QUOTE:
            if depth == 1:
                raise Unproven("point")
            if depth == 2 and body[pos:pos + 1] == b":":
                key = json.loads(match.group())
                keys.add(key)
                if key == "vector" and body[pos + 1:pos + 2] != b"{":
                    raise Unproven("point")
            continue
        if char == _OPEN_BRACKET:
            if depth == 1:
                raise Unproven("point")
            close = find(b"]", pos)
            if (close >= 0 and find(b'"', pos, close) < 0 and find(b"[", pos, close) < 0
                    and find(b"{", pos, close) < 0):
                pos = close + 1
                continue
            depth += 1
        elif char == _OPEN_BRACE:
            if depth == 1:
                expected = spans[-1][1] + 1 if spans else open_at + 1
                if at != expected or (spans and body[at - 1] != _COMMA):
                    raise Unproven("point")
                start = at
                keys = set()
            depth += 1
        else:
            depth -= 1
            if depth == 1:
                if char != _CLOSE_BRACE or not keys <= PROVEN_POINT_KEYS or not {"id", "vector"} <= keys:
                    raise Unproven("point")
                point_id = _POINT_ID.match(body, start)
                if point_id is None:
                    raise Unproven("point")
                uuid_id, int_id = point_id.groups()
                ids.append(uuid_id.decode() if uuid_id is not None else str(int(int_id)))
                spans.append((start, pos))
            elif depth == 0:
                if char != _CLOSE_BRACKET or not spans or at != spans[-1][1]:
                    raise Unproven("point")
                return spans, ids, pos


def _envelope(body: bytes, prefix: bytes, end: int) -> Any:
    """The response with its points array emptied, parsed; raises Unproven unless it is the
    proven envelope: status ok and no other top-level key than result, status, time and a
    null usage."""
    try:
        envelope = json.loads(body[:len(prefix)] + body[end - 1:])
    except ValueError:
        raise Unproven("envelope") from None
    if (not isinstance(envelope, dict) or "result" not in envelope
            or not envelope.keys() <= _ENVELOPE_KEYS or envelope.get("status") != "ok"
            or envelope.get("usage") is not None):
        raise Unproven("envelope")
    return envelope["result"]


def parse_scroll(body: bytes) -> RawPage:
    """A scroll response's page; raises Unproven."""
    if not body.startswith(_SCROLL_PREFIX):
        raise Unproven("envelope")
    spans, ids, end = split_points(body, len(_SCROLL_PREFIX) - 1)
    result = _envelope(body, _SCROLL_PREFIX, end)
    if not isinstance(result, dict) or result.keys() != {"points", "next_page_offset"} or result["points"] != []:
        raise Unproven("envelope")
    offset = result["next_page_offset"]
    if isinstance(offset, bool) or not (offset is None or isinstance(offset, (int, str))):
        raise Unproven("envelope")
    return RawPage(body, spans, ids, offset)


def parse_retrieve(body: bytes) -> RawPage:
    """A retrieve response's points; raises Unproven."""
    if not body.startswith(_RETRIEVE_PREFIX):
        raise Unproven("envelope")
    spans, ids, end = split_points(body, len(_RETRIEVE_PREFIX) - 1)
    if _envelope(body, _RETRIEVE_PREFIX, end) != []:
        raise Unproven("envelope")
    return RawPage(body, spans, ids, None)


class Passthrough:
    """Raw page reads and writes through one Qdrant client's own REST client. `reason` is None
    while the passthrough may be used; the first unproven shape sets it for good and logs one
    line."""

    def __init__(self, api: Any, reason: str | None = None, action: str = "copy_passthrough") -> None:
        self._api = api
        self._action = action
        self.reason = reason
        self._uncounted = reason is not None
        if reason is not None:
            self._log_fallback(reason)

    @classmethod
    def of(cls, client: object, action: str = "copy_passthrough") -> Passthrough:
        """The passthrough of `client`: usable only through the pinned client's REST transport
        (see `rest_remote`); otherwise reason `client`. `action` names its reader in the log."""
        from httpx import Client
        from qdrant_client.http.api_client import ApiClient

        remote = rest_remote(client)
        if remote is not None:
            api = remote.http.client
            if isinstance(api, ApiClient) and isinstance(api._client, Client):
                return cls(api, action=action)
        return cls(None, "client", action)

    def fall_back(self, reason: str) -> None:
        if self.reason is None:
            self.reason = reason
            self._uncounted = True
            self._log_fallback(reason)

    def _log_fallback(self, reason: str) -> None:
        log.info(json.dumps({"action": self._action, "result": "decoded", "reason": reason}))

    def take_fallback(self) -> int:
        """1 the first time it is asked after this passthrough fell back, else 0: the copy
        stage counts each passthrough's fallback once, as its log line is written once."""
        uncounted, self._uncounted = self._uncounted, False
        return int(uncounted)

    def scroll(self, collection: str, *, limit: int, offset: int | str | None) -> RawPage | None:
        """One scroll page with payload and vectors by the client's own request; None when the
        response is not exactly as proven."""
        from qdrant_client.http.api.points_api import jsonable_encoder
        from qdrant_client.http.models import ScrollRequest

        request = ScrollRequest(filter=None, limit=limit, order_by=None, offset=offset,
                                with_payload=True, with_vector=True, shard_key=None)
        body = self._post("collections/{collection_name}/points/scroll", collection, jsonable_encoder(request))
        return self._parsed(parse_scroll, body)

    def retrieve(self, collection: str, ids: list[Any]) -> RawPage | None:
        """The points of `ids` with payload and vectors by the client's own request; None when
        the response is not exactly as proven."""
        from qdrant_client.http.api.points_api import jsonable_encoder
        from qdrant_client.http.models import PointRequest

        request = PointRequest(ids=ids, with_payload=True, with_vector=True, shard_key=None)
        body = self._post("collections/{collection_name}/points", collection, jsonable_encoder(request))
        return self._parsed(parse_retrieve, body)

    def upsert(self, collection: str, batch: RawBatch, *, wait: bool) -> None:
        """Upsert the batch's points by the client's own request and response parsing (an
        upsert's path, query, headers and result type)."""
        from qdrant_client.http.models import InlineResponse2008

        response = self._api.request(
            type_=InlineResponse2008,
            method="PUT",
            url="/collections/{collection_name}/points",
            headers={"Content-Type": "application/json"},
            path_params={"collection_name": str(collection)},
            params={"wait": str(wait).lower()},
            content=batch.body,
        )
        if response.result is None:
            raise RuntimeError("upsert returned no result")

    def _parsed(self, parse: Any, body: bytes) -> RawPage | None:
        try:
            page: RawPage = parse(body)
        except Unproven as exc:
            self.fall_back(exc.reason)
            return None
        return page

    def _post(self, path: str, collection: str, content: Any) -> bytes:
        """The body of a POST built and sent as the client's ApiClient.request builds and sends
        it, with that client's status handling, left unparsed."""
        from qdrant_client.common.client_exceptions import ResourceExhaustedResponse
        from qdrant_client.http.exceptions import UnexpectedResponse

        api = self._api
        host = api.host if api.host.endswith("/") else api.host + "/"
        url = urljoin(host, path.format(collection_name=str(collection)))
        request = api._client.build_request(
            "POST", url, headers={"Content-Type": "application/json"}, params={}, content=content)
        response = api.middleware(request, api.send_inner)
        if response.status_code in (200, 201, 202):
            return bytes(response.content)
        if response.status_code == 429:
            retry_after_s = response.headers.get("Retry-After", None)
            try:
                status = response.json()["status"]
                message = status["error"] if status and status["error"] else ""
            except Exception:  # noqa: BLE001 - as the client: an unreadable body is no message
                message = ""
            if retry_after_s:
                raise ResourceExhaustedResponse(message, retry_after_s)
        raise UnexpectedResponse.for_response(response)


_kept: dict[str, tuple[object, Passthrough]] = {}


def kept_passthrough(client: object, action: str = "copy_passthrough") -> Passthrough:
    """The passthrough of `client` for one reader, made once: its fallback holds from page to
    page and is logged once."""
    held = _kept.get(action)
    if held is None or held[0] is not client:
        held = _kept[action] = client, Passthrough.of(client, action)
    return held[1]


def rest_remote(client: object) -> Any | None:
    """The REST remote of the pinned client: the object a QdrantClient of a remote server that
    does not prefer gRPC hands each call to, after its own checks. None for any other client
    (local mode, gRPC, a test double) and when the pinned client's internals are not where they
    were (a client pin bump): callers then use the client's ordinary calls. The one place ingest
    reaches past the client's public methods (docs/ingest.md#copy-passthrough,
    docs/ingest.md#direct-writes)."""
    from qdrant_client import QdrantClient
    from qdrant_client.qdrant_remote import QdrantRemote

    if isinstance(client, QdrantClient):
        remote = getattr(client, "_client", None)
        if isinstance(remote, QdrantRemote) and getattr(remote, "_prefer_grpc", None) is False:
            return remote
    return None
