"""Collection schema tests with a recording fake client (no Qdrant needed)."""

import logging
from types import SimpleNamespace

import pytest
from qdrant_client import models

from rosetta.config import Settings
from rosetta.ingest.qdrant_io import (
    CollectionPolicyMismatchError,
    DimMismatchError,
    ensure_collection,
)


class RecordingClient:
    def __init__(self, exists=False, vector_size=None, live_params=None):
        self.exists_flag = exists
        self.vector_size = vector_size
        self.live_params = live_params
        self.created = None
        self.indexes = []

    def collection_exists(self, _name):
        return self.exists_flag

    def get_collection(self, _name):
        dense = SimpleNamespace(size=self.vector_size)
        return SimpleNamespace(
            config=SimpleNamespace(
                params=SimpleNamespace(
                    vectors={"dense": dense}, **(self.live_params or {})
                )
            )
        )

    def create_collection(self, name, **kwargs):
        self.created = kwargs

    def create_payload_index(self, _c, field_name, field_schema):
        self.indexes.append((field_name, field_schema))


def _settings(dim=768, **overrides):
    kw = {
        "qdrant_url": "http://localhost:6333",
        "qdrant_collection": "mainframe_manuals",
        "dense_dim": dim,
    }
    kw.update(overrides)
    return Settings(**kw)


_POLICY = {
    "qdrant_shard_number": 6,
    "qdrant_replication_factor": 2,
    "qdrant_write_consistency_factor": 1,
}


def test_ensure_collection_creates_schema_and_indexes_before_load():
    client = RecordingClient(exists=False)
    ensure_collection(client, _settings(768))
    vectors = client.created["vectors_config"]
    sparse = client.created["sparse_vectors_config"]
    assert vectors["dense"].size == 768
    assert vectors["dense"].distance == models.Distance.COSINE
    assert vectors["dense"].on_disk is True
    assert vectors["dense"].hnsw_config.m == 16
    assert vectors["dense"].hnsw_config.ef_construct == 128
    assert vectors["dense"].quantization_config.scalar.always_ram is True
    assert sparse["bm25"].modifier == models.Modifier.IDF
    assert client.created["on_disk_payload"] is True
    for key in ("shard_number", "replication_factor", "write_consistency_factor"):
        assert key not in client.created
    by_name = dict(client.indexes)
    for kw in ("vendor", "product", "version", "doc_id", "chunk_type",
               "message_ids", "members", "system_codes", "sha256", "source_rev", "access_label"):
        assert by_name[kw] == models.PayloadSchemaType.KEYWORD, kw
    assert by_name["page_start"] == models.PayloadSchemaType.INTEGER
    assert by_name["reading_position"] == models.PayloadSchemaType.INTEGER
    assert len(client.indexes) == 13
    # Hash mode pins the dimension regardless of DENSE_DIM.
    hashed = RecordingClient(exists=False)
    ensure_collection(hashed, Settings(embed_mode="hash", dense_dim=None, _env_file=None))
    assert hashed.created["vectors_config"]["dense"].size == 256


def test_ensure_collection_refuses_dimension_problems():
    with pytest.raises(DimMismatchError):
        ensure_collection(RecordingClient(exists=True, vector_size=384), _settings(768))
    with pytest.raises(RuntimeError, match="DENSE_DIM"):
        ensure_collection(RecordingClient(exists=False), _settings(dim=None))


def test_ensure_collection_forwards_selected_policy_verbatim():
    client = RecordingClient(exists=False)
    ensure_collection(client, _settings(768, **_POLICY))
    assert client.created["shard_number"] == 6
    assert client.created["replication_factor"] == 2
    assert client.created["write_consistency_factor"] == 1


def test_ensure_collection_existing_policy_is_examined_never_recreated():
    live = {"shard_number": 6, "replication_factor": 2, "write_consistency_factor": 1}
    matching = RecordingClient(exists=True, vector_size=768, live_params=live)
    ensure_collection(matching, _settings(768, **_POLICY))
    assert matching.created is None
    # Unset keys are not examined: the shard count the server chose never fails a check.
    partial = RecordingClient(
        exists=True, vector_size=768, live_params={**live, "shard_number": 99}
    )
    ensure_collection(partial, _settings(768, qdrant_replication_factor=2))
    assert partial.created is None
    # A live info without readable values is unknown, not a mismatch.
    unreadable = RecordingClient(exists=True, vector_size=768, live_params=None)
    ensure_collection(unreadable, _settings(768, **_POLICY))
    assert unreadable.created is None


def test_ensure_collection_existing_mismatch_fails_closed_without_mutation():
    live = {"shard_number": 1, "replication_factor": 1, "write_consistency_factor": 1}
    client = RecordingClient(exists=True, vector_size=768, live_params=live)
    with pytest.raises(CollectionPolicyMismatchError, match="snapshot-gated"):
        ensure_collection(client, _settings(768, **_POLICY))
    assert client.created is None
    assert client.indexes == []  # refused before index reconciliation


def test_upsert_chunks_payload_is_slimmed_without_embed_text():
    from rosetta.ingest.chunk import Chunk
    from rosetta.ingest.ibm_pdf import ParsedDoc
    from rosetta.ingest.qdrant_io import upsert_chunks

    class UpsertRecordingClient(RecordingClient):
        def __init__(self):
            super().__init__()
            self.upserted_points = []

        def upsert(self, collection_name, *, points, wait=True):
            self.upserted_points.extend(points)
            return True

    client = UpsertRecordingClient()
    parsed = ParsedDoc(
        path="manual.pdf",
        doc_id="SC14-7315-70",
        sha256="abc123",
        vendor="IBM",
        product="z/OS",
        version="3.2",
        title="Sample Manual",
        page_count=10,
    )
    chunk = Chunk(
        chunk_id="00000000-0000-0000-0000-000000000001",
        doc_id="SC14-7315-70",
        heading_path="Chapter 1 > Overview",
        page_start=1,
        page_label="1-1",
        chunk_type="narrative",
        text="This is the main body text of the chunk.",
        message_ids=[],
        members=[],
        ordinal=0,
    )
    vectors = [([0.1] * 4, ([1, 2], [1.0, 2.0]))]

    count = upsert_chunks(client, _settings(4), parsed, [chunk], vectors)
    assert count == 1
    assert len(client.upserted_points) == 1
    payload = client.upserted_points[0].payload
    assert payload["doc_id"] == "SC14-7315-70"
    assert payload["text"] == "This is the main body text of the chunk."
    assert payload["heading_path"] == "Chapter 1 > Overview"
    assert "embed_text" not in payload, "embed_text must not be stored in point payload"
    assert payload["source_rev"] == "ibm|z/os|3.2|abc123"
    assert payload["system_codes"] == []  # the indexed field exists even on code-free points


