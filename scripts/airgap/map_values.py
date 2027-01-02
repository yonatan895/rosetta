#!/usr/bin/env python3
"""Map the resolved operator environment to first-party Helm release values.

Reads the exported, already-resolved environment (common.sh owns aliases,
precedence and airgap.env loading) and the site files its keys name; it never
parses airgap.env. A key's place in the chart is its row's (key_table.py): build_values adds
only what follows from more than one key. Emits stdlib-only deterministic YAML.
Fail-closed with "FAIL: ..." for everything that is refused; never prints secrets."""

from __future__ import annotations

import json
import os
import re
import sys
import typing
from collections.abc import Iterator, Mapping
from pathlib import Path

try:
    from scripts.airgap import decompiler_image, key_forms, limits_file, model_config, systems_file, tunables
    from scripts.airgap.key_values import Check, Keys, block, names_at, own, refusals, require, rule
except ModuleNotFoundError:
    # Direct bastion-script execution.
    sys.path.append(os.path.dirname(os.path.abspath(__file__)))
    import decompiler_image  # type: ignore[no-redef]
    import key_forms  # type: ignore[no-redef]
    import limits_file  # type: ignore[no-redef]
    import model_config  # type: ignore[no-redef]
    import systems_file  # type: ignore[no-redef]
    import tunables  # type: ignore[no-redef]
    from key_values import (  # type: ignore[no-redef]
        Check,
        Keys,
        block,
        names_at,
        own,
        refusals,
        require,
        rule,
    )

DEFAULT_OUT = "dist/rosetta-release-values.yaml"


def die(*texts: str) -> typing.NoReturn:
    for text in texts:
        print(f"FAIL: {text}", file=sys.stderr)
    raise SystemExit(1)


# --- what only a render checks ---


@rule
def _release_is_named(keys: Keys) -> Iterator[str]:
    if not keys.given("INTERNAL_REGISTRY"):
        yield "INTERNAL_REGISTRY is not set (copy airgap.env.example to airgap.env)"
    if len(keys["NAMESPACE"]) > 63 or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", keys["NAMESPACE"]):
        yield "NAMESPACE must be a DNS label of at most 63 characters"
    if keys["IMAGE_SHA"] in ("", "HEAD"):
        yield "IMAGE_SHA must be the packed git SHA (see dist/MANIFEST.txt)"
    elif not re.fullmatch(r"[0-9a-f]{40}", keys["IMAGE_SHA"]):
        yield f"IMAGE_SHA must be a full git SHA (got {keys['IMAGE_SHA']!r})"
    if not keys.given("EMBED_MODEL_REVISION"):
        yield "EMBED_MODEL_REVISION is required for deploy/ingest (see airgap.env.example)"
    elif not keys["EMBED_MODEL_REVISION"].strip():
        yield "EMBED_MODEL_REVISION must be a non-blank immutable revision"
    if not keys.given("STORAGE_CLASS"):
        yield "STORAGE_CLASS is required (RWO block; NFS is refused)"


@rule
def _digests_are_whole(keys: Keys) -> Iterator[str]:
    """The manifest digests that the deploy/ingest identity check verified and exports as IMAGE_DIGEST_<ROLE>. Unset
    keeps the tag-only reference; a malformed one would render a reference that pins nothing."""
    for role in ("AGENT", "INGEST", *(("OPENWEBUI", "OPENWEBUI_PROXY") if keys["OPENWEBUI_ENABLED"] else ())):
        if not re.fullmatch(r"(?:sha256:[0-9a-f]{64})?", keys.raw.get(f"IMAGE_DIGEST_{role}", "")):
            yield f"IMAGE_DIGEST_{role} must be a sha256 manifest digest"


def _passed(*names: str) -> tuple[Check, Check]:
    """The checks of numbers that the deploy scripts always pass, so that none has a default here."""
    return own(*names), rule(lambda keys: [f"{name} must be a positive integer (got '')" for name in names if not keys.given(name)])


