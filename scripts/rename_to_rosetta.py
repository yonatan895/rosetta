#!/usr/bin/env python3
"""rename_to_rosetta.py: the one transform that renames the old project names to Rosetta.

A pure function of the tracked tree: the generated rename commit is this script's output on
its parent, a second run changes nothing, and an in-flight branch is carried over by running
it again on the branch (docs/adr/0024-one-name-rosetta.md). Standard library only.

  python3 scripts/rename_to_rosetta.py                   apply (git mv, then token-aware content edits, then pins)
  python3 scripts/rename_to_rosetta.py --check           fail if an old name is left that no KEEP rule covers,
                                                         or if a RENAME/ALIAS rule still matches (not applied)
  python3 scripts/rename_to_rosetta.py --report          per-rule counts, and every unclassified token
  python3 scripts/rename_to_rosetta.py --classification  the rule table as Markdown
  python3 scripts/rename_to_rosetta.py --filter PATH     stdin -> stdout under the rules of PATH (old chart render -> expected render)

How a verdict is reached for an occurrence: every case-insensitive hit of LOOSE is found;
the rules are tried in order; the first rule whose match contains the hit owns it. KEEP
rules leave the bytes alone and carry the reason. An unowned hit fails --check.
"""
from __future__ import annotations

import argparse
import bisect
import json
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict

# --------------------------------------------------------------------------- targets
# The maintainer's choices (docs/adr/0024-one-name-rosetta.md). Change here, nowhere else.
T = {
    "pkg": "rosetta",              # import name; src/<pkg>
    "dist": "rosetta",             # [project].name in pyproject.toml
    "ops": "rosetta-ops",          # console script
    "chart": "rosetta",            # charts/<chart>, Chart.yaml name, helper prefix
    "image": "rosetta",            # image repository basename prefix: <image>-agent ...
    # None = the Open WebUI image keeps the name qdrant-pdf-rag-openwebui (digest pin and approval unchanged).
    "image_openwebui": "rosetta-openwebui",
    "bundle": "rosetta",           # air-gap workspace name, when "workspace" is set
    # None = the AIRGAP_WORKSPACE default directory keeps the name qdrant-pdf-rag (an operator-key default).
    "workspace": None,
    "etc": "rosetta",              # in-container mount roots /etc/<etc>, /opt/<etc>
    "display": "Rosetta",          # "Mainframe RAG" in titles
    "env": "ROSETTA",              # MAINFRAME_RAG_* -> ROSETTA_*
    # None = the GitHub repository keeps its name in URLs (it redirects after a rename).
    "github_repo": "rosetta",
    # None = keep the OTel service names mainframe-rag-agent / mainframe-rag-ingest.
    "otel_service": "rosetta",
}

LOOSE = re.compile(r"mainframe[-_ ]?rag|qdrant[-_]pdf[-_]rag|mfr", re.I)
W = r"A-Za-z0-9_"          # identifier characters


class Rule:
    __slots__ = ("id", "kind", "verdict", "rx", "repl", "reason", "paths", "not_paths", "new")

    def __init__(self, id, kind, verdict, pattern, repl=None, reason="", paths=None,
                 not_paths=None, flags=0, new=""):
        assert verdict in ("RENAME", "ALIAS", "KEEP"), verdict
        assert (repl is None) == (verdict == "KEEP"), id
        self.id, self.kind, self.verdict = id, kind, verdict
        self.rx = re.compile(pattern, flags)
        self.repl, self.reason = repl, reason
        self.paths, self.not_paths, self.new = paths, not_paths, new

    def applies(self, path):
        if self.not_paths and any(path.startswith(p) or path == p for p in self.not_paths):
            return False
        return not self.paths or any(path.startswith(p) or path == p for p in self.paths)


RULES: list = []
PATH_MOVES: list = []     # (old prefix, new prefix), longest first


def rule(*a, **k):
    RULES.append(Rule(*a, **k))



_L = LOOSE.pattern
B = r"(?<![%s])" % W       # not preceded by an identifier character
E = r"(?![%s])" % W        # not followed by one
OLDREPO = r"yonatan895/qdrant-pdf-rag(?![%s-])" % W


def sub(old, new):
    return lambda m: m.group(0).replace(old, new)


def keep(id, kind, pattern, reason, **k):
    rule(id, kind, "KEEP", pattern, None, reason, **k)


def ren(id, kind, pattern, repl, reason, new="", **k):
    rule(id, kind, "RENAME", pattern, repl, reason, new=new or (repl if isinstance(repl, str) else ""), **k)


def alias(id, kind, pattern, repl, reason, new="", **k):
    rule(id, kind, "ALIAS", pattern, repl, reason, new=new or (repl if isinstance(repl, str) else ""), **k)


# ---- 1. KEEP by place: history, fixed policy, pinned data --------------------------------
keep("history-adr-records", "record", _L, flags=re.I, paths=["docs/adr/", "docs/records/"],
     reason="history: decided ADRs and dated records are not rewritten; one dated note maps old names to new")
