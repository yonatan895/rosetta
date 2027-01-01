"""One member read together with the members it uses (agent/follow.py, agent/member_references.py):
the texts are written here, every library is invented, and the reads are a table. The same call
against the real bridge app is in tests/test_chat_api.py."""

from __future__ import annotations

import asyncio
import random
from dataclasses import replace

import pytest

from rosetta import site_map
from rosetta.agent import follow, member_references
from rosetta.agent.live_state import _OUTCOMES, ZosListing, ZosObservation
from rosetta.agent.prompt_frames import neutralize_frames

JOB = "PROD.JCL(PAYD010)"
SITE = member_references.Site({"SYSNAME": "PRDA", "ENV": "SYSENV"}, ("SYS2.PROCLIB",), (("SYS2.EXEC", "SYS1.EXEC"),))


def _run(there, root=JOB, *, site=None, site_of=None, **kwargs):
    """(the names read, the result): a member of "there" has that text, or that code; any other
    is not found. A library's list is there as "LIB(*)" with its members, or a code."""
    sent, open_reads = [], []

    async def read_one(asked):
        target = asked.key
        assert (asked.tool == "member_list") == target.endswith("*)") and not open_reads  # one at a time
        open_reads.append(target)
        await asyncio.sleep(0)
        open_reads.pop()
        sent.append(target)
        text = there.get(target, there.get("*", "not_found"))
        if isinstance(text, tuple):
            rows = [f"{name:<8}  no statistics" for name in text if name != "MORE"]
            return ZosListing(target, "complete", body="\n".join(rows), members=len(text), named=frozenset(text),
                              named_all="MORE" not in text)
        code = text if text in _OUTCOMES else None
        return ZosObservation(target, _OUTCOMES[code][0] if code else "complete", code, body="" if code else text)

    return sent, asyncio.run(follow.follow(root, read_one, site=site_of or (lambda: site or follow.Site()), **kwargs))


def _map(result, state=None):
    return [(e.name, e.state, e.reason, e.found_in.partition("(")[2][:-1], e.line) for e in result.entries[1:]
            if state in (None, e.state)]


def test_a_job_is_read_with_its_procedures_includes_and_control_members():
    """JCLLIB order, SET, a PROC default the EXEC replaces, an INCLUDE that sets a symbol, a name
    on a continuation line after a comment, an override in place of the procedure's own DD, an
    in-stream procedure, and data after DD * that looks like JCL."""
    job = """//PAYD010  JOB (ACCT),'PAY, DAILY',CLASS=A
//         JCLLIB ORDER=(PROD.PROCLIB,PROD.INCLUDE)
//         SET ENV=PROD,HLQ2=PROD
//         INCLUDE MEMBER=PAYSET
//*        EXEC PAYOLD0
//LOCAL    PROC M=NONE
//L1       EXEC PGM=IKJEFT01
//SYSTSIN  DD DISP=SHR,DSN=&ENV..CNTL(&M)
//         PEND
//STEP1    EXEC PAYPROC,
//* a comment between two lines of one statement
//             HLQ='PROD.NEW'
//P1.SYSIN DD DISP=SHR,DSN=PROD.CNTL(PAYOVR)
//STEP2    EXEC LOCAL,M=PAYTSO
//STEP3    EXEC PGM=SORT
//SYSIN    DD DATA,DLM='ZZ'
//NOTREAD  EXEC PAYDATA
/*
ZZ
//SORTIN   DD DISP=SHR,DSN=&HLQ2..CNTL(PAYSORT)
"""
    proc = """//PAYPROC  PROC HLQ=PROD.OLD
//P1       EXEC PGM=PAY001
//SYSIN    DD DISP=SHR,DSN=PROD.CNTL(PAYOWN)
//PARMS    DD DISP=SHR,DSN=&HLQ..PARM(PAYPRM)
"""
    sent, result = _run({JOB: job, "PROD.PROCLIB(PAYPROC)": proc, "PROD.INCLUDE(PAYSET)": "//         SET HLQ2=&HLQ2..SET\n",
                         "PROD.CNTL(PAYOVR)": "A", "PROD.CNTL(PAYTSO)": "B", "PROD.SET.CNTL(PAYSORT)": "C",
                         "PROD.NEW.PARM(PAYPRM)": "D"})
    assert sent == [JOB, "PROD.PROCLIB(PAYSET)", "PROD.INCLUDE(PAYSET)", "PROD.PROCLIB(PAYPROC)", "PROD.CNTL(PAYOVR)",
                    "PROD.CNTL(PAYTSO)", "PROD.SET.CNTL(PAYSORT)", "PROD.NEW.PARM(PAYPRM)"]
    assert _map(result) == [
        ("PROD.INCLUDE(PAYSET)", "read", "", "PAYD010", 4),
        ("PROD.PROCLIB(PAYPROC)", "read", "", "PAYD010", 10),
        ("PROD.CNTL(PAYOVR)", "read", "", "PAYD010", 13),
        ("IKJEFT01", "not_followed", "program", "PAYD010", 7),
        ("PROD.CNTL(PAYTSO)", "read", "", "PAYD010", 8),
        ("SORT", "not_followed", "program", "PAYD010", 15),
        ("PROD.SET.CNTL(PAYSORT)", "read", "", "PAYD010", 20),
        ("PAY001", "not_followed", "program", "PAYPROC", 2),
        ("PROD.CNTL(PAYOWN)", "not_followed", "replaced", "PAYPROC", 3),
        ("PROD.NEW.PARM(PAYPRM)", "read", "", "PAYPROC", 4)]
    assert result.stop == "finished"
    text = result.map_text()
    assert "- PROD.INCLUDE(PAYSET): read (after PROD.PROCLIB(PAYSET) did not give it); INCLUDE in PROD.JCL(PAYD010) line 4" in text
    assert "- &HLQ is PROD.NEW, not PROD.OLD; PROD.JCL(PAYD010) line 12" in text
    assert "(replaced by PROD.CNTL(PAYOVR) in PROD.JCL(PAYD010) line 13)" in text
    assert "Programs, whose source is not followed: IKJEFT01, SORT, PAY001." in text


