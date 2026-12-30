"""The z/OS operation dataset_lines (mcp/dataset_lines.py): the lines of a long data set that hold a
text, or those from a line on. Every text here is invented."""

from __future__ import annotations

import json
import random
import re
from itertools import count
from types import SimpleNamespace
from typing import Any

import pytest

from rosetta.agent import answer_tools, live_state, state_of_play, tool_guidance
from rosetta.agent.earlier_reads import parse_line
from rosetta.agent.read_parts import source_place
from rosetta.agent.tools import TOOLS, tools_for
from rosetta.agent.zowe_mcp import ZoweMCPError, _classify_tool_error
from rosetta.mcp import bridge, dataset_lines, ftp_backend, server
from rosetta.mcp.backend import DatasetAttributes, JobDetail, JobRecord, SpoolFileInfo
from rosetta.mcp.bridge import FTPConfig, LogonBreaker
from rosetta.mcp.step_ends import StepEnds
from rosetta.ports import ChatMessage
from tests.mock_zos_backend import MockZosBackend
from tests.test_answer_tools import Reads, ScriptedModel, _prompts, _run, _settings
from tests.test_mcp_ftp_bridge import _MiniFTPSServer, certs  # noqa: F401  (fixture)

LISTING = "QTST.ASM.LISTING"
_ROW = re.compile(r"(\d+)([:-]) (.*)")


def _config(**over: Any) -> FTPConfig:
    return FTPConfig(**({"host": "h", "user": "u", "password": "p", "dataset_allowlist": (LISTING,)} | over))


def _asked(text: str | bytes, cfg: FTPConfig | None = None, chunk: int = 8192, clock: Any = None, **asked: Any) -> dict:
    backend = MockZosBackend(datasets={LISTING: text}, chunk_size=chunk)
    return dataset_lines.dataset_lines(backend, cfg or _config(), LISTING, clock=clock, **asked)


def _parts(result: dict) -> tuple[list[str], dict[int, tuple[str, str]]]:
    """(the fixed lines, number -> (":" or "-", text)) of an answered call."""
    assert not result["isError"], result
    body = result["content"][0]["text"].split("\n")[1:-1]
    first = next((n for n, line in enumerate(body) if _ROW.match(line)), len(body))
    rows = [_ROW.fullmatch(line) for line in body[first:] if line != "--"]
    assert all(rows)
    return body[:first], {int(row[1]): (row[2], row[3]) for row in rows if row}


def _disassembly(lines: int = 5000) -> list[str]:
    """A disassembled program: offset, object code, label, operation, sequence number in 73 to 80."""
    out = []
    for n in range(lines):
        label = f"L{n * 4:06X}" if n % 50 == 0 else ""
        out.append(f" {n * 4:06X} 47F0 B{n % 4096:03X}  {label:<8} B     *+{n % 90}".ljust(72) + f"{(n + 1) * 10:08d}")
    out[3210] = " 003228 58F0 C1A4  QTSTENT  L     R15,=V(QTSTSUB)      LOAD THE EXIT".ljust(72) + "00032110"
    return out


def test_a_label_far_down_a_disassembly_listing_is_found_with_its_neighbours() -> None:
    source = _disassembly()
    head, rows = _parts(_asked("\r\n".join(source) + "\r\n", find=["qtstent"]))
    assert rows == {n: (":" if n == 3211 else "-", source[n - 1]) for n in range(3208, 3215)}
    assert head == [
        'Looked for, upper and lower case alike: "qtstent".',
        "Lines looked through: 1 to 5000, which is the end of the data set.",
        "Lines that hold it: 1, the last of them line 3211. Of these are shown: 1.",
        "Values shown as [REDACTED] are hidden and were not searched.",
        'Each line starts with its number, then ":" when it holds the text or "-" when it only stands near.',
    ]


def test_messages_close_together_in_a_syslog_share_their_context() -> None:
    log = [f"N 0000000 QSYS     24358 10:{n // 60:02d}:{n % 60:02d}.00 JOB{n:05d} 00000090  QTS{n % 7:03d}I STEP {n}" for n in range(900)]
    log[400] += " QTSABEND S0C4"
    log[404] += " qtsabend U0016"
    log[700] += " QTSABEND S806"
    result = _asked("\n".join(log), find=["QTSABEND", "S999"])
    _, rows = _parts(result)
    assert list(rows) == [*range(398, 409), *range(698, 705)]
    assert [n for n, (mark, _) in rows.items() if mark == ":"] == [401, 405, 701]
    assert result["content"][0]["text"].count("\n--\n") == 1
    assert result["structuredContent"] == {
        "first": 1, "last": 900, "end": True, "matched": 3, "shown": 3, "truncated": False, "truncation": None}


@pytest.mark.parametrize("seed", range(6))
def test_shown_lines_are_those_of_the_whole_text_screened_as_a_read_screens_it(seed: int, monkeypatch: Any) -> None:
    """Oracle: `screen_zos_text` of the whole text, with blocks small enough that secrets cross their edges."""
    monkeypatch.setattr(dataset_lines, "BLOCK_CHARS", 700)
    monkeypatch.setattr(dataset_lines, "MARGIN_CHARS", 900)
    draw = random.Random(seed)
    pieces = (
        ["//QTSTSTEP EXEC PGM=QTSTPGM,PARM='NEEDLE'"], ["  ALTUSER QTST PASSWORD(NEEDLE1) RESUME"],
        ["  ALTUSER QTST PASSWORD( -", "   NEEDLE2) NOREVOKE"], ["PASSWORD =", "NEEDLE3"], ["NEEDLE IN PLAIN VIEW"],
        [""], ["//LOG EXEC PGM=FTP", "//INPUT DD *", "QTSTHOST", "QTSTUSER", "NEEDLE4", "PUT A B", "QUIT", "/*"],
        ["CONNECT TO QTSTDB USER QTST USING", " 'NEEDLE5';"], [f"FILLER {'X' * draw.randrange(200)}"],
    )
    lines = [line for _ in range(300) for line in draw.choice(pieces)]
    whole = bridge.screen_zos_text("\n".join(lines) + "\n").split("\n")[:-1]
    assert len(whole) == len(lines)
    _, rows = _parts(_asked("\r\n".join(lines) + "\r\n", _config(max_bytes=900_000), chunk=draw.randrange(1, 900), from_line=1))
    assert [text for _, text in rows.values()] == whole
    result = _asked("\r\n".join(lines) + "\r\n", _config(max_bytes=900_000), chunk=draw.randrange(1, 900), find=["needle"])
    assert result["structuredContent"]["matched"] == sum("NEEDLE" in line for line in whole)
    assert all(text == whole[n - 1] for n, (_, text) in _parts(result)[1].items())


@pytest.mark.parametrize("small", [False, True], ids=["one-block", "key-longer-than-what-is-kept"])
def test_lines_after_a_private_key_keep_their_numbers_and_the_key_stays_hidden(small: bool, monkeypatch: Any) -> None:
    if small:
        monkeypatch.setattr(dataset_lines, "BLOCK_CHARS", 7000)
        monkeypatch.setattr(dataset_lines, "MARGIN_CHARS", 900)
    key = ["-----BEGIN PRIVATE KEY-----", *["QTSTKEYLINE" for _ in range(9000)], "-----END PRIVATE KEY-----"]
    source = "\n".join(["FIRST", *key, *["PLAIN" for _ in range(9000)], "THE TARGET"])
    _, rows = _parts(_asked(source, find=["the target"]))
    assert rows[18004] == (":", "THE TARGET")
    inside = _asked(source, find=["QTSTKEYLINE"])
    assert inside["structuredContent"]["matched"] == 0
    assert _parts(_asked(source, from_line=9001))[1][9001] == (":", "[REDACTED]")


