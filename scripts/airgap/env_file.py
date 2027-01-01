#!/usr/bin/env python3
"""The one reader of the operator settings file (airgap.env, or the file AIRGAP_ENV names).

The file is data: one KEY=value on a line, with the quoting a shell has, and nothing in it is run
(docs/deploy.md#settings-file). A line that is anything else is refused, all of them at once, before a
script does anything; a refusal names the file, the line and the key, never a value. Where a line is
accepted, its value is what dash and bash give for that line. Only a line end written on Windows
differs: a shell would keep it in the value.

common.sh runs this file and evaluates what it prints: assignments with quoted values, nothing else. Then every
command asks it for misspelt keys (--unknown). config_tool.py imports it. Stdlib only, Python 3.9 ("python3 -I" on the bastion).
"""

from __future__ import annotations

import difflib
import re
import shlex
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

# Plaintext gateway keys: they live only in the cluster Secret.
GATEWAY_KEYS: tuple[str, ...] = ("LLM_API_KEY", "EMBED_API_KEY", "RERANK_API_KEY", "CONTEXT_LLM_API_KEY")
# Lists of z/OS names, which reach the bridge as written: a second line would silently replace the first.
ONE_LINE_KEYS: tuple[str, ...] = (
    "ZOS_READ_DATASET_ALLOWLIST", "ZOS_READ_LIBRARY_ALLOWLIST", "ZOS_READ_JES_JOBNAME_PREFIXES",
    "ZOS_READ_JES_OWNER_PREFIXES", "ZOS_READ_SPOOL_DDS")
# Keys that name a program, the options of one, the public key a release is trusted by, or the file or
# bundle read next. From a file that others can change they would decide what the operator's login runs.
SHELL_ONLY_KEYS: tuple[str, ...] = (
    "KC", "SKOPEO_ARGS", "SNEAKERNET_TRUSTED_PUB", "SNEAKERNET_GAP_TRUSTED_PUB", "AIRGAP_BUNDLE_DIR", "AIRGAP_ENV")
# Honored from the caller's process environment only, never from the settings file.
PROCESS_ENV_ONLY_KEYS: tuple[str, ...] = (
    "CI_REHEARSAL",
    "AIRGAP_UNVERIFIED_CHECKOUT",
    "GAP_PROMOTE_IDENTITY",
    "GAP_REHEARSAL_INSTALLED_WORKSPACE",
    "GAP_REHEARSAL_KUBE_CONTEXT",
    "MANUAL_ACCESS_OFF_CONFIRMED",
)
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

_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_SETTING = re.compile(rf"[ \t]*(export[ \t]+)?({_NAME})=")
# Names with which a file would steer the shell itself or the scripts' own variables.
_NOT_A_SETTING = re.compile(r"_\w*|IFS|ENV|BASH_ENV|SHELLOPTS|BASHOPTS|LD_PRELOAD|LD_AUDIT")
# Where a shell would replace text: $NAME, $(command), $((1+1)), $1, $#, $$ and the like.
_EXPANSION = re.compile(r"\$[A-Za-z0-9_{(\[@*#?$!-]")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_A_GATEWAY_KEY = re.compile(rf"(?<![A-Za-z0-9_])({'|'.join(GATEWAY_KEYS)})\+?=")

_QUOTE_IT = "put the whole value in single quotes"
_EXPANDS = (f'has a "$" that a shell would replace, and nothing is replaced here: write the text out, or {_QUOTE_IT} '
            'to keep the "$"')
_COMMAND = f"has a command in backquotes, and nothing is run here: write its result out, or {_QUOTE_IT}"
_BACKSLASH = ("has a backslash outside single quotes, which a shell can drop (DOMAIN\\group becomes DOMAINgroup): "
              f"{_QUOTE_IT}, for example OPENWEBUI_OIDC_ADMIN_ROLES='DOMAIN\\docs-admins'")
