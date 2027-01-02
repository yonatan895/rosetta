"""The site map: what this site calls its systems and libraries, in one file the site writes
(docs/deploy.md#site-map; ADR-0017, amendment of 2026-12-23, S25 to S29).

Written like models.yaml, beside the operator file. On the bastion this file runs alone, under
`python3 -I` (Python 3.9, PyYAML), and prints the map as one line of JSON:

    python3 -I -B src/rosetta/site_map.py site-map.yaml

The agent reads that JSON from its environment through the same `load`, so there is one set of
rules. It imports nothing of the package for that reason; tests pin its grammar to zos_names.

Names stand as the site writes them, with system symbols. A period ends a symbol, so a symbol
that fills a qualifier is followed by two (`SYSA.&SYSNAME..PARMLIB`). Substrings of a symbol are
refused, not guessed. A symbol a system does not define makes the name unusable on that system.
A refusal names the place in the file, never a value."""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

MAX_BYTES = 32768
SYSTEMS_MAX, ROLES_MAX, LIBRARIES_MAX, FACTS_MAX, CONVENTIONS_MAX = 32, 40, 12, 12, 10
LINE_MAX = 160
DSN_MAX = 44

QUALIFIER = r"[A-Z#$@][A-Z0-9#$@-]{0,7}"
MEMBER = r"[A-Z#$@][A-Z0-9#$@]{0,7}"
_DSN = re.compile(rf"{QUALIFIER}(?:\.{QUALIFIER})+")
_MEMBER = re.compile(MEMBER)
_SYSTEM = re.compile(r"[A-Z0-9#$@]{1,8}")
_SYMBOL_NAME = re.compile(r"[A-Z#$@][A-Z0-9#$@_]{0,15}")
_SYMBOL_TEXT = re.compile(r"[A-Z0-9#$@.-]{1,44}")
_SYMBOL = re.compile(r"&([A-Z0-9#$@_]*)(\([-+]?[0-9]*:[-+]?[0-9]*\))?(\.?)")
_PATTERN = re.compile(r"(?=.{3,8}$)[A-Z#$@][A-Z0-9#$@]{2,}x*")
_ROLE = re.compile(r"[A-Za-z][A-Za-z0-9 _-]{0,31}")
_LINE = re.compile(r"[^<>`]+")
_WORDS = re.compile(r"[A-Z0-9#$@]+")


class Refused(ValueError):
    """A fixed text and the place in the file it is about; never a value."""


class UnknownSymbol(ValueError):
    """A name holds a symbol its system does not define."""


def resolve(text: str, symbols: Mapping[str, str]) -> str:
    """`text` with each symbol replaced by the system's text for it, once: a replaced text is not
    looked at again."""
    def value(match: re.Match[str]) -> str:
        if match.group(2) is not None or match.group(1) not in symbols:
            raise UnknownSymbol
        return symbols[match.group(1)]
    return _SYMBOL.sub(value, text)


def words(texts: Sequence[str]) -> frozenset[str]:
    return frozenset(word for text in texts for word in _WORDS.findall(text.upper()))


