"""Former operations CLI names: read for one release with a fixed line on stderr, then refused
with the same line (docs/adr/0024-one-name-rosetta.md)."""

from __future__ import annotations

import io

from rosetta.ops import cli, retired_names

# Nothing listens on port 1: a run that reads this URL ends "unavailable", one that has no URL
# ends with the usage refusal.
DEAD = "http://127.0.0.1:1"
URL_LINE = "MAINFRAME_RAG_URL is retired; use ROSETTA_URL. It stops working in the next release.\n"
SCRIPT_LINE = "mainframe-rag-ops is retired; use rosetta-ops. It stops working in the next release.\n"


def run(environ: dict[str, str], entry=cli.main) -> tuple[int, str]:
    err = io.StringIO()
    code = entry(["health", "--timeout", "1"], environ=environ, stdout=io.StringIO(), stderr=err)
    return code, err.getvalue()


def test_former_key_alone_is_read_with_the_retirement_line():
    code, err = run({"MAINFRAME_RAG_URL": DEAD})
    assert code == cli.EXIT_UNAVAILABLE and err.startswith(URL_LINE)
    carried = retired_names.carry_env({"MAINFRAME_RAG_API_KEY": "k"}, io.StringIO())
    assert carried is not None and carried[cli.ENV_API_KEY] == "k"


def test_new_key_wins_when_both_are_set():
    code, err = run({cli.ENV_URL: DEAD, "MAINFRAME_RAG_URL": "not a url"})
    assert code == cli.EXIT_UNAVAILABLE and "retired" not in err


def test_former_console_script_prints_the_line_then_runs_the_cli():
    code, err = run({cli.ENV_URL: DEAD}, entry=retired_names.main)
    assert code == cli.EXIT_UNAVAILABLE and err.startswith(SCRIPT_LINE)


def test_next_release_refuses_former_names_with_the_same_line(monkeypatch):
    monkeypatch.setattr(retired_names, "ACCEPTED", False)
    assert run({cli.ENV_URL: DEAD}, entry=retired_names.main) == (cli.EXIT_USAGE, SCRIPT_LINE)
    code, err = run({"MAINFRAME_RAG_URL": DEAD})
    assert code == cli.EXIT_USAGE and err.startswith(URL_LINE)
