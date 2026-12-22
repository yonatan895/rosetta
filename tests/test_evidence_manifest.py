"""Evidence-manifest citation validation: the allowlist and [n] -> excerpt map come from the
final supplied-evidence manifest, never retrieval; bracket inference reads the answer after fence
processing (markers inside dropped or extracted fences are not provenance).
"""

from __future__ import annotations

import pytest

from rosetta.agent.answer import (
    EvidenceEntry,
    PromptEvidence,
    build_messages,
    parse_answer,
)
from rosetta.agent.answer_core import (
    AnswerCoreDeps,
    AnswerCoreInput,
    execute_answer_core,
    execute_answer_core_stream,
)
from rosetta.agent.model_adapter import ModelAdapter
from rosetta.agent.tokenizer import FallbackTokenizer
from rosetta.config import Settings
from rosetta.ports import ChatMessage, ChatResult, TokenUsage
from rosetta.retrieve.query import SearchHit
from tests.fakes import make_evidence

# ~65-char header + 340 body = 406/excerpt: the 1000-char budget packs exactly two, and the
# third would leave a sub-200 tail, so packing stops without a partial.
_SUPPLIED_TEXT = "S" * 340
_PARTIAL_TEXT = "P" * 500


def _settings(**overrides) -> Settings:
    return Settings(
        _env_file=None,
        llm_base_url="http://llm.internal/v1",
        llm_model_reasoning="test-reasoning-model",
        embed_mode="hash",
        allow_hash_mode=True,
        **overrides,
    )


def _hit(i: int, text: str | None = None) -> SearchHit:
    return SearchHit(
        chunk_id=f"chunk-{i}",
        score=1.0 - i * 0.05,
        cite=f"SA22-0000-0{i} Synthetic Reference, Chapter {i} > IEA500I, p. 1-{i}",
        heading=f"Chapter {i} > IEA500I",
        text=text if text is not None else f"Excerpt {i} body " * 20,
        doc_id=f"SA22-0000-0{i}",
        title="Synthetic Reference",
        page_label=f"1-{i}",
        chunk_type="message",
        message_ids=("IEA500I",),
    )


class CitingLLM:
    def __init__(self, content: str) -> None:
        self.content = content
        self.messages: list[ChatMessage] | None = None

    def chat(self, messages, reasoning_effort=None, temperature=None):
        self.messages = messages
        return ChatResult(content=self.content, finish_reason="stop", usage=TokenUsage())


class StreamingCitingLLM:
    def __init__(self, content: str) -> None:
        self.content = content

    async def chat_stream(self, messages, reasoning_effort=None, temperature=None):
        yield {"type": "token", "delta": self.content, "ttft_ms": 1}
        yield {"type": "done", "finish_reason": "stop", "usage": TokenUsage(), "ttft_ms": 1}


class OvershootTokenizer(FallbackTokenizer):
    """Reports a prompt over any window, so the verify loop trims every excerpt away."""

    def count_messages(self, messages, *, reasoning_effort=None) -> int:
        return 10**9


def _deps(settings: Settings, llm, **kwargs) -> AnswerCoreDeps:
    async def unexpected_retrieval(*args, **kwargs):
        raise AssertionError("precomputed evidence must not trigger another retrieval")

    return AnswerCoreDeps(
        settings=settings,
        llm=ModelAdapter(llm),
        retrieve=unexpected_retrieval,
        **kwargs,
    )


def _user_content(messages: list[ChatMessage]) -> str:
    return next(m.content for m in messages if m.role == "user")


def test_manifest_lists_only_supplied_excerpts():
    hits = [_hit(i, _SUPPLIED_TEXT) for i in range(1, 9)]
    prepared = build_messages(
        "IEA500I", hits, complexity="simple", max_context_chars=1000
    )

    entries = prepared.evidence.entries
    assert [e.prompt_index for e in entries] == [1, 2]
    assert [e.cite for e in entries] == [hits[0].cite, hits[1].cite]
    assert prepared.evidence.omitted_indices == (3, 4, 5, 6, 7, 8)
    assert all(not e.truncated for e in entries)
    assert all(e.included_chars == e.source_chars for e in entries)
    assert "[3]" not in _user_content(prepared.messages)


def test_manifest_records_partial_tail_boundaries():
    hits = [_hit(i, _PARTIAL_TEXT) for i in range(1, 5)]
    prepared = build_messages(
        "IEA500I", hits, complexity="simple", max_context_chars=1000
    )

    entries = prepared.evidence.entries
    assert [e.prompt_index for e in entries] == [1, 2]
    tail = entries[-1]
    assert tail.truncated is True
    assert 0 < tail.included_chars < tail.source_chars
    assert tail.source_chars == len(_PARTIAL_TEXT)
    assert prepared.evidence.omitted_indices == (3, 4)


