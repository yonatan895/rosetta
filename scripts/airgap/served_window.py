#!/usr/bin/env python3
"""The context window the reasoning endpoint reports for each model, against the configured one.

Streamed on stdin into the running agent pod (preflight.sh), because the gateway is reachable
from there and the key lives there: python3 -I - BASE_URL_SHA256 MODEL WINDOW [MODEL WINDOW]...
Standard library only; the pod's own LLM_BASE_URL and LLM_API_KEY, one bounded GET /models, no redirect followed.

Prints one line of a closed vocabulary for each model, never endpoint text; one line stands for
all of them when the list itself could not be used:
  verified N           the endpoint reports a window N, not below the configured one
  smaller N            the endpoint reports a window N below the configured one
  unknown REASON [N]   nothing that settles it: other-endpoint, no-answer, not-listed,
                       not-reported or input-limit (models_report.py puts each in words)

Only max_model_len, which a vLLM server reports about itself, settles the window. LiteLLM's
max_input_tokens can come from its table of public models, by the alias alone, and its
max_output_tokens caps one answer: neither is the window, nor are both together. The input limit
is passed on as a number to look at.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import sys
import urllib.error
import urllib.request

TIMEOUT_S = 10  # the whole question, not one read of it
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

    def least(field: str) -> tuple[int, bool]:
        """The smallest number the model's cards give, 0 for none, and whether every card gives one."""
        values = [card.get(field) for card in cards]
        good = [value for value in values if type(value) is int and 0 < value < 10**12]
        return min(good, default=0), len(good) == len(cards)

    served, everywhere = least("max_model_len")
    if served and served < window:
        return f"smaller {served}"
    if served and everywhere:
        return f"verified {served}"
    most, _ = least("max_input_tokens")
    return f"unknown input-limit {most}" if most else "unknown not-reported"


def _too_long(_signal: int, _frame: object) -> None:
    raise TimeoutError


def main(argv: list[str]) -> int:
    base, asked = argv[0], list(zip(argv[1::2], argv[2::2]))  # noqa: B905
    url = os.environ.get("LLM_BASE_URL", "")
    if hashlib.sha256(url.encode()).hexdigest() != base:
        print("unknown other-endpoint")
        return 0
    headers = {"Accept": "application/json"}
    if os.environ.get("LLM_API_KEY"):
        headers["Authorization"] = "Bearer " + os.environ["LLM_API_KEY"]
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    signal.signal(signal.SIGALRM, _too_long)
    signal.alarm(TIMEOUT_S)
    try:
        request = urllib.request.Request(url.rstrip("/") + "/models", headers=headers)
        with opener.open(request, timeout=TIMEOUT_S) as response:
            raw = response.read(MAX_BYTES + 1)
        document = json.loads(raw) if len(raw) <= MAX_BYTES else None
    except (OSError, ValueError, urllib.error.URLError):
        print("unknown no-answer")
        return 0
    finally:
        signal.alarm(0)
    for model, window in asked:
        print(judge(document, model, int(window)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
