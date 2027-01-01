"""Who may read which manuals: the site's file, which names the Open WebUI groups of each access label
(docs/deploy.md#manual-access; docs/adr/0037-document-access.md).

On the bastion this file runs alone, as site_map.py does, and prints the file as one line of JSON:

    python3 -I -B src/rosetta/manual_access_file.py manual-access.yaml

The agent and the worker of goals read that JSON from their environment through the same `load`, so there is
one set of rules. A refusal names the place in the file, never a group."""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Sequence
from typing import Any

try:
    from rosetta.site_map import Refused, print_json
except ModuleNotFoundError:
    # Run as a file (`python3 -I`): search sibling after stdlib.
    sys.path.append(os.path.dirname(os.path.abspath(__file__)))
    from site_map import Refused, print_json  # type: ignore[no-redef]

# As the ingest writes a label (ingest/access_labels.py) and the *_TOOL_GROUPS keys a group; tests compare them.
LABEL = re.compile(r"[a-z0-9][a-z0-9-]{0,31}", re.ASCII)
GROUP = re.compile(r"""[^\s,"'$](?:[^,"'$\t\r\n]{0,118}[^\s,"'$])?""")


def _groups(names: Any, at: str) -> None:
    if not isinstance(names, list) or not names:
        raise Refused(f"{at} must be a list of at least one group")
    for number, name in enumerate(names, 1):
        if not isinstance(name, str) or not GROUP.fullmatch(name) or not name.isprintable():
            raise Refused(f"{at}, entry {number}: no group name; write it in single quotes, without blanks at its ends and "
                          "without a comma, a quote or a dollar sign in it")
    if len(set(names)) < len(names):
        raise Refused(f"{at} names a group twice")


def load(data: Any) -> dict[str, Any]:
    """The file's plain data, `everything` and `labels`, or `Refused`."""
    if not isinstance(data, dict) or not {"everything"} <= data.keys() <= {"everything", "labels"}:
        raise Refused("it must have everything, may have labels, and has no other key")
    _groups(data["everything"], "everything")
    labels = data.get("labels", {})
    if not isinstance(labels, dict):
        raise Refused("labels must give each label its groups")
    for number, (label, names) in enumerate(labels.items(), 1):
        if not LABEL.fullmatch(label):
            raise Refused(f"labels, entry {number}: no label (docs/ingest.md#access-labels)")
        _groups(names, f"labels.{label}")
    return {"everything": data["everything"], "labels": labels}


def load_json(text: str) -> dict[str, Any]:
    """The file as `main` prints it and the environment of the agent holds it."""
    return load(json.loads(text))


def main(argv: Sequence[str]) -> int:
    return print_json(argv[0], "MANUAL_ACCESS_FILE", load)[0]


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