def test_reordered_blocks_keep_the_same_evidence_labels():
    hits = [_hit(1, _SUPPLIED_TEXT), _hit(2, _SUPPLIED_TEXT)]
    prepared = build_messages("IEA500I", hits, complexity="simple", order="stable_cache")

    assert [e.prompt_index for e in prepared.evidence.entries] == [1, 2]
    parsed = parse_answer("See [2].", prepared.evidence)
    assert parsed.citations == [hits[1].cite]
    assert parsed.inferred_indices == [2]


def test_manifest_keeps_distinct_identity_for_duplicate_cites():
    shared = _hit(1).cite
    hits = [
        _hit(1, "First body"),
        _hit(2, "Second body").model_copy(update={"cite": shared}),
    ]
    prepared = build_messages("IEA500I", hits, complexity="simple")

    entries = prepared.evidence.entries
    assert [e.cite for e in entries] == [shared, shared]
    assert entries[0].chunk_id != entries[1].chunk_id
    assert prepared.evidence.allowed_citations == frozenset({shared})


def test_manifest_maps_nonconsecutive_labels_without_rank_arithmetic():
    """A packer may retain nonconsecutive excerpts, so [n] must use the label map."""
    cites = [_hit(1).cite, _hit(2).cite]
    evidence = PromptEvidence(
        entries=(
            EvidenceEntry(
                prompt_index=2,
                chunk_id="c2",
                doc_id="D2",
                cite=cites[0],
                truncated=False,
                included_chars=1,
                source_chars=1,
                est_tokens=1,
            ),
            EvidenceEntry(
                prompt_index=5,
                chunk_id="c5",
                doc_id="D5",
                cite=cites[1],
                truncated=False,
                included_chars=1,
                source_chars=1,
                est_tokens=1,
            ),
        ),
        omitted_indices=(1, 3, 4),
    )
    parsed = parse_answer("See [5]. Also [2].", evidence)
    assert parsed.citations == [cites[1], cites[0]]
    assert parsed.inferred_indices == [5, 2]


@pytest.mark.anyio
async def test_retrieved_but_omitted_explicit_citation_rejected():
    hits = [_hit(i, _SUPPLIED_TEXT) for i in range(1, 9)]
    llm = CitingLLM(f"Reissue the command.\n\nCitations:\n{hits[7].cite}\n")
    out = await execute_answer_core(
        AnswerCoreInput(query="IEA500I", hits=hits, query_kind="identifier"),
        _deps(_settings(prompt_max_context_chars=1000), llm),
    )

    assert out.citations == []
    assert out.citations_inferred is False
    assert out.parsed.cites_rejected_unmapped == 1
    assert out.answer == "Reissue the command."
    # Check the outgoing prompt itself, not the budget math.
    assert llm.messages is not None
    prompt = _user_content(llm.messages)
    assert "[1]" in prompt and "[2]" in prompt
    assert "[3]" not in prompt and "[8]" not in prompt


@pytest.mark.anyio
async def test_retrieved_but_omitted_bracket_marker_rejected():
    hits = [_hit(i, _SUPPLIED_TEXT) for i in range(1, 9)]
    llm = CitingLLM("Reissue the command. See [8].")
    out = await execute_answer_core(
        AnswerCoreInput(query="IEA500I", hits=hits, query_kind="identifier"),
        _deps(_settings(prompt_max_context_chars=1000), llm),
    )

    assert out.citations == []
    assert out.inferred_indices == []
    assert out.citations_inferred is False
    assert out.parsed.inline_bracket_present is True


@pytest.mark.anyio
async def test_supplied_explicit_citation_still_accepted():
    hits = [_hit(i, _SUPPLIED_TEXT) for i in range(1, 9)]
    supplied = hits[1]
    llm = CitingLLM(f"Reissue the command.\n\nCitations:\n{supplied.cite}\n")
    out = await execute_answer_core(
        AnswerCoreInput(query="IEA500I", hits=hits, query_kind="identifier"),
        _deps(_settings(prompt_max_context_chars=1000), llm),
    )

    assert out.citations == [supplied.cite]
    assert out.citations_inferred is False
    assert [e.prompt_index for e in out.evidence.entries] == [1, 2]
    # Retrieval list is retained separately for diagnostics.
    assert out.hits == hits


@pytest.mark.anyio
async def test_supplied_bracket_marker_maps_to_prompt_label():
    hits = [_hit(i, _SUPPLIED_TEXT) for i in range(1, 9)]
    llm = CitingLLM("Reissue the command. See [2].")
    out = await execute_answer_core(
        AnswerCoreInput(query="IEA500I", hits=hits, query_kind="identifier"),
        _deps(_settings(prompt_max_context_chars=1000), llm),
    )

    assert out.citations == [hits[1].cite]
    assert out.citations_inferred is True
    assert out.inferred_indices == [2]


