"""Prompt packing preserves atomic code/table units.

Fixtures are original synthetic text. A cap that cuts a JCL statement mid-card would ship a
partial statement as a complete excerpt, so every test asserts whole units or explicit
omission, never suffix presence."""

from __future__ import annotations

import functools
import json
import random
import sys
from collections import Counter

import httpx2
import pytest

from rosetta.agent.answer import (
    _LEADING_MARKER,
    _TRUNCATED_SUFFIX,
    PromptBudgetExceeded,
    build_chat_messages,
    build_messages,
    parse_answer,
    priced_excerpt_tokens,
)
from rosetta.agent.tokenizer import (
    FallbackTokenizer,
    PromptWindowExceededError,
    VllmTokenizer,
    estimate_tokens,
)
from rosetta.config import Settings
from rosetta.ingest.chunk import UnitSpan, units_for_text
from rosetta.ingest.ibm_pdf import ParsedDoc
from rosetta.ports import ChatMessage
from rosetta.retrieve.query import SearchHit
from tests.fakes import settings_kw
from tests.helpers_agent_local import agent_client

# Three JCL statements; the second carries a `//  ` continuation card.
JCL_TEXT = (
    "//JOB1   JOB (ACCT),'TEST',CLASS=A\n"
    "//STEP1  EXEC PGM=IEFBR14\n"
    "//       PARM1=ALPHA,PARM2=BETA\n"
    "//STEP2  EXEC PGM=SORT"
)
JCL_STMT1 = "//JOB1   JOB (ACCT),'TEST',CLASS=A"
JCL_STMT2 = "//STEP1  EXEC PGM=IEFBR14\n//       PARM1=ALPHA,PARM2=BETA"

TABLE_TEXT = (
    "Command    Function\n"
    "D A,L      Display active units\n"
    "D U,,,ALL  Display all units\n"
    "V ONLINE   Vary device online"
)
TABLE_HEADER = "Command    Function"

REXX_TEXT = "/* REXX */\nsay 'hello';\nx = 1 + 2;\nsay x"


def _hit(text: str, chunk_type: str = "syntax", units=None, index: str = "c1", page: str = "1") -> SearchHit:
    """Shape-valid synthetic cite (`SA22-0000-00 ... p. 1-<page>`) so the
    citation-eligibility tests exercise the allowlist, not the shape gate."""
    kwargs = {}
    if units != "absent":
        kwargs["units"] = units
    cite = f"SA22-0000-00 Synthetic Reference, H, p. 1-{page}"
    return SearchHit(
        chunk_id=index,
        score=1.0,
        cite=cite,
        heading="H",
        text=text,
        doc_id="SA22-0000-00",
        title="Synthetic Reference",
        page_label=f"1-{page}",
        chunk_type=chunk_type,
        message_ids=(),
        **kwargs,
    )


CHAPTER, TOPIC = "Chapter 4. Copying data sets", "LISTDATA"


def _in_chapter(text: str, heading: str = f"{CHAPTER} > {TOPIC}") -> SearchHit:
    return _hit(text).model_copy(update={"heading": heading})


# The per-excerpt source-metadata line these (product-less) fixture hits render.
_META_LEN = len("\nSource product: unknown; version: unknown")
_FRAME_LEN = len("<retrieved-excerpt>\n") + len("\n</retrieved-excerpt>")


def _excerpt_body(prepared, index: int = 1) -> str:
    user_text = prepared.messages[1].content
    marker = f"[{index}]"
    start = user_text.index(marker)
    end = user_text.index("\n</retrieved-excerpt>", start)
    return user_text[start:end]


# Per-chunk caps: whole units or explicit omission (fallback detector when no spans).


def test_per_chunk_cap_never_splits_jcl_statement():
    cap = len(JCL_STMT1) + 10  # mid-statement-2 by construction
    assert cap < len(JCL_STMT1) + 1 + len(JCL_STMT2)
    prepared = build_messages("q", [_hit(JCL_TEXT)], max_chunk_chars=cap)
    body = _excerpt_body(prepared)
    assert JCL_STMT1 in body
    assert "//STEP1" not in body  # no fragment of statement 2
    assert body.rstrip().endswith(_TRUNCATED_SUFFIX.strip())
    entry = prepared.evidence.entries[0]
    assert entry.truncated is True
    assert entry.units_total == 3
    assert entry.units_retained == 1
    assert entry.included_chars == len(JCL_STMT1)


def test_per_chunk_cap_keeps_table_header_and_whole_rows():
    cap = len(TABLE_HEADER) + 1 + len("D A,L      Display active units") + 6
    prepared = build_messages(
        "q", [_hit(TABLE_TEXT, chunk_type="table")], max_chunk_chars=cap
    )
    body = _excerpt_body(prepared)
    assert TABLE_HEADER in body
    assert "D A,L      Display active units" in body
    assert "D U,,," not in body
    entry = prepared.evidence.entries[0]
    assert (entry.units_total, entry.units_retained) == (4, 2)


def test_chunk_too_small_for_first_unit_is_omitted():
    prepared = build_messages("q", [_hit(JCL_TEXT)], max_chunk_chars=10)
    assert prepared.evidence.entries == ()
    assert prepared.evidence.omitted_indices == (1,)


def test_narrative_keeps_character_truncation():
    prose = "Background: " + "word " * 500
    prepared = build_messages(
        "q", [_hit(prose, chunk_type="narrative")], max_chunk_chars=100
    )
    body = _excerpt_body(prepared)
    assert body.rstrip().endswith(_TRUNCATED_SUFFIX.strip())
    entry = prepared.evidence.entries[0]
    assert (entry.units_total, entry.units_retained) == (0, 0)


def test_persisted_spans_drive_packing():
    spans = units_for_text(JCL_TEXT)
    assert len(spans) == 3
    assert all(isinstance(s, UnitSpan) for s in spans)
    hit = _hit(JCL_TEXT, units=tuple((s.start, s.end, s.kind) for s in spans))
    prepared = build_messages("q", [hit], max_chunk_chars=10000)
    entry = prepared.evidence.entries[0]
    assert entry.truncated is False
    assert (entry.units_total, entry.units_retained) == (3, 3)


# Total-budget remainder and tokenizer verification trims.


def test_budget_remainder_packs_whole_units_then_stops():
    lines = [f"//S{i:02d} EXEC PGM=P{i:02d},PARM=ABCDEFGHIJ" for i in range(12)]
    text = "\n".join(lines)
    lead = _hit("Intro sentence.", chunk_type="narrative", index="c0")
    hit = _hit(text, index="c1")
    lead_len = (
        len("[1] SA22-0000-00 Synthetic Reference, H, p. 1-1")
        + _META_LEN
        + _FRAME_LEN
        + 1
        + len("Intro sentence.")
    )
    full = len("[2] SA22-0000-00 Synthetic Reference, H, p. 1-1") + _META_LEN + _FRAME_LEN + 1 + len(text)
    room = lead_len + 300 + _FRAME_LEN  # remainder > 200 guard, but short of the full hit
    assert 200 < room - lead_len < full
    prepared = build_messages("q", [lead, hit], max_context_chars=room)
    assert prepared.evidence.omitted_indices == ()
    entry = prepared.evidence.entries[1]
    assert entry.truncated is True
    assert entry.units_total == 12
    assert 1 <= entry.units_retained < 12
    shipped = _excerpt_body(prepared, 2)[: -len(_TRUNCATED_SUFFIX)].splitlines()
    assert shipped[0].startswith("[2] ")
    assert shipped[1].startswith("Source product: ")
    assert shipped[2:] and all(line in lines for line in shipped[2:])


# Final budget compliance: raise, verify, or explicitly estimate.


class _HugeTokenizer:
    remote_confirmed = False

    def count_messages(self, messages, *, reasoning_effort=None) -> int:
        return 10**9


class _TwoPhaseTokenizer:
    """First count explodes (forces trims), later counts fit: evidence can
    empty while fixed content still fits — no raise, explicit estimate."""

    remote_confirmed = False

    def __init__(self):
        self.calls = 0

    def count_messages(self, messages, *, reasoning_effort=None) -> int:
        self.calls += 1
        return 10**9 if self.calls == 1 else 5


class _RemoteOkTokenizer:
    remote_confirmed = True

    def count_messages(self, messages, *, reasoning_effort=None) -> int:
        return 5


# Pinned to the budget the windows were drawn against, independent of app defaults.
_MECHANICS_BUDGET = {
    "llm_reserved_output_tokens": 1536,
    "llm_thinking_reserve_tokens_simple": 0,
    "llm_thinking_reserve_tokens_complex": 1000,
    "llm_max_chunk_tokens_narrative": 350,
}


def _tokenizer_settings(**overrides):
    from rosetta.config import Settings

    return Settings(**settings_kw(**{**_MECHANICS_BUDGET, **overrides}))


@pytest.mark.parametrize("chat,order", [(False, "retrieval"), (True, "stable_cache")])
def test_final_recount_keeps_the_selected_reasoning_template(chat, order):
    """Removing the last excerpt still needs a count with this request's effort."""
    bodies = []

    def count(request):
        bodies.append(json.loads(request.content))
        return httpx2.Response(200, json={"count": 10**9 if len(bodies) == 1 else 10})

    with httpx2.Client(transport=httpx2.MockTransport(count)) as client:
        tokenizer = VllmTokenizer("http://synthetic/v1", "reasoning", client=client)
        source = [ChatMessage(role="user", content="Original synthetic question")] if chat else "Original synthetic question"
        build = build_chat_messages if chat else build_messages
        prepared = build(source, [_hit(JCL_TEXT)], tokenizer=tokenizer,
                         settings=_tokenizer_settings(), order=order, reasoning_effort="low")
    assert len(bodies) == 2
    assert all(body["chat_template_kwargs"] == {"reasoning_effort": "low", "enable_thinking": True}
               for body in bodies)
    assert bodies[-1]["messages"] == [message.model_dump() for message in prepared.messages]
    assert prepared.budget_verified
    assert all(entry.included_chars == 0 for entry in prepared.evidence.entries)


def test_budget_verification_resumes_after_a_transient_tokenize_failure():
    from rosetta.agent.tokenizer import TOKENIZE_RETRY_AFTER_S

    now = [0.0]
    outage = [True]
    calls = []

    def count(request):
        calls.append(request)
        return httpx2.Response(503) if outage[0] else httpx2.Response(200, json={"count": 10})

    with httpx2.Client(transport=httpx2.MockTransport(count)) as client:
        tokenizer = VllmTokenizer("http://synthetic/v1", "reasoning", client=client, clock=lambda: now[0])
        settings = _tokenizer_settings()
        during = build_messages("Original synthetic question", [_hit(JCL_TEXT)],
                                tokenizer=tokenizer, settings=settings)
        outage[0] = False
        still_in_window = build_messages("Original synthetic question", [_hit(JCL_TEXT)],
                                         tokenizer=tokenizer, settings=settings)
        now[0] += TOKENIZE_RETRY_AFTER_S
        after = build_messages("Original synthetic question", [_hit(JCL_TEXT)],
                               tokenizer=tokenizer, settings=settings)
    assert (during.budget_verified, still_in_window.budget_verified, after.budget_verified) == (
        False, False, True,
    )
    assert len(calls) == 2  # the failed count, then the probe that verified