_TILDE = 'starts a path with "~": write the full path'
_SECOND = f"has more text after the value: {_QUOTE_IT} if it belongs to it; one line holds one KEY=value"
_OPERATOR = f"has one of ; & | < > ( ) outside quotes: {_QUOTE_IT} if it belongs to it; one line holds one KEY=value"
_GLUED = 'has a "#" right after the closing quote: put a blank before a comment'
_OPEN = "opens a quote that is never closed"


class Setting(NamedTuple):
    name: str
    value: str
    exported: bool
    line: int


class Problem(NamedTuple):
    line: int
    name: str  # "" when the line shows none
    reason: str


def read(path: Path) -> tuple[list[Setting], list[Problem]]:
    """The file's settings in order (a later one wins, as in a shell) and the lines it is refused for."""
    data = path.read_bytes()
    if b"\0" in data:
        return [], [Problem(1, "", "is not UTF-8 text: save the file as UTF-8")]
    text = re.sub(r"\r+(?=\n|\Z)", "", data.decode("utf-8-sig", "surrogateescape"))
    settings: list[Setting] = []
    problems: list[Problem] = []
    at, line = 0, 1
    while at < len(text):
        end = _line_end(text, at)
        content = text[at:end].strip(" \t")
        name = reason = ""
        if content and not content.startswith("#"):
            match = _SETTING.match(text, at)
            if match is None:
                name, reason = _not_a_setting(content)
            else:
                name = match[2]
                value, end, reason = _value(text, match.end())
                if _NOT_A_SETTING.fullmatch(name):
                    reason = "is a name that the shell or these scripts use themselves: take the line out"
                elif not reason and _CONTROL.search(value):
                    reason = "has a control character in its value"
                elif not reason and name in ONE_LINE_KEYS and (
                        "\n" in value or any(setting.name == name for setting in settings)):
                    reason = "must be written once, on one line"
                elif not reason and value and name in GATEWAY_KEYS:
                    reason = "is a plaintext key"
                settings.append(Setting(name, value, bool(match[1]), line))
        if reason:
            key = _A_GATEWAY_KEY.search(content)
            # A name of mixed case can be the end of a wrapped secret (base64 ends in "="): it is not shown.
            shown = key[1] if key else name if name in (name.upper(), name.lower()) else ""
            problems.append(Problem(line, shown, reason))
        line += text.count("\n", at, end) + 1
        at = end + 1
    return settings, problems


def _line_end(text: str, at: int) -> int:
    end = text.find("\n", at)
    return len(text) if end < 0 else end


def _value(text: str, start: int) -> tuple[str, int, str]:
    """The value that starts here, the end of its last line, and the first reason to refuse it."""
    value: list[str] = []
    reason = quote = ""
    at = start
    while at < len(text):
        char, after = text[at], text[at + 1:at + 2]
        found = ""
        if quote == "'":
            if char == "'":
                quote = ""
            else:
                value.append(char)
        elif char == "\\":
            if quote and after == "\n":  # inside double quotes the value goes on in the next line
                at += 1
            elif quote and after and after in "$`\"\\":
                value.append(after)
                at += 1
            else:
                found = _BACKSLASH
        elif char == "`":
            found = _COMMAND
        elif char == "$" and (_EXPANSION.match(text, at) or (not quote and after and after in "'\"")):
            found = _EXPANDS
        elif quote:
            if char == quote:
                quote = ""
            else:
                value.append(char)
        elif char in "'\"":
            quote = char
        elif char == "\n":
            break
        elif char in " \t":
            end = _line_end(text, at)
            rest = text[at:end].strip(" \t")
            return "".join(value), end, reason or (_SECOND if rest and not rest.startswith("#") else "")
        elif char in ";&|<>()":
            found = _OPERATOR
        elif char == "#" and at > start and text[at - 1] in "'\"":
            found = _GLUED
        elif char == "~" and (at == start or text[at - 1] == ":"):
            found = _TILDE
        else:
            value.append(char)
        reason = reason or found
        at += 1
    return "".join(value), at, _OPEN if quote else reason