@pytest.mark.anyio
async def test_example_cite_is_not_evidence_when_all_excerpts_trimmed():
    """An irreducible budget fails before generation: the model never sees an over-budget prompt."""
    from rosetta.agent.answer import PromptBudgetExceeded

    hits = [_hit(1), _hit(2)]
    llm = CitingLLM("Answer text.\n\nCitations:\n")
    with pytest.raises(PromptBudgetExceeded):
        await execute_answer_core(
            AnswerCoreInput(query="IEA500I", hits=hits, query_kind="identifier"),
            _deps(_settings(), llm, tokenizer=OvershootTokenizer()),
        )
    assert llm.messages is None


@pytest.mark.anyio
async def test_prior_turn_citation_is_not_current_evidence():
    current = _hit(1, _SUPPLIED_TEXT)
    previous = _hit(2)
    messages = [
        ChatMessage(role="user", content="What is IEA500I?"),
        ChatMessage(
            role="assistant",
            content=f"Documented earlier.\n\nCitations:\n{previous.cite}",
        ),
        ChatMessage(role="user", content="How do I resolve it?"),
    ]
    llm = CitingLLM(f"Reissue the command.\n\nCitations:\n{previous.cite}\n")
    out = await execute_answer_core(
        AnswerCoreInput(
            query="How do I resolve it?",
            messages=messages,
            is_chat=True,
            hits=[current],
            query_kind="identifier",
        ),
        _deps(_settings(), llm),
    )

    assert out.citations == []
    assert out.parsed.cites_rejected_unmapped == 1
    assert [e.cite for e in out.evidence.entries] == [current.cite]


@pytest.mark.anyio
async def test_omitted_citation_rejected_identically_in_stream_and_json():
    hits = [_hit(i, _SUPPLIED_TEXT) for i in range(1, 9)]
    omitted = hits[7]
    content = f"Reissue the command.\n\nCitations:\n{omitted.cite}\n"

    json_out = await execute_answer_core(
        AnswerCoreInput(query="IEA500I", hits=hits, query_kind="identifier"),
        _deps(_settings(prompt_max_context_chars=1000), CitingLLM(content)),
    )
    items = [
        item
        async for item in execute_answer_core_stream(
            AnswerCoreInput(query="IEA500I", hits=hits, query_kind="identifier"),
            _deps(_settings(prompt_max_context_chars=1000), StreamingCitingLLM(content)),
        )
    ]
    stream_out = items[-1]["output"]

    assert [i["type"] for i in items] == ["token", "final"]
    for field in ("answer", "citations", "citations_inferred", "inferred_indices"):
        assert getattr(stream_out, field) == getattr(json_out, field)
    assert stream_out.citations == []
    assert [e.prompt_index for e in stream_out.evidence.entries] == [1, 2]


def _marker_cases():
    cites = [_hit(1).cite, _hit(2).cite]
    return cites, make_evidence(cites)


@pytest.mark.parametrize(
    "content,expected_indices,inline",
    [
        ("Points from [1].", [1], True),
        ("Points from [1, 2].", [1, 2], True),
        ("Summarized in [1] and [2].", [1, 2], True),
        ("z/OS (3.1), APARs (1, 2), option (2).", [], False),
        ("Broken marker [1.5].", [], False),
        ("See [0].", [], True),
        ("See [99].", [], True),
    ],
)
def test_bracket_marker_grammar(content, expected_indices, inline):
    cites, evidence = _marker_cases()
    parsed = parse_answer(content, evidence)
    assert parsed.citations == [cites[i - 1] for i in expected_indices]
    assert parsed.inferred_indices == expected_indices
    assert parsed.citations_inferred == bool(expected_indices)
    assert parsed.inline_bracket_present is inline


def test_marker_in_dropped_or_extracted_fence_is_not_provenance():
    _, evidence = _marker_cases()
    parsed = parse_answer("```thinking\nconsider [1] carefully\n```\nFinal answer.", evidence)
    assert parsed.citations == []
    assert parsed.citations_inferred is False
    assert parsed.inline_bracket_present is False
    parsed = parse_answer("```jcl\n// STEP [1]\n```\nFinal answer.", evidence)
    assert parsed.citations == []
    assert parsed.script == "// STEP [1]"
    assert parsed.inline_bracket_present is False


