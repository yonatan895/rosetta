# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""A call map as a chart (ADR-0033, decision 8): boxes and arrows from what the map found, in the language of Mermaid, which Open WebUI draws. A map fills
a `Sketch`; `drawn` alone chooses what fits and says whether that is all. Nothing that a program or JCL holds is written but by `written`, and
the agent takes no line that is not of the forms here."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Final, Self

ARGUMENT: Final = "chart"  # of a connector's answer
BOXES_MAX: Final = 25  # with more the letters are too small to read
ARROWS_MAX: Final = 400  # Mermaid draws nothing at more than 500
CHARS_MAX: Final = 40_000  # of the chart, and of its head; Mermaid takes 50,000
NAME_MAX: Final = 44  # of a data set
TITLE_MAX: Final = 120
WHY_MAX: Final = 60  # of one line of the frame
NAMES_MAX: Final = 12  # behind one reason
POINTS_MAX: Final = 20
LACKS: Final = "not complete"

HEAD: Final = (
    "Rosetta drew this from the call map; no model did. A solid arrow is a call that is certain. A dashed one with ? is not: the name was found, not that this program is "
    "meant, and a call by a field can lead elsewhere too. Red: a program that was not found, was not read, or whose name is not known. It shows what stands there now, not what ran. Not drawn are "
    "calls inside a program, data sets, SQL, and what is needed of the run-time library, CICS or DB2 without a call that was seen.")
INCOMPLETE: Final = "NOT COMPLETE"
RED: Final = "{count} called programs not found, not read or not known"
RED_MORE: Final = "{said}, so what they call is not here"
POINTS: Final = "{count} points not known, listed above the chart"
CUT: Final = "the call map is cut or in doubt"
NOT_SAID: Final = "the call map does not say that it is whole"
ROOM: Final = "{left} of {all} boxes not drawn, for lack of room"
ROOM_MORE: Final = "{said}: {names}"
ASK: Final = "Ask for the call map of a program that calls more, such as {program}, to see the rest of it"
ARROWS: Final = "{left} of {all} arrows not drawn, for lack of room"
MORE: Final = "calls {count} more, not drawn"
# In a box, below the name.
NOT_FOUND, NOT_READ, NOT_SOUGHT, NO_NAME, NOT_FOLLOWED = "not found", "not read", "not searched for", "name not known", "not followed"
IN_PART: Final = "looked through in part"

type Key = tuple[str | int, ...]

# --- the one way of a name into a chart. None of these characters, nor any row of them, is markup, a link, a comment or the end of a label to Mermaid.
DOTS: Final = chr(0x2026)
NO_SIGN: Final = chr(0xFFFD)
# With the letters of Hebrew. Behind & stands a blank always, else a browser can read what follows with it as another character: &LT is one.
_SIGN: Final = f"(?:[A-Za-z0-9{chr(0x5D0)}-{chr(0x5EA)}{re.escape(f" !#$%'()*+,-./:=?@_{DOTS}{NO_SIGN}")}]|& )"


def _few(names: Sequence[str]) -> str:
    return ", ".join(names[:NAMES_MAX]) + (f" and {len(names) - NAMES_MAX} more" if len(names) > NAMES_MAX else "")


def written(name: str, most: int = NAME_MAX) -> str:
    """A name as the chart holds it. For a character outside the list stands the sign for one that cannot be shown. A longer one is cut and ends with three dots."""
    name = " ".join(name.split()) or "(no name)"
    name = name if len(name) <= most else name[:most - 1] + DOTS
    return re.sub(f"(?!{_SIGN}).", NO_SIGN, name.replace("&", "& "), flags=re.DOTALL)


_LABEL: Final = f"{_SIGN}+(?:<br/>{_SIGN}+)*"
_BEGIN: Final = ("flowchart LR", "flowchart TD")
_FRAME: Final = 'subgraph nc["NOT COMPLETE"]'
_WHY: Final = 'why["{}"]:::why'
_GROUP: Final = 'subgraph g{}["{}"]'
_BOXES: Final[Mapping[str, str]] = {"start": 'n{}[["{}"]]:::start', "program": 'n{}["{}"]', "gone": 'n{}(["{}"]):::gone'}
_SOLID, _SOLID_SAYS, _DASHED = "n{} --> n{}", 'n{} -->|"{}"| n{}', 'n{} -.->|"{}"| n{}'
_INSIDE: Final = ("direction LR", "direction TD")  # each with the begin of its place
_END: Final = "end"
_STYLE: Final = ("classDef start stroke-width:3px", "classDef gone stroke:#d33,stroke-width:3px", "classDef why stroke-dasharray:4 3")
_FRAME_STYLE: Final = "style nc fill:none,stroke:#d33,stroke-width:3px,stroke-dasharray:10 5"