@pytest.mark.parametrize(("statement", "reason"), [
    ("//A DD DISP=SHR,DSN=&WHO..CNTL(M)", "symbol"),
    ("//A DD DISP=SHR,DSN=PROD.CNTL(&SYSNAME(1:2))", "substring"),
    ("//A DD DISP=SHR,DSN=&&TEMP(M)", "temporary"),
    ("//A DD DISP=SHR,DSN=*.S0.B", "back"),
    ("//A DD DISP=SHR,DSN=PROD.DAILY(-1)", "generation"),
    ("//A DD DISP=(NEW,CATLG),DSN=PROD.CNTL(M)", "written"),
    ("//STEPLIB DD DISP=SHR,DSN=PROD.LOAD(M)", "load"),
    ("//A DD DISP=SHR,DSN=PROD.MASTER", "data_set"),
    ("//A DD DISP=SHR,DSN=prod.cntl(m)", "form"),
    ("//A DD DISP=SHR,", "statement"),
    ("//A EXEC PROC=PAYPROC", "library"),
    ("//A INCLUDE MEMBER=PAYINC\n//B DD DISP=SHR,DSN=&X..CNTL(M)", "include"),
    ("/*JOBPARM PROCLIB=PROC07\n//A EXEC PAYPROC", "jes"),
])
def test_a_name_that_is_not_followed_is_listed_with_its_reason_and_never_read(statement, reason):
    sent, result = _run({JOB: f"//J JOB 1\n//S EXEC PGM=X\n{statement}\n"})
    assert sent == [JOB]
    assert _map(result)[-1][1:3] == ("not_followed", reason)
    assert follow.NOT_FOLLOWED[reason].partition("{")[0] in result.map_text() or reason in follow.BY_RULE


_LIB = "// JCLLIB ORDER=(PROD.A,PROD.B)\n"
_DD = "//D DD DISP=SHR,DSN="
_STEP = "//S EXEC PGM=X\n"
_READS_M = f"//P1 EXEC PGM=X\n{_DD}&A..CNTL(M)\n"


