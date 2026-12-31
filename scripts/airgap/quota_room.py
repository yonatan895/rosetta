#!/usr/bin/env python3
"""Whether the namespace's quotas hold this release with the pod of the site's tools (docs/deploy.md#site-tools-quota).

  quota_room.py DIR

DIR holds what kubectl gave: quota-live.json (quotas, Deployments, StatefulSets, pods) and, on OpenShift, quota-over-namespaces.json;
and what the release will be: agent-rendered.yaml and qdrant-size-probe.yaml. Each workload needs what its pods will take beyond the present ones. The agent, which every release changes, also needs
one pod more, for a rollout begins with that; the one that a broken rollout left is it already. A workload that this release takes away, and a pod that is about to end, leave their room.

Exit 0: there is room, or no quota counts these pods. With too little room stdout says what is short: exit 3 while the pod of the site's tools is
not in the namespace yet, 4 once it is. Another: not known, as soon as any part of the answer is missing.
"""

from __future__ import annotations

import json
import math
import sys
from collections.abc import Iterable, Mapping
from fractions import Fraction
from pathlib import Path
from typing import Any

import yaml

RELEASE, AGENT, SITE_POD = "mainframe-rag", "rag-agent", "rag-site-tools"
UNITS = {"n": Fraction(1, 10**9), "u": Fraction(1, 10**6), "m": Fraction(1, 1000), "k": Fraction(10**3),
         **{unit: Fraction(1000**power) for power, unit in enumerate("MGTPE", 2)},
         **{unit + "i": Fraction(1024**power) for power, unit in enumerate("KMGTPE", 1)}}
# A quota's short names, and those that count what a pod asks for.
SHORT = {"cpu": "requests.cpu", "memory": "requests.memory", "ephemeral-storage": "requests.ephemeral-storage", "count/pods": "pods"}
Room = dict[str, Fraction]


def amount(raw: object) -> Fraction:
    text = str(raw)
    unit = next((one for one in sorted(UNITS, key=len, reverse=True) if text.endswith(one)), "")
    return Fraction(text[:len(text) - len(unit)]) * UNITS.get(unit, Fraction(1))


def total(parts: Iterable[Mapping[str, Fraction]]) -> Room:
    added: Room = {}
    for part in parts:
        for name, value in part.items():
            added[name] = added.get(name, Fraction(0)) + value
    return added


def times(size: Mapping[str, Fraction], number: int) -> Room:
    return {name: value * number for name, value in size.items()}


def of_pod(spec: Mapping[str, Any]) -> Room:
    """What a quota counts for one pod. Its first containers run one after the other, unless they stay beside the others."""
    def of(container: Mapping[str, Any]) -> Room:
        has = container.get("resources") or {}
        limits, requests = has.get("limits") or {}, has.get("requests") or {}
        return {**{f"limits.{name}": amount(value) for name, value in limits.items()},
                **{f"requests.{name}": amount(value) for name, value in {**limits, **requests}.items()}}

    first = spec.get("initContainers") or []
    size = total(of(one) for one in [*spec["containers"], *(one for one in first if one.get("restartPolicy") == "Always")])
    for one in first:
        for name, value in of(one).items():
            size[name] = max(value, size.get(name, Fraction(0)))
    return {**size, "pods": Fraction(1)}


def none_may_be_missing(workload: Mapping[str, Any], replicas: int) -> bool:
    """Whether a rollout ends no pod before a new one is ready (Kubernetes' default: 25 % may be missing)."""
    missing = ((workload["spec"].get("strategy") or {}).get("rollingUpdate") or {}).get("maxUnavailable", "25%")
    return replicas > 0 and (math.floor(replicas * int(missing[:-1]) / 100) if isinstance(missing, str) and missing.endswith("%") else int(missing)) == 0


def counts(quota: Mapping[str, Any]) -> bool:
    """Whether its scopes take in the pods of a Deployment: they have no deadline, ask for something and name no priority."""
    spec = quota["spec"].get("quota") or quota["spec"]  # OpenShift's quota over several namespaces holds the usual one inside
    asked = [(scope, "Exists") for scope in spec.get("scopes") or []]
    asked += [(one["scopeName"], one["operator"]) for one in (spec.get("scopeSelector") or {}).get("matchExpressions") or []]
    return all(scope in ("NotTerminating", "NotBestEffort") or scope == "PriorityClass" and operator in ("NotIn", "DoesNotExist")
               for scope, operator in asked)