def test_every_point_stores_the_sha256_of_its_dense_embedding_input():
    """The field is the SHA-256 (64 hex) of the UTF-8 bytes the dense leg embeds: the header,
    title, heading path, the contextual prefix when one was used, and the body. The expected
    values were computed outside the code under test (printf ... | sha256sum)."""
    from rosetta.ingest.chunk import Chunk
    from rosetta.ingest.ibm_pdf import ParsedDoc
    from rosetta.ingest.qdrant_io import upsert_chunks

    class UpsertRecordingClient(RecordingClient):
        def __init__(self):
            super().__init__()
            self.upserted_points = []

        def upsert(self, collection_name, *, points, wait=True):
            self.upserted_points.extend(points)
            return True

    parsed = ParsedDoc(path="manual.pdf", doc_id="SC14-7315-70", sha256="abc123", vendor="IBM",
                       product="z/OS", version="3.2", title="Sample Manual", page_count=10)

    def chunk(chunk_id, heading_path, text):
        return Chunk(chunk_id=chunk_id, doc_id="SC14-7315-70", heading_path=heading_path, page_start=1,
                     page_label="1-1", chunk_type="narrative", text=text, message_ids=[], members=[],
                     ordinal=0)

    chunks = [
        # Hashed: "z/OS 3.2 SC14-7315-70\nSample Manual\nChapter 1 > Overview\nSituating gist.\n" + body
        chunk("00000000-0000-0000-0000-000000000001", "Chapter 1 > Overview", "נוהל IPL של המערכת: IEA101A"),
        # Hashed: "z/OS 3.2 SC14-7315-70\nSample Manual\n" + body (no heading, no prefix)
        chunk("00000000-0000-0000-0000-000000000002", "", "This is the main body text of the chunk."),
    ]
    client = UpsertRecordingClient()
    upsert_chunks(client, _settings(4), parsed, chunks, [([0.1] * 4, ([1], [1.0]))] * 2,
                  {"00000000-0000-0000-0000-000000000001": "Situating gist."})
    assert [p.payload["dense_input_sha256"] for p in client.upserted_points] == [
        "05e44d68328ae6ee59bccf66238492f16bfa6f8d5c009060c888e74b427c3057",
        "4c41a5f11ffe4637676a6151de7af31d5794620f2f2874d0658150a645c37c3f",
    ]


def test_only_the_first_passage_below_a_heading_without_text_stores_its_stronger_words():
    """`bm25` is the passage's own weights on every point, and so is `bm25_headings`, except where
    the passage is the first one below a heading that holds no text: there each word takes the
    larger of its weight in the passage and in the entry of the deepest such heading. No other
    point is written."""
    from rosetta.ingest.chunk import Chunk
    from rosetta.ingest.embed import with_heading_words
    from rosetta.ingest.ibm_pdf import ParsedDoc
    from rosetta.ingest.qdrant_io import upsert_chunks

    parsed = ParsedDoc(path="manual.pdf", doc_id="SC14-7315-70", sha256="abc123", vendor="IBM",
                       product="z/OS", version="3.2", title="Sample Manual", page_count=10)
    # "A" and "A > B" hold no text; "E" and "G" hold some, "G" only after its first topic.
    paths = ["A > B > C", "A > B > C", "A > D", "E", "E > F", "G > H", "G"]
    chunks = [Chunk(chunk_id=f"00000000-0000-0000-0000-00000000000{i}", doc_id="SC14-7315-70", heading_path=path,
                    page_start=i, page_label="", chunk_type="narrative", text="body", message_ids=[], members=[],
                    ordinal=0) for i, path in enumerate(paths)]
    asked: list[str] = []

    class Words:
        def sparse(self, texts):
            asked.extend(texts)
            return [([2, 1], [0.2, 1.6]) for _ in texts]

    own = ([1, 2, 3], [1.0, 0.7, 0.4])
    vectors = [([0.1] * 4, own)] * len(chunks)
    client = RecordingClient()
    written: list[models.PointStruct] = []
    client.upsert = lambda _name, *, points, wait: written.extend(points)
    upsert_chunks(client, _settings(4), parsed,
                  with_heading_words(chunks, vectors, "z/OS", "3.2", "Sample Manual", Words()), vectors)

    def stored(name):
        return [dict(zip(p.vector[name].indices, p.vector[name].values, strict=True)) for p in written]

    passage = {1: 1.0, 2: 0.7, 3: 0.4}
    assert asked == ["z/OS 3.2 SC14-7315-70\nSample Manual\nA > B"]
    assert [p.id for p in written] == [c.chunk_id for c in chunks]
    assert stored("bm25") == [passage] * 7
    assert stored("bm25_headings") == [{1: 1.6, 2: 0.7, 3: 0.4}] + [passage] * 6


def test_every_point_stores_its_place_in_its_documents_reading_order(tmp_path):
    """reading_position is the chunk's index in its document's make_chunks output: 0..n-1 per
    document, whatever its sections, pages, tables, messages or kind (PDF manual, member
    library, Markdown, plain text). The expected list is range(n), not read back from the code;
    the per-section ordinal of the chunk key is a different number and stays as it was."""
    from rosetta.ingest.qdrant_io import upsert_chunks
    from tests.helpers_generated_documents import generated_documents

    class UpsertRecordingClient(RecordingClient):
        def __init__(self):
            super().__init__()
            self.upserted_points = []

        def upsert(self, collection_name, *, points, wait=True):
            self.upserted_points.extend(points)
            return True

    differs = 0
    for parsed, chunks in generated_documents(tmp_path).values():
        client = UpsertRecordingClient()
        upsert_chunks(client, _settings(4, batch_size=16), parsed, chunks,
                      [([0.1] * 4, ([1], [1.0]))] * len(chunks))
        payloads = [p.payload for p in client.upserted_points]
        assert [p["reading_position"] for p in payloads] == list(range(len(chunks)))
        assert [str(p.id) for p in client.upserted_points] == [c.chunk_id for c in chunks]
        differs += [c.ordinal for c in chunks] != list(range(len(chunks)))
    # Sections restart their ordinals at 0, so in most documents the two numbers differ.
    assert differs >= 4


