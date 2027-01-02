"""Identifiers of a question that no indexed text holds (docs/agent.md#not-filed). The first part asks
the index reader over a real in-memory collection; the rest drives the answer core."""

from __future__ import annotations

import asyncio
import bisect
from dataclasses import replace

import pytest
from qdrant_client import models
from qdrant_client.async_qdrant_client import AsyncQdrantClient
from qdrant_client.local import sparse_distances

from rosetta.agent import not_filed
from rosetta.agent.answer_core import (
    AnswerCoreInput,
    execute_answer_core,
    execute_answer_core_stream,
)
from rosetta.agent.live_state import ZosObservation
from rosetta.ingest.embed import HashEmbedder
from rosetta.ports import ChatMessage
from rosetta.regexes import find_message_ids
from rosetta.retrieve import filed
from rosetta.retrieve.filed import NamedIdentifier, read_filed
from tests.test_answer_core import CoreFakeLLM, _deps, _entry, _settings

_TEXTS = [
    "ZZQ701I Explanation: original text", "ZZQ702I Explanation: original text",
    "ZZQ703E Explanation: original text",
    "The members ZZQ4xxI belong to the synthetic writer.",
    "Messages ZZQ650I - ZZQ659I are issued by the synthetic reader.",
    "New in this edition:\n- ZZQ720I\n- ZZQ729I",
    "A part of the text prints ZZQ 777I in two words.",
    "ABEND S0C4 original text", "The x37 abends report a full data set.",
    "The user abend 4091 ends the synthetic job.", "Offset B62 holds the synthetic flag.",
    "See SA99\N{EN DASH}1234 for the original text.",
    "QZQx311I Explanation: the prefix letter varies", "QZW31nI, QZR3nx2t and QZTxxxI are synthetic forms",
    "QZVANN4I and QZUX311I are capital forms", "The field qzy12xx and the word aaaaaaa are no messages",
    "QYA100E to QYA503E are the identifiers of the first server", "All messages: QYB001I - QYB999I",
    "QYC Synthetic reader\n2300-2599\n8411, 8412", "QYD: in the range 100-1FF",
    "Messages QYE1052 through 1078I are new", "Added:\n- QYF120I\n- QYF480I",
    "The user abend 5nn9 ends it.", "קוד סיום 77A ends the synthetic job.",
    "Volumes 1 - 4, SA95-1372 - SA95-1375; Primer, SA94-6247 through 6254",
    "The manual SA97-xxxx and the manual SA9n-4321 are synthetic.",
]
_MESSAGE, _CODE, _BOOK = "message_id", "system_code", "doc_number"
_BUILT: list[AsyncQdrantClient] = []


def _dot(query: models.SparseVector, vector: models.SparseVector) -> float | None:
    """The product that the in-memory collection scores by. Its own walks all of a query's thousands of words for each text."""
    at = [(bisect.bisect_left(query.indices, index), index, value) for index, value in zip(vector.indices, vector.values, strict=True)]
    shared = [query.values[i] * value for i, index, value in at if query.indices[i:i + 1] == [index]]
    return sum(shared) if shared else None


@pytest.fixture(autouse=True)
def quick_index(monkeypatch):
    monkeypatch.setattr(sparse_distances, "sparse_dot_product", _dot)


async def _index() -> AsyncQdrantClient:
    """The collection of _TEXTS, built once: no test changes it but the one that adds to a new one."""
    if not _BUILT:
        _BUILT.append(await _new_index())
    return _BUILT[0]


async def _new_index() -> AsyncQdrantClient:
    client = AsyncQdrantClient(":memory:")
    await client.create_collection("c", vectors_config={}, sparse_vectors_config={
        "bm25": models.SparseVectorParams(modifier=models.Modifier.IDF)})
    points = []
    for at, text in enumerate(_TEXTS, 1):
        (indices, values), = HashEmbedder().sparse([text])
        points.append(models.PointStruct(
            id=at, vector={"bm25": models.SparseVector(indices=indices, values=values)},
            payload={"doc_id": "SA88-0001-02", "product": "old", "title": "T", "heading_path": "H",
                     "text": text, "message_ids": [] if "through" in text else find_message_ids(text)}))
    # A payload may carry what the words do not spell.
    points[0].payload["message_ids"].append("ZZQ799I")
    await client.upsert("c", points)
    return client


