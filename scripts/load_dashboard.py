#!/usr/bin/env python3
"""Load the release's dashboard into OpenObserve (docs/observability.md#model-performance-dashboard).

Runs from /app/scripts inside the agent image, whose pod already reaches OpenObserve; standard
library only. Safe to repeat: a dashboard of the same title, in whatever folder a person moved it
to, is replaced in place and keeps its id and links, and two of the same title are refused, never
joined by a third. The credentials come on stdin (`email:password`). Every outcome is one fixed line
on stdout: never a credential, nor text OpenObserve sent.
"""
from __future__ import annotations

import argparse
import base64
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DASHBOARD = Path(__file__).resolve().parent / "dashboards" / "model_performance.json"
# The panel on the feedback service's clean-up, and the settings of the agent pod with which that
# service runs and the bundled collector reads it. Without them the panel would stay empty.
PURGE_PANEL, PURGE_PANEL_NEEDS = "mp_11", ("FEEDBACK_ENABLED", "METRICS_ENABLED")
API = "/api/default/dashboards"
TIMEOUT_S = 10
# The Service can take a moment to reach a pod that has just become ready.
TRIES, PAUSE_S = 3, 3


class LoadError(Exception):
    """The fixed line of a load that did not happen."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the credentials to another address: it is an error here."""

    def redirect_request(self, *args, **kwargs):
        return None


class OpenObserve:
    def __init__(self, url: str, login: str) -> None:
        self.url = url.rstrip("/")
        self.auth = "Basic " + base64.b64encode(login.encode()).decode()
        # No proxy from the environment: the address is a Service of this namespace.
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def call(self, method: str, path: str, query: dict, body: dict | None = None) -> dict:
        request = urllib.request.Request(
            f"{self.url}{path}?{urllib.parse.urlencode(query)}", method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": self.auth, "Content-Type": "application/json"})
        try:
            with self.opener.open(request, timeout=TIMEOUT_S) as reply:
                answer = json.load(reply)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise LoadError("OpenObserve refused the credentials of Secret openobserve-credentials") from None
            raise LoadError(f"OpenObserve answered HTTP {exc.code}") from None
        except (ValueError, http.client.HTTPException):
            raise LoadError("OpenObserve's answer is not readable") from None
        if not isinstance(answer, dict):
            raise LoadError("OpenObserve's answer is not readable")
        return answer


def shipped() -> dict:
    """The release's dashboard, as far as this deployment has data for it."""
    document = json.loads(DASHBOARD.read_text(encoding="utf-8"))
    if not all(os.environ.get(key) == "true" for key in PURGE_PANEL_NEEDS):
        for tab in document["tabs"]:
            tab["panels"] = [panel for panel in tab["panels"] if panel["id"] != PURGE_PANEL]
    return document


def existing(server: OpenObserve, title: str) -> list[dict]:
    """The dashboards of exactly this title. The title filter is what makes OpenObserve look in
    every folder (without it, only in "default"); it matches substrings, so compare here."""
    for attempt in range(TRIES):
        try:
            found = server.call("GET", API, {"title": title}).get("dashboards")
            break
        except OSError:
            if attempt == TRIES - 1:
                raise
            time.sleep(PAUSE_S)
    if not isinstance(found, list):
        raise LoadError("OpenObserve's answer is not readable")
    return [item for item in found if isinstance(item, dict) and item.get("title") == title]


def load(server: OpenObserve, document: dict) -> str:
    title = document["title"]
    same = existing(server, title)
    if len(same) > 1:
        raise LoadError(f'{len(same)} dashboards are titled "{title}": delete or rename all but one')
    if not same:
        server.call("POST", API, {"folder": "default"}, document)
        return f'OpenObserve dashboard "{title}": created'
    try:
        found, version, folder = same[0]["dashboard_id"], same[0]["hash"], same[0]["folder_id"]
    except KeyError:
        raise LoadError("OpenObserve's answer is not readable") from None
    server.call("PUT", f"{API}/{urllib.parse.quote(str(found), safe='')}",
                {"folder": folder, "hash": version}, {**document, "dashboardId": found})
    return f'OpenObserve dashboard "{title}": updated in place'


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument("--url", required=True)
    parser.add_argument("--auth-stdin", action="store_true", required=True,
                        help="read email:password as one line on stdin")
    args = parser.parse_args(argv)
    login = sys.stdin.readline().rstrip("\n")
    try:
        print(load(OpenObserve(args.url, login), shipped()))
    except LoadError as exc:
        print(exc)
        return 1
    except OSError:  # no connection, a timeout, or a file this image does not have
        print("OpenObserve did not answer")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
