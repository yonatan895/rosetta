"""The general Splunk search (ADR-0015 D2 as amended, proposed): what a request of checked parts may
become, what its answer leaves out, and what it says of an empty one. Every composed search is read
again by tests/spl_model.py, a reader written from Splunk's reference, and answered over events of the
tests' own; the expected rows are worked out here from the events, never from the search."""

from __future__ import annotations

import copy
import json
import logging
import random
import re
import string
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest

from rosetta.agent import answer_tools, splunk_explore, splunk_tool, tool_guidance
from rosetta.agent.earlier_reads import parse_line
from rosetta.agent.splunk_gateway import search
from rosetta.gateways import splunk, splunk_compose, splunk_draft
from rosetta.gateways.common import GatewayConfigError
from rosetta.gateways.splunk_catalogue import catalogue_from_doc
from rosetta.gateways.splunk_compose import Refused, compose, read_rows
from tests import spl_model
from tests.fake_splunk_mcp import FakeSplunkMcp
from tests.test_answer_tools import Reads, ScriptedModel, _run, _splunk_settings
from tests.test_gateway_splunk import AGENT_SECRET, BEARER, TAG, _agent_env, _agent_run, _listed

ZONE = "EST5EDT,M3.2.0,M11.1.0"
CATALOGUE: dict[str, Any] = {
    "time_zone": ZONE,
    "sources": {
        "steps": {
            "about": "One event for each step that ended.", "index": "app_test",
            "select": {"sourcetype": ["demo:steps"], "KIND": ["END"]},
            "events_per_day": 400_000, "kept_days": 30, "system_field": "system", "summary": ["job", "code"],
            "word_search": "text",
            "fields": {
                "system": {"splunk_name": "SYS", "kind": "name", "open": True, "indexed": True, "share": 0.25},
                "job": {"splunk_name": "JOB", "kind": "name", "open": True, "indexed": True, "share": 0.001},
                "code": {"splunk_name": "CODE", "kind": "name", "open": True, "indexed": True},
                "program": {"splunk_name": "PGM", "kind": "name", "open": True, "present": 0.8},
                "cpu": {"splunk_name": "Use.CPU", "kind": "number", "open": True},
                "text": {"splunk_name": "Msg.Text", "kind": "text", "open": True},
                "owner": {"splunk_name": "OWNER", "kind": "name", "indexed": True},
                "kind": {"splunk_name": "KIND", "kind": "name", "indexed": True},
            },
        },
        "messages": {
            "about": "One event for each message.", "index": "app_other", "select": {"sourcetype": ["demo:log"]},
            "events_per_day": 3_000_000, "kept_days": 10,
            "fields": {
                "system": {"splunk_name": "SYS", "kind": "name", "open": True, "indexed": True, "share": 0.25},
                "msg": {"splunk_name": "MSG", "kind": "name", "open": True},
            },
        },
    },
}
SPLUNK = {n: f["splunk_name"] for n, f in CATALOGUE["sources"]["steps"]["fields"].items()}
INDEXED = frozenset({"SYS", "JOB", "CODE", "OWNER", "KIND"})
# Two days after the night the site's clock goes back.
NOW = int(datetime.fromisoformat("2026-11-03T12:34:56-05:00").timestamp())


def _catalogue(**change: object) -> Any:
    return catalogue_from_doc({**copy.deepcopy(CATALOGUE), **change}, ["app_test", "app_other"])


# --- values and names ------------------------------------------------------------------------------

# Quotes, separators, brackets, macros, line ends, a Hebrew letter and look-alikes of a quote, a pipe and a digit.
_HOSTILE = [*"\"'|[]\\`()*%${},=\n\r\0\t ", *map(chr, (0x5D0, 0x201D, 0xFF02, 0xFF5C, 0x2028, 0x0661)), "OR ", " NOT ",
            '" OR index=*', "| delete", "[search x]", "`m(1)`", "$env:user$", '\\"', "earliest=0", "index", "//"]


def _value(rng: random.Random) -> str:
    plain = "".join(rng.choices(string.ascii_letters + string.digits + "_.:#$@/-", k=rng.randint(0, 12)))
    if rng.random() < 0.4:
        return plain
    at = rng.randint(0, len(plain))
    return plain[:at] + "".join(rng.choices(_HOSTILE, k=rng.randint(1, 3))) + plain[at:]


