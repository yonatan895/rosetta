"""The one door to the model (ADR-0029, decision 5): every request of a conversation is made of rows that passed it, whoever wrote the text.

So nothing of a held-back test reaches the model in what a read or a run brought, in the summary that a new conversation begins with, in the
model's own note, or in a text that is added later: a request has no other way.
"""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence

from rosetta.coding_loop.agreement import AgreedTest
from rosetta.goals import texts
from rosetta.goals.agreement import proposal_from, test_of
from rosetta.goals.log import Row

RECORD_MIN, IN_A_LINE_MIN = 4, 8  # characters of a held-back test that hide a line, and of its output within a longer line
_NOTICE = texts.LEFT_OUT.partition("}")[2]


class Door:
    """What the model of one task knows by now, and what is held back from it."""

    def __init__(self) -> None:
        self._begin()

    def _begin(self) -> None:
        self._heard: list[Row] = []
        self._came: Row | None = None  # the last of them, as it was before
        self._known = [_OURS]
        # What hides a line that holds it, a line that is nothing else, and a line that speaks of tests; and the names of runs.
        self._words, self._short, self._names, self._runs = set[str](), set[str](), set[str](), set[str]()

    def heard(self, rows: Sequence[Row]) -> list[Row]:
        """The rows with every text as the model gets it: without the lines that hold words of a held-back test, name one where they speak of tests,
        or name its run. A read may meet them, and so may a run, because a program can keep what it was given. What the model knows by then hides
        nothing: its user, a shown test, the model itself or an earlier text said it. A row depends on none that comes after it, so what was sent
        stays as it was, and with the same door only new rows are looked at."""
        done = len(self._heard)
        if done and (len(rows) < done or rows[done - 1] != self._came):
            self._begin()  # another log, or a row that was never written down
        for row in rows[len(self._heard):]:
            self._heard.append(self._passed(row))
            self._came = row
        return list(self._heard)

    def _passed(self, row: Row) -> Row:
        kind, body, at = row
        if kind in ("task", "tests"):
            self._learn(body.get("goal", ""))
            self._agreed([test_of(one) for one in body["tests"]])
        elif kind == "order":
            self._learn(body.get("text", ""))
        elif kind == "proposal":
            self._agreed([case.test for case in proposal_from(body["text"]).cases])
        elif kind == "job" and not body["shown"]:
            self._runs.add(body["id"])
        elif kind == "ran" and body["id"] in self._runs:
            self._runs.update(str(name) for name in (body["job"] or {}).values() if name)
        elif kind == "read":
            self._runs.update(body.get("held", ()))
        elif kind == "start":
            return Row(kind, [self._message(one) for one in body], at)
        elif kind in ("question", "message"):
            return Row(kind, self._message(body), at)
        return row

    def _message(self, one: Mapping[str, object]) -> Mapping[str, object]:
        if one["role"] in ("system", "assistant"):
            self._learn("\n".join(_texts(one)))
            return one
        text = str(one["content"])
        words, names = [word for word in self._words if word in text], [name for name in self._names if name in text]
        lines = text.split("\n")
        kept = [line for line in lines if not self._hidden(line, words, names)]
        self._learn("\n".join(kept))
        return {**one, "content": "\n".join([*kept, texts.LEFT_OUT.format(n=len(lines) - len(kept))] if len(kept) < len(lines) else lines)}

    def hides(self, line: str) -> bool:
        """Whether a line would be left out of a text that came now."""
        return self._hidden(line, self._words, self._names)

    def _hidden(self, line: str, words: Iterable[str], names: Iterable[str]) -> bool:
        return bool(line.strip() in self._short or any(word in line for word in words) or "test" in line.lower() and any(name in line for name in names)
                    or self._runs and not self._runs.isdisjoint(names_in(line)))

    def _learn(self, text: str) -> None:
        self._known.append(text)
        for held in (self._words, self._short, self._names):
            held.difference_update([word for word in held if word in text])

    def _agreed(self, tests: Sequence[AgreedTest]) -> None:
        self._learn("\n".join(word for test in tests if test.shown for word in (test.name, *test.input, test.argument, *test.output)))
        for test in tests:
            if not test.shown:
                wanted = self._unknown(test.output)
                self._words.update(self._unknown((*test.input, test.argument)), (word for word in wanted if len(word) >= IN_A_LINE_MIN))
                self._short.update(word for word in wanted if len(word) < IN_A_LINE_MIN)
                self._names.update(self._unknown([test.name]))

    def _unknown(self, words: Iterable[str]) -> list[str]:
        return [word for word in map(str.strip, words) if len(word) >= RECORD_MIN and not any(word in text for text in self._known)]


def heard(rows: Sequence[Row]) -> list[Row]:
    return Door().heard(rows)


def _texts(said: object) -> Iterator[str]:
    """Every text in it, and those in the arguments of a call also as they were before they became JSON."""
    if isinstance(said, str):
        yield said
    elif isinstance(said, Mapping):
        for name, value in said.items():
            yield from _texts(value)
            if name == "arguments":
                with contextlib.suppress(ValueError):
                    yield from _texts(json.loads(value, strict=False))
    elif isinstance(said, (list, tuple)):
        for value in said:
            yield from _texts(value)


_OURS = "\n".join(_texts({name: value for name, value in vars(texts).items() if name.isupper()}))  # no word of our own texts is a secret


def names_in(text: str) -> list[str]:
    """The words of a text that can be the name of a run or of its job."""
    return re.findall(r"[A-Z0-9#$@]+", text.upper())


def is_notice(line: str) -> bool:
    """Whether it says how many lines are left out."""
    return line.endswith(_NOTICE)
