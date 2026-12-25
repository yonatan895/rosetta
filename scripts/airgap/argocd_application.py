#!/usr/bin/env python3
"""The Argo CD Application of a namespace that sets ARGOCD_PROJECT (ADR-0016), and what Argo CD says of it.

  argocd_application.py build VALUES DIGEST ID [the flags of the Qdrant release's helm upgrade]
      Prints the Application: both charts at DIGEST, and one sync requested as ID. No second mapping of
      settings: VALUES (the application release's values file) goes in as text, so a null in it stays
      one, and each Helm flag becomes the Application field of the same meaning.
  argocd_application.py idle NAMESPACE       stdin: the live Application, or nothing
      Refuses one that deploys something else and one whose sync still runs.
  argocd_application.py synced APPLICATION   stdin: the live Application; APPLICATION: what was applied
      Exit 0: that sync ended and applied exactly those sources. Exit 3: not ended yet. Exit 1: it failed.
  argocd_application.py serving DIGEST       stdin: the live Application
      Refuses unless every object is in sync with the charts at DIGEST.
  argocd_application.py handover             stdin: oc get KINDS -o json --show-managed-fields
      For the way back to Helm: one line "kind/name PATCH" for each object that still names Argo CD as the
      owner of its fields. The patch makes Helm the owner and changes no field; a second run prints nothing.

Reads INTERNAL_REGISTRY, NAMESPACE, QDRANT_RELEASE, ARGOCD_PROJECT for build. Never prints a value of the
Application: only object names and Argo CD's own messages, cut."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

NAME = "rosetta"
QDRANT, APP = "charts/qdrant", "charts/rosetta"
LIMIT = 1200


class Refused(ValueError):
    """The fixed text of a refusal."""


def _source(path: str, digest: str, helm: dict) -> dict:
    return {"repoURL": f"oci://{os.environ['INTERNAL_REGISTRY']}/rosetta-charts", "targetRevision": digest,
            "path": path, "helm": {**helm, "skipTests": True}}


def _qdrant_helm(flags: list[str]) -> dict:
    parameters, files, texts = [], [], []
    if len(flags) % 2:
        raise ValueError("a Helm flag has no value")
    for flag, value in zip(flags[::2], flags[1::2]):  # noqa: B905  (Python 3.9 hosts)
        if flag == "-n":
            continue
        if flag == "-f" and value.startswith("charts/"):
            files.append("../" + value.removeprefix("charts/"))
        elif flag == "-f":
            texts.append(Path(value).read_text(encoding="utf-8"))
        elif flag in ("--set", "--set-string"):
            name, _, text = value.partition("=")
            parameters.append({"name": name, "value": text, **({"forceString": True} if flag == "--set-string" else {})})
        else:
            raise Refused(f"the Helm flag {flag} has no form in an Application")
    if len(texts) > 1:
        raise Refused("an Application takes one extra Qdrant values file")
    return {"releaseName": os.environ["QDRANT_RELEASE"], "valueFiles": files, "parameters": parameters,
            **({"values": texts[0]} if texts else {})}


def build(values: str, digest: str, sync_id: str, flags: list[str]) -> dict:
    namespace = os.environ["NAMESPACE"]
    return {
        "apiVersion": "argoproj.io/v1alpha1", "kind": "Application",
        "metadata": {"name": NAME, "namespace": namespace},
        "spec": {"project": os.environ["ARGOCD_PROJECT"],
                 "destination": {"server": "https://kubernetes.default.svc", "namespace": namespace},
                 "sources": [_source(QDRANT, digest, _qdrant_helm(flags)),
                             _source(APP, digest, {"releaseName": "mainframe-rag", "values": values})]},
        "operation": {"info": [{"name": "deploy", "value": sync_id}], "initiatedBy": {"username": "airgap-deploy"},
                      "sync": {"prune": True}},
    }


def _objects(items: list[dict], good: tuple[str, ...]) -> str:
    named = [f"{i.get('kind')}/{i.get('name')} {i.get('status')}" + (f" ({' '.join(str(i['message']).split())})" if i.get("message") else "")
             for i in items if i.get("status") not in good]
    return "; ".join(named)


def _conditions(status: dict) -> str:
    return "; ".join(" ".join(str(c.get("message", "")).split()) for c in status.get("conditions") or []
                     if str(c.get("type", "")).endswith("Error"))


def _plain(value: object) -> object:
    """value without its empty fields: the Application type drops them when it is stored."""
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items() if v not in ("", None, [], {}, False)}
    return [_plain(v) for v in value] if isinstance(value, list) else value


def _revisions(result: dict) -> list:
    return result.get("revisions") or [result.get("revision")]


def idle(live: dict, namespace: str) -> None:
    spec = live.get("spec") or {}
    paths = [source.get("path") for source in spec.get("sources") or [spec.get("source") or {}]]
    if paths != [QDRANT, APP] or (spec.get("destination") or {}).get("namespace") != namespace:
        raise Refused(f"Application {NAME} in namespace {namespace} deploys something else; nothing was changed")
    if ((live.get("status") or {}).get("operationState") or {}).get("phase") in ("Running", "Terminating"):
        raise Refused(f"Argo CD is still running a sync of Application {NAME}; wait for it to end, then run this again")


def synced(live: dict, applied: dict) -> tuple[int, str]:
    status = live.get("status") or {}
    state = status.get("operationState") or {}
    result = state.get("syncResult") or {}
    if ((state.get("operation") or {}).get("info") or []) != applied["operation"]["info"]:
        return 3, "Argo CD has not started this sync (does it watch this namespace, and is the project right?) " + _conditions(status)
    phase, failed = state.get("phase"), _objects(result.get("resources") or [], ("Synced", "Pruned", "PruneSkipped"))
    text = " ".join([str(phase), " ".join(str(state.get("message", "")).split()), failed])
    if phase in ("Running", "Terminating"):
        return 3, text
    if phase != "Succeeded":
        return 1, text
    want = applied["spec"]["sources"]
    if _revisions(result) != [source["targetRevision"] for source in want] or _plain(result.get("sources")) != _plain(want):
        return 1, "the sync applied other charts or values than this release's: someone else changed the Application"
    return 0, text


def serving(live: dict, digest: str) -> None:
    status = live.get("status") or {}
    sync = status.get("sync") or {}
    if set(_revisions(sync)) != {digest} or (status.get("operationState") or {}).get("phase") != "Succeeded":
        raise Refused("Argo CD's last sync is not this release's charts, or did not succeed")
    if sync.get("status") != "Synced":
        raise Refused("the cluster differs from the release: "
                      + (_objects(status.get("resources") or [], ("Synced",)) or _conditions(status) or str(sync.get("status"))))


def handover(listing: dict) -> list[str]:
    lines = []
    for item in listing["items"]:
        meta = item["metadata"]
        fields = meta.get("managedFields") or []
        if "_" in (meta.get("labels") or {}).get("app.kubernetes.io/instance", ""):
            continue  # an Application still deploys it
        kept, helm = [], any((f["manager"], f["operation"]) == ("helm", "Apply") for f in fields)
        for entry in fields:
            if entry["manager"] != "argocd-controller":
                kept.append(entry)
            elif not helm:  # renamed, not dropped: the API server ignores an empty list
                kept.append({**entry, "manager": "helm", "operation": "Apply"})
                helm = True
        if kept != fields:
            patch = {"metadata": {"resourceVersion": meta["resourceVersion"], "managedFields": kept}}
            lines.append(f"{item['kind'].lower()}/{meta['name']} {json.dumps(patch)}")
    return lines


def main(argv: list[str]) -> int:
    try:
        if argv[:1] == ["build"] and len(argv) >= 4:
            print(json.dumps(build(Path(argv[1]).read_text(encoding="utf-8"), argv[2], argv[3], argv[4:]), indent=1))
            return 0
        text = sys.stdin.read()
        live = json.loads(text) if text.strip() else None
        if argv[:1] == ["idle"] and len(argv) == 2:
            if live is not None:
                idle(live, argv[1])
            return 0
        if argv[:1] == ["synced"] and len(argv) == 2:
            if live is None:
                print("the Application could not be read")
                return 3
            code, answer = synced(live, json.loads(Path(argv[1]).read_text(encoding="utf-8")))
            print(answer.strip()[:LIMIT])
            return code
        if argv[:1] == ["serving"] and len(argv) == 2 and live is not None:
            serving(live, argv[1])
            return 0
        if argv == ["handover"] and live is not None:
            print("".join(f"{line}\n" for line in handover(live)), end="")
            return 0
    except Refused as exc:
        print(f"FAIL: {str(exc)[:LIMIT]}", file=sys.stderr)
        return 1
    except (ValueError, KeyError, TypeError, AttributeError, OSError):
        print("FAIL: the Application, or an input to it, could not be read", file=sys.stderr)
        return 2
    print("usage: argocd_application.py build VALUES DIGEST ID [flags] | idle NAMESPACE | synced APPLICATION | serving DIGEST"
          " | handover", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