def test_a_chunk_built_outside_the_chunker_stores_no_reading_position():
    """Only make_chunks knows a chunk's place; a point without one is left to the expansion that
    needs no stored order (docs/agent.md, neighbour expansion)."""
    from rosetta.ingest.chunk import Chunk
    from rosetta.ingest.ibm_pdf import ParsedDoc
    from rosetta.ingest.payload import point_payload

    parsed = ParsedDoc(path="manual.pdf", doc_id="SC14-7315-70", sha256="abc123", vendor="IBM",
                       product="z/OS", version="3.2", title="Sample Manual", page_count=10)
    chunk = Chunk(chunk_id="00000000-0000-0000-0000-000000000001", doc_id="SC14-7315-70",
                  heading_path="", page_start=1, page_label="1-1", chunk_type="narrative",
                  text="Body.", message_ids=[], members=[], ordinal=0)
    assert "reading_position" not in point_payload(parsed, chunk, "rules")


def test_physical_page_span_round_trips_payload_to_citation():
    from rosetta.agent.answer import parse_answer
    from rosetta.ingest.chunk import make_chunks
    from rosetta.ingest.ibm_pdf import ParsedDoc
    from rosetta.ingest.qdrant_io import upsert_chunks
    from rosetta.retrieve.query import _to_hit
    from tests.fakes import make_evidence

    class UpsertRecordingClient(RecordingClient):
        def __init__(self):
            super().__init__()
            self.upserted_points = []

        def upsert(self, collection_name, *, points, wait=True):
            self.upserted_points.extend(points)
            return True

    def cite_for(labels):
        parsed = ParsedDoc(
            path="WX10-0001-00.pdf", doc_id="WX10-0001-00", sha256="ab" * 32, vendor="unknown",
            title="Widget Guide", toc=[[1, "Chapter 1. Widgets", 1]], page_count=3,
        )
        chunks = make_chunks(parsed, ["Alpha widget text.", "Beta widget text.", "Gamma widget text."], labels)
        assert len(chunks) == 1
        client = UpsertRecordingClient()
        upsert_chunks(client, _settings(4), parsed, chunks, [([0.1] * 4, ([1], [1.0]))])
        (point,) = client.upserted_points
        assert (point.payload["page_start"], point.payload["page_end"]) == (0, 2)
        hit = _to_hit(models.ScoredPoint(id=str(point.id), version=1, score=1.0, payload=point.payload), 1.0)
        copied = parse_answer(f"Answer.\n\nCitations:\n- {hit.cite}\n", make_evidence([hit.cite]))
        assert copied.citations == [hit.cite]
        return hit.cite

    assert cite_for(["", "", ""]) == "WX10-0001-00 Widget Guide, Chapter 1. Widgets, p. PDF 1–3"
    assert cite_for([None, "1", "2"]) == "WX10-0001-00 Widget Guide, Chapter 1. Widgets, p. PDF 1–3"
    assert cite_for(["7", "8", "9"]) == "WX10-0001-00 Widget Guide, Chapter 1. Widgets, p. 7–9"


def test_completion_code_round_trips_ingest_to_query_filter():
    """Only this hop (chunk -> stored payload -> filter value) proves the code is transported:
    an indexed field never written to the payload matches nothing."""
    from rosetta.ingest.chunk import make_chunks
    from rosetta.ingest.ibm_pdf import ParsedDoc
    from rosetta.ingest.qdrant_io import upsert_chunks
    from rosetta.retrieve.filters import build_filter, parse_query, query_kind

    class UpsertRecordingClient(RecordingClient):
        def __init__(self):
            super().__init__()
            self.upserted_points = []

        def upsert(self, collection_name, *, points, wait=True):
            self.upserted_points.extend(points)
            return True

    text = (
        "System completion codes\n\n"
        "0C4\nExplanation:\nA protection exception occurred during the operation.\n\n"
        "0C7\nA data exception occurred.\n"
    )
    parsed = ParsedDoc(
        path="SA99-0000-00.pdf", doc_id="SA99-0000-00", sha256="cd" * 32,
        vendor="unknown", title="Synthetic Code Manual",
        toc=((1, "System completion codes", 1),), page_count=1,
    )
    chunks = make_chunks(parsed, [text])
    client = UpsertRecordingClient()
    upsert_chunks(
        client, _settings(4), parsed, chunks, [([0.1] * 4, ([1], [1.0]))] * len(chunks)
    )

    # Stored: every entry the chunk carries, not just the first line.
    stored = {code for p in client.upserted_points for code in p.payload["system_codes"]}
    assert {"0C4", "0C7"} <= stored

    for query in ("What does abend S0C4 mean?", "abend 0C4", "abend 0C7"):
        ids = parse_query(query)
        assert query_kind(ids) == "identifier"
        clause = next(c for c in build_filter(ids).must if c.key == "system_codes")
        assert set(clause.match.any) & stored, f"{query!r} filter cannot match stored codes"

    # The same code-shaped lines in an unlabelled section (an index page, a return-code
    # table) store nothing, so the prefilter cannot admit them.
    unlabelled = ParsedDoc(
        path="SA99-0001-00.pdf", doc_id="SA99-0001-00", sha256="ef" * 32,
        vendor="unknown", title="Synthetic Guide",
        toc=((1, "Return codes", 1),), page_count=1,
    )
    other = make_chunks(unlabelled, [text.replace("Explanation:\n", "")])
    client = UpsertRecordingClient()
    upsert_chunks(
        client, _settings(4), unlabelled, other, [([0.1] * 4, ([1], [1.0]))] * len(other)
    )
    assert client.upserted_points
    assert all(p.payload["system_codes"] == [] for p in client.upserted_points)


# --- bulk copy request sizing ---------------------------------

# Full-precision, negative and exponent floats: the longest JSON number forms.
_WORST_FLOATS = (-2.2250738585072014e-308, -1.2345678901234567e-05, -0.12345678901234568, 1.7976931348623157e308)
# Non-ASCII text: the transport sends UTF-8, the estimate counts ASCII escapes.
_MIXED_TEXT = "Z" + chr(0xFC) + "rich " + "".join(map(chr, (0x5E9, 0x5DC, 0x5D5, 0x5DD))) + " " + chr(0x1F600) + " "


def _worst_point(i: int, dim: int, nnz: int = 64) -> models.PointStruct:
    dense = [_WORST_FLOATS[(i + k) % len(_WORST_FLOATS)] for k in range(dim)]
    return models.PointStruct(
        id=f"00000000-0000-4000-8000-{i:012d}",
        vector={
            "dense": dense,
            "bm25": models.SparseVector(
                indices=[4294967295 - k for k in range(nnz)], values=[_WORST_FLOATS[1]] * nnz
            ),
        },
        # Floats in 1e-05..1e-04 serialize as 0.00001 (longer than Python's
        # json module writes them): the payload is sized by the client's encoder.
        payload={"doc_id": f"D{i}", "text": _MIXED_TEXT * 20, "page_start": i, "f": [1e-05] * 2000},
    )