@pytest.mark.parametrize("secret", [["PASSWORD =", "QTSECRET"], [
    "//LOG EXEC QTSPROC", "//SYSIN DD *", "QTH", "QTU", "QTSECRET", "PUT A B", "QUIT", "/*"]], ids=["forgotten", "to-come"])
def test_a_line_whose_keyword_is_already_forgotten_is_hidden(secret: list, monkeypatch: Any) -> None:
    monkeypatch.setattr(dataset_lines, "BLOCK_CHARS", 715)  # the first block ends between the two lines
    monkeypatch.setattr(dataset_lines, "MARGIN_CHARS", 0)
    source = ["FILLER"] * 20 + secret * (800 // len(secret))
    result = _asked("\n".join(source), _config(max_bytes=900_000), chunk=50, from_line=1)
    assert result["structuredContent"]["shown"] == 820 and "QTSECRET" not in result["content"][0]["text"]


def test_a_hidden_value_cannot_be_guessed_by_searching_for_it() -> None:
    asked = _asked("REDACTED COPY\nUSER QTST PASSWORD(QTSECRET)\n", find=["redacted"])
    assert asked["structuredContent"]["matched"] == 1
    right, wrong = (_asked("USER QTST PASSWORD(QTSECRET)\n", find=[guess]) for guess in ("QTSECRET", "QTWRONGS"))
    assert right["content"][0]["text"].replace("QTSECRET", "QTWRONGS") == wrong["content"][0]["text"]
    assert "None" not in "\n".join(_parts(right)[0]) and right["structuredContent"] == wrong["structuredContent"]


@pytest.mark.parametrize(("over", "clock", "code", "said"), [
    ({"spool_stream_max_bytes": 4000, "max_bytes": 4000}, None, "byte_cap", "at its limit of 4000 bytes"),
    ({}, (float(n) for n in count()), "time_cap", "because its time was over"),
], ids=["bytes", "time"])
def test_a_search_that_did_not_reach_the_end_says_so_and_claims_nothing(over: dict, clock: Any, code: str, said: str) -> None:
    source = "".join(f"LINE {n:05d}\n" for n in range(5000)) + "THE TARGET\n"
    result = _asked(source, _config(**over), chunk=500, clock=clock and clock.__next__, find=["target"])
    head, rows = _parts(result)
    assert not rows and said in head[1] and head[2] == dataset_lines.NONE_IN_PART_LINE
    facts = result["structuredContent"]
    assert (facts["end"], facts["truncated"], facts["truncation"]) == (False, True, code)
    assert 0 < facts["last"] < 5000 and f"1 to {facts['last']}. The bridge stopped" in head[1]


_HEBREW = "".join(map(chr, (0x5E9, 0x5DC, 0x5D5, 0x5DD)))
_UMLAUT, _MARK, _NOT = "\N{LATIN CAPITAL LETTER O WITH DIAERESIS}", "\N{COMBINING DIAERESIS}", "\N{NOT SIGN}"
# Composing turns the first character into another one and changes the order of the two marks.
_REPLACED = "\N{CJK COMPATIBILITY IDEOGRAPH-F900}q\N{COMBINING DIAERESIS}\N{COMBINING DOT BELOW}"


@pytest.mark.parametrize(("encoding", "text"), [
    ("latin-1", _HEBREW), ("latin-1", "PAID \N{EURO SIGN} 5"), ("ascii", "stra\N{LATIN SMALL LETTER SHARP S}e"),
], ids=["hebrew", "euro", "no-single-upper-form"])
def test_a_text_the_code_page_does_not_hold_is_refused_before_any_call_and_nothing_is_said_of_the_data(
    encoding: str, text: str,
) -> None:
    opened: list[FTPConfig] = []
    cfg = _config(encoding=encoding, enabled_tools=("dataset_lines",))
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "dataset_lines", "arguments": {"dataset": LISTING, "find": ["LINE", text]}}}
    reply = server.handle_request(call, cfg, opened.append)
    assert reply is not None and opened == []
    assert reply["result"] == _asked("X", cfg, find=["LINE", text]) == {"isError": True, "content": [{"type": "text", "text": (
        "not_in_code_page: a text to look for has characters that the bridge's code page does not hold; nothing was looked through")}]}


@pytest.mark.parametrize(("encoding", "stored", "text"), [
    ("iso8859-8", f"X {_HEBREW} Y", _HEBREW), ("latin-1", f"GR{_UMLAUT}SSE", f"gro{_MARK}sse"), ("utf-8", f"GRO{_MARK}SSE", f"gr{_UMLAUT}sse"),
    ("latin-1", "LOAD\tR15\xa0NOW", "load r15 now"), ("latin-1", "A LABEL", "LABEL "), ("latin-1", "QT\0SENT", "QTSENT"),
    ("latin-1", f"IF A {_NOT}= B", f"{_NOT}="), ("utf-8", f"X {_REPLACED}{_UMLAUT} Y", f"{_REPLACED}o{_MARK} y"),
    ("cp949", "X \N{ANGSTROM SIGN} Y", "x \N{ANGSTROM SIGN}"),
], ids=["hebrew", "composed-find", "composed-store", "blanks", "no-blanks-at-the-end", "nul-as-a-read-shows-it", "variant", "as-typed", "code-page-holds-only-the-typed-one"])
def test_a_text_is_found_in_each_form_a_reader_takes_for_the_same(encoding: str, stored: str, text: str) -> None:
    result = _asked(f"FIRST\r\n{stored}\r\nLAST\r\n".encode(encoding), _config(encoding=encoding), find=[text])
    assert _parts(result)[1][2][0] == ":" and result["structuredContent"]["truncated"] is False


@pytest.mark.parametrize(("encoding", "stored", "find", "why", "matched"), [
    ("ascii", _HEBREW.encode("iso8859-8"), ["ABSENT"], "undecoded", 0),
    ("ascii", _HEBREW.encode("iso8859-8") + b" HELD", ["HELD"], "undecoded", 1),
    ("iso8859-8", _HEBREW[::-1].encode("iso8859-8"), [_HEBREW], "reverse", 0),
    ("latin-1", b"IF A ^= B HELD", ["HELD", f"{_NOT}="], "variant", 1),
    *[("latin-1", b"X-Y", [f"X{char}Y"], "variant", 0) for char in "!|\N{CENT SIGN}"],
], ids=["undecoded", "undecoded-beside-a-match", "reverse-order", "one-text-of-two", "exclamation", "bar", "cent"])
def test_where_equality_cannot_be_judged_no_absence_is_claimed(
    encoding: str, stored: bytes, find: list[str], why: str, matched: int,
) -> None:
    result = _asked(b"FIRST\r\n" + stored + b"\r\nLAST\r\n", _config(encoding=encoding), find=find)
    head, facts = _parts(result)[0], result["structuredContent"]
    said = dataset_lines.UNSURE_MORE_LINE if matched else dataset_lines.UNSURE_NONE_LINE
    assert said.format(why=dataset_lines.UNSURE[why]) in head
    assert not {dataset_lines.NONE_IN_ALL_LINE, dataset_lines.NONE_IN_PART_LINE} & set(head)
    assert (facts["matched"], facts["end"], facts["truncated"], facts["truncation"]) == (matched, True, True, "not_judged")


def test_a_first_line_that_is_too_long_was_not_read() -> None:
    head, _ = _parts(_asked("X" * 900_000, find=["TARGET"]))
    assert head[1].startswith("Line 1 was not reached. Lines read: none. The bridge stopped there because the next line")


def test_reading_on_from_a_line_covers_the_data_set_without_a_gap() -> None:
    source = _disassembly()
    seen: dict[int, tuple[str, str]] = {}
    start: int | None = 1
    while start:
        head, rows = _parts(_asked("\r\n".join(source), _config(max_bytes=100_000), from_line=start))
        seen |= rows
        going_on = re.fullmatch(r'To go on, ask again with "from_line": (\d+)\.', head[-1])
        start = int(going_on[1]) if going_on else None
    assert [text for _, text in seen.values()] == source and list(seen) == list(range(1, 5001))


