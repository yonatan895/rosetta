"""The operator's table of who may read the manuals (docs/deploy.md#manual-access-table): the site's file beside what the serving
index and Open WebUI have. `show_manual_access` in common.sh gives the checked file as the argument, and on stdin the lines
`LABELS {label: documents}` or `DOCUMENTS [id, ...]` (legacy_layout.py) and `GROUPS [name, ...]`. A line that is not there is said,
never taken for an empty one. Standard library only."""

from __future__ import annotations

import json
import sys
from collections import Counter
from collections.abc import Iterator
from typing import Any


def _quoted(names: list[str]) -> str:
    return ", ".join(f"'{name}'" for name in names)


def table(access: dict[str, Any], held: dict[str, Any]) -> Iterator[str]:
    if "DOCUMENTS" in held:
        yield from held["DOCUMENTS"]
        yield f"{len(held['DOCUMENTS'])} documents"
        return
    granted: dict[str, list[str]] = access.get("labels", {})
    yield f"==> Who may read the manuals: every document for {_quoted(access['everything'])}; else by label:"
    if "LABELS" not in held:
        yield "    NOTE: the labels of the serving index could not be read: no agent pod, no index or no connection"
    counted: dict[str, int] = held.get("LABELS", {})
    for label in sorted({*counted, *granted} - {""}):
        readers = _quoted(granted[label]) if label in granted else "nobody else: the file does not name this label"
        none = "" if label in counted or "LABELS" not in held else "; NOTE: no document has this label"
        yield f"    {label}: {counted.get(label, '?' if 'LABELS' not in held else 0)} documents, {readers}{none}"
    if counted.get(""):
        yield f"    NOTE: {counted['']} documents have passages without a label, which nobody can read"
    if "GROUPS" not in held:
        yield "    NOTE: the groups of Open WebUI could not be read"
        return
    there = Counter(held["GROUPS"])
    for name in sorted({*access["everything"], *(name for names in granted.values() for name in names)} - there.keys()):
        yield f"    NOTE: Open WebUI has no group '{name}', so nobody is in it: an admin creates it under exactly this name"
    for name in sorted(name for name, times in there.items() if times > 1):
        yield f"    NOTE: Open WebUI has {there[name]} groups '{name}': none of their members gets an answer until one is left"


def main(argv: list[str]) -> int:
    lines = (line.partition(" ") for line in sys.stdin)
    held = {word: json.loads(rest) for word, _, rest in lines if word in ("LABELS", "DOCUMENTS", "GROUPS")}
    print("\n".join(table(json.loads(argv[0]), held)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