@dataclass(frozen=True)
class System:
    name: str
    other_names: tuple[str, ...] = ()
    symbols: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Role:
    """A kind of library: the words for it, its members' name patterns, its libraries in search
    order as (the name as written, the systems it is for; none: all), and further names a manual
    gives the kind's library."""

    name: str
    other_names: tuple[str, ...]
    purpose: str
    members: tuple[str, ...]
    libraries: tuple[tuple[str, tuple[str, ...]], ...]
    manual_names: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()  # of a kind of load library: the kinds that hold the sources of its programs

    def called(self, word: str) -> bool:
        return word.upper() in {name.upper() for name in (self.name, *self.other_names)}

    def example(self, library: str) -> bool:
        """Whether `library` is what a manual calls this kind: SYS1.<KIND>, or a `manual_names` entry."""
        first, _, last = library.partition(".")
        return library in self.manual_names or (first == "SYS1" and self.called(last))

    def holds(self, member: str) -> bool:
        """Whether a member name has one of the role's patterns (a lower-case x stands for one
        character)."""
        return any(len(member) == len(pattern) and member.startswith(pattern.rstrip("x"))
                   for pattern in self.members)

    def fits(self, texts: Sequence[str]) -> bool:
        """Whether a text names the role, by one of its words or by a member of its kind. A word
        in lower case with neither a digit nor a closing `xx` is no member name (loaded, LOADxx)."""
        spaced = [f" {' '.join(_WORDS.findall(text.upper()))} " for text in texts]
        named = [f" {' '.join(_WORDS.findall(name.upper()))} " for name in (self.name, *self.other_names)]
        return any(name in text for name in named for text in spaced) or any(
            self.holds(word.upper()) and (word.isupper() or word.endswith("xx") or re.search("[0-9]", word))
            for text in texts for word in re.findall(r"[A-Za-z0-9#$@]+", text))


@dataclass(frozen=True)
class Facts:
    """Members a site job writes command replies to: (member, what it answers)."""

    library: str
    members: tuple[tuple[str, str], ...]
    old_after_hours: int


@dataclass(frozen=True)
class SiteMap:
    systems: tuple[System, ...]
    roles: tuple[Role, ...]
    default_system: str = ""
    facts: Facts | None = None
    conventions: tuple[str, ...] = ()

    def named_systems(self, texts: Sequence[str]) -> tuple[System, ...]:
        """The systems a text names, by any of their names, in the file's order."""
        said = words(texts)
        return tuple(one for one in self.systems if said & {one.name, *one.other_names})

    def default(self) -> System | None:
        """The system meant when none is named: the stated one, or the only one."""
        if len(self.systems) == 1:
            return self.systems[0]
        return next((one for one in self.systems if one.name == self.default_system), None)

    def meant(self, said: Sequence[str]) -> tuple[tuple[System, ...], str]:
        """The systems that the user's messages are about, oldest first, and why: those the last one names,
        else those of the last before it that names any (an answer or an excerpt never decides), else the
        default. None when that message seems to name a system the map does not have, or without a default."""
        for back, text in enumerate(reversed(said)):
            if named := self.named_systems((text,)):
                return named, "earlier" if back else "named"
            if self.seems_unknown((text,)):
                return (), "unknown"
        default = self.default()
        return ((default,), "default") if default else ((), "unclear")

    def seems_unknown(self, texts: Sequence[str]) -> bool:
        """Whether a text has a word in upper case, in no dotted name, that differs from a system's
        name in one character only: most likely a system the file does not have. The default would
        then be the wrong system."""
        known = {name for one in self.systems for name in (one.name, *one.other_names)}
        said = {word for text in texts
                for word in re.findall(r"(?<![A-Za-z0-9#$@.&(])[A-Z0-9#$@]{3,8}(?![A-Za-z0-9#$@(]|\.[A-Z0-9#$@])", text)}
        return any(word != "SYS1" and len(word) == len(name) and sum(word[i] != name[i] for i in range(len(name))) == 1
                   for word in said - known for name in known)

    def libraries(self, role: Role, system: System) -> tuple[str, ...]:
        """The role's exact library names on one system, in search order; one that cannot be
        resolved there is left out (`problems` states it)."""
        found: list[str] = []
        for name, only in role.libraries:
            exact = "" if only and system.name not in only else _exact(name, system)
            if exact and exact not in found:
                found.append(exact)
        return tuple(found)

    def leaves_out(self, system: System) -> bool:
        """Whether a library of this system is in none of its `libraries`, because its name cannot be resolved there."""
        return any(True for role in self.roles for _ in _unusable(role, system))

    def facts_names(self, system: System) -> tuple[tuple[str, str], ...]:
        """(exact member name, what it answers) of the system's facts."""
        library = _exact(self.facts.library, system) if self.facts else ""
        return tuple((f"{library}({member})", what)
                     for member, what in (self.facts.members if self.facts else ())) if library else ()

    def role_of(self, library: str) -> Role | None:
        """The role a data set name belongs to: a library of the map, else a manual's name for it or
        its last qualifier."""
        for role in self.roles:
            if any(library in self.libraries(role, system) for system in self.systems):
                return role
        last = library.rpartition(".")[2]
        return next((role for role in self.roles if role.called(last) or role.example(library)), None)

    def problems(self) -> Iterator[str]:
        """What is unusable where, for the operator: a place in the file and a system."""
        for system in self.systems:
            for role in self.roles:
                for index, problem in _unusable(role, system):
                    yield f"roles.{role.name}.libraries entry {index} on {system.name}: {problem}"
            problem = _problem(self.facts.library, system) if self.facts else ""
            if problem:
                yield f"facts.library on {system.name}: {problem}"


