"""Converge Open WebUI's Functions to the hash-checked docs Pipe and rating Action (ADR-0007 V2), and with a
menu of models the row of each of its entries (docs/deploy.md#model-menu).

Run in the pod by deploy.sh: provision_pipe.py EXPECTED_SHA256, the admin API key on stdin (never
argv, environment or pod spec). Ratings install: docs/agent.md "Open WebUI ratings". Output is fixed
text plus HTTP status; bodies, the key and Function content are never printed. Stdlib only."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import ssl
import sys
from pathlib import Path

PIPE_ID = "mainframe_rag_docs"
PIPE_NAME = "Rosetta"
PIPE_DESCRIPTION = "Documentation corpus through the rosetta agent"
# After an update of the Pipe: without a menu this key may not touch model rows (ADR-0007), so an admin does it once.
PICKER_NOTICE = (
    "Notice: Open WebUI keeps the model names that an earlier release gave. If the model picker does not show "
    "Rosetta \N{EN DASH} Low, Rosetta \N{EN DASH} Medium and Rosetta \N{EN DASH} High, an admin renames them once by "
    "hand (docs/deploy.md#owui-model-rows)")
ACTION_ID = "mainframe_rag_rating"
ACTION_NAME = "Rosetta rating"
ACTION_DESCRIPTION = "Rate a Rosetta answer; stored by the agent's feedback store only"
# sha256 of rating_action.py (a test pins it): deploy.sh passes only the Pipe's hash.
ACTION_SHA256 = "b50153f36a7f6a5ce610e8f22d806863c78fe4e537101059b1406a041167714f"
# The menu of models as the Pipe reads it (docs_pipe.py MENU_ENV); the chart sets both for this container.
MENU_ENV = "RAG_MENU"
# The entry whose grants a menu entry takes over: who may ask at Rosetta - Medium may use each model.
GRANTS_OF = f"{PIPE_ID}.standard"
# In a row's meta: the grants this installer gave it last. While the row still has them, it follows GRANTS_OF; once a
# run found others there, this is empty and the grants are an admin's for good.
GIVEN = "mainframe_rag_grants"
NOBODY = ("Notice: no group may use Rosetta \N{EN DASH} Medium or a model of the menu yet, so only admins see a model. Grant it "
          "(docs/deploy.md#owui-model-rows) and deploy again")
MOUNT = Path("/opt/rosetta/openwebui")
CERT = Path("/etc/tls/private/tls.crt")
HOST = "127.0.0.1"
PORT = 8443
TIMEOUT_S = 30


class ProvisionError(Exception):
    """A fixed, operator-facing refusal (never carries response text)."""


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def leaf_der(pem_text: str) -> bytes:
    begin = "-----BEGIN CERTIFICATE-----"
    end = "-----END CERTIFICATE-----"
    start = pem_text.find(begin)
    stop = pem_text.find(end, start)
    if start < 0 or stop < 0:
        raise ProvisionError("serving certificate is missing or not PEM")
    return ssl.PEM_cert_to_DER_cert(pem_text[start:stop + len(end)])


class Client:
    """HTTPS to this pod's own listener, pinned to its serving certificate."""

    def __init__(self, key: str, pinned_der: bytes, host: str = HOST, port: int = PORT) -> None:
        self._key = key
        self._pinned = pinned_der
        self._host = host
        self._port = port

    def _connect(self) -> http.client.HTTPSConnection:
        context = ssl.create_default_context()
        # Hostname and chain are replaced by an exact pin of the pod's own leaf.
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        conn = http.client.HTTPSConnection(self._host, self._port, timeout=TIMEOUT_S,
                                           context=context)
        try:
            conn.connect()
        except OSError:
            conn.close()
            raise ProvisionError("Open WebUI is unreachable on 127.0.0.1:8443") from None
        sock = conn.sock
        peer = sock.getpeercert(binary_form=True) if isinstance(sock, ssl.SSLSocket) else None
        if peer != self._pinned:
            conn.close()
            raise ProvisionError("the listener on 127.0.0.1:8443 does not present this pod's "
                                 "serving certificate; the admin key was not sent")
        return conn

    def call(self, method: str, path: str,
             body: dict | None = None) -> tuple[int, dict | list | None]:
        conn = self._connect()
        try:
            headers = {"Authorization": f"Bearer {self._key}", "Accept": "application/json"}
            payload = None
            if body is not None:
                payload = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=payload, headers=headers)
            response = conn.getresponse()
            raw = response.read()
            status = response.status
        except (OSError, http.client.HTTPException):
            raise ProvisionError(f"{method} {path} failed: Open WebUI is unreachable") from None
        finally:
            conn.close()
        if status != 200:
            return status, None
        try:
            document = json.loads(raw)
        except ValueError:
            raise ProvisionError(f"{method} {path} returned a non-JSON body") from None
        return status, document if isinstance(document, (dict, list)) else None