# Why the verdict is what it is: the family, the name and whether the question calls it one.
_NAMES = {
    "filed": {
        "payload-only": (_MESSAGE, "ZZQ799I"), "leading-zero": (_MESSAGE, "ZZQ0701I"),
        "other-severity": (_MESSAGE, "ZZQ701W"), "family": (_MESSAGE, "ZZQ455I", True),
        "range": (_MESSAGE, "ZZQ655I", True), "written-apart": (_MESSAGE, "ZZQ777I"),
        "prefix-letter-varies": (_MESSAGE, "QZQC311I", True), "digit-varies": (_MESSAGE, "QZW317I", True),
        "digits-and-type-vary": (_MESSAGE, "QZR3452E", True), "range-with-odd-ends": (_MESSAGE, "QYA464I", True),
        "whole-volume": (_MESSAGE, "QYB655I", True), "prefix-in-another-cell": (_MESSAGE, "QYC2457I", True),
        "in-a-list-beside-the-prefix": (_MESSAGE, "QYC8412E", True), "hex-range": (_MESSAGE, "QYD180I", True),
        "second-end-bare": (_MESSAGE, "QYE1060E", True), "capital-n": (_MESSAGE, "QZVA124I", True),
        "capital-x": (_MESSAGE, "QZUC311I", True), "code-digit-varies": (_CODE, "U5129", True),
        "hebrew-code-word": (_CODE, "77A", True), "book-range": (_BOOK, "SA95-1374", True),
        "book-range-with-a-bare-end": (_BOOK, "SA94-6250", True), "book-number-varies": (_BOOK, "SA97-4321", True),
        "book-series-varies": (_BOOK, "SA98-4321", True), "with-its-S": (_CODE, "0C4", True),
        "x37": (_CODE, "D37", True), "bare-user-code": (_CODE, "U4091", True),
        "other-edition": (_BOOK, "SA88-0001-07"), "named-in-text": (_BOOK, "SA99-1234"),
    },
    "absent": {
        "gap-between-filed": (_MESSAGE, "ZZQ711I"), "a-list-is-no-range": (_MESSAGE, "ZZQ725I"),
        "called-a-message": (_MESSAGE, "QQX123I", True),
        "prefix-form-of-another-number": (_MESSAGE, "QZQC312I", True),
        "a-form-without-a-digit": (_MESSAGE, "QZT123I", True), "past-its-end": (_MESSAGE, "QYA504I", True),
        "list-of-new-ones": (_MESSAGE, "QYF300I", True),
        "small-first-letter-is-no-form": (_MESSAGE, "QZY1234I", True),
        "past-a-book-range": (_BOOK, "SA95-1376", True), "same-digits-no-code": (_CODE, "B62", True),
        "no-book": (_BOOK, "SA99-9999-00", True),
    },
    "unknown": {"unknown-prefix": (_MESSAGE, "QQX123I")},
}


def test_absent_means_no_spelling_in_the_whole_index():
    """One read of all of them, in the order of their names, so a verdict given to a neighbour shows too."""
    rows = sorted((name, why, verdict) for verdict, names in _NAMES.items() for why, name in names.items())

    async def ask():
        return await read_filed(await _index(), HashEmbedder(), "c", [NamedIdentifier(*name) for name, _, _ in rows])

    found = asyncio.run(ask())
    assert {why: verdict for (_, why, _), verdict in zip(rows, found, strict=True)} == {why: verdict for _, why, verdict in rows}


@pytest.mark.parametrize("value", ["ZZQ705I", "QZY1234I"], ids=["texts-of-a-range", "texts-of-a-form"])
def test_a_read_that_was_cut_proves_nothing(monkeypatch, value):
    monkeypatch.setattr(filed, "READ_LIMIT", 1)

    async def ask():
        return await read_filed(await _index(), HashEmbedder(), "c", [NamedIdentifier(_MESSAGE, value, True)])

    assert asyncio.run(ask()) == ["unknown"]


def test_more_texts_of_a_manuals_form_letters_than_one_read_holds_prove_nothing(monkeypatch):
    monkeypatch.setattr(filed, "BESIDE_LIMIT", 1)

    async def ask():
        client = await _new_index()
        await client.upsert("c", [models.PointStruct(
            id=at, vector={"bm25": models.SparseVector(**dict(zip(
                ("indices", "values"), HashEmbedder().sparse(["GC96 original text"])[0], strict=True)))},
            payload={"text": "GC96 original text"}) for at in (90, 91)])
        return await read_filed(client, HashEmbedder(), "c", [NamedIdentifier(_BOOK, "GC96-4321", True)])

    assert asyncio.run(ask()) == ["unknown"]


