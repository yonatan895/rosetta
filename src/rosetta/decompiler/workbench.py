# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The workbench: where a profile of the decompiler is changed, tried and sealed. The service never runs it.

    new FOLDER [PROFILE]     a folder to work in, with the texts of the image's profile or of the one in this file; from a
                             profile for another engine it takes what still fits and says what does not
    build FOLDER             compiles what stands in FOLDER/data and FOLDER/settings.json
    check FOLDER PROGRAM...  runs programs with it and judges each function against the machine code
    regress FOLDER           the same for the programs of the engine and those in FOLDER/programs, kept as a table
    compare FOLDER           that table against the one of the profile before, function by function
    undo FOLDER              back to what stood in the folder at the build before the last
    seal FOLDER VERSION      writes FOLDER/decompiler-profile-VERSION.json, when nothing that was right is lost and
                             nothing is wrong without a mark that was not so before

Change FOLDER/data and FOLDER/settings.json only. It needs no network and no z/OS."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Final

from rosetta.decompiler import profile
from rosetta.decompiler.engine import Engine, Home, Result
from rosetta.decompiler.profile import MARKED, RIGHT, UNSURE, WRONG

ROOT: Final = Path("/opt/decompiler")
BASE: Final = ROOT / "addon/source/data"
SHOWN: Final = 12
# A regression gives each function so much time that a slow machine comes to the same verdict.
FIXED: Final = {"check_ms": 30_000, "program_s": 3600}
Row = tuple[str, str, str, str, int]  # program, place, name, verdict, marks
Pair = tuple[Row | None, Row | None]


class Stop(Exception):
    """What the person or agent at the workbench has to know; ends the command."""


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def texts(folder: Path) -> dict[str, str]:
    return {str(f.relative_to(folder)): f.read_text() for f in sorted(folder.glob("*/*")) if f.is_file() and f.suffix != ".sla"}


def draft(folder: Path) -> dict[str, Any]:
    """What stands in the folder, as a profile without a seal."""
    base, now = texts(BASE), texts(folder / "data")
    if gone := sorted(set(base) - set(now)):
        raise Stop(f"missing in data: {', '.join(gone[:SHOWN])}. A file may be empty, but it has to be there")
    p = {"format": profile.FORMAT, "version": "draft", "engine": (ROOT / "ENGINE").read_text().strip(), "before": before(folder)["digest"],
         "files": (files := {k: v for k, v in now.items() if base.get(k) != v}), "base": {k: sha(base[k]) for k in files if k in base}, "settings": json.loads((folder / "settings.json").read_text())}
    return profile.read(profile.written(p))


def before(folder: Path) -> dict[str, Any]:
    return profile.read((folder / "before.json").read_bytes())


def lay(p: dict[str, Any], to: Path) -> Home:
    """The profile compiled in this folder; a folder that has it already is taken as it is."""
    home = Home(ROOT, to / "s390x", to / "settings", mode="workbench")
    if not (to / "DIGEST").is_file() or (to / "DIGEST").read_text() != p["digest"]:
        shutil.rmtree(to, ignore_errors=True)
        to.mkdir(parents=True)
        if said := home.lay(p["files"]):
            raise Stop("the add-on does not take these files:\n" + said)
        (to / "DIGEST").write_text(p["digest"])
    return home


def judged(home: Home, data: bytes) -> Result:
    with tempfile.TemporaryDirectory() as d:
        r, e = Result(), Engine(home, Path(d))
        late = threading.Timer(2 * FIXED["program_s"], e.end)
        late.start()
        try:
            e.send(data)
            for event in e.events():
                if event.get("code") == "profile":
                    raise Stop("settings.json: Ghidra has no such option of the analysis, or takes another kind of value for it")
                if r.heard(event):
                    break
                if event.get("event") == "functions":
                    e.ask(-1)
            else:
                r.early, r.code = True, e.fate()
        finally:
            late.cancel()
            e.end()
    return r


def whole(got: list[tuple[str, Result]]) -> None:
    """What an engine did not come to is not known, so a table without it would compare what cannot be compared."""
    if cut := [f"{n} ({r.code or r.lost})" for n, r in got if r.early or "timeout" in (r.code, r.lost)]:
        raise Stop(f"not worked out whole: {', '.join(cut[:SHOWN])}. Give the container more storage or set DECOMPILER_AT_ONCE=1, raise limits.analysis_s, or take the program out of programs")


