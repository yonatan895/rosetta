"""Each connector with a jobs block that a test starts has a thread that cleans up ten minutes later, and it outlives its test: it then
printed into whichever test ran at that time. A suite that starts one imports this fixture. The cleaning has tests of its own."""

import threading
from types import SimpleNamespace

import pytest

from rosetta.zos_jobs import endpoint


class _Endless(threading.Event):
    def wait(self, timeout=None):
        return super().wait()


@pytest.fixture(autouse=True)
def no_cleaning_of_jobs(monkeypatch):
    monkeypatch.setattr(endpoint, "threading", SimpleNamespace(Thread=threading.Thread, Event=_Endless))
