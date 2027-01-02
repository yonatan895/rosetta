# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What a read made for a tool of the site gives that tool: the fields of the contract (site_tools/contract.py), as data (ADR-0036).

Of z/OS the connector hands them over itself, the same over FTP and z/OSMF (mcp/read_rows.py); the two gateways answer in JSON.
Nothing is taken out of a text that was written for a reader. `why` comes from the one table below, which holds every code of each
source, and `told` is a fixed sentence of ours or the gateway's. An answer that is not as the contract has it is none."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from types import MappingProxyType
from typing import Any, Final

from rosetta.agent.elsewhere import NAME_KEPT, NOT_ASKED
from rosetta.agent.gitlab_tool import CONTINUED, READ_FILE, GitLabObservation, gitlab_request
from rosetta.agent.source_result import CUT_FOR, DATA, SourceRead, SourceResult, gateway_body
from rosetta.agent.splunk_explore import REFUSED_AFTER_COUNT, REQUEST_REFUSED, ExploreObservation
from rosetta.agent.splunk_tool import GATEWAY_ROW_CAP_LINE, SplunkObservation
from rosetta.retrieve.query import SearchHit
from rosetta.site_map import SiteMap
from rosetta.site_tools import contract
from rosetta.zos_systems import ARGUMENT, TurnSystems

_NO_ANSWER: Final = ("timeout", "unauthorized", "upstream_error", "busy", "rate_limited", "upstream_refused", "upstream_unavailable")
# By source: a code -> why. "timeout" is a source that did not answer in its own time; where the call's time ended, no code comes.
WHY_OF: Final[Mapping[str, Mapping[str, str]]] = MappingProxyType({
    "zos": {
        **dict.fromkeys(("not_found", "not_readable", "not_cataloged", "not_on_spool"), "not_readable"),
        **dict.fromkeys(("denied", "invalid_request", "names_held", NOT_ASKED, NAME_KEPT, "not_in_code_page", "programs_not_read", "java_not_read",
                         "no_program_map", "dry_run", "no_target"), "refused"),
        **dict.fromkeys(("is_library", "not_text", "not_a_program", "not_java", "is_directory", "not_a_directory", "not_a_file",
                         "file_not_text"), "wrong_kind"),
        "not_online": "not_online",
        **dict.fromkeys(("program_too_large", "java_too_large"), "limit"),
        **dict.fromkeys(("timeout", "logon_failed", "tls_error", "jes_unavailable", "not_configured", "unauthorized", "tool_error",
                         "upstream_error", "program_not_whole", "java_damaged"), "unavailable"),
    },
    "splunk": {
        **dict.fromkeys(("invalid_arguments", REQUEST_REFUSED), "refused"),
        REFUSED_AFTER_COUNT: "too_wide", "upstream_too_large": "limit",
        **dict.fromkeys((*_NO_ANSWER, "search_refused"), "unavailable"),
    },
    "gitlab": {
        **dict.fromkeys(("invalid_arguments", "project_not_allowed"), "refused"),
        "not_found": "not_readable", "binary_content": "wrong_kind", "upstream_too_large": "limit",
        **dict.fromkeys(_NO_ANSWER, "unavailable"),
    },
})
# In place of the sentence that tells a person to name the system.
LOOK_NOT_MADE: Final = (
    "this name was neither given to the tool nor found by one of its reads, and names were refused a short time ago, so it was not looked for")

# Of the site map, where no system comes of it.
NO_MAP: Final = "this site has no site map"
NOT_IN_MAP: Final = "the site map has no system of this name"
NOT_SAID: Final = "the question does not say which system is meant"


def no_answer(why: str, told: str = "") -> dict[str, Any]:
    return {"ok": False, "why": why, "whole": False, "told": " ".join(told.split())[:contract.TOLD_MAX]}


