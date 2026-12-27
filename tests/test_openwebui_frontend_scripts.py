"""Open WebUI chart helper scripts: Pipe installer, retention purge and Team tool grants.

All ship in the chart ConfigMap and run under the Open WebUI image's interpreter, so they
are loaded from the chart files; synthetic content only.
"""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import re
import signal
import sqlite3
import ssl
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

FILES = Path(__file__).resolve().parent.parent / "charts" / "rosetta" / "files" / "openwebui"
KEY = "sk-synthetic-admin-key"
PIPE = 'class Pipe:\n    """Synthetic docs Pipe."""\n'
PIPE_SHA = hashlib.sha256(PIPE.encode()).hexdigest()


def _load(name):
    spec = importlib.util.spec_from_file_location(f"owui_{name}", FILES / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


provision = _load("provision_pipe")
purge = _load("purge_chats")
ca_trust = _load("ca_trust")
tool_grants = _load("tool_grants")
wait_answers = _load("wait_answers")


@pytest.fixture(autouse=True)
def _the_handler_of_a_script_ends_with_its_test():
    """purge_chats.main() handles SIGTERM as long as its container lives; here the process has other tests to run."""
    before = signal.getsignal(signal.SIGTERM)
    yield
    signal.signal(signal.SIGTERM, before)


# ------------------------------------------------------------ Pipe installer

def _cert(tmp_path, name):
    key, crt = tmp_path / f"{name}.key", tmp_path / f"{name}.crt"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", f"/CN={name}", "-keyout", str(key), "-out", str(crt)],
                   check=True, capture_output=True)
    return key, crt


USER_KEY = "sk-synthetic-user-key"
# What an API key may call (ADR-0007), as the chart sets it: Open WebUI answers 403 to any other path.
KEY_ENDPOINTS, KEY_ENDPOINTS_WITH_A_MENU = (found.split(",") for found in re.findall(
    r"name: API_KEYS_ALLOWED_ENDPOINTS\n\s+value: (\S+)", (
        FILES.parents[1] / "templates" / "openwebui-deployment.yaml").read_text(encoding="utf-8")))


class FakeOpenWebUI:
    """Functions API of v0.13.4 as the installer uses it: an unknown key is 401, a non-admin key
    401 on admin routes but 200 on GET /api/v1/functions/, and an absent Function 401 NOT_FOUND
    on GET /id/{id} and POST /id/{id}/toggle, not 404. Listings carry no content."""

    def __init__(self):
        self.functions: dict[str, dict] = {}
        self.requests: list[tuple[str, str, str | None]] = []
        self.mangle_content = False
        self.status_override: int | None = None
        self.absent_status = 401
        self.functions_disabled = False  # ENABLE_FUNCTIONS=false: both listings are []
        self.beyond_the_key: list[str] = []  # calls that the chart's limit on API keys refuses
        self.endpoints = KEY_ENDPOINTS
        self.rows: dict[str, dict] = {}  # model rows; the form's grants count at creation alone
        self.fail_at = ""  # the end of a path whose write fails

    def grant(self, row, *groups):
        self.rows.setdefault(row, {"id": row, "name": row, "params": {}, "meta": {"description": None}})["access_grants"] = [
            {"id": f"g{n}", "principal_type": "group", "principal_id": group, "permission": "read"} for n, group in enumerate(groups)]

    def groups(self, row):
        return [grant["principal_id"] for grant in self.rows[row]["access_grants"]]


def _server(state, key_file, cert_file):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _reply(self, status, body):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _handle(self, method):
            auth = self.headers.get("Authorization")
            state.requests.append((method, self.path, auth))
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else None
            if not any(self.path == at or self.path.startswith(f"{at}/") for at in state.endpoints):
                state.beyond_the_key.append(f"{method} {self.path}")
                return self._reply(403, {"detail": "UPSTREAM-SECRET-TEXT"})
            if state.status_override:
                return self._reply(state.status_override, {"detail": "UPSTREAM-SECRET-TEXT"})
            if auth not in (f"Bearer {KEY}", f"Bearer {USER_KEY}"):
                return self._reply(401, {"detail": "UPSTREAM-SECRET-TEXT"})
            listing = [] if state.functions_disabled else [
                {k: v for k, v in fn.items() if k != "content"} for fn in state.functions.values()]
            if method == "GET" and self.path == "/api/v1/functions/":
                return self._reply(200, listing)
            if auth != f"Bearer {KEY}":
                return self._reply(401, {"detail": "UPSTREAM-SECRET-TEXT"})
            if state.fail_at and self.path.endswith(state.fail_at):
                return self._reply(500, {"detail": "UPSTREAM-SECRET-TEXT"})
            if method == "GET" and self.path == "/api/v1/models/base":
                return self._reply(200, list(state.rows.values()))
            if self.path == "/api/v1/models/create":
                if body["id"] in state.rows:
                    return self._reply(401, {"detail": "id taken"})
                state.rows[body["id"]] = {**body, "meta": {"description": None, **body["meta"]}}
                return self._reply(200, state.rows[body["id"]])
            if self.path == "/api/v1/models/model/update":
                state.rows[body["id"]].update(name=body["name"], meta=body["meta"], params=body["params"])
                return self._reply(200, state.rows[body["id"]])
            if self.path == "/api/v1/models/model/access/update":
                state.rows[body["id"]]["access_grants"] = body["access_grants"]
                return self._reply(200, state.rows[body["id"]])
            prefix = "/api/v1/functions/id/"
            if method == "GET" and self.path == "/api/v1/functions/list":
                return self._reply(200, listing)
            if method == "GET" and self.path.startswith(prefix):
                fn = state.functions.get(self.path[len(prefix):])
                return self._reply(200, fn) if fn else self._reply(state.absent_status,
                                                                    {"detail": "not found"})
            if method == "POST" and self.path == "/api/v1/functions/create":
                if body["id"] in state.functions:
                    return self._reply(400, {"detail": "id taken"})
                content = body["content"] + ("#x" if state.mangle_content else "")
                # Open WebUI sets the type from the module's class (utils/plugin.py).
                ftype = "action" if "class Action" in body["content"] else "pipe"
                state.functions[body["id"]] = {"id": body["id"], "name": body["name"],
                                               "type": ftype, "content": content,
                                               "is_active": False, "is_global": False}
                return self._reply(200, state.functions[body["id"]])
            if method == "POST" and self.path.startswith(prefix):
                fid, _, action = self.path[len(prefix):].partition("/")
                fn = state.functions.get(fid)
                if fn is None:
                    return self._reply(401 if action == "toggle" else 400, {"detail": "not found"})
                if action == "update":
                    fn["content"] = body["content"]
                elif action == "toggle":
                    fn["is_active"] = not fn["is_active"]
                elif action == "toggle/global":
                    fn["is_global"] = not fn.get("is_global", False)
                return self._reply(200, fn)
            if method == "DELETE" and self.path.startswith(prefix) and self.path.endswith("/delete"):
                fid = self.path[len(prefix):-len("/delete")]
                return self._reply(200, state.functions.pop(fid, None) is not None)
            return self._reply(404, {"detail": "no route"})

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

        def do_DELETE(self):
            self._handle("DELETE")

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_file, key_file)
    httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    return httpd


@pytest.fixture
def owui(tmp_path):
    key_file, cert_file = _cert(tmp_path, "rag-openwebui")
    state = FakeOpenWebUI()
    httpd = _server(state, key_file, cert_file)
    pinned = provision.leaf_der(cert_file.read_text())
    client = provision.Client(KEY, pinned, host="127.0.0.1", port=httpd.server_address[1])
    yield state, client, tmp_path
    httpd.shutdown()
    httpd.server_close()
    assert state.beyond_the_key == []  # whatever a test does, the installer stays inside its key's limit


def _writes(state):
    return [(m, p) for m, p, _ in state.requests if m == "POST"]


@pytest.mark.parametrize("absent_status", [401, 404], ids=["v0.13.4-401", "404"])
def test_installer_first_install_creates_when_the_function_is_absent(owui, absent_status):
    """The absent Function's 401 means create it, never a refused key."""
    state, client, _ = owui
    state.absent_status = absent_status
    lines = provision.provision(client, PIPE, PIPE_SHA)
    assert lines == [f"docs Pipe installed: Function mainframe_rag_docs active, sha256 {PIPE_SHA}"]
    assert _writes(state) == [("POST", "/api/v1/functions/create"),
                              ("POST", "/api/v1/functions/id/mainframe_rag_docs/toggle")]
    stored = state.functions["mainframe_rag_docs"]
    assert hashlib.sha256(stored["content"].encode()).hexdigest() == PIPE_SHA
    assert stored["is_active"] is True and stored["name"] == "Rosetta"
    assert {auth for _, _, auth in state.requests} == {f"Bearer {KEY}"}
    # The stored content is read back after the create and before activation.
    order = [(m, p) for m, p, _ in state.requests]
    create = order.index(("POST", "/api/v1/functions/create"))
    toggle = order.index(("POST", "/api/v1/functions/id/mainframe_rag_docs/toggle"))
    assert ("GET", "/api/v1/functions/id/mainframe_rag_docs") in order[create + 1:toggle]


@pytest.mark.parametrize("key", ["sk-synthetic-unknown-key", USER_KEY], ids=["unknown", "non-admin"])
def test_installer_refuses_a_bad_key_without_creating(owui, key):
    state, client, _ = owui
    bad = provision.Client(key, client._pinned, host="127.0.0.1", port=client._port)
    with pytest.raises(provision.ProvisionError, match=r"refused the admin API key \(HTTP 401\)"):
        provision.provision(bad, PIPE, PIPE_SHA)
    assert _writes(state) == []
    assert state.functions == {}


def test_installer_fails_closed_when_the_listing_cannot_show_the_function(owui):
    """With Functions disabled the listing is always empty and the only-one guard blind: fail after
    the write; a re-run's create of an existing id is HTTP 400."""
    state, client, _ = owui
    state.functions_disabled = True
    with pytest.raises(provision.ProvisionError, match="missing from the listing after the write"):
        provision.provision(client, PIPE, PIPE_SHA)
    with pytest.raises(provision.ProvisionError, match=r"cannot write Function .* \(HTTP 400\)"):
        provision.provision(client, PIPE, PIPE_SHA)


def test_installer_refuses_when_any_other_function_exists(owui):
    """Every Function can read the user's tokens: the Docs Pipe is the only one."""
    state, client, _ = owui
    state.functions["community_x"] = {"id": "community_x", "name": "X", "content": "c", "is_active": True}
    with pytest.raises(provision.ProvisionError, match="a Function other than the repository docs Pipe"):
        provision.provision(client, PIPE, PIPE_SHA)
    assert _writes(state) == []