def _request_bytes(batch: list[models.PointStruct]) -> int:
    """qdrant-client's own REST body for an upsert of batch, as UTF-8 wire bytes."""
    from qdrant_client.http.api.points_api import jsonable_encoder

    return len(jsonable_encoder(models.PointsList(points=batch)).encode("utf-8"))


@pytest.mark.parametrize("dim", [32, 1024, 4096])
def test_point_estimate_bounds_the_client_request_body(dim):
    from rosetta.ingest.qdrant_io import estimate_point_bytes

    points = [_worst_point(i, dim) for i in range(3)]
    for point in points:
        assert estimate_point_bytes(point) >= _request_bytes([point])
    assert sum(estimate_point_bytes(p) for p in points) >= _request_bytes(points)


@pytest.mark.parametrize("dim", [32, 1024, 4096])
def test_byte_budget_batches_stay_under_budget_in_order(dim):
    from rosetta.ingest.qdrant_io import byte_bounded_batches, estimate_point_bytes

    budget = 1024 * 1024
    points = [_worst_point(i, dim) for i in range(40)]
    batches = byte_bounded_batches(points, budget)
    assert [p.id for batch in batches for p in batch] == [p.id for p in points]
    for index, batch in enumerate(batches):
        assert _request_bytes(batch) <= budget
        if index < len(batches) - 1:  # greedy: the next point did not fit
            nxt = batches[index + 1][0]
            assert sum(estimate_point_bytes(p) for p in batch) + estimate_point_bytes(nxt) > budget - 1024
    assert (len(batches) == 1) == (dim == 32)


def test_default_copy_budget_splits_a_4096_dim_scan_page_under_the_server_limit():
    """A 1000-point page at 4096 dimensions is ~52 MB of JSON; every request under the default
    budget stays below Qdrant's default 32 MiB limit with a margin."""
    from rosetta.ingest.qdrant_io import byte_bounded_batches, estimate_point_bytes

    settings = _settings(dim=4096)
    assert settings.ingest_copy_request_bytes == 24 * 1024 * 1024
    point = _worst_point(0, 4096, nnz=200)
    assert settings.ingest_scan_page_size * estimate_point_bytes(point) > 32 * 1024 * 1024
    page = [point] * settings.ingest_scan_page_size
    batches = byte_bounded_batches(page, settings.ingest_copy_request_bytes)
    assert sum(len(b) for b in batches) == len(page)
    assert len(batches) > 1
    # Every batch of a uniform page is no larger than the first.
    assert _request_bytes(batches[0]) <= settings.ingest_copy_request_bytes


def test_a_point_over_the_copy_budget_fails_closed_before_any_batch():
    from rosetta.ingest.qdrant_io import PointTooLargeError, byte_bounded_batches

    small = _worst_point(0, 32)
    huge = models.PointStruct(id="00000000-0000-4000-8000-999999999999", vector={"dense": [0.0] * 32},
                              payload={"text": "x" * (1024 * 1024)})
    with pytest.raises(PointTooLargeError, match="copy request budget"):
        byte_bounded_batches([small, huge], 1024 * 1024)


class _CopyClient:
    def __init__(self, points, dim, trailing_empty_page=False):
        self.points = points
        self.dim = dim
        self.trailing_empty_page = trailing_empty_page
        self.dst: dict[str, models.PointStruct] = {}
        self.upserts: list[tuple[int, int, bool]] = []
        self.created = False

    def collection_exists(self, name):
        return name == "src" or (name == "dst" and self.created)

    def get_collection(self, _name):
        return SimpleNamespace(config=SimpleNamespace(params=SimpleNamespace(
            vectors={"dense": SimpleNamespace(size=self.dim)})), payload_schema={})

    def create_collection(self, _name, **_kwargs):
        self.created = True

    def scroll(self, name, *, limit, offset=None, scroll_filter=None, with_payload=True, with_vectors=False):
        stored = self.points if name == "src" else list(self.dst.values())
        start = int(offset or 0)
        page = stored[start:start + limit]
        if name == "src" and self.trailing_empty_page and page and start + limit == len(stored):
            return page, str(start + limit)  # a non-None offset at an exact page boundary
        return page, (str(start + limit) if start + limit < len(stored) else None)

    def upsert(self, _name, *, points, wait=True):
        self.upserts.append((len(points), _request_bytes(points), wait))
        self.dst.update({p.id: p for p in points})


@pytest.mark.parametrize(("count", "trailing_empty_page"), [(250, False), (200, True)])
@pytest.mark.parametrize("policy", [(1, 1, 1), (6, 3, 2)])
def test_clone_sizes_each_request_by_bytes_and_keeps_the_barrier(policy, count, trailing_empty_page):
    """1/1/1 pipelines all but the final barrier (also a single-point barrier after an empty
    trailing page); any other policy waits on every request."""
    from rosetta.ingest.qdrant_io import clone_collection

    dim = 4096
    points = [
        models.PointStruct(id=f"00000000-0000-4000-8000-{i:012d}", vector={"dense": [0.0] * dim},
                           payload={"doc_id": "D"})
        for i in range(count)
    ]
    client = _CopyClient(points, dim, trailing_empty_page)
    settings = _settings(dim=dim, ingest_scan_page_size=100, ingest_copy_request_bytes=1024 * 1024,
                         qdrant_shard_number=policy[0], qdrant_replication_factor=policy[1],
                         qdrant_write_consistency_factor=policy[2])
    clone_collection(client, settings, "src", "dst")

    assert set(client.dst) == {p.id for p in points}
    assert all(size <= 1024 * 1024 for _, size, _ in client.upserts)
    assert len(client.upserts) > 3  # more requests than the scan pages
    waits = [w for _, _, w in client.upserts]
    if policy == (1, 1, 1):
        assert waits[-1] is True and not any(waits[:-1])
    else:
        assert all(waits)



# ------------------------------------------------------------------ dense quantization

# The create request main sends for a 768-dimension collection, as the pinned client serializes
# it (exclude_unset, exclude_none). A literal: the default must not drift with this code.
_MAIN_CREATE_BODY_768 = (
    '{"vectors":{"dense":{"size":768,"distance":"Cosine","hnsw_config":{"m":16,"ef_construct":128},'
    '"quantization_config":{"scalar":{"type":"int8","quantile":0.99,"always_ram":true}},"on_disk":true}},'
    '"on_disk_payload":true,"sparse_vectors":{"bm25":{"index":{"on_disk":true},"modifier":"idf"},'
    '"bm25_headings":{"index":{"on_disk":true},"modifier":"idf"}}}'
)


