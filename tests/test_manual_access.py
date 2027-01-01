"""Who may read which passages (ADR-0037): the proof of a user's groups on every route that reads the index.

`limit` puts one into the running app. That the limit of a site's file then holds for every stored text is shown on a real
Qdrant in test_integration_sim.py."""

import json
import random
import re
import subprocess
import time

import pytest

from rosetta.agent import app as app_mod
from rosetta.agent.manual_access import NO_MANUALS_LINE, Access
from rosetta.agent.user_groups import HEADER, GroupStatements, UserGroups, statement
from rosetta.config import TOOL_GROUPS_PATTERN, Settings
from rosetta.ingest.access_labels import _LABEL
from rosetta.manual_access_file import LABEL, main
from rosetta.retrieve.index_door import Scope
from tests.helpers_agent_local import agent_client
from tests.helpers_airgap import copy_repo_files, make_bin_tree, system_path, write_stub
from tests.helpers_openwebui import docs_pipe

KEY = "statement_key_0123456789abcdef0123456789"
TOKEN = "goals-token_0123456789abcdef0123456789"
ACCESS = Access(everything=frozenset({"All"}), labels={
    "everyone": frozenset({"Operators", "Storage"}), "storage": frozenset({"Storage"})})
CHAT = {"messages": [{"role": "user", "content": "What does IEA500I mean?"}]}
# One request to each route that reads the index. A route in neither table fails the walk.
READS = {
    ("POST", "/v1/search"): {"query": "IEA500I"},
    ("POST", "/v1/answer"): {"query": "IEA500I"},
    ("POST", "/v1/where-used"): {"name": "IEFBR14"},
    ("POST", "/v1/chat"): CHAT,
    ("POST", "/v1/chat/completions"): CHAT,
    ("POST", "/v1/site-draft"): {"question": "x"},
    ("GET", "/v1/evidence/{reference}"): None,
    ("GET", "/v1/sources"): None,
}
READS_NOTHING = {("POST", "/v1/feedback"), *(("GET", path) for path in (
    "/healthz", "/livez", "/metrics", "/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"))}


# Every cause of docs/agent.md#user-groups.
CAUSES = ("not_configured", "absent", "malformed", "signature", "clock", "late", "used", "store_full", "lookup_failed",
          "ambiguous_name", "too_long")


class Untouched:
    """In the place of Qdrant and the model: a refused request reaches neither."""

    def __getattr__(self, name):
        raise AssertionError(f"{name} was called")


class Checked:
    """`GroupStatements` that found this in every request."""

    def __init__(self, found):
        self.of = lambda *_args, **_kwargs: found


@pytest.fixture
def limit(monkeypatch, servable_representation_gate):
    with agent_client(monkeypatch) as client:
        # The routes that only a key adds, too.
        made = [add() for name, add in vars(app_mod).copy().items() if re.fullmatch(r"_add_\w+_route", name)]
        monkeypatch.setattr(app_mod, "manual_access", ACCESS)
        yield client
        for route in made:
            app_mod._remove_route(route)


def _ask(client, method, path, body, **more):
    return client.request(method, path.replace("{reference}", "ep1.AAAA"), **({} if body is None else {"json": body}), **more)


def test_groups_that_were_not_proven_end_a_request_on_every_route_that_reads_the_index(limit, monkeypatch, caplog):
    served = {(method, route.path) for route in app_mod.app.routes for method in route.methods - {"HEAD"}}
    assert served == READS.keys() | READS_NOTHING
    monkeypatch.setattr(app_mod, "llm", Untouched())
    monkeypatch.setattr(app_mod.door, "_client", Untouched())
    for cause in CAUSES:
        monkeypatch.setattr(app_mod, "group_statements", Checked(UserGroups(cause=cause)))
        for (method, path), body in READS.items():
            caplog.clear()
            answer = _ask(limit, method, path, body)
            assert (answer.status_code, answer.json()) == (403, {
                "code": "rights_unproven", "message": docs_pipe.ERROR_MESSAGES["rights_unproven"]}), (cause, path)
            assert re.search(rf'"manual_access".*"{cause}"', caplog.text), (cause, path)


def test_a_proven_user_without_a_label_is_told_so_and_neither_qdrant_nor_the_model_is_asked(limit, monkeypatch):
    monkeypatch.setattr(app_mod, "llm", Untouched())
    monkeypatch.setattr(app_mod, "group_statements", Checked(UserGroups(frozenset({"Somebody"}))))
    asked = []
    for name in ("query_points", "query_batch_points", "scroll", "count", "retrieve"):
        monkeypatch.setattr(app_mod.door._client, name, lambda *_args, name=name, **_kwargs: asked.append(name), raising=False)
    answers = {path: _ask(limit, "POST", path, READS["POST", path]) for path in ("/v1/search", "/v1/answer", "/v1/chat", "/v1/chat/completions")}
    assert {answer.status_code for answer in answers.values()} == {200} and answers.pop("/v1/search").json()["hits"] == []
    for answer in answers.values():
        assert NO_MANUALS_LINE in answer.text and "No manual excerpts carry IEA500I in the manuals you can read." in answer.text
    assert asked == []


