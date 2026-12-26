"""COBOL as a language of the coding loop (ADR-0028): what its record says beyond the contract that tests/test_coding_loop.py puts to every
language. The messages of the compiler, the binder and Language Environment are written here in the form that IBM's books show."""

import itertools
import json
import time
import types

import pytest

from rosetta.coding_loop.described import described
from rosetta.coding_loop.languages import KNOWN, language
from rosetta.coding_loop.runs import RunJobs, Trial
from rosetta.coding_loop.store import End
from rosetta.mcp.backend import UpstreamError
from rosetta.mcp.bridge import FTPConfig, LogonBreaker
from rosetta.zos_jobs.endpoint import job_system
from tests.fake_zosmf import from_ebcdic
from tests.test_coding_loop import (  # noqa: F401  (fixture)
    DESCRIBED,
    NOT_SEEN,
    OTHERS,
    PREFIX,
    PROGRAMS,
    REMARKS,
    STATEMENT,
    World,
    once,
    program,
    right,
    zos,
)
from tests.test_zos_jobs import BLOCK

COBOL = language("cobol")
SOURCE = """\
       CBL ARITH(EXTEND)
       IDENTIFICATION DIVISION.
000300 program-id.
000400     add-totals.
       DATA DIVISION.
       WORKING-STORAGE SECTION.
       77  TOTAL PIC S9(5) COMP-3 VALUE 0.
       PROCEDURE DIVISION.
      *    CALL 'ADD-TAX' USING TOTAL.
           ADD AMOUNT TO TOTAL.
           call "add-tax" using total.
           GOBACK.""".splitlines()


def left(program=SOURCE, **sets):
    def data_set(kind):
        if isinstance(found := sets.get(kind, ()), Exception):
            raise found
        return found
    return types.SimpleNamespace(program=program, data_set=data_set, whole=data_set)


def test_what_the_compiler_said_is_told_under_the_programs_own_lines():
    """It does not count a line that holds options for it. A warning refused nothing, so it is not told."""
    said = ["1PP IBM Enterprise COBOL for z/OS", "0LineID  Message code  Message text", " ",
            "         IGYOS4003-E   An option was not known.", " ",
            "      5  IGYDS1089-W   A warning that", "                       takes two lines.", " ",
            "      9  IGYPS2121-S   AMOUNT is not", "                       defined.", " ", "                       Same message on line:     10     11", " ",
            "      9  IGYPS2113-E   The statement was changed.", "-Messages    Total    Informational    Warning    Error    Severe    Terminating"]
    assert COBOL.refused(left(LISTING=said)) == [
        "IGYOS4003-E An option was not known.", "Line 10: ADD AMOUNT TO TOTAL.",
        "  IGYPS2121-S AMOUNT is not defined. Same message on line: 10 11", "  IGYPS2113-E The statement was changed."]
    many = [f"{n:>7}  IGYPS2121-S   X{n} is not defined." for n in range(5, 18)]
    told = COBOL.refused(left(LISTING=many))
    assert told[:2] + told[-4:] == ["Line 6: WORKING-STORAGE SECTION.", "  IGYPS2121-S X5 is not defined.",
                                    *(f"IGYPS2121-S X{n} is not defined." for n in (12, 13, 14)), "Not shown: 3 more."]


def test_a_language_that_a_file_describes_costs_time_only_in_step_with_the_length_of_the_text():
    """A site writes the forms of text itself, and nothing else runs in the connector meanwhile. With one search for a whole form, or the program read
    again for each message, the longest texts took from 10 seconds to many minutes."""
    spoken = described("site4", DESCRIBED["cobol"] | {
        "uncounted": "CBL", "wrong": [{"has": "A *B *C * D", "tell": "no."}, {"first_line": "*REXX*", "tell": "this is REXX."}]})
    program = ["       CBL X", *(f"           CALL 'X{n}'." for n in range(3398)), "       PROGRAM-ID. TOTALS."]
    listing = ["9" * 5000 + " IGYPS2121-S   X.", *(f"{n:>7}  IGYPS2121-S   X{n} is not defined." for n in range(1, 2001))]
    unknown = [f" IEW2456E 9207 SYMBOL Y{n} UNRESOLVED.  MEMBER COULD NOT BE INCLUDED." for n in range(2000)]
    ran = [f" CEE3207S Exception {n}. From compile unit TOTALS at entry point TOTALS at statement {n} at address 0001." for n in range(1, 2001)]
    began = time.process_time()
    assert spoken.fault(["1 REXX", *["A B C" + " " * 65 + "+"] * 1700, *[" " * 70 + "+"] * 1698, "E"]) == "The program was not run. Line 1: this is REXX."
    assert spoken.refused(left(program, LISTING=listing, BOUND=unknown))[:3] == ["IGYPS2121-S X.", "Line 2: CALL 'X0'.", "  IGYPS2121-S X1 is not defined."]
    assert spoken.ended(left(program, CEEMSG=ran), None)[:2] == ["Line 2: CALL 'X0'.", "  CEE3207S Exception 1."]
    assert time.process_time() - began < 2  # it takes 0.05


