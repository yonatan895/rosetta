"""The languages in which programs can be written, one module each (ADR-0028). One more is its module with a `LANGUAGE`, its file of steps, and
its row in `LANGUAGES` of `zos_jobs/form.py`."""

from __future__ import annotations

from importlib import import_module

from rosetta.coding_loop.language import Language
from rosetta.zos_jobs.form import LANGUAGES


def language(name: str) -> Language:
    """`KeyError` for a language that is not in the table."""
    if name not in LANGUAGES:
        raise KeyError(name)
    found: Language = import_module(f"{__name__}.{name}").LANGUAGE
    return found
