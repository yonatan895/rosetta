# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Which passages the user behind a request may read (docs/adr/0037-document-access.md).

No setting makes an `Access`: every user may read every document, and only tests see what stands here at work.

A user whose groups were not proven and a proven user who may read nothing are two outcomes: the first is the exception
`RightsUnproven`, which ends the request, the second a `Scope` without labels, which answers from nothing."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Final

from rosetta.agent.user_groups import UserGroups
from rosetta.retrieve.index_door import Scope

# Where an absence is claimed while readers are limited: for everybody alike, so no text says that something was left out.
READABLE: Final = "the manuals you can read"
# Opens the answer of a proven user who may read nothing.
NO_MANUALS_LINE: Final = "Your account may read none of the manuals here. Ask the operators of Rosetta if you need them."

# Code and text for the client, whatever the cause was. The docs Pipe asks once more on this code.
UNPROVEN: Final = (
    "rights_unproven",
    ("Your rights to the manuals could not be checked, so this question was not answered. Ask again. "
     "If it stays, tell the operators of Rosetta."),
)


class RightsUnproven(Exception):
    """The proof of a user's groups failed. `cause` is the fixed word of `UserGroups`, for the log."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


@dataclass(frozen=True, slots=True, kw_only=True)
class Access:
    """Which groups read which label. What neither field grants is closed."""

    # These read every label, also one that `labels` does not name.
    everything: frozenset[str] = field(repr=False)
    labels: Mapping[str, frozenset[str]] = field(repr=False)

    def scope(self, found: UserGroups) -> Scope:
        if found.cause is not None:
            raise RightsUnproven(found.cause)
        if found.names & self.everything:
            return Scope(limited=True, labels=None)
        return Scope(limited=True, labels=frozenset(
            label for label, groups in self.labels.items() if found.names & groups))

    def shared(self, scope: Scope) -> Scope:
        """What of a user's `scope` every group named for a label may read: for a text that others read after the user."""
        named = frozenset[str]().union(*self.labels.values())
        labels = frozenset(label for label, groups in self.labels.items() if groups >= named)
        return Scope(limited=True, labels=labels if scope.labels is None else labels & scope.labels)
