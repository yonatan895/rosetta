"""Two operator commands for the catalogue of the general Splunk search (splunk_catalogue.py), run in
the gateway pod, where the deployed configuration and token are:

`--draft-catalogue` proposes one source at a time: with no source named it lists what the allowed indexes
hold; with one it measures it and prints a source ready for the file. It reads the names of fields and how
often they occur, and never prints or keeps a value. Its searches are few, bounded and one after the other.
Nothing takes effect: the proposal holds a line that the gateway refuses until a person removes it.

`--check-catalogue` checks a written catalogue as the gateway's start would and shows what the model will
read; with `--run` it measures each claim that makes a wrong answer when it is wrong (which fields are
indexed, how many events a day) and runs each source's search with a known answer.

What is printed about a site goes to the terminal only, never to a log."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from rosetta.gateways import splunk
from rosetta.gateways.config_file import GatewayConfigError, GatewayError
from rosetta.gateways.splunk import SplunkMcpClient
from rosetta.gateways.splunk_catalogue import (
    _COLUMNS,
    _NAME_RE,
    _SELECT_VALUE_RE,
    MAX_DIGITS,
    MAX_EVENTS,
    MAX_FIELDS,
    Catalogue,
    Field,
    Source,
    _named,
    catalogue_from_doc,
    describe,
)
from rosetta.gateways.splunk_check import _CODES, INDEXED_SHARE, Unreadable, _json, _say, _text
from rosetta.gateways.splunk_compose import (
    DAY_S,
    Refused,
    Window,
    compose,
    count_spl,
    read_rows,
    shown_time,
)
from rosetta.gateways.splunk_file import SPLUNK_MAX_EVENTS, CountFilter, IndexedCount
from rosetta.gateways.splunk_probe import EXAMPLE_PACE_S

SAMPLE_EVENTS: Final = 2000
MOST_FIELDS: Final = 300
# The ages at which the draft looks for events, to propose how long they are kept.
AGES_DAYS: Final = (7, 14, 30, 60, 90, 180, 365)
# How long before now the check's windows end, so that late events do not differ between two searches,
# and the longest window in which it reads events themselves.
SETTLED_S: Final = 600
READ_WINDOW_S: Final = 900
# A key no catalogue has, so a gateway refuses the draft until a person has read it.
UNREAD: Final = "delete_this_line_when_read"

# --- what a field's name says of it -------------------------------------------------------------------

# Field names of SMF type 30 records and of common system log feeds: (the name proposed, its kind, its
# meaning). A site's own feed may use a name otherwise, so each is printed with "check this".
_KNOWN: Final[Mapping[str, tuple[str, str, str]]] = {
    "SMF30JBN": ("job", "name", "job or session name"),
    "SMF30JNM": ("job_id", "name", "JES job identifier"),
    "SMF30PGM": ("program", "name", "program name of the step"),
    # The name on EXEC PGM= and, blank outside a procedure, that on the EXEC of the procedure (z/OS 2.2 MVS SMF, pages 293 and 294).
    "SMF30STM": ("step", "name", "step name; of a step in a procedure, its name there"),
    "SMF30PSN": ("calling_step", "name", "step of the job that called the procedure, blank outside one"),
    "SMF30STN": ("step_number", "number", "step number"),
    "SMF30CLS": ("job_class", "name", "job class"),
    "SMF30SCC": ("completion_code", "name", "step completion code"),
    "SMF30ARC": ("abend_reason", "name", "abend reason code"),
    "SMF30STP": ("subtype", "name", "SMF 30 subtype: 1 start, 2 and 3 interval, 4 step end, 5 job end"),
    "SMF30WID": ("work_type", "name", "type of work, such as JES or STC"),
    "SMF30SID": ("system", "name", "system identifier"),
    "SMF30CPT": ("cpu_tcb", "number", "CPU time under task control blocks, in hundredths of a second"),
    "SMF30CPS": ("cpu_srb", "number", "CPU time under service request blocks, in hundredths of a second"),
    "SMF30TEP": ("excp", "number", "blocks transferred (EXCP count)"),
    "SMF30SRV": ("service_units", "number", "total service units"),
    "SMF30RUD": ("user_id", "name", "security user ID"),
    "SMF30GRP": ("user_group", "name", "security group"),
    "SMF30USR": ("programmer", "text", "programmer's name"),
    "SMF30TID": ("terminal", "name", "terminal ID"),
    "JOBNAME": ("job", "name", "job name"), "JOBID": ("job_id", "name", "job identifier"),
    "MSGID": ("message", "name", "message identifier"), "MSGNO": ("message", "name", "message identifier"),
    "MSGTXT": ("text", "text", "message text"), "MSGTEXT": ("text", "text", "message text"),
    "MESSAGETEXT": ("text", "text", "message text"), "SYSNAME": ("system", "name", "system name"),
    "SYSTEM": ("system", "name", "system name"), "SMFID": ("system", "name", "system identifier"),
    "SYSPLEX": ("sysplex", "name", "sysplex name"), "CONSOLE": ("console", "name", "console name"),
    "CONSNAME": ("console", "name", "console name"), "ROUTCDE": ("route_code", "name", "routing codes"),
    "DESC": ("descriptor", "name", "descriptor codes"), "PROGRAM": ("program", "name", "program name"),
    "PGMNAME": ("program", "name", "program name"), "STEPNAME": ("step", "name", "step name"),
}
# Never proposed: what may be a secret, and what Splunk adds itself.
_SECRET_RE: Final = re.compile(r"pass|pwd|secret|token|credential|private|apikey|api_key|auth", re.IGNORECASE)
_SPLUNKS_OWN_RE: Final = re.compile(
    r"_.*|date_.*|tag(::.*)?|eventtype|index|sourcetype|punct|linecount|splunk_server.*|time(start|end)pos|unix_.*")
# Shown apart, hidden: what may name a person, a place on the network, or hold free text.
_LOOK_RE: Final = re.compile(
    r"user|uid|usr|rud$|grp$|owner|person|programmer|notify|logon|login|name_of|mail|phone|acct|account|addr|ip$|^ip|"
    r"host|client|remote|term|tid$|console|consname|te?xt|text|msg$|message$|comment|note|remark|descr|command|cmd|source$|path|url",
    re.IGNORECASE)


@dataclass(frozen=True)
class Seen:
    """One field of the sample: how many events hold it and how many of its values are numbers."""

    splunk: str
    events: int
    distinct: int
    numeric: int


def sorted_out(field: Seen) -> str:
    """"harmless", "look" or "out", from the name alone: a value is never read to decide."""
    if _SECRET_RE.search(field.splunk) or _SPLUNKS_OWN_RE.fullmatch(field.splunk):
        return "out"
    try:
        _named(field.splunk, "name")
    except GatewayConfigError:
        return "out"
    known = _KNOWN.get(field.splunk.upper())
    if _LOOK_RE.search(field.splunk) or (known is not None and (known[1] == "text" or _LOOK_RE.search(known[0]))):
        return "look"
    return "harmless"


def _own_name(splunk_name: str, taken: set[str]) -> str:
    known = _KNOWN.get(splunk_name.upper())
    name = known[0] if known else re.sub(r"[^a-z0-9_]+", "_", splunk_name.lower()).strip("_")[:28] or "field"
    if not _NAME_RE.fullmatch(name) or name in _COLUMNS:
        name = f"f_{name}"[:28]
    built, n = name, 2
    while built in taken:
        built, n = f"{name}_{n}", n + 1
    return built


# --- searches ------------------------------------------------------------------------------------------


async def _rows(client: SplunkMcpClient, spl: str, what: str) -> list[Mapping[str, Any]] | None:
    """The rows of one search, paced; None after saying why there are none."""
    await asyncio.sleep(EXAMPLE_PACE_S)
    if not client.backend.search_prefix:
        spl = spl.removeprefix("search ")
    deadline = asyncio.get_running_loop().time() + client.backend.timeout_s
    try:
        async with asyncio.timeout_at(deadline):
            output = splunk.result_output(client.backend, await client.run_query(spl, deadline), SPLUNK_MAX_EVENTS)
    except (GatewayError, TimeoutError) as exc:
        code = exc.code if isinstance(exc, GatewayError) else "upstream_timeout"
        _say(f"{what}: NO ANSWER: {_CODES.get(code, code)}")
        return None
    if output.rows is None:
        _say(f"{what}: NO ANSWER: backend.result_source is text, and rows are needed")
        return None
    return list(output.rows)


def _whole(value: object) -> int:
    try:
        return int(float(str(value)))
    except (ValueError, OverflowError):
        return 0


async def _count(client: SplunkMcpClient, source: Source, window: Window, where: Sequence[CountFilter], what: str) -> int | None:
    rows = await _rows(client, count_spl(source, window, where), what)
    return None if rows is None else sum(_whole(row.get("count")) for row in rows)


# --- the draft --------------------------------------------------------------------------------------------


async def _list(client: SplunkMcpClient, now: int) -> bool:
    """What the allowed indexes hold: index, sourcetype and events of one day, the largest first."""
    indexes = client.backend.allowed_indexes
    scope = " OR ".join(f'index="{name}"' for name in indexes)
    count = IndexedCount((), ("index", "sourcetype")).spl(f"({scope}) {Window(now - DAY_S, now).spl}", {})
    rows = await _rows(client, f"{count} | rename count AS events | sort 200 -num(events)", "The list of sources")
    if rows is None:
        return False
    if not rows:
        _say("The allowed indexes hold no event of the last 24 hours that this token may read.")
        return False
    _say("Events of the last 24 hours, by index and sourcetype:")
    for row in rows:
        _say(f"{_whole(row.get('events')):>12}  --index {row.get('index')} --sourcetype {row.get('sourcetype')}", 2)
    _say("Choose the one source you ask about most, and run this command again with its two options.")
    return True


async def _kept(client: SplunkMcpClient, source: Source, now: int) -> int:
    """The greatest of AGES_DAYS at which a whole day still holds events, at least 1."""
    kept = 1
    for age in AGES_DAYS:
        end = now - (age - 1) * DAY_S
        if not await _count(client, source, Window(end - DAY_S, end), (), f"Events {age} days ago"):
            break
        kept = age
    return kept


def _stub(index: str, select: Sequence[CountFilter]) -> Source:
    return Source("draft", "", index, tuple(select), 1, 1, "-1d", {})


async def _draft(client: SplunkMcpClient, name: str, index: str, select: Sequence[CountFilter], now: int,
                 offset: str | None) -> dict[str, Any] | None:
    """The proposal for one source, after printing what was measured; None when it cannot be made."""
    source, day = _stub(index, select), Window(now - DAY_S, now)
    a_day = await _count(client, source, day, (), "Events of the last 24 hours")
    if not a_day:
        _say("The index knows no event of that source in the last 24 hours, so nothing can be measured. Check the index, the "
             "sourcetype and each --select: a --select field must be written at index time.")
        return None
    terms = " ".join(one.spl({}) for one in select)
    sample = f'search index="{index}" {day.spl} {terms} | head {SAMPLE_EVENTS}'
    found = await _rows(client, f"{sample} | fieldsummary maxvals=1 | table field, count, distinct_count, numeric_count"
                                f" | head {MOST_FIELDS}", "The field names")
    if found is None:
        return None
    if offset is None:
        zone = await _rows(client, f'{sample.rpartition(" | ")[0]} | head 1 | eval offset=strftime(_time, "%z") | table offset',
                           "The time zone")
        offset = str(zone[0].get("offset", "")) if zone else ""
    held = min(a_day, SAMPLE_EVENTS)
    fields = [Seen(str(r.get("field")), _whole(r.get("count")), _whole(r.get("distinct_count")), _whole(r.get("numeric_count")))
              for r in found]
    fields.sort(key=lambda f: (-f.events, f.splunk))
    groups: dict[str, list[Seen]] = {"harmless": [], "look": [], "out": []}
    for one in fields:
        groups[sorted_out(one)].append(one)
    listed = [*groups["harmless"], *groups["look"]]
    beyond = listed[MAX_FIELDS:]
    listed = listed[:MAX_FIELDS]
    built: dict[str, dict[str, Any]] = {}
    lines: dict[str, list[str]] = {"harmless": [], "look": []}
    widths = await _widths(client, sample, [one for one in listed if _kind(one) == "number"])
    for one in listed:
        group, known = sorted_out(one), _KNOWN.get(one.splunk.upper())
        own = _own_name(one.splunk, set(built))
        kind, digits = _kind(one), widths.get(one.splunk)
        present = min(1.0, round(one.events / held, 3)) or 0.001
        spec: dict[str, Any] = {"splunk_name": one.splunk, "kind": kind, "about": known[2] if known else "",
                                "open": group == "harmless"}
        if digits is not None:
            spec["digits"] = digits
        if "." not in one.splunk:
            share = await _indexed_share(client, source, day, one, a_day, present)
            if share is not None:
                spec |= {"indexed": True} if kind == "number" and digits is None else {"indexed": True, "share": share}
        if present < 1:
            spec["present"] = present
        if group == "look":
            spec["note"] = "Hidden: the name suggests a person, an address or free text. Open it only when every member of the group may read it."
        built[own] = spec
        lines[group].append(
            f"{own} = {one.splunk}: {'indexed, ' if spec.get('indexed') else ''}in {present * 100:g}% of the sample, about"
            f" {one.distinct} values" + (f", written with {digits} digits" if digits else "")
            + (f"; {known[2]} (check this)" if known else "; write what it means"))
    _print_groups(lines, groups["out"], beyond)
    kept = await _kept(client, source, now)
    hours = int(24 * MAX_EVENTS / a_day)
    draft: dict[str, Any] = {
        UNREAD: True, "about": f"Write in one sentence what one event of {name} is.", "index": index,
        "select": {one.field: list(one.values) for one in select}, "events_per_day": a_day, "kept_days": kept,
        "usual": "-1d" if hours >= 24 else f"-{max(1, hours)}h", "fields": built}
    system = next((n for n, s in built.items() if n == "system" and s["open"] and s.get("indexed")), None)
    if system:
        draft["system_field"] = system
    _say(f"The index holds events of {kept} days ago" + ("" if kept < AGES_DAYS[-1] else " or more") +
         "; kept_days is that number: check it with the Splunk owner.")
    return {"time_zone": _zone_rule(offset), "sources": {name: draft}}


def _kind(field: Seen) -> str:
    """The kind proposed: a number only where every value of the sample is one."""
    kind = "number" if field.numeric and field.numeric >= field.events else "name"
    known = _KNOWN.get(field.splunk.upper())
    return kind if known is None or known[1] == "number" else known[1]


async def _widths(client: SplunkMcpClient, sample: str, fields: Sequence[Seen]) -> dict[str, int]:
    """The width of each number that the sample writes with leading zeros and always as long; only lengths and
    counts are read. Numbers that merely happen to be equally long are not taken for it."""
    if not fields:
        return {}
    marks = ", ".join(f"w{i}=len('{f.splunk}'), d{i}=if(match('{f.splunk}',\"^[0-9]+$\"),1,0), z{i}=if(match('{f.splunk}',\"^0[0-9]\"),1,0)"
                      for i, f in enumerate(fields))
    sums = ", ".join(f"min(w{i}) AS a{i}, max(w{i}) AS b{i}, sum(d{i}) AS n{i}, sum(z{i}) AS o{i}, count(w{i}) AS h{i}"
                     for i in range(len(fields)))
    rows = await _rows(client, f"{sample} | eval {marks} | stats {sums}", "The width of the numbers")
    found = {}
    for i, one in enumerate(fields):
        least, most, digits, zeros, held = (_whole((rows or [{}])[0].get(f"{key}{i}")) for key in "abnoh")
        if 0 < least == most <= MAX_DIGITS and digits == held and zeros:
            found[one.splunk] = least
    return found


async def _indexed_share(client: SplunkMcpClient, source: Source, day: Window, field: Seen, a_day: int, present: float
                         ) -> float | None:
    """The share of the source's events that the field's most frequent value selects, None when the index
    does not know the field for them. Only counts are read: the values stay in Splunk."""
    scope = f'index="{source.index}" {day.spl}'
    count = IndexedCount((*source.select, CountFilter(field.splunk)), (field.splunk,)).spl(scope, {})
    rows = await _rows(client, f"{count} | stats sum(count) AS held, max(count) AS most", f"The index count of {field.splunk}")
    held, most = (_whole(rows[0].get("held")), _whole(rows[0].get("most"))) if rows else (0, 0)
    # The sample is the newest events only, so its share is a guide; the check command measures.
    if held < a_day * present * INDEXED_SHARE / 2:
        return None
    return min(1.0, max(0.0001, round(most / a_day, 4)))


def _print_groups(lines: Mapping[str, Sequence[str]], out: Sequence[Seen], beyond: Sequence[Seen]) -> None:
    for title, group in (("LOOKS HARMLESS: proposed open. Delete what the group may not read.", "harmless"),
                         ("LOOK AT IT: proposed hidden. A person, an address or free text may be in it.", "look")):
        _say(title)
        for line in lines[group] or ("none",):
            _say(line, 4)
    _say("LEFT OUT: Splunk's own fields, names that suggest a secret, and names a search cannot take.")
    _say(", ".join(f.splunk for f in out) or "none", 4)
    if beyond:
        _say(f"NO ROOM: a source takes {MAX_FIELDS} fields. The rarest were not proposed:")
        _say(", ".join(f.splunk for f in beyond), 4)


def _zone_rule(offset: str) -> str:
    """The POSIX rule of a fixed offset such as +0200; its sign is the other way round. The change of the
    clock in summer cannot be seen from one offset, which is said."""
    match = re.fullmatch(r"([+-])([0-9]{2}):?([0-9]{2})", offset)
    if match is None:
        _say("TIME ZONE: Splunk gave no offset, so UTC is proposed. Give the site's own with --utc-offset +02:00.")
        return "UTC0"
    sign, hours, minutes = match.groups()
    rule = "UTC0" if (hours, minutes) == ("00", "00") else (
        f"SITE{'-' if sign == '+' else ''}{int(hours)}{'' if minutes == '00' else ':' + minutes}")
    _say(f"TIME ZONE: {rule} is proposed, for an offset of {sign}{hours}:{minutes} from UTC the whole year (check this).")
    _say("Where the clock changes in summer, write the rule in full, with the winter offset first: SITE-1SUMMER,M3.5.0,M10.5.0/3 "
         "is one hour east of UTC with summer from the last Sunday of March to the last of October. The check command shows "
         "the time a rule gives.", 4)
    return rule


async def _run_draft(client: SplunkMcpClient, args: argparse.Namespace, now: int) -> dict[str, Any] | None:
    try:
        try:
            await splunk.check_backend(client)
        except splunk.BackendCheckError as exc:
            _say(f"The gateway's start-up check refuses this Splunk: {exc.reason}")
            return None
        if not args.index:
            await _list(client, now)
            return None
        select = [CountFilter("sourcetype", (args.sourcetype,)), *(CountFilter(f, (v,)) for f, v in args.select)]
        return await _draft(client, args.name, args.index, select, now, args.utc_offset)
    finally:
        await client.aclose()


def _pair(text: str) -> tuple[str, str]:
    name, _, value = text.partition("=")
    try:
        _named(name, "name")
    except GatewayConfigError:
        raise argparse.ArgumentTypeError("write FIELD=VALUE with a plain field name") from None
    if not _SELECT_VALUE_RE.fullmatch(value):
        raise argparse.ArgumentTypeError("the value holds a character no select value may hold")
    return name, value


def draft_main(argv: Sequence[str]) -> int:
    """0: a proposal or a list was printed; 1: none could be made; 2: the input or the environment
    cannot be used."""
    parser = argparse.ArgumentParser(prog="python -m rosetta.gateways.splunk")
    parser.add_argument("--draft-catalogue", action="store_true", required=True)
    parser.add_argument("--index", help="the source's index, one of backend.allowed_indexes")
    parser.add_argument("--sourcetype", help="the source's sourcetype")
    parser.add_argument("--select", metavar="FIELD=VALUE", action="append", default=[], type=_pair,
                        help="a further indexed field that tells this source from the rest of its sourcetype")
    parser.add_argument("--name", default="source", help="the name the model will use, such as steps")
    parser.add_argument("--utc-offset", metavar="+HH:MM", help="the site's offset from UTC (default: the one Splunk shows)")
    parser.add_argument("--write", metavar="FILE", help="also write the proposal to this new file")
    args = parser.parse_args(list(argv))
    if bool(args.index) != bool(args.sourcetype):
        parser.error("--index and --sourcetype go together")
    if args.sourcetype and not _SELECT_VALUE_RE.fullmatch(args.sourcetype):
        parser.error("the sourcetype holds a character no select value may hold")
    if not _NAME_RE.fullmatch(args.name):
        parser.error("--name is lower-case letters, digits and _, starting with a letter")
    if args.write and Path(args.write).exists():
        parser.error("--write names a file that exists; nothing is overwritten")
    try:
        client = splunk.build_gateway().client
    except GatewayConfigError as exc:
        _say(f"Cannot draft: the deployed configuration is not right: {exc}")
        return 2
    if args.index and args.index not in client.backend.allowed_indexes:
        _say("Cannot draft: --index is not one of backend.allowed_indexes")
        return 2
    draft = asyncio.run(_run_draft(client, args, int(time.time())))
    if draft is None:
        return 1 if args.index else 0
    text = json.dumps(draft, indent=2)
    _say("The proposal, for backend.catalogue of the gateway's configuration:")
    for line in text.splitlines():
        _say(line)
    _say(f'Nothing is in force. Read each line, delete or correct it, write "about" texts, then remove "{UNREAD}": the gateway')
    _say("does not start with it. One source is a complete catalogue. Next: --check-catalogue FILE --run")
    if args.write:
        try:
            with open(args.write, "x", encoding="ascii") as out:
                out.write(text + "\n")
        except OSError:
            _say("The file could not be written; the proposal is above.")
            return 1
        _say(f"Written to {args.write}.")
    return 0


# --- the check --------------------------------------------------------------------------------------------


def _show(catalogue: Catalogue, now: int) -> None:
    """What a person must see before the file is used: the time in both zones, what is hidden, and the
    description the model reads."""
    _say(f"Now is {datetime.fromtimestamp(now, UTC):%Y-%m-%d %H:%M} UTC and {shown_time(now, catalogue.zone)} by time_zone. The second"
         " must be the clock on the wall at the site.")
    for month in (1, 7):
        at = datetime(datetime.fromtimestamp(now, UTC).year, month, 15, 12, tzinfo=UTC)
        _say(f"{at:%Y-%m-%d %H:%M} UTC is {shown_time(at.timestamp(), catalogue.zone)}.", 4)
    for source in catalogue.sources.values():
        hidden = [f.name for f in source.fields.values() if not f.open]
        hours = 24 * catalogue.max_events / source.events_per_day
        _say(f"{source.name}: {len(source.opened)} fields open; hidden: {', '.join(hidden) or 'none'}. Without a filter on an"
             f" indexed field one search may read {hours:.1f} hours.")
        if not source.countable:
            _say("Not every select field is declared indexed: no count of this source comes from the index alone.", 4)
        if source.check is None:
            _say('It has no "check", so --run cannot test it against an answer you know.', 4)
    text, left = describe(catalogue)
    _say("The model will read:")
    for line in text.splitlines():
        _say(line, 4)
    if left:
        _say(f"{left} open fields are not listed for lack of room. Shorten the about texts or hide fields nobody asks about.")


async def _measure(client: SplunkMcpClient, catalogue: Catalogue, source: Source, now: int) -> bool:
    """Whether the source's numbers and its fields' marks hold, on a short window of its events."""
    good = True
    end = now - SETTLED_S
    if source.countable:
        a_day = await _count(client, source, Window(end - DAY_S, end), (), "Events of one day")
        if a_day is None:
            return False
        if a_day == 0:
            _say("NOT RIGHT: the index knows no event of this source in one day. Check index and select, and whether the select"
                 " fields are really indexed.", 4)
            return False
        fits = a_day <= source.events_per_day * 1.5
        good &= fits
        _say(f"Events of one day: {a_day}; the file says {source.events_per_day}" + (
            "." if fits else ". NOT RIGHT: a search would read much more than its price says."), 4)
    length = max(60, min(READ_WINDOW_S, int(DAY_S * catalogue.max_events / source.events_per_day)))
    window = Window(end - length, end)
    fields = list(source.fields.values())
    marks = ", ".join([
        *(f"c{i}=if(isnull('{f.splunk}'),0,1)" for i, f in enumerate(fields)),
        *(f"d{i}=if(match('{f.splunk}',\"^{'[0-9]' * f.digits}$\"),1,0)" for i, f in enumerate(fields) if f.digits)])
    sums = ", ".join([*(f"sum(c{i}) AS n{i}" for i in range(len(fields))),
                      *(f"sum(d{i}) AS m{i}" for i, f in enumerate(fields) if f.digits)])
    terms = " ".join(one.spl({}) for one in source.select)
    rows = await _rows(client, f'search index="{source.index}" {window.spl} {terms} | eval {marks} | stats count AS n, {sums}'
                               " | head 1", "The fields")
    if rows is None:
        return False
    events = _whole(rows[0].get("n")) if rows else 0
    if not events:
        _say(f"NOT TESTED: no event in the {length // 60} minutes that were read, so no field was checked. Try again later.", 4)
        return False
    for i, field in enumerate(fields):
        held = _whole(rows[0].get(f"n{i}"))
        good &= await _field(client, source, field, window, events, held)
        if field.digits and held and (fit := _whole(rows[0].get(f"m{i}"))) < held:
            good = False
            _say(f"{field.name}: NOT RIGHT: {held - fit} of {held} values are not written with {field.digits} digits, so a filter on one"
                 ' number misses them. Correct "digits", or take it out.', 4)
    return good


async def _field(client: SplunkMcpClient, source: Source, field: Field, window: Window, events: int, held: int) -> bool:
    if not held:
        _say(f"{field.name}: none of {events} events holds {field.splunk}. Check its spelling, or the field is rare.", 4)
        return False
    good = True
    if field.indexed:
        known = await _count(client, source, window, (CountFilter(field.splunk),), f"The index count of {field.name}")
        if known is None:
            return False
        good = known >= held * INDEXED_SHARE
        _say(f"{field.name}: {'indexed' if good else 'NOT RIGHT, it is not indexed'}: {held} of {events} events hold it and the index"
             f" knows it for {known}" + ("." if good else ': set "indexed" to false, or a filter on it finds too little.'), 4)
    if held < events * 0.98 and (field.present is None or field.present > held / events + 0.1):
        _say(f"{field.name}: {held} of {events} events hold it: write \"present\": {max(0.001, round(held / events, 3)):g}, so that"
             " results say what they leave out.", 4)
    return good


async def _known_answer(client: SplunkMcpClient, catalogue: Catalogue, source: Source, now: int) -> bool:
    """The source's own search with a known answer, composed as a request of the model would be."""
    if source.check is None:
        _say('NOT TESTED against a known answer: write a "check".', 4)
        return False
    known = source.check
    try:
        composed = compose(catalogue, {"form": "seen", "source": source.name, "earliest": known.earliest, "rows": 1,
                                       "filters": [{"field": known.field, "op": "is", "values": [known.value]}]}, now)
    except Refused as exc:
        _say(f"The check was not run: {exc}", 4)
        return False
    if composed.price > catalogue.max_events:
        reads = composed.price
        if composed.first and not composed.uncounted:
            counted = await _rows(client, composed.first[0], "The count before the check")
            if counted is None:
                return False
            reads = sum(_whole(row.get("count")) for row in counted)
        if reads > catalogue.max_events:
            _say(f"The check was not run: it would read about {reads} events. Give it a later earliest.", 4)
            return False
    rows = await _rows(client, composed.spl, "The check")
    if rows is None:
        return False
    answer = read_rows(composed, rows, catalogue.zone)
    if not answer.rows:
        _say(f"NOT RIGHT: no event holds the check's value of {known.field} since {known.earliest}, and you said there is one.", 4)
        return False
    found = answer.rows[0]
    _say(f"The check found {found['events']} events, the first {found['first_seen']}, the last {found['last_seen']}. Compare the"
         " times with what you know: an hour of difference is a wrong time_zone.", 4)
    return True