@pytest.mark.parametrize(("text", "named"), [
    ("What does ief999x mean?", [(_MESSAGE, "IEF999X", True)]),
    ("12.01.07 JOB01234  $HASP999 ZZQ711I STEP DONE", [(_MESSAGE, "HASP999", False), (_MESSAGE, "ZZQ711I", False)]),
    ("מה המשמעות של ההודעה ZZQ711I ושל ההודעה ה-ZZQ71I?", [(_MESSAGE, "ZZQ711I", True), (_MESSAGE, "ZZQ71I", True)]),
    ("Job ZZQ711I read USER.ZZQ712I and MSG=ZZQ713I", []),
    ("00000010 FFFF001A ZZQ711I 0000001A FFFF001B", []),
    ("abend S0C4, then ABEND=S000 U0000, model S9F9, S020 abends\n//S020 EXEC PGM=SORT", [(_CODE, "0C4", True)]),
    ("the manual SA99-9999-07, not SA99-1234-05-03", [(_BOOK, "SA99-9999-07", True)]),
], ids=["folded-case", "console-line", "hebrew", "names-of-other-things", "hex-dump", "codes", "books"])
def test_only_what_is_certainly_an_identifier_is_looked_up(text, named):
    names, _ = not_filed.named_identifiers(text)
    assert [(n.family, n.value, n.cued) for n in names] == named


class _Index:
    """The reader's double: `absent` values are absent, everything else filed."""

    def __init__(self, *absent: str, fault: Exception | None = None):
        self.absent, self.fault, self.asked = absent, fault, []

    async def __call__(self, names, *, settings):
        self.asked.append([n.value for n in names])
        if self.fault is not None:
            raise self.fault
        return ["absent" if n.value in self.absent else "filed" for n in names]


_HITS = [_entry("ZZQ701I"), _entry("ZZQ702I")]
_DECLINE = "Nothing in the supplied excerpts answers this question about ZZQ711I.\n\nCitations:\n"


async def _turn(question, index, *, on=True, hits=_HITS, stream=False, **fields):
    llm = CoreFakeLLM(content=_DECLINE)
    settings = _settings(answer_not_filed_enabled=on, answer_select_enabled=False, answer_expand_enabled=False)
    deps = replace(_deps(settings, llm, lambda *_a, **_k: (list(hits), "identifier", {})), filed=index)
    source = AnswerCoreInput(query=question, **fields)
    if stream:
        events = [event async for event in execute_answer_core_stream(source, deps)]
        return events[-1]["output"], events[0]["delta"], llm
    output = await execute_answer_core(source, deps)
    return output, llm.calls[0]["messages"][-1].content if llm.calls else None, llm


_LINE = "Not in the indexed manuals: ZZQ711I."


@pytest.mark.anyio
@pytest.mark.parametrize("question", ["What does message ZZQ711I mean?", "מה המשמעות של ההודעה ה-ZZQ711I?", "zzq711i",
                                      "Message ZZQ711I: how do I fix?"])
async def test_a_question_about_an_absent_identifier_gets_a_refusal_and_titles(question):
    output, prompt, _ = await _turn(question, _Index("ZZQ711I"))
    assert prompt.startswith(_LINE) and "Say nothing else about what it means" in prompt and "Decline." in prompt
    assert f"- {_HITS[0].cite}\n- {_HITS[1].cite}" in prompt
    assert _HITS[0].text not in prompt and "original synthetic entry text" not in prompt
    assert output.answer.startswith(f"{_LINE}\n\nNothing in the supplied excerpts")
    assert (output.verification_state, output.supplied) == ("insufficient_evidence", ())
    assert output.timings == {"not_filed_checked": 1, "not_filed": 1, "not_filed_alone": 1, "not_filed_failed": 0}