def test_installer_repeat_run_converges_without_writes(owui):
    state, client, _ = owui
    provision.provision(client, PIPE, PIPE_SHA)
    state.requests.clear()
    lines = provision.provision(client, PIPE, PIPE_SHA)
    assert lines[0].startswith("docs Pipe unchanged:")
    assert _writes(state) == []
    # A deactivated Function is switched back on, never toggled off.
    state.functions["mainframe_rag_docs"]["is_active"] = False
    provision.provision(client, PIPE, PIPE_SHA)
    assert state.functions["mainframe_rag_docs"]["is_active"] is True
    provision.provision(client, PIPE, PIPE_SHA)
    assert state.functions["mainframe_rag_docs"]["is_active"] is True


def test_installer_updates_drifted_stored_content(owui):
    state, client, _ = owui
    provision.provision(client, PIPE, PIPE_SHA)
    state.functions["mainframe_rag_docs"]["content"] = "class Pipe: pass  # edited in the admin UI\n"
    state.requests.clear()
    lines = provision.provision(client, PIPE, PIPE_SHA)
    # Only an update has names of an earlier release to change; a first install and a repeat say nothing.
    assert lines[0].startswith("docs Pipe updated:") and lines[1:] == [provision.PICKER_NOTICE]
    assert _writes(state) == [("POST", "/api/v1/functions/id/mainframe_rag_docs/update")]
    assert state.functions["mainframe_rag_docs"]["content"] == PIPE


def test_installer_refuses_a_mounted_pipe_that_is_not_the_repository_file(owui):
    state, client, _ = owui
    with pytest.raises(provision.ProvisionError, match="does not match the repository file"):
        provision.provision(client, PIPE + "# tampered\n", PIPE_SHA)
    assert state.requests == []


def test_installer_refuses_when_the_stored_content_differs_after_the_write(owui):
    state, client, _ = owui
    state.mangle_content = True
    with pytest.raises(provision.ProvisionError, match="does not match the repository Pipe"):
        provision.provision(client, PIPE, PIPE_SHA)


def test_installer_never_sends_the_key_to_another_certificate(owui, tmp_path):
    state, client, _ = owui
    _, other = _cert(tmp_path, "impostor")
    wrong = provision.Client(KEY, provision.leaf_der(other.read_text()), host="127.0.0.1",
                             port=client._port)
    with pytest.raises(provision.ProvisionError, match="admin key was not sent"):
        provision.provision(wrong, PIPE, PIPE_SHA)
    assert state.requests == []


@pytest.mark.parametrize("status", [401, 403, 500])
def test_installer_errors_are_fixed_text_without_response_bodies(owui, status, capsys,
                                                                  monkeypatch):
    state, client, tmp_path = owui
    state.status_override = status
    (tmp_path / "docs_pipe.py").write_text(PIPE, encoding="utf-8")
    monkeypatch.setattr(provision, "MOUNT", tmp_path)
    monkeypatch.setattr(provision, "CERT", tmp_path / "rag-openwebui.crt")
    monkeypatch.setattr(provision, "PORT", client._port)
    monkeypatch.setattr("sys.stdin", io.StringIO(KEY + "\n"))
    assert provision.main([PIPE_SHA]) == 1
    err = capsys.readouterr().err
    assert err.startswith("FAIL: docs Pipe provisioning refused:") and f"HTTP {status}" in err
    assert "UPSTREAM-SECRET-TEXT" not in err and KEY not in err


def test_installer_main_reads_the_key_from_stdin_only(owui, capsys, monkeypatch):
    _state, client, tmp_path = owui
    (tmp_path / "docs_pipe.py").write_text(PIPE, encoding="utf-8")
    monkeypatch.setattr(provision, "MOUNT", tmp_path)
    monkeypatch.setattr(provision, "CERT", tmp_path / "rag-openwebui.crt")
    monkeypatch.setattr(provision, "PORT", client._port)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert provision.main([PIPE_SHA]) == 1
    assert "no admin API key on stdin" in capsys.readouterr().err
    assert provision.main(["not-a-sha"]) == 1
    monkeypatch.setattr("sys.stdin", io.StringIO(KEY + "\n"))
    assert provision.main([PIPE_SHA]) == 0
    out = capsys.readouterr().out
    assert out == f"docs Pipe installed: Function mainframe_rag_docs active, sha256 {PIPE_SHA}\n"
    assert KEY not in out and PIPE not in out
    # With a menu, after an update: the rows are written, so nobody need rename one by hand.
    _state.functions["mainframe_rag_docs"]["content"], _state.endpoints = "old", KEY_ENDPOINTS_WITH_A_MENU
    _state.grant(OLD, "readers")
    monkeypatch.setenv("RAG_MENU", json.dumps(MENU))
    monkeypatch.setattr("sys.stdin", io.StringIO(KEY + "\n"))
    assert provision.main([PIPE_SHA]) == 0
    assert capsys.readouterr().out == (f"docs Pipe updated: Function mainframe_rag_docs active, sha256 {PIPE_SHA}\n"
                                       "model menu: 2 entries (2 written, 0 unchanged)\n")


# ------------------------------------------------- the rows of the menu

MENU = [{"id": "alpha", "name": "Rosetta – Alpha", "images": True}, {"id": "beta", "name": "Rosetta – Beta", "images": False}]
ALPHA, BETA, OLD = (f"mainframe_rag_docs.{entry}" for entry in ("model.alpha", "model.beta", "standard"))


@pytest.fixture
def menu(owui):
    state, client, _ = owui
    state.endpoints = KEY_ENDPOINTS_WITH_A_MENU

    def deploy(entries=MENU):
        state.requests.clear()
        lines = provision.provision_menu(client, entries)
        return lines, [path.removeprefix("/api/v1/models/") for _, path in _writes(state)]
    return state, deploy


def test_the_menus_rows_have_the_name_the_images_and_the_readers_of_medium(menu):
    state, deploy = menu
    state.grant(OLD, "readers", "builders")
    assert deploy() == (["model menu: 2 entries (2 written, 0 unchanged)"], ["create", "create"])
    assert {row: (state.rows[row]["name"], state.rows[row]["meta"]["hidden"], state.rows[row]["meta"]["capabilities"],
                  state.groups(row)) for row in (ALPHA, BETA)} == {
        ALPHA: ("Rosetta – Alpha", False, {"vision": True}, ["builders", "readers"]),
        BETA: ("Rosetta – Beta", False, {"vision": False}, ["builders", "readers"])}
    assert deploy() == (["model menu: 2 entries (0 written, 2 unchanged)"], [])
    # A new label; Medium's readers change; an admin has given Beta its own, and hidden it.
    state.grant(OLD, "readers")
    state.grant(BETA, "builders")
    state.rows[BETA]["meta"] |= {"hidden": True, "description": "ours"}
    renamed = [{**MENU[0], "name": "Rosetta – A"}, MENU[1]]
    assert deploy(renamed)[1] == ["model/access/update", "model/update"] and deploy(renamed)[1] == []
    assert (state.rows[ALPHA]["name"], state.groups(ALPHA), state.groups(BETA)) == ("Rosetta – A", ["readers"], ["builders"])
    assert (state.rows[BETA]["meta"]["hidden"], state.rows[BETA]["meta"]["description"]) == (True, "ours")
    # A model that leaves the menu keeps its row for its return, and without a menu nothing is asked.
    assert deploy(MENU[:1])[1] == ["model/update"] and BETA in state.rows
    assert deploy([]) == ([], []) and state.requests == []


def test_a_stop_between_two_writes_of_a_row_is_made_good_by_the_next_run(menu):
    state, deploy = menu
    state.grant(OLD, "readers")
    deploy()
    state.grant(OLD, "builders")
    state.fail_at = "/model/update"
    with pytest.raises(provision.ProvisionError, match=r"^cannot write a model row of the menu \(HTTP 500\)$"):
        deploy()
    state.fail_at = ""
    deploy()
    state.grant(OLD, "others")
    deploy()
    assert (state.groups(ALPHA), state.groups(BETA)) == (["others"], ["others"])


def test_a_menu_that_nobody_may_use_is_said(menu):
    assert menu[1]()[0] == ["model menu: 2 entries (2 written, 0 unchanged)", provision.NOBODY]


# ------------------------------------------------- rating Action

ACTION_FILE = FILES / "rating_action.py"
ACTION = ACTION_FILE.read_text(encoding="utf-8")
ACTION_ID = "mainframe_rag_rating"


def test_installer_pins_the_repository_rating_action_by_hash():
    """deploy.sh passes only the Pipe's hash: the Action's hash is an installer constant."""
    assert hashlib.sha256(ACTION_FILE.read_bytes()).hexdigest() == provision.ACTION_SHA256
    assert provision.ACTION_ID == ACTION_ID


def test_repository_functions_survive_open_webuis_import_rewrite():
    """Open WebUI v0.13.4 rewrites `from utils|apps|main|config` in a Function's text before
    storing it, so the stored hash would never match."""
    for name in ("docs_pipe.py", "rating_action.py"):
        text = (FILES / name).read_text(encoding="utf-8")
        assert not [w for w in ("from utils", "from apps", "from main", "from config") if w in text]


def test_installer_installs_the_rating_action_active_and_global(owui):
    """A Function-backed model shows only global (or model-attached) Actions, and a non-admin
    is refused an Action the model does not surface."""
    state, client, _ = owui
    lines = provision.provision(client, PIPE, PIPE_SHA, ACTION)
    sha = provision.ACTION_SHA256
    assert lines == [
        f"docs Pipe installed: Function mainframe_rag_docs active, sha256 {PIPE_SHA}",
        f"rating Action installed: Function {ACTION_ID} active and global, sha256 {sha}",
    ]
    stored = state.functions[ACTION_ID]
    assert hashlib.sha256(stored["content"].encode()).hexdigest() == sha
    assert (stored["type"], stored["is_active"], stored["is_global"]) == ("action", True, True)
    assert state.functions["mainframe_rag_docs"].get("is_global", False) is False
    state.requests.clear()
    lines = provision.provision(client, PIPE, PIPE_SHA, ACTION)
    assert lines[1].startswith("rating Action unchanged:") and _writes(state) == []
    # Switched off or made non-global in the admin UI: converged back, never toggled away.
    stored["is_active"] = stored["is_global"] = False
    provision.provision(client, PIPE, PIPE_SHA, ACTION)
    provision.provision(client, PIPE, PIPE_SHA, ACTION)
    assert (stored["is_active"], stored["is_global"]) == (True, True)


def test_installer_updates_a_drifted_rating_action(owui):
    state, client, _ = owui
    provision.provision(client, PIPE, PIPE_SHA, ACTION)
    state.functions[ACTION_ID]["content"] = "class Action: pass  # edited in the admin UI\n"
    state.requests.clear()
    lines = provision.provision(client, PIPE, PIPE_SHA, ACTION)
    assert lines[1].startswith("rating Action updated:")
    assert _writes(state) == [("POST", f"/api/v1/functions/id/{ACTION_ID}/update")]
    assert state.functions[ACTION_ID]["content"] == ACTION


