# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""EBCDIC code pages by IBM's names, for bytes that arrive as z/OS holds them."""

from __future__ import annotations

import codecs
from typing import Final

UNIX_PAGE: Final = "IBM-1047"  # of z/OS UNIX
# IBM-1047 is IBM-037 with six characters in other places; Python knows only the second.
IN_1047: Final = {0xAD: "[", 0xBD: "]", 0x5F: "^", 0xB0: "¬", 0xBA: "Ý", 0xBB: "¨"}
_NONE: Final = chr(0xFFFE)  # what `codecs.charmap_decode` takes for a byte without a character


def encoded(text: str) -> bytes:
    """A text as a z/OS UNIX file holds it, its line ends included; for doubles of z/OS."""
    table = table_of(UNIX_PAGE)
    assert table is not None
    return codecs.charmap_encode(text.replace("\n", "\x85"), "strict", codecs.charmap_build(table))[0]


def table_of(page: str) -> str | None:
    """The character of each byte of a page written as IBM-1047 is, for `codecs.charmap_decode`; None for one that is
    no EBCDIC page that Python knows."""
    own = page == UNIX_PAGE
    try:
        codec = codecs.lookup("cp037" if own else f"cp{int(page.removeprefix('IBM-')):03d}").name
    except (LookupError, ValueError):
        return None
    characters = [bytes([code]).decode(codec, "replace").replace("\N{REPLACEMENT CHARACTER}", _NONE) for code in range(256)]
    if characters[0x40] != " " or characters[0xF0] != "0":
        return None
    return "".join(IN_1047.get(code, character) if own else character for code, character in enumerate(characters))
