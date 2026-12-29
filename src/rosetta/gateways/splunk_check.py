"""The template check command (ADR-0015 D3): `python -m rosetta.gateways.splunk --check-templates
FILE`, for the person or coding agent writing Splunk search templates. It reads candidate
templates, needs no gateway, restart or deploy, reports each template's first fault with the place
in the search, and prints each right one's composed search. With `--run`, in the gateway pod, it
runs each example once as the token user, one at a time inside the deployed caps, and prints the rows
and seconds; `--compare` also runs a slow form of the same name and prints the rows lost or added.
The linter, the composer and the client are the gateway's own (splunk.py). Search text and rows go
to standard output only, never to a log."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import os
import re
import sys
import time
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from rosetta.gateways import smf, splunk, splunk_file
from rosetta.gateways.common import ToolContext, sub_hash
from rosetta.gateways.config_file import GatewayConfigError, GatewayError, Limits
from rosetta.gateways.splunk_probe import EXAMPLE_PACE_S
from rosetta.mcp.tool_auth import Principal

if TYPE_CHECKING:
    from rosetta.agent.splunk_tool import SiteOffer

SHOWN_ROWS: Final = 20
# A field counts as indexed when the index knows it for this share of the events that hold it. Two
# searches are never of one moment: on a busy feed events arrive and leave the window between them.
INDEXED_SHARE: Final = 0.9
_CALLER: Final = Principal(sub="template-check")
# What to do about a fault, by a part of its message.
_HINTS: Final[Mapping[str, str]] = {
    "tstats template may not call a macro": "Write the macro's text in the pipeline, or use an ordinary template.",
    ".tstats": 'The form is "tstats": {"where": [{"field": "F", "values": ["A"]}, {"field": "G", "param": "g"}], '
               '"by": ["H"]}; the gateway writes the command, the index and the time.',
    "refused command": "This command can write, or read outside the indexes the gateway sets. Most join and "
                       "append searches can be one search over several indexes with stats ... BY.",
    "subsearch": "A search in square brackets runs outside the gateway's index and time. Use one search over "
                 "several indexes with stats ... BY.",
    "index or a time bound": "The gateway writes the index and the time range. Name the index in \"indexes\", and "
                             "leave earliest and latest to the caller.",
    "inside double quotes": 'Write field="{name}", so that a value can never add to the search.',
    "undeclared parameter": 'Each {name} in the search needs an entry in "params".',
    "unused parameters": 'Use each parameter as {name} in the search, or take it out of "params".',
    "backslash": "Splunk reads a backslash outside quotes in ways the check cannot follow.",
    "unknown keys": "Check the spelling; the keys are listed in docs/team-tools.md#splunk-gateway.",
    "templates to the agent": "The number is the site's: splunk.max_templates in its limits file, which both pods and this "
                              "command read as TOOL_RESEARCH_MAX_SPLUNK_TEMPLATES. After adding templates, run the tool qualification again for each model.",
    "outside allowed_macros": "Add the macro to backend.allowed_macros, or write its text in the search.",
    "outside allowed_indexes": "Add the index to backend.allowed_indexes, if the token user may read it.",
    "example": 'Give a value for each required parameter, and "earliest" and "latest" such as "-4h" and "now".',
}
_CODES: Final[Mapping[str, str]] = {
    "invalid_arguments": "it does not take the example's values: compare max_window_s and the required parameters",
    "search_refused": "Splunk refused the search or could not finish it",
    "upstream_timeout": "the search did not end within backend.timeout_s",
    "upstream_too_large": "the result is larger than backend.max_response_bytes",
    "upstream_protocol": "no rows were found where backend.result_path says they are",
    "upstream_refused": "Splunk refused the token",
    "upstream_unavailable": "Splunk could not be reached",
}


class Unreadable(Exception):
    """The input cannot be used; the message is for the person at the terminal."""


@dataclasses.dataclass
class Candidate:
    label: str
    doc: object
    template: splunk.Template | None = None


def _say(text: str = "", indent: int = 0) -> None:
    """One line of printable ASCII: nothing a file or Splunk holds can drive the terminal."""
    print(" " * indent + "".join(c if " " <= c <= "~" else "?" for c in text))


def _json(text: str, name: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise Unreadable(f"{name} is not JSON: {exc.msg}, line {exc.lineno} column {exc.colno}") from None
    except RecursionError:
        raise Unreadable(f"{name} is nested too deeply") from None


def _text(path: str) -> str:
    try:
        return sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise Unreadable(f"{path} is not a readable UTF-8 file") from None


def read_candidates(path: str) -> tuple[list[Candidate], dict[str, Any] | None]:
    """The templates of a gateway configuration, an object with "templates", a list, one template,
    or a directory of *.json files that each hold one of these; and the `backend` section when
    the input is a whole configuration."""
    if path != "-" and Path(path).is_dir():
        found: list[Candidate] = []
        for file in sorted(Path(path).glob("*.json")):
            inner, _ = read_candidates(str(file))
            found += [dataclasses.replace(c, label=f"{file.name}: {c.label}") for c in inner]
        if not found:
            raise Unreadable(f"{path} holds no *.json file")
        return found, None
    doc = _json(_text(path), "standard input" if path == "-" else path)
    backend = doc.get("backend") if isinstance(doc, dict) else None
    holder = backend if isinstance(backend, dict) else doc
    if isinstance(holder, dict) and "templates" in holder:
        docs = holder["templates"]
    else:
        docs = [holder] if isinstance(holder, dict) else holder
    if not isinstance(docs, list) or not docs:
        raise Unreadable("the input holds no template")
    named = [d.get("name") if isinstance(d, dict) else None for d in docs]
    labels = [f"template {i} ({n})" if isinstance(n, str) else f"template {i}" for i, n in enumerate(named, 1)]
    return ([Candidate(label, d) for label, d in zip(labels, docs, strict=True)],
            backend if isinstance(backend, dict) else None)


def bounds_from(backend: Mapping[str, Any]) -> splunk.SplunkBackend:
    """The settings around the templates, checked as the gateway does, without its templates."""
    indexes = backend.get("allowed_indexes")
    stub = {"name": "check", "description": "check", "search": "", "indexes": indexes[:1] if isinstance(indexes, list) else []}
    return splunk_file.backend_from_doc({**backend, "templates": [stub]})


def assumed_bounds(candidates: Sequence[Candidate]) -> splunk.SplunkBackend:
    """Default caps, and every index and macro the templates name taken as allowed."""
    texts = [json.dumps(c.doc) for c in candidates]
    indexes: set[str] = set()
    for c in candidates:
        doc = c.doc if isinstance(c.doc, dict) else {}
        params = doc.get("params")
        lists = [doc.get("indexes"), *(p.get("values") for p in (params.values() if isinstance(params, dict) else ())
                                       if isinstance(p, dict) and p.get("type") == "index")]
        indexes |= {i for names in lists if isinstance(names, list) for i in names if isinstance(i, str)}
    macros = {m for text in texts for m in re.findall(r"`([A-Za-z0-9_][A-Za-z0-9_.:-]{0,79})", text)}
    return splunk.SplunkBackend(base_url="https://offline.invalid", allowed_indexes=tuple(sorted(indexes)) or ("none",),
                                templates=(), allowed_macros=tuple(sorted(macros)))


def _excerpt(search: str, at: int) -> None:
    start = max(0, at - 40)
    lead = "... " if start else ""
    _say(f"{lead}{search[start:at + 40]}{' ...' if at + 40 < len(search) else ''}", 6)
    _say(" " * (len(lead) + at - start) + "^", 6)


def _fault(message: str, doc: object = None, at: int | None = None) -> None:
    _say(message, 4)
    search = doc.get("search") if isinstance(doc, dict) else None
    if at is not None and isinstance(search, str):
        _excerpt(search, at)
    hint = next((hint for part, hint in _HINTS.items() if part in message), None)
    if hint:
        _say(hint, 4)


def check(candidate: Candidate, backend: splunk.SplunkBackend) -> bool:
    """Build the template as the gateway would; print its first fault when it cannot."""
    try:
        candidate.template = splunk_file.template_from_doc(
            candidate.doc, 0, allowed_indexes=backend.allowed_indexes, max_window_s=backend.max_window_s,
            max_rows=backend.max_rows, allowed_macros=backend.allowed_macros, where=candidate.label)
    except GatewayConfigError as exc:
        _say(f"{candidate.label}: NOT RIGHT")
        _fault(str(exc), candidate.doc, getattr(exc, "at", None))
        return False
    return True


def example_args(template: splunk.Template) -> tuple[dict[str, Any], bool]:
    """The arguments to compose with, and whether some were made up for want of an example."""
    args: dict[str, Any] = dict(template.example)
    made_up = {"identifier": "SAMPLE", "mvs_name": "SAMPLE", "mvs_dataset": "SAMPLE.NAME"}
    missing = [p for p in template.params if p.name not in args and p.default is None]
    for param in missing:
        args[param.name] = (param.minimum if param.kind == "integer"
                            else param.values[0] if param.values else made_up[param.kind])
    return args, bool(missing)


def _context() -> ToolContext:
    return ToolContext(gateway="splunk", principal=_CALLER, request_id=uuid.uuid4().hex,
                       sub_hash=sub_hash(_CALLER.sub), limits=Limits())


def _planner_line(backend: splunk.SplunkBackend, template: splunk.Template) -> SiteOffer | str:
    """The offered template as the agent reads it, or the check it fails there."""
    from rosetta.agent.splunk_tool import NotOffered, site_offer

    client = splunk.SplunkMcpClient(dataclasses.replace(backend, ca_file=None, templates=(template,)), "check")
    (tool,) = splunk.agent_template_tools(client)
    try:
        return site_offer(tool.name, {"description": tool.description, "inputSchema": tool.input_schema,
                                      "_meta": tool.meta})
    except NotOffered as exc:
        return str(exc)


def show(candidate: Candidate, backend: splunk.SplunkBackend, *, many: bool = False) -> bool:
    """Print the composed search, and what the agent's planner reads of an offered template: with
    `many` offered, also its short line."""
    template = candidate.template
    if template is None:
        return False
    _say(f"{candidate.label}: OK")
    args, made_up = example_args(template)
    pasted = dataclasses.replace(backend, attribution_comment=False, search_prefix=False)
    spl, _ = splunk.compose_spl(pasted, template, args, _context())
    _say(f"The search, ready to paste into Splunk ({'made-up values: add an example' if made_up else 'its example'}):", 4)
    _say(spl, 6)
    if template.offer_to_agent:
        offer = _planner_line(backend, template)
        if isinstance(offer, str):
            _say(f"The agent would not offer this template: its own check refuses what the gateway lists ({offer}).", 4)
            return False
        _say("The planning prompt will say:", 4)
        _say(offer.line().strip(), 6)
        if many:
            _say("or, when it does not fit the question as well as others, only:", 4)
            _say(offer.short_line().strip(), 6)
    return True


@dataclasses.dataclass(frozen=True)
class Ran:
    rows: list[Mapping[str, Any]] | None
    capped: bool = False


async def _run(client: splunk.SplunkMcpClient, template: splunk.Template, args: Mapping[str, Any], what: str,
               *, shown: bool = True) -> Ran:
    """One composed search, timed. Its rows, or None after printing why there are none."""
    deadline = asyncio.get_running_loop().time() + client.backend.timeout_s
    began = time.monotonic()
    try:
        spl, most = splunk.compose_spl(client.backend, template, args, _context())
        async with asyncio.timeout_at(deadline):
            output = splunk.result_output(client.backend, await client.run_query(spl, deadline), most)
    except (GatewayError, TimeoutError) as exc:
        code = exc.code if isinstance(exc, GatewayError) else "upstream_timeout"
        _say(f"{what}: NO ANSWER after {time.monotonic() - began:.1f} s: {_CODES.get(code, code)}", 4)
        return Ran(None)
    took = time.monotonic() - began
    if output.rows is None:
        _say(f"{what}: {took:.1f} s, a text answer (backend.result_source is text)", 4)
        _say(json.dumps(output.text)[:2000], 6)
        return Ran(None)
    rows, capped = list(output.rows), len(output.rows) >= most
    if not shown:
        return Ran(rows, capped)
    _say(f"{what}: {len(rows)} rows in {took:.1f} s" + (f" (the cap of {most}: more may match)" if capped else ""), 4)
    return Ran(rows, capped)


def _print_rows(rows: Sequence[str]) -> None:
    for row in rows[:SHOWN_ROWS]:
        _say(row, 6)
    if len(rows) > SHOWN_ROWS:
        _say(f"... and {len(rows) - SHOWN_ROWS} more", 6)


def _compare(fast: Ran, slow: Ran, latest: object) -> bool:
    """Print the rows the two forms do not share, counting repeats; True when they are the same."""
    if fast.rows is None or slow.rows is None or fast.capped or slow.capped:
        _say("The two forms could not be compared: both must answer below the row cap. Shorten the example's window.", 4)
        return False
    ours, theirs = (Counter(json.dumps(row, sort_keys=True) for row in ran.rows or ()) for ran in (fast, slow))
    for title, rest in (("LOST (in the slow form only)", theirs - ours), ("ADDED (not in the slow form)", ours - theirs)):
        if rest:
            _say(f"{rest.total()} rows {title}:", 4)
            _print_rows(sorted(rest.elements()))
    if ours != theirs:
        if latest == "now":
            _say('Events may have arrived between the two searches: try again with "latest": "-10m" in the example.', 4)
        return False
    _say(f"The slow form gives the same {len(slow.rows)} rows.", 4)
    return True


async def _count(client: splunk.SplunkMcpClient, template: splunk.Template, filters: Sequence[splunk_file.CountFilter],
                 window: Mapping[str, Any], what: str, *, by_index: bool) -> int | None:
    """How many events of the window pass `filters`: counted from Splunk's index alone (tstats), or by
    an ordinary search, which reads the events and so knows every field. None after saying why
    there is no number."""
    terms = " ".join(one.spl({}) for one in filters)
    asked = dataclasses.replace(
        template, params=(), count=splunk_file.IndexedCount(tuple(filters), ()) if by_index else None,
        search="" if by_index else f"{terms} | stats count")
    await asyncio.sleep(EXAMPLE_PACE_S)
    ran = await _run(client, asked, window, what, shown=False)
    if ran.rows is None:
        return None
    try:
        return int(ran.rows[0]["count"]) if ran.rows else 0
    except (KeyError, TypeError, ValueError):
        _say(f"{what}: NO ANSWER: the row holds no count", 4)
        return None


def _short(pair: tuple[int, int]) -> bool:
    counted, held = pair
    return counted < held * INDEXED_SHARE


async def _indexed(client: splunk.SplunkMcpClient, template: splunk.Template, args: Mapping[str, Any]) -> bool:
    """Whether Splunk indexes each field a counting template uses, on the events that template
    counts: per index of the template, the count from the index is compared with an ordinary search's
    over the example's window. The template's own count cannot tell, since a filter over a field that is not
    indexed finds nothing. A field may be indexed on other records of the same index only, so
    each is tested within the filters that require a value; an excluding filter is tested by
    the presence of its field, since an example without a failure would leave nothing to compare."""
    if template.count is None:
        return True
    window = {**{k: args[k] for k in ("earliest", "latest") if k in args}, "rows": 1}
    given = {p.name: str(args.get(p.name, p.default)) for p in template.params}
    needed = [dataclasses.replace(one, values=one.values or (given[one.param or ""],), param=None)
              for one in template.count.where if not one.negated]
    excluding = {one.field for one in template.count.where if one.negated}
    present = [f for f in dict.fromkeys([*(one.field for one in template.count.where if one.negated), *template.count.by])
               if f not in {one.field for one in needed}]
    found: set[str] = set()
    good = True

    async def both(index: str, filters: Sequence[splunk_file.CountFilter], what: str) -> tuple[int, int] | None:
        one_index = dataclasses.replace(template, indexes=(index,))
        counted = await _count(client, one_index, filters, window, f"{what} in {index}", by_index=True)
        held = await _count(client, one_index, filters, window, f"{what} in {index}, events", by_index=False)
        return None if counted is None or held is None else (counted, held)

    for index in template.indexes:
        base = await both(index, needed, "The required filters") if needed else (0, 0)
        if base is None:
            good = False
            continue
        if _short(base):
            good = False
            blamed = [needed[0].field] if len({one.field for one in needed}) == 1 else []
            for name in dict.fromkeys(one.field for one in needed) if not blamed else ():
                rest = await both(index, [one for one in needed if one.field != name], f"The filters without {name}")
                if rest is not None and rest[1] and not _short(rest):
                    blamed.append(name)
            names = " and ".join(blamed) or "one or more of " + ", ".join(dict.fromkeys(one.field for one in needed))
            _say(f"{names} in {index} is NOT an indexed field on the events this template is about: {base[1]} events pass "
                 f"the required filters and the template sees {base[0]} of them. Use an ordinary template, or ask the "
                 "Splunk owner to index it.", 4)
            continue
        if base[1]:
            found |= {one.field for one in needed}
        for name in present:
            pair = await both(index, [*needed, splunk_file.CountFilter(name)], f"The field {name}")
            if pair is None:
                good = False
            elif _short(pair):
                good = False
                effect = ("an excluding filter over it finds nothing" if name in excluding else
                          f"counting by it puts them under {splunk_file.COUNT_NO_VALUE}")
                _say(f"{name} in {index} is NOT an indexed field on the events this template is about: {pair[1]} of them "
                     f"hold it and the index knows it for {pair[0]}, so {effect}. Use an ordinary template, or ask "
                     "the Splunk owner to index it.", 4)
            elif pair[1]:
                found.add(name)
                lacking = await _count(client, dataclasses.replace(template, indexes=(index,)),
                                       [*needed, splunk_file.CountFilter(name, negated=True)], window,
                                       f"Events without {name} in {index}", by_index=True)
                good = good and lacking is not None
                _say(f"{name} in {index}: indexed" + (
                    f"; {lacking} of {lacking + pair[0]} events that pass the required filters have no {name} in the index, and "
                    + ("the template leaves them out" if name in excluding else f"count under {splunk_file.COUNT_NO_VALUE}")
                    if lacking else ""), 4)
    unknown = [name for name in dict.fromkeys([*(one.field for one in needed), *present]) if name not in found]
    if good and unknown:
        good = False
        _say(f"{', '.join(unknown)}: no event of the example's window that passes the required filters is known to hold it, "
             "so whether it is indexed is not known. Check the spelling, or change the example.", 4)
    return good


async def run_examples(client: splunk.SplunkMcpClient, templates: Sequence[splunk.Template],
                       slow: Mapping[str, splunk.Template]) -> bool:
    """Each example once, one at a time and paced, after the gateway's own start-up check; each slow
    form is compared, or named as not compared."""
    try:
        try:
            await splunk.check_backend(client)
        except splunk.BackendCheckError as exc:
            _say(f"The gateway's start-up check refuses these templates or this Splunk: {exc.reason}"
                 + (f" (macro {exc.macro})" if exc.macro else ""))
            return False
        good = True
        uncompared = dict(slow)
        for template in templates:
            args, made_up = example_args(template)
            if made_up:
                _say(f'{template.name}: NOT RUN, it needs an "example" with a value for each required parameter')
                good = False
                continue
            _say(f"{template.name}:")
            await asyncio.sleep(EXAMPLE_PACE_S)
            ran = await _run(client, template, args, "The search")
            _print_rows([json.dumps(row) for row in ran.rows or ()])
            good = await _indexed(client, template, args) and good and ran.rows is not None
            if (other := uncompared.pop(template.name, None)) is not None:
                await asyncio.sleep(EXAMPLE_PACE_S)
                names = {p.name for p in other.params} | set(splunk_file.BUILTIN_PARAMS)
                same = {"earliest": template.default_earliest, **{k: v for k, v in args.items() if k in names}}
                good = _compare(ran, await _run(client, other, same, "The slow form"), args.get("latest", "now")) and good
            elif slow:
                _say("Not compared: --compare holds no slow form of this name.", 4)
        for name in uncompared:
            _say(f"{name}: the slow form was NOT COMPARED: no template of this name was run. Give both the same name.")
        return good and not uncompared
    finally:
        await client.aclose()


def _checked(candidates: Sequence[Candidate], backend: splunk.SplunkBackend, most: int, *, shown: bool) -> bool:
    from rosetta.agent.splunk_tool import SITE_FULL_LINES

    good = True
    many = sum(isinstance(c.doc, dict) and c.doc.get("offer_to_agent") is True for c in candidates) > SITE_FULL_LINES
    for candidate in candidates:
        good = check(candidate, backend) and (not shown or show(candidate, backend, many=many)) and good
    built = [(i, c.template) for i, c in enumerate(candidates) if c.template is not None]
    for fault in splunk_file.template_set_faults(built, backend.allow_unverified_macros, most):
        for i, candidate in enumerate(candidates):
            fault = fault.replace(f"backend.templates[{i}]", candidate.label)
        _fault(f"Together: {fault}")
        good = False
    return good


def _say_smf_names() -> None:
    """Where the deployed SMF names leave something out (the SMF 30 job number or system, the names the searches over
    data set use need, whether a VSAM open succeeded), say what the agent's searches then cannot show."""
    path = os.environ.get(smf.NAMES_FILE_ENV, "")
    try:
        given = json.loads(Path(path).read_text(encoding="utf-8")) if path else {}
    except (OSError, ValueError):
        return   # the gateway's own start says what is wrong with that file
    if not isinstance(given, dict) or not all(isinstance(block, dict) for block in given.values()):
        return
    names = given.get("smf30")
    if isinstance(names, dict) and "job_number" not in names:
        _say("The built-in SMF 30 searches work, but their rows show no job number, so two runs of one job look alike: "
             "add job_number=<the field that holds SMF30JNM> to TOOL_RESEARCH_SPLUNK_SMF30.")
    if isinstance(names, dict) and "system" not in names:
        _say("The built-in SMF 30 searches do not show on which z/OS system a job ran: where there are several, add "
             "system=<the field that holds SMF30SID> to TOOL_RESEARCH_SPLUNK_SMF30.")
    if (missing := smf.not_offered(given)) is not None:
        _say(missing)
    elif "smf62_64" in given and "opened" not in given["smf62_64"]:
        _say("The searches over data set use work, but every VSAM row says vsam_open_unconfirmed: add opened=<the field "
             "that says whether the open succeeded> to TOOL_RESEARCH_SPLUNK_SMF62_64, and opened_value=<what it holds "
             "when it did> unless that is 1.")


