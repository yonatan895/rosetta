"""Identifiers of a question that no indexed text holds (docs/agent.md#not-filed). The first part asks
the index reader over a real in-memory collection; the rest drives the answer core."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from qdrant_client import models
from qdrant_client.async_qdrant_client import AsyncQdrantClient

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


async def _index() -> AsyncQdrantClient:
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


@pytest.mark.parametrize(("name", "verdict"), [
    (NamedIdentifier(_MESSAGE, "ZZQ711I"), "absent"),
    (NamedIdentifier(_MESSAGE, "ZZQ799I"), "filed"),
    (NamedIdentifier(_MESSAGE, "ZZQ0701I"), "filed"),
    (NamedIdentifier(_MESSAGE, "ZZQ701W"), "filed"),
    (NamedIdentifier(_MESSAGE, "ZZQ455I", cued=True), "filed"),
    (NamedIdentifier(_MESSAGE, "ZZQ655I", cued=True), "filed"),
    (NamedIdentifier(_MESSAGE, "ZZQ725I"), "absent"),
    (NamedIdentifier(_MESSAGE, "ZZQ777I"), "filed"),
    (NamedIdentifier(_MESSAGE, "QQX123I"), "unknown"),
    (NamedIdentifier(_MESSAGE, "QQX123I", cued=True), "absent"),
    (NamedIdentifier(_MESSAGE, "QZQC311I", cued=True), "filed"),
    (NamedIdentifier(_MESSAGE, "QZQC312I", cued=True), "absent"),
    (NamedIdentifier(_MESSAGE, "QZW317I", cued=True), "filed"),
    (NamedIdentifier(_MESSAGE, "QZR3452E", cued=True), "filed"),
    (NamedIdentifier(_MESSAGE, "QZT123I", cued=True), "absent"),
    (NamedIdentifier(_MESSAGE, "QYA464I", cued=True), "filed"),
    (NamedIdentifier(_MESSAGE, "QYA504I", cued=True), "absent"),
    (NamedIdentifier(_MESSAGE, "QYB655I", cued=True), "filed"),
    (NamedIdentifier(_MESSAGE, "QYC2457I", cued=True), "filed"),
    (NamedIdentifier(_MESSAGE, "QYC8412E", cued=True), "filed"),
    (NamedIdentifier(_MESSAGE, "QYD180I", cued=True), "filed"),
    (NamedIdentifier(_MESSAGE, "QYE1060E", cued=True), "filed"),
    (NamedIdentifier(_MESSAGE, "QYF300I", cued=True), "absent"),
    (NamedIdentifier(_MESSAGE, "QZVA124I", cued=True), "filed"),
    (NamedIdentifier(_MESSAGE, "QZUC311I", cued=True), "filed"),
    (NamedIdentifier(_MESSAGE, "QZY1234I", cued=True), "absent"),
    (NamedIdentifier(_CODE, "U5129", cued=True), "filed"),
    (NamedIdentifier(_CODE, "77A", cued=True), "filed"),
    (NamedIdentifier(_BOOK, "SA95-1374", cued=True), "filed"),
    (NamedIdentifier(_BOOK, "SA95-1376", cued=True), "absent"),
    (NamedIdentifier(_BOOK, "SA94-6250", cued=True), "filed"),
    (NamedIdentifier(_BOOK, "SA97-4321", cued=True), "filed"),
    (NamedIdentifier(_BOOK, "SA98-4321", cued=True), "filed"),
    (NamedIdentifier(_CODE, "0C4", cued=True), "filed"),
    (NamedIdentifier(_CODE, "D37", cued=True), "filed"),
    (NamedIdentifier(_CODE, "U4091", cued=True), "filed"),
    (NamedIdentifier(_CODE, "B62", cued=True), "absent"),
    (NamedIdentifier(_BOOK, "SA88-0001-07"), "filed"),
    (NamedIdentifier(_BOOK, "SA99-1234"), "filed"),
    (NamedIdentifier(_BOOK, "SA99-9999-00", cued=True), "absent"),
], ids=["gap-between-filed", "payload-only", "leading-zero", "other-severity", "family", "range",
        "a-list-is-no-range", "written-apart", "unknown-prefix", "called-a-message",
        "prefix-letter-varies", "prefix-form-of-another-number", "digit-varies", "digits-and-type-vary",
        "a-form-without-a-digit", "range-with-odd-ends", "past-its-end", "whole-volume",
        "prefix-in-another-cell", "in-a-list-beside-the-prefix", "hex-range", "second-end-bare", "list-of-new-ones",
        "capital-n", "capital-x", "small-first-letter-is-no-form", "code-digit-varies",
        "hebrew-code-word", "book-range", "past-a-book-range", "book-range-with-a-bare-end", "book-number-varies", "book-series-varies", "with-its-S",
        "x37", "bare-user-code", "same-digits-no-code", "other-edition", "named-in-text", "no-book"])
def test_absent_means_no_spelling_in_the_whole_index(name, verdict):
    async def ask():
        return await read_filed(await _index(), HashEmbedder(), "c", [name])

    assert asyncio.run(ask()) == [verdict]


@pytest.mark.parametrize("value", ["ZZQ705I", "QZY1234I"], ids=["texts-of-a-range", "texts-of-a-form"])
def test_a_read_that_was_cut_proves_nothing(monkeypatch, value):
    monkeypatch.setattr(filed, "READ_LIMIT", 1)

    async def ask():
        return await read_filed(await _index(), HashEmbedder(), "c", [NamedIdentifier(_MESSAGE, value, True)])

    assert asyncio.run(ask()) == ["unknown"]


def test_more_texts_of_a_manuals_form_letters_than_one_read_holds_prove_nothing(monkeypatch):
    monkeypatch.setattr(filed, "BESIDE_LIMIT", 1)

    async def ask():
        client = await _index()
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