LIST_PATH = "/api/v1/functions/list"
# The repository Function set: id -> Open WebUI type, and the word in messages.
KINDS = {PIPE_ID: "pipe", ACTION_ID: "action"}
LABELS = {PIPE_ID: "Pipe", ACTION_ID: "Action"}


def _listing(client: Client) -> dict[str, str]:
    """{id: type} from the admin-only listing, which alone decides presence: v0.13.4 answers 401
    for an absent Function too, but the listing's 401/403 can only be the key's refusal. Any
    other Function is refused, since every Function can read the user's tokens (ADR-0007 V2)."""
    status, document = client.call("GET", LIST_PATH)
    if status in (401, 403):
        raise ProvisionError(f"GET {LIST_PATH} refused the admin API key (HTTP {status})")
    if status != 200 or not isinstance(document, list):
        raise ProvisionError(f"cannot list Functions (HTTP {status})")
    if any(not isinstance(item, dict) or item.get("id") not in KINDS for item in document):
        raise ProvisionError("a Function other than the repository docs Pipe and rating Action is "
                             "installed; only the hash-checked repository Functions may exist "
                             "(Functions can read user tokens): remove it and re-run; nothing "
                             "was installed")
    listed = {str(item["id"]): str(item.get("type") or KINDS[item["id"]]) for item in document}
    for fid, kind in listed.items():
        if kind != KINDS[fid]:
            raise ProvisionError(f"Function {fid} is not a {KINDS[fid]}; remove it and re-run; "
                                 "nothing was installed")
    return listed


def _function(client: Client, fid: str) -> dict:
    """Read a Function the listing showed or the write just stored: any non-200
    here (v0.13.4 answers an absent Function with 401) is a failure."""
    status, document = client.call("GET", f"/api/v1/functions/id/{fid}")
    if status != 200 or not isinstance(document, dict):
        raise ProvisionError(f"cannot read Function {fid} (HTTP {status})")
    return document


def _stored_sha(document: dict) -> str:
    content = document.get("content")
    return sha256_hex(content.encode("utf-8")) if isinstance(content, str) else ""


def _switch_on(client: Client, fid: str, field: str, path: str, what: str) -> dict:
    """Toggle `field` on when it is off; toggles flip, so read the state first."""
    stored = _function(client, fid)
    if stored.get(field) is not True:
        status, _ = client.call("POST", f"/api/v1/functions/id/{fid}/{path}")
        if status != 200:
            raise ProvisionError(f"cannot make Function {fid} {what} (HTTP {status})")
        stored = _function(client, fid)
        if stored.get(field) is not True:
            raise ProvisionError(f"Function {fid} is not {what} after the switch")
    return stored


def _converge(client: Client, fid: str, form: dict, expected: str, listed: dict[str, str]) -> str:
    """Create or update one repository Function to its expected content, read it
    back by hash and kind, and return the action word."""
    current = _function(client, fid) if fid in listed else None
    if current is None:
        status, _ = client.call("POST", "/api/v1/functions/create", form)
        action = "installed"
    elif _stored_sha(current) != expected:
        status, _ = client.call("POST", f"/api/v1/functions/id/{fid}/update", form)
        action = "updated"
    else:
        status, action = 200, "unchanged"
    if status != 200:
        raise ProvisionError(f"cannot write Function {fid} (HTTP {status})")
    stored = _function(client, fid)
    if _stored_sha(stored) != expected:
        raise ProvisionError(f"stored Function {fid} does not match the repository "
                             f"{LABELS[fid]} after the write")
    if stored.get("type", KINDS[fid]) != KINDS[fid]:
        raise ProvisionError(f"Function {fid} is not a {KINDS[fid]} after the write")
    if fid not in _listing(client):
        raise ProvisionError(f"Function {fid} is missing from the listing after the write")
    _switch_on(client, fid, "is_active", "toggle", "active")
    return action


