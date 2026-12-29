# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""A profile: all of the decompiler that may be tuned, in one file.

It is made and sealed on the workbench and taken unchanged by the service. It names the engine it was made for and
carries its own digest. The add-on's texts stand in it only where they differ from the engine's own; no program code
and nothing compiled does, so the file fits a ConfigMap. The bastion runs this file alone (python3 -I, Python 3.9):

    python3 -I -B src/rosetta/decompiler/profile.py DIGEST FOLDER

prints the path of the file decompiler-profile*.json in FOLDER that has this digest, when the engine of this release may
run it. A refusal names the place in the file, never its text."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

FORMAT = 1
MAX_BYTES = 900_000  # a ConfigMap takes 1 MiB, its name and labels included
FILE = re.compile(r"(?:languages|names|site)/[A-Za-z0-9_-][A-Za-z0-9_.-]{0,60}")
COMPILED = (".sinc", ".slaspec")  # what the instruction files are compiled from
DIGEST = re.compile(r"[0-9a-f]{64}")
VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}")
ANALYSIS = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ().,_/-]{0,79}")

# What the decompiler itself may be told: True and False, or the range of a number.
DECOMPILER: dict[str, tuple[int, int] | None] = {
    "bitfields": None, "eliminate_unreachable": None, "ignore_unimplemented": None, "infer_constant_pointers": None,
    "print_null": None, "recover_for_loops": None, "respect_readonly": None, "simplify_double_precision": None,
    "simplify_predicates": None, "split_arrays": None, "split_pointers": None, "split_structures": None,
    "line_width": (60, 200), "max_instructions": (1000, 1_000_000), "max_jump_table": (16, 65536), "max_payload_mb": (10, 200)}
# Limits: lowest, highest, and what holds where a profile says nothing.
LIMITS: dict[str, tuple[int, int, int]] = {
    "program_s": (30, 3600, 600), "analysis_s": (10, 1800, 300), "function_s": (5, 300, 60), "check_ms": (500, 60000, 4000), "text_mb": (1, 32, 16), "refine_s": (2, 60, 10)}
RIGHT, UNSURE, MARKED, WRONG = "no difference", "not checked", "differs with a mark", "differs without a mark"  # what a regression counts


class Refused(ValueError):
    """A fixed text and the place in the file; never a value of it."""


def canonical(profile: dict[str, Any]) -> bytes:
    return json.dumps({k: v for k, v in profile.items() if k != "digest"}, sort_keys=True, separators=(",", ":")).encode()


def digest(profile: dict[str, Any]) -> str:
    return hashlib.sha256(canonical(profile)).hexdigest()


def written(profile: dict[str, Any]) -> bytes:
    """The file of a profile, with its digest as it is now."""
    return (json.dumps({**profile, "digest": digest(profile)}, sort_keys=True, indent=1) + "\n").encode()


def _need(right: object, what: str) -> None:
    if not right:
        raise Refused(what)


def _settings(given: Any, where: str) -> None:
    _need(isinstance(given, dict) and set(given) <= {"analysis", "decompiler", "limits"}, f"{where}: analysis, decompiler and limits are known")
    for name, value in given.get("analysis", {}).items():
        _need(ANALYSIS.fullmatch(name), f"{where}.analysis: a name is not one of an analysis option")
        _need(isinstance(value, (bool, int)), f"{where}.analysis: a value is neither true, false nor a number")
    for name, value in given.get("decompiler", {}).items():
        _need(name in DECOMPILER, f"{where}.decompiler: a name that is not known")
        span = DECOMPILER[name]
        _need(isinstance(value, bool) if span is None else type(value) is int and span[0] <= value <= span[1], f"{where}.decompiler.{name}: not a value it can have")
    for name, value in given.get("limits", {}).items():
        _need(name in LIMITS, f"{where}.limits: a name that is not known")
        _need(type(value) is int and LIMITS[name][0] <= value <= LIMITS[name][1], f"{where}.limits.{name}: not between {LIMITS[name][0]} and {LIMITS[name][1]}")


def _record(given: Any) -> None:
    _need(isinstance(given, dict) and set(given) == {"against", "built", "functions", "gained_wrong", "lost", "now", "programs", "set", "table"}, "record: its names are not the ones of a seal")
    _need(given["against"] is None or DIGEST.fullmatch(str(given["against"])), "record.against: not a digest")
    _need(all(DIGEST.fullmatch(str(given[k])) for k in ("set", "table")), "record: not a digest")
    _need(all(type(given[k]) is int and given[k] >= 0 for k in ("functions", "programs", "lost", "gained_wrong")), "record: not a number")
    _need(isinstance(given["now"], dict) and set(given["now"]) == {RIGHT, UNSURE, MARKED, WRONG}, "record.now: its names are not the ones of a seal")
    _need(isinstance(given["built"], dict) and all(FILE.fullmatch("languages/" + k) and DIGEST.fullmatch(str(v)) for k, v in given["built"].items()), "record.built: not files with their digests")