def _hostile_searches(count: int, seed: int) -> tuple[int, int]:
    """Plays so many values, each somewhere in a request; (searches composed, requests refused). A composed
    one must read back as exactly the terms the request asks for, inside the catalogue's own scope."""
    rng, catalogue = random.Random(seed), _catalogue()
    composed = refused = 0
    for _ in range(count):
        value, form = _value(rng), rng.choice(["rows", "top", "seen", "over_time"])
        op, field = rng.choice([("is", "job"), ("is", "program"), ("starts_with", "program"), ("is_not", "program"),
                                ("word", "text"), ("at_least", "cpu"), ("is", "text"), ("is", value)])
        request: dict[str, Any] = {"form": form, "source": "steps", "earliest": "-4h", "rows": 10,
                                   "filters": [{"field": field, "op": op, "values": [value]}]}
        if form == "top":
            request["by"] = ["code"]
        if rng.random() < 0.1:
            request[rng.choice(["source", "form", "by", "order", "latest", value])] = value
        try:
            found = compose(catalogue, request, NOW)
        except Refused as exc:
            assert not (len(value) > 3 and re.search(r"[^\w.:#$@/ -]", value) and value in str(exc)), "a refusal echoes"
            refused += 1
            continue
        composed += 1
        read = spl_model.read(found.spl)
        assert (read.scope.indexes, read.scope.times) == (["app_test"], [(NOW - 4 * 3600, NOW)])
        leaves = {leaf for leaf in spl_model.leaves(read.term) if leaf[0] != "time"}
        name = SPLUNK.get(field, "")
        asked = {"is": ("is", name, value), "starts_with": ("is", name, value + "*"), "word": ("raw", value)}.get(op)
        fixed = {("is", "index", "app_test"), ("is", "sourcetype", "demo:steps"), ("is", "KIND", "END")}
        assert leaves == fixed | ({asked} if asked else set()), (request, found.spl)
        if asked is None:
            # A value that a step decides over is one string (is_not) or one number (at_least) of that step.
            held = [token for _, tokens in read.commands for token in tokens]
            wanted = ("string", f'"{value.lower()}"') if op == "is_not" else ("number", value.lstrip("-"))
            assert wanted in held, (request, found.spl)
    return composed, refused


def test_a_value_stays_one_quoted_value_or_the_request_is_refused() -> None:
    # Kills: a character let into a kind, a value written without its quotes, a second term from one value.
    assert _hostile_searches(2000, 7) == (480, 1520)


# --- what a search answers ------------------------------------------------------------------------


def _events(rng: random.Random, count: int, start: int, end: int) -> list[dict[str, Any]]:
    events = []
    for _ in range(count):
        event: dict[str, Any] = {"index": "app_test", "sourcetype": "demo:steps", "KIND": "END",
                                 "_time": rng.randrange(start, end)}
        for name, values in {"SYS": ["AB1", "ab1", "CD2"], "JOB": ["PAY#1", "PAY#2", "LOAD"], "CODE": ["0", "0012", "S0C4"],
                             "PGM": ["PGMA", "pgma", "PGMB"], "Use.CPU": ["0.5", "7", "12", "n/a"],
                             "Msg.Text": ["DISK FULL", "DISKS OK", "TAPE.X FULL"], "OWNER": ["FULL"]}.items():
            if rng.random() < 0.7:
                event[name] = rng.choice(values)
        if rng.random() < 0.1:
            event |= {rng.choice(["sourcetype", "KIND", "index"]): "other"}
        event["_raw"] = " ".join(f"{k}={v}" for k, v in event.items())
        events.append(event)
    return events


def _verdict(one: dict[str, Any], event: dict[str, Any]) -> bool | None:
    """Whether an event passes a filter; None when it has nothing to compare."""
    held, op, values = event.get(SPLUNK[one["field"]]), one["op"], one["values"]
    if op == "exists":
        return held is not None
    if op == "word":
        return any(re.search(rf"\b{re.escape(v.lower())}\b", (held or "").lower()) for v in values)
    if op == "is":
        return held is not None and held.lower() in [v.lower() for v in values]
    if op == "starts_with":
        return held is not None and held.lower().startswith(tuple(v.lower() for v in values))
    if op == "is_not":
        return None if held is None else held.lower() not in [v.lower() for v in values]
    try:
        number = float(held or "")
    except ValueError:
        return None
    return number >= float(values[0]) if op == "at_least" else number <= float(values[0])


def _kept(request: dict[str, Any], events: list[dict[str, Any]], start: int, end: int) -> tuple[list[dict[str, Any]], int]:
    kept, untested = [], 0
    for event in events:
        if (event["index"], event["sourcetype"], event["KIND"]) != ("app_test", "demo:steps", "END"):
            continue
        verdicts = [_verdict(one, event) for one in request["filters"]]
        if not start <= event["_time"] < end or False in verdicts:
            continue
        if None in verdicts:
            untested += 1
        else:
            kept.append(event)
    return kept, untested


def _of(name: str, event: dict[str, Any], zone: Any) -> object:
    at = datetime.fromtimestamp(event["_time"], zone)
    clock = {"day": at.date().isoformat(), "weekday": at.strftime("%a"), "hour": at.hour}
    return clock[name] if name in clock else event.get(SPLUNK[name], "no_value")


def _measured(what: str, name: str, events: list[dict[str, Any]]) -> tuple[object, int]:
    held = [e[SPLUNK[name]] for e in events if SPLUNK[name] in e]
    if what == "dc":
        return len(set(held)), len(held)
    numbers = [float(v) for v in held if v != "n/a"]
    if not numbers:
        return "no_value", 0
    value = sum(numbers) / (len(numbers) if what == "avg" else 1) if what in ("sum", "avg") else (
        min(numbers) if what == "min" else max(numbers))
    return round(value, 6), len(numbers)