def test_what_the_binder_said_is_told_under_the_call_of_the_name():
    warned = ["      5  IGYDS1089-W   A warning."]
    bound = [" IEW2454W 9203 SYMBOL WEAK UNRESOLVED.  NO AUTOCALL (NCAL) SPECIFIED.",
             " IEW2456E 9207 SYMBOL ADD0TAX UNRESOLVED.  MEMBER COULD NOT BE INCLUDED.", " IEW2677S 5130 A VALID ENTRY POINT COULD NOT BE DETERMINED."]
    assert COBOL.refused(left(LISTING=warned, BOUND=bound)) == [
        'Line 11: call "add-tax" using total.', "  IEW2456E SYMBOL ADD0TAX UNRESOLVED.  MEMBER COULD NOT BE INCLUDED.",
        "IEW2677S A VALID ENTRY POINT COULD NOT BE DETERMINED."]
    assert not COBOL.refused(left(LISTING=warned, BOUND=bound[:1]))  # neither found an error, so it is not the program's fault


@pytest.mark.parametrize("change, words", [
    (lambda text: f"CBL ARITH(EXTEND),NOFLAGSTD\n{text}\n      *{'-' * 80}\n{'           DISPLAY TOTAL':<66}*> a comment that goes on", None),
    (lambda text: f"//COB EXEC IGYWCLG\n//COBOL.SYSIN DD *\n{text}\n/*", "Line 1: this is JCL. Give the source alone."),
    (lambda text: f"{text}\n/*\n//", "Line 14: this is JCL. Give the source alone."),
    (lambda text: text.replace("AMOUNT", f"AMOUNT{'':45}"), "Line 10: the compiler does not read what stands behind column 72."),
], ids=["good", "inside its job", "a job behind it", "too long a line"])
def test_what_would_go_wrong_without_a_word_of_the_compiler_is_refused_before_a_job(change, words):
    fault = COBOL.fault(change("\n".join(SOURCE if words else COBOL.copies)).split("\n"))
    assert fault == (words and f"The program was not run. {words}")


def test_an_option_that_can_hide_messages_is_refused_wherever_it_stands():
    for line in map("".join, itertools.product(("       CBL ", "000100 process "), ("", "apost,", "LIB "), ("f(s)", "NOF", "FLAG(S)", "noflag"))):
        assert COBOL.fault([line, *SOURCE]) == "The program was not run. Line 1: FLAG can hide messages of the compiler.", line


SORTED = " ICE143I 0 BLOCKSET     SORT  TECHNIQUE SELECTED"  # by the sort of a SORT statement, which writes to the same file


def at(name, statement):
    return f"          From compile unit {name} at entry point {name} at statement {statement} at compile unit offset +000003D2 at address 1B6003D2."


@pytest.mark.parametrize("said, code, told", [
    (["1CEE3207S The system detected a data exception (System Completion", "          Code=0C7).", at("ADD0TOTA", 9)], None,
     ["Line 10: ADD AMOUNT TO TOTAL.", "  CEE3207S The system detected a data exception (System Completion Code=0C7)."]),
    ([" CEE3204S The system detected a protection exception.", "          FROM ENTRY POINT OTHER AT STATEMENT 9 AT ADDRESS 1B6003D2."], None,
     ["CEE3204S The system detected a protection exception. That was in OTHER, which is not in this source."]),
    (["IGZ0035S THERE WAS NO OPEN OF FILE IN IN PROGRAM TOTALS AT RELATIVE LOCATION X'1A0'.", "          THE STATUS CODE WAS 39."], None,
     ["IGZ0035S THERE WAS NO OPEN OF FILE IN IN PROGRAM TOTALS. THE STATUS CODE WAS 39."]),
    ([" IGZ0201W The files do not match.", SORTED, " CEE0102I An option was changed.", " IGZ0201W The files do not match."], 8, ["IGZ0201W The files do not match."]),
    ([SORTED], None, [
        "Language Environment wrote no message. That is usual for S322 (its time was over), and for SB37, SD37 and SE37 (a data set was full)."]),
    ([], 0, []),
    (UpstreamError("550"), None, []),
], ids=["at a statement", "in another program", "at no statement", "a warning, twice", "a sort's message only", "nothing", "not readable"])
def test_what_language_environment_said_is_told_after_any_end(said, code, told):
    assert list(COBOL.ended(left(CEEMSG=said), code)) == told