def test_a_common_text_shows_the_first_matches_counts_all_and_says_where_to_go_on() -> None:
    result = _asked("".join(f"COMMON {n}\n" for n in range(3000)), find=["common"])
    head, rows = _parts(result)
    facts = result["structuredContent"]
    assert (facts["matched"], facts["last"], facts["truncation"]) == (3000, 3000, "row_cap")
    assert len(rows) <= dataset_lines.ROWS_MAX and list(rows) == list(range(1, len(rows) + 1))
    assert head[-1] == f'To go on, ask again with "from_line": {len(rows) + 1}.'


def test_a_long_line_is_cut_around_its_match_with_a_mark() -> None:
    _, rows = _parts(_asked("X" * 30000 + "TARGET" + "Y" * 30000, find=["target"]))
    text = rows[1][1]
    assert "XTARGETY" in text and len(text) < 1300 and text.count("cut this line of 60006 characters") == 2


@pytest.mark.parametrize("asked", [
    {}, {"find": []}, {"find": ["A"]}, {"find": ["AB"] * 4}, {"find": "AB"}, {"find": ["A\nB"]}, {"find": ["A" * 65]},
    {"from_line": 0}, {"from_line": True}, {"find": ["AB"], "from_line": "7"},
], ids=str)
def test_a_request_outside_the_grammar_is_refused_before_any_call(asked: dict) -> None:
    backend = MockZosBackend(datasets={LISTING: "AB"})
    result = dataset_lines.dataset_lines(backend, _config(), LISTING, **asked)
    assert result["isError"] and result["content"][0]["text"].startswith("invalid_params") and backend.calls == []


@pytest.mark.parametrize(("over", "entry", "code"), [
    ({"dataset_allowlist": ("QTST.OTHER",)}, None, "denied"),
    ({"dataset_attributes": True}, DatasetAttributes(location="not_online"), "not_online"),
    ({"dataset_attributes": True}, DatasetAttributes(location="online", recfm="U"), "not_text"),
    ({"dataset_attributes": True}, DatasetAttributes(location="online", recfm="FB", dsorg="PO-E"), "is_library"),
    ({"dataset_allowlist": (), "security_product_decides": ("datasets",)}, DatasetAttributes(location="unknown"), "not_online"),
], ids=["not-listed", "migrated", "load-module", "library", "no-answer"])
def test_a_search_opens_no_data_set_that_a_read_would_not(over: dict, entry: DatasetAttributes | None, code: str) -> None:
    cfg, answers = _config(**over), []
    for call in (lambda b: dataset_lines.dataset_lines(b, cfg, LISTING, ["AB"]),
                 lambda b: bridge.dataset_read(b, LISTING, config=cfg)):
        backend = MockZosBackend(datasets={LISTING: "AB"}, attributes={LISTING: entry} if entry else {})
        answers.append(call(backend))
        assert not {"stream_dataset", "read_dataset"} & {name for name, *_ in backend.calls}
    assert answers[0] == answers[1] and answers[0]["content"][0]["text"].startswith(f"{code}:")


@pytest.mark.parametrize("mode", ["plain", "ftps"])
def test_after_a_search_that_stopped_early_the_next_read_works_in_the_same_slot(mode: str, certs) -> None:  # noqa: F811
    """Over a real socket: the rest of the transfer is neither waited for nor aborted by a command, the
    session's one slot is free again, and no failed logon is counted."""
    certs = certs if mode == "ftps" else {}
    text = b"QTST LINE\r\n" * 2_000_000
    with _MiniFTPSServer(certfile=certs.get("good_crt"), keyfile=certs.get("good_key"),
                         text={f"RETR '{LISTING}'": text, "RETR 'QTST.SMALL'": b"CAP-OK\r\n"}) as srv:
        cfg = _config(host="localhost", port=srv.port, transport_mode=mode, plain_ftp_accepted=True, max_sessions=1,
                      ca_file=str(certs["ca_crt"]) if certs else None, spool_stream_max_bytes=100_000, max_bytes=50_000,
                      enabled_tools=("dataset_read", "dataset_lines"), dataset_allowlist=(LISTING, "QTST.SMALL"))
        cap, breaker = bridge.session_cap(cfg), LogonBreaker()
        assert cap is not None
        for name, args, said in (("dataset_lines", {"dataset": LISTING, "find": ["ABSENT"]}, "at its limit of 100000 bytes"),
                                 ("dataset_read", {"dataset": "QTST.SMALL"}, "CAP-OK")):
            call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
            reply = server.handle_request(call, cfg, ftp_backend.connect_backend, breaker=breaker, session_call=cap.arrive())
            assert reply is not None and said in reply["result"]["content"][0]["text"]
            assert cap._open == 0 and not breaker.is_open()
        assert srv.connections == sum(c.startswith("PASS ") for c in srv.received_commands) == 2
        assert not [c for c in srv.received_commands if c.startswith("ABOR")]
        assert srv.received_commands.count("QUIT") == 1  # the read's: a stopped search closes and waits for nothing


# --- the agent's side: one z/OS read of tool research -------------------------------------------

_AT = "2026-12-24T10:00:00Z"


class _Bridge:
    """The bridge's own request handler over texts held in memory, as the agent's client."""

    def __init__(self, text: str, **over: Any) -> None:
        self.cfg = _config(enabled_tools=("dataset_read", "dataset_lines"), **over)
        self.text, self.asked = text, []  # type: tuple[str, list[dict]]

    def call_tool(self, name: str, arguments: dict[str, Any], timeout_s: float | None = None, *,
                  caller: str | None = None) -> dict:
        self.asked.append(arguments)
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
        reply = server.handle_request(call, self.cfg, lambda _cfg: MockZosBackend(datasets={LISTING: self.text}, chunk_size=500))
        assert reply is not None
        if reply["result"]["isError"]:  # as the agent's client does
            raise ZoweMCPError(*_classify_tool_error(reply["result"]["content"]))
        return reply["result"]

    def close(self) -> None: ...


def _seen(text: str, args: dict[str, Any], monkeypatch: Any, **over: Any) -> live_state.ZosLines:
    monkeypatch.setattr(live_state, "_utc_now", lambda: _AT)
    asked = answer_tools.validated_read(
        answer_tools.Action("tool", tool="dataset_lines", args={"dataset": LISTING, **args}), ("dataset_lines",))
    assert not isinstance(asked, str), asked
    bridge_client = _Bridge(text, **over)
    seen = live_state.read_named(_settings(tool_research_tools="dataset_lines"), bridge_client, "req-1", live_state.ZosLines, asked, "tag", step=1)
    assert bridge_client.asked == [{"dataset": LISTING, **args}]
    return seen


_THREE = "FIRST LINE\nTHE QTFIND LINE\nLAST LINE\n"
_IN_PART = "Only part was looked through or shown."


