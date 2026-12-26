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
    listed, opened = _output({2: ("JESMSGLG", "A\n"), 8: ("JESMSGLG", "B\n")}, ddname="JESMSGLG", **job)
    assert listed["content"][0]["text"].split("\n")[1].startswith(says) and opened == []


def _dump(lines: int) -> str:
    """A dump of 133 characters a line, over several blocks: headings at lines 3, 12, 4000 and 9000, a password near both ends."""
    text = {3: "1CEE3DMP V9: invented", 12: " Traceback:", 4000: "0Storage for Active Routines:", 9000: "0Storage for active routines:",
            5000: " NO Traceback: HERE", **dict.fromkeys((9, lines - 9), " USER QTST PASSWORD(QTSECRET)")}
    return "".join(text.get(n, f" {n:08X}  00000000 40404040").ljust(133) + "\r\n" for n in range(1, lines + 1))


def test_a_long_dump_comes_as_its_first_and_last_lines_with_the_lines_of_its_headings() -> None:
    result, _ = _output({7: ("CEEDUMP", _dump(10_000))}, ddname="CEEDUMP")
    head, rows = _parts(result)
    assert head == [
        "This file is spool_id 7: CEEDUMP, step STEP7, size 99.",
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
    assert said in head[1] and list(rows) == [*range(1, 151)] and not result["structuredContent"]["end"]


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
