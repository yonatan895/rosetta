# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Which live sources the user behind a request may use (docs/agent.md#tool-groups).

The operator names the Open WebUI groups of each source; the docs Pipe states the user's groups
(`user_groups.py`). A source is permitted when the two share a name, and to nobody otherwise: no
proven group, no key set and no match all refuse. The deployment's switches, the start-up tool list
and a model's own tools can only narrow what this permits."""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from typing import Final, Literal

from rosetta.agent.investigation_texts import SOURCE_NAMES
from rosetta.config import Settings

LIVE_SOURCES: Final[tuple[str, ...]] = ("zos", "splunk", "gitlab")
Refusal = Literal["no_groups", "not_in_group"]

# Opens the answer of a tool-research turn whose user may use no live tool. It names no tool and no
# source, and an ordinary chat never says it: there it would tell that live reads exist.
NOT_PERMITTED_NOTICE: Final = (
    "Live tools are not permitted for your account. This answer uses the documentation only."
)

# In the answer to a question that may need live state, for the sources that its user may use and that have given this
# process no list of tools yet. Whoever may not use them is told nothing, as above.
NOT_AVAILABLE_START: Final = "The live tools for "
NOT_AVAILABLE_LINE: Final = (
    NOT_AVAILABLE_START + "{sources} are not available at the moment, so this answer was made without them. "
    "If this lasts, tell whoever operates Rosetta."
)
# The line in an assistant message that a client sends back.
NOT_AVAILABLE_PATTERN: Final = re.escape(NOT_AVAILABLE_LINE).replace(re.escape("{sources}"), r"[A-Za-z/, ]+")


def not_available_line(sources: Sequence[str]) -> str | None:
    if not sources:
        return None
    *others, last = [SOURCE_NAMES[source] for source in sources]
    return NOT_AVAILABLE_LINE.format(sources=f"{', '.join(others)} and {last}" if others else last)


def refusal(settings: Settings, source: str, groups: Collection[str]) -> Refusal | None:
    """Why a user in `groups` may not use `source`, None when they may (always for the manuals)."""
    if source not in LIVE_SOURCES:
        return None
    if not groups:
        return "no_groups"
    return None if settings.tool_groups(source).intersection(groups) else "not_in_group"


def may_use_site_tools(settings: Settings, groups: Collection[str]) -> bool:
    """Whether the operator keeps the site's own tools from a user. What a tool reads is asked for each source besides."""
    named = settings.tool_groups("site")
    return not named or not named.isdisjoint(groups)
