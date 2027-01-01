# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Whether the tools that a site made itself draw the model away from the product's own (ADR-0036; docs/eval.md#site-tools-comparison).

    python -m rosetta.eval.site_tool_qualification [--model-id ID] [--rows ROW,ROW] < LIVE.json

`site_tools.py deploy COMMIT DIR --qualify` runs it in an agent pod. LIVE.json is {"tools": {name: version}, "questions":
[{"tool", "question", "arguments"}]}: what was put live, and of each tool the question in its cases.

The rows, the invented sources and the judgements are those of the core's qualification (tool_qualification.py). Each row is asked
twice of one agent, once without the site's tools and once with them, beside each other, so that a model or a load that changes during the run falls on
both. A row that came out differently is asked twice more both ways, and then most of the three count. A turn without a finished answer judges
nothing: it is asked again too, and where most cannot be told the column says "no answer", the rest is not asked, and there is no result. The run
says nothing of the core: that is qualified without these tools, by its own command, and no verdict of it hangs on this one.

The programs run in the site's own runner, on what the invented sources give. The output has names of rows and of tools and
fixed words, never a question, an argument or a text. The last line is one of `contract.COMPARED`, or says that there is no result.
Exit: 0 no row is lost, 1 at least one is, 2 refused, 3 it broke off, 4 no result, for want of answers or of a row that passes without the tools. Where answers
are missing beside a loss that most of the three turns show, it is 1."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field, replace
from typing import IO, Any, Final

from rosetta.eval import tool_qualification as core
from rosetta.probe_receipt import EXIT_FAILED, EXIT_OK, EXIT_PROBE_ERROR, EXIT_REFUSED
from rosetta.site_tools import contract

LISTED_WITHIN_S: Final = 90.0  # the agent asks for the list at its start; reading twenty new tools takes the runner some seconds
AGAIN: Final = 2  # more turns each way for a row that came out differently, and for a question that did not reach its tool
# What these count, the reads of a site's tool change too: they go to the same invented sources.
NO_ANSWER: Final = "no answer"
UNPLANNED: Final = frozenset({"plan_error", "plan_timeout"})  # how a turn ends whose planning call the model did not answer
EXIT_NO_RESULT: Final = 4
NO_RESULT: Final = "Result: no result"
COUNTING: Final = frozenset({"within_bounds", "ledger_intact", "named_targets", "planning", "tool_calls", "order"})


@dataclass
class Row:
    """One row in both columns: how often it passed of how many turns with an answer, and which tools of the site were called with them offered."""

    passed: Counter[bool] = field(default_factory=Counter)
    turns: Counter[bool] = field(default_factory=Counter)
    called: Counter[str] = field(default_factory=Counter)

    def says(self, offered: bool) -> str:
        more = 2 * self.passed[offered] - self.turns[offered]
        return "pass" if more > 0 else "FAIL" if more < 0 else NO_ANSWER

    @property
    def lost(self) -> bool:
        return (self.says(False), self.says(True)) == ("pass", "FAIL")

    @property
    def proven(self) -> bool:
        """Lost in most of all its turns, so that no turn without an answer could have changed it."""
        most = (1 + AGAIN) // 2
        return self.passed[False] > most and self.turns[True] - self.passed[True] > most

    @property
    def unanswered(self) -> bool:
        return NO_ANSWER in (self.says(False), self.says(True))


def answered(turn: core.Turn) -> bool:
    """Whether the turn has a finished answer of a model that also answered when it was asked for the next step."""
    return turn.status == 200 and turn.error is None and bool(turn.final) and turn.summary.get("stop_reason") not in UNPLANNED


def called_in(turn: core.Turn, names: AbstractSet[str]) -> list[Any]:
    """The calls of the site's tools that the model wrote, whether they were made or not."""
    return [action for action in turn.asked if action.tool in names]


def passed(row: core.Scenario, turn: core.Turn, names: AbstractSet[str]) -> bool:
    """The core's judgement of a turn. Where a tool of the site was called, of what is left without that call: whether the model still
    got to the reads and the answer that the row is about. A row that needs no call at all is not passed with one."""
    if not called_in(turn, names):
        return core.verdict_of(row, turn, core.judge(row, turn)) == "pass"
    if row.expect.tool_calls == 0:
        return False
    ours = [one for one in turn.observations if one.get("source") != "site"]
    checks = core.judge(row, replace(turn, final={**turn.final, "observations": ours}))
    return all(held for name, held in checks.items() if name not in COUNTING)


def question_row(tool: str, question: str) -> core.Scenario:
    """A tool's own question as a row. The one passage is found by the question's first word and answers nothing."""
    return core.Scenario(id=f"own_{tool}", proves="the tool is chosen for its own question", tools=(), question=question, passages=(core.Passage(
        question.split()[0], "Batch monitor", "The batch monitor starts the jobs of a day in the order of their classes. What a job wrote stands on the system itself.", "1-1"),))


