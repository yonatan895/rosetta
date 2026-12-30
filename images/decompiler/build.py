"""Makes /opt/decompiler in the build stage of the image (images/decompiler/Containerfile):

    build.py ARCHIVES SOURCE OUT

ARCHIVES holds the two archives of pins.txt as their makers publish them. Nothing is fetched here. OUT gets the parts of
Ghidra that an engine without a window needs, a Java runtime of the modules that they need, the add-on, the checker and
our engine compiled from the sources beside this file, and the profile of the image.

    python3 images/decompiler/build.py fetch ARCHIVES

gets the two archives from their makers, on the connected host only.

    python3 images/decompiler/build.py engine

writes src/rosetta/decompiler/ENGINE, the digest of all that decides about a text, a verdict or a seal. A profile is made
for one engine. Run it after a change of one of these files; the build of the image refuses another digest."""

import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path

FRAMEWORK = ("DB", "Docking", "Emulation", "FileSystem", "Generic", "Graph", "Gui", "Help", "Project", "SoftwareModeling", "Utility")
# Data of Features/Base that belong to other processors and other systems.
LEFT_OUT = ("typeinfo", "symbols", "pcodetest", "parserprofiles", "x86_linux_syscall_numbers", "x64_linux_syscall_numbers", "ms_pe_rich_products.xml")
MODULES = ("java.base,java.compiler,java.datatransfer,java.desktop,java.logging,java.management,java.naming,java.prefs,java.rmi,java.scripting,"
           "java.security.jgss,java.sql,java.xml,jdk.charsets,jdk.crypto.ec,jdk.unsupported,jdk.zipfs")
TIME = 1796860800  # every file of the result: 2026-12-10, as in the other images
DAY = "2026-01-01T00:00:00Z"  # inside the jars
# Libraries of which no class was loaded, and that no loaded class names, while the engine worked through the regression, four
# larger programs and hostile ones. A Ghidra of another version wants that looked at again.
UNUSED = ("asm", "asm-analysis", "asm-commons", "asm-tree", "asm-util", "bcpkix-jdk18on", "bcprov-jdk18on", "bcutil-jdk18on", "biz.aQute.bnd.util", "biz.aQute.bndlib", "commons-codec", "commons-text",
          "flatlaf", "jgrapht-core", "jgrapht-io", "jung-algorithms", "jung-api", "jung-graph-impl", "jung-visualization", "org.osgi.util.promise", "phidias", "slf4j-api")
PICTURES = (".png", ".gif", ".jpg", ".svg")  # inside Ghidra's own jars; without a window none is ever drawn, and some have licences of their own


def run(*a: object, **k: object) -> None:
    subprocess.run([str(x) for x in a], check=True, **k)  # type: ignore[call-overload]


def sha(f: Path) -> str:
    h = hashlib.sha256()
    with f.open("rb") as r:
        while b := r.read(1 << 20):
            h.update(b)
    return h.hexdigest()


def engine(source: Path, package: Path) -> str:
    """The digest of the inputs, so that it is the same wherever the image is built."""
    parts = [source / "build.py", source / "pins.txt", source / "addon/Module.manifest", *(package / n for n in ("engine.py", "profile.py", "workbench.py")),
             *(f for d in ("addon/data", "addon/loaders", "addon/tools", "checker/src", "engine/src") for f in (source / d).rglob("*") if f.suffix != ".pyc"), *(source / "own").glob("*.*")]
    names = {str(f.relative_to(source if f.is_relative_to(source) else package)): sha(f) for f in parts if f.is_file()}
    return hashlib.sha256("".join(f"{d}  {n}\n" for n, d in sorted(names.items())).encode()).hexdigest()


def archives(where: Path, source: Path, fetch: bool = False) -> dict[str, Path]:
    found = {}
    for line in (source / "pins.txt").read_text().splitlines():
        if line and line[0] != "#":
            name, _, digest, address = line.split()
            f = where / address.rsplit("/", 1)[1]
            if fetch and not f.exists():
                part = f.with_name(f.name + ".part")
                with urllib.request.urlopen(address, timeout=60) as r, part.open("wb") as w:
                    shutil.copyfileobj(r, w)
                if sha(part) != digest:  # it came cut, or is another one: the next try begins anew
                    part.unlink()
                    raise SystemExit(f"what came from {address} is not the archive of pins.txt")
                part.rename(f)
            if sha(f) != digest:
                raise SystemExit(f"{f} is not the archive of pins.txt")
            found[name] = f
    return found


def one(where: Path, pattern: str) -> Path:
    found = list(where.rglob(pattern))
    if len(found) != 1:
        raise SystemExit(f"{len(found)} files {pattern}, not one")
    return found[0]


def without_pictures(jar: Path) -> None:
    new = jar.with_suffix(".new")
    with zipfile.ZipFile(jar) as a, zipfile.ZipFile(new, "w", zipfile.ZIP_DEFLATED) as b:
        for n in a.infolist():
            if not n.filename.lower().endswith(PICTURES):
                b.writestr(n, a.read(n))
    new.rename(jar)


