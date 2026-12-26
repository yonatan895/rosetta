"""scripts/airgap/qdrant_keys.sh: the operator-owned Qdrant key Secret (create, adopt, rotate).

A fake client holds one Secret as JSON, answers the script's read and applies its writes the way
the API server does. The read's own template and the chart's Secret run in the pinned Helm.
"""

from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess

import pytest
import yaml

from tests.helpers_airgap import (
    REPO,
    b64,
    connected_checkout,
    make_bin_tree,
    system_path,
    write_stub,
)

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
if verb == os.environ.get("REFUSED"):
    sys.exit("Forbidden")
if verb == "get" and argv[3] == "secret":
    if secret:
        data, notes = secret["data"], secret["metadata"].get("annotations", {})
        whole = all(data.get(name) for name in ("api-key", "read-only-api-key", "local.yaml"))
        print("whole" if whole else "-", "keep" if notes.get("helm.sh/resource-policy") == "keep" else "-",
              secret["metadata"]["resourceVersion"], end="")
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


def _helm(tree, chart, *args):
    done = subprocess.run([shutil.which("helm"), "template", "qdrant", str(chart), *args],
                          capture_output=True, text=True, check=True, cwd=tree)
    return [doc for doc in yaml.safe_load_all(done.stdout) if doc]


def _serves_both_pod_forms(tree, data):
    """The Secret is the one the vendored chart writes for the same keys. A pod in the chart's form
    reads only local.yaml, and starts without authentication when the Secret does not hold it."""
    writer, reader = (base64.b64decode(data[name]).decode() for name in ("api-key", "read-only-api-key"))
    assert writer != reader and all(re.fullmatch("[A-Za-z0-9]{32}", key) for key in (writer, reader))
    chart, = (REPO / "charts").glob("qdrant-*.tgz")
    docs = _helm(tree, chart, "--set-string", f"apiKey={writer},readOnlyApiKey={reader}")
    assert [doc["data"] for doc in docs if doc["kind"] == "Secret"] == [data]


def test_create_makes_two_random_keys_once_and_never_overwrites(tree):
    first = _run(tree, "create")
    assert first.returncode == 0, first.stderr
    made = _secret(tree)
    _serves_both_pod_forms(tree, made["data"])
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
    """From any Secret, also one another writer left without local.yaml."""
    _existing(tree, **{KEEP: "keep"})
    before = _secret(tree)
    del before["data"]["local.yaml"]
    (tree / "secret.json").write_text(json.dumps(before))
    result = _run(tree, "rotate", "--confirm", SECRET)
    assert result.returncode == 0, result.stderr
    data = _secret(tree)["data"]
    assert not set(data.values()) & set(OLD.values())
    _serves_both_pod_forms(tree, data)
    out = result.stdout
    assert 0 < out.index("no ingest") < out.index("restart statefulset/qdrant") < out.index("restart deploy/rag-agent")


def test_rotate_refuses_another_secret_name_before_any_change(tree):
    _existing(tree, **{KEEP: "keep"})
    result = _run(tree, "rotate", "--confirm", "other")
    assert result.returncode != 0 and "E_QDRANT_KEYS_CONFIRM" in result.stderr
    assert _writes(tree) == []


@pytest.mark.parametrize(("command", "verb"), [(["create"], "create"), (["adopt"], "annotate"), (["rotate", "--confirm", SECRET], "patch")],
                         ids=["create", "adopt", "rotate"])
def test_a_write_that_the_cluster_refuses_is_never_told_as_done(tree, command, verb):
    """Whoever reads "Rotated" throws the old keys away."""
    if command != ["create"]:
        _existing(tree)
    before = _secret(tree)
    result = _run(tree, *command, REFUSED=verb)
    assert result.returncode != 0 and "E_QDRANT_KEYS_WRITE" in result.stderr
    assert (_secret(tree), [line for line in result.stdout.splitlines() if line.startswith("==>")]) == (before, [])


def test_the_read_calls_a_secret_whole_only_with_both_keys_and_local_yaml(tree):
    """The template the client gets, run by the same Go engine: deploy trusts its two words."""
    assert _run(tree, "rotate", "--confirm", SECRET).returncode != 0  # absent: one read, no write
    template = _log(tree).split("go-template=", 1)[1].strip()
    keep = {KEEP: "keep"}
    secrets = [({**OLD}, keep), ({**OLD}, None), ({**OLD}, {KEEP: "delete"}), (None, keep),
               *(({**OLD, name: ""}, keep) for name in OLD),
               *(({key: OLD[key] for key in OLD if key != name}, {"other": "x"}) for name in OLD)]
    (tree / "read/templates").mkdir(parents=True)
    (tree / "read/Chart.yaml").write_text("apiVersion: v2\nname: read\nversion: 0.0.0\n")
    (tree / "read/values.yaml").write_text(json.dumps({"secrets": [
        {**({"data": data} if data else {}), "metadata": {"resourceVersion": "7", **({"annotations": notes} if notes else {})}}
        for data, notes in secrets]}))
    (tree / "read/templates/words.yaml").write_text(
        "words:\n{{- range .Values.secrets }}\n- '{{ with . }}" + template + "{{ end }}'\n{{- end }}\n")
    words, = _helm(tree, tree / "read")
    assert words["words"] == ["whole keep 7", "whole - 7", "whole - 7", *["- keep 7"] * 4, *["- - 7"] * 3]