def _form(line: str) -> str:
    """The pattern of a line: what is in quotes is a label, all else a number."""
    return re.escape(line).replace(re.escape('"{}"'), f'"{_LABEL}"').replace(re.escape("{}"), "[0-9]{1,3}")


_LINE: Final = re.compile("|".join(map(_form, (_FRAME, _WHY, _GROUP, *_BOXES.values(), _SOLID, _SOLID_SAYS, _DASHED, *_INSIDE, _END, *_STYLE, _FRAME_STYLE))))


# --- what is sent

@dataclass(frozen=True, slots=True)
class Chart:
    """`head`: how to read it, and what is missing. `text`: the chart. `lacks`: "" for one that shows all that its head says it shows, else `LACKS`."""

    title: str
    head: str
    text: str
    lacks: str

    def facts(self) -> dict[str, str]:
        return asdict(self)

    @classmethod
    def of(cls, given: object) -> Self | None:
        """What a connector sent; None for anything that is not in this form, or whose frame and word do not agree."""
        if not isinstance(given, Mapping) or set(given) != {"title", "head", "text", "lacks"} or not all(isinstance(one, str) for one in given.values()):
            return None
        made = cls(**given)
        begin, *lines = made.text.split("\n")
        framed = _FRAME_STYLE in lines and lines[0] == _FRAME
        ours = max(map(len, given.values())) <= CHARS_MAX and begin in _BEGIN and all(_LINE.fullmatch(line) for line in lines)
        return made if ours and made.lacks == (LACKS if framed else "") else None


# --- what a map found

@dataclass(frozen=True, slots=True)
class Box:
    names: tuple[str, ...]
    kind: str
    library: str


@dataclass(slots=True)
class _Arrow:
    sure: bool
    says: dict[str, None]


@dataclass(slots=True)
class Sketch:
    """`open`: what the map does not know, by the reason, with the names it holds for. `whole`: what the map says of itself; None, where it says nothing, counts as
    not whole. `certain`: no doubt lies on where it begins, which would be one on every arrow."""

    start: Key
    boxes: dict[Key, Box] = field(default_factory=dict)
    arrows: dict[tuple[Key, Key], _Arrow] = field(default_factory=dict)
    open: dict[str, list[str]] = field(default_factory=dict)
    whole: bool | None = None
    certain: bool = True

    def box(self, key: Key, *names: str, kind: str = "program", library: str = "") -> Key:
        self.boxes.setdefault(key, Box(names, kind, library))
        return key

    def arrow(self, start: Key, end: Key, says: str, sure: bool) -> None:
        """One arrow for all calls between two boxes. If one of them is certain, it says nothing of the others."""
        held = self.arrows.get((start, end))
        if held is None or sure and not held.sure:
            held = self.arrows[start, end] = _Arrow(sure, {})
        if says and sure == held.sure:
            held.says[says] = None

    def left(self, why: str, *names: str) -> None:
        held = self.open.setdefault(why, [])
        held += [name for name in dict.fromkeys(names) if name not in held]

    def left_of(self, why: str, names: Sequence[str]) -> None:
        if names:
            self.left(why, *names)

    def levels(self) -> list[list[Key]]:
        """The boxes by the number of calls that lead to them from the start."""
        leads: dict[Key, list[Key]] = {}
        for start, end in self.arrows:
            leads.setdefault(start, []).append(end)
        seen, levels = {self.start}, [[self.start]]
        while levels[-1]:
            new = dict.fromkeys(end for one in levels[-1] for end in leads.get(one, ()) if end not in seen)
            seen |= new.keys()
            levels.append([*new])
        return levels[:-1]


