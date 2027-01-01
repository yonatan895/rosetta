"""The map of one step of a job (ADR-0033): from EXEC PGM= to its programs, their sources and DD statements, and to what was not found out."""

from __future__ import annotations

import random
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from rosetta.agent import live_reads
from rosetta.agent import member_references as jcl_rules
from rosetta.agent.follow import for_step
from rosetta.agent.live_state import map_request
from rosetta.mcp import bridge, program_map, program_text, server, step_map
from rosetta.mcp.backend import DatasetAttributes, MemberListing, MemberRow
from rosetta.program_reader.enterprise_cobol.views import HERE, Link
from rosetta.site_map import Refused, load
from rosetta.site_tools import contract
from tests.load_modules import ebcdic, enterprise_cobol, load_module
from tests.mock_zos_backend import MockZosBackend
from tests.program_objects import program_object
from tests.test_program_reader import READS, _drawing, _set_aside

JCL, PROC, LOAD, MORE, SOURCE, OLD = "QTST.JCL", "QTST.PROC", "QTST.LOAD", "QTST.MORE.LOAD", "QTST.COBOL", "QTST.OLD.COBOL"
LINK, GONE = "QTST.LINK.LOAD", "QTST.GONE"  # the second one z/OS does not give
PROGRAMS, TEXT = DatasetAttributes("online", "U", 0, 32760, "PO"), DatasetAttributes("online", "FB", 80, 27920, "PO")
PAIRED = {"procedures": [PROC], "sources": {LOAD: [SOURCE, OLD], MORE: [SOURCE]}}
# The binder's record of a patch by SPZAP: of section 1, on day 100 of 2024.
ZAP = b"\x80\x10\x01\x01\x00\x01\x24\x10\x0f" + ebcdic("FIX00001")
# And its record of a compile: of section 1, on the same day.
COMPILED = b"\x80\x14\x84\x80\x01\0" + ebcdic("569623400 ") + b"\x01\x06\x24\x10\x0f"
# A CALL by the run-time routine that looks for the name in a field when the program runs; without the name the field is not filled here.
_CALL = "D203D1C0A00E D203D1C8A00E 4120A012 5020D1C4 4110D1C0 5830905C 58F03100 05EF"


def program(name: str, calls: str = "", when: str = "20240311102240") -> bytes:
    """A program of Enterprise COBOL, whose section has this name, with one CALL."""
    made = enterprise_cobol(code=_CALL, constants="00000000" + ebcdic(calls.ljust(8)).hex())
    for old, new in (("QTSTCOBL", name.ljust(8)), ("QTSTINIT", "IGZCBSO "), ("QTSTSUB ", "IGZCFCC "), ("20201231235959", when)):
        made = made.replace(ebcdic(old), ebcdic(new))
    return made


class Site(MockZosBackend):
    """Members by their full names: a text, a program, (text, date of change), or the name of the program that an alias stands for. A list
    is cut behind so many members."""

    def __init__(self, members: dict[str, Any], cut: int = 9999, **more: Any) -> None:
        held: dict[str, list[MemberRow]] = {}
        content: dict[str, Any] = {}
        for full, what in members.items():
            library, name = full.removesuffix(")").split("(")
            text, date = what if isinstance(what, tuple) else (what, None)
            alias = text if library in (LOAD, MORE) and isinstance(text, str) else None
            held.setdefault(library, []).append(MemberRow(name, date, None, alias))
            content[full] = text
        super().__init__(datasets=content, attributes={name: PROGRAMS if name.endswith("LOAD") else TEXT for name in (JCL, PROC, LOAD, MORE, LINK, SOURCE, OLD)}, **more)
        self.held, self.cut, self.truncated = held, cut, False
        self.chart: Any = None
        self.data: dict[str, Any] = {}

    def list_members(self, library: str, prefix: str | None, *, until: float | None = None) -> MemberListing:
        super().list_members(library, prefix) if library in self._listings else self.calls.append(("list_members", library, prefix))
        rows = [row for row in self.held.get(library, ()) if row.name.startswith(prefix or "")]
        return MemberListing("load", tuple(rows[:self.cut]), len(rows), 0, "line_cap" if len(rows) > self.cut else False)


def step(members: dict[str, Any], name: str = "RUN", site: dict[str, Any] | None = None, cut: int = 9999, member: str = "JOB", further: bool = False, **over: Any) -> tuple[list[str], Site]:
    """The lines of the connector's answer, without its frame."""
    there = Site(members, cut)
    config = bridge.FTPConfig(host="h", user="u", password="p", program_reader=True, program_map=True, **{"security_product_decides": ("datasets",), **over})
    reply = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "zos_program_map", "arguments": {"job": f"{JCL}({member})", **({"step": name} if name else {}), "site": PAIRED if site is None else site},
        "_meta": {"rosetta/audit-tag": "a" * 64, "rosetta/rows": True, "rosetta/further": further}}}, config, lambda _: there)
    assert reply is not None
    assert not reply["result"]["isError"], reply
    there.data = reply["result"]["structuredContent"].pop("data")
    assert "why" in there.data or contract.answer_problem("zos_program_map", {"ok": True, "why": "", **there.data}) == ""
    there.truncated = reply["result"]["structuredContent"]["truncated"]
    lines = reply["result"]["content"][0]["text"].split("\n")[1:-1]
    there.chart = _set_aside(reply["result"], whole=not any(" ".join(line.split()[-2:]) in ("not followed", "not found") or line.startswith("Not worked out") for line in lines)
                             and " It is not certain that " not in lines[0])
    return lines, there


def part(lines: list[str], title: str) -> list[str]:
    """What stands under a heading, blanks between the columns counted as one."""
    at = lines.index(title) + 1
    end = next((n for n in range(at, len(lines)) if not lines[n]), len(lines))
    return [" ".join(line.split()) for line in lines[at:end]]


def dds(lines: list[str]) -> dict[str, list[str]]:
    """What stands behind each DD name of the step, in its order."""
    found: dict[str, list[str]] = {}
    name = ""
    for line in lines[lines.index("DD statements:") + 2:]:
        name = line.partition(" ")[0] or name
        found.setdefault(name, []).append(re.split(" {2,}", line)[1])
    return found


def test_a_step_in_a_procedure_is_told_with_its_programs_sources_and_files() -> None:
    lines, _ = step({
        f"{JCL}(JOB)": "//JOB JOB\n//CALC EXEC MONTHLY,LIB=LOAD\n//RUN.OUT DD SYSOUT=*\n//RUN.NEW DD DSN=QTST.NEW,DISP=SHR",
        f"{PROC}(MONTHLY)": "//MONTHLY PROC LIB=TEST\n//FIRST EXEC PGM=IEFBR14\n//RUN EXEC PGM=QTSTA,PARM='LIB=&LIB'\n//STEPLIB DD DSN=QTST.&LIB,DISP=SHR\n"
                            "//  DD DSN=QTST.MORE.LOAD,DISP=SHR\n//OUT DD DSN=QTST.OUT,DISP=SHR\n",
        f"{LOAD}(QTSTA)": program("QTSTA", "QTSTB"), f"{MORE}(QTSTB)": ZAP + program("QTSTB", "QTSTC", "20200101000000"),
        f"{SOURCE}(QTSTA)": ("", "2024/03/11 10:22"), f"{OLD}(QTSTA)": ("", "2024/03/11 10:23"), f"{SOURCE}(QTSTB)": "",
    })
    assert lines[0] == "Step CALC.RUN of QTST.JCL(JOB) runs PGM=QTSTA (QTST.PROC(MONTHLY) line 3, called in QTST.JCL(JOB) line 2)."
    assert "in this order: QTST.LOAD, QTST.MORE.LOAD." in lines[2]
    assert part(lines, "Programs:")[1:] == [
        "QTSTA QTST.LOAD EXEC PGM, PARM LIB=LOAD", "section QTSTA part of QTSTA 2024-03-11 10:22:40", "CALL QTSTB QTST.MORE.LOAD 2020-01-01 00:00:00", "CALL QTSTC not followed"]
    assert part(lines, "Sources:")[1:] == [
        "QTSTA 2024-03-11 10:22:40 QTST.COBOL(QTSTA) 2024/03/11 10:22 not changed since the compile: fits, not proven",
        "QTST.OLD.COBOL(QTSTA) 2024/03/11 10:23 changed after the compile: does not fit, unless only saved again",
        "QTSTB 2020-01-01 00:00:00 QTST.COBOL(QTSTB) no date to compare: open; patched by SPZAP on 2024-04-09, which no source shows"]
    assert part(lines, "DD statements:")[3:] == ["OUT SYSOUT=* no use seen", "NEW QTST.NEW no use seen"]
    assert part(lines, "Not resolved:") == [
        ("- not in the step's libraries: z/OS takes it from the link pack area or the link list, or the call fails; a copy in another library is not used, "
         "unless the program opens that library itself: QTSTC (CALL in QTSTB)")]
    parts = ["Programs:", "Not resolved:", "Sources:", "DD statements:"]
    assert [one for one in lines if one in parts] == parts, "what is missing stands before the long tables"


def test_a_tool_of_the_site_gets_each_call_of_a_step_as_a_row_and_why_it_was_not_followed() -> None:
    job = (f"//JOB JOB\n//RUN EXEC PGM=IKJEFT01\n//STEPLIB DD DSN={LOAD},DISP=SHR\n// DD DSN={GONE},DISP=SHR\n//SYSEXEC DD DSN={PROC},DISP=SHR\n"
           "//SYSTSIN DD *\n CALL *(QTSTA)\n %QTSTX\n")
    members = {f"{JCL}(JOB)": job, f"{LOAD}(QTSTA)": program("QTSTA", "QTSTB"), f"{LOAD}(QTSTB)": program("QTSTB", "QTSTC"), f"{PROC}(QTSTX)": "say 1"}
    _, there = step(members)
    assert there.data == {"whole": True, "rows": [
        {"program": "", "library": "", "how": "EXEC", "name": "QTSTA", "to": "QTSTA", "to_library": LOAD, "certain": True, "why": ""},
        {"program": "", "library": "", "how": "EXEC", "name": "QTSTX", "to": "QTSTX", "to_library": PROC, "certain": True, "why": "exec"},
        {"program": "QTSTA", "library": LOAD, "how": "CALL", "name": "QTSTB", "to": "QTSTB", "to_library": LOAD, "certain": True, "why": ""},
        {"program": "QTSTB", "library": LOAD, "how": "CALL", "name": "QTSTC", "to": "", "to_library": "", "certain": True, "why": "not_searched"}]}
    members[f"{LOAD}(QTSTB)"] = program("QTSTB", "CEEXYZ")
    assert step(members)[1].data["rows"][-1] == {
        "program": "QTSTB", "library": LOAD, "how": "CALL", "name": "CEEXYZ", "to": "", "to_library": "", "certain": True, "why": "run_time"}
    for name, why in (("NONE", "not_readable"), ("", "not_one")):
        assert step({f"{JCL}(JOB)": "//JOB JOB\n//A EXEC PGM=IEFBR14\n//B EXEC PGM=IEFBR14\n"}, name)[1].data == {"why": why}


@pytest.mark.parametrize(("name", "first"), [("", ""), ("NONE", "QTST.JCL(JOB) has no step NONE. "), ("QTSTA", "QTSTA stands for more than one step. ")])
def test_the_steps_are_listed_where_none_or_more_than_one_is_meant(name: str, first: str) -> None:
    lines, _ = step({f"{JCL}(JOB)": "//ONE EXEC PGM=QTSTA\n//TWO EXEC PGM=QTSTA\n//SQL EXEC PGM=IKJEFT01\n//SYSTSIN DD *\n DSN S(DB2A)\n RUN PROG(QTSTB)\n END\n"}, name)
    assert lines[0] == f'{first}Steps of QTST.JCL(JOB), one of which "step" can name:'
    assert [" ".join(line.split()) for line in lines[2:5]] == ["ONE PGM=QTSTA", "TWO PGM=QTSTA", *(["SQL PGM=IKJEFT01 QTSTB (RUN in SYSTSIN line 2)"] if name != "QTSTA" else [""])]


def test_a_step_is_also_found_by_its_program() -> None:
    assert step({f"{JCL}(JOB)": "//ONE EXEC PGM=QTSTA\n//TWO EXEC PGM=QTSTB\n"}, "QTSTB")[0][0].startswith("Step TWO of ")