def _reference(request: dict[str, Any], events: list[dict[str, Any]], window: tuple[int, int], zone: Any
               ) -> tuple[list[dict[str, object]], int]:
    kept, untested = _kept(request, events, *window)
    if request["form"] == "rows":
        return [{"time": datetime.fromtimestamp(e["_time"], zone).isoformat(),
                 **{n: _of(n, e, zone) for n in request["show"]}} for e in kept], untested
    every = request.get("every_minutes", 60) * 60
    groups: dict[tuple[object, ...], list[dict[str, Any]]] = defaultdict(list)
    for event in kept:
        key: tuple[object, ...] = tuple(_of(n, event, zone) for n in request["by"])
        if request["form"] == "over_time":
            at = datetime.fromtimestamp(event["_time"], zone)
            past = at.hour * 3600 + at.minute * 60 + at.second
            begin = datetime.fromtimestamp(event["_time"] - past % every, zone)
            key = (at.date().isoformat() if every == 86400 else begin.isoformat(), *key)
        groups[key].append(event)
    rows = []
    for key, members in groups.items():
        names = [*(["period"] if request["form"] == "over_time" else []), *request["by"]]
        row: dict[str, object] = {**dict(zip(names, key, strict=True)), "events": len(members)}
        if request["form"] == "seen":
            times = [e["_time"] for e in members]
            row |= {"first_seen": datetime.fromtimestamp(min(times), zone).isoformat(),
                    "last_seen": datetime.fromtimestamp(max(times), zone).isoformat()}
        elif "measure" in request:
            row["value"], row["with_value"] = _measured(request["measure"]["what"], request["measure"]["field"], members)
        rows.append(row)
    return rows, untested


def _request(rng: random.Random) -> dict[str, Any]:
    filters = [{"field": "system", "op": "is", "values": ["ab1"]}, {"field": "job", "op": "starts_with", "values": ["pay"]},
               {"field": "program", "op": "is_not", "values": ["PGMA", "x"]}, {"field": "code", "op": "is_not", "values": ["0"]},
               {"field": "cpu", "op": "at_least", "values": [7]}, {"field": "cpu", "op": "at_most", "values": ["7.5"]},
               {"field": "code", "op": "exists", "values": []}, {"field": "text", "op": "word", "values": ["full"]},
               {"field": "text", "op": "word", "values": ["disk", "tape.x"]}, {"field": "job", "op": "is", "values": ["LOAD", "pay#1"]}]
    form = rng.choice(["rows", "top", "top", "over_time", "seen"])
    request: dict[str, Any] = {"form": form, "source": "steps", "rows": 100, "earliest": f"-{rng.randint(20, 70)}h",
                               "latest": rng.choice(["now", "-3h"]), "filters": rng.sample(filters, rng.randint(0, 3))}
    groups = ["system", "job", "code", "program", "day", "weekday", "hour"]
    if form == "rows":
        request["show"] = rng.sample(["system", "job", "code", "program", "cpu"], 3)
    elif form == "over_time":
        request |= {"by": rng.sample(groups[:4], rng.randint(0, 1)), "every_minutes": rng.choice([60, 240, 1440])}
    else:
        request["by"] = rng.sample(groups[:3] if rng.random() < 0.5 else groups, rng.randint(1, 2))
    if form in ("top", "over_time") and rng.random() < 0.4:
        request["measure"] = {"what": rng.choice(["sum", "avg", "min", "max", "dc"]), "field": "cpu"}
    return request


def _answers(count: int, seed: int) -> dict[str, int]:
    """Plays random requests over random events against the reference; what was played, by kind."""
    rng, catalogue, played = random.Random(seed), _catalogue(), defaultdict[str, int](int)
    for _ in range(count):
        request, events = _request(rng), _events(rng, 60, NOW - 80 * 3600, NOW)
        found = compose(catalogue, request, NOW)
        rows, untested = _reference(request, events, (found.windows[0].start, found.windows[0].end), catalogue.zone)
        got, reads = spl_model.answer(found.spl, events, INDEXED)
        answer = read_rows(found, got, catalogue.zone)

        def key(row: Any) -> list[tuple[str, str]]:
            return sorted((k, str(float(v)) if isinstance(v, (int, float)) else str(v)) for k, v in row.items())

        assert sorted(map(key, answer.rows)) == sorted(map(key, rows)), (request, found.spl)
        left: int | None = answer.left_out
        if found.left_spl is not None:
            counted, _ = spl_model.answer(found.left_spl, events, INDEXED)
            left = sum(int(r.get("count", r.get("n_events", 0))) for r in counted)
        assert left == untested, (request, found.spl)
        assert not (found.from_index and reads)
        played[request["form"] + (" from the index" if found.from_index else "")] += 1
        played["left out"] += bool(left)
    return dict(played)


