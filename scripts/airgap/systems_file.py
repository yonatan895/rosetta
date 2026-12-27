#!/usr/bin/env python3
"""systems.yaml: the z/OS systems a site reads, one connector for each z/OS service user
(docs/deploy.md#systems-file, ADR-0012).

  systems_file.py ENV_FILE NAME CLI_KEYS   print the shell assignments common.sh evaluates
  systems_file.py --connectors             print "DEPLOYMENT USER_SECRET TOKEN_SECRET" for each connector
  systems_file.py --program-keys           print the Secret with the model's key, for each connector with programs
  systems_file.py --goals-secret           print the Secret of the worker that reaches goals, or an empty line
  systems_file.py --describe PREFIX        print what validate and deploy show

ZOS_SYSTEMS_FILE names the file; common.sh runs this right after the operator file. Each entry is held
as the operator keys of a site with one system, so model_config.zos_read_config judges it by the same
rules. No entry narrows what is read: the security product's profile of its z/OS user alone decides.
The YAML is taken as strictly as models.yaml (models_file.py). A refusal names the line and the field,
never what the file holds there.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import shlex
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

try:
    from scripts.airgap import models_file
except ModuleNotFoundError:
    # Run as a file (python3 -I): the sibling, searched after the standard library.
    sys.path.append(str(Path(__file__).resolve().parent))
    import models_file  # type: ignore[no-redef]

# The job library's own rules for its settings, as plain modules: the bastion has the files and not the
# package's dependencies. Searched after the standard library.
_RULES = Path(__file__).resolve().parents[2] / "src" / "rosetta" / "zos_jobs" / "form.py"
sys.path.append(str(_RULES.parent))
import form as job_form
import jobstatement
import language_form

sys.path.remove(str(_RULES.parent))
_OURS = _RULES.parents[1] / "coding_loop" / "languages"

SELECT_KEY = "ZOS_SYSTEMS_FILE"
# What common.sh exports of the file for the stages of one run.
RESOLVED_ENV = "AIRGAP_SYSTEMS"
GROUPS_KEY = "ZOS_TOOL_GROUPS"
CONNECTORS_MAX, SYSTEMS_MAX, HINTS_MAX, HINT_NAME_MAX, HINT_MAX = 16, 16, 12, 44, 160
GROUPS_MAX = 8  # different groups of all connectors together, as the agent's ZOS_TOOL_GROUPS holds

_PORT = {"type": "integer", "minimum": 1, "maximum": 65535}
_TEXT = {"type": "string"}
# Each field and the operator key whose rule it takes.
FIELDS: dict[str, tuple[str, Mapping[str, object]]] = {
    "user_secret": ("ZOS_READ_SECRET", _TEXT),
    "token_secret": ("ZOS_BRIDGE_TOKEN_SECRET", _TEXT),
    "spool_dds": ("ZOS_READ_SPOOL_DDS", {"type": "array", "minItems": 1, "items": _TEXT}),
    "program_reader": ("ZOS_READ_PROGRAM_READER", {"type": "boolean"}),
    "java_reader": ("ZOS_READ_JAVA_READER", {"type": "boolean"}),
    "program_map": ("ZOS_READ_PROGRAM_MAP", {"type": "boolean"}),
    "ftp.host": ("ZOS_FTP_HOST", _TEXT),
    "ftp.host_ip": ("ZOS_FTP_HOST_IP", _TEXT),
    "ftp.port": ("ZOS_FTP_PORT", _PORT),
    "ftp.passive_ports": ("ZOS_FTP_PASSIVE_PORTS", _TEXT),
    "ftp.transport": ("ZOS_FTP_TRANSPORT_MODE", _TEXT),
    "ftp.plain_accepted": ("ZOS_FTP_PLAIN_ACCEPTED", {"type": "boolean"}),
    "ftp.ca_file": ("ZOS_FTP_CA_FILE", _TEXT),
    "ftp.encoding": ("ZOS_FTP_ENCODING", _TEXT),
    "ftp.dataset_form": ("ZOS_FTP_DATASET_FORM", _TEXT),
    "ftp.member_form": ("ZOS_FTP_MEMBER_FORM", _TEXT),
    "ftp.max_sessions": ("ZOS_FTP_MAX_SESSIONS", {"type": "integer", "minimum": 0, "maximum": 32}),
}
CONNECTIONS = ("ftp", "zosmf")
# What only this file can say, held under its own name: no operator key has it.
ZOSMF_FIELDS: dict[str, Mapping[str, object]] = {
    "zosmf.host": _TEXT,
    "zosmf.host_ip": _TEXT,
    "zosmf.port": _PORT,
    "zosmf.ca_file": _TEXT,
    "zosmf.code_page": _TEXT,
}
_OF_FIELD = {**FIELDS, **{field: (field, spec) for field, spec in ZOSMF_FIELDS.items()},
             "connection": ("connection", {"type": "string", "enum": CONNECTIONS})}
# The access rule of ours that a site with one system may still have, and what replaces it here.
DECIDED = {"ZOS_READ_DATASET_ALLOWLIST": "security-product", "ZOS_READ_JES_JOBNAME_PREFIXES": "security-product"}
_LISTS = (*DECIDED, "ZOS_READ_LIBRARY_ALLOWLIST", "ZOS_READ_JES_OWNER_PREFIXES")
# Every key this file is the one place for.
REPLACED = (*(key for key, _ in FIELDS.values()), GROUPS_KEY, *_LISTS)

_ID = re.compile(r"[a-z](?:[a-z0-9-]{0,14}[a-z0-9])?")
_SYSTEM = re.compile(r"[A-Z0-9#$@]{1,8}")  # as src/rosetta/site_map.py; a test holds the two equal
_LINE = re.compile(r"[^<>`\x00-\x1f\x7f]+")
# The fields of a jobs block (ADR-0027) besides enabled, system, groups and volume_hints; those in `required` have no default.
_JOBS_TEXT = {"prefix": "", "volume": "", "job_prefix": "", "job_card": "", "code_page": "IBM-1047", "results": "data_sets"}
_JOBS_REQUIRED = ("groups", "prefix", "volume", "job_prefix", "job_card")
_JOBS_LISTS = {"macro_libraries": ["SYS1.MACLIB", "SYS1.MODGEN"], "step_libraries": []}
_JOBS_LIBRARIES_MAX, JOB_CARD_MAX = 20, 4096
# The fields of the programs block in it (ADR-0028) besides enabled and the two lists; `prefix` is that of the jobs with one qualifier
# more where none is set. The paths that a language needs have no default, and are there only where they are set.
_PROGRAMS: dict[str, tuple[Mapping[str, object], str | int | None]] = {
    "key_secret": (_TEXT, ""), "sysname": (_TEXT, ""), "prefix": (_TEXT, ""),
    "tasks_a_day": ({"type": "integer", "minimum": 1, "maximum": job_form.TASKS_A_DAY_MAX}, 10),
    "keep_days": ({"type": "integer", "minimum": 1, "maximum": job_form.KEEP_DAYS_MAX}, 30),
    **dict.fromkeys(job_form.PATHS, (_TEXT, None))}
_RUNS, _GATEWAY_IPS_MAX = ".RUNS", 4
_VOLUME = re.compile(r"[A-Z0-9#$@]{1,6}")
_NARROWS = re.compile(r"(?:allow|permit|dataset|data_set|librar|prefix|job_?name|member)")


def _entries(node: models_file.Node, where: str, most: int) -> list[models_file.Node]:
    if node.kind != "list" or not 0 < len(node.items) <= most:
        raise models_file.Refused(node.line, f"{where} must be a list of 1 to {most} entries")
    return node.items


def _line(node: models_file.Node, where: str, most: int) -> str:
    text = models_file.leaf(node, {"type": "string", "maxLength": most}, where)
    if _LINE.fullmatch(text) is None:
        raise models_file.Refused(node.line, f"{where} must be one line without < > or a backquote")
    return text


def _system(node: models_file.Node, where: str) -> str:
    if node.kind != "scalar" or _SYSTEM.fullmatch(node.text) is None:
        raise models_file.Refused(node.line, f"{where} must be a system name of 1 to 8 characters in upper case")
    return node.text


def _unknown(key: models_file.Node, where: str) -> models_file.Refused:
    if _NARROWS.search(key.text):
        return models_file.Refused(key.line, f"{where} takes no list of names: the security product's profile of the "
                                             "z/OS user alone decides what is read. A hint can say what to prefer")
    return models_file.Refused(key.line, f"a field that {where} does not take (docs/deploy.md#systems-file lists them)")


def _groups(node: models_file.Node, where: str) -> list[str]:
    groups = [_line(one, f"each entry of {where}", 256) for one in _entries(node, where, GROUPS_MAX)]
    if any("," in one for one in groups):
        raise models_file.Refused(node.line, f"each entry of {where} must be one group name, without a comma")
    return groups


def _languages(node: models_file.Node) -> dict[str, dict[str, Any]]:
    """The languages of programs that the site describes itself (docs/deploy.md#site-languages), judged by the rules of the service, also where no
    connector names them. Of one of ours only what differs is written."""
    if node.kind != "mapping":
        raise models_file.Refused(node.line, "languages must map names to descriptions")
    held = {}
    for key, value in models_file.fields(node, "languages"):
        name, where = key.text, f"languages.{key.text}"
        if name in job_form.LANGUAGES and not ours(name):
            raise models_file.Refused(key.line, f"{where} cannot be described here: programs in it need code of Rosetta's own")
        held[name] = {**ours(name), **_described(value, where)}
        try:
            language_form.check(name, held[name])
        except language_form.Mistake as exc:
            raise models_file.Refused(_line_of(value, exc.place, exc.line), f"{where}{'.' if exc.place else ' '}{exc}") from None
    return held


def _line_of(node: models_file.Node, place: Sequence[str | int], line: int) -> int:
    """The file's line of a place in a description, and there of a line in its text. That of the description, for a field that it does not write."""
    for step in place:
        inner = node.items[step - 1:step] if isinstance(step, int) else [value for key, value in node.pairs if key.text == step]
        if not inner:
            return node.line
        node = inner[0]
    return node.line + line  # the first line of a block text stands under its field


def _programs(node: models_file.Node, where: str, jobs: Mapping[str, Any], described: Sequence[str]) -> dict[str, Any]:
    """A programs block (docs/deploy.md#zos-programs), judged by the rules of the service that runs them, also while it is off."""
    if node.kind != "mapping":
        raise models_file.Refused(node.line, f"{where} must be a mapping of fields")
    held: dict[str, Any] = {name: default for name, (_, default) in _PROGRAMS.items() if default is not None} | {
        "languages": [], "gateway_ip": []}
    lines = {}
    for key, value in models_file.fields(node, where):
        name, place = key.text, f"{where}.{key.text}"
        lines[name] = value.line
        if name == "enabled":
            held[name] = models_file.leaf(value, {"type": "boolean"}, place) == "true"
        elif name == "languages":
            held[name] = [models_file.leaf(one, _TEXT, f"each entry of {place}") for one in _entries(value, place, _JOBS_LIBRARIES_MAX)]
        elif name == "gateway_ip":
            held[name] = [_address(one, place) for one in (_entries(value, place, _GATEWAY_IPS_MAX) if value.kind == "list" else [value])]
        elif name in _PROGRAMS:
            spec, default = _PROGRAMS[name]
            text = models_file.leaf(value, spec, place)
            held[name] = int(text) if isinstance(default, int) else text
        else:
            raise models_file.Refused(key.line, f"a field that {where} does not take (docs/deploy.md#zos-programs lists them)")
    for needed in ("enabled", "languages", "key_secret", "sysname"):
        if needed not in lines:
            raise models_file.Refused(node.line, f"{where} must set {needed}")
    held["prefix"] = held["prefix"] or jobs["prefix"] + _RUNS
    try:
        job_form.check_programs(results=jobs["results"], described=described, **{
            name: held[name] for name in ("prefix", "sysname", "languages", "tasks_a_day", "keep_days")},
            paths={name: held[name] for name in job_form.PATHS if name in held})
    except job_form.FormError as exc:
        raise models_file.Refused(lines.get(exc.field, node.line), f"{where}.{exc}") from None
    return held


def _dumps(node: models_file.Node, where: str) -> dict[str, Any]:
    """A dumps block (docs/deploy.md#zos-dumps), judged by the rules of the service that has the dumps read, also while it is off."""
    if node.kind != "mapping":
        raise models_file.Refused(node.line, f"{where} must be a mapping of fields")
    held: dict[str, Any] = {"miglib": [], "parmlib": []}
    lines = {}
    for key, value in models_file.fields(node, where):
        name, place = key.text, f"{where}.{key.text}"
        lines[name] = value.line
        if name == "enabled":
            held[name] = models_file.leaf(value, {"type": "boolean"}, place) == "true"
        elif name in held:
            held[name] = [models_file.leaf(one, _TEXT, f"each entry of {place}") for one in _entries(value, place, _JOBS_LIBRARIES_MAX)]
        else:
            raise models_file.Refused(key.line, f"a field that {where} does not take (docs/deploy.md#zos-dumps lists them)")
    if "enabled" not in lines:
        raise models_file.Refused(node.line, f"{where} must set enabled")
    try:
        job_form.check_dumps(miglib=held["miglib"], parmlib=held["parmlib"])
    except job_form.FormError as exc:
        raise models_file.Refused(lines[exc.field], f"{where}.{exc}") from None
    return held


def ours(language: str) -> dict[str, Any]:
    """The description of a language that this release has as a file; {} for any other."""
    file = _OURS / f"{language}.yaml"
    return _described(models_file.tree(file.read_text(encoding="utf-8")), file.name) if file.is_file() else {}


def _described(node: models_file.Node, where: str) -> dict[str, Any]:
    held: dict[str, Any] = json.loads(models_file.leaf(node, {"type": "object"}, where))
    return held


def _address(node: models_file.Node, where: str) -> str:
    try:
        return str(ipaddress.IPv4Address(models_file.leaf(node, _TEXT, where)))
    except ipaddress.AddressValueError:
        raise models_file.Refused(node.line, f"{where} must be an IPv4 address without a prefix length, or a list of at most "
                                             f"{_GATEWAY_IPS_MAX}") from None


def _jobs(node: models_file.Node, where: str, systems: Sequence[str], host: str, described: Sequence[str]) -> dict[str, Any]:
    """A jobs block (docs/deploy.md#zos-jobs), judged by the rules of the service that runs the jobs. A block that is off
    is judged too, so that switching it on shows nothing new."""
    if node.kind != "mapping":
        raise models_file.Refused(node.line, f"{where} must be a mapping of fields")
    held: dict[str, Any] = {**_JOBS_TEXT, **_JOBS_LISTS, "enabled": False, "volume_hints": {}, "max_kept": 0, "system": ""}
    lines = {"job_card": node.line}
    programs: models_file.Node | None = None
    for key, value in models_file.fields(node, where):
        name, place = key.text, f"{where}.{key.text}"
        lines[name] = value.line
        if name == "enabled":
            held[name] = models_file.leaf(value, {"type": "boolean"}, place) == "true"
        elif name == "programs":
            programs = value
        elif name == "dumps":
            held[name] = _dumps(value, place)
        elif name == "system":
            held[name] = _system(value, place)
        elif name == "groups":
            held[name] = _groups(value, place)
        elif name == "max_kept":
            held[name] = int(models_file.leaf(value, {"type": "integer", "minimum": 1, "maximum": job_form.KEPT_MAX}, place))
        elif name == "job_card":
            if value.kind != "scalar" or not 0 < len(value.text) <= JOB_CARD_MAX:
                raise models_file.Refused(value.line, f"{place} must be the text of a JOB statement: write `job_card: |` and "
                                                      f"the lines under it, at most {JOB_CARD_MAX} characters")
            held[name] = value.text
        elif name in _JOBS_TEXT:
            held[name] = models_file.leaf(value, _TEXT, place)
        elif name in _JOBS_LISTS:
            held[name] = [models_file.leaf(one, _TEXT, f"each entry of {place}")
                          for one in _entries(value, place, _JOBS_LIBRARIES_MAX)]
        elif name == "volume_hints":
            pairs = models_file.fields(value, place) if value.kind == "mapping" else []
            if not 0 < len(pairs) <= HINTS_MAX or any(_VOLUME.fullmatch(one.text) is None for one, _ in pairs):
                raise models_file.Refused(value.line, f"{place} must map 1 to {HINTS_MAX} volume serials to what is said of them")
            held[name] = {one.text: _line(says, f"{place}.{one.text}", HINT_MAX) for one, says in pairs}
        else:
            raise models_file.Refused(key.line, f"a field that {where} does not take (docs/deploy.md#zos-jobs lists them)")
    for needed in ("enabled", *_JOBS_REQUIRED):
        if needed not in lines or (needed == "job_card" and not held["job_card"]):
            raise models_file.Refused(node.line, f"{where} must set {needed}")
    if held["system"] and held["system"] not in systems:
        raise models_file.Refused(lines["system"], f"{where}.system must be one of the systems of this entry")
    if not held["system"] and len(systems) > 1:
        raise models_file.Refused(node.line, f"{where} must set system: this entry speaks for several, and jobs run on one of "
                                             f"them, the one that {host} reaches")
    held["system"] = held["system"] or systems[0]
    held["max_kept"] = held["max_kept"] or job_form.KEPT_DEFAULT.get(held["results"], 1)
    try:
        job_form.check(**{name: held[name] for name in (
            "prefix", "volume", "job_prefix", "code_page", "results", *_JOBS_LISTS, "max_kept")})
    except job_form.FormError as exc:
        raise models_file.Refused(lines.get(exc.field, node.line), f"{where}.{exc}") from None
    if programs is not None:
        held["programs"] = _programs(programs, f"{where}.programs", held, described)
    try:
        statement = jobstatement.JobStatement.parse(held["job_card"])
        if programs is not None and held["programs"]["enabled"]:
            statement.require_one_run(spool=held["results"] == "spool")
    except jobstatement.JobStatementError as exc:
        # The first line of a block text stands under its field.
        raise models_file.Refused(lines["job_card"] + exc.line, f"{where}.job_card: {exc}") from None
    return held


def _connector(node: models_file.Node, where: str, described: Sequence[str]) -> dict[str, Any]:
    if node.kind != "mapping":
        raise models_file.Refused(node.line, f"{where} must be a mapping of fields")
    settings: dict[str, str] = {}
    jobs: models_file.Node | None = None
    found: dict[str, Any] = {"enabled": True, "hints": [], "settings": settings}
    for key, value in models_file.fields(node, where):
        place = f"{where}.{key.text}"
        if key.text == "systems":
            found["systems"] = [_system(one, f"each entry of {place}") for one in _entries(value, place, SYSTEMS_MAX)]
        elif key.text == "groups":
            settings[GROUPS_KEY] = ",".join(_groups(value, place))
        elif key.text == "jobs":
            jobs = value
        elif key.text == "enabled":
            found["enabled"] = models_file.leaf(value, {"type": "boolean"}, place) == "true"
        elif key.text == "hints":
            for one in _entries(value, place, HINTS_MAX):
                pair = {name.text: text for name, text in models_file.fields(one, place)} if one.kind == "mapping" else {}
                if set(pair) != {"name", "says"}:
                    raise models_file.Refused(one.line, f"each entry of {place} must have name and says, and nothing else")
                found["hints"].append({"name": _line(pair["name"], f"{place} name", HINT_NAME_MAX),
                                       "says": _line(pair["says"], f"{place} says", HINT_MAX)})
        elif key.text in CONNECTIONS:
            if value.kind != "mapping":
                raise models_file.Refused(value.line, f"{place} must be a mapping of fields")
            for sub, held in models_file.fields(value, place):
                if f"{key.text}.{sub.text}" not in _OF_FIELD:
                    raise _unknown(sub, place)
                name, spec = _OF_FIELD[f"{key.text}.{sub.text}"]
                settings[name] = models_file.leaf(held, spec, f"{place}.{sub.text}")
        elif key.text in _OF_FIELD:
            name, spec = _OF_FIELD[key.text]
            settings[name] = models_file.leaf(value, spec, place)
        else:
            raise _unknown(key, where)
    host = f"{settings.get('connection', 'ftp')}.host"
    for needed, there in (("systems", "systems" in found), ("groups", GROUPS_KEY in settings),
                          ("user_secret", FIELDS["user_secret"][0] in settings),
                          ("token_secret", FIELDS["token_secret"][0] in settings), (host, _OF_FIELD[host][0] in settings)):
        if not there:
            raise models_file.Refused(node.line, f"{where} must set {needed}")
    settings.update(DECIDED)
    if jobs is not None:
        found["jobs"] = _jobs(jobs, f"{where}.jobs", found["systems"], host, described)
        if programs_of(found) and settings.get("connection") != "zosmf" and settings.get(FIELDS["ftp.max_sessions"][0]) == "1":
            raise models_file.Refused(jobs.line, f"{where}.jobs.programs needs ftp.max_sessions of 2 or more, or none: a program that "
                                                 "runs keeps one session until its end, up to 30 minutes")
    return found


def load(text: str) -> dict[str, Any]:
    """The file as `default` and `connectors`, checked for what only the whole file shows."""
    root = models_file.tree(text)
    blocks = {key.text: value for key, value in models_file.fields(root, "the file")} if root.kind == "mapping" else {}
    if "connectors" not in blocks or not set(blocks) <= {"connectors", "default_system", "goals", "languages"}:
        raise models_file.Refused(root.line, "the file must hold connectors and may hold default_system, goals and languages, and nothing else")
    own = _languages(blocks["languages"]) if "languages" in blocks else {}
    body = blocks["connectors"]
    if body.kind != "mapping" or not 0 < len(body.pairs) <= CONNECTORS_MAX:
        raise models_file.Refused(body.line, f"connectors must map 1 to {CONNECTORS_MAX} names to their settings")
    connectors: list[dict[str, Any]] = []
    secret_of: dict[str, str] = {}
    for key, value in models_file.fields(body, "connectors"):
        if _ID.fullmatch(key.text) is None:
            raise models_file.Refused(key.line, "a connector's name must be 1 to 16 of a-z 0-9 and -, starting with a "
                                                "letter and ending with a letter or digit")
        entry = {"id": key.text, **_connector(value, f"connectors.{key.text}", [*own])}
        if len(set(entry["systems"])) < len(entry["systems"]):
            raise models_file.Refused(key.line, f"connectors.{key.text}.systems names a system twice")
        for field in ("user_secret", "token_secret"):
            secret = entry["settings"][FIELDS[field][0]]
            if secret in secret_of:
                raise models_file.Refused(key.line, f"connectors.{key.text}.{field} is the Secret of "
                                                    f"{secret_of[secret]}: each z/OS user and each token has a Secret of "
                                                    "its own, so that no two processes hold one password")
            secret_of[secret] = f"connectors.{key.text}.{field}"
        _keep_apart(entry, connectors, key.line)
        connectors.append(entry)
    key_of: dict[str, str] = {}  # the connectors may share one: it is a key for this work, whatever system does it
    for entry in connectors:
        if programs := entry.get("jobs", {}).get("programs"):
            if programs["key_secret"] in secret_of:
                raise models_file.Refused(body.line, f"connectors.{entry['id']}.jobs.programs.key_secret is the Secret of "
                                                     f"{secret_of[programs['key_secret']]}: the model's key has a Secret of its own")
            key_of[programs["key_secret"]] = f"connectors.{entry['id']}.jobs.programs.key_secret"
    default = _system(blocks["default_system"], "default_system") if "default_system" in blocks else ""
    if default and not any(default in entry["systems"] for entry in connectors):
        raise models_file.Refused(blocks["default_system"].line, "default_system names a system that no connector speaks for")
    if not any(entry["enabled"] for entry in connectors):
        raise models_file.Refused(body.line, "every connector has enabled: false; to turn z/OS reads off, set "
                                             "ZOS_READ_ENABLED=false in the operator file")
    # Once for all connectors, because one string of the environment holds all that the stages of a run get.
    named = dict.fromkeys(name for entry in connectors if (programs := programs_of(entry)) for name in programs["languages"])
    return {"default": default, "connectors": connectors, "own": [name for name in named if name in own],
            "described": {name: held for name in named if (held := own.get(name) or ours(name))},
            **({"goals": _goals(blocks["goals"], connectors, secret_of | key_of)} if "goals" in blocks else {})}


def _keep_apart(entry: Mapping[str, Any], others: Sequence[Mapping[str, Any]], line: int) -> None:
    """On one system the jobs of each z/OS user need a path of their own. The rights that a user has under its path hold for all that stands
    there, and the worker of the goals deletes there each run that is not of this connector's tasks."""
    for other in others:
        if not _reached(entry) & _reached(other):
            continue
        for field, path in _paths(entry).items():
            for there, held in _paths(other).items():
                if f"{path}.".startswith(f"{held}.") or f"{held}.".startswith(f"{path}."):
                    raise models_file.Refused(line, f"connectors.{entry['id']}.{field} and connectors.{other['id']}.{there} are the same path, or one "
                                                    "lies inside the other, and both entries reach one z/OS system: a z/OS user may change and "
                                                    "delete all that stands under its path, so give each a path of its own")


def _reached(entry: Mapping[str, Any]) -> set[str]:
    """Names and addresses of the system behind a connector. Two connectors that have one in common reach the same system."""
    own = entry["settings"]
    said = [own.get(key, "").lower() for key in ("ZOS_FTP_HOST", "ZOS_FTP_HOST_IP", "zosmf.host", "zosmf.host_ip")]
    return {*entry["systems"], (programs_of(entry) or {}).get("sysname", ""), *said} - {""}


def _paths(entry: Mapping[str, Any]) -> dict[str, str]:
    """The paths under which the jobs of a connector write, by their fields; none where it runs no jobs."""
    if not entry["enabled"] or not (entry.get("jobs") or {}).get("enabled"):
        return {}
    programs = programs_of(entry)
    return {"jobs.prefix": entry["jobs"]["prefix"], **({"jobs.programs.prefix": programs["prefix"]} if programs else {})}


_GOALS = {"enabled": {"type": "boolean"}, "secret": _TEXT, "keep_reads": {"type": "boolean"},
          "window_tokens": {"type": "integer", "minimum": 32_768, "maximum": 1_048_576}}


def _goals(node: models_file.Node, entries: Sequence[Mapping[str, Any]], secret_of: Mapping[str, str]) -> dict[str, Any]:
    """The worker that reaches goals (ADR-0029): it has its programs tested by the connectors with a programs block."""
    if node.kind != "mapping":
        raise models_file.Refused(node.line, "goals must be a mapping of fields")
    given = {}
    for key, value in models_file.fields(node, "goals"):
        if key.text not in _GOALS:
            raise models_file.Refused(key.line, "a field that goals does not take (docs/deploy.md#goals)")
        given[key.text] = models_file.leaf(value, _GOALS[key.text], f"goals.{key.text}")
    held = {"enabled": given.get("enabled") == "true", "secret": given.get("secret", ""), "keep_reads": given.get("keep_reads") == "true",
            "window_tokens": int(given.get("window_tokens", 0))}
    if not held["secret"]:
        raise models_file.Refused(node.line, "goals must set secret, the Secret with goals-token and llm-api-key")
    if held["secret"] in secret_of:
        raise models_file.Refused(node.line, f"goals.secret is the Secret of {secret_of[held['secret']]}: it must have its own")
    if held["enabled"] and not any(entry["enabled"] and programs_of(entry) for entry in entries):
        raise models_file.Refused(node.line, "goals needs a connector whose jobs.programs is on: the programs of a goal are tested there")
    return held


def assignments(env_file: str, name: str, values: Mapping[str, str], cli_keys: Sequence[str]) -> str:
    data = models_file.read_bytes(Path(env_file).parent if env_file else Path("."), name, SELECT_KEY, "systems")
    try:
        held = load(data.decode("utf-8"))
    except UnicodeDecodeError:
        raise ValueError(f"{name}: not UTF-8 text") from None
    except models_file.Refused as exc:
        raise ValueError(f"{name}{f' line {exc.line}' if exc.line else ''}: {exc}") from None
    union = dict.fromkeys(group for entry in held["connectors"] if entry["enabled"]
                          for group in entry["settings"][GROUPS_KEY].split(","))
    if len(union) > GROUPS_MAX:
        raise ValueError(f"{name}: the connectors name {len(union)} different groups, and all together may name at "
                         f"most {GROUPS_MAX}")
    groups = ",".join(union)
    # A stage started by a stage inherits exactly the derived groups.
    both = [key for key in REPLACED if values.get(key)
            and not (key == GROUPS_KEY and key in cli_keys and values[key] == groups)]
    if both:
        raise ValueError(f"{both[0]} is set while {SELECT_KEY} selects {name}: a site describes its z/OS systems "
                         "either in that file or with the single-system keys, not both. Remove the key, or the file's name")
    resolved = {"file": name, "digest": hashlib.sha256(data).hexdigest(), **held}
    return "\n".join((f"{GROUPS_KEY}={shlex.quote(groups)}",
                      f"export {RESOLVED_ENV}={shlex.quote(json.dumps(resolved, separators=(',', ':')))}"))


def resolved(values: Mapping[str, str]) -> dict[str, Any]:
    """The file as common.sh read it, {} without one."""
    held: dict[str, Any] = json.loads(values.get(RESOLVED_ENV) or "{}")
    return held


def connectors(values: Mapping[str, str]) -> list[dict[str, Any]]:
    """The connectors this release runs."""
    return [entry for entry in resolved(values).get("connectors", ()) if entry["enabled"]]


def in_fields(message: str) -> str:
    """A refusal of the single-system rules, with the file's fields for the operator keys."""
    names = {**{key: field for field, (key, _) in FIELDS.items()}, GROUPS_KEY: "groups"}
    return re.sub("|".join(sorted(map(re.escape, names), key=len, reverse=True)), lambda m: names[m.group()], message)


def goals_secret(values: Mapping[str, str]) -> str:
    """The Secret of the worker that reaches goals, "" where none runs: a dry run would test nothing."""
    def on(key: str) -> bool:
        return values.get(key, "").lower() in ("true", "1", "yes")  # as bool_flag in common.sh
    held = resolved(values).get("goals") or {}
    return str(held["secret"]) if held.get("enabled") and on("ZOS_READ_ENABLED") and not on("ZOS_READ_DRY_RUN") else ""


def require_known_systems(values: Mapping[str, str], site_map: str) -> None:
    """With a site map, it is the one list of the systems and states the default."""
    held = resolved(values)
    if not held or not site_map:
        return
    known = json.loads(site_map)["systems"]
    if held["default"]:
        raise ValueError(f"{held['file']}: default_system stands in the site map (SITE_MAP_FILE) while there is one: "
                         "remove it here")
    for entry in held["connectors"]:
        if not set(entry["systems"]) <= set(known):
            raise ValueError(f"{held['file']}: connectors.{entry['id']}.systems names a system that the site map "
                             "(SITE_MAP_FILE) does not have under that name: write it there, or use the name it has there")


def describe(values: Mapping[str, str]) -> list[str]:
    held = resolved(values)
    if not held:
        return []
    lines = [f"z/OS systems from {held['file']} (sha256 {held['digest']}): {len(connectors(values))} connectors"
             + (f", default {held['default']}" if held["default"] else "")]
    # Tool research gives the readers of programs and Java classes only beside a listed tool.
    once = ("" if values.get("TOOL_RESEARCH_ENABLED") == "true" and values.get("TOOL_RESEARCH_TOOLS", "").strip(", \t\r\n") else
            ", once tool research is on with at least one tool in TOOL_RESEARCH_TOOLS")
    for entry in held["connectors"]:
        own = entry["settings"]
        reached = f"{own.get('ZOS_FTP_HOST')} port {own.get('ZOS_FTP_PORT', '21')}, {own.get('ZOS_FTP_TRANSPORT_MODE', '?')}"
        if own.get("connection") == "zosmf":
            reached = f"{own['zosmf.host']} port {own.get('zosmf.port', '443')}, z/OSMF"
        lines.append(f"  {entry['id']}: " + ("" if entry["enabled"] else "NOT DEPLOYED (enabled: false); ")
                     + f"systems {', '.join(entry['systems'])}; groups {own[GROUPS_KEY]}; {reached}; Secrets "
                     f"{own['ZOS_READ_SECRET']}, {own['ZOS_BRIDGE_TOKEN_SECRET']}; {len(entry['hints'])} hints")
        if entry["enabled"] and (dds := own.get("ZOS_READ_SPOOL_DDS")):
            lines.append(f"    output of programs, which can hold customer data: everybody in the groups {own[GROUPS_KEY]} can read {dds} of each job "
                         "that the z/OS user may read" + ("" if "jes_spool_read" in re.split(r"[,\s]+", values.get("ZOS_READ_ENABLED_TOOLS", ""))
                                                          else ", once ZOS_READ_ENABLED_TOOLS names jes_spool_read"))
        if entry["enabled"] and own.get("ZOS_READ_PROGRAM_READER") == "true":
            lines.append(f"    programs: everybody in the groups {own[GROUPS_KEY]} can read as text, with the constants in them, the load modules "
                         f"that the z/OS user may read{once}")
        if entry["enabled"] and own.get("ZOS_READ_JAVA_READER") == "true":
            lines.append(f"    Java classes: everybody in the groups {own[GROUPS_KEY]} can read as text, with the constants in them, the Java "
                         f"classes and jars in z/OS UNIX that the z/OS user may read{once}")
        if jobs := entry.get("jobs"):
            lines.append(f"    jobs on {jobs['system']}: " + (
                f"ON for groups {', '.join(jobs['groups'])}, who see each other's jobs; written under {jobs['prefix']}, job names "
                f"{jobs['job_prefix']}*, results from {'the spool' if jobs['results'] == 'spool' else 'data sets'}, "
                f"at most {jobs['max_kept']} kept" if jobs["enabled"] else "off (enabled: false)"))
            if dumps := jobs.get("dumps"):
                given = "; ".join(f"{name} {', '.join(dumps[name])}" for name in ("miglib", "parmlib") if dumps[name])
                lines.append("    dumps read by IPCS: " + (
                    "ON for the same groups, who can read the storage in every dump that the z/OS user may read"
                    f"{f'; {given}' if given else ''}" if dumps_of(entry) else "off (enabled: false)"))
            card = jobstatement.JobStatement.parse(jobs["job_card"])
            where = jobs["system"]
            if programs := jobs.get("programs"):
                on = jobs["enabled"] and programs["enabled"]
                where = programs["sysname"] if on else where
                lines.append("    programs that a model writes: " + (
                    f"ON in {', '.join(programs['languages'])} for the same groups, who see, stop and delete each other's; at most {programs['tasks_a_day']} a day for each user, "
                    f"kept {programs['keep_days']} days; run on {programs['sysname']} under {programs['prefix']}; model key from Secret "
                    f"{programs['key_secret']}{''.join(f'; {name} {programs[name]}' for name in job_form.PATHS if name in programs)}"
                    if on else "off (enabled: false)"))
                if on and (own := [name for name in programs["languages"] if name in held["own"]]):
                    lines.append(f"    NOTE: this file describes {', '.join(own)}. No program is written in them before the self-test has passed "
                                 "with these descriptions")
                if on and not card.names_system:
                    lines.append(f"    NOTE: job_card names no system. If another one than {programs['sysname']} can take its jobs, it starts "
                                 "no program there and the user's task ends. Name it with SYSTEM=, SYSAFF= or SCHENV= on the JOB "
                                 "statement, or with //*MAIN SYSTEM=")
            if jobs["enabled"] and card.systems and where not in card.systems:
                lines.append(f"    NOTE: SYSTEM= in job_card says {', '.join(card.systems)}, and these jobs are for {where}. If that is not the "
                             "same system, they run on the wrong one")
    having: dict[str, list[str]] = {}
    for entry in connectors(values):
        for system in entry["systems"]:
            having.setdefault(system, []).append(entry["id"])
    lines += [f"  NOTE: {system} is in the entries {', '.join(ids)}, each with a z/OS account of its own. A user in the groups of more than one of "
              f"them is asked which to use, and writes it as in {system} as {ids[0]}" for system, ids in having.items() if len(ids) > 1]
    # The file cannot show whether systems share disks, and on separate ones the same prefix is right.
    under: dict[str, list[str]] = {}
    for entry in connectors(values):
        if (entry.get("jobs") or {}).get("enabled"):
            under.setdefault(entry["jobs"]["prefix"], []).append(entry["jobs"]["system"])
    lines += [f"  NOTE: jobs of {', '.join(names)} are all written under {prefix}. If two of these systems share disks or a catalog, each "
              "lists, counts and deletes the jobs of the other: give each a prefix of its own"
              for prefix, names in under.items() if len(names) > 1]
    if goals := held.get("goals"):
        lines.append("  goals: " + (
            f"ON: the worker rag-goals reads with the rights of the user who gave a goal, writes programs and tests them on every system above with programs, for "
            f"the same groups; token and model key from Secret {goals['secret']}{'; keeps what it reads of a file with the task' if goals['keep_reads'] else ''}"
            f"{f'; uses {tokens} tokens of the model window' if (tokens := goals['window_tokens']) else ''}" if goals_secret(values) else
            "off (enabled: false)" if not goals["enabled"] else "off while z/OS reads are off or a dry run"))
    return lines


def programs_of(entry: Mapping[str, Any]) -> dict[str, Any] | None:
    """The programs block of a connector whose programs are on."""
    jobs: dict[str, Any] = entry.get("jobs") or {}
    held: dict[str, Any] = jobs.get("programs") or {}
    return held if jobs.get("enabled") and held.get("enabled") else None


def dumps_of(entry: Mapping[str, Any]) -> dict[str, Any] | None:
    """The libraries for IPCS of a connector that has dumps read."""
    jobs: dict[str, Any] = entry.get("jobs") or {}
    held: dict[str, Any] = jobs.get("dumps") or {}
    return {name: held[name] for name in ("miglib", "parmlib")} if jobs.get("enabled") and held.get("enabled") else None


def main(argv: list[str]) -> int:
    if argv[:1] == ["--describe"]:
        for line in describe(os.environ):
            print(argv[1] + line)
        return 0
    if argv[:1] == ["--connectors"]:
        for entry in connectors(os.environ):
            print(f"rag-mcp-ftp-{entry['id']}", entry["settings"]["ZOS_READ_SECRET"], entry["settings"]["ZOS_BRIDGE_TOKEN_SECRET"])
        return 0
    if argv[:1] == ["--goals-secret"]:
        print(goals_secret(os.environ))
        return 0
    if argv[:1] == ["--program-keys"]:
        for entry in connectors(os.environ):
            if programs := programs_of(entry):
                print(programs["key_secret"])
        return 0
    try:
        import yaml  # noqa: F401
    except ImportError:
        print(f"FAIL: {SELECT_KEY} needs PyYAML (the yaml module) installed for this host's python3; a per-user "
              "install does not count (docs/install_and_ops.md)", file=sys.stderr)
        return 1
    try:
        print(assignments(argv[0], argv[1], os.environ, argv[2].split()))
    except ValueError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