@pytest.mark.parametrize(("commands", "row"), [
    ([" CALL 'QTST.LOAD(QTSTA)' 'A B'"], "QTSTA QTST.LOAD CALL in SYSTSIN line 1, PARM A B"),
    ([" CALL *(QTSTA)"], "QTSTA QTST.MORE.LOAD, an alias of QTSTB, which can have an entry of its own CALL in SYSTSIN line 1"),  # as the job's libraries have it
    ([" TSOEXEC CALL *(QTSTA)"], "QTSTA QTST.MORE.LOAD, an alias of QTSTB, which can have an entry of its own CALL in SYSTSIN line 1"),
    (["  DSN SYSTEM(DB2A)", "  RUN PROGRAM(QTSTA) PLAN(QTSTP) -".ljust(72) + "00000200", "    LIB('QTST.LOAD') PARMS('X')"], "QTSTA QTST.LOAD RUN in SYSTSIN line 2, DB2 DB2A, plan QTSTP, PARM X"),
    ([" %QTSTX ONE"], "exec QTSTX QTST.OLD.COBOL command in SYSTSIN line 1, ONE"),
    ([" QTSTA ONE"], "QTSTA QTST.MORE.LOAD, an alias of QTSTB, which can have an entry of its own command in SYSTSIN line 1, ONE"),
    ([" QTSTX ONE"], "command QTSTX ? QTST.OLD.COBOL command in SYSTSIN line 1, ONE"),  # a program of the system with this name would be taken first
    ([" DSN SYSTEM(DB2A)", " %QTSTX", " END"], "exec QTSTX QTST.OLD.COBOL command in SYSTSIN line 2"),
    ([" CALL LOAD(QTSTA)"], "QTSTA not followed CALL in SYSTSIN line 1"),
    ([" DSN S(DB2A)", " RUN PROG(QTSTA) LIB(LOAD)"], "QTSTA not followed RUN in SYSTSIN line 2, DB2 DB2A, plan QTSTA"),
    ([" LISTCAT LEVEL(QTST)"], "(no name) not followed IKJEFT01"),
])
def test_what_tso_in_batch_starts(commands: list[str], row: str) -> None:
    lines, _ = step({f"{JCL}(JOB)": "\n".join([f"//RUN EXEC PGM=IKJEFT01\n//STEPLIB DD DSN={MORE},DISP=SHR\n//SYSEXEC DD DSN={OLD},DISP=SHR\n//SYSTSIN DD *", *commands]),
                     f"{LOAD}(QTSTA)": program("QTSTA", "QTSTA"), f"{MORE}(QTSTA)": "QTSTB", f"{MORE}(QTSTB)": program("QTSTB", "QTSTA"), f"{OLD}(QTSTX)": ""})
    assert part(lines, "Programs:")[1] == row
    assert lines[2].endswith(" For QTSTA and what it calls QTST.LOAD was searched first.") == ("QTST.LOAD" in row)


def test_commands_that_an_unread_include_can_hold_are_not_told_as_missing() -> None:
    for behind, why in (("", "neither PARM nor SYSTSIN names a program: IKJEFT01"), ("// INCLUDE MEMBER=NONE\n", "not in what was read of this step; INCLUDE NONE can have it: SYSTSIN")):
        assert f"- {why}" in part(step({f"{JCL}(JOB)": f"//RUN EXEC PGM=IKJEFT01\n{behind}"})[0], "Not resolved:")


@pytest.mark.parametrize(("first", "db2", "reasons"), [
    ("*\n DSN SYSTEM(DB2A)", "DB2A", []),
    (f"DSN={GONE}(CARD),DISP=SHR", "not known", [f"{GONE}(CARD) was not read: SYSTSIN"]),
])
def test_tso_reads_several_inputs_as_one(first: str, db2: str, reasons: list[str]) -> None:
    lines, _ = step({f"{JCL}(JOB)": f"//RUN EXEC PGM=IKJEFT01\n//STEPLIB DD DSN={LOAD},DISP=SHR\n//SYSTSIN DD {first}\n//  DD DSN={PROC}(CARD),DISP=SHR\n",
                     f"{PROC}(CARD)": " RUN PROGRAM(QTSTA)\n END\n", f"{LOAD}(QTSTA)": program("QTSTA", "QTSTA")})
    assert f"QTSTA QTST.LOAD RUN in {PROC}(CARD) line 1, DB2 {db2}, plan QTSTA" in part(lines, "Programs:")
    assert [one[2:] for one in part(lines, "Not resolved:") if "SYSTSIN" in one] == reasons


@pytest.mark.parametrize(("systsin", "why"), [
    (f"DSN={GONE}(CARD),DISP=SHR", f"{GONE}(CARD) was not read: SYSTSIN"), ("DSN=QTST.CARDS,DISP=SHR", "QTST.CARDS was not read: SYSTSIN"),
    ("DUMMY", "neither PARM nor SYSTSIN names a program: IKJEFT01"), ("*", "neither PARM nor SYSTSIN names a program: IKJEFT01"),
])
def test_commands_that_were_not_read_are_not_told_as_missing(systsin: str, why: str) -> None:
    assert part(step({f"{JCL}(JOB)": f"//RUN EXEC PGM=IKJEFT01\n//SYSTSIN DD {systsin}\n"})[0], "Not resolved:")[-1] == f"- {why}"


def test_commands_behind_the_part_that_was_read_are_not_known() -> None:
    card = " CALL 'QTST.LOAD(QTSTA)'\n" + "/* MORE */\n" * 9999 + " CALL 'QTST.LOAD(QTSTB)'\n"
    lines, there = step({f"{JCL}(JOB)": f"//RUN EXEC PGM=IKJEFT01\n//SYSTSIN DD DSN={JCL}(CARD),DISP=SHR\n", f"{JCL}(CARD)": card}, max_bytes=8192)
    assert "- the rest of QTST.JCL(CARD) was not read: SYSTSIN" in part(lines, "Not resolved:") and there.truncated
    lines, there = step({f"{JCL}(JOB)": f"//RUN EXEC PGM=IKJEFT01\n//SYSTSIN DD *\n{card}"}, max_bytes=8192)
    assert part(lines, "Programs:")[1:] == ["QTSTA not found CALL in SYSTSIN line 1", "(no name) not followed SYSTSIN"] and there.truncated
    assert "- the rest of QTST.JCL(JOB) was not read: SYSTSIN" in part(lines, "Not resolved:")


def test_a_procedure_that_was_not_found_is_told_with_the_libraries_that_were_searched() -> None:
    lines, _ = step({f"{JCL}(JOB)": "// JCLLIB ORDER=QTST.COBOL\n//A EXEC MONTHLY\n", f"{PROC}(MONTHLY)": "//RUN EXEC PGM=QTSTA\n"}, "", {})
    assert lines[0].startswith("Step A of QTST.JCL(JOB) runs procedure MONTHLY, of which no step was read")
    assert part(lines, "Not resolved:")[-1] == "- not in QTST.COBOL; the system's own libraries, which are not known here, were not searched: EXEC MONTHLY of QTST.JCL(JOB)"


def test_a_member_is_screened_like_every_other_read() -> None:
    lines, _ = step({f"{JCL}(JOB)": f"//RUN EXEC PGM=QTSTA,PARM='PASSWORD=ABCDEF,X=1'\r\n//STEPLIB DD DSN={LOAD},DISP=SHR\r\n", f"{LOAD}(QTSTA)": program("QTSTA")})
    assert part(lines, "Programs:")[1] == "QTSTA QTST.LOAD EXEC PGM, PARM PASSWORD=[REDACTED],X=1"
    assert "ABCDEF" not in "\n".join(lines)


@pytest.mark.parametrize(("runs", "rows"), [
    ("DFSRRC00,PARM=(BMP,QTSTA,QTSTPSB)", ["QTSTA QTST.LOAD DFSRRC00, region type BMP, PSB QTSTPSB", "section QTSTA part of QTSTA 2024-03-11 10:22:40", "CALL QTSTA QTST.LOAD above"]),
    ("DFSRRC00,PARM='ULU,QTSTU,QTSTDBD'", ["QTSTU not found DFSRRC00, region type ULU, DBD QTSTDBD"]),
    ("IRXJCL,PARM='QTSTX A b'", ["exec QTSTX QTST.OLD.COBOL IRXJCL, A b"]),
    ("IRXJCL,PARM=QTSTP", ["exec QTSTP not found IRXJCL"]),  # outside TSO nothing is looked for behind SYSPROC
    ("DFSRRC00,PARM='MSG,001'", ["DFSRRC00 not found EXEC PGM, PARM MSG,001"]),  # the queue names its programs, not the JCL
])
def test_other_programs_that_start_what_their_parm_names(runs: str, rows: list[str]) -> None:
    lines, _ = step({f"{JCL}(JOB)": f"//RUN EXEC PGM={runs}\n//STEPLIB DD DSN={LOAD},DISP=SHR\n//SYSEXEC DD DSN={OLD},DISP=SHR\n//SYSPROC DD DSN={SOURCE},DISP=SHR\n",
                     f"{LOAD}(QTSTA)": program("QTSTA", "QTSTA"), f"{OLD}(QTSTX)": "", f"{SOURCE}(QTSTP)": ""})
    assert part(lines, "Programs:")[1:] == rows


VENDOR = {f"{JCL}(JOB)": f"//RUN EXEC PGM=VNDMAIN\n//STEPLIB DD DSN={MORE},DISP=SHR\n//  DD DSN={LOAD},DISP=SHR\n",
          f"{MORE}(VNDMAIN)": load_module({"VNDMAIN": bytes.fromhex("90ECD00C 05C0 58F0C012 05EF 58F0C016 05EF 98ECD00C 07FE") + bytes(8)}, {0x18: "VNDTWO", 0x1C: "QTSTEXIT"}),
          f"{MORE}(VNDTWO)": program("VNDTWO"), f"{LOAD}(QTSTEXIT)": program("QTSTEXIT", "VNDTWO")}


def test_a_program_of_a_library_without_sources_is_named_and_not_followed() -> None:
    lines, there = step(VENDOR, site={"sources": {LOAD: [SOURCE]}})
    assert part(lines, "Programs:")[3:] == [
        "CALL VNDTWO ? not followed", "CALL QTSTEXIT ? QTST.LOAD 2024-03-11 10:22:40", "CALL VNDTWO not followed"]
    assert part(lines, "Not resolved:") == [
        "- in QTST.MORE.LOAD, for which no source library is known: VNDTWO (CALL in VNDMAIN), VNDTWO (CALL in QTSTEXIT)",
        "- no source library is known for QTST.MORE.LOAD: VNDMAIN", "- no source member of this name in QTST.COBOL: QTSTEXIT"]
    assert [call[2] for call in there.calls if call[0] == "stream_dataset"] == ["JOB", "VNDMAIN", "QTSTEXIT"]


def test_a_program_of_the_step_is_read_also_where_another_one_called_it_first() -> None:
    lines, _ = step({f"{JCL}(JOB)": f"//RUN EXEC PGM=IKJEFT01\n//STEPLIB DD DSN={LOAD},DISP=SHR\n//  DD DSN={MORE},DISP=SHR\n//SYSTSIN DD *\n CALL *(QTSTA)\n CALL *(QTSTB)\n",
                     f"{LOAD}(QTSTA)": program("QTSTA", "QTSTB"), f"{MORE}(QTSTB)": program("QTSTB", "QTSTA")}, site={"sources": {LOAD: [SOURCE]}})
    assert part(lines, "Programs:")[3:] == [
        "CALL QTSTB not followed", "QTSTB QTST.MORE.LOAD CALL in SYSTSIN line 2", "section QTSTB part of QTSTB 2024-03-11 10:22:40", "CALL QTSTA QTST.LOAD above"]


def test_the_source_can_have_the_name_of_the_program_and_not_of_its_section() -> None:
    """Two programs with one PROGRAM-ID: the member with the name of the section is the source of the other one."""
    lines, _ = step({f"{JCL}(JOB)": f"//RUN EXEC PGM=QTSTB\n//STEPLIB DD DSN={LOAD},DISP=SHR\n", f"{LOAD}(QTSTB)": program("QTSTA", "QTSTA"),
                     f"{SOURCE}(QTSTA)": ("", "2024/03/11 10:00"), f"{SOURCE}(QTSTB)": ("", "2024/03/11 10:01")}, site={"sources": {LOAD: [SOURCE]}})
    assert part(lines, "Sources:")[1:] == [
        "QTSTA 2024-03-11 10:22:40 QTST.COBOL(QTSTA) 2024/03/11 10:00 not changed since the compile: fits, not proven",
        "QTST.COBOL(QTSTB) 2024/03/11 10:01 not changed since the compile: fits, not proven"]


def test_without_a_site_map_every_program_is_followed() -> None:
    lines, there = step(VENDOR, site={})
    assert [call[2] for call in there.calls if call[0] == "stream_dataset"] == ["JOB", "VNDMAIN", "VNDTWO", "QTSTEXIT"]
    assert part(lines, "Sources:") == ["none"]


@pytest.mark.parametrize("marked", [True, False])
def test_an_alias_of_a_program_object_is_told_with_where_it_begins_whether_the_list_marks_it_or_not(marked: bool) -> None:
    there = program_object(2, program("QTSTB"), names={"QTSTM": 0, "QTSTB": 0})
    lines, _ = step({f"{JCL}(JOB)": f"//RUN EXEC PGM=QTSTB\n//STEPLIB DD DSN={LOAD},DISP=SHR\n", f"{LOAD}(QTSTM)": there, f"{LOAD}(QTSTB)": "QTSTM" if marked else there})
    assert part(lines, "Programs:")[1] == "QTSTB QTST.LOAD, an alias of QTSTM, entered at QTSTB EXEC PGM"


def test_a_member_behind_the_end_of_a_cut_list_is_asked_for_by_its_name() -> None:
    lines, there = step({f"{JCL}(JOB)": f"//RUN EXEC PGM=QTSTB\n//STEPLIB DD DSN={LOAD},DISP=SHR\n", f"{LOAD}(QTSTA)": program("QTSTA", "QTSTA"), f"{LOAD}(QTSTB)": "QTSTA",
                         f"{SOURCE}(FIRST)": "", f"{SOURCE}(QTSTA)": ("", "2024/01/01 10:00")}, cut=1)
    assert part(lines, "Programs:")[1] == "QTSTB QTST.LOAD, an alias of QTSTA, which can have an entry of its own EXEC PGM"
    assert part(lines, "Sources:")[1].startswith("QTSTA 2024-03-11 10:22:40 QTST.COBOL(QTSTA) 2024/01/01")
    assert ("list_members", SOURCE, "QTSTA") in there.calls