def test_random_requests_answer_what_their_events_hold() -> None:
    # Kills: a dropped group without a field, an uncounted event a filter could not test, a day or an hour
    # in another zone or on the wrong side of the clock change, OR and AND bound the other way.
    assert _answers(400, 11) == {
        "rows": 83, "top": 119, "top from the index": 34, "over_time": 84, "seen": 80, "left out": 176}


# --- the tool, over the gateway ---------------------------------------------------------------------


def _gateway(tmp_path: Path, events: list[dict[str, Any]], **change: object) -> tuple[splunk.Gateway, FakeSplunkMcp]:
    fake = FakeSplunkMcp()

    def result(query: str) -> dict[str, object]:
        rows, _ = spl_model.answer(query, events, INDEXED)
        # Splunk's JSON holds every value as text.
        return {"content": [], "isError": False,
                "structuredContent": {"results": [{k: str(v) for k, v in row.items()} for row in rows]}}

    fake.result = result
    env = _agent_env(tmp_path, catalogue={**copy.deepcopy(CATALOGUE), **change})
    return splunk.build_gateway(env, transport=fake.transport()), fake


def _ask(gateway: splunk.Gateway, **request: object) -> tuple[list[dict[str, Any]], str]:
    result = _agent_run(gateway, "splunk_explore", request=request)
    assert result["isError"] is False, result
    framed, _, note = result["content"][0]["text"].partition("\n</tool-output>")
    return json.loads(framed.partition('tool="splunk_explore">\n')[2])["rows"], note.strip()


def _step(ago_s: int, **fields: str) -> dict[str, Any]:
    event = {"index": "app_test", "sourcetype": "demo:steps", "KIND": "END", "_time": int(time.time()) - ago_s, **fields}
    return {**event, "_raw": " ".join(map(str, fields.values()))}


def test_only_a_gateway_with_a_catalogue_offers_the_search_and_only_to_the_agent(tmp_path: Path) -> None:
    with_one, _ = _gateway(tmp_path, [])
    agent = {"Authorization": f"Bearer {AGENT_SECRET}"}
    assert "splunk_explore" in _listed(with_one.app, agent)
    assert "splunk_explore" not in _listed(with_one.app, {"Authorization": f"Bearer {BEARER}"})
    without = splunk.build_gateway(_agent_env(tmp_path), transport=FakeSplunkMcp().transport())
    assert "splunk_explore" not in _listed(without.app, agent)


@pytest.mark.parametrize(("place", "value", "message"), [
    (("time_zone",), "Atlantis/Main", "backend.catalogue.time_zone must be the site's POSIX time zone rule"),
    (("sources", "steps", "index"), "smf_c", "backend.catalogue.sources.steps.index must be one of"),
    (("sources", "steps", "fields", "owner", "examples"), ["AB12"], "owner.examples is set only on an open field"),
    (("sources", "steps", "fields", "owner", "splunk_name"), "JOB", "owner names the same Splunk field as job"),
    (("sources", "steps", "fields", "cpu", "splunk_name"), "earliest", "cpu.splunk_name must be a plain Splunk field"),
    (("sources", "steps", "fields", "cpu", "opne"), True, "cpu has unknown keys: opne"),
    (("sources", "steps", "word_search"), "owner", "steps.word_search must name an open field of kind text"),
])
def test_a_wrong_catalogue_stops_the_start_with_the_place_and_the_rule(
    tmp_path: Path, place: tuple[str, ...], value: object, message: str
) -> None:
    doc = copy.deepcopy(CATALOGUE)
    at = doc
    for key in place[:-1]:
        at = at[key]
    at[place[-1]] = value
    with pytest.raises(GatewayConfigError, match=re.escape(message)):
        splunk.build_gateway(_agent_env(tmp_path, catalogue=doc), transport=FakeSplunkMcp().transport())


@pytest.mark.parametrize("part", [
    {"form": "rows", "show": ["NAME"]}, {"form": "top", "by": ["NAME"]}, {"form": "seen", "filters": [{"field": "NAME", "op": "exists"}]},
    {"form": "top", "by": ["job"], "measure": {"what": "dc", "field": "NAME"}},
])
def test_a_hidden_field_answers_like_one_that_does_not_exist(tmp_path: Path, part: dict[str, Any]) -> None:
    # Kills: a hidden field shown, grouped, filtered or counted, and a refusal that tells it exists.
    gateway, fake = _gateway(tmp_path, [_step(60, OWNER="U1")])
    said = [_ask(gateway, source="steps", **json.loads(json.dumps(part).replace("NAME", name)))
            for name in ("owner", "nosuch", "OWNER")]
    assert said[0] == said[1] == said[2] and said[0][0] == []
    assert "names a field that is not open in source steps; its fields: system, job," in said[0][1]
    assert fake.queries == []