def _not_a_setting(content: str) -> tuple[str, str]:
    """(name, what to change) of a line that is not KEY=value."""
    found = re.search(rf"({_NAME})[ \t]*\+?=", content)
    word = re.split(r"[ \t]", content)[0]
    if re.match(rf"(?:export[ \t]+)?{_NAME}[ \t]+=", content):
        reason = 'has a blank before "=": write KEY=value'
    elif re.match(rf"(?:export[ \t]+)?{_NAME}\+=", content):
        reason = 'adds to a value with "+=": write the whole value with KEY=value'
    elif word in ("export", "readonly", "declare", "typeset", "local"):
        reason = f'is a shell "{word}" line: write KEY=value, or export KEY=value where another program needs it'
    elif word in (".", "source"):
        reason = "reads another file: copy its settings into this one"
    elif word == "set":
        reason = "sets a shell option: take the line out, and write export KEY=value where another program needs it"
    else:
        reason = "is not KEY=value, and nothing in this file is run: take the line out"
    return found[1] if found else "", reason


def in_a_repository(path: Path) -> bool:
    """Whether git tracks the file, so that others can change it. An airgap.env of the workspace itself
    is untracked. Where git cannot tell inside a repository, the answer is yes."""
    path = path.resolve()
    if not any((folder / ".git").exists() for folder in path.parents):
        return False
    try:
        done = subprocess.run(["git", "-c", "core.fsmonitor=", "-C", str(path.parent), "ls-files", "--error-unmatch",
                               "--", path.name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    except OSError:
        return True
    return done.returncode != 1


def not_from_a_repository(settings: list[Setting], known: frozenset[str]) -> list[Problem]:
    """What a settings file kept in git may not hold: a key that names a program or a trust key, and a
    name that is no key of this release (PATH, KUBECONFIG, PYTHONPATH)."""
    return [Problem(setting.line, setting.name,
                    "comes only from the shell, because this file is in git, where others can change it: take the line "
                    "out and export it before the command")
            for setting in settings if setting.value and (setting.name in SHELL_ONLY_KEYS or setting.name not in known)]


def ci_only_example_keys(root: Path) -> tuple[str, ...]:
    """GitLab CI/CD variable names shown indented in `airgap.env.example` prose
    ('not from this file') and never consumed by scripts/airgap/."""
    example = root / "airgap.env.example"
    if not example.is_file():
        return ()
    return tuple(sorted(set(re.findall(r"(?m)^#[ \t]{2,}(CI_[A-Z0-9_]+)=", example.read_text(encoding="utf-8")))))


def unknown_keys(path: Path, known: Iterable[str], retired: Iterable[str]) -> tuple[dict[str, str], str]:
    """Names this release has no key for: (each that stops every command, with its message; one notice of all
    others, empty without any). It stops only for a name that is close to a known key and that nothing can use:
    a file that works is never refused for a variable of its own. Never a value."""
    here = Path(__file__).resolve().parent
    known = sorted(known)
    named = {*known, *retired, *GATEWAY_KEYS, *PROCESS_ENV_ONLY_KEYS, *ci_only_example_keys(here.parents[1])}
    settings = read(path)[0] if path.is_file() else []
    exported = {setting.name for setting in settings if setting.exported}
    non_empty = {setting.name for setting in settings if setting.value}
    scripts = ""
    unknown: dict[str, str] = {}
    others: list[str] = []
    for name in sorted({setting.name for setting in settings}):
        if name in named or _TOOL_VARIABLES.fullmatch(name):
            continue
        # Without the comments: a typo that one of them gives as an example is not used.
        scripts = scripts or re.sub(r"(?m)^[ \t]*#.*$", "", "\n".join(
            script.read_text(encoding="utf-8", errors="replace") for script in sorted((*here.glob("*.sh"), *here.glob("*.py")))))
        used = name in exported or re.search(rf"(?<!\w){name}(?!\w)", scripts)
        # A key's whole name with something before or after it (NAMESPACE_OLD) is a value put aside.
        kept = name in _FORMER_NAMES or any(re.search(rf"(?<![A-Z]){key}(?![A-Z])", name) for key in known)
        near = difflib.get_close_matches(name, known, n=2, cutoff=0.8)
        if near and name in non_empty and name == name.upper() and not used and not kept:
            unknown[name] = (f"unknown key {name} (did you mean {' or '.join(near)}?). It is used nowhere in this file, "
                             "so the setting would have no effect. Correct it or take it out.")
        else:
            others.append(name)
    if len(others) > 1:
        return unknown, (f"{', '.join(others[:-1])} and {others[-1]} are no keys of this release; ignored unless "
                         "something else reads them.")
    return unknown, "".join(f"{name} is no key of this release; ignored unless something else reads it." for name in others)


def refusal(path: str, problems: list[Problem]) -> str:
    """What the operator reads; a gateway key comes first, whatever else is wrong with its line."""
    out = []
    keys = [problem for problem in problems if problem.name in GATEWAY_KEYS]
    if keys:
        out.append(f"FAIL: plaintext gateway virtual key in {path} — keys live only in the cluster Secret named by "
                   "GATEWAY_API_KEY_SECRET (see airgap.env.example); delete the plaintext assignment "
                   f"({'; '.join(f'line {problem.line}, {problem.name}' for problem in keys)})")
    rest = [problem for problem in problems if problem not in keys]
    if rest:
        out.append(f"FAIL: {path} holds settings, one KEY=value on a line, and nothing in it is run "
                   "(docs/deploy.md#settings-file). Nothing was changed; no value is shown here. Please change:")
        out += [f"  line {problem.line}{', ' if problem.name else ''}{problem.name}: {problem.reason}" for problem in rest]
    return "\n".join(out)


def _refuse_unknown(unknown: dict[str, str]) -> int:
    for msg in unknown.values():
        print(f"FAIL: E_UNKNOWN_KEY: {msg}", file=sys.stderr)
    return 1 if unknown else 0


def main(argv: list[str]) -> int:
    """env_file.py FILE "KEY..." "RETIRED KEY...": the file as shell assignments; the keys are this release's.
    env_file.py --unknown FILE "KEY..." "RETIRED KEY...": refuses a misspelt key, one notice of the other unknown names."""
    only_unknown = argv[1] == "--unknown"
    path, known, retired = argv[2 if only_unknown else 1:]
    if only_unknown:
        unknown, notice = unknown_keys(Path(path), known.split(), retired.split())
        if notice:
            print(f"    Notice: {notice}")
        return _refuse_unknown(unknown)
    try:
        settings, problems = read(Path(path))
    except OSError as exc:
        print(f"FAIL: cannot read {path}: {exc.strerror}", file=sys.stderr)
        return 1
    unknown = {}
    if not problems and in_a_repository(Path(path)):
        # A misspelt key first: exporting it, as the other refusal says, would hide the mistake.
        unknown = unknown_keys(Path(path), known.split(), retired.split())[0]
        problems = [problem for problem in not_from_a_repository(settings, frozenset(f"{known} {retired}".split()))
                    if problem.name not in unknown]
    refused = _refuse_unknown(unknown)
    if problems:
        print(refusal(path, problems), file=sys.stderr)
    if problems or refused:
        return 1
    lines = [f"{'export ' if setting.exported else ''}{setting.name}={shlex.quote(setting.value)}" for setting in settings]
    lines.append(f"_AIRGAP_ENV_FILE_KEYS={shlex.quote(' '.join(sorted({setting.name for setting in settings})))}")
    sys.stdout.buffer.write("\n".join(lines).encode("utf-8", "surrogateescape") + b"\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