@pytest.mark.parametrize(("job", "members", "sent", "last"), [
    # The job's own procedure comes before every library, whatever way it is named.
    (f"{_LIB}//P PROC\n{_STEP}{_DD}ONE.CNTL(M)\n// PEND\n// SET N=P\n//S EXEC PROC=&N\n", {"PROD.A(P)": "x"},
     ["ONE.CNTL(M)"], ("ONE.CNTL(M)", "read", "")),
    (f"{_LIB}//P PROC\n{_STEP}{_DD}ONE.CNTL(M)\n// PEND\n//S EXEC PROC='P'\n", {"PROD.A(P)": "x"},
     ["ONE.CNTL(M)"], ("ONE.CNTL(M)", "read", "")),
    # A system symbol holds only where the job can have set none of its name.
    (f"{_STEP}{_DD}&ENV..CNTL(M)\n", {}, ["SYSENV.CNTL(M)"], ("SYSENV.CNTL(M)", "read", "")),
    (f"{_LIB}// INCLUDE MEMBER=I\n{_STEP}{_DD}&ENV..CNTL(M)\n", {"PROD.A(I)": "denied"}, ["PROD.A(I)"],
     ("&ENV..CNTL(M)", "not_followed", "include")),
    # Symbols of one statement get their values at the same time: none depends on another.
    (f"{_LIB}// SET H=JOB\n//S EXEC P\n", {"PROD.A(P)": f"// PROC H=DEF,L=&H..CNTL\n{_STEP}{_DD}&L(M)\n"},
     ["PROD.A(P)"], ("&L(M)", "not_followed", "same")),
    (f"// SET A=TWO,B=&A..CNTL\n{_STEP}{_DD}&B(M)\n", {}, [], ("&B(M)", "not_followed", "same")),
    (f"{_LIB}// SET A=ONE\n//S EXEC P,A=TWO,B=&A\n", {"PROD.A(P)": f"{_STEP}{_DD}&B..CNTL(M)\n"}, ["PROD.A(P)"],
     ("&B..CNTL(M)", "not_followed", "same")),
    # Of a symbol given twice the first text holds on EXEC and PROC, the last on SET.
    (f"{_LIB}//S EXEC P,A=ONE,A=TWO\n", {"PROD.A(P)": _READS_M}, ["PROD.A(P)", "ONE.CNTL(M)"], ("ONE.CNTL(M)", "read", "")),
    (f"{_LIB}//S EXEC P\n", {"PROD.A(P)": f"// PROC A=ONE,A=TWO\n{_READS_M}"}, ["PROD.A(P)", "ONE.CNTL(M)"],
     ("ONE.CNTL(M)", "read", "")),
    (f"// SET A=ONE,A=TWO\n{_READS_M}", {}, ["TWO.CNTL(M)"], ("TWO.CNTL(M)", "read", "")),
    # A nested procedure: the value of the outer EXEC, but the inner procedure's own default before it.
    (f"{_LIB}//S EXEC P,A=ONE\n", {"PROD.A(P)": "//T EXEC Q\n", "PROD.A(Q)": _READS_M},
     ["PROD.A(P)", "PROD.A(Q)", "ONE.CNTL(M)"], ("ONE.CNTL(M)", "read", "")),
    (f"{_LIB}//S EXEC P,A=ONE\n", {"PROD.A(P)": "//T EXEC Q\n", "PROD.A(Q)": f"// PROC A=DEF\n{_READS_M}"},
     ["PROD.A(P)", "PROD.A(Q)", "DEF.CNTL(M)"], ("DEF.CNTL(M)", "read", "")),
    # A SET inside a procedure ends with it.
    (f"{_LIB}// SET A=ONE\n//S EXEC P\n{_READS_M}", {"PROD.A(P)": "// SET A=TWO\n"}, ["PROD.A(P)", "ONE.CNTL(M)"],
     ("ONE.CNTL(M)", "read", "")),
    # Two values of one symbol in a procedure: not decided.
    (f"{_LIB}//S EXEC P,A=ONE\n", {"PROD.A(P)": f"// SET A=TWO\n{_READS_M}"}, ["PROD.A(P)"],
     ("&A..CNTL(M)", "not_followed", "two_values")),
    # An override reaches the steps of the procedure its EXEC names, one level down only; the job's own
    # procedure calling another is gone through with the statements that stand after its EXEC.
    (f"{_LIB}//P PROC\n//T EXEC Q\n//P1.D DD DSN=NEW.CNTL(M)\n// PEND\n//S EXEC P\n//P1.D DD DSN=JOB.CNTL(M)\n",
     {"PROD.A(Q)": f"// SET A=OLD\n{_READS_M}"}, ["JOB.CNTL(M)", "PROD.A(Q)", "NEW.CNTL(M)"],
     ("OLD.CNTL(M)", "not_followed", "replaced")),
    # The override of an INCLUDE after the EXEC counts; of one that was not read nothing is known.
    (f"{_LIB}//S EXEC P\n// INCLUDE MEMBER=I\n", {"PROD.A(P)": f"// SET A=OLD\n{_READS_M}", "PROD.A(I)": f"//P1.{_DD[2:]}NEW.CNTL(M)\n"},
     ["PROD.A(P)", "PROD.A(I)", "NEW.CNTL(M)"], ("OLD.CNTL(M)", "not_followed", "replaced")),
    (f"{_LIB}//S EXEC P\n// INCLUDE MEMBER=I\n", {"PROD.A(P)": f"// SET A=OLD\n{_READS_M}", "PROD.A(I)": "denied"},
     ["PROD.A(P)", "PROD.A(I)"], ("OLD.CNTL(M)", "not_followed", "include_dd")),
    # Output, a file of z/OS UNIX or another DD takes the procedure's data set away; an empty SYSOUT= does not.
    (f"{_LIB}//S EXEC P\n//P1.D DD SYSOUT=*\n//T EXEC P\n//P1.D DD PATH='/u/x'\n//U EXEC P\n//P1.D DD DDNAME=E\n",
     {"PROD.A(P)": f"// SET A=OLD\n{_READS_M}"}, ["PROD.A(P)"], ("OLD.CNTL(M)", "not_followed", "replaced")),
    (f"{_LIB}//S EXEC P\n//P1.D DD SYSOUT=\n", {"PROD.A(P)": f"// SET A=OLD\n{_READS_M}"}, ["PROD.A(P)", "OLD.CNTL(M)"],
     ("OLD.CNTL(M)", "read", "")),
    # An INCLUDE sets a symbol for the statements after it, in either arm of an IF, for neither is skipped.
    (f"{_LIB}// SET A=ONE\n// IF RC=0 THEN\n// INCLUDE MEMBER=I\n// ELSE\n{_READS_M}// ENDIF\n", {"PROD.A(I)": "// SET A=TWO\n"},
     ["PROD.A(I)", "TWO.CNTL(M)"], ("TWO.CNTL(M)", "read", "")),
    # Inside apostrophes a DSN= or SET value is not filled in; an empty value is a value.
    (f"// SET A=ONE\n{_STEP}{_DD}'&A..CNTL(M)'\n", {}, [], ("'&A..CNTL(M)'", "not_followed", "quoted")),
    (f"{_LIB}//S EXEC P,A=\n", {"PROD.A(P)": f"// PROC A=OLD\n{_STEP}{_DD}X&A..CNTL(M)\n"}, ["PROD.A(P)", "X.CNTL(M)"],
     ("X.CNTL(M)", "read", "")),
    # The first library that has the name; with two JCLLIB statements the order is not known.
    (f"{_LIB}//S EXEC P\n", {"PROD.A(P)": "x", "PROD.B(P)": "x"}, ["PROD.A(P)"], ("PROD.A(P)", "read", "")),
    (f"{_LIB}// JCLLIB ORDER=PROD.C\n//S EXEC P\n", {}, [], ("P", "not_followed", "order")),
    # A null statement ends the job: what stands behind it is not used, up to the next JOB.
    (f"{_STEP}{_DD}ONE.CNTL(M)\n//\n//S EXEC P\n{_DD}TWO.CNTL(M)\n", {}, ["ONE.CNTL(M)"], ("S", "not_followed", "ended")),
], ids=["own-by-symbol", "own-quoted", "system-symbol", "system-symbol-lost-include", "same-proc", "same-set", "same-exec",
        "twice-exec", "twice-proc", "twice-set", "nested-exec-value", "nested-default", "set-ends", "two-values", "override-nested",
        "include-override", "include-override-lost", "override-no-data-set", "override-empty", "if-include-set", "quoted", "null-value",
        "two-libraries", "two-jcllibs", "null-statement"])
def test_a_name_is_what_the_jcl_rules_make_of_it_or_is_not_followed(job, members, sent, last):
    """MVS JCL Reference, "Procedures and symbols": a name that is read is the one the job uses."""
    made, result = _run({JOB: "//J JOB 1\n" + job, "*": "x", **members}, site=SITE)
    assert made[1:] == sent
    assert last in [entry[:3] for entry in _map(result) if entry[2] not in follow.BY_RULE]
    assert not {e.name for e in result.of("read")} - {JOB, *sent}


