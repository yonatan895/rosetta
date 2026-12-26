# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What is known of a module in storage, and numbers and characters of it."""

from __future__ import annotations

from typing import Any


class Section:
    def __init__(self, name: str, start: int, length: int, kind: str = "SD") -> None:
        self.name, self.start, self.length, self.kind = name, start, length, kind


class Module:
    """text: bytes with address constants as offsets in it; sections; names: {offset of an address constant: name of another module}"""

    def __init__(self, form: str) -> None:
        self.form = form
        self.text = bytearray()
        self.sections: list[Section] = []
        self.relocs: dict[int, int] = {}  # offset of an address constant -> its length
        self.names: dict[int, str] = {}
        self.name: Any = None
        self.general = None  # what the general reader found, for a load module

    def section_at(self, o: int) -> Any:
        best = None
        for s in self.sections:
            if s.length and s.start <= o < s.start + s.length:
                best = s
        return best

    def label_at(self, o: int) -> str | None:
        for s in self.sections:
            if s.start == o and s.name:
                return s.name
        return None


def u16(b: bytearray | bytes, o: int) -> int:
    return b[o] << 8 | b[o + 1]


def u32(b: bytearray | bytes, o: int) -> int:
    return b[o] << 24 | b[o + 1] << 16 | b[o + 2] << 8 | b[o + 3]


def ebc(b: bytearray | bytes) -> str:
    return bytes(b).decode("cp037")