@rule
def _site_map_is_used(keys: Keys) -> Iterator[str]:
    """The site map, which common.sh has checked and turned into JSON (site_map.py)."""
    site_map = keys.raw.get("AIRGAP_SITE_MAP", "")
    if site_map and not (keys["TOOL_RESEARCH_GUIDANCE_ENABLED"] and keys["ZOS_READ_ENABLED"] and keys["TOOL_RESEARCH_ENABLED"]):
        yield ("SITE_MAP_FILE is set while nothing would use it: it needs TOOL_RESEARCH_ENABLED=true, "
               "ZOS_READ_ENABLED=true and TOOL_RESEARCH_GUIDANCE_ENABLED=true (docs/deploy.md#site-map)")
    elif site_map:
        systems_file.require_known_systems(keys.raw, site_map)


@rule
def _manual_access_fits(keys: Keys) -> Iterator[str]:
    """Who may read which manuals, which common.sh has checked and turned into JSON (manual_access_file.py). The chart repeats both rules."""
    access = keys.raw.get("AIRGAP_MANUAL_ACCESS", "")
    if access and not keys["OPENWEBUI_ENABLED"]:
        yield "MANUAL_ACCESS_FILE needs OPENWEBUI_ENABLED=true: only Open WebUI proves a user's groups, and without them nobody could read a manual"
    elif access and not {role for role in keys["OPENWEBUI_OIDC_ADMIN_ROLES"].split(",") if role} <= set(json.loads(access)["everything"]):
        yield ("MANUAL_ACCESS_FILE refused: every role in OPENWEBUI_OIDC_ADMIN_ROLES must be listed under everything, because an Open WebUI "
               "admin can put themselves into any group; names are not shown (docs/deploy.md#manual-access)")


def _idp_ca(values: Mapping[str, str]) -> str:
    """The IdP CA (an enterprise CA behind AD FS), added to the public trust stores in the pod. Checked
    whenever set; fixed texts, never path or content."""
    path = values.get("OPENWEBUI_IDP_CA_FILE", "")
    if not path:
        return ""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise ValueError("OPENWEBUI_IDP_CA_FILE is unreadable") from None
    if not text.strip():
        raise ValueError("OPENWEBUI_IDP_CA_FILE is blank")
    return key_forms.certificates("OPENWEBUI_IDP_CA_FILE", text)


def _route_ca(values: Mapping[str, str]) -> str:
    """The namespace service CA: the destination CA of the Open WebUI reencrypt Route."""
    if not Keys(values)["OPENWEBUI_ENABLED"]:
        return ""
    path = values.get("ROUTE_DESTINATION_CA_FILE", "")
    if not path:
        raise ValueError(
            "Open WebUI (on by default; opt out with OPENWEBUI_ENABLED=false) needs ROUTE_DESTINATION_CA_FILE "
            "pointing at the namespace service-CA bundle (Route rendering; "
            "a dry-run without Open WebUI needs no CA)")
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"ROUTE_DESTINATION_CA_FILE is unreadable: {exc}") from None
    if not text.strip():
        raise ValueError("ROUTE_DESTINATION_CA_FILE is blank")
    return text


OBSERVABILITY_CHECKS = (own("OTEL_EXPORTER_OTLP_ENDPOINT", "SERVICEMONITOR_ENABLED", "ZOS_READ_ENABLED", "TOOL_RESEARCH_ENABLED"),
                        model_config.monitor_has_metrics)


def observability() -> tuple[bool, str, bool]:
    """The one owner of (tracing, endpoint, deploy ServiceMonitor): the shell stages
    `eval` it (--bundle-decisions) and the chart gets the effective booleans, never
    a default to re-derive."""
    keys = Keys(os.environ)
    endpoint, monitor = keys["OTEL_EXPORTER_OTLP_ENDPOINT"], keys["SERVICEMONITOR_ENABLED"]
    # The same caller paths are closed while tool research lists a tool of a source that closes
    # them, a gateway's (ADR-0017 D4); a name outside the table is refused by the mapper.
    gateway_reads = keys["TOOL_RESEARCH_ENABLED"] and any(
        model_config.TOOL_RESEARCH_SOURCE_CLOSES_CALLERS.get(source, True) for source in model_config.research_sources(keys))
    # ADR-0012 D3(c) amendment: with z/OS reads on no monitoring namespace reaches
    # the agent port, so no ServiceMonitor is deployed; metrics stay on.
    return (endpoint is not None, endpoint or "", (keys["METRICS_ENABLED"] if monitor is None else monitor)
            and not keys["ZOS_READ_ENABLED"] and not gateway_reads)


