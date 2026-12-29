#!/usr/bin/env python3
"""Takes the add-on for Ghidra and the checker from the repository in which they are made, at one commit:

    python3 images/decompiler/take.py REPOSITORY COMMIT [REPOSITORY COMMIT]

The first pair is the add-on, the second the checker. Whatever stood in addon/ and checker/ before goes, but for the
statement of our changes (addon/CHANGES), which people write. Each file of the add-on's author that we changed gets a line
that says so. The digest of the engine changes with it, so every profile has to be sealed again (docs/decompiler.md)."""

import io
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ADDON = ("LICENSE", "NOTICE", "Module.manifest", "data", "loaders/src/s390x", "tools/gen_core.py", "tools/gen_rest.py", "tools/gen_specs.py", "tools/missing.py", "tools/opcodes.tsv")
CHECKER = ("check/src",)
AUTHOR = "6b930f48f78020dff9c5e75f3b2f943b4f5204ca"  # the add-on as its author left it
SAYS = "Changed by the Rosetta project; the file CHANGES says how."


def take(repository: str, commit: str, names: tuple[str, ...], to: Path, strip: int, keep: tuple[str, ...] = ()) -> None:
    git = ["git", "-C", repository]
    full = subprocess.run([*git, "rev-parse", "--verify", commit + "^{commit}"], check=True, capture_output=True, text=True).stdout.strip()
    data = subprocess.run([*git, "archive", "--format=tar", full, "--", *names], check=True, capture_output=True).stdout
    kept = {n: (to / n).read_bytes() for n in keep if (to / n).is_file()}
    shutil.rmtree(to, ignore_errors=True)
    with tarfile.open(fileobj=io.BytesIO(data)) as t:
        for m in t:
            if m.isfile():
                f = to.joinpath(*Path(m.name).parts[strip:])
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(t.extractfile(m).read())  # type: ignore[union-attr]
    (to / "COMMIT").write_text(full + "\n")
    for n, b in kept.items():
        (to / n).write_bytes(b)
    print(f"{to.name}: {full}, {sum(f.is_file() for f in to.rglob('*'))} files")


def say(repository: str, commit: str, to: Path) -> None:
    """The notice that the licence wants in each changed file (Apache 2.0, section 4 b)."""
    changed = ["git", "-C", repository, "diff", "--name-only", "--diff-filter=M", AUTHOR, commit, "--", *ADDON]
    for n in subprocess.run(changed, check=True, capture_output=True, text=True).stdout.split():
        f = to / n
        t = f.read_text()
        head, rest = (t[: t.index("\n") + 1], t[t.index("\n") + 1 :]) if t.startswith("<?xml") else ("", t)
        f.write_text(head + {".java": f"// {SAYS}\n", ".py": f"# {SAYS}\n", ".sinc": f"# {SAYS}\n"}.get(f.suffix, f"<!-- {SAYS} -->\n") + rest)
        if f.name not in (to / "CHANGES").read_text():
            print(f"addon/CHANGES does not name {n}")


def main(a: list[str]) -> int:
    if len(a) not in (2, 4):
        print(__doc__, file=sys.stderr)
        return 2
    take(a[0], a[1], ADDON, HERE / "addon", 0, ("CHANGES",))
    say(a[0], a[1], HERE / "addon")
    if len(a) == 4:
        take(a[2], a[3], CHECKER, HERE / "checker", 1)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
