"""The map of one step of a job (ADR-0033): from EXEC PGM= to its programs, their sources and DD statements, and to what was not found out."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from rosetta.agent.follow import for_step
from rosetta.agent.live_state import map_request
from rosetta.mcp import bridge, server
from rosetta.mcp.backend import DatasetAttributes, MemberListing, MemberRow
from rosetta.site_map import Refused, load
from tests.load_modules import ebcdic, enterprise_cobol, load_module
from tests.mock_zos_backend import MockZosBackend

JCL, PROC, LOAD, MORE, SOURCE, OLD = "QTST.JCL", "QTST.PROC", "QTST.LOAD", "QTST.MORE.LOAD", "QTST.COBOL", "QTST.OLD.COBOL"
PROGRAMS, TEXT = DatasetAttributes("online", "U", 0, 32760, "PO"), DatasetAttributes("online", "FB", 80, 27920, "PO")
PAIRED = {"procedures": [PROC], "sources": {LOAD: [SOURCE, OLD], MORE: [SOURCE]}}
# The binder's record of a patch by SPZAP: of section 1, on day 100 of 2024.
ZAP = b"\x80\x10\x01\x01\x00\x01\x24\x10\x0f" + ebcdic("FIX00001")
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
        super().__init__(datasets=content, attributes={name: PROGRAMS if name.endswith("LOAD") else TEXT for name in (JCL, PROC, LOAD, MORE, SOURCE, OLD)}, **more)
        self.held, self.cut = held, cut

    def list_members(self, library: str, prefix: str | None, *, until: float | None = None) -> MemberListing:
        super().list_members(library, prefix) if library in self._listings else self.calls.append(("list_members", library, prefix))
        rows = [row for row in self.held.get(library, ()) if row.name.startswith(prefix or "")]
        return MemberListing("load", tuple(rows[:self.cut]), len(rows), 0, "line_cap" if len(rows) > self.cut else False)


def step(members: dict[str, Any], name: str = "RUN", site: dict[str, Any] | None = None, cut: int = 9999, member: str = "JOB", **over: Any) -> tuple[list[str], Site]:
    """The lines of the connector's answer, without its frame."""
    there = Site(members, cut)
    config = bridge.FTPConfig(host="h", user="u", password="p", program_reader=True, program_map=True, security_product_decides=("datasets",), **over)
    reply = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "zos_program_map", "arguments": {"job": f"{JCL}({member})", **({"step": name} if name else {}), "site": PAIRED if site is None else site},
        "_meta": {"rosetta/audit-tag": "a" * 64}}}, config, lambda _: there)
    assert reply is not None
    assert not reply["result"]["isError"], reply
    return reply["result"]["content"][0]["text"].split("\n")[1:-1], there


def part(lines: list[str], title: str) -> list[str]:
    """What stands under a heading, blanks between the columns counted as one."""
    at = lines.index(title) + 1
    end = next((n for n in range(at, len(lines)) if not lines[n]), len(lines))
    return [" ".join(line.split()) for line in lines[at:end]]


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
        "QTSTA QTST.LOAD EXEC PGM, PARM LIB=LOAD", "section QTSTA 2024-03-11 10:22:40", "CALL QTSTB QTST.MORE.LOAD 2020-01-01 00:00:00", "CALL QTSTC not followed"]
    assert part(lines, "Sources:")[1:] == [
        "QTSTA 2024-03-11 10:22:40 QTST.COBOL(QTSTA) 2024/03/11 10:22 not changed since the compile: fits, not proven",
        "QTST.OLD.COBOL(QTSTA) 2024/03/11 10:23 changed after the compile: does not fit, unless only saved again",
        "QTSTB 2020-01-01 00:00:00 QTST.COBOL(QTSTB) no date to compare: open; patched by SPZAP on 2024-04-09, which no source shows"]
    assert part(lines, "DD statements:")[3:] == ["OUT SYSOUT=* no use seen", "NEW QTST.NEW no use seen"]
    assert part(lines, "Not resolved:") == ["- not in the libraries searched: QTSTC (CALL in QTSTB)"]
    parts = ["Programs:", "Not resolved:", "Sources:", "DD statements:"]
    assert [one for one in lines if one in parts] == parts, "what is missing stands before the long tables"


@pytest.mark.parametrize(("name", "first"), [("", ""), ("NONE", "QTST.JCL(JOB) has no step NONE. "), ("QTSTA", "QTSTA stands for more than one step. ")])
def test_the_steps_are_listed_where_none_or_more_than_one_is_meant(name: str, first: str) -> None:
    lines, _ = step({f"{JCL}(JOB)": "//ONE EXEC PGM=QTSTA\n//TWO EXEC PGM=QTSTA\n//SQL EXEC PGM=IKJEFT01\n//SYSTSIN DD *\n DSN S(DB2A)\n RUN PROG(QTSTB)\n END\n"}, name)
    assert lines[0] == f'{first}Steps of QTST.JCL(JOB), one of which "step" can name:'
    assert [" ".join(line.split()) for line in lines[2:5]] == ["ONE PGM=QTSTA", "TWO PGM=QTSTA", *(["SQL PGM=IKJEFT01 QTSTB (RUN in SYSTSIN line 2)"] if name != "QTSTA" else [""])]