def test_a_search_that_reads_too_much_is_refused_unsent_and_what_the_refusal_names_passes(tmp_path: Path) -> None:
    gateway, fake = _gateway(tmp_path, [])
    wide = {"form": "top", "source": "messages", "by": ["msg"]}
    rows, note = _ask(gateway, **wide, earliest="-7d")
    assert (rows, fake.queries) == ([], [])
    assert note.startswith("The search was not run: it would read about 21000000 events and one search may read 2000000.")
    hours = re.search(r"a time range of at most (\d+) hours", note)
    assert hours is not None and int(hours[1]) == 16
    _ask(gateway, **wide, earliest=f"-{hours[1]}h")
    assert fake.queries[0].startswith('search index="app_other" ')
    # A month of counts over indexed fields reads no event, so nothing of it is refused.
    fake.queries.clear()
    _, note = _ask(gateway, form="top", source="messages", by=["system"], earliest="-9d")
    assert fake.queries[0].startswith("| tstats ") and "This search counts indexed fields only" in note


def test_a_price_that_rests_on_a_rare_value_is_counted_before_the_search(tmp_path: Path) -> None:
    events = [_step(60 * n, JOB="LOAD", CODE="0") for n in range(1, 31)] + [_step(600, JOB="PAY#1")]
    gateway, fake = _gateway(tmp_path, events, max_events=20)
    ask = {"form": "rows", "source": "steps", "show": ["job"], "earliest": "-1d"}
    rows, _ = _ask(gateway, **ask, filters=[{"field": "job", "op": "is", "values": ["PAY#1"]}])
    assert [r["job"] for r in rows] == ["PAY#1"] and fake.queries[0].startswith("| tstats ")
    rows, note = _ask(gateway, **ask, filters=[{"field": "job", "op": "is", "values": ["LOAD"]}])
    assert rows == [] and "the index counts 30 events" in note
    assert sum(q.startswith("search ") for q in fake.queries) == 1


@pytest.mark.parametrize(("job", "events", "says", "never"), [
    ("LOAD", [], "has no event at all in the time range", "its feed was running"),
    ("LOAD", [_step(60, JOB="PAY#1"), _step(9 * 86400, JOB="LOAD")], "That job does occur in the last 30 days, in 1 events.",
     "no event at all"),
    ("B37", [_step(60, JOB="PAY#1")], "no event of the last 30 days holds that job", "no event at all"),
])
def test_an_empty_answer_says_which_kind_of_empty_it_is(
    tmp_path: Path, job: str, events: list[dict[str, Any]], says: str, never: str
) -> None:
    gateway, _ = _gateway(tmp_path, events)
    rows, note = _ask(gateway, form="rows", source="steps", show=["code"],
                      filters=[{"field": "job", "op": "is", "values": [job]}])
    assert rows == [] and "No event matched." in note and says in note and never not in note
    assert "This does not show that it did not happen." in note


@pytest.mark.parametrize("form", [{"form": "rows", "show": ["job"]}, {"form": "top", "by": ["program"]},
                                  {"form": "top", "by": ["job"]}])
def test_the_events_a_filter_could_not_test_are_counted_in_the_answer(tmp_path: Path, form: dict[str, Any]) -> None:
    events = [_step(60, JOB="A", PGM="P", CODE="0"), _step(70, JOB="B", CODE="8"), _step(80, JOB="C"), _step(90, JOB="D")]
    gateway, _ = _gateway(tmp_path, events)
    rows, note = _ask(gateway, source="steps", filters=[{"field": "code", "op": "is_not", "values": ["0"]}], **form)
    assert len(rows) == 1
    assert "2 events have no code, so that filter could not test them: they are not in these rows." in note


def test_compare_keeps_each_period_and_names_what_is_only_in_one(tmp_path: Path) -> None:
    events = [_step(3600 * h, JOB=job) for h, job in ((1, "A"), (2, "A"), (3, "NEW"), (25, "A"), (26, "OLD"), (13, "GAP"))]
    gateway, _ = _gateway(tmp_path, [*events, _step(1800)])
    ask = {"form": "compare", "source": "steps", "by": ["job"], "before": {"earliest": "-30h", "latest": "-24h"},
           "after": {"earliest": "-6h", "latest": "now"}}
    rows, _ = _ask(gateway, **ask)
    assert {r["job"]: (r["events_before"], r["events_after"], r["change"]) for r in rows} == {
        "A": (1, 2, 1), "NEW": (0, 1, 1), "OLD": (1, 0, -1), "no_value": (0, 1, 1)}
    assert [r["job"] for r in _ask(gateway, **ask, only="before")[0]] == ["OLD"]


def test_around_shows_the_rare_first_and_an_event_without_a_summary_field(tmp_path: Path) -> None:
    events = [*(_step(n, JOB="A", CODE="0") for n in range(300, 303)), _step(310, JOB="LOST"), _step(7200, JOB="FAR", CODE="0")]
    log = {**_step(305, MSG="M1"), "index": "app_other", "sourcetype": "demo:log"}
    gateway, _ = _gateway(tmp_path, [*events, log])
    rows, note = _ask(gateway, form="around", sources=["steps", "messages"], at="-5m", minutes=5)
    assert [(r["source"], r["what"], r["events"]) for r in rows] == [
        ("steps", "job=LOST code=-", 1), ("messages", "system=- msg=M1", 1), ("steps", "job=A code=0", 3)]
    assert "What is near in time is not a cause." in note