@pytest.mark.parametrize(("text", "args", "over", "said"), [
    (_THREE, {"find": ["QTFIND"]}, {}, "searched in: complete (lines looked through: 1 to 3, lines found: 1)."),
    (_THREE, {"find": ["QTFINDER"], "from_line": 2}, {},
     "searched in: truncated (lines looked through: 2 to 3, lines found: 0, shown: 0). " + _IN_PART),
    (_THREE, {"find": ["QTFINDER"]}, {}, "searched in: complete (lines looked through: 1 to 3, lines found: 0)."),
    ("PLAIN LINE\n" * 900, {"find": ["QTFIND"]}, {"spool_stream_max_bytes": 4400, "max_bytes": 4400},
     "searched in: truncated (lines looked through: 1 to 363, lines found: 0, shown: 0). " + _IN_PART),
    (_THREE, {"find": ["QTFIND", "A^B"]}, {},
     "searched in: truncated (lines looked through: 1 to 3, lines found: 1, shown: 1). Other lines may hold it and not be found."),
    ("", {"find": ["QTFIND"]}, {}, "searched in: complete (lines looked through: none, lines found: 0)."),
    (_THREE, {"from_line": 2}, {}, "read from: truncated (lines: 2 to 3). Only part of the data set was read."),
    (_THREE, {"from_line": 1}, {}, "read from: complete (lines: 1 to 3)."),
], ids=["found", "none-from-a-line", "none", "stopped", "not-judged", "empty", "read-on", "read-whole"])
def test_a_search_is_stated_with_its_counts_and_never_with_what_was_looked_for(
    text: str, args: dict, over: dict, said: str, monkeypatch: Any, caplog: Any,
) -> None:
    caplog.set_level("DEBUG")
    seen = _seen(text, args, monkeypatch, **over)
    line = seen.ledger_line()
    verb, _, counts = said.partition(": ")
    assert line == f"[z/OS observation] {LISTING}: lines {verb} z/OS, acquired_at {_AT}, outcome: {counts}"
    assert seen.brought_text()
    earlier = parse_line(line)
    assert earlier is not None and (earlier.tool, earlier.target, earlier.outcome) == ("dataset_lines", LISTING, seen.outcome)
    assert "QTFIND" not in line + caplog.text + str(seen.fields())
    assert all(text in seen.prompt_block(4000)[0] for text in args.get("find", ()))


def test_the_bridges_own_lines_are_no_line_of_the_data_set_and_a_row_keeps_its_number(monkeypatch: Any) -> None:
    seen = _seen("FILLER\n" * 3000 + _THREE, {"find": ["QTFIND"]}, monkeypatch)
    rows = seen.body.split("\n")
    assert [seen.own_line(n, row, 0) for n, row in enumerate(rows, 1)] == [True] * 5
    assert rows[3] == "3002: THE QTFIND LINE" and source_place(seen, 4) == (3002, False)
    assert not any(seen.own_line(1, line, 0) for line in (*seen.stated.splitlines(), "--"))


@pytest.mark.parametrize("args", [
    {}, {"find": ["AB"], "from_line": 0}, {"find": "AB"}, {"find": ["AB"], "regex": True}, {"find": ["A"]},
    {"dataset": "QTST.*", "find": ["AB"]}, {"dataset": "qtst.asm.listing", "find": ["AB"]},
], ids=str)
@pytest.mark.anyio
async def test_a_request_outside_the_grammar_makes_no_read_and_is_told_what_the_tool_takes(args: dict) -> None:
    ask = json.dumps({"tool": "dataset_lines", "args": {"dataset": LISTING, **args}})
    reads, model = Reads(), ScriptedModel(ask, '{"done": true}')
    await _run(model, reads, catalogue=("dataset_lines",), searched=(f"Look in {LISTING}",), settings=_settings(
        tool_research_tools="dataset_lines", tool_research_guidance_enabled=True))
    assert reads.calls == [] and len(model.calls) == 2
    named = "dataset" not in args
    assert (tool_guidance.REFUSAL_TEXTS["dataset_lines"] in _prompts(model)[1]) == named


@pytest.mark.anyio
async def test_a_cut_read_is_followed_by_a_search_and_each_counts_as_one_zos_read() -> None:
    text = "FILLER\n" * 3000 + _THREE
    cut = live_state.ZosObservation(target=LISTING, outcome="truncated", code="byte_cap", acquired_at=_AT, body="FILLER\n" * 50)
    find = {"dataset": LISTING, "find": ['QTFIND "X"', "qtfind"]}
    asked = live_state.lines_request(find)
    found = live_state.read_named(_settings(tool_research_tools="dataset_lines"), _Bridge(text), "r", live_state.ZosLines, asked, "tag", step=2)
    replies = [json.dumps({"tool": "dataset_read", "args": {"dataset": LISTING}}),
               json.dumps({"tool": "dataset_lines", "args": find}), '{"done": true}']
    for ceiling in (2, 1):
        reads, model = Reads({LISTING: cut, asked.key: found}), ScriptedModel(*replies)
        ledger = await _run(model, reads, catalogue=("dataset_read", "dataset_lines"), searched=(f"Look in {LISTING}",),
                            settings=_settings(tool_research_tools="dataset_read,dataset_lines", tool_research_max_zos_calls=ceiling))
        assert reads.calls == [("dataset_read", LISTING, 1), ("dataset_lines", asked.key, 2)][:ceiling]
        assert ledger.stop_reason == "source_call_limit"
    assert "3002: THE QTFIND LINE" in "\n".join(one.prompt_block(4000)[0] for one in (found,))


@pytest.mark.parametrize("guided", [False, True], ids=["plain", "guided"])
@pytest.mark.anyio
async def test_a_text_the_code_page_does_not_hold_costs_no_zos_read(guided: bool) -> None:
    settings = _settings(tool_research_tools="dataset_read,dataset_lines", tool_research_max_zos_calls=1,
                         tool_research_guidance_enabled=guided)
    asked = live_state.lines_request({"dataset": LISTING, "find": [_HEBREW]})
    refused = live_state.read_named(settings, _Bridge("X"), "r", live_state.ZosLines, asked, "tag", step=1)
    says = "a text to look for has characters that the bridge's code page does not hold, so nothing was looked through"
    assert refused.ledger_line().endswith(f"outcome: denied (not_in_code_page): {says}.")
    reads = Reads({asked.key: refused})
    model = ScriptedModel(json.dumps({"tool": "dataset_lines", "args": {"dataset": LISTING, "find": [_HEBREW]}}),
                          json.dumps({"tool": "dataset_read", "args": {"dataset": LISTING}}), '{"done": true}')
    await _run(model, reads, catalogue=("dataset_read", "dataset_lines"), searched=(f"Look in {LISTING}",), settings=settings)
    assert reads.calls == [("dataset_lines", asked.key, 1), ("dataset_read", LISTING, 2)]
    assert (f"- {LISTING}: {tool_guidance.READ_TEXTS['not_in_code_page']}\n" in _prompts(model)[1] + "\n") == guided


@pytest.mark.parametrize("over", [{}, {"tool_research_guidance_enabled": True}], ids=["plain", "guided"])
@pytest.mark.anyio
async def test_no_prompt_names_the_search_while_it_is_not_listed(over: dict) -> None:
    model = ScriptedModel('{"done": true}')
    await _run(model, Reads(), settings=_settings(**over))
    assert "dataset_lines" not in json.dumps([str(one) for one in model.calls])


@pytest.mark.parametrize("args", [{"find": ["QTFIND"]}, {"from_line": 2}], ids=["search", "read-on"])
def test_a_chat_that_holds_such_a_line_is_not_condensed(args: dict, monkeypatch: Any) -> None:
    line = _seen(_THREE, args, monkeypatch).ledger_line()
    chat = [ChatMessage(role="user", content="q"),
            ChatMessage(role="assistant", content=f"Live reads for this answer:\n1. {line}\n\nThe answer.")]
    with pytest.raises(state_of_play.ObservationChat):
        state_of_play.plan(chat, strip_zos=True, room_tokens=10**6)


# --- a job's output under the DD names that a site lists (mcp/job_output.py), in the same lines ----