keep("history-release-notes", "record", _L, flags=re.I, paths=["docs/release-notes.md"],
     reason="history: published release notes are never rewritten; the rename's own entry is added by hand")
keep("hazard-catalogue-targets", "verifier fixed policy", r"src/mainframe_rag/", paths=["tests/hazards/critical.json"],
     reason="immutable under the gate: only before/after strings may change (docs/acceptance.md); the hazard runner maps the prefix")
keep("kit-key-inputs", "bytes of the dev kit's key inputs", _L, flags=re.I,
     paths=["images/devkit/", "images/Containerfile.devkit", "images/devkit-packages.txt", "requirements.dev.lock.txt",
            "scripts/dependency_lock.py", "scripts/tools/install-task.sh", "scripts/tools/task-artifact.sh",
            "scripts/tools/install-helm.sh"],
     reason="kit-key input (scripts/devkit_key.py): one changed byte is a new kit key, a new kit image and a new site install; the advisor's one path glob is corrected with the next kit that is built for another reason")
keep("factory-header-oracle", "recorded header bytes of an earlier release's image",
     r"\"app/src/mainframe_rag(?:/agent/admission\.py)?\"", paths=["tests/test_gap_image_layers.py"],
     reason="recorded bytes: tar header blocks that a factory build of an earlier release wrote; the oracle names the paths that image holds")
keep("eval-sets", "pinned evaluation data", _L, flags=re.I, paths=["evals/"],
     reason="baseline: evaluation sets and baselines are pinned by hash and are not rewritten for a name")

# Hand-written companions of the rename (docs/adr/0024-one-name-rosetta.md): the old name must stay readable in exactly these places.
keep("hazard-runner-source-root", "the catalogue's source root, read by the hazard runner", r"CATALOGUE_SOURCE_ROOT = ['\"]src/mainframe_rag/['\"]",
     paths=["scripts/check_hazard_sensitivity.py"],
     reason="immutable under the gate: the runner maps the catalogue's fixed target prefix to the renamed package")
keep("retired-alias-entry-point", "the old console script, bound to the new package", r"mainframe-rag-ops = \"%s\.ops" % T["pkg"],
     paths=["pyproject.toml"], reason="alias for one release: prints the fixed retirement line, then runs")
keep("retired-alias-literals", "old names accepted for one release", r"MAINFRAME_RAG_(?:URL|API_KEY)|mainframe-rag-ops",
     paths=["src/%s/ops/retired_names.py" % T["pkg"], "tests/test_ops_retired_names.py"],
     reason="alias for one release: the only place the old ops names are read, with their retirement test")
keep("former-name-notes", "a note that names a former name", r"(?:formerly|previously|old name|retired name) \x60[^\x60\n]*\x60",
     reason="history: an owner doc may say what a thing was called; the marker word makes the exception explicit")

# ---- 2. GitHub: history links, repository URL, packages ---------------------------------
keep("github-history-url", "link to a GitHub record",
     r"https?://github\.com/yonatan895/qdrant-pdf-rag/(?:issues|pull|actions|commit|discussions)\b[^\s)\"'>\]]*",
     reason="history: issue, PR and run links; GitHub redirects them after a repository rename")
keep("github-short-ref", "licence-inventory approval reference", r"gh:yonatan895/qdrant-pdf-rag",
     reason="history: approval references pinned exactly by tests/test_license_inventory.py")
_WS_DOC = r"initialized workspace:\ncd qdrant-pdf-rag"
if T["workspace"]:
    ren("workspace-dir-doc", "AIRGAP_WORKSPACE default directory", _WS_DOC, sub("qdrant-pdf-rag", T["bundle"]),
        new=T["bundle"], paths=["docs/install_and_ops.md"], reason="the directory bootstrap.sh creates (AIRGAP_WORKSPACE default)")
else:
    keep("workspace-dir-doc", "AIRGAP_WORKSPACE default directory", _WS_DOC, paths=["docs/install_and_ops.md"],
         reason="a default value of an operator key: kept; renaming it is a default change of its own")
if T["github_repo"]:
    ren("github-repo", "GitHub repository name", OLDREPO, "yonatan895/" + T["github_repo"],
        reason="the maintainer renamed the repository; canonical links, clone lines and the site follow")
    ren("github-clone-dir", "clone directory in docs", r"(?<=\bcd )qdrant-pdf-rag" + E, T["github_repo"],
        paths=["docs/install_and_ops.md", "docs/local-kind.md"], reason="the directory git clone creates")
else:
    keep("github-repo", "GitHub repository name", OLDREPO,
         reason="outside dependency: the repository name is the maintainer's own GitHub setting; old URLs keep working and redirect after a rename (rerun with github_repo set)")
    keep("github-clone-dir", "clone directory in docs", r"(?<=\bcd )qdrant-pdf-rag" + E,
         paths=["docs/install_and_ops.md", "docs/local-kind.md"], reason="follows the GitHub repository name")