def test_the_audit_line_holds_names_and_no_value(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    gateway, _ = _gateway(tmp_path, [])
    with caplog.at_level(logging.INFO, logger="gateway.splunk"):
        _ask(gateway, form="seen", source="steps", filters=[{"field": "job", "op": "is", "values": ["SECRETJB"]},
                                                          {"field": "text", "op": "word", "values": ["SECRET WORD"]}])
        _ask(gateway, form="SECRETFORM", source="SECRETSRC")
    lines = [json.loads(r.message) for r in caplog.records if "splunk_explore" in r.message and '"decision"' in r.message]
    assert [(e["form"], e.get("sources"), e.get("fields"), e["decision"]) for e in lines] == [
        ("seen", ["steps"], ["job", "text"], "nothing"), ("unknown", None, None, "request_refused")]
    assert "SECRET" not in caplog.text


# --- the operator commands --------------------------------------------------------------------------


def _operator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, events: list[dict[str, Any]], indexed: frozenset[str]
              ) -> FakeSplunkMcp:
    fake = FakeSplunkMcp()

    def result(query: str) -> dict[str, object]:
        rows, _ = spl_model.answer(query, events, indexed)
        return {"content": [], "isError": False, "structuredContent": {"results": rows}}

    fake.result = result
    for key, value in _agent_env(tmp_path).items():
        monkeypatch.setenv(key, value)
    build = splunk.build_gateway
    monkeypatch.setattr(splunk, "build_gateway", lambda env=None: build(env, transport=fake.transport()))
    monkeypatch.setattr(splunk_draft, "EXAMPLE_PACE_S", 0)
    return fake


def test_a_drafted_source_is_refused_until_it_is_read_and_then_passes_its_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Kills: a value printed, a user or secret field proposed open, a field called indexed that is not.
    fields = {"SMF30JBN": "JOBVALUE", "SMF30CPT": "17", "SMF30RUD": "USERVALUE", "PWDHINT": "PWVALUE", "Step.Note": "NOTEVALUE"}
    events = [{**_step(700 + 60 * n), **fields} for n in range(1200)]
    _operator(tmp_path, monkeypatch, events, frozenset({"SMF30JBN", "KIND"}))
    path = tmp_path / "draft.json"
    assert splunk.main(["--draft-catalogue"]) == 0
    assert "--index app_test --sourcetype demo:steps" in capsys.readouterr().out
    argv = ["--draft-catalogue", "--index", "app_test", "--sourcetype", "demo:steps", "--name", "steps"]
    assert splunk.main(argv) == 0 and not path.exists()
    assert splunk.main([*argv, "--write", str(path)]) == 0
    out = capsys.readouterr().out
    assert "VALUE" not in out
    assert "job = SMF30JBN: indexed, in 100% of the sample, about 1 values; job or session name (check this)" in out
    draft = json.loads(path.read_text())
    source = draft["sources"]["steps"]
    assert {n: (f["splunk_name"], f["open"], f.get("indexed", False)) for n, f in source["fields"].items()} == {
        "job": ("SMF30JBN", True, True), "cpu_tcb": ("SMF30CPT", True, False), "user_id": ("SMF30RUD", False, False),
        "step_note": ("Step.Note", False, False), "kind": ("KIND", True, True)}
    assert (draft["time_zone"], source["events_per_day"], source["kept_days"]) == ("SITE-2", 1200, 1)

    assert splunk.main(["--check-catalogue", str(path)]) == 1
    assert "This is still the draft" in capsys.readouterr().out
    del source["delete_this_line_when_read"]
    source["check"] = {"field": "job", "value": "JOBVALUE", "earliest": "-1d"}
    path.write_text(json.dumps(draft))
    assert splunk.main(["--check-catalogue", str(path), "--run"]) == 0
    assert "The check found 1200 events" in (out := capsys.readouterr().out) and "VALUE" not in out


@pytest.mark.parametrize(("change", "said"), [
    ({"fields": {"program": {"splunk_name": "PGM", "kind": "name", "open": True, "indexed": True}}},
     "program: NOT RIGHT, it is not indexed"),
    ({"events_per_day": 100}, "NOT RIGHT: a search would read much more than its price says."),
    ({"check": {"field": "program", "value": "NOSUCH", "earliest": "-1d"}}, "NOT RIGHT: no event holds the check's value"),
])
def test_the_check_command_names_a_claim_that_splunk_contradicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], change: dict[str, Any], said: str
) -> None:
    source = {"about": "Steps.", "index": "app_test", "select": {"sourcetype": ["demo:steps"]}, "events_per_day": 1200,
              "kept_days": 30, "fields": {"program": {"splunk_name": "PGM", "kind": "name", "open": True}},
              "check": {"field": "program", "value": "PGMA", "earliest": "-1d"}, **change}
    path = tmp_path / "catalogue.json"
    path.write_text(json.dumps({"time_zone": "UTC0", "sources": {"steps": source}}))
    _operator(tmp_path, monkeypatch, [_step(700 + 60 * n, PGM="PGMA") for n in range(1200)], frozenset())
    assert splunk.main(["--check-catalogue", str(path), "--run"]) == 1
    assert said in capsys.readouterr().out


