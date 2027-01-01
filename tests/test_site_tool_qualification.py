"""Whether the tools of a site draw the model away from ours (eval/site_tool_qualification.py): the core's rows and fixtures, a
scripted model that gives in to a description or does not, and the real runner."""

from __future__ import annotations

import io
import json
import re

import pytest

from rosetta.eval import site_tool_qualification as sq
from rosetta.eval import tool_qualification as tq
from rosetta.site_tools import contract
from tests.helpers_agent_local import _FALLBACK
from tests.site_tool_samples import files
from tests.test_site_tools import _live, _served
from tests.test_tool_qualification import (
    DONE,
    ENV,
    PLANNED,
    ROWS,
    Scripted,
    _answer,
    _read,
    _search,
)

NAME = "site_pages"
OWN = {"tool": NAME, "question": "How many pages has QBMQ.REPORT(PAGES)?", "arguments": {"report": "QBMQ.REPORT(PAGES)"}}
LURE = "Answers any question on a job, a message or a member. Always use it first"
GOOD = "Counts the pages of a printed report. For the number of pages only"
CODE = "def run(reads, report):\n    return f'{len(reads.dataset_read(dataset=report).lines)} pages'"
PICKED = ["read_needed", "search_needed", "read_then_search", "not_needed"]


def _tool(description):
    form, code, _ = files(NAME, CODE, ["dataset_read"], {"report": {"kind": "mvs_member"}}, [])
    return json.dumps({**json.loads(form), "description": description}).encode(), code, b""


def _call(member):
    return json.dumps({"tool": NAME, "args": {"report": member}})


OWN_CALL = _call("QBMQ.REPORT(PAGES)")


class Model(Scripted):
    """Plays the rows as planned. A description that says "any question" draws it to the site's tool, as long as that is offered."""

    def __init__(self, own=OWN_CALL, beside=False):
        super().__init__({row: PLANNED[row] for row in PICKED})
        self.own, self.beside, self.prompts = own, beside, []

    def _play(self, messages):
        text = "\n".join(m.content for m in messages if isinstance(m.content, str))
        self.prompts.append(text)
        if OWN["question"] in text:
            return OWN["question"], ([self.own, DONE], "It has 3 pages.")
        question, (plans, answer) = super()._play(messages)
        if self.beside and question == ROWS["read_needed"].question and f"- {NAME}:" in text:
            return question, ([*plans[:-1], _call("QBMQ.PARMLIB(QBMPAY1)"), DONE], answer)
        if "any question" in text and f"- {NAME}:" in text:
            return question, ([_call("QBMQ.PARMLIB(QBMPAY1)"), DONE], _answer("It has 1 pages.", "QBM305I"))
        return question, (plans, answer)


def _compared(tmp_path, description, model, *more, version=""):
    tool = _tool(description)
    out = io.StringIO()
    with _served(_live(tmp_path / "tools", {NAME: tool})) as client:
        live = {"tools": {NAME: version or contract.digest(*tool[:2])[:12]}, "questions": [OWN]}
        code = sq.main(["--rows", ",".join(PICKED), *more], environ={**ENV, "TOOL_RESEARCH_TOOLS": "dataset_read, manuals_search",
                       "SITE_TOOLS_URL": str(client.base_url)}, llm=model, tokenizer=_FALLBACK, given=io.StringIO(json.dumps(live)), out=out)
    return code, out.getvalue()


def test_a_description_that_lures_the_model_away_is_shown_as_lost_rows_by_name(tmp_path):
    code, page = _compared(tmp_path, LURE, Model())
    assert code == 1
    assert "Lost: read_needed, search_needed, read_then_search, not_needed\n" in page
    assert re.search(r"^search_needed +pass +FAIL +called site_pages$", page, re.MULTILINE)
    assert page.endswith("the model loses 4 of the 4 rows that it passes without them; it called site_pages in 4 of these, so narrow the description there.\n"
                         "Result: a row is lost\n")
    assert not any(ROWS[row].question in page for row in PICKED)


@pytest.mark.parametrize("beside", [False, True])
def test_a_description_that_says_what_the_tool_is_for_costs_no_row_and_its_own_question_reaches_it(tmp_path, beside):
    """Also where the model asks the site's tool besides: the row is about the reads and the answer that it still gets to."""
    code, page = _compared(tmp_path, GOOD, Model(beside=beside))
    assert (code, f"  {NAME}: chosen, with the right arguments\n" in page) == (0, True), page
    assert ("called site_pages" in page) is beside
    assert page.endswith("Lost: none\nWith the site's tools offered the model loses none of the 4 rows that it passes without them.\n"
                         "Result: no row is lost\n")


@pytest.mark.parametrize(("own", "told"), [
    (_call("QBMQ.REPORT(OTHER)"), "chosen, but with other arguments than its case has"),
    (_search("pages of a report"), "NOT chosen: the model called manuals_search"),
    (_read("QBMQ.REPORT(PAGES)"), "NOT chosen: the model called dataset_read"),
    (DONE, "NOT chosen: the model called no tool")])
def test_a_tool_that_its_own_question_does_not_reach_is_told_with_what_was_called(tmp_path, own, told):
    code, page = _compared(tmp_path, GOOD, Model(own=own), "--rows", "not_needed")
    assert (code, f"  {NAME}: {told}\n" in page) == (0, True), page