def _output(files: dict, *, status: str = "OUTPUT", cut: bool = False, clock: Any = None, over: dict | None = None, **asked: Any) -> tuple[dict, list]:
    """(the answer to a call for one job, the files it opened) of a bridge whose site lists CEEDUMP and SYSUDUMP."""
    job = "JOB04711"
    backend = MockZosBackend(chunk_size=5000, spools={(job, str(n)): text for n, (_, text) in files.items()}, job_details={job: JobDetail(
        JobRecord("QTSTJOB", job, "QTUSER", status), tuple(SpoolFileInfo(n, dd, 99, f"STEP{n}") for n, (dd, _) in files.items()), cut)})
    backend.clock = clock  # type: ignore[attr-defined]
    cfg = _config(**{"enabled_tools": ("jes_spool_read",), "jes_jobname_prefixes": ("QTST",), "spool_dds": ("CEEDUMP", "SYSUDUMP")} | (over or {}))
    reply = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "jes_spool_read", "arguments": {"job_id": job, **asked}}}, cfg, lambda _cfg: backend)
    assert reply is not None
    return reply.get("result") or {"content": [{"text": reply["error"]["message"]}]}, [one[2] for one in backend.calls if one[0] == "stream_spool"]


@pytest.mark.parametrize(("over", "asked", "says"), [
    ({}, {"ddname": "SYSOUT"}, "denied: "), ({}, {"ddname": "CEEDUMP", "spool_id": "5"}, "not_found: "), ({}, {"spool_id": "5"}, "denied: "),
    ({}, {"spool_id": "5", "find": ["A1"]}, "invalid_params: "), ({"spool_dds": ()}, {"ddname": "CEEDUMP"}, "denied: "),
    ({"spool_dds": ()}, {}, "invalid tool call: "),
], ids=str)
def test_a_file_whose_dd_name_is_not_listed_is_never_opened(over: dict, asked: dict, says: str) -> None:
    answer, opened = _output({5: ("SYSOUT", "A\n"), 7: ("CEEDUMP", "B\n")}, over=over, **asked)
    assert answer["content"][0]["text"].startswith(says) and opened == []


@pytest.mark.parametrize(("job", "says"), [
    ({}, "The job has 2 files JESMSGLG, so none was read."), ({"status": "HELD"}, "The job has not run yet"), ({"cut": True}, "The job may have more files")])
def test_a_second_log_a_job_that_waits_and_a_list_that_was_cut_bring_the_list_and_no_file(job: dict, says: str) -> None:
    jcl = _output({3: ("JESJCL", "        1 //QTSTJOB JOB\n")}, over={"spool_dds": ("JESJCL",)}, ddname="JESJCL")[0]["content"][0]["text"]
    assert "\nThe first number of a row counts the lines of this file; the one behind it, if there is one, is the number of the JCL statement.\n" in jcl
    listed, opened = _output({2: ("JESMSGLG", "A\n"), 8: ("JESMSGLG", "B\n"), 3: ("JESJCL", "C\n")}, ddname="JESMSGLG", **job)
    assert "cannot be read here.\nOne of them is JESJCL, not read: it lists the JCL statements of this job and of the procedures it calls. The site can let it be read: ZOS_READ_SPOOL_DDS" in listed["content"][0]["text"]
    assert listed["content"][0]["text"].split("\n")[1].startswith(says) and opened == []


def _dump(lines: int) -> str:
    """A dump of 133 characters a line, over several blocks: headings at lines 3, 12, 4000 and 9000, a password near both ends."""
    text = {3: "1CEE3DMP V9: invented", 12: " Traceback:", 20: " SQLCODE IS 00000018J, WAS 0803N", 21: " OR PACKAGE NAME QTLOC.QTCOLL.QTSTDB2.1A2B3C4D5E6F7081", 4000: "0Storage for Active Routines:", 9000: "0Storage for active routines:",
            5000: " NO Traceback: HERE", **dict.fromkeys((9, lines - 9), " USER QTST PASSWORD(QTSECRET)")}
    return "".join(text.get(n, f" {n:08X}  00000000 40404040").ljust(133) + "\r\n" for n in range(1, lines + 1))


def test_a_long_dump_comes_as_its_first_and_last_lines_with_the_lines_of_its_headings() -> None:
    result, _ = _output({7: ("CEEDUMP", _dump(10_000))}, ddname="CEEDUMP")
    head, rows = _parts(result)
    assert head == [
        "This file of JOB04711 is spool_id 7: CEEDUMP, step STEP7, size 99.",
        "The package name QTLOC.QTCOLL.QTSTDB2.1A2B3C4D5E6F7081: location QTLOC, collection QTCOLL, program QTSTDB2, consistency token 1A2B3C4D5E6F7081.",
        "SQLCODE 00000018J is the number -181: COBOL shows the sign of a number in its last digit.",
        "Lines looked through: 1 to 10000, which is the end of the file.",
        'Lines shown: 1 to 150 and 9951 to 10000. For other lines ask again with "from_line", or with "find" for a text.',
        "Headings of a dump, each with the line where it first stands: CEE3DMP 3; Traceback 12; Storage for Active Routines 4000 (2 times, last 9000).",
    ]
    assert list(rows) == [*range(1, 151), *range(9951, 10_001)] and rows[12] == (":", " Traceback:".ljust(133))
    assert rows[9][1].split() == rows[9991][1].split() == ["USER", "QTST", "PASSWORD(" + "[REDACTED])"] and result["structuredContent"]["truncated"]
    small = _output({7: ("CEEDUMP", _dump(10_000))}, over={"max_bytes": 4096}, ddname="CEEDUMP")[0]
    assert {1, 10_000} <= set(_parts(small)[1]) and len(small["content"][0]["text"].encode()) <= 4096


@pytest.mark.parametrize(("over", "clock", "said"), [
    ({"spool_stream_max_bytes": 900_000}, None, "at its limit of 900000 bytes for one file. It cannot reach the lines after that"),
    ({}, (n / 100 for n in count()), "because its time was over"),
], ids=["bytes", "time"])
def test_a_dump_whose_end_was_not_reached_says_so_and_claims_no_last_lines(over: dict, clock: Any, said: str) -> None:
    result, _ = _output({7: ("CEEDUMP", _dump(50_000))}, over=over, clock=clock and clock.__next__, ddname="CEEDUMP")
    head, rows = _parts(result)
    assert said in head[3] and list(rows) == [*range(1, 151)] and not result["structuredContent"]["end"]


# --- the agent's side of a job's output ---------------------------------------------------------

_LISTED = {"zowe_mcp_spool_dds": "ceedump, SYSUDUMP"}


@pytest.mark.parametrize("start", [lambda: _config(spool_dds=("CEE*",)), lambda: _settings(zowe_mcp_spool_dds="CEE*")], ids=["bridge", "agent"])
def test_a_wildcard_in_the_list_refuses_the_start_of_either_process(start: Any) -> None:
    with pytest.raises(ValueError, match="DD names of job output"):
        start()


@pytest.mark.parametrize("args", [
    {"ddname": "SYSPRINT"}, {"spool_id": 7}, {"ddname": "CEEDUMP", "spool_id": True}, {"ddname": "CEEDUMP", "find": "QTFIND"},
    {"job_id": "JOB0*"}, {"ddname": "CEEDUMP", "owner": "QTST"},
], ids=str)
def test_a_request_for_another_file_or_in_another_form_is_never_sent(args: dict) -> None:
    assert tools_for(_settings(**_LISTED), None)["jes_spool_read"].check({"job_id": "JOB04711", **args}, (), {}) is None


# --- how the steps of a job ended, before its log (mcp/step_ends.py) -------------------------------


def _over(name: str) -> str:
    return f" IEF373I STEP/{name:<8}/START 2026361.0214\n IEF032I STEP/{name:<8}/STOP  2026361.0215"