def read(data: bytes) -> dict[str, Any]:
    """The profile of a file, or Refused. Whether it is sealed and for which engine it is made, `usable` says."""
    _need(len(data) <= MAX_BYTES, f"the file is larger than {MAX_BYTES} bytes")
    try:
        p = json.loads(data.decode())
    except ValueError:
        raise Refused("the file is no JSON") from None
    _need(isinstance(p, dict) and set(p) <= {"base", "before", "digest", "engine", "files", "format", "record", "settings", "version"}, "a name at the top is not known")
    _need(p.get("format") == FORMAT, f"format: this release reads {FORMAT}")
    _need(VERSION.fullmatch(str(p.get("version", ""))), "version: a name of up to 32 letters, digits, dots and dashes")
    _need(DIGEST.fullmatch(str(p.get("engine", ""))), "engine: not a digest")
    _need(p.get("before") is None or DIGEST.fullmatch(str(p["before"])), "before: not a digest")
    files = p.get("files")
    _need(isinstance(files, dict) and all(FILE.fullmatch(k) and not k.endswith(".sla") and isinstance(v, str) for k, v in files.items()), "files: a name or a text that a profile cannot have")
    _need(isinstance(p.get("base"), dict) and set(p["base"]) <= set(files) and all(DIGEST.fullmatch(str(v)) for v in p["base"].values()), "base: not the digests of texts that the files replace")
    _settings(p.get("settings"), "settings")
    if "record" in p:
        _record(p["record"])
    _need(p.get("digest") == digest(p), "digest: the file was changed after it was written")
    return dict(p)


def usable(p: dict[str, Any], engine: str, wanted: str | None) -> None:
    """Refused unless the service may run it: sealed, made for this engine, and the one that was asked for."""
    _need(wanted is None or p["digest"] == wanted, "digest: this is not the profile that the settings name")
    _need(p["engine"] == engine, "engine: the profile was made for another engine")
    _need("record" in p, "record: the profile is not sealed")
    _need(p["record"]["lost"] == 0 and p["record"]["gained_wrong"] == 0, "record: the regression was not passed")


def built(p: dict[str, Any], module: Path) -> None:
    """Refused unless the add-on data in this folder are the ones that the profile was sealed with."""
    for name, wanted in p["record"]["built"].items():
        _need(hashlib.sha256((module / "data/languages" / name).read_bytes()).hexdigest() == wanted, "built: the compiled instructions are not the ones that were sealed")


def limits(p: dict[str, Any]) -> dict[str, int]:
    return {k: p["settings"].get("limits", {}).get(k, v[2]) for k, v in LIMITS.items()}


def lines(p: dict[str, Any], **fixed: int) -> str:
    """The settings as the Java part reads them: one name and value in each line. `fixed`: limits of the workbench."""
    s = p["settings"]
    out = [f"limit.{k}\t{v}" for k, v in {**limits(p), **fixed}.items()]
    out += [f"decompiler.{k}\t{str(v).lower()}" for k, v in sorted(s.get("decompiler", {}).items())]
    out += [f"analysis.{k}\t{str(v).lower()}" for k, v in sorted(s.get("analysis", {}).items())]
    return "\n".join(out) + "\n"


def found(wanted: str, folder: Path) -> Path:
    """The file with the profile of this digest."""
    _need(DIGEST.fullmatch(wanted), "the digest is not 64 digits of 0 to 9 and a to f")
    refused: dict[str, str] = {}
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        raise Refused("the folder cannot be read") from None
    for f in (folder / n for n in names if n.startswith("decompiler-profile") and n.endswith(".json")):
        try:
            if read(f.read_bytes())["digest"] == wanted:
                return f
        except Refused as no:
            refused[f.name] = str(no)
        except OSError:
            refused[f.name] = "it cannot be read"
    raise Refused("no file decompiler-profile*.json has this digest" + "".join(f"; {n}: {why}" for n, why in refused.items()))


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("use: profile.py DIGEST FOLDER", file=sys.stderr)
        return 2
    try:
        f = found(argv[0], Path(argv[1]))
        usable(read(f.read_bytes()), Path(__file__).with_name("ENGINE").read_text().strip(), argv[0])
    except (Refused, OSError) as no:
        print(f"decompiler profile refused: {no if isinstance(no, Refused) else 'a file of this release cannot be read'}", file=sys.stderr)
        return 1
    print(f)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