def provision(client: Client, source: str, expected: str, action: str | None = None) -> list[str]:
    """Converge the Functions to the repository set; return fixed status lines.
    `action` is the mounted rating Action, or None when ratings are off."""
    if sha256_hex(source.encode("utf-8")) != expected:
        raise ProvisionError("mounted docs Pipe does not match the repository file "
                             "(sha256 differs); nothing was installed")
    if action is not None and sha256_hex(action.encode("utf-8")) != ACTION_SHA256:
        raise ProvisionError("mounted rating Action does not match the repository file "
                             "(sha256 differs); nothing was installed")
    listed = _listing(client)
    form = {"id": PIPE_ID, "name": PIPE_NAME, "content": source,
            "meta": {"description": PIPE_DESCRIPTION, "manifest": {}}}
    pipe = _converge(client, PIPE_ID, form, expected, listed)
    lines = [f"docs Pipe {pipe}: Function {PIPE_ID} active, sha256 {expected}"]
    if action is not None:
        form = {"id": ACTION_ID, "name": ACTION_NAME, "content": action,
                "meta": {"description": ACTION_DESCRIPTION, "manifest": {}}}
        done = _converge(client, ACTION_ID, form, ACTION_SHA256, listed)
        # A Function-backed model shows only global Actions.
        _switch_on(client, ACTION_ID, "is_global", "toggle/global", "global")
        lines.append(f"rating Action {done}: Function {ACTION_ID} active and global, "
                     f"sha256 {ACTION_SHA256}")
    elif ACTION_ID in listed:
        status, _ = client.call("DELETE", f"/api/v1/functions/id/{ACTION_ID}/delete")
        if status != 200 or ACTION_ID in _listing(client):
            raise ProvisionError(f"cannot remove Function {ACTION_ID} (HTTP {status})")
        lines.append(f"rating Action removed: Function {ACTION_ID} (ratings are off)")
    return [*lines, PICKER_NOTICE] if pipe == "updated" else lines


def _grants(row: dict) -> list[list[str]]:
    """Who a row is granted to, in one order."""
    return sorted([str(grant.get(part)) for part in ("principal_type", "principal_id", "permission")]
                  for grant in row.get("access_grants") or [] if isinstance(grant, dict))


def _grant_ids(row: dict) -> list[str]:
    """Open WebUI gives each grant a new id at every write of a row's grants."""
    return sorted(str(grant.get("id")) for grant in row.get("access_grants") or [] if isinstance(grant, dict))


def _follows(row: dict) -> bool:
    """Whether the row has the grants that this installer gave it, and not an admin's. A run that stopped has noted what
    it was about to give: then the row has that, or still the very grants of before, by their ids. Without a grant
    there is no id to tell an untouched row from one that an admin closed, so it stays closed."""
    note, now = (row.get("meta") or {}).get(GIVEN), _grants(row)
    if isinstance(note, list):  # as the first form of this installer noted it, also [] where it had given nothing
        return bool(note) and now == note
    if not isinstance(note, dict) or not note:
        return False
    if "next" not in note:
        return now == note.get("grants")
    return now == note["next"] or bool(now) and (now, _grant_ids(row)) == (note.get("grants"), note.get("ids"))


def _model_rows(client: Client) -> dict[str, dict]:
    status, document = client.call("GET", "/api/v1/models/base")
    if status != 200 or not isinstance(document, list):
        raise ProvisionError(f"cannot list the model rows (HTTP {status})")
    return {str(row["id"]): row for row in document if isinstance(row, dict) and "id" in row}