# A procedure called twice, a step of another job, a line that the program of LAST wrote, and each way in which a step can end.
_SYSTEM = f""" IEF236I ALLOC. FOR QTSTJOB GO RUN1
 IEF142I QTSTJOB GO RUN1 - STEP WAS EXECUTED - COND CODE 0000
{_over("GO")}
 IEF236I ALLOC. FOR QTSTJOB GO RUN2
 IEF142I QTSTJOB GO RUN2 - STEP WAS EXECUTED - COND CODE 0012
{_over("GO")}
 IEF202I QTSTJOB SKIP - STEP WAS NOT RUN BECAUSE OF CONDITION CODES
 IEF272I QTSTJOB SKIP - STEP WAS NOT EXECUTED.
{_over("SKIP")}
 IEF236I ALLOC. FOR QTSTJOB LAST
 IEF142I QTSTOTHR LAST - STEP WAS EXECUTED - COND CODE 0000
 IEF142I QTSTJOB LAST - STEP WAS EXECUTED - COND CODE 0000
 IEF472I QTSTJOB LAST - COMPLETION CODE - SYSTEM=0C7 USER=0000 REASON=00000000
{_over("LAST")}
 IEF212I QTSTJOB AFTER IN1 - DATA SET NOT FOUND
 IEF272I QTSTJOB AFTER - STEP WAS NOT EXECUTED.
{_over("AFTER")}
 IEF375I  JOB/QTSTJOB /START 2026361.0214
 IEF033I  JOB/QTSTJOB /STOP  2026361.0216
"""
_TOLD = [
    "How the steps of job QTSTJOB ended, listed by Rosetta from the messages of z/OS in this file, in their order. Steps found: 5.",
    "RUN1.GO: return code 0000", "RUN2.GO: return code 0012", "SKIP: not executed because of a condition (IEF202I)", "LAST: abend S0C7",
    "AFTER: refused before it began (IEF212I)",
    "Lines on a step's end that are not listed, because a later line tells the end of a step of that name: 1.",
    "This rests on the whole file, lines 1 to 24, up to the end of the job.",
]
_EXIT_TABLE = "These lines tell abends. The messages on return codes, and on steps that were not executed, are in JESYSMSG."


def test_a_read_of_a_jobs_log_first_says_how_each_step_ended_and_then_brings_what_it_brought() -> None:
    result, opened = _output({3: ("JESYSMSG", _SYSTEM)}, ddname="JESYSMSG")
    begin, *lines, end = result["content"][0]["text"].split("\n")
    assert lines == [*_TOLD, *_SYSTEM.splitlines()] and "UNTRUSTED" in begin and "UNTRUSTED" in end
    assert result["structuredContent"]["stated"] == len(_TOLD) and opened == ["3"]
    # A search says the same of the whole file, although it shows one line.
    head, rows = _parts(_output({3: ("JESYSMSG", _SYSTEM)}, ddname="JESYSMSG", find=["IEF212I"])[0])
    assert [line for line in head if line in _TOLD] == _TOLD and [n for n, (sign, _) in rows.items() if sign == ":"] == [19]


@pytest.mark.parametrize(("clock", "goes_on"), [(" 02.14.12 JOB04711  ", "   043             "), (" 02:14:12  ", " " * 17)], ids=["JES2", "JES3"])
def test_the_job_log_tells_abends_and_nothing_that_a_program_wrote_there(clock: str, goes_on: str) -> None:
    fake = "IEF450I QTSTJOB GO RUN1 - ABEND=S0C4 U0000 REASON=00000004"
    log = "\n".join((clock + "IEF403I QTSTJOB - STARTED - TIME=02.14.12", f"{clock}+{fake}", clock + "+LOG OF LAST NIGHT", goes_on + fake,
                     clock + "IEF450I QTSTJOB GO RUN2 - ABEND=S222 U0000 REASON=00000000", clock + "IEF404I QTSTJOB - ENDED - TIME=02.14.16", ""))
    lines = _output({2: ("JESMSGLG", log)}, ddname="JESMSGLG")[0]["content"][0]["text"].split("\n")[1:-1]
    assert lines == [
        "How the steps of job QTSTJOB ended, listed by Rosetta from the messages of z/OS in this file, in their order. Steps found: 1.",
        "RUN2.GO: cancelled, abend S222",
        _EXIT_TABLE,
        "This rests on the whole file, lines 1 to 6, up to the end of the job.", *log.splitlines()]


@pytest.mark.parametrize(("lines", "over", "status", "says"), [
    (2, {}, "ACTIVE", ["RUN1.GO: return code 0000 (not certain)",
                       "Not certain: z/OS does not confirm there that the step was over, so a program may have written the line.",
                       "z/OS lists the job as still running.",
                       "This rests on the whole file, lines 1 to 2. They do not show the end of the job, so ends of steps may be missing."]),
    (5, {}, "ACTIVE", ["RUN1.GO: return code 0000", "RUN2.GO: began, no message says how it ended", "z/OS lists the job as still running.",
                       "This rests on the whole file, lines 1 to 5. They do not show the end of the job, so ends of steps may be missing."]),
    (900, {"max_bytes": 4096, "spool_stream_max_bytes": 4096}, "OUTPUT", [
        "RUN1.GO: return code 0000", "RUN2.GO: return code 0012 (not certain)",
        "Not certain: z/OS does not confirm there that the step was over, so a program may have written the line.",
        f"This rests on lines 1 to {6 + (5000 - len(chr(10).join(_SYSTEM.splitlines()[:6])) - 1) // 7} of the file. What follows them was not read, so ends of steps may be missing."]),
], ids=["not-over", "running", "cut"])
def test_a_log_without_its_end_never_reads_as_if_nothing_failed(lines: int, over: dict, status: str, says: list[str]) -> None:
    log = "".join(line + "\n" for line in (_SYSTEM.splitlines()[:lines] if lines < 24 else [*_SYSTEM.splitlines()[:6], *["FILLER"] * lines]))
    result, _ = _output({3: ("JESYSMSG", log)}, ddname="JESYSMSG", status=status, over=over)
    assert result["content"][0]["text"].split("\n")[2:2 + len(says)] == says