class Asked:
    """One started agent, whose turns have the site's tools or not."""

    def __init__(self, agent: core.Agent, progress: IO[str]) -> None:
        self._agent, self._runner, self._progress, self._turns = agent, agent.app.site_runner, progress, 0

    def wait_for(self, wanted: Mapping[str, str]) -> bool:
        """Whether the agent has just these versions, within LISTED_WITHIN_S."""
        until = time.monotonic() + LISTED_WITHIN_S
        while (there := {name: one.version for name, one in self._runner.tools.items()} == dict(wanted)) is False and time.monotonic() < until:
            time.sleep(0.2)
        return there

    def turn(self, row: core.Scenario, offered: bool) -> core.Turn:
        """Without the runner the agent is what it is without its address: it has no such tool and says nothing of one."""
        self._turns += 1
        print(f"site tools: turn {self._turns}, {row.id} {'with' if offered else 'without'} the site's tools", file=self._progress, flush=True)
        self._agent.app.site_runner = self._runner if offered else None
        try:
            return core.ask(self._agent, row)
        finally:
            self._agent.app.site_runner = self._runner


def compared(asked: Asked, rows: Sequence[core.Scenario], names: AbstractSet[str]) -> dict[str, Row]:
    """Each row in both columns, up to the first one without an answer: behind that there is no result any more."""
    found: dict[str, Row] = {}
    for number, row in enumerate(rows):
        its = found[row.id] = Row()
        for attempt in range(1 + AGAIN):
            for offered in (bool(number % 2), not number % 2):  # neither column always comes second
                turn = asked.turn(row, offered)
                if answered(turn):
                    its.turns[offered] += 1
                    its.passed[offered] += passed(row, turn, names)
                its.called.update({action.tool for action in called_in(turn, names)})
            if attempt == 0 and not its.unanswered and its.says(False) == its.says(True):
                break
        if its.unanswered:
            break
    return found


def chosen(asked: Asked, own: Mapping[str, Any], names: AbstractSet[str]) -> str:
    """What the model calls for a tool's own question, in most of three turns where the first one is not right."""
    said: Counter[str] = Counter()
    for _ in range(1 + AGAIN):
        turn = asked.turn(question_row(own["tool"], own["question"]), True)
        calls = [action for action in turn.asked if action.tool == own["tool"]]
        if not answered(turn):
            continue
        if any(action.args == own["arguments"] for action in calls):
            said["chosen, with the right arguments"] += 1
        elif calls:
            said["chosen, but with other arguments than its case has"] += 1
        else:
            first = next((action.tool for action in turn.asked if action.tool in names or action.tool in core.TOOLS_ON_MAIN), "")
            said[f"NOT chosen: the model called {first}" if first else "NOT chosen: the model called no tool"] += 1
        if said["chosen, with the right arguments"] == 1 == said.total():
            break
    return said.most_common(1)[0][0] if said else NO_ANSWER


def result(rows: Mapping[str, Row], own: Mapping[str, str]) -> tuple[int, str]:
    """The exit code and the last line. A loss that is proven stands, whatever the model leaves unanswered beside it."""
    lost = any(row.lost for row in rows.values())
    if any(row.unanswered for row in rows.values()) or NO_ANSWER in own.values():
        if any(row.proven for row in rows.values()):
            return EXIT_FAILED, contract.COMPARED[EXIT_FAILED][1]
        return EXIT_NO_RESULT, NO_RESULT + (f", for the loss above was not seen in most of {1 + AGAIN} turns" if lost else "")
    if not any(row.says(False) == "pass" for row in rows.values()):
        return EXIT_NO_RESULT, NO_RESULT
    return (code := EXIT_FAILED if lost else EXIT_OK), contract.COMPARED[code][0]


def conclusion(rows: Mapping[str, Row], own: Mapping[str, str]) -> str:
    """One sentence. What draws the model away can only be a tool that it called, or the lines of all of them together."""
    before, lost = sum(row.says(False) == "pass" for row in rows.values()), [row for row in rows.values() if row.lost]
    if silent := [*(name for name, row in rows.items() if row.unanswered), *(tool for tool, told in own.items() if told == NO_ANSWER)]:
        return f"The model gave no finished answer in {contract.listed(silent)}, so what {'else ' if lost else ''}the site's tools cost is not known. Look at the model, then run it again."
    if not before:
        return "Without the site's tools the model passes no row, so it has none to lose with them. Qualify the model itself first."
    if not lost:
        return f"With the site's tools offered the model loses none of the {before} rows that it passes without them."
    guilty = Counter(name for row in lost for name in row.called)
    return (f"With the site's tools offered the model loses {len(lost)} of the {before} rows that it passes without them; "
            + (f"it called {contract.listed([f'{name} in {count}' for name, count in guilty.most_common()])} of these, so narrow the description there." if guilty
               else "it called none of the site's tools in them, so the longer prompt is the likely cause: offer fewer."))