def _create_body(created: dict) -> str:
    """The body the pinned client sends for these create_collection arguments."""
    from qdrant_client.http.api.collections_api import jsonable_encoder

    assert set(created) == {"vectors_config", "sparse_vectors_config", "on_disk_payload"}
    return jsonable_encoder(models.CreateCollection(
        vectors=created["vectors_config"], sparse_vectors=created["sparse_vectors_config"],
        on_disk_payload=created["on_disk_payload"],
    ))


@pytest.mark.parametrize("overrides", [{}, {"dense_quantization": "scalar_int8"}], ids=["unset", "scalar_int8"])
def test_the_default_create_request_is_byte_identical_to_the_int8_one(overrides, monkeypatch):
    monkeypatch.delenv("DENSE_QUANTIZATION", raising=False)
    client = RecordingClient(exists=False)
    ensure_collection(client, _settings(768, **overrides))
    assert _create_body(client.created) == _MAIN_CREATE_BODY_768


def test_turboquant_bits4_changes_only_the_dense_quantization_of_the_create_request():
    import json

    client = RecordingClient(exists=False)
    ensure_collection(client, _settings(768, dense_quantization="turboquant_bits4"))
    expected = json.loads(_MAIN_CREATE_BODY_768)
    expected["vectors"]["dense"]["quantization_config"] = {"turbo": {"bits": "bits4", "always_ram": True}}
    assert json.loads(_create_body(client.created)) == expected


def test_a_bad_dense_quantization_is_refused_by_the_settings():
    from pydantic import ValidationError

    for value in ("turbo4", "bits4", "int8", "TURBOQUANT_BITS4", ""):
        with pytest.raises(ValidationError):
            _settings(768, dense_quantization=value)


@pytest.mark.parametrize("form", ["scalar_int8", "turboquant_bits4"])
def test_the_real_client_in_local_mode_stores_and_reads_back_each_form(form):
    """Local mode keeps the config it was given; it neither quantizes nor validates like a
    server, so this proves the client models and the read-back, not the server's acceptance."""
    from contextlib import closing

    from qdrant_client import QdrantClient

    from rosetta.ingest.qdrant_io import collection_vector_configs, dense_quantization_form

    with closing(QdrantClient(":memory:")) as client:
        vectors, sparse = collection_vector_configs(8, form)
        client.create_collection("c", vectors_config=vectors, sparse_vectors_config=sparse, on_disk_payload=True)
        stored = client.get_collection("c").config.params.vectors["dense"]
        assert stored.quantization_config == vectors["dense"].quantization_config
        assert (stored.size, stored.distance) == (8, models.Distance.COSINE)
        assert dense_quantization_form(client, "c") == form


def _reader(quantization_config):
    dense = SimpleNamespace(size=8, quantization_config=quantization_config)
    return SimpleNamespace(get_collection=lambda _name: SimpleNamespace(
        config=SimpleNamespace(params=SimpleNamespace(vectors={"dense": dense}))))


@pytest.mark.parametrize("config", [
    None,
    models.BinaryQuantization(binary=models.BinaryQuantizationConfig(always_ram=True)),
    models.TurboQuantization(turbo=models.TurboQuantQuantizationConfig(bits=models.TurboQuantBitSize.BITS2)),
    models.TurboQuantization(turbo=models.TurboQuantQuantizationConfig()),
    models.ProductQuantization(product=models.ProductQuantizationConfig(compression=models.CompressionRatio.X16)),
], ids=["none", "binary", "turbo-bits2", "turbo-unset", "product"])
def test_any_other_form_reads_as_unknown(config):
    from rosetta.ingest.qdrant_io import dense_quantization_form

    assert dense_quantization_form(_reader(config), "c") is None


def test_an_unreadable_config_reads_as_unknown_and_int8_of_any_quantile_as_int8():
    from rosetta.ingest.qdrant_io import dense_quantization_form

    def down(_name):
        raise ConnectionError("peer down")

    assert dense_quantization_form(SimpleNamespace(get_collection=down), "c") is None
    other_quantile = models.ScalarQuantization(scalar=models.ScalarQuantizationConfig(
        type=models.ScalarType.INT8, quantile=0.95))
    assert dense_quantization_form(_reader(other_quantile), "c") == "scalar_int8"



# ------------------------------------------------------------------ copy passthrough

_HEBREW = "".join(chr(c) for c in (0x5E9, 0x5DC, 0x5D5, 0x5DD))


def _awkward_points(count: int, dim: int = 8, start: int = 0) -> list[dict]:
    """Stored points as the server returns them, with payloads a re-encode could alter or a
    naive splitter could misread."""
    import uuid

    points = []
    for i in range(start, start + count):
        payload = {
            "doc_id": f"d{i}",
            "text": 'a "quoted" },{"id":1} [x] {y} \\ ' + _HEBREW + " \x01 tail\\",
            "big": 2**63 - 1, "neg": -(2**62), "exp": 1.5e-300, "huge": 1e300, "zero": -0.0,
            "nested": {"refs": [{"id": 7, "vector": [1, 2]}, {"id": "x"}], "deep": {"k": [[], {}]}},
            "empty": [], "none": None, "flags": [True, False, None], "members": ["A]", "{B", '"'], "close": ["]"],
        }
        point_id: int | str = i if i % 3 == 0 else str(uuid.uuid5(uuid.NAMESPACE_URL, f"pt|{i}"))
        points.append({"id": point_id, "payload": payload, "vector": {
            "bm25": {"indices": [1, 4294967295 - i], "values": [0.5, 3.25e-05]},
            "dense": [((-1) ** k) * (k + 1) * 1.0000001e-03 for k in range(dim)]}})
    return points


def _server_json(value) -> bytes:
    import json

    return json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _scroll_body(points, next_offset=None) -> bytes:
    return _server_json({"result": {"points": points, "next_page_offset": next_offset}, "status": "ok",
                         "time": 0.0012})


@pytest.mark.parametrize(("body", "reason"), [
    (b'{"result":{"points":[],"next_page_offset":null},"status":"ok","time":0.1,"extra":1}', "envelope"),
    (b'{"result":{"points":[{"payload":{},"id":1,"vector":{}}],"next_page_offset":null},"status":"ok"}',
     "point"),
    (b'{"result":{"points":[{"id":1,"vector":[1.0]}],"next_page_offset":null},"status":"ok"}', "point"),
    ((b'{"result":{"points":[{"id":1,"vector":{}}, {"id":2,"vector":{}}],"next_page_offset":null},'
      b'"status":"ok"}'), "point"),
], ids=["envelope-key", "id-not-first", "unnamed-vector", "whitespace"])
def test_split_points_refuses_shapes_it_was_not_proven_on(body, reason):
    from rosetta.ingest.copy_passthrough import Unproven, parse_scroll

    with pytest.raises(Unproven) as caught:
        parse_scroll(body)
    assert caught.value.reason == reason