# --- values that no release may set ---


def refuse_retired_values(values: dict) -> None:
    """ADR-0018: no release value may select the retired console Route or its sidecar
    (a patched mapper or a values overlay merged into this output). One fixed message."""
    if "enabled" in (values.get("route") or {}) or "oauthProxy" in (values.get("images") or {}):
        die("the release values set a retired chart value (route.enabled, images.oauthProxy.repository, "
            "images.oauthProxy.tag, images.oauthProxy.pullPolicy or images.oauthProxy.digest); no Route "
            "reaches the agent (ADR-0018): remove it")


def refuse_retired_ui_value(values: dict) -> None:
    """ADR-0018: no release value may select the removed operator console (a patched mapper
    or a values overlay merged into this output). One fixed message."""
    if "ui" in values:
        die("the release values set the retired chart value ui.enabled; the operator console was "
            "removed (ADR-0018): remove it")


def refuse_retired_role_values(values: dict) -> None:
    """No release value may select the role lists and the group id that the *_TOOL_GROUPS keys
    replaced: the chart no longer reads them, so an old list would silently mean nothing."""
    team = values.get("teamTools") or {}
    if "groupId" in team or any("approvedRoles" in (block or {}) for block in (
            team.get("splunk"), team.get("gitlab"), values.get("zosRead"))):
        die("the release values set a retired chart value (teamTools.groupId, teamTools.splunk.approvedRoles, "
            "teamTools.gitlab.approvedRoles or zosRead.approvedRoles); who may use a live source is "
            "tunables.agent.SPLUNK_TOOL_GROUPS, tunables.agent.GITLAB_TOOL_GROUPS and "
            "tunables.agent.ZOS_TOOL_GROUPS (docs/deploy.md#tool-groups)")


def refuse_retired_team_model_values(values: dict) -> None:
    """No release value may select the Team model or a second caller of a gateway."""
    team = values.get("teamTools") or {}
    if "model" in team or any(name in (team.get(gateway) or {}) for gateway in ("splunk", "gitlab")
                              for name in ("authMode", "idpEgress")):
        die("the release values set a retired chart value (teamTools.model.egress.cidrs, teamTools.model.egress.port, "
            "teamTools.splunk.authMode, teamTools.splunk.idpEgress.cidrs, teamTools.splunk.idpEgress.port, "
            "teamTools.gitlab.authMode, teamTools.gitlab.idpEgress.cidrs or teamTools.gitlab.idpEgress.port); the agent "
            "is the gateways' one caller (docs/deploy.md#one-agent): remove it")


def refuse_retired_condense_value(values: dict) -> None:
    """No release value may select the retired follow-up condensation toggle (a patched mapper
    or a values overlay merged into this output). One fixed message."""
    if "condenseEnabled" in ((values.get("models") or {}).get("reasoning") or {}):
        die("the release values set the retired chart value models.reasoning.condenseEnabled; "
            "follow-up anchoring (models.reasoning.followupAnchorEnabled) replaced query "
            "condensation: remove it")


_YAML_WORDS = frozenset({"y", "n", "yes", "no", "on", "off", "true", "false", "null"})  # not text for a YAML 1.1 reader


