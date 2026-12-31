"""Shared fixtures: generate original test PDFs at runtime. Never commit PDFs."""

from __future__ import annotations

import os
import socketserver
import subprocess
import sys
from pathlib import Path

# Before qdrant_client, which loads onnxruntime: no test process writes or sends its usage events.
os.environ["ORT_DISABLE_TELEMETRY"] = "1"
# After a commit or a push git tidies the repository in the background, and a test that copies it meanwhile fails.
os.environ["GIT_CONFIG_SYSTEM"] = str(Path(__file__).parent / "fixtures/git-without-maintenance.conf")
# A stand-in server lets five callers wait; the next one tries again after a second, or fails under load.
socketserver.TCPServer.request_queue_size = 128

import pytest
from qdrant_client import models

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from tests.helpers_refusals import ends_where_it_refuses

subprocess.run = ends_where_it_refuses(subprocess.run)


def _connect_again_at_once() -> None:
    """The HTTP client waits 0.5 s, then 1 s, between its tries to connect. Most hosts of the tests
    do not exist and no test is about that wait, so it takes no time here."""
    from httpcore2._backends import auto, base

    async def at_once(self, seconds: float) -> None:
        pass

    base.NetworkBackend.sleep = lambda self, seconds: None
    auto.AutoBackend.sleep = at_once


_connect_again_at_once()


def _ask_no_name_server_for_a_host_of_the_tests() -> None:
    """Each start of the agent looks for its model server, whose name in the tests is a reserved one that no
    host has. A name server took 10 ms and more to say so."""
    import socket

    real, reserved = socket.getaddrinfo, (".internal", ".invalid", ".example", ".test")

    def getaddrinfo(host, *args, **kwargs):
        if (host.decode() if isinstance(host, bytes) else str(host)).endswith(reserved):
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return real(host, *args, **kwargs)

    socket.getaddrinfo = getaddrinfo


_ask_no_name_server_for_a_host_of_the_tests()