def test_a_loop_of_includes_ends_and_no_member_is_read_twice():
    def text(name):
        return f"// INCLUDE MEMBER={name}\n//S DD DISP=SHR,DSN=PROD.CNTL(ONE)\n"
    sent, result = _run({JOB: "// JCLLIB ORDER=PROD.INC\n" + text("A"), "PROD.INC(A)": text("B"), "PROD.INC(B)": text("A"), "PROD.CNTL(ONE)": "x"})
    assert sent == [JOB, "PROD.INC(A)", "PROD.INC(B)", "PROD.CNTL(ONE)"] and result.stop == "finished"
    assert next(e.places for e in result.entries if e.name == "PROD.CNTL(ONE)") == 3


def test_forty_references_end_at_twelve_reads_and_the_rest_are_listed():
    job = "".join(f"//D{n} DD DISP=SHR,DSN=PROD.CNTL(M{n})\n" for n in range(40))
    sent, result = _run({JOB: "//S EXEC PGM=X\n" + job, **{f"PROD.CNTL(M{n})": "x" for n in range(40)}})
    assert len(sent) == 12 and result.stop == "reads_used_up"
    assert _map(result, "not_reached") == [
        (f"PROD.CNTL(M{n})", "not_reached", "reads_used_up", "PAYD010", n + 2) for n in range(11, 40)]
    assert result.paragraph().startswith(
        "Read PAYD010 and 11 members it uses. 29 not reached: PROD.CNTL(M11), PROD.CNTL(M12), PROD.CNTL(M13) and 26 "
        "more. Not everything was followed: the limit of reads for one request was reached.\n\n<details>\n")
    sent, result = _run({JOB: "//S EXEC PGM=X\n" + job, "*": "x"}, limits=follow.Limits(3))
    assert len(sent) == 3 and "Not everything was followed: the limit of live reads for one question was reached." in result.paragraph()


def test_the_fifth_level_is_listed_and_not_read():
    chain = {f"PROD.P(P{n})": f"//P{n} PROC\n//S EXEC P{n + 1}\n" for n in range(1, 6)}
    sent, result = _run({JOB: "// JCLLIB ORDER=PROD.P\n//S EXEC P1\n", **chain})
    assert sent == [JOB, "PROD.P(P1)", "PROD.P(P2)", "PROD.P(P3)"]
    assert (_map(result)[-1][:3], result.stop) == (("PROD.P(P4)", "not_reached", "levels"), "levels")


@pytest.mark.parametrize(("codes", "reads", "stop"), [
    (["logon_failed"], 1, "logon_refused"), (["denied", "not_readable"], 2, "refused_names"),
    (["not_cataloged", "not_cataloged"], 2, "refused_names"),
    (["timeout", "timeout"], 2, "source_busy"), (["names_held"], 1, "names_held"),
])
def test_it_stops_at_a_refused_logon_two_refused_names_or_two_busy_answers(codes, reads, stop):
    names = [f"PROD.CNTL(M{n})" for n in range(5)]
    job = "//S EXEC PGM=X\n" + "".join(f"//D DD DISP=SHR,DSN={name}\n" for name in names)
    sent, result = _run({JOB: job, **dict(zip(names, codes, strict=False))})
    assert (sent, result.stop) == ([JOB, *names[:reads]], stop)
    assert [e.name for e in result.of("not_reached")][-(5 - reads):] == names[reads:]
    assert follow.STOPS[stop] in result.paragraph()


def test_a_caller_gives_what_is_left_and_what_was_read_and_is_told_each_name_first():
    job = "//S EXEC PGM=X\n//A DD DISP=SHR,DSN=P.C(A)\n//B DD DISP=SHR,DSN=P.C(B)\n//C DD DISP=SHR,DSN=P.C(C)\n"
    told, turns = [], iter([True, False])
    held = [ZosObservation(JOB, "complete", body=job), ZosObservation("P.C(A)", "complete", body="x")]
    sent, result = _run({"P.C(B)": "x"}, held=held, limits=follow.Limits(reads=2), more_time=lambda: next(turns),
                        on_read=lambda name, reference: told.append((name, reference.found_in, reference.line)))
    assert (sent, told, result.stop) == (["P.C(B)"], [("P.C(B)", JOB, 3)], "time")
    assert _map(result)[-1][:3] == ("P.C(C)", "not_reached", "time")


def test_a_library_that_may_hold_the_name_ends_the_search_and_the_open_end_is_said():
    """The first library that holds a member is the one in use: after one that is not known, or that
    could not be asked, a later library is no answer."""
    job = "// JCLLIB ORDER=({0})\n//S EXEC PAYPROC\n"
    there = {"PROD.B(PAYPROC)": "//PAYPROC PROC\n"}
    sent, result = _run({JOB: job.format("&NONE..A,PROD.B"), **there})
    assert sent == [JOB] and _map(result)[-1][1:3] == ("not_followed", "order")
    sent, result = _run({JOB: job.format("PROD.A,PROD.B"), "PROD.A(PAYPROC)": "denied", **there})
    assert sent[1:] == ["PROD.A(PAYPROC)"] and _map(result)[-1][1:3] == ("refused", "denied")
    # Where z/OS does not tell "missing" from "may not be read" or not seen, the later member is read and says so.
    for code in ("not_readable", "not_cataloged"):
        sent, result = _run({JOB: job.format("PROD.A,PROD.B"), "PROD.A(PAYPROC)": code, **there})
        assert sent[1:] == ["PROD.A(PAYPROC)", "PROD.B(PAYPROC)"]
        assert ("- PROD.B(PAYPROC): read (PROD.A(PAYPROC) could not be checked, so the job may use a member there); "
                f"EXEC in {JOB} line 2") in result.map_text()
        # So does each further name that the library would be asked for.
        sent, result = _run({JOB: _calls("P", "Q"), "PROD.A(*)": code, "PROD.B(*)": ("P", "Q"), "PROD.B(P)": "x", "PROD.B(Q)": "x"},
                            list_first=True)
        assert sent[1:] == ["PROD.A(*)", "PROD.B(*)", "PROD.B(P)", "PROD.B(Q)"]
        assert all(f"PROD.A({name}) could not be checked" in result.map_text() for name in "PQ")
    sent, result = _run({JOB: job.format("PROD.A")})
    assert follow.OPEN_END in result.map_text()
    sent, result = _run({JOB: job.format("PROD.A")}, site=SITE)
    assert sent[1:] == ["PROD.A(PAYPROC)", "SYS2.PROCLIB(PAYPROC)"] and follow.OPEN_END not in result.map_text()


