#!/usr/bin/env python3
"""Operator configuration inspection and static checking: `airgap:config show` and `check`.

Stdlib only (`python3 -I`-safe on the bastion, no `rosetta` imports). Receipt-safe: `show`
prints key names, non-secret values, secret-ref names, `<redacted>` and provenance, never secret
contents; `check` emits fixed messages naming keys and rules, never operator or secret values."""

from __future__ import annotations

import argparse
import difflib
import hashlib
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

try:
    from scripts.airgap import env_file as settings_file
    from scripts.airgap import limits_file, model_config, operator_keys, site_eval_arms, tunables
except ModuleNotFoundError:
    # Run as a file (`python3 -I`): search sibling after stdlib.
    sys.path.append(str(Path(__file__).resolve().parent))
    import env_file as settings_file  # type: ignore[no-redef]
    import limits_file  # type: ignore[no-redef]
    import model_config  # type: ignore[no-redef]
    import operator_keys  # type: ignore[no-redef]
    import site_eval_arms  # type: ignore[no-redef]
    import tunables  # type: ignore[no-redef]

_DNS_SUBDOMAIN = re.compile(r"[a-z0-9](?:[-a-z0-9.]*[a-z0-9])?")
_DNS_LABEL = re.compile(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?")
_SECRET_DATA_KEY = re.compile(r"[A-Za-z0-9._-]{1,253}")
_REGISTRY = re.compile(
    r"[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:[0-9]{1,5})?(/[a-z0-9]+([._-][a-z0-9]+)*)*"
)
_QDRANT_SIZE = re.compile(r"[1-9][0-9]*(?:\.[0-9]+)?(?:Ki|Mi|Gi|Ti)")
_SHA40 = re.compile(r"[0-9a-f]{40}")
_BASE_URL_KEYS = (
    "GATEWAY_BASE_URL",
    "EMBED_BASE_URL",
    "LLM_BASE_URL",
    "RERANK_BASE_URL",
    "CONTEXT_LLM_BASE_URL",
)
_GATEWAY_FALLBACK_KEYS = (
    "EMBED_BASE_URL",
    "LLM_BASE_URL",
    "RERANK_BASE_URL",
    "CONTEXT_LLM_BASE_URL",
)
_COLLECTION_POLICY_PRESET = {
    "QDRANT_SHARD_NUMBER": "6",
    "QDRANT_REPLICATION_FACTOR": "3",
    "QDRANT_WRITE_CONSISTENCY_FACTOR": "2",
}


def scan_env_file(path: Path) -> dict[str, bool]:
    """Return `{key: is_non_empty}` for every setting in `path`, never a value. common.sh has refused a
    file with a line that is no setting before it comes here."""
    if not path.is_file():
        return {}
    found: dict[str, bool] = {}
    for setting in settings_file.read(path)[0]:
        found[setting.name] = found.get(setting.name, False) or setting.value != ""
    return found


# Variables that the tools of these scripts read themselves (skopeo, helm, kubectl, oc, Python, curl).
_TOOL_VARIABLES = re.compile(
    r"(?:KUBE|PYTHON|OPENSSL)\w*|(?:HELM|OC|DOCKER|CONTAINERS?|BUILDAH|XDG|GIT|PIP|LC|SSL|CURL)_\w+|"
    r"STORAGE_(?:DRIVER|OPTS)|REGISTRY_AUTH_FILE|REGISTRIES_CONFIG_PATH|REQUESTS_CA_BUNDLE|NODE_EXTRA_CA_CERTS|"
    r"SSLKEYLOGFILE|GNUPGHOME|LD_LIBRARY_PATH|PATH|HOME|USER|SHELL|TMPDIR|LANG|TERM|TZ|EDITOR|"
    r"(?:HTTPS?|NO|ALL|FTP)_PROXY|(?:https?|no|all|ftp)_proxy")
# Names of the first operator files that no later release had, as keys or as retired keys.
_FORMER_NAMES = frozenset((
    "AGENT_IMAGE", "BUNDLE_DIR", "IMAGE_ARCHIVE", "INGEST_IMAGE", "LLM_ESTIMATOR_MARGIN_RATIO", "QDRANT_COLLECTION",
    "QDRANT_URL", "SPLUNK_HEC_URL", "SPLUNK_TOKEN_SECRET"))


def unknown_keys(path: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Names this release has no key for, each with its message: (those that stop a deploy, those that
    get a notice). It stops only for a name that is close to a known key and that nothing can use:
    a file that works is never refused for a variable of its own. Never a value."""
    here = Path(__file__).resolve().parent
    known = sorted(operator_keys.OPERATOR_KEYS_BY_NAME)
    named = {*known, *operator_keys.retired_key_names(), *settings_file.GATEWAY_KEYS,
             *operator_keys.PROCESS_ENV_ONLY_KEYS, *operator_keys.ci_only_example_keys(here.parents[1])}
    settings = settings_file.read(path)[0] if path.is_file() else []
    exported = {setting.name for setting in settings if setting.exported}
    scripts = "\n".join(script.read_text(encoding="utf-8", errors="replace")
                        for script in sorted((*here.glob("*.sh"), *here.glob("*.py"))))
    unknown: dict[str, str] = {}
    noticed: dict[str, str] = {}
    for name, non_empty in sorted(scan_env_file(path).items()):
        if name in named or _TOOL_VARIABLES.fullmatch(name):
            continue
        used = name in exported or re.search(rf"(?<!\w){name}(?!\w)", scripts)
        # A key's whole name with something before or after it (NAMESPACE_OLD) is a value put aside.
        kept = name in _FORMER_NAMES or any(re.search(rf"(?<![A-Z]){key}(?![A-Z])", name) for key in known)
        near = difflib.get_close_matches(name, known, n=2, cutoff=0.8)
        if near and non_empty and name == name.upper() and not used and not kept:
            unknown[name] = (f"unknown key {name} (did you mean {' or '.join(near)}?). It is used nowhere in this file, "
                             "so the setting would have no effect. Correct it or take it out.")
        else:
            noticed[name] = f"{name} is no key of this release; ignored unless something else reads it."
    return unknown, noticed


# Keys with a path that no deploy reads: they are for pack.sh, bootstrap.sh, the task runner and ingest.sh.
NO_DEPLOY_PATHS = frozenset({"SNEAKERNET_SIGNING_KEY", "AIRGAP_TASK_ARCHIVE", "AIRGAP_WORKSPACE", "INGEST_EXTRA_PATCH"})


def file_keys() -> tuple[str, ...]:
    """The keys that name a file a deploy reads, from the registry: a new one counts unless it is listed above
    or comes only from the shell (a program, a trust key, the settings file itself)."""
    return tuple(entry.name for entry in operator_keys.OPERATOR_KEYS
                 if (entry.key_type == "path" or entry.name.endswith("_FILE"))
                 and entry.name not in NO_DEPLOY_PATHS and entry.name not in settings_file.SHELL_ONLY_KEYS)


def named_files(folder: Path, values: Mapping[str, str]) -> str:
    """One hash over the content of every file that a key names; empty when none does. A bare name is read
    beside the settings file and a relative path from the workspace: both places count, whatever the key."""
    lines = []
    for key in file_keys():
        for place in (folder, Path(".")) if values.get(key) else ():
            try:
                held = hashlib.sha256((place / values[key]).read_bytes()).hexdigest()
            except OSError:
                held = "none"
            lines.append(f"{key} {held}\n")
    return hashlib.sha256("".join(lines).encode()).hexdigest()[:16] if lines else ""


def unmerged_files(folder: Path, values: Mapping[str, str]) -> list[str]:
    """The keys whose file can change without a merge: one of the files that named_files counts is not, byte
    for byte, a file of HEAD in the settings folder, or is a link, or there is none."""
    root = folder.resolve()

    def merged(path: Path) -> bool:
        real = path.parent.resolve() / path.name
        if real.is_symlink() or root not in real.parents:
            return False
        env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        held = subprocess.run(["git", "-c", "core.fsmonitor=", "-C", str(root), "show", f"HEAD:./{real.relative_to(root).as_posix()}"],
                              env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False)
        return held.returncode == 0 and held.stdout == real.read_bytes()

    found = []
    for key in file_keys():
        if values.get(key):
            paths = [path for path in (folder / values[key], Path(values[key])) if os.path.lexists(path)]
            if not paths or not all(path.is_file() and merged(path) for path in paths):
                found.append(key)
    return found


def _single_line(value: str) -> str:
    if "\n" in value or "\r" in value:
        return value.replace("\r", "\\r").replace("\n", "\\n")
    return value


def _format_default(entry: operator_keys.OperatorKey) -> str:
    if entry.default is None or entry.default == "":
        return "<unset>"
    if isinstance(entry.default, bool):
        return "true" if entry.default else "false"
    if isinstance(entry.default, float) and entry.default.is_integer():
        return str(int(entry.default))
    return str(entry.default)


def render_show(
    values: Mapping[str, str],
    *,
    env_file: Path | None = None,
    cli_keys: set[str] | None = None,
    model_keys: frozenset[str] = frozenset(),
) -> str:
    """Format effective configuration grouped by registry section (receipt-safe)."""
    file_assignments = scan_env_file(env_file) if env_file is not None else {}
    file_keys = {k for k, non_empty in file_assignments.items() if non_empty}
    gateway_base = values.get("GATEWAY_BASE_URL", "")
    storage_class = values.get("STORAGE_CLASS", "")

    file_label = str(env_file) if env_file is not None and env_file.is_file() else "none"
    lines: list[str] = [f"# Effective air-gap configuration (env file: {file_label})"]

    shown: dict[str, str] = {}
    by_section: dict[str, list[operator_keys.OperatorKey]] = {sec: [] for sec in operator_keys.SECTIONS}
    for entry in operator_keys.OPERATOR_KEYS:
        by_section[entry.section].append(entry)

    for section in operator_keys.SECTIONS:
        entries = by_section[section]
        if not entries:
            continue
        lines.append("")
        lines.append(f"[{section}]")
        for entry in entries:
            raw = values.get(entry.name, "")
            is_cli = (
                (entry.name in cli_keys)
                if cli_keys is not None
                else (raw != "" and entry.name not in file_keys)
            )
            is_file = entry.name in file_keys

            # Precedence: env/CLI > file > default/preset. The models file's keys have no other
            # source: models_file.py refuses them in the operator file and the environment.
            if entry.name in model_keys and raw != "":
                source = f"set ({values.get('LLM_MODELS_FILE', '')})"
                is_set = True
            elif is_cli and raw != "":
                source = "set (env)"
                is_set = True
            elif is_file and raw != "":
                source = "set (file)"
                is_set = True
            else:
                source = "default"
                is_set = False

            # Format effective value without ever leaking secret values.
            if entry.sensitive:
                rendered_val = "<redacted>" if is_set else "<unset>"
            elif entry.key_type == "secret-ref":
                rendered_val = f"{_single_line(raw)} (secret-ref)" if is_set else "<unset> (secret-ref)"
            elif is_set:
                rendered_val = _single_line(raw)
            elif entry.name in _GATEWAY_FALLBACK_KEYS and gateway_base:
                rendered_val = _single_line(gateway_base)
                source = "default (from GATEWAY_BASE_URL)"
            elif entry.name == "SNAPSHOT_STORAGE_CLASS" and storage_class:
                rendered_val = _single_line(storage_class)
                source = "default (from STORAGE_CLASS)"
            elif entry.name in _COLLECTION_POLICY_PRESET and raw != "":
                rendered_val = _single_line(raw)
                source = "default"
            elif entry.name == "AIRGAP_DRYRUN":
                rendered_val = "false" if raw in ("", "0", "false", "no") else "true"
                source = "default"
            else:
                rendered_val = _format_default(entry)

            shown[entry.name] = f"  {entry.name} = {rendered_val}  [{source}]"
            lines.append(shown[entry.name])

    # The keys every site sets come first (the registry's site_sets flag), each line as its
    # section below shows it.
    lines[1:1] = ["", "[Keys every site sets]", *(shown[entry.name] for entry in operator_keys.site_sets_keys())]
    # Only with a limits file: the limits it changes, which are no keys of the registry.
    if described := limits_file.describe(values):
        lines += ["", *described]
    return "\n".join(lines) + "\n"


def _add_unique(items: list[str], message: str) -> None:
    if message not in items:
        items.append(message)


def _effective_with_aliases(values: Mapping[str, str]) -> dict[str, str]:
    eff = dict(values)
    gw = eff.get("GATEWAY_BASE_URL", "")
    if gw:
        for key in _GATEWAY_FALLBACK_KEYS:
            if not eff.get(key):
                eff[key] = gw
    return eff


def check_config(
    values: Mapping[str, str],
    *,
    env_file: Path | None = None,
    ci_rehearsal_process_env: str | None = None,
) -> tuple[list[str], list[str]]:
    """Run static configuration checks. Returns `(errors, warnings)` with fixed messages."""
    errors: list[str] = []
    warnings: list[str] = []

    retired_names = set(operator_keys.retired_key_names())
    forbidden_names = set(settings_file.GATEWAY_KEYS)
    process_only_names = set(operator_keys.PROCESS_ENV_ONLY_KEYS)
    ci_only_names = set(operator_keys.ci_only_example_keys(Path(__file__).resolve().parents[2]))

    # 1. Inspect raw env file for unknown keys, forbidden keys, process-env-only keys
    if env_file is not None and env_file.is_file():
        file_assignments = scan_env_file(env_file)
        unknown, noticed = unknown_keys(env_file)
        for key, non_empty in sorted(file_assignments.items()):
            if key in forbidden_names:
                if non_empty:
                    _add_unique(
                        errors,
                        f"{key} must not be set in airgap.env; store gateway keys in the cluster Secret named by GATEWAY_API_KEY_SECRET",
                    )
                continue
            if key in process_only_names:
                if non_empty:
                    _add_unique(
                        errors,
                        f"{key} is honored from the process environment only and must not be set in airgap.env",
                    )
                continue
            if key in ci_only_names:
                if non_empty:
                    _add_unique(
                        warnings,
                        f"{key} is a GitLab CI/CD variable and is ignored by air-gap scripts",
                    )
                continue
            if key in retired_names:
                # Reported with migration details in step 2 below if non-empty.
                continue
            if key in unknown:
                _add_unique(errors, unknown[key])
            elif key in noticed:
                _add_unique(warnings, noticed[key])
            if key in settings_file.SHELL_ONLY_KEYS and non_empty:
                _add_unique(
                    warnings,
                    f"{key} is read from this file as before. Before the file is kept in git, move it to the shell "
                    "(export): there it is refused (docs/deploy.md#settings-folder)",
                )

    effective = _effective_with_aliases(values)

    # 2. Retired keys (from env or file)
    try:
        model_config.require_no_retired_keys(effective)
    except ValueError as exc:
        for line in str(exc).splitlines()[1:]:
            cleaned = line.strip()
            if cleaned:
                _add_unique(errors, cleaned)

    # 3. Deprecated keys & CI-rehearsal-only overrides
    ci_rehearsal = (
        ci_rehearsal_process_env
        if ci_rehearsal_process_env is not None
        else values.get("CI_REHEARSAL", "")
    )
    for entry in operator_keys.OPERATOR_KEYS:
        raw = values.get(entry.name, "")
        if not raw:
            continue
        if entry.deprecated is not None:
            _add_unique(warnings, f"{entry.name} is deprecated: {entry.deprecated}")
        if entry.ci_rehearsal_only and ci_rehearsal != "1":
            _add_unique(
                errors,
                f"{entry.name} is a CI-rehearsal override and is refused on the release path; use the site sizing keys instead",
            )

    # 4. Product hard rules
    if values.get("EMBED_MODE", "") == "hash":
        _add_unique(errors, "EMBED_MODE=hash is CI/dev only; air-gap uses the in-cluster vLLM endpoint")
    for sc_key in ("STORAGE_CLASS", "SNAPSHOT_STORAGE_CLASS"):
        sc_val = values.get(sc_key, "")
        if sc_val and "nfs" in sc_val.lower():
            _add_unique(errors, f"{sc_key} must not use NFS; Qdrant-adjacent volumes require RWO block storage")

    # 5. Per-key type, bound, enum, and syntax validation
    for entry in operator_keys.OPERATOR_KEYS:
        raw = values.get(entry.name, "")
        if raw == "":
            continue
        tunable = tunables.BY_NAME.get(entry.name)
        if tunable is not None:
            # A site tunable has one parsing rule and one message, its own.
            try:
                tunable.parse(raw, values)
            except ValueError as exc:
                _add_unique(errors, str(exc))
            continue
        if entry.key_type == "bool":
            try:
                model_config.parse_strict_bool(entry.name, raw, False)
            except ValueError as exc:
                _add_unique(errors, str(exc))
        elif entry.key_type == "int":
            if not re.fullmatch(r"[0-9]+", raw):
                _add_unique(errors, _int_bound_message(entry))
            else:
                num = int(raw)
                if (entry.min_value is not None and num < entry.min_value) or (
                    entry.max_value is not None and num > entry.max_value
                ):
                    _add_unique(errors, _int_bound_message(entry))
        elif entry.key_type == "float":
            if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", raw):
                _add_unique(errors, _float_bound_message(entry))
            else:
                fnum = float(raw)
                if (entry.min_value is not None and fnum < entry.min_value) or (
                    entry.max_value is not None and fnum > entry.max_value
                ):
                    _add_unique(errors, _float_bound_message(entry))
        elif entry.key_type == "enum":
            if entry.name == "EMBED_MODE" and raw == "hash":
                continue  # Already reported with specific product-rule message above.
            if raw not in entry.allowed_values:
                allowed = ", ".join(entry.allowed_values)
                _add_unique(errors, f"{entry.name} must be one of: {allowed}")
        elif entry.key_type == "secret-ref":
            if entry.name == "GATEWAY_API_KEY_SECRET_KEY":
                if _SECRET_DATA_KEY.fullmatch(raw) is None:
                    _add_unique(errors, "GATEWAY_API_KEY_SECRET_KEY must be a Kubernetes Secret data key")
            elif len(raw) > 253 or _DNS_SUBDOMAIN.fullmatch(raw) is None:
                _add_unique(errors, f"{entry.name} must be a DNS-subdomain Secret name")

    # Additional syntax checks matching common.sh / map_values.py
    ns = values.get("NAMESPACE", "")
    if ns and (len(ns) > 63 or _DNS_LABEL.fullmatch(ns) is None):
        _add_unique(errors, "NAMESPACE must be a DNS label of at most 63 characters")
    qrel = values.get("QDRANT_RELEASE", "")
    if qrel and (len(qrel) > 253 or _DNS_LABEL.fullmatch(qrel) is None):
        _add_unique(errors, "QDRANT_RELEASE must be a DNS-1123 label")
    for dns_key in ("STORAGE_CLASS", "SNAPSHOT_STORAGE_CLASS", "GATEWAY_CA_CONFIGMAP"):
        val = values.get(dns_key, "")
        if val and (len(val) > 253 or _DNS_SUBDOMAIN.fullmatch(val) is None):
            _add_unique(errors, f"{dns_key} must be a DNS-1123 name (lowercase alphanumerics, '-', '.')")
    work_size = values.get("INGEST_WORK_SIZE", "")
    if work_size and _QDRANT_SIZE.fullmatch(work_size) is None:
        _add_unique(errors, "INGEST_WORK_SIZE must be a positive quantity with a unit (Ki, Mi, Gi or Ti)")
    reg = values.get("INTERNAL_REGISTRY", "")
    if reg and (len(reg) > 253 or _REGISTRY.fullmatch(reg) is None):
        _add_unique(errors, "INTERNAL_REGISTRY must be host[:port][/path] with no spaces, commas or '='")
    sha = values.get("IMAGE_SHA", "")
    if sha and _SHA40.fullmatch(sha) is None:
        _add_unique(errors, "IMAGE_SHA must be a full 40-character lowercase hex git SHA")
    rev = values.get("EMBED_MODEL_REVISION", "")
    if rev and not rev.strip():
        _add_unique(errors, "EMBED_MODEL_REVISION must be a non-blank immutable revision")
    for url_key in _BASE_URL_KEYS:
        val = values.get(url_key, "")
        if val and not val.startswith(("http://", "https://")):
            _add_unique(errors, f"{url_key} must begin with http:// or https://")
    otel = values.get("OTEL_EXPORTER_OTLP_ENDPOINT", "")
    if otel and otel.lower() not in ("off", "none", "false", "0") and not otel.startswith(("http://", "https://")):
        _add_unique(errors, "OTEL_EXPORTER_OTLP_ENDPOINT must be http(s)://... or off/none/false/0")
    retire_raw = values.get("INGEST_RETIRE_DOCS", "")
    if retire_raw:
        for chunk in re.split(r"[,\n]", retire_raw):
            entry_str = chunk.strip(" \t")
            if not entry_str:
                continue
            if entry_str.startswith("@") or entry_str.endswith("@"):
                _add_unique(errors, "INGEST_RETIRE_DOCS entries must be DOCID or DOCID@SOURCEREV (no empty side of '@')")
            elif any(ch in entry_str for ch in ('"', "\\", "*", "?")):
                _add_unique(errors, "INGEST_RETIRE_DOCS must not contain quotes, backslashes or wildcards")
            elif any(ord(ch) < 32 or ord(ch) == 127 for ch in entry_str):
                _add_unique(errors, "INGEST_RETIRE_DOCS must not contain control characters")

    # 6. Cross-key & mutually exclusive validators (reusing model_config owners)
    _check_cross_key_rules(effective, errors)

    return errors, warnings


def _int_bound_message(entry: operator_keys.OperatorKey) -> str:
    if entry.min_value is not None and entry.max_value is not None:
        return f"{entry.name} must be an integer from {entry.min_value} to {entry.max_value}"
    if entry.min_value == 1:
        return f"{entry.name} must be a positive integer"
    return f"{entry.name} must be an integer"


def _float_bound_message(entry: operator_keys.OperatorKey) -> str:
    if entry.min_value is not None and entry.max_value is not None:
        lo = int(entry.min_value) if float(entry.min_value).is_integer() else entry.min_value
        hi = int(entry.max_value) if float(entry.max_value).is_integer() else entry.max_value
        return f"{entry.name} must be a number from {lo} to {hi}"
    return f"{entry.name} must be a number"


def _safe_bool(values: Mapping[str, str], key: str, default: bool) -> bool | None:
    try:
        return model_config.parse_strict_bool(key, values.get(key, ""), default)
    except ValueError:
        return None


def _check_cross_key_rules(effective: Mapping[str, str], errors: list[str]) -> None:
    try:
        model_config.reasoning_overrides(effective)
    except ValueError as exc:
        _add_unique(errors, str(exc))

    # request_overrides refuses the deadline and body-bound rules; queue wait > 0
    # while concurrency > 0 is checked here, empty sides at the chart defaults.
    try:
        req = model_config.request_overrides(effective)
        conc = req.get("requestMaxConcurrent", 4)
        wait = req.get("requestQueueWaitSeconds", 30)
        if conc > 0 and wait == 0:
            _add_unique(
                errors,
                "REQUEST_QUEUE_WAIT_S must be greater than 0 while REQUEST_MAX_CONCURRENT is greater than 0",
            )
    except ValueError as exc:
        _add_unique(errors, str(exc))

    try:
        model_config.network_policy(effective)
    except ValueError as exc:
        _add_unique(errors, str(exc))

    try:
        model_config.feedback_config(effective)
    except ValueError as exc:
        _add_unique(errors, str(exc))

    try:
        model_config.openwebui_config(effective)
    except ValueError as exc:
        _add_unique(errors, str(exc))

    try:
        model_config.team_tools_config(effective)
    except ValueError as exc:
        _add_unique(errors, str(exc))

    try:
        model_config.zos_read_config(effective)
    except ValueError as exc:
        _add_unique(errors, str(exc))

    try:
        model_config.group_statement(effective)
    except ValueError as exc:
        _add_unique(errors, str(exc))

    try:
        model_config.require_zos_bridge_agent_bounds(effective)
    except ValueError as exc:
        _add_unique(errors, str(exc))

    for rule in (model_config.require_one_text_around_hits, model_config.require_plan_effort_sent,
                 model_config.require_model_tools_allowed, model_config.require_model_modes_on,
                 limits_file.require_limits_fit, model_config.require_every_model_starts):
        try:
            rule(effective)
        except ValueError as exc:
            _add_unique(errors, str(exc))

    for rule in (model_config.require_chat_compact_fits, model_config.require_answer_window,
                 model_config.require_splunk_templates_fit):
        try:
            rule(effective)
        except ValueError as exc:
            _add_unique(errors, str(exc))

    try:
        model_config.require_callers_keys_encrypted(effective)
    except ValueError as exc:
        _add_unique(errors, str(exc))

    try:
        model_config.site_eval_config(effective)
    except ValueError as exc:
        _add_unique(errors, str(exc))
    if effective.get("SITE_EVAL_ARMS", "") != "":
        try:
            site_eval_arms.site_eval_arms(effective, effective["SITE_EVAL_ARMS"])
        except ValueError as exc:
            _add_unique(errors, str(exc))

    for fn in (model_config.qdrant_sizing, model_config.ingest_resources, model_config.agent_resources):
        try:
            fn(effective)
        except ValueError as exc:
            _add_unique(errors, str(exc))

    if _safe_bool(effective, "INGEST_AUTHORIZE_FROM_CATALOG", False) is True:
        retire = [c.strip(" \t") for c in re.split(r"[,\n]", effective.get("INGEST_RETIRE_DOCS", "")) if c.strip(" \t")]
        if not retire:
            _add_unique(errors, "INGEST_AUTHORIZE_FROM_CATALOG requires INGEST_RETIRE_DOCS")

    # map_values.py enables metrics only on exact `METRICS_ENABLED=true`.
    sm = _safe_bool(effective, "SERVICEMONITOR_ENABLED", False)
    metrics = effective.get("METRICS_ENABLED", "") == "true"
    if sm is True and not metrics:
        _add_unique(
            errors,
            "SERVICEMONITOR_ENABLED=true requires METRICS_ENABLED=true: refusing to monitor a disabled endpoint",
        )

    if effective.get("GATEWAY_API_KEY_SECRET_KEY", "") and not effective.get("GATEWAY_API_KEY_SECRET", ""):
        _add_unique(errors, "GATEWAY_API_KEY_SECRET_KEY requires GATEWAY_API_KEY_SECRET")

    for name in ("OPENOBSERVE_RUN_AS_ID", "OPENOBSERVE_RETENTION_DAYS"):
        if effective.get(name, "") and effective.get("OTEL_EXPORTER_OTLP_ENDPOINT", ""):
            _add_unique(
                errors,
                f"{name} requires the bundled OpenObserve (tracing on, empty OTEL_EXPORTER_OTLP_ENDPOINT)",
            )

    pol_keys = ("QDRANT_SHARD_NUMBER", "QDRANT_REPLICATION_FACTOR", "QDRANT_WRITE_CONSISTENCY_FACTOR")
    pol_vals = {k: effective.get(k, "") for k in pol_keys}
    present = [k for k, v in pol_vals.items() if v != ""]
    if 0 < len(present) < 3:
        missing = [k for k in pol_keys if not pol_vals[k]]
        _add_unique(errors, f"collection distribution policy is incomplete (missing: {' '.join(missing)})")
    elif len(present) == 3 and all(re.fullmatch(r"[0-9]+", pol_vals[k]) for k in pol_keys):
        if int(pol_vals["QDRANT_WRITE_CONSISTENCY_FACTOR"]) > int(pol_vals["QDRANT_REPLICATION_FACTOR"]):
            _add_unique(errors, "QDRANT_WRITE_CONSISTENCY_FACTOR must not exceed QDRANT_REPLICATION_FACTOR")

    # GATEWAY_BASE_URL already fills an empty LLM_BASE_URL in `effective`.
    if effective.get("LLM_MODEL_REASONING", "") and not effective.get("LLM_BASE_URL", ""):
        _add_unique(errors, "LLM_BASE_URL is required when LLM_MODEL_REASONING is set")

    if _safe_bool(effective, "CONTEXTUAL_EMBED_ENABLED", False) is True:
        for req_key in ("CONTEXT_LLM_BASE_URL", "CONTEXT_LLM_MODEL"):
            if not effective.get(req_key, ""):
                _add_unique(errors, f"{req_key} is required when CONTEXTUAL_EMBED_ENABLED is set")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="config_tool.py",
        description="Inspect and validate air-gap operator configuration.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_show = sub.add_parser("show", help="Print effective configuration grouped by section.")
    p_show.add_argument("--env-file", default="", help="Selected airgap.env path (if any).")
    p_show.add_argument("--cli-keys", default=None, help="Space-separated keys set in caller env/CLI.")

    p_show.add_argument("--model-keys", default="", help="Space-separated keys the models file set.")

    p_check = sub.add_parser("check", help="Check operator configuration for errors and warnings.")
    p_check.add_argument("--env-file", default="", help="Selected airgap.env path (if any).")
    p_check.add_argument(
        "--warn-only",
        action="store_true",
        help="Emit findings as WARNING lines and exit 0 (used by validate.sh).",
    )

    p_unknown = sub.add_parser("unknown-keys", help="Refuse names in airgap.env that this release does not know.")
    p_unknown.add_argument("--env-file", required=True, help="Selected airgap.env path.")

    p_files = sub.add_parser("named-files", help="Print one hash of the files that the settings name.")
    p_files.add_argument("--env-file", required=True, help="Selected airgap.env path.")

    p_unmerged = sub.add_parser("unmerged-files", help="Print the keys whose file is not committed in the settings folder.")
    p_unmerged.add_argument("--env-file", required=True, help="Selected airgap.env path.")

    p_among = sub.add_parser("settings-among", help="Of these keys, print the ones that are settings of a deploy.")
    p_among.add_argument("keys", help="Space-separated keys.")

    args = parser.parse_args(argv)
    if args.command == "settings-among":
        shell = {*settings_file.SHELL_ONLY_KEYS, *NO_DEPLOY_PATHS, "AIRGAP_DRYRUN"}
        print(" ".join(key for key in args.keys.split() if key not in shell))
        return 0
    env_file = Path(args.env_file) if args.env_file else None
    try:
        # Like every stage: a site tunable named on the task command line never arrived.
        tunables.refuse_task_variables(os.environ.get(tunables.TASK_VARIABLES_ENV, ""))
    except ValueError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1

    if args.command == "show":
        cli_keys = set(args.cli_keys.split()) if args.cli_keys is not None else None
        sys.stdout.write(render_show(os.environ, env_file=env_file, cli_keys=cli_keys,
                                     model_keys=frozenset(args.model_keys.split())))
        return 0

    if args.command == "named-files":
        print(named_files(Path(args.env_file).parent, os.environ))
        return 0

    if args.command == "unmerged-files":
        print(" ".join(unmerged_files(Path(args.env_file).parent, os.environ)))
        return 0

    if args.command == "unknown-keys":
        unknown, noticed = unknown_keys(Path(args.env_file))
        for msg in noticed.values():
            print(f"    Notice: {msg}")
        for msg in unknown.values():
            print(f"FAIL: E_UNKNOWN_KEY: {msg}", file=sys.stderr)
        return 1 if unknown else 0

    errors, warnings = check_config(os.environ, env_file=env_file)
    if args.warn_only:
        # validate.sh reports these once, by `unknown-keys`.
        own = {msg for found in (unknown_keys(env_file) if env_file else ()) for msg in found.values()}
        errors, warnings = ([msg for msg in found if msg not in own] for found in (errors, warnings))
        for msg in errors:
            print(f"WARNING: config check: {msg}", file=sys.stderr)
        for msg in warnings:
            print(f"WARNING: config check: {msg}", file=sys.stderr)
        return 0

    for msg in errors:
        print(f"ERROR: {msg}", file=sys.stderr)
    for msg in warnings:
        print(f"WARNING: {msg}", file=sys.stderr)
    if errors:
        return 1
    if warnings:
        print(f"OK: configuration check passed ({len(warnings)} warning(s))")
    else:
        print("OK: configuration check passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