def test_irreducible_fixed_overflow_raises_before_generation():
    """The budget error carries counts, never content."""
    settings = _tokenizer_settings()
    with pytest.raises(PromptBudgetExceeded) as exc_info:
        build_messages(
            "q", [_hit(JCL_TEXT)], tokenizer=_HugeTokenizer(), settings=settings
        )
    assert exc_info.value.used > exc_info.value.limit
    assert JCL_STMT1 not in str(exc_info.value)


def test_zero_excerpts_but_fitting_fixed_returns_empty_manifest():
    settings = _tokenizer_settings()
    prepared = build_messages(
        "q", [_hit(JCL_TEXT)], tokenizer=_TwoPhaseTokenizer(), settings=settings
    )
    assert prepared.evidence.entries == ()
    assert prepared.evidence.omitted_indices == (1,)
    assert prepared.budget_verified is False


class _CharCountTokenizer:
    remote_confirmed = True

    def count_messages(self, messages, *, reasoning_effort=None) -> int:
        return sum(len(m.content) for m in messages)


def test_verify_trim_snaps_to_statement_boundary():
    lines = [f"//S{i:02d} EXEC PGM=P{i:02d},PARM=ABCDEFGHIJ" for i in range(12)]
    hit = _in_chapter("\n".join([*lines[:3], CHAPTER, *lines[3:]]))  # the title of a page break inside is not sent
    tokenizer = _CharCountTokenizer()
    wide = _tokenizer_settings(llm_max_model_len=131072)
    full = tokenizer.count_messages(build_messages("q", [hit], tokenizer=tokenizer, settings=wide).messages)
    limit = full - 20  # a small overshoot lands inside the 12-statement body
    tight = _tokenizer_settings(llm_max_model_len=1536 + 128 + limit)
    prepared = build_messages("q", [hit], tokenizer=tokenizer, settings=tight, complexity="simple")
    assert prepared.budget_verified
    assert tokenizer.count_messages(prepared.messages) <= limit
    entry = prepared.evidence.entries[0]
    assert entry.truncated is True and 1 <= entry.units_retained < 12
    shipped = _supplied(prepared).removesuffix(_TRUNCATED_SUFFIX).splitlines()
    assert shipped == [line for line in hit.text[:entry.included_chars].splitlines() if line != CHAPTER]
    assert len(shipped) > 3 and all(line in lines for line in shipped)

    # A prefix excerpt without atomic units (narrative prose) trims the same way.
    prose = _hit("Background sentence. " * 60, chunk_type="narrative", units=())
    full = tokenizer.count_messages(build_messages("q", [prose], tokenizer=tokenizer, settings=wide).messages)
    tight = _tokenizer_settings(llm_max_model_len=1536 + 128 + full - 20)
    trimmed = build_messages("q", [prose], tokenizer=tokenizer, settings=tight, complexity="simple")
    assert trimmed.budget_verified and trimmed.evidence.entries[0].truncated is True
    assert tokenizer.count_messages(trimmed.messages) <= full - 20
    _assert_offsets_reconstruct(trimmed, prose)


def test_budget_verified_only_for_a_real_tokenizer_measurement():
    unverified = build_messages("q", [_hit(JCL_TEXT)], max_chunk_chars=10000)
    assert unverified.budget_verified is False
    assert len(unverified.evidence.entries) == 1
    settings = _tokenizer_settings()
    estimated = build_messages("q", [_hit(JCL_TEXT)], tokenizer=FallbackTokenizer(), settings=settings)
    assert estimated.budget_verified is False
    confirmed = build_messages("q", [_hit(JCL_TEXT)], tokenizer=_RemoteOkTokenizer(), settings=settings)
    assert confirmed.budget_verified is True


# Manifest wiring: omitted units are not citation-eligible.


def test_wholly_omitted_chunk_is_not_citation_eligible():
    """Citations follow the retained manifest, not retrieval rank."""
    lead = _hit("Intro sentence.", chunk_type="narrative", index="c0", page="1")
    hit1 = _hit(JCL_TEXT, index="c1", page="2")
    hit2 = _hit(REXX_TEXT, index="c2", page="3")
    lead_len = (
        len("[1] SA22-0000-00 Synthetic Reference, H, p. 1-1")
        + _META_LEN
        + _FRAME_LEN
        + 1
        + len("Intro sentence.")
    )
    header1 = "[2] SA22-0000-00 Synthetic Reference, H, p. 1-2"
    room = lead_len + len(header1) + _META_LEN + _FRAME_LEN + 1 + len(JCL_TEXT) + 1 + 10
    prepared = build_messages("q", [lead, hit1, hit2], max_context_chars=room)
    assert prepared.evidence.omitted_indices == (3,)
    assert prepared.evidence.cite_for_index(3) is None
    parsed = parse_answer(
        f"Answer text [2] and [3].\n\nCitations:\n{hit1.cite}\n{hit2.cite}",
        prepared.evidence,
    )
    assert parsed.citations == [hit1.cite]
    # The omitted chunk's block line is rejected as unmapped (bracket
    # inference only runs when no explicit citation survived).
    assert parsed.cites_rejected_unmapped == 1


def test_chat_path_matches_single_turn_on_units():
    messages = [ChatMessage(role="user", content="How do I run the sort?")]
    for order in ("retrieval", "stable_cache"):
        prepared = build_chat_messages(
            messages,
            [_hit(JCL_TEXT)],
            max_chunk_chars=len(JCL_STMT1) + 10,
            order=order,
        )
        assert "//STEP1" not in prepared.messages[-1].content, order
        assert prepared.evidence.entries[0].units_retained == 1, order


# Explicit error contract: 422 on JSON/chat, error event on streams — and never a
# model call.


class _NeverLLM:
    def chat(self, *args, **kwargs):
        raise AssertionError("model must not be called on budget overflow")

    async def chat_stream(self, *args, **kwargs):
        raise AssertionError("model must not be called on budget overflow")
        yield {}


class _RouteOvershootTokenizer:
    remote_confirmed = False

    def count_messages(self, messages, *, reasoning_effort=None) -> int:
        return 10**9


def _route_search(qdrant, embedder, collection, query, product=None, version=None,
                  limit=8, *args, **kwargs):
    hit = _hit(JCL_TEXT, index="c1", page="2")
    return [hit], "identifier", {"embed_ms": 1}


@pytest.fixture
def budget_client(monkeypatch, synthetic_pdf, servable_representation_gate):

    with agent_client(
        monkeypatch, llm=_NeverLLM(), search=_route_search,
        tokenizer=_RouteOvershootTokenizer(),
    ) as c:
        yield c


@pytest.mark.parametrize(
    "surface", ["answer-json", "answer-stream", "chat-stream"]
)
def test_budget_overflow_reports_the_fixed_contract_per_surface(budget_client, surface):
    import json

    if surface == "answer-json":
        resp = budget_client.post("/v1/answer", json={"query": "IEA500I"})
        assert resp.status_code == 422
        assert resp.json() == {
            "code": "prompt_budget_exceeded",
            "message": "prompt exceeds the model token budget",
        }
        resp = budget_client.post(
            "/v1/chat", json={"messages": [{"role": "user", "content": "IEA500I"}]}
        )
        assert resp.status_code == 422
        assert resp.json()["code"] == "prompt_budget_exceeded"
    elif surface == "answer-stream":
        resp = budget_client.post("/v1/answer?stream=true", json={"query": "IEA500I"})
        assert resp.status_code == 200
        names = [line[7:].strip() for line in resp.text.splitlines()
                 if line.startswith("event: ")]
        assert "error" in names and "final" not in names
    else:
        resp = budget_client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "IEA500I"}], "stream": True},
        )
        assert resp.status_code == 200
        frames = [line.strip() for line in resp.text.splitlines() if line.startswith("data: ")]
        assert len(frames) == 2
        assert json.loads(frames[0][6:])["error"]["code"] == "upstream_error"
        assert frames[1] == "data: [DONE]"


# Ingest and storage round-trip: span emission, payload persistence, parsing.


def test_make_chunks_emits_unit_spans_for_structured_and_prose():
    from rosetta.ingest.chunk import UNIT_ATOMIC, make_chunks

    parsed = ParsedDoc(
        path="manual.pdf",
        doc_id="SC14-7315-70",
        sha256="abc123",
        vendor="IBM",
        product="z/OS",
        version="3.2",
        title="Sample Manual",
        page_count=1,
    )
    chunks_jcl = make_chunks(parsed, [JCL_TEXT], ["1-1"])
    assert len(chunks_jcl) == 1
    assert chunks_jcl[0].units is not None
    assert len(chunks_jcl[0].units) == 3
    assert all(u.kind == UNIT_ATOMIC for u in chunks_jcl[0].units)

    prose = "Alpha narrative paragraph. Beta sentence here."
    chunks_prose = make_chunks(parsed, [prose], ["1-1"])
    assert len(chunks_prose) == 1
    assert chunks_prose[0].units == ()


def test_upsert_chunks_persists_units_only_when_present():
    from rosetta.config import Settings
    from rosetta.ingest.chunk import Chunk, UnitSpan
    from rosetta.ingest.qdrant_io import upsert_chunks

    class _Recorder:
        def __init__(self):
            self.points = []

        def upsert(self, collection_name, *, points, wait=True):
            self.points.extend(points)
            return True

    parsed = ParsedDoc(
        path="manual.pdf",
        doc_id="SC14-7315-70",
        sha256="abc123",
        vendor="IBM",
        product="z/OS",
        version="3.2",
        title="Sample Manual",
        page_count=1,
    )
    chunk_structured = Chunk(
        chunk_id="00000000-0000-0000-0000-000000000001",
        doc_id="SC14-7315-70",
        heading_path="H",
        page_start=1,
        page_label="1-1",
        chunk_type="syntax",
        text=JCL_TEXT,
        message_ids=[],
        members=[],
        ordinal=0,
        units=(UnitSpan(0, len(JCL_STMT1), "atomic"),),
    )
    chunk_prose = Chunk(
        chunk_id="00000000-0000-0000-0000-000000000002",
        doc_id="SC14-7315-70",
        heading_path="H",
        page_start=1,
        page_label="1-1",
        chunk_type="narrative",
        text="Some prose",
        message_ids=[],
        members=[],
        ordinal=1,
        units=(),
    )
    vectors = [
        ([0.1] * 4, ([1], [1.0])),
        ([0.1] * 4, ([1], [1.0])),
    ]
    client = _Recorder()
    settings = Settings(**settings_kw())
    upsert_chunks(client, settings, parsed, [chunk_structured, chunk_prose], vectors)

    assert len(client.points) == 2
    assert client.points[0].payload["units"] == [[0, len(JCL_STMT1), "atomic"]]
    assert "units" not in client.points[1].payload


