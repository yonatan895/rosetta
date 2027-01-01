"""scripts/airgap/retire_legacy.sh + legacy_layout.py: going back to a retained generation.

`--rollback --confirm mainframe_manuals --to <generation>` points the alias, in one atomic call, at a
generation it published; the guards refuse before any cluster or Qdrant call. The stages that migrated
release d53595e's plain collection are retired (docs/adr/0021-retire-flat-collection-migration.md) and
refuse with one fixed message. kubectl's `exec -i deploy/rag-agent` arm runs the real in-pod program
against a fake Qdrant.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import subprocess

import pytest

from tests.helpers_airgap import (
    REPO,
    FakeQdrant,
    connected_checkout,
    copy_repo_files,
    gap_release_anchor,
    gap_release_key,
    make_bin_tree,
    record_gap_promotion,
    release_anchor,
    release_identity,
    system_path,
    write_client_stub,
    write_signed_manifest,
)

L, LC = "mainframe_manuals", "mainframe_manuals__completions"
K, KC = "mainframe_manuals_d53595e_keep", "mainframe_manuals_d53595e_keep__completions"
GEN_A, GEN_B = "mainframe_manuals__genA", "mainframe_manuals__genB"
GEN_X = "mainframe_manuals__genX"  # never created

KUBECTL = r"""#!/bin/sh
printf '%s\n' "$*" >> "$KC_LOG"
case "$*" in
  *'get statefulset/'*)
    [ "${STS_FAIL:-}" != 1 ] || { echo 'dial tcp: i/o timeout' >&2; exit 1; }
    case "$*" in *jsonpath*) printf '%s' "${STS_REPLICAS:-1}" ;; *) [ "${STS_ABSENT:-}" = 1 ] || echo statefulset.apps/qdrant ;; esac ;;
  *'get secret '*'-apikey '*)
    printf '%s' "${WRITER_KEY_B64:-}" ;;
  *'get deployment/rag-agent '*)
    [ "${RUNNING_FAIL:-}" != 1 ] || { echo 'dial tcp: i/o timeout' >&2; exit 1; }
    printf '%s' "${RUNNING:-}" ;;
  *'exec -i deploy/rag-agent -- python3 -c '*)
    [ "${EXEC_FAIL:-}" != 1 ] || { echo 'error: unable to upgrade connection: container not found' >&2; exit 1; }
    while [ "$1" != "--" ]; do shift; done; shift
    exec env QDRANT_URL="$FAKE_QDRANT_URL" QDRANT_API_KEY="$FAKE_READ_KEY" "$@" ;;