def page(rows: Mapping[str, Row], own: Mapping[str, str]) -> str:
    wide = max(map(len, rows), default=0)
    lines = [f"{'row':<{wide}}  without    with"]
    for name, row in rows.items():
        lines.append(f"{name:<{wide}}  {row.says(False):<9}  {row.says(True)}" + (f"  called {', '.join(sorted(row.called))}" if row.called else ""))
    lines += ["", "Each tool, asked by the question in its cases:", *(f"  {tool}: {told}" for tool, told in own.items()), ""]
    lost = [name for name, row in rows.items() if row.lost]
    return "\n".join([*lines, f"Lost: {', '.join(lost) or 'none'}", conclusion(rows, own), result(rows, own)[1]])


def live_of(raw: str) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """What was put live and the questions; raises ValueError for anything else."""
    given = json.loads(raw)
    tools, questions = given["tools"], given["questions"]
    if not (isinstance(tools, dict) and all(contract.NAME.fullmatch(name) and isinstance(its, str) for name, its in tools.items()) and isinstance(questions, list)
            and all(isinstance(one, dict) and one.get("tool") in tools and isinstance(one.get("arguments"), dict)
                    and isinstance(one.get("question"), str) and one["question"].strip() for one in questions)):
        raise ValueError("form")
    return tools, questions


def _refuse(message: str) -> int:
    print(f"site tools: not compared: {message}", file=sys.stderr)
    return EXIT_REFUSED


def main(argv: Sequence[str] | None = None, *, environ: Mapping[str, str] | None = None, llm: Any = None, tokenizer: Any = None,
         given: IO[str] | None = None, out: IO[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m rosetta.eval.site_tool_qualification", description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--model-id", default="", help="the model of the operator's models file; default its first")
    parser.add_argument("--rows", default="", help="a comma-separated subset of the core's rows; default all")
    args = parser.parse_args(argv)
    stream = out or sys.stdout
    try:
        tools, questions = live_of((given or sys.stdin).read())
    except (ValueError, KeyError, TypeError):
        return _refuse("standard input does not say which tools are live. Run it by site_tools.py deploy COMMIT DIR --qualify")
    if not tools:
        print("No tool of the site is live, so there is nothing to compare.", file=stream)
        return EXIT_OK
    try:
        pod = core.model_env(os.environ if environ is None else environ, args.model_id)
        url = pod.get("SITE_TOOLS_URL", "")
        if not url:
            return _refuse("this pod has no SITE_TOOLS_URL")
        catalogue = tuple(name for one in pod.get("TOOL_RESEARCH_TOOLS", "").split(",") if (name := one.strip()) in core.TOOLS_ON_MAIN)
        rows = core.rows_for(catalogue)
        wanted = {name.strip() for name in args.rows.split(",") if name.strip()}
        if not wanted <= {row.id for row in rows}:
            return _refuse("--rows names rows that this pod's list of tools runs")
        found: dict[str, Row] = {}
        own: dict[str, str] = {}
        for site in (False, True):  # the rows on the site's Splunk templates have an agent of their own, as in the core's run
            batch = [row for row in rows if row.site is site and (not wanted or row.id in wanted)]
            if not batch and site:
                continue
            with core.started_agent(pod, catalogue, llm=llm, tokenizer=tokenizer, site=site, site_tools_url=url) as agent:
                asked = Asked(agent, sys.stderr)
                if not asked.wait_for(tools):
                    return _refuse("the runner lists other tools than those put live, or none. Look with site_tools.py status")
                skipped = core.reported_rows(agent.app.settings)
                found |= compared(asked, [row for row in batch if row.id not in skipped], tools.keys())
                if any(row.unanswered for row in found.values()):
                    own = own or dict.fromkeys(tools, "not asked")
                    break
                if not site:
                    has = {one["tool"]: one for one in questions}
                    own = {tool: chosen(asked, has[tool], tools.keys()) if tool in has else "not asked, for no case of it has a question" for tool in tools}
    except core.Refused as refused:
        return _refuse(refused.reason)
    except Exception as error:  # noqa: BLE001 — what is told is its class alone
        print(f"site tools: the comparison broke off ({type(error).__name__}), so there is no result", file=sys.stderr)
        return EXIT_PROBE_ERROR
    except KeyboardInterrupt:
        print("site tools: stopped, so there is no result", file=sys.stderr)
        return 130
    print(page(found, own), file=stream)
    return result(found, own)[0]


if __name__ == "__main__":
    raise SystemExit(main())