def test_raw_batches_pack_exact_bytes_in_order_under_the_budget():
    """Requests carry every point's own bytes, in order, each under the budget by its exact
    size; a point that cannot fit one request alone gives no batches."""
    import json

    from rosetta.ingest.copy_passthrough import parse_scroll

    points = _awkward_points(9, dim=64)
    page = parse_scroll(_scroll_body(points))
    budget = 3 * max(b - a for a, b in page.spans)
    batches = page.batches(budget)
    assert batches is not None and len(batches) == 3
    assert [p for batch in batches for p in json.loads(batch.body)["points"]] == points
    assert all(len(batch.body) <= budget for batch in batches)
    assert sum(batch.count for batch in batches) == 9
    assert json.loads(batches[-1].tail().body) == {"points": [points[-1]]}
    assert page.batches(max(b - a for a, b in page.spans) + 12) is None


class _QdrantRest:
    """A Qdrant REST endpoint over httpx.MockTransport: scroll, retrieve and upsert on named
    collections, answering in the server's compact JSON envelope. Records every request."""

    def __init__(self, src_points):
        import threading

        self.stores: dict[str, dict[str, dict]] = {"src": {str(p["id"]): p for p in src_points}}
        self.requests: list = []
        self.writes: list[tuple[str, int, str]] = []
        self.fail_writes = False
        self.stage_fields: dict = {}
        self._lock = threading.Lock()

    def client(self, **kwargs):
        import httpx
        from qdrant_client import QdrantClient

        return QdrantClient(url="https://qdrant.test:6333", api_key="k", check_compatibility=False,
                            transport=httpx.MockTransport(self.handle), **kwargs)

    def _ordered(self, name):
        return sorted(self.stores.setdefault(name, {}).values(), key=lambda p: str(p["id"]))

    @staticmethod
    def _shown(point, request):
        out = {"id": point["id"]}
        if request.get("with_payload"):
            out["payload"] = point.get("payload", {})
        if request.get("with_vector"):
            out["vector"] = point["vector"]
        out.update((k, v) for k, v in point.items() if k not in out and k not in ("payload", "vector"))
        return out

    def handle(self, request):
        import json

        import httpx

        with self._lock:
            self.requests.append(request)
            parts = request.url.path.strip("/").split("/")
            name = parts[1]
            body = json.loads(request.content) if request.content else {}
            if request.method == "PUT" and parts[2:] == ["points"] and self.fail_writes:
                return httpx.Response(500, json={"status": {"error": "injected"}, "time": 0})
            if request.method == "PUT" and parts[2:] == ["points"]:
                self.writes.append((name, len(body["points"]), request.url.params["wait"]))
                for point in body["points"]:
                    self.stores.setdefault(name, {})[str(point["id"])] = point
                status = "completed" if request.url.params["wait"] == "true" else "acknowledged"
                return httpx.Response(200, content=_server_json(
                    {"result": {"operation_id": len(self.writes), "status": status}, "status": "ok", "time": 0}))
            if parts[2:] == ["points", "scroll"]:
                ordered = self._ordered(name)
                ids = [str(p["id"]) for p in ordered]
                offset = body.get("offset")
                first = next((k for k, i in enumerate(ids) if i >= str(offset)), len(ids)) if offset is not None else 0
                page = ordered[first:first + body["limit"]]
                more = ordered[first + body["limit"]:first + body["limit"] + 1]
                return httpx.Response(200, content=_scroll_body(
                    [self._shown(p, body) for p in page], more[0]["id"] if more else None))
            if parts[2:] == ["points"]:
                store = self.stores.get(name, {})
                found = [self._shown(store[str(i)], body) for i in body["ids"] if str(i) in store]
                return httpx.Response(200, content=_server_json({"result": found, "status": "ok", "time": 0}))
            return httpx.Response(404, json={"status": {"error": "not emulated"}, "time": 0})


def test_passthrough_sends_the_clients_own_read_requests():
    """The passthrough's scroll and retrieve are the client's requests byte for byte (URL,
    query, headers including the api key, body); its upsert is the client's upsert request
    with the points' bytes as the body."""
    import json

    from rosetta.ingest.copy_passthrough import Passthrough

    server = _QdrantRest(_awkward_points(3))
    client = server.client()
    through = Passthrough.of(client)
    assert through.reason is None
    client.scroll("src", limit=2, with_payload=True, with_vectors=True, offset="o")
    through.scroll("src", limit=2, offset="o")
    client.retrieve("src", ["a", 3], with_payload=True, with_vectors=True)
    through.retrieve("src", ["a", 3])

    def seen(request):
        return request.method, str(request.url), sorted(request.headers.items()), request.content

    assert seen(server.requests[0]) == seen(server.requests[1])
    assert seen(server.requests[2]) == seen(server.requests[3])
    page = through.scroll("src", limit=3, offset=None)
    [batch] = page.batches(1 << 20)
    through.upsert("dst", batch, wait=False)
    client.upsert("dst", points=[models.PointStruct(id=1, vector={})], wait=False)
    raw, decoded = server.requests[-2:]

    def head(request):
        return request.method, str(request.url), sorted(
            (k, v) for k, v in request.headers.items() if k != "content-length")

    assert head(raw) == head(decoded) and raw.headers["api-key"] == "k"
    assert json.loads(raw.content) == {"points": _awkward_points(3)}


@pytest.mark.parametrize("response", [
    {"status_code": 500, "json": {"status": {"error": "boom"}}},
    {"status_code": 429, "json": {"status": {"error": "slow down"}}, "headers": {"Retry-After": "2"}},
], ids=["server-error", "rate-limited"])
def test_passthrough_reads_raise_what_the_client_raises(response):
    """A failed read is the client's own exception, never a fallback to the decoded path."""
    import httpx

    from rosetta.ingest.copy_passthrough import Passthrough

    server = _QdrantRest([])
    server.handle = lambda request: httpx.Response(**response)
    client = server.client()
    errors = []
    for read in (lambda: client.scroll("src", limit=1, with_payload=True, with_vectors=True),
                 lambda: Passthrough.of(client).scroll("src", limit=1, offset=None)):
        with pytest.raises(Exception) as caught:
            read()
        errors.append((type(caught.value), str(caught.value)))
    assert errors[0] == errors[1]


def _as_the_server_prints(body: bytes) -> bytes:
    """Python's JSON with its small numbers written as the pinned server writes them: 0.0000325
    and 1.5e-7 where Python prints 3.25e-05 and 1.5e-07."""
    import re

    def plain(number):
        sign, digit, more, zeros = number.groups()
        return sign + b"0." + b"0" * (int(zeros) - 1) + digit + (more or b"")

    body = re.sub(rb"(-?)(\d)(?:\.(\d+))?e-0([56])(?=[],])", plain, body)
    return re.sub(rb"e-0(\d)(?=[],])", rb"e-\1", body)


