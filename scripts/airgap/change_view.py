#!/usr/bin/env python3
"""What a deploy would change, and what differs in the cluster (docs/deploy.md#one-command,
docs/deploy.md#drift-check). Reads manifests from files and stdin, contacts nothing.

  change_view.py redact                     stdin: a manifest (helm get manifest)
      The same objects with every value of a Secret taken out, so that none reaches a file.
  change_view.py objects MANIFEST           The manifest without Secrets, hooks and Pods, for the client.
  change_view.py revision                   stdin: helm get metadata -o json. "revision N, STATUS"
  change_view.py changes RECORDED RENDER    What Helm recorded against what this release renders:
      + object added, - object removed, ~ field changed. Of a Secret only its data names are compared.
  change_view.py declared RECORDED          stdin: the live objects (get -f ... -o json)
      Each field that RECORDED declares, against the live object. A field that is only live (a default, a
      status, what a webhook adds) is never reported; a resource amount is compared as an amount.

Exit 0: no difference. Exit 3: differences, one line each. Exit 2: an input could not be read.
Values are cut, a value that may be a credential is never shown, and of a text only its line counts are."""
from __future__ import annotations

import difflib
import json
import re
import sys
from decimal import Decimal, InvalidOperation

import yaml

EXIT_DIFFERENT = 3
EXIT_UNREADABLE = 2
VALUE_LIMIT = 90
LIST_KEYS = ("mountPath", "name", "containerPort", "port")
QUANTITY_FIELDS = {"requests", "limits", "storage", "sizeLimit"}
UNITS = {"n": Decimal("1e-9"), "u": Decimal("1e-6"), "m": Decimal("1e-3"), "": Decimal(1),
         **{unit: Decimal(1000) ** power for power, unit in enumerate("kMGTPE", 1)},
         **{unit + "i": Decimal(1024) ** power for power, unit in enumerate("KMGTPE", 1)}}
CREDENTIAL = re.compile(r"(?i)(password|passwd|secret|token|api[-_]?key|headers|credential)s?$")
HIDDEN = "(not shown)"
ABSENT = object()

Path = tuple  # of field names; a one-element tuple in it is the name of a list's element


def objects_of(text: str) -> dict:
    """(kind, name) -> object, without hooks (Helm's tests are never applied by a deploy)."""
    found = {}
    for doc in yaml.safe_load_all(text):
        if doc is None:
            continue
        meta = doc.get("metadata") or {}
        if "helm.sh/hook" in (meta.get("annotations") or {}):
            continue
        found[(doc["kind"], meta["name"])] = doc
    return found


def redacted(doc: dict) -> dict:
    if doc.get("kind") != "Secret":
        return doc
    names = {**(doc.get("data") or {}), **(doc.get("stringData") or {})}
    return {**{key: value for key, value in doc.items() if key != "stringData"}, "data": dict.fromkeys(names, HIDDEN)}


def leaves(value: object, path: Path = ()) -> dict:
    """Path -> value for every field that holds one. A list of objects is keyed by the name of each."""
    out: dict = {}
    if isinstance(value, dict) and value:
        for key, item in value.items():
            out.update(leaves(item, (*path, str(key))))
    elif isinstance(value, list) and value and all(isinstance(item, dict) for item in value):
        key = next((key for key in LIST_KEYS if len({str(item.get(key)) for item in value if key in item}) == len(value)), "")
        for index, item in enumerate(value):
            out.update(leaves(item, (*path, (str(item[key]) if key else str(index),))))
    else:
        out[path] = value
    return out


def fields(doc: dict) -> dict:
    """The compared fields. Not: what names the object, its status, and the hash of a Secret that a
    render outside the cluster fills with new random keys."""
    return {path: value for path, value in leaves({k: v for k, v in doc.items() if k not in ("apiVersion", "kind", "status")}).items()
            if path not in (("metadata", "name"), ("metadata", "namespace"), ("metadata", "creationTimestamp"))
            and path[-1] != "checksum/secret"}


def amount(value: object) -> Decimal | None:
    match = re.fullmatch(r"([0-9.]+(?:[eE][+-]?[0-9]+)?)([numkMGTPE]?|[KMGTPE]i)", str(value))
    if isinstance(value, bool) or match is None:
        return None
    try:
        return Decimal(match[1]) * UNITS[match[2]]
    except InvalidOperation:
        return None


def same(path: Path, ours: object, theirs: object) -> bool:
    if ours == theirs and isinstance(ours, bool) == isinstance(theirs, bool):
        return True
    if theirs is ABSENT:
        return ours is None or ours is False or ours in ("", [], {}, 0)
    if QUANTITY_FIELDS & {part for part in path if isinstance(part, str)}:
        a, b = amount(ours), amount(theirs)
        return a is not None and a == b
    return False