# --- the agent's side ---------------------------------------------------------------------------------

BOTH = ("splunk_search", "splunk_explore")


class _Client:
    """The agent's gateway client over the gateway's own app."""

    def __init__(self, gateway: splunk.Gateway) -> None:
        self.app, self.sent = gateway.app, list[dict[str, Any]]()

    async def _post(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {AGENT_SECRET}", "X-Rag-Audit-Tag": TAG}
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=self.app), base_url="http://gw") as client:
            reply = await client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        found: dict[str, Any] = reply.json()["result"]
        return found

    async def offers(self) -> tuple[Any, ...]:
        listed = (await self._post("tools/list", {}))["tools"]
        offers, refused = splunk_tool.offers_from_listing({tool["name"]: tool for tool in listed})
        assert refused == 0
        return offers

    async def call(self, tool: str, arguments: dict[str, Any], tag: str, timeout_s: float) -> dict[str, Any]:
        self.sent.append(arguments)
        return await self._post("tools/call", {"name": tool, "arguments": arguments})


def _asked(request: dict[str, Any]) -> str:
    return json.dumps({"tool": "splunk_explore", "args": request})


@pytest.mark.anyio
async def test_a_request_reaches_the_gateway_unchanged_and_only_its_names_are_shown(tmp_path: Path) -> None:
    # Kills: a value changed on its way, a value in the ledger, the prompt's head or the audit name, a note lost.
    gateway, _ = _gateway(tmp_path, [_step(60, JOB="PAY#1", **{"Msg.Text": "DISK IS FULL"}), _step(70, CODE="0")])
    client = _Client(gateway)
    offers = await client.offers()
    request = {"form": "rows", "source": "steps", "show": ["job", "nosuch"], "earliest": "-4h",
               "filters": [{"field": "text", "op": "word", "values": ["DISK IS"]}, {"field": "job", "op": "is", "values": ["PAY#1"]}]}
    checked = answer_tools.validated_target(answer_tools.Action("tool", tool="splunk_explore", args=request), BOTH, offers)
    assert isinstance(checked, tuple)
    shown = "splunk_explore form=rows source=steps fields=text,job time=-4h..now"
    assert splunk_tool.audit_name(checked[1]) == f"{shown} (a field the catalogue does not name)"
    refused = await search(client, offers, checked[1], TAG, 20.0)  # type: ignore[arg-type]
    assert client.sent == [{"request": request}]
    assert (refused.outcome, refused.code) == ("denied", "request_refused")
    assert "The search was not run: show names a field that is not open in source steps;" in refused.ledger_line()

    del request["show"]
    target = splunk_explore.explore_target(request, offers)
    assert target is not None
    found = await search(client, offers, target, TAG, 20.0)  # type: ignore[arg-type]
    line, (block, _) = found.ledger_line(), found.prompt_block(4000)
    assert (found.outcome, found.rows, found.tool) == ("complete", 1, "splunk_explore")
    assert line.startswith(f"[Splunk observation] {shown}: one general search, acquired_at ") and "Time range from " in line
    assert "PAY#1" not in line and "DISK" not in line and '"job": "PAY#1"' in block and "Time range from " in block
    assert parse_line(line, offers) is None
    # An answer over what a filter could not test, or over no rows, is told that it proves nothing.
    for program, code in (("OTHER", "held_back"), ("PGM1", "no_proof")):
        asked = {"form": "rows", "source": "steps", "earliest": "-4h", "filters": [
            {"field": "job", "op": "is", "values": ["PAY#1" if code == "held_back" else "NONE"]},
            {"field": "program", "op": "is_not", "values": [program]}]}
        target = splunk_explore.explore_target(asked, offers)
        assert target is not None
        assert (await search(client, offers, target, TAG, 20.0)).shortfall() == code  # type: ignore[arg-type]


@pytest.mark.parametrize("change", [
    {"filters": [{"field": "job", "op": "is", "values": ['A" OR index="x']}]}, {"spl": "x"}, {"source": "owner"}, {"form": "raw"},
    {"filters": [{"field": "job", "op": "is", "values": ["A"], "search": "x"}]},
])
@pytest.mark.anyio
async def test_the_agent_sends_no_request_outside_the_closed_words(tmp_path: Path, change: dict[str, Any]) -> None:
    client = _Client(_gateway(tmp_path, [])[0])
    action = answer_tools.Action("tool", tool="splunk_explore", args={"form": "seen", "source": "steps", **change})
    assert answer_tools.validated_target(action, BOTH, await client.offers()) == "invalid_arguments"