def emit_yaml(node, indent: int = 0) -> list[str]:
    """Deterministic restricted YAML: mappings (insertion-ordered), lists,
    strings (JSON double-quoted), integers, booleans. Empty mappings render
    as {} so helm schema required-object checks still apply."""
    pad = "  " * indent
    if isinstance(node, dict):
        if not node:
            return [pad + "{}"]
        lines: list[str] = []
        for key, val in node.items():
            if isinstance(val, key_forms.JsonObject):
                # Operator JSON: arbitrary keys and strings, so one JSON flow
                # mapping, never block keys built from its text.
                lines.append(f"{pad}{emit_key(key)}: {val.flow()}")
            elif isinstance(val, (dict, list)):
                lines.append(f"{pad}{emit_key(key)}:")
                lines.extend(emit_yaml(val, indent + 1))
            else:
                lines.append(f"{pad}{emit_key(key)}: {emit_scalar(val)}")
        return lines
    if isinstance(node, list):
        if not node:
            return [pad + "[]"]
        lines = []
        for item in node:
            if isinstance(item, (dict, list)):
                lines.append(pad + "-")
                lines.extend(emit_yaml(item, indent + 1))
            else:
                lines.append(f"{pad}- {emit_scalar(item)}")
        return lines
    return [pad + emit_scalar(node)]


def emit_key(key: str) -> str:
    """A key as it stands where YAML reads it as that text, else quoted: the comment signs of a language are keys too."""
    plain = re.fullmatch(r"[A-Za-z_][A-Za-z0-9_./-]*", key) and key.lower() not in _YAML_WORDS
    return key if plain else key_forms.yaml_json_string(key)


def emit_scalar(val) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    return key_forms.yaml_json_string(val)


def env(name: str) -> str:
    return os.environ.get(name, "")