keep("ghcr-devkit", "image repository (dev kit)", r"qdrant-pdf-rag-devkit(?:-rpms|-scratch)?" + E,
     reason="outside dependency: pinned by digest (kit pin, Containerfile.devkit FROM, the fork's CI image path); Containerfile.devkit is a kit-key input, so a new name is a new kit and a new site install")
keep("ghcr-release-archive", "private package (release archive)", r"qdrant-pdf-rag-release-archive",
     reason="stored state: three archived releases live in this package by digest; prune and pull resolve rows against it")
keep("archive-media-type", "OCI artifact type", r"application/vnd\.qdrant-pdf-rag\.sneakernet-bundle\.v1",
     reason="immutable field: inside every archived manifest and checked on pull")
keep("gap-bundle-image-label", "string in a signed gap bundle member", r"gap/qdrant-pdf-rag-",
     reason="stored state: gap verify regenerates MANIFEST, packing record and SBOM byte for byte, possibly from another installed version")
keep("gap-packing-record-title", "string in a signed gap bundle member", r"MAINFRAME RAG — GAP RELEASE PACKING RECORD",
     reason="stored state: same byte-for-byte regeneration as the gap image labels")
keep("bundle-tarball", "sneakernet tarball file name", r"qdrant-pdf-rag-(?:<[^>\n]*>|[^\s\"'/<>]+?)\.tar",
     reason="outside dependency: the fork imports with the PREVIOUS release's import_release.sh, which refuses any other file name; renamed by a two-release sequence, not here")
keep("bundle-tarball-glob", "sneakernet tarball file name", r"qdrant-pdf-rag-(?=\*|\{sha\}|\$\{?SHA|\"\s*\+)",
     reason="outside dependency: same as bundle-tarball")
ren("image-app", "image repository (agent, ingest)",
    r"qdrant-pdf-rag-(?=(?:agent|ingest)(?![a-z])|\$\{IMAGE_ROLE\}|\{ingest,agent\}|\{role\}|\$\{role\}|\$role)", T["image"] + "-",
    new=T["image"] + "-agent, " + T["image"] + "-ingest",
    reason="identity is by digest and every reader ships in the release; the site creates the new registry repositories first")
if T["image_openwebui"]:
    ren("image-openwebui", "image repository (Open WebUI)", r"qdrant-pdf-rag-openwebui", T["image_openwebui"],
        reason="pinned by digest in images.txt and named in the licence inventory: needs a digest-preserving copy to the new package before the PR's CI, and the release licence approval recorded again")
else:
    keep("image-openwebui", "image repository (Open WebUI)", r"qdrant-pdf-rag-openwebui",
         reason="outside dependency: pinned by digest in images.txt and hashed into the recorded release licence approval")
ren("project-name-prose", "project name in a title", r"(?<=# )qdrant-pdf-rag(?= — )", T["display"], paths=["ROADMAP.md"],
    reason="title text")
_WS = r"(?:(?<=:-)|(?<![%s.-]))qdrant-pdf-rag(?=-promoted" % W + r"|/dist|/scripts|/airgap\.env|[\"'\x60 )}]|$)"
if T["workspace"]:
    ren("workspace-dir", "AIRGAP_WORKSPACE default directory", _WS, T["bundle"],
        flags=re.M, reason="a default value of an operator key (directory name only); needs the maintainer's approval as a default change")
else:
    keep("workspace-dir", "AIRGAP_WORKSPACE default directory", _WS, flags=re.M,
         reason="a default value of an operator key (AIRGAP_WORKSPACE): kept; renaming it is a default change of its own")

# ---- 3. Stored ids, then the Python package ---------------------------------------------
keep("docs-2026-10-26-sentence", "owner-doc sentence about the earlier decision", r"identifiers stay \x60mainframe_rag\x60, \x60mainframe-rag\x60",
     paths=["docs/deploy.md"], reason="rewritten by hand in the docs commit (the sentence records which identifiers stay)")
keep("owui-function-ids", "Open WebUI stored id", r"mainframe_rag_(?:docs|rating|managed)",
     reason="stored state at a site: Function, model and prompt-marker ids in Open WebUI's database; a rename blocks the deploy and orphans grants and chats")
keep("owui-purge-files", "file on the Open WebUI data volume", r"\.mainframe-rag-purge(?:-pending|\.json)",
     reason="stored state at a site: a marker written by the old release must be found by the new one or a pending scrub is skipped")
ren("py-package", "python import/package", B + r"mainframe_rag" + E, T["pkg"],
    reason="import name and src/ directory; moves the rules version once (six rule modules import it)")
PATH_MOVES.append(("src/mainframe_rag", "src/" + T["pkg"]))
PATH_MOVES.append(("charts/mainframe-rag", "charts/" + T["chart"]))

# ---- 4. mainframe-rag: stored or outside-read uses first (KEEP), then the renames --------
keep("gateway-sub-salt", "hash input", r"mainframe-rag-gateway-sub",
     reason="hashed: the salt of the per-user caller label in gateway decision logs and Splunk's audit; changing it relabels every user")
