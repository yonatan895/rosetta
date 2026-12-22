"""scripts/airgap/qdrant_keys.sh: the operator-owned Qdrant key Secret (create, adopt, rotate).

A fake client holds one Secret as JSON, answers the script's two reads and applies its writes the
way the API server does. The real templates, Helm and Qdrant are proven on a Kind cluster.
"""

from __future__ import annotations

import base64
import json
import re
import subprocess

import pytest

from tests.helpers_airgap import b64, connected_checkout, make_bin_tree, system_path, write_stub

SECRET = "qdrant-apikey"
OLD = {"api-key": b64("old-writer"), "read-only-api-key": b64("old-reader"), "local.yaml": b64("old-config")}
KEEP = "helm.sh/resource-policy"

CLIENT = r'''#!/usr/bin/env python3
import json, os, pathlib, sys
argv = sys.argv[1:]
with open(os.environ["KC_LOG"], "a") as log:
    log.write(" ".join(argv) + "\n")
path = pathlib.Path(os.environ["SECRET_FILE"])
secret = json.loads(path.read_text()) if path.exists() else None
verb = argv[2]
if verb == "get" and argv[3] == "secret":
    if secret:
        data, notes = secret["data"], secret["metadata"].get("annotations", {})
        print("writer" if data.get("api-key") else "-", "reader" if data.get("read-only-api-key") else "-",
              "keep" if notes.get("helm.sh/resource-policy") == "keep" else "-",
              secret["metadata"]["resourceVersion"], end="")
elif verb == "get":
    print(os.environ.get("STS", ""), end="")
elif verb == "create":
    if secret:
        sys.exit("AlreadyExists")
    new = json.load(sys.stdin)
    new["metadata"]["resourceVersion"] = "1"
    path.write_text(json.dumps(new))
elif verb == "annotate":
    name, value = argv[5].split("=")
    secret["metadata"].setdefault("annotations", {})[name] = value
    path.write_text(json.dumps(secret))
elif verb == "patch":
    new = json.load(sys.stdin)
    if new["metadata"].pop("resourceVersion") != secret["metadata"]["resourceVersion"]:
        sys.exit("Conflict")
    secret["data"] = {k: v for k, v in {**secret["data"], **new["data"]}.items() if v is not None}
    secret["metadata"]["annotations"] = new["metadata"]["annotations"]
    path.write_text(json.dumps(secret))
'''


@pytest.fixture
def tree(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "qdrant_keys.sh"])
    for name in ("kubectl", "oc"):
        write_stub(tmp_path / "bin" / name, CLIENT)
    (tmp_path / "empty.env").write_text("")
    return tmp_path


def _run(tree, *args, **env):
    base = {"PATH": system_path(tree / "bin"), "KC_LOG": str(tree / "kc.log"), "NAMESPACE": "ns",
            "SECRET_FILE": str(tree / "secret.json"), "AIRGAP_ENV": str(tree / "empty.env"), **env}
    connected_checkout(base, explicit=tuple(env))
    result = subprocess.run(["sh", str(tree / "scripts/airgap/qdrant_keys.sh"), *args],
                            capture_output=True, text=True, env=base, cwd=tree, check=False)
    # No command shows a key, encoded or not, and none reaches a command line.
    shown = result.stdout + result.stderr + _log(tree)
    for value in (_secret(tree) or {"data": {}})["data"].values():
        assert value not in shown and base64.b64decode(value).decode() not in shown
    return result


def _log(tree):
    path = tree / "kc.log"
    return path.read_text() if path.exists() else ""


def _writes(tree):
    return [line for line in _log(tree).splitlines() if line.split()[2] != "get"]


def _secret(tree):
    path = tree / "secret.json"
    return json.loads(path.read_text()) if path.exists() else None


def _existing(tree, **notes):
    secret = {"metadata": {"name": SECRET, "resourceVersion": "41", "annotations": notes}, "data": dict(OLD)}
    (tree / "secret.json").write_text(json.dumps(secret))


def test_create_makes_two_random_keys_once_and_never_overwrites(tree):
    first = _run(tree, "create")
    assert first.returncode == 0, first.stderr
    made = _secret(tree)
    keys = [base64.b64decode(made["data"][name]).decode() for name in ("api-key", "read-only-api-key")]
    assert keys[0] != keys[1] and all(re.fullmatch("[A-Za-z0-9]{32}", key) for key in keys)
    assert made["metadata"]["name"] == SECRET and made["metadata"]["annotations"] == {KEEP: "keep"}
    again = _run(tree, "create")
    assert again.returncode != 0 and "E_QDRANT_KEYS_EXIST" in again.stderr
    assert _secret(tree) == made


def test_adopt_keeps_the_chart_secret_and_changes_no_key(tree):
    _existing(tree, **{"meta.helm.sh/release-name": "qdrant"})
    result = _run(tree, "adopt")
    assert result.returncode == 0, result.stderr
    after = _secret(tree)
    assert after["data"] == OLD
    assert after["metadata"]["annotations"] == {"meta.helm.sh/release-name": "qdrant", KEEP: "keep"}


def test_rotate_replaces_both_keys_and_prints_the_restart_order(tree):
    _existing(tree, **{KEEP: "keep"})
    result = _run(tree, "rotate", "--confirm", SECRET, STS="found qdrant-config ")
    assert result.returncode == 0, result.stderr
    data = _secret(tree)["data"]
    assert set(data) == {"api-key", "read-only-api-key"}, "the chart form's copy of the old keys is gone"
    assert not set(data.values()) & set(OLD.values())
    out = result.stdout
    assert 0 < out.index("no ingest") < out.index("restart statefulset/qdrant") < out.index("restart deploy/rag-agent")


@pytest.mark.parametrize(("confirm", "sts", "code"), [
    ("other", "", "E_QDRANT_KEYS_CONFIRM"),
    # The running pods read the chart's local.yaml: the agent would get a key Qdrant does not have.
    (SECRET, f"found  {SECRET} ", "E_QDRANT_KEYS_CHART_OWNED"),
])
def test_rotate_refuses_before_any_change(tree, confirm, sts, code):
    _existing(tree, **{KEEP: "keep"})
    result = _run(tree, "rotate", "--confirm", confirm, STS=sts)
    assert result.returncode != 0 and code in result.stderr
    assert _writes(tree) == []