def test_example_cite_alone_in_citations_block_is_not_supplied():
    """Rejected even though the prompt's worked example shows this exact string."""
    example = _hit(1).cite
    parsed = parse_answer(
        f"Answer text.\n\nCitations:\n{example}\n", make_evidence(set())
    )
    assert parsed.citations == []
    assert parsed.citations_inferred is False
    assert parsed.cites_rejected_unmapped == 1


# Shown answer text: the validated citations are the only checked part (docs/agent.md, section 5).
# Two supplied excerpts, one led by an IBM document number and one by a filename stem.
_SHOWN_IBM = "GC28-4410-02 Sample Operations Guide, Restart > Warm start, p. 4-12"
_SHOWN_STEM = "site-runbook Site Runbook, Batch window > Holds, p. 7"
_LQ, _RQ = "\N{LEFT DOUBLE QUOTATION MARK}", "\N{RIGHT DOUBLE QUOTATION MARK}"


def _shown_evidence() -> PromptEvidence:
    return PromptEvidence(entries=tuple(
        EvidenceEntry(prompt_index=i, chunk_id=f"shown-{i}", doc_id=cite.split(" ", 1)[0], cite=cite,
                      truncated=False, included_chars=0, source_chars=0, est_tokens=0)
        for i, cite in enumerate((_SHOWN_IBM, _SHOWN_STEM), 1)
    ))


# (class, body lines, citation-section lines or None for none, lines the counters count)
_SHOWN_CASES = [
    ("plain-led invented entry ending in a supplied reference",
     ["Hold the batch window first.",
      "- Restart Notes GC99-1111-11 Invented Notes, Warm > Cold, page 3 (GC28-4410-02, p. 4-12)."],
     [_SHOWN_IBM], 0),
    ("the same entry led by a hyphenated word",
     ["Hold the batch window first.",
      "- Restart-Notes GC99-1111-11 Invented Notes, Warm > Cold, page 3 (GC28-4410-02, p. 4-12)."],
     [_SHOWN_IBM], 1),
    ("prose led by a hyphenated word ending in a supplied page",
     ["Hold the batch window first.",
      "- Read-only mode keeps every member open, so schedule the copy first (GC28-4410-02, p. 4-12)."],
     [_SHOWN_IBM], 1),
    ("invented list under a bulleted sources line",
     ["Hold the batch window first.", "- Sources:",
      "- Holding Guide GC99-2222-22 Invented Guide, Part 4 > Quotas, page 8."],
     [_SHOWN_IBM], 0),
    ("header word and an invented entry on one line",
     ["Hold the batch window first.", "**Citations:** GC99-3333-33 Invented Manual, Part 1 > Intro, p. 2"],
     [_SHOWN_IBM], 0),
    ("a look-alike verified header over invented bullets",
     ["Hold the batch window first.", "**Validated references:**",
      "- Ref GC99-4444-44 Invented Book, Part 7 > Mounts, p. 9"],
     [_SHOWN_IBM], 0),
    ("invented entry inside the model's own section",
     ["Hold the batch window first."],
     ["GC99-5555-55 Invented Text, Part A > Part B, p. 1", _SHOWN_IBM], 1),
    ("entry for an unsupplied filename-stem document",
     ["Hold the batch window first.", "other-runbook Other Runbook, Restart > Steps, p. 5"],
     [_SHOWN_STEM], 1),
    ("entry for an unsupplied document number",
     ["Hold the batch window first.", "GC99-6666-66 Invented Reference, Part 3 > Codes, p. 11"],
     [_SHOWN_IBM], 1),
    ("curly-quoted list without a header",
     ["Hold the batch window first.", "",
      f"GC28-4410-02 {_LQ}Sample Operations Guide, Restart > Warm start,{_RQ} p. 4-12",
      f"GC99-7777-77 {_LQ}Invented Guide, Part X > Part Y,{_RQ} p. 3"],
     None, 2),
    ("heading path led by a supplied filename stem",
     ["Hold the batch window first.", "site-runbook Site Runbook, Batch window > Holds"],
     [_SHOWN_STEM], 1),
    ("supplied id with a page no excerpt has, plain-led",
     ["Hold the batch window first.",
      "- Tape Handling Overview, Volume rules > Expiry (GC28-4410-02, p. 99)."],
     [_SHOWN_IBM], 0),
    ("the product's list header over an invented bullet, nothing validated",
     ["Hold the batch window first."],
     ["GC99-8888-88 Invented Record, Part 1 > Start, p. 4"], 1),
]


def _shown_content(body: list[str], section: list[str] | None, header: str = "**Citations:**") -> str:
    text = "\n".join(body)
    if section is not None:
        text += f"\n\n{header}\n" + "\n".join(f"- {line}" for line in section) + "\n"
    return text


