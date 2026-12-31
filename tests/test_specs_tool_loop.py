"""Executable spec of the tool-research loop's stop rule (model: tests/specs/tool_loop.py)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from tests.helpers_specs_adequacy import Unreached, unreached
from tests.specs import tool_loop as model
from tests.specs.checker import check

# Distinct states and turns per configuration. The conformance test plays exactly these turns
# against the real loop, so a smaller number here is a smaller check of the code.
EXPECTED = {
    "one-tool": (20, 23),
    "one-tool-step0": (9, 9),
    "three-tools": (240, 507),
    "search-first": (121, 181),
    "total-first": (10, 11),
    "batch": (176, 1902),
    "batch-room": (75, 815),
    "unseeded": (183, 277),
    "unseeded-search-only": (1, 1),
    "key-off-no-hits": (1, 1),
    "key-off-no-usable": (1, 1),
    "unseeded-no-usable": (61, 70),
    "trap": (1, 1),
    "tight-window": (1, 1),
    "last-call-names-the-stop": (34, 39),
    "batch-total": (64, 358),
    "batch-search-ceiling": (65, 875),
    "replan": (87, 1814),
    "replan-unseeded": (154, 727),
    "step0-at-the-ceiling": (1, 1),
    "replan-batch": (67, 1543),
    "nothing-to-offer-search-first": (1, 1),
    "two-calls-reach-two-ceilings": (32, 741),
    "three-reads-in-one-reply": (9, 25),
    "a-search-fails": (210, 2583),
    "a-failed-search-is-asked-again": (104, 736),
    "corrected": (100, 698),
    "corrected-to-the-total": (49, 1042),
    "corrected-batch": (58, 1325),
}

RULES = ("start", "settle", "ceiling", "offered", "step", "_refusal", "_was_read", "_plans_again", "_struck")
_ROW = "an ending the model does not produce; the row is compared with the code's table instead"
_GUARD = "a guard the sensitivity probes below leave out: always true in a listed configuration"
_ALONE = ("a read that outlasts the stage, or a reply the stage's time cuts off, names one read "
          "in every listed turn: what its neighbours in one reply do is time inside a step")
# The changes of the model that alter the outcome of no listed turn, each with why it stands.
# Anything else found here is a rule conformance cannot check: list a turn that reaches it.
UNREACHED = {
    Unreached("REPLANNED", "drop-row", "'path_with_space'"): _ROW,
    Unreached("REPLANNED", "drop-row", "'project_not_named'"): _ROW,
    Unreached("REPLANNED", "drop-row", "'screen_unsearchable'"): _ROW,
    Unreached("REPLANNED", "drop-row", "'screen_too_long'"): _ROW,
    Unreached("REPLANNED", "drop-row", "'source_closed'"): _ROW,
    Unreached("ceiling", "drop-operand-1",
              "s.zos + s.gitlab + s.unsent + reads_ahead >= cfg.total and cfg.sensitivity != 'no-total'"): _GUARD,
    Unreached("settle", "drop-operand-1",
              "s.steps >= cfg.max_steps and cfg.sensitivity != 'no-step-limit'"): _GUARD,
    Unreached("step", "drop-keyword-0", "replace(effect, refused=noted)"): _ALONE,
    Unreached("step", "drop-operand-0", "s.late or how is True"): _ALONE,
}


@pytest.mark.parametrize("name", sorted(model.CONFIGS))
def test_the_model_holds_every_claim_and_reaches_every_ending_it_names(name: str) -> None:
    report = check(model.spec(model.CONFIGS[name]))
    assert report.ok, report.summary() + "".join("\n" + v.render() for v in report.violations.values())
    assert (report.states, sum(1 for _ in model.runs(model.CONFIGS[name]))) == EXPECTED[name]


def test_every_ending_is_reached_by_a_configuration_or_named_as_not_modelled() -> None:
    reached = {outcome.stop for cfg in model.CONFIGS.values() for _, outcome in model.runs(cfg)}
    assert reached == set(model.STOPS) - model.NOT_MODELLED
    assert set(EXPECTED) == set(model.CONFIGS)


@pytest.mark.parametrize(("guard", "config", "claim"), [
    ("no-total", "total-first", "CeilingsHold"),
    ("no-step-limit", "unseeded-no-usable", "OnePlanningCallPerStep"),
])
def test_a_claim_fails_when_its_guard_is_left_out(guard: str, config: str, claim: str) -> None:
    report = check(model.spec(replace(model.CONFIGS[config], sensitivity=guard)))
    assert claim in report.violations, report.summary()


def test_every_rule_of_the_model_decides_the_outcome_of_a_listed_turn() -> None:
    """Several seconds: about 230 changed copies of the model, each explored until one turn
    differs (tests/helpers_specs_adequacy.py). No product code runs."""
    refusable = {"malformed_reply"} | {reason for cfg in model.CONFIGS.values()
                                       for _, outcome in model.runs(cfg)
                                       for effect in outcome.effects for reason in effect.refused}
    tried, missed = unreached(Path(model.__file__), RULES, tables=("REPLANNED",),
                              rows={"REPLANNED": refusable - model.REPLANNED})
    assert tried > 200
    assert missed == sorted(UNREACHED), "\n".join(map(str, set(missed) ^ set(UNREACHED)))
