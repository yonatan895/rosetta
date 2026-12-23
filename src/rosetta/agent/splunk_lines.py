# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Which site templates a turn's planning prompts show in full (ADR-0017 S13, proposed amendment of
2026-12-23), when the deployment offers more than `splunk_tool.SITE_FULL_LINES` of them.

Up to that number every template is shown in full, as before. Above it the best matching ones are,
and every other keeps one short line, so none is hidden and the model may call any of them. A step
whose prompt does not hold that is shown less of each before one is left out (`SiteLines.forms`,
chosen by `tool_lines.ToolLines`). The choice is a count of shared words: no model, no search, the
same for the same turn. A call that does not hold a short-listed template's parameters brings its
full line back once, with no search."""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from rosetta.agent.splunk_tool import (
    SITE_FULL_LINES,
    SITE_LEAST_FULL_LINES,
    TOOL,
    SiteOffer,
    SmfOffer,
    SplunkOffer,
    tool_line,
)

if TYPE_CHECKING:
    from rosetta.agent.answer_tools import Observation

# PROPOSED BYTES, PENDING THE MAINTAINER: heads the templates a call named by their short line.
RETURNED_HEADING: Final = (
    "Site templates you named by their short line, now in full. Nothing was searched for them; ask "
    "again with exactly these parameters if one is still needed:"
)
_WORD_RE: Final = re.compile(r"[a-z0-9#$@]+")
_COLUMN_RE: Final = re.compile(r'"([A-Za-z][A-Za-z0-9_. ]{0,63})":')
# Words of a question or a description that say nothing of its subject.
_COMMON: Final = frozenset({
    "a", "an", "and", "any", "are", "as", "at", "be", "been", "by", "can", "did", "do", "does", "for", "from",
    "give", "had", "has", "have", "how", "i", "if", "in", "into", "is", "it", "its", "last", "list", "many", "me",
    "my", "no", "not", "of", "on", "one", "or", "our", "out", "per", "row", "show", "so", "than", "that", "the",
    "their", "them", "then", "there", "these", "this", "those", "time", "to", "up", "us", "was", "we", "were",
    "what", "when", "where", "which", "who", "why", "will", "with", "you", "your",
})
# What a shared word counts for: in the question against in the turn's last read, and in a
# template's own name, parameters or values against in its prose.
_ASKED, _READ = 3, 1
_NAMING, _PROSE = 2, 1


def _words(text: str) -> set[str]:
    """The words of `text`, lower case, a plural counted as its singular. Only the Latin letters,
    digits and national characters of names: of a Hebrew question, the names it gives."""
    found = (w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w
             for w in _WORD_RE.findall(text.lower()))
    return {word for word in found if word not in _COMMON}


@dataclass(frozen=True)
class Form:
    """One way a planning prompt can hold the templates `offers`: whole those named in `full`, every
    other site template short, by name alone with `names_only`."""

    offers: tuple[SplunkOffer, ...]
    full: frozenset[str]
    names_only: bool = False

    def line(self) -> str:
        return tool_line(self.offers, self.full, self.names_only)


def _searched_with(observations: Sequence[Observation]) -> set[str]:
    """The first word of every target read: of a Splunk search, its template."""
    return {obs.target.partition(" ")[0] for obs in observations}


class SiteLines:
    """One turn's choice of the site templates shown in full, and the ones a call brought back."""

    def __init__(self, offers: Sequence[SplunkOffer]) -> None:
        self._sites = [offer for offer in offers if isinstance(offer, SiteOffer)]
        self._smf = [offer for offer in offers if isinstance(offer, SmfOffer)]
        self._words: dict[str, dict[str, int]] = {}
        for site in self._sites:
            naming = _words(" ".join([site.name, *(f"{p.name} {' '.join(p.values)}" for p in site.params)])
                            .replace("_", " "))
            prose = _words(" ".join([site.description, *(p.description for p in site.params)]))
            self._words[site.name] = {**dict.fromkeys(prose, _PROSE), **dict.fromkeys(naming, _NAMING)}
        # A word that few templates hold tells them apart; one that all hold tells nothing.
        holding = Counter(word for held in self._words.values() for word in held)
        self._rare = {word: round(1000 * math.log(len(self._sites) / count)) for word, count in holding.items()}
        self._forms: list[Form] = []
        self._full: frozenset[str] = frozenset()
        self._returned: list[SiteOffer] = []
        self._shortest, self._steps = 0, 0

    def forms(self, searched: Sequence[str], observations: Sequence[Observation]) -> list[Form]:
        """Every form the next planning prompt can hold, longest first. The usual one: whole lines for
        SITE_FULL_LINES templates, short ones for the others. Then fewer whole lines, down to
        SITE_LEAST_FULL_LINES; then the others by name alone, with fewer whole lines still, down to
        none; then without the last of the operator's order, one after another. A template brought
        back stands whole in `section`: in a shorter form it takes the place of a whole line here."""
        ranked = self._ranked(searched, observations)
        back = len(self._sites) - len(ranked)

        def whole(most: int) -> frozenset[str]:
            return frozenset(ranked[:max(0, most)])

        offers: tuple[SplunkOffer, ...] = (*self._smf, *self._sites)
        count = len(self._sites)
        most = min(count, SITE_FULL_LINES)
        fewest = min(most, SITE_LEAST_FULL_LINES)
        self._forms = [
            Form(offers, whole(SITE_FULL_LINES)),
            *(Form(offers, whole(n - back)) for n in range(most - 1, fewest - 1, -1)),
            *(Form(offers, whole(n - back), names_only=True) for n in range(min(count - 1, fewest), -1, -1)),
            *(Form((*self._smf, *self._sites[:kept]), frozenset(), names_only=True)
              for kept in range(count - 1, 0 if not self._smf else -1, -1)),
        ]
        return self._forms

    def _ranked(self, searched: Sequence[str], observations: Sequence[Observation]) -> list[str]:
        """The templates' names but those brought back and not searched since, the one to show whole
        first in front: the templates this turn searched with, then those that share the most telling
        words with the question and with the last read's name and columns; of equals, the one the
        site's operator put first."""
        asked = set().union(*(_words(text) for text in searched))
        last = observations[-1] if observations else None
        read = _words(" ".join([last.target, *_COLUMN_RE.findall(last.body)])) if last is not None else set()
        used = _searched_with(observations)

        def score(site: SiteOffer) -> int:
            return sum(self._rare[word] * place * (_ASKED * (word in asked) + _READ * (word in read))
                       for word, place in self._words[site.name].items())

        waiting = self._waiting(used)
        left = [site for site in self._sites if site not in waiting]
        return [site.name for site in sorted(left, key=lambda site: (site.name not in used, -score(site)))]

    def sent(self, form: int | None) -> None:
        """Note which of the last `forms` the step's prompt holds, None for none of them."""
        self._full = frozenset() if form is None else self._forms[form].full
        self._steps += form != 0
        self._shortest = max(self._shortest, len(self._forms) if form is None else form)

    def shortened(self) -> dict[str, object] | None:
        """What to log of a turn in which a prompt did not hold the usual form: in how many steps, and
        the shortest form of them in counts. None of any other turn."""
        if not self._steps:
            return None
        held = self._forms[self._shortest] if self._shortest < len(self._forms) else Form((), frozenset())
        listed = sum(isinstance(offer, SiteOffer) for offer in held.offers)
        return {"steps": self._steps, "whole": len(held.full), "short": listed - len(held.full),
                "names_only": held.names_only, "left_out": len(self._sites) - listed}

    def brings_back(self, args: Mapping[str, Any] | None) -> bool:
        """Whether a refused call named a template by its short line: its full line is then in the
        prompts after it (`section`). Once per template: the next call was shown it."""
        name = (args or {}).get("template")
        site = next((one for one in self._sites if one.name == name), None)
        if site is None or site.name in self._full or site in self._returned:
            return False
        self._returned.append(site)
        return True

    def _waiting(self, used: Collection[str]) -> list[SiteOffer]:
        """The templates brought back that no search of the turn has named since: `used` are those named."""
        return [site for site in self._returned if site.name not in used]

    def section(self, observations: Sequence[Observation], offered: Collection[str]) -> str:
        """The planning prompt's section of the templates brought back and not searched since, empty
        when none is, or when this step does not offer the tool that would search them."""
        waiting = self._waiting(_searched_with(observations)) if TOOL in offered else []
        return "\n".join([RETURNED_HEADING, *(site.line() for site in waiting)]) if waiting else ""
