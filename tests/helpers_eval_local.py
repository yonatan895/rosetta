"""Builders, never behavior pins, for the eval/harness/retrieval/feedback suites
(``docs/testing.md#shared-doubles-share-builders-pin-behavior``)."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import traceback
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from qdrant_client import models

from rosetta.config import Settings
from rosetta.retrieve.query import SearchHit
from tests.helpers_airgap import copy_repo_files


def eval_settings(**overrides: Any) -> Settings:
    """The hermetic retrieval settings base (no dotenv, fixed collection)."""
    base: dict[str, Any] = {
        "qdrant_url": "http://localhost:6333",
        "qdrant_collection": "mainframe_manuals",
        "dense_dim": 768,
        "embed_base_url": "http://localhost:8000/v1",
        "embed_model": "test-embed",
        "bm25_model": "Qdrant/bm25",
        "_env_file": None,
    }
    base.update(overrides)
    return Settings(**base)


def hit(
    chunk_id: str,
    doc_id: str,
    score: float = 0.9,
    *,
    heading: str = "Heading",
    text: str = "Body text",
    page_label: str = "1",
    **overrides: Any,
) -> SearchHit:
    fields: dict[str, Any] = {
        "chunk_id": chunk_id,
        "score": score,
        "cite": f"{doc_id} Manual, {heading}, p. {page_label}",
        "heading": heading,
        "text": text,
        "doc_id": doc_id,
        "title": "Manual",
        "page_label": page_label,
        "chunk_type": "narrative",
        "message_ids": (),
        "rerank_score": None,
    }
    fields.update(overrides)
    return SearchHit(**fields)


def point(
    pid: str,
    doc_id: str,
    score: float = 1.0,
    *,
    page_label: str = "1",
    page_start: int | None = None,
    page_end: object = "absent",
    title: str = "Widget Guide",
    heading: str = "Chapter 1. Widgets",
    chunk_type: str = "narrative",
    text: str | None = None,
    **extra: Any,
) -> models.ScoredPoint:
    """`page_start=None` and the default `page_end` are absent keys (a legacy payload),
    so physical-page fallbacks stay reachable."""
    payload: dict[str, Any] = {
        "doc_id": doc_id,
        "title": title,
        "heading_path": heading,
        "page_label": page_label,
        "chunk_type": chunk_type,
        "message_ids": [],
        "text": text if text is not None else f"text {pid}",
    }
    if page_start is not None:
        payload["page_start"] = page_start
    if page_end != "absent":
        payload["page_end"] = page_end
    payload.update(extra)
    return models.ScoredPoint(id=pid, version=1, score=score, payload=payload)


def retrieval_report() -> dict:
    return {
        "n": 12,
        "scored": 12,
        "must_not": {"checked": 12, "violations": 0},
        "failures": 0,
        "elapsed_s": 0.25,
        "embed_mode": "hash",
        "collection": "test-corpus",
        "representation": {"servable": True, "outcome": "compatible", "details": [],
                           "physical": "test-corpus__gen1"},
        "recall@1": 0.5,
        "recall@3": 0.75,
        "recall@5": 0.75,
        "recall@8": 0.80,
        "mrr": 0.625,
        "ndcg@8": 0.70,
        "identifier": {"recall@1": 1.0, "recall@5": 1.0, "recall@8": 1.0, "mrr": 1.0, "ndcg@8": 1.0},
        "nl": {"recall@1": 0.333, "recall@5": 0.667, "recall@8": 0.70, "mrr": 0.5, "ndcg@8": 0.60},
        "rows": [],
    }


def lines_of(path: Path) -> list[bytes]:
    """Every JSONL line but the trailing newline (trailer included)."""
    return path.read_bytes().split(b"\n")[:-1]


def rehash(lines: list[bytes]) -> bytes:
    """Recompute the trailer hash over a hand-edited export."""
    body = b"".join(line + b"\n" for line in lines[:-1])
    trailer = json.loads(lines[-1])
    trailer["sha256"] = hashlib.sha256(body).hexdigest()
    return body + json.dumps(trailer, sort_keys=True, separators=(",", ":")).encode() + b"\n"


_TAKEN: list[socket.socket] = []


def free_port() -> int:
    """A port for a server that a test starts. It lies below the range from which the system hands out
    ports, and a name that this process holds until it ends keeps the tests beside it away from it."""
    first = 20000 + os.getpid() % 10000
    for port in (*range(first, 30000), *range(20000, first)):
        name = socket.socket(socket.AF_UNIX)
        try:
            name.bind(f"\0rosetta-test-port-{port}")
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", port))
        except OSError:
            name.close()
            continue
        _TAKEN.append(name)
        return port
    raise AssertionError("no free port")


@contextlib.contextmanager
def silent_port() -> Iterator[int]:
    """A port that refuses every connection, and that nobody else can get meanwhile: bound, not listening."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        yield sock.getsockname()[1]


