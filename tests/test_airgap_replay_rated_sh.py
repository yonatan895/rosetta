"""scripts/airgap/replay_rated.sh: the rated cases go from the store's pod to the agent's pod, and texts
only to a private file.

Hermetic: the cluster client is a recording fake that answers each exec with a fixed text."""

from __future__ import annotations

import json
import subprocess

import pytest

from tests.helpers_airgap import make_bin_tree, system_path, write_stub

FAKE_KC = r'''#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_KC_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
if "rag-feedback-0" in sys.argv:
    print("the cases")
else:
    cases = sys.stdin.read().strip()
    if os.environ.get("NO_CASE"):
        sys.exit(2)
    print("answers of", cases)
    print("the report", file=sys.stderr)
    sys.exit(1)
'''


@pytest.fixture
def tree(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "replay_rated.sh"])
    for name in ("kubectl", "oc"):
        write_stub(tmp_path / "bin" / name, FAKE_KC)
    return tmp_path


def _run(tree, **env):
    full = {"PATH": system_path(tree / "bin"), "NAMESPACE": "site-ns", "FAKE_KC_LOG": str(tree / "calls.jsonl"),
            **env}
    done = subprocess.run(["sh", str(tree / "scripts" / "airgap" / "replay_rated.sh")], env=full, cwd=tree,
                          capture_output=True, text=True, timeout=60, check=False)
    log = tree / "calls.jsonl"
    return done, [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def test_one_case_goes_from_store_to_agent_and_its_texts_into_a_private_file(tree):
    out = tree / "answers.txt"
    done, calls = _run(tree, CASE="0123456789ab", LIMIT="3", ANSWERS=str(out))
    head = ["-n", "site-ns", "exec"]
    assert sorted(calls) == [
        [*head, "-i", "deploy/rag-agent", "--", "python3", "-m", "rosetta.feedback.replay", "--in", "-",
         "--limit", "3", "--answers"],
        [*head, "rag-feedback-0", "--", "python3", "-m", "rosetta.feedback.exchange", "export", "--db",
         "/data/feedback.sqlite3", "--out", "-", "--with-replay", "--request-id", "0123456789ab"]]
    assert (done.returncode, done.stdout, done.stderr) == (1, "", "the report\n")
    assert out.read_text() == "answers of the cases\n" and out.stat().st_mode & 0o777 == 0o600
    # A run that gave no text leaves no file in the way of the next one.
    done, _ = _run(tree, ANSWERS=str(tree / "none.txt"), NO_CASE="1")
    assert done.returncode == 2 and not (tree / "none.txt").exists()


@pytest.mark.parametrize("env", [
    pytest.param({"CASE": "rag-1; id"}, id="not-a-reference"),
    pytest.param({"LIMIT": "0"}, id="no-limit"),
    pytest.param({"ANSWERS": "screen"}, id="no-terminal"),
    pytest.param({"ANSWERS": "calls-before.txt"}, id="file-exists"),
    pytest.param({"ANSWERS": "repo/sub/answers.txt"}, id="in-a-git-tree"),
])
def test_what_could_leak_a_text_or_is_no_case_is_refused_before_any_cluster_call(tree, env):
    (tree / "calls-before.txt").write_text("kept")
    (tree / "repo" / "sub").mkdir(parents=True)
    (tree / "repo" / ".git").write_text("gitdir: elsewhere")
    done, calls = _run(tree, **env)
    assert (done.returncode, calls) == (2, []) and "nothing was run" in done.stderr
    assert (tree / "calls-before.txt").read_text() == "kept" and not (tree / "repo" / "sub" / "answers.txt").exists()