def test_a_statement_serves_one_request_with_its_arguments(limit, monkeypatch):
    monkeypatch.setattr(app_mod, "group_statements", GroupStatements(KEY))

    def signed(target, body=b"", nonce="1"):
        return {docs_pipe.GROUPS_HEADER: docs_pipe.group_statement(
            KEY.encode(), {"groups": ["All"]}, target, "", body, now=time.time(), nonce=nonce)}

    one = signed("/v1/sources?limit=5")
    assert limit.get("/v1/sources?limit=6", headers=one).status_code == 403
    assert limit.get("/v1/sources?limit=5", headers=one).status_code != 403
    assert limit.get("/v1/sources?limit=5", headers=one).status_code == 403  # used
    assert limit.get("/v1/sources", headers=signed("/v1/sources?")).status_code != 403
    body = b'{"query": "IEA500I"}'
    sent = {"content-type": "application/json", **signed("/v1/search", body)}
    assert limit.post("/v1/search", content=body + b" ", headers=sent).status_code == 403
    assert limit.post("/v1/search", content=body, headers=sent).status_code != 403


def test_the_token_of_the_worker_of_goals_proves_groups_for_its_search_and_for_no_other_route(limit, monkeypatch):
    monkeypatch.setattr(app_mod, "group_statements", GroupStatements(KEY))
    monkeypatch.setattr(app_mod, "goal_statements", GroupStatements(TOKEN))
    answers = {}
    for (method, path), body in READS.items():
        content = b"" if body is None else json.dumps(body).encode()
        target = path.replace("{reference}", "ep1.AAAA") + ("?" if method == "GET" else "")
        for key in (TOKEN, KEY):
            answers[path, key] = limit.request(method, target.rstrip("?"), content=content, headers={
                "content-type": "application/json", HEADER.decode(): statement(key.encode(), ["All"], target, content)})
    refused = {(path, key) for (path, key), answer in answers.items() if answer.json().get("code") == "rights_unproven"}
    assert refused == {(path, TOKEN) for _, path in READS if path != "/v1/search"}


@pytest.mark.parametrize(("groups", "limited", "labels"), [
    (set(), True, set()),
    ({"Somebody"}, True, set()),
    ({"Operators"}, True, {"everyone"}),
    ({"Operators", "Storage"}, True, {"everyone", "storage"}),
    ({"Storage", "All"}, True, None),
])
def test_a_proven_user_reads_the_labels_of_all_their_groups(groups, limited, labels):
    scope = ACCESS.scope(UserGroups(frozenset(groups)))
    assert (scope.limited, scope.labels) == (limited, labels)


@pytest.mark.parametrize(("scope", "labels"), [
    (Scope(limited=True, labels=None), {"everyone"}),
    (Scope(limited=True, labels=frozenset({"everyone", "storage"})), {"everyone"}),
    (Scope(limited=True, labels=frozenset({"storage"})), set()),
], ids=["who-sees-everything", "one-of-two", "nothing-shared"])
def test_what_others_read_after_the_user_holds_only_labels_of_every_group(scope, labels):
    shared = ACCESS.shared(scope)
    assert (shared.limited, shared.labels) == (True, labels)


def _a_file(rnd):
    """What a site writes, as plain data."""
    names = [f"CORP\\{word}-{rnd.randrange(99)}" for word in ("rosetta", "nights", "team b", "צוות", "Ops&Co", "x#1")]
    def groups():
        return rnd.sample(names, rnd.randint(1, 4))
    return {"everything": groups(), "labels": {f"{rnd.choice('abc9')}-{n}{'x' * rnd.randrange(29)}": groups() for n in range(rnd.randrange(4))}}


def _written(rows):
    def one(name):
        return name if name.startswith('"') else "'" + name.replace("'", "''") + "'"
    def listed(names):
        return f"[{', '.join(map(one, names))}]" if isinstance(names, list) else one(names)
    return "".join(f"{key}: {listed(held)}\n" if key != "labels" else "labels:\n" * bool(held) + "".join(
        f"  {label}: {listed(names)}\n" for label, names in held.items()) for key, held in rows)


def _broken(rnd, held):
    """Each fault once, at a place drawn by chance."""
    rows = list(held.items())
    place = rnd.choice(["everything", *held["labels"]])
    def with_groups(names):
        return [(key, names if key == place else value if key != "labels" else {
            label: names if label == place else groups for label, groups in value.items()}) for key, value in rows]
    label = next(iter(held["labels"]))
    yield "no everything", rows[1:]
    yield "a key it does not know", [*rows, ("everyone", ["Anybody"])]
    yield "a key twice", [*rows, rows[0]]
    yield "no group", with_groups([])
    yield "a group that is no list", with_groups("CORP\\one")
    yield "a group twice", with_groups(["CORP\\one", "CORP\\two", "CORP\\one"])
    yield "a label that the ingest refuses", [rows[0], ("labels", {**held["labels"], rnd.choice([f"{label}_", f"{label}A", "-a", "a" * 33]): ["CORP\\one"]})]
    for name in (" CORP", "CORP ", "CO,RP", "CO$RP", "'CORP", '"CORP\\rosetta"', '"CORP\\x1bosetta"', "C" * 121, ""):
        yield f"the name {name!r}", with_groups(["CORP\\one", name])