@pytest.mark.anyio
@pytest.mark.parametrize(("question", "fields"), [
    ("What do ZZQ711I and ZZQ701I mean?", {}),
    ("After ZZQ711I, how do I size the LFAREA?", {}),
    ("What does ZZQ711I mean?", {"splunk_context": "ZZQ711I SYNTHETIC FILE EMPTY"}),
    ("What does ZZQ711I mean?", {"zos": ZosObservation(
        target="A.B(C)", outcome="complete", acquired_at="2026-12-10T02:15:00Z",
        body="/* ZZQ711I: SYNTHETIC FILE EMPTY */", byte_count=35)}),
    ("ZZQ711I USER CODE 4\nWhat does it mean?", {}),
    ("zzq711i: user code 4. What does it mean?", {}),
    ("zzq711i is about an abend. What does zzq711i mean?", {}),
    ("What does ZZQ711I mean, we got it with code 4", {}),
], ids=["also-a-filed-one", "also-something-general", "telemetry", "a-live-read", "pasted-text", "said-after-a-colon",
        "said-in-its-own-sentence", "said-in-the-question"])
async def test_every_other_question_keeps_its_excerpts_and_what_the_turn_says_of_the_identifier(question, fields):
    output, prompt, _ = await _turn(question, _Index("ZZQ711I"), **fields)
    assert prompt.startswith(_LINE) and "Decline." not in prompt
    assert "You may repeat what the question, a text pasted into it, or a record or live read" in prompt
    assert all(hit.text in prompt for hit in _HITS)
    assert _LINE in output.answer


@pytest.mark.parametrize("alone", [True, False])
def test_while_readers_are_limited_absence_is_claimed_of_what_the_user_may_read(alone):
    """It would be false of the index, and would tell that there is more (ADR-0037)."""
    found = not_filed.NotFiled(checked=1, names=("ZZQ711I",), limited=True)
    assert found.line() == "Not in the manuals you can read: ZZQ711I."
    told = found.refusal(alone=alone)
    assert told.startswith("Not in the manuals you can read: ZZQ711I. Code searched every page of the manuals you can read ")
    assert "index" not in told


@pytest.mark.anyio
async def test_a_follow_up_keeps_its_excerpts_and_the_refusal_of_the_question_it_leans_on():
    messages = [ChatMessage(role="user", content="What does ZZQ711I mean?"),
                ChatMessage(role="assistant", content="It is not documented."),
                ChatMessage(role="user", content="and what should I do about it?")]
    output, prompt, _ = await _turn(messages[-1].content, _Index("ZZQ711I"), is_chat=True, messages=messages)
    assert prompt.startswith(_LINE) and _HITS[0].text in prompt
    assert output.answer.startswith(_LINE)


@pytest.mark.anyio
async def test_a_pasted_log_asks_for_a_bounded_number_and_names_a_few():
    ids = [f"ZZQ{n}I" for n in range(710, 740)]
    index = _Index(*ids)
    output, _, _ = await _turn("\n".join(["Why did it fail?", *(f"{i} SYNTHETIC CONDITION" for i in ids)]), index)
    assert index.asked == [ids[:24]]
    assert output.answer.startswith(f"Not in the indexed manuals: {', '.join(ids[:8])}, +16 more.\n\n")
    assert output.timings["not_filed_alone"] == 0


@pytest.mark.anyio
@pytest.mark.parametrize("index", [_Index(), _Index("ZZQ711I", fault=RuntimeError("canary-QX9"))], ids=["filed", "failed"])
async def test_nothing_proved_changes_nothing_but_the_count(index):
    output, _, llm = await _turn("What does ZZQ711I mean?", index)
    plain, _, off = await _turn("What does ZZQ711I mean?", index, on=False)
    assert llm.calls == off.calls and output.answer == plain.answer
    assert output.timings["not_filed"] == 0 and output.timings["not_filed_failed"] == bool(index.fault)


@pytest.mark.anyio
async def test_off_no_lookup_is_made_and_the_turn_is_as_without_it():
    index = _Index("ZZQ711I")
    wired, _, wired_llm = await _turn("What does ZZQ711I mean?", index, on=False)
    bare, _, bare_llm = await _turn("What does ZZQ711I mean?", None, on=False)
    assert index.asked == [] and wired == bare and wired_llm.calls == bare_llm.calls


@pytest.mark.anyio
async def test_the_line_comes_first_in_a_stream_and_above_the_text_for_no_hits():
    _, first, _ = await _turn("What does ZZQ711I mean?", _Index("ZZQ711I"), stream=True)
    assert first == f"{_LINE}\n\n"
    empty, _, llm = await _turn("What does ZZQ711I mean?", _Index("ZZQ711I"), hits=[])
    assert empty.answer.startswith(f"{_LINE}\n\nNo manual excerpts carry ZZQ711I") and llm.calls == []
