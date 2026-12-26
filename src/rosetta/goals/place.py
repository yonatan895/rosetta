"""The test system of a goal, through its connector: a run is started, looked at and deleted by its id (docs/agent.md#goals).

The connector keeps nothing of a run, so a look brings the run again, and the same start may be sent again until there is an answer:
one id is one run. Once a run began to be deleted its id is never sent again.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx2

from rosetta.coding_loop.evidence import Evidence, Ran, Unknown

START_S, LOOK_S, DELETE_S, ABOUT_S = 180.0, 90.0, 90.0, 30.0
WAIT_S = 20  # that a look stays for the end of a run, so that a long one takes few logons
NOT_KNOWN: Mapping[str, Any] = {"ran": "not_known", "return_code": None, "output": [], "whole": True, "said": [], "code": None, "file": None,
             "unknown": "no_end", "system": None, "steps": []}


class CannotRun(Exception):
    """The connector says that these files cannot be run. The text is for whoever wrote them; nothing was sent."""

    def __init__(self, file: str, text: str) -> None:
        super().__init__(text)
        self.file, self.text = file, text


class NotReady(Exception):
    """Nothing is concluded; ask again later, or, when it is final, a person must act first."""

    def __init__(self, text: str, final: bool = False) -> None:
        super().__init__(text)
        self.text, self.final = text, final


class OtherRun(Exception):
    """This id is on z/OS with another run, or was deleted."""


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


@dataclass(frozen=True, slots=True)
class Spoken:
    """What a system can run."""

    languages: Mapping[str, Language]
    together: str  # how files start each other, in words for the model


class Place:
    def __init__(self, client: httpx2.AsyncClient, url: str, token: str, system: str) -> None:
        self._client, self._url, self.system = client, url.rstrip("/"), system
        self._headers = {"Authorization": f"Bearer {token}"}

    async def _ask(self, method: str, path: str, within_s: float, **sent: Any) -> Any:
        try:
            reply = await self._client.request(method, f"{self._url}/runs{path}", headers=self._headers, timeout=within_s, **sent)
            said = reply.json() if reply.content else {}
        except (httpx2.HTTPError, ValueError):
            raise NotReady("the connector gave no answer") from None
        if reply.status_code < 300 and isinstance(said, dict):
            return said
        words = str(said.get("message", "")) if isinstance(said, dict) else ""
        code = said.get("code") if isinstance(said, dict) else None
        if code == "cannot_run":
            raise CannotRun(str(said.get("file") or ""), words)
        if code in ("other_run", "deleted"):
            raise OtherRun(words)
        if reply.status_code in (401, 403) or code == "wrong_system":
            raise NotReady("the connector does not take runs from this worker for this system", final=True)
        raise NotReady(words or "the connector gave no answer", final=isinstance(said, dict) and bool(said.get("final")))

    async def spoken(self) -> Spoken:
        said = await self._ask("GET", f"?system={self.system}", ABOUT_S)
        return Spoken({one["name"]: Language(one["title"], one["about"], one["wrote"], one["only_started"]) for one in said["languages"]},
                      said["together"])

    async def start(self, run: Mapping[str, Any]) -> Mapping[str, Any]:
        """The job, or the reason why these files cannot be run. Sending it again does nothing twice."""
        job: Mapping[str, Any] = (await self._ask("POST", "", START_S, json=run))["job"]
        return job

    async def look(self, run: Mapping[str, Any]) -> Seen:
        said = await self._ask("POST", "/look", LOOK_S, json={**run, "wait_s": WAIT_S})
        return Seen(said["state"], said.get("evidence"), said["job"])

    async def delete(self, run_id: str, number: str | None) -> list[str]:
        """The names of what is still there; none once all of it is gone and nothing of the run can start any more."""
        query = f"?system={self.system}" + (f"&number={number}" if number else "")
        said = await self._ask("DELETE", f"/{run_id}{query}", DELETE_S)
        return [] if said["gone"] else [str(name) for name in said["left"]] or ["something of the run"]

    async def left(self) -> list[str]:
        return [str(one) for one in (await self._ask("GET", f"/left?system={self.system}", DELETE_S))["ids"]]


def evidence_of(said: Mapping[str, Any]) -> Evidence:
    """The connector's evidence, as the comparison takes it."""
    return Evidence(Ran(said["ran"]), said.get("return_code"), tuple(said.get("output") or ()), tuple(said.get("said") or ()),
                    said.get("code"), Unknown(said["unknown"]) if said.get("unknown") else None, said.get("system"))
