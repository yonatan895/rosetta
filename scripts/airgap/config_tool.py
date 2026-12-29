#!/usr/bin/env python3
"""Operator configuration inspection and static checking: `airgap:config show` and `check`.

Stdlib only (`python3 -I`-safe on the bastion, no `rosetta` imports). Receipt-safe: `show`
prints key names, non-secret values, secret-ref names, `<redacted>` and provenance, never secret
contents; `check` emits fixed messages naming keys and rules, never operator or secret values."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path

try:
    from scripts.airgap import env_file as settings_file
    from scripts.airgap import (
        key_forms,
        limits_file,
        model_config,
        operator_keys,
        presets,
        site_eval_arms,
        systems_file,
        tunables,
    )
    from scripts.airgap.key_values import Keys, own, refusals, rule
except ModuleNotFoundError:
    # Run as a file (`python3 -I`): search sibling after stdlib.
    sys.path.append(str(Path(__file__).resolve().parent))
    import env_file as settings_file  # type: ignore[no-redef]
    import key_forms  # type: ignore[no-redef]
    import limits_file  # type: ignore[no-redef]
    import model_config  # type: ignore[no-redef]
    import operator_keys  # type: ignore[no-redef]
    import presets  # type: ignore[no-redef]
    import site_eval_arms  # type: ignore[no-redef]
    import systems_file  # type: ignore[no-redef]
    import tunables  # type: ignore[no-redef]
    from key_values import Keys, own, refusals, rule  # type: ignore[no-redef]

_GATEWAY_FALLBACK_KEYS = ("EMBED_BASE_URL", "LLM_BASE_URL", "RERANK_BASE_URL", "CONTEXT_LLM_BASE_URL")
_LABEL = r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?"
_SUBDOMAIN = r"[a-z0-9](?:[-a-z0-9.]*[a-z0-9])?"
_ANY = sys.maxsize
# What this command alone checks of a key, or says in words of its own: the shape of the whole value, the most characters, the
# words. Those for a whole number and a choice are in _in_own_words; every other key is refused in its row's (key_forms.py).
_SHAPES = {
    "GATEWAY_API_KEY_SECRET_KEY": (r"[A-Za-z0-9._-]+", 253, "must be a Kubernetes Secret data key"),
    **dict.fromkeys(("GATEWAY_API_KEY_SECRET", "PULL_SECRET"), (_SUBDOMAIN, 253, "must be a DNS-subdomain Secret name")),
    "NAMESPACE": (_LABEL, 63, "must be a DNS label of at most 63 characters"),
    "QDRANT_RELEASE": (_LABEL, 253, "must be a DNS-1123 label"),
    **dict.fromkeys(("STORAGE_CLASS", "SNAPSHOT_STORAGE_CLASS", "GATEWAY_CA_CONFIGMAP"), (
        _SUBDOMAIN, 253, "must be a DNS-1123 name (lowercase alphanumerics, '-', '.')")),
    "INGEST_WORK_SIZE": (r"[1-9][0-9]*(?:\.[0-9]+)?(?:Ki|Mi|Gi|Ti)", _ANY, "must be a positive quantity with a unit (Ki, Mi, Gi or Ti)"),
    "INTERNAL_REGISTRY": (r"[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:[0-9]{1,5})?(/[a-z0-9]+([._-][a-z0-9]+)*)*", 253,
                          "must be host[:port][/path] with no spaces, commas or '='"),
    "IMAGE_SHA": (r"[0-9a-f]{40}", _ANY, "must be a full 40-character lowercase hex git SHA"),
    "EMBED_MODEL_REVISION": (r"\s*\S(?s:.*)", _ANY, "must be a non-blank immutable revision"),
    "OTEL_EXPORTER_OTLP_ENDPOINT": (r"(?ai:off|none|false|0)|https?://(?s:.*)", _ANY, "must be http(s)://... or off/none/false/0"),
}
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


def unknown_keys(path: Path) -> tuple[dict[str, str], str]:
    """env_file.unknown_keys with this release's keys, which common.sh gives it from its own two lists."""
    return settings_file.unknown_keys(path, [*operator_keys.OPERATOR_KEYS_BY_NAME], [*operator_keys.retired_key_names()])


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

            # Precedence: env/CLI > file > preset > default. The models file's keys have no other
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
            elif raw != "" and entry.name in presets.chosen(values):
                source = f"set (preset {values[presets.SELECT_KEY]})"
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
    if described := systems_file.describe(values):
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
    process_only_names = set(settings_file.PROCESS_ENV_ONLY_KEYS)
    ci_only_names = set(settings_file.ci_only_example_keys(Path(__file__).resolve().parents[2]))

    # 1. Inspect raw env file for unknown keys, forbidden keys, process-env-only keys
    if env_file is not None and env_file.is_file():
        file_assignments = scan_env_file(env_file)
        unknown, notice = unknown_keys(env_file)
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
            if key in settings_file.SHELL_ONLY_KEYS and non_empty:
                _add_unique(
                    warnings,
                    f"{key} is read from this file as before. Before the file is kept in git, move it to the shell "
                    "(export): there it is refused (docs/deploy.md#settings-folder)",
                )
        if notice:
            warnings.append(notice)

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

    # 5. Each key alone
    for entry in operator_keys.OPERATOR_KEYS:
        raw = values.get(entry.name, "")
        for said in _in_own_words(entry, raw) if raw else ():
            _add_unique(errors, said)
        if entry.name in tunables.BY_NAME or entry.key_type in ("float", "secret-ref") or entry.name.endswith("_BASE_URL"):
            for said in refusals(values, own(entry.name)):
                _add_unique(errors, said)

    # 6. Cross-key & mutually exclusive validators (reusing model_config owners)
    _check_cross_key_rules(effective, errors)

    # 7. A sign-in that fails while every command succeeds. Only a person knows who issued that certificate.
    if values.get("OPENWEBUI_ENABLED", "") in ("", "true") and values.get("OPENWEBUI_OIDC_PROVIDER_URL") and not values.get("OPENWEBUI_IDP_CA_FILE"):
        warnings.append(
            "OPENWEBUI_IDP_CA_FILE is empty, so Open WebUI trusts only public CAs at sign-in. If a CA of your own issued the "
            "certificate of the identity provider (OPENWEBUI_OIDC_PROVIDER_URL), nobody can sign in: set the key to a PEM file "
            "with that CA (root and intermediates). A CA in GATEWAY_CA_CONFIGMAP does not count here")

    # 8. Keys that are set and change nothing (docs/deploy.md#no-effect)
    warnings += operator_keys.keys_without_effect(values)

    return errors, warnings