def test_a_seal_made_from_the_answers_text_is_the_seal_of_the_decoded_points(caplog):
    """Schema 1 through the REST client hashes the numbers as the server wrote them; the same
    pass over the client's decoded points gives the same seal, for stored 32-bit values of every
    magnitude and for a text it was not proven on, which it says once and reads decoded."""
    import json
    import random

    import httpx
    import numpy as np

    from rosetta.ingest.copy_passthrough import Unproven
    from rosetta.ingest.seal import _floats_as_json, data_seal

    changes = {
        "none": lambda point: None,
        "point": lambda point: point["payload"].update(vector={"a": 1}, wide=1),
        "vector": lambda point: point["vector"]["dense"].__setitem__(5, 1),
        "vector ": lambda point: point["vector"]["bm25"]["values"].__setitem__(0, 1),
    }
    for reason, change in changes.items():
        rng = random.Random(4096)
        points = [p for p in _awkward_points(12) if isinstance(p["id"], str)]
        for point in points:
            dense = [float(str(np.float32(rng.choice((1, -1)) * 10 ** rng.uniform(-9, 1)))) for _ in range(300)]
            point["vector"] = {"dense": [*dense, 0.0, -0.0, 1.0, 1e-4, 1e-05], "bm25": point["vector"]["bm25"]}
        change(points[5])
        server = _QdrantRest(points)
        answers: list[bytes] = []

        def handle(request, answer=server.handle, answers=answers):
            response = answer(request)
            answers.append(_as_the_server_prints(response.content))
            return httpx.Response(response.status_code, content=answers[-1])

        server.handle = handle
        client = server.client()
        decoded = SimpleNamespace(scroll=client.scroll, retrieve=client.retrieve)
        caplog.clear()
        with caplog.at_level("INFO", logger="ingest"):
            from_text, from_points = (
                data_seal(reader, "src", build_id="b", alias="a", physical="src", gen_fp="g",
                          corpus_fp="c", page_size=3) for reader in (client, decoded))
        said = [json.loads(m)["reason"] for m in caplog.messages if "seal_text" in m]
        assert said == [*([] if reason == "none" else [reason.strip()]), "client"], reason
        assert from_text == from_points and from_text["count"] == len(points) == 8
        assert any(b",0.00001]" in body for body in answers)  # not Python's 1e-05
    # Forms this server never writes are read and printed too: a closing zero, 17 digits. What is
    # no JSON number is refused, also where its digits and points add up: "" before "..5", "1.".
    assert _floats_as_json(b"0.50,-12.5,0.12345678901234567") == b"0.5,-12.5,0.12345678901234566"
    for text in (b"1.5,,..5", b"1.5,1."):
        with pytest.raises(Unproven):
            _floats_as_json(text)


def test_a_client_without_the_rest_transport_copies_decoded_and_says_why(caplog):
    from qdrant_client import QdrantClient

    from rosetta.ingest.copy_passthrough import Passthrough

    with caplog.at_level("INFO", logger="ingest"):
        reasons = [Passthrough.of(c).reason for c in (
            object(), QdrantClient(location=":memory:"),
            QdrantClient(url="http://qdrant.test:6333", prefer_grpc=True, check_compatibility=False))]
    assert reasons == ["client"] * 3
    assert caplog.messages == ['{"action": "copy_passthrough", "result": "decoded", "reason": "client"}'] * 3


# ------------------------------------------------------------------ direct writes


def _mixed_points() -> list:
    """Named dense and sparse vectors, an integer and a UUID id, a point with no payload."""
    sparse = models.SparseVector(indices=[1, 4294967295], values=[0.5, 3.25e-05])
    return [
        models.PointStruct(id=7, vector={"dense": [0.1, -2.5e-07, 3.0], "bm25": sparse},
                           payload={"text": 'a "q" ' + _HEBREW, "n": 2**63 - 1}),
        models.PointStruct(id="5c0e4a52-8d4e-4a37-9d38-1f0d3f1c2b9a", vector={"dense": [0.0, 1.0, -1.0], "bm25": sparse}),
    ]


def test_a_direct_write_is_the_clients_upsert_request_without_the_inspection(monkeypatch):
    """With the key on, a write sends exactly the request client.upsert sends (method, URL and
    query, headers, body bytes) and the client's local-inference inspection never runs. A client
    pin bump that changes either request fails here."""
    from qdrant_client.embed.type_inspector import Inspector

    from rosetta.ingest.qdrant_io import upsert_points

    server = _QdrantRest([])
    client = server.client()
    client.upsert("dst", points=_mixed_points(), wait=False)
    inspected = []
    monkeypatch.setattr(Inspector, "inspect", lambda self, points: inspected.append(points) or False)
    upsert_points(client, "dst", _mixed_points(), wait=False, direct=True)
    today, direct = server.requests

    def seen(request):
        return request.method, str(request.url), sorted(request.headers.items()), request.content

    assert seen(direct) == seen(today) and not inspected


@pytest.mark.parametrize("case", ["local-mode", "pin-bump"])
def test_a_client_it_cannot_write_directly_through_writes_as_before_and_says_why(monkeypatch, caplog, case):
    """Local mode, or the pinned client's internals moved: every write goes through
    client.upsert, nothing raises, and one line per client names the reason."""
    from qdrant_client import QdrantClient

    from rosetta.ingest import qdrant_io
    from rosetta.ingest.qdrant_io import collection_vector_configs

    if case == "local-mode":
        client = QdrantClient(location=":memory:")
        vectors, sparse = collection_vector_configs(3)
        client.create_collection("dst", vectors_config=vectors, sparse_vectors_config=sparse)
    else:
        server = _QdrantRest([])
        client = server.client()

        def moved(_client):
            raise AttributeError("_client")

        monkeypatch.setattr(qdrant_io, "rest_remote", moved)
    with caplog.at_level("INFO", logger="ingest"):
        qdrant_io.upsert_points(client, "dst", _mixed_points()[:1], wait=True, direct=True)
        qdrant_io.upsert_points(client, "dst", _mixed_points()[1:], wait=True, direct=True)
    reason = "client" if case == "local-mode" else "pin"
    assert caplog.messages == [f'{{"action": "direct_writes", "result": "client_upsert", "reason": "{reason}"}}']
    assert client.count("dst").count == 2 if case == "local-mode" else len(server.stores["dst"]) == 2