def test_installer_refuses_a_mounted_action_that_is_not_the_repository_file(owui):
    state, client, _ = owui
    with pytest.raises(provision.ProvisionError,
                       match="mounted rating Action does not match the repository file"):
        provision.provision(client, PIPE, PIPE_SHA, ACTION + "# tampered\n")
    assert state.requests == []


def test_installer_refuses_a_stored_action_that_differs_after_the_write(owui):
    state, client, _ = owui
    provision.provision(client, PIPE, PIPE_SHA)
    state.mangle_content = True
    with pytest.raises(provision.ProvisionError, match="does not match the repository Action"):
        provision.provision(client, PIPE, PIPE_SHA, ACTION)


@pytest.mark.parametrize("fid,ftype", [("mainframe_rag_docs", "action"), (ACTION_ID, "pipe")])
def test_installer_refuses_a_repository_id_holding_the_wrong_kind(owui, fid, ftype):
    state, client, _ = owui
    state.functions[fid] = {"id": fid, "name": "X", "type": ftype, "content": "c",
                            "is_active": True, "is_global": False}
    with pytest.raises(provision.ProvisionError, match=f"Function {fid} is not a"):
        provision.provision(client, PIPE, PIPE_SHA, ACTION)
    assert _writes(state) == []


def test_installer_removes_the_rating_action_when_ratings_are_off(owui):
    state, client, _ = owui
    provision.provision(client, PIPE, PIPE_SHA, ACTION)
    state.requests.clear()
    lines = provision.provision(client, PIPE, PIPE_SHA)
    assert lines == [f"docs Pipe unchanged: Function mainframe_rag_docs active, sha256 {PIPE_SHA}",
                     f"rating Action removed: Function {ACTION_ID} (ratings are off)"]
    assert [(m, p) for m, p, _ in state.requests if m != "GET"] == [
        ("DELETE", f"/api/v1/functions/id/{ACTION_ID}/delete")]
    assert set(state.functions) == {"mainframe_rag_docs"}
    state.requests.clear()
    assert provision.provision(client, PIPE, PIPE_SHA) == [
        f"docs Pipe unchanged: Function mainframe_rag_docs active, sha256 {PIPE_SHA}"]
    assert [m for m, _, _ in state.requests if m != "GET"] == []


def test_installer_reinstalls_the_rating_action_after_ratings_return(owui):
    state, client, _ = owui
    provision.provision(client, PIPE, PIPE_SHA, ACTION)
    provision.provision(client, PIPE, PIPE_SHA)
    assert ACTION_ID not in state.functions
    lines = provision.provision(client, PIPE, PIPE_SHA, ACTION)
    assert lines[1].startswith("rating Action installed:")
    stored = state.functions[ACTION_ID]
    assert (stored["type"], stored["is_active"], stored["is_global"]) == ("action", True, True)
    state.requests.clear()
    provision.provision(client, PIPE, PIPE_SHA, ACTION)
    assert _writes(state) == []


def test_installer_still_refuses_any_function_outside_the_repository_set(owui):
    state, client, _ = owui
    state.functions["community_x"] = {"id": "community_x", "name": "X", "type": "action",
                                      "content": "c", "is_active": True, "is_global": True}
    with pytest.raises(provision.ProvisionError, match="a Function other than the repository docs Pipe"):
        provision.provision(client, PIPE, PIPE_SHA, ACTION)
    assert _writes(state) == [] and "community_x" in state.functions


def test_installer_main_installs_the_action_only_when_it_is_mounted(owui, capsys, monkeypatch):
    state, client, tmp_path = owui
    (tmp_path / "docs_pipe.py").write_text(PIPE, encoding="utf-8")
    monkeypatch.setattr(provision, "MOUNT", tmp_path)
    monkeypatch.setattr(provision, "CERT", tmp_path / "rag-openwebui.crt")
    monkeypatch.setattr(provision, "PORT", client._port)
    monkeypatch.setattr("sys.stdin", io.StringIO(KEY + "\n"))
    assert provision.main([PIPE_SHA]) == 0
    assert ACTION_ID not in state.functions
    (tmp_path / "rating_action.py").write_text(ACTION, encoding="utf-8")
    monkeypatch.setattr("sys.stdin", io.StringIO(KEY + "\n"))
    assert provision.main([PIPE_SHA]) == 0
    assert state.functions[ACTION_ID]["is_global"] is True
    out = capsys.readouterr().out
    assert "rating Action installed" in out and KEY not in out and ACTION not in out


# ------------------------------------------------------------ IdP CA trust step

def _ca(tmp_path, name):
    _key, crt = _cert(tmp_path, name)
    return crt.read_text()