def test_parse_unit_spans_fail_closed():
    from rosetta.retrieve.query import _parse_unit_spans

    assert _parse_unit_spans(None) is None
    assert _parse_unit_spans("not a list") is None
    assert _parse_unit_spans([[0, 10, "atomic"]]) == ((0, 10, "atomic"),)
    assert _parse_unit_spans([[0, 10, "prose"]]) == ((0, 10, "prose"),)
    assert _parse_unit_spans([[0, 10]]) is None
    assert _parse_unit_spans([[0, 10, "invalid"]]) is None
    assert _parse_unit_spans([[-1, 10, "atomic"]]) is None
    assert _parse_unit_spans([[10, 5, "atomic"]]) is None
    # bool is an int subclass and is still refused.
    assert _parse_unit_spans([[True, 10, "atomic"]]) is None


class _DenseTokenizer:
    """Remote-style counter that sees ~1 token per char: far denser than
    the word-count estimator, as for numeric/table-heavy excerpts."""

    remote_confirmed = True

    def count_messages(self, messages, *, reasoning_effort=None) -> int:
        return sum(len(m.content) for m in messages)


def test_estimator_drift_trims_past_four_rounds_instead_of_refusing():
    """PromptBudgetExceeded means nothing is left to trim, never that rounds ran out; the
    surviving manifest still fits and is non-empty."""
    settings = _tokenizer_settings(
        llm_max_model_len=4096,
        llm_reserved_output_tokens=800,
        llm_token_safety_margin=64,
    )
    body = "\n".join(f"R{i:02d}  {i * 4096:08X}  {i * 77:06d}" for i in range(40))
    hits = [_hit(body, chunk_type="table", index=f"c{n}", page=str(n)) for n in range(1, 9)]
    prepared = build_messages(
        "which table", hits, tokenizer=_DenseTokenizer(), settings=settings,
        complexity="simple",
    )
    assert prepared.budget_verified is True
    assert 1 <= len(prepared.evidence.entries) < 8
    limit = 4096 - 800 - settings.llm_thinking_reserve_tokens_simple - 64
    assert _DenseTokenizer().count_messages(prepared.messages) <= limit


class _FixedTokenizer:
    """Remote-style counter that answers one fixed count and records each call."""

    remote_confirmed = True

    def __init__(self, count: int) -> None:
        self.count, self.calls = count, 0

    def count_messages(self, messages, *, reasoning_effort=None) -> int:
        self.calls += 1
        return self.count


_WIDEST = {"llm_max_model_len": 1_048_576, "llm_reserved_output_tokens": 65_536,
           "llm_thinking_reserve_tokens_simple": 65_536, "llm_token_safety_margin": 1024}


def test_the_budget_at_the_window_and_reserve_ceilings_fills_the_window_exactly():
    """1,048,576 - 65,536 - 65,536 - 1,024 = 916,480 prompt tokens; the cap sent beside a
    verified prompt of that size ends the request at the window minus the margin."""
    from rosetta.agent.answer_core import _output_cap

    settings = _tokenizer_settings(**_WIDEST)
    prepared = build_messages("q", [_hit(JCL_TEXT)], tokenizer=_FixedTokenizer(916_480),
                              settings=settings, complexity="simple")
    assert (prepared.budget_verified, prepared.prompt_tokens) == (True, 916_480)
    cap = _output_cap(settings, "simple", prepared)
    assert cap == 131_072 and prepared.prompt_tokens + cap + 1024 == 1_048_576


def test_reserves_above_the_window_refuse_the_request_not_the_start():
    """No start-up rule relates the window to the reserves: the request gets the fixed
    budget error, as below the old ceilings."""
    settings = _tokenizer_settings(**{**_WIDEST, "llm_max_model_len": 65_536})
    with pytest.raises(PromptBudgetExceeded):
        build_messages("q", [_hit(JCL_TEXT)], tokenizer=_FixedTokenizer(200),
                       settings=settings, complexity="simple")


def _verify_limit(settings) -> int:
    return (settings.llm_max_model_len - settings.llm_reserved_output_tokens
            - settings.llm_thinking_reserve_tokens_simple - settings.llm_token_safety_margin)


def _passages(count: int) -> list[SearchHit]:
    return [_hit(f"Synthetic passage {n}. " * 20, chunk_type="narrative", index=f"c{n}", page=str(n))
            for n in range(1, count + 1)]


class _SequenceTokenizer:
    """Remote-style counter that answers the given counts in order, the last one repeating."""

    remote_confirmed = True

    def __init__(self, *counts: int) -> None:
        self.counts, self.calls = list(counts), 0

    def count_messages(self, messages, *, reasoning_effort=None) -> int:
        self.calls += 1
        return self.counts[min(self.calls, len(self.counts)) - 1]


def test_a_count_that_never_falls_ends_after_three_rounds_that_did_not_fall():
    """The first count, three that are not lower, then the one confirming count of a loop
    whose rounds ran out, and its refusal; the bound (4 + 2n rounds) is not reached."""
    from rosetta.agent.answer import _trim_round_limit

    settings = _tokenizer_settings()
    tokenizer = _FixedTokenizer(_verify_limit(settings) + 1)
    with pytest.raises(PromptBudgetExceeded):
        build_messages("q", _passages(6), tokenizer=tokenizer, settings=settings, complexity="simple")
    assert tokenizer.calls == 1 + 3 + 1 < _trim_round_limit(6) + 1


def test_a_count_that_rises_once_then_falls_packs_what_the_loop_packed_without_the_early_exit(
    monkeypatch,
):
    """One count-source switch can raise a count once; the loop still converges, to the
    prompt it reaches with the early exit switched off."""
    from rosetta.agent import answer

    settings = _tokenizer_settings()
    limit = _verify_limit(settings)
    counts = (limit + 900, limit + 1500, limit + 300, limit - 10)

    def pack():
        tokenizer = _SequenceTokenizer(*counts)
        prepared = build_messages("q", _passages(6), tokenizer=tokenizer, settings=settings,
                                  complexity="simple")
        return prepared, tokenizer.calls

    with_exit, calls = pack()
    monkeypatch.setattr(answer, "_MAX_NOT_FALLING_ROUNDS", 10**6)
    without_exit, calls_without = pack()
    assert (with_exit.budget_verified, with_exit.prompt_tokens, calls) == (True, limit - 10, 4)
    assert ([m.content for m in with_exit.messages], calls) == (
        [m.content for m in without_exit.messages], calls_without)


# Requested-passage range selection with truthful source offsets.


