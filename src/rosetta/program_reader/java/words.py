# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""How the names, types, numbers and texts of a class file are written out: each on one line, whatever the file holds."""

from __future__ import annotations

import math
import re
import struct
from typing import Final

from rosetta.mcp.logon_screen import KEY_WORDS, REDACTED
from rosetta.program_reader import bounds
from rosetta.program_reader.java.class_file import damaged
from rosetta.program_reader.load_module import _SECRET

NAME_MAX: Final = 200
TEXT_MAX: Final = 300
_KEY: Final = re.compile(rf"password|passwd|passphrase|(?<![a-z])(?:{KEY_WORDS})s?(?![a-z])")
_NEXT_WORD: Final = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_TYPES: Final = {"B": "byte", "C": "char", "D": "double", "F": "float", "I": "int", "J": "long", "S": "short", "Z": "boolean", "V": "void"}
_SHORT: Final = {"\n": "\\n", "\t": "\\t", "\r": "\\r", '"': '\\"', "\\": "\\\\"}


def plain(said: str) -> str:
    """The text without a character that would leave its line or turn the ones behind it round."""
    return "".join(_SHORT.get(one, one) if one.isprintable() else _SHORT.get(one, "\\" + f"u{ord(one):04x}") for one in said)


def shown(name: str) -> str:
    most = bounds.most(NAME_MAX)
    return plain(name[:most]) + (f"... ({len(name)} characters)" if len(name) > most else "")


def dotted(name: str) -> str:
    return shown(name.replace("/", "."))


def is_key(name: str) -> bool:
    """Whether what stands under this name is by its name a password or the like."""
    return _KEY.search(_NEXT_WORD.sub("_", name).lower()) is not None


def quoted(said: str, secret: frozenset[str]) -> str:
    """A text constant between quotes, without a password that its key word or its use gives away."""
    if said in secret:
        return REDACTED
    clean = _SECRET.sub(lambda found: found[0][: found.start("key") - found.start()] + REDACTED, said)
    most = bounds.most(TEXT_MAX)
    more = f"... ({len(said)} characters)" if len(clean) > most else ""
    return f'"{plain(clean[:most])}"{more}'


def _type_at(kind: str, at: int) -> tuple[str, int]:
    first = at
    while kind[at : at + 1] == "[":
        at += 1
    arrays, one = "[]" * (at - first), kind[at : at + 1]
    if one == "L" and (end := kind.find(";", at)) > 0:
        return dotted(kind[at + 1 : end]) + arrays, end + 1
    if one not in _TYPES:
        raise damaged()
    return _TYPES[one] + arrays, at + 1


def type_words(kind: str) -> str:
    return _type_at(kind, 0)[0]


def class_words(name: str) -> str:
    """A class as a constant names it: by its name, or an array by its type."""
    return type_words(name) if name.startswith("[") else dotted(name)


def signature(kind: str) -> tuple[list[str], str]:
    """What a method takes, and what it returns."""
    if not kind.startswith("("):
        raise damaged()
    at, takes = 1, []
    while kind[at : at + 1] != ")":
        one, at = _type_at(kind, at)
        takes.append(one)
    return takes, type_words(kind[at + 1 :])


def called(name: str, kind: str) -> str:
    takes, gives = signature(kind)
    return f"{shown(name)}({', '.join(takes)})" + (f" returning {gives}" if gives != "void" else "")


def number(value: float, single: bool) -> str:
    """A number with a point by its fewest digits that give it back, marked f when it is a single one."""
    if single and math.isfinite(value) and not value.is_integer():
        value = next((near for digits in range(1, 10) if _single(near := float(f"{value:.{digits}g}")) == value), value)
    said = repr(value) if math.isfinite(value) else "NaN" if math.isnan(value) else "-Infinity" if value < 0 else "Infinity"
    return f"{said}{'f' if single else ''}"


def _single(value: float) -> float | None:
    try:
        return float(struct.unpack(">f", struct.pack(">f", value))[0])
    except OverflowError:
        return None