def answer(asked: SourceRead, seen: SourceResult | Sequence[SearchHit], schemas: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """The answer of a read that was made: `seen` what this process made of it, for the manuals the passages found."""
    name, told = asked.tool, ""
    if not isinstance(seen, SourceResult):
        found: dict[str, Any] = {"whole": False, "rows": [
            {"document": hit.title or hit.doc_id, "page": hit.page_label, "heading": hit.heading, "text": hit.text} for hit in seen]}
    elif not seen.has_content:
        note = seen.note if isinstance(seen, ExploreObservation) else ""
        return no_answer(WHY_OF[seen.source].get(seen.code or "", "unavailable"), LOOK_NOT_MADE if seen.code == NOT_ASKED else note or seen.failure)
    else:
        brought = asked.made_for.brought if asked.made_for is not None else None
        found = _of_gateway(asked, seen, brought or {}, schemas) if seen.source != "zos" else dict((brought or {}).get(DATA) or {})
        told = seen.note if isinstance(seen, ExploreObservation) else ""
    found.pop(CUT_FOR, None)
    read = contract.READS[name]
    if "why" in found:  # its text says that it read nothing
        return no_answer(str(found["why"]) if found["why"] in contract.WHY else "unavailable")
    if read.never_empty and found.get("rows") == []:
        return no_answer("not_readable")
    out = {"ok": True, "why": "", "told": told[:contract.TOLD_MAX], **found}
    if contract.answer_problem(name, out):
        return no_answer("unavailable")
    return out if len(json.dumps(out, ensure_ascii=False)) <= contract.ANSWER_MAX else no_answer("limit")


def of_site_map(whole: SiteMap | None, turn: TurnSystems | None, said: Sequence[str], given: Mapping[str, Any]) -> dict[str, Any]:
    """What the operator wrote of one system: its symbols, and its libraries by kind in the order of search. Nothing else of the file, such as
    other names; it is no whole answer where a library is left out because its name cannot be resolved there. `turn`: at a site with a systems file a system is taken, or refused, as for a read of
    z/OS, and one that the map lacks looks like another user's. Without that file whoever reads z/OS may ask about each system of the map."""
    name = given.get(ARGUMENT)
    if turn is not None:
        turn.wanted = True
        if (taken := turn.take(given)) is None:
            return no_answer("refused")
        name = taken[1]
    if whole is None:
        return no_answer("unavailable", NO_MAP)
    if name is None:
        meant, _ = whole.meant(said)
        if len(meant) != 1:
            return no_answer("not_one", NOT_SAID)
        name = meant[0].name
    one = next((one for one in whole.systems if name.upper() in (one.name, *one.other_names)), None)
    if one is None:
        return no_answer("not_readable", NOT_IN_MAP)
    return {"ok": True, "why": "", "told": "", "whole": not whole.leaves_out(one), "system": one.name, "symbols": dict(one.symbols), "rows": [
        {"kind": role.name, "library": library} for role in whole.roles for library in whole.libraries(role, one)]}


def rest_is_behind(asked: SourceRead, seen: SourceResult | Sequence[SearchHit]) -> bool:
    """Of a part: whether the next one brings all that it lacks, because only room or time ended it. A line that was cut, a character that
    could not be read and whatever else is missing in it come with no later part. Where the source does not say why it is a part, it is no."""
    if not isinstance(seen, SourceResult) or asked.made_for is None:
        return False
    brought = asked.made_for.brought or {}
    if seen.source == "zos":
        data = brought.get(DATA)
        return isinstance(data, Mapping) and data.get(CUT_FOR) in ("room", "time")
    # The gateway says "truncated" of rows that it left out for their size and of a text that it cut in a row, and not which.
    return seen.source == "gitlab" and (gateway_body(brought) or ({}, ""))[0].get("truncated") is False


def _of_gateway(asked: SourceRead, seen: SourceResult, brought: Mapping[str, Any], schemas: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    body, after = gateway_body(brought) or ({}, "")
    cut, rows = bool(body.get("truncated")), body.get("rows")
    given = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    if isinstance(seen, SplunkObservation):
        # What this process left out for the prompt is there, so only the gateway's own cut counts, and what a search cannot prove.
        proves = (seen if seen.outcome == "complete" else replace(seen, outcome="complete", code=None)).shortfall() is None
        return {"whole": proves and not cut and not after.endswith(GATEWAY_ROW_CAP_LINE), "rows": [{str(key): _text(value) for key, value in row.items()} for row in given]}
    assert isinstance(seen, GitLabObservation)
    if asked.tool == READ_FILE:
        text = str(body.get("text", ""))
        return {"whole": not cut, "lines": text.removesuffix("\n").split("\n") if text else []}
    # Any line of the gateway behind its rows says that there are more, and most name where they start.
    hint = after.partition("\n")[2].strip()
    match = CONTINUED.fullmatch(hint)
    goes_on = int(match[1]) if match else None
    if goes_on is not None and gitlab_request(asked.tool, {**asked.sent, "start": goes_on}, None, schemas) is None:
        goes_on = None  # behind the last start that the gateway takes
    columns = {"path": "path", "type": "type"} if asked.tool == "list_repository_tree" else {"path": "path", "first_line": "startline", "text": "data"}
    return {"whole": not cut and not hint, "next": goes_on, "rows": [{name: row.get(its) for name, its in columns.items()} for row in given]}


def _text(value: object) -> str:
    return value if isinstance(value, str) else "" if value is None else json.dumps(value, ensure_ascii=False)