def test_a_name_with_the_variable_of_a_scheduler_is_no_library() -> None:
    lines, there = step({f"{JCL}(JOB)": "//RUN EXEC PGM=QTSTA\n//STEPLIB DD DSN=QTST.%%ENV..LOAD,DISP=SHR\n"})
    assert "in this order: QTST.%%ENV..LOAD (not searched: it is not a complete z/OS name). " in lines[2]
    assert part(lines, "Not resolved:")[0].startswith("- not in the libraries that were searched: z/OS takes it from QTST.%%ENV..LOAD (not searched for it), from the link pack area or the link list, or")
    assert not [call for call in there.calls if "%%" in str(call)]


def test_what_an_exec_of_a_procedure_puts_in_place_of_its_own() -> None:
    """PARM without a step is for the first one and takes that of the others away. A DD statement without a step is for that of the one before it, else
    for the first, and one without operands leaves the one that it stands for."""
    members = {f"{JCL}(JOB)": "//A EXEC P,PARM='NEW'\n//TWO.IN DD\n//  DD DSN=QTST.B2,DISP=SHR\n//SYSUT1 DD DSN=QTST.C,DISP=SHR\n//B EXEC P,PARM.TWO='OWN'\n//IN DD DSN=QTST.D,DISP=SHR\n",
               f"{PROC}(P)": "//ONE EXEC PGM=QTSTA,PARM=ONE\n//TWO EXEC PGM=QTSTB,PARM=TWO\n//IN DD DSN=QTST.A,DISP=SHR\n//  DD DSN=QTST.B,DISP=SHR\n"}
    said = {name: step(members, name)[0] for name in ("A.ONE", "A.TWO", "B.ONE", "B.TWO")}
    assert [part(lines, "Programs:")[1].partition("EXEC PGM")[2] for lines in said.values()] == [", PARM NEW", "", ", PARM ONE", ", PARM OWN"]
    assert {name: [line.split()[:2] for line in part(lines, "DD statements:")[1:]] for name, lines in said.items()} == {
        "A.ONE": [], "A.TWO": [["IN", "QTST.A"], ["QTST.B2"], ["SYSUT1", "QTST.C"]], "B.ONE": [["IN", "QTST.D"]], "B.TWO": [["IN", "QTST.A"], ["QTST.B"]]}


MONTHLY = (f"//RUN EXEC PGM=QTSTA,PARM=OWN,COND=(0,NE)\n//STEPLIB DD DSN={LOAD},DISP=SHR\n//IN DD DSN=QTST.IN,DISP=SHR\n//  DD DSN=QTST.IN2,DISP=SHR\n"
           "//OUT DD DSN=QTST.OUT,DISP=OLD\n//PRT DD SYSOUT=*\n//NUL DD DUMMY,DSN=QTST.NUL,DISP=SHR\n"
           "//NIL DD DSN=NULLFILE\n//SHR DD DSNAME=NULLFILE,DISP=SHR\n//DEV DD PATH='/dev/null'\n//CARD DD *\nONE\n/*\n//LAST EXEC PGM=QTSTB,COND=EVEN\n")
NAMELESS = "no name is given, so it is a temporary data set"


def monthly(behind: str = "", operands: str = "", name: str = "RUN", procedure: str = MONTHLY, before: str = "", **more: Any) -> list[str]:
    """The map of a step of this procedure, with the operands of the EXEC that calls it and the statements behind that."""
    return step({f"{JCL}(JOB)": f"{before}//CALC EXEC MONTHLY{operands}\n{behind}\n", f"{PROC}(MONTHLY)": procedure, **more}, name)[0]


@pytest.mark.parametrize(("behind", "name", "there"), [
    ("//RUN.STEPLIB DD DISP=SHR", "STEPLIB", [LOAD]),  # an override changes only the operands that it codes
    ("//RUN.IN DD DISP=OLD", "IN", ["QTST.IN", "QTST.IN2"]),
    ("//RUN.OUT DD SPACE=(CYL,(50,10)),DCB=LRECL=80", "OUT", ["QTST.OUT"]),
    ("//RUN.OUT DD DSN=,DISP=", "OUT", [NAMELESS]),  # and one without a value takes the operand away
    ("//RUN.PRT DD SYSOUT=", "PRT", [NAMELESS]),
    ("//RUN.OUT DD SYSOUT=*", "OUT", ["SYSOUT=*"]),  # operands that exclude each other
    ("//RUN.OUT DD PATH='/u/qtst'", "OUT", ["PATH=/u/qtst"]),
    ("//RUN.OUT DD DDNAME=LATER", "OUT", ["DDNAME=LATER"]),
    ("//RUN.PRT DD DSN=QTST.PRT,DISP=SHR", "PRT", ["QTST.PRT"]),
    ("//RUN.PRT DD DSN=QTST.PRT", "PRT", ["SYSOUT=*, DSN=QTST.PRT"]),
    ("//RUN.PRT DD SPACE=(TRK,5)", "PRT", ["SYSOUT=*"]),
    ("//RUN.PRT DD SUBSYS=QTSU", "PRT", ["SUBSYS=QTSU"]),
    ("", "NUL", ["no data set: DUMMY, so QTST.NUL is not used"]),  # a dummy, and what ends it
    ("//RUN.NUL DD DISP=OLD", "NUL", ["no data set: DUMMY, so QTST.NUL is not used"]),
    ("//RUN.NUL DD SYSOUT=", "NUL", ["no data set: DUMMY, so QTST.NUL is not used"]),
    ("//RUN.NUL DD DSN=NULLFILE", "NUL", ["no data set: DUMMY"]),
    ("//RUN.NUL DD DSN=QTST.NUL", "NUL", ["QTST.NUL"]),
    ("//RUN.NUL DD SYSOUT=*", "NUL", ["SYSOUT=*"]),
    ("//RUN.NUL DD *\nONE\nTWO", "NUL", ["in the job, 2 records"]),
    ("//RUN.NIL DD *\nONE", "NIL", ["in the job, 1 record"]),  # NULLFILE ends where DUMMY does
    ("//RUN.SHR DD DATA\nONE", "SHR", ["in the job, 1 record"]),
    ("//RUN.SHR DD SUBSYS=QTSU", "SHR", ["SUBSYS=QTSU"]),
    ("//RUN.NIL DD SUBSYS=QTSU,DSN=NULLFILE", "NIL", ["no data set: DSN=NULLFILE"]),
    ("//RUN.NIL DD DSN=NULLFILE,SUBSYS=QTSU", "NIL", ["no data set: DSN=NULLFILE"]),
    ("//RUN.SHR DD DISP=OLD", "SHR", ["no data set: DSN=NULLFILE"]),
    ("//RUN.DEV DD *\nONE", "DEV", ["in the job, 1 record"]),
    ("//RUN.OUT DD DSN=NULLFILE", "OUT", ["no data set: DSN=NULLFILE"]),
    ("//RUN.IN DD DUMMY", "IN", ["no data set: DUMMY", "QTST.IN2, not read: it stands behind one without a data set"]),
    ("//RUN.IN DD\n//  DD DISP=OLD\n//  DD DSN=QTST.IN3,DISP=SHR", "IN", ["QTST.IN", "QTST.IN2", "QTST.IN3"]),  # place by place
    ("//RUN.CARD DD NULLOVRD", "CARD", ["in the job, 1 record"]),
    ("//LAST.IN DD DSN=QTST.A,DISP=SHR\n//RUN.OUT DD DISP=SHR\n//NEW DD DSN=QTST.B,DISP=SHR", "NEW", ["QTST.B"]),  # in any order
    ("//RUN.OUT DD PATH='/dev/null'", "OUT", ["no data set: PATH=/dev/null"]),
    ("//RUN.IN DD DISP=SHR\n//RUN.IN DD DSN=QTST.B,DISP=SHR", "IN", ["QTST.IN", "QTST.IN2", "QTST.B, not used: the first DD statement of this name holds"]),
])
def test_a_dd_statement_behind_exec_changes_only_what_it_codes(behind: str, name: str, there: list[str]) -> None:
    assert dds(monthly(behind))[name] == there


def test_commands_in_the_job_end_a_nullfile_of_the_procedure() -> None:
    lines = monthly(f"//RUN.SYSTSIN DD *\n CALL '{LOAD}(QTSTB)'", procedure="//RUN EXEC PGM=IKJEFT01\n//SYSTSIN DD DSN=NULLFILE\n", **{f"{LOAD}(QTSTB)": program("QTSTB")})
    assert part(lines, "Programs:")[1] == f"QTSTB {LOAD} CALL in SYSTSIN line 1" and dds(lines) == {"SYSTSIN": ["in the job, 1 record"]}


@pytest.mark.parametrize(("operands", "run", "last"), [
    ("", "OWN (0,NE)", " EVEN"),
    (",COND=(4,LT)", "OWN (4,LT)", " (4,LT)"),  # for all steps
    (",COND.RUN=(4,LT)", "OWN (4,LT)", " EVEN"),
    (",COND=(4,LT),COND.RUN=ONLY", "OWN ONLY", " (4,LT)"),
    (",COND=", "OWN ", " "),
    (",COND.LAST=,PARM.LAST=X", "OWN (0,NE)", "X "),
    (",PARM=", " (0,NE)", " EVEN"),
    (",PARM=NEW,PARM.LAST='A,B'", "NEW (0,NE)", "A,B EVEN"),  # for the first step
    (",PARMDD.RUN=CARD", "in DD CARD (0,NE)", " EVEN"),  # one takes the other away
])
def test_an_exec_of_a_procedure_changes_the_operands_of_its_steps(operands: str, run: str, last: str) -> None:
    def told(name: str) -> str:
        lines = monthly(operands=operands, name=name)
        return f"{part(lines, 'Programs:')[1].partition('PARM ')[2]} {lines[0].partition(', COND=')[2].partition(' (QTST.PROC')[0]}"
    assert (told("RUN"), told("LAST")) == (run, last)


def test_of_two_dd_statements_with_one_name_the_first_holds() -> None:
    lines, _ = step({f"{JCL}(JOB)": f"//RUN EXEC PGM=QTSTA\n//STEPLIB DD DSN={LOAD},DISP=SHR\n//IN DD DUMMY,DSN=QTST.IN,DISP=SHR\n//STEPLIB DD DSN={MORE},DISP=SHR\n",
                     f"{LOAD}(QTSTA)": program("QTSTA"), f"{MORE}(QTSTA)": program("QTSTA", when="20200101000000")})
    assert part(lines, "Programs:")[1] == f"QTSTA {LOAD} EXEC PGM"
    assert dds(lines) == {"STEPLIB": [LOAD, f"{MORE}, not used: the first DD statement of this name holds"], "IN": ["no data set: DUMMY, so QTST.IN is not used"]}
    assert f"in this order: {LOAD}. " in "\n".join(lines)


def test_what_is_for_the_first_step_is_not_for_a_later_one_without_a_name() -> None:
    lines = monthly("//NEW DD DSN=QTST.NEW,DISP=SHR", ",PARM=NEW", "QTSTB", "//RUN EXEC PGM=QTSTA\n// EXEC PGM=QTSTB,PARM=OWN\n")
    assert part(lines, "Programs:")[1] == "QTSTB not found EXEC PGM" and part(lines, "DD statements:") == ["none"]


def test_what_an_exec_changes_reaches_the_steps_of_a_procedure_that_a_step_calls() -> None:
    """PARM and COND change the EXEC in the procedure, which calls another one; a DD statement reaches one level only."""
    inner = "//ONE EXEC PGM=QTSTA,PARM=A,COND=EVEN\n//TWO EXEC PGM=QTSTB,PARM=B,COND=EVEN\n"
    lines = monthly(operands=",PARM=NEW,COND=(4,LT)", name="S.TWO", procedure="//S EXEC INNER,PARM.TWO=OWN\n//ONE.IN DD DSN=QTST.IN,DISP=SHR\n", **{f"{PROC}(INNER)": inner})
    assert "COND=(4,LT)" in lines[0] and part(lines, "Programs:")[1].endswith("PARM OWN")
    lines = monthly("//S.IN DD DISP=OLD", ",PARM=NEW", "S.ONE", "//S EXEC INNER,PARM.TWO=OWN\n//ONE.IN DD DSN=QTST.IN,DISP=SHR\n", **{f"{PROC}(INNER)": inner})
    assert part(lines, "Programs:")[1].endswith("PARM NEW") and dds(lines) == {"IN": ["QTST.IN"]}
    assert "S.IN of QTST.JCL(JOB) line 2 is for a step that calls another procedure, which z/OS does not accept" in lines[0]
    lines = monthly(operands=",PARM=", name="S.ONE", procedure="//S EXEC INNER,PARM=OWN\n", **{f"{PROC}(INNER)": inner})
    assert part(lines, "Programs:")[1].endswith("PARM A"), "without a value it takes the operand of that EXEC away, and no more"