def _drop_line(pem):
    """Copy-paste corruption that is still valid base64: only loading the certificate can tell."""
    lines = pem.splitlines(keepends=True)
    body = [i for i, line in enumerate(lines) if len(line.strip()) == 64]
    assert len(body) > 3
    del lines[body[len(body) // 2]]
    return "".join(lines)


@pytest.fixture
def trust_env(tmp_path):
    public = [tmp_path / "system.pem", tmp_path / "certifi.pem"]
    public[0].write_text(_ca(tmp_path, "public-one"))
    public[1].write_text(_ca(tmp_path, "public-two"))
    return public, tmp_path / "idp-ca.crt", tmp_path / "ca-bundle.crt"


def test_ca_trust_adds_every_idp_certificate_to_the_public_stores(trust_env, tmp_path, capsys):
    public, idp, out = trust_env
    bundle = _ca(tmp_path, "idp-root") + _ca(tmp_path, "idp-issuing")
    idp.write_text(bundle)
    assert ca_trust.build(idp, public, out) == 2
    combined = out.read_text()
    # Public stores first and unchanged, then the IdP CA; every certificate loads.
    assert combined.startswith(public[0].read_text().strip()) and public[1].read_text().strip() in combined
    context = ssl.create_default_context(cafile=str(out))
    subjects = {dict(x[0] for x in c["subject"])["commonName"] for c in context.get_ca_certs()}
    assert subjects == {"public-one", "public-two", "idp-root", "idp-issuing"}


@pytest.mark.parametrize("case", ["dropped-line", "private-key", "cert-plus-key", "garbage", "empty",
                                  "blank", "trailing-text", "not-base64", "base64-not-a-cert", "binary"])
def test_ca_trust_refuses_anything_but_loadable_certificates(trust_env, tmp_path, capsys, monkeypatch,
                                                              case):
    """Stopping the init step (pod not Ready) beats a Ready pod whose every sign-in fails."""
    public, idp, out = trust_env
    good = _ca(tmp_path, "idp-root")
    key = (tmp_path / "idp-root.key").read_text()
    content = {
        "dropped-line": _drop_line(good), "private-key": key, "cert-plus-key": good + key,
        "garbage": "not a certificate\n", "empty": "", "blank": " \n\n",
        "trailing-text": good + "trailing junk\n",
        "not-base64": "-----BEGIN CERTIFICATE-----\n%%%\n-----END CERTIFICATE-----\n",
        "base64-not-a-cert": "-----BEGIN CERTIFICATE-----\nQUJDREVGR0g=\n-----END CERTIFICATE-----\n",
    }
    if case == "binary":
        idp.write_bytes(b"\x30\x82\xff\xfe" * 16)
    else:
        idp.write_text(content[case])
    monkeypatch.setattr(ca_trust, "IDP", idp)
    monkeypatch.setattr(ca_trust, "OUT", out)
    monkeypatch.setattr(ca_trust, "public_stores", lambda: public)
    assert ca_trust.main() == 1
    captured = capsys.readouterr()
    assert captured.err == ca_trust.REFUSAL + "\n" and captured.out == ""
    assert not out.exists()
    for secret in ("PRIVATE KEY", "junk", key.splitlines()[1], good.splitlines()[1]):
        assert secret not in captured.err


def test_ca_trust_main_reports_counts_only(trust_env, tmp_path, capsys, monkeypatch):
    public, idp, out = trust_env
    idp.write_text(_ca(tmp_path, "idp-root"))
    monkeypatch.setattr(ca_trust, "IDP", idp)
    monkeypatch.setattr(ca_trust, "OUT", out)
    monkeypatch.setattr(ca_trust, "public_stores", lambda: public)
    assert ca_trust.main() == 0
    assert capsys.readouterr().out == "ca-trust: 1 IdP certificate(s) added to the public trust stores\n"
    # An unreadable public store is a fixed failure too (the image changed).
    monkeypatch.setattr(ca_trust, "public_stores", lambda: [tmp_path / "missing.pem"])
    out.unlink()
    assert ca_trust.main() == 1 and not out.exists()


# The ca-trust script and the role mapping it relies on also run inside the
# pinned Open WebUI image in tests/openwebui_image_contracts.py (a dedicated CI job).


# ------------------------------------------------------------ retention purge

NOW = 1_800_000_000
DAY = 86400
CANARY_OLD = "CANARY-OLD-CHAT-TEXT"


def _db(tmp_path, *, chat_columns="id TEXT PRIMARY KEY, user_id TEXT, title TEXT, chat TEXT, "
                                  "created_at INTEGER, updated_at INTEGER, share_id TEXT"):
    data = tmp_path / "data"
    (data / "uploads").mkdir(parents=True)
    db = data / "webui.db"
    conn = sqlite3.connect(db, isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute(f"CREATE TABLE chat ({chat_columns})")
    conn.execute("CREATE TABLE chat_message (id TEXT PRIMARY KEY, chat_id TEXT, content TEXT)")
    conn.execute("CREATE TABLE file (id TEXT PRIMARY KEY, user_id TEXT, path TEXT, "
                 "updated_at INTEGER)")
    conn.execute("CREATE TABLE chat_file (chat_id TEXT, file_id TEXT)")
    return data, db, conn


def _seed(conn, data):
    old, new = NOW - 31 * DAY, NOW - 29 * DAY
    rows = [
        ("old-1", "u1", f"title {CANARY_OLD}", json.dumps({"m": CANARY_OLD}), old, old, "s-old"),
        ("old-2", "u2", "t", "{}", old, old, None),
        ("new-1", "u1", "keep", json.dumps({"m": "KEEP-TEXT"}), new, new, "s-new"),
        # Shared snapshots: owned by "shared-<chat id>".
        ("s-old", "shared-old-1", "snap", json.dumps({"m": CANARY_OLD}), new, new, None),
        ("s-new", "shared-new-1", "snap", "{}", new, new, None),
        ("s-stale", "shared-gone", "snap", "{}", old, old, None),
    ]
    conn.executemany("INSERT INTO chat VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    conn.executemany("INSERT INTO chat_message VALUES (?, ?, ?)", [
        ("m1", "old-1", CANARY_OLD), ("m2", "old-2", "x"), ("m3", "new-1", "KEEP-TEXT")])
    inside = data / "uploads" / "old.txt"
    inside.write_text(CANARY_OLD)
    outside = data.parent / "outside.txt"
    outside.write_text("not ours")
    conn.executemany("INSERT INTO file VALUES (?, ?, ?, ?)", [
        ("f-old", "u1", str(inside), old), ("f-out", "u1", str(outside), old),
        ("f-new", "u1", str(data / "uploads" / "new.txt"), new)])
    conn.executemany("INSERT INTO chat_file VALUES (?, ?)", [("new-1", "f-old"), ("new-1", "f-new")])
    return inside, outside


def test_purge_deletes_expired_chats_snapshots_links_and_files_and_reclaims_the_text(tmp_path):
    data, db, conn = _db(tmp_path)
    inside, outside = _seed(conn, data)
    counts = purge.purge(db, data, 30, NOW)
    assert counts == {"chats": 2, "snapshots": 2, "linked_rows": 3, "files": 2, "orphans": 0,
                      "folders": 0}
    ids = {row[0] for row in conn.execute("SELECT id FROM chat")}
    assert ids == {"new-1", "s-new"}
    assert [r[0] for r in conn.execute("SELECT id FROM chat_message")] == ["m3"]
    assert [r[0] for r in conn.execute("SELECT id FROM file")] == ["f-new"]
    assert list(conn.execute("SELECT * FROM chat_file")) == [("new-1", "f-new")]
    assert not inside.exists() and outside.exists()
    conn.close()
    # The deleted text is gone from the database files on the claim.
    for path in data.iterdir():
        if path.is_file():
            assert CANARY_OLD.encode() not in path.read_bytes(), path.name
    # The next ordinary operation succeeds on the purged database.
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO chat VALUES ('next', 'u1', 't', '{}', ?, ?, NULL)", (NOW, NOW))
    conn.commit()
    assert conn.execute("SELECT count(*) FROM chat").fetchone() == (3,)
    # A repeat run converges: nothing left to delete.
    assert purge.purge(db, data, 30, NOW) == {"chats": 0, "snapshots": 0, "linked_rows": 0,
                                              "files": 0, "orphans": 0, "folders": 0}


# Open WebUI v0.13.4 keeps share snapshots in their own table and their access in access_grant
# rows keyed by the ORIGINAL chat id (models/shared_chats.py, models/access_grants.py).
SHARED_CHAT_DDL = ("CREATE TABLE shared_chat (id TEXT PRIMARY KEY, chat_id TEXT NOT NULL "
                   "REFERENCES chat(id) ON DELETE CASCADE, user_id TEXT NOT NULL, title TEXT, "
                   "chat JSON, created_at BIGINT, updated_at BIGINT)")
ACCESS_GRANT_DDL = ("CREATE TABLE access_grant (id TEXT PRIMARY KEY, resource_type TEXT NOT NULL, "
                    "resource_id TEXT NOT NULL, principal_type TEXT NOT NULL, "
                    "principal_id TEXT NOT NULL, permission TEXT NOT NULL, created_at BIGINT NOT NULL, "
                    "UNIQUE (resource_type, resource_id, principal_type, principal_id, permission))")
CANARY_SNAPSHOT = "CANARY-AGED-SNAPSHOT-TEXT"


def _seed_shares(conn):
    old, new = NOW - 31 * DAY, NOW - 29 * DAY
    conn.execute(SHARED_CHAT_DDL)
    conn.execute(ACCESS_GRANT_DDL)
    conn.executemany("INSERT INTO chat VALUES (?, ?, ?, ?, ?, ?, ?)", [
        # Purged chat whose share was refreshed inside the window.
        ("gone", "u1", "t", json.dumps({"m": CANARY_OLD}), old, old, "tok-gone"),
        # Live chat (continued yesterday) whose share was taken 31 days ago.
        ("live", "u1", "t", json.dumps({"m": "LIVE-TEXT"}), old, NOW - DAY, "tok-aged"),
        # Live chat with a fresh share: everything stays.
        ("fresh", "u2", "t", json.dumps({"m": "FRESH-TEXT"}), new, new, "tok-fresh"),
    ])
    conn.executemany("INSERT INTO shared_chat VALUES (?, ?, ?, ?, ?, ?, ?)", [
        ("tok-gone", "gone", "u1", "snap", json.dumps({"m": CANARY_OLD}), new, new),
        ("tok-aged", "live", "u1", "snap", json.dumps({"m": CANARY_SNAPSHOT}), old, old),
        ("tok-fresh", "fresh", "u2", "snap", json.dumps({"m": "FRESH-SNAP"}), new, new),
    ])
    conn.executemany("INSERT INTO access_grant VALUES (?, ?, ?, ?, ?, 'read', ?)", [
        ("g1", "shared_chat", "gone", "group", "grp-a", new),
        ("g2", "shared_chat", "live", "user", "u9", old),
        ("g3", "shared_chat", "fresh", "user", "*", new),
        # Not a share grant: never touched by the chat purge.
        ("g4", "model", "live", "group", "grp-a", old),
    ])


def test_purge_scrubs_an_aged_snapshot_when_nothing_else_is_deleted(tmp_path):
    old = NOW - 31 * DAY
    data, db, conn = _db(tmp_path)
    conn.execute(SHARED_CHAT_DDL)
    conn.execute("INSERT INTO chat VALUES (?, ?, ?, ?, ?, ?, ?)",
                 ("live", "u1", "t", json.dumps({"m": "LIVE-TEXT"}), old, NOW - DAY, "tok-aged"))
    conn.execute("INSERT INTO shared_chat VALUES (?, ?, ?, ?, ?, ?, ?)",
                 ("tok-aged", "live", "u1", "snap", json.dumps({"m": CANARY_SNAPSHOT}), old, old))
    reader = sqlite3.connect(db, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM chat").fetchone()
    with pytest.raises(purge.PurgeError, match="^checkpoint-busy$"):
        purge.purge(db, data, 30, NOW, busy_timeout_s=0.05)
    assert (data / purge.PENDING_NAME).exists()
    reader.execute("ROLLBACK")
    reader.close()
    assert conn.execute("SELECT count(*) FROM shared_chat").fetchone() == (0,)
    assert purge.purge(db, data, 30, NOW) == {"chats": 0, "snapshots": 0, "linked_rows": 0,
                                              "files": 0, "orphans": 0, "folders": 0}
    conn.close()
    assert not (data / purge.PENDING_NAME).exists()
    for path in data.iterdir():
        if path.is_file():
            assert CANARY_SNAPSHOT.encode() not in path.read_bytes(), path.name

def test_purge_removes_v0123_share_snapshots_of_purged_chats_and_aged_snapshots(tmp_path):
    """The live chat is unshared as upstream unsharing leaves it (share_id cleared, share grants
    removed); its own last update is untouched."""
    data, db, conn = _db(tmp_path)
    _seed_shares(conn)
    counts = purge.purge(db, data, 30, NOW)
    assert counts == {"chats": 1, "snapshots": 2, "linked_rows": 0, "files": 0, "orphans": 0,
                      "folders": 0}
    assert {r[0] for r in conn.execute("SELECT id FROM chat")} == {"live", "fresh"}
    assert [r[0] for r in conn.execute("SELECT id FROM shared_chat")] == ["tok-fresh"]
    assert dict(conn.execute("SELECT id, share_id FROM chat")) == {"live": None, "fresh": "tok-fresh"}
    assert conn.execute("SELECT updated_at FROM chat WHERE id = 'live'").fetchone() == (NOW - DAY,)
    assert {r[0] for r in conn.execute("SELECT id FROM access_grant")} == {"g3", "g4"}
    conn.close()
    for path in data.iterdir():
        if path.is_file():
            body = path.read_bytes()
            assert CANARY_OLD.encode() not in body and CANARY_SNAPSHOT.encode() not in body, path.name
    # The next ordinary operation: the owner shares the live chat again.
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO shared_chat VALUES ('tok-new', 'live', 'u1', 'snap', '{}', ?, ?)",
                 (NOW, NOW))
    conn.execute("UPDATE chat SET share_id = 'tok-new' WHERE id = 'live'")
    conn.commit()
    conn.close()
    # A repeat run converges and keeps the new share.
    assert purge.purge(db, data, 30, NOW) == {"chats": 0, "snapshots": 0, "linked_rows": 0,
                                              "files": 0, "orphans": 0, "folders": 0}
    conn = sqlite3.connect(db)
    assert {r[0] for r in conn.execute("SELECT id FROM shared_chat")} == {"tok-new", "tok-fresh"}


def test_purge_counts_a_share_snapshot_of_unknown_age_as_expired(tmp_path):
    """shared_chat timestamps are nullable in v0.13.4: unknown age must not escape the window."""
    data, db, conn = _db(tmp_path)
    conn.execute(SHARED_CHAT_DDL)
    conn.execute("INSERT INTO chat VALUES ('c', 'u', 't', '{}', 0, ?, 'tok')", (NOW,))
    # created_at is not the age: a recent one does not save a NULL-age snapshot.
    conn.execute("INSERT INTO shared_chat VALUES ('tok', 'c', 'u', 't', '{}', ?, NULL)", (NOW,))
    assert purge.purge(db, data, 30, NOW)["snapshots"] == 1
    assert conn.execute("SELECT count(*) FROM shared_chat").fetchone() == (0,)
    assert conn.execute("SELECT id, share_id FROM chat").fetchall() == [("c", None)]


@pytest.mark.parametrize("ddl", [
    "CREATE TABLE shared_chat (id TEXT PRIMARY KEY, user_id TEXT, chat JSON, updated_at BIGINT)",
    "CREATE TABLE shared_chat (id TEXT PRIMARY KEY, chat_id TEXT, user_id TEXT, chat JSON)",
])
def test_purge_refuses_an_unexpected_share_table_and_deletes_nothing(tmp_path, ddl):
    data, db, conn = _db(tmp_path)
    conn.execute(ddl)
    conn.execute("INSERT INTO chat VALUES ('old', 'u', 't', '{}', 0, ?, NULL)", (NOW - 90 * DAY,))
    with pytest.raises(purge.PurgeError, match="^schema$"):
        purge.purge(db, data, 30, NOW)
    assert conn.execute("SELECT count(*) FROM chat").fetchone() == (1,)


def test_purge_refuses_share_timestamps_that_are_not_epoch_seconds(tmp_path):
    data, db, conn = _db(tmp_path)
    conn.execute(SHARED_CHAT_DDL)
    conn.execute("INSERT INTO chat VALUES ('c', 'u', 't', '{}', 0, ?, 'tok')", (NOW - 90 * DAY,))
    conn.execute("INSERT INTO shared_chat VALUES ('tok', 'c', 'u', 't', '{}', 0, ?)", (NOW * 1000,))
    with pytest.raises(purge.PurgeError, match="^timestamp-unit$"):
        purge.purge(db, data, 30, NOW)
    assert conn.execute("SELECT count(*) FROM shared_chat").fetchone() == (1,)


def test_purge_reclaims_freed_pages_so_the_file_shrinks(tmp_path):
    data, db, conn = _db(tmp_path)
    old = NOW - 60 * DAY
    conn.executemany("INSERT INTO chat VALUES (?, 'u', 't', ?, 0, ?, NULL)",
                     [(f"c{i}", "x" * 4000, old) for i in range(300)])
    conn.execute("INSERT INTO chat VALUES ('keep', 'u', 't', '{}', 0, ?, NULL)", (NOW,))
    (before,) = conn.execute("PRAGMA page_count").fetchone()
    assert purge.purge(db, data, 30, NOW)["chats"] == 300
    (after,) = conn.execute("PRAGMA page_count").fetchone()
    assert conn.execute("PRAGMA freelist_count").fetchone() == (0,)
    assert after < before / 10


def test_purge_window_boundary_keeps_a_chat_updated_exactly_at_the_cutoff(tmp_path):
    data, db, conn = _db(tmp_path)
    cutoff = NOW - 30 * DAY
    conn.executemany("INSERT INTO chat VALUES (?, 'u', 't', '{}', 0, ?, NULL)",
                     [("at", cutoff), ("before", cutoff - 1)])
    assert purge.purge(db, data, 30, NOW)["chats"] == 1
    assert [r[0] for r in conn.execute("SELECT id FROM chat")] == ["at"]


@pytest.mark.parametrize("columns,error", [
    ("id TEXT PRIMARY KEY, user_id TEXT, chat TEXT, created_at INTEGER", "schema"),
    ("id TEXT PRIMARY KEY, owner TEXT, updated_at INTEGER", "schema"),
])
def test_purge_refuses_an_unexpected_schema_and_deletes_nothing(tmp_path, columns, error):
    data, db, conn = _db(tmp_path, chat_columns=columns)
    conn.execute("INSERT INTO chat_message VALUES ('m', 'c', 'x')")
    with pytest.raises(purge.PurgeError, match=f"^{error}$"):
        purge.purge(db, data, 30, NOW)
    assert conn.execute("SELECT count(*) FROM chat_message").fetchone() == (1,)


def test_purge_refuses_timestamps_that_are_not_epoch_seconds(tmp_path):
    data, db, conn = _db(tmp_path)
    conn.execute("INSERT INTO chat VALUES ('ms', 'u', 't', '{}', 0, ?, NULL)", (NOW * 1000,))
    conn.execute("INSERT INTO chat VALUES ('old', 'u', 't', '{}', 0, ?, NULL)", (NOW - 90 * DAY,))
    with pytest.raises(purge.PurgeError, match="^timestamp-unit$"):
        purge.purge(db, data, 30, NOW)
    assert conn.execute("SELECT count(*) FROM chat").fetchone() == (2,)


def test_purge_busy_database_is_a_failed_run_then_the_next_run_succeeds(tmp_path):
    data, db, conn = _db(tmp_path)
    _seed(conn, data)
    conn.execute("BEGIN IMMEDIATE")
    with pytest.raises(purge.PurgeError, match="^busy$"):
        purge.purge(db, data, 30, NOW, busy_timeout_s=0.05)
    conn.execute("ROLLBACK")
    assert conn.execute("SELECT count(*) FROM chat").fetchone() == (6,)
    assert purge.purge(db, data, 30, NOW)["chats"] == 2


def test_purge_with_an_open_reader_fails_until_the_deleted_text_is_gone(tmp_path):
    """A reader pins the WAL so the checkpoint cannot truncate it: every run fails until the text
    is gone from the claim's files."""
    data, db, conn = _db(tmp_path)
    _seed(conn, data)
    reader = sqlite3.connect(db, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM chat").fetchone()
    # New writes after the reader's snapshot keep the WAL from truncating.
    for _ in range(2):
        with pytest.raises(purge.PurgeError, match="^checkpoint-busy$"):
            purge.purge(db, data, 30, NOW, busy_timeout_s=0.05)
    status: dict = {}
    assert purge.run_once(db, data, 30, status, NOW, busy_timeout_s=0.05) is False
    assert status["last_error"] == "checkpoint-busy" and "last_success" not in status
    reader.execute("ROLLBACK")
    reader.close()
    counts = purge.purge(db, data, 30, NOW)
    assert counts["chats"] == 0  # the rows went in the first run; only the scrub remained
    conn.close()
    for path in data.iterdir():
        if path.is_file():
            assert CANARY_OLD.encode() not in path.read_bytes(), path.name
    assert not (data / purge.PENDING_NAME).exists()
    # Converged: the next run does no scrub work and succeeds.
    assert purge.purge(db, data, 30, NOW)["chats"] == 0


def test_purge_unlink_failure_is_a_failed_run_and_the_next_run_removes_the_upload(
        tmp_path, monkeypatch):
    """Unlink runs inside the transaction: never an orphaned file with no row left to find it."""
    data, db, conn = _db(tmp_path)
    inside, _outside = _seed(conn, data)
    real_unlink = Path.unlink

    def failing(self, *args, **kwargs):
        if self.name == "old.txt":
            raise PermissionError("read-only")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", failing)
    with pytest.raises(purge.PurgeError):
        purge.purge(db, data, 30, NOW)
    assert inside.exists()
    assert {r[0] for r in conn.execute("SELECT id FROM file")} == {"f-old", "f-out", "f-new"}
    monkeypatch.setattr(Path, "unlink", real_unlink)
    assert purge.purge(db, data, 30, NOW)["files"] == 2
    assert not inside.exists()


def test_current_behaviour_one_undeletable_upload_blocks_the_whole_purge(tmp_path):
    """Pins current behaviour: one undeletable upload rolls back every expired chat on every retry,
    and siblings already unlinked in the failed transaction are lost."""
    data, db, conn = _db(tmp_path)

    payload = json.dumps({"messages": [{"content": CANARY_OLD}]})
    stale = NOW - 31 * DAY
    conn.executemany(
        "INSERT INTO chat VALUES (?, 'u1', 't', ?, ?, ?, NULL)",
        [("c-old-1", payload, stale, stale), ("c-old-2", payload, stale, stale),
         ("c-keep", json.dumps({"messages": [{"content": "fresh"}]}), NOW, NOW)],
    )
    good = _upload(data, "good.txt", "an expired chat's answer", 31)
    # open-webui stores file.path verbatim and _upload_path does not stat it: a non-empty
    # directory there makes the real unlink fail (ENOTEMPTY) for any user.
    blocked = data / "uploads" / "blocked"
    blocked.mkdir()
    (blocked / "part").write_text("stuck")
    conn.executemany(
        "INSERT INTO file VALUES (?, 'u1', ?, ?)",
        [("f-1", str(good), stale), ("f-2", str(blocked), stale)],
    )
    conn.executemany(
        "INSERT INTO chat_file VALUES (?, ?)", [("c-old-1", "f-1"), ("c-old-2", "f-2")]
    )
    conn.commit()
    with pytest.raises(purge.PurgeError, match="unlink"):
        purge._unlink(blocked)

    # The unlinks run inside the purge transaction: every retry fails and
    # rolls BOTH expired chats' rows back.
    for _ in range(2):
        with pytest.raises(purge.PurgeError, match="unlink"):
            purge.purge(db, data, 30, NOW)
    assert {r[0] for r in conn.execute("SELECT id FROM chat")} == {
        "c-old-1", "c-old-2", "c-keep"
    }
    assert {r[0] for r in conn.execute("SELECT id FROM file")} == {"f-1", "f-2"}
    assert conn.execute("SELECT COUNT(*) FROM chat_file").fetchone()[0] == 2
    # not purged, not marked pending: nothing about these chats was settled
    assert json.loads(conn.execute(
        "SELECT chat FROM chat WHERE id = 'c-old-1'").fetchone()[0])
    # Unlinking is not transactional: good.txt is gone though its row survives.
    assert not good.exists()
    assert (blocked / "part").read_text() == "stuck"

    # Only clearing the blocking entry by hand lets the same purge complete.
    (blocked / "part").unlink()
    blocked.rmdir()
    assert purge.purge(db, data, 30, NOW) == {
        "chats": 2, "snapshots": 0, "linked_rows": 2, "files": 2, "orphans": 0, "folders": 0
    }
    assert conn.execute("SELECT COUNT(*) FROM chat").fetchone()[0] == 1
    conn.close()


def _upload(data, name, text, age_days):
    import os
    path = data / "uploads" / name
    path.write_text(text)
    stamp = NOW - age_days * DAY
    os.utime(path, (stamp, stamp))
    return path


def test_purge_removes_the_uploaded_bytes_of_purged_chats_but_keeps_shared_ones(tmp_path):
    """A purged chat's file goes even when its row is recent; one a surviving chat uses stays."""
    data, db, conn = _db(tmp_path)
    old, new = NOW - 31 * DAY, NOW - 1 * DAY
    conn.execute("INSERT INTO chat VALUES ('gone', 'u1', 't', '{}', ?, ?, NULL)", (old, old))
    conn.execute("INSERT INTO chat VALUES ('kept', 'u1', 't', '{}', ?, ?, NULL)", (new, new))
    mine = _upload(data, "attached.txt", CANARY_OLD, 0)
    shared = _upload(data, "shared.txt", "SHARED", 0)
    other = _upload(data, "unrelated.txt", "KEEP", 0)
    conn.executemany("INSERT INTO file VALUES (?, 'u1', ?, ?)", [
        ("f-mine", str(mine), new), ("f-shared", str(shared), new), ("f-other", str(other), new)])
    conn.executemany("INSERT INTO chat_file VALUES (?, ?)", [
        ("gone", "f-mine"), ("gone", "f-shared"), ("kept", "f-shared")])
    counts = purge.purge(db, data, 30, NOW)
    assert counts["chats"] == 1 and counts["files"] == 1
    assert not mine.exists() and shared.exists() and other.exists()
    assert {r[0] for r in conn.execute("SELECT id FROM file")} == {"f-shared", "f-other"}
    conn.close()
    for path in data.rglob("*"):
        if path.is_file() and path.name not in ("shared.txt", "unrelated.txt"):
            assert CANARY_OLD.encode() not in path.read_bytes(), path.name


def test_purge_removes_orphaned_uploads_after_a_grace_and_never_a_referenced_file(tmp_path):
    """An unreferenced fresh upload stays (its row may be about to be written), as do referenced
    files and anything outside uploads/."""
    data, db, conn = _db(tmp_path)
    kept_row = _upload(data, "referenced.txt", "ROW", 40)
    stale = _upload(data, "orphan-stale.txt", CANARY_OLD, 3)
    fresh = _upload(data, "orphan-fresh.txt", "FRESH", 0)
    nested = data / "uploads" / "sub"
    nested.mkdir()
    deep = nested / "orphan-deep.txt"
    deep.write_text("DEEP")
    import os
    os.utime(deep, (NOW - 5 * DAY, NOW - 5 * DAY))
    outside = data.parent / "outside.txt"
    outside.write_text("not ours")
    conn.execute("INSERT INTO file VALUES ('f-ref', 'u1', ?, ?)", (str(kept_row), NOW - DAY))
    counts = purge.purge(db, data, 30, NOW)
    assert counts["orphans"] == 2 and counts["files"] == 0
    assert kept_row.exists() and fresh.exists() and outside.exists()
    assert not stale.exists() and not deep.exists()
    # Converged, and the next ordinary operation works.
    assert purge.purge(db, data, 30, NOW)["orphans"] == 0
    conn.execute("INSERT INTO chat VALUES ('next', 'u1', 't', '{}', ?, ?, NULL)", (NOW, NOW))


def test_purge_orphan_unlink_failure_is_a_failed_run_retried_next_time(tmp_path, monkeypatch):
    data, db, _conn = _db(tmp_path)
    stale = _upload(data, "orphan-stale.txt", CANARY_OLD, 3)
    real_unlink = Path.unlink

    def failing(self, *args, **kwargs):
        if self.name == "orphan-stale.txt":
            raise PermissionError("read-only")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", failing)
    status: dict = {}
    assert purge.run_once(db, data, 30, status, NOW) is False
    assert status["last_error"] == "unlink"
    assert stale.exists()
    monkeypatch.setattr(Path, "unlink", real_unlink)
    assert purge.run_once(db, data, 30, status, NOW + 1) is True and not stale.exists()


# Open WebUI v0.13.4's folder table as its SQLite migrations leave it (NOT NULL epoch-second
# timestamps); a chat is filed by chat.folder_id and an automation row may name a folder.
FOLDER_DDL = ("CREATE TABLE folder (id TEXT NOT NULL, parent_id TEXT, user_id TEXT NOT NULL, "
              "name TEXT NOT NULL, items JSON, meta JSON, is_expanded BOOLEAN NOT NULL, "
              "created_at BIGINT NOT NULL, updated_at BIGINT NOT NULL, data JSON, "
              "PRIMARY KEY (id, user_id))")
FOLDER_CHAT_COLUMNS = ("id TEXT PRIMARY KEY, user_id TEXT, title TEXT, chat TEXT, "
                       "created_at INTEGER, updated_at INTEGER, share_id TEXT, folder_id TEXT")
AUTOMATION_DDL = ("CREATE TABLE automation (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, "
                  "folder_id TEXT, name TEXT NOT NULL, data JSON NOT NULL, "
                  "created_at BIGINT NOT NULL, updated_at BIGINT NOT NULL)")
CANARY_FOLDER = "CANARY-STALE-FOLDER-TEXT"


def _folder(conn, folder_id, parent_id, updated_at, name="f"):
    conn.execute("INSERT INTO folder VALUES (?, ?, 'u1', ?, NULL, ?, 0, ?, ?, ?)", (
        folder_id, parent_id, name,
        json.dumps({"background_image_url": f"data:text/plain,{name}"}),
        NOW - 90 * DAY, updated_at, json.dumps({"system_prompt": f"prompt {name}"})))


def _folder_db(tmp_path, folder_ddl=FOLDER_DDL):
    data, db, conn = _db(tmp_path, chat_columns=FOLDER_CHAT_COLUMNS)
    conn.execute(folder_ddl)
    return data, db, conn


def _folder_ids(conn):
    return {row[0] for row in conn.execute("SELECT id FROM folder")}


def test_purge_deletes_stale_folders_until_none_is_left_and_keeps_folders_in_use(tmp_path):
    """Judged after this run's chat deletions; leaves go first, repeated, so a stale chain goes."""
    data, db, conn = _folder_db(tmp_path)
    conn.execute(AUTOMATION_DDL)
    old, cutoff = NOW - 31 * DAY, NOW - 30 * DAY
    for folder_id, parent_id, updated_at, name in [
        ("gone", None, old, CANARY_FOLDER),  # its only chat is purged this run
        ("a", None, old, CANARY_FOLDER),  # stale chain a -> b -> c, no chats
        ("b", "a", old, CANARY_FOLDER),
        ("c", "b", old, CANARY_FOLDER),
        ("used", None, old, "USED"),  # holds a live chat
        ("used-kid", "used", old, CANARY_FOLDER),  # stale child of an in-use parent
        ("holder", None, old, "HOLDER"),  # stale age, but its child holds a live chat
        ("holder-kid", "holder", old, "HOLDER-KID"),
        ("new-empty", None, NOW - DAY, "NEW"),  # created yesterday, still empty
        ("at-cutoff", None, cutoff, "AT"),  # updated exactly at the cutoff
        ("parent-of-new", None, old, "PARENT"),  # stale age, child is recent
        ("new-kid", "parent-of-new", NOW - DAY, "NEW-KID"),
        ("auto", None, old, "AUTO"),  # named by an automation row
    ]:
        _folder(conn, folder_id, parent_id, updated_at, name)
    conn.executemany("INSERT INTO chat VALUES (?, 'u1', 't', '{}', ?, ?, NULL, ?)", [
        ("c-old", old, old, "gone"),
        ("c-live", old, NOW - DAY, "used"),
        ("c-kid", old, NOW - DAY, "holder-kid"),
        # A surviving chat outside every folder: a NULL folder_id must not
        # make the in-use test match nothing.
        ("c-root", old, NOW - DAY, None),
    ])
    conn.execute("INSERT INTO automation VALUES ('job', 'u1', 'auto', 'n', '{}', ?, ?)", (old, old))
    kept = {"used", "holder", "holder-kid", "new-empty", "at-cutoff", "parent-of-new", "new-kid",
            "auto"}
    assert purge.purge(db, data, 30, NOW) == {"chats": 1, "snapshots": 0, "linked_rows": 0,
                                              "files": 0, "orphans": 0, "folders": 5}
    assert _folder_ids(conn) == kept
    assert {row[0] for row in conn.execute("SELECT id FROM chat")} == {"c-live", "c-kid", "c-root"}
    conn.close()
    for path in data.iterdir():
        if path.is_file():
            assert CANARY_FOLDER.encode() not in path.read_bytes(), path.name
    # The next ordinary operations: a new folder, a chat filed in it and one
    # filed in a kept folder. The next ordinary run converges and keeps them.
    conn = sqlite3.connect(db)
    _folder(conn, "next", None, NOW, "NEXT")
    conn.executemany("INSERT INTO chat VALUES (?, 'u1', 't', '{}', ?, ?, NULL, ?)", [
        ("c-next", NOW, NOW, "next"), ("c-more", NOW, NOW, "used")])
    conn.commit()
    assert purge.purge(db, data, 30, NOW) == {"chats": 0, "snapshots": 0, "linked_rows": 0,
                                              "files": 0, "orphans": 0, "folders": 0}
    assert _folder_ids(conn) == kept | {"next"}
    assert {row[0] for row in conn.execute("SELECT id FROM chat")} == {
        "c-live", "c-kid", "c-root", "c-next", "c-more"}
    assert not (data / purge.PENDING_NAME).exists()


def test_purge_runs_the_share_and_folder_rules_together_and_converges(tmp_path):
    """Both purge extensions run in one transaction and arm one scrub."""
    old = NOW - 31 * DAY
    data, db, conn = _folder_db(tmp_path)
    conn.execute(SHARED_CHAT_DDL)
    conn.execute(ACCESS_GRANT_DDL)
    _folder(conn, "in-use", None, old, "IN-USE")
    _folder(conn, "emptied", None, old, CANARY_FOLDER)
    conn.executemany("INSERT INTO chat VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [
        ("live", "u1", "t", json.dumps({"m": "LIVE-TEXT"}), old, NOW - DAY, "tok-aged", "in-use"),
        ("gone", "u1", "t", json.dumps({"m": CANARY_OLD}), old, old, None, "emptied"),
    ])
    conn.execute("INSERT INTO shared_chat VALUES (?, ?, ?, ?, ?, ?, ?)",
                 ("tok-aged", "live", "u1", "snap", json.dumps({"m": CANARY_SNAPSHOT}), old, old))
    conn.execute("INSERT INTO access_grant VALUES (?, ?, ?, ?, ?, 'read', ?)",
                 ("g1", "shared_chat", "live", "user", "u9", old))
    conn.commit()
    assert purge.purge(db, data, 30, NOW) == {"chats": 1, "snapshots": 1, "linked_rows": 0,
                                              "files": 0, "orphans": 0, "folders": 1}
    assert _folder_ids(conn) == {"in-use"}
    assert {r[0] for r in conn.execute("SELECT id FROM chat")} == {"live"}
    assert conn.execute("SELECT count(*) FROM shared_chat").fetchone() == (0,)
    assert conn.execute("SELECT share_id FROM chat WHERE id = 'live'").fetchone() == (None,)
    assert conn.execute("SELECT count(*) FROM access_grant").fetchone() == (0,)
    conn.close()
    assert not (data / purge.PENDING_NAME).exists()
    for path in data.iterdir():
        if path.is_file():
            body = path.read_bytes()
            for canary in (CANARY_OLD, CANARY_SNAPSHOT, CANARY_FOLDER):
                assert canary.encode() not in body, (canary, path.name)
    assert purge.purge(db, data, 30, NOW) == {"chats": 0, "snapshots": 0, "linked_rows": 0,
                                              "files": 0, "orphans": 0, "folders": 0}
    conn = sqlite3.connect(db)
    _folder(conn, "next", None, NOW, "NEXT")
    conn.execute("INSERT INTO chat VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 ("c-next", "u1", "t", "{}", NOW, NOW, None, "next"))
    conn.commit()
    assert purge.purge(db, data, 30, NOW) == {"chats": 0, "snapshots": 0, "linked_rows": 0,
                                              "files": 0, "orphans": 0, "folders": 0}
    assert _folder_ids(conn) == {"in-use", "next"}
    conn.close()


def test_purge_scrubs_the_text_of_a_deleted_folder_when_nothing_else_is_deleted(tmp_path):
    data, db, conn = _folder_db(tmp_path)
    _folder(conn, "stale", None, NOW - 31 * DAY, CANARY_FOLDER)
    _folder(conn, "fresh", None, NOW, "FRESH")
    reader = sqlite3.connect(db, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM folder").fetchone()
    with pytest.raises(purge.PurgeError, match="^checkpoint-busy$"):
        purge.purge(db, data, 30, NOW, busy_timeout_s=0.05)
    assert (data / purge.PENDING_NAME).exists()
    reader.execute("ROLLBACK")
    reader.close()
    assert _folder_ids(conn) == {"fresh"}  # the row went in the failed run; the scrub remained
    assert purge.purge(db, data, 30, NOW) == {"chats": 0, "snapshots": 0, "linked_rows": 0,
                                              "files": 0, "orphans": 0, "folders": 0}
    conn.close()
    assert not (data / purge.PENDING_NAME).exists()
    for path in data.iterdir():
        if path.is_file():
            assert CANARY_FOLDER.encode() not in path.read_bytes(), path.name


def test_purge_never_deletes_a_folder_of_unknown_age(tmp_path):
    """The v0.13.4 model declares folder.updated_at nullable: a folder of unknown age is never
    purged, so its aged parent keeps a child and stays."""
    data, db, conn = _folder_db(tmp_path, FOLDER_DDL.replace("updated_at BIGINT NOT NULL",
                                                             "updated_at BIGINT"))
    _folder(conn, "unknown", None, None)
    _folder(conn, "aged-parent", None, NOW - 31 * DAY)
    _folder(conn, "unknown-kid", "aged-parent", None)
    _folder(conn, "aged", None, NOW - 31 * DAY)
    assert purge.purge(db, data, 30, NOW)["folders"] == 1
    assert _folder_ids(conn) == {"unknown", "aged-parent", "unknown-kid"}
    assert purge.purge(db, data, 30, NOW)["folders"] == 0
    assert _folder_ids(conn) == {"unknown", "aged-parent", "unknown-kid"}


@pytest.mark.parametrize("chat_columns,folder_ddl", [
    (FOLDER_CHAT_COLUMNS, FOLDER_DDL.replace("parent_id TEXT, ", "")),
    (FOLDER_CHAT_COLUMNS, FOLDER_DDL.replace("updated_at BIGINT NOT NULL, ", "")),
    (FOLDER_CHAT_COLUMNS, FOLDER_DDL.replace("(id TEXT NOT NULL", "(folder_key TEXT NOT NULL")
                                    .replace("PRIMARY KEY (id,", "PRIMARY KEY (folder_key,")),
    # A folder table but no chat.folder_id: which folders are in use is unknown.
    (FOLDER_CHAT_COLUMNS.replace(", folder_id TEXT", ""), FOLDER_DDL),
], ids=["no-parent-id", "no-updated-at", "no-id", "no-chat-folder-id"])
def test_purge_refuses_an_unexpected_folder_schema_and_deletes_nothing(tmp_path, chat_columns,
                                                                       folder_ddl):
    data, db, conn = _db(tmp_path, chat_columns=chat_columns)
    conn.execute(folder_ddl)
    conn.execute("INSERT INTO chat (id, user_id, updated_at) VALUES ('old', 'u', ?)",
                 (NOW - 90 * DAY,))
    with pytest.raises(purge.PurgeError, match="^schema$"):
        purge.purge(db, data, 30, NOW)
    assert conn.execute("SELECT count(*) FROM chat").fetchone() == (1,)


def test_purge_refuses_folder_timestamps_that_are_not_epoch_seconds(tmp_path):
    data, db, conn = _folder_db(tmp_path)
    _folder(conn, "ms", None, NOW * 1000)
    _folder(conn, "old", None, NOW - 90 * DAY)
    conn.execute("INSERT INTO chat VALUES ('c', 'u', 't', '{}', 0, ?, NULL, NULL)", (NOW - 90 * DAY,))
    with pytest.raises(purge.PurgeError, match="^timestamp-unit$"):
        purge.purge(db, data, 30, NOW)
    assert _folder_ids(conn) == {"ms", "old"}
    assert conn.execute("SELECT count(*) FROM chat").fetchone() == (1,)


def test_purge_before_open_webui_created_its_database_is_an_empty_success(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    assert purge.purge(data / "webui.db", data, 30, NOW) == {
        "chats": 0, "snapshots": 0, "linked_rows": 0, "files": 0, "orphans": 0, "folders": 0}
    assert not (data / "webui.db").exists()


def test_purge_runs_are_counted_and_failures_never_report_success(tmp_path, capsys):
    data, db, conn = _db(tmp_path, chat_columns="id TEXT PRIMARY KEY")
    status: dict = {}
    assert purge.run_once(db, data, 30, status, NOW) is False
    assert purge.run_once(db, data, 30, status, NOW + 1) is False
    recorded = json.loads((data / purge.STATUS_NAME).read_text())
    assert recorded["consecutive_failures"] == 2 and recorded["total_failures"] == 2
    assert recorded["last_error"] == "schema" and "last_success" not in recorded
    err = capsys.readouterr().err
    assert "chat purge FAILED (schema)" in err and "ok" not in err
    conn.execute("DROP TABLE chat")
    conn.execute("CREATE TABLE chat (id TEXT PRIMARY KEY, user_id TEXT, updated_at INTEGER)")
    conn.execute("INSERT INTO chat VALUES ('c', 'u', ?)", (NOW - 40 * DAY,))
    assert purge.run_once(db, data, 30, status, NOW + 2) is True
    recorded = json.loads((data / purge.STATUS_NAME).read_text())
    assert recorded["consecutive_failures"] == 0 and recorded["total_failures"] == 2
    assert recorded["last_success"] == NOW + 2 and recorded["last_counts"]["chats"] == 1
    out = capsys.readouterr().out
    assert out == ("chat purge ok: window 30 days, chats 1, snapshots 0, linked rows 0, "
                   "files 0, orphan uploads 0, folders 0\n")


def test_purge_cli_once_exit_codes_and_window_bounds(tmp_path):
    data, _db_path, conn = _db(tmp_path)
    _seed(conn, data)
    conn.close()
    assert purge.main(["--days", "0", "--data-dir", str(data), "--once"]) == 2
    assert purge.main(["--days", "3651", "--data-dir", str(data), "--once"]) == 2
    assert purge.main(["--days", "30", "--data-dir", str(data), "--once"]) == 0
    (data / "webui.db").write_bytes(b"not a database")
    for suffix in ("-wal", "-shm"):
        (data / f"webui.db{suffix}").unlink(missing_ok=True)
    assert purge.main(["--days", "30", "--data-dir", str(data), "--once"]) == 1


def test_purge_main_resumes_its_counters_from_the_status_file(tmp_path, capsys):
    data, db, conn = _db(tmp_path, chat_columns="id TEXT PRIMARY KEY")
    status: dict = {}
    assert purge.run_once(db, data, 30, status, NOW) is False
    assert purge.run_once(db, data, 30, status, NOW + 1) is False
    recorded = json.loads((data / purge.STATUS_NAME).read_text())
    assert recorded["consecutive_failures"] == 2 and recorded["total_failures"] == 2
    conn.close()
    capsys.readouterr()
    # A new process starts from an empty dict, like a pod restart.
    assert purge.main(["--days", "30", "--data-dir", str(data), "--once"]) == 1
    resumed = json.loads((data / purge.STATUS_NAME).read_text())
    assert resumed["consecutive_failures"] == 3 and resumed["total_failures"] == 3
    err = capsys.readouterr().err
    assert "chat purge FAILED (schema); consecutive failures 3" in err


def test_purge_main_counts_a_status_file_that_is_not_json_as_empty(tmp_path, capsys):
    data, _db_path, conn = _db(tmp_path, chat_columns="id TEXT PRIMARY KEY")
    conn.close()
    (data / purge.STATUS_NAME).write_text("not json at all\n")
    assert purge.main(["--days", "30", "--data-dir", str(data), "--once"]) == 1
    recorded = json.loads((data / purge.STATUS_NAME).read_text())
    assert recorded["consecutive_failures"] == 1 and recorded["total_failures"] == 1
    err = capsys.readouterr().err
    assert "chat purge FAILED (schema); consecutive failures 1" in err
    assert "Traceback" not in err


def test_purge_main_with_no_status_file_reports_a_fresh_success(tmp_path):
    data, _db_path, conn = _db(tmp_path)
    _seed(conn, data)
    conn.close()
    assert not (data / purge.STATUS_NAME).exists()
    assert purge.main(["--days", "30", "--data-dir", str(data), "--once"]) == 0
    recorded = json.loads((data / purge.STATUS_NAME).read_text())
    assert recorded["consecutive_failures"] == 0
    assert recorded["last_success"] and not recorded["last_error"]


def test_purge_main_after_a_restart_clears_restored_failures_on_its_first_success(tmp_path, capsys):
    data, _db_path, conn = _db(tmp_path)
    _seed(conn, data)
    conn.close()
    # A failing purge was restarted: the counters on the claim say so.
    (data / purge.STATUS_NAME).write_text(json.dumps({
        "consecutive_failures": 5, "total_failures": 7, "last_error": "busy", "last_success": 1}))
    assert purge.main(["--days", "30", "--data-dir", str(data), "--once"]) == 0
    recorded = json.loads((data / purge.STATUS_NAME).read_text())
    assert recorded["consecutive_failures"] == 0 and recorded["total_failures"] == 7
    assert recorded["last_error"] == "" and recorded["last_success"] > 1
    assert capsys.readouterr().out.startswith("chat purge ok: window 30 days,")


@pytest.mark.parametrize("key", ["consecutive_failures", "total_failures"])
@pytest.mark.parametrize("raw", ['"3"', "null", "2.0", "2.5", "-3", "true", "NaN"],
                         ids=["string", "null", "float-whole", "float", "negative", "bool", "nan"])
def test_purge_main_restarts_a_counter_that_is_not_a_non_negative_int(tmp_path, capsys, key, raw):
    data, _db_path, conn = _db(tmp_path, chat_columns="id TEXT PRIMARY KEY")
    conn.close()
    # Not a file this script writes: a hand edit or a foreign tool.
    (data / purge.STATUS_NAME).write_text(f'{{"{key}": {raw}}}')
    assert purge.main(["--days", "30", "--data-dir", str(data), "--once"]) == 1
    recorded = json.loads((data / purge.STATUS_NAME).read_text())
    assert recorded["consecutive_failures"] == 1 and type(recorded["consecutive_failures"]) is int
    assert recorded["total_failures"] == 1 and type(recorded["total_failures"]) is int
    err = capsys.readouterr().err
    assert err == "chat purge FAILED (schema); consecutive failures 1\n"


def test_purge_main_keeps_a_valid_counter_beside_a_dropped_one(tmp_path, capsys):
    data, _db_path, conn = _db(tmp_path, chat_columns="id TEXT PRIMARY KEY")
    conn.close()
    (data / purge.STATUS_NAME).write_text('{"consecutive_failures": 4, "total_failures": "x"}')
    assert purge.main(["--days", "30", "--data-dir", str(data), "--once"]) == 1
    recorded = json.loads((data / purge.STATUS_NAME).read_text())
    assert recorded["consecutive_failures"] == 5 and recorded["total_failures"] == 1
    assert "consecutive failures 5" in capsys.readouterr().err


def test_purge_main_counts_a_status_file_too_deeply_nested_to_parse_as_empty(tmp_path, capsys):
    data, _db_path, conn = _db(tmp_path, chat_columns="id TEXT PRIMARY KEY")
    conn.close()
    (data / purge.STATUS_NAME).write_text("[" * 100_000 + "]" * 100_000)
    assert purge.main(["--days", "30", "--data-dir", str(data), "--once"]) == 1
    recorded = json.loads((data / purge.STATUS_NAME).read_text())
    assert recorded["consecutive_failures"] == 1 and recorded["total_failures"] == 1
    assert capsys.readouterr().err == "chat purge FAILED (schema); consecutive failures 1\n"


# --------------------------------------------- Team tool grants (docs/deploy.md#tool-groups)

BEARER = "synthetic-gateway-bearer"
TOOL_GROUPS = {"splunk": ["CORP\\ops tools", "CORP\\leads"], "gitlab": ["CORP\\leads"]}
OPS, LEADS = ("g-ops", "CORP\\ops tools"), ("g-leads", "CORP\\leads")


def _connections(**grants):
    """TOOL_SERVER_CONNECTIONS as the chart renders it, with a read grant for each group id given."""
    return [{"type": "mcp", "url": f"http://rag-{name}-gateway:8080/mcp", "path": "", "auth_type": "bearer", "key": BEARER,
             "config": {"enable": True, "access_grants": [
                 {"principal_type": "group", "principal_id": ident, "permission": "read"} for ident in grants.get(name, [])]},
             "info": {"id": name, "name": name.title(), "description": "synthetic"}} for name in TOOL_GROUPS]


def _group_db(data, *groups):
    data.mkdir(exist_ok=True)
    with sqlite3.connect(data / "webui.db") as conn:
        conn.execute('CREATE TABLE "group" (id TEXT PRIMARY KEY, user_id TEXT, name TEXT, description TEXT)')
        conn.executemany('INSERT INTO "group" (id, name) VALUES (?, ?)', groups)
    conn.close()


def _start_server(tmp_path):
    """The container's command, with a python3 on PATH that prints what it was started with."""
    stub = tmp_path / "bin" / "python3"
    stub.parent.mkdir()
    stub.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" \"$TOOL_SERVER_CONNECTIONS\"\n", encoding="utf-8")
    stub.chmod(0o755)
    run = subprocess.run(
        [sys.executable, "-I", str(FILES / "tool_grants.py"), "open_webui.main:app", "--port", "8080"],
        env={"PATH": str(stub.parent), "DATA_DIR": str(tmp_path / "data"), "ROSETTA_TOOL_GROUPS": json.dumps(TOOL_GROUPS),
             "TOOL_SERVER_CONNECTIONS": json.dumps(_connections())},
        capture_output=True, text=True, check=False, timeout=60)
    assert run.returncode == 0, run.stderr
    command, connections = run.stdout.splitlines()
    assert command == "-m uvicorn open_webui.main:app --port 8080"
    assert BEARER not in run.stderr
    return json.loads(connections), run.stderr.splitlines()


@pytest.mark.parametrize(("groups", "splunk", "gitlab", "said"), [
    ([OPS, LEADS, ("g-other", "corp\\leads")], ["g-ops", "g-leads"], ["g-leads"], ["one group, granted"] * 3),
    ([LEADS], ["g-leads"], ["g-leads"], ["no group has this name, NOT granted", *["one group, granted"] * 2]),
    ([OPS, LEADS, ("g-twin", "CORP\\leads")], ["g-ops"], [],
     ["one group, granted", *["two groups have this name, NOT granted"] * 2]),
], ids=["one-match", "no-match", "two-groups-with-one-name"])
def test_tool_grants_gives_each_tool_server_the_one_group_of_each_of_its_names(tmp_path, groups, splunk, gitlab, said):
    """Every other field of a connection reaches the server unchanged."""
    _group_db(tmp_path / "data", *groups)
    connections, lines = _start_server(tmp_path)
    assert connections == _connections(splunk=splunk, gitlab=gitlab)
    assert lines == [f"tool_grants: {who}: {what}" for who, what in zip(
        ("splunk: CORP\\ops tools", "splunk: CORP\\leads", "gitlab: CORP\\leads"), said, strict=True)]


@pytest.mark.parametrize("content", [None, b"not a database" * 100], ids=["missing", "not-a-database"])
def test_tool_grants_starts_the_server_with_no_grant_when_the_group_table_cannot_be_read(tmp_path, content):
    """The first start has no database: the server still starts, and the script does not create one."""
    data = tmp_path / "data"
    data.mkdir()
    if content:
        (data / "webui.db").write_bytes(content)
    connections, lines = _start_server(tmp_path)
    assert connections == _connections()
    assert len(lines) == 3 and all(
        line.endswith(": Open WebUI's group table cannot be read, NOT granted") for line in lines)
    assert (data / "webui.db").exists() is bool(content)


STALE = "the running server grants a group these names no longer mean; restart Open WebUI"


@pytest.mark.parametrize(("groups", "running", "code", "lines"), [
    ([OPS, LEADS], {"splunk": ["g-ops", "g-leads"], "gitlab": ["g-leads"]}, 0, [
        "splunk: CORP\\ops tools: one group, granted", "splunk: CORP\\leads: one group, granted",
        "gitlab: CORP\\leads: one group, granted"]),
    ([OPS], {"splunk": ["g-ops"]}, 0, [  # the admin role that is no group
        "splunk: CORP\\ops tools: one group, granted",
        "splunk: CORP\\leads: no group has this name, and an admin role needs none",
        "gitlab: CORP\\leads: no group has this name, and an admin role needs none"]),
    ([OPS, LEADS], {"splunk": ["g-ops"], "gitlab": ["g-leads"]}, 1, [
        "splunk: CORP\\ops tools: one group, granted",
        "splunk: CORP\\leads: one group, NOT granted; restart Open WebUI to grant it",
        "gitlab: CORP\\leads: one group, granted"]),
    ([("g-ops", "CORP\\renamed"), LEADS], {"splunk": ["g-ops", "g-leads"], "gitlab": ["g-leads"]}, 1, [
        "splunk: CORP\\ops tools: no group has this name, NOT granted", "splunk: CORP\\leads: one group, granted",
        f"splunk: {STALE}", "gitlab: CORP\\leads: one group, granted"]),
    ([OPS, LEADS, ("g-twin", "CORP\\ops tools")], {"splunk": ["g-ops", "g-leads"], "gitlab": ["g-leads"]}, 1, [
        "splunk: CORP\\ops tools: two groups have this name, NOT granted", "splunk: CORP\\leads: one group, granted",
        f"splunk: {STALE}", "gitlab: CORP\\leads: one group, granted"]),
], ids=["all-granted", "admin-role-that-is-no-group", "group-made-after-the-start", "group-renamed-after-the-start", "second-group-after-the-start"])
def test_tool_grants_check_compares_the_group_table_with_the_running_server(
        tmp_path, capsys, monkeypatch, groups, running, code, lines):
    """--check reads the running server's environment (process 1), not its own, and exits 0 only when
    every name is granted there or is an admin role without a group."""
    data = tmp_path / "data"
    _group_db(data, *groups)
    environ = tmp_path / "environ"
    environ.write_bytes(b"\0".join([b"HOME=/tmp", b"TOOL_SERVER_CONNECTIONS=" + json.dumps(_connections(**running)).encode(),
                                    b"UVICORN_WORKERS=1", b""]))
    monkeypatch.setattr(tool_grants, "Path", lambda path: environ if path == "/proc/1/environ" else Path(path))
    monkeypatch.setenv("DATA_DIR", str(data))
    monkeypatch.setenv("ROSETTA_TOOL_GROUPS", json.dumps(TOOL_GROUPS))
    monkeypatch.setenv("OAUTH_ADMIN_ROLES", "owui-admins, CORP\\leads")
    monkeypatch.setenv("TOOL_SERVER_CONNECTIONS", json.dumps(_connections()))  # the container's own, unfilled
    assert tool_grants.main(["--check"]) == code
    assert capsys.readouterr().out.splitlines() == lines


# ------------------------------------------------------------ The stop of the pod

_HEAD = "  sl  local_address rem_address   st tx_queue rx_queue\n"
_TO_AGENT = "   0: 0A00800A:9C40 0B00800A:1F90 01 00000000:00000000\n"


@pytest.mark.parametrize(("row", "holds"), [
    pytest.param(_TO_AGENT, True, id="to-the-agent"),
    pytest.param("   0: 0A00800A:20FB 0C00800A:C350 01 0:0\n", False, id="a-reader-at-the-proxy"),
    pytest.param("   0: 0100007F:9C41 0100007F:1F90 01 0:0\n", False, id="the-proxy-to-open-webui"),
    pytest.param("   0: 0A00800A:9C40 0B00800A:1F90 06 0:0\n", False, id="closed"),
    pytest.param("   0: 0000000000000000FFFF00000A00800A:9C40 0000000000000000FFFF00000B00800A:1F90 01 0:0\n", True,
                 id="to-the-agent-ipv6-socket"),
    pytest.param("   0: 00000000000000000000000001000000:9C40 00000000000000000000000001000000:1F90 01 0:0\n", False,
                 id="loopback-ipv6"),
])
def test_the_stop_waits_for_a_connection_the_pod_opened(row, holds):
    assert bool(wait_answers.calls_out(_HEAD + row)) is holds


def test_the_stop_ends_when_no_answer_is_written_and_never_after_its_limit(tmp_path, monkeypatch):
    # A question between its two calls holds no connection (the docs Pipe's own pause).
    assert wait_answers.QUIET_S > _load("docs_pipe").ASK_AGAIN_AFTER_S
    table = tmp_path / "tcp"
    monkeypatch.setattr(wait_answers, "TABLES", (table,))
    clock = [0.0]
    monkeypatch.setattr(wait_answers.time, "monotonic", lambda: clock[0])

    def pause(seconds):
        clock[0] += seconds
        if clock[0] == 40.0:
            table.write_text(_HEAD)

    monkeypatch.setattr(wait_answers.time, "sleep", pause)
    table.write_text(_HEAD + _TO_AGENT)
    wait_answers.wait(300)
    assert 40 < clock[0] <= 40 + wait_answers.QUIET_S
    table.write_text(_HEAD + _TO_AGENT)
    clock[0] = 100.0
    wait_answers.wait(10)
    assert clock[0] == 110


def test_the_purge_ends_on_sigterm(tmp_path):
    """The first process of a container ignores a SIGTERM it has no handler for, and would hold the
    pod for the whole time a running answer may take."""
    run = subprocess.Popen([sys.executable, str(FILES / "purge_chats.py"), "--days", "30", "--data-dir", str(tmp_path)],
                           stdout=subprocess.PIPE)
    assert run.stdout is not None and run.stdout.readline()
    run.terminate()
    assert run.wait(10) == 0