@pytest.mark.parametrize("client_of", ["ingest", "page-worker"])
def test_uncompressed_reads_ask_every_request_of_the_ingest_clients_for_identity(monkeypatch, client_of):
    """With the key on, the ingest process's client and each page worker's client send the
    agent's Accept-Encoding: identity on every request (the copy passthrough's reads included,
    which are built from the same client)."""
    from rosetta.ingest import page_workers, run_ingest

    settings = _settings(qdrant_url="http://127.0.0.1:9", ingest_uncompressed_reads=True)
    if client_of == "ingest":
        monkeypatch.setattr(run_ingest, "_worker_qdrant", None)
        client = run_ingest._get_qdrant(settings)
    else:
        monkeypatch.setattr(page_workers, "_client", None)
        monkeypatch.setattr(page_workers, "_settings", settings)
        client = page_workers.worker_client()
    request = client.http.client._client.build_request("POST", "http://127.0.0.1:9/collections/c/points/scroll")
    assert request.headers["accept-encoding"] == "identity"


def test_a_page_worker_writes_no_line_for_each_request_to_the_store(monkeypatch, caplog):
    """The store's client, httpx, writes one at INFO; the helper processes leave it out as the run itself does."""
    from rosetta.ingest import page_workers

    monkeypatch.setattr("rosetta.logs.configure_logging", lambda: None)  # it would take caplog's handler away
    monkeypatch.setattr(page_workers, "_settings", None)
    monkeypatch.setattr(page_workers, "_exit_with_parent", lambda parent: None)
    with caplog.at_level("INFO"):
        logging.getLogger("httpx").setLevel(logging.NOTSET)
        page_workers._init_worker(_settings(), logging.INFO)
        for name in ("httpx", "ingest"):
            logging.getLogger(name).info("HTTP Request: POST")
    assert [record.name for record in caplog.records] == ["ingest"]


def _copy(server, monkeypatch, branch, **overrides):
    """Run the staging copy of src into dst on the emulated server through one branch."""
    from concurrent.futures import ThreadPoolExecutor

    from rosetta.ingest import page_workers, stage_timing
    from rosetta.ingest.qdrant_io import _copy_points

    client = server.client()
    policy = (1, 1, 1) if branch == "serial" else (None, None, None)
    settings = _settings(ingest_scan_page_size=100, ingest_copy_request_bytes=1 << 20,
                         qdrant_shard_number=policy[0], qdrant_replication_factor=policy[1],
                         qdrant_write_consistency_factor=policy[2], **overrides)
    streams = 1
    if branch == "fanned":
        monkeypatch.setattr(page_workers, "_new_pool", lambda workers: ThreadPoolExecutor(2))
        monkeypatch.setattr(page_workers, "worker_client", lambda: client)
        streams = 2
    with stage_timing.stage("copy") as stage:
        want, _written, _workers, _started = _copy_points(client, settings, "src", "dst", streams)
    server.stage_fields = dict(stage.fields)
    return want


@pytest.mark.parametrize("branch", ["serial", "pipelined", "fanned"])
def test_the_passthrough_copy_writes_what_the_decoded_copy_writes(monkeypatch, caplog, branch):
    """Every branch copies each point unchanged through raw requests only (one read per page,
    no decoded re-read), with the branch's own acknowledgements: on 1/1/1 every write but the
    last is wait=false, elsewhere every write waits."""
    points = _awkward_points(250, dim=256)
    decoded, raw = _QdrantRest(points), _QdrantRest(points)
    import json

    with caplog.at_level("INFO", logger="ingest"):
        want_decoded = _copy(decoded, monkeypatch, branch)
        want_raw = _copy(raw, monkeypatch, branch, ingest_copy_passthrough=True)
    assert not [m for m in caplog.messages if "copy_passthrough" in m]
    assert want_raw == want_decoded == set(raw.stores["src"])
    assert raw.stores["dst"] == decoded.stores["dst"] == raw.stores["src"]
    assert raw.stage_fields["passthrough_fallbacks"] == 0 and "passthrough_fallbacks" not in decoded.stage_fields
    reads = [r for r in raw.requests if r.method == "POST"]
    assert len(reads) == 3 + (3 if branch == "fanned" else 0)  # pages (+ the parent's id scroll)
    shown = {"with_payload": True, "with_vector": True}
    for put in (r for r in raw.requests if r.method == "PUT"):  # the server's own point bytes
        ids = [str(p["id"]) for p in json.loads(put.content)["points"]]
        assert put.content == b'{"points":[' + b",".join(
            _server_json(_QdrantRest._shown(raw.stores["src"][i], shown)) for i in ids) + b"]}"
    for server in (decoded, raw):
        waits = [w for _, _, w in server.writes]
        assert waits == (["false"] * (len(waits) - 1) + ["true"] if branch == "serial" else ["true"] * len(waits))


@pytest.mark.parametrize("branch", ["pipelined", "fanned"])
def test_a_page_the_passthrough_was_not_proven_on_is_copied_decoded_from_there_on(monkeypatch, caplog, branch):
    """A stored point with a field outside the proven keys: that page is read again by the
    client's call (scroll with one stream, retrieve in a copy stream) and the rest of the copy
    stays decoded, with one log line naming the class and one fallback in the stage line; the
    copy is complete."""
    points = _awkward_points(250, dim=16)
    ordered = sorted(points, key=lambda p: str(p["id"]))
    ordered[150]["order_value"] = 3
    server = _QdrantRest(points)
    with caplog.at_level("INFO", logger="ingest"):
        want = _copy(server, monkeypatch, branch, ingest_copy_passthrough=True)
    assert [m for m in caplog.messages if "copy_passthrough" in m] == [
        '{"action": "copy_passthrough", "result": "decoded", "reason": "point"}']
    assert server.stage_fields["passthrough_fallbacks"] == 1
    assert want == set(server.stores["src"]) == set(server.stores["dst"])
    del ordered[150]["order_value"]
    assert server.stores["dst"] == server.stores["src"]
    if branch == "pipelined":
        scrolls = [r for r in server.requests if r.url.path.endswith("/scroll")]
        assert len(scrolls) == 4  # page 2 read raw, then again decoded; page 3 decoded
    else:
        retrieves = [r for r in server.requests if r.method == "POST" and r.url.path.endswith("/points")]
        assert len(retrieves) == 4  # three pages, the fallen-back one twice


def test_a_failed_passthrough_write_fails_the_copy(monkeypatch):
    """A server error on a forwarded write is raised as the client raises it, never skipped."""
    from qdrant_client.http.exceptions import UnexpectedResponse

    server = _QdrantRest(_awkward_points(50, dim=8))
    server.fail_writes = True
    with pytest.raises(UnexpectedResponse):
        _copy(server, monkeypatch, "serial", ingest_copy_passthrough=True)