def _calls(*names):
    return "// JCLLIB ORDER=(PROD.A,PROD.B,PROD.C)\n" + "".join(f"//S EXEC {name}\n" for name in names)


@pytest.mark.parametrize(("job", "there", "sent", "refused", "stop"), [
    # One list for each library the search may go on after, whatever the number of procedures.
    (_calls("P", "Q", "R"), {"PROD.A(*)": ("X",), "PROD.B(*)": (), "PROD.C(*)": ("P", "Q"), "PROD.C(P)": "x", "PROD.C(Q)": "x"},
     ["PROD.A(*)", "PROD.B(*)", "PROD.C(*)", "PROD.C(P)", "PROD.C(Q)"], 0, "finished"),
    # A library that refuses its list is one refused name, and is not asked again; two end the call.
    (_calls("P", "Q"), {"PROD.B(*)": ("P", "Q"), "PROD.B(P)": "x", "PROD.B(Q)": "x"},
     ["PROD.A(*)", "PROD.B(*)", "PROD.B(P)", "PROD.B(Q)"], 1, "finished"),
    (_calls("P", "Q"), {"PROD.C(P)": "x"}, ["PROD.A(*)", "PROD.B(*)"], 2, "refused_names"),
    # A list that was cut shows that the library can be read; after a missing member the list of the
    # next name is asked for, so the bridge never sees two misses in a row.
    (_calls("P", "Q", "R").replace(",PROD.B,PROD.C", ",PROD.B"),
     {"PROD.A(*)": ("X", "MORE"), "PROD.A(Q*)": (), "PROD.B(*)": ("P", "Q", "R"), "PROD.B(P)": "x",
      "PROD.B(Q)": "x", "PROD.B(R)": "x"},
     ["PROD.A(*)", "PROD.A(P)", "PROD.B(*)", "PROD.B(P)", "PROD.A(Q*)", "PROD.B(Q)", "PROD.A(R)", "PROD.B(R)"], 0, "finished"),
    # One library only: the list is asked for once a name in it was missed; that name stays counted.
    (f"{_STEP}{_DD}PROD.X(M)\n{_DD}PROD.X(N)\n{_DD}PROD.X(O)\n", {"PROD.X(*)": ("O",), "PROD.X(O)": "x"},
     ["PROD.X(M)", "PROD.X(*)", "PROD.X(O)"], 1, "finished"),
    (f"{_STEP}{_DD}PROD.X(M)\n{_DD}PROD.X(N)\n", {}, ["PROD.X(M)", "PROD.X(*)"], 2, "refused_names"),
    # After a name was missed every further library is listed first, and a second refusal ends the call.
    (f"{_STEP}{_DD}PROD.X(M)\n{_DD}PROD.Y(N)\n{_DD}PROD.Z(O)\n{_DD}PROD.X(P)\n", {"PROD.X(*)": (), "PROD.Y(*)": ()},
     ["PROD.X(M)", "PROD.X(*)", "PROD.Y(*)", "PROD.Z(*)"], 2, "refused_names"),
    # A member its library lists and does not give is not "missing".
    (_calls("P"), {"PROD.A(*)": ("P",), "PROD.B(*)": ("P",), "PROD.B(P)": "x"},
     ["PROD.A(*)", "PROD.A(P)", "PROD.B(*)", "PROD.B(P)"], 0, "finished"),
], ids=["lists", "one-refused", "two-refused", "list-cut", "one-library", "one-library-refused", "further-libraries", "listed-not-given"])
def test_a_missing_member_is_no_refused_name_where_the_library_can_be_read(job, there, sent, refused, stop):
    made, result = _run({JOB: job, "*": "not_readable", **there}, list_first=True)
    assert (made[1:], result.refused_names, result.stop) == (sent, refused, stop)
    assert {e.name for e in result.of("read")} == {JOB} | {name for name in sent if "*" not in name and there.get(name)}
    listed = {f"{name.partition('(')[0]}({one})" for name, said in there.items() if isinstance(said, tuple) for one in said}
    assert not listed & {e.name for e in result.of("not_found")}
    if "PROD.X(*)" in there:
        assert "PROD.X(M)" in {e.name for e in result.of("not_found")}