REPO_ROOT = Path(__file__).resolve().parents[1]
_ASKS = "the environment's Python was started\n"
_PYTHON = f"""#!/bin/sh
printf '%s\\0' "$@" > .venv/argv
env -0 > .venv/env
printf '%s' "{_ASKS}"
read -r code
exit "$code"
"""


class EvalRepo:
    """A throwaway repository with the pinned Task and `scripts`. What a task asks of the environment's Python runs in
    this process, with the same file or module, arguments, environment and directory, and Task gets its exit code: a
    Python of its own costs a second of imports per run. `prepare` gets each loaded command line module, to replace names
    in it. A missing runner skips, but fails in the required lane: a skipped bridge is not a pass."""

    def __init__(self, root: Path, *scripts: str, prepare: Callable[[Any], None] = lambda cli: None) -> None:
        from tests.test_taskfile_contracts import REQUIRE_RUNNER, find_task

        task = find_task()
        if task is None:
            if REQUIRE_RUNNER:
                pytest.fail("pinned Task unavailable in required lane")
            pytest.skip("pinned Task unavailable")
        self.root, self.prepare = root, prepare
        self.command = [task, "--taskfile", str(root / "Taskfile.yml")]
        copy_repo_files(root, "Taskfile.yml", *(f"scripts/{name}" for name in scripts))
        shutil.copytree(REPO_ROOT / "taskfiles", root / "taskfiles")
        python = root / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.write_text(_PYTHON)
        python.chmod(0o755)

    def _environment(self, ambient: dict[str, str] | None) -> dict[str, str]:
        return {"PATH": os.defpath, "HOME": str(self.root), **(ambient or {})}

    def task(self, name: str, *args: str, ambient: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        """`task eval:<name>` with these variables."""
        with subprocess.Popen([*self.command, f"eval:{name}", *args], cwd=self.root, env=self._environment(ambient), text=True,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            assert process.stdout is not None
            own, answer = None, None
            if _ASKS in process.stdout:  # reads until the Python starts or Task ends
                argv, environment = ((self.root / ".venv" / name).read_text().split("\0")[:-1] for name in ("argv", "env"))
                own = self._run(argv, dict(item.split("=", 1) for item in environment))
                answer = f"{own.returncode}\n"
            out, err = process.communicate(answer, timeout=30)
        return subprocess.CompletedProcess(process.args, process.returncode, (own.stdout if own else "") + out,
                                           (own.stderr if own else "") + err)

    def python(self, *argv: str, ambient: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        """The environment's Python with these arguments, without Task."""
        return self._run(list(argv), self._environment(ambient))

    def _run(self, argv: list[str], environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
        out, err = io.StringIO(), io.StringIO()
        with (mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(sys, "path", [*sys.path]),
              contextlib.chdir(self.root), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            try:
                if argv[0] == "-m":
                    cli, args = importlib.import_module(argv[1]), argv[2:]
                else:
                    spec = importlib.util.spec_from_file_location("eval_cli", argv[0])
                    assert spec is not None and spec.loader is not None
                    cli, args = importlib.util.module_from_spec(spec), argv[1:]
                    spec.loader.exec_module(cli)
                self.prepare(cli)
                code = cli.main(args)
            except SystemExit as ended:
                code = ended.code
                if isinstance(code, str):  # the interpreter prints a message and exits with 1
                    print(code, file=sys.stderr)
                    code = 1
            except Exception:  # noqa: BLE001 (as the interpreter: a traceback and exit 1)
                traceback.print_exc()
                code = 1
            for name in [name for name, module in sys.modules.items()
                         if str(getattr(module, "__file__", "")).startswith(f"{self.root}/")]:
                del sys.modules[name]
        return subprocess.CompletedProcess(argv, int(code or 0), out.getvalue(), err.getvalue())
