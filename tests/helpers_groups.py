"""A user the docs Pipe proved to be in the group the operator permits, for suites whose subject is
what happens after that. The statement itself (signature, route, body, replay) is proven in
test_cross_process_contracts.py, and who is refused in test_chat_api.py's tool-group tests."""

from __future__ import annotations

import pytest

from rosetta.agent import app as app_mod
from rosetta.agent.tool_groups import LIVE_SOURCES
from rosetta.agent.user_groups import UserGroups

GROUP = "CORP\\live tools"
# What a checked statement of a member of GROUP leaves on the request.
PROVEN = UserGroups(frozenset({GROUP, "everyone"}))


class _Proven:
    """`user_groups.GroupStatements` for requests whose statement was checked and holds GROUP."""

    def of(self, headers, path, body, *, waited_s=0.0) -> UserGroups:
        return PROVEN


def permit_live_sources(monkeypatch: pytest.MonkeyPatch, *sources: str) -> None:
    """Every chat request comes from a member of GROUP, which may use `sources` (all by default).
    Call it after the app has started: the start makes its own statement check."""
    for source in LIVE_SOURCES:
        permitted = not sources or source in sources
        monkeypatch.setattr(app_mod.settings, f"{source}_tool_groups", GROUP if permitted else "")
    monkeypatch.setattr(app_mod, "group_statements", _Proven())
