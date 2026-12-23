"""The real tool-research loop against its model (harness: tests/specs/tool_loop_conformance.py)."""

from __future__ import annotations

import typing

import pytest

from rosetta.agent import answer_tools, tool_guidance
from tests.specs import tool_loop as model
from tests.specs.tool_loop_conformance import disagreements
from tests.test_specs_tool_loop import EXPECTED

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("name", sorted(model.CONFIGS))
async def test_the_loop_does_on_every_turn_what_the_model_says(
        name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """One case plays every turn the model lists for the configuration (up to about 1,900,
    some seconds): the model, not the code, says what each must do, and the number played is
    pinned."""
    cfg = model.CONFIGS[name]
    monkeypatch.setattr(answer_tools, "MAX_SOURCE_CALLS", cfg.total)
    monkeypatch.setattr(tool_guidance, "CORRECTIONS_MAX", cfg.corrections)
    played, found = await disagreements(cfg)
    assert not found, f"{len(found)} shown of the turns that disagree ({played} played):\n" + "\n".join(found)
    assert played == EXPECTED[name][1]


def test_the_models_tables_are_the_codes_both_ways() -> None:
    reasons = set(typing.get_args(answer_tools.ToolStopReason.__value__))
    assert set(model.STOPS) == reasons
    assert {reason for reason, (_, speaks) in model.STOPS.items() if speaks} == set(answer_tools.STOP_SENTENCES)
    assert model.REPLANNED == answer_tools.REPLANNED