def shown(name: str, value: Fraction) -> str:
    if name == "pods" or name.endswith(".cpu"):
        return str(value) if value.denominator == 1 else f"{math.ceil(value * 1000)}m"
    whole = value / 2**30
    return f"{whole}Gi" if whole.denominator == 1 else f"{math.ceil(value / 2**20)}Mi"


def needs(live: Iterable[Mapping[str, Any]], render: Iterable[Mapping[str, Any]]) -> tuple[list[tuple[str, Room]], Room]:
    """What each workload takes beyond its present pods, and what the pods leave that are about to end."""
    live = list(live)
    pods = [one for one in live if one["kind"] == "Pod" and (one.get("status") or {}).get("phase") not in ("Succeeded", "Failed")]
    leaving = total(of_pod(one["spec"]) for one in pods if "deletionTimestamp" in one["metadata"])
    pods = [one for one in pods if "deletionTimestamp" not in one["metadata"]]

    def now(workload: Mapping[str, Any]) -> list[Room]:
        chosen = workload["spec"]["selector"]["matchLabels"].items()
        return [of_pod(one["spec"]) for one in pods if chosen <= (one["metadata"].get("labels") or {}).items()]

    parts: list[tuple[str, Room]] = []
    stays = set()
    for workload in render:
        name, replicas = workload["metadata"]["name"], int(workload["spec"].get("replicas", 1))
        stays.add((workload["kind"], name))
        size, here = of_pod(workload["spec"]["template"]["spec"]), now(workload)
        more = total([times(size, replicas), times(total(here), -1)])
        if name == AGENT and none_may_be_missing(workload, replicas):
            # At its fullest a rollout has all new pods and one of before, or all of before and one new.
            beside = {key: min(value, *(one.get(key, Fraction(0)) for one in here)) if here else value for key, value in size.items()}
            more = {key: max(value, Fraction(0)) for key, value in total([more, beside]).items()}
            name += " with one more pod during its rollout"
        parts.append((name, more))
    for workload in live:
        named = (workload["metadata"].get("annotations") or {}).get("meta.helm.sh/release-name")
        if workload["kind"] in ("Deployment", "StatefulSet") and named == RELEASE and (workload["kind"], workload["metadata"]["name"]) not in stays:
            parts.append((workload["metadata"]["name"], times(total(now(workload)), -1)))
    return parts, leaving


def short(live: list[dict[str, Any]], render: list[dict[str, Any]]) -> list[str]:
    parts, leaving = needs(live, render)
    needed = total(room for _, room in parts)
    lines = []
    for quota in live:
        if not quota["kind"].endswith("ResourceQuota") or not counts(quota):
            continue
        spec, status = quota["spec"].get("quota") or quota["spec"], quota["status"].get("total") or quota["status"]
        for named in sorted({**(spec.get("hard") or {}), **(status.get("hard") or {})}):
            name = SHORT.get(named, named)
            if name not in needed:
                continue
            need, hard = needed[name], status["hard"][named]  # one that is not counted yet is not known
            free = amount(hard) - amount(status["used"][named]) + leaving.get(name, Fraction(0))
            if need > 0 and need > free:
                takes = ", ".join(f"{shown(name, room[name])} for {what}" for what, room in parts if room.get(name, 0) > 0)
                lines.append(f"  Quota {quota['metadata']['name']}, {named}: {shown(name, need - free)} short. Of {shown(name, amount(hard))} "
                             f"{shown(name, max(free, Fraction(0)))} are free, and this release takes {shown(name, need)} more ({takes})")
    return lines


def main(argv: list[str]) -> int:
    try:
        folder = Path(argv[0])
        live = json.loads((folder / "quota-live.json").read_text(encoding="utf-8"))["items"]
        over = folder / "quota-over-namespaces.json"
        if over.is_file() and over.stat().st_size:
            live += json.loads(over.read_text(encoding="utf-8"))["items"]
        render = [one for name in ("agent-rendered.yaml", "qdrant-size-probe.yaml") for one in yaml.safe_load_all((folder / name).read_text(encoding="utf-8"))
                  if one and one.get("kind") in ("Deployment", "StatefulSet")]
        lines = short(live, render)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, yaml.YAMLError):
        return 2
    print("\n".join(lines))
    there = any((one["kind"], one["metadata"]["name"]) == ("Deployment", SITE_POD) for one in live)
    return (4 if there else 3) if lines else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
