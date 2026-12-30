# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What a request for the text of a Java class may ask for (ADR-0031): the one grammar of the agent, which checks what
the model wrote, and of the bridge, which checks again."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from rosetta.program_reader import complete

NAMES: Final = frozenset({"path", "class", "method", "line", "offset", complete.ARGUMENT})
PATH_MAX: Final = 1023  # bytes of a path name in z/OS UNIX
# What no path to a class needs, and what an FTP server, a shell or the C library reads as more than a name.
_NOT_IN_A_PATH: Final = re.compile(r"[^!-~]|['\"\\*?\[\]:;|&<>~\x60]|//|/\.\.?(?:/|\Z)")
_CLASS: Final = re.compile(r"[\w$-]+(?:[./][\w$-]+)*")
_METHOD: Final = re.compile(r"(?:[\w$-]{1,200}|<init>|<clinit>)(?:\(([\w$.,\[\]-]{0,1000})\))?")
_NUMBER: Final = re.compile(r"[0-9]{1,9}")


@dataclass(frozen=True, slots=True)
class Asked:
    """The class is written with dots. A line or an offset is -1 when it was not given."""

    path: str
    cls: str = ""
    method: str = ""
    line: int = -1
    offset: int = -1
    complete: complete.Place | None = None  # from where on the reader gets the complete text of the class or method too

    def arguments(self) -> dict[str, str]:
        """What is asked for beside the path."""
        return {**({"class": self.cls} if self.cls else {}), **({"method": self.method} if self.method else {}),
                **({"line": str(self.line)} if self.line >= 0 else {}), **({"offset": str(self.offset)} if self.offset >= 0 else {}),
                **({complete.ARGUMENT: str(self.complete)} if self.complete else {})}

    @property
    def words(self) -> str:
        """What it is, for a line that states the read."""
        what = " ".join(filter(None, (self.cls, self.method)))
        end = f" line {self.line}" if self.line >= 0 else f" from {self.offset}" if self.offset > 0 else ""
        return f"Java {'line' if self.line >= 0 else 'part' if self.method else 'overview'}{f' {what}' if what else ''}{end}"


def exact_path(path: object) -> bool:
    """Whether this is one absolute path, written out: no pattern, no step up, no second name in it."""
    return (isinstance(path, str) and path.startswith("/") and not path.endswith("/") and _NOT_IN_A_PATH.search(path) is None
            and len(path.encode("utf-8", "replace")) <= PATH_MAX)


def asked(args: Mapping[str, Any]) -> Asked | None:
    """The request that these arguments make; None when they make none."""
    if not set(args) <= NAMES or not exact_path(args.get("path")):
        return None
    numbers = {}
    for name in ("line", "offset"):
        given = args.get(name, "")
        given = str(given) if isinstance(given, int) and not isinstance(given, bool) else given
        if not isinstance(given, str) or (given and not _NUMBER.fullmatch(given)):
            return None
        numbers[name] = int(given) if given else -1
    cls, method, whole = args.get("class", ""), args.get("method", ""), complete.wanted(args.get(complete.ARGUMENT, ""))
    if not isinstance(cls, str) or not isinstance(method, str) or whole is None or whole and not whole.kind and numbers["line"] >= 0:
        return None
    if whole and whole.kind:  # the place says all of it but the class of a jar
        if whole.kind not in (complete.CLASS, complete.NAMED, complete.METHOD):
            return None
        method, numbers = "", {"line": -1, "offset": -1}
    cls = cls.strip().removesuffix(".class").replace("/", ".")
    method = re.sub(r"\s", "", method)
    if ((cls and (len(cls) > 500 or not _CLASS.fullmatch(cls))) or (method and not _METHOD.fullmatch(method))
            or min(numbers.values()) >= 0):
        return None
    return Asked(str(args["path"]), cls, method, numbers["line"], numbers["offset"], whole or None)
