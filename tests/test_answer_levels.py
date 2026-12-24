"""What the answer levels mean and which questions are worth a planning call (docs/agent.md#answer-levels)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from rosetta import levels
from rosetta.agent.live_question import asks
from rosetta.config import Settings


@pytest.mark.parametrize(("question", "about"), [
    ("Is paging slow on our system now?", "live"),
    ("Why did step COMPILE of job PAYJOB1 fail?", "live"),
    ("Explain the DD statements of PROD.PAY.CNTL(PAYJOB1), as the manual describes them", "live"),
    ("מה נפל אתמול?", "live"),
    ("What does return code 8 from IDCAMS mean?", "manuals"),
    ("How do I code a GDG base?", "manuals"),
    ("Why is paging slow when storage gets tight?", "open"),
    ("Explain what this does.\n" + "X" * 9000 + "\nIt ended with an error on our system", "live"),
], ids=["a-time", "a-name", "a-place-beats-documentation", "hebrew", "a-code", "how-to", "neither", "the-end-of-a-long-text"])
def test_the_words_of_a_question_say_what_it_is_about(question, about):
    assert asks(question) == about


def test_a_level_keeps_the_default_of_what_the_block_leaves_out():
    found = levels.read({"high": {"model": "large", "plan_steps": 4}}, ["small", "large"])
    assert found == {**levels.DEFAULTS, "high": levels.Level("high", "large", "thorough", 4)}
    assert levels.unreached(found, ["small", "large", "other"]) == ["other"]


def test_a_level_may_ask_for_as_many_planning_steps_as_the_site_key_takes():
    (ceiling,) = [rule.le for rule in Settings.model_fields["tool_research_max_steps"].metadata if hasattr(rule, "le")]
    schema = json.loads((Path(__file__).resolve().parents[1] / "charts/rosetta/values.schema.json").read_text())
    (level,) = schema["properties"]["models"]["properties"]["reasoning"]["properties"]["levels"]["patternProperties"].values()
    assert ceiling == levels.PLAN_STEPS_MAX == level["properties"]["plan_steps"]["maximum"]


@pytest.mark.parametrize(("block", "named"), [
    ({"middle": {"effort": "quick"}}, "levels must"),
    ({"low": {"live_reads": 4}}, "levels.low takes"),
    ({"low": {"model": "absent"}}, "levels.low.model"),
    ({"low": {"effort": "low"}}, "levels.low.effort"),
    ({"low": {"plan_steps": 31}}, "levels.low.plan_steps"),
], ids=["level", "field", "model", "effort", "steps"])
def test_a_wrong_block_is_refused_by_the_name_of_its_field(block, named):
    with pytest.raises(ValueError, match=f"^{named}"):
        levels.read(block, ["small"])