@pytest.mark.parametrize(("behind", "operands", "doubt"), [
    ("//NONE.IN DD DISP=OLD", "", "NONE.IN of QTST.JCL(JOB) line 2 names no step of the procedure, which z/OS does not accept"),
    ("//CALC.RUN.IN DD DISP=OLD", "", "CALC.RUN.IN of QTST.JCL(JOB) line 2 names more than one step, which z/OS does not accept"),
    ("//LAST.IN DD DISP=OLD", "", "LAST.IN of QTST.JCL(JOB) line 2 names more than one step of the procedure: which one is changed is not worked out here"),
    ("", ",COND.NONE=(4,LT)", "COND.NONE of QTST.JCL(JOB) line 1 names no step of the procedure, which z/OS does not accept"),
    ("", ",PARMDD=CARD", "for which steps PARMDD holds that names none is not worked out here"),
    ("//RUN.CARD DD DSN=QTST.CARD,DISP=SHR", "", "CARD is data in the JCL of the procedure, and z/OS accepts only other data in its place"),
    ("//RUN.IN DD DISP=OLD\n//RUN.IN DD DSN=QTST.B,DISP=SHR", "", "IN stands more than once in the step or behind EXEC: which one is changed is not worked out here"),
])
def test_a_step_says_where_a_rule_is_not_carried_out(behind: str, operands: str, doubt: str) -> None:
    procedure = MONTHLY + "//LAST EXEC PGM=QTSTC\n" * behind.startswith("//LAST")
    assert monthly(behind, operands, procedure=procedure)[0].endswith(f" It is not certain that z/OS takes this step so: {doubt}.")


def test_a_step_says_which_if_statements_decide_whether_it_runs() -> None:
    members = {f"{JCL}(JOB)": "//ONE EXEC PGM=QTSTB\n// IF (ONE.RC > 4) THEN\n//CALC EXEC MONTHLY\n// ELSE\n//NO EXEC PGM=QTSTB\n// ENDIF\n//LAST EXEC PGM=QTSTC\n// IF RC = 0 THEN\n//NEXT JOB\n//NEW EXEC PGM=QTSTD\n",
               f"{PROC}(MONTHLY)": "//CHK IF (RC = 0) THEN\n//RUN EXEC PGM=QTSTA\n// ENDIF\n"}
    told = {name: step(members, name)[0][0].partition(" Whether it runs is decided by ")[2] for name in ("ONE", "RUN", "NO", "LAST", "NEW")}
    assert told == {"ONE": "", "RUN": "IF of QTST.JCL(JOB) line 2, IF of QTST.PROC(MONTHLY) line 1.", "NO": "IF of QTST.JCL(JOB) line 2.", "LAST": "", "NEW": ""}


def test_what_the_job_statement_says_of_its_steps_is_told_with_each_of_them() -> None:
    jobs = "//JOB JOB COND=(4,LT),RESTART=TWO,TYPRUN=SCAN\n// ENDIF\n//ONE EXEC PGM=QTSTA\n//NEXT JOB CLASS=A\n//TWO EXEC PGM=QTSTB\n"
    told = {name: step({f"{JCL}(JOB)": jobs}, name)[0][0].partition(" Whether it runs is decided by ")[2] for name in ("ONE", "TWO")}
    assert told == {"ONE": "COND of JOB in QTST.JCL(JOB) line 1, RESTART of JOB in QTST.JCL(JOB) line 1, TYPRUN of JOB in QTST.JCL(JOB) line 1.", "TWO": ""}


def test_a_job_ends_at_a_null_statement() -> None:
    """What stands behind it is ignored up to the next JOB."""
    members = {f"{JCL}(JOB)": "//ONE EXEC PGM=QTSTA\n//    \n//TWO EXEC MONTHLY\n//IN DD *\n//NOTE\n/*\nNOTES\n//NEXT JOB\n//LAST EXEC PGM=QTSTC\n"}
    lines, _ = step(members, "")
    ignored = "- it stands behind the null statement (//) of line 2, so z/OS ignores it: EXEC TWO of QTST.JCL(JOB) line 3"
    assert part(lines, 'Steps of QTST.JCL(JOB), one of which "step" can name:')[1:] == ["ONE PGM=QTSTA", "LAST PGM=QTSTC"] and part(lines, "Not resolved:") == [ignored]
    lines, _ = step(members, "TWO")
    assert lines[0].startswith("No step TWO was found") and ignored in lines
    lines, _ = step({f"{JCL}(JOB)": "//MONTHLY PROC\n//RUN EXEC PGM=QTSTA\n// PEND\n//\n//\n"})
    assert lines[0].startswith("Step RUN of QTST.JCL(JOB) runs PGM=QTSTA"), "one behind PEND leaves the member a procedure that is asked for itself"


def test_a_procedure_in_the_job_that_no_step_calls_or_that_stands_there_twice_is_told() -> None:
    two = "//MONTHLY PROC\n//RUN EXEC PGM=QTSTA\n// PEND\n//{} PROC\n//RUN EXEC PGM=QTSTB\n// PEND\n"
    for name in ("", "RUN"):
        lines, there = step({f"{JCL}(JOB)": two.format("YEARLY")}, name)
        assert part(lines, "Not resolved:") == ["- it only defines procedures, and no step calls them: MONTHLY, YEARLY"] and not there.truncated
    lines, there = step({f"{JCL}(JOB)": two.format("MONTHLY") + "//CALC EXEC MONTHLY\n"})
    assert lines[1] == "Not worked out: a second procedure MONTHLY in QTST.JCL(JOB) line 4; what follows may differ." and there.truncated


def test_data_without_a_dd_statement_stands_behind_sysin() -> None:
    lines, _ = step({f"{JCL}(JOB)": "NOTES\n//RUN EXEC PGM=IKJEFT01\n CALL 'QTST.LOAD(QTSTA)'\n//SYSTSIN DD *\n CALL 'QTST.LOAD(QTSTB)'\n/*\n LAST\n//OUT DD SYSOUT=*\n"})
    assert part(lines, "DD statements:")[1:] == ["SYSIN in the job, 1 record no use seen", "SYSIN in the job, 1 record, not used: the first DD statement of this name holds", "SYSTSIN in the job, 1 record", "OUT SYSOUT=* no use seen"]


def test_a_step_has_its_own_libraries_or_else_those_of_its_job_and_then_the_link_list() -> None:
    text = f"//ONE JOB\n//JOBLIB DD DSN={MORE},DISP=SHR\n//A EXEC PGM=QTSTA\n//B EXEC PGM=QTSTA\n//STEPLIB DD DSN={LOAD},DISP=SHR\n//TWO JOB\n//C EXEC PGM=QTSTA\n"
    told = {name: step({f"{JCL}(JOB)": text}, name, {"link": [LINK]})[0] for name in "ABC"}
    assert {name: lines[2].partition(": ")[2].partition(". ")[0] for name, lines in told.items()} == {"A": f"{MORE}, {LINK}", "B": f"{LOAD}, {LINK}", "C": LINK}
    assert all(part(lines, "Not resolved:")[0].startswith("- not in the step's libraries nor in what the site map names of the link list: z/OS takes it from the link pack area or the rest of that list, or") for lines in told.values())
    lines, _ = step({f"{JCL}(JOB)": "//RUN EXEC PGM=QTSTA\n//STEPLIB DD DUMMY\n"})
    assert part(lines, "Not resolved:")[0].startswith("- not in the step's libraries: z/OS takes it from the link pack area or the link list, or the call fails"), "a DUMMY is known to hold nothing"


def test_a_program_of_the_link_list_can_stand_in_the_link_pack_area_too() -> None:
    lines, _ = step({f"{JCL}(JOB)": ONE, f"{LOAD}(QTSTA)": program("QTSTA", "QTSTB"), f"{LINK}(QTSTB)": program("QTSTB", "QTSTA")}, site={**PAIRED, "link": [LINK]})
    assert f"in this order: {LOAD}, {LINK}. Not searched: the link pack area, into which z/OS looks before the link list, and what the site map does not name of that list." in lines[2]
    assert part(lines, "Programs:")[1:] == [f"QTSTA {LOAD} EXEC PGM", "section QTSTA part of QTSTA 2024-03-11 10:22:40", "CALL QTSTB ? not followed"]
    assert "- found behind what was not searched (the link pack area): QTSTB (QTSTA)" in part(lines, "Not resolved:")


def test_a_library_that_is_named_on_a_volume_of_its_own_can_be_another_one() -> None:
    lines, _ = step({f"{JCL}(JOB)": f"//RUN EXEC PGM=QTSTA\n//STEPLIB DD DSN={LOAD},DISP=SHR,UNIT=3390,VOL=SER=QTST01\n//  DD DSN={MORE},DISP=SHR,VOL=(,RETAIN)\n//IN DD DSN=QTST.IN,DISP=OLD,VOLUME=SER=QTST02\n"})
    assert lines[0].endswith(f" It is not certain that z/OS takes this step so: STEPLIB names {LOAD} on a volume of its own, and only the one of the catalog can be read here.")
    assert part(lines, "DD statements:")[1:] == ["STEPLIB QTST.LOAD, VOL=SER=QTST01", "QTST.MORE.LOAD", "IN QTST.IN, VOLUME=SER=QTST02 no use seen"]


def test_a_statement_that_goes_on_and_does_not_is_told() -> None:
    lines, _ = step({f"{JCL}(JOB)": "//RUN EXEC PGM=QTSTA\n//IN DD DSN=QTST.IN,\n//OUT DD DUMMY\n"})
    assert "- the statement is not complete or not known: DD IN of QTST.JCL(JOB) line 2" in part(lines, "Not resolved:")


def test_what_was_not_found_out_is_told_with_its_reason() -> None:
    procedure = f"//RUN EXEC PGM=QTSTA\n//STEPLIB DD DSN=QTST.GONE.LOAD,DISP=SHR\n//  DD DSN={LOAD},DISP=SHR\n// INCLUDE MEMBER=GONE\n"
    rest = "//* NO MORE\n" * 999
    lines, there = step({f"{JCL}(JOB)": f"// JCLLIB ORDER={PROC}\n//A EXEC MONTHLY\n{rest}", f"{PROC}(MONTHLY)": procedure + rest, f"{LOAD}(QTSTA)": program("QTSTA")}, "A.RUN", max_bytes=8192)
    assert part(lines, "Not resolved:") == [
        "- only its first part was read: QTST.JCL(JOB), QTST.PROC(MONTHLY)", "- not in QTST.PROC: INCLUDE GONE of QTST.PROC(MONTHLY)",
        "- found behind what was not searched (a STEPLIB in the rest of QTST.JCL(JOB), QTST.GONE.LOAD): QTSTA",
        "- the name of the called program is not in the module; its source or its input tells it: CALL at QTSTA+0222 of QTSTA",
        "- no source member of this name in QTST.COBOL, QTST.OLD.COBOL: QTSTA"]
    assert lines[0].endswith(" It is not certain that z/OS takes this step so: only the first part of QTST.JCL(JOB) was read, and the rest can change it; "
                             "INCLUDE GONE was not read in full and may change it; only the first part of QTST.PROC(MONTHLY) was read, and the rest can change it.") and there.truncated


CALLED = {f"{PROC}(MONTHLY)": "//RUN EXEC PGM=QTSTA\n", f"{PROC}(SETS)": "// SET ENV=TEST\n", f"{PROC}(OTHER)": "//RUN EXEC PGM=QTSTB\n"}


@pytest.mark.parametrize(("text", "name", "doubt"), [
    ("//CALC EXEC MONTHLY\n", "RUN", "EXEC MONTHLY was found in QTST.PROC, behind what was not searched (QTST.GONE)"),
    ("//CALC EXEC MONTHLY\n//ALONE EXEC PGM=QTSTB\n", "ALONE", ""),
    ("//ONE EXEC PGM=QTSTB\n// INCLUDE MEMBER=SETS\n//TWO EXEC PGM=QTSTB\n", "TWO", "INCLUDE SETS was found in QTST.PROC, behind what was not searched (QTST.GONE)"),
    ("//ZERO EXEC PGM=QTSTB\n//ONE EXEC PGM=QTSTB\n// INCLUDE MEMBER=SETS\n", "ZERO", ""),
    ("//ONE EXEC PGM=QTSTB\n// INCLUDE MEMBER=NONE\n//TWO EXEC PGM=QTSTB\n", "TWO", "INCLUDE NONE was not read in full and may change it"),
    ("//ONE EXEC PGM=QTSTB\n// INCLUDE MEMBER=NONE\n//NEXT JOB\n//TWO EXEC PGM=QTSTB\n", "TWO", ""),
])
def test_a_member_from_behind_a_library_that_was_not_searched_puts_the_doubt_on_its_step(text: str, name: str, doubt: str) -> None:
    for first, said in ((GONE, GONE), ("QTST.&NONE", "a library of JCLLIB that is not known")):
        lines, there = step({f"{JCL}(JOB)": f"// JCLLIB ORDER=({first},{PROC})\n{text}", **CALLED}, name)
        doubt = doubt.replace(GONE, said)
        assert lines[0].partition(" It is not certain that z/OS takes this step so: ")[2] == (f"{doubt}." if doubt else "")
        assert there.truncated == bool(doubt), "a step in doubt is not told as a whole; a library that z/OS did not give alone does not cut the map"


