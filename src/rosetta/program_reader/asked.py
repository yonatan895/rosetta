# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What a request for the text of a program may ask for (ADR-0030): the one grammar of the agent, which checks what
the model wrote, and of the bridge, which checks again."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from rosetta.program_reader import complete
from rosetta.zos_names import MVS_MEMBER

SHOWS: Final = ("overview", "place", "part")
C: Final = "c"  # of the decompiler, asked for only where the site has one (ADR-0034)
# As the decompiler lists them, also of C++: Options::usage(char*). Without "/", so that no name can say "read from z/OS" in a line that states a read.
FUNCTION_CHARACTER: Final = r"[A-Za-z0-9_$#@:~.()&*<>,=+!|^%\[\] -]"
C_WAIT_S: Final = 45.0  # that a request for C may take longer than any other
NAMES: Final = frozenset({"library", "member", "show", "section", "offset", "bytes_at_psw", complete.ARGUMENT})
_FUNCTION: Final = re.compile(rf"[A-Za-z_$#@~]{FUNCTION_CHARACTER}{{0,127}}")
SECTION_CHARACTER: Final = r"[A-Za-z0-9#$@_.*-]"
_SECTION: Final = re.compile(rf"[A-Za-z#$@_*]{SECTION_CHARACTER}{{0,127}}")  # longer names are shown shortened to 128 characters
_OFFSET: Final = re.compile(r"[0-9A-Fa-f]{1,8}")
_BYTES: Final = re.compile(r"(?:[0-9A-Fa-f]{2}){1,32}")


@dataclass(frozen=True, slots=True)
class Asked:
    """`offset`: in the section that is named, else in the program."""

    show: str = "overview"
    section: str = ""
    offset: int = 0
    there: str = ""  # the storage that a dump shows at this place, in hexadecimal digits
    function: str = ""  # for C, in place of an offset
    placed: bool = False  # for C: a place was named. Without one the functions are listed, and offset 0 is a place too
    complete: complete.Place | None = None  # from where on the reader gets the complete text too: of the program, or of the section or function that is named

    def arguments(self) -> dict[str, str]:
        return {"show": self.show, **({"section": self.section} if self.section else {}),
                **({"offset": f"{self.offset:X}"} if self.offset or self.show == "place" or self.placed and not self.section else {}),
                **({"bytes_at_psw": self.there} if self.there else {}), **({"function": self.function} if self.function else {}),
                **({complete.ARGUMENT: str(self.complete)} if self.complete else {})}

    @property
    def words(self) -> str:
        """What it is, for a line that states the read."""
        if self.show == "overview":
            return "program overview"
        if self.show == C and not self.placed:
            return f"program as C{f' of {self.function}' if self.function else ''}"
        if self.show == C:
            return f"program as C at {f'{self.section} ' if self.section else ''}{self.offset:X}"
        return f"program {self.show} {f'{self.section} ' if self.section else ''}{self.offset:X}"


LIBRARIES_MAX: Final = 8


_STEP: Final = re.compile(rf"{MVS_MEMBER}(?:\.{MVS_MEMBER})?")


@dataclass(frozen=True, slots=True)
class SiteFacts:
    """What the agent adds of the site map for the one `system` that is read, never the model: system symbols, procedure libraries and
    libraries of the link list in search order, and by load library those that hold the sources of its programs."""

    system: str = ""
    symbols: Mapping[str, str] = field(default_factory=dict)
    procedures: tuple[str, ...] = ()
    link: tuple[str, ...] = ()
    sources: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class MapAsked:
    """The call map of one program: `libraries` are searched in this order for the programs that it calls. With `job`, the member
    that holds JCL, the map of one of its steps instead; without `step` which steps it has."""

    library: str = ""
    member: str = ""
    libraries: tuple[str, ...] = ()
    job: str = ""
    step: str = ""
    site: SiteFacts = SiteFacts()


def _site(given: Any) -> SiteFacts | None:
    if not isinstance(given, dict) or not set(given) <= {"system", "symbols", "procedures", "link", "sources"}:
        return None
    system, symbols, sources = given.get("system", ""), given.get("symbols", {}), given.get("sources", {})
    lists = [given.get("procedures", []), given.get("link", []), *(sources.values() if isinstance(sources, dict) else [None])]
    if not isinstance(system, str) or not isinstance(symbols, dict) or not all(isinstance(one, list) and all(isinstance(name, str) for name in one) for one in lists):
        return None
    return SiteFacts(system, {str(name): str(text) for name, text in symbols.items()}, tuple(lists[0]), tuple(lists[1]),
                     {library: tuple(names) for library, names in sources.items()})


def map_asked(args: Mapping[str, Any]) -> MapAsked | None:
    """The call map that these arguments ask for; None when they ask for none. The program's own library is searched
    first unless the list names it at another place."""
    if "job" in args:
        job, step, site = args["job"], args.get("step", ""), _site(args.get("site", {}))
        if (not set(args) <= {"job", "step", "site"} or not isinstance(job, str) or not isinstance(step, str) or site is None
                or step and not _STEP.fullmatch(step)):
            return None
        return MapAsked(job=job, step=step, site=site)
    library, member, more = args.get("library"), args.get("member"), args.get("libraries", [])
    if (not set(args) <= {"library", "member", "libraries"} or not isinstance(library, str) or not isinstance(member, str) or not isinstance(more, list)
            or not all(isinstance(one, str) for one in more) or not 0 <= len(more) <= LIBRARIES_MAX or len(set(more)) != len(more)):
        return None
    return MapAsked(library, member, tuple(more) if library in more else (library, *more))


def wait_s(args: Mapping[str, Any]) -> float:
    """What the agent and the connector add to the time of a request for C, which the decompiler works on."""
    return C_WAIT_S if args.get("show") == C else 0.0


def asked(args: Mapping[str, Any], c: bool = False) -> Asked | None:
    """The request that these arguments make beside the member they name; None when they make none. `c`: C may be asked for."""
    whole = complete.wanted(args.get(complete.ARGUMENT, ""))
    if whole and whole.kind and set(args) <= NAMES | {"function"}:  # the place says all of it, whatever else a model repeats
        if whole.kind in (complete.PROGRAM, complete.SECTION):
            return Asked(complete=whole)
        one = whole.kind == complete.C_ONE
        return Asked(C, offset=whole.unit if one else 0, placed=one, complete=whole) if c and (one or whole.kind == complete.C_ALL) else None
    if (not set(args) <= (NAMES | {"function"} if c else NAMES) or whole is None or whole and args.get("show") == "place"
            or not all(isinstance(value, str) for name, value in args.items() if name != complete.ARGUMENT)):
        return None
    function = args.get("function", "")
    if function and (args.get("show") != C or args.get("section") or args.get("offset") or not _FUNCTION.fullmatch(function)):
        return None
    show, section, offset = args.get("show", "overview"), args.get("section", ""), args.get("offset", "")
    there = re.sub(r"\s", "", args.get("bytes_at_psw", ""))
    if (show not in ((*SHOWS, C) if c else SHOWS) or (section and (show == "overview" or not _SECTION.fullmatch(section)))
            or (offset and (show == "overview" or not _OFFSET.fullmatch(offset))) or (show == "place" and not offset)
            or (there and (show != "place" or not _BYTES.fullmatch(there)))):
        return None
    return Asked(show, section, int(offset or "0", 16), there.upper(), function, show == C and bool(section or offset), whole or None)
