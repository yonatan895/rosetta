# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What the answer levels low, medium and high mean (docs/agent.md#answer-levels).

The one rule of the models file's `levels` block: scripts/airgap/models_file.py loads this file by
its path at validate and deploy, and the agent imports it at start, so what one takes the other
takes. Standard library only, Python 3.9, nothing of the package.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import NamedTuple

NAMES = ("low", "medium", "high")
EFFORTS = ("quick", "standard", "thorough")  # a request's reasoning_depth words
FIELDS = ("model", "effort", "plan_steps")
PLAN_STEPS_MAX = 30  # TOOL_RESEARCH_MAX_STEPS's own ceiling


class Level(NamedTuple):
    name: str
    model: str | None  # None: the first model of the file
    effort: str
    # Planning calls of one question at most; the site's own limit counts when it is smaller, and
    # alone when this is None.
    plan_steps: int | None


DEFAULTS: Mapping[str, Level] = {
    "low": Level("low", None, "quick", 2),
    "medium": Level("medium", None, "standard", None),
    "high": Level("high", None, "thorough", None),
}


def read(document: object, models: Collection[str]) -> dict[str, Level]:
    """The three levels of a `levels` block; `models` are the ids of the served models. A level or
    a field left out keeps its default. A ValueError names the field and never a value."""
    if not isinstance(document, Mapping) or not document or not set(document) <= set(NAMES):
        raise ValueError("levels must map low, medium or high to its settings")
    found = dict(DEFAULTS)
    for name, own in document.items():
        where = f"levels.{name}"
        if not isinstance(own, Mapping) or not own or not set(own) <= set(FIELDS):
            raise ValueError(f"{where} takes model, effort and plan_steps, each optional, and nothing else")
        if "model" in own and (not isinstance(own["model"], str) or own["model"] not in models):
            raise ValueError(f"{where}.model must be the id of a served model of the models file")
        if "effort" in own and own["effort"] not in EFFORTS:
            raise ValueError(f"{where}.effort must be quick, standard or thorough")
        steps = own.get("plan_steps", 1)
        if type(steps) is not int or not 1 <= steps <= PLAN_STEPS_MAX:
            raise ValueError(f"{where}.plan_steps must be a whole number from 1 to {PLAN_STEPS_MAX}")
        found[name] = DEFAULTS[name]._replace(**own)
    return found


def unreached(levels: Mapping[str, Level], models: Collection[str]) -> list[str]:
    """The served models (the first one first) that no level uses."""
    ids = list(models)
    used = {level.model or ids[0] for level in levels.values()} if ids else set()
    return [name for name in ids if name not in used]
