# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Which live sources the user behind a request may use (docs/agent.md#tool-groups).

The operator names the Open WebUI groups of each source; the docs Pipe states the user's groups
(`user_groups.py`). A source is permitted when the two share a name, and to nobody otherwise: no
proven group, no key set and no match all refuse. The deployment's switches, the start-up tool list
and a model's own tools can only narrow what this permits."""

from __future__ import annotations

from collections.abc import Collection
from typing import Final, Literal

from rosetta.config import Settings

LIVE_SOURCES: Final[tuple[str, ...]] = ("zos", "splunk", "gitlab")
Refusal = Literal["no_groups", "not_in_group"]

# Opens the answer of a tool-research turn whose user may use no live tool. It names no tool and no
# source, and an ordinary chat never says it: there it would tell that live reads exist.
NOT_PERMITTED_NOTICE: Final = (
    "Live tools are not permitted for your account. This answer uses the documentation only."
)

# Opens the answer to a question for live state whose user may use a live tool that this process has not: a source did
# not give its list when the agent started. Whoever may use none is told nothing, as above.
NOT_AVAILABLE_NOTICE: Final = (
    "The live tools are not available at the moment, so nothing was read live for this answer. "
    "If this lasts, tell whoever operates Rosetta."
)


def refusal(settings: Settings, source: str, groups: Collection[str]) -> Refusal | None:
    """Why a user in `groups` may not use `source`, None when they may (always for the manuals)."""
    if source not in LIVE_SOURCES:
        return None
    if not groups:
        return "no_groups"
    return None if settings.tool_groups(source).intersection(groups) else "not_in_group"
