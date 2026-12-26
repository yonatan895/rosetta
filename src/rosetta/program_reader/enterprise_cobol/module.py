# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What is known of a module in storage, and numbers and characters of it."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from rosetta.program_reader import instructions


class Section:
    def __init__(self, name: str, start: int, length: int, kind: str = "SD") -> None:
        self.name, self.start, self.length, self.kind = name, start, length, kind


class Module:
    """text: bytes as they may be shown, with address constants as offsets in it; sections; names: {offset of an address constant: name of another module}"""

    def __init__(self, form: str) -> None:
        self.form = form
        self.text = bytearray()
        self.instruction: Callable[[int], instructions.Instruction | None] = lambda at: instructions.decode(bytes(self.text), at)  # from the bytes as they are
        self.hides: Callable[[int, int], bool] = lambda at, length: False
        self.sections: list[Section] = []
        self.relocs: dict[int, int] = {}  # offset of an address constant -> its length
        self.names: dict[int, str] = {}
        self.name: Any = None
        self.general = None  # what the general reader found, for a load module
        self.known: dict[int, tuple[Section | None, str | None]] = {}  # place -> (section, label), kept: the same few places are asked for again and again

    def section_at(self, o: int) -> Section | None:
        return self.at(o)[0]

    def label_at(self, o: int) -> str | None:
        return self.at(o)[1]

    def at(self, o: int) -> tuple[Section | None, str | None]:
        if o not in self.known:
            best = None
            for s in self.sections:
                if s.length and s.start <= o < s.start + s.length:
                    best = s
            self.known[o] = best, next((s.name for s in self.sections if s.start == o and s.name), None)
        return self.known[o]


def u16(b: bytearray | bytes, o: int) -> int:
    return b[o] << 8 | b[o + 1]


def u32(b: bytearray | bytes, o: int) -> int:
    return b[o] << 24 | b[o + 1] << 16 | b[o + 2] << 8 | b[o + 3]


def ebc(b: bytearray | bytes) -> str:
    return bytes(b).decode("cp037")