esac
exit 0
"""

# The fixed remedy every flat-collection refusal ends with (common.sh FLAT_MIGRATION).
FLAT_MIGRATION = ("This release cannot migrate it: the last release with the flat-collection migration "
                  "(airgap:retire-legacy --stage copy, then --stage retire) is 5bdf0ece; run it from that "
                  "release's workspace by its runbook, then upgrade from there "
                  "(docs/install_and_ops.md#upgrade-from-a-legacy-flat-collection-issue-1070).")


def _points(n, *, size=4, prefix=""):
    return [{"id": i, "vector": {"dense": [0.25 * (i % 4)] * size,
                                 "bm25": {"indices": [i % 7], "values": [0.5]}},
             "payload": {"doc_id": f"{prefix}doc-{i % 3}"}} for i in range(1, n + 1)]


def _legacy_site(qdrant: FakeQdrant, n: int = 600) -> None:
    """The d53595e layout: L, LC with its manifest and completion markers."""
    from rosetta.ingest.representation import manifest_point_id

    qdrant.add_collection(L, _points(n), schema={"doc_id": {"data_type": "keyword"}})
    markers = [{"id": 900 + i, "vector": {"dense": [0.0] * 4}, "payload": {"doc_id": f"doc-{i}"}}
               for i in range(3)]
    manifest = {"id": manifest_point_id(LC), "vector": {"dense": [1.0, 0.0, 0.0, 0.0]},
                "payload": {"record_type": "representation-manifest", "state": "committed",
                            "target_collection": LC, "manifest_digest": "m1"}}
    qdrant.add_collection(LC, [*markers, manifest])


@pytest.fixture
def qdrant():
    fake = FakeQdrant()
    yield fake
    fake.close()


@pytest.fixture(scope="module")
def layout():
    """The in-pod program as a module: it stands alone, because the old agent cannot import this release."""
    spec = importlib.util.spec_from_file_location("legacy_layout", REPO / "scripts/airgap/legacy_layout.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def tree(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "retire_legacy.sh", "legacy_layout.py"])
    for name in ("kubectl", "oc", "helm"):
        write_client_stub(tmp_path / "bin" / name, KUBECTL)
    return tmp_path


def _run(tree, qdrant, *args, **env):
    base = {
        "PATH": system_path(tree / 'bin'),
        "KC_LOG": str(tree / "kc.log"),
        "AIRGAP_ENV": str(tree / "empty.env"),
        "NAMESPACE": "ns",
        "FAKE_QDRANT_URL": qdrant.url,
        "FAKE_READ_KEY": FakeQdrant.READ_KEY,
        "WRITER_KEY_B64": base64.b64encode(FakeQdrant.WRITE_KEY.encode()).decode(),
    }
    (tree / "empty.env").write_text("")
    base.update(env)
    connected_checkout(base, explicit=tuple(env))
    base = {key: value for key, value in base.items() if value is not None}
    script = tree / "scripts" / "airgap" / "retire_legacy.sh"
    return subprocess.run(["sh", str(script), *args], capture_output=True, text=True,
                          env=base, cwd=tree, check=False)


_BACK = ("--rollback", "--confirm", L, "--to")


def _go_back(tree, qdrant, *extra, to=GEN_A, **env):
    return _run(tree, qdrant, *_BACK, to, *extra, **env)


def _log(tree):
    path = tree / "kc.log"
    return path.read_text() if path.exists() else ""


def _assert_no_secret(tree, result):
    for text in (result.stdout, result.stderr, _log(tree)):
        assert FakeQdrant.WRITE_KEY not in text
        assert FakeQdrant.READ_KEY not in text
        assert base64.b64encode(FakeQdrant.WRITE_KEY.encode()).decode() not in text


HELD = "mainframe_manuals__genC"


def _two_generations(qdrant):
    """Two generations published under L, each with its publication record, manifest and immutable
    build aliases (an upgrade across an extraction-rules change: A, then B, live), and a third, C,
    built and sealed but never switched to (a held build): its record and manifest, no build aliases."""
    from rosetta.ingest.build import build_aliases
    from rosetta.ingest.publish import publication_metadata_point_id
    from rosetta.ingest.representation import manifest_point_id

    for gen, rules, build_id, published in (
            (GEN_A, "a" * 16, "0a6e5c6e-0000-4000-8000-00000000000a", True),
            (GEN_B, "b" * 16, "0a6e5c6e-0000-4000-8000-00000000000b", True),
            (HELD, "b" * 16, "0a6e5c6e-0000-4000-8000-00000000000c", False)):
        control = gen + "__completions"
        qdrant.add_collection(gen, _points(5))
        qdrant.add_collection(control, [
            {"id": publication_metadata_point_id(control), "vector": {"dense": [0.0] * 4},
             "payload": {"record_type": "publication-metadata", "build_schema": 3, "build_id": build_id,
                         "logical_alias": L, "data_collection": gen}},
            {"id": manifest_point_id(control), "vector": {"dense": [0.0] * 4},
             "payload": {"record_type": "representation-manifest", "state": "committed",
                         "manifest": {"extraction_rules": rules}}}])
        if published:
            data, controls = build_aliases(L, build_id)
            qdrant.aliases[data], qdrant.aliases[controls] = gen, control
    qdrant.aliases[L] = GEN_B


# --- arguments ----------------------------------------------------------------


@pytest.mark.parametrize(("args", "needle"), [
    pytest.param(("--confirm", L, "--to", GEN_A), "E_RETIRE_ARGS: usage: ", id="no-mode"),
    pytest.param(("--rollback", "--to", GEN_A), "E_RETIRE_CONFIRM: ", id="no-confirm"),
    pytest.param(("--rollback", "--to", GEN_A, "--confirm"), "E_RETIRE_ARGS: --confirm needs a value", id="value-missing"),
    pytest.param(("--rollback", "--confirm", "other", "--to", GEN_A), "E_RETIRE_CONFIRM: ", id="confirm-other"),
    pytest.param((*_BACK, GEN_A, "--qdrant-url", "http://qdrant:6333"), "E_RETIRE_ARGS: --qdrant-url must be a loopback",
                 id="non-loopback-url"),
    pytest.param((*_BACK, GEN_A, "--qdrant-url", "http://127.0.0.1.example.invalid:6333"),
                 "E_RETIRE_ARGS: --qdrant-url must be a loopback", id="begins-like-loopback"),
    pytest.param((*_BACK, GEN_A, "--qdrant-url", "http://localhost:1@example.invalid:6333"),
                 "E_RETIRE_ARGS: --qdrant-url must be a loopback", id="loopback-before-an-at-sign"),
    pytest.param(("--rollback", *_BACK, GEN_A), "E_RETIRE_ARGS: give --rollback once", id="rollback-twice"),
    pytest.param((*_BACK, GEN_A, "--force"), "unknown argument", id="unknown-argument"),
    pytest.param((*_BACK, "bad name"), "E_RETIRE_ARGS: --to names a physical collection", id="no-collection-name"),
])
def test_without_the_rollback_mode_and_confirmation_nothing_is_called(tree, qdrant, args, needle):
    result = _run(tree, qdrant, *args)
    assert result.returncode == 1
    assert needle in result.stderr
    assert _log(tree) == "" and qdrant.ops == []


def test_a_retired_operator_key_refuses_before_any_call(tree, qdrant):
    """A d53595e-era key (NAMESPACE's old alias) is refused, not ignored."""
    _two_generations(qdrant)
    result = _go_back(tree, qdrant, OPENSHIFT_NAMESPACE="site-ns")
    assert result.returncode != 0
    assert "OPENSHIFT_NAMESPACE" in result.stderr
    assert "site-ns" not in result.stdout + result.stderr
    assert _log(tree) == "" and qdrant.ops == []


# --- the retired flat-collection stages -----------------------------------------


@pytest.mark.parametrize("retired", [("--stage", "copy"), ("--space-verified",), ("--no-keep-ok",)],
                         ids=["stage", "space-verified", "no-keep-ok"])
def test_the_retired_stages_refuse_naming_the_last_release_that_has_them(tree, qdrant, retired):
    """--stage, --space-verified and --no-keep-ok share one refusing arm (ADR-0021): fixed text,
    before any cluster or Qdrant call, on a site that still holds the plain collection."""
    _legacy_site(qdrant)
    result = _go_back(tree, qdrant, *retired)
    assert result.returncode == 1
    assert result.stderr == (
        "FAIL: E_LEGACY_RETIRED: --stage, --space-verified and --no-keep-ok migrated the plain collection "
        "mainframe_manuals of release d53595e; they are retired (ADR-0021). Nothing was changed. "
        + FLAT_MIGRATION + "\n")
    assert _log(tree) == "" and qdrant.ops == []


def test_a_rollback_without_a_generation_refuses_naming_the_last_release_that_has_it(tree, qdrant):
    """Plain --rollback went to the kept d53595e copy; it is retired with the stages."""
    qdrant.add_collection(K, _points(3))
    qdrant.add_collection(KC, [])
    _two_generations(qdrant)
    result = _run(tree, qdrant, "--rollback", "--confirm", L)
    assert result.returncode == 1
    assert result.stderr == (
        "FAIL: E_LEGACY_RETIRED: --rollback without --to pointed the alias at the kept copy of release "
        "d53595e's plain collection and is retired (ADR-0021); going back to a generation takes --to "
        "<physical>. Nothing was changed. " + FLAT_MIGRATION + "\n")
    assert _log(tree) == "" and qdrant.ops == []
    assert qdrant.aliases[L] == GEN_B


@pytest.mark.parametrize(("seed", "env", "needle"), [
    (False, {"STS_ABSENT": "1"}, "E_RETIRE_NO_QDRANT"),
    (True, {"WRITER_KEY_B64": ""}, "E_RETIRE_NO_WRITER_KEY"),
    (True, {"LOCK_HELD": "airgap:ingest|ann|elsewhere|7|2026-01-02T03:04:05Z"}, "E_CHANGE_RUNNING: airgap:ingest holds namespace ns"),
], ids=["no-qdrant-release", "no-writer-key", "another-change-runs"])
def test_prerequisites_refuse_before_any_write(tree, qdrant, seed, env, needle):
    if seed:
        _two_generations(qdrant)
    result = _go_back(tree, qdrant, **env)
    assert result.returncode != 0
    assert needle in result.stderr
    assert [op for op in qdrant.ops if op.split(":")[0] in FakeQdrant.WRITE_OPS] == []


def test_dry_run_reads_and_writes_nothing(tree, qdrant):
    """Nor does it need a verified release: anybody may look."""
    _two_generations(qdrant)
    result = _go_back(tree, qdrant, AIRGAP_DRYRUN="1", **_RELEASE)
    assert result.returncode == 0, result.stderr
    assert "[dryrun]" in result.stdout
    assert _log(tree) == "" and qdrant.ops == []


# --- going back ---------------------------------------------------------------------


def test_rollback_without_an_agent_pod_runs_through_a_port_forward(tree, qdrant):
    """With no running agent the rollback runs on the bastion against the port-forwarded
    Service, writer key on stdin only, never via exec."""
    _two_generations(qdrant)
    refused = _go_back(tree, qdrant, EXEC_FAIL="1")
    assert refused.returncode != 0
    assert "port-forward svc/qdrant 16333:6333" in refused.stderr
    assert "--qdrant-url http://127.0.0.1:16333" in refused.stderr
    assert qdrant.aliases[L] == GEN_B
    (tree / "kc.log").unlink()
    result = _go_back(tree, qdrant, "--qdrant-url", qdrant.url, EXEC_FAIL="1")
    assert result.returncode == 0, result.stderr
    assert "Notice: no packed MANIFEST — checkout not release-verified" in result.stderr  # the connected opt-out
    assert qdrant.aliases[L] == GEN_A
    assert "exec" not in _log(tree)
    _assert_no_secret(tree, result)


def test_going_back_re_points_the_alias_at_a_retained_generation_atomically(tree, qdrant):
    """From a verified signed release, as at a site. A second run finds the alias there already."""
    _two_generations(qdrant)
    _git_release(tree)
    before = {name: dict(c["points"]) for name, c in qdrant.collections.items()}
    signed = {"SNEAKERNET_TRUSTED_PUB": str(release_anchor()), **_RELEASE}
    qdrant.faults["aliases_get"] = 1
    broken = _go_back(tree, qdrant, **signed)
    assert broken.returncode == 1 and "Next:" not in broken.stdout
    assert "rollback stopped on a Qdrant read or write failure; re-run the same command" in broken.stderr
    result = _go_back(tree, qdrant, **signed)
    assert result.returncode == 0, result.stderr
    assert "not release-verified" not in result.stderr
    assert qdrant.aliases[L] == GEN_A
    assert ("STATE re-pointed: alias mainframe_manuals -> mainframe_manuals__genA "
            "(was mainframe_manuals__genB, kept)") in result.stdout
    assert "airgap:deploy from the workspace of the release that built mainframe_manuals__genA" in result.stdout
    assert {name: dict(c["points"]) for name, c in qdrant.collections.items()} == before
    assert qdrant.ops.count("aliases_update") == 1
    again = _go_back(tree, qdrant, **signed)
    assert again.returncode == 0 and "already" in again.stdout
    assert qdrant.ops.count("aliases_update") == 1
    _assert_no_secret(tree, result)


_BUILD_A = f"{L}__build_0a6e5c6e-0000-4000-8000-00000000000a"


def _record(qdrant) -> dict:
    """The publication record of generation A."""
    return next(point["payload"] for point in qdrant.collections[GEN_A + "__completions"]["points"].values()
                if point["payload"]["record_type"] == "publication-metadata")


class _Stuck(dict):
    """Aliases whose change is acknowledged and not made."""
    pop = __setitem__ = lambda *_: None


@pytest.mark.parametrize(("target", "change", "refusal"), [
    pytest.param(GEN_X, None, "TARGET: {} is not a generation published under mainframe_manuals; nothing changed", id="absent"),
    pytest.param(K, None, "TARGET: {} is not a generation published under mainframe_manuals; nothing changed",
                 id="not-published-under-the-alias"),
    pytest.param(L, None, "TARGET: {} is an alias, not a generation; nothing changed", id="the-alias-itself"),
    pytest.param(GEN_A, lambda q: q.aliases.update({_BUILD_A: GEN_B}),
                 "TARGET: the build aliases of {} name another collection; nothing changed", id="build-aliases-name-another"),
    pytest.param(GEN_A, lambda q: q.aliases.update({_BUILD_A + "__completions": GEN_B + "__completions"}),
                 "TARGET: the build aliases of {} name another collection; nothing changed", id="control-alias-names-another"),
    pytest.param(GEN_A, lambda q: _record(q).update(logical_alias="other"),
                 "TARGET: {} is not a generation published under mainframe_manuals; nothing changed", id="published-under-another"),
    pytest.param(GEN_A, lambda q: _record(q).update(data_collection=GEN_B),
                 "TARGET: {} is not a generation published under mainframe_manuals; nothing changed", id="record-of-another"),
    pytest.param(GEN_A, lambda q: _record(q).pop("build_id"), "TARGET: {} has no build identity; nothing changed", id="no-build-id"),
    pytest.param(GEN_A, lambda q: q.add_collection(q.aliases.pop(L) and L, _points(3)),
                 "NO_ALIAS: mainframe_manuals is not an alias; nothing changed", id="no-alias-but-a-collection"),
    pytest.param(GEN_A, lambda q: setattr(q, "aliases", _Stuck(q.aliases)),
                 "NOT_CONVERGED: alias mainframe_manuals does not point at {}", id="acknowledged-but-not-moved"),
])
def test_going_back_refuses_anything_but_a_generation_of_the_alias(layout, qdrant, monkeypatch, capsys, target, change, refusal):
    """Asked of the in-pod program; the next test has a refusal of it through the whole script."""
    _two_generations(qdrant)
    qdrant.add_collection(K, _points(3))
    qdrant.add_collection(KC, [])
    if change:
        change(qdrant)
    aliases = dict(qdrant.aliases)
    monkeypatch.setenv("QDRANT_URL", qdrant.url)
    asked = refusal.startswith("NOT_CONVERGED")
    if L not in aliases:  # The layout of the first release, which no deploy goes on over.
        assert layout.main(["check", "--collection", L], FakeQdrant.READ_KEY) == 0 and capsys.readouterr().out == "LAYOUT flat_legacy\n"
    assert layout.main(["rollback", "--collection", L, "--to", target], FakeQdrant.WRITE_KEY) == 4
    code = "E_ROLLBACK_" if asked else "E_REPOINT_"
    assert capsys.readouterr().err == f"FAIL: {code}{refusal.format(target)}\n"
    assert qdrant.aliases == aliases and ("aliases_update" in qdrant.ops) == asked


def test_going_back_refuses_a_generation_that_was_never_published(tree, qdrant):
    """A held or interrupted build carries its publication record but was never switched to (no
    immutable build aliases): the re-point refuses it before any write and names the short step."""
    _two_generations(qdrant)
    before = {name: dict(c["points"]) for name, c in qdrant.collections.items()}
    result = _go_back(tree, qdrant, to=HELD)
    assert result.returncode == 1
    assert (f"E_REPOINT_NOT_PUBLISHED: {HELD} was built but never switched to (a held or interrupted "
            "build): going back takes a generation that served. Nothing changed. To switch to it, run the "
            "ingest of the release that built it again without INGEST_HOLD_BEFORE_SWITCH") in result.stderr
    assert "FAIL: rollback refused (see the FAIL line above)" in result.stderr
    assert qdrant.aliases[L] == GEN_B
    assert "aliases_update" not in qdrant.ops
    assert {name: dict(c["points"]) for name, c in qdrant.collections.items()} == before
    # The generation that served before still takes the re-point.
    back = _go_back(tree, qdrant)
    assert back.returncode == 0, back.stderr
    assert qdrant.aliases[L] == GEN_A


@pytest.mark.parametrize(("release", "name"), [("rag-qdrant", "rag-qdrant"), ("vectors", "vectors-qdrant")])
def test_qdrant_resource_names_follow_the_chart_fullname(tree, qdrant, release, name):
    """The vendored chart names its StatefulSet, Service and Secret after the release alone when it
    contains "qdrant", else `<release>-qdrant`; the rollback reads exactly those."""
    _two_generations(qdrant)
    rollback = _go_back(tree, qdrant, QDRANT_RELEASE=release, STS_REPLICAS="3", EXEC_FAIL="1")
    log = _log(tree)
    assert f"get statefulset/{name} " in log and f"get secret {name}-apikey " in log
    assert f"port-forward svc/{name} " in rollback.stderr


# --- the in-pod program's own contracts --------------------------------------


def test_in_pod_ids_match_the_package_derivations(layout):
    """The program repeats three derivations of the package, pinned here to their owners."""
    from rosetta.ingest.build import build_aliases
    from rosetta.ingest.publish import publication_metadata_point_id
    from rosetta.ingest.representation import manifest_point_id

    for name in (LC, KC, "mainframe_manuals__gen1__completions"):
        assert layout.manifest_point_id(name) == manifest_point_id(name)
        assert layout.publication_point_id(name) == publication_metadata_point_id(name)
    for build_id in ("0a6e5c6e-0000-4000-8000-00000000000a", "7f3c2b9e-1d4a-4c8b-9e0f-123456789abc"):
        assert layout.build_alias_names(L, build_id) == build_aliases(L, build_id)


# --- the verified-release guard (ADR-0009 §1) ----------------------------------
# common.sh owns it and test_airgap_validate_sh.py each of its refusals. Here: this script asks it first.

_RELEASE = {"AIRGAP_UNVERIFIED_CHECKOUT": None, "CI_REHEARSAL": None}


def _git_release(tree):
    """Commit the fixture tree and pack a signed MANIFEST naming the commit: a verified signed release."""
    for args in (("init", "-q", "-b", "main"), ("add", "."),
                 ("-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "release")):
        subprocess.run(["git", *args], cwd=tree, check=True, capture_output=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tree, text=True).strip()
    write_signed_manifest(tree / "dist", f"sha: {head}\n")
    return head


def test_an_unverified_clone_is_refused_before_any_cluster_or_qdrant_call(tree, qdrant):
    _two_generations(qdrant)
    result = _go_back(tree, qdrant, SNEAKERNET_TRUSTED_PUB=str(release_anchor()), **_RELEASE)
    assert result.returncode == 1
    assert "FAIL: checkout is not a verified signed release (no packed MANIFEST)" in result.stderr
    assert result.stderr.count("FAIL:") == 1
    assert _log(tree) == "" and qdrant.ops == []


# --- a gap bundle runs only in a declared stage --------------------------


def test_a_recorded_gap_promotion_runs_the_next_retire_legacy_without_the_export(tree, qdrant):
    """A gap bundle is a rehearsal or a promotion: with neither declared, this script would act on whatever
    NAMESPACE resolves to. A declared stage that is no promotion records nothing, so the next undeclared run
    is refused before any call, through the port-forward too; a promotion recorded in untracked
    dist/gap-promotion.txt keeps the checkout guard passing."""
    _two_generations(qdrant)
    head = _git_release(tree)
    write_signed_manifest(tree / "dist", f"sha: {head}\n", origin="gap", key=gap_release_key())
    anchors = {"SNEAKERNET_TRUSTED_PUB": str(release_anchor()), "SNEAKERNET_GAP_TRUSTED_PUB": str(gap_release_anchor()),
               **_RELEASE}
    identity = release_identity(tree / "dist")
    declared = _go_back(tree, qdrant, GAP_PROMOTE_IDENTITY=identity, **anchors)
    assert declared.returncode == 0, declared.stderr
    assert not (tree / "dist" / "gap-promotion.txt").exists()
    ops, calls = list(qdrant.ops), _log(tree)
    refused = _go_back(tree, qdrant, "--qdrant-url", qdrant.url, to=GEN_B, **anchors)
    assert refused.returncode == 1
    assert "this checkout is a gap release (origin: gap)" in refused.stderr
    assert (qdrant.ops, _log(tree)) == (ops, calls), "Qdrant or the cluster was contacted before the guard"
    record_gap_promotion(tree, identity, "ns", "")
    nxt = _go_back(tree, qdrant, to=GEN_B, **anchors)
    assert nxt.returncode == 0, nxt.stderr
    assert "(recorded at promotion in dist/gap-promotion.txt)" in nxt.stdout
    assert qdrant.aliases[L] == GEN_B


def test_who_may_read_which_manuals_is_asked_before_the_way_back(tree, qdrant):
    """What opens there is counted on a real Qdrant in test_integration_sim.py; here, that the script hands the site's file on."""
    copy_repo_files(tree, "src/rosetta/manual_access_file.py", "src/rosetta/site_map.py")
    (tree / "manual-access.yaml").write_text("everything: [team-a]\n")
    _two_generations(qdrant)
    forgotten = _go_back(tree, qdrant)
    assert forgotten.returncode == 1 and "MANUAL_ACCESS_FILE is not set" in forgotten.stderr and qdrant.ops == []
    for more in ((), ("--documents-open-ok",)):
        _go_back(tree, qdrant, *more, MANUAL_ACCESS_FILE="manual-access.yaml")
        assert _log(tree).splitlines()[-1].endswith(" ".join(('--access {"everything":["team-a"]}', *more)))


def test_a_limit_that_runs_is_never_forgotten_on_the_way_back(tree, qdrant):
    """The settings have lost the key, and no file with the usual name lies beside them: only the running agent
    still knows of the limit. Without the limit, or with the word before the command, the way back is the ordinary one."""
    limited = json.dumps({"items": [{"kind": "Deployment", "spec": {"template": {"spec": {"containers": [
        {"name": "agent", "env": [{"name": "MANUAL_ACCESS", "value": "{}"}]}]}}}}]}, indent=4)
    (tree / "manual-access-site.yaml").write_text("everything: [team-a]\n")
    (tree / "said.env").write_text("MANUAL_ACCESS_OFF_CONFIRMED=true\n")
    _two_generations(qdrant)
    lost = "E_MANUAL_ACCESS_OFF: the running agent limits who may read which manuals"
    for more, env, refusal in (
            ((), {"RUNNING": limited}, lost),
            (("--documents-open-ok",), {"RUNNING": limited}, lost),
            (("--qdrant-url", qdrant.url), {"RUNNING": limited}, lost),
            ((), {"RUNNING": limited, "AIRGAP_ENV": str(tree / "said.env")}, lost),
            ((), {"RUNNING_FAIL": "1"}, "E_MANUAL_ACCESS_UNREADABLE: ")):
        refused = _go_back(tree, qdrant, *more, **env)
        assert refused.returncode == 1 and refusal in refused.stderr, (more, env, refused.stderr)
        assert qdrant.aliases[L] == GEN_B and qdrant.ops == [] and "i/o timeout" not in refused.stderr
    for to, env in ((GEN_A, {"RUNNING": limited.replace("MANUAL_ACCESS", "GOALS_URL")}), (GEN_B, {}),
                    (GEN_A, {"RUNNING": limited, "MANUAL_ACCESS_OFF_CONFIRMED": "true"})):
        back = _go_back(tree, qdrant, to=to, **env)
        assert back.returncode == 0 and qdrant.aliases[L] == to, back.stderr