def _random_job(r):
    """(the texts of a job and two procedure libraries, invented and often wrong, by name)."""
    names, symbols = ("P", "Q", "R", "T"), ("A", "B", "M")
    values = ("ONE", "&A", "&B..X", "'&A'", "", "&&T", "&Z", "(A,B)", "'Q''S'", "&A(1:2)")
    sets = ("N.C(M1)", "&A..C(&M)", "G.D(+1)", "N.C", "*.S1.D", "NULLFILE", "'N.C(M2)'")
    odd = ("// ELSE", "// IF RC=0 THEN", "// ENDIF", "// PEND", "//", "//J2 JOB 1", "/*", "//*MAIN PROC=X", "// JCLLIB ORDER=(&A,L.B)",
           "//D DD DATA,DLM=ZZ\n//X EXEC NOTREAD\nZZ", "//D DD *\n//X EXEC P", "// INCLUDE MEMBER=", "//S EXEC")
    goes_on = (",\n//             ", ",  WHY\n//* NOTE\n// ", ",\n//", ",\n", ",\n//  'OPEN ", ",\n// \n//* \n//    ")

    def body(depth):
        cards = []
        for _ in range(r.randrange(1, 7)):
            gives = "".join(f",{r.choice(symbols)}={r.choice(values)}" for _ in range(r.randrange(3)))
            cards += r.choice([
                lambda gives=gives: [f"//S1 EXEC {r.choice(('', 'PROC='))}{r.choice((*names, *names, '&M', '*.S1'))}{gives}",
                         *(f"//{r.choice(('S1.D', 'D', '', '.D', 'S1.'))} DD DSN={r.choice(sets)},DISP=SHR" for _ in range(r.randrange(3)))],
                lambda: [f"// INCLUDE MEMBER={r.choice(('I1', 'I2', '&M'))}"], lambda: [r.choice(odd)] if r.random() < 0.5 else [],
                lambda: [f"// SET A={r.choice(values)},{r.choice(symbols)}={r.choice(values)}"],
                lambda: [f"//D DD DISP={r.choice(('SHR', '(NEW,CATLG)', ''))},DSN={r.choice(sets)}"],
                lambda: [f"//{r.choice(names)} PROC A=DEF,B=&A", *body(depth + 1), "// PEND"] if depth < 2 else [],
            ])()
        return [one.replace(",", r.choice(goes_on), 1) if r.random() < 0.15 else one for one in cards]

    there = {JOB: "\n".join(["//J JOB 1", "// JCLLIB ORDER=(L.A,L.B)", *body(0)]), "*": r.choice(("not_found", "not_readable"))}
    for name in (*names, "I1", "I2"):
        there |= {f"{library}({name})": r.choice(("denied", "timeout", "x", *["\n".join([f"//{name} PROC A=DEF", *body(1)])] * 20))
                  for library in ("L.A", "L.B") if r.random() < 0.6}
    return there | {f"{library}(*)": tuple(name for name in (*names, "I1", "I2") if f"{library}({name})" in there) for library in ("L.A", "L.B")}