keep("mcp-peer-names", "MCP serverInfo/clientInfo name", r"mainframe-rag-(?:splunk-gateway|gitlab-gateway|\{gateway\}-gateway)",
     reason="outside dependency: sent to the site's Splunk MCP server (which may log or allowlist it) and to Open WebUI; not user-visible")
keep("gateway-ca-path", "path inside a site-held config", r"/etc/mainframe-rag/(?:splunk|gitlab)-gateway",
     reason="stored state at a site: the operator's gateway config JSON must name this path exactly or map and render refuse")
keep("text-to-pdf-creator", "text inside converted documents", r"mainframe-rag text_to_pdf",
     reason="stored content: printed on the first page of converted PDFs in a site corpus; changing it changes their bytes and blocks a re-export without --replace")
keep("label-domain", "label/annotation key domain", r"(?:workspace|isolation-proof)\.mainframe-rag\.io",
     reason="security selector with a site-held copy: bastion default-deny selects on it and the site runner config sets it; needs an ordered migration, not a rename")
keep("disposal-annotations", "annotation written by a launcher", r"mainframe-rag/disposal-(?:prior-replicas|agent-image)",
     reason="stored state at a site: the record of an interrupted disposal survives a release and must be read by the next launcher")
keep("extension-surface-scope", "label in the frozen surface checker", r"(?:chart_values:)?mainframe-rag:(?=[A-Za-z{\"'])",
     paths=["scripts/extension_surface.py", "tests/fixtures/extension-surface.json", "tests/test_extension_surface.py",
            "tests/test_airgap_operator_config.py"],
     reason="frozen checker: changing the label reports every chart value as removed; published notes cite it")
_REL = [
    r"(?:upgrade --install|helm template|get metadata|get manifest|--install) mainframe-rag(?=[ '\"\\]|$)",
    r"\"helm\", \"template\", \"mainframe-rag\"",
    r"release-name', 'mainframe-rag'\) != 'mainframe-rag'",
    r"release-name\": \"mainframe-rag\"",
    r"release-name\": \"other\" if ownership == \"other-release\" else \"mainframe-rag\"",
    r"APP_RELEASE = \"mainframe-rag\"", r"app_release=mainframe-rag", r"owner=helm,name=mainframe-rag",
    r"release \x60?mainframe-rag\x60?", r"Helm: mainframe-rag application release",
    r"\"name\": \"mainframe-rag\", \"namespace\": \"ns\", \"revision\"",
]
keep("helm-release-name", "Helm release name", "|".join(_REL), flags=re.M,
     reason="stored state at a site: Helm's release record and the release-name annotation on every object; the ownership preflight of this and the previous release checks it")
_NS = [
    r"NAMESPACE(?:=|:-|\": \"|\", _SEC_CLUSTER, \"str\", \"|\"\) or \")mainframe-rag",
    r"(?:-n|--namespace) mainframe-rag", r"\"--namespace\", \"mainframe-rag\"", r"namespace=\"mainframe-rag\"",
    r"\"namespace\": \"mainframe-rag\"", r"namespace 'mainframe-rag'", r"\.mainframe-rag\.svc",
    r"defaults to \x60mainframe-rag\x60", r"defaults NAMESPACE to mainframe-rag",
    r"release_identity\(dist\), \"mainframe-rag\"", r"NAMESPACE\"\], \"mainframe-rag\"",
]
keep("namespace-value", "namespace name (operator-key default and examples)", "|".join(_NS),
     reason="stored state at a site: the namespace holds the data and cannot be renamed; a new default would send an unset deploy to an empty namespace")
_HOST = [
    r"(?:\.config|\.local/(?:share|state)|agent-tmp|projects|XDG_STATE_HOME|/s|\.local/state\})/mainframe-rag",
    r"['\"]mainframe-rag['\"] / ['\"](?:local-verify|devtools|release-set)['\"]",
    r"\"\.config\" / \"mainframe-rag\"",
    r"(?<=[}\"])/mainframe-rag/(?:coverage|local-litellm-gateway\.log)",
]
keep("host-state-paths", "development-host state directory", "|".join(_HOST),
     reason="outside the product: development-host state directories; no product code reads them at a site")

keep("inventory-project-record", "licence inventory record of this repository",
     r"project:mainframe-rag|\"name\": \"mainframe-rag \(this repository\)",
     reason="hashed: the record is inside the digests of two recorded maintainer approvals (release and dev kit); renaming an id no user sees would make both stale")
ren("chart-path", "chart directory", r"charts(/|\" / \"|\", \"|' / ')mainframe-rag", r"charts\g<1>" + T["chart"],
    new="charts/" + T["chart"], reason="bundle-internal; no site object carries the directory or chart name")
ren("chart-render-dir", "helm --output-dir subdirectory", r"app-helm-render/mainframe-rag", "app-helm-render/" + T["chart"],
    reason="named by helm after the chart name; reader and writer ship together")