def test_the_sites_file_counts_as_written_and_with_any_fault_not_at_all(tmp_path, capsys):
    """Generated files through the command of the bastion, then the agent's own settings. The oracle is the plain data."""
    rnd, path, faults = random.Random(37), tmp_path / "manual-access.yaml", set()
    assert LABEL.pattern == _LABEL.pattern
    for _ in range(12):
        held = _a_file(rnd)
        path.write_text(_written(held.items()), encoding="utf-8")
        assert main([str(path)]) == 0
        access = Access.of(Settings(manual_access=capsys.readouterr().out).manual_access)
        assert (access.everything, access.labels) == (set(held["everything"]), {label: set(groups) for label, groups in held["labels"].items()})
        assert all(re.match(TOOL_GROUPS_PATTERN, name) for name in access.everything)
        for fault, rows in _broken(rnd, held) if held["labels"] else ():
            path.write_text(_written(rows), encoding="utf-8")
            assert main([str(path)]) == 1, fault
            out, err = capsys.readouterr()
            assert out == "" and err.startswith("FAIL: MANUAL_ACCESS_FILE: ") and "CORP" not in err, fault
            faults.add(fault)
    assert len(faults) == 16
    with pytest.raises(ValueError, match="MANUAL_ACCESS is not the list the deployment renders"):
        Settings(manual_access='{"labels": {}}')


def test_an_agent_with_a_limit_does_not_start_without_the_key_that_proves_groups(monkeypatch, servable_representation_gate):
    monkeypatch.setenv("MANUAL_ACCESS", '{"everything": ["All"]}')
    with pytest.raises(RuntimeError, match="MANUAL_ACCESS needs GROUP_STATEMENT_KEY"), agent_client(monkeypatch):
        pass


def test_the_operators_table_says_who_reads_each_label_and_what_does_not_fit(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "manual_access.sh", "manual_access_table.py", "legacy_layout.py"])
    copy_repo_files(tmp_path, "src/rosetta/manual_access_file.py", "src/rosetta/site_map.py")
    (tmp_path / "airgap.env").write_text("MANUAL_ACCESS_FILE=manual-access.yaml\n")
    (tmp_path / "manual-access.yaml").write_text("everything: [All]\nlabels: {open: [All, Nights], old: [Nights], twice: [Twins]}\n")
    write_stub(tmp_path / "bin" / "kubectl", """#!/bin/sh
case "$*" in *' --label=shut'*) echo 'DOCUMENTS ["A1", "B2"]' ;; *legacy*|*' labels '*) echo "$LABELS"; exit "$ENDS" ;; *webui.db*) echo "$GROUPS" ;; esac
""")
    def run(*args, labels='LABELS {"open": 7, "shut": 2, "twice": 1, "": 3}', ends="0", groups='GROUPS ["All", "Twins", "Twins"]'):
        return subprocess.run(["sh", str(tmp_path / "scripts/airgap/manual_access.sh"), *args], capture_output=True, text=True, check=False, cwd=tmp_path, env={
            "PATH": system_path(tmp_path / "bin"), "AIRGAP_ENV": str(tmp_path / "airgap.env"), "NAMESPACE": "ns", "KC": "kubectl",
            "LABELS": labels, "ENDS": ends, "GROUPS": groups})
    assert run().stdout.splitlines() == [
        "==> Who may read the manuals: every document for 'All'; else by label:",
        "    old: 0 documents, 'Nights'; NOTE: no document has this label",
        "    open: 7 documents, 'All', 'Nights'",
        "    shut: 2 documents, nobody else: the file does not name this label",
        "    twice: 1 documents, 'Twins'",
        "    NOTE: 3 documents have passages without a label, which nobody can read",
        "    NOTE: Open WebUI has no group 'Nights', so nobody is in it: an admin creates it under exactly this name",
        "    NOTE: Open WebUI has 2 groups 'Twins': none of their members gets an answer until one is left"]
    assert run("shut").stdout.splitlines() == ["A1", "B2", "2 documents"]
    unread = run(labels="error: container not found", ends="1", groups="")
    assert unread.returncode == 0 and unread.stdout.count("could not be read") == 2 and "open: ? documents" in unread.stdout
    old = run(labels="FAIL: E_MANUAL_ACCESS_OLD_INDEX: x", ends="4")
    assert (old.returncode, old.stdout, old.stderr) == (1, "", "FAIL: E_MANUAL_ACCESS_OLD_INDEX: x\n")