def provision_menu(client: Client, menu: list[dict]) -> list[str]:
    """Converge one row for each model of the menu: its name, that it is shown, whether it reads images, and the
    grants of GRANTS_OF until an admin gives it others. No row is removed: a model that leaves the menu has no
    entry, so its row is not shown, and has its grants when it comes back."""
    if not menu:
        return []
    rows = _model_rows(client)
    source = _grants(rows.get(GRANTS_OF, {}))
    changed = 0
    for one in menu:
        rid = f"{PIPE_ID}.model.{one['id']}"
        row = rows.get(rid)
        meta = dict((row or {}).get("meta") or {})
        follows = row is None or _follows(row)
        want = {**meta, "hidden": meta.get("hidden") is True, GIVEN: {"grants": source} if follows else {},
                "capabilities": {**(meta.get("capabilities") or {}), "vision": one["images"] is True}}
        form = {"id": rid, "name": one["name"], "meta": want, "params": (row or {}).get("params") or {}}
        grants = [dict(zip(("principal_type", "principal_id", "permission"), grant)) for grant in source]  # noqa: B905
        writes = []
        if row is None:
            writes = [("create", {**form, "access_grants": grants})]
        else:
            # Open WebUI takes grants in a call of their own, so what is about to be given is noted before it.
            if follows and _grants(row) != source:
                note = {"grants": _grants(row), "ids": _grant_ids(row), "next": source}
                writes = [("model/update", {**form, "meta": {**want, GIVEN: note}}),
                          ("model/access/update", {"id": rid, "name": one["name"], "access_grants": grants})]
            if writes or (row.get("name"), meta) != (one["name"], want):
                writes.append(("model/update", form))
        for path, body in writes:
            status, _ = client.call("POST", f"/api/v1/models/{path}", body)
            if status != 200:
                raise ProvisionError(f"cannot write a model row of the menu (HTTP {status})")
        changed += bool(writes)
    stored = _model_rows(client)
    ids = [f"{PIPE_ID}.model.{one['id']}" for one in menu]
    if any(stored.get(rid, {}).get("name") != one["name"] for rid, one in zip(ids, menu)):  # noqa: B905
        raise ProvisionError("a model row of the menu is not as it was written")
    lines = [f"model menu: {len(menu)} entries ({changed} written, {len(menu) - changed} unchanged)"]
    return lines if any(_grants(stored[rid]) for rid in ids) else [*lines, NOBODY]


def _menu() -> list[dict]:
    try:
        menu = json.loads(os.environ.get(MENU_ENV) or "[]")
        if isinstance(menu, list) and all({"id", "name", "images"} <= set(one) for one in menu):
            return menu
    except (ValueError, TypeError):
        pass
    raise ProvisionError("the menu of models in this pod is not the one the chart writes")


def main(argv: list[str]) -> int:
    try:
        if len(argv) != 1 or len(argv[0]) != 64 or any(c not in "0123456789abcdef" for c in argv[0]):
            raise ProvisionError("usage: provision_pipe.py EXPECTED_SHA256 (admin API key on stdin)")
        key = sys.stdin.readline().strip()
        if not key:
            raise ProvisionError("no admin API key on stdin")
        try:
            source = (MOUNT / "docs_pipe.py").read_text(encoding="utf-8")
            pinned = leaf_der(CERT.read_text(encoding="ascii"))
            # Mounted only with ratings on (openwebui.ratings.enabled, else feedback.enabled).
            action_file = MOUNT / "rating_action.py"
            action = action_file.read_text(encoding="utf-8") if action_file.exists() else None
        except (OSError, UnicodeDecodeError, ValueError):
            raise ProvisionError("cannot read the mounted docs Pipe, rating Action or serving "
                                 "certificate") from None
        client, menu = Client(key, pinned, HOST, PORT), _menu()
        lines = provision(client, source, argv[0], action)
        for line in [*(line for line in lines if not menu or line != PICKER_NOTICE), *provision_menu(client, menu)]:
            print(line)
    except ProvisionError as exc:
        print(f"FAIL: docs Pipe provisioning refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