ren("local-gateway-label", "docker label (development host)", r"io\.mainframe-rag\.gateway-run", "io." + T["chart"] + ".gateway-run",
    reason="development host only; an old-labelled container is simply not treated as owned")
ren("chart-helpers-and-otel-scopes", "template helper names; tracer scope names", r"mainframe-rag(?=\\?\.[A-Za-z])", T["chart"],
    new=T["chart"] + ".<helper>", reason="chart-internal identifiers; tracer scopes are literals with no reader in the repository")
ren("chart-annotations", "annotation keys the chart writes", r"mainframe-rag/(?=[a-z-]+-sha256|chat-retention-days|relay-target|\{annotation\})", T["chart"] + "/",
    reason="Helm-owned objects; no site reader; the old key is dropped by the upgrade")
ren("pod-paths", "mount paths inside pods", r"/(etc|opt)/mainframe-rag(?=[/\"'\s]|$)", r"/\1/" + T["etc"], flags=re.M,
    new="/etc/" + T["etc"] + ", /opt/" + T["etc"], reason="mount and reader ship in one chart render")
ren("local-image-tags", "runner-local image tags", r"mainframe-rag/(?=agent|ingest|openwebui|rehearsal-stand-in|\$|\*)", T["image"] + "/",
    reason="transient tags inside one job or one development cluster")
ren("registry-example", "example registry path", r"registry\.example\.internal/mainframe-rag", "registry.example.internal/" + T["image"],
    reason="example value in docs, dry runs and tests")
ren("dist-values-files", "generated values files", r"mainframe-rag-(?=(?:release|ingest|generations|\{name\})-values)", T["chart"] + "-",
    reason="regenerated on every run in the workspace's dist/")
alias("ops-console-script", "console script", r"mainframe-rag-ops", T["ops"],
      reason="typed by operators; the old entry point stays one release and prints the retirement line")
if T["otel_service"]:
    ren("otel-service-name", "OTel service.name default", r"mainframe-rag-(agent|ingest)" + E, T["otel_service"] + r"-\1",
        reason="a default of the operator key OTEL_SERVICE_NAME: emitter, smoke query and lifecycle check move together; old traces keep the old name until retention")
else:
    keep("otel-service-name", "OTel service.name default", r"mainframe-rag-(agent|ingest)" + E,
         reason="stored state: every stored trace carries it and the site smoke queries the default")
ren("owui-banner-id", "Open WebUI banner id", r"mainframe-rag-chat-images", T["chart"] + "-chat-images",
    reason="a browser remembers a dismissal by id: the notice shows once more")
ren("user-agents", "User-Agent of connected-side tools", r"mainframe-rag-(acceptance|pack)" + E, T["chart"] + r"-\1",
    reason="connected-side requests only")
alias("ops-env-keys", "environment keys of the ops CLI", r"MAINFRAME_RAG_(URL|API_KEY)", T["env"] + r"_\1",
      reason="exported by operators in shells; the old key is read as a fallback for one release")
ren("display-name", "display name", r"Mainframe RAG", T["display"], reason="titles and help text")
ren("display-name-caps", "display name in banners", r"MAINFRAME RAG", T["display"].upper(), reason="printed banners with no reader")
_BARE = [
    r"^name: mainframe-rag$", r"^  - name: mainframe-rag$", r"\\nname: mainframe-rag\\n",
    r"^author: mainframe-rag$", r"\\nauthor: mainframe-rag\\n", r"^name = \"mainframe-rag\"", r"\"title\": \"mainframe-rag values",
    r"through the mainframe-rag agent", r"title=\"mainframe-rag (?:agent|feedback)\"",
    r"get_(?:tracer|meter)\(\"mainframe-rag\"", r"otel_scope_name=\"mainframe-rag\"",
    r"CN=mainframe-rag openwebui dev",
    r"author = \"mainframe-rag contributors", r"b\"mainframe-rag vault-probe",
    r"/ \"mainframe-rag\"", r"\}\" / \"mainframe-rag\"", r"\"\$src/mainframe-rag\"",
    r"Default values for mainframe-rag\.", r"# Source: mainframe-rag/templates/",
]
ren("bare-project-name", "distribution, chart name, titles, scope names", "|".join(_BARE), sub("mainframe-rag", T["dist"]),
    flags=re.M, new=T["dist"], reason="the project's own name where nothing outside one release reads it")

# ---- 5. mfr: product surface first, then the dev-kit family -----------------------------
ren("owui-pod-env-keys", "env names inside the Open WebUI pod", r"MFR_(?=TEAM_MODEL_KEY|%s_GATEWAY_KEY|<NAME>_GATEWAY_KEY|[A-Z]+_GATEWAY_KEY)", T["env"] + "_",
    reason="expanded by the kubelet inside one pod spec; nothing stores the name")
ren("tmp-prefixes", "temporary directory prefixes", r"mfr-(?=parse-|gap-classify-|gap-verify-)", T["chart"] + "-",
    reason="no reader of the prefix")
