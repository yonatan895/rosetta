"""The languages in which programs can be written, one module each (ADR-0028). One more is its module with a `LANGUAGE`, its file of steps, and
its place in `KNOWN` here and in `LANGUAGES` of `zos_jobs/form.py`."""

from __future__ import annotations

from rosetta.coding_loop.language import Language
from rosetta.coding_loop.languages import clist, cobol, hlasm, java, jcl, rexx

KNOWN = {one.name: one for one in (rexx.LANGUAGE, hlasm.LANGUAGE, jcl.LANGUAGE, clist.LANGUAGE, cobol.LANGUAGE, java.LANGUAGE)}


def language(name: str) -> Language:
    """`KeyError` for a language that is not in the table."""
    return KNOWN[name]