def _fits(sketch: Sketch) -> list[Key]:
    """The deepest level that has room with all before it; of a first one that has not, as many as have."""
    shown: list[Key] = []
    for number, level in enumerate(sketch.levels()):
        if len(shown) + len(level) > BOXES_MAX:
            return shown + level[:BOXES_MAX - len(shown)] if number == 1 else shown
        shown += level
    return shown


def drawn(sketch: Sketch, title: str, screen: Callable[[str], str]) -> Chart | None:
    """The chart; None where no call was found. This is the one place that calls a chart complete. `screen`: hides secrets, before anything is written."""
    shown = _fits(sketch)
    ids = {key: number for number, key in enumerate(shown)}
    there = [pair for pair in sketch.arrows if pair[0] in ids and pair[1] in ids]
    arrows = there[:ARROWS_MAX]
    if not arrows:
        return None

    def label(*names: str, most: int = NAME_MAX) -> str:
        return "<br/>".join(written(screen(name), most) for name in names)

    red = sum(box.kind == "gone" for box in sketch.boxes.values())
    def full(box: Box) -> str:
        return f"{box.library}({box.names[0]})" if box.library else box.names[0]

    more = Counter(start for start, end in sketch.arrows if start in ids and end not in ids)
    unseen = [key for key in sketch.boxes if key not in ids]
    short: list[str] = []
    said: list[str] = []
    if red:
        short.append(RED.format(count=red))
        said.append(RED_MORE.format(said=short[-1]))
    if sketch.open:
        short.append(POINTS.format(count=sum(max(1, len(names)) for names in sketch.open.values())))
        points = [why + (f": {_few(names)}" if names else "") for why, names in sketch.open.items()]
        said += [*points[:POINTS_MAX], *([f"and {len(points) - POINTS_MAX} more reasons"] if len(points) > POINTS_MAX else [])]
    if sketch.whole is not True:
        short.append(NOT_SAID if sketch.whole is None else CUT)
        said.append(short[-1])
    if unseen:
        short.append(ROOM.format(left=len(unseen), all=len(sketch.boxes)))
        said.append(ROOM_MORE.format(said=short[-1], names=_few([full(sketch.boxes[key]) for key in unseen])))
        if goes_on := [box for key in (*more, *unseen) if (box := sketch.boxes[key]).kind == "program"]:
            said.append(ASK.format(program=full(goes_on[0])))
    if len(there) > len(arrows):
        short.append(ARROWS.format(left=len(there) - len(arrows), all=len(there)))
        said.append(short[-1])

    # A browser makes a chart as small as its place is narrow, and the letters with it: one with more levels than its widest one has boxes goes down the page.
    held = [count for level in sketch.levels() if (count := sum(key in ids for key in level))]
    down = len(held) > max(held)
    out = [_BEGIN[down], *([_FRAME, _INSIDE[down], _WHY.format(label(f"{INCOMPLETE}:", *short, most=WHY_MAX))] if short else [])]
    libraries: dict[str, list[Key]] = {}
    for key in shown:
        libraries.setdefault(sketch.boxes[key].library, []).append(key)
    for number, (library, keys) in enumerate(libraries.items()):
        lines = []
        for key in keys:
            box = sketch.boxes[key]
            lines.append(_BOXES[box.kind].format(ids[key], label(*box.names, *([MORE.format(count=more[key])] if more[key] else []))))
        out += [_GROUP.format(number, label(library)), _INSIDE[down], *lines, _END] if library else lines
    for start, end in arrows:
        one = sketch.arrows[start, end]
        says = ", ".join(one.says)
        if not (one.sure and sketch.certain):
            out.append(_DASHED.format(ids[start], label(f"{says} ?"), ids[end]))
        else:
            out.append(_SOLID_SAYS.format(ids[start], label(says), ids[end]) if says else _SOLID.format(ids[start], ids[end]))
    out += [*([_END] if short else []), *_STYLE, *([_FRAME_STYLE] if short else [])]
    head = "\n".join([HEAD, *([f"{INCOMPLETE}:", *(f"- {one}" for one in said)] if short else [])])
    return Chart(written(screen(title), TITLE_MAX), screen(head)[:CHARS_MAX], "\n".join(out), LACKS if short else "")