ren("in-process-module-names", "sys.modules keys", r"mfr_(?=eval_docs_pipe|chart_openwebui_)", T["pkg"] + "_", reason="in-process only")
ren("spl-check-markers", "in-process stand-ins of the macro check", r"(?<=4242)mfr(?=int)|\bmfr(?=paramvalue)", T["pkg"],
    paths=["src/"], reason="never leave the process; the gateway suite proves the check")
ren("gap-shell-locals", "shell variable names", r"_mfr_(?=[a-z])", "_" + T["pkg"] + "_", paths=["scripts/gap/release.py"],
    reason="local variables of one generated shell snippet")
ren("test-example-values", "example namespace, registry and key names in tests",
    r"\bmfr(?=-prod|-reh|-other|-old|/api-site-example|-gap-release)|(?<=[Ee][Gg]\.example/)mfr|(?<=[Ee][Gg]\.example/)MFR|(?<=443/)mfr",
    T["chart"], paths=["tests/test_airgap_", "tests/test_gap_"], reason="arbitrary values inside tests")
ren("pipe-sha-tag", "output tag parsed by the same script", r"mfr-pipe-sha", T["chart"] + "-pipe-sha", reason="printed and parsed by one script")
keep("spl-scratch-fields", "SPL field names", r"mfr_(?:cc|type)" + E,
     reason="wire text: SPL sent to the site's Splunk, and the reserved names a site field may not use")
keep("spl-attribution-comment", "SPL comment token", r"(?<=\x60\x60\x60)mfr(?= )|\bmfr sub_hash",
     reason="wire text: the join key in Splunk's search audit; a site guardrail may match it")
KITPATHS = [
    "images/devkit/", "images/Containerfile.devkit", "scripts/devkit/", "scripts/devkit_key.py",
    "scripts/tools/devkit-pin.txt", "deploy/workspace/", "docs/agents-vm", "docs/runbooks/", "tests/specs/",
    "tests/fixtures/opencode/", ".github/workflows/devkit", "scripts/ci/workspace_isolation_kind.sh",
    "tests/advisor_", "tests/agents_", "tests/devkit_", "tests/helpers_agents_", "tests/helpers_broker_",
    "tests/helpers_devkit_", "tests/helpers_opencode_", "tests/opencode_", "tests/test_devkit_",
    "tests/test_specs_agent_", "tests/test_isolation_proof.py", "tests/test_workspace_manifests.py",
    "tests/unit-durations.json",
]
_KIT_REASON = ("stored state on a site VM and cluster (site.env keys, fence files, Podman names and secrets, PVCs, "
               "NetworkPolicies, ledgers) and kit-key inputs: any byte under images/devkit is a new kit; the tools' "
               "fixed messages stay byte-identical; renaming the family is a change of its own, with a new kit")
keep("devkit-family", "dev kit, agents VM and workspace names (mfr- tools, MFR_ keys, objects)", r"mfr", flags=re.I,
     paths=KITPATHS, reason=_KIT_REASON)
keep("devkit-family-refs", "references to dev kit, bastion and workspace names from other files",
     r"mfr-(?:pytest|session|dev|bastion|proof|devkit|test|notes|agents?|gitlab|opencode|advisor|controller)"
     r"|MFR_(?:SESSION_DIR|GITLAB_(?:URL|PROJECT)|VM_|HC_|WORKER|NOTES_)|/etc/mfr(?=/)|/run/mfr-session|00-mfr-devkit-layer",
     not_paths=["src/", "charts/"], reason=_KIT_REASON)



# --------------------------------------------------------------------------- engine
def git(root, *args):
    return subprocess.run(["git", "-C", root, *args], check=True, capture_output=True,
                          text=True).stdout


SELF = os.path.realpath(__file__)
SELF_PATH = "scripts/rename_to_rosetta.py"     # where the script is committed


def tracked(root):
    """Tracked files, minus this script (it must name the old names it replaces): by its
    committed path, so a copy run from outside the tree skips it too, and by identity."""
    return [p for p in git(root, "ls-files", "-z").split("\0")
            if p and p != SELF_PATH and os.path.realpath(os.path.join(root, p)) != SELF]


def read_text(full):
    with open(full, "rb") as fh:
        raw = fh.read()
    if b"\0" in raw[:8192]:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def classify(path, text):
    """[(start, end, rule, match)] for owned hits, and the list of unowned hits."""
    hits = list(LOOSE.finditer(text))
    if not hits:
        return [], []
    starts = [h.start() for h in hits]
    owner = [None] * len(hits)
    claims = []
    for r in RULES:
        if not r.applies(path):
            continue
        for m in r.rx.finditer(text):
            lo = bisect.bisect_left(starts, m.start())
            idx = []
            while lo < len(hits) and hits[lo].end() <= m.end():
                idx.append(lo)
                lo += 1
            if not idx or any(owner[i] is not None for i in idx):
                continue
            for i in idx:
                owner[i] = r
            claims.append((m.start(), m.end(), r, m))
    claims.sort(key=lambda c: c[0])
    for a, b2 in zip(claims, claims[1:]):
        if b2[0] < a[1] and (a[2].verdict != "KEEP" or b2[2].verdict != "KEEP"):
            raise SystemExit(f"rename_to_rosetta.py: overlapping rules {a[2].id}/{b2[2].id} in {path}")
    return claims, [h for h, o in zip(hits, owner) if o is None]


