"""The first places of a request for a script (docs/agent.md#script-places). The turns run over a real
in-memory collection, through the resources that serve them."""

from __future__ import annotations

import logging

import pytest
from qdrant_client import models
from qdrant_client.async_qdrant_client import AsyncQdrantClient

from rosetta.agent import script_places
from rosetta.agent.answer_core import AnswerCoreInput, plan_search, retrieve_for_answer
from rosetta.agent.resources import AgentResources
from rosetta.ingest.chunk import make_chunk_id
from rosetta.ingest.embed import HashEmbedder
from rosetta.retrieve.query import async_search
from tests.test_answer_core import CoreFakeLLM, _settings

_ASKED = "Write a JCL job that copies TEST.INPUT with IEBGENER. The last one ended with abend S0C4."
_JOB = """//COPY JOB (ACCT),'COPY',CLASS=A
//S1 EXEC PGM=IEBGENER
//SYSUT1 DD DSN=ANY.INPUT,DISP=SHR
//SYSUT2 DD SYSOUT=*"""
_PLACES = 6


def _document(name: str, *texts: str, product: str = "z/OS", close: bool = False, codes: tuple[str, ...] = ()):
    """The points of one document, a passage a page; 'close': its vectors are the request's own."""
    searched = f"{_ASKED} JCL example"
    for page, text in enumerate(texts, 1):
        (indices, values), = HashEmbedder().sparse([text])
        yield models.PointStruct(
            id=make_chunk_id(name, "H", page, page - 1),
            vector={"dense": HashEmbedder().dense([searched if close else text])[0],
                    "bm25": models.SparseVector(indices=indices, values=values)},
            payload={"doc_id": name, "source_rev": name, "product": product, "title": name, "heading_path": "H",
                     "page_start": page, "page_end": page, "text": text, "message_ids": [], "members": [],
                     "system_codes": list(codes), "chunk_type": "narrative"})


_MANUALS = [
    *(p for n in range(8) for p in _document(f"manual-{n}", f"A job copies with IEBGENER, original note {n}")),
    *_document("codes", "S0C4 is a synthetic abend of a job", codes=("0C4",)),
    *_document("fragment", "Write a JCL job example that copies with IEBGENER\n//S1 EXEC PGM=IEBGENER"),
    *_document("example", f"An example job that copies\n{_JOB}"),
]
_SITE = [
    *_document("General rules", "A job copies: a rule for every script", product="guidance"),
    *_document("JCL rules", "One rule for a job", product="guidance"),
    *_document("REXX rules", _ASKED, product="guidance", close=True),
    *_document("other-shelf", _JOB, product="scripts-rexx", close=True),
]


async def _turn(points, *, asked: str = _ASKED, on: bool = True, product: str | None = None):
    client = AsyncQdrantClient(":memory:")
    size = len(HashEmbedder().dense(["x"])[0])
    await client.create_collection(
        "c", vectors_config={"dense": models.VectorParams(size=size, distance=models.Distance.COSINE)},
        sparse_vectors_config={"bm25": models.SparseVectorParams(modifier=models.Modifier.IDF)})
    await client.upsert("c", points)
    settings = _settings(qdrant_collection="c", answer_script_places_enabled=on, answer_hit_limit=_PLACES,
                         answer_select_enabled=False, answer_expand_enabled=False)
    deps = AgentResources(settings=settings, qdrant=client, embedder=HashEmbedder(), reranker=None,
                          llm=CoreFakeLLM(), tokenizer=None, search=async_search).core_deps()
    source = AnswerCoreInput(query=asked, product=product)
    return await retrieve_for_answer(await plan_search(source, deps), source, deps)


@pytest.mark.anyio
async def test_guidance_an_approved_script_and_a_whole_example_take_the_places_of_the_last_excerpts():
    script = list(_document("approved", "First half", "Second half", product="scripts-jcl", close=True))
    found = await _turn([*_MANUALS, *_SITE, *script])
    names = [hit.doc_id for hit in found.hits]
    assert names[:5] == ["JCL rules", "General rules", "approved", "approved", "example"]
    assert [hit.text for hit in found.hits[2:4]] == ["First half", "Second half"]
    assert len(names) == _PLACES == len({hit.chunk_id for hit in found.hits})
    assert {key: found.timings[key] for key in found.timings if key.startswith("script_")} == {
        "script_guidance": 2, "script_shelf": 2, "script_example": 1}