@pytest.mark.parametrize(("dd", "log", "says"), [
    ("JESMSGLG", [" 02.14.12 JOB04711  IEF403I QTSTJOB - STARTED", " 02.14.13 JOB04711  IEF403I QTSTJOB - STARTED", " 02.14.14 JOB04711  $HASP395 QTSTJOB ENDED - RC=0008"], [
        "No message of z/OS in this file says how a step of job QTSTJOB ended.", "The job: ENDED - RC=0008 ($HASP395).",
        _EXIT_TABLE,
        "The job was started 2 times in this file.", "The job has 2 files JESMSGLG. Only this one was read.",
        "This rests on the whole file, lines 1 to 3, up to the end of the job."]),
    ("JESMSGLG", [" 02.14.11 JOB04711  -STEPNAME PROCSTEP    RC   EXCP", " 02.14.11 JOB04711  -RUN1     GO          08     52",
                  " 02.14.12 JOB04711  IEF450I QTSTJOB *OMVSEX - ABEND=SEC6 U0000 REASON=0000FF09", " 02.14.12 JOB04711  $HASP395 QTSTJOB ENDED - ABEND=SEC6"], [
        "How the steps of job QTSTJOB ended, listed by Rosetta from the messages of z/OS in this file, in their order. Steps found: 1.", "*OMVSEX: abend SEC6",
        "The job: ENDED - ABEND=SEC6 ($HASP395).", _EXIT_TABLE, "The job has 2 files JESMSGLG. Only this one was read.",
        "This rests on the whole file, lines 1 to 4, up to the end of the job."]),
    ("JESYSMSG", [" IEF375I  JOB/QTSTJOB /START 2026361.0214", " IEF375I  JOB/QTSTJOB /START 2026361.0215", " IEF033I  JOB/QTSTJOB /STOP  2026361.0216"], [
        "No message of z/OS in this file says how a step of job QTSTJOB ended.",
        "The job was started 2 times in this file. The steps of every start are listed.", "The job has 2 files JESYSMSG. Only this one was read.",
        "This rests on the whole file, lines 1 to 3, up to the end of the job."]),
    ("JESMSGLG", [" 02:14:12  IEF452I QTSTJOB - JOB NOT RUN - JCL ERROR"], [
        "No message of z/OS in this file says how a step of job QTSTJOB ended.", "The job: JOB NOT RUN - JCL ERROR (IEF452I).",
        _EXIT_TABLE,
        "The job has 2 files JESMSGLG. Only this one was read.", "This rests on the whole file, lines 1 to 1, up to the end of the job."]),
    ("JESYSMSG", [" IAT4401 LOCATE FOR STEP=LOADIT DD=IN1 DSN=QTST.IN", " IAT4404 DATA SET NOT FOUND ON MAIN PROCESSOR",
                  " IAT4401 LOCATE FOR STEP=\xe0LOAD DD=IN1 DSN=QTST.IN", " IAT4405 LOCATE ERROR"], [
        "How the steps of job QTSTJOB ended, listed by Rosetta from the messages of z/OS in this file, in their order. Steps found: 2.",
        "LOADIT: refused before it began (IAT4404)", "a step whose name cannot be shown here: refused before it began (IAT4405)",
        "The job has 2 files JESYSMSG. Only this one was read.",
        "This rests on the whole file, lines 1 to 4. They do not show the end of the job, so ends of steps may be missing."]),
], ids=["started-twice", "table-of-an-exit", "started-twice-messages", "jcl-error", "refused-by-JES3"])
def test_what_is_said_of_the_whole_job_is_quoted_and_a_second_log_is_named(dd: str, log: list[str], says: list[str]) -> None:
    result, opened = _output({2: (dd, "\n".join(log) + "\n"), 8: (dd, "B\n")}, over={"spool_dds": ()}, ddname=dd)
    assert result["content"][0]["text"].split("\n")[1:-1] == [*says, *log] and opened == ["2"]


def _ran(*names: str, over: str | None = None, end: str = "IEF142I {} - STEP WAS EXECUTED - COND CODE 0000") -> str:
    """The messages of one step, its procedure's step first; `over` is the name in the message that it is over."""
    who = " ".join(("QTSTJOB", *names))
    return f" IEF236I ALLOC. FOR {who}\n {end.format(who)}\n{_over(names[0] if over is None else over)}\n"


_UNSHOWN = "a step whose name cannot be shown here"


@pytest.mark.parametrize(("log", "rows"), [
    # What BPXBATCH starts has no IEF236I.
    ([_ran("STEP10"), f" IEF142I QTSTJOB *OMVSEX - STEP WAS EXECUTED - COND CODE 0127\n{_over('*OMVSEX')}\n", _ran("STEP20"),
      _ran("STEP30", end="IEF272I {} - STEP WAS NOT EXECUTED.")],
     ["STEP10: return code 0000", "*OMVSEX: return code 0127", "STEP20: return code 0000", "STEP30: not executed"]),
    # A small letter is the sign @ in another code page. The second one is told as over only.
    ([_ran("STEP10"), _ran("\xe0LOAD", end="IEF472I {} - COMPLETION CODE - SYSTEM=0C7 USER=0000"), f"{_over('\xe0COPY')}\n"],
     ["STEP10: return code 0000", f"{_UNSHOWN}: abend S0C7", f"{_UNSHOWN}: ended, no message says how"]),
    # A program writes such lines while STEP10 runs, and while a step runs whose own name cannot be shown.
    ([_ran("STEP10", end=f"IEF142I QTSTJOB no-name - STEP WAS EXECUTED - COND CODE 0000\n{_over('no-name')}\n IEF142I {{}} - STEP WAS EXECUTED - COND CODE 0004")],
     [f"{_UNSHOWN}: return code 0000 (not certain)", "STEP10: return code 0004"]),
    ([_ran("\xe0LOAD", end=f"IEF142I QTSTJOB GHOST - STEP WAS EXECUTED - COND CODE 0000\n{_over('GHOST')}\n IEF142I {{}} - STEP WAS EXECUTED - COND CODE 0004")],
     ["GHOST: return code 0000 (not certain)", f"{_UNSHOWN}: return code 0004"]),
    # A procedure's step without a name: z/OS then names the calling step alone, and nobody where the step is over.
    ([_ran("FIRST"), _ran("RUN2", over=""), _ran("LAST")], ["FIRST: return code 0000", "RUN2: return code 0000", "LAST: return code 0000"]),
    ([_ran("FIRST"), _ran("RUN2", over="", end="IEF472I {} - COMPLETION CODE - SYSTEM=806 USER=0000 REASON=00000004")],
     ["FIRST: return code 0000", "RUN2: abend S806"]),
    # Nobody knows how COPY ended, so nothing is said of what ran after a last failure.
    ([_ran("LOAD", end="IEF472I {} - COMPLETION CODE - SYSTEM=0C7 USER=0000"), f" IEF236I ALLOC. FOR QTSTJOB COPY\n{_over('COPY')}\n", _ran("SEND")],
     ["LOAD: abend S0C7", "COPY: ended, no message says how", "SEND: return code 0000"]),
], ids=["BPXBATCH", "cannot-be-shown", "a-programs-line", "in-such-a-step", "no-procedure-step-name", "its-abend", "an-end-not-told"])
def test_a_step_with_an_unusual_name_or_none_is_told_like_any_other(log: list[str], rows: list[str]) -> None:
    text = "".join(log) + " IEF375I  JOB/QTSTJOB /START 2026361.0214\n IEF033I  JOB/QTSTJOB /STOP  2026361.0216\n"
    said = _output({3: ("JESYSMSG", text)}, ddname="JESYSMSG")[0]["content"][0]["text"].split("\n")[1:]
    unsure = sum("not certain" in row for row in rows)
    assert said[0].endswith(f"Steps found: {len(rows)}{f', of these not certain: {unsure}' if unsure else ''}.")
    assert said[1:len(rows) + 1] == rows
    behind = ["After *OMVSEX, the last step that ended otherwise than with 0000: 1 ran and ended with 0000 (STEP20), 1 not executed."]
    behind = behind if "*OMVSEX" in text else []
    assert said[len(rows) + 1 + bool(unsure):][:len(behind)] == behind
    assert said[len(rows) + 1 + bool(unsure) + len(behind)] == f"This rests on the whole file, lines 1 to {text.count(chr(10))}, up to the end of the job."


@pytest.mark.parametrize(("log", "status", "rows"), [
    (" IEF236I ALLOC. FOR QTSTJOB S1\n IEF373I STEP/        /START 2026361.0214\n", "ACTIVE", ["S1: began, no message says how it ended"]),
    # So a procedure's step without a name whose end no message tells is in doubt too, with what comes after it.
    (_ran("RUN2", over="", end="IEF285I   QTST.DATA KEPT") + _ran("LAST"), "OUTPUT",
     ["LAST: return code 0000 (not certain)", "RUN2: began, no message says how it ended"]),
], ids=["copied-by-a-program", "its-end-not-told"])
def test_a_nameless_message_alone_does_not_end_the_step_that_runs(log: str, status: str, rows: list[str]) -> None:
    said = _output({3: ("JESYSMSG", log)}, ddname="JESYSMSG", status=status)[0]["content"][0]["text"].split("\n")[1:]
    assert said[0].endswith(f"Steps found: {len(rows) + 1}, of these not certain: {len(rows)}.")
    assert said[1:len(rows) + 2] == ["a step without a name: ended, no message says how (not certain)", *rows]


