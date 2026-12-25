"""The languages in which programs can be written (ADR-0028). HLASM, JCL and Java need code of their own: each is a module here with a
`LANGUAGE` and a file of steps. The others are files that only describe a language (`*.yaml` here), as a site can describe one of its own. The deploy reads them,
and they come with the configuration of a system: `service.programs_of` puts them into `KNOWN`."""

from __future__ import annotations

from rosetta.coding_loop.language import Language
from rosetta.coding_loop.languages import hlasm, java, jcl

KNOWN = {one.name: one for one in (hlasm.LANGUAGE, jcl.LANGUAGE, java.LANGUAGE)}


def language(name: str) -> Language:
    """Of a language that a system no longer has only the name is left, with which one can still read what was written in it. No program runs in
    it, because the runs of a system have it not."""
    return KNOWN.get(name) or Language(
        name=name, title=name.upper(), tag=name, steps="", makes={}, start=lambda lines: "", call=lambda start, argument: ("", ""),
        fault=lambda lines: None, refused=lambda left: (), how="", wrote="It wrote", copies=())