def test_the_list_of_steps_marks_those_in_doubt() -> None:
    lines, _ = step({f"{JCL}(JOB)": f"// JCLLIB ORDER=({GONE},{PROC})\n//ALONE EXEC PGM=QTSTB\n//CALC EXEC MONTHLY\n", **CALLED}, "")
    assert [" ".join(line.split()) for line in lines[2:4]] == ["ALONE PGM=QTSTB", "CALC.RUN ? PGM=QTSTA"]
    assert "- EXEC MONTHLY was found in QTST.PROC, behind what was not searched (QTST.GONE): CALC.RUN" in part(lines, "Not resolved:")


def test_what_was_not_searched_is_not_told_as_not_there(monkeypatch: pytest.MonkeyPatch) -> None:
    jcl = {f"{JCL}(JOB)": f"// JCLLIB ORDER={GONE}\n//CALC EXEC MONTHLY\n"}
    lines, there = step(jcl, site={})
    assert lines[0].startswith("No step RUN was found, and not all of QTST.JCL(JOB) is known, see below. Steps of ")
    assert f"- not searched for it: {GONE}; the system's own" in "\n".join(part(lines, "Not resolved:")) and "not in" not in "\n".join(lines) and there.truncated
    monkeypatch.setattr(program_map, "STEP_S", 9999)
    lines, there = step({f"{JCL}(JOB)": "//CALC EXEC MONTHLY\n", **CALLED})
    assert part(lines, "Not resolved:") == [f"- its members are not known, no time was left: {PROC}", f"- not searched for it: {PROC}: EXEC MONTHLY of QTST.JCL(JOB)"] and there.truncated
    assert f"in this order: {LOAD} (not searched: no time was left). " in step({f"{JCL}(JOB)": ONE})[0][2]


@pytest.mark.parametrize(("coded", "why"), [
    ("DSN=QTST.&LIB..LOAD", "the symbol &LIB has no value in what was read"), ("DSN=&&GO", "the job makes this data set for itself"),
    ("DSN=*.ZERO.STEPLIB", "it points back to another DD statement or step"), ("DSN=QTST.GONE.LOAD", "z/OS did not give it: for example it does not exist, or the z/OS user may not read it"),
    ("DSN=QTST.GDG(0)", "it is a generation data set, which holds data"), ("DDNAME=LATER", "the DD statement that it names is not looked for here"), ("PATH='/u/qtst'", "it is no library"),
])
def test_a_program_from_behind_a_library_that_was_not_searched_is_in_doubt(coded: str, why: str) -> None:
    lines, _ = step({f"{JCL}(JOB)": f"//RUN EXEC PGM=QTSTA\n//STEPLIB DD {coded}\n//  DD DSN={LOAD},DISP=SHR\n", f"{LOAD}(QTSTA)": program("QTSTA", "QTSTA")})
    first = coded.removeprefix("DSN=").replace("'", "")
    assert part(lines, "Programs:")[1:] == [f"QTSTA ? {LOAD} EXEC PGM", "section QTSTA part of QTSTA 2024-03-11 10:22:40", f"CALL QTSTA ? {LOAD} above"]
    assert f"- found behind what was not searched ({first}): QTSTA, QTSTA (QTSTA)" in part(lines, "Not resolved:")
    assert f"in this order: {first} (not searched: {why}), {LOAD}. " in "\n".join(lines[2:4])


def test_a_library_that_an_unread_include_can_name_is_one_that_was_not_searched() -> None:
    """The first STEPLIB of a step holds: only an INCLUDE in front of it can put another one there; and a JOBLIB counts for a step without its own."""
    own, include, unread = f"//STEPLIB DD DSN={LOAD},DISP=SHR\n", "// INCLUDE MEMBER=NONE\n", "a {} in INCLUDE NONE (not searched: it was not read in full)"
    for text, order in ((f"//RUN EXEC PGM=QTSTA\n{own}{include}", [LOAD, unread.format("STEPLIB")]), (f"//RUN EXEC PGM=QTSTA\n{own}//IN DD DUMMY\n{include}", [LOAD]),
                        (f"//RUN EXEC PGM=QTSTA\n{include}{own}", [unread.format("STEPLIB"), LOAD]), (f"//JOB JOB\n{include}//RUN EXEC PGM=QTSTA\n{own}", [LOAD]),
                        (f"//JOB JOB\n{include}//JOBLIB DD DSN={LOAD},DISP=SHR\n//RUN EXEC PGM=QTSTA\n", [unread.format("JOBLIB"), LOAD])):
        lines, _ = step({f"{JCL}(JOB)": text, f"{LOAD}(QTSTA)": program("QTSTA")})
        assert part(lines, "Programs:")[1] == f"QTSTA{'' if order[0] == LOAD else ' ?'} {LOAD} EXEC PGM", text
        assert f"in this order: {', '.join(order)}. " in lines[2], text


@pytest.mark.parametrize(("exec_", "rows"), [
    ("IRXJCL,PARM='QTSTX A b'", ["exec QTSTX ? QTST.OLD.COBOL IRXJCL, A b"]),
    ("IRXJCL,PARM=QTSTY", ["exec QTSTY not found IRXJCL"]),
    ("IKJEFT01,PARM='%QTSTX'", ["exec QTSTX ? QTST.OLD.COBOL command in PARM line 1"]),
])
def test_an_exec_from_behind_a_library_that_was_not_searched_is_in_doubt(exec_: str, rows: list[str]) -> None:
    second = "//  " if "IRXJCL" in exec_ else "//SYSPROC"
    lines, _ = step({f"{JCL}(JOB)": f"//RUN EXEC PGM={exec_}\n//SYSEXEC DD DSN={GONE},DISP=SHR\n{second} DD DSN={OLD},DISP=SHR\n", f"{OLD}(QTSTX)": ""})
    assert part(lines, "Programs:")[1:] == rows
    told = "\n".join(part(lines, "Not resolved:"))
    assert (f"found behind what was not searched ({GONE}): QTSTX" in told) if "?" in rows[0] else (f"no exec of this name in {OLD}; not searched for it: {GONE}: QTSTY" in told)


@pytest.mark.parametrize(("before", "exec_", "row", "why"), [
    ("// INCLUDE MEMBER=NONE\n", "QTSTA,PARM='ENV=&ENV'", "QTSTA not found EXEC PGM, PARM ENV=&ENV", "a symbol in it may be set in NONE, which was not read in full: PARM ENV=&ENV"),
    ("// INCLUDE MEMBER=NONE\n", "DFSRRC00,PARM=(BMP,QTST&ENV,X)", "QTST&ENV not followed DFSRRC00, region type BMP, PSB X", "a symbol in it may be set in NONE, which was not read in full: PARM BMP,QTST&ENV,X, QTST&ENV"),
    ("// INCLUDE MEMBER=NONE\n// SET ENV=OWN\n", "QTSTA,PARM='ENV=&ENV'", "QTSTA not found EXEC PGM, PARM ENV=OWN", ""),
    ("", "QTSTA,PARM='ENV=&ENV,&&X'", "QTSTA not found EXEC PGM, PARM ENV=PROD,&X", ""),
    ("", "QTSTA,PARM='ENV=&NONE'", "QTSTA not found EXEC PGM, PARM ENV=&NONE", "the symbol &NONE has no value in what was read: PARM ENV=&NONE"),
    ("", "QTSTA,COND=(&NONE,LT)", "QTSTA not found EXEC PGM", "the symbol &NONE has no value in what was read: COND=(&NONE,LT)"),
    ("", "IKJEFT01,PARMDD=IN", "IKJEFT01 not followed IKJEFT01", "its PARM stands behind DD IN, which is not worked out here: IKJEFT01"),
    ("", "IRXJCL,PARMDD=IN", "IRXJCL not followed IRXJCL", "its PARM stands behind DD IN, which is not worked out here: IRXJCL"),
])
def test_a_symbol_in_doubt_stays_as_it_is_written(before: str, exec_: str, row: str, why: str) -> None:
    lines, _ = step({f"{JCL}(JOB)": f"{before}//RUN EXEC PGM={exec_}\n//IN DD DSN=QTST.IN,DISP=SHR\n"}, site={"symbols": {"ENV": "PROD"}, "system": "SYSA"})
    assert part(lines, "Programs:")[1] == row
    assert (f"- {why}" in part(lines, "Not resolved:")) == bool(why)


def test_a_symbol_with_two_values_is_not_told_as_the_systems_own() -> None:
    lines, _ = step({f"{JCL}(JOB)": "//CALC EXEC MONTHLY,ENV=A\n", f"{PROC}(MONTHLY)": "// PROC\n// SET ENV=B\n//RUN EXEC PGM=QTSTA,PARM='ENV=&ENV'\n"}, site={"procedures": [PROC], "symbols": {"ENV": "PROD"}})
    assert part(lines, "Programs:")[1] == "QTSTA not found EXEC PGM, PARM ENV=&ENV"
    assert "- the symbol &ENV is given two values here: PARM ENV=&ENV" in part(lines, "Not resolved:")


@pytest.mark.parametrize(("given", "inside", "doubt"), [("&ENV", "", False), ("D", "", False), ("E", "", True), ("&ENV", "// SET ENV=E\n", True)])
def test_a_symbol_behind_exec_is_in_doubt_only_where_the_procedure_gives_it_another_value(given: str, inside: str, doubt: bool) -> None:
    lines = monthly("//RUN.OUT DD DSN=QTST.&ENV,DISP=SHR", f",ENV={given}", before="// SET ENV=D\n", procedure=f"//MONTHLY PROC ENV=X\n{inside}{MONTHLY}")
    assert dds(lines)["OUT"] == ["QTST.D"]
    assert ("Not worked out: &ENV of DD OUT in QTST.JCL(JOB) line 3, to which the procedure gives a value too" in lines[1]) == doubt


def test_a_source_library_that_was_not_searched_is_not_told_as_without_the_source() -> None:
    lines, _ = step({f"{JCL}(JOB)": f"//RUN EXEC PGM=QTSTA\n//STEPLIB DD DSN={LOAD},DISP=SHR\n", f"{LOAD}(QTSTA)": program("QTSTA")}, site={"sources": {LOAD: [GONE, SOURCE]}})
    assert [line for line in part(lines, "Not resolved:") if "source" in line and "input" not in line] == [
        f"- a source can stand in what was not searched ({GONE}): QTSTA", f"- no source member of this name in {SOURCE}: QTSTA"]


def test_the_map_names_the_system_whose_facts_it_used() -> None:
    text = {f"{JCL}(JOB)": "//RUN EXEC PGM=QTSTA\n"}
    assert "are those of SYSA in the site map" in step(text, site={"system": "SYSA", "link": ["QTST.LINK"]})[0][2]
    unknown = step(text, site={})[0]
    assert "are not known" in unknown[2] and "which the site map does not name" not in "\n".join(unknown)
    calls = {f"{JCL}(JOB)": "//A EXEC MONTHLY\n//B EXEC NONE\n", **CALLED}
    for name in ("", "B"):  # the list of the steps, and a step of which nothing more is known
        assert "are those of SYSA in the site map" in "\n".join(step(calls, name, {"system": "SYSA", "procedures": [PROC]})[0]), name


def test_a_file_of_a_program_for_which_the_step_has_no_dd_statement_is_told() -> None:
    for unread, why in (("", "not in the JCL of this step: the program or a command such as ALLOC allocates it, or it cannot be opened"), ("// INCLUDE MEMBER=NONE\n", "not in what was read of this step; INCLUDE NONE can have it")):
        lines, _ = step({f"{JCL}(JOB)": f"{ONE}{unread}", f"{LOAD}(QTSTA)": enterprise_cobol(still=0x80, code=READS)})
        assert part(lines, "DD statements:")[2:] == [f"QTSTIN {why} QTSTA"]


def test_a_change_on_the_day_of_the_compile_is_open_where_the_program_has_no_time() -> None:
    lines, _ = step({f"{JCL}(JOB)": f"//RUN EXEC PGM=QTSTA\n//STEPLIB DD DSN={LOAD},DISP=SHR\n", f"{LOAD}(QTSTA)": COMPILED + load_module({"QTSTA": bytes.fromhex("07FE0000")}),
                     f"{SOURCE}(QTSTA)": ("", "2024/04/09 08:00")})
    assert part(lines, "Sources:")[1:] == ["QTSTA 2024-04-09 QTST.COBOL(QTSTA) 2024/04/09 08:00 changed on the day of the compile: open"]


def test_a_library_that_is_not_on_the_sites_list_is_not_read() -> None:
    for text, said in (("//A EXEC MONTHLY\n", "procedure MONTHLY, of which no step was read"), (f"//A EXEC PGM=IKJEFT01\n//SYSTSIN DD DSN={PROC}(MONTHLY),DISP=SHR\n", "PGM=IKJEFT01")):
        lines, there = step({f"{JCL}(JOB)": text, f"{PROC}(MONTHLY)": "//RUN EXEC PGM=QTSTA\n"}, "", security_product_decides=(), library_allowlist=(JCL,))
        assert said in lines[0] and not [call for call in there.calls if PROC in call]


def test_many_sections_that_call_nothing_are_one_line() -> None:
    many = load_module({f"QTST{n:02}": bytes.fromhex("07FE0000") for n in range(40)})
    lines, _ = step({f"{JCL}(JOB)": f"//RUN EXEC PGM=QTSTA\n//STEPLIB DD DSN={LOAD},DISP=SHR\n", f"{LOAD}(QTSTA)": many})
    assert part(lines, "Programs:")[1:] == ["QTSTA QTST.LOAD EXEC PGM", f"and 40 sections that call nothing outside part of QTSTA {', '.join(f'QTST{n:02}' for n in range(40))}"]