def _assert_shown_and_checked(content: str, body: list[str], evidence: PromptEvidence):
    parsed = parse_answer(content, evidence)
    shown = [line.strip() for line in parsed.answer.splitlines()]
    for line in body:
        if line.strip():
            assert line.strip() in shown, line
    assert set(parsed.citations) <= evidence.allowed_citations
    return parsed


@pytest.mark.parametrize(("body", "section", "counted"),
                         [case[1:] for case in _SHOWN_CASES], ids=[case[0] for case in _SHOWN_CASES])
def test_every_model_line_outside_its_citation_section_is_shown(body, section, counted):
    """Nothing is removed from the shown answer for looking like a citation; a line the
    citation checks reject is shown and still counted, and only supplied citations validate."""
    parsed = _assert_shown_and_checked(_shown_content(body, section), body, _shown_evidence())
    assert (parsed.cites_rejected_shape_bad + parsed.cites_rejected_unmapped
            + parsed.cites_rejected_fragment) == counted


def test_shown_answer_property_over_generated_answers():
    """A seeded generator mixes prose, inline references, invented entries, heading paths and
    supplied citations in the body over a section of supplied and invented entries."""
    import random

    rng = random.Random(20261212)
    words = ["batch", "window", "member", "restart", "spool", "queue", "hold", "copy"]
    ids = ["GC28-4410-02", "site-runbook", "GC99-1212-12", "spare-notes", "Read-only", "Hold"]

    def body_line() -> str:
        doc = rng.choice(ids)
        lead = rng.choice(["", "- ", "* ", "1. ", "> "])
        page = rng.choice(["4-12", "7", "99", "PDF 3"])
        title = " ".join(rng.choice(words).title() for _ in range(rng.randint(1, 3)))
        return lead + rng.choice([
            f"{rng.choice(words).title()} the {rng.choice(words)} before the {rng.choice(words)}.",
            f"{doc} {title}, {title} > {rng.choice(words).title()}, p. {page}",
            f"{doc} {title}, {title} > {rng.choice(words).title()}",
            f"{rng.choice(ids)} {rng.choice(words)} holds, so {rng.choice(words)} first ({doc}, p. {page}).",
            f"See {doc} for the {rng.choice(words)} rules.",
            rng.choice([_SHOWN_IBM, _SHOWN_STEM]),
        ])

    evidence = _shown_evidence()
    for _ in range(300):
        body = [body_line() for _ in range(rng.randint(1, 6))]
        section = [rng.choice([_SHOWN_IBM, _SHOWN_STEM, body_line()]) for _ in range(rng.randint(1, 3))]
        header = rng.choice(["Citations:", "**Citations:**"])
        _assert_shown_and_checked(_shown_content(body, section, header), body, evidence)


_NUMBERS_ON = {"answer_excerpt_numbers_enabled": True}


@pytest.mark.parametrize(("written", "shown"), [
    ("Do this [1]. Then [ 2, 1 ].", "Do this [#1]. Then [#2, #1]."),
    ("Do this [2, 9].", "Do this [#2] [9: not a supplied excerpt]."),
    ("Long [12345678901].", "Long [12345678901: not a supplied excerpt]."),
    ("Use `A[9]` and ``B`[9]`` [1].", "Use `A[9]` and ``B`[9]`` [#1]."),
    ("```jcl\n//A DD DSN=B[9]\n```\nDone [9].", "```jcl\n//A DD DSN=B[9]\n```\nDone [9: not a supplied excerpt]."),
], ids=["supplied", "one of two", "a long number", "inline code", "a code block"])
def test_an_excerpt_number_is_shown_for_what_it_names(written, shown):
    from rosetta.agent.excerpt_numbers import ExcerptNumbers

    numbers = ExcerptNumbers({1: "cite one", 2: "cite two"})
    assert numbers.feed(written) + numbers.close() == shown


@pytest.mark.parametrize("form", [
    "- ~~~\n  A[1]\n  ~~~\n\nThen <1>.",
    "1. ~~~jcl\n   A[1]\n   ~~~\n2. Then <1>.",
    "> ```\n> A[1]\n> ```\n> Then <1>.",
    "> - ~~~\n>   A[1]\n\nThen <1>.",
    "* ```\n  A[1]\nThen <1>.",
    "About ~~~ <1>.\n~~~\nA[1]\n```\nA[1]\n~~~~\nThen <1>.",
    "````\n```\nA[1]\n```\nA[1]\n```` x\nA[1]\n````\nThen <1>.",
    "```\nA[1]\n- ```\nA[1]",
    "  ~~~\nA[1]\n    ~~~\nA[1]\n   ~~~\nThen <1>.",
    "```A[1]``` and <1>.",
    "Text\n    goes on <1>.\n\n    A[1]\n\nThen <1>.",
    "- Text\n\n    goes on <1>.\n\n      A[1]",
    "```text A[1]\r\nA[1]\r\n```\r\nThen <1>.",
], ids=["list item", "numbered item", "quote", "ends with its quote", "ends with its item", "other character",
        "shorter run or text after it", "open at the end", "indented too far to close", "inline, not a fence",
        "indented block", "indented block in an item", "carriage returns"])