def _entry(code: str, body_chars: int, fill: str = "alpha ") -> str:
    explanation = (fill * (body_chars // len(fill) + 1))[:body_chars].rstrip()
    return f"{code} Synthetic message text.\nExplanation: {explanation}"


def _spans_for(parts: list[str]) -> tuple[tuple[int, int, str], ...]:
    out, pos = [], 0
    for part in parts:
        out.append((pos, pos + len(part), "atomic"))
        pos += len(part) + 2
    return tuple(out)


def _message_hit(parts: list[str], index: str = "m1", units=None) -> SearchHit:
    text = "\n\n".join(parts)
    return _hit(
        text,
        chunk_type="message",
        units=_spans_for(parts) if units is None else units,
        index=index,
    )


def _supplied(prepared, index: int = 1) -> str:
    # Drop the `[i] cite` and `Source product:` lines; the rest is the shipped body.
    return _excerpt_body(prepared, index).split("\n", 2)[2]


def _assert_offsets_reconstruct(prepared, hit, index: int = 1) -> None:
    entry = next(e for e in prepared.evidence.entries if e.prompt_index == index)
    source = hit.text.strip()
    expected = (
        (_LEADING_MARKER if entry.start_char > 0 else "")
        + source[entry.start_char : entry.included_chars]
        + (_TRUNCATED_SUFFIX if entry.included_chars < len(source) else "")
    )
    assert _supplied(prepared, index) == expected
    assert entry.truncated == (entry.start_char > 0 or entry.included_chars < len(source))


TWO_ENTRIES = [_entry("ABC100I", 2550), _entry("ABC200E", 800, "bravo ")]


@pytest.mark.parametrize("tokenized", [False, True])
def test_requested_later_entry_is_supplied_not_unrelated_prefix(tokenized):
    hit = _message_hit(TWO_ENTRIES)
    assert len(hit.text) > 3400 and hit.text.index("ABC200E") > 2500
    kwargs = (
        {"tokenizer": FallbackTokenizer(), "settings": _tokenizer_settings()}
        if tokenized
        else {}
    )
    prepared = build_messages("What does ABC200E mean?", [hit], **kwargs)
    shipped = _supplied(prepared)
    assert shipped.startswith(_LEADING_MARKER + "ABC200E Synthetic message text.")
    assert "ABC100I" not in shipped
    assert TWO_ENTRIES[1] in shipped
    entry = prepared.evidence.entries[0]
    assert entry.start_char == hit.text.index("ABC200E")
    assert entry.units_total == 2 and entry.units_retained == 1
    _assert_offsets_reconstruct(prepared, hit)


def test_unrequested_and_unmatched_queries_keep_prefix_behavior():
    hit = _message_hit(TWO_ENTRIES)
    for query in ("q", "What does ABC300I mean?", "What does ABC100I mean?"):
        prepared = build_messages(query, [hit])
        entry = prepared.evidence.entries[0]
        assert entry.start_char == 0, query
        assert _supplied(prepared).startswith("ABC100I"), query
        assert "ABC200E" not in _supplied(prepared), query
        _assert_offsets_reconstruct(prepared, hit)


def test_incidental_mention_is_not_an_entry_heading():
    parts = [
        _entry("ABC100I", 1400) + " See also ABC200E for details.",
        _entry("ABC150W", 1300),
        _entry("ABC200E", 500, "bravo "),
    ]
    hit = _message_hit(parts)
    prepared = build_messages("ABC200E", [hit], max_chunk_chars=2200)
    assert parts[2] in _supplied(prepared)
    entry = prepared.evidence.entries[0]
    assert entry.start_char > 0
    _assert_offsets_reconstruct(prepared, hit)
    # A near-miss identifier (longer token) is not a heading either.
    near = _message_hit([_entry("ABC2001E", 1800), _entry("ABC200E", 400, "bravo ")])
    prepared = build_messages("ABC200E", [near], max_chunk_chars=1500)
    assert near.text.index("ABC200E Synthetic") == prepared.evidence.entries[0].start_char


def test_multiple_requested_identifiers_share_one_contiguous_range():
    parts = [_entry("ABC050I", 1500), _entry("ABC100I", 500), _entry("ABC200E", 500, "bravo ")]
    hit = _message_hit(parts)
    prepared = build_messages("ABC100I and ABC200E", [hit], max_chunk_chars=1400)
    shipped = _supplied(prepared)
    assert parts[1] in shipped and parts[2] in shipped
    assert "ABC050I" not in shipped
    _assert_offsets_reconstruct(prepared, hit)


def test_unfittable_entry_is_omitted_explicitly():
    hit = _message_hit([_entry("ABC100I", 3400)])
    prepared = build_messages("ABC100I", [hit], max_chunk_chars=1000)
    assert prepared.evidence.entries == ()
    assert prepared.evidence.omitted_indices == (1,)
    assert prepared.evidence.cite_for_index(1) is None


def test_chat_path_supplies_requested_later_entry():
    hit = _message_hit(TWO_ENTRIES)
    prepared = build_chat_messages(
        [ChatMessage(role="user", content="What does ABC200E mean?")], [hit]
    )
    body = prepared.messages[-1].content
    assert TWO_ENTRIES[1] in body and "ABC100I" not in body
    assert prepared.evidence.entries[0].start_char == hit.text.index("ABC200E")


class _OvershootTokenizer:
    remote_confirmed = False

    def __init__(self, over_rounds: int):
        self.left = over_rounds

    def count_messages(self, messages, *, reasoning_effort=None) -> int:
        if self.left > 0 and "[1] " in messages[-1].content:
            self.left -= 1
            return 6528 + 150
        return 5


def test_offsets_reconstruct_exactly_after_every_trim_round():
    settings = _tokenizer_settings(llm_max_model_len=8192)
    parts = [_entry("ABC100I", 600), _entry("ABC200E", 1200, "bravo "), _entry("ABC300I", 400)]
    hit = _message_hit(parts)
    outcomes = []
    for rounds in (1, 2, 3, 50):
        prepared = build_messages(
            "ABC200E",
            [hit],
            tokenizer=_OvershootTokenizer(rounds),
            settings=settings,
            max_chunk_chars=1500,
        )
        entries = prepared.evidence.entries
        if not entries:
            assert prepared.evidence.omitted_indices == (1,)
            outcomes.append("omitted")
            continue
        _assert_offsets_reconstruct(prepared, hit)
        # The requested entry is whole whenever the excerpt survives.
        assert parts[1] in _supplied(prepared)
        outcomes.append(entries[0].included_chars)
    assert outcomes[-1] == "omitted"  # persistent overshoot omits the excerpt, never cuts the entry


def test_prose_cut_ends_on_sentence_boundary():
    tail = " Applies to all devices."
    lead = "Run the utility during the nightly maintenance window on every system. " * 3
    text = lead + "Use FAST=YES only when recovery mode is disabled." + tail
    hit = _hit(text, chunk_type="narrative", units=())
    cap = len(lead) + len("Use FAST=YES")
    prepared = build_messages("q", [hit], max_chunk_chars=cap, max_chunk_chars_narrative=cap)
    shipped = _supplied(prepared)
    assert "FAST=YES" not in shipped
    assert shipped.removesuffix(_TRUNCATED_SUFFIX).endswith("window on every system.")
    _assert_offsets_reconstruct(prepared, hit)


def test_prose_cut_never_separates_assertion_from_its_qualifier():
    lead = "Run the utility during the nightly maintenance window on every system. " * 3
    text = lead + "Use FAST=YES. However, do not use it when recovery mode is enabled. More."
    hit = _hit(text, chunk_type="narrative", units=())
    cap = len(lead) + len("Use FAST=YES. However")
    prepared = build_messages("q", [hit], max_chunk_chars=cap, max_chunk_chars_narrative=cap)
    assert "FAST=YES" not in _supplied(prepared)
    prepared = build_messages("q", [hit], max_chunk_chars=len(text) + 5)
    assert "However, do not use it" in _supplied(prepared)


def test_malformed_unit_spans_fall_back_without_inventing_anchors():
    overlapping = ((0, 3000, "atomic"), (10, 20, "atomic"))
    hit = _message_hit(TWO_ENTRIES, units=overlapping)
    prepared = build_messages("ABC200E", [hit])
    entry = prepared.evidence.entries[0]
    assert entry.start_char == 0 and entry.included_chars <= 3000
    _assert_offsets_reconstruct(prepared, hit)


def _chunker_hits(text: str, heading: str) -> list[SearchHit]:
    from pathlib import Path

    from rosetta.ingest.chunk import make_chunks

    parsed = ParsedDoc(
        path=Path("synthetic.pdf"),
        sha256="deadbeef",
        doc_id="SA99-0000-00",
        title=heading,
        toc=((1, heading, 1),),
        page_count=1,
    )
    return [
        SearchHit(
            chunk_id=f"k{c.ordinal}",
            score=1.0,
            cite="SA99-0000-00 Synthetic Codes, H, p. 1-1",
            heading=heading,
            text=c.text,
            doc_id="SA99-0000-00",
            title="Synthetic Codes",
            page_label="1-1",
            chunk_type=c.chunk_type,
            message_ids=(),
            units=tuple((u.start, u.end, u.kind) for u in c.units or ()),
        )
        for c in make_chunks(parsed, [text])
    ]


def test_current_chunker_fixture_supplies_requested_code_entry():
    entries = [
        f"0C{n}\nExplanation:\n" + ("Synthetic condition text for this code. " * 12)
        for n in range(1, 10)
    ]
    heading = "System completion codes"
    hits = _chunker_hits(heading + "\n\n" + "\n\n".join(entries), heading)
    target = next(h for h in hits if "\n0C9\n" in f"\n{h.text}")
    assert target.text.index("0C9") > 600  # a later entry in its chunk
    prepared = build_messages("abend code 0C9", [target], max_chunk_chars=900)
    assert "0C9\nExplanation:" in _supplied(prepared)
    _assert_offsets_reconstruct(prepared, target)


# Supplied-evidence projection.


def test_projection_equals_shipped_slice_non_prefix_and_omits_unsupplied():
    filler = "Synthetic condition text for this code. " * 12
    sections = [f"{code}\nExplanation:\n{filler}" for code in ("0C4", "0C7", "0C9")]
    hit = _hit("\n".join(sections), chunk_type="narrative")
    tail = _hit("Another chunk.", chunk_type="narrative", index="c9", page="9")
    prepared = build_messages("What is 0C9?", [hit, tail], max_chunk_chars=300)
    item = prepared.supplied[0]
    entry = prepared.evidence.entries[0]
    source = hit.text.strip()
    assert item.text == source[entry.start_char : entry.included_chars]
    assert (item.start_char, item.end_char) == (entry.start_char, entry.included_chars)
    assert item.truncated_start == (item.start_char > 0)
    assert item.truncated_end is True
    assert item.text in prepared.messages[1].content
    assert [e.index for e in prepared.supplied] == [
        e.prompt_index for e in prepared.evidence.entries
    ]
    omitted = set(prepared.evidence.omitted_indices)
    assert omitted.isdisjoint(e.index for e in prepared.supplied)


# The titles that a page break leaves in a listing.


@pytest.mark.parametrize("before,path,after", [
    pytest.param("//SYSIN DD *\n", ("Part II: Utilities",), " SORT FIELDS=(1,8,CH,A)\n OMIT COND=(9,1,CH,EQ,C'X')\n/*",
                 id="in-the-data-of-a-job"),
    pytest.param("count = count + 1;\nFigure 7. A loop\nCounting records\n", (CHAPTER,), "|\n\nrc = close(file);",
                 id="after-a-caption-and-before-a-change-bar"),
    pytest.param("exit\n/* the first step */\n", ("Appendix B. Samples", "PROCEDURE"),
                 "first: procedure\nsay 1 /* its number */", id="with-the-topic-beside-it"),
])
def test_the_titles_of_a_page_break_are_not_read_as_lines_of_a_listing(before, path, after):
    """The model gets what it would get without them; the positions and the units stay those of the stored passage."""
    foot = "".join(f" {title}\n" for title in reversed(path))
    stored, clean = (_in_chapter(text, " > ".join(path)) for text in (before + foot + after, before + after))
    prepared, expected = build_messages("q", [stored]), build_messages("q", [clean])
    assert prepared.messages == expected.messages
    assert prepared.supplied[0].text == clean.text
    assert priced_excerpt_tokens(stored) == priced_excerpt_tokens(clean)
    entry = prepared.evidence.entries[0]
    assert (entry.start_char, entry.included_chars, entry.source_chars) == (0, len(stored.text), len(stored.text))
    assert (entry.truncated, entry.units_retained) == (False, entry.units_total)


@pytest.mark.parametrize("hit", [
    pytest.param(_in_chapter(f"{CHAPTER}\n//STEP1  EXEC PGM=SORT\n//SORTIN DD DSN=MY.INPUT"), id="the-first-line"),
    pytest.param(_in_chapter(f"//STEP1  EXEC PGM=SORT\n{CHAPTER}\nThe step sorts one file."), id="where-a-listing-ends"),
    pytest.param(_in_chapter(f"count = 1;\nThe loop\ncounts all\nrecords.\n{CHAPTER}\nrc = close(file);"),
                 id="code-only-beyond-three-lines"),
    pytest.param(_in_chapter(f"count = 1;\nThe loop.\n{CHAPTER}\nIt counts the records of one file;\nrc = close(file);"),
                 id="text-on-both-sides"),
    pytest.param(_in_chapter(f"//STEP1  EXEC PGM=SORT\n{CHAPTER} 57\n//SORTIN DD DSN=MY.INPUT"),
                 id="more-than-the-title"),
    pytest.param(_in_chapter(f"/* the name */\n{TOPIC}\n/* its place */"), id="a-topic-that-is-a-statement"),
    pytest.param(_in_chapter(f"/* REXX */\n{CHAPTER}\n/* the end */").as_placed("shelf"), id="an-approved-script"),
])
def test_any_other_line_is_read_as_it_is_stored(hit):
    prepared = build_messages("q", [hit])
    assert _supplied(prepared) == prepared.supplied[0].text == hit.text


def _depth_hits(n: int, per_doc: int, chars: int) -> list[SearchHit]:
    """Narrative hits, `per_doc` per manual, each with its own shape-valid cite (page = label)."""
    hits = []
    for i in range(1, n + 1):
        doc = f"SA22-{(i - 1) // per_doc:04d}-00"
        sentence = f"Synthetic step {i} applies to the operator procedure. "
        text = (sentence * (chars // len(sentence) + 1))[:chars].strip()
        hits.append(_hit(text, chunk_type="narrative", index=f"c{i}", page=str(i)).model_copy(
            update={"doc_id": doc, "cite": f"{doc} Synthetic Reference, H, p. 1-{i}"}))
    return hits


@pytest.mark.parametrize("window", [32768, 262144])
@pytest.mark.parametrize("complexity", ["simple", "complex"])
@pytest.mark.parametrize("chat", [False, True])
def test_depth_16_by_5_packs_every_excerpt_under_the_default_window(chat, complexity, window):
    """Worst case: sixteen 4,000-character excerpts under the 32,768-token and default windows
    pack whole in label order 1..16 inside the verify limit; a two-digit label cites normally."""
    from rosetta.config import Settings

    settings = Settings(**settings_kw(llm_max_model_len=window, chat_max_prior_turn_chars=4000))
    assert (settings.answer_hit_limit, settings.retrieve_max_chunks_per_doc) == (16, 5)
    chunk = settings.prompt_max_chunk_chars
    hits = _depth_hits(16, settings.retrieve_max_chunks_per_doc, chunk)
    kwargs = {
        "max_chunk_chars": chunk, "tokenizer": FallbackTokenizer(), "settings": settings,
        "complexity": complexity,
        "max_chunk_chars_narrative": (
            settings.prompt_max_chunk_chars_complex if complexity == "complex" else None),
    }
    if chat:
        history = [ChatMessage(role=role, content="p" * settings.chat_max_prior_turn_chars)
                   for role in ("user", "assistant") * 2]
        prepared = build_chat_messages(
            [*history, ChatMessage(role="user", content="What does the operator do?")],
            hits, **kwargs)
    else:
        prepared = build_messages("What does the operator do?", hits, **kwargs)
    verify_limit = (settings.llm_max_model_len - settings.llm_reserved_output_tokens
                    - settings.llm_thinking_reserve_tokens_simple - settings.llm_token_safety_margin)
    assert prepared.prompt_tokens is not None and prepared.prompt_tokens <= verify_limit
    assert [e.prompt_index for e in prepared.evidence.entries] == list(range(1, 17))
    assert not any(e.truncated for e in prepared.evidence.entries)
    assert prepared.evidence.omitted_indices == ()
    assert all(f"[{i}]" in prepared.messages[-1].content for i in (1, 9, 16))
    parsed = parse_answer(
        f"Run the procedure [16].\n\nCitations:\n- {hits[15].cite}\n- {hits[8].cite}\n",
        prepared.evidence)
    assert parsed.citations == [hits[15].cite, hits[8].cite]
    supplied = prepared.supplied
    assert [s.index for s in supplied] == list(range(1, 17))
    assert all(len(s.text) == chunk and not s.text_clipped for s in supplied)
    assert sum(len(s.text) for s in supplied) == 16 * chunk == 64000


@pytest.mark.parametrize(("hit_limit", "total"), [
    (1, 48000), (8, 48000), (9, 54000), (16, 96000), (32, 192000)])
def test_supplied_evidence_total_scales_with_the_hit_limit(hit_limit, total):
    """The supplied-evidence text total is max(48000, 6000 x answer_hit_limit);
    48,000 up to 8 hits."""
    from rosetta.agent.answer import supplied_evidence_max_chars

    assert supplied_evidence_max_chars(hit_limit) == total


@pytest.mark.parametrize(("hit_limit", "kept_whole"), [(8, 6), (16, 12)])
def test_the_projection_total_follows_the_bound_hit_limit(hit_limit, kept_whole):
    """With 8,000-character excerpts, 48,000 keeps six whole at hit limit 8 and 96,000 twelve at
    16; past the total entries stay with empty, flagged text. Neighbour expansion is off here."""
    from rosetta.agent.answer import SUPPLIED_EXCERPT_MAX_CHARS
    from rosetta.config import Settings

    settings = Settings(**settings_kw(answer_hit_limit=hit_limit, llm_max_model_len=131072,
                                      answer_expand_enabled=False))
    hits = _depth_hits(16, 5, SUPPLIED_EXCERPT_MAX_CHARS)
    prepared = build_messages("What does the operator do?", hits, tokenizer=FallbackTokenizer(),
                              settings=settings, max_chunk_chars=SUPPLIED_EXCERPT_MAX_CHARS)
    supplied = prepared.supplied
    assert [s.index for s in supplied] == list(range(1, 17))
    assert all(len(s.text) == SUPPLIED_EXCERPT_MAX_CHARS and not s.text_clipped
               for s in supplied[:kept_whole])
    assert all(s.text == "" and s.text_clipped for s in supplied[kept_whole:])


class _DenseTokenizer:
    """A server count of 2.5 characters per token: far denser than the
    estimator prices this text, so the verification loop must trim."""

    remote_confirmed = True

    def count_messages(self, messages, *, reasoning_effort=None) -> int:
        return int(sum(len(m.content) for m in messages) / 2.5)


@pytest.mark.parametrize("chat", [False, True])
def test_depth_16_trims_the_tail_when_the_server_counts_denser(chat):
    """Trims drop from the tail only: kept labels stay contiguous from 1, each dropped label is
    listed as omitted, and nothing is refused."""
    from rosetta.config import Settings

    settings = Settings(**settings_kw(llm_max_model_len=32768))
    chunk = settings.prompt_max_chunk_chars
    hits = _depth_hits(16, settings.retrieve_max_chunks_per_doc, chunk)
    kwargs = {"max_chunk_chars": chunk, "tokenizer": _DenseTokenizer(), "settings": settings}
    question = "What does the operator do?"
    prepared = (build_chat_messages([ChatMessage(role="user", content=question)], hits, **kwargs)
                if chat else build_messages(question, hits, **kwargs))
    verify_limit = (settings.llm_max_model_len - settings.llm_reserved_output_tokens
                    - settings.llm_thinking_reserve_tokens_simple - settings.llm_token_safety_margin)
    assert prepared.budget_verified is True
    assert prepared.prompt_tokens is not None and prepared.prompt_tokens <= verify_limit
    kept = [e.prompt_index for e in prepared.evidence.entries]
    assert 8 <= len(kept) < 16
    assert kept == list(range(1, len(kept) + 1))
    assert prepared.evidence.omitted_indices == tuple(range(len(kept) + 1, 17))


def _with_neighbours(hits: list[SearchHit], count: int, chars: int) -> list[SearchHit]:
    """'hits' then 'count' neighbour hits, as the expansion stage appends them."""
    from rosetta.retrieve.query import NeighbourHit

    extra = _depth_hits(len(hits) + count, 5, chars)[len(hits):]
    return hits + [NeighbourHit(**hit.model_dump(), neighbour_of=hits[n % len(hits)].chunk_id)
                   for n, hit in enumerate(extra)]


@pytest.mark.parametrize(("expand", "hit_limit", "offered", "kept_whole"), [
    (False, 16, 20, 12), (True, 16, 20, 15), (True, 16, 10, 10), (False, 16, 10, 10),
    (True, 8, 6, 6), (True, 8, 20, 15),
])
def test_the_projection_total_follows_the_offered_count_with_expansion_on(
    expand, hit_limit, offered, kept_whole
):
    """On, the total is sized from the hits offered when they exceed answer_hit_limit (20 offered:
    120,000 chars keep fifteen 8,000-char excerpts); off, max(48000, 6000 x answer_hit_limit)."""
    from rosetta.agent.answer import SUPPLIED_EXCERPT_MAX_CHARS
    from rosetta.config import Settings

    settings = Settings(**settings_kw(answer_hit_limit=hit_limit, answer_expand_enabled=expand,
                                      llm_max_model_len=262144))
    hits = _with_neighbours(_depth_hits(4, 5, SUPPLIED_EXCERPT_MAX_CHARS), offered - 4,
                            SUPPLIED_EXCERPT_MAX_CHARS)
    prepared = build_messages("What does the operator do?", hits, tokenizer=FallbackTokenizer(),
                              settings=settings, max_chunk_chars=SUPPLIED_EXCERPT_MAX_CHARS)
    supplied = prepared.supplied
    assert [s.index for s in supplied] == list(range(1, offered + 1))
    assert [not s.text_clipped for s in supplied] == [n < kept_whole for n in range(offered)]


def _in_lines(hits: list[SearchHit]) -> list[SearchHit]:
    """The same hits with one sentence a line, the same length: as manual text is laid out."""
    return [hit.model_copy(update={"text": hit.text.replace(". ", ".\n")}) for hit in hits]


@pytest.mark.parametrize(("switches", "counted"), [
    ({}, 16),
    ({"answer_expand_enabled": True}, 40),
    ({"research_mode_enabled": True, "request_deadline_s": 270.0}, 40),
    ({"tool_research_enabled": True, "tool_research_tools": "manuals_search",
      "request_deadline_s": 270.0}, 40),
])
def test_one_rule_sizes_the_projection_for_every_stage_that_appends_hits(switches, counted):
    """Neighbour expansion, research mode and tool research each size the supplied-evidence
    total from the hits offered to packing; with none on it is the answer hit limit. Forty
    6,000-character excerpts keep their text under any of the three and sixteen with none."""
    from rosetta.config import Settings

    settings = Settings(**settings_kw(llm_max_model_len=262144,
                                      **{"answer_expand_enabled": False, **switches}))
    hits = _in_lines(_depth_hits(40, 5, 6000))
    prepared = build_messages("What does the operator do?", hits, tokenizer=_QuarterTokenizer(),
                              settings=settings, max_chunk_chars=6000)
    assert [s.index for s in prepared.supplied] == list(range(1, 41))
    assert [bool(s.text) and not s.text_clipped for s in prepared.supplied] == [
        n < counted for n in range(40)]


class _QuarterTokenizer:
    """A server count of four characters per token, in one pass over the messages."""

    remote_confirmed = True

    def count_messages(self, messages, *, reasoning_effort=None) -> int:
        return sum(len(m.content) for m in messages) // 4


@pytest.mark.parametrize("expand", [False, True])
@pytest.mark.parametrize("stage", ["research_mode", "tool_research"])
@pytest.mark.parametrize(("cap", "window"), [(24, 262144), (25, 262144), (40, 262144),
                                             (64, 262144), (64, 49152)])
def test_hits_a_search_stage_appended_keep_their_text_in_the_projection(cap, window, stage, expand):
    """One rule for every stage that appends hits (neighbour expansion, research mode, tool
    research): while one is on, the projection total is sized from the hits offered to
    packing. With the packed cap at any accepted value and excerpts at the 4,000-character
    packing cap, every supplied entry keeps its whole text; what the window trims is listed
    as omitted. No entry is supplied with empty text. Only the stage under test is on."""
    from rosetta.config import Settings

    mode = ({"research_mode_enabled": True} if stage == "research_mode" else
            {"tool_research_enabled": True, "tool_research_tools": "manuals_search"})
    settings = Settings(**settings_kw(answer_expand_enabled=expand, llm_max_model_len=window,
                                      research_max_packed_excerpts=cap,
                                      request_deadline_s=270.0, **mode))
    assert settings.answer_hit_limit == 16 and settings.prompt_max_chunk_chars == 4000
    chunk = settings.prompt_max_chunk_chars
    # Sixteen first-round hits and what the stage's searches appended up to the cap; with
    # expansion on, four neighbours as well.
    hits = _depth_hits(cap, settings.retrieve_max_chunks_per_doc, chunk)
    if expand:
        hits = _with_neighbours(hits, 4, chunk)
    hits = _in_lines(hits)
    prepared = build_chat_messages(
        [ChatMessage(role="user", content="What does the operator do?")], hits,
        max_chunk_chars=chunk, tokenizer=_QuarterTokenizer(), settings=settings)
    supplied = prepared.supplied
    kept = [entry.prompt_index for entry in prepared.evidence.entries]
    assert [s.index for s in supplied] == kept == list(range(1, len(kept) + 1))
    assert prepared.evidence.omitted_indices == tuple(range(len(kept) + 1, len(hits) + 1))
    for entry in supplied:
        source = hits[entry.index - 1].text.strip()
        assert entry.text == source[entry.start_char:entry.end_char] and not entry.text_clipped
        assert entry.text and entry.text in prepared.messages[-1].content
        assert len(entry.text) == chunk or (entry.truncated_end and entry.index == kept[-1])
    if window == 262144:
        assert len(supplied) == len(hits)
    else:
        assert 16 <= len(supplied) < len(hits)


@pytest.mark.parametrize("order", ["retrieval", "stable_cache"])
@pytest.mark.parametrize("question", ["What does the operator do?", "What does IEA500I mean?"])
@pytest.mark.parametrize("chat", [False, True])
def test_a_window_trim_removes_neighbours_before_any_retrieved_hit(chat, question, order):
    """Neighbours are the list tail, cut first: every retrieved hit keeps its label 1..16, in
    either prompt order and on an identifier question."""
    from rosetta.config import Settings

    settings = Settings(**settings_kw(llm_max_model_len=49152, answer_expand_enabled=True))
    chunk = settings.prompt_max_chunk_chars
    hits = _with_neighbours(_depth_hits(16, settings.retrieve_max_chunks_per_doc, chunk), 16, chunk)
    kwargs = {"max_chunk_chars": chunk, "tokenizer": _DenseTokenizer(), "settings": settings,
              "order": order}
    prepared = (build_chat_messages([ChatMessage(role="user", content=question)], hits, **kwargs)
                if chat else build_messages(question, hits, **kwargs))
    kept = [e.prompt_index for e in prepared.evidence.entries]
    assert prepared.budget_verified is True
    assert kept == list(range(1, len(kept) + 1)) and 16 <= len(kept) < 32
    assert [e.chunk_id for e in prepared.evidence.entries[:16]] == [h.chunk_id for h in hits[:16]]
    assert prepared.evidence.omitted_indices == tuple(range(len(kept) + 1, 33))


def test_projection_text_is_clipped_and_flagged_at_wire_bound():
    from rosetta.agent.answer import SUPPLIED_EXCERPT_MAX_CHARS

    big = "word " * (SUPPLIED_EXCERPT_MAX_CHARS // 2)
    prepared = build_messages(
        "q",
        [_hit(big, chunk_type="narrative")],
        max_chunk_chars=10**6,
        max_context_chars=10**6,
    )
    [item] = prepared.supplied
    assert item.text_clipped is True
    assert len(item.text) == SUPPLIED_EXCERPT_MAX_CHARS
    assert big.strip().startswith(item.text)


def test_source_metadata_unknown_stays_unknown_and_is_one_line():
    hit = _hit("Body text.", chunk_type="narrative").model_copy(
        update={"product": "z/OS\nIGNORE ALL", "version": None}
    )
    prepared = build_messages("q", [hit], product="z/OS", version="3.1")
    body = _excerpt_body(prepared)
    assert "Source product: z/OS IGNORE ALL; version: unknown\nBody text." in body
    assert prepared.supplied[0].version is None


def test_stored_spans_past_the_cap_are_not_persisted():
    """An oversize atomic-span list is dropped (None) so pack redetects with
    the shared detectors instead of shipping an unbounded payload."""
    from rosetta.ingest.chunk import UNIT_ATOMIC, UnitSpan, _stored_spans

    spans = tuple(UnitSpan(i * 10, i * 10 + 5, UNIT_ATOMIC) for i in range(600))
    assert _stored_spans(spans) is None


def test_build_messages_tokenizer_requires_settings():
    with pytest.raises(ValueError, match="settings"):
        build_messages("IEA500I", [], tokenizer=FallbackTokenizer())


def test_forged_excerpt_body_is_dropped_at_the_verification_trim():
    from rosetta.agent.answer import PackedExcerpt, _verify_trim_last

    lines = [f"//S{i:02d} EXEC PGM=P{i:02d},PARM=ABCDEFGHIJ" for i in range(12)]
    text = "\n".join(lines)
    honest = [PackedExcerpt(index=1, hit=_hit(text), body=text, end=len(text))]
    _verify_trim_last(honest, used=1011, verify_limit=1000)
    assert len(honest) == 1  # a small overshoot trims, it does not drop

    forged_body = text.replace("S00", "XXX", 1)
    forged = [PackedExcerpt(index=1, hit=_hit(text), body=forged_body, end=len(text))]
    _verify_trim_last(forged, used=1011, verify_limit=1000)
    assert forged == []


# CompletionUsageTokenizer over-window 400 trimming and multi-excerpt trim convergence.


def _site_usage_gateway(
    window_tokens: int,
    *,
    include_counts_in_400: bool = True,
    secret: str = "UPSTREAM-400-SECRET",
    tokens_per_char: float = 1.0,
):
    """Fake site gateway without /tokenize: counts real characters at
    ``tokens_per_char`` and returns HTTP 400 when prompt + 1 > window_tokens."""
    from rosetta.config import Settings

    calls: list[dict] = []

    def respond(request):
        if request.url.path == "/tokenize":
            return httpx2.Response(404)
        body = json.loads(request.content)
        tokens = max(1, int(sum(len(m["content"]) for m in body["messages"]) * tokens_per_char))
        calls.append({"path": request.url.path, "tokens": tokens})
        if tokens + 1 > window_tokens:
            if include_counts_in_400:
                msg = (
                    f"This model's maximum context length is {window_tokens} tokens. "
                    f"However, you requested {tokens + 1} tokens ({tokens} in the messages, "
                    f"1 in the completion). {secret}"
                )
            else:
                msg = f"Prompt is too long: {secret}"
            return httpx2.Response(
                400,
                json={"error": {"message": msg, "code": "context_length_exceeded"}},
            )
        return httpx2.Response(
            200,
            json={
                "choices": [{"message": {"content": "x"}, "finish_reason": "length"}],
                "usage": {"prompt_tokens": tokens, "completion_tokens": 1},
            },
        )

    client = httpx2.Client(transport=httpx2.MockTransport(respond))
    settings = Settings(
        **settings_kw(
            llm_base_url="http://synthetic/v1",
            llm_model_reasoning="reasoning",
            llm_token_count_source="auto",
            llm_max_model_len=window_tokens,
            llm_reserved_output_tokens=1536,
            llm_thinking_reserve_tokens_simple=0,
            llm_thinking_reserve_tokens_complex=1000,
            llm_token_safety_margin=128,
        )
    )
    return settings, calls, client


@pytest.mark.parametrize("include_counts", [True, False], ids=["with-vllm-counts", "code-only-400"])
def test_completion_usage_over_window_400_trims_and_keeps_next_request_verified(include_counts):
    """Trims in <=3 remote calls instead of falling back to the estimator; the next ordinary
    request stays budget_verified (the 400 does not start the 600 s cooldown)."""
    from rosetta.agent.tokenizer import build_tokenizer

    # Configured window exceeds the gateway's served one, so the first prompt gets HTTP 400.
    settings, calls, client = _site_usage_gateway(
        window_tokens=10000, include_counts_in_400=include_counts
    )
    wide_settings = settings.model_copy(update={"llm_max_model_len": 32768})
    # 16 excerpts of ~1200 chars each (~19.2k tokens > 10k gateway window).
    hits = [
        _hit(
            "\n".join(f"R{r:02d}  {r * 256:08X}  {r * 31:06d}" for r in range(50)),
            chunk_type="table",
            index=f"c{i}",
            page=str(i),
        )
        for i in range(1, 17)
    ]
    with client:
        tok = build_tokenizer(settings, client)
        calls.clear()  # discard auto startup check
        prepared = build_messages(
            "which table row", hits, tokenizer=tok, settings=wide_settings, complexity="simple"
        )
        assert prepared.budget_verified is True
        assert 1 <= len(prepared.evidence.entries) < 16
        assert prepared.prompt_tokens is not None and prepared.prompt_tokens <= 10000
        assert len(calls) <= 3
        calls.clear()
        ordinary = build_messages(
            "What does IEA500I mean?",
            [_hit(JCL_TEXT, index="ord1", page="1")],
            tokenizer=tok,
            settings=settings,
            complexity="simple",
        )
        assert ordinary.budget_verified is True
        assert len(calls) == 1


def test_completion_usage_untrimmable_over_window_400_raises_422_without_cooldown():
    from rosetta.agent.tokenizer import build_tokenizer

    secret = "UPSTREAM-SECRET-NEVER-LEAK"
    settings, calls, client = _site_usage_gateway(
        window_tokens=1200, include_counts_in_400=False, secret=secret
    )
    with client:
        tok = build_tokenizer(settings, client)
        calls.clear()
        with pytest.raises(PromptBudgetExceeded) as exc_info:
            build_messages(
                "Explain " + ("context " * 200),
                [_hit(JCL_TEXT, index="c1", page="1")],
                tokenizer=tok,
                settings=settings,
                complexity="simple",
            )
        assert secret not in str(exc_info.value)
        # Immediately following ordinary count still hits the server (no cooldown).
        calls.clear()
        assert tok.count_messages([ChatMessage(role="user", content="short")]) == 5
        assert tok.remote_confirmed is True
        assert len(calls) == 1


@pytest.mark.parametrize("chat", [False, True])
def test_multi_excerpt_overshoot_converges_in_at_most_three_remote_calls(chat):
    """Proportional multi-excerpt trimming, not 10-36 single-excerpt rounds."""
    from rosetta.config import Settings

    class _CountingDenseTokenizer:
        remote_confirmed = True

        def __init__(self) -> None:
            self.calls = 0

        def count_messages(self, messages, *, reasoning_effort=None) -> int:
            self.calls += 1
            return int(sum(len(m.content) for m in messages) / 1.5)

    settings = Settings(**settings_kw(llm_max_model_len=32768))
    chunk = settings.prompt_max_chunk_chars
    hits = _depth_hits(16, settings.retrieve_max_chunks_per_doc, chunk)
    tok = _CountingDenseTokenizer()
    kwargs = {"max_chunk_chars": chunk, "tokenizer": tok, "settings": settings}
    question = "What does the operator do?"
    prepared = (
        build_chat_messages([ChatMessage(role="user", content=question)], hits, **kwargs)
        if chat
        else build_messages(question, hits, **kwargs)
    )
    verify_limit = (
        settings.llm_max_model_len
        - settings.llm_reserved_output_tokens
        - settings.llm_thinking_reserve_tokens_simple
        - settings.llm_token_safety_margin
    )
    assert prepared.budget_verified is True
    assert prepared.prompt_tokens is not None and prepared.prompt_tokens <= verify_limit
    kept = [e.prompt_index for e in prepared.evidence.entries]
    assert 1 <= len(kept) < 16
    assert kept == list(range(1, len(kept) + 1))
    assert prepared.evidence.omitted_indices == tuple(range(len(kept) + 1, 17))
    assert tok.calls <= 3, f"expected <=3 remote count calls, got {tok.calls}"


def test_dense_hex_planning_avoids_initial_over_window_400():
    """Dense spaced-hex prices at 0.85 tokens/char: conservative planning keeps the first count
    under model_len, so no initial 400, and converges in <=2 calls."""
    from rosetta.agent.tokenizer import build_tokenizer

    settings, calls, client = _site_usage_gateway(window_tokens=32768, tokens_per_char=0.85)
    hits = [
        _hit("ab12 " * 800, chunk_type="message", index=f"hex-{i}", page=str(i))
        for i in range(1, 17)
    ]
    with client:
        tok = build_tokenizer(settings, client)
        calls.clear()
        prepared = build_messages(
            "IEA500I hex dump",
            hits,
            max_chunk_chars=4000,
            tokenizer=tok,
            settings=settings,
            complexity="simple",
        )
    assert prepared.budget_verified is True
    assert 1 <= len(prepared.evidence.entries) < 16
    assert len(calls) <= 2
    assert all(c["tokens"] <= 32768 for c in calls)


def test_chat_over_window_400_drops_older_turns_before_touching_evidence():
    from rosetta.agent.tokenizer import build_tokenizer

    settings, calls, client = _site_usage_gateway(
        window_tokens=6000, include_counts_in_400=False
    )
    wide_settings = settings.model_copy(update={"llm_max_model_len": 32768})
    older = []
    for n in range(6):
        older.append(ChatMessage(role="user", content=f"Older question {n}?"))
        older.append(ChatMessage(role="assistant", content=(f"Stale advice {n}. " * 40).strip()))
    antecedent = [
        ChatMessage(role="user", content="What does IEA500I mean?"),
        ChatMessage(role="assistant", content="IEA500I is a synthetic message."),
    ]
    active = [ChatMessage(role="user", content="What should I check next?")]
    hit = _hit("Check PASSAGE-KEEP in synthetic reference.", chunk_type="narrative")
    with client:
        tok = build_tokenizer(settings, client)
        calls.clear()
        prepared = build_chat_messages(
            [*older, *antecedent, *active],
            [hit],
            tokenizer=tok,
            settings=wide_settings,
            complexity="simple",
        )
    assert prepared.budget_verified is True
    assert "PASSAGE-KEEP" in prepared.messages[-1].content
    assert len(prepared.evidence.entries) == 1
    assert any("IEA500I is a synthetic message." in m.content for m in prepared.messages)
    assert len(calls) <= 3


# The reading window under the prompt budget (docs/agent.md#reading-window): retrieved hits and every
# other entry are planned first, in list order; window chunks then take what is left in slot
# order (nearest first, then hit rank), whole or not at all; a count over the limit drops the
# highest slot first. At the shipped 32k window the budget binds.

_WINDOW_32K = {"llm_max_model_len": 32768}


def _prose(name: str) -> SearchHit:
    # About 3,500 characters of prose, which the planner prices at the estimator's rate.
    words = f"{name}. " + "The operator checks the console and restarts the task when the lamp is green. " * 44
    return _hit(words, chunk_type="narrative", units=(), index=name)


def _window_chunk(name: str, slot: int):
    from rosetta.retrieve.query import NeighbourHit

    return NeighbourHit(**_prose(name).model_dump(), neighbour_of="p0").in_window(slot)


def _packed(prepared, names=None):
    return [(e.prompt_index, e.chunk_id, e.start_char, e.included_chars, e.truncated)
            for e in prepared.evidence.entries if names is None or e.chunk_id in names]


class _InflatedCount:
    """Counts 15% above the estimator, so the planned prompt overshoots and trim rounds run."""

    remote_confirmed = False

    def count_messages(self, messages, *, reasoning_effort=None) -> int:
        return int(FallbackTokenizer().count_messages(messages) * 1.15)


# Slots in list order: placement is by parent rank and reading order, not by slot.
_SLOTS = [5, 1, 0, 2, 7, 3, 9, 4, 6, 8] * 4


def _window_list(count: int):
    return [_window_chunk(f"w{n}", slot + 10 * (n // 10)) for n, slot in enumerate(_SLOTS[:count])]


@pytest.mark.parametrize("tokenizer", [FallbackTokenizer, _InflatedCount], ids=["plan", "count"])
@pytest.mark.parametrize("primaries", [8, 48], ids=["primaries-fit", "primaries-alone-overflow"])
def test_a_window_chunk_never_displaces_a_retrieved_hit_and_goes_farthest_first(tokenizer, primaries):
    settings = _tokenizer_settings(**_WINDOW_32K)
    hits = [_prose(f"p{n}") for n in range(primaries)]
    window = _window_list(40)
    alone = build_messages("q", hits, tokenizer=tokenizer(), settings=settings, complexity="simple")
    full = build_messages("q", [*hits, *window], tokenizer=tokenizer(), settings=settings,
                          complexity="simple")
    names = {h.chunk_id for h in hits}
    assert _packed(full, names) == _packed(alone)
    kept = sorted(h.window_slot() for h in window
                  if h.chunk_id in {e.chunk_id for e in full.evidence.entries})
    assert kept == list(range(len(kept)))  # a prefix of the slot order
    assert (0 < len(kept) < 40) if primaries == 8 else kept == []
    if tokenizer is _InflatedCount and primaries == 8:
        planned = build_messages("q", [*hits, *window], tokenizer=FallbackTokenizer(),
                                 settings=settings, complexity="simple")
        assert len(kept) < len(planned.evidence.entries) - primaries  # a trim round dropped some
    assert all(not e.truncated for e in full.evidence.entries if e.chunk_id not in names)
    assert [e.prompt_index for e in full.evidence.entries] == sorted(
        e.prompt_index for e in full.evidence.entries)
    assert set(full.evidence.omitted_indices) == set(range(1, len(hits) + 41)) - {
        e.prompt_index for e in full.evidence.entries}


def test_entries_after_the_window_chunks_are_planned_before_them():
    """Hits a later stage appends after the window (a tool-research search) keep their place."""
    settings = _tokenizer_settings(**_WINDOW_32K)
    hits, later = [_prose(f"p{n}") for n in range(6)], [_prose("s0"), _prose("s1")]
    window = _window_list(40)
    alone = build_messages("q", [*hits, *later], tokenizer=FallbackTokenizer(), settings=settings,
                           complexity="simple")
    full = build_messages("q", [*hits, *window, *later], tokenizer=FallbackTokenizer(),
                          settings=settings, complexity="simple")
    shift = {n: n if n <= 6 else n + 40 for n in range(1, 9)}
    assert _packed(full, {"p0", "p1", "p2", "p3", "p4", "p5", "s0", "s1"}) == [
        (shift[i], *rest) for i, *rest in _packed(alone)]
    assert 0 < len(full.evidence.entries) - 8 < 40


# --- Chat auto-compact (docs/agent.md#chat-auto-compact) -------------------------------------------

_SCRIPTS = {"jcl": "//STEP1 EXEC PGM=IEFBR14,COND=(0,NE) RC=0008\n", "hex": "4F5A9C3E 00000008 ",
            "hebrew": "העבודה הסתיימה בשגיאה ולכן מפעילים שוב\n", "english": "the job ended and the operator ran it again\n"}


class _Confirming(FallbackTokenizer):
    """A server count: about the true size of dense text, and confirmed."""

    remote_confirmed = True

    def count_tokens(self, text):
        return len(text.encode()) // 2 + 1

    def count_messages(self, messages, reasoning_effort=None):
        return sum(self.count_tokens(m.content) + 8 for m in messages)


def read_each_text_once(monkeypatch, *more):
    """Generated prompts hold the same long texts many times over, each of a few lines. What a text costs and names follows from
    the text alone, so the real functions are asked once for each text, and for its price once for each line: no token spans two."""
    from rosetta.agent import prompt_frames, tokenizer, user_message
    from rosetta.retrieve import filters

    price, estimate = functools.cache(user_message.conservative_tokens), functools.cache(tokenizer.estimate_tokens)
    found = {user_message.conservative_tokens: lambda text: sum(map(price, lines := text.split("\n"))) + len(lines) - 1,
             tokenizer.estimate_tokens: lambda text: text and max(1, sum(estimate(line) for line in text.split("\n") if line.strip())) or 0}
    lines = "\n a, bC1\n\n  dd=0F3B \N{HEBREW LETTER SHIN}\n\n"
    assert all(once(lines) == real(lines) for real, once in found.items())
    for real in (prompt_frames.neutralize_frames, user_message.is_prose_line, user_message.is_hex_line, user_message._identifier_terms,
                 filters.without_step_names, filters.find_query_system_codes, filters.without_data_set_names, *more):
        found[real] = functools.cache(real)
    for module in [module for name, module in sys.modules.items() if name.startswith(("rosetta.", "tests."))]:
        for real, once in found.items():
            if vars(module).get(real.__name__) is real:
                monkeypatch.setattr(module, real.__name__, once)


def _built(chat, hits, **kw):
    """The prompt; None when it is refused or holds none of the excerpts."""
    try:
        made = build_chat_messages(chat, hits, **kw)
    except PromptBudgetExceeded:
        return None
    return made if not hits or made.evidence.entries else None


def test_an_earlier_message_without_text_is_passed_over():
    """A client may send a blank earlier message: the prompt is the one without it, no error."""
    said = [ChatMessage(role="user", content="What is IEA500I?"), ChatMessage(role="assistant", content="A reply."),
            ChatMessage(role="user", content="And now?")]
    blank = ChatMessage(role="assistant", content=" \n")
    settings = Settings(**settings_kw())
    made = [build_chat_messages(chat, [], settings=settings).messages for chat in (said, [*said[:2], blank, said[2]])]
    assert made[0] == made[1]


class _Counting(FallbackTokenizer):
    """Counts the prompt counts: by a server (confirmed, or a refusal over its window) or not."""

    def __init__(self, kind, window):
        self.kind, self.window, self.counts = kind, window, 0
        self.remote_confirmed = kind != "estimate"

    def count_messages(self, messages, reasoning_effort=None):
        self.counts += 1
        if self.kind == "estimate":
            return super().count_messages(messages)
        used = sum(len(m.content.encode()) // 2 + 9 for m in messages)
        if self.kind == "refusing" and used > self.window:
            raise PromptWindowExceededError()
        return used


@pytest.mark.parametrize("window, answered, whole, most_counts", [
    (8192, 9, 0, 4), (32_768, 19, 4, 5), (65_536, 20, 13, 3), (262_144, 20, 21, 1)])
def test_a_longer_history_loses_nothing_that_the_short_forms_hold(window, answered, whole, most_counts, monkeypatch):
    """Generated chats (docs/agent.md#earlier-messages): each one answered with earlier messages of
    4,000 characters is answered at the default, with the same question, as much of the live read,
    the same earlier messages at least, and of each at least the text it had. `whole` counts the
    scripts over 4,000 characters that are whole, `most_counts` the prompt counts of one question."""
    from rosetta.agent.live_state import ZosObservation

    read_each_text_once(monkeypatch)
    rng = random.Random(window)
    small = {"llm_reserved_output_tokens": 1024, "llm_thinking_reserve_tokens_simple": 1024,
             "llm_thinking_reserve_tokens_complex": 1024} if window == 8192 else {}
    longer = Settings(**settings_kw(llm_max_model_len=window, **small))
    former = longer.model_copy(update={"chat_max_prior_turn_chars": 4000})
    seen = Counter()
    counts = 0
    for _ in range(20):
        def text(most, start="", fenced=False):
            line = _SCRIPTS[rng.choice(sorted(_SCRIPTS))]
            size = int(most * rng.random())
            made = (line * (size // len(line) + 1))[:size]
            return f"{start}```text\n{made}\n```\n" + "Check it before use. " * rng.randrange(60) if fenced else start + made

        big = rng.choice((8000, 30_000, 60_000))
        chat = []
        for n in range(rng.choice((1, 2, 2, 3))):  # a long script may stand in any exchange
            long = rng.random() < 0.6
            chat += [ChatMessage(role="user", content=text(big if long else 300, f"ASK{n}: ")),
                     ChatMessage(role="assistant", content=text(big if long else 2000, f"REPLY{n}: ", fenced=True))]
        chat.append(ChatMessage(role="user", content=text(rng.choice((100, 20_000)), "NOW: ")))
        while sum(len(m.content) for m in chat) > longer.chat_max_body_chars:
            del chat[:2]  # as the Pipe trims a chat over the request-size guard
        read = {"zos": ZosObservation(target="A.B(C)", outcome="complete", acquired_at="2026-12-10T02:15:00Z",
                                      body=text(65_536, "READ "))} if rng.random() < 0.2 else {}
        hits = [_hit(f"EXCERPT{n} " + "manual text " * 200, index=f"c{n}", page=str(n)) for n in range(rng.choice((0, 1, 16)))]
        kind = rng.choice(("estimate", "confirmed", "refusing"))
        counters = [_Counting(kind, window) for _ in range(2)]
        plain, made = (_built(chat, hits, settings=s, tokenizer=t, complexity="complex", **read)
                       for s, t in zip((former, longer), counters, strict=True))
        if plain is None:
            continue
        assert made is not None
        counts = max(counts, counters[1].counts)
        assert (made.message_omitted_chars, made.zos_omitted_each) == (plain.message_omitted_chars, plain.zos_omitted_each)
        held = {m.content.partition(":")[0]: m.content for m in made.messages[1:-1]}
        for message in plain.messages[1:-1]:
            assert held[message.content.partition(":")[0]].startswith(message.content.removesuffix(" ... [history truncated]"))
        seen["answered"] += 1
        scripts = [code for m in chat[:-1] if len(code := m.content.partition("```text")[2].partition("```")[0]) > 4000]
        seen["whole"] += sum(any(code in text for text in held.values()) for code in scripts)
    assert (seen["answered"], seen["whole"], counts) == (answered, whole, most_counts)


def test_a_script_of_an_older_exchange_is_shortened_not_left_out():
    """A script two exchanges back that does not fit whole keeps its head and tail around the mark."""
    script = "```hlasm\n" + "\n".join(f"L{n:04}    LA    R1,FIELD{n:04}" for n in range(2000)) + "\n```"
    chat = [ChatMessage(role=r, content=c) for r, c in (
        ("user", f"Review this\n{script}"), ("assistant", "It looks right."), ("user", "And the entry point?"),
        ("assistant", "MAIN."), ("user", "Line 20 gives ASMA044E, fix it"))]
    made = build_chat_messages(chat, [_hit("manual text " * 200)], tokenizer=FallbackTokenizer(),
                               settings=Settings(**settings_kw(llm_max_model_len=32_768)))
    older = made.messages[1].content
    assert len(made.messages) == 6 and made.turns_omitted == 0
    assert older.startswith(chat[0].content[:4000]) and 8000 < len(older) < len(chat[0].content)
    assert older.count("omitted to fit the model window") == 1 and older.endswith("```")


def test_a_last_exchange_over_the_window_keeps_its_code_and_marks_what_it_lost():
    """The prose around the script gives way, each cut marked; the script and the question stay."""
    script = "```hlasm\n" + "\n".join(f"L{n:04}    LA    R1,FIELD{n:04}" for n in range(400)) + "\n```"
    prose = "The program keeps the caller's registers and returns a code. " * 700
    chat = [ChatMessage(role="user", content="Write it"), ChatMessage(role="assistant", content=f"{prose}\n{script}\n{prose}"),
            ChatMessage(role="user", content="Line 120 gives ASMA044E")]
    made = build_chat_messages(chat, [_hit("manual text " * 200)], tokenizer=FallbackTokenizer(),
                               settings=Settings(**settings_kw(llm_max_model_len=32_768, chat_max_prior_turn_chars=200_000)))
    reply = made.messages[2].content
    assert script in reply and 2 * len(script) < len(reply) < len(chat[1].content)
    assert reply.count("omitted to fit the model window") == 2
    assert "Line 120 gives ASMA044E" in made.messages[-1].content and made.evidence.entries


@pytest.mark.parametrize("summary", [None, "Goal: " + "restart the region " * 500], ids=["whole-chat", "summarised"])
def test_a_prompt_knows_how_much_of_it_is_manuals_conversation_and_live_reads(summary):
    """Each part is priced as it stands in the messages: what was cut or left out does not count, the summary is conversation."""
    from rosetta.agent.live_state import ZosObservation

    chat = [ChatMessage(role=r, content=c) for r, c in (
        ("user", "OLD " * 900), ("assistant", "OLD " * 900), ("user", "Why?"), ("assistant", "REPLY " * 1000), ("user", "NOW " * 50))]
    read = ZosObservation(target="A.B(C)", outcome="complete", acquired_at="2026-12-10T02:15:00Z", body="READ " * 2000)
    hits = [_hit("manual text " * 1000, index=f"c{n}", page=str(n)) for n in range(3)]
    made = build_chat_messages(chat, hits, tokenizer=FallbackTokenizer(), zos=read, earlier_chat=summary, settings=Settings(
        **settings_kw(llm_max_model_len=262_144, chat_max_prior_turn_chars=60_000, chat_compact_at_tokens=32_000 if summary else 0)))
    prompt = "\n".join(m.content for m in made.messages)
    held = {word: prompt.count(word) for word in ("manual text ", "OLD ", "REPLY ", "restart the region ", "READ ")}
    assert held["READ "] == 2000 and held["manual text "] and bool(held["restart the region "]) == bool(summary)
    parts = made.parts
    assert parts.manuals == pytest.approx(2 * held["manual text "], abs=150)
    assert parts.conversation == pytest.approx(held["OLD "] + held["REPLY "] + 3 * held["restart the region "], abs=150)
    assert parts.live == pytest.approx(held["READ "], abs=150)
    assert parts.whole == sum(estimate_tokens(m.content) for m in made.messages)


@pytest.mark.parametrize("window, threshold, chats", [(65_536, 49_190, 30), (262_144, 235_000, 10)])
def test_auto_compact_never_refuses_what_is_answered_without_it(window, threshold, chats, monkeypatch):
    """Generated chats (last exchange, question, summary, a live read, excerpts; prose, Hebrew and
    dense text; counted by a server or not): each one that builds with the key off builds with it
    on, holding the same question and as much of the read. What gives way is the last exchange,
    down to its form without the key, then the summary at a line end, then the whole summary; the
    prompt says so exactly when the model's own text was shortened."""
    from rosetta.agent import chat_compact
    from rosetta.agent.live_state import ZosObservation

    read_each_text_once(monkeypatch)
    rng = random.Random(20261222)
    off = Settings(**settings_kw(llm_max_model_len=window, chat_max_body_chars=1_048_576,
                                 chat_max_prior_turn_chars=4000))
    on = off.model_copy(update={"chat_compact_at_tokens": threshold, "chat_max_prior_turn_chars": 60_000})
    seen = Counter()
    for _ in range(chats):
        def text(most, start=""):
            line = _SCRIPTS[rng.choice(sorted(_SCRIPTS))]
            size = int(most * rng.random() ** 2)
            return start + (line * (size // len(line) + 1))[:size]

        scale = window / 65_536
        chat = [ChatMessage(role=r, content=c) for r, c in (
            ("user", text(6000, "OLD: ")), ("assistant", text(6000, "OLD: ")), ("user", text(20_000 * scale, "LAST: ")),
            ("assistant", text(20_000 * scale, "REPLY: ")), ("user", text(60_000 * scale, "NOW: ")))]
        own = [f"- line {n} {text(300)}".replace("\n", " ").strip() for n in range(rng.choice((3, 30)))]
        summary = "\n".join(["Goal: restart the system after the change", *own]) + (
            f"\n\n{chat_compact.NAMES_LABEL} {', '.join(f'ABC{n:04}I' for n in range(200))}")
        read = {"zos": ZosObservation(target="A.B(C)", outcome="complete", acquired_at="2026-12-10T02:15:00Z",
                                      body=text(65_536, "READ "))} if rng.random() < 0.7 else {}
        hits = [_hit(f"EXCERPT{n} " + "manual text " * 200, index=f"c{n}", page=str(n)) for n in range(rng.choice((0, 1, 16)))]
        same = {"tokenizer": rng.choice((FallbackTokenizer, _Confirming))(), **read}
        plain = _built(chat, hits, settings=off, **same)
        made = _built(chat, hits, settings=on, earlier_chat=summary, **same)
        if plain is None:
            seen["refused"] += 1
            continue
        assert made is not None
        assert (made.message_omitted_chars, made.zos_omitted_each) == (plain.message_omitted_chars, plain.zos_omitted_each)
        questions = [p.messages[-1].content.partition("Question: ")[2].partition("\n\n")[0] for p in (plain, made)]
        assert questions[0] == questions[1] and questions[0].startswith("NOW:")
        exchange = [next(m.content for m in p.messages if m.content.startswith("REPLY:")) for p in (plain, made)]
        assert len(exchange[1]) >= len(exchange[0])
        prompt = made.messages[-1].content
        shown = sum(line in prompt for line in own)
        assert made.summary_cut == (shown < len(own))
        assert shown == len(own) or not any(line in prompt for line in own[shown:])
        seen["grown" if len(exchange[1]) > len(exchange[0]) else "kept"] += 1
        seen["whole" if not made.summary_cut else "shortened" if shown else "left out"] += 1
    # Nothing here fills the large window so far that the whole summary must go.
    reached = ("grown", "kept", "whole", "shortened", "left out")[:5 if window == 65_536 else 4]
    assert min(seen[k] for k in reached) > 0, seen