def calling(*names: str, times: int = 1) -> bytes:
    """A program that calls the first name so many times and then each of the others once, by an address that the binder left open."""
    order, at = [*names[:1] * times, *names[1:]], 0
    base = (6 + 6 * len(order) + 6 + 3) // 4 * 4
    code = "90ECD00C 05C0" + "".join(f"58F0C{base + 4 * names.index(name) - 6:03X} 05EF" for name in order) + "98ECD00C 07FE"
    at = len(bytes.fromhex(code))
    return load_module({"QTSTA": bytes.fromhex(code) + bytes(base - at + 4 * len(names))}, {base + 4 * n: name for n, name in enumerate(names)})


ONE = f"//RUN EXEC PGM=QTSTA\n//STEPLIB DD DSN={LOAD},DISP=SHR\n"
ALIKE = "Not followed, for their names begin like those of the run-time library, CICS or DB2: "


def test_a_call_past_the_limit_of_a_section_is_counted() -> None:
    lines, there = step({f"{JCL}(JOB)": ONE, f"{LOAD}(QTSTA)": calling("QTSTERR", "QTSTLAST", times=300)})
    assert "- only 300 calls and 300 files of a section are told, so more are missing: 1 in QTSTA of QTSTA" in part(lines, "Not resolved:") and there.truncated


def test_the_names_of_the_run_time_library_stand_on_their_line_and_an_own_program_does_not() -> None:
    """Its name can begin like them: then the lists of the step's libraries tell it from those."""
    members = {f"{JCL}(JOB)": ONE, f"{LOAD}(QTSTA)": calling("CEEDAYS", "DSNTIAR", "IBMUSER1"), f"{LOAD}(IBMUSER1)": program("IBMUSER1", "QTSTA")}
    lines, there = step(members)
    assert f"{ALIKE}CEEDAYS, DSNTIAR (QTSTA)." in lines
    assert part(lines, "Programs:")[3:] == [f"CALL IBMUSER1 ? {LOAD} 2024-03-11 10:22:40", f"CALL QTSTA {LOAD} above"] and not there.truncated
    lines, _ = step(members, site={})
    assert f"{ALIKE}CEEDAYS, DSNTIAR, IBMUSER1 of {LOAD} (QTSTA)." in lines, "without known source libraries it is not told from a module of the system"


def test_a_name_that_is_needed_and_not_called_is_told_by_its_kind() -> None:
    lines, _ = step({f"{JCL}(JOB)": ONE, f"{LOAD}(QTSTA)": load_module({"QTSTA": bytes.fromhex("07FE0000") + bytes(8)}, {4: "CEEUOPT", 8: "QTSTX"})})
    assert "Needed from outside with no call seen, with names of that kind: CEEUOPT." in lines
    assert "- needed from outside the module, and no call was seen: QTSTX (QTSTA)" in part(lines, "Not resolved:")


def test_the_program_of_a_step_is_read_whatever_its_name_begins_like() -> None:
    lines, _ = step({f"{JCL}(JOB)": ONE.replace("QTSTA", "IBMUSER1"), f"{LOAD}(IBMUSER1)": program("IBMUSER1", "QTSTB")}, site={})
    assert part(lines, "Programs:")[1:] == [f"IBMUSER1 {LOAD} EXEC PGM", "section IBMUSER1 part of IBMUSER1 2024-03-11 10:22:40", "CALL QTSTB not followed"]


LONG = "//* NO MORE\n" * 1999


@pytest.mark.parametrize(("members", "limit", "said"), [
    ({f"{JCL}(JOB)": f"//RUN EXEC PGM=QTSTB\n{LONG}"}, None, "- only its first part was read: QTST.JCL(JOB)"),
    ({f"{JCL}(JOB)": "//CALC EXEC MONTHLY\n", f"{PROC}(MONTHLY)": f"//RUN EXEC PGM=QTSTB\n{LONG}"}, None, "- only its first part was read: QTST.PROC(MONTHLY)"),
    ({f"{JCL}(JOB)": "//CALC EXEC MONTHLY\n", **CALLED}, (step_map, "TEXTS_MAX", 0), "- the limit of 0 members was reached: QTST.PROC(MONTHLY)"),
    ({f"{JCL}(JOB)": "//CALC EXEC MONTHLY\n", **CALLED}, (program_map, "STEP_S", 9999), f"- its members are not known, no time was left: {PROC}"),
    ({f"{JCL}(JOB)": "//RUN EXEC PGM=QTSTB\n//ONE DD DUMMY\n//TWO DD DUMMY\n"}, (step_map, "ROWS_MAX", 1), "- only the first 1 lines of a table are shown: 1 more of the DD statements"),
    ({f"{JCL}(JOB)": ONE, f"{LOAD}(QTSTA)": calling("QTSTB", "QTSTC")}, (step_map, "NAMES_MAX", 1), "unless the program opens that library itself: QTSTB (CALL in QTSTA) and 1 more"),
    ({f"{JCL}(JOB)": ONE, f"{LOAD}(QTSTA)": calling("QTSTB")}, (program_map, "PROGRAMS_MAX", 0), "- the limit of 0 programs was reached: QTSTA"),
    ({f"{JCL}(JOB)": "//RUN EXEC PGM=IKJEFT01\n//SYSTSIN DD DSN=QTST.JCL(CARD),DISP=SHR\n", f"{JCL}(CARD)": " CALL 'QTST.LOAD(QTSTA)'\n"}, (step_map, "TEXTS_MAX", 0), "- the limit of 0 members was reached: QTST.JCL(CARD)"),
    ({f"{JCL}(JOB)": "//ONE EXEC PGM=QTSTB\n//TWO EXEC PGM=QTSTB\n"}, (jcl_rules, "STATEMENTS_MAX", 1),
     f"- more than {jcl_rules.STATEMENTS_MAX} statements with its procedures, so not all of them were gone through: QTST.JCL(JOB)"),
    ({f"{JCL}(JOB)": f"// INCLUDE MEMBER={'&A'}\n// INCLUDE MEMBER={'&B'}\n//RUN EXEC PGM=QTSTB\n"}, (step_map, "REASONS_MAX", 1), "- and 2 more reasons"),
])
def test_a_map_that_was_cut_says_so_in_words_and_reads_truncated(monkeypatch: pytest.MonkeyPatch, members: dict[str, Any], limit: Any, said: str) -> None:
    if limit:
        monkeypatch.setattr(*limit)
    lines, there = step(members, "", max_bytes=16384)
    program_text.KEPT.clear()
    assert said in "\n".join(part(lines, "Not resolved:")) and there.truncated


def test_procedures_call_each_other_over_as_many_levels_as_z_os_accepts() -> None:
    chain = {f"{PROC}(P{n})": f"//S{n} EXEC P{n + 1}\n" if n < 16 else "//RUN EXEC PGM=QTSTA\n" for n in range(1, 17)}
    assert step({f"{JCL}(JOB)": "//A EXEC P2\n", **chain}, "")[0][0].startswith("Step S15.RUN of QTST.JCL(JOB) runs PGM=QTSTA ")
    lines, _ = step({f"{JCL}(JOB)": "//A EXEC P1\n", **chain}, "")
    assert part(lines, "Not resolved:")[0] == "- z/OS does not accept procedures that call each other over more than 15 levels: EXEC P16 of QTST.PROC(P15) line 1"


def test_a_procedure_that_calls_itself_ends_where_z_os_ends_it() -> None:
    lines, there = step({f"{JCL}(JOB)": "//RUN EXEC AGAIN\n", f"{PROC}(AGAIN)": "//RUN EXEC AGAIN\n//X DD DUMMY\n"}, "")
    assert part(lines, "Not resolved:")[0] == "- z/OS does not accept procedures that call each other over more than 15 levels: EXEC AGAIN of QTST.PROC(AGAIN) line 1"
    assert lines[0].endswith(" so: X of QTST.PROC(AGAIN) line 2 is for a step that calls another procedure, which z/OS does not accept.") and there.truncated


@pytest.mark.parametrize(("last", "marked", "missing"), [
    ("//STEPLIB DD DSN=QTST.LOAD,DISP=SHR\n", "", "QTST.LOAD, a STEPLIB in the rest of QTST.JCL(JOB) (not searched: it was not read in full)"),
    ("//IN DD DUMMY\n", " not found", "a STEPLIB in the rest of QTST.JCL(JOB) (not searched: it was not read in full)"),
    # The cut falls behind QTST.LOAD in the name.
    ("//*".ljust(8123) + "\n//STEPLIB DD DSN=QTST.LOADER,DISP=SHR\n", " not found", "a STEPLIB in the rest of QTST.JCL(JOB) (not searched: it was not read in full)"),
], ids=["behind-steplib", "behind-another", "inside-a-name"])
def test_the_last_step_of_a_member_that_was_read_in_part_can_go_on(last: str, marked: str, missing: str) -> None:
    lines, there = step({f"{JCL}(JOB)": f"//ONE EXEC PGM=QTSTB\n//RUN EXEC PGM=QTSTA\n{last}{LONG}", f"{LOAD}(QTSTA)": program("QTSTA", "QTSTB")}, max_bytes=8192)
    assert lines[0].endswith(" so: only the first part of QTST.JCL(JOB) was read, and the rest can change it.") and there.truncated
    assert f"in this order: {missing}. " in lines[2] and part(lines, "Programs:")[1] == f"QTSTA{marked or ' QTST.LOAD'} EXEC PGM"


def test_a_section_that_was_not_looked_through_makes_the_map_truncated(monkeypatch: pytest.MonkeyPatch) -> None:
    facts: dict[str, Any] = {"sections": [{"name": "QTSTA", "made": "", "when": "", "patched": "", "links": [], "files": [], "more": 0}], "needs": [], "left": ["QTSTA"]}
    monkeypatch.setattr(program_map._Walk, "read", lambda *_, **__: facts)
    lines, there = step({f"{JCL}(JOB)": ONE, f"{LOAD}(QTSTA)": b""})
    assert "- not looked through to the end, so calls and files can be missing: QTSTA of QTSTA" in part(lines, "Not resolved:") and there.truncated
    facts["sections"] = [{**facts["sections"][0], "name": name, "links": [Link("CALL", to, way=HERE)]} for name, to in (("QTSTA", "QTSTC"), ("QTSTB", "QTSTC"), ("QTSTC", "QTSTC+0010"))]
    assert "section QTSTC, called by QTSTA, QTSTB part of QTSTA" in part(step({f"{JCL}(JOB)": ONE, f"{LOAD}(QTSTA)": b""})[0], "Programs:")


def test_a_map_of_which_all_is_known_is_whole() -> None:
    members = {f"{JCL}(JOB)": ONE, f"{LOAD}(QTSTA)": COMPILED + load_module({"QTSTA": bytes.fromhex("07FE0000")}), f"{SOURCE}(QTSTA)": ""}
    lines, there = step(members)
    assert part(lines, "Not resolved:") == ["- nothing that was looked for"] and not there.truncated
    lines, there = step(members, max_bytes=2048)
    assert lines[-1] == step_map.CUT and there.truncated


def test_the_chart_of_a_step_has_its_programs_and_what_could_not_be_followed() -> None:
    """One step is drawn; a list of steps has no chart. A source that was not found is no call, and a doubt about the step is one about each arrow."""
    members = {f"{JCL}(JOB)": f"{ONE}//SQL EXEC PGM=IKJEFT01\n//SYSTSIN DD *\n %QTSTX\n CALL 'QTST.LOAD(QTSTD)'\n", f"{LOAD}(QTSTA)": program("QTSTA", "QTSTB"),
               f"{LOAD}(QTSTB)": program("QTSTB"), f"{LOAD}(QTSTD)": program("QTSTD", "GONE")}
    made = step(members)[1].chart
    assert _drawing(made) == ({"step RUN, QTST.JCL(JOB)": "start", "QTSTA": "program", "QTSTB": "program", "name not known": "red"},
                              ["step RUN, QTST.JCL(JOB) --> EXEC PGM QTSTA", "QTSTA --> QTSTB", "QTSTB -.-> ? name not known"])
    assert made.title == "step RUN of QTST.JCL(JOB)" and "no source member" not in made.head
    made = step(members, "SQL")[1].chart
    boxes, arrows = _drawing(made)
    assert boxes["GONE, not found"] == "red" and "QTSTD --> GONE, not found" in arrows and "GONE (CALL in QTSTD)" in made.head and any(kind == "red" and "QTSTX" in name for name, kind in boxes.items())
    assert step(members, "")[1].chart is None
    whole = {f"{JCL}(JOB)": ONE, f"{LOAD}(QTSTA)": program("QTSTA", "QTSTC"), f"{LOAD}(QTSTC)": load_module({"QTSTC": bytes.fromhex("07FE0000")})}
    assert step(whole)[1].chart.lacks == ""
    doubted = step({**whole, f"{JCL}(JOB)": "//CALC EXEC MONTHLY,PARMDD=CARD\n", f"{PROC}(MONTHLY)": f"//MONTHLY PROC\n{ONE}"})[1].chart
    assert _drawing(doubted)[1] == ["step CALC.RUN, QTST.JCL(JOB) -.-> EXEC PGM ? QTSTA", "QTSTA -.-> ? QTSTC"]
    assert f"- {step_map.IN_DOUBT}: for which steps PARMDD holds" in doubted.head