def token_at(text, m):
    s, e = m.start(), m.end()
    ok = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_./:@-")
    while s > 0 and text[s - 1] in ok:
        s -= 1
    while e < len(text) and text[e] in ok:
        e += 1
    return text[s:e]


def transform(path, text):
    claims, loose = classify(path, text)
    out, pos = [], 0
    for s, e, r, m in claims:
        if r.verdict == "KEEP":
            continue
        out.append(text[pos:s])
        out.append(m.expand(r.repl) if isinstance(r.repl, str) else r.repl(m))
        pos = e
    out.append(text[pos:])
    return "".join(out), claims, loose


def new_path(path):
    for old, new in PATH_MOVES:
        if path == old or path.startswith(old + "/"):
            return new + path[len(old):]
    return path


def scan(root, apply):
    per_rule = defaultdict(Counter)       # rule id -> Counter(path)
    unowned = Counter()                   # token -> count
    unowned_where = defaultdict(set)
    pending = Counter()                   # RENAME/ALIAS matches still present
    changed = []
    files = tracked(root)
    for path in files:
        # the path itself is an occurrence
        if LOOSE.search(path) and new_path(path) == path:
            pclaims, ploose = classify(path, path)
            if ploose or any(c[2].verdict != "KEEP" for c in pclaims):
                unowned["PATH " + path] += 1
            for c in pclaims:
                per_rule[c[2].id]["(path) " + path] += 1
        if new_path(path) != path:
            pending["path-move"] += 1
        full = os.path.join(root, path)
        if os.path.islink(full) or not os.path.isfile(full):
            continue
        text = read_text(full)
        if text is None:
            continue
        new, claims, loose = transform(path, text)
        for s, e, r, m in claims:
            per_rule[r.id][path] += 1
            if r.verdict != "KEEP":
                pending[r.id] += 1
        for h in loose:
            tok = token_at(text, h)
            unowned[tok] += 1
            unowned_where[tok].add(path)
        if new != text:
            if protected(path):
                raise SystemExit(f"rename_to_rosetta.py: a rule would rewrite the protected file {path}")
            changed.append(path)
            if apply:
                with open(full, "w", encoding="utf-8", newline="") as fh:
                    fh.write(new)
    return per_rule, unowned, unowned_where, pending, changed, files


def move_paths(root):
    moved = 0
    for old, new in PATH_MOVES:
        if os.path.exists(os.path.join(root, old)) and os.path.exists(os.path.join(root, new)):
            raise SystemExit(f"rename_to_rosetta.py: both {old} and {new} exist; move the new files of {old} by hand first")
        if os.path.exists(os.path.join(root, old)):
            os.makedirs(os.path.dirname(os.path.join(root, new)) or ".", exist_ok=True)
            git(root, "mv", old, new)
            moved += 1
    return moved



# --------------------------------------------------------------------------- guard and pins
# Never written, whatever a rule says: licence and notice texts, vendored trees, lock files,
# decided records, pinned evaluation data, the hazard catalogue, packaged third-party charts.
PROTECTED = ("LICENSE", "NOTICE", "licenses/vendored/", ".agents/", "requirements", "locks/", "docs/adr/", "docs/records/",
             "docs/release-notes.md", "evals/", "tests/hazards/critical.json", "charts/qdrant-",
             "images/devkit/", "images/Containerfile.devkit", "images/devkit-packages.txt")


def protected(path):
    return any(path.startswith(p) for p in PROTECTED)


def _repin(root, rel, name, value):
    """Rewrite NAME = "<hex>" in rel; returns (old, new) or None when already current."""
    full = os.path.join(root, rel)
    text = read_text(full)
    rx = re.compile(r'^(%s = ")([0-9a-f]+)(")' % re.escape(name), re.M)
    found = rx.findall(text)
    if len(found) != 1:
        raise SystemExit(f"rename_to_rosetta.py: expected one {name} pin in {rel}, found {len(found)}")
    old = found[0][1]
    if old == value:
        return None
    with open(full, "w", encoding="utf-8", newline="") as fh:
        fh.write(rx.sub(lambda m: m.group(1) + value + m.group(3), text))
    return [old, value]