def _in_own_words(entry: operator_keys.OperatorKey, raw: str) -> Iterator[str]:
    """What only this command says of a value alone."""
    least, most = entry.min_value, entry.max_value
    if entry.name in tunables.BY_NAME:
        return
    if entry.name in _SHAPES:
        shape, longest, words = _SHAPES[entry.name]
        if len(raw) > longest or re.fullmatch(shape, raw) is None:
            yield f"{entry.name} {words}"
    elif entry.name == "INGEST_RETIRE_DOCS":
        for named in key_forms.READERS[entry.form](entry.name, raw):
            if named.startswith("@") or named.endswith("@"):
                yield "INGEST_RETIRE_DOCS entries must be DOCID or DOCID@SOURCEREV (no empty side of '@')"
            elif any(char in named for char in ('"', "\\", "*", "?")):
                yield "INGEST_RETIRE_DOCS must not contain quotes, backslashes or wildcards"
            elif any(ord(char) < 32 or ord(char) == 127 for char in named):
                yield "INGEST_RETIRE_DOCS must not contain control characters"
    elif entry.key_type == "bool":
        try:
            model_config.parse_strict_bool(entry.name, raw, False)
        except ValueError as exc:
            yield str(exc)
    elif entry.key_type == "int":
        if not re.fullmatch(r"[0-9]{1,4300}", raw) or int(raw) < (least or 0) or most is not None and int(raw) > most:
            yield f"{entry.name} must be " + ("a positive integer" if most is None else f"an integer from {least} to {most}")
    elif entry.key_type == "enum" and raw not in entry.allowed_values and (entry.name, raw) != ("EMBED_MODE", "hash"):  # said above
        yield f"{entry.name} must be one of: {', '.join(entry.allowed_values)}"


