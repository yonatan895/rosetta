"""Executable spec of the tool-research loop's stop rule (ADR-0017 D1, D2, D3; ADR-0013 D4).

The specification is a small interpreter: `start` says how a turn enters the loop, `step`
what one planning reply does to it, `settle` what is checked before the next planning call.
A turn is a sequence of abstract planning replies; `runs` lists every turn of a configuration
with the outcome the loop must have, and `spec` hands the same machine to the checker.

Steps and the code they stand for (src/rosetta/agent/answer_tools.py, `run_tool_research`):
- `start`: the checks before the loop (a trap, no hits, no usable excerpt, the site key that
  plans such a turn anyway);
- `settle`: the loop's top (step limit, stage time, nothing left to offer, the planning
  prompt's fit), which runs before every planning call;
- `step`: one planning call and its reply: a failed call, a reply that is no action, done,
  or reads, each checked alone in the order named (`_refusal`: `validated_read`, the
  query screens, the repeated-read check; then `_ceiling`), then made and taken up in that
  order;
- `ceiling`: `_ceiling`, the one rule for what is offered and what may be asked for;
- `_plans_again`: `_planned_again` with the bounds of the loop's top that follow it (the
  site key that plans once more after a step that made no call, and the one that gives a turn
  a number of corrections instead). A key is a field of
  `Config`; every configuration without it is the loop with the key unset.

What the model cannot express: any prompt, ledger or message byte; the grammar of a tool's
arguments (one `invalid` stands for the class, one `unknown` for a name outside the table);
the normal form of a query beyond one respelling in case and spacing, which the harness uses
for every repeat; time inside a step other than a read that outlasts the stage
(the answer reserve, a read's own timeout, time spent fitting the prompt, slots of reads in
flight); the one retry of a reply cut by the length limit; Splunk templates; tracing and
progress notes; what a read returned beyond that it was made; the fixed ceilings and the
Settings' defaults (every configuration sets its own); the endings in `NOT_MODELLED`.
Those stay with example tests.

The conformance harness (tests/specs/tool_loop_conformance.py) plays every turn `runs`
lists against the real loop; tests/test_specs_tool_loop.py pins how many there are and
checks that every rule here decides the outcome of at least one of them.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from tests.specs.checker import Spec, Step

Z, G, S = "zread", "gread", "search"  # a z/OS read, a GitLab read, a manuals search
SOURCE = {Z: "zos", G: "gitlab", S: "manuals"}

# The closed table of endings: reason -> (when it is decided, whether the ledger states it).
# "before": before the loop; "top": before a planning call; "call": the planning call failed;
# "reply": the reply named nothing that may be called; "made": after the step's calls.
STOPS: dict[str, tuple[str, bool]] = {
    "trap_query": ("before", False),
    "no_hits": ("before", False),
    "no_usable_excerpts": ("before", False),
    "step_limit": ("top", True),
    "stage_budget": ("top", True),
    "prompt_budget": ("top", True),
    "source_call_limit": ("top", True),
    "source_closed": ("top", True),
    "search_limit": ("top", True),
    "packed_cap": ("top", True),
    "plan_timeout": ("call", True),
    "plan_error": ("call", True),
    "plan_length": ("call", True),
    "malformed_reply": ("reply", True),
    "model_done": ("reply", False),
    "unknown_tool": ("reply", True),
    "invalid_arguments": ("reply", True),
    "path_with_space": ("reply", True),
    "repeated_action": ("reply", True),
    "system_not_known": ("reply", True),
    "screen_unsearchable": ("reply", True),
    "screen_trap": ("reply", True),
    "screen_too_long": ("reply", True),
    "duplicate_query": ("reply", True),
    "code_search_refused": ("reply", True),
    "issue_search_refused": ("reply", True),
    "merge_search_refused": ("reply", True),
    "project_search_refused": ("reply", True),
    "project_not_named": ("reply", True),
    "no_new_hits": ("made", True),
    "search_failed": ("top", True),
}
# With the site key, one step that made no call for one of these reasons is followed by another
# planning call; a trap among a step's refusals, a withdrawn search and a failed
# planning call end the loop as before.
REPLANNED = frozenset({"malformed_reply", "unknown_tool", "invalid_arguments", "path_with_space",
                       "repeated_action", "duplicate_query", "screen_unsearchable", "screen_too_long",
                       "source_call_limit", "source_closed", "search_limit", "packed_cap", "project_not_named"})


def _plans_again(cfg: Config, s: State, reasons: list[str]) -> bool:
    """Whether the loop goes on after a step (already counted in `s.steps`) that made no call."""
    again = s.corrected < cfg.corrections if cfg.corrections else cfg.replan and not s.strike
    return again and s.steps < cfg.max_steps and all(reason in REPLANNED for reason in reasons)


def _struck(cfg: Config, s: State) -> State:
    """The state after a step that made no call, when the loop goes on."""
    return replace(s, corrected=s.corrected + 1) if cfg.corrections else replace(s, strike=True)


# Endings this model never produces (see the header): their example tests stay.
NOT_MODELLED = frozenset({"plan_length", "path_with_space", "screen_unsearchable", "screen_too_long",
                          "system_not_known", "code_search_refused", "issue_search_refused",
                          "merge_search_refused", "project_search_refused", "project_not_named", "source_closed"})


def replace[T](one: T, **changes: object) -> T:
    """`dataclasses.replace` for the plain classes of this model, whose generality took half the time of an exploration."""
    if not changes.keys() <= vars(one).keys():
        raise TypeError(f"no such field: {sorted(changes)}")
    new = object.__new__(type(one))
    vars(new).update(vars(one), **changes)
    return new


@dataclass(frozen=True)
class Config:
    name: str
    tools: tuple[str, ...] = (Z,)  # the request's catalogue, in its order
    max_steps: int = 3
    most_zos: int = 2
    most_gitlab: int = 1
    total: int = 3  # source calls of one request, step 0 included
    max_searches: int = 2
    room: int = 1  # hits the follow-up searches may still add under the packed cap
    per_step: int = 1  # reads one reply may name
    step0: bool = False  # a z/OS read was made before the loop
    first: str = "hits"  # the first retrieval: hits | no_hits | no_usable | trap
    unseeded_key: bool = False  # the site key that plans a turn the manuals cannot seed
    fits: bool = True  # the planning prompt fits the model window
    clock: bool = False  # replies and reads that outlast the stage's time are in the alphabet
    replan: bool = False  # the site key: plan again once after a step that made no call
    # The site key that takes its place: this many corrections a turn (0: off). A step that made no
    # call, and a read its source refused before anything was sent, each take one.
    corrections: int = 0
    failing: bool = False  # searches that fail are in the alphabet
    sensitivity: str = ""  # a guard left out on purpose (tests only)

    @property
    def unseeded(self) -> bool:
        return self.unseeded_key and any(SOURCE[tool] != "manuals" for tool in self.tools)


@dataclass(frozen=True)
class State:
    steps: int = 0  # planning calls made
    zos: int = 0  # source calls per source, step 0 included
    gitlab: int = 0
    asked_z: int = 0  # read targets 1..n of the tool were read (0 is step 0's)
    asked_g: int = 0
    searches: int = 0  # follow-up queries 1..n were searched (0 is the user's own)
    added: int = 0
    withdrawn: str | None = None  # why the search is over: it failed, or added nothing (unseeded turns)
    last: tuple[str, ...] = ()  # the tools the last step called
    late: bool = False  # the stage's time is spent
    corrected: int = 0  # corrections taken
    unsent: int = 0  # reads refused before anything was sent: the total counts them, no source does
    strike: bool = False  # the step before made no call and the loop planned again
    stop: str | None = None


@dataclass(frozen=True)
class Effect:
    offered: tuple[str, ...]  # the tools this planning call was offered
    reads: tuple[tuple[str, int], ...] = ()  # (tool, target) made, in the order named
    searches: tuple[tuple[int, int], ...] = ()  # (query, hits added) made, in the order named
    refused: tuple[str, ...] = ()  # the fixed reason of each read refused, in the order named


def _calls(cfg: Config, s: State, source: str) -> int:
    return s.zos if source == "zos" else s.gitlab


def ceiling(cfg: Config, s: State, tool: str, ahead: dict[str, int] | None = None) -> str | None:
    """The ceiling that leaves `tool` no further call, None while it may be called."""
    ahead = ahead or {}
    if SOURCE[tool] == "manuals":
        if s.withdrawn is not None:
            return s.withdrawn
        if s.searches + ahead.get("manuals", 0) >= cfg.max_searches:
            return "search_limit"
        return "packed_cap" if cfg.room - s.added <= 0 else None
    source = SOURCE[tool]
    most = cfg.most_zos if source == "zos" else cfg.most_gitlab
    reads_ahead = ahead.get("zos", 0) + ahead.get("gitlab", 0)
    if _calls(cfg, s, source) + ahead.get(source, 0) >= most:
        return "source_call_limit"
    if s.zos + s.gitlab + s.unsent + reads_ahead >= cfg.total and cfg.sensitivity != "no-total":
        return "source_call_limit"
    return None


def offered(cfg: Config, s: State) -> tuple[str, ...]:
    return tuple(tool for tool in cfg.tools if ceiling(cfg, s, tool) is None)


def settle(cfg: Config, s: State) -> State:
    """What is checked before a planning call, in order; the state unchanged when one is made."""
    if s.steps >= cfg.max_steps and cfg.sensitivity != "no-step-limit":
        return replace(s, stop="step_limit")
    if s.late:
        return replace(s, stop="stage_budget")
    if not offered(cfg, s):
        # Every listed tool is at a ceiling: the one the last step's first call reached names
        # the stop, the first listed tool's when the last step called nothing.
        return replace(s, stop=ceiling(cfg, s, (*s.last, *cfg.tools)[0]))
    if not cfg.fits:
        return replace(s, stop="prompt_budget")
    return s


def start(cfg: Config) -> State:
    if cfg.first == "trap":
        return State(stop="trap_query")
    if cfg.first == "no_hits" and not cfg.unseeded:
        return State(stop="no_hits")
    if cfg.first == "no_usable" and not cfg.unseeded:
        return State(stop="no_usable_excerpts")
    return settle(cfg, State(zos=1 if cfg.step0 else 0))


def _was_read(s: State, tool: str, target: int) -> bool:
    """Targets are numbered in the order first read; 0 is step 0's dataset, which a reply
    names only when step 0 was made (`_items`)."""
    return target <= (s.asked_z if tool == Z else s.asked_g)


def _refusal(s: State, item: tuple, admitted: list[tuple]) -> str | None:
    """Why a named read is refused before any ceiling is looked at; None when it is not."""
    kind = item[0]
    if kind in ("unknown", "unlisted"):
        return "unknown_tool"
    if kind == "invalid":
        return "invalid_arguments"
    if kind == "search-trap":
        return "screen_trap"
    if kind == "search":
        named = {other[1] for other in admitted if other[0] == "search"}
        return "duplicate_query" if item[1] <= s.searches or item[1] in named else None
    again = _was_read(s, item[1], item[2]) or any(other[:3] == item[:3] for other in admitted)
    return "repeated_action" if again else None


def step(cfg: Config, s: State, reply: tuple) -> tuple[State, Effect]:
    """One planning call and its reply. Nothing is repaired or retried: the first thing that
    ends the loop names the stop, and a refused read is dropped while another of the same
    reply may still be made."""
    assert s.stop is None
    effect = Effect(offered(cfg, s))
    s = replace(s, steps=s.steps + 1)
    kind = reply[0]
    if kind == "malformed" and _plans_again(cfg, s, ["malformed_reply"]):
        return _struck(cfg, s), effect
    if kind in ("error", "timeout", "malformed", "done", "done-late"):
        stop = {"error": "plan_error", "timeout": "plan_timeout", "malformed": "malformed_reply"}.get(
            kind, "model_done")
        return replace(s, stop=stop), effect
    _, items, late = reply
    admitted: list[tuple] = []
    refused: list[str] = []
    ahead: dict[str, int] = {}
    for item in items:
        reason = _refusal(s, item, admitted)
        if reason is None:
            tool = S if item[0] == "search" else item[1]
            reason = ceiling(cfg, s, tool, ahead)
            if reason is None:
                ahead[SOURCE[tool]] = ahead.get(SOURCE[tool], 0) + 1
                admitted.append(item)
                continue
        refused.append(reason)
    noted = tuple(refused)
    if not admitted:
        if _plans_again(cfg, s, refused):
            return _struck(cfg, s), replace(effect, refused=noted)
        return replace(s, stop=refused[0]), replace(effect, refused=noted)
    s = replace(s, strike=False)
    if late:
        # The stage's time ran out before a read of the step could start: none is made.
        return replace(s, stop="stage_budget"), replace(effect, refused=noted)
    reads: list[tuple[str, int]] = []
    searches: list[tuple[int, int]] = []
    no_new = False
    for item in admitted:
        if item[0] == "search":
            room = cfg.room - s.added
            new = min(1 if item[2] == "fresh" else 0, max(0, room))
            # A failed search ends no turn and is not asked again: the search is withdrawn.
            failed = item[2] == "failed"
            # No room left by a search named before it is the cap, not a search without news.
            no_new = no_new or (room > 0 and new == 0 and not failed)
            s = replace(s, searches=s.searches + 1, added=s.added + new,
                        withdrawn="search_failed" if failed else s.withdrawn)
            searches.append((item[1], new))
        else:
            _, tool, target, how = item
            free = how == "unsent" and s.corrected < cfg.corrections
            if free:
                s = replace(s, corrected=s.corrected + 1, unsent=s.unsent + 1)
            if tool == Z:
                s = replace(s, zos=s.zos + (not free), asked_z=max(s.asked_z, target))
            else:
                s = replace(s, gitlab=s.gitlab + (not free), asked_g=max(s.asked_g, target))
            s = replace(s, late=s.late or how is True)
            reads.append((tool, target))
    s = replace(s, last=tuple(S if item[0] == "search" else item[1] for item in admitted))
    effect = replace(effect, reads=tuple(reads), searches=tuple(searches), refused=noted)
    if no_new:
        sources_left = any(ceiling(cfg, s, tool) is None for tool in cfg.tools if SOURCE[tool] != "manuals")
        if not cfg.unseeded or not sources_left:
            return replace(s, stop="no_new_hits"), effect
        s = replace(s, withdrawn=s.withdrawn or "no_new_hits")
    return settle(cfg, s), effect


def _items(cfg: Config, s: State, before: tuple = (), *, small: bool = False) -> Iterator[tuple]:
    """The read items a reply may name here: one per input class."""
    yield ("unknown",)
    if not small:
        if len(cfg.tools) < len(SOURCE):
            yield ("unlisted",)
        for tool in cfg.tools:
            yield ("invalid", tool)
    for tool in (Z, G):
        if tool not in cfg.tools:
            continue
        asked = s.asked_z if tool == Z else s.asked_g
        fresh = asked + 1 + sum(1 for item in before if item[:2] == ("read", tool) and item[2] > asked)
        if asked or (tool == Z and cfg.step0):
            yield ("read", tool, 1 if asked else 0, False)  # the first read, again
        if asked > 1:
            yield ("read", tool, asked, False)  # the latest read, again
        if fresh > asked + 1:
            yield ("read", tool, fresh - 1, False)  # the read named just before, again
        yield ("read", tool, fresh, False)
        if cfg.clock and not before:
            yield ("read", tool, fresh, True)
        if cfg.corrections:
            yield ("read", tool, fresh, "unsent")
    if S in cfg.tools:
        fresh = s.searches + 1 + sum(1 for item in before if item[0] == "search" and item[1] > s.searches)
        yield ("search", 0, "fresh")  # the user's own query again
        if fresh > 1:
            yield ("search", fresh - 1, "fresh")  # a follow-up query again
        yield ("search", fresh, "fresh")
        yield ("search", fresh, "stale")
        if cfg.failing:
            yield ("search", fresh, "failed")
        if not small or cfg.replan:
            yield ("search-trap",)


def replies(cfg: Config, s: State) -> Iterator[tuple]:
    """Every abstract planning reply the model distinguishes in state `s`."""
    yield from (("done",), ("malformed",), ("error",), ("timeout",))
    if cfg.clock:
        yield ("done-late",)
    for item in _items(cfg, s, small=cfg.per_step > 1):
        yield ("reads", (item,), False)
        if cfg.clock and item[0] == "read" and not item[3]:
            yield ("reads", (item,), True)
        if cfg.per_step > 1:
            for second in _items(cfg, s, (item,), small=True):
                yield ("reads", (item, second), False)
                if cfg.per_step > 2:
                    for third in _items(cfg, s, (item, second), small=True):
                        yield ("reads", (item, second, third), False)


@dataclass(frozen=True)
class Outcome:
    stop: str
    steps: int
    effects: tuple[Effect, ...]
    reads: int  # source calls held at the end, step 0 included
    added: int


def runs(cfg: Config) -> Iterator[tuple[tuple[tuple, ...], Outcome]]:
    """Every turn of the configuration: its replies and the outcome the loop must have."""
    known: dict[State, list[tuple[tuple, State, Effect]]] = {}  # many turns pass through one state

    def moves(s: State) -> list[tuple[tuple, State, Effect]]:
        if s not in known:
            known[s] = [(reply, *step(cfg, s, reply)) for reply in replies(cfg, s)]
        return known[s]

    def walk(s: State, script: tuple, effects: tuple) -> Iterator[tuple[tuple[tuple, ...], Outcome]]:
        if s.stop is not None:
            yield script, Outcome(s.stop, s.steps, effects, s.zos + s.gitlab + s.unsent, s.added)
            return
        for reply, target, effect in moves(s):
            yield from walk(target, (*script, reply), (*effects, effect))  # its depth ends a changed model that never stops
    yield from walk(start(cfg), (), ())


# --- the claims (ADR-0017 D2), checked on every reachable state and step ------------------


def _within_ceilings(cfg: Config, s: State) -> bool:
    return (s.zos <= max(cfg.most_zos, 1 if cfg.step0 else 0) and s.gitlab <= cfg.most_gitlab
            and s.zos + s.gitlab + s.unsent <= max(cfg.total, 1 if cfg.step0 else 0)
            and s.corrected <= cfg.corrections
            and s.searches <= cfg.max_searches and s.added <= cfg.room)


def _one_planning_call_per_step(cfg: Config, s: State, move: Step[State]) -> bool:
    return move.target.steps == s.steps + 1 <= cfg.max_steps


def _a_reply_that_ends_the_loop_calls_nothing(cfg: Config, s: State, move: Step[State]) -> bool:
    t = move.target
    if t.stop is None or STOPS[t.stop][0] not in ("call", "reply"):
        return True
    return (t.zos, t.gitlab, t.unsent, t.searches, t.added) == (s.zos, s.gitlab, s.unsent, s.searches, s.added)


def _no_planning_call_with_nothing_to_offer(cfg: Config, s: State, move: Step[State]) -> bool:
    return bool(offered(cfg, s))


def _made(s: State, t: State) -> bool:
    return (t.zos, t.gitlab, t.unsent, t.searches) != (s.zos, s.gitlab, s.unsent, s.searches)


def _no_two_steps_without_a_call_in_a_row(cfg: Config, s: State, move: Step[State]) -> bool:
    t = move.target
    return not s.strike or _made(s, t) or t.stop is not None


def _a_step_without_a_call_never_ends_as_the_step_limit(cfg: Config, s: State, move: Step[State]) -> bool:
    t = move.target
    return _made(s, t) or t.stop != "step_limit"


def spec(cfg: Config) -> Spec[State]:
    def successors(s: State) -> Iterator[Step[State]]:
        if s.stop is None:
            for reply in replies(cfg, s):
                yield Step(repr(reply), step(cfg, s, reply)[0])

    return Spec(
        name=f"tool-loop/{cfg.name}",
        initial=(start(cfg),),
        successors=successors,
        invariants={
            "CeilingsHold": lambda s: _within_ceilings(cfg, s),
            "AStopIsInTheTable": lambda s: s.stop is None or s.stop in STOPS,
        },
        transition_invariants={
            "OnePlanningCallPerStep": lambda s, move: _one_planning_call_per_step(cfg, s, move),
            "AReplyThatEndsTheLoopCallsNothing":
                lambda s, move: _a_reply_that_ends_the_loop_calls_nothing(cfg, s, move),
            "NoTwoStepsWithoutACallInARow":
                lambda s, move: _no_two_steps_without_a_call_in_a_row(cfg, s, move),
            "AStepWithoutACallNeverEndsAsTheStepLimit":
                lambda s, move: _a_step_without_a_call_never_ends_as_the_step_limit(cfg, s, move),
            "NoPlanningCallWithNothingToOffer":
                lambda s, move: _no_planning_call_with_nothing_to_offer(cfg, s, move),
        },
        quiescent=lambda s: s.stop is not None,
        recoverable={"TheLoopEnds": lambda s: s.stop is not None},
        witnesses={reason: (lambda s, reason=reason: s.stop == reason) for reason in cfg_witnesses(cfg)},
    )


def cfg_witnesses(cfg: Config) -> tuple[str, ...]:
    return WITNESSES.get(cfg.name, ())


CONFIGS: dict[str, Config] = {cfg.name: cfg for cfg in (
    Config("one-tool", tools=(Z,), max_steps=4, clock=True),
    Config("one-tool-step0", tools=(Z,), step0=True, max_steps=3),
    Config("three-tools", tools=(Z, G, S), max_steps=4, clock=True),
    Config("search-first", tools=(S, Z), max_steps=4, max_searches=2, room=3),
    Config("total-first", tools=(Z, G), max_steps=4, most_zos=2, most_gitlab=2, total=2, step0=True),
    Config("batch", tools=(Z, G, S), per_step=2, max_steps=2, room=1),
    Config("batch-room", tools=(S, Z), per_step=2, max_steps=2, max_searches=3, room=2, most_zos=1),
    Config("unseeded", tools=(Z, S), first="no_hits", unseeded_key=True, max_steps=4, room=2),
    Config("unseeded-search-only", tools=(S,), first="no_hits", unseeded_key=True),
    Config("key-off-no-hits", tools=(Z, S), first="no_hits"),
    Config("key-off-no-usable", tools=(Z, S), first="no_usable"),
    Config("unseeded-no-usable", tools=(Z, G, S), first="no_usable", unseeded_key=True, max_steps=2),
    Config("trap", tools=(Z, S), first="trap", unseeded_key=True),
    Config("tight-window", tools=(Z,), fits=False),
    Config("last-call-names-the-stop", tools=(S, Z), max_searches=1, most_zos=1, room=3, max_steps=4),
    Config("batch-total", tools=(Z, G), per_step=2, most_zos=2, most_gitlab=2, total=3, max_steps=2),
    Config("batch-search-ceiling", tools=(S, Z), per_step=2, max_searches=1, room=3, max_steps=2),
    Config("replan", tools=(Z, S), replan=True, max_steps=4, most_zos=1, max_searches=1, room=2),
    Config("replan-unseeded", tools=(Z, S), first="no_hits", unseeded_key=True, replan=True, max_steps=3, room=1),
    Config("step0-at-the-ceiling", tools=(Z,), step0=True, most_zos=1),
    Config("replan-batch", tools=(Z, S), replan=True, per_step=2, max_steps=2, most_zos=1),
    Config("nothing-to-offer-search-first", tools=(S, Z), step0=True, most_zos=1, room=0),
    Config("two-calls-reach-two-ceilings", tools=(Z, S), per_step=2, max_steps=2, most_zos=1,
           max_searches=1, room=3),
    Config("three-reads-in-one-reply", tools=(Z,), per_step=3, max_steps=1),
    Config("a-search-fails", tools=(S, Z), first="no_hits", unseeded_key=True, per_step=2, max_steps=2,
           max_searches=3, room=2, failing=True),
    Config("corrected", tools=(Z, S), corrections=1, max_steps=3, most_zos=1, max_searches=1, room=2),
    Config("corrected-to-the-total", tools=(Z,), corrections=2, max_steps=4, most_zos=2, total=2),
    Config("corrected-batch", tools=(Z, G), corrections=1, per_step=2, max_steps=2, most_zos=1, total=2),
    Config("a-failed-search-is-asked-again", tools=(Z, S), replan=True, most_zos=1, room=1, failing=True),
)}

WITNESSES: dict[str, tuple[str, ...]] = {
    "one-tool": ("model_done", "malformed_reply", "plan_error", "plan_timeout", "unknown_tool",
                 "invalid_arguments", "repeated_action", "source_call_limit", "stage_budget"),
    "one-tool-step0": ("repeated_action", "source_call_limit", "model_done"),
    "three-tools": ("step_limit", "source_call_limit", "packed_cap", "no_new_hits",
                    "duplicate_query", "screen_trap", "stage_budget", "repeated_action"),
    "search-first": ("search_limit", "no_new_hits", "source_call_limit", "step_limit"),
    "total-first": ("source_call_limit",),
    "batch": ("step_limit", "no_new_hits", "repeated_action", "duplicate_query", "unknown_tool"),
    "batch-room": ("packed_cap", "no_new_hits", "step_limit"),
    "unseeded": ("no_new_hits", "source_call_limit", "step_limit", "model_done"),
    "unseeded-search-only": ("no_hits",),
    "key-off-no-hits": ("no_hits",),
    "key-off-no-usable": ("no_usable_excerpts",),
    "unseeded-no-usable": ("step_limit", "model_done"),
    "trap": ("trap_query",),
    "tight-window": ("prompt_budget",),
    "last-call-names-the-stop": ("source_call_limit", "search_limit"),
    "batch-total": ("source_call_limit", "step_limit"),
    "batch-search-ceiling": ("search_limit", "step_limit"),
    "replan-unseeded": ("no_new_hits", "unknown_tool", "packed_cap"),
    "step0-at-the-ceiling": ("source_call_limit",),
    "replan": ("unknown_tool", "malformed_reply", "screen_trap", "repeated_action", "source_call_limit",
               "step_limit", "model_done", "duplicate_query"),
    "replan-batch": ("unknown_tool", "duplicate_query", "step_limit"),
    "nothing-to-offer-search-first": ("packed_cap",),
    "two-calls-reach-two-ceilings": ("search_limit", "source_call_limit", "step_limit"),
    "three-reads-in-one-reply": ("step_limit", "unknown_tool"),
    "a-search-fails": ("search_failed", "no_new_hits", "step_limit", "model_done"),
    "corrected": ("unknown_tool", "malformed_reply", "screen_trap", "step_limit", "model_done"),
    "corrected-to-the-total": ("source_call_limit", "invalid_arguments"),
    "corrected-batch": ("unknown_tool", "source_call_limit", "step_limit"),
    "a-failed-search-is-asked-again": ("search_failed", "source_call_limit", "step_limit"),
}
