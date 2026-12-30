# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Programs by IBM's COBOL compilers for the Language Environment (COBOL/370 to Enterprise COBOL 4) told as COBOL (ADR-0030).

One compiler makes its code by fixed patterns, and each module here knows some of them. What none of them knows stays an
instruction with a `?` in its place. The patterns were learned from open programs with their source.

program   the head of a program, its options, tables, data areas and files
disasm    an instruction in the form that the others use
flow      which instructions are reached, and what the registers hold there
values    values and fields: how the instructions move, pack and compute them
lift      from instructions to effects: stores, calls, conditions
runtime   what the routines of the run-time library do that the code calls
cics, sql the calls that stand for EXEC CICS and EXEC SQL
known     first values, and what is stored right in front of a place
limit     how long the reading may take, and what is said when the time is over
shape     from effects to IF, PERFORM, READ AT END and paragraphs
render    the statements as lines
head      the lines about files, areas and fields
views     the overview, a part, and the place of an error
"""

from __future__ import annotations

import gc
import time
from collections.abc import Callable

from rosetta.program_reader import bounds
from rosetta.program_reader.enterprise_cobol import limit, module, program, views
from rosetta.program_reader.load_module import Module, Section


def is_yours(m: Module, s: Section) -> bool:
    return s.length >= program.HEAD and program.begins(m.text, s.at)


def told[T](m: Module, s: Section, ask: Callable[[views.Compiled], T], at: int | None = None, until: float | None = None) -> T | None:
    """What the programs of a section, read as COBOL, answer to a question. `at`: an offset in it whose operands the question is about.
    `until`: the time after which it is told as far as it was read, with what is missing.
    None: this reader does not understand the section or fails on the question, and the general text has to do."""
    own = module.Module("load module")
    own.text, own.instruction, own.hides = bytearray(m.text), m.instruction, m.hides
    own.sections = [module.Section(one.name, one.at, one.length, "CM" if one.common else "SD") for one in m.sections.values()]
    own.sections += [module.Section(name, place, 0, "LR") for name, place in m.labels.values()]
    own.relocs = {c.at: c.length for c in m.constants}
    own.names = {c.at: m.externals[c.to] for c in m.constants if c.to in m.externals}
    try:
        return ask(views.Compiled(own, s.at, s.length, at, 0 if until is None else max(until - time.monotonic(), 1e-6)))
    except MemoryError:
        if (making := bounds.complete()) is not None:
            making.short = True
    except (Exception, limit.TimeUp):  # noqa: BLE001, S110 - whatever a damaged program leads to, there is an answer
        pass
    gc.collect()  # what was made up to here takes the room that the general text needs
    return None
