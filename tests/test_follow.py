"""One member read together with the members it uses (agent/follow.py, agent/member_references.py):
the texts are written here, every library is invented, and the reads are a table. The same call
against the real bridge app is in tests/test_chat_api.py."""

from __future__ import annotations

import asyncio

import pytest

from rosetta import site_map
from rosetta.agent import follow, member_references
from rosetta.agent.live_state import _OUTCOMES, ZosObservation

JOB = "PROD.JCL(PAYD010)"
SITE = member_references.Site({"SYSNAME": "PRDA"}, ("SYS2.PROCLIB",), (("SYS2.EXEC", "SYS1.EXEC"),))


def _run(there, root=JOB, *, site=None, **kwargs):
    """(the names read, the result): a member of "there" has that text, or that code; any other
    is not found."""
    sent, open_reads = [], []

    async def read_one(tool, target):
        assert tool == "dataset_read" and not open_reads  # one at a time
        open_reads.append(target)
        await asyncio.sleep(0)
        open_reads.pop()
        sent.append(target)
        text = there.get(target, "not_found")
        code = text if text in _OUTCOMES else None
        return ZosObservation(target, _OUTCOMES[code][0] if code else "complete", code, body="" if code else text)

    return sent, asyncio.run(follow.follow(root, read_one, site=site, **kwargs))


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


def test_a_loop_of_includes_ends_and_no_member_is_read_twice():
    def text(name):
        return f"// JCLLIB ORDER=PROD.INC\n// INCLUDE MEMBER={name}\n//S DD DISP=SHR,DSN=PROD.CNTL(ONE)\n"
    sent, result = _run({JOB: text("A"), "PROD.INC(A)": text("B"), "PROD.INC(B)": text("A"), "PROD.CNTL(ONE)": "x"})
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
        "more. Not everything was followed: the limit of members for one request was reached.\n\n<details>\n")


def test_the_fifth_level_is_listed_and_not_read():
    chain = {f"PROD.P(P{n})": f"//P{n} PROC\n//S EXEC P{n + 1}\n" for n in range(1, 6)}
    sent, result = _run({JOB: "// JCLLIB ORDER=PROD.P\n//S EXEC P1\n", **chain})
    assert sent == [JOB, "PROD.P(P1)", "PROD.P(P2)", "PROD.P(P3)"]
    assert (_map(result)[-1][:3], result.stop) == (("PROD.P(P4)", "not_reached", "levels"), "levels")


@pytest.mark.parametrize(("codes", "reads", "stop"), [
    (["logon_failed"], 1, "logon_refused"), (["denied", "not_readable"], 2, "refused_names"),
    (["timeout", "timeout"], 2, "source_busy"), (["names_held"], 1, "refused_names"),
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
    sent, result = _run({JOB: job.format("PROD.A")})
    assert follow.OPEN_END in result.map_text()
    sent, result = _run({JOB: job.format("PROD.A")}, site=SITE)
    assert sent[1:] == ["PROD.A(PAYPROC)", "SYS2.PROCLIB(PAYPROC)"] and follow.OPEN_END not in result.map_text()


def test_system_members_and_rexx_are_followed_where_the_library_is_known():
    load = ("IODF     99 SYS1\nSYSCAT   VOL001123CMASTER.CATALOG\nSYSPARM  (00,L)\nIEASYM   (01,L)\nPARMLIB  SITE.PARMLIB\n")
    sent, result = _run({"SYS1.IPLPARM(LOADA1)": load, "SITE.PARMLIB(IEASYS00)": "CLOCK=(00,&X),\nPROG=(A0,B0),  text\nMAXUSER=9\n",
                         "SITE.PARMLIB(PROGA0)": "x"}, "SYS1.IPLPARM(LOADA1)")
    assert sent[:4] == ["SYS1.IPLPARM(LOADA1)", "SITE.PARMLIB(IEASYS00)", "SITE.PARMLIB(IEASYM01)", "SYS1.PARMLIB(IEASYM01)"]
    assert sent[4:] == [f"{lib}.PARMLIB({m})" for m, libs in (("CLOCK00", ("SITE", "SYS1")), ("PROGA0", ("SITE",)),
                                                              ("PROGB0", ("SITE", "SYS1"))) for lib in libs]
    assert "- &X: not followed (the symbol &X has no value in what was read); CLOCK in SITE.PARMLIB(IEASYS00) line 1" in result.map_text()
    assert "Parameters for which no member is known here: MAXUSER." in result.map_text()
    rexx = "/* REXX */\ncall payinit\n/* call notthis */\n'%PAYNEXT now'\ncall local\ninterpret x\nexit\nlocal: return\n"
    sent, result = _run({"SYS2.EXEC(PAYMAIN)": rexx, "SYS1.EXEC(PAYINIT)": "/* REXX */", "SYS2.EXEC(PAYNEXT)": "/* REXX */"},
                        "SYS2.EXEC(PAYMAIN)", site=SITE)
    assert sent[1:] == ["SYS2.EXEC(PAYINIT)", "SYS1.EXEC(PAYINIT)", "SYS2.EXEC(PAYNEXT)"]
    assert _map(result)[-1] == ("INTERPRET", "not_followed", "dynamic", "PAYMAIN", 6)
    sent, result = _run({"MY.EXEC(PAYMAIN)": rexx}, "MY.EXEC(PAYMAIN)", site=SITE)
    assert sent == ["MY.EXEC(PAYMAIN)"] and _map(result)[0][:3] == ("payinit", "not_followed", "library")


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
