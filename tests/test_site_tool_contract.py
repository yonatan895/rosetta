"""Contract 1 of the tools that a site writes (ADR-0036, "Versions"; ADR-0009 section 9): what was published keeps working.

tests/fixtures/site-tool-contract-1.json is what was published. `items` are words: one that is gone was taken away, and a kind, a
sentence or a rule that changed is another word. `at_least` are greatest sizes: none gets smaller. The code still has to take the
`calls` of each read, the `values` of each kind, the `recorded` reads of a case and the `commands`. Those are kept when the code
comes to take more, so a new argument that a read needs shows at the calls that lack it. `tools` are whole tools with their
cases, as they were: no refresh writes them.

What was added needs one command, REFRESH. What was taken away is never refreshed while the number of the contract is 1."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import io
import itertools
import json
import re
import sys
from pathlib import Path
from unittest import mock

import pytest
from scripts.airgap import site_tools

from rosetta.agent.site_calls import CALLS_MAX
from rosetta.mcp.dataset_lines import LINE_SHOWN_CHARS, ROWS_MAX
from rosetta.site_tools import child, contract, runs

PUBLISHED = Path(__file__).with_name("fixtures") / "site-tool-contract-1.json"
REFRESH = ".venv/bin/python -m tests.test_site_tool_contract --write"
ADDED = "contract 1 of a site's tools: {} was added. Publish it: " + REFRESH
NARROWED = ("contract 1 of a site's tools: {} was taken away, renamed or narrowed. A tool of a site may rely on it, so within number 1 nothing goes, "
            "with or without a release note: put it back. Else it needs a new number, and first the release of notice (ADR-0036, Versions)")
RENUMBERED = ("contract {} of a site's tools: the tools of contract 1 need one release of notice in check and status, which is not built yet "
              "(ADR-0036, Versions). Build it with this number, and keep what is published of contract 1 until they are left out")

# Values that each kind of an argument, and each form of an argument of a read, takes: a short one, one with each character, the longest.
_LONGEST = ".".join(["ABCDEFGH"] * 5)
VALUES = {
    "text": ["A", "a b|\"'\\\N{HEBREW LETTER ALEF}%*", "x" * 64], "identifier": ["A", "aZ09_.:-", "x" * 64], "mvs_name": ["A", "#$@AZ019"],
    "mvs_dataset": ["A.B", "#$@A1-.B", _LONGEST], "mvs_member": ["A.B(C)", f"{_LONGEST}(#$@AZ019)"], "job_name": ["A", "#$@AZ019"],
    "job_id": ["JOB01234", "STC01234", "TSU0123456", "J0123456", "S0123456", "T0123456"], "system": ["A", "aZ09#$@_-", "x" * 32],
    "uss_path": ["/a/b", "/", "/!#$%()+,-.09=@AZ^_az{}", "/" + "a" * 1022], "gitlab_project": ["a/b", "aZ09_.-/" + "b" * 255, "/".join("abcdefghijklmnopqrst")],
    "gitlab_path": ["a", "\N{HEBREW LETTER ALEF}/aZ09_.+@#$%=,~-", "a" * 255], "step": ["A", "#$@AZ019.ABCDEFGH"],
    "ref": ["a", "aZ09_./+-", "a" * 255], "query": ["ab", "a .\"*", "x" * 200],
}
# The same for arguments of a read that have a form of their own by name.
NAMED = {
    "find": [["ab"], ["a"], ["x" * 64, "a b", "cd"]], "from_line": [1, 10**9 - 1], "start": [0, 10**9 - 1], "libraries": [["A.B"], [f"A.B{n}" for n in range(8)]],
    "ddname": ["JESMSGLG", "JESYSMSG"], "parameters": [{}, {"days": 1, "earliest": "-4h", "a b": "x" * 200}],
}
EXPLORE = {
    "form": [*contract._SEARCHES], "source": ["a", "aZ09_.:#$@/=+- b", "x" * 64], "sources": [["a", "b"]], "show": [["a", "b"]], "measure": [{"field": "a", "what": "b"}],
    "filters": [[{"field": "a", "op": "b", "values": ["aZ09_.:#$@/=+- b", 1, -1]}]], "earliest": ["-4h"], "latest": ["now"],
    **{key: [{"earliest": "-4h", "latest": "now"}] for key in ("before", "after")}, **{key: [1] for key in ("rows", "min_count", "every_minutes", "minutes")},
}
# What the guide and the documents tell people, models and pipelines to run.
COMMANDS = ("new site_a", "new site_a --in D", "check", "check D", "check D --base main", "check D --compare", "deploy C", "deploy C D", "deploy C D --qualify",
            "deploy C D --qualify --model-id m", "deploy --none", "status", "author --url U --group G", "author --url U --group G --ca-file F --socket S",
            "try F", "try F A=B C=D", "try F A=B --question Q --socket S")
FORM = {"contract": 1, "name": "site_a", "description": "a", "reads": ["dataset_read"], "arguments": {}}
CASE = {"arguments": {}, "reads": [], "must_hold": ["a"]}


def _form(**changes):
    return [one.text for one in contract.tool_form(json.dumps({**FORM, **changes}))[1]]


def _cases(count=1, may_read=("dataset_read",), **changes):
    return [one.text for one in contract.cases_form(json.dumps([{**CASE, **changes}] * count), {**FORM, "reads": may_read})[1]]


def _most(fits):
    """The greatest number that fits, by halves."""
    low, high = 1, 2
    while fits(high):
        low, high = high, high * 2
    while high - low > 1:
        middle = (low + high) // 2
        low, high = (middle, high) if fits(middle) else (low, middle)
    return low


def _sizes():
    def asks(name, **given):
        return not contract.request_problem(name, given)

    def argument(**its):
        return {"a": {"description": "a", **its}}
    explore = {"form": "rows", "source": "a"}
    return {
        "tools of a site": contract.TOOLS_MAX, "bytes of a live tool": contract.LIVE_BYTES, "bytes of cases.yaml": contract.CASES_BYTES,
        "characters of a tool's text": contract.TEXT_MAX, "characters of a read's answer": contract.ANSWER_MAX, "characters of told": contract.TOLD_MAX,
        "seconds of the processor of a run": contract.CPU_S["run"], "seconds of a run": runs.SECONDS["run"], "MB of a run": contract.MEMORY_MB,
        "seconds of all cases": runs.JUDGE_S, "reads of one call": contract.READS_MAX, "calls of one question": CALLS_MAX, "rows of dataset_lines with find": ROWS_MAX, "characters of a line of dataset_lines": LINE_SHOWN_CHARS,
        **{f"reads of one call by {name}": read.most for name, read in contract.READS.items()},
        "characters of name": _most(lambda n: not _form(name="site_" + "a" * n)), "characters of description": _most(lambda n: not _form(description="a" * n)),
        "arguments": _most(lambda n: not _form(arguments={f"a{i}": {"kind": "text", "description": "a"} for i in range(n)})),
        "characters of an argument's name": _most(lambda n: not _form(arguments={"a" * n: {"kind": "text", "description": "a"}})),
        "characters of an argument's description": _most(lambda n: not _form(arguments=argument(kind="text", description="a" * n))),
        "values of an enum": _most(lambda n: not _form(arguments=argument(kind="enum", values=[f"a{i}" for i in range(n)]))),
        "digits of minimum and maximum": _most(lambda n: not _form(arguments=argument(kind="integer", minimum=1 - 10**n, maximum=10**n - 1))),
        "cases": _most(lambda n: not _cases(count=n)), "characters of question": _most(lambda n: not _cases(question="a" * n)),
        **{f"{what} of {key}": _most(fits) for key in ("must_hold", "must_not_hold") for what, fits in (
            ("entries", lambda n, key=key: not _cases(**{key: ["a"] * n})), ("characters of an entry", lambda n, key=key: not _cases(**{key: ["a" * n]})))},
        "texts of find": _most(lambda n: asks("dataset_lines", dataset="A.B", find=["a"] * n)),
        "libraries of a map": _most(lambda n: asks("zos_program_map", library="A.B", member="A", libraries=[f"A.B{i}" for i in range(n)])),
        "parameters of splunk_search": _most(lambda n: asks("splunk_search", template="a", parameters={f"a{i}": "b" for i in range(n)})),
        "entries of a list of splunk_explore": _most(lambda n: asks("splunk_explore", **explore, show=["a"] * n)),
        "texts of 64 characters of splunk_explore": _most(lambda n: asks("splunk_explore", **explore, show=[["a" * 64] * 10] * (n // 10) + ["a" * 64] * (n % 10))),
    }


def _calls(name):
    """Calls of a read that it takes: with the fewest arguments, with the most, and each further value of each argument once."""
    read = contract.READS[name]
    takes = (*read.must, *read.optional)
    values = {key: EXPLORE.get(key, ["a"]) if name == "splunk_explore" else NAMED.get(key) or VALUES[read.forms.get(key, "text")] for key in takes}
    fewest, calls = [], []
    for size in range(4):
        for keys in itertools.combinations(takes, size):
            if not any(set(one) <= set(keys) for one in fewest) and not contract.request_problem(name, {key: values[key][0] for key in keys}):
                fewest.append(keys)
    for keys in fewest:
        given = {key: values[key][0] for key in keys}
        calls.append(given)
        for key in takes:
            if not contract.request_problem(name, more := {**given, key: values[key][0]}):
                given = more
        calls.append(given)
    left = [key for key in takes if not any(key in one for one in calls)]
    for key in takes:
        for value in values[key][1:]:
            more = ({**{one: values[one][0] for one in keys}, key: value} for keys in fewest)
            calls += [one for one in more if not contract.request_problem(name, one)][:1]
    assert not left, f"{name}: give NAMED, EXPLORE or VALUES in this file a value that it takes: {left}"
    return [given for n, given in enumerate(calls) if given not in calls[:n]]


def _gives(read):
    """What a case may record of a read: each column with a value, then with null or its last word where it has one."""
    def value(kind, last):
        if "|" in kind:
            return kind.split("|")[-last]
        return None if last and kind.endswith("?") else {"text": "a", "whole": 1, "flag": True, "texts": {"A": "a"}}[kind.rstrip("?")]
    rows = ["a"] if read.lines else [{"ANY": "a"}] if read.rows is None else [{key: value(kind, last) for key, kind in read.rows.items()} for last in (0, 1)]
    return {read.content: rows, **{key: value(kind, 1) for key, kind in read.others.items()}}


def _parser():
    class Taken(Exception):
        pass

    def take(self, *_):
        raise Taken(self)
    with mock.patch.object(argparse.ArgumentParser, "parse_args", take):
        try:
            site_tools.main([])
        except Taken as taken:
            return taken.args[0]
    raise AssertionError("site_tools.main reads its command line in another way: give this file its parser")


def _command_items(parser):
    (commands,) = (one for one in parser._actions if isinstance(one, argparse._SubParsersAction))
    for command in (one.dest for one in commands._choices_actions):  # those that --help shows
        yield f"command {command}"
        for action in commands.choices[command]._actions:
            for option in action.option_strings:
                yield f"command {command} {option}{'' if action.nargs == 0 else ' VALUE'}"


def _items():
    yield from (f"file {name}" for name in (*contract.FILES, site_tools.PAGE, site_tools.GUIDE))
    for problems in (_form(zz=1), _form(arguments={"integer": {"kind": "integer", "zz": 1}, "enum": {"kind": "enum", "zz": 1}}), _cases(zz=1), _cases(reads=[{"zz": 1}])):
        for what, keys in (match.groups() for one in problems if (match := re.fullmatch(r"(.*) has no field 'zz': it takes (.*)", one))):
            yield from (f"key of {what}: {key}" for key in re.split(", | and ", keys))
    yield from (f"module {name}" for name in contract.MODULES)
    yield from (f"codec {name}" for name in contract.CODECS)
    yield from (f"kind {name}" for name in contract.ALL_KINDS)
    yield from (f"why {code}: {told}" for code, told in contract.WHY.items())
    now = "2026-01-28T09:30:00"
    yield from (f"reads.{name}" for name in dir(child.Reads([], {}, now)) if name[0] != "_" and name != "end")  # end is the runner's own
    yield f"reads.now of {now} is {contract.time_of(now)!r}"
    yield from (f"each read has {name}" for name, its in vars(child.Answer).items() if isinstance(its, property))
    for name, read in contract.READS.items():
        yield f"read {name}"
        fields = {read.content: "texts" if read.lines else "columns of the search" if read.rows is None else "rows", **read.others}
        for field, kind in (*fields.items(), *((f"rows.{column}", kind) for column, kind in (read.rows or {}).items() if not read.lines)):
            words = kind.split("|") if "|" in kind else []
            yield f"{name}.{field}: {'one of some words' if words else kind}"
            yield from (f"{name}.{field} can be '{word}'" for word in words)
        yield from (f"{name}: {rule} is {getattr(read, rule)}" for rule in ("never_empty", "never_whole", "empty_is_cut"))
        # A case can hold the sentence with which a read ends a call.
        fullest = max(_calls(name), key=len)
        yield from (f"{name} ends a call with: {contract.not_read(name, fullest, {'whole': False, read.content: [], **its})}" for its in ({"ok": False, "why": "limit"}, {"ok": True}))
    yield from _command_items(_parser())


def derive():
    return {"items": sorted({*_items()}), "at_least": _sizes(), "values": {kind: VALUES[kind] for kind in contract.ALL_KINDS if kind in VALUES},
            "calls": {name: _calls(name) for name in contract.READS}, "recorded": {name: [_gives(read)] for name, read in contract.READS.items()},
            "commands": [*COMMANDS]}


def _command_problem(parser, line):
    said = io.StringIO()
    with contextlib.redirect_stderr(said), contextlib.suppress(SystemExit):
        parser.parse_args(line.split())
        return ""
    return said.getvalue().strip().split("error: ")[-1]


def narrowed(was, now):
    """What the code no longer has or takes of what was published."""
    parser = _parser()
    gone = [*(set(was["items"]) - set(now["items"]))]
    gone += [f"the size '{what}' of {most:,}" for what, most in was["at_least"].items() if now["at_least"].get(what, 0) < most]
    gone += [f"the value {value[:80]!r} of the kind {kind} ({told})" for kind, values in was["values"].items() if f"kind {kind}" in now["items"]
             for value in values if (told := contract.argument_problem({"kind": kind}, value))]
    gone += [f"the call {name} {json.dumps(given)[:200]} ({told})" for name, calls in was["calls"].items() for given in calls if (told := contract.request_problem(name, given))]
    gone += [f"the recorded read {name} {json.dumps(gives)[:200]} ({told[0]})" for name, answers in was["recorded"].items() if name in contract.READS for gives in answers
             if (told := _cases(reads=[{"read": name, "arguments": was["calls"][name][0], "gives": gives}], may_read=[name]))]
    gone += [f"the command site_tools.py {line} ({told})" for line in was["commands"] if (told := _command_problem(parser, line))]
    return sorted(gone)


def added(was, now):
    """What the code has and nobody published: new entries, and sizes that grew."""
    if isinstance(now, dict):
        for key, its in now.items():
            yield from (f"{key}: {one}" for one in (added(was[key], its) if key in was else [json.dumps(its, ensure_ascii=False)[:200]]))
    elif isinstance(now, list):
        yield from (one if isinstance(one, str) else json.dumps(one, ensure_ascii=False)[:200] for one in now if one not in was)
    elif now > was:
        yield f"{now:,}"


def together(was, now):
    """What is published from now on. Nothing published is left out."""
    if isinstance(now, dict):
        return {**was, **{key: together(was[key], its) if key in was else its for key, its in now.items()}}
    return [*was, *(one for one in now if one not in was)] if isinstance(now, list) else max(was, now)


def refused(was, now):
    return [RENUMBERED.format(contract.CONTRACT)] if contract.CONTRACT != 1 else [NARROWED.format(one) for one in narrowed(was, now)]


def compare(path=PUBLISHED):
    was, now = json.loads(path.read_text(encoding="utf-8")), derive()
    return refused(was, now) or [ADDED.format(one) for one in added(was, now)]


def write(path=PUBLISHED):
    """Publishes what was added, unless something published is gone: then it writes nothing and says what."""
    was, now = json.loads(path.read_text(encoding="utf-8")), derive()
    if not (told := refused(was, now)):
        path.write_text(json.dumps(together(was, now), indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return told


def test_contract_1_has_and_takes_all_that_was_published():
    assert compare() == []


@pytest.mark.parametrize("name", json.loads(PUBLISHED.read_text(encoding="utf-8"))["tools"])
def test_a_published_tool_passes_its_cases_for_ever(name):
    """Never changed to fit the product: a site has tools like these."""
    files = json.loads(PUBLISHED.read_text(encoding="utf-8"))["tools"][name]
    verdict = runs.judge([files[file].encode() for file in contract.FILES], name)
    assert verdict["passed"], (verdict["problems"], verdict["cases"])


def _change(monkeypatch, name, **changes):
    monkeypatch.setitem(contract.READS, name, dataclasses.replace(contract.READS[name], **changes))


@pytest.mark.parametrize(("part", "narrow"), [
    ("dataset_list.rows.on_disk: flag?", lambda patch: _change(patch, "dataset_list", rows={"name": "text", "kind": "text", "on_disk": "flag"})),
    ('call dataset_read {"dataset": "A"} (dataset_read needs day)', lambda patch: _change(patch, "dataset_read", must=("dataset", "day"))),
    ("recorded read dataset_read", lambda patch: _change(patch, "dataset_read", others={"day": "text"})),
    ("the size 'characters of a tool's text' of 20,000", lambda patch: patch.setattr(contract, "TEXT_MAX", 19_999)),
    ("of the kind system", lambda patch: patch.setitem(contract.KINDS, "system", (re.compile("[A-Z]{1,32}"), "a system"))),
    ("command site_tools.py check D --base main", lambda patch: patch.setattr(
        argparse.ArgumentParser, "add_argument", lambda self, *names, was=argparse.ArgumentParser.add_argument, **its: was(self, *("--since" if one == "--base" else one for one in names), **its))),
], ids=["word", "call", "recorded read", "size", "value", "command"])
def test_what_is_taken_away_is_named_and_never_refreshed(monkeypatch, tmp_path, part, narrow):
    """One for each way in which something published is held: a word, a call, a recorded read, a size, a value, a command."""
    narrow(monkeypatch)
    (copy := tmp_path / "published.json").write_bytes(PUBLISHED.read_bytes())
    assert any(part in told and "was taken away" in told for told in compare(copy))
    assert write(copy) == compare(copy) and copy.read_bytes() == PUBLISHED.read_bytes()


def test_what_is_added_asks_for_the_refresh_alone_and_is_held_from_then_on(monkeypatch, tmp_path):
    (copy := tmp_path / "published.json").write_bytes(PUBLISHED.read_bytes())
    was = contract.READS["dataset_read"]
    _change(monkeypatch, "dataset_read", may=("day",), others={"level": "whole"}, later=("level",))
    monkeypatch.setattr(contract, "TOOLS_MAX", 21)
    told = compare(copy)
    assert told and all("was added" in one and REFRESH in one for one in told) and any("tools of a site: 21" in one for one in told)
    assert write(copy) == [] == compare(copy)
    monkeypatch.setitem(contract.READS, "dataset_read", was)
    monkeypatch.setattr(contract, "TOOLS_MAX", 20)
    assert any("dataset_read has no argument day" in one for one in compare(copy)) and any("'tools of a site' of 21" in one for one in compare(copy))
    # A new number is no way around it.
    monkeypatch.setattr(contract, "CONTRACT", 2)
    assert "one release of notice" in write(copy)[0]


if __name__ == "__main__":
    wrong = write() if sys.argv[1:] == ["--write"] else compare()
    print("\n".join(wrong) or f"{PUBLISHED.name} is what the code has", file=sys.stderr if wrong else sys.stdout)
    sys.exit(bool(wrong))
