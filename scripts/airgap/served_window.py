#!/usr/bin/env python3
"""The context window the reasoning endpoint reports for one model, against the configured one.

Streamed on stdin into the running agent pod (preflight.sh), because the gateway is reachable
from there and the key lives there: python3 -I - BASE_URL_SHA256 MODEL WINDOW. Standard library
only; the pod's own LLM_BASE_URL and LLM_API_KEY, one bounded GET /models, no redirect followed.

Prints one line of a closed vocabulary, never endpoint text:
  verified N           the endpoint reports a window N, not below the configured one
  smaller N            the endpoint reports a window N below the configured one
  unknown REASON [N]   nothing that settles it: other-endpoint, no-answer, not-listed,
                       not-reported or input-limit (models_report.py puts each in words)

vLLM reports the window as max_model_len. LiteLLM (v1.90.0 on) reports max_input_tokens and
max_output_tokens: together an upper bound of the window, so they can refute a larger one but
never verify one.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import urllib.error
import urllib.request

TIMEOUT_S = 10
MAX_BYTES = 1048576


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def judge(document: object, model: str, window: int) -> str:
    """The one line for a /models document."""
    data = document.get("data") if isinstance(document, dict) else None
    cards = [card for card in data if isinstance(card, dict) and card.get("id") == model] if isinstance(data, list) else []
    if not cards:
        return "unknown not-listed"

    def tokens(field: str) -> int | None:
        value = cards[0].get(field)
        return value if type(value) is int and 0 < value < 10**12 else None

    served = tokens("max_model_len")
    if served is not None:
        return f"{'smaller' if served < window else 'verified'} {served}"
    most, output = tokens("max_input_tokens"), tokens("max_output_tokens")
    if most is None:
        return "unknown not-reported"
    if output is not None and most + output < window:
        return f"smaller {most + output}"
    return f"unknown input-limit {most}"


def main(argv: list[str]) -> int:
    base, model, window = argv[0], argv[1], int(argv[2])
    url = os.environ.get("LLM_BASE_URL", "")
    if hashlib.sha256(url.encode()).hexdigest() != base:
        print("unknown other-endpoint")
        return 0
    headers = {"Accept": "application/json"}
    if os.environ.get("LLM_API_KEY"):
        headers["Authorization"] = "Bearer " + os.environ["LLM_API_KEY"]
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    try:
        request = urllib.request.Request(url.rstrip("/") + "/models", headers=headers)
        with opener.open(request, timeout=TIMEOUT_S) as response:
            raw = response.read(MAX_BYTES + 1)
        document = json.loads(raw) if len(raw) <= MAX_BYTES else None
    except (OSError, ValueError, urllib.error.URLError):
        print("unknown no-answer")
        return 0
    print(judge(document, model, window))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
