# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What a user has on every system, in one list: the order "my tasks" (docs/agent.md#my-tasks).

Each kind of task gives its lines as `Mine`, and nothing else is known of it here. The jobs of a system stand apart: no service knows whose
one is.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from rosetta.agent import job_orders, program_orders
from rosetta.agent.live_state import ZOS_OBSERVATION_MARKER
from rosetta.coding_loop.texts import LISTED
from rosetta.goals.texts import LISTED as GOALS_LISTED
from rosetta.retrieve.hebrew import has_hebrew
from rosetta.zos_names import ZOS_SYSTEM, bare

JOBS_MOST: Final = 5  # of each system
OFFERED_MOST: Final = 5
_FORM: Final = re.compile(rf"(?:LIST |STATUS (?:OF|FOR) )?(?:ALL (?:OF )?)?MY TASKS(?: ON (?P<system>{ZOS_SYSTEM}))?")
_HEBREW: Final = re.compile("(?:(?:הצג|הראה|הראי|רשימת|מה) )?(?:כל )?(?:את )?ה?משימות שלי")

# proposed 2026-12-26, as every text below
YOURS: Final = f"**Your tasks**, the newest first, at most {LISTED} programs of each system:"
JOBS: Final = f"**The newest jobs of the last day**, of everybody who may order there, at most {JOBS_MOST} of each system:"
_HEADS: Final = ("When (UTC)", "What", "What you asked for", "State", "To see it, write")
NONE: Final = "You have no task that is still kept."
NO_GOALS: Final = "Your goals could not be read. Ask again."
MORE_GOALS: Final = f"Of your goals at most the newest {GOALS_LISTED} are listed."
REST: Final = "`jobs on {system}` lists the rest."


@dataclass(frozen=True, slots=True)
class Mine:
    """One line of the list."""

    at: float  # when it was proposed, in seconds since 1970
    what: str  # "task", "REXX program"
    system: str
    state: str  # as its own answers say it: "waits for your yes", "at work"
    order: str  # the whole line that shows it
    about: str = ""  # how the user's own words begin


def order(message: str, systems: Sequence[str], programs: Collection[str], owner: str, goals: bool = False) -> tuple[job_orders.Call, ...] | str | None:
    """What to ask the connectors when the newest message is this order, for the user with the tag `owner`, who may order on `systems`; on
    `programs` of them programs are written. Nothing for a user who may order nowhere, and None for every other message."""
    lines = job_orders.said(message.splitlines())
    words = job_orders.plain(lines[0]) if len(lines) == 1 else ""
    found = job_orders.taking(_FORM, systems).fullmatch("MY TASKS" if goals and (words == "/TASKS" or _HEBREW.fullmatch(words)) else words)
    if found is None:
        return None
    there = [one for one in systems if found["system"] in (None, one.upper(), bare(one))]
    if systems and not there:
        return job_orders.NOT_THERE.format(system=found["system"], systems=", ".join(systems))
    return tuple(job_orders.Call(one, request) for one in there for request in (
        *([{"action": "program-mine", "owner": owner}] if one in programs else []), {"action": "jobs"}))


def answer(replies: Sequence[tuple[job_orders.Call, Mapping[str, Any] | str]], goals: Sequence[Mine] | None, at: str) -> tuple[str, list[str]]:
    """The whole answer and the orders that it offers, from what each connector replied, or what is said in its place. `goals` is None
    when they could not be read. What is not in the list is said, but of a system with a task in it not that no job is kept there."""
    mine, jobs, marks = list(goals or ()), [], []
    unread = [NO_GOALS] if goals is None else []
    notes, no_job = [MORE_GOALS] if len(mine) >= GOALS_LISTED else [], dict[str, str]()
    for call, reply in replies:
        if isinstance(reply, str):
            unread.append(reply if reply in (job_orders.DRY_RUN, job_orders.NO_TIME) else job_orders.NO_ANSWER_READ.format(system=call.system))
            continue
        shows = "result of program {} on {}" if call.about_program else "result of {} on {}"
        rows = [Mine(row["at"], row["what"], call.system, row["state"], shows.format(row["id"], call.system), row.get("about", ""))
                for row in reply.get("rows") or ()]
        if call.about_program:
            mine += rows
            unread += [job_orders.told(program_orders.sentences(reply), call.system)] if reply.get("rows") is None else []
            continue
        jobs += rows[:JOBS_MOST]
        if rows:
            marks.append(job_orders.READ_MARK.format(marker=ZOS_OBSERVATION_MARKER, system=bare(call.system), what="jobs", at=at))
        if len(rows) > JOBS_MOST:
            notes.append(REST.format(system=call.system))
        elif reply.get("rows") is None:
            notes.append(job_orders.told(reply["text"], call.system))
        elif not rows:
            no_job[call.system] = job_orders.told(reply["text"], call.system)
    notes += [text for system, text in no_job.items() if all(one.system != system for one in mine)]
    mine.sort(key=lambda one: one.at, reverse=True)
    jobs.sort(key=lambda one: one.at, reverse=True)
    parts = ["\n".join(dict.fromkeys(marks))] if marks else []
    if mine:
        parts += [YOURS, table(mine)]
    elif not unread:
        parts.append(NONE)
    if jobs:
        parts += [JOBS, table(jobs)]
    # A button of the docs Pipe takes a system alone, and `job_orders.place` finds the account in this list.
    return "\n\n".join([*parts, *notes, *dict.fromkeys(unread)]), [bare(one.order) for one in mine[:OFFERED_MOST]]


def table(rows: Sequence[Mine], heads: Sequence[str] = _HEADS) -> str:
    """The rows as a table, without the column for a user's words where there are none."""
    lines = [tuple(heads), ("---",) * len(heads), *(
        (f"{datetime.fromtimestamp(one.at, UTC):%Y-%m-%d %H:%M}", f"{one.what} on {one.system}", _as_it_stands(one.about), one.state, f"`{one.order}`")
        for one in rows)]
    asked = any(one.about for one in rows)
    return "\n".join(f"| {' | '.join(line if asked else line[:2] + line[3:])} |" for line in lines)


def _as_it_stands(text: str) -> str:
    """A user's words in a cell, none of which can be a sign of the page: a link, a picture, another column. A table reads a bar behind two
    backslashes as another column, so a blank stands between a backslash of the user's and a bar. The page lays a cell out from left to
    right, so words with Hebrew among them are set apart as a line that is read from right to left."""
    fence = "`" * (1 + max(map(len, re.findall("`+", text)), default=0))
    if has_hebrew(text):
        text = f"\N{RIGHT-TO-LEFT ISOLATE}{text}\N{POP DIRECTIONAL ISOLATE}"
    return f"{fence} {text} {fence}".replace("\\|", "\\ |").replace("|", "\\|") if text else ""