def rules_version(root):
    """The repository's own algorithm (ingest/rules_version.py), loaded by file path: it
    imports only the standard library, so no package install is needed."""
    import importlib.util
    rel = os.path.join("src", T["pkg"], "ingest", "rules_version.py")
    spec = importlib.util.spec_from_file_location("_rules_version_for_rename", os.path.join(root, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.hash_rule_files(mod.rule_module_paths())


def post_steps(root):
    """Pins that are a pure function of the renamed bytes. Pins that need the repository's
    own generators are listed in GENERATORS and run by hand on the branch."""
    import hashlib
    out = {}
    if os.path.isdir(os.path.join(root, "src", T["pkg"])):
        out["RULES_VERSION_PIN"] = _repin(root, "tests/test_rules_version.py", "RULES_VERSION_PIN", rules_version(root))
    action = os.path.join(root, "charts", T["chart"], "files", "openwebui", "rating_action.py")
    if os.path.isfile(action):
        with open(action, "rb") as fh:
            digest = hashlib.sha256(fh.read()).hexdigest()
        out["ACTION_SHA256"] = _repin(root, os.path.join("charts", T["chart"], "files", "openwebui", "provision_pipe.py"),
                                      "ACTION_SHA256", digest)
    return out


# What the script cannot do, because each needs the maintainer or a later run. Printed after an apply.
GENERATORS = [
    "tests/test_eval_keypoints.py: GRADING_SHA256_PIN and PROMPT_SHA256_PIN move (judge identity hashes the bytes of "
    "two renamed modules); the failing tests print the new values; a baseline decision",
    "licenses/inventory.json: the release licence approval is recorded again when image_openwebui is set "
    "(the image name is inside the approved digest)",
    "hand-written companions: the hazard runner's source-root mapping, the one-release aliases with their "
    "retirement tests, the release-note entry, the naming ADR (docs/adr/0024-one-name-rosetta.md)",
    "tests/unit-durations.json: regenerate from the first green run after merge",
    "next dev kit (built for another reason): images/devkit/bin/mfr-advisor CITATION_EXCLUDED names "
    "src/mainframe_rag/webui/static/vendor/*; make it the renamed path then",
]



def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", default=".")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--report", action="store_true")
    mode.add_argument("--classification", action="store_true")
    mode.add_argument("--filter", metavar="PATH",
                      help="transform stdin to stdout as if it were the file PATH (review aid: old render -> expected render)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--top", type=int, default=400)
    args = ap.parse_args(argv)
    root = os.path.abspath(args.root)
    if args.classification:
        return print_classification(root)
    if args.filter:
        sys.stdout.write(transform(args.filter, sys.stdin.read())[0])
        return 0
    if args.check or args.report:
        per_rule, unowned, where, pending, changed, files = scan(root, apply=False)
        if args.report:
            report(per_rule, unowned, where, pending, changed, args.top)
            return 0
        bad = 0
        for tok, n in sorted(unowned.items()):
            bad += n
            print(f"UNCLASSIFIED {n:5d} {tok}  [{', '.join(sorted(where[tok])[:3])}]")
        for rid, n in sorted(pending.items()):
            bad += n
            print(f"NOT-APPLIED  {n:5d} {rid}")
        kept = sum(sum(c.values()) for rid, c in per_rule.items()
                   if RULE_BY_ID[rid].verdict == "KEEP")
        print(f"rename_to_rosetta.py --check: {bad} failing occurrence(s); {kept} kept by rule")
        return 1 if bad else 0
    moved = move_paths(root)
    per_rule, unowned, where, pending, changed, files = scan(root, apply=True)
    post = post_steps(root)
    summary = {
        "paths_moved": moved,
        "files_rewritten": len(changed),
        "replacements": {rid: sum(c.values()) for rid, c in sorted(per_rule.items())
                         if RULE_BY_ID[rid].verdict != "KEEP"},
        "kept": {rid: sum(c.values()) for rid, c in sorted(per_rule.items())
                 if RULE_BY_ID[rid].verdict == "KEEP"},
        "unclassified": sum(unowned.values()),
        "pins": post,
        "then_run": GENERATORS,
    }
    print(json.dumps(summary, indent=1, sort_keys=True))
    return 0


def report(per_rule, unowned, where, pending, changed, top):
    print("== rules")
    for r in RULES:
        c = per_rule.get(r.id)
        if c:
            print(f"{r.verdict:6s} {sum(c.values()):6d} in {len(c):4d} files  {r.id}")
    print(f"== would rewrite {len(changed)} files; path moves pending: {pending.get('path-move', 0)}")
    print(f"== unclassified: {sum(unowned.values())} occurrences, {len(unowned)} tokens")
    for tok, n in unowned.most_common(top):
        print(f"{n:6d} {tok}  [{', '.join(sorted(where[tok])[:2])}]")


def print_classification(root):
    per_rule, unowned, where, pending, changed, files = scan(root, apply=False)
    print("| rule | kind | verdict | new name | occurrences | files | reason |")
    print("|---|---|---|---|---|---|---|")
    for r in RULES:
        c = per_rule.get(r.id, {})
        print(f"| {r.id} | {r.kind} | {r.verdict} | {r.new or '-'} | {sum(c.values())} | {len(c)} | {r.reason} |")
    return 0


RULE_BY_ID = {r.id: r for r in RULES}
assert len(RULE_BY_ID) == len(RULES), "duplicate rule id"

if __name__ == "__main__":
    sys.exit(main())
