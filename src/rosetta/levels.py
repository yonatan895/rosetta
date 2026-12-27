# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What the answer levels low, medium and high mean (docs/agent.md#answer-levels).

The one rule of the models file's `levels` and `menu` blocks: scripts/airgap/models_file.py loads this
file by its path at validate and deploy, and the agent imports it at start, so what one takes the other
takes. Standard library only, Python 3.9, nothing of the package.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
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


# The models a user may choose, in the list's order, each with the levels it is offered at.
Menu = Mapping[str, Mapping[str, Level]]


def _checked(where: str, own: Mapping[str, object]) -> None:
    if "effort" in own and own["effort"] not in EFFORTS:
        raise ValueError(f"{where}.effort must be quick, standard or thorough")
    steps = own.get("plan_steps", 1)
    if type(steps) is not int or not 1 <= steps <= PLAN_STEPS_MAX:
        raise ValueError(f"{where}.plan_steps must be a whole number from 1 to {PLAN_STEPS_MAX}")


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
        _checked(where, own)
        found[name] = DEFAULTS[name]._replace(**own)
    return found


def read_menu(document: object, models: Collection[str], meaning: Mapping[str, Level]) -> dict[str, dict[str, Level]]:
    """The models of a `menu` block, each with its offered levels: as `meaning` (what `read` gave) has
    them, but for the model and for what the block says itself. A model with nothing after it has all three."""
    if not isinstance(document, Mapping) or not document or not set(document) <= set(models):
        raise ValueError("menu must map ids of served models of the models file to their levels")
    found: dict[str, dict[str, Level]] = {}
    for model, levels in document.items():
        offered = dict.fromkeys(NAMES) if levels is None else levels
        # A chat in which nobody chose a level has medium.
        if not isinstance(offered, Mapping) or "medium" not in offered or not set(offered) <= set(NAMES):
            raise ValueError(f"menu.{model} takes low, medium and high, and medium must be one of them")
        found[model] = {}
        for name in (name for name in NAMES if name in offered):
            where, own = f"menu.{model}.{name}", {} if offered[name] is None else offered[name]
            if not isinstance(own, Mapping) or not set(own) <= {"effort", "plan_steps"}:
                raise ValueError(f"{where} takes effort and plan_steps, each optional, and nothing else")
            _checked(where, own)
            found[model][name] = meaning[name]._replace(model=model, **own)
    return found


def depth_effort(effort: str, offered: Sequence[str], quick: str, thorough: str) -> str | None:
    """The reasoning effort that quick or thorough stands for, of the model's `offered` ones from the lowest to
    the highest; None for standard, where the question's complexity chooses it."""
    if effort == "standard":
        return None
    named = quick if effort == "quick" else thorough
    return offered[0 if named == "lowest" else -1] if named in ("lowest", "highest") else named


def unreached(levels: Mapping[str, Level], models: Collection[str], menu: Collection[str] = ()) -> list[str]:
    """The served models (the first one first) that no level uses and the menu does not offer."""
    ids = list(models)
    used = {level.model or ids[0] for level in levels.values()} if ids else set()
    return [name for name in ids if name not in used and name not in menu]