def _problem(name: str, system: System) -> str:
    try:
        exact = resolve(name, system.symbols)
    except UnknownSymbol:
        return "it holds a symbol this system does not define"
    if len(exact) > DSN_MAX or _DSN.fullmatch(exact) is None:
        return "with its symbols filled in it is no data set name"
    return ""


def _unusable(role: Role, system: System) -> Iterator[tuple[int, str]]:
    """The role's entries for this system that cannot be used there, by number, and why."""
    for index, (name, only) in enumerate(role.libraries, start=1):
        if (not only or system.name in only) and (problem := _problem(name, system)):
            yield index, problem


def _exact(name: str, system: System) -> str:
    return "" if _problem(name, system) else resolve(name, system.symbols)


# ---- reading the file ---------------------------------------------------------------------

def _mapping(value: Any, where: str, known: Sequence[str] = (), needed: Sequence[str] = ()) -> dict[str, Any]:
    if not isinstance(value, dict) or not value:
        raise Refused(f"{where} must be a mapping with at least one entry")
    if known and not set(value) <= set(known):
        raise Refused(f"{where} takes only: {', '.join(known)}")
    for name in needed:
        if name not in value:
            raise Refused(f"{where} must have {name}")
    return value


def _list(value: Any, where: str, most: int) -> list[Any]:
    if not isinstance(value, list) or not 0 < len(value) <= most:
        raise Refused(f"{where} must be a list of 1 to {most} entries")
    return value


def _text(value: Any, where: str, rule: re.Pattern[str], says: str) -> str:
    if not isinstance(value, str) or len(value) > LINE_MAX or not value.isprintable() or rule.fullmatch(value) is None:
        raise Refused(f"{where} must be {says}")
    return value


def _line(value: Any, where: str) -> str:
    return _text(value, where, _LINE, f"one line of 1 to {LINE_MAX} characters without < > or a backquote")


def _library(value: Any, where: str) -> str:
    says = "a library name in upper case, without a member or a wildcard"
    name = _text(value, where, re.compile(r"[A-Z0-9#$@&_.:()+-]+"), says)
    for match in _SYMBOL.finditer(name):
        if match.group(2) is not None:
            raise Refused(f"{where} takes a substring of a symbol, which the map does not support: define a "
                          "symbol of its own for that text under the system")
        if _SYMBOL_NAME.fullmatch(match.group(1)) is None:
            raise Refused(f"{where} holds & without a symbol name")
    if "(" in name or ":" in name:
        raise Refused(f"{where} must be {says}")
    return name


def _system_list(value: Any, where: str, systems: Sequence[System]) -> tuple[str, ...]:
    found = tuple(_list(value, where, SYSTEMS_MAX))
    if not set(map(str, found)) <= {one.name for one in systems}:
        raise Refused(f"{where} names a system the file does not have")
    return found


