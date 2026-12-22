"""Grant each Team tool server to the groups the operator named (docs/deploy.md#tool-groups).

The operator names groups; Open WebUI v0.13.4 grants a tool server by group id. The `openwebui`
container starts through this file while a Team model is on: it reads Open WebUI's own group table,
writes the ids into TOOL_SERVER_CONNECTIONS and becomes the server given in its arguments.

A name with no group, or with two, grants nothing; so does a database that is missing or cannot be
read (the first start). Open WebUI admins reach a tool server whatever is granted, so a name that is
an admin role needs no group. A group created or renamed later counts from the next start.

    python3 /opt/rosetta/openwebui/tool_grants.py --check

prints, for the running server, which names are granted and which need a group or a restart; exit 1
when one does."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

GROUPS_ENV = "ROSETTA_TOOL_GROUPS"  # {"<connection id>": ["<group name>", ...]}
CONNECTIONS_ENV = "TOOL_SERVER_CONNECTIONS"
ADMIN_ROLES_ENV = "OAUTH_ADMIN_ROLES"  # comma-separated
ADMIN_ROLE = "no group has this name, and an admin role needs none"


def group_ids(database: Path) -> dict[str, list[str]] | None:
    """Every group id by name, None when the table cannot be read."""
    try:
        with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True, timeout=10)) as db:
            rows = db.execute('SELECT name, id FROM "group"').fetchall()
    except sqlite3.Error:
        return None
    found: dict[str, list[str]] = {}
    for name, ident in rows:
        found.setdefault(name, []).append(ident)
    return found


def state(name: str, ids: dict[str, list[str]] | None) -> str:
    if ids is None:
        return "Open WebUI's group table cannot be read"
    count = len(ids.get(name, []))
    return "one group" if count == 1 else ("no group has this name" if not count else "two groups have this name")


def granted(connections: list[dict], wanted: dict[str, list[str]], ids: dict[str, list[str]] | None) -> list[dict]:
    """The connections, each with a read grant for the one group of each of its names."""
    for connection in connections:
        names = wanted.get(connection["info"]["id"], [])
        connection["config"]["access_grants"] = [
            {"principal_type": "group", "principal_id": ids[name][0], "permission": "read"}
            for name in names if ids is not None and len(ids.get(name, [])) == 1]
    return connections


def report(wanted: dict[str, list[str]], ids: dict[str, list[str]] | None, running: list[dict]) -> list[str]:
    """One line for each source and name; `running` is what the server was started with."""
    admins = {role.strip() for role in os.environ.get(ADMIN_ROLES_ENV, "").split(",")}
    held = {connection["info"]["id"]: {grant["principal_id"] for grant in connection["config"]["access_grants"]}
            for connection in running}
    lines = []
    for source, names in wanted.items():
        known = {ids[name][0] for name in names if ids is not None and len(ids.get(name, [])) == 1}
        for name in names:
            if name in admins and ids is not None and name not in ids:
                lines.append(f"{source}: {name}: {ADMIN_ROLE}")
                continue
            found = state(name, ids)
            now = found == "one group" and (ids or {})[name][0] in held.get(source, set())
            lines.append(f"{source}: {name}: {found}, "
                         + ("granted" if now else "NOT granted"
                            + ("; restart Open WebUI to grant it" if found == "one group" else "")))
        if held.get(source, set()) - known:
            lines.append(f"{source}: the running server grants a group these names no longer mean; restart Open WebUI")
    return lines


def main(argv: list[str]) -> int:
    wanted = json.loads(os.environ[GROUPS_ENV])
    ids = group_ids(Path(os.environ["DATA_DIR"]) / "webui.db")
    if argv == ["--check"]:
        environ = Path("/proc/1/environ").read_bytes().split(b"\0")
        prefix = f"{CONNECTIONS_ENV}=".encode()
        running = json.loads(next(item for item in environ if item.startswith(prefix))[len(prefix):])
        lines = report(wanted, ids, running)
        print("\n".join(lines))
        return 0 if all(line.endswith((", granted", f": {ADMIN_ROLE}")) for line in lines) else 1
    connections = granted(json.loads(os.environ[CONNECTIONS_ENV]), wanted, ids)
    for line in report(wanted, ids, connections):
        print(f"tool_grants: {line}", file=sys.stderr, flush=True)
    os.environ[CONNECTIONS_ENV] = json.dumps(connections)
    return os.execvp("python3", ["python3", "-m", "uvicorn", *argv])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