def build_values(deploy_only: bool = False, generations_args: list[str] | None = None) -> dict:
    # tests/test_extension_surface.py and tests/hazards/critical.json change three lines below as they stand:
    # internal_registry, caConfigMapName and networkPolicy.
    keys = Keys(os.environ)
    internal_registry = env("INTERNAL_REGISTRY")
    # Deploy passes --without-ingest-job so steady-state values keep ingest off even
    # with CORPUS_PVC set; generations mode never renders the ingest Job either.
    ingest = keys.given("CORPUS_PVC") and not deploy_only and not generations_args
    # What an area writes beside its rows. Each of these refuses first what its own rules refuse.
    areas: dict[str, typing.Callable[[Mapping[str, str]], dict | None]] = {
        "zosRead": model_config.zos_read_config, "goals": model_config.goals_config, "decompiler": model_config.decompiler_config, "toolResearch": model_config.tool_research_config,
        "siteTools": model_config.site_tools_config,
        "groupStatement": model_config.group_statement, "siteEval": model_config.site_eval_config, "tunables": tunables.overrides}
    checks: list[Check] = [
        _release_is_named, *_passed("DENSE_DIM"), *model_config.MODEL_CHECKS, *OBSERVABILITY_CHECKS,
        *model_config.ACCESS_CHECKS, _idp_ca, *model_config.TEAM_CHECKS, *areas.values(), _site_map_is_used, _manual_access_fits,
        model_config.require_zos_bridge_agent_bounds, model_config.require_research_mode_starts,
        model_config.require_one_text_around_hits, model_config.require_plan_effort_sent,
        model_config.require_callers_keys_encrypted, model_config.require_chat_compact_fits, model_config.require_task_window_fits,
        model_config.require_splunk_templates_fit, limits_file.require_limits_fit, _route_ca,
        model_config.sized("INGEST"), model_config.sized("AGENT"), _digests_are_whole,
        own("OPENOBSERVE_RUN_AS_ID", "OPENOBSERVE_RETENTION_DAYS"), model_config.openobserve_is_bundled,
    ]
    if ingest or generations_args:
        checks += _passed(*names_at("ingest.collectionPolicy."))
    if ingest:
        checks += [own(*names_at("ingest.")), model_config.catalog_authorizes_a_removal]
    if deploy_only:
        checks.append(model_config.require_answer_window)
    if deploy_only and env(tunables.MODELS_ENV):
        # Every rule for every model. Judged against the site's own switches, so only for the deploy render:
        # ingest and generations render their Job with the answer path switched off, and that Job
        # reads no model of the file.
        checks += [model_config.validate_model_config, model_config.require_every_model_starts]
    said = refusals(os.environ, *checks)
    if said:
        die(*said)

    values = block(os.environ, "", without=(
        "gateway.caConfigMapName", "openwebui.oidc.caBundle", "zosRead.", "decompiler.", "toolResearch.", "siteTools.", "siteEval.", "ingest."))
    held = {name: config(os.environ) or {} for name, config in areas.items()}
    tracing, endpoint, monitored = observability()
    policy_enabled, policy_namespaces = keys["AGENT_NETWORK_POLICY"], keys["AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES"]

    def image(path: str, tag: str, role: str = "") -> dict[str, str]:
        """Tag only without a verified digest: pinned digests live in images.txt, enforced at pack/load and pod-image check."""
        digest = env(f"IMAGE_DIGEST_{role}")
        return {"repository": f"{internal_registry}/{path}", "tag": tag, "pullPolicy": "IfNotPresent",
                **({"digest": digest} if digest else {})}

    images = {"agent": image("rosetta-agent", keys["IMAGE_SHA"], "AGENT"),
              "ingest": image("rosetta-ingest", keys["IMAGE_SHA"], "INGEST")}
    # Bundled backend only (ADR-0006); a set endpoint is the external-collector escape hatch.
    if tracing and not endpoint:
        images["openobserve"] = image("openobserve/openobserve", "v1.2.0")
        # The collector scrapes /metrics: the chart renders it only with
        # metrics on (metrics.collector.enabled stays null and follows it).
        if keys["METRICS_ENABLED"]:
            images["otelcol"] = image("otel/opentelemetry-collector-contrib", "0.160.0")
    # Default on in the chart: an explicit opt-out must reach the render.
    openwebui = values.setdefault("openwebui", {"enabled": False})
    if openwebui["enabled"]:
        images["openwebui"] = image("rosetta-openwebui", "v0.13.4-slim", "OPENWEBUI")
        # ADR-0007 E1: the allow-list proxy sidecar of the same pod.
        images["openwebuiProxy"] = image("nginxinc/nginx-unprivileged", "1.30.6-alpine", "OPENWEBUI_PROXY")
        if idp_ca := _idp_ca(os.environ):
            openwebui["oidc"]["caBundle"] = idp_ca

    if held["decompiler"]:
        images["decompiler"] = image("rosetta-decompiler", decompiler_image.tag(), "DECOMPILER")

    model = keys["LLM_MODEL_REASONING"]
    values["models"].setdefault("reasoning", {}).update(baseUrl=keys["LLM_BASE_URL"] if model else "", model=model)
    # common.sh resolved the models file: the default model's settings are the ordinary keys.
    file = model_config.models_of(os.environ)
    if file["models"]:
        values["models"]["reasoning"]["modelId"] = file["models"][0]["id"]
    if len(file["models"]) > 1:
        values["models"]["reasoning"]["otherModels"] = {"keys": file["keys"], "models": file["models"][1:]}
    if file.get("levels"):
        values["models"]["reasoning"]["levels"] = file["levels"]
    if menu := model_config.menu_entries(os.environ):
        values["models"]["reasoning"]["menu"] = menu

    if "feedback" in values:
        # Protected unmeasured defaults, not operator keys.
        values["resources"]["feedback"] = {
            "requests": {"cpu": "50m", "memory": "64Mi"},
            "limits": {"cpu": "250m", "memory": "256Mi"},
        }
    if not deploy_only:
        # The arms reach only the CronJob, which the ingest and generations renders never hold:
        # their values carry none, so a value preflight would refuse cannot stop either step.
        held["siteEval"].pop("arms", None)
    if env("AIRGAP_SITE_MAP"):
        held["toolResearch"]["siteMap"] = env("AIRGAP_SITE_MAP")
    if env("AIRGAP_MANUAL_ACCESS"):
        values["manualAccess"] = env("AIRGAP_MANUAL_ACCESS")
    if not generations_args:
        # The changed limits of limits.yaml, which common.sh has checked: per pod, the ones it reads.
        held["limits"] = limits_file.chart_values(os.environ, ingest=not deploy_only)
    else:
        # The generations Job reads no tunable, and keeps the release's deadline and no retry.
        del held["tunables"]

    # Off, the ingest block keeps the chart's shape; the generations listing needs every direct peer and the
    # selected policy, as the publication gate does, and opens its Qdrant client with the ingest timeout.
    counted = {"INGEST_WORK_SIZE", *names_at("ingest.resources."), *(
        ("QDRANT_PEER_URLS", "QDRANT_INGEST_TIMEOUT_S", *names_at("ingest.collectionPolicy.")) if generations_args else ())}
    job = block(os.environ if ingest else {key: value for key, value in os.environ.items() if key in counted}, "ingest.")["ingest"]
    values.update({
        **{name: written for name, written in held.items() if written},
        "networkPolicy": {"enabled": policy_enabled, "allowedNamespaces": policy_namespaces},
        "gateway": {
            **values["gateway"],
            "caConfigMapName": env("GATEWAY_CA_CONFIGMAP"),
        },
        "replicaCount": 3,  # rag-agent replicas; no operator key
        "images": images,
        "tracing": {**values["tracing"], "enabled": tracing, "endpoint": endpoint},
        "metrics": {"enabled": keys["METRICS_ENABLED"], "serviceMonitor": {"enabled": monitored}},
        "route": {**values["route"], "destinationCA": _route_ca(os.environ)},
        "ingest": {"enabled": ingest, **job, **({"generations": {"args": list(generations_args)}} if generations_args else {})},
        "_meta": {"namespace": keys["NAMESPACE"]},
    })
    return values