def test_what_is_code_by_commonmark_keeps_its_numbers_in_every_reader(form):
    """Expected by hand from CommonMark's rules: A[1] stands in code, <1> marks a number in text. A
    stream, the whole text and an earlier answer all read the same lines as code."""
    from rosetta.agent.excerpt_numbers import ExcerptNumbers, without_numbers

    written, shown = form.replace("<1>", "[1]"), form.replace("<1>", "[#1]")
    assert ExcerptNumbers({1: "cite one"}).whole(written) == shown
    stream = ExcerptNumbers({1: "cite one"})
    assert "".join(map(stream.feed, written)) + stream.close() == shown
    assert without_numbers(shown) == form.replace(" <1>", "")


def test_no_split_of_a_streamed_answer_changes_its_excerpt_numbers():
    """Generated texts of markers, near-markers and backticks: any split shows what the whole text
    shows, and a text without code shows what one regular expression over the whole text gives."""
    import random
    import re

    from rosetta.agent.excerpt_numbers import ExcerptNumbers, without_numbers

    cites = {n: f"cite {n}" for n in range(1, 6)}
    pieces = ["[", "]", "1", "7", ",", " ", "\n", "`", "```", "~~~", "`" * 300, "\n- ", "\n> ", "\n    ", "a", "[2]", "[3, 8]", "[4", "x" * 90, "1, " * 40]
    rng = random.Random(20261222)

    def by_regex(marker):
        digits = re.findall(r"\d+", marker[0])
        supplied = [d for d in digits if len(d) < 10 and int(d) in cites]
        shown = ["[" + ", ".join(f"#{int(d)}" for d in supplied) + "]"] if supplied else []
        return " ".join(shown + [f"[{d}: not a supplied excerpt]" for d in digits if d not in supplied])

    without_code = 0
    for _ in range(4000):
        text = "".join(rng.choice(pieces) for _ in range(rng.randint(1, 25)))
        whole = ExcerptNumbers(cites)
        shown = whole.feed(text) + whole.close()
        split, parts, at = ExcerptNumbers(cites), [], 0
        while at < len(text):
            step = rng.randint(1, 6)
            parts.append(split.feed(text[at:at + step]))
            at += step
        assert "".join(parts) + split.close() == shown
        assert (split.lines(), split.unsupplied) == (whole.lines(), whole.unsupplied)
        assert without_numbers(shown) == without_numbers(text)  # history reads the same lines as code
        if not re.search(r"[`~]|\n    |^ {4}", text) and not re.search(r"\[[\d, ]{200}", text):
            assert shown == re.sub(r"\[ *\d+(?: *, *\d+)* *\]", by_regex, text)
            without_code += 1
    assert without_code == 479


@pytest.mark.parametrize(("written", "shown"), [
    ("Do this [1]. Then [2,9], [9][1] or [1,\n2].", "Do this [#1]. Then [#2,9], [ 9][#1] or [#1,\n#2]."),
    ("Set TBL[1][2] = 5 [1].", "Set TBL[ 1][ 2] = 5 [#1]."),
    ("Not [1#a] or [" + "1, " * 100 + "1].", "Not [ 1#a] or [ " + "1, " * 100 + "1]."),
    ("[1-2] [Excerpt 1] [1a] [1 ] (1) [^1] `A[1]`", None),
    ("1. ```\n   A[1]\n   ```\n\n~~~\nB[1]\n~~~\n\n    C[1]", None),
], ids=["labels", "an index", "other linked forms", "not linked", "code"])
def test_with_no_key_a_number_stops_linking_and_history_gets_it_back(written, shown):
    """Only what Open WebUI would link changes; `None`: nothing does. An earlier answer enters a
    prompt as the model wrote it (but a list of numbers over 256 characters keeps its blank)."""
    from rosetta.agent.excerpt_numbers import PlainNumbers, bare_numbers

    numbers = PlainNumbers({1: "cite one", 2: "cite two"})
    seen = numbers.feed(written) + numbers.close()
    assert seen == (shown or written)
    assert numbers.finished(written, written, str) == seen  # a buffered answer shows the same
    assert (numbers.lines(), numbers.unsupplied) == ((), 0)
    if len(written) < 256:
        assert bare_numbers(seen) == written