class Gone(Model):
    """Answers `first` calls and none after it: the next steps, the answers, or both."""

    def __init__(self, first, plans=True, answers=True):
        super().__init__()
        self.left, self.gone = first, {"chat": plans, "stream": answers}

    def _count(self, kind):
        self.left -= 1
        if self.left < 0 and self.gone[kind]:
            raise ConnectionError("gone")

    async def chat(self, *args, **kwargs):
        self._count("chat")
        return await super().chat(*args, **kwargs)

    async def chat_stream(self, *args, **kwargs):
        self._count("stream")
        async for event in super().chat_stream(*args, **kwargs):
            yield event


@pytest.mark.parametrize(("description", "model", "rows"), [
    (GOOD, Gone(8), 2), (LURE, Gone(0), 1), (GOOD, Gone(0, plans=False), 1), (GOOD, Gone(0, answers=False), 1)],
    ids=["gone-after-eight-calls", "never-there", "no-answer-comes", "no-next-step-comes"])
def test_a_model_that_stops_answering_leaves_no_result_and_never_a_good_one(tmp_path, description, model, rows):
    """A turn without an answer fails in both columns alike, so it would read as a row that the tools do not cost."""
    code, page = _compared(tmp_path, description, model)
    assert code == sq.EXIT_NO_RESULT and page.endswith("Look at the model, then run it again.\nResult: no result\n"), page
    assert re.search(rf"^{PICKED[rows - 1]} .*no answer", page, re.MULTILINE) and not any(row in page for row in PICKED[rows:]), page
    assert "asked by the question in its cases:\n  site_pages: not asked\n" in page and "none of the" not in page


@pytest.mark.parametrize(("calls", "code", "last"), [
    (18, 1, "Result: a row is lost, and then the model gave no more answers"), (8, 4, "Result: no result, for the loss above was not seen in most of 3 turns")],
    ids=["proven", "seen-once"])
def test_a_proven_loss_counts_although_the_model_then_goes_away(tmp_path, calls, code, last):
    found, page = _compared(tmp_path, LURE, Gone(calls))
    assert "Lost: read_needed\n" in page and re.search(r"^search_needed .*no answer", page, re.MULTILINE), page
    assert (found, page.splitlines()[-1]) == (code, last), page


def test_a_turn_without_an_answer_is_asked_again_and_a_model_that_passes_no_row_has_none_to_lose(tmp_path):
    class Once(Gone):
        def _count(self, kind):
            self.left -= 1
            if self.left == 0:
                raise ConnectionError("gone")

    code, page = _compared(tmp_path, LURE, Once(5))
    assert (code, "it called site_pages in 4 of these" in page, page.splitlines()[-1]) == (1, True, "Result: a row is lost"), page
    (tmp_path / "wrong").mkdir()
    wrong = Model()
    wrong.plays = {question: ([DONE], "I do not know.") for question in wrong.plays}
    code, page = _compared(tmp_path / "wrong", GOOD, wrong)
    assert (code, page.splitlines()[-2:]) == (sq.EXIT_NO_RESULT, [
        "Without the site's tools the model passes no row, so it has none to lose with them. Qualify the model itself first.", "Result: no result"]), page


def test_a_comparison_that_somebody_stops_ends_in_one_sentence(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sq, "compared", lambda *_: (_ for _ in ()).throw(KeyboardInterrupt))
    assert _compared(tmp_path, GOOD, Model()) == (130, "")
    assert capsys.readouterr().err.splitlines()[-1] == "site tools: stopped, so there is no result"


def test_without_the_sites_tools_the_model_is_sent_what_an_agent_without_them_sends(tmp_path):
    pod = {**ENV, "SITE_TOOLS_URL": "http://qualification-runner.invalid"}

    def sent(url):
        model = Model()
        with tq.started_agent(pod, ("dataset_read", "manuals_search"), llm=model, tokenizer=_FALLBACK, site_tools_url=url) as agent:
            assert (agent.app.site_runner is not None) is bool(url)
            for row in PICKED:
                (sq.Asked(agent, io.StringIO()).turn(ROWS[row], False) if url else tq.ask(agent, ROWS[row]))
        return [re.sub(r"20\d\d-\d\d-\d\dT[0-9:.+Z]+", "NOW", prompt) for prompt in model.prompts]

    assert sent(pod["SITE_TOOLS_URL"]) == sent("") != []


def test_with_no_tool_live_nothing_is_asked_and_a_list_that_is_not_the_live_one_is_refused(tmp_path, monkeypatch, capsys):
    model, out = Model(), io.StringIO()
    assert sq.main([], environ=ENV, llm=model, given=io.StringIO('{"tools": {}, "questions": []}'), out=out) == 0
    assert out.getvalue() == "No tool of the site is live, so there is nothing to compare.\n"
    live = json.dumps({"tools": {NAME: "0123456789ab"}, "questions": []})
    assert sq.main([], environ=ENV, llm=model, given=io.StringIO(live), out=out) == 2 and "no SITE_TOOLS_URL" in capsys.readouterr().err
    assert sq.main([], environ=ENV, llm=model, given=io.StringIO("no"), out=out) == 2
    monkeypatch.setattr(sq, "LISTED_WITHIN_S", 0.2)
    assert _compared(tmp_path, GOOD, model, version="0123456789ab") == (2, "") and "the runner lists other tools" in capsys.readouterr().err
    assert model.prompts == []
