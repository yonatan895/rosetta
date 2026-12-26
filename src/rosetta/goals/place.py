"""The test system of a goal, through its connector: a run is started, looked at and deleted by its id (docs/agent.md#goals).

The connector keeps nothing of a run, so a look brings the run again, and the same start may be sent again until there is an answer:
one id is one run. Once a run began to be deleted its id is never sent again.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import httpx2

from rosetta.coding_loop.evidence import Evidence, Ran, Unknown
from rosetta.goals import texts

START_S, LOOK_S, DELETE_S, ABOUT_S = 180.0, 90.0, 90.0, 30.0
WAIT_S = 20  # that a look stays for the end of a run, so that a long one takes few logons
NOT_KNOWN: Mapping[str, Any] = {"ran": "not_known", "unknown": "no_end"}
REFUSED = ("not_authorized", "no_space", "not_written", "refused")  # z/OS answered, and asking again changes nothing by itself
COUNTED = (*REFUSED, "not_known")  # what a run left may be held, although its end is known


class CannotRun(Exception):
    """The connector says that these files cannot be run. The text is for whoever wrote them; nothing was sent."""

    def __init__(self, file: str, text: str) -> None:
        super().__init__(text)
        self.file, self.text = file, text


class NotReady(Exception):
    """Nothing is concluded; ask again later, or, when it is final, a person must act first. `why` is a key of `texts.WHY_NOT`, `what` a key of
    `texts.DID_NOT` where z/OS refused something, and `left` what could not be deleted."""

    def __init__(self, why: str, final: bool = False, left: Sequence[str] = (), what: str = "") -> None:
        super().__init__(why)
        self.why, self.final, self.left, self.what = why, final, left, what


class OtherRun(Exception):
    """This id is on z/OS with another run, or was deleted."""


@dataclass(frozen=True, slots=True)
class Kept:
    """What is still there of a run that was to be deleted."""

    names: Sequence[str]
    why: str  # not_authorized, refused, in_use, or not_known: a job that is not listed can hold it
    what: str = ""  # z/OS refused

    def refused(self, over: bool) -> bool:
        """Whether waiting brings nothing. `over`: the end of the run is known."""
        return self.why in REFUSED or over and self.why != "in_use"


@dataclass(frozen=True, slots=True)
class Seen:
    state: str  # waiting, running, done or not_known
    evidence: Mapping[str, Any] | None
    job: Mapping[str, Any]  # its name, and its number once z/OS confirmed it


@dataclass(frozen=True, slots=True)
class Language:
    title: str
    about: str  # how its programs run there, in words for the model
    wrote: str  # stands before what a program wrote besides its output
    only_started: bool  # no other file can start such a program, so it goes along only in the run that starts it
    use: str = ""  # how such a program runs outside of the tests, in words for its user


@dataclass(frozen=True, slots=True)
class Spoken:
    """What a system can run."""

    languages: Mapping[str, Language]
    together: str  # how files start each other, in words for the model


class Place:
    def __init__(self, client: httpx2.AsyncClient, url: str, token: str, system: str) -> None:
        self._client, self._url, self.system = client, url.rstrip("/"), system
        self._headers = {"Authorization": f"Bearer {token}"}

    async def _ask[T](self, read: Callable[[Any], T], method: str, path: str, within_s: float, **sent: Any) -> T:
        """What `read` takes from the answer. One in another form, of a connector of another release, is no answer either."""
        try:
            reply = await self._client.request(method, f"{self._url}/runs{path}", headers=self._headers, timeout=within_s, **sent)
            said = reply.json() if reply.content else {}
            if reply.status_code < 300:
                return read(said)
        except (httpx2.HTTPError, ValueError, KeyError, TypeError):
            raise NotReady("no_answer") from None
        fault: Mapping[str, Any] = said if isinstance(said, dict) else {}
        code, why = fault.get("code"), str(fault.get("why"))
        if code == "cannot_run":
            raise CannotRun(str(fault.get("file") or ""), str(fault.get("message", "")))
        if code in ("other_run", "deleted"):
            raise OtherRun(code)
        if reply.status_code in (401, 403) or code == "wrong_system":
            raise NotReady("not_taken", final=True)
        raise NotReady(why if why in texts.WHY_NOT else "no_answer", final=bool(fault.get("final")), what=str(fault.get("what", "")))

    async def spoken(self) -> Spoken:
        def read(said: Any) -> Spoken:
            return Spoken({one["name"]: Language(one["title"], one["about"], one["wrote"], one["only_started"], one.get("use", ""))
                           for one in said["languages"]}, said["together"])
        return await self._ask(read, "GET", f"?system={self.system}", ABOUT_S)

    async def start(self, run: Mapping[str, Any]) -> Mapping[str, Any]:
        """The job, or the reason why these files cannot be run. Sending it again does nothing twice."""
        return await self._ask(lambda said: dict(said["job"]), "POST", "", START_S, json=run)

    async def look(self, run: Mapping[str, Any]) -> Seen:
        def read(said: Any) -> Seen:
            if evidence := said.get("evidence"):
                evidence_of(evidence)  # one with a word that is not known here is no answer, and nothing of it is written down
            return Seen(said["state"], evidence, said["job"])
        return await self._ask(read, "POST", "/look", LOOK_S, json={**run, "wait_s": WAIT_S})

    async def delete(self, run_id: str, number: str | None) -> Kept | None:
        """None once all of it is gone and nothing of the run can start any more."""
        def read(said: Any) -> Kept | None:
            why = str(said.get("why"))
            return None if said["gone"] else Kept([str(name) for name in said["left"]] or ["something of the run"],
                                                  why if why in texts.WHY_NOT else "not_known", str(said.get("what", "")))
        return await self._ask(read, "DELETE", f"/{run_id}?system={self.system}" + (f"&number={number}" if number else ""), DELETE_S)

    async def left(self) -> tuple[list[str], bool]:
        """The runs of which something is there, and whether these are all."""
        return await self._ask(lambda said: ([str(one) for one in said["ids"]], bool(said["whole"])), "GET", f"/left?system={self.system}", DELETE_S)


def evidence_of(said: Mapping[str, Any]) -> Evidence:
    """The connector's evidence, as the comparison takes it. An output that came only in part gets a line more, so it is never the agreed one."""
    more = () if said.get("whole", True) else ("[... and more lines]",)
    return Evidence(Ran(said["ran"]), said.get("return_code"), (*(said.get("output") or ()), *more), tuple(said.get("said") or ()),
                    said.get("code"), Unknown(said["unknown"]) if said.get("unknown") else None, said.get("system"), said.get("file"))