async def _run_check(client: SplunkMcpClient, catalogue: Catalogue, now: int) -> bool:
    try:
        try:
            await splunk.check_backend(client)
        except splunk.BackendCheckError as exc:
            _say(f"The gateway's start-up check refuses this Splunk: {exc.reason}")
            return False
        good = True
        for source in catalogue.sources.values():
            _say(f"{source.name}:")
            good = await _measure(client, catalogue, source, now) and good
            good = await _known_answer(client, catalogue, source, now) and good
        return good
    finally:
        await client.aclose()


def _find(doc: Any) -> tuple[Any, Any]:
    """The catalogue of a whole gateway configuration, of `{"catalogue": ...}` or on its own, and the
    indexes the input itself allows."""
    backend = doc.get("backend") if isinstance(doc, dict) else None
    holder = backend if isinstance(backend, dict) else doc
    allowed = holder.get("allowed_indexes") if isinstance(holder, dict) else None
    return (holder["catalogue"] if isinstance(holder, dict) and "catalogue" in holder else doc), allowed


def check_main(argv: Sequence[str]) -> int:
    """0: the catalogue is right (and what was measured agrees); 1: it is not, or something could not be
    tested; 2: the input or the environment cannot be used."""
    parser = argparse.ArgumentParser(prog="python -m rosetta.gateways.splunk")
    parser.add_argument("--check-catalogue", metavar="FILE", required=True,
                        help="a catalogue, or a gateway configuration that holds one, or -")
    parser.add_argument("--run", action="store_true", help="also measure it in Splunk (in the gateway pod)")
    args = parser.parse_args(list(argv))
    client: SplunkMcpClient | None = None
    try:
        doc, allowed = _find(_json(_text(args.check_catalogue), args.check_catalogue))
        if args.run:
            client = splunk.build_gateway().client
            allowed = client.backend.allowed_indexes
        elif allowed is None and (deployed := os.environ.get("GATEWAY_CONFIG_FILE")):
            allowed = _find(_json(_text(deployed), deployed))[1]
    except Unreadable as exc:
        _say(f"Cannot check: {exc}")
        return 2
    except GatewayConfigError as exc:
        _say(f"Cannot check: the deployed configuration is not right: {exc}")
        return 2
    if allowed is None:
        sources = doc.get("sources") if isinstance(doc, dict) else None
        allowed = [s.get("index") for s in (sources.values() if isinstance(sources, dict) else ()) if isinstance(s, dict)]
        _say("Checked without a gateway configuration: whether the gateway may search these indexes is NOT checked.")
    try:
        catalogue = catalogue_from_doc(doc, allowed, "catalogue")
    except GatewayConfigError as exc:
        _say(f"NOT RIGHT: {exc}")
        if UNREAD in str(exc):
            _say("This is still the draft: read it, then remove that line.", 4)
        return 1
    now = int(time.time())
    _show(catalogue, now)
    if client is None:
        _say("The file is right. What it claims about Splunk is NOT checked here; --run in the gateway pod checks it.")
        return 0
    good = asyncio.run(_run_check(client, catalogue, now))
    _say("Everything that was measured agrees." if good else "NOT READY: see the lines above.")
    return 0 if good else 1

