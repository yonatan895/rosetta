"""Requests of an operator to the agent, from a shell in its pod, while readers are limited (docs/deploy.md#manual-access).

    python3 -m rosetta.tools.signed [--as GROUP] http://localhost:8080/v1/search '{"query": "a few words"}'

It prints the answer. Without `--as` it asks as a group that reads everything; with it, as somebody who is in that group
only, so an operator can see what a group gets before its members sign in. Who can run this holds the key of the signed
groups already. Without the limit the request is the plain one."""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlsplit

from rosetta.agent.user_groups import HEADER, statement
from rosetta.manual_access_file import load_json


def signed(url: str, body: Any = None, *, group: str | None = None) -> tuple[bytes | None, dict[str, str]]:
    """The content and the headers of one request to `url`: a GET without a `body`, else a POST."""
    content = None if body is None else json.dumps(body).encode()
    headers = {} if content is None else {"Content-Type": "application/json"}
    if access := os.environ.get("MANUAL_ACCESS"):
        parts = urlsplit(url)
        target = f"{parts.path}?{parts.query}" if content is None else parts.path
        headers[HEADER.decode()] = statement(
            os.environ["GROUP_STATEMENT_KEY"].strip().encode(), [group or load_json(access)["everything"][0]], target, content or b"")
    return content, headers


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="rosetta.tools.signed")
    parser.add_argument("--as", dest="group")
    parser.add_argument("url")
    parser.add_argument("body", nargs="?", type=json.loads)
    asked = parser.parse_args(argv)
    request = urllib.request.Request(asked.url, *signed(asked.url, asked.body, group=asked.group))
    try:
        with urllib.request.urlopen(request, timeout=300) as answer:
            print(answer.read().decode())
    except urllib.error.HTTPError as refused:
        print(f"HTTP {refused.code} {refused.read().decode(errors='replace')}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