def _systems(value: Any) -> tuple[System, ...]:
    says = "a system name of 1 to 8 characters in upper case"
    if len(_mapping(value, "systems")) > SYSTEMS_MAX:
        raise Refused(f"systems may hold at most {SYSTEMS_MAX}")
    systems: list[System] = []
    taken: set[str] = set()
    for name, given in value.items():
        _text(name, "each key of systems", _SYSTEM, says)
        where = f"systems.{name}"
        body = _mapping(given, where, ("other_names", "symbols")) if given else {}
        others = tuple(_text(one, f"{where}.other_names", _SYSTEM, says)
                       for one in _list(body.get("other_names", [name]), f"{where}.other_names", 8))
        if {name, *others} & taken:
            raise Refused(f"{where} has a name another system has")
        taken |= {name, *others}
        symbols = _mapping(body["symbols"], f"{where}.symbols") if "symbols" in body else {}
        for symbol, text in symbols.items():
            _text(symbol, f"each key of {where}.symbols", _SYMBOL_NAME, "a symbol name without & and period")
            _text(text, f"{where}.symbols.{symbol}", _SYMBOL_TEXT, "1 to 44 characters a data set name may hold")
        systems.append(System(name, tuple(one for one in others if one != name), symbols))
    return tuple(systems)


def _roles(value: Any, systems: Sequence[System]) -> tuple[Role, ...]:
    says = "1 to 32 letters, digits, blanks, - or _, starting with a letter"
    if len(_mapping(value, "roles")) > ROLES_MAX:
        raise Refused(f"roles may hold at most {ROLES_MAX}")
    roles: list[Role] = []
    taken: set[str] = set()
    for name, given in value.items():
        _text(name, "each key of roles", _ROLE, says)
        where = f"roles.{name}"
        body = _mapping(given, where, ("other_names", "purpose", "members", "libraries", "manual_names", "sources"), ("libraries",))
        others = tuple(_text(one, f"{where}.other_names", _ROLE, says) for one in (
            _list(body["other_names"], f"{where}.other_names", 8) if "other_names" in body else ()))
        called = {one.upper() for one in (name, *others)}
        if called & taken:
            raise Refused(f"{where} has a name another role has")
        taken |= called
        libraries: list[tuple[str, tuple[str, ...]]] = []
        for index, entry in enumerate(_list(body["libraries"], f"{where}.libraries", LIBRARIES_MAX), start=1):
            place = f"{where}.libraries entry {index}"
            only: tuple[str, ...] = ()
            if isinstance(entry, dict):
                _mapping(entry, place, ("name", "systems"), ("name", "systems"))
                only = _system_list(entry["systems"], f"{place}.systems", systems)
                entry = entry["name"]
            libraries.append((_library(entry, place), only))
        members = tuple(_text(one, f"{where}.members", _PATTERN,
                              "a member name of 3 to 8 characters, from the fourth on x for any character") for one in (
            _list(body["members"], f"{where}.members", 60) if "members" in body else ()))
        manuals = tuple(_text(one, f"{where}.manual_names", _DSN, "a library name in upper case, without a symbol") for one in (
            _list(body["manual_names"], f"{where}.manual_names", LIBRARIES_MAX) if "manual_names" in body else ()))
        purpose = _line(body["purpose"], f"{where}.purpose") if "purpose" in body else ""
        sources = tuple(_list(body["sources"], f"{where}.sources", 8)) if "sources" in body else ()
        if not set(map(str, sources)) <= set(value):
            raise Refused(f"{where}.sources names a role the file does not have")
        roles.append(Role(name, others, purpose, members, tuple(libraries), manuals, sources))
    return tuple(roles)