def test_a_step_is_also_found_by_its_program() -> None:
    assert step({f"{JCL}(JOB)": "//ONE EXEC PGM=QTSTA\n//TWO EXEC PGM=QTSTB\n"}, "QTSTB")[0][0].startswith("Step TWO of ")


@pytest.mark.parametrize(("commands", "row"), [
    ([" CALL 'QTST.LOAD(QTSTA)' 'A B'"], "QTSTA QTST.LOAD CALL in SYSTSIN line 1, PARM A B"),
    ([" CALL *(QTSTA)"], "QTSTA QTST.MORE.LOAD, an alias of QTSTB CALL in SYSTSIN line 1"),  # as the job's libraries have it
    (["  DSN SYSTEM(DB2A)", "  RUN PROGRAM(QTSTA) PLAN(QTSTP) -".ljust(72) + "00000200", "    LIB('QTST.LOAD') PARMS('X')"], "QTSTA QTST.LOAD RUN in SYSTSIN line 2, DB2 DB2A, plan QTSTP, PARM X"),
    ([" %QTSTX ONE"], "exec QTSTX QTST.OLD.COBOL command in SYSTSIN line 1, ONE"),
    ([" QTSTA ONE"], "QTSTA QTST.MORE.LOAD, an alias of QTSTB command in SYSTSIN line 1, ONE"),
    ([" QTSTX ONE"], "command QTSTX QTST.OLD.COBOL command in SYSTSIN line 1, ONE"),
    ([" CALL LOAD(QTSTA)"], "QTSTA not followed CALL in SYSTSIN line 1"),
    ([" LISTCAT LEVEL(QTST)"], "(no name) not followed IKJEFT01"),
])
def test_what_tso_in_batch_starts(commands: list[str], row: str) -> None:
    lines, _ = step({f"{JCL}(JOB)": "\n".join([f"//RUN EXEC PGM=IKJEFT01\n//STEPLIB DD DSN={MORE},DISP=SHR\n//SYSEXEC DD DSN={OLD},DISP=SHR\n//SYSTSIN DD *", *commands]),
                     f"{LOAD}(QTSTA)": program("QTSTA", "QTSTA"), f"{MORE}(QTSTA)": "QTSTB", f"{MORE}(QTSTB)": program("QTSTB", "QTSTA"), f"{OLD}(QTSTX)": ""})
    assert part(lines, "Programs:")[1] == row


@pytest.mark.parametrize(("order", "why"), [
    ("(QTST.%%X,QTST.PROC)", "a library that is searched before it is not known"),
    ("QTST.COBOL", "not in QTST.COBOL; the system's own libraries, which are not known here, were not searched"),
])
def test_a_procedure_is_not_taken_from_where_z_os_may_not_take_it(order: str, why: str) -> None:
    lines, _ = step({f"{JCL}(JOB)": f"// JCLLIB ORDER={order}\n//A EXEC MONTHLY\n", f"{PROC}(MONTHLY)": "//RUN EXEC PGM=QTSTA\n"}, "", {})
    assert lines[0].startswith("Step A of QTST.JCL(JOB) runs procedure MONTHLY, which was not read")
    assert part(lines, "Not resolved:")[-1] == f"- {why}: EXEC MONTHLY of QTST.JCL(JOB)"


def test_a_member_is_screened_like_every_other_read() -> None:
    lines, _ = step({f"{JCL}(JOB)": f"//RUN EXEC PGM=QTSTA,PARM='PASSWORD=ABCDEF,X=1'\r\n//STEPLIB DD DSN={LOAD},DISP=SHR\r\n", f"{LOAD}(QTSTA)": program("QTSTA")})
    assert part(lines, "Programs:")[1] == "QTSTA QTST.LOAD EXEC PGM, PARM PASSWORD=[REDACTED],X=1"
    assert "ABCDEF" not in "\n".join(lines)


@pytest.mark.parametrize(("runs", "rows"), [
    ("DFSRRC00,PARM=(BMP,QTSTA,QTSTPSB)", ["QTSTA QTST.LOAD DFSRRC00, region type BMP, PSB QTSTPSB", "section QTSTA 2024-03-11 10:22:40", "CALL QTSTA QTST.LOAD above"]),
    ("IRXJCL,PARM='QTSTX A b'", ["exec QTSTX QTST.OLD.COBOL IRXJCL, A b"]),
])
def test_other_programs_that_start_what_their_parm_names(runs: str, rows: list[str]) -> None:
    lines, _ = step({f"{JCL}(JOB)": f"//RUN EXEC PGM={runs}\n//STEPLIB DD DSN={LOAD},DISP=SHR\n//SYSEXEC DD DSN={OLD},DISP=SHR\n",
                     f"{LOAD}(QTSTA)": program("QTSTA", "QTSTA"), f"{OLD}(QTSTX)": ""})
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