def test_the_connector_does_not_load_the_agent_with_its_search() -> None:
    """It has a small pod of its own; the reader of JCL stands beside the agent's modules."""
    probe = "import sys, rosetta.mcp.server; assert not {'rosetta.agent.live_state', 'qdrant_client', 'fastembed'} & sys.modules.keys()"
    done = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=False, env={"PYTHONPATH": str(Path(__file__).parents[1] / "src"), "PATH": ""})
    assert done.returncode == 0, done.stderr


SITE_MAP = {"systems": {"SYSA": {"symbols": {"ENV": "PROD"}}, "SYSB": {"symbols": {"ENV": "TEST"}}}, "default_system": "SYSA", "roles": {
    "PROCLIB": {"libraries": ["QTST.PROC"]}, "LINKLIB": {"libraries": ["QTST.LINK"]}, "programs": {"libraries": ["QTST.&ENV..LOAD"], "sources": ["cobol", "assembler"]},
    "cobol": {"libraries": ["QTST.COBOL", "QTST.OLD.COBOL"]}, "assembler": {"libraries": ["QTST.ASM"]}}}


def test_the_agent_adds_what_the_site_map_says_and_no_model_can() -> None:
    assert for_step(load(SITE_MAP), "", (), "QTST.JCL(JOB)") == {
        "system": "SYSA", "symbols": {"ENV": "PROD"}, "procedures": ["QTST.PROC"], "link": ["QTST.LINK"],
        "sources": {"QTST.PROD.LOAD": ["QTST.COBOL", "QTST.OLD.COBOL", "QTST.ASM"]}}
    assert for_step(None, "", (), "QTST.JCL(JOB)") == {}
    again = {**SITE_MAP["roles"], "nightly": {"libraries": ["QTST.&ENV..LOAD"], "sources": ["assembler", "night"]}, "night": {"libraries": ["QTST.NIGHT"]}}
    assert for_step(load({**SITE_MAP, "roles": again}), "", (), "QTST.JCL(JOB)")["sources"] == {
        "QTST.PROD.LOAD": ["QTST.COBOL", "QTST.OLD.COBOL", "QTST.ASM", "QTST.NIGHT"]}, "a library of two kinds has the sources of both"
    asked = map_request({"job": "QTST.JCL(JOB)", "step": "A.RUN"})
    assert asked is not None and asked.sent == {"job": "QTST.JCL(JOB)", "step": "A.RUN"}
    assert map_request({"job": "QTST.JCL(JOB)", "site": {}}) is None and map_request({"job": "QTST.JCL"}) is None
    with pytest.raises(Refused, match="a role the file does not have"):
        load({**SITE_MAP, "roles": {"programs": {"libraries": ["QTST.LOAD"], "sources": ["none"]}}})


@pytest.mark.anyio
async def test_it_goes_to_the_connector_with_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[Any] = []
    monkeypatch.setattr(live_reads, "read_named", lambda _settings, _client, _request, _kind, asked, _tag, **_: sent.append(asked.sent))
    settings, asked = SimpleNamespace(site_map=lambda: load(SITE_MAP), tool_research_listing_rows=9), map_request({"job": "QTST.JCL(JOB)"})
    await live_reads.read_live(settings, live_reads.LiveClients(), asked, "tag", said=("Look at SYSB.",), request_id="r", step=1, timeout_s=5, max_chars=99)  # type: ignore[arg-type]
    assert sent == [{"job": "QTST.JCL(JOB)", "site": for_step(load(SITE_MAP), "SYSB", (), "QTST.JCL(JOB)")}]


def test_a_step_is_taken_with_the_system_that_the_user_means() -> None:
    """As a member that is followed: the one that is asked, else the one whose library holds the JCL, else the one named last, else the default."""
    for system, on, said, library in (
        ("SYSA", "", (), JCL), ("SYSB", "", ("What does it run on SYSB?",), JCL), ("SYSB", "", ("Look at SYSB.", "What does it run?"), JCL),
        (None, "", ("What does it run on SYSC?",), JCL), (None, "", ("Does it run on SYSA and SYSB?",), JCL),
        ("SYSB", "", ("What does it run on SYSA?",), "QTST.TEST.LOAD"), ("SYSB", "SYSB", ("What does it run on SYSA?",), JCL)):
        assert for_step(load(SITE_MAP), on, said, f"{library}(JOB)").get("system") == system, (on, said, library)


TSO_STEP = "//ONE EXEC PGM=IKJEFT01\n//SYSTSIN DD *\n{}\n/*\n//TWO EXEC PGM=QTSTB\n"


@pytest.mark.parametrize(("text", "one", "two"), [
    # What nobody thought of: an operand, a statement and a command that do not exist.
    ("//ONE EXEC PGM=QTSTB,NEWOP=YES\n//TWO EXEC PGM=QTSTB\n", "NEWOP=YES of EXEC ONE in {job} line 1", ""),
    ("//ONE EXEC PGM=QTSTB\n//IN DD DSN=QTST.IN,NEWOP=(A,B)\n//TWO EXEC PGM=QTSTB\n", "NEWOP=(A,B) of DD IN in {job} line 2", ""),
    ("//ONE EXEC PGM=QTSTB\n//X NEWSTMT A=B\n//TWO EXEC PGM=QTSTB\n", "//X NEWSTMT A=B in {job} line 2", "//X NEWSTMT A=B in {job} line 2"),
    (TSO_STEP.format(" NEWCMD 'A B'"), "NEWCMD 'A B' in SYSTSIN line 1", ""),
    # What is known and not carried out.
    ("//ONE EXEC PGM=QTSTB\n//IN DD DDNAME=LATER\n//TWO EXEC PGM=QTSTB\n", "DDNAME=LATER of DD IN in {job} line 2", ""),
    ("//ONE EXEC PGM=QTSTB\n//IN DD *,SYMBOLS=JCLONLY\n A\n//TWO EXEC PGM=QTSTB\n", "SYMBOLS=JCLONLY of DD IN in {job} line 2", ""),
    ("//ONE EXEC PGM=QTSTB\n//STEPCAT DD DSN=QTST.CAT,DISP=SHR\n//TWO EXEC PGM=QTSTB\n", "//STEPCAT DD DSN=QTST.CAT,DISP=SHR in {job} line 2", ""),
    ("//JOBLIB DD DDNAME=X\n//ONE EXEC PGM=QTSTB\n//TWO EXEC PGM=QTSTB\n//STEPLIB DD DSN=QTST.LOAD,DISP=SHR\n", "DDNAME=X of DD JOBLIB in {job} line 1", ""),
    ("//ONE EXEC PGM=QTSTB,PARM=(LIST,SIZE=MAX)\n//TWO EXEC PGM=QTSTB\n", "PARM=(LIST,SIZE=MAX) of EXEC ONE in {job} line 1", ""),
    ("// JCLLIB PROCLIB=PROC01\n//ONE EXEC PGM=QTSTB\n//TWO EXEC PGM=QTSTB\n", *["PROCLIB=PROC01 of JCLLIB in {job} line 1"] * 2),
    ("//J JOB SCHENV=QTSTA\n//ONE EXEC PGM=QTSTB\n//K JOB\n//TWO EXEC PGM=QTSTB\n", "SCHENV=QTSTA of JOB J in {job} line 1", ""),
    ("/*JOBPARM T=5,SYSAFF=SYSB\n//ONE EXEC PGM=QTSTB\n//TWO EXEC PGM=QTSTB\n", *["/*JOBPARM T=5,SYSAFF=SYSB in {job} line 1"] * 2),
    ("//*MAIN CLASS=A,\n//*SYSTEM=SYSB\n//ONE EXEC PGM=QTSTB\n//TWO EXEC PGM=QTSTB\n", *["//*MAIN CLASS=A,SYSTEM=SYSB in {job} line 2"] * 2),
    ("//ONE EXEC PGM=QTSTB\n//*DATASET DDNAME=SYSIN,J=YES\n//TWO EXEC PGM=QTSTB\n", *["//*DATASET DDNAME=SYSIN,J=YES in {job} line 2"] * 2),
    ("//* %%SET %%A=B\n//ONE EXEC PGM=QTSTB\n%%INCLIB QTST.JCL %%INCMEM X\n//TWO EXEC PGM=QTSTB\n", *["%%INCLIB QTST.JCL %%INCMEM X in {job} line 3"] * 2),
    # A symbol in the place of an operand, and one whose value holds more of them.
    ("// SET D=DUMMY\n//ONE EXEC PGM=QTSTB\n//IN DD &D,DSN=QTST.IN\n//TWO EXEC PGM=QTSTB\n", "&D of DD IN in {job} line 3", ""),
    ("// SET D=\n//ONE EXEC PGM=QTSTB\n//IN DD &D.DSN=QTST.IN\n//TWO EXEC PGM=QTSTB\n", "&D.DSN=QTST.IN of DD IN in {job} line 3", ""),
    ("// SET C='COND=ONLY'\n//ONE EXEC PGM=QTSTB,&C\n//TWO EXEC PGM=QTSTB\n", "&C of EXEC ONE in {job} line 2", ""),
    ("// SET U='3390,VOL=SER=A'\n//ONE EXEC PGM=QTSTB\n//IN DD DSN=QTST.IN,UNIT=&U\n//TWO EXEC PGM=QTSTB\n", "UNIT=&U of DD IN in {job} line 3", ""),
    # A SET in a procedure holds behind it, unless PROC or EXEC gives the symbol a value; and these can hold in the DD statements behind EXEC.
    ("//ONE EXEC SETS\n//TWO EXEC PGM=QTSTB\n", "", "what SET LIB in {proc} line 2 changes behind its procedure"),
    ("//ONE EXEC SETS\n//IN DD DSN=QTST.&ENV,DISP=SHR\n// SET LIB=A\n//TWO EXEC PGM=QTSTB\n", "&ENV of DD IN in {job} line 2, to which the procedure gives a value too", "what SET LIB in {proc} line 2 changes behind its procedure"),
    ("//ONE EXEC PGM=QTSTB,\n//".ljust(39) + "PARM=LATE\n//TWO EXEC PGM=QTSTB\n", "//ONE EXEC PGM=QTSTB, in {job} line 1", ""),
    # With a mark in column 72 and no remark the next line can be one.
    ("//ONE EXEC PGM=QTSTB\n//IN DD DSN=QTST.IN".ljust(92) + "X\n//  DD DSN=QTST.MORE\n//TWO EXEC PGM=QTSTB\n", *["//  DD DSN=QTST.MORE in {job} line 3"] * 2),
    ("//ONE EXEC PGM=QTSTB\n//IN DD DSN=QTST.IN".ljust(92, "N") + "LONGER\n//TWO EXEC PGM=QTSTB\n", "//IN DD DSN=QTST.IN" + "N" * 52 + " in {job} line 2", ""),
    *((TSO_STEP.format(f" {command}\n CALL 'QTST.LOAD(QTSTA)'"), f"{command} in SYSTSIN line 1", "") for command in (
        "ALLOC FI(IN) DA('QTST.IN') SHR", "TSOLIB ACTIVATE DA('QTST.LOAD')", "ALTLIB ACTIVATE APPLICATION(EXEC) DA('QTST.EXEC')", "DSN SYSTEM(&SSID)", "LOGOFF",
        "CALL 'QTST.LOAD(QTSTA)' 'abc'", "CALL 'QTST.LOAD(QTSTA)' 'abc' ASIS", "ISPSTART PANEL(QTSTP)", "EX 'QTST.EXEC(QTSTX)' CLIST")),
    *((TSO_STEP.format(f" DSN SYSTEM(DB2A)\n {command}\n END"), f"{command} in SYSTSIN line 2", "") for command in ("RUN PROGRAM (QTSTA)", "RUN PROG(QTSTA) NEWOP(X)", "RUN CP", "ABEND")),
    (TSO_STEP.format(" DSN SYSTEM(&SSID)\n RUN PROG(QTSTA)"), "DSN SYSTEM(&SSID) in SYSTSIN line 1", ""),
    (TSO_STEP.format(" CALL 'QTST.MORE.LOAD(QTSTA)'").replace("//SYSTSIN", "//STEPLIB DD DSN=QTST.LOAD,DISP=SHR\n//SYSTSIN"), "QTSTA, which is not in QTST.MORE.LOAD, by CALL in SYSTSIN line 1", ""),
])
def test_a_form_that_is_not_carried_out_is_told_at_the_steps_that_it_can_change(text: str, one: str, two: str) -> None:
    members = {f"{JCL}(JOB)": text, f"{PROC}(SETS)": "//SETS PROC ENV=A\n// SET LIB=LOAD,ENV=B\n//RUN EXEC PGM=QTSTB\n", f"{LOAD}(QTSTA)": program("QTSTA", "QTSTA")}
    for name, line in (("ONE", one), ("TWO", two)):
        lines, there = step(members, name)
        told = f"Not worked out: {line.format(job='QTST.JCL(JOB)', proc='QTST.PROC(SETS)')}; what follows may differ."
        assert (lines[1] == told) == there.truncated == bool(line) and ("Not worked out: " in lines[1]) == bool(line), lines[:2]