def _let_no_commit_wait_for_the_disk() -> None:
    """Our databases ask for each commit to reach the disk, 5 ms and more each time. No test cuts the power."""
    import sqlite3

    class Connection(sqlite3.Connection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            super().execute("PRAGMA synchronous=OFF")  # `journal_mode=WAL` of a new file waits too, and comes first

        def execute(self, sql, *parameters):
            if sql.startswith(("PRAGMA journal_mode=", "PRAGMA synchronous=")):  # a change of the journal waits too
                done = super().execute("PRAGMA synchronous=OFF")
                if "synchronous" in sql:
                    return done
            return super().execute(sql, *parameters)

    real = sqlite3.connect
    sqlite3.connect = lambda *args, **kwargs: real(*args, **{"factory": Connection} | kwargs)


_let_no_commit_wait_for_the_disk()


def _know_each_settings_field_once() -> None:
    """For every Settings built, pydantic-settings works out the variable names and the kind of all
    its fields again, 3 ms and more. They follow from the class, so here once is enough."""
    from pydantic_settings import EnvSettingsSource

    def once(real):
        known: dict = {}

        def answer(self, field, *name):
            key = id(field), self.env_prefix, self.case_sensitive
            if key not in known:
                known[key] = field, real(self, field, *name)  # holds the field: its id stays its own
            return known[key][1]
        return answer

    for name in ("_extract_field_info", "_field_is_complex"):
        setattr(EnvSettingsSource, name, once(getattr(EnvSettingsSource, name)))


_know_each_settings_field_once()


def _read_the_cpu_quota_once() -> None:
    """Every Settings asks the kernel's files for the CPU quota again. This process has one."""
    from rosetta import config

    real, kernel = config._cgroup_cpu_quota, (config._CGROUP_ROOT, config._PROC_CGROUP)
    quota = real(*kernel)
    config._cgroup_cpu_quota = lambda *files: quota if files == kernel else real(*files)


_read_the_cpu_quota_once()


def _let_a_server_answer_and_stop_at_once() -> None:
    """A socketserver holds the second small write of an answer back until the client has confirmed the
    first (up to 40 ms), and looks every 0.5 s whether it shall stop, which `shutdown` waits for."""
    import socketserver

    socketserver.StreamRequestHandler.disable_nagle_algorithm = True
    socketserver.BaseServer.serve_forever.__defaults__ = (0.01,)


_let_a_server_answer_and_stop_at_once()


def _let_no_client_that_hangs_up_write_into_another_test() -> None:
    """The thread of a stand-in server can outlive its test. When its client is gone it printed that to stderr,
    where a later test found it in the output of its own program. Any other fault is still shown."""
    import socketserver

    real = socketserver.BaseServer.handle_error

    def handle_error(self, request, client_address):
        if not isinstance(sys.exception(), ConnectionError):
            real(self, request, client_address)

    socketserver.BaseServer.handle_error = handle_error


_let_no_client_that_hangs_up_write_into_another_test()


def _let_no_cleaning_of_jobs_write_into_another_test() -> None:
    """Each connector with a jobs block that a test starts has a thread that cleans up after ten minutes, and it outlives its
    test. It then printed into whichever test ran at that time. Here its wait has no end; the cleaning has tests of its own."""
    import threading
    from types import SimpleNamespace

    from rosetta.zos_jobs import endpoint

    class Endless(threading.Event):
        def wait(self, timeout=None):
            return super().wait()

    endpoint.threading = SimpleNamespace(Thread=threading.Thread, Event=Endless)


_let_no_cleaning_of_jobs_write_into_another_test()


class _HermeticAsyncQdrant:
    """Empty-store lifespan double (issue #362): the agent lifespan reads
    the representation manifest at startup, so unit tests must never
    depend on an ambient sim — refused, stale, or drifted. Empty reports
    the `empty` outcome (proceed, no warnings); tests that need a verdict
    patch `qdrant_client.AsyncQdrantClient` themselves (their patch wins:
    fixtures apply first). Integration-marked tests keep the real class."""

    def __init__(self, *a, **k):
        pass

    async def retrieve(self, *a, **k):
        return []

    async def scroll(self, *a, **k):
        return ([], None)

    def close(self):
        pass


@pytest.fixture(autouse=True)
def _restored_logging():
    """An agent lifespan reconfigures process-wide logging onto a capture stream that
    closes with the test; see tests/helpers_logging.py."""
    from tests.helpers_logging import restored_logging

    with restored_logging():
        yield


@pytest.fixture(autouse=True)
def _hermetic_qdrant_client(monkeypatch, request):
    if request.node.get_closest_marker("integration"):
        return
    monkeypatch.setattr("qdrant_client.AsyncQdrantClient", _HermeticAsyncQdrant)



@pytest.fixture(scope="session")
def synthetic_pdf(tmp_path_factory) -> Path:
    from scripts.make_synthetic_pdf import build

    out = tmp_path_factory.mktemp("ibm_shape") / "SA22-0000-00_outline.pdf"
    build(out)
    return out


@pytest.fixture(scope="session")
def plain_pdf(tmp_path_factory) -> Path:
    from scripts.make_synthetic_pdf import build_plain

    out = tmp_path_factory.mktemp("plain") / "widget-guide.pdf"
    build_plain(out)
    return out


@pytest.fixture(scope="session")
def jcl_pdf(tmp_path_factory) -> Path:
    from scripts.make_synthetic_pdf import build_jcl

    out = tmp_path_factory.mktemp("jcl") / "SA22-8004-00_smpjcl.pdf"
    build_jcl(out)
    return out


@pytest.fixture(scope="session")
def rexx_pdf(tmp_path_factory) -> Path:
    from scripts.make_synthetic_pdf import build_rexx

    out = tmp_path_factory.mktemp("rexx") / "SA22-8005-00_smprexx.pdf"
    build_rexx(out)
    return out


# ---------------------------------------------------------------------------
# Shared retrieval doubles — single-sourced from tests.fakes (share
# builders, pin behavior). Names here are kept as backwards-compatible aliases so existing imports
# keep working.
# ---------------------------------------------------------------------------

from tests.fakes import (  # noqa: F401
    EmbedderFake as FakeEmbedder,
)
from tests.fakes import (  # noqa: F401
    PromotingRerankerFake as PromotingReranker,
)
from tests.fakes import (  # noqa: F401
    QdrantFake as FakeQdrant,
)
from tests.fakes import (  # noqa: F401
    RerankerFake as MockReranker,
)
from tests.fakes import (  # noqa: F401
    make_hit as _make_hit,
)
from tests.fakes import (
    make_point as _point,
)


def _typed_point(pid: str, chunk_type: str, page: str, score: float = 1.0) -> models.ScoredPoint:
    """_point with an overridden payload chunk_type/page so per-type BM25
    boosts have something to read without diversify collapsing the pool."""
    base = _point(pid, score)
    payload = dict(base.payload or {})
    payload["chunk_type"] = chunk_type
    payload["page_label"] = page
    return base.model_copy(update={"payload": payload})


@pytest.fixture
def servable_representation_gate(monkeypatch):
    """Explicit servable gate for endpoint tests (issue #388 Slice 2).

    Request this fixture from the test or client fixture that drives the
    agent app over TestClient. Requesting it is the mechanism: setup runs
    before the requesting body, so lifespan keeps the fake instead of
    building a real gate that would 503 every request against the
    hermetic double. Gate/refusal tests override `app_mod.serving_gate`
    themselves and integration-marked tests keep the real gate, so neither
    requests this fixture. Pure/tool tests request nothing and never
    import the serving application as a result.

    The `_hermetic_qdrant_client` guard above stays autouse on purpose: it
    patches only `qdrant_client.AsyncQdrantClient` (no serving import, one
    setattr) and must never depend on an ambient sim (issue #362)."""
    from rosetta.agent import app as app_mod
    from tests.fakes import ServingGateFake

    monkeypatch.setattr(app_mod, "serving_gate", ServingGateFake())
    yield