@pytest.mark.anyio
async def test_a_name_in_a_request_for_a_script_filters_nothing_and_in_a_question_it_still_does():
    on, off = await _turn(_MANUALS), await _turn(_MANUALS, on=False)
    question = await _turn(_MANUALS, asked="Which copies ended with abend S0C4?")
    assert on.hits[0].doc_id == "example" and len(on.hits) == _PLACES
    assert [hit.doc_id for hit in off.hits] == [hit.doc_id for hit in question.hits] == ["codes"]
    assert off.kind == question.kind == "identifier" and not [key for key in off.timings if key.startswith("script_")]


def _too_long():
    """A script of one passage more than is sent, the store returning the last passage last."""
    for n in range(1000):
        points = list(_document(f"long-{n}", *"ABCDE", product="scripts-jcl", close=True))
        if max(points, key=lambda point: point.id) is points[-1]:
            return points
    raise AssertionError("no such document")


@pytest.mark.anyio
@pytest.mark.parametrize("script", [
    pytest.param(list(_document("far", _JOB, product="scripts-jcl")), id="of-another-kind"),
    pytest.param(_too_long(), id="too-long-to-send-whole"),
])
async def test_an_approved_script_is_sent_close_and_whole_or_not_at_all(script):
    found = await _turn([*_MANUALS, *_SITE, *script])
    assert found.timings["script_shelf"] == 0 and script[0].payload["doc_id"] not in {h.doc_id for h in found.hits[:3]}


@pytest.mark.anyio
async def test_a_request_bound_to_a_product_gets_places_of_that_product_only():
    found = await _turn([*_MANUALS, *_SITE], product="z/OS")
    assert found.hits[0].doc_id == "example" and {hit.product for hit in found.hits} == {"z/OS"}


@pytest.mark.anyio
async def test_a_failed_read_leaves_the_excerpts_and_logs_no_text(monkeypatch, caplog):
    async def fail(*_args, **_kwargs):
        raise RuntimeError("canary-upstream-QX9")

    monkeypatch.setattr("rosetta.agent.resources.read_places", fail)
    with caplog.at_level(logging.WARNING):
        found = await _turn([*_MANUALS, *_SITE])
    assert len(found.hits) == _PLACES and "script places failed (RuntimeError)" in caplog.text
    assert "canary" not in caplog.text and "TEST.INPUT" not in caplog.text


_REXX = """/* REXX */
arg name
if name = '' then do
  say 'no name'
  exit 8
end
say 'hello' name
total = 1
exit 0"""
_HLASM = """COPYIT   CSECT
         STM   14,12,12(13)
         LR    12,15
         USING COPYIT,12
         ST    13,SAVE+4
         LA    13,SAVE
         L     13,SAVE+4
         LM    14,12,12(13)
         SR    15,15
         BR    14
SAVE     DS    18F
         LTORG ,"""
_C = "int main(void)\n{\n  puts(\"done\");\n  return 0;\n}"


@pytest.mark.parametrize(("language", "text", "whole"), [
    ("JCL", _JOB, True), ("REXX", _REXX, True), ("HLASM", _HLASM, True), ("C", _C, True),
    ("JCL", f"{_JOB}\n//SYSIN\nDD DUMMY", False),
    ("REXX", _REXX.replace("end\n", ""), False), ("HLASM", _HLASM.replace("BR    14", "B     NEXT"), False),
    ("C", _C.removesuffix("}"), False), ("C", _C.replace("puts", "std::puts"), False),
    ("REXX", _REXX.replace("total = 1", "..."), False),
], ids=["job", "exec", "module", "program", "lines-torn", "block-open", "no-return", "brace-open", "c++", "part-left-out"])
def test_only_a_whole_script_of_the_language_is_an_example(language, text, whole):
    assert script_places.is_whole_example(language, f"An original example:\n{text}\nIt ends here.") is whole


@pytest.mark.parametrize(("asked", "language"), [
    ("Write a REXX exec that reads the job log of a JCL job", "REXX"), ("כתוב תוכנית בREXX", "REXX"),
    ("Write a job that assembles an HLASM module", "JCL"), ("Change the step so that PGM=SORT runs last", "JCL"),
    ("Write a function in C", "C"), ("Create a C++ class", None), ("Write a program that runs in CLASS=C", None),
])
def test_the_language_is_the_one_that_is_asked_for(asked, language):
    assert script_places.named_language(asked) == language
