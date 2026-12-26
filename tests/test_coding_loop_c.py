"""C as a language of the coding loop (ADR-0028): what its description says beyond the contract that tests/test_coding_loop.py puts to every
language. The messages are written here in the form that IBM's books show. Where they show none for a data set, the form is a guess."""

import types

import pytest

from rosetta.coding_loop.languages import language
from rosetta.coding_loop.runs import RunSession
from rosetta.coding_loop.store import Delete, End
from rosetta.mcp.backend import UpstreamError
from tests.test_coding_loop import (  # noqa: F401  (fixture)
    OTHERS,
    PREFIX,
    PROGRAMS,
    World,
    once,
    program,
    zos,
)

C = language("c")
SOURCE = """\
// DD IN holds the amounts.
// One stands in each record.
double add_tax(double amount);
/* print_all() { */
static int print_all(int (*print)(const char *, ...),
                     double total) {
    return print("%.2f\\n", total) < 0;
}
int main(int argc, char *argv[])
{
    double total = 0;
    /* code behind column 72 is read too */  total = add_tax(totl) + sum_up();
    return print_all(printf, total) ? 8 : 0;
}""".splitlines()
OWN = f"//'{PREFIX}.J1AAAAAA.SRC'"


def left(**sets):
    return types.SimpleNamespace(path=f"{PREFIX}.J1AAAAAA", program=SOURCE, data_set=lambda kind: sets.get(kind, ()), whole=lambda kind: sets.get(kind, ()))


def test_what_the_compiler_said_is_told_under_the_programs_own_lines():
    """A warning refuses the program only where a function is not declared: C then takes its result for an int. The name of the source is another one
    in each run, so the model does not see it, and the same fault is the same finding."""
    worse = ["SEVERE", "SEVERE ERROR", "UNRECOVERABLE", "UNRECOVERABLE ERROR"]  # the books have no example of one, and name them so
    said = [f" INFORMATIONAL CCN3419 {OWN}:7     Converting a value.", f" WARNING CCN3196 {OWN}:7     Another warning.",
            f" WARNING CCN3304 {OWN}:12    No function prototype given for \"sum_up\".", f" ERROR CCN3045 {OWN}:12    Undeclared identifier totl.",
            *(f" {word} CCN3277 //'CEE.SCEEH.H(STDIO)':7     Syntax error: possible missing ';' or ','?" for word in worse),
            " CCN0049(E) The option \"EXTC98\" is not supported.", f" CCN0793(I) Compilation failed for file {OWN}. Object file not created."]
    assert C.refused(left(CCNMSG=said)) == C.refused_part(left(CCNMSG=said)) == [
        f"Line 12: {SOURCE[11].strip()}", "  WARNING CCN3304 //'SRC':12 No function prototype given for \"sum_up\".",
        "  ERROR CCN3045 //'SRC':12 Undeclared identifier totl.",
        *(f"{word} CCN3277 //'CEE.SCEEH.H(STDIO)':7 Syntax error: possible missing ';' or ','?" for word in worse),
        "CCN0049(E) The option \"EXTC98\" is not supported."]


def test_a_program_is_not_refused_for_a_comment_that_looks_like_jcl_or_for_what_stands_behind_column_72():
    assert C.fault(SOURCE) is None
    assert C.fault(SOURCE[:-1]) == "The program was not run. Line 10: the `{` opened here is not closed."


def test_what_the_binder_said_is_told_under_the_long_name_as_it_is_written():
    bound = [" IEW2456E 9207 SYMBOL sum_up UNRESOLVED.  MEMBER COULD NOT BE INCLUDED FROM THE DESIGNATED CALL LIBRARY.",
             " IEW2456E 9207 SYMBOL ADD@TAX UNRESOLVED.  MEMBER COULD NOT BE INCLUDED FROM THE DESIGNATED CALL LIBRARY."]
    assert C.refused(left(BOUND=bound))[::2] == [f"Line 12: {SOURCE[11].strip()}", "Line 3: double add_tax(double amount);"]


FAILED = "CEE3204S The system detected a protection exception (System Completion Code=0C4)."


