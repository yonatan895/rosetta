"""How full the conversation of a goal is, and what it took: the answer to /context, computed from its rows without a model (ADR-0029).

The size is what the server counted of the newest request. Nobody counts its parts, so they are estimates that together give that size.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import ROUND_DOWN, Decimal

from rosetta.goals import texts
from rosetta.goals.door import heard
from rosetta.goals.limits import Limits
from rosetta.goals.log import Row, of, since
from rosetta.goals.loop import cached_of, estimated, messages, size, tokens_of

_GO_ON, _SUMMARY, _FROM_HERE = (text.partition("{")[0] for text in (texts.GO_ON, texts.SUMMARY, texts.FROM_HERE))


def told(rows: Sequence[Row], limits: Limits, model: tuple[str, str]) -> list[str]:
    """What /context tells of a goal, to whoever may see what it read: its paragraphs."""
    found, filled = [texts.CONTEXT_MODEL.format(model=model[0], effort=texts.CONTEXT_EFFORT.format(effort=model[1]) if model[1] else "")], list[str]()
    if of(rows, "start"):
        sent, counted = _newest_request(rows)
        now = counted or round(int(size(sent)) + _tools(rows), -2)
        found += [(texts.CONTEXT_SIZE if counted else texts.CONTEXT_ABOUT).format(now=f"{now:,}", window=f"{limits.window:,}", share=now * 100 // limits.window),
                  texts.CONTEXT_COMPACTS.format(at=f"{limits.conversation // 1000 * 1000:,}", n=(n := len(of(rows, "start")) - 1), times="time" if n == 1 else "times")]
        if parts := _parts(sent, now, _tools(rows)):
            filled = ["\n".join([texts.CONTEXT_PARTS, *(texts.CONTEXT_ONE_PART.format(name=texts.CONTEXT_PART[name], tokens=f"{tokens:,}") for name, tokens in parts.items())])]
    else:
        found.append(texts.CONTEXT_NONE)
    return ["  \n".join(found), *filled, _took(rows, limits)]


def _newest_request(rows: Sequence[Row]) -> tuple[Sequence[Row], int]:
    """The rows of the newest request of this conversation that was answered, with the tokens that the server counted; all rows and 0 where there is
    none since the last compaction, or the server counts nothing. The second writer and a summary have no reply behind their count."""
    begun = max(n for n, row in enumerate(rows) if row.kind == "start")
    for n in range(len(rows) - 2, begun, -1):
        if rows[n].kind == "used" and rows[n + 1].kind == "message" and rows[n + 1].body["role"] == "assistant":
            return (rows[:n + 1], rows[n].body["in"]) if rows[n].body["in"] else (rows, 0)
    return rows, 0


def _tools(rows: Sequence[Row]) -> int:
    """About the tokens of the tools, which stand in every request and in no row."""
    return next((int(one["tools"]) for one in reversed(of(rows, "used")) if "tools" in one), 0)


def _parts(rows: Sequence[Row], whole: int, tools: int) -> Mapping[str, int]:
    """About what fills a conversation of so many tokens, by the names in `texts.CONTEXT_PART`."""
    passed = heard(rows)
    reads, words = {body["call"] for body in of(rows, "read")}, [body["content"] for body in of(since(passed, "start"), "question")]
    found = dict.fromkeys(texts.CONTEXT_PART, 0.0)
    found["rules"] += tools
    for one in messages(rows):
        text = str(one["content"])
        if one["role"] == "tool":
            found["reads" if one["tool_call_id"] in reads else "steps"] += estimated(one)
        elif one["role"] == "system" or text in words or text.startswith((_GO_ON, _FROM_HERE)):
            facts, _, behind = text.partition(_SUMMARY) if text.startswith(_GO_ON) else (text, "", "")
            summary = behind.partition(_FROM_HERE)[0]
            _, _, looked = facts.partition(f"{texts.FIRST_LOOK}\n")
            looked = looked.partition(f"\n{texts.READS_LISTED}\n")[0]
            found["summary"] += estimated(summary) if summary else 0
            found["reads"] += estimated(looked) if looked else 0
            found["rules"] += estimated(text[len(summary) + len(looked):])
        else:
            found["steps"] += estimated(one)
    scale = whole / max(1.0, sum(found.values()))
    return {name: about for name, tokens in found.items() if (about := round(int(tokens * scale), -3 if tokens * scale >= 10_000 else -2))}


def _took(rows: Sequence[Row], limits: Limits) -> str:
    """What the goal took of its limit. The share of the cache is rounded down, so it is all only when it was all."""
    used = of(rows, "used")
    sent, written = sum(one["in"] for one in used), sum(one["out"] for one in used)
    said = sum("from_cache" in one for one in used)
    share = "" if not (said and sent) else texts.CONTEXT_CACHED.format(least="" if said == len(used) else "at least ", share=cached_of(rows) * 100 // sent)
    counted, most = _many(tokens_of(rows)), _many(limits.tokens)
    if most.endswith(" million"):
        counted = counted.removesuffix(" million")
    return texts.CONTEXT_TOOK.format(sent=_many(sent), cached=share, written=_many(written), counted=counted, most=most,
                                     unsaid=texts.CONTEXT_UNSAID if sent and not said else "")


def _many(tokens: int) -> str:
    """Rounded down to two digits behind the point where it is more than a hundred thousand."""
    if tokens < 100_000:
        return f"{tokens:,}"
    found = (Decimal(tokens) / 1_000_000).quantize(Decimal("0.01"), ROUND_DOWN)
    return f"{found.normalize():f} million"
