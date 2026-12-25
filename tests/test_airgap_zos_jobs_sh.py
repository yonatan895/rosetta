"""scripts/airgap/zos_jobs.sh: the operator's two looks at a test system run in the connector's own pod."""

from __future__ import annotations

import subprocess

import pytest

from tests.helpers_airgap import make_bin_tree, system_path, write_stub


def _run(tree, **env):
    make_bin_tree(tree, ["common.sh", "zos_jobs.sh"])
    for name in ("kubectl", "oc"):
        write_stub(tree / "bin" / name, '#!/bin/sh\nprintf "%s\\n" "$*" >> "$FAKE_KC_LOG"\nexit 1\n')
    log = tree / "calls"
    log.touch()
    done = subprocess.run(["sh", str(tree / "scripts" / "airgap" / "zos_jobs.sh")], cwd=tree, capture_output=True, text=True, timeout=60,
                          env={"PATH": system_path(tree / "bin"), "NAMESPACE": "site-ns", "FAKE_KC_LOG": str(log), **env}, check=False)
    return done.returncode, log.read_text(), done.stderr


@pytest.mark.parametrize("env, ends", [
    ({"CHECK": "jcl", "KIND": "disassemble"}, "jcl disassemble"), ({"CHECK": "jcl", "KIND": "program"}, "jcl program"),
    ({"CHECK": "self-test"}, "self-test")])
def test_a_check_runs_in_the_pod_of_the_named_connector_and_keeps_its_exit_code(tmp_path, env, ends):
    assert _run(tmp_path, CONNECTOR="test", **env)[:2] == (
        1, f"-n site-ns exec deploy/rag-mcp-ftp-test -- python3 -m rosetta.zos_jobs.operate {ends}\n")


@pytest.mark.parametrize("env", [
    {"CHECK": "jcl"}, {"CONNECTOR": "a b", "CHECK": "jcl"}, {"CONNECTOR": "test"}, {"CONNECTOR": "test", "CHECK": "jcl", "KIND": "link"}])
def test_what_names_no_connector_or_check_is_refused_before_any_cluster_call(tmp_path, env):
    code, calls, said = _run(tmp_path, **env)
    assert (code, calls) == (2, "") and "nothing was run" in said