def test_no_text_keeps_a_link_or_loses_a_character_with_no_key():
    """Generated prose, any split: Open WebUI's own tokenizer pattern (v0.13.4) finds nothing left
    to link, and taking out each added # and blank gives the text the model wrote."""
    import random
    import re

    from rosetta.agent.excerpt_numbers import PlainNumbers, bare_numbers

    tokenizer = re.compile(r"(\[(?:\d+(?:#[^,\]\s]+)?(?:,\s*\d+(?:#[^,\]\s]+)?)*)\])+", re.ASCII)
    pieces = ["[", "]", "1", "7", ",", " ", "\n", "a", "A", "[2]", "[3, 8]", "[4", "[9,\n1]", "[1#a]", "Step"]
    rng = random.Random(20261222)
    linked = 0
    for _ in range(4000):
        text = "Text " + "".join(rng.choice(pieces) for _ in range(rng.randint(1, 25)))
        numbers, parts, at = PlainNumbers({n: "" for n in range(1, 6)}), [], 0
        while at < len(text):
            step = rng.randint(1, 6)
            parts.append(numbers.feed(text[at:at + step]))
            at += step
        shown = "".join(parts) + numbers.close()
        assert tokenizer.search(shown) is None
        if tokenizer.search(text):
            linked += 1
            if "[ " not in text:  # else the model's own blank goes too
                assert bare_numbers(shown) == text
        elif not re.search(r"\[[\d,\s]{200}", text):
            assert shown == text
    assert linked == 3538


class SplitCitingLLM(StreamingCitingLLM):
    async def chat_stream(self, messages, reasoning_effort=None, temperature=None):
        for at in range(0, len(self.content), 3):
            yield {"type": "token", "delta": self.content[at:at + 3], "ttft_ms": 1}
        yield {"type": "done", "finish_reason": "stop", "usage": TokenUsage(), "ttft_ms": 1}


@pytest.mark.anyio
async def test_excerpt_numbers_change_the_shown_text_and_never_the_citations():
    """One answer, key off and on: the closing list, the state and every rejection count are the
    same; on, the stream and both finished answers show one text, and only a supplied excerpt
    is named."""
    request = AnswerCoreInput(query="IEA500I", hits=[_hit(1, _SUPPLIED_TEXT), _hit(2, _SUPPLIED_TEXT)],
                              query_kind="identifier")
    section = f"\n\nCitations:\n{_hit(2).cite}\n{_hit(9).cite}\n[2"  # ends inside a marker, which a stream holds
    content = "Reissue the command [2]. Then wait [1, 7]." + section
    off = await execute_answer_core(request, _deps(_settings(), CitingLLM(content)))
    on = await execute_answer_core(request, _deps(_settings(**_NUMBERS_ON), CitingLLM(content)))
    items = [item async for item in execute_answer_core_stream(
        request, _deps(_settings(**_NUMBERS_ON), SplitCitingLLM(content)))]
    streamed = items[-1]["output"]

    assert off.answer == "Reissue the command [2]. Then wait [1, 7].\n\n[2"
    assert (off.excerpt_numbers, off.excerpt_numbers_unsupplied) == ((), 0)
    shown = "Reissue the command [#2]. Then wait [#1] [7: not a supplied excerpt]."
    assert on.answer == streamed.answer == shown + "\n\n[2"
    assert "".join(i["delta"] for i in items if i["type"] == "token") == shown + section
    assert on.excerpt_numbers == streamed.excerpt_numbers == (f"- [#1] {_hit(1).cite}", f"- [#2] {_hit(2).cite}")
    assert on.excerpt_numbers_unsupplied == streamed.excerpt_numbers_unsupplied == 1
    assert off.citations == [_hit(2).cite]
    for field in ("citations", "citations_inferred", "verification_state", "parsed"):
        assert getattr(on, field) == getattr(streamed, field) == getattr(off, field)


