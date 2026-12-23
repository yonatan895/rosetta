# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Which site templates a turn's planning prompts show in full (ADR-0017 S13, proposed amendment of
2026-12-23), when the deployment offers more than `splunk_tool.SITE_FULL_LINES` of them.

Up to that number every template is shown in full, as before. Above it the best matching ones are,
and every other keeps one short line, so none is hidden and the model may call any of them. The
choice is a count of shared words: no model, no search, the same for the same turn. A call that
does not hold a short-listed template's parameters brings its full line back once, with no search."""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from rosetta.agent.answer_research import _planning_prompt_bound_sync
from rosetta.agent.splunk_tool import SITE_FULL_LINES, TOOL, SiteOffer, SplunkOffer, tool_line
from rosetta.config import Settings
from rosetta.ports import ChatMessage, Tokenizer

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
# What a planning prompt holds beside the Splunk tool's lines before the first read, at the most: the
# rules, five tools and eight excerpts of dense text. Measured on a full prompt: 3,989 tokens as
# Qwen3's tokenizer counts them, 7,289 as `conservative_tokens` prices them.
REST_COUNTED, REST_PRICED = 4000, 7300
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
class Fitted:
    """The templates one served model is offered, of those the deployment offers (`given`).
    `counted` is False when the model's server did not count: the choice is then by the safe price."""

    given: Sequence[SplunkOffer]
    offers: tuple[SplunkOffer, ...]
    left_out: int = 0
    counted: bool = True


def _largest_line(offers: Sequence[SplunkOffer]) -> str:
    """The most the tool's lines can take of a planning prompt: whole, the site templates whose
    whole line adds most to their short one."""
    sites = [offer for offer in offers if isinstance(offer, SiteOffer)]
    if len(sites) <= SITE_FULL_LINES:
        return tool_line(offers)
    longest = sorted(sites, key=lambda site: len(site.short_line()) - len(site.line()))
    return tool_line(offers, {site.name for site in longest[:SITE_FULL_LINES]})


def fitting(
    offers: Sequence[SplunkOffer], settings: Settings, tokenizer: Tokenizer | None, before: Fitted | None = None
) -> Fitted:
    """The first site templates, in the operator's order, whose largest section fits a planning
    prompt of this model's window before its first read. The server is asked only when the safe
    price does not already fit; while it does not count, `before` (an earlier choice) stands.
    Never none at all: without a template the tool could not be listed. May send requests."""
    sites = [offer for offer in offers if isinstance(offer, SiteOffer)]
    smf = [offer for offer in offers if not isinstance(offer, SiteOffer)]
    room = settings.llm_max_model_len - settings.tool_research_plan_max_tokens - settings.llm_token_safety_margin

    def fits(count: int, counter: Tokenizer | None) -> tuple[bool, bool]:
        """Whether the first `count` fit, and whether the server said so."""
        section = ChatMessage(role="user", content=_largest_line([*smf, *sites[:count]]))
        taken = _planning_prompt_bound_sync([section], settings, counter, None, room - REST_PRICED)
        counted = taken is None or bool(getattr(counter, "remote_confirmed", False))
        return taken is not None and taken <= room - (REST_COUNTED if counted else REST_PRICED), counted

    if not sites or fits(len(sites), None)[0]:
        return Fitted(offers, tuple(offers))
    fit, counted = fits(len(sites), tokenizer)
    if fit:
        return Fitted(offers, tuple(offers), counted=counted)
    if not counted and before is not None:
        return before
    kept, over = 0, len(sites)
    while over - kept > 1:
        middle = (kept + over) // 2
        if fits(middle, tokenizer if counted else None)[0]:
            kept = middle
        else:
            over = middle
    kept = kept or int(not smf)
    return Fitted(offers, (*smf, *sites[:kept]), len(sites) - kept, counted)


def _searched_with(observations: Sequence[Observation]) -> set[str]:
    """The first word of every target read: of a Splunk search, its template."""
    return {obs.target.partition(" ")[0] for obs in observations}


class SiteLines:
    """One turn's choice of the site templates shown in full, and the ones a call brought back."""

    def __init__(self, offers: Sequence[SplunkOffer]) -> None:
        sites = [offer for offer in offers if isinstance(offer, SiteOffer)]
        # Empty: every template is shown in full and nothing here changes a prompt or the loop.
        self._sites = sites if len(sites) > SITE_FULL_LINES else []
        self._words: dict[str, dict[str, int]] = {}
        for site in self._sites:
            naming = _words(" ".join([site.name, *(f"{p.name} {' '.join(p.values)}" for p in site.params)])
                            .replace("_", " "))
            prose = _words(" ".join([site.description, *(p.description for p in site.params)]))
            self._words[site.name] = {**dict.fromkeys(prose, _PROSE), **dict.fromkeys(naming, _NAMING)}
        # A word that few templates hold tells them apart; one that all hold tells nothing.
        holding = Counter(word for held in self._words.values() for word in held)
        self._rare = {word: round(1000 * math.log(len(self._sites) / count)) for word, count in holding.items()}
        self._full: frozenset[str] = frozenset()
        self._returned: list[SiteOffer] = []

    def full(self, searched: Sequence[str], observations: Sequence[Observation]) -> Collection[str] | None:
        """The names shown in full by the next planning prompt, None for all: the templates this turn
        searched with, then those that share the most telling words with the question and with the
        last read's name and columns; of equals, the one the site's operator put first."""
        if not self._sites:
            return None
        asked = set().union(*(_words(text) for text in searched))
        last = observations[-1] if observations else None
        read = _words(" ".join([last.target, *_COLUMN_RE.findall(last.body)])) if last is not None else set()
        used = _searched_with(observations)

        def score(site: SiteOffer) -> int:
            return sum(self._rare[word] * place * (_ASKED * (word in asked) + _READ * (word in read))
                       for word, place in self._words[site.name].items())

        waiting = self._waiting(used)
        left = [site for site in self._sites if site not in waiting]
        ranked = sorted(left, key=lambda site: (site.name not in used, -score(site)))
        self._full = frozenset(site.name for site in ranked[:SITE_FULL_LINES])
        return self._full

    def brings_back(self, args: Mapping[str, Any] | None) -> bool:
        """Whether a refused call named a template by its short line: its full line is then in every
        later prompt of the turn (`section`). Once per template: the next call was shown it."""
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