@pytest.mark.parametrize("place, told", [
    ("From entry point main at statement 12 at compile unit offset +0000001A at entry offset +0000001A at address 1B6003D2.", 12),
    (f"From compile unit {OWN} at entry point ** NoName ** at statement 12 at compile unit offset +0000001A at address 1B6003D2.", 12),
    ("From compile unit at entry point print_all at statement 7 at compile unit offset +0000001A at address 1B6003D2.", 7),
    ("From compile unit at entry point strlen at compile unit offset +0000001A at entry offset +0000001A at address 1B6003D2.", "strlen"),
    ("From compile unit //'OTHER.C(ADD)' at entry point add at statement 12 at compile unit offset +0000001A at address 1B6003D2.", "//'OTHER.C(ADD)'"),
], ids=["a function", "the source", "a source without a name", "the library", "another source"])
def test_an_error_at_run_time_is_told_under_the_line_of_its_function(place, told):
    said = C.ended(left(CEEMSG=[f"1{FAILED}", f"          {place}"]), None)
    assert said == ([f"Line {told}: {SOURCE[told - 1].strip()}", f"  {FAILED}"] if type(told) is int else [
        f"{FAILED} That was in {told}, which is not in this source."])


def test_the_argument_of_a_test_is_all_that_the_program_gets_of_its_parm():
    """What stands before the first slash is for Language Environment."""
    assert [C.call(C.start(SOURCE), argument) for argument in ("A B", "A/B C")] == [("PROGRAM", "A B"), ("PROGRAM", "/A/B C")]


SUM, WILD = "int main(void) { return sum_up(); }", "int main(void) { return *(int *)0; }"
PROGRAMS[SUM] = PROGRAMS["SUM"]


@program(WILD)
def _(step):
    step.said("BEFORE THE ERROR")
    step.messages = [f"1{FAILED}", "          From entry point main at statement 2 at compile unit offset +0000001A at address 1B6003D2."]
    return "S0C4"


@pytest.mark.parametrize("route", ["data_sets", "spool"])
def test_a_program_that_was_refused_and_one_that_ended_abnormally_are_told_why_until_one_passes(tmp_path, zos, route):  # noqa: F811
    """What the compiler listed of each version is kept, and goes with the task."""
    lines, world = ("REFUSED", WILD, SUM), World(tmp_path / "w", zos, route, language="c")
    done, _ = world.play(*(f"```c\n/* C */\n{line}\n```" for line in lines))
    assert (done.end, done.best, done.jobs) == (End.PASSES, 3, 4) and once(zos) and set(zos.data) == {OTHERS}
    code = ", code S0C4" if route == "spool" else ""  # there it stands in the job's log
    assert [version.finding.split("\n") for version in done.versions] == [
        ["Test A: the system refused the program, so it did not run to its end.", "The system said:", "  Line 2: REFUSED",
         "    ERROR CCN3275 //'SRC':2 Unexpected text 'REFUSED' encountered."],
        [f"Test A: the program ended abnormally{code}.", "What is known of its end, and what it wrote with printf:", f"  Line 2: {WILD}",
         f"    {FAILED}", "  BEFORE THE ERROR"], [""]]
    assert [world.store.listing(done.id, n) for n in (1, 2, 3)] == [("  1 | /* C */", f"  2 | {line}") for line in lines]
    assert world.store.delete("ana", done.agreement.code) is Delete.DONE and world.store.listing(done.id, 3) is None


@pytest.mark.parametrize("cut", [True, False], ids=["too long", "not given"])
def test_a_listing_that_is_not_read_as_a_whole_keeps_no_program_from_passing(tmp_path, zos, monkeypatch, cut):  # noqa: F811
    all_of = RunSession.all_of

    def but_the_listing(at, run, kind):
        if kind == "LISTING" and not cut:
            raise UpstreamError("550")
        return (["1THE BEGINNING"], False) if kind == "LISTING" else all_of(at, run, kind)
    monkeypatch.setattr(RunSession, "all_of", but_the_listing)
    world = World(tmp_path / "w", zos, language="c")
    done, _ = world.play(f"```c\n/* C */\n{SUM}\n```")
    assert done.end is End.PASSES and set(zos.data) == {OTHERS}
    assert world.store.listing(done.id, 1) == (("1THE BEGINNING", "(The rest is longer than the 2 MB that this service reads.)") if cut else None)