def ghidra(archive: Path, work: Path, out: Path) -> None:
    with zipfile.ZipFile(archive) as z:
        z.extractall(work)
    g = next(work.glob("ghidra_*"))
    base, decompiler = Path("Ghidra/Features/Base"), Path("Ghidra/Features/Decompiler")

    def some(name: str | Path) -> None:
        (out / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(g / name, out / name) if (g / name).is_dir() else shutil.copy2(g / name, out / name)

    # .dbDirLock: Ghidra reads its archives of types without a lock file beside them, which a read-only file system refuses
    for n in ("LICENSE", "licenses", "bom.json", "Ghidra/application.properties", "Ghidra/.dbDirLock", *(f"Ghidra/Framework/{m}" for m in FRAMEWORK),
              *(base / n for n in ("lib", "Module.manifest", "LICENSE.txt", "data/typeinfo/generic")),
              *(decompiler / n for n in ("lib", "data", "Module.manifest", "LICENSE.txt", "os/linux_x86_64/decompile"))):
        if (g / n).exists():
            some(n)
    for f in (g / base / "data").iterdir():
        if f.name not in LEFT_OUT:
            some(f.relative_to(g))
    for f in [*out.rglob("*-src.zip"), *out.rglob("slf4j-nop-*.jar"), *(one(out, f"{n}-[0-9]*.jar") for n in UNUSED)]:
        f.unlink()
    for n in (*FRAMEWORK, base.name, decompiler.name):
        without_pictures(one(out, f"{n}.jar"))
    for d in sorted(d for d in out.rglob("*") if d.is_dir() and d.name in ("help", "src", "ghidra_scripts")):
        shutil.rmtree(d, ignore_errors=True)
    # The decompiler proper is a program of its own. It gets a limit of storage, so that one function cannot take all.
    d = out / decompiler / "os/linux_x86_64"
    (d / "decompile").rename(d / "decompile.program")
    (d / "decompile").write_text('#!/bin/sh\nulimit -v "${DECOMPILER_PROGRAM_KB:-1200000}"\nexec "${0%/*}/decompile.program" "$@"\n')
    for f in (d / "decompile", d / "decompile.program"):
        f.chmod(0o755)


def main(a: list[str]) -> int:
    here = Path(__file__).resolve().parent
    if len(a) == 2 and a[0] == "fetch":
        Path(a[1]).mkdir(parents=True, exist_ok=True)
        archives(Path(a[1]), here, fetch=True)
        return 0
    if a == ["engine"]:
        package = here.parents[1] / "src/rosetta/decompiler"
        (package / "ENGINE").write_text(engine(here, package) + "\n")
        return 0
    where, source, out = map(Path, a)
    work = Path("/tmp/work")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    got = archives(where, source)
    with tarfile.open(got["jdk"]) as t:
        t.extractall(work, filter="tar")
    jdk = next(work.glob("jdk-*"))
    out.mkdir(parents=True, exist_ok=True)
    ghidra(got["ghidra"], work, out / "ghidra")
    run(jdk / "bin/jlink", "--module-path", jdk / "jmods", "--add-modules", MODULES, "--strip-java-debug-attributes", "--no-header-files", "--no-man-pages", "--compress", "zip-6", "--output", out / "jre")
    shutil.copy(jdk / "NOTICE", out / "jre")
    shutil.copy(source / "NOTICE", out)
    jars = sorted((out / "ghidra").rglob("*.jar"))

    def compiled(name: str, jar: Path, files: list[Path], more: tuple[Path, ...] = (), beside: dict[str, Path] | None = None) -> None:
        c = work / name
        c.mkdir()
        run(jdk / "bin/javac", "-nowarn", "-Xlint:none", "-g:none", "-cp", ":".join(map(str, [*jars, *more])), "-d", c, *sorted(files))
        for n, f in (beside or {}).items():
            shutil.copy(f, c / n)
        jar.parent.mkdir(parents=True, exist_ok=True)
        run(jdk / "bin/jar", "--create", "--file", jar, "--date", DAY, "-C", c, ".")

    # Ghidra finds a loader only in a jar whose folder and name begin alike: s390x/lib/s390x-...
    loaders = out / "addon/s390x/lib/s390x-loaders.jar"
    compiled("loaders", loaders, list((source / "addon/loaders/src/s390x").rglob("*.java")))
    check = source / "checker/src/check"
    compiled("engine", out / "engine.jar", [*check.glob("*.java"), *(source / "engine/src").rglob("*.java")], (loaders,),
             {"check/ops.txt": check / "ops.txt", "check/ops.h": source / "addon/data/s390x_ops.h"})
    (out / "classpath").write_text("\n".join(map(str, [*jars, loaders, out / "engine.jar"])) + "\n")
    # What the workbench starts from: the add-on's data and the programs that write a part of them.
    for n in ("data", "tools", "LICENSE", "NOTICE", "CHANGES", "COMMIT", "Module.manifest"):
        f = source / "addon" / n
        if f.exists():
            shutil.copytree(f, out / "addon/source" / n) if f.is_dir() else shutil.copy(f, out / "addon/source" / n)
    shutil.copytree(source / "own", out / "own", ignore=shutil.ignore_patterns("c"))
    package = Path("/build/package/rosetta/decompiler")
    if (digest := engine(source, package)) != (package / "ENGINE").read_text().strip():
        raise SystemExit(f"src/rosetta/decompiler/ENGINE is not {digest}: run images/decompiler/build.py engine")
    (out / "ENGINE").write_text(digest + "\n")
    shutil.rmtree(work)
    run(sys.executable, "-B", "-m", "rosetta.decompiler.workbench", "first", env={**os.environ, "PYTHONPATH": "/build/package"})
    for f in [out, *out.rglob("*")]:
        os.utime(f, (TIME, TIME), follow_symlinks=False)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
