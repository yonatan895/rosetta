# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""POST /v1/site-draft: one call of a tool that its author is still writing, on live data (ADR-0036, "Try").

The draft stands in the request and nowhere else: not in the list of the site's tools, so in no prompt and before no other user, and in
no log. The route exists only while the operator names groups of authors, and the docs Pipe calls it for an author's API key alone. What
the call may read, how often and under which name is what holds for a live tool: `app` runs it through the loop of every question, which
makes this one call and asks no model."""

from __future__ import annotations

import base64
import binascii
import json
import time
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Final

from rosetta.agent.site_calls import SiteTools
from rosetta.agent.site_runner import RunnerError, SiteRunner
from rosetta.agent.site_tool import SiteTool, SiteToolObservation
from rosetta.agent.splunk_tool import SplunkOffer
from rosetta.site_tools import contract, runs
from rosetta.tool_names import for_site_tools

PATH: Final = "/v1/site-draft"
AN_HOUR: Final = 30
QUESTION_MAX: Final = 200  # characters
NO_AUTHOR: Final = ("no_author", "drafts of site tools are for the groups that the operator names as their authors")
RUNNING: Final = ("draft_running", "a draft of this author is running; wait for its answer")
TOO_MANY: Final = ("too_many_drafts", f"this author sent {AN_HOUR} drafts within an hour; wait")
NOT_TRIED: Final = ("draft_not_tried", "the service that runs the site's tools is busy or gives no answer; try again")
# The reads do not come back when they are too large for a file of cases.
TOO_LARGE: Final = "The reads are too large for a file of cases, so they are not here. Ask for less"


@dataclass(frozen=True, slots=True)
class Asked:
    """What an author sends: the two files in base64, the arguments and, where the site has several systems, the words that name one."""

    name: str
    files: tuple[str, str] = field(repr=False)
    arguments: Mapping[str, Any] = field(repr=False)
    question: str = field(repr=False)

    @property
    def said(self) -> str:
        """The question that the draft stands for: what its author gave is what a user would have typed."""
        return f"{self.question or 'Call'} {self.name} {json.dumps(dict(self.arguments), ensure_ascii=False)}"


def asked_of(body: bytes) -> Asked | None:
    """The request {"draft": base64url of {name, files, arguments, question}}, None for anything else."""
    try:
        sent = json.loads(body)["draft"]
        given = json.loads(base64.b64decode(sent + "=" * (-len(sent) % 4), altchars=b"-_", validate=True))
        name, files, arguments, question = (given[key] for key in ("name", "files", "arguments", "question"))
        texts = [base64.b64decode(one, validate=True) for one in files]
    except (ValueError, KeyError, TypeError, RecursionError, binascii.Error):
        return None
    if (len(given) != 4 or not isinstance(name, str) or not contract.NAME.fullmatch(name) or not isinstance(files, list) or len(texts) != 2
            or sum(map(len, texts)) > contract.LIVE_BYTES or not isinstance(arguments, dict) or not isinstance(question, str)
            or len(question) > QUESTION_MAX or not (question or " ").isprintable()):
        return None
    return Asked(name, (files[0], files[1]), arguments, question)


class Quota:
    """What each author has under way and sent lately, by audit tag, in this process alone."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._sent: dict[str, list[float]] = {}
        self._running: set[str] = set()

    @contextmanager
    def one(self, author: str) -> Iterator[tuple[str, str] | None]:
        """The place of one draft; or why there is none, and then nothing is counted."""
        since = self._clock() - 3600.0
        self._sent = {who: left for who, times in self._sent.items() if (left := [one for one in times if one > since])}
        if author in self._running or len(self._sent.get(author, ())) >= AN_HOUR:
            yield RUNNING if author in self._running else TOO_MANY
            return
        self._sent.setdefault(author, []).append(self._clock())
        self._running.add(author)
        try:
            yield None
        finally:
            self._running.discard(author)


class Draft:
    """One draft on its way: the site's tools of the one question that it is, and what its last run was given and came to."""

    def __init__(self, runner: SiteRunner, asked: Asked) -> None:
        self.asked, self._runner = asked, runner
        self._last: tuple[Sequence[Mapping[str, Any]], str, Any] = ((), "", None)
        self.tool: SiteTool | None = None

    async def look(self) -> list[Any]:
        """What is wrong with its files, [] once `tool` is there. Raises RunnerError."""
        found = await self._runner.draft(self.asked.name, self.asked.files)
        if not isinstance(found, dict) or not isinstance(problems := found.get("problems"), list):
            raise RunnerError("bad_answer")
        if not problems:
            self.tool = self._runner.tool_of(found.get("tool"))
            if self.tool is None or self.tool.name != self.asked.name:
                raise RunnerError("bad_answer")
        return problems

    async def _run(self, tool: SiteTool, arguments: Mapping[str, Any], made: Sequence[Mapping[str, Any]], now: str, timeout_s: float) -> Any:
        self._last = (made, now, None)
        out = await self._runner.draft(tool.name, self.asked.files, {"arguments": arguments, "made": made, "now": now}, timeout_s)
        self._last = (made, now, out)
        return out

    @property
    def site(self) -> SiteTools:
        return SiteTools(MappingProxyType({} if self.tool is None else {self.tool.name: self.tool}), self._run)

    def why_not(self, catalogue: Collection[str], offers: Sequence[SplunkOffer]) -> str:
        """Why this author cannot call it here, "" when they can."""
        assert self.tool is not None
        if missing := sorted(set(self.tool.form["reads"]) - set(for_site_tools(catalogue))):
            return f"it declares {contract.listed(missing)}, which you may not use or which this deployment does not offer"
        if not self.site.offered([*catalogue], offers).tools:
            return "a Splunk template of this site has its name. Choose another"
        problem = contract.arguments_problem(self.tool.form, dict(self.asked.arguments))
        return f"its arguments do not fit: {problem}" if problem else ""

    def answer(self, seen: SiteToolObservation | None, why: str = "") -> dict[str, Any]:
        """What its author is told. An error's words are the draft's own, which a user never sees."""
        made, now, out = self._last
        told = why or ("" if seen is None or seen.has_content else seen.failure)
        if seen is not None and seen.code in ("error", "ended") and isinstance(out, dict):  # one that `site_call` checked
            told = runs.told(out)
        fits = len(json.dumps(made, ensure_ascii=False).encode("utf-8", "replace")) <= contract.CASES_BYTES
        return {
            "tool": self.asked.name, "version": "" if self.tool is None else self.tool.version, "problems": [],
            "text": seen.body if seen is not None and seen.has_content else "", "told": told,
            "basis": " ".join(filter(None, (seen.basis if seen is not None else "", "" if fits else TOO_LARGE))),
            "arguments": dict(self.asked.arguments), "now": now, "reads": list(made) if fits else None}