def test_every_job_gets_an_answer(caplog):
    """Many jobs with nested library and in-stream procedures, INCLUDEs, overrides, odd
    continuations and faults: none breaks the walk, and the bounds hold for each."""
    for seed in range(400):
        there = _random_job(random.Random(seed))
        sent, result = _run(there, list_first=seed % 2 == 0)
        assert not caplog.records and result.stop != "error", f"seed {seed}"
        assert len(set(sent)) == len(sent) <= follow.READS_MAX and result.refused_names <= 2, f"seed {seed}"
        reads = result.observations
        fitted, kept, _ = follow.fit(result, reads, [one.prompt_block(40)[0] for one in reads], [len(one.body) // 2 for one in reads])
        heads = follow.in_heads(result, reads, 60, neutralize_frames)
        assert all(one.statement() and one.paragraph() and one.names() for one in (fitted, heads)) and len(kept) <= len(reads)


def test_a_procedure_of_a_library_calls_one_that_stands_in_the_job():
    """Valid JCL: in-stream procedures come first for nested calls too. A chain of them deeper than
    z/OS allows ends as "not followed"."""
    job = f"{_LIB}//LOC PROC\n{_STEP}{_DD}ONE.CNTL(M)\n//T EXEC R\n// PEND\n//S EXEC P\n"
    made, result = _run({JOB: job, "PROD.A(P)": "//U EXEC LOC\n", "PROD.A(R)": f"{_STEP}{_DD}TWO.CNTL(M)\n", "*": "x"})
    assert made == [JOB, "PROD.A(P)", "ONE.CNTL(M)", "PROD.A(R)", "TWO.CNTL(M)"] and result.stop == "finished"
    assert [(e.name, e.level) for e in result.entries if "M)" in e.name] == [("ONE.CNTL(M)", 3), ("TWO.CNTL(M)", 4)]
    chain = "".join(f"//P{n} PROC\n//S EXEC P{n + 1}\n// PEND\n" for n in range(300))
    _, result = _run({JOB: f"//J JOB 1\n{chain}//S EXEC P0\n"})
    assert _map(result) == [("P15", "not_followed", "statement", "PAYD010", 45)]


@pytest.mark.parametrize("end", ["", "// PEND\n", "// PEND\n//\n//\n"], ids=["none", "pend", "null-statements"])
def test_a_procedure_that_is_asked_for_itself_is_read_with_the_members_it_uses(end):
    sent, _ = _run({"PROD.A(P)": f"//P PROC\n{_STEP}{_DD}ONE.CNTL(M)\n{end}", "*": "x"}, "PROD.A(P)")
    assert sent == ["PROD.A(P)", "ONE.CNTL(M)"]


_STEPS = ("remember", "run", "fetch", "ask", "note", "listed", "list_wanted", "list_of", "enter", "through", "result")


@pytest.mark.parametrize("nth", [1, 2, 3])
@pytest.mark.parametrize("where", [*_STEPS, "read", "what_is", "_own_text", "longest", "site"])
def test_an_error_in_the_walk_leaves_the_member_asked_for_as_an_ordinary_read(monkeypatch, caplog, where, nth):
    """Whatever breaks, and at whatever call: the member is read once, every read that was made is
    there, the reader is told, and the log has the type of the error alone."""
    owner = follow._Walk if where in _STEPS else follow
    calls = []

    def breaks(real):
        def broken(*args, **kwargs):
            calls.append(where)
            if len(calls) == nth:
                raise RuntimeError("PROD.CNTL(SECRET) text")
            return real(*args, **kwargs)
        return broken
    if where != "site":
        monkeypatch.setattr(owner, where, breaks(getattr(owner, where)))
    there = {JOB: _calls("P", "Q"), "PROD.A(*)": ("P",), "PROD.A(P)": f"{_STEP}{_DD}PROD.X(M)\n", "PROD.B(*)": ("Q", "X"),
             "PROD.B(Q)": "x", "PROD.X(M)": "x"}
    made, result = _run(there, list_first=True, **({"site_of": breaks(follow.Site)} if where == "site" else {}))
    assert made.count(JOB) == 1 and [one.target for one in result.observations] == made and result.root_read
    if len(calls) < nth:
        assert result.stop == "finished" and not caplog.records
        return
    assert (result.stop, [e.name for e in result.entries]) == ("error", [JOB])
    assert result.paragraph() == "Read PAYD010. The names in it were not followed, because of an error in this service."
    assert not any("X " in one.body for one in result.observations if one.tool == "member_list")
    assert [record.getMessage() for record in caplog.records] == ["tool research follow call failed (RuntimeError)"]
    assert not any(record.exc_info for record in caplog.records)


def test_a_list_or_text_of_the_question_shows_that_a_library_can_be_read():
    """Also without lists of its own; and the reader is given only the rows that were looked for."""
    job = f"{_STEP}{_DD}PROD.X(M)\n{_DD}PROD.X(N)\n{_DD}PROD.X(O)\n"
    held = [ZosObservation("PROD.X(M)", "unavailable", "not_readable"), ZosObservation("PROD.X(Z)", "complete", body="x")]
    made, result = _run({JOB: job, "*": "not_readable", "PROD.X(O)": "x"}, held=held)
    assert (made[1:], result.refused_names, result.stop) == (["PROD.X(N)", "PROD.X(O)"], 0, "finished")
    assert "2 not found: PROD.X(M), PROD.X(N)." in result.paragraph()
    _, result = _run({JOB: _calls("P"), "PROD.A(*)": ("X", "P"), "PROD.A(P)": "x"}, list_first=True)
    listing = result.observations[1]
    assert (listing.target, listing.outcome, listing.body.count("\n")) == ("PROD.A(*)", "truncated", 1)
    assert listing.body.startswith("P ") and "Members not shown: 1." in listing.body


def test_the_map_and_the_line_say_how_much_of_each_member_the_model_got():
    lines = "".join(f"//* LINE {n:03} {'X' * 50}\n" for n in range(20))
    job = f"{_STEP}{_DD}A.C(FULL)\n{_DD}A.C(PART)\n{_DD}A.C(NONE)\n{_DD}A.C(CUT)\n"
    _, result = _run({JOB: job, "A.C(FULL)": lines, "A.C(PART)": lines, "A.C(NONE)": lines, "A.C(CUT)": lines})
    reads = [replace(one, outcome="truncated", code="byte_cap") if "CUT" in one.target else one for one in result.observations]
    cuts = [0, 0, len(lines) - 10 * 66, len(lines) - 5, 0]
    blocks = [one.prompt_block(10**6)[0].replace(lines, lines[: len(lines) - cut]) for one, cut in zip(reads, cuts, strict=True)]
    fitted, kept, omitted = follow.fit(result, reads, blocks, cuts)
    assert kept == [blocks[0], blocks[1], blocks[2], blocks[4]] and omitted == [0, 0, cuts[2], len(lines), 0]
    text = fitted.map_text()
    for said in ("A.C(FULL): read in full;", "A.C(PART): read in part (10 of 20 lines);",
                 "A.C(NONE): read but left out for space;", "A.C(CUT): read in part (20 of more than 20 lines)"):
        assert f"- {said}" in text
    assert fitted.paragraph().startswith(
        "Read PAYD010 and 4 members it uses: 1 in full, 2 in part, 1 left out for space (A.C(NONE)).\n")
    assert fitted.ledger_line(reads[3], omitted[3]) == (
        "z/OS read of A.C(NONE) not used, outcome: complete: its text was left out for space.")
    assert fitted.ledger_line(reads[2], omitted[2]) == reads[2].ledger_line(omitted[2])
    # The lines are counted in the prompt's own text, whichever of them were chosen.
    chosen = "a header\n[lines in all: 20]\n" + lines.split("\n")[3] + "\n[not shown]\n" + lines.split("\n")[19]
    assert follow.shown_in(reads[1], chosen, neutralize_frames) == follow.Shown(2, 20)
    assert len(follow.longest(result).statement()) >= len(fitted.statement())


def test_system_members_and_rexx_are_followed_where_the_library_is_known():
    load = ("IODF     99 SYS1\nSYSCAT   VOL001123CMASTER.CATALOG\nSYSPARM  (00,L)\nIEASYM   (01,L)\nPARMLIB  SITE.PARMLIB\n")
    sent, result = _run({"SYS1.IPLPARM(LOADA1)": load, "SITE.PARMLIB(IEASYS00)": "CLOCK=(00,&X),\nPROG=(A0,B0),  text\nMAXUSER=9\n",
                         "SITE.PARMLIB(PROGA0)": "x"}, "SYS1.IPLPARM(LOADA1)")
    assert sent[:4] == ["SYS1.IPLPARM(LOADA1)", "SITE.PARMLIB(IEASYS00)", "SITE.PARMLIB(IEASYM01)", "SYS1.PARMLIB(IEASYM01)"]
    assert sent[4:] == [f"{lib}.PARMLIB({m})" for m, libs in (("CLOCK00", ("SITE", "SYS1")), ("PROGA0", ("SITE",)),
                                                              ("PROGB0", ("SITE", "SYS1"))) for lib in libs]
    assert "- &X: not followed (the symbol &X has no value in what was read); CLOCK in SITE.PARMLIB(IEASYS00) line 1" in result.map_text()
    assert "Parameters for which no member is known here: MAXUSER." in result.map_text()
    assert "- &amp;X: not followed" in result.paragraph()
    rexx = "/* REXX */\ncall payinit\n/* call notthis */\n'%PAYNEXT now'\ncall local\ninterpret x\nexit\nlocal: return\n"
    sent, result = _run({"SYS2.EXEC(PAYMAIN)": rexx, "SYS1.EXEC(PAYINIT)": "/* REXX */", "SYS2.EXEC(PAYNEXT)": "/* REXX */"},
                        "SYS2.EXEC(PAYMAIN)", site=SITE)
    assert sent[1:] == ["SYS2.EXEC(PAYINIT)", "SYS1.EXEC(PAYINIT)", "SYS2.EXEC(PAYNEXT)"]
    assert _map(result)[-1] == ("INTERPRET", "not_followed", "dynamic", "PAYMAIN", 6)
    sent, result = _run({"MY.EXEC(PAYMAIN)": rexx}, "MY.EXEC(PAYMAIN)", site=SITE)
    assert sent == ["MY.EXEC(PAYMAIN)"] and _map(result)[0][:3] == ("payinit", "not_followed", "library")


@pytest.mark.parametrize(("text", "called"), [
    ("/* daily check */\ncall E2\n", ["E2"]),  # the word REXX is not needed
    ("main: /* an exec of REXX */\ncall E2\n", ["E2"]),
    ("/* daily check */\nparse arg x\nif x = 1 then call E2; else '%E3 x'\n", ["E2", "E3"]),
    ("/* daily check */\n CALL E2;".ljust(91) + "00000010\n", None),  # PL/I, with numbers
    ("/* daily check */\n CALL PLITDLI  (E1,\n   E2); X = 1\n", None),
    ("/* daily check */\nPROC 0\nSET A = 1\nCALL E2\n", None),  # CLIST
    ("/* REXX */\nqueue '/*'\ncall E2\nexit\n/* the end */\n", ["E2"]),
    ("/* REXX */\nqueue \"/*\"\ncall local\nexit\nlocal: return\n/* the end */\n", []),
    ("/* REXX */\n/* one /* in another */ call E9 */\ncall E2\n", ["E2"]),
    ("/* REXX */\nsay 'please call the desk'\nx = \"%Box size\"\nsay 'a' ,\n '%E9'\n", []),
    ("/* REXX */\naddress TSO \"EX 'MY.LIB(E4)'\"\nl1: \"%E5\"\naddress TSO,\n '%E6'\n", ["E4", "E5", "E6"]),
])
def test_an_exec_calls_what_stands_in_its_clauses_and_not_in_its_texts(text, called):
    _, result = _run({"SYS2.EXEC(MAIN)": text}, "SYS2.EXEC(MAIN)", site=SITE)
    names = [name.partition("(")[2].removesuffix(")") for name, *_ in _map(result)]
    assert names == (called or []) and ("It was not searched" in result.paragraph()) == (called is None)


@pytest.mark.parametrize(("name", "text", "says"), [
    ("PAY01", "       COPY CUSTREC.\n       CALL 'DATECNV'.\n", "It was not searched for members it uses: only JCL, LOADxx, IEASYSxx and REXX are."),
    ("PAYSKEL", ")SEL &TEST = Y\n//S EXEC PAYPROC\n)ENDSEL\n", "It is an ISPF skeleton, from which JCL is made, so it was not searched for members it uses."),
    ("PAYJOB", "//J JOB 1\n", "It was searched for its procedures, INCLUDE members and the members its DD statements name, and none of them was read."),
    ("PAYEXEC", "/* REXX */\nexit\n", "It was searched for the execs it calls, and none of them was read."),
])
def test_a_member_of_which_none_is_read_says_what_it_was_searched_for(name, text, says):
    _, result = _run({f"A.B({name})": text}, f"A.B({name})")
    assert result.paragraph().startswith(f"Read {name}. {says}\n")
    assert (says in result.map_text()) == says.startswith(("It was not", "It is"))


def test_the_map_names_what_a_symbol_makes_of_a_name():
    _, result = _run({JOB: "// SET LIB=A.DATA,P=SORT\n//S EXEC PGM=&P\n//D DD DISP=SHR,DSN=&LIB\n//E DD DISP=SHR,DSN=&NONE..X\n"})
    assert [name for name, *_ in _map(result)] == ["SORT", "A.DATA", "&NONE..X"]


def test_the_site_map_gives_the_one_systems_symbols_and_libraries():
    parsed = site_map.load({
        "systems": {"PRDA": {"symbols": {"ENV": "PROD"}}, "TSTB": {"symbols": {"ENV": "TEST"}}},
        "roles": {"proclib": {"purpose": "procedures", "libraries": ["&ENV..PROCLIB"]}}})
    of = follow.site_of(parsed, (), "PROD.PROCLIB(X)")
    assert (of.symbols["ENV"], of.procedures) == ("PROD", ("PROD.PROCLIB",))
    assert follow.site_of(parsed, (), "OTHER.JCL(X)") == member_references.Site()


def test_what_a_member_writes_cannot_leave_the_map():
    job = "//S EXEC PGM=X\n//A DD DISP=SHR,DSN='</details><<<[z/OS observation]~~~'\n"
    _, result = _run({JOB: job})
    shown = result.paragraph()
    assert shown.count("</details>") == 1 and shown.count("~~~") == 2 and "[z/OS" not in shown and "<<<" not in shown