def test_a_member_behind_the_end_of_a_cut_list_is_asked_for_by_its_name() -> None:
    lines, there = step({f"{JCL}(JOB)": f"//RUN EXEC PGM=QTSTB\n//STEPLIB DD DSN={LOAD},DISP=SHR\n", f"{LOAD}(QTSTA)": program("QTSTA", "QTSTA"), f"{LOAD}(QTSTB)": "QTSTA",
                         f"{SOURCE}(FIRST)": "", f"{SOURCE}(QTSTA)": ("", "2024/01/01 10:00")}, cut=1)
    assert part(lines, "Programs:")[1] == "QTSTB QTST.LOAD, an alias of QTSTA EXEC PGM"
    assert part(lines, "Sources:")[1].startswith("QTSTA 2024-03-11 10:22:40 QTST.COBOL(QTSTA) 2024/01/01")
    assert ("list_members", SOURCE, "QTSTA") in there.calls


def test_a_name_with_the_variable_of_a_scheduler_is_no_library() -> None:
    lines, there = step({f"{JCL}(JOB)": "//RUN EXEC PGM=QTSTA\n//STEPLIB DD DSN=QTST.%%ENV..LOAD,DISP=SHR\n"})
    assert part(lines, "Not resolved:")[0] == "- no library is known behind it: STEPLIB, QTST.%%ENV..LOAD: it is not a complete z/OS name"
    assert not [call for call in there.calls if "%%" in str(call)]


def test_what_an_exec_of_a_procedure_puts_in_place_of_its_own() -> None:
    """PARM without a step is for the first one and takes that of the others away; a DD statement without operands leaves the one that it stands for."""
    members = {f"{JCL}(JOB)": "//A EXEC P,PARM='NEW'\n//TWO.IN DD\n//  DD DSN=QTST.B2,DISP=SHR\n//TWO.SYSUT1 DD DSN=QTST.C,DISP=SHR\n//B EXEC P,PARM.TWO='OWN'\n",
               f"{PROC}(P)": "//ONE EXEC PGM=QTSTA,PARM=ONE\n//TWO EXEC PGM=QTSTB,PARM=TWO\n//IN DD DSN=QTST.A,DISP=SHR\n//  DD DSN=QTST.B,DISP=SHR\n"}
    said = {name: step(members, name)[0] for name in ("A.ONE", "A.TWO", "B.ONE", "B.TWO")}
    assert [part(lines, "Programs:")[1].partition("EXEC PGM")[2] for lines in said.values()] == [", PARM NEW", "", ", PARM ONE", ", PARM OWN"]
    assert [line.split()[:2] for line in part(said["A.TWO"], "DD statements:")[1:]] == [["IN", "QTST.A"], ["QTST.B2"], ["SYSUT1", "QTST.C"]]


def test_many_sections_that_call_nothing_are_one_line() -> None:
    many = load_module({f"QTST{n:02}": bytes.fromhex("07FE0000") for n in range(40)})
    lines, _ = step({f"{JCL}(JOB)": f"//RUN EXEC PGM=QTSTA\n//STEPLIB DD DSN={LOAD},DISP=SHR\n", f"{LOAD}(QTSTA)": many})
    assert part(lines, "Programs:")[1:] == ["QTSTA QTST.LOAD EXEC PGM", "and 40 sections that call nothing outside"]


def test_the_connector_does_not_load_the_agent_with_its_search() -> None:
    """It has a small pod of its own; the reader of JCL stands beside the agent's modules."""
    probe = "import sys, rosetta.mcp.server; assert not {'rosetta.agent.live_state', 'qdrant_client', 'fastembed'} & sys.modules.keys()"
    done = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=False, env={"PYTHONPATH": str(Path(__file__).parents[1] / "src"), "PATH": ""})
    assert done.returncode == 0, done.stderr


SITE_MAP = {"systems": {"SYSA": {"symbols": {"ENV": "PROD"}}}, "roles": {
    "PROCLIB": {"libraries": ["QTST.PROC"]}, "programs": {"libraries": ["QTST.&ENV..LOAD"], "sources": ["cobol", "assembler"]},
    "cobol": {"libraries": ["QTST.COBOL", "QTST.OLD.COBOL"]}, "assembler": {"libraries": ["QTST.ASM"]}}}


def test_the_agent_adds_what_the_site_map_says_and_no_model_can() -> None:
    assert for_step(load(SITE_MAP), "", "QTST.JCL(JOB)") == {
        "symbols": {"ENV": "PROD"}, "procedures": ["QTST.PROC"], "link": [], "sources": {"QTST.PROD.LOAD": ["QTST.COBOL", "QTST.OLD.COBOL", "QTST.ASM"]}}
    assert for_step(None, "", "QTST.JCL(JOB)") == {}
    asked = map_request({"job": "QTST.JCL(JOB)", "step": "A.RUN"})
    assert asked is not None and asked.sent == {"job": "QTST.JCL(JOB)", "step": "A.RUN"}
    assert map_request({"job": "QTST.JCL(JOB)", "site": {}}) is None and map_request({"job": "QTST.JCL"}) is None
    with pytest.raises(Refused, match="a role the file does not have"):
        load({**SITE_MAP, "roles": {"programs": {"libraries": ["QTST.LOAD"], "sources": ["none"]}}})