def test_a_step_is_not_told_as_a_whole_when_what_names_its_program_was_not_read() -> None:
    """Commands, an exec, a procedure or a symbol. A library for programs that z/OS did not give alone does not cut the map, nor does an exec that is not there or commands that start nothing.
    The list of steps names an exec and does not look for it."""
    tso = "//RUN EXEC PGM=IKJEFT01\n//SYSTSIN DD "
    both, step_only, neither = ("RUN", ""), ("RUN",), ()
    for text, cut in (
        (f"{tso}DSN=&&CARDS,DISP=(OLD,DELETE)\n", both), (f"{tso}DSN={JCL}(GONE),DISP=SHR\n", both), (f"{tso}DSN=QTST.CARDS,DISP=SHR\n", both),
        (f"{tso}*\n LISTDS 'QTST.IN'\n// DD DSN={JCL}(GONE),DISP=SHR\n", both), ("//RUN EXEC PGM=IKJEFT01,PARMDD=IN\n//IN DD *\n%QTSTX\n", both),
        ("//RUN EXEC PGM=&NAME\n", both), ("//RUN EXEC PGM=DFSRRC00,PARM='DLI,&NAME,QTSTP'\n", both), ("//RUN EXEC GONE\n", both), ("// INCLUDE MEMBER=GONE\n", both),
        (f"{tso}*\n EX 'QTST.GONE(QTSTX)'\n", step_only), ("//RUN EXEC PGM=IRXJCL,PARM=QTSTX\n//SYSEXEC DD DSN=QTST.GONE,DISP=SHR\n", step_only),
        (f"{tso}*\n EX '{JCL}(NONE)'\n", neither), (f"{tso}*\n LISTDS 'QTST.IN'\n", neither), (f"{tso}DUMMY\n", neither), ("//RUN EXEC PGM=QTSTA\n//STEPLIB DD DSN=QTST.GONE,DISP=SHR\n", neither)):
        for wanted in ("RUN", ""):
            lines, there = step({f"{JCL}(JOB)": text + "//TWO EXEC PGM=QTSTB\n"}, wanted)
            assert there.truncated == (wanted in cut), (text, wanted, lines)


def test_what_changes_nothing_of_a_step_puts_no_doubt_on_it() -> None:
    lines, there = step({f"{JCL}(JOB)": "//J JOB (1,2),'A NAME',CLASS=A,MSGCLASS=X,NOTIFY=&SYSUID,\n//  REGION=0M,TIME=(1,30)\n/*JOBPARM LINES=20,NOLOG\n/*ROUTE PRINT RMT1\n//*MAIN CLASS=A,HOLD=YES\n"
                                            "//*DATASET FOR THE MONTH\n//*MAIN PROGRAM OF THE MONTH\n// SET NEWSYM=1\n//O OUTPUT DEST=RMT1,NEWOP=1\n"
                                            f"//RUN EXEC PGM=QTSTA,REGION=0M,TIME=1440,ACCT=(1,2),PARM=(A,,'B C',)\n//STEPLIB DD DSN={LOAD},DISP=SHR\n"
                                            "//OUT DD DSN=QTST.OUT,DISP=(NEW,CATLG,DELETE),UNIT=SYSDA,\n//  SPACE=(TRK,(1,1),RLSE),DCB=(RECFM=FB,LRECL=80)\n//LIST DD SYSOUT=(*,,F1),OUTPUT=*.O\n",
                         f"{LOAD}(QTSTA)": COMPILED + load_module({"QTSTA": bytes.fromhex("07FE0000")}), f"{SOURCE}(QTSTA)": ""})
    assert (lines[0], there.truncated) == ("Step RUN of QTST.JCL(JOB) runs PGM=QTSTA (QTST.JCL(JOB) line 10).", False)
    assert part(lines, "Programs:")[1] == "QTSTA QTST.LOAD EXEC PGM, PARM A,,B C,"


def test_a_remark_goes_on_in_the_next_line_when_column_72_is_marked() -> None:
    lines, there = step({f"{JCL}(JOB)": "//RUN EXEC PGM=QTSTA  RUNS THE".ljust(71) + "X\n" + "//  EXEC PGM=OF THE MONTH".ljust(71) + "X\n//  SET BY NIGHT\n" + f"//STEPLIB DD DSN={LOAD},DISP=SHR\n"})
    assert f"in this order: {LOAD}." in lines[2] and not there.truncated


def test_each_start_of_a_program_is_told_with_its_own_plan_and_parm() -> None:
    systsin = " DSN SYSTEM(DB2A)\n RUN PROG(QTSTA) PLAN(P1) PARMS('X(1),Y')\n END\n DSN S(DB2B)\n RUN PROG(QTSTA) -\n  PLAN(P2) PARMS('A,+\n   B') {}\n END\n CALL *(QTSTA)\n"
    members = {f"{LOAD}(QTSTA)": program("QTSTA", "QTSTB"), f"{LOAD}(QTSTB)": program("QTSTB"), f"{MORE}(QTSTB)": program("QTSTB")}
    for library, doubts in (("", 1), (f"LIB('{MORE}')", 2)):
        lines, there = step({f"{JCL}(JOB)": f"//RUN EXEC PGM=IKJEFT01\n//STEPLIB DD DSN={LOAD},DISP=SHR\n//SYSTSIN DD *\n{systsin.format(library)}", **members})
        assert [one for one in part(lines, "Programs:") if one.startswith("QTSTA")] == [
            "QTSTA QTST.LOAD RUN in SYSTSIN line 2, DB2 DB2A, plan P1, PARM X(1),Y", "QTSTA QTST.LOAD RUN in SYSTSIN line 5, DB2 DB2B, plan P2, PARM A,B, above", "QTSTA QTST.LOAD CALL in SYSTSIN line 9, above"]
        assert lines[1].startswith("Not worked out: what QTSTA calls with the libraries of RUN in SYSTSIN line 5; ") == there.truncated == (doubts == 2)


def test_nothing_in_the_jcl_or_the_commands_ends_the_map() -> None:
    draw = random.Random(7)
    jcl = ["//", "//A", " EXEC ", " DD ", "PGM=", "IKJEFT01", "DFSRRC00", "IRXJCL", "PARM=", "(", ")", "'", ",", "&", "&&", "&A", ".", "=", "*", "DATA", "SET ", " PROC ", " PEND", " IF ", " THEN", "INCLUDE MEMBER=", "/*", "//*MAIN ", "\n", "\n//", "\n//SYSTSIN DD *\n"]
    tso = ["DSN ", "RUN ", "CALL ", "EX ", "ISPSTART ", "TSOEXEC", "PROG(", "'", "(", ")", "-", "+", "\n", "\n ", "%", "*", "/*", "QTSTA", " ", "&", "PARM", "CMD("]
    lines, _ = step({f"{JCL}(JOB)": "//MINE PROC\n//RUN EXEC PGM=QTSTA\n// PEND\n//ONE EXEC MINE\n//OTHER PROC\n//TWO EXEC PGM=QTSTB\n"}, "")
    assert lines[0].startswith("Step ONE.RUN of ") and "- the statement is not complete or not known: PROC OTHER of QTST.JCL(JOB) line 5" in part(lines, "Not resolved:")
    for _ in range(150):
        text = "".join(draw.choices(jcl, k=25))
        for job in (f"//RUN EXEC PGM=QTSTA\n{text}", "//RUN EXEC PGM=IKJEFT01\n//SYSTSIN DD *\n" + "".join(draw.choices(tso, k=25)), "//RUN EXEC PGM=IKJEFT01\n//SYSTSIN DD *\n -\n\n"):
            assert step({f"{JCL}(JOB)": job}, "")[0][0].startswith("Step")


def test_a_program_that_did_not_arrive_whole_makes_the_map_truncated(monkeypatch: pytest.MonkeyPatch) -> None:
    for code, why in (("program_not_whole", "it did not arrive whole"), ("program_too_large", "it is too large, or the time was too short to read it")):
        monkeypatch.setattr(program_map._Walk, "read", lambda *_, code=code, **__: program_text.refused(code))
        lines, there = step({f"{JCL}(JOB)": ONE, f"{LOAD}(QTSTA)": b""})
        assert f"- {why}: QTSTA" in part(lines, "Not resolved:") and there.truncated


def test_a_file_whose_dd_name_is_set_at_run_time_is_no_dd_of_that_name(monkeypatch: pytest.MonkeyPatch) -> None:
    facts = {"sections": [{"name": "QTSTA", "made": "", "when": "", "patched": "", "links": [], "files": ["a DD name set at run time (input)"], "more": 0}], "needs": [], "left": []}
    monkeypatch.setattr(program_map._Walk, "read", lambda *_, **__: facts)
    lines, _ = step({f"{JCL}(JOB)": ONE, f"{LOAD}(QTSTA)": b""})
    assert "- the DD name is set when the program runs: a file of QTSTA (QTSTA)" in part(lines, "Not resolved:") and part(lines, "DD statements:")[1:] == ["STEPLIB QTST.LOAD"]


def test_a_text_with_two_slashes_is_no_jcl() -> None:
    assert [jcl_rules.what_is("QTST.C(MAIN)", text) for text in (
        "//\n// A PROGRAM\n//\nint main() {}\n", "/*REXX*/\nSAY 1\n", "//A DD DUMMY\n", "\n/*JOBPARM L=1\n//A EXEC B\n", "A NOTE\n//A EXEC B\n")] == ["other", "rexx", "jcl", "jcl", "other"]


def steps(text: str) -> tuple[list[str], list[str]]:
    """The names in the list of steps, and what is not resolved."""
    lines, _ = step({f"{JCL}(JOB)": f"{text}//LAST EXEC PGM=QTSTA\n"}, name="")  # so there is more than one
    return [line.split()[0] for line in part(lines, lines[0])[1:] if not line.startswith("LAST")], part(lines, "Not resolved:")


@pytest.mark.parametrize("before", ["//* THIS JOB CHECKS THE PASSWORD", "//S0 EXEC PGM=QTSTB\n//SYSIN DD *\n DELETE A.B PASSWORD", "//S0 EXEC PGM=QTSTB\n//IN DD DSN=A.B,PASSWORD="])
def test_no_step_is_lost_behind_a_word_for_a_password(before: str) -> None:
    assert steps(f"//J JOB 1\n{before}\n//S1 EXEC PGM=QTSTA\n")[0] == ["S0"] * ("S0" in before) + ["S1"]


def test_what_is_hidden_in_jcl_changes_nothing_of_its_statements() -> None:
    """Against the statements of the text as it stands: only characters of values differ, and none of a password is left."""
    rng = random.Random(7)
    forms = ("//J{n} JOB (1),'X',USER=BOB,PASSWORD={p}", "//J{n} JOB 1,PASSWORD=({p},{p}),\n//  CLASS=A", "//S{n} EXEC PGM=A,PARM='PASSWORD={p}'", "//S{n} EXEC PGM=A,PARM=(X,'PWD={p},Y'),\n//  COND=EVEN",
             "//S{n} EXEC PGM=A,PARM='LOGON BOB/{p}'", "//D{n} DD *\n PASSWORD({p})\n ALU BOB PASSWORD -\n ({p})", "//* PASSWORD", "//D{n} DD *\n DELETE A PASSWORD",
             "//D{n} DD DSN=A.B(M),DISP=SHR", "//S{n} EXEC P,PASSWORD={p},X=1", "//", "/*", "//* PASSWORD={p}")
    for _ in range(300):
        text = "\n".join(rng.choice(forms).format(n=n, p=rng.choice(("QXJZ1", "'QXJZ1'", "QXJZ12"))) for n in range(rng.randint(1, 7)))
        read = bridge.blanked_zos_text(text)
        assert "QXJZ" not in read and "QXJZ" not in bridge.screen_zos_text(read), text
        said, there = (jcl_rules.statements(one)[0] for one in (read, text))
        assert [(one.name, one.operation, one.line, one.complete, [(o.key, len(o.value)) for o in one.operands], len(one.data)) for one in said] == [
            (one.name, one.operation, one.line, one.complete, [(o.key, len(o.value)) for o in one.operands], len(one.data)) for one in there], text


def test_a_parm_over_two_lines_keeps_the_blanks_up_to_column_71() -> None:
    first = "//RUN EXEC PGM=QTSTA,PARM='DAILY"
    lines, _ = step({f"{JCL}(JOB)": f"{first}\n//             REPORT'\n"})
    assert any(line.endswith("PARM DAILY" + " " * (71 - len(first)) + "REPORT") for line in lines)


def test_a_text_that_is_no_plain_job_is_told_as_that() -> None:
    job = "//S1 EXEC PGM=QTSTA\n//IN DD DSN=A.B,DISP=SHR\n"
    assert steps(f"{job})SEL &TEST = Y\n// DD DSN=A.C,DISP=SHR\n)ENDSEL\n") == ([], [f"- it is an ISPF skeleton, from which JCL is made, so its steps are not told: {JCL}(JOB)"])
    assert steps(f"{job}//SYSIN DD *\n)SEL &TEST = Y\n/*\n") == (["S1"], ["- nothing that was looked for"])
    assert steps(f"HOW TO RUN IT\n{job}") == (["S1"], [f"- it does not begin with JCL, so it may be no job, and the steps are those of the JCL in it: {JCL}(JOB)"])


def test_a_bracket_that_stays_open_is_told() -> None:
    lines, _ = step({f"{JCL}(JOB)": "//RUN EXEC PGM=QTSTA\n//IN DD DSN=A.B(M1   ),DISP=SHR\n"})
    assert f"Not worked out: //IN DD DSN=A.B(M1   ),DISP=SHR in {JCL}(JOB) line 2; what follows may differ." in lines
