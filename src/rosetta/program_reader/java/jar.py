# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""One class out of a jar, in memory: nothing is unpacked to a disk, only the class asked for and the manifest are unpacked
at all, and the names in the archive are looked up and shown, never opened."""

from __future__ import annotations

import io
import struct
import zipfile
import zlib
from dataclasses import dataclass, field
from typing import Final

from rosetta.program_reader.java.class_file import CLASS_MAX_BYTES, damaged
from rosetta.program_reader.java.text import page, some
from rosetta.program_reader.java.words import shown
from rosetta.program_reader.load_module import Refused

ENTRIES_MAX: Final = 50_000
MANIFEST_MAX_BYTES: Final = 64 * 1024
# Where a jar for a server, or one that starts itself, keeps its own classes.
_ROOTS: Final = ("BOOT-INF/classes/", "WEB-INF/classes/", "")
_VERSIONS: Final = "META-INF/versions/"


@dataclass(slots=True)
class Jar:
    archive: zipfile.ZipFile
    classes: dict[str, list[zipfile.ZipInfo]] = field(default_factory=dict)  # by the class's name with dots
    newer: dict[str, list[str]] = field(default_factory=dict)  # the Java releases that have a class of their own
    jars: int = 0
    others: int = 0

    def unpacked(self, entry: zipfile.ZipInfo, most: int, begin: bool = False) -> bytes:
        """The bytes of one entry, checked against its sum, or only its begin when that is enough. What it says of its size
        is not relied on."""
        if entry.flag_bits & 1 or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise damaged()
        try:
            with self.archive.open(entry) as file:
                data = file.read(most + 1)
        except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError, OSError, ValueError, struct.error, zlib.error):
            raise damaged() from None
        if len(data) > most and not begin:
            raise Refused("java_too_large")
        return data[:most]

    def class_bytes(self, name: str) -> bytes:
        return self.unpacked(self.classes[name][-1], CLASS_MAX_BYTES)

    def manifest(self) -> dict[str, str]:
        """The main part of the manifest, which comes first: a signed jar has a part for each class behind it. A line that begins with a blank goes on with the one before."""
        entry = self.archive.NameToInfo.get("META-INF/MANIFEST.MF")
        if entry is None:
            return {}
        said = self.unpacked(entry, MANIFEST_MAX_BYTES, begin=True).decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
        rows = (line.partition(":") for line in said.partition("\n\n")[0].replace("\n ", "").split("\n"))
        return {name.strip().lower(): value.strip() for name, _, value in rows}

    def alike(self, name: str) -> list[str]:
        """The classes of the jar whose last name is the last name of this one."""
        def last(one: str) -> str:
            return one.replace("$", ".").rpartition(".")[2]

        return [one for one in self.classes if last(one) == last(name)]


def note(jar: Jar, name: str) -> str:
    """What has to be said of the class before it is read: which of several it is."""
    same, newer = len(jar.classes[name]), jar.newer.get(name)
    said = f"The jar holds this class {same} times; the last one is shown, and which one Java takes is not known here.\n" if same > 1 else ""
    return said + (f"The jar has this class again for Java {', '.join(newer[:9])} and later; this is the one for every other Java.\n" if newer else "")


def listed(jar: Jar, wanted: str, start: int, room: int) -> tuple[str, bool]:
    """What a jar holds, or that it does not hold the class that was asked for."""
    head = f"A jar. Classes: {len(jar.classes)}. Jars inside it, which are not looked into: {jar.jars}. Other files: {jar.others}."
    if wanted:
        alike = jar.alike(wanted)
        return f"{head}\nIt has no class {wanted}. " + (f"Classes with the same last name: {some([*map(shown, alike)])}." if alike else "No class of it has that last name."), True
    said = jar.manifest()
    head += "".join(f"\nIts manifest says {title}: {shown(said[title.lower()])}" for title in ("Main-Class", "Start-Class", "Class-Path") if said.get(title.lower()))
    rows = [f"{shown(name)}, {entries[-1].file_size} bytes" for name, entries in sorted(jar.classes.items())]
    if not rows:
        return head, True
    text, whole = page(rows, start, room - len(head) - 200)
    return f"{head}\nName one in \"class\" to read it:\n{text}", whole


def read(data: bytes) -> Jar:
    try:
        jar = Jar(zipfile.ZipFile(io.BytesIO(data)))
    except (zipfile.BadZipFile, NotImplementedError, ValueError, struct.error, OSError):
        raise damaged() from None
    entries = jar.archive.infolist()
    if len(entries) > ENTRIES_MAX:
        raise Refused("java_too_large")
    for entry in entries:
        name = entry.filename
        if name.endswith(".class") and name.startswith(_VERSIONS):
            release, _, rest = name.removeprefix(_VERSIONS).removesuffix(".class").partition("/")
            jar.newer.setdefault(rest.replace("/", "."), []).append(release)
        elif name.endswith(".class"):
            root = next(one for one in _ROOTS if name.startswith(one))
            jar.classes.setdefault(name[len(root) :].removesuffix(".class").replace("/", "."), []).append(entry)
        elif name.endswith((".jar", ".war")):
            jar.jars += 1
        elif not name.endswith("/"):
            jar.others += 1
    return jar