def test_the_libraries_of_the_jobs_block_and_the_whole_argument_reach_the_job(tmp_path):
    """The part of a PARM behind the last slash is not the program's."""
    held = BLOCK | {"job_card": STATEMENT, "step_libraries": ["DEMO.COMP", "DEMO.RUN"]}
    config = FTPConfig(host="127.0.0.1", user="demojob", password="s3cret", transport_mode="plain", plain_ftp_accepted=True, systems=("SYSA",))
    runs = RunJobs(job_system(json.dumps(held), config, LogonBreaker(state_file=tmp_path / "count"), None), None, PREFIX, "SYSA", [COBOL])
    job = "\n".join(runs.jcl("J00A0000", "0" * 16, Trial(COBOL, (), COBOL.start(()), argument="A/B C")))
    also = "\n//         DD DISP=SHR,DSN="
    assert "PARM='A/B C/'" in job
    assert f"//STEPLIB  DD DISP=SHR,DSN=DEMO.COMP{also}DEMO.RUN\n//" in job and f"//STEPLIB  DD DSN=&&LIB,DISP=(OLD,DELETE){also}DEMO.COMP{also}DEMO.RUN\n//" in job
    assert "PARM='A B'" in "\n".join(runs.jcl("J00A0000", "0" * 16, Trial(COBOL, (), COBOL.start(()), argument="A B")))


PROGRAMS["       PROGRAM-ID. SUM."] = PROGRAMS["SUM"]


@program("       PROGRAM-ID. TOOFAR.")
def _(step):
    step.said("BEFORE THE ERROR")
    step.messages = [" IGZ0006S The reference to table T addressed an area outside of it.", at("TOOFAR", 2)]
    return "U4038"


@pytest.mark.parametrize("route", ["data_sets", "spool"])
def test_a_program_that_was_refused_and_one_that_ended_abnormally_are_told_why_until_one_passes(tmp_path, zos, route):  # noqa: F811
    done, _ = World(tmp_path / "w", zos, route, language="cobol").play(
        *(f"```cobol\n       IDENTIFICATION DIVISION.\n{line}\n```" for line in ("REFUSED", "       PROGRAM-ID. TOOFAR.", "       PROGRAM-ID. SUM.")))
    assert (done.end, done.best, done.jobs) == (End.PASSES, 3, 4) and once(zos) and set(zos.data) == {OTHERS}
    code = ", code U4038" if route == "spool" else ""  # there it stands in the job's log
    assert [version.finding.split("\n") for version in done.versions] == [
        ["Test A: the system refused the program, so it did not run to its end.", "The system said:", "  Line 2: REFUSED", '    IGYPS0017-E "REFUSED" begins in the wrong area.'],
        [f"Test A: the program ended abnormally{code}.", "What is known of its end, and what it wrote with DISPLAY:", "  Line 2: PROGRAM-ID. TOOFAR.",
         "    IGZ0006S The reference to table T addressed an area outside of it.", "  BEFORE THE ERROR"], [""]]


@program("       PROGRAM-ID. TIDIES.")
def _(step):
    del step.data[f"{step.path}.LISTING"]
    return right(step)


WARNING, WARNED = "      1  IGYDS1089-W   A warning.", "IGYDS1089-W A warning."


@pytest.mark.parametrize("route", ["data_sets", "spool"])
@pytest.mark.parametrize("name, listing, finding", [
    ("SUM", [WARNING], WARNED),
    ("SUM", [*["PP 5655-EC6"] * 2001, WARNING], WARNED),
    ("SUM", [f"i{WARNING}"], WARNED),
    ("SUM", [f"(COPY TAX,{'':300}) IGYDS1089-W A warning."], "\n  (COPY TAX,\n"),
    ("SUM", [*["X" * 132] * 16_000, WARNING], NOT_SEEN.format("LISTING", "is longer than the 2 MB that are read of it", "The program must write less, or be shorter.")),
    ("SUM", [from_ebcdic(WARNING.encode("ascii"))], NOT_SEEN.format("LISTING", "has lines in another code page", "The program must write no control characters.")),
    ("TIDIES", [WARNING], NOT_SEEN.format("LISTING", "is missing", "The program must delete no data set of the run.")),
], ids=["of a step that ended well", "behind the lines of an output", "behind a control character", "behind the columns of an output", "behind what is read",
        "in another code page", "in a data set that is gone"])
def test_no_test_passes_with_a_message_that_the_site_counts_or_where_one_may_be_lost(tmp_path, zos, monkeypatch, route, name, listing, finding):  # noqa: F811
    """A step that makes a program ready ends well with a warning, and the site has the W among what a program must not have."""
    counts = [{"in": "LISTING", "messages": ["IGY??????-[WESU]", "*) IGY??????-W"], "line": "@LINE@ IGY"}]
    monkeypatch.setitem(KNOWN, "cobol", described("cobol", DESCRIBED["cobol"] | {"refused": counts}))
    monkeypatch.setitem(REMARKS, f"       PROGRAM-ID. {name}.", listing)
    done, _ = World(tmp_path / "w", zos, route, language="cobol").play(f"```cobol\n       IDENTIFICATION DIVISION.\n       PROGRAM-ID. {name}.\n```")
    assert done.end is End.STOPPED and done.runs[0].evidence.return_code == 0 and finding in done.versions[0].finding