def shown_path(path: Path) -> str:
    text = ""
    for part in path:
        if isinstance(part, tuple):
            text += f"[{part[0]}]"
        else:
            text += ("." if text else "") + part
    return json.dumps(text, ensure_ascii=False)[1:-1]


def shown(path: Path, value: object) -> str:
    if value is ABSENT:
        return "(absent)"
    # The field's own name, or for a variable's value the variable's.
    names = [part[0] if isinstance(part, tuple) else part for part in path[-2:]]
    if any(CREDENTIAL.search(name) for name in names) and path[-1] not in ("name", "key", "secretName"):
        return HIDDEN
    text = value if isinstance(value, str) else json.dumps(value, default=str, ensure_ascii=False)
    text = json.dumps(re.sub(r"(?<=://)[^/@\s]*@", "***@", text), ensure_ascii=False)[1:-1]
    return (text if len(text) <= VALUE_LIMIT else text[:VALUE_LIMIT] + "...") or '""'


def difference(path: Path, before: object, after: object, words: tuple[str, str] = ("", " -> ")) -> str:
    if any(isinstance(value, str) and "\n" in value for value in (before, after)):
        a, b = (value.splitlines() if isinstance(value, str) else [] for value in (before, after))
        moves = [line[0] for line in difflib.ndiff(a, b) if line[0] in "+-"] if max(len(a), len(b)) < 2000 else None
        counts = "text differs" if moves is None else f"text, {moves.count('-')} lines out, {moves.count('+')} lines in"
        return f"{shown_path(path)}: {counts}"
    return f"{shown_path(path)}: {words[0]}{shown(path, before)}{words[1]}{shown(path, after)}"


def changes(recorded: dict, render: dict) -> list[str]:
    out = []
    for key in sorted(recorded.keys() | render.keys()):
        where = f"{key[0]}/{key[1]}"
        if key not in recorded:
            out.append(f"+ {where}")
        elif key not in render:
            kept = ((recorded[key].get("metadata") or {}).get("annotations") or {}).get("helm.sh/resource-policy") == "keep"
            out.append(f"- {where}" + (" (leaves the release; the object itself is kept)" if kept else " (removed from the namespace)"))
        else:
            before, after = fields(redacted(recorded[key])), fields(redacted(render[key]))
            out += [f"~ {where} {difference(path, before.get(path, ABSENT), after.get(path, ABSENT))}"
                    for path in sorted(before.keys() | after.keys(), key=shown_path)
                    if not same(path, before.get(path, ABSENT), after.get(path, ABSENT))
                    and not same(path, after.get(path, ABSENT), before.get(path, ABSENT))]
    return out


def declared(recorded: dict, live: dict) -> list[str]:
    out = []
    for key, doc in sorted(recorded.items()):
        where = f"{key[0]}/{key[1]}"
        if key[0] == "Secret":
            continue
        if key not in live:
            out.append(f"! {where} is missing")
            continue
        now = fields(live[key])
        out += [f"! {where} {difference(path, value, now.get(path, ABSENT), ('recorded ', ', live '))}"
                for path, value in sorted(fields(doc).items(), key=lambda item: shown_path(item[0]))
                if not same(path, value, now.get(path, ABSENT))]
    return out


def main(argv: list[str]) -> int:
    def read(path: str) -> dict:
        with open(path, encoding="utf-8") as handle:
            return objects_of(handle.read())

    try:
        if argv == ["redact"]:
            docs = [redacted(doc) for doc in objects_of(sys.stdin.read()).values()]
            print(yaml.safe_dump_all(docs, allow_unicode=True, sort_keys=False), end="")
            return 0
        if argv[:1] == ["objects"]:
            docs = [doc for (kind, _), doc in read(argv[1]).items() if kind != "Secret"]
            print(yaml.safe_dump_all(docs, allow_unicode=True, sort_keys=False), end="")
            return 0
        if argv == ["revision"]:
            record = json.loads(sys.stdin.read())
            status = record["status"] if re.fullmatch(r"[a-z-]{1,40}", record["status"]) else "unreadable"
            print(f"revision {int(record['revision'])}, {status}" + ("" if status == "deployed" else ": the last deploy did not complete"))
            return 0
        if argv[:1] == ["changes"]:
            lines = changes(read(argv[1]), read(argv[2]))
        else:
            text = sys.stdin.read().strip()
            answer = json.loads(text) if text else {"items": []}
            items = answer.get("items", [answer])
            lines = declared(read(argv[1]), {(item["kind"], item["metadata"]["name"]): item for item in items})
    except (yaml.YAMLError, ValueError, KeyError, TypeError, AttributeError, IndexError, OSError):
        print("FAIL: a manifest or the live objects could not be read; nothing was compared", file=sys.stderr)
        return EXIT_UNREADABLE
    for line in lines:
        print("    " + line)
    return EXIT_DIFFERENT if lines else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