def main(argv: Sequence[str]) -> int:
    """0: every template is right (and ran, and lost no row); 1: at least one is not; 2: the
    input or the environment cannot be used."""
    from rosetta.agent.splunk_tool import MAX_ROWS

    parser = argparse.ArgumentParser(prog="python -m rosetta.gateways.splunk")
    parser.add_argument("--check-templates", metavar="FILE", required=True,
                        help="a gateway configuration, a list of templates, one template, a directory of them, or -")
    parser.add_argument("--config", metavar="FILE", help="take the allowed indexes, macros and caps from this "
                        "gateway configuration (default: the input's own, else GATEWAY_CONFIG_FILE)")
    parser.add_argument("--run", action="store_true", help="also run each example (in the gateway pod)")
    parser.add_argument("--compare", metavar="FILE", help="with --run: slow forms, by the same names, whose rows must be equal")
    args = parser.parse_args(list(argv))
    if (args.compare and not args.run) or (args.run and args.config):
        parser.error("--compare needs --run, and --run always uses the deployed configuration")
    client: splunk.SplunkMcpClient | None = None
    try:
        most = splunk.agent_templates_max(os.environ)
        candidates, own = read_candidates(args.check_templates)
        slow = read_candidates(args.compare)[0] if args.compare else []
        deployed: str = args.config or os.environ.get("GATEWAY_CONFIG_FILE", "")
        if args.run:
            client = splunk.build_gateway().client
            backend, source = client.backend, "the deployed configuration"
        elif args.config or (own is None and deployed):
            doc = _json(_text(deployed), deployed)
            backend = bounds_from(doc.get("backend", {}) if isinstance(doc, dict) else {})
            source = deployed
        elif own is not None:
            backend, source = bounds_from(own), "the input's own backend section"
        else:
            backend, source = assumed_bounds(candidates), ""
    except Unreadable as exc:
        _say(f"Cannot check: {exc}")
        return 2
    except GatewayConfigError as exc:
        _say(f"Cannot check: the settings around the templates are not right: {exc}")
        return 2
    if source:
        _say(f"Checked against {source}.")
    else:
        _say("Checked without a gateway configuration: the caps are the defaults, and whether the gateway may "
             "search these indexes and macros is NOT checked (--config FILE checks it).")
    if any("`" in json.dumps(c.doc) for c in candidates) and not args.run:
        _say("Macro definitions are NOT read here: the gateway reads them at its start, and --run does.")
    _say_smf_names()
    good = _checked(candidates, backend, most, shown=True)
    if not args.run and any(c.template is not None and c.template.count is not None for c in candidates):
        _say("Whether Splunk indexes the fields of a tstats template is NOT checked here; --run checks it. Over a "
             "field that is not indexed a filter finds nothing, an excluding one too, and that looks like an empty result.")
    if slow:
        good = _checked(slow, backend, most, shown=False) and good
    built = [c.template for c in candidates if c.template is not None]
    _say(f"{len(built)} of {len(candidates)} templates are right.")
    if marked := sum(t.offer_to_agent for t in built):
        _say(f"{marked} are marked for the agent; the site's number is {most} ({splunk_file.AGENT_TEMPLATES_ENV}).")
        if backend.max_rows > MAX_ROWS:
            _say(f"The agent asks for at most {MAX_ROWS} rows of each, fewer than backend.max_rows ({backend.max_rows}) allows.")
    if client is not None and good:
        compared = {c.template.name: c.template for c in slow if c.template is not None}
        client.backend = dataclasses.replace(backend, templates=(*built, *compared.values()))
        good = asyncio.run(run_examples(client, built, compared))
    elif client is not None:
        _say("Nothing was run: correct the templates first.")
    return 0 if good else 1