@pytest.mark.parametrize("asked", [{}, {"from_line": 1}, {"find": ["COND CODE"]}], ids=["window", "read-on", "search"])
def test_the_steps_of_a_long_job_keep_to_their_room_and_those_left_out_are_counted(asked: dict) -> None:
    ends = {n: 16 if n == 390 else 0 for n in range(400)}
    log = "".join(f" IEF142I QTSTJOB S{n:03d} - STEP WAS EXECUTED - COND CODE {code:04d}\n{_over(f'S{n:03d}')}\n" for n, code in ends.items())
    text = _output({3: ("JESYSMSG", log)}, ddname="JESYSMSG", over={"max_bytes": 9000}, **asked)[0]["content"][0]["text"]
    told = text[text.index("How the steps"):text.index("so ends of steps may be missing.")].split("\n")
    left = re.search(r"lack of room: (\d+) with return code 0000\.", text)
    assert "S390: return code 0016" in told and left and int(left[1]) == 400 - sum(": return code" in line for line in told)
    assert len(text.encode()) <= 9000 and len("\n".join(told).encode()) <= 2000


def test_no_drawn_log_makes_a_step_end_as_it_did_not() -> None:
    """Whole logs, logs cut anywhere and logs with lines of a program. What is told as certain happened, in that order, and no abend that
    the file holds is left out without a word."""
    played = 0
    for seed in range(300):
        draw = random.Random(seed)
        steps = [(draw.choice(("A1", "A2", "GO")), draw.choice(("", "GO", "A1")), draw.choice((0, 0, 4, 12, "0C7", "222", None)))
                 for _ in range(draw.randint(1, 7))]
        lines: list[tuple[str, tuple[str, str] | None]] = []
        for step, within, code in steps:
            who = " ".join(filter(None, ("QTSTJOB", within, step)))
            shown = step + (within and f".{within}")
            if code is None:
                lines.append((f" IEF272I {who} - STEP WAS NOT EXECUTED.", (shown, "not executed")))
            else:
                lines.append((f" IEF236I ALLOC. FOR {who}", None))
                if draw.random() < 0.3:  # by the program
                    fake = draw.choice(("QTSTJOB", "QTSTOTHR"))
                    lines.append((f" IEF142I {fake} {draw.choice(('A1', 'ZZ'))} - STEP WAS EXECUTED - COND CODE 0099", None))
                    lines += [(line, None) for line in _over("ZZ").split("\n")] if draw.random() < 0.5 else []
                lines.append((f" IEF142I {who} - STEP WAS EXECUTED - COND CODE {code:04d}", (shown, f"return code {code:04d}"))
                             if isinstance(code, int) else
                             (f" IEF472I {who} - COMPLETION CODE - SYSTEM={code} USER=0000", (shown, ("cancelled, " if code == "222" else "")
                                                                                            + f"abend S{code}")))
            lines += [(line, None) for line in _over(within or step).split("\n")]
        log = "".join(line + "\n" for line, _ in lines)
        log = log[:draw.randrange(1, len(log) + 1)] if draw.random() < 0.6 else log
        came = [end for (_, end) in lines[:log.count("\n")] if end]
        ends = StepEnds("QTSTJOB", "JESYSMSG", "latin-1")
        feed, size = ends.watching(lambda _chunk: True), draw.choice((1, 50, 9999))
        for at in range(0, len(log), size):
            feed(log[at:at + size].encode())
        ends.finish(whole=False)
        told = [(row[1], row[2]) for row in (re.fullmatch(r"([\w.]+): (.*)", line) for line in ends.lines(9999)) if row and "began" not in row[2]]
        left = iter(came)
        assert all(one in left for one in told if "(not certain)" not in one[1]), (seed, told, came)
        assert sum("abend" in how for _, how in told) == sum("abend" in how for _, how in came), (seed, told, came)
        played += bool(told)
    assert played >= 200


def test_the_agent_keeps_what_is_said_of_the_steps_apart_from_the_lines_of_the_log(monkeypatch: Any) -> None:
    monkeypatch.setattr(live_state, "_utc_now", lambda: _AT)
    asked = answer_tools.validated_read(answer_tools.Action("tool", tool="jes_spool_read", args={"job_id": "JOB04711", "ddname": "JESYSMSG"}),
                                        ("jes_spool_read",))
    assert not isinstance(asked, str), asked
    client = SimpleNamespace(call_tool=lambda _name, args, *_, **__: _output({3: ("JESYSMSG", _SYSTEM)}, **args)[0])
    seen = live_state.read_named(_settings(tool_research_tools="jes_spool_read"), client, "r", live_state.ZosJobLog, asked, "tag", step=1)  # type: ignore[arg-type]
    assert seen.lead == "".join(line + "\n" for line in _TOLD) and seen.body.rstrip("\n") == _SYSTEM.rstrip("\n")
    assert _TOLD[4] in seen.prompt_block(4000)[0] and source_place(seen, 1) == (1, False)


@pytest.mark.anyio
async def test_a_planner_goes_from_a_jobs_files_to_the_lines_of_a_dump_and_the_ledger_names_each_part(caplog: Any, capsys: Any, monkeypatch: Any) -> None:
    caplog.set_level("DEBUG")
    monkeypatch.setattr(live_state, "_utc_now", lambda: _AT)
    files = {3: ("JESMSGLG", "IEF450I\r\n"), 7: ("CEEDUMP", _dump(10_000)), 8: ("CEEDUMP", " SECOND\r\n"), 9: ("SYSPRINT", "NO\r\n")}
    settings = _settings(tool_research_tools="jes_spool_read", tool_research_guidance_enabled=True, tool_research_max_zos_calls=4, **_LISTED)
    client = SimpleNamespace(call_tool=lambda _name, args, *_, **__: _output(files, **args)[0])

    async def read(asked: Any, step: int, _timeout: float) -> live_state.ZosObservation:
        return live_state.read_named(settings, client, "r", TOOLS[asked.tool].kind, asked, "tag", step=step)  # type: ignore[arg-type, type-var]

    model = ScriptedModel(*(json.dumps({"tool": "jes_spool_read", "args": {"job_id": "JOB04711", **args}}) for args in (
        {"ddname": "SYSPRINT"}, {}, {"ddname": "CEEDUMP"}, {"ddname": "CEEDUMP", "spool_id": 7},
        {"ddname": "CEEDUMP", "spool_id": 7, "find": ["QTFIND"], "from_line": 9})), '{"done": true}')
    ledger = await _run(model, read, catalogue=("jes_spool_read",), searched=("Why did JOB04711 fail?",), settings=settings)  # type: ignore[arg-type]
    record, prompts = tools_for(settings, None)["jes_spool_read"], _prompts(model)
    assert record.line in prompts[0] and "JESMSGLG, JESYSMSG, CEEDUMP or SYSUDUMP" in record.usage and record.usage in prompts[1]
    assert "spool_id 8: CEEDUMP, step STEP8" in prompts[2] and "Traceback 12; Storage" in prompts[4]
    mark, at = "[z/OS observation] JOB04711", f"z/OS, acquired_at {_AT}, outcome:"
    said = [f"{mark}: job files listed from {at} complete.", f"{mark}(CEEDUMP): job files listed from {at} complete.",
            f"{mark}.7(CEEDUMP): lines read from {at} truncated (lines: 1 to 150 and 9951 to 10000). Only part of the file was read.",
            (f"{mark}.7(CEEDUMP): lines searched in {at} truncated (lines looked through: 9 to 10000, lines found: 0, shown: 0). Only part "
             "was looked through or shown.")]
    assert [obs.ledger_line() for obs in ledger.observations] == said
    assert "(lines: 1 to 149). Only part" in ledger.observations[2].ledger_line(51 * 140)  # the end did not reach the prompt
    assert not any(map(parse_line, said)) and not {"QTFIND", "00000000", "SECOND"} & set(re.findall(r"\w+", caplog.text + str(capsys.readouterr())))
