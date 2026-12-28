"""What the answer levels mean and which questions are worth a planning call (docs/agent.md#answer-levels)."""

from __future__ import annotations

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


def test_a_menu_has_the_files_order_and_the_levels_meaning_but_for_what_it_says_itself():
    meaning = levels.read({"low": {"plan_steps": 4}, "high": {"model": "small"}}, ["large", "small"])
    found = levels.read_menu({"small": {"medium": None, "low": {"plan_steps": 6, "effort": "standard"}}, "large": None},
                             ["large", "small", "other"], meaning)
    assert list(found) == ["small", "large"]  # the first one is for new chats
    assert found == {
        "small": {"low": levels.Level("low", "small", "standard", 6), "medium": levels.Level("medium", "small", "standard", None)},
        "large": {"low": levels.Level("low", "large", "quick", 4), "medium": levels.Level("medium", "large", "standard", None),
                  "high": levels.Level("high", "large", "thorough", None)}}
    assert list(found["small"]) == ["low", "medium"]
    assert levels.unreached(meaning, ["large", "small", "other"], ["other"]) == []


def test_a_level_may_ask_for_as_many_planning_steps_as_the_site_key_takes():
    (ceiling,) = [rule.le for rule in Settings.model_fields["tool_research_max_steps"].metadata if hasattr(rule, "le")]
    assert ceiling == levels.PLAN_STEPS_MAX  # the schema's: tests/test_helm_chart_contracts.py


@pytest.mark.parametrize(("block", "named"), [
    ({}, "menu must"),
    ({"absent": None}, "menu must"),
    ({"small": {"low": None}}, "menu.small takes .* medium must be one of them"),
    ({"small": {"medium": None, "middle": None}}, "menu.small takes"),
    ({"small": {"medium": {"model": "small"}}}, "menu.small.medium takes effort and plan_steps"),
    ({"small": {"medium": {"plan_steps": 0}}}, "menu.small.medium.plan_steps"),
], ids=["empty", "model", "no-medium", "level", "field", "steps"])
def test_a_wrong_menu_is_refused_by_the_name_of_its_field(block, named):
    with pytest.raises(ValueError, match=f"^{named}"):
        levels.read_menu(block, ["small"], levels.DEFAULTS)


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
