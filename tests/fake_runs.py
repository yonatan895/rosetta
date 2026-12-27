"""A stand-in for the runs of a connector (docs/agent.md#goals): programs of awk and sh, each in a process of its own that goes on when the
worker dies. All that it knows stands on the disk, in names of small letters, as a connector keeps nothing; what a run started is written on a console that no
program of a run reads or changes.
"""

from __future__ import annotations

import functools
import json
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from rosetta.goals.place import NOT_KNOWN

LANGUAGES = [{"name": "awk", "title": "AWK", "about": "- awk -f, with the input on standard input and the output on standard output.",
              "wrote": "It wrote to standard error", "only_started": False},
             {"name": "sh", "title": "SH", "about": "- sh, with the same input and output. The argument is $1.",
              "wrote": "The shell wrote", "only_started": True, "use": "Start it with sh."}]
NOT_HERE = {"name": "hlasm", "title": "HLASM", "about": "- for the form of a file only: this stand-in has no assembler.",
            "wrote": "The assembler wrote", "only_started": False}
TOGETHER = "The files of a goal lie beside each other. A sh file starts an awk file with: awk -f NAME"
# The first step makes a file that must be new, so a second start of the same id starts nothing. Not a folder: the mkdir of some systems lets two
# through that come at the same moment.
_JOB = """(set -C; : > begun) 2> /dev/null || exit
echo "$ID" >> "$CONSOLE"
"$@" < in > out 2> said
echo $? > code.part; mv code.part code"""


class Stand:
    def __init__(self, folder: Path) -> None:
        self.folder, self.console, self.gone = folder / "runs", folder / "console", folder / "deleted"
        self.folder.mkdir(parents=True, exist_ok=True)
        self.console.touch()
        self.gone.touch()
        self.refuse: dict[str, Any] | None = None  # what every call answers instead
        self.refused = 0
        self.keeps: Callable[[str], str | None] = {}.get  # why the data of this run cannot be deleted
        self.whole = True  # the list of the runs of which something is there
        self.lose = 0  # of how many more runs no end is found
        self.lacks = ""  # why no program starts now
        self.word = ""  # for how a run ended, in place of the one that is known
        self.asked: list[tuple[str, str]] = []

    @functools.cached_property
    def app(self) -> FastAPI:
        app = FastAPI()
        for method, path, answer in (("POST", "/runs", self.start), ("POST", "/runs/look", self.look), ("DELETE", "/runs/{run}", self.delete),
                                     ("GET", "/runs/left", self.left), ("GET", "/runs", self.about)):
            app.add_api_route(path, answer, methods=[method])
        return app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        await self.app(scope, receive, send)  # built at the first request: many workers of the tests send none

    def started(self) -> list[str]:
        """The id of every start of a program, in order."""
        return self.console.read_text().split()

    async def _sent(self, request: Request) -> tuple[Path, dict[str, Any]] | JSONResponse:
        if self.refuse:
            self.refused += 1
            return JSONResponse(self.refuse, status_code=503)
        run = await request.json()
        self.asked.append((request.url.path, run["id"]))
        return self.folder / run["id"], run

    async def start(self, request: Request) -> Any:
        found = await self._sent(request)
        if isinstance(found, JSONResponse):
            return found
        home, run = found
        if run["id"] in self.gone.read_text().split():  # a request that comes late starts nothing
            return JSONResponse({"code": "deleted", "message": "deleted"}, status_code=409)
        for file in run["files"]:
            if file["language"] not in ("awk", "sh"):
                return JSONResponse({"code": "cannot_run", "file": file["name"], "message": f"{file['name']} was not run."}, status_code=400)
        whole = json.dumps(run, sort_keys=True)
        if not (home / "run.json").exists():
            home.mkdir(exist_ok=True)
            for name, text in {**{file["name"]: file["text"] for file in run["files"]}, "in": "".join(f"{line}\n" for line in run["input"])}.items():
                (home / name).write_text(text)
            (home / "run.part").write_text(whole)
            (home / "run.part").rename(home / "run.json")
        elif (home / "run.json").read_text() != whole:
            return JSONResponse({"code": "other_run", "message": "another run"}, status_code=409)
        if not (home / "begun").exists():
            language = next(file["language"] for file in run["files"] if file["name"] == run["start"])
            self._begin(home, run, ["awk", "-f"] if language == "awk" else ["sh"])
        return JSONResponse({"id": run["id"], "job": self._job(run["id"])}, status_code=202)

    def _begin(self, home: Path, run: dict[str, Any], how: list[str]) -> None:
        subprocess.Popen(["sh", "-c", _JOB, "job", *how, run["start"], run["argument"]], cwd=home, start_new_session=True,
                         env={"PATH": "/usr/bin:/bin", "ID": run["id"], "CONSOLE": str(self.console)})

    def _job(self, run: str) -> dict[str, str]:
        return {"name": f"DEMO{run[-4:]}", "number": f"JOB{sum(map(ord, run)) % 100000:05d}"}

    async def look(self, request: Request) -> Any:
        found = await self._sent(request)
        if isinstance(found, JSONResponse):
            return found
        home, run = found
        answer = {"id": run["id"], "job": self._job(run["id"])}
        if not (home / "code").exists():
            return answer | {"state": "running" if (home / "begun").exists() else "waiting", "evidence": None}
        if self.lose:
            self.lose -= 1
            return answer | {"state": "not_known", "evidence": NOT_KNOWN}
        if self.lacks:
            return answer | {"state": "done", "evidence": NOT_KNOWN | {"ran": "not_started", "said": [self.lacks]}}
        code, said = int((home / "code").read_text()), (home / "said").read_text().splitlines()[:40]
        kind = "refused" if any("syntax error" in line for line in said) else "abnormal" if code > 128 else "ended"
        return answer | {"state": "done", "evidence": {
            "ran": self.word or kind, "return_code": code if kind == "ended" and code in (0, 4, 8, 12, 16, 20) else -1 if kind == "ended" else None,
            "output": [] if kind == "refused" else (home / "out").read_text().splitlines(), "whole": True, "said": said,
            "code": f"S{code - 128:03X}" if kind == "abnormal" else None, "file": run["start"] if kind == "refused" else None,
            "unknown": None, "system": None}}

    async def delete(self, run: str) -> Any:
        """Also names what a run left outside its own folder, as the connector names data sets of a run under other names."""
        if self.refuse:
            return JSONResponse(self.refuse, status_code=503)
        self.asked.append(("/runs/{run}", run))
        with self.gone.open("a") as gone:
            gone.write(f"{run}\n")
        home = self.folder / run
        if (home / "begun").exists() and not (home / "code").exists():
            return {"gone": False, "left": [run], "why": "in_use"}
        if why := self.keeps(run):
            return {"gone": False, "left": [f"{run}.IN"], "why": why, "what": "delete"}
        shutil.rmtree(home, ignore_errors=True)
        left = sorted(one.name for one in self.folder.iterdir() if not (one / "run.json").exists())
        return {"gone": False, "left": left, "why": "refused", "what": "delete"} if left else {"gone": True, "left": []}

    async def left(self) -> Any:
        return {"ids": sorted(one.name for one in self.folder.iterdir()), "whole": self.whole}

    async def about(self) -> Any:
        return {"languages": [*LANGUAGES, NOT_HERE], "together": TOGETHER}