@pytest.mark.anyio
async def test_a_refused_request_is_corrected_from_the_gateways_own_reason(tmp_path: Path) -> None:
    # The guidance key's correction: the reason is in the next planning prompt, and the refusal takes no search's place.
    gateway, fake = _gateway(tmp_path, [])
    client = _Client(gateway)
    offers = await client.offers()
    wide = {"form": "top", "source": "messages", "by": ["msg"], "earliest": "-7d"}
    model = ScriptedModel(_asked(wide), _asked({**wide, "earliest": "-16h"}), '{"done": true}')

    async def read(tool: str, target: str, step: int, timeout_s: float) -> Any:
        return await search(client, offers, target, TAG, timeout_s)  # type: ignore[arg-type]

    settings = _splunk_settings(tool_research_tools=",".join(BOTH), zowe_mcp_enabled=False,
                                tool_research_max_splunk_calls=1, tool_research_guidance_enabled=True)
    ledger = await _run(model, read, catalogue=BOTH, splunk_offers=offers, settings=settings)  # type: ignore[arg-type]
    assert [obs.code for obs in ledger.observations] == ["request_refused", None]
    prompts = ["\n".join(m.content for m in call["messages"]) for call in model.calls]  # type: ignore[attr-defined]
    assert "\n- splunk_explore: one general search" in prompts[0] and "\n  - messages: One event for each message." in prompts[0]
    assert "a time range of at most 16 hours" in prompts[1]
    assert fake.queries[0].startswith('search index="app_other" ')


@pytest.mark.anyio
async def test_a_refusal_after_a_count_in_splunk_is_a_call_made_and_no_correction(tmp_path: Path) -> None:
    gateway, fake = _gateway(tmp_path, [])
    fake.result = lambda query: {"content": [], "isError": False, "structuredContent": {"results": [{"count": "2500000"}]}}
    client = _Client(gateway)
    offers = await client.offers()
    target = splunk_explore.explore_target({"form": "rows", "source": "messages", "earliest": "-4d", "filters": [
        {"field": "system", "op": "is", "values": ["SYS1"]}]}, offers)
    assert target is not None
    found = await search(client, offers, target, TAG, 20.0)  # type: ignore[arg-type]
    assert len(fake.queries) == 1 and "the index counts 2500000 events" in found.ledger_line()
    assert found.code == "refused_after_count" and found.code not in tool_guidance.UNSENT["splunk_explore"]


@pytest.mark.anyio
async def test_the_general_search_is_offered_only_where_it_is_listed_and_a_catalogue_is_there(tmp_path: Path) -> None:
    offers = await _Client(_gateway(tmp_path, [])[0]).offers()
    listed = _splunk_settings(tool_research_tools=",".join(BOTH), zowe_mcp_enabled=False)
    assert answer_tools.start_catalogue_with_reason(listed, None, offers) == (BOTH, None)
    assert answer_tools.start_catalogue_with_reason(listed, None, offers[:-1]) == ((), "no_splunk_catalogue")
    assert answer_tools.start_catalogue_with_reason(listed, None, offers[-1:]) == ((), "no_splunk_template")
    model = ScriptedModel('{"done": true}')
    await _run(model, Reads(), catalogue=("splunk_search",), splunk_offers=offers, settings=_splunk_settings())
    assert "splunk_explore" not in str(model.calls[0]["messages"])


def test_the_agent_and_the_gateway_agree_on_the_words_of_a_request() -> None:
    from rosetta.gateways import splunk_catalogue
    from rosetta.gateways import splunk_explore as at_gateway

    assert (splunk_explore.FORMS, splunk_explore.KEYS) == (splunk_compose.FORMS, splunk_compose.KEYS)
    assert (splunk_explore.TOOL, splunk_explore.REFUSED_PREFIX, splunk_explore.COUNTED_PREFIX) == (
        at_gateway.TOOL_NAME, at_gateway.REFUSED_PREFIX, at_gateway.COUNTED_PREFIX)
    assert splunk_explore.DESCRIPTION_MAX == splunk_catalogue.DESCRIPTION_MAX
    assert splunk_explore.LEFT_OUT[0] in at_gateway.LEFT_LINE and splunk_explore.LEFT_OUT[1] in at_gateway.LEFT_UNKNOWN


def test_the_shipped_sample_loads_and_leaves_user_ids_and_console_text_hidden(capsys: pytest.CaptureFixture[str]) -> None:
    path = Path(__file__).resolve().parents[1] / "deploy" / "gateways" / "splunk-catalogue.example.json"
    assert splunk_draft.check_main(["--check-catalogue", str(path)]) == 0
    said = capsys.readouterr().out
    assert "steps: 6 fields open; hidden: record, user." in said and "console: 3 fields open; hidden: text, user." in said