def rows(home: Home, p: dict[str, Any], programs: list[Path]) -> tuple[list[Row], list[tuple[str, Result]]]:
    home.settings.write_text(profile.lines(p, **FIXED))
    with ThreadPoolExecutor(int(os.environ.get("DECOMPILER_AT_ONCE", max(1, min(4, (os.cpu_count() or 2) // 2))))) as x:
        got = list(x.map(lambda f: judged(home, f.read_bytes()), programs))
    out: list[Row] = []
    for f, r in zip(programs, got, strict=True):
        key = hashlib.sha256(f.read_bytes()).hexdigest()[:12]
        out += [(key, f"{at:X}", name, r.verdicts.get(i, {}).get("state", "not_checked"), len(r.marks(i))) for i, (name, at, _) in enumerate(r.functions)] or [(key, "", r.code, "not_checked", 0)]
    return sorted(out), [(f.name, r) for f, r in zip(programs, got, strict=True)]


def kind(row: Row) -> str:
    return RIGHT if row[3] in ("agrees", "partly") else UNSURE if row[3] == "not_checked" else MARKED if row[4] else WRONG


def counts(table: list[Row]) -> dict[str, int]:
    n = Counter(map(kind, table))
    return {k: n[k] for k in (RIGHT, UNSURE, MARKED, WRONG)}


def programs(folder: Path | None) -> list[Path]:
    """The programs of the regression, each once: those of the engine and those that were laid into FOLDER/programs."""
    found = sorted(f for d in (ROOT / "own", *([folder / "programs"] if folder else [])) if d.is_dir() for f in d.iterdir() if f.is_file())
    return list({hashlib.sha256(f.read_bytes()).digest(): f for f in reversed(found)}.values())[::-1]


def group(files: list[Path]) -> str:
    return hashlib.sha256("".join(sorted(hashlib.sha256(f.read_bytes()).hexdigest() + "\n" for f in files)).encode()).hexdigest()


def table(p: dict[str, Any], built: Path, folder: Path | None) -> list[Row]:
    """The regression of a profile, taken from FOLDER/tables when it was run already."""
    files = programs(folder)
    name = f"{p['digest'][:16]}-{group(files)[:16]}.json"
    for d in (folder / "tables" if folder else ROOT / "profile", ROOT / "profile"):
        if (d / name).is_file():
            return [tuple(r) for r in json.loads((d / name).read_text())]
    out, got = rows(lay(p, built), p, files)
    whole(got)
    to = (folder / "tables" if folder else ROOT / "profile") / name
    to.parent.mkdir(exist_ok=True)
    to.write_text(json.dumps(out, separators=(",", ":")) + "\n")
    return out


def compared(old: list[Row], new: list[Row]) -> tuple[list[Pair], list[Pair], list[Pair], list[Pair]]:
    """Lost, different without a mark for the first time, no longer found though nothing was right there, better."""
    a, b = {r[:2]: r for r in old}, {r[:2]: r for r in new}
    lost: list[Pair] = []
    wrong: list[Pair] = []
    gone: list[Pair] = []
    better: list[Pair] = []
    for k in sorted(set(a) | set(b)):
        x, y = a.get(k), b.get(k)
        if x and not y and kind(x) != RIGHT:
            gone.append((x, y))
        if x and kind(x) == RIGHT and (not y or kind(y) != RIGHT or x[3] == "agrees" and y[3] == "partly"):
            lost.append((x, y))
        if y and kind(y) == WRONG and (not x or kind(x) != WRONG):
            wrong.append((x, y))
        if y and kind(y) == RIGHT and (not x or kind(x) != RIGHT or x[3] == "partly" and y[3] == "agrees"):
            better.append((x, y))
    return lost, wrong, gone, better


def screen(old: list[Row], new: list[Row]) -> tuple[int, int]:
    lost, wrong, gone, better = compared(old, new)
    a, b = counts(old), counts(new)
    for k in a:
        print(f"{k:22}{a[k]:6} -> {b[k]:<6}")
    for what, those in (("LOST: no difference before", lost), ("NEW: differs without a mark", wrong), ("no longer found", gone), ("better", better)):
        print(f"{what}: {len(those)}")
        for x, y in those[:SHOWN]:
            r = y or x
            assert r
            print(f"  {r[0]} {r[1]:>6} {r[2][:40]:40} {x[3] if x else 'no function':12} -> {y[3] if y else 'no function'}")
        if len(those) > SHOWN:
            print(f"  and {len(those) - SHOWN} more")
    return len(lost), len(wrong)


def sealed(p: dict[str, Any], against: str | None, table_: list[Row], lost: int, wrong: int, built: Path, folder: Path | None, version: str) -> dict[str, Any]:
    files = programs(folder)
    record = {"against": against, "built": {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in sorted((built / "s390x/data/languages").glob("*.sla"))}, "functions": len(table_), "gained_wrong": wrong, "lost": lost,
              "now": counts(table_), "programs": len(files), "set": group(files), "table": hashlib.sha256(json.dumps(table_).encode()).hexdigest()}
    return profile.read(profile.written({**p, "version": version, "record": record}))


# ---- the commands


def first() -> int:
    """At the build of the image: its own profile, which is the add-on as it is."""
    p = profile.read(profile.written({"format": profile.FORMAT, "version": "draft", "engine": (ROOT / "ENGINE").read_text().strip(), "before": None, "files": {}, "base": {}, "settings": {}}))
    to = ROOT / "profile"
    home = lay(p, to)
    changed = [n for n, t in texts(home.module / "data").items() if t != (BASE / n).read_text()]
    if changed:
        raise Stop(f"the add-on's generators do not write what stands beside them: {', '.join(changed)}")
    t, got = rows(home, p, programs(None))
    whole(got)
    s = sealed(p, None, t, 0, 0, to, None, "image")
    (to / "profile.json").write_bytes(profile.written(s))
    (to / f"{s['digest'][:16]}-{group(programs(None))[:16]}.json").write_text(json.dumps(t, separators=(",", ":")) + "\n")
    for n in ("DIGEST", "settings"):
        (to / n).unlink()
    print(f"profile {s['digest']} for engine {s['engine']}: {counts(t)}")
    return 0


def fill(folder: Path, files: dict[str, str], settings: dict[str, Any]) -> None:
    """The add-on's texts with these in their place, and the settings."""
    shutil.rmtree(folder / "data", ignore_errors=True)
    shutil.copytree(BASE, folder / "data", ignore=shutil.ignore_patterns("*.h"))
    for n, t in files.items():
        (folder / "data" / n).parent.mkdir(exist_ok=True)
        (folder / "data" / n).write_text(t)
    (folder / "settings.json").write_text(json.dumps(settings, indent=1) + "\n")


def new(folder: Path, given: Path | None) -> int:
    own = profile.read((ROOT / "profile/profile.json").read_bytes())
    p = profile.read(given.read_bytes()) if given else own
    if folder.exists() and any(folder.iterdir()):
        raise Stop("the folder is not empty")
    old: list[str] = []
    if p["engine"] == own["engine"]:
        profile.usable(p, own["engine"], None)
    else:  # the site's own lines go on; another text only where the add-on has still the one that it replaced
        base = {n: sha(t) for n, t in texts(BASE).items()}
        old = [n for n in p["files"] if not n.startswith("site/") and base.get(n) != p["base"].get(n)]
    for n in ("programs", "tables", "history", *(["old"] if old else [])):
        (folder / n).mkdir(parents=True)
    fill(folder, {n: t for n, t in p["files"].items() if n not in old}, p["settings"])
    (folder / "before.json").write_bytes(profile.written(p if p["engine"] == own["engine"] else own))
    print(f"{folder}: profile {p['version']} {p['digest'][:16]}. Change data/ and settings.json, then: build")
    for n in old:
        (folder / "old" / n.replace("/", "-")).write_text(p["files"][n])
        print(f"not taken over: {n}. The add-on has another text there now; yours is old/{n.replace('/', '-')}")
    return 0


def build(folder: Path) -> int:
    p, began = draft(folder), time.monotonic()
    lay(p, folder / "built")
    h = folder / "history"
    last = sorted(h.glob("*.json"))
    if not last or json.loads(last[-1].read_text())["digest"] != p["digest"]:
        (h / f"{len(last) + 1:04}.json").write_bytes(profile.written(p))
    print(f"built {p['digest'][:16]} in {time.monotonic() - began:.0f} s. Other than the add-on's: {', '.join(p['files']) or 'no text'}; settings: {json.dumps(p['settings'])}")
    return 0


def check(folder: Path, files: list[Path]) -> int:
    p = draft(folder)
    _, got = rows(lay(p, folder / "built"), p, files)
    out = folder / "out"
    shutil.rmtree(out, ignore_errors=True)
    for n, (name, r) in enumerate(got):
        t: list[Row] = [("", f"{at:X}", f, r.verdicts.get(i, {}).get("state", "not_checked"), len(r.marks(i))) for i, (f, at, _) in enumerate(r.functions)]
        cut = "" if not t else f", but not worked out whole ({r.code or ', '.join(r.gaps)}): functions can be missing" if r.early or r.lost else ", but not all marks were written" if r.gaps else ""
        print(f"{name[:40]}: {json.dumps(counts(t)) if t else r.code}{cut}")
        doubt = [i for i, row in enumerate(t) if kind(row) != RIGHT]
        for i in doubt[:SHOWN]:
            v = r.verdicts.get(i, {})
            print(f"  {t[i][1]:>6} {t[i][2][:40]:40} {kind(t[i])}: {v.get('why', 'no text')}" + (f", line {v['line']}" if v.get("line", -1) > 0 else ""))
        if len(doubt) > SHOWN:
            print(f"  and {len(doubt) - SHOWN} more")
        to = out / f"{n + 1:03}"
        to.mkdir(parents=True)
        for i, (_, at, _) in enumerate(r.functions):
            (to / f"{at:06X}.c").write_text(f"/* {json.dumps(r.verdicts.get(i, {}))} */\n{r.texts.get(i) or ''}")
    print(f"texts: {out}")
    return 0


def regress(folder: Path) -> int:
    p, began = draft(folder), time.monotonic()
    t = table(p, folder / "built", folder)
    print(f"{p['digest'][:16]}: {len(t)} functions of {len(programs(folder))} programs in {time.monotonic() - began:.0f} s: {json.dumps(counts(t))}")
    return 0


def both(folder: Path) -> tuple[dict[str, Any], list[Row], list[Row]]:
    p, b = draft(folder), before(folder)
    old = table(b, folder / "built-before", folder)
    return p, old, table(p, folder / "built", folder)


def compare(folder: Path) -> int:
    _, old, now = both(folder)
    lost, wrong = screen(old, now)
    return 1 if lost or wrong else 0


def undo(folder: Path) -> int:
    all_ = sorted((folder / "history").glob("*.json"))
    if len(all_) < 2:
        raise Stop("there is no build before the last")
    p = profile.read(all_[-2].read_bytes())
    fill(folder, p["files"], p["settings"])
    all_[-1].unlink()
    print(f"back to {p['digest'][:16]}")
    return 0


def seal(folder: Path, version: str) -> int:
    p, old, now = both(folder)
    b = before(folder)
    if (p["files"], p["settings"]) == (b["files"], b["settings"]):
        raise Stop("nothing differs from the profile before")
    lost, wrong = screen(old, now)
    if lost or wrong:
        print("NOT SEALED")
        return 1
    lay(p, folder / "built")
    s = sealed(p, b["digest"], now, lost, wrong, folder / "built", folder, version)
    to = folder / f"decompiler-profile-{version}.json"
    to.write_bytes(profile.written(s))
    print(f"SEALED {to}\nengine {s['engine']}\ndigest {s['digest']}")
    return 0


def main(argv: list[str]) -> int:
    argv = [*argv[:1], *(str(Path(a).resolve()) if i == 0 or argv[0] != "seal" else a for i, a in enumerate(argv[1:]))]
    try:
        match argv:
            case ["first"]:
                return first()
            case ["new", folder, *rest] if len(rest) < 2:
                return new(Path(folder), Path(rest[0]) if rest else None)
            case ["build", folder]:
                return build(Path(folder))
            case ["check", folder, *files] if files:
                return check(Path(folder), [Path(f) for f in files])
            case ["regress", folder]:
                return regress(Path(folder))
            case ["compare", folder]:
                return compare(Path(folder))
            case ["undo", folder]:
                return undo(Path(folder))
            case ["seal", folder, version]:
                return seal(Path(folder), version)
        print(__doc__, file=sys.stderr)
    except (Stop, profile.Refused) as no:
        print(f"{type(no).__name__.lower()}: {no}", file=sys.stderr)
    except (OSError, ValueError) as no:
        print(f"{type(no).__name__}: {no}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