def print_bundle_decisions() -> None:
    """Shell-safe assignments the airgap stages `eval` (common.sh
    resolve_observability): the one owner's decisions, never re-derived."""
    import shlex

    require(os.environ, *OBSERVABILITY_CHECKS)
    tracing, endpoint, monitor = observability()
    print(f"OTEL_TRACING_ENABLED={int(tracing)}")
    print(f"OTEL_ENDPOINT_RESOLVED={shlex.quote(endpoint)}")
    print(f"OTEL_BUNDLED={int(tracing and not endpoint)}")
    # Same condition as the chart's otelcolEnabled with metrics.collector.enabled
    # null: bundled OpenObserve and metrics on.
    print(f"OTEL_COLLECTOR={int(tracing and not endpoint and Keys(os.environ)['METRICS_ENABLED'])}")
    print(f"SERVICEMONITOR_DEPLOY={int(monitor)}")


def main(argv: list[str]) -> int:
    out = DEFAULT_OUT
    deploy_only = False
    generations_args: list[str] = []
    args = list(argv)
    try:
        require(os.environ, model_config.require_no_retired_keys)
        if args == ["--bundle-decisions"]:
            print_bundle_decisions()
            return 0
    except ValueError as exc:
        die(*tunables.texts_of(exc))
    while args:
        flag = args.pop(0)
        if flag == "--out" and args:
            out = args.pop(0)
        elif flag == "--without-ingest-job":
            deploy_only = True
        elif flag == "--generations-arg" and args:
            generations_args.append(args.pop(0))
        else:
            print(
                "FAIL: unknown argument: "
                f"{flag} (usage: map_values.py [--out PATH] [--without-ingest-job | --generations-arg ARG...] "
                "| --bundle-decisions)",
                file=sys.stderr,
            )
            return 1
    if deploy_only and generations_args:
        print("FAIL: --generations-arg and --without-ingest-job are exclusive", file=sys.stderr)
        return 1
    if generations_args and generations_args[0] not in ("list", "dispose-snapshots", "dispose-unpublished", "dispose"):
        # Data disposal reaches the Job only through generations.sh, which stops the agent first.
        print("FAIL: the generations Job runs only list, dispose-snapshots, dispose-unpublished or dispose", file=sys.stderr)
        return 1
    values = build_values(deploy_only=deploy_only, generations_args=generations_args or None)
    refuse_retired_values(values)
    refuse_retired_ui_value(values)
    refuse_retired_condense_value(values)
    refuse_retired_role_values(values)
    refuse_retired_team_model_values(values)
    namespace = values.pop("_meta")["namespace"]
    header = (
        "# Generated release values. Deployment input/evidence, "
        "not a source of truth.\n"
        "# Produced from validated operator input; airgap.env remains the owner.\n"
        f"# Namespace: {namespace}\n"
    )
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(header + "\n".join(emit_yaml(values)) + "\n", encoding="utf-8")
    print(f"wrote {out} (namespace {namespace})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
