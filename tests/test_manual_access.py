"""Who may read which passages (ADR-0037): the proof of a user's groups on every route that reads the index.

No setting makes the limit; `limit` puts it into the running app. That the limit then holds for every stored text is
shown on a real Qdrant in test_integration_sim.py."""

import json
import re
import time

import pytest

from rosetta.agent import app as app_mod
from rosetta.agent.manual_access import NO_MANUALS_LINE, Access
from rosetta.agent.user_groups import HEADER, GroupStatements, UserGroups, statement
from rosetta.retrieve.index_door import Scope
from tests.helpers_agent_local import agent_client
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