@pytest.mark.anyio
async def test_with_no_key_only_a_chat_answer_shows_its_numbers_differently():
    """The JSON answer, which no Open WebUI shows, keeps the model's text; a chat answer, streamed
    or finished, has no bare number, and its citations and state are those of the JSON answer."""
    content = ("Reissue it [2], then [7].\n\n```\nTBL[1] = 5\n```\n\nCitations:\n" + _hit(2).cite)
    fields = {"query": "IEA500I", "query_kind": "identifier",
              "hits": [_hit(1, _SUPPLIED_TEXT), _hit(2, _SUPPLIED_TEXT)]}
    chat = AnswerCoreInput(**fields, is_chat=True, messages=[ChatMessage(role="user", content="IEA500I")])
    plain = await execute_answer_core(AnswerCoreInput(**fields), _deps(_settings(), CitingLLM(content)))
    finished = await execute_answer_core(chat, _deps(_settings(), CitingLLM(content)))
    items = [item async for item in execute_answer_core_stream(chat, _deps(_settings(), SplitCitingLLM(content)))]
    streamed = items[-1]["output"]

    assert plain.answer == "Reissue it [2], then [7].\n\nTBL[1] = 5"
    assert finished.answer == streamed.answer == "Reissue it [#2], then [ 7].\n\nTBL[1] = 5"
    assert "".join(i["delta"] for i in items if i["type"] == "token") == (
        content.replace("[2]", "[#2]").replace("[7]", "[ 7]"))
    for output in (finished, streamed):
        assert (output.excerpt_numbers, output.excerpt_numbers_unsupplied) == ((), 0)
        for field in ("citations", "citations_inferred", "verification_state", "parsed"):
            assert getattr(output, field) == getattr(plain, field)


@pytest.mark.anyio
@pytest.mark.parametrize(("content", "shown", "listed"), [
    ("Set the entry [2].\n\n```\nTBL[1] = 5\nrex field=_raw [9]\n```\n",
     "Set the entry [#2].\n\nTBL[1] = 5\nrex field=_raw [9]", (2,)),
    ("The supplied excerpts do not contain this. See [1].",
     "The supplied excerpts do not contain this. See [#1].", ()),
    ("- ~~~\n  TBL[1] = 5\n  ~~~\n\nRelease the jobs [2].",
     "- ~~~\n  TBL[1] = 5\n  ~~~\n\nRelease the jobs [#2].", (2,)),
], ids=["code in a plain fence", "a decline", "code in a list item"])
async def test_what_is_code_or_a_decline_lists_no_excerpt_number(content, shown, listed):
    """The finished answer loses a plain fence and keeps its code: the code stays as written, as
    in the stream, and names no excerpt. A decline names none either."""
    request = AnswerCoreInput(query="IEA500I", hits=[_hit(1, _SUPPLIED_TEXT), _hit(2, _SUPPLIED_TEXT)],
                              query_kind="identifier")
    buffered = await execute_answer_core(request, _deps(_settings(**_NUMBERS_ON), CitingLLM(content)))
    items = [item async for item in execute_answer_core_stream(
        request, _deps(_settings(**_NUMBERS_ON), SplitCitingLLM(content)))]
    for output in (buffered, items[-1]["output"]):
        assert output.answer == shown
        assert output.excerpt_numbers == tuple(f"- [#{n}] {_hit(n).cite}" for n in listed)
        assert output.excerpt_numbers_unsupplied == 0
    streamed = "".join(i["delta"] for i in items if i["type"] == "token")
    assert streamed.replace("```\n", "").strip() == shown


def test_a_long_run_of_blanks_in_an_earlier_answer_costs_no_more_than_its_length():
    import time

    from rosetta.agent.excerpt_numbers import without_numbers

    earlier = "Wait" + " " * 128_000 + "here [1]."
    began = time.perf_counter()
    assert without_numbers(earlier) == earlier.replace(" [1]", "")
    assert time.perf_counter() - began < 1.0  # about 9 s where every blank may start a match


def test_an_earlier_answer_enters_the_prompt_without_its_excerpt_numbers():
    """Numbers label the excerpts of one request, so an old one would name another excerpt now."""
    from rosetta.agent.answer import build_chat_messages
    from rosetta.agent.excerpt_numbers import numbers_text

    earlier = ("Reissue it [#2] [7: not a supplied excerpt]. Use `A[3]`.\n~~~\nB[3]\n~~~"
               + numbers_text([f"- [#2] {_hit(2).cite}"]) + f"\n\n**Citations:**\n- {_hit(2).cite}")
    turns = [ChatMessage(role="user", content="What is IEA500I?"),
             ChatMessage(role="assistant", content=earlier),
             ChatMessage(role="user", content="And then?")]

    def history(**on):
        return build_chat_messages(turns, [_hit(1, _SUPPLIED_TEXT)], settings=_settings(**on)).messages[2].content

    assert history() == earlier
    # An answer of numbers alone leaves no text, and no message may be empty: it is left out.
    only = [turns[0], ChatMessage(role="assistant", content="[#2]"), turns[2]]
    built = build_chat_messages(only, [_hit(1, _SUPPLIED_TEXT)], settings=_settings(**_NUMBERS_ON)).messages
    assert [m.role for m in built] == ["system", "user", "user"]
    assert history(**_NUMBERS_ON) == f"Reissue it. Use `A[3]`.\n~~~\nB[3]\n~~~\n\n**Citations:**\n- {_hit(2).cite}"