def _facts(value: Any) -> Facts:
    body = _mapping(value, "facts", ("library", "members", "old_after_hours"), ("library", "members"))
    if len(_mapping(body["members"], "facts.members")) > FACTS_MAX:
        raise Refused(f"facts.members may hold at most {FACTS_MAX}")
    members = tuple((_text(member, "each key of facts.members", _MEMBER, "a member name"),
                     _line(what, f"facts.members.{member}")) for member, what in body["members"].items())
    hours = _text(body.get("old_after_hours", "36"), "facts.old_after_hours", re.compile("[1-9][0-9]{0,3}"),
                  "a whole number of hours from 1 to 9999")
    return Facts(_library(body["library"], "facts.library"), members, int(hours))


def load(data: Any) -> SiteMap:
    """The map from its plain data (text, lists and mappings), or `Refused`."""
    top = _mapping(data, "the file", ("systems", "default_system", "roles", "facts", "conventions"),
                   ("systems", "roles"))
    systems = _systems(top["systems"])
    default = top.get("default_system", "")
    if default and str(default) not in {one.name for one in systems}:
        raise Refused("default_system names a system the file does not have")
    return SiteMap(
        systems, _roles(top["roles"], systems), default, _facts(top["facts"]) if "facts" in top else None,
        tuple(_line(one, "conventions") for one in (
            _list(top["conventions"], "conventions", CONVENTIONS_MAX) if "conventions" in top else ())))


def load_json(text: str) -> SiteMap:
    """The map as `main` prints it and the agent's environment holds it."""
    return load(json.loads(text))


def read_yaml(text: str) -> Any:
    """The file's one document as plain data, every value as the text written. No anchor, alias,
    tag or repeated key."""
    import yaml

    try:
        for event in yaml.parse(text, Loader=yaml.BaseLoader):
            if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None) is not None:
                raise Refused(f"line {event.start_mark.line + 1}: put a name that starts with & or * in quotes")
            if getattr(event, "tag", None) is not None:
                raise Refused(f"line {event.start_mark.line + 1}: a YAML tag, which this file does not take")
        root = yaml.compose(text, Loader=yaml.BaseLoader)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        raise Refused(f"line {mark.line + 1 if mark else 1}: not valid YAML") from None

    def plain(node: Any) -> Any:
        if isinstance(node, yaml.SequenceNode):
            return [plain(item) for item in node.value]
        if not isinstance(node, yaml.MappingNode):
            return node.value
        found: dict[str, Any] = {}
        for key, value in node.value:
            if not isinstance(key, yaml.ScalarNode) or key.value in found:
                raise Refused(f"line {key.start_mark.line + 1}: a key that is no plain text, or is written twice")
            found[key.value] = plain(value)
        return found

    return plain(root) if root is not None else None


def print_json(path: str, key: str, load: Callable[[Any], Any]) -> tuple[int, Any]:
    """Print the file that the operator key `key` names as one line of JSON, once `load` took it. An exit code, and what `load` made."""
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise Refused(f"larger than {MAX_BYTES} bytes")
        data = read_yaml(raw.decode("utf-8"))
        found = load(data)
    except (OSError, UnicodeDecodeError):
        print(f"FAIL: {key}: not a readable UTF-8 file beside the operator file", file=sys.stderr)
        return 1, None
    except RecursionError:
        print(f"FAIL: {key}: nested too deeply", file=sys.stderr)
        return 1, None
    except ImportError:
        print(f"FAIL: {key} needs PyYAML (the yaml module) installed for this host's python3", file=sys.stderr)
        return 1, None
    except Refused as exc:
        print(f"FAIL: {key}: {exc}", file=sys.stderr)
        return 1, None
    print(json.dumps(data, separators=(",", ":"), ensure_ascii=True))
    return 0, found


def main(argv: Sequence[str]) -> int:
    """Print the map of the named file as one line of JSON, and on stderr what is unusable."""
    code, found = print_json(argv[0], "SITE_MAP_FILE", load)
    for problem in found.problems() if found else ():
        print(f"WARN: SITE_MAP_FILE: {problem}, so it is not used there", file=sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