@rule
def _a_full_agent_waits(keys: Keys) -> Iterator[str]:
    if keys["REQUEST_MAX_CONCURRENT"] > 0 and keys["REQUEST_QUEUE_WAIT_S"] == 0:
        yield "REQUEST_QUEUE_WAIT_S must be greater than 0 while REQUEST_MAX_CONCURRENT is greater than 0"


@rule
def _data_key_has_a_secret(keys: Keys) -> Iterator[str]:
    if keys.given("GATEWAY_API_KEY_SECRET_KEY") and not keys.given("GATEWAY_API_KEY_SECRET"):
        yield "GATEWAY_API_KEY_SECRET_KEY requires GATEWAY_API_KEY_SECRET"


@rule
def _policy_is_whole(keys: Keys) -> Iterator[str]:
    missing = [key for key in _COLLECTION_POLICY_PRESET if not keys.given(key)]
    if missing and len(missing) < len(_COLLECTION_POLICY_PRESET):
        yield f"collection distribution policy is incomplete (missing: {' '.join(missing)})"
    elif not missing and keys["QDRANT_WRITE_CONSISTENCY_FACTOR"] > keys["QDRANT_REPLICATION_FACTOR"]:
        yield "QDRANT_WRITE_CONSISTENCY_FACTOR must not exceed QDRANT_REPLICATION_FACTOR"


def _check_cross_key_rules(effective: Mapping[str, str], errors: list[str]) -> None:
    arms = effective.get("SITE_EVAL_ARMS", "")
    # What the rows of these say shows the value. This command never does, and has refused them in its own words.
    shown = refusals(effective, own("SERVICEMONITOR_ENABLED", *_COLLECTION_POLICY_PRESET))
    for said in refusals(
            effective, tunables.overrides, *model_config.REASONING_CHECKS, *model_config.REQUEST_CHECKS, _a_full_agent_waits,
            *model_config.ACCESS_CHECKS, *model_config.TEAM_CHECKS, model_config.zos_read_config, model_config.group_statement,
            model_config.require_zos_bridge_agent_bounds, model_config.require_one_text_around_hits,
            model_config.require_plan_effort_sent, model_config.require_model_tools_allowed,
            model_config.require_model_modes_on, limits_file.require_limits_fit, model_config.require_every_model_starts,
            model_config.require_chat_compact_fits, model_config.require_task_window_fits, model_config.require_answer_window,
            model_config.require_splunk_templates_fit, model_config.require_callers_keys_encrypted,
            model_config.site_eval_config, *((lambda values: site_eval_arms.site_eval_arms(values, arms),) if arms else ()),
            model_config.qdrant_sizing, model_config.sized("INGEST"), model_config.sized("AGENT"),
            model_config.catalog_authorizes_a_removal, model_config.monitor_has_metrics, _data_key_has_a_secret,
            model_config.openobserve_is_bundled, _policy_is_whole, model_config.models_have_addresses):
        if said not in shown:
            _add_unique(errors, said)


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

    errors, warnings = check_config(os.environ, env_file=env_file)
    if args.warn_only:
        # validate.sh reports these once, by refuse_unknown_keys (common.sh) and describe_tunables (preflight.sh).
        unknown, notice = unknown_keys(env_file) if env_file else ({}, "")
        own = {*unknown.values(), notice, *operator_keys.keys_without_effect(os.environ)}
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
