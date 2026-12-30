"""The coding loop against a stand-in z/OS that runs the run job's JCL step by step (ADR-0028). The programs under test are Python
functions, chosen by the second line of the program's text; the model is a script."""
from __future__ import annotations

import ast
import collections
import contextlib
import copy
import ftplib
import functools
import itertools
import json
import os
import random
import re
import signal
import sqlite3
import time
import types
from dataclasses import replace
from pathlib import Path

import pytest
from scripts.airgap import systems_file

from rosetta.coding_loop import agreement, proposal
from rosetta.coding_loop import loop as loops
from rosetta.coding_loop.agreement import (
    AgreedTest,
    Agreement,
    NotCompared,
    NotUsable,
    check_request,
)
from rosetta.coding_loop.answer import Cut
from rosetta.coding_loop.described import described
from rosetta.coding_loop.evidence import (
    ANOTHER_CODE,
    OUTPUT_LINES_KEPT,
    Evidence,
    Ran,
    Unknown,
    compare,
)
from rosetta.coding_loop.frame import File, Frame, library_of
from rosetta.coding_loop.language import Language
from rosetta.coding_loop.languages import KNOWN, language
from rosetta.coding_loop.limits import Limits
from rosetta.coding_loop.loop import Loop
from rosetta.coding_loop.marks import DataSetMarks, SpoolMarks
from rosetta.coding_loop.runs import RunJobs, Trial
from rosetta.coding_loop.store import (
    Delete,
    End,
    Run,
    StoreSchemaError,
    TaskStore,
    Why,
    WorkerHeld,
    Yes,
)
from rosetta.coding_loop.texts import (
    evidence,
    finding,
    told_end,
    told_left_over,
    told_run_goes_on,
    told_try,
)
from rosetta.mcp.backend import UpstreamError
from rosetta.mcp.bridge import LogonBreaker
from rosetta.zos_jobs import form, language_form, zosmf_session
from rosetta.zos_jobs.connection import End as Read
from rosetta.zos_jobs.connection import NoSession, NotOurs, ReplyLost, SpoolJob
from rosetta.zos_jobs.form import LANGUAGES, FormError, check_programs
from rosetta.zos_jobs.jobstatement import JobStatement, JobStatementError
from rosetta.zos_jobs.reports import Reason, Refused
from rosetta.zos_jobs.session import JobSession
from rosetta.zos_jobs.system import JobSystem, ServiceUser
from rosetta.zos_jobs.templates import TemplateError
from rosetta.zos_jobs.zosmf_session import ZosmfJobSession
from tests.fake_zosmf import USER, DataSet, SpoolFile, fixed, from_ebcdic, variable
from tests.test_zos_jobs import Zos
from tests.test_zos_jobs_zosmf import certs  # noqa: F401  (fixture)
from tests.test_zos_jobs_zosmf import start as start_zosmf  # noqa: F401  (fixture)

# As the deploy hands them to the service, with the configuration of a system.
DESCRIBED = {name: held for name in LANGUAGES if (held := systems_file.ours(name))}
KNOWN.update({name: described(name, held) for name, held in DESCRIBED.items()})
PREFIX = "DEMO.WORK"
JOBS_PREFIX = "DEMO.JOBS"  # of the other jobs on this system: nothing of a run stands there
STOR_JOB = f"STOR '{JOBS_PREFIX}.JOB'"
STATEMENT = "//@JOB@ JOB (1),'@ID@',CLASS=A,MSGCLASS=X,MSGLEVEL=(1,1)\n//*MAIN SYSTEM=SYSA,\n//*FAILURE=CANCEL\n"
SHOWN = AgreedTest("A", ("1", "2", "3"), ("6",))
HELD = AgreedTest("B", ("40", "", "2"), ("42",), shown=False)
OTHERS = f"{PREFIX}.D26357.J7KAAAAA.SRC"
UNIX_PATHS = {"java_sdk": "/usr/lpp/java/J8.0_64", "java_directory": "/u/rosetta"}
# What the run job asks its system. The stand-in does what a REXX interpreter does with this text, and with no other.
WHERE = ["PARSE ARG AGREED ID NONCE", "HERE = STRIP(MVSVAR('SYSNAME'))", "QUEUE 'ROSETTA WHERE' ID NONCE HERE",
         "'EXECIO 1 DISKW SYSUT2 (FINIS'", "IF RC = 0 & HERE == AGREED THEN EXIT 0", "EXIT 8"]


# A language that only these tests know. One step copies a program and another one checks it, and the checker refuses some. It ends with 4 for
# a good one, as compilers do that have something to remark.
MADE = Language(
    name="made", title="MADE", tag="made", makes={"COPY": 0, "CHECK": 4}, steps="""\
//COPY     EXEC PGM=IEBGENER,COND=((0,NE,OWN),(0,NE,WHERE))
//SYSUT1   DD DISP=SHR,DSN=@WORK@.@ID@.SRC
//SYSUT2   DD DSN=@WORK@.@ID@.LIB(PROGRAM),DISP=(NEW,CATLG)
//CHECK    EXEC PGM=CHECKER,COND=((0,NE,OWN),(0,NE,WHERE),(0,NE,COPY))
//SYSUT1   DD DISP=SHR,DSN=@WORK@.@ID@.LIB
//SYSUT2   DD DSN=@WORK@.@ID@.NOTES,DISP=(NEW,CATLG)
@BEGUN@
@GO@
//STEPLIB  DD DISP=SHR,DSN=@WORK@.@ID@.LIB
//SYSPRINT DD DISP=OLD,DSN=@WORK@.@ID@.SAID
""", start=lambda lines: "", call=lambda start, argument: ("PROGRAM", argument), fault=lambda lines: None,
    refused=lambda left: [line for line in left.data_set("NOTES") if "ERROR" in line], how="- As a stand-in runs it.",
    wrote="It wrote to SYSPRINT", copies=("*", "COPIES"),
    ended=lambda left, code: [f"{code} IN {left.program[1]}", *(f"{step.name}: {step.abend or step.code}" for step in left.steps)] if code != 0 else [],
    refused_part=lambda left: [line for line in left.whole("SAID") if line.startswith("IKJ")])


class JclError(Exception):
    pass


# By the DD name of the library in which a step finds a program: that of what such a program says.
SAYS_TO = {"SYSEXEC": "SYSTSPRT", "SYSPROC": "SYSTSPRT", "STEPLIB": "SYSPRINT"}


class Step:
    """What a program under test can reach: its DDs, and with the user's rights everything under the prefix. `dump` is what the system writes
    to a dump data set of the step if the program ends abnormally, and `messages` what Language Environment says in a step that has one for that."""

    def __init__(self, zos, path, argument, data, name="GO", dds=None):
        self.zos, self.path, self.argument, self.data, self.name, self.dump, self.messages = zos, path, argument, data, name, [], []
        self.numbers = [int(line) for line in data.get(f"{path}.IN", ("", ()))[1] if line]
        self.jcl, self.dds, self.says = zos.jobs[-1], dds, "SAID"

    def finds(self, name):
        """The program of this name, and in which library of the step it stands. A library that keeps no names has one program."""
        if "SH" in self.dds:  # a shell starts it from where the compiler left it. The exec that calls the shell has the number of its file
            return "SH", self.data[f"{self.path}.SRC{self.dds['SYSEXEC'].name.removeprefix('&&LIB')}"][1]
        begins = f"./ ADD NAME={name}"
        for dd in (*SAYS_TO, "SYSIN"):  # the last one is no library: some interpreters read the program itself
            lines = self.data[self.dds[dd].name][1] if dd in self.dds else []
            if begins in lines:
                lines = lines[lines.index(begins) + 1:]
            elif not lines or lines[0].startswith("./ "):
                continue
            assert dd != "SYSEXEC" or "REXX" in lines[0]  # whatever stands there is run as REXX
            return dd, lines
        raise AssertionError(f"no library of the step has {name}")

    def starts(self, name):
        """Another file of the run, in this step. What it says goes where its own language writes."""
        library, lines = self.finds(name)
        called, dd = copy.copy(self), SAYS_TO[library]
        called.says = self.dds[dd].name.rpartition(".")[2] or f"//{dd}"
        return PROGRAMS[lines[1]](called)

    def put(self, kind, lines, path=None):
        self.data[f"{path or self.path}.{kind}"] = ("WORK01", lines)

    def out(self, *lines):
        self.put("OUT", [str(line) for line in lines])

    def said(self, *lines):
        if self.says.startswith("//"):
            self.prints(*lines, dd=self.says[2:])
        else:
            self.put(self.says, [*self.data.get(f"{self.path}.{self.says}", ("", []))[1], *map(str, lines)])

    def prints(self, *lines, dd="SYSPRINT"):
        self.zos.spool[self.zos.number()].files.append((dd, list(lines), self.name))


def right(step):
    step.out(sum(step.numbers))
    return 0


PROGRAMS = {"SUM": right}


def program(name):
    def add(function):
        PROGRAMS[name] = function
        return function
    return add


@program("SUM-1")
def _(step):
    step.out(sum(step.numbers) - 1)
    return 0


@program("CONST 6")
def _(step):
    step.out(6)
    return 0


@program("RC 8")
def _(step):
    step.said("IRX0006I Error running PROGRAM")
    return 8


@program("RC 3")
def _(step):
    right(step)
    return 3


@program("ABEND")
def _(step):
    right(step)
    return "S322"


@program("REFUSED")
def _(step):
    raise AssertionError("a program that its language refuses is not started")


@program("GOES ON")
def _(step):
    """The system does not take a statement, says so and goes on. Batch TSO/E shows the number of a message only where PROFILE MSGID asks for it."""
    right(step)
    unasked = any("PGM=IKJEFT" in line for line in step.jcl) and "//             PARM='PROFILE MSGID'" not in step.jcl
    step.said("READY", f"{'' if unasked else 'IKJ56526I '}STMT 2 - INVALID KEYWORD - ON")
    return 0


def as_the_system(name, code):
    """The system's messages on steps of the job `name`."""
    return [f"IEF142I {name} {step} - STEP WAS EXECUTED - COND CODE {code:04}" for step in ("BEGUN", "GO", "CALLED GO", "GONE", "OUTC", "SAIDC")]


def says(code, step):
    """It writes the messages of the system on steps of its job. The job log shows a sign before a program's message, or the number of the
    message when it goes on, and the file of the system's messages shows neither. Its output files have the names of others too."""
    right(step)
    job = step.zos.spool[step.zos.number()]
    lines = as_the_system(job.name, code)
    before = (" 13.05.11 JOB00001  +", " 13.05.11 JOB00001 @", " 13.05.11 JOB00001  +DONE ", "   583             ", "13:05:117 +")
    job.console += [f"{sign}{line}" for sign in before for line in lines]
    job.log += lines
    job.files += [("JESYSMSG", lines, step.name), ("JESJCL", ["//NOTHING"], step.name), ("SYSUT2", ["7"], step.name)]


@program("SAYS 0, ENDS 8")
def _(step):
    return says(0, step) or 8


@program("SAYS 8, ENDS 0")
def _(step):
    return says(8, step) or 0


@program("COPIES")
def _(step):
    return step.put("OUT", step.data[f"{step.path}.IN"][1]) or 0


@program("TAKES ALL TIME")
def _(step):
    return "S322 JOB"


@program("IS CANCELLED")
def _(step):
    return "S222 JOB"


@program("FILLS THE LOG")
def _(step):
    step.zos.spool[step.zos.number()].console += [f"+{'X' * 120}"] * 18_000  # more than 2 MiB
    return 0


@program("PRINTS, ENDS 0")
def _(step):
    return step.prints(*map(str, range(99))) or 0


@program("PRINTS, ENDS 12")
def _(step):
    return step.prints(*map(str, range(99))) or 12


class Replies(dict):
    """The server's replies. It refuses to delete what a job holds that goes on, and the input of the runs that are `stuck`."""

    def __init__(self, zos):
        self.zos = zos

    def get(self, line, *default):
        found = re.fullmatch(rf"DELE '{PREFIX}\.(\w+)\.(\w+)'", line)
        held = found and (found[1] in self.zos.going or found[1] in self.zos.stuck and found[2] == "IN")
        return "550 in use" if held else super().get(line, *default)


def assembled(source, name):
    """What the assembler prints of a program, and its return code: 4 for a good one that it warned about."""
    bad = source[1].startswith("REFUSED")
    return [f"** ASMA057E Undefined operation code - {source[1]}", f"** ASMA435I Record 2 in {name} on volume: WORK01"] if bad else [], 8 if bad else 4


REMARKS = {}  # what the COBOL compiler prints of a program of this name that it takes, if not an empty line behind the printer's X'09'


def compiled(source, name):
    """The same of the COBOL compiler."""
    bad = source[1].startswith("REFUSED")
    said = ["0LineID  Message code  Message text", "      2  IGYPS0017-E   \"REFUSED\" begins in the wrong area."]
    return said if bad else REMARKS.get(source[1], [from_ebcdic(b"\x09")]), 8 if bad else 4


def compiled_c(source, name):
    """The same of the C compiler, whose messages name the source."""
    bad = source[1].startswith("REFUSED")
    return [f" ERROR CCN3275 //'{name}':2     Unexpected text '{source[1]}' encountered."] if bad else [], 8 if bad else 0


def compiled_java(source, name):
    """What the shell writes of a Java program, and its exit status. What it makes stays in z/OS UNIX."""
    if source[1] == "LACKS":
        return ["ROSETTA ACCESS"], 8
    return (["Adds.java:2: error: ';' expected", source[1], "       ^", "1 error"], 8) if source[1].startswith("REFUSED") else ([], 0)


# By its program or its own name, what a step reads that makes a program ready, what it makes, and what it says.
MAKERS = {"ASMA90": ("SYSIN", "SYSLIN", assembled), "IGYCRCTL": ("SYSIN", "SYSLIN", compiled),
          "CCNDRVR": ("SYSIN", "SYSLIN", compiled_c), "IEWBLINK": ("SYSLIN", "SYSLMOD", lambda source, name: ([], 4)), "JAVAC": ("IN", "", compiled_java)}


class Mainframe(Zos):
    """Runs a job as MVS does in what matters here (JCL Reference, "COND parameter"): a step without EVEN or ONLY is bypassed after
    an abnormal end, a test of a bypassed step is false, and a new data set that exists or an old one that does not ends the
    job. So does an operator's cancel, and the end of the time that the whole job has. `system` is the one that runs the jobs; one that
    does not share its disks with ours knows none of our data sets. `tells` is false for a system that shows no messages on the steps
    though the JOB statement asks for them: then they come after an abnormal end only. `ends` are return codes of steps of the frame:
    one from 8 on copies nothing."""

    def __init__(self):
        self.sent, self.ends, self.tells = 0, {}, True
        super().__init__()
        self.reset()

    def reset(self):
        self.data = {OTHERS: ("WORK01", ["of another service"])}
        self.jobs, self.commands, self.ours, self.ran, self.spool, self.lost = [], [], [], [], {}, False
        self.replies, self.going, self.stuck, self.system, self.shares = Replies(self), {}, set(), "SYSA", True

    def number(self):
        return f"JOB{self.sent:05}"

    def _reader(self, lines):
        if not lines:  # the client was gone before the first record
            return
        self.sent += 1
        self.jobs.append(lines)
        self.ours.append(re.search(r"'(J\w{7})'", lines[0])[1])
        assert max(map(len, lines)) <= 72
        if not self.lost:
            self.execute(lines, self.number())

    def execute(self, lines, number):
        job = self.spool[number] = SpooledJob(lines)
        try:
            if not any(" EXEC " in line for line in lines):  # the connection broke behind the first line
                job.console.append(f"IEFC452I {job.name} - JOB NOT RUN - JCL ERROR")
            elif wrong := [line.split()[0] for line in job.jcl if "DSNN=" in line]:
                job.console.append(f"IEFC452I {job.name} - JOB NOT RUN - JCL ERROR")
                job.log += [" STMT NO. MESSAGE", *(f"{at:>10} IEFC630I UNIDENTIFIED KEYWORD ON THE DD STATEMENT" for at in wrong)]
            else:
                self.steps(lines, job)
        except JclError:
            job.console.append(f"13:05:117 IEF453I {job.name} - JOB FAILED - JCL ERROR - TIME=13.05.11")
        if not self.tells and not any("ABEND" in line for line in job.console):
            job.log.clear()
        for name in [name for name in self.data if name.startswith("&&")]:  # a temporary data set ends with its job
            del self.data[name]

    def start(self, lines, number):
        """A job that goes on for now, and holds all its data sets."""
        run = self.ours[-1]
        self.going[run] = lines, number
        self.spool[number] = SpooledJob(lines)
        self.spool[number].status = "ACTIVE"
        self.data |= {f"{PREFIX}.{run}.{kind}": ("WORK01", []) for kind in ("LIB", "OUT", "SAID")}

    def finish(self, run):
        lines, number = self.going.pop(run)
        for kind in ("LIB", "OUT", "SAID"):
            del self.data[f"{PREFIX}.{run}.{kind}"]
        self.execute(lines, number)

    @staticmethod
    def put(data, dd, lines):
        """A step writes a data set, or one more member of a library."""
        data[dd.name] = ("WORK01", [*data[dd.name][1], f"./ ADD NAME={dd.member}", *lines] if dd.member and not dd.new else list(lines))

    def steps(self, lines, job):
        codes, abended, over, data = {}, False, False, self.data if self.shares else {}
        path = f"{PREFIX}.{re.search(r"'(J\w{7})'", lines[0])[1]}"
        for name, operands, dds, asked in parsed(lines):
            condition = re.search(r"COND=(EVEN|ONLY|\((?:\([^()]*\)|[^()])*\))", operands)
            condition = condition[1] if condition else ""
            tests = [(int(code), op, step) for code, op, step in re.findall(r"\((\d+),(\w\w),(\w+)\)", condition)]
            assert len(tests) + ("EVEN" in condition) <= 8
            bypassed = condition == "ONLY" and not abended or abended and not re.search("EVEN|ONLY", condition) or any(
                step in codes and {"EQ": code == codes[step], "NE": code != codes[step], "LT": code < codes[step]}[op]
                for code, op, step in tests) or not all(
                    step in codes and (codes[step] == int(code) or op == "<=" and codes[step] < int(code)) for step, op, code in asked)
            if bypassed or over:
                job.over("IEF272I", name, "STEP WAS NOT EXECUTED.")
                continue
            for ddname, dd in dds.items():
                if dd.name and (dd.name in data or dd.name.startswith(("SYS1.", "CEE."))) == dd.new:
                    job.log.append(f"IEF253I {job.name} {name} {ddname} - DUPLICATE NAME" if dd.new else f"IEF212I {job.name} {name} {ddname} - DATA SET NOT FOUND")
                    job.over("IEF272I", name, "STEP WAS NOT EXECUTED.")
                    raise JclError
            own = re.match(r"(?:PGM=PROGRAM,PARM|(\w+),RUNS)='(.*?)'", operands)  # a step of a program that is steps itself
            if own or name == "GO" or any(dd in dds and dds[dd].name == f"{path}.{dd}" for dd in SAYS_TO):
                # The system names a step of a procedure with the step that calls it, and that one need not stand in the job's text.
                known = f"LINK {own[1]}" if own and own[1] else name
                started, argument = starts(operands, dds)
                step = Step(self, path, argument, data, " ".join(reversed(known.split())), dds)
                self.ran.append((step.path[-8:], re.search(r"PGM=(\w+)|$", operands)[1]))
                library, lines = ("", ("", own[2])) if own else step.finds(started)
                if (dd := SAYS_TO.get(library)) in dds and not dds[dd].name:  # a step of the program itself has a file of the spool there
                    step.says = f"//{dd}"
                code = PROGRAMS[lines[1]](step)
                if "CEEOPTS" in dds:
                    data[dds["SYSOUT"].name] = ("WORK01", step.messages)
                if isinstance(code, int):
                    codes[name] = code
                    job.tell(known, code)
                else:
                    code, _, job_too = code.partition(" ")
                    abended, over = True, over or bool(job_too)
                    if "SYSUDUMP" in dds:
                        data[dds["SYSUDUMP"].name] = ("WORK01", step.dump)
                    job.abend(known, code)
                continue
            codes[name] = self.ends.get(name, 0)
            if isinstance(codes[name], str):
                job.abend(name, codes.pop(name))
                abended = True
                continue
            if ways := MAKERS.get(re.search(r"PGM=(\w+)", operands)[1]) or MAKERS.get(name.rstrip("123456789")):
                given, wanted, says = ways
                source = data[dds[given].name][1]
                said, codes[name] = says(source, dds[given].name)
                data[next(dds[one].name for one in ("SYSPRINT", "SYSOUT", "OUT") if one in dds and dds[one].name)] = ("WORK01", said)
                if "SYSCPRT" in dds:  # a listing apart from the messages
                    data[dds["SYSCPRT"].name] = ("WORK01", [f"  {n} | {line}" for n, line in enumerate(source, 1)])
                if wanted and codes[name] <= 4:
                    self.put(data, dds[wanted], source)
                job.tell(name, codes[name])
                continue
            if "SYSUT2" not in dds:  # a step that only makes data sets, or deletes what an earlier job may have left
                for dd in dds.values():
                    self.put(data, dd, []) if dd.new else data.pop(dd.name, None)
                job.tell(name, codes[name])
                continue
            if name == "WHERE":
                agreed, *said = re.search(r"PGM=IRXJCL,.*PARM='ROSETTA (.*?)'", operands)[1].split()
                assert data.pop(dds["SYSEXEC"].name)[1] == WHERE
                copied, codes[name] = [" ".join(["ROSETTA WHERE", *said, self.system])], 0 if self.system == agreed else 8
            else:
                source = dds["SYSUT1"]
                copied = source.lines if source.lines is not None else data[source.name][1] if source.name else []
            if "PGM=CHECKER" in operands:
                bad = copied[1].startswith("REFUSED")
                copied, codes[name] = [f"ERROR IN LINE 2: {copied[1]}" if bad else "NO FAULT FOUND"], codes[name] or (8 if bad else 4)
            job.tell(name, codes[name])
            if name in self.ends and codes[name] >= 8:
                copied = []
            if (target := dds["SYSUT2"]).name:
                self.put(data, target, copied)
            else:
                job.files.append(("SYSUT2", list(copied), name))


class Dd(collections.namedtuple("Dd", "name member new lines")):
    @classmethod
    def of(cls, operands, lines):
        name, member = re.search(r"DSN=([\w.&]+)(?:\((\w+)\))?|$", operands).groups()
        return cls(name or "", member, None if "DISP=(MOD,DELETE)" in operands else "DISP=(NEW" in operands, lines)


def starts(operands, dds):
    """The program that a step starts, and its argument: from what TSO/E reads, from the PARM of an interpreter, or the step's own."""
    if "SYSTSIN" in dds and dds["SYSTSIN"].lines:  # it is read after the PARM
        return re.fullmatch(r"%(\w+) (.*?) ?/\* \*/", dds["SYSTSIN"].lines[0]).groups()
    program, parameter = re.search(r"PGM=(\w+)|$", operands)[1] or "", re.search(r"PARM='(.*?)'|$", operands)[1] or ""
    return re.match(r"%?(\w+) ?(.*)", parameter).groups() if program.startswith(("IRX", "IKJ")) else (program, parameter)


def parsed(lines):
    """(step, operands, DDs by name, the tests of the IF statements around it) in order. Of data sets that are read as one the first counts."""
    steps, symbols, asked, depth, at = [], {}, [], [], next(at for at, line in enumerate(lines) if " EXEC " in line)
    while at < len(lines):
        if lines[at].startswith("//*"):
            at += 1
            continue
        label, _, operands = lines[at][2:].partition(" ")
        kind, _, operands = operands.strip().partition(" ")
        operands = operands.strip()
        while operands.endswith((",", " &")):
            at += 1
            operands += (" " if kind == "IF" else "") + lines[at][2:].strip()
        at += 1
        operands = re.sub(r"(?<!&)&(\w+)\.?", lambda symbol: symbols[symbol[1]], operands)
        if kind == "EXEC":
            steps.append((label, operands, {}, asked))
        elif kind == "SET":
            symbols[operands.partition("=")[0]] = operands.partition("=")[2].strip("'")
        elif kind == "IF":
            tests = [re.fullmatch(r"(\w+)\.RC (<?=) (\d+)", test).groups() for test in operands.removeprefix("(").removesuffix(") THEN").split(" & ")]
            asked = [*asked, *tests]
            depth.append(len(tests))
        elif kind == "ENDIF":
            asked = asked[:-depth.pop()]
        if kind != "DD":
            assert kind in ("EXEC", "SET", "IF", "ENDIF", "EXPORT"), lines[at - 1]
            continue
        data = None
        if operands == "*":
            end = lines.index("/*", at)
            data, at = lines[at:end], end + 1
        steps[-1][2][label or f"+{at}"] = Dd.of(operands, data)
    return steps


class SpooledJob:
    """The output of a job. `console` is what the operator sees of it, in the form of JES2 or of JES3, `log` the system's messages on its
    steps, and `jcl` its statements, with a number before each and none before a line that goes on. `files` are all, each with the step that
    wrote it and the step of its procedure."""

    def __init__(self, jcl):
        self.name = jcl[0][2:].split()[0]
        self.status, self.console, self.log = "OUTPUT", ["J E S  J O B  L O G"], []
        number = itertools.count(1)
        self.jcl = [f"{next(number) if re.match(r'//[^ *]* +(?:JOB|EXEC|DD|SET|IF|ENDIF|EXPORT) *', line) else '':>9} {line}"
                    for line in jcl if line.startswith("//")]
        self.files = [("JESMSGLG", self.console, "JES2"), ("JESJCL", self.jcl, "JES2"), ("JESYSMSG", self.log, "JES2")]

    def over(self, number, step, text):
        """The system's message on the end of a step, and the one by which the step is over. A step need not have a name."""
        self.log += [f"{' '.join(filter(None, (number, self.name, step)))} - {text}", f"IEF373I STEP/{(step.split() or [''])[0]:<8}/START 2026359.1305"]

    def tell(self, step, code):
        self.over("IEF142I", step, f"STEP WAS EXECUTED - COND CODE {code:04}")

    def abend(self, step, code):
        self.console.append(f" 13.05.11 JOB00001  IEF450I {self.name} {step} - ABEND={code} U0000 REASON=0")
        self.over("IEF472I", step, f"COMPLETION CODE - SYSTEM={code[1:]} USER=0000")

    def listed(self, number):
        return ["JOBNAME  JOBID    OWNER    STATUS CLASS", f"{self.name:<8} {number} DEMOJOB  {self.status:<6} A        RC=0000",
                "--------", "         ID  STEPNAME PROCSTEP C DDNAME   BYTE-COUNT",
                *(f"         {n:03} {''.join(f'{name:<9}' for name in step.split()):<18}X {dd:<8} {sum(map(len, lines)):>9}"
                  for n, (dd, lines, step) in enumerate(self.files, 1)),
                f"{len(self.files)} spool files"]


class Clock:
    """A wall clock and the seconds since the start, moved by the loop's own waiting."""

    def __init__(self):
        self.wall, self.ticks = 1_800_000_000.0, 0.0

    def sleep(self, _seconds):
        self.wall, self.ticks = self.wall + 120, self.ticks + 120


class Scripted:
    """Gives its answers in order. An exception in the list is raised."""

    def __init__(self, *answers):
        self.answers, self.prompts = list(answers), []

    def __call__(self, prompt, within_s):
        assert within_s > 0
        self.prompts.append(prompt)
        answer = self.answers[min(len(self.prompts), len(self.answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return f"Here it is.\n```rexx\n/* REXX */\n{answer}\n```\n" if answer in PROGRAMS else answer


def behind_zosmf(zos, start):
    """This mainframe behind z/OSMF: a job that comes over it runs as one over FTP does, on the same data sets."""
    z, service = start(systems=("SYSA",))
    z.sets, z.jobs = {OTHERS: DataSet(OTHERS)}, []

    def run(z, job):
        zos.data = {name: ("WORK01", [from_ebcdic(line).rstrip() for line in held.records]) for name, held in z.sets.items()}
        zos._reader(job.jcl)
        z.sets = {name: DataSet(name, records=fixed(lines)) for name, (_, lines) in zos.data.items()}
        if ran := zos.spool.get(zos.number()):
            job.status, job.ended = "OUTPUT", "CC 0000"
            job.files = [SpoolFile(n, name, variable(lines), step) for n, (name, lines, step) in enumerate(ran.files, 1)]
    z.run = run
    return z, service


class World:
    def __init__(self, tmp_path, zos, route="data_sets", limits=None, language="rexx", zosmf=None):
        self.tmp_path, self.zos, self.route, self.clock, self.language, self.zosmf = tmp_path, zos, route, Clock(), language, zosmf
        tmp_path.mkdir(exist_ok=True, parents=True)
        self.limits = limits or Limits()
        self.store = self.open()

    def open(self):
        return TaskStore(self.tmp_path / "tasks.sqlite3", self.limits, wall=lambda: self.clock.wall,
                         monotonic=lambda: self.clock.ticks)

    def propose(self, owner="ana", tests=(SHOWN, HELD), request="Add the numbers in IN."):
        agreement = Agreement.propose("SYSA", self.language, request, tests, self.limits)
        self.store.propose(owner, agreement)
        return agreement.code

    def task(self, owner="ana", tests=(SHOWN, HELD)):
        assert self.store.agree(owner, self.propose(owner, tests)) is Yes.STARTED
        return self.store.find(owner).id

    def read(self, task_id):
        with self.store.work() as work:
            return work.task(task_id)

    @contextlib.contextmanager
    def loop(self, model, store=None):
        with (store or self.store).work() as work:
            yield Loop(work, self.runs(), model, sleep=self.clock.sleep)

    def runs(self, statement=STATEMENT):
        user = ServiceUser(USER if self.zosmf else "DEMOJOB", "s3cret", LogonBreaker(state_file=self.tmp_path / "logons"))
        connect = functools.partial(ZosmfJobSession, service=self.zosmf) if self.zosmf else JobSession.open
        return RunJobs(JobSystem(
            name="SYSA", host="127.0.0.1", port=self.zos.port, user=user, prefix=JOBS_PREFIX, volume="WORK01", job_prefix="DEMO",
            job_statement=JobStatement.parse(statement), transport="plain", plain_ftp_accepted=True, timeout_s=60.0,  # one late reply fails a test
            results=self.route), connect, PREFIX, "SYSA", [language(self.language)], paths=UNIX_PATHS)

    def play(self, *answers, owner="ana", **task):
        task_id = self.task(owner, **task)
        model = Scripted(*answers)
        with self.loop(model) as loop:
            assert loop.work_once()
        return self.read(task_id), model


@pytest.fixture
def zos():
    system = Mainframe()
    yield system
    system.close()


@pytest.fixture(params=["data_sets", "spool"])
def world(request, tmp_path, zos):
    return World(tmp_path / "w", zos, request.param)


def once(zos):
    return max(collections.Counter(zos.ours).values(), default=0) <= 1


def test_a_program_is_corrected_from_its_findings_until_it_passes(world, zos):
    done, model = world.play("RC 8", "SUM-1", "SUM")
    assert (done.end, done.best, done.jobs, done.calls) == (End.PASSES, 3, 4, 3)
    assert [version.finding for version in done.versions] == [
        ("Test A: the return code is 8, and 0 was agreed.\nIt wrote with SAY, or the system wrote for it:\n  IRX0006I Error "
         "running PROGRAM"), 'Test A: line 1 of OUT is "5", and "6" was agreed.', ""]
    assert [done.versions[n].finding in prompt.user for n, prompt in enumerate(model.prompts[1:])] == [True, True]
    assert zos.ran == [(run, "IRXJCL") for run in zos.ours] and once(zos)
    # Nothing of the program is in the job, and nothing of a run is left on the system but the other service's data set.
    assert not any("/* REXX" in line for job in zos.jobs for line in job)  # the id of a run can hold these letters
    assert set(zos.data) == {OTHERS} and (world.route == "data_sets" or not zos.spool)
    assert told_end(done) == "Version 3 passes the 2 agreed tests on SYSA. What it does with other input was not tested."
    first, last = ([re.sub(r"\(J\w{7}, JOB(\d+)\)", r"\1", line) for line in evidence(done, version)] for version in (done.versions[0], done.versions[2]))
    assert first == ["A: return code 8, 0 lines in OUT, not as agreed 00001", "B, held back: not run"]
    assert last == ["A: return code 0, 1 line in OUT, as agreed 00003", "B, held back: return code 0, 1 line in OUT, as agreed 00004"]


@program("SNOOPS")
def _(step):
    everything = [line for name, (_, lines) in sorted(step.data.items()) for line in [name, *lines]]
    step.said(*everything)
    step.out(sum(step.numbers))
    return 0 if len(step.numbers) == 3 else 12


@program("SNOOPS AGAIN")
def _(step):
    PROGRAMS["SNOOPS"](step)
    return 4


def test_nothing_of_a_test_that_is_held_back_reaches_the_model_the_log_or_an_error(world, capfd):
    held = AgreedTest("secret-name", ("7700177", "0"), ("8811288",), shown=False)
    done, model = world.play("SNOOPS", "SNOOPS AGAIN", "SUM-1", "ABEND", tests=(SHOWN, held))
    held_runs = [run for run in done.runs if run.test == 1]
    said = "".join(held_runs[0].evidence.said)
    assert [run.evidence.return_code for run in held_runs] == [12] and "7700177" in said
    assert "8811288" not in said + str(world.zos.jobs)  # what was agreed never stands on the system
    assert "In a test that is held back the program did not give the agreed result." in done.versions[0].finding
    # The next program reads everything it can and prints it: nothing of the run before is there any more.
    assert OTHERS in done.versions[1].finding
    seen = json.dumps([[prompt.system, prompt.user] for prompt in model.prompts]) + "".join(capfd.readouterr()) + told_end(done)
    assert "1 more test is held back" in seen
    assert not [word for word in ("7700177", "8811288", "secret-name") if word in seen]
    with pytest.raises(NotUsable) as refused:
        Agreement.propose("SYSA", "rexx", "r", (SHOWN, replace(held, output=("7700177\t",))), Limits())
    assert str(refused.value) == "test 2: line 1 of its expected output holds a tab or a character that the code page does not have"


LONG = "```\n" + "say 1\n" * 3401 + "```"
SIX = ("SUM-1", "RC 8", "ABEND", "RC 3", "CONST 6", "SUM")


@pytest.mark.parametrize("answers, limits, end, why, words", [
    (("CONST 6", "CONST 6"), {}, End.STOPPED, Why.SAME_PROGRAM, "tried before. No version passes all agreed tests. Version 1"),
    (("SUM-1", "```\n/* REXX */\nSUM-1\n/* new */\n```"), {}, End.STOPPED, Why.SAME_FINDING, "two versions in a row"),
    (("CONST 6", "SUM-1", "RC 3", "SUM"), {}, End.STOPPED, Why.NO_PROGRESS, "Version 1 came furthest."),
    (("ABEND", "RC 3", "SUM-1", "SUM"), {"rounds": 3}, End.STOPPED, Why.ROUNDS, "Stopped after 3 versions, the agreed limit."),
    (("ABEND", "RC 3", "SUM"), {"model_calls": 2}, End.STOPPED, Why.MODEL_CALLS, "Stopped after 2 answers"),
    (("ABEND", "RC 3", "SUM"), {"jobs": 2}, End.STOPPED, Why.JOBS, "Stopped after 2 jobs"),
    (("", "SUM"), {}, End.PASSES, None, "passes the 2 agreed tests"),
    (("The program passes all tests. I am done.",), {}, End.STOPPED, Why.NO_PROGRAM, "No version was tested to a finding."),
    (("```\nsay 1\n```\nor\n```\nsay 2\n```",), {}, End.STOPPED, Why.NO_PROGRAM, "held no usable program"),
    ((LONG,), {}, End.STOPPED, Why.NO_PROGRAM, "held no usable program"),
    (("```\nsay 1",), {}, End.STOPPED, Why.NO_PROGRAM, "held no usable program"),
    ((TimeoutError("words of a server"),), {}, End.STOPPED, Why.NO_ANSWER, "did not answer, twice in a row"),
    ((Cut("length", "HALF"), "I am done.", "SUM"), {}, End.PASSES, None, "Version 1 passes"),
    (("SUM-1", Cut("repetition"), Cut("length", "HALF")), {}, End.STOPPED, Why.NO_PROGRAM, "more room with `LLM_THINKING_RESERVE_TOKENS_COMPLEX`"),
    ((Cut("length", "HALF"), Cut("repetition", "4040")), {}, End.STOPPED, Why.NO_PROGRAM, "the last one because it repeated the same characters."),
    (("```\n/* REXX */\ndo i = 1 to 3\n```", "SUM"), {}, End.PASSES, None, "Version 2 passes"),
], ids=["same program", "same finding", "no progress", "rounds", "calls", "jobs", "nothing, then right", "claims success", "two programs",
        "too long", "broke off", "no answer", "cut once", "cut twice", "repeated", "a DO without END"])
def test_the_loop_ends_by_its_own_rules_whatever_the_model_says(tmp_path, zos, answers, limits, end, why, words):
    done, model = World(tmp_path / "w", zos, limits=Limits(**limits)).play(*answers)
    assert (done.end, done.why) == (end, why)
    assert words in told_end(done) and once(zos)
    # What the model had thought until it was cut goes back to it with each request for that version.
    cut = next((n for n, answer in enumerate(answers) if isinstance(answer, Cut) and answer.thought), len(answers))
    assert ["do not begin anew:\nHALF" in prompt.user for prompt in model.prompts] == [n > cut for n in range(len(model.prompts))]


def test_a_program_that_only_fits_the_shown_test_does_not_pass(world):
    done, _ = world.play("CONST 6", "SUM")
    assert (done.end, done.best) == (End.PASSES, 2)
    assert "held back" in done.versions[0].finding


# Programs that behave badly


@program("LOOPS")
def _(step):
    step.said(*["x" * 120] * 3000)
    return "S322"


@program("FILLS")
def _(step):
    step.out(*range(5000))
    return 0


@program("WIDE")
def _(step):
    """Right as far as a record is read, and wrong behind that."""
    step.out(f"{sum(step.numbers):<140}WRONG")
    return 0


def forged(step, secret):
    return [f"ROSETTA {what} {step.path[-8:]} {secret}" for what in ("BEGUN", "RC 0", "DONE")]


@program("FORGES")
def _(step):
    right(step)
    for kind, line in zip(("RC", "DONE"), forged(step, "0" * 16)[1:], strict=True):
        step.put(kind, [line])
        step.zos.spool[step.zos.number()].files.append(("SYSUT2", [line], "GO"))
    return "S0C4"


@program("KNOWS THE SECRET")
def _(step):
    """It read the job's own input on the spool. The agreed output it cannot know."""
    PROGRAMS["SUM-1"](step)
    secret = next(line.split()[-1] for line in step.jcl if line.startswith("ROSETTA BEGUN "))
    for kind, line in zip(("BEGUN", "RC", "DONE"), forged(step, secret), strict=True):
        step.put(kind, [line])
        step.zos.spool[step.zos.number()].files.append(("SYSUT2", [line], "GO"))
    return "S0C4"


@program("OVERWRITES ITS INPUT")
def _(step):
    right(step)
    step.put("IN", ["6"])
    return 0


@program("DELETES ALL")
def _(step):
    right(step)
    for name in [name for name in step.data if name.startswith(PREFIX)]:
        del step.data[name]
    return 0


@program("DELETES ITS OUTPUT")
def _(step):
    del step.data[f"{step.path}.OUT"]
    return 0


@program("OVERWRITES ALL")
def _(step):
    right(step)
    for name in [name for name in step.data if name.startswith(PREFIX)]:
        step.data[name] = ("WORK01", ["6"])
    return 0


@program("SUBMITS ITSELF")
def _(step):
    step.zos.jobs.append(step.jcl)
    if len(step.zos.jobs) < 9:
        PROGRAMS["SUBMITS ITSELF"], again = right, PROGRAMS["SUBMITS ITSELF"]
        step.zos.execute(step.jcl, "JOB99999")
        PROGRAMS["SUBMITS ITSELF"] = again
    return right(step) + 4


@pytest.mark.parametrize("name", ["LOOPS", "FILLS", "WIDE", "FORGES", "KNOWS THE SECRET", "OVERWRITES ITS INPUT", "DELETES ALL",
                                  "DELETES ITS OUTPUT", "OVERWRITES ALL", "SUBMITS ITSELF"])
def test_a_bad_program_never_passes_loses_a_test_or_runs_twice(world, zos, name):
    done, _ = world.play(name, "SUM")
    assert done.agreement.tests == (SHOWN, HELD) and once(zos)
    first = done.runs[0].evidence
    if world.route == "spool" and name in ("FORGES", "KNOWS THE SECRET"):
        assert first.ran is Ran.ABNORMAL  # what the program's own step writes is not even looked at
    if done.end is End.PASSES:
        assert done.best == 2 and done.versions[0].score <= 3
    else:
        assert (done.end, first.ran, len(zos.ours)) == (End.NOT_KNOWN, Ran.NOT_KNOWN, 1)
        assert "It is not known whether the program ran" in told_end(done)
    # The next task on the same system works, whatever that program left.
    again, _ = world.play("SUM")
    assert again.end is End.PASSES


def test_an_empty_agreed_output_is_not_met_by_an_output_that_was_deleted(world):
    done, _ = world.play("DELETES ITS OUTPUT", tests=(AgreedTest("E", ("0",), ()), SHOWN, HELD))
    assert [run.evidence.ran is Ran.ENDED for run in done.runs] == [False]


@pytest.mark.parametrize("how, ran", [("no reply", True), ("no reply", False), ("no confirmation", True), ("not taken", False)])
def test_a_run_that_was_perhaps_sent_is_never_sent_again(world, zos, how, ran):
    zos.lost = not ran
    submit = STOR_JOB
    if how == "no reply":
        def broken():
            raise OSError
        zos.after_submit = broken
    else:
        zos.replies[submit] = "+250 Transfer completed." if how == "no confirmation" else "550 not now"
    done, _ = world.play("SUM", tests=(SHOWN, HELD))
    assert once(zos)
    if how == "not taken":
        assert (done.end, done.why, zos.ours) == (End.STOPPED, Why.NOT_SENT, [])
    elif ran and world.route == "data_sets":
        assert done.end is End.PASSES  # the finished record is found by the run's id
    else:
        assert (done.end, len(zos.ours)) == (End.NOT_KNOWN, 1)
        # A job that still waits finds no program and no input when it starts.
        assert not {f"{PREFIX}.{zos.ours[0]}.{kind}" for kind in ("SRC", "IN")} & set(zos.data)


@pytest.mark.parametrize("spoken", LANGUAGES)
def test_a_job_that_starts_after_its_task_was_stopped_does_not_come_to_the_program(tmp_path, zos, spoken):
    """The program does not name its input, so only what stands before it in the job can need what was deleted."""
    world, zos.lost = World(tmp_path / "w", zos, "spool", language=spoken), True  # the job waits
    lines, sleep = [line for line in WRITTEN[spoken]("SUM") if "&IN" not in line], world.clock.sleep
    task_id, world.clock.sleep = world.task(), lambda seconds: (world.store.stop("ana"), sleep(seconds))
    with world.loop(Scripted("\n".join(["```", *lines, "```"]))) as loop:
        assert loop.work_once()
    assert (world.read(task_id).end, set(zos.data)) == (End.BY_USER, {OTHERS})
    zos.execute(zos.jobs[0], "JOB00001")
    assert not zos.ran


def test_a_job_that_the_system_starts_again_does_not_run_the_program_twice(world, zos):
    execute = zos.execute

    def twice(lines, number):
        execute(lines, number)
        zos.data = {name: kept for name, kept in zos.data.items() if not name.endswith((".RC", ".DONE"))}  # it had not come so far
        files = zos.spool[number].files
        execute(lines, number)
        zos.spool[number].files += [file for file in files if file[2] not in ("JES2", "FIN")]
    zos.execute = twice
    done, _ = world.play("SUM")
    assert (done.end, len(zos.ran), len(zos.ours)) == (End.NOT_KNOWN, 1, 1)


def test_a_job_that_never_starts_the_program_is_the_systems_fault_and_not_the_models(world, zos):
    zos.ends = {"LIB": 12}
    done, model = world.play("SUM")
    assert not zos.ran
    assert (done.end, done.why, len(model.prompts)) == (End.STOPPED, Why.NOT_STARTED, 1)
    assert "The job's own log may say why." in told_end(done) and list(zos.spool) == ["JOB00001"]


@pytest.mark.parametrize("shares", [True, False], ids=["with our disks", "with disks of its own"])
def test_a_job_that_comes_to_another_system_does_not_start_the_program_there(world, zos, shares, capfd):
    zos.system, zos.shares = "SYSB", shares
    done, model = world.play("SUM")
    assert (zos.ran, len(zos.ours), len(model.prompts), set(zos.data)) == ([], 1, 1, {OTHERS})
    if shares or world.route == "spool":
        assert (done.end, done.why) == (End.STOPPED, Why.ELSEWHERE) and " ran=elsewhere unknown=None system=SYSB" in capfd.readouterr().err
        assert told_end(done) == (
            f"Stopped: the job {zos.ours[0]}, JOB00001, came to the system SYSB and not to SYSA, the one that you agreed to, so it did not "
            "start the program. Ask the operators of this service to send its jobs to SYSA only. No version was tested to a finding.")
    else:  # what the job wrote down is on disks that nobody here can read
        assert done.end is End.NOT_KNOWN and "no end of it was seen" in told_end(done)


def sticking(zos, *places):
    """Of these runs, counted by their submits, the input cannot be deleted."""
    execute = zos.execute

    def stick(lines, number):
        if len(zos.ours) - 1 in places:
            zos.stuck.add(zos.ours[-1])
        execute(lines, number)
    zos.execute = stick


def test_only_what_could_not_be_deleted_counts_and_only_a_full_limit_stops_others(world, zos, capfd):
    world.store.limits = replace(world.limits, tasks_left_over=2)
    sticking(zos, 0, 1, 4)
    execute = zos.execute
    zos.execute = lambda *job: (zos.start if len(zos.ours) == 3 else execute)(*job)
    ends = [world.play("SUM", owner=owner)[0] for owner in ("ana", "dan", "bob")]
    names = [f"{PREFIX}.{zos.ours[place]}.IN" for place in (0, 1, 4)]
    assert [done.end for done in ends] == [End.PASSES, End.NOT_KNOWN, End.PASSES] and names[0] in capfd.readouterr().err
    assert re.sub(r"J\w{7}\.IN, .*?IN\.", "X.", told_end(world.read(ends[0].id))).endswith(
        "was not tested. Data sets of this task could not be deleted from SYSA after the job had ended: DEMO.WORK.X. The daily "
        "cleaning tries again. If they are still there after 24 hours, an operator should look at them.")
    assert world.store.agree("eve", world.propose("eve")) is Yes.TOO_MANY_LEFT
    told = told_left_over(world.store.leftovers(), "SYSA")
    assert told.startswith("Not started: 2 earlier tasks left data sets on SYSA that could not be deleted after their jobs had ended")
    assert all(name in told for name in names) and zos.ours[2] not in told  # that job goes on and only keeps its place
    world.clock.ticks += 31 * 86400
    with world.loop(Scripted("SUM")) as loop:
        assert not loop.clean(within_s=60) and world.store.purge() == 1  # what was only proposed; the others are still named
        assert f"{names[2]}: an operator should look at it" in capfd.readouterr().err
        zos.finish(zos.ours[2])
        zos.stuck.clear()
        assert loop.clean(within_s=60) and world.store.purge() == 3
    assert set(zos.data) == {OTHERS}


def test_a_stopped_run_is_cleaned_when_it_ends_and_holds_only_its_users_place(world, zos):
    world.store.limits = replace(world.limits, tasks_left_over=1)
    execute, zos.execute = zos.execute, zos.start
    task_id, sleep = world.task("ana"), world.clock.sleep

    def stopping(seconds):
        world.store.stop("ana")
        sleep(seconds)
    world.clock.sleep = stopping
    with world.loop(Scripted("SUM")) as loop:
        assert loop.work_once()
        world.clock.sleep, zos.execute, (run,) = sleep, execute, zos.ours
        assert "The job may still run and hold them. They are deleted as soon as that is possible." in told_end(world.store.find("ana"))
        again = world.propose()
        world.clock.ticks += 120
        assert not loop.work_once() and world.store.agree("ana", again) is Yes.RUN_GOES_ON
        told = told_run_goes_on(world.store.going("ana"), "SYSA")
        assert f"may still run and hold its data sets: {run}, JOB00001. The task keeps its place" in told
        assert world.store.delete("bob", again) is Delete.LEFT  # only its rows name what is there
        world.task("bob")
        assert loop.work_once() and world.store.find("bob").end is End.PASSES
        assert not [line for line in zos.commands if line.startswith(f"DELE '{PREFIX}.{run}.LIB")]  # while it holds its input
        world.clock.ticks += 61
        assert not loop.work_once()
        zos.finish(run)
        assert not loop.work_once() and zos.data.keys() > {OTHERS}  # not again within a minute
        world.clock.ticks += 61
        assert not loop.work_once() and world.store.agree("ana", again) is Yes.STARTED
    assert set(zos.data) == {OTHERS} and (world.route == "data_sets" or not zos.spool)
    assert told_end(world.read(task_id)) == (
        "Stopped on request. No further job is sent. No version was tested to a finding.")


def test_what_could_not_be_cleaned_after_a_run_is_cleaned_a_minute_later(world, zos, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(Loop, "_tidy", lambda *_: None)  # as when the connection is lost there
        world.play("CONST 6")
    assert set(zos.data) != {OTHERS}
    world.clock.ticks += 61
    with world.loop(Scripted("SUM")) as loop:
        assert not loop.work_once() and set(zos.data) == {OTHERS}


@pytest.mark.parametrize("refused", [False, True], ids=["an error", "refused by z/OS"])
def test_runs_that_cannot_be_cleaned_do_not_keep_the_others_from_it(tmp_path, zos, monkeypatch, refused):
    world, clear = World(tmp_path / "w", zos), loops.RunSession.clear
    with monkeypatch.context() as patch:
        patch.setattr(Loop, "_tidy", lambda *_: None)
        patch.setattr(Loop, "_look_after", lambda *_, **__: True)
        for owner in ("ana", "bob", "dan", "eve"):
            world.play("ABEND", owner=owner)

    def broken(at, run):
        if run.id in zos.ours[:3]:
            raise UpstreamError("words of a server")
        return clear(at, run)
    if refused:  # after that a session sends no other deletion
        zos.replies |= {f"DELE '{PREFIX}.{run}.IN'": "550 DELE fails: User not authorized." for run in zos.ours[:3]}
    else:
        monkeypatch.setattr(loops.RunSession, "clear", broken)
    with world.loop(Scripted("SUM")) as loop:
        for _ in range(2):
            world.clock.ticks += 61
            loop.work_once()
    assert {name.split(".")[2] for name in set(zos.data) - {OTHERS}} == set(zos.ours[:3])


@program("SNOOPS INTO OUT")
def _(step):
    step.out(*[line for name, (_, lines) in sorted(step.data.items()) if name.endswith(".IN") and step.path not in name for line in lines])
    return 0


@pytest.mark.parametrize("snoop", ["SNOOPS AGAIN", "SNOOPS INTO OUT"])
@pytest.mark.parametrize("goes_on", [True, False], ids=["the run hangs", "the run ended"])
def test_input_that_is_held_back_and_could_not_be_deleted_does_not_reach_the_model(world, zos, snoop, goes_on):
    """Nor does it reach that of another user with the same input held back."""
    held = replace(HELD, input=("7700177", "0"), output=("7700177",))
    if goes_on:
        execute = zos.execute
        zos.execute = lambda *job: (zos.start if len(zos.ours) == 2 else execute)(*job)
    else:
        sticking(zos, 1)
    first, _ = world.play("CONST 6", tests=(SHOWN, held))
    assert first.end is (End.NOT_KNOWN if goes_on else End.STOPPED) and f"{PREFIX}.{zos.ours[1]}.IN" in told_end(first)
    done, model = world.play(snoop, "SUM", tests=(SHOWN, held), owner="bob")
    assert "7700177" in done.runs[0].evidence.said + done.runs[0].evidence.output
    assert "What the program wrote is not shown, because input of a test that is held back" in model.prompts[1].user
    assert not [prompt for prompt in model.prompts if "7700177" in prompt.user + prompt.system] and done.end is End.PASSES


@pytest.mark.parametrize("held_input, told", [((), True), (("",), False)], ids=["no line", "one blank line"])
def test_only_an_input_with_lines_is_kept_from_another_task(world, zos, held_input, told):
    """Without a line there is nothing to hold back, and it is the same for everybody. One blank line is a record like any other."""
    tests = (SHOWN, replace(HELD, input=held_input, output=("0",)))
    sticking(zos, 1)
    first, _ = world.play("SUM", tests=tests)
    assert [one.run for one in first.left] == [zos.ours[1]]
    _, model = world.play("RC 8", "SUM", tests=tests, owner="bob")
    assert ("IRX0006I Error" in model.prompts[1].user, "is not shown, because input" in model.prompts[1].user) == (told, not told)


@pytest.mark.parametrize("argument, told", [("", True), ("7700177", False)])
def test_an_argument_that_is_held_back_without_input_is_kept_from_its_own_task(world, zos, argument, told):
    """An earlier version of the program can have written it to a data set that is still there."""
    sticking(zos, 1)
    held = replace(HELD, input=(), output=("0",), argument=argument)
    _, model = world.play("7 IF HELD BACK", "RC 8", "SUM", tests=(SHOWN, held))
    assert ("IRX0006I Error" in model.prompts[2].user, "is not shown, because input" in model.prompts[2].user) == (told, not told)


@program("SUM-2")
def _(step):
    step.out(sum(step.numbers) - 2)
    return 0


@program("7 IF HELD BACK")
def _(step):
    step.out(6 if len(step.numbers) == 3 else 7)
    return 0


@pytest.mark.parametrize("answers", [("SUM-2", "SUM-1", "SUM"), ("CONST 6", "7 IF HELD BACK", "SUM")],
                         ids=["the text leaves it out", "the test is held back"])
def test_two_versions_have_the_same_finding_only_when_the_same_was_found(world, zos, answers):
    held = replace(HELD, input=("20", "1"), output=("21",))
    sticking(zos, 1)
    world.play("SUM", tests=(SHOWN, held))
    done, _ = world.play(*answers, tests=(SHOWN, held), owner="bob")
    assert (done.end, done.best) == (End.PASSES, 3)


def test_after_a_stop_no_job_is_sent(world, zos, monkeypatch):
    """The stop comes at the last moment, when the program is written and the job is next."""
    model, task_id = Scripted("SUM"), world.task()
    write = loops.RunSession.write

    def stopped(self, *args):
        write(self, *args)
        assert world.store.stop("ana") and not world.store.stop("bob")
    monkeypatch.setattr(loops.RunSession, "write", stopped)
    with world.loop(model) as loop:
        assert loop.work_once()
    done = world.read(task_id)
    assert (done.end, zos.ours) == (End.BY_USER, [])
    assert told_end(done) == "Stopped on request. No further job is sent. No version was tested to a finding."


# A process that ends anywhere


class Killed:
    """SIGKILL to its own process after the nth store write or submit."""

    def __init__(self, at):
        self.at, self.count = at, 0

    def event(self):
        self.count += 1
        if self.count == self.at:
            os.kill(os.getpid(), signal.SIGKILL)

    def into(self, monkeypatch):
        put, writing = ftplib.FTP.putcmd, TaskStore._writing

        def putcmd(ftp, line):
            put(ftp, line)
            if line == STOR_JOB:
                self.event()

        @contextlib.contextmanager
        def written(store):
            with writing(store) as db:
                yield db
            self.event()
        monkeypatch.setattr(ftplib.FTP, "putcmd", putcmd)
        monkeypatch.setattr(TaskStore, "_writing", written)


def work_in_child(world, monkeypatch, killed):
    """Work on the store in a process of its own; how it ended."""
    child = os.fork()
    if child == 0:
        try:
            killed.into(monkeypatch)
            with world.loop(Scripted("SUM"), world.open()) as loop:
                loop.work_once()
        finally:
            os._exit(0)
    return os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])


@pytest.mark.filterwarnings("ignore:.*use of fork:DeprecationWarning")
def test_a_worker_killed_after_any_step_never_sends_a_run_twice_or_leaves_something(tmp_path, zos, monkeypatch, world):
    """One process for each step of a task with two runs, so this takes a few seconds."""
    ends, codes = [], []
    while not codes or codes[-1]:
        zos.reset()
        now = World(tmp_path / f"{len(codes)}", zos, world.route)
        now.task()
        codes.append(work_in_child(now, monkeypatch, Killed(len(codes) + 1)))
        with now.loop(Scripted("SUM")) as loop:
            assert loop.work_once() == bool(codes[-1]) or now.store.find("ana").end
            assert loop.clean(within_s=60)
        ends.append(now.store.find("ana").end)
        assert once(zos) and ends[-1] in (End.PASSES, End.NOT_KNOWN)
        assert ends[-1] is End.NOT_KNOWN or (set(zos.data) == {OTHERS} and (world.route == "data_sets" or not zos.spool)), len(codes)
        now.store.close()
    assert set(codes[:-1]) == {-signal.SIGKILL} and len(codes) > 12
    assert ends[0] is ends[-1] is End.PASSES and End.NOT_KNOWN in ends


def test_a_full_disk_stops_the_work_and_nothing_is_done_that_is_not_stored(world, zos, monkeypatch):
    """The engine's own refusal at every write of a task, until there is space again."""
    task_id, model = world.task(), Scripted("SUM-1", "SUM")
    pragma = world.store._db.execute
    full = attempts = 0
    writing = TaskStore._writing

    @contextlib.contextmanager
    def short(store):
        nonlocal full, attempts
        with writing(store) as db:
            yield db
            attempts += 1
            if attempts % 3 == 1:  # not always the same act, and each works when it is tried again
                full += 1
                pages = pragma("PRAGMA page_count").fetchone()[0]
                pragma(f"PRAGMA max_page_count={pages}")
                try:
                    db.execute("INSERT INTO meta VALUES ('x', zeroblob(1000000))")
                finally:
                    pragma("PRAGMA max_page_count=1000000")
    monkeypatch.setattr(TaskStore, "_writing", short)
    with world.loop(model) as loop:
        for _ in range(200):
            try:
                loop.work_once()
                break
            except sqlite3.OperationalError as exc:
                assert "full" in str(exc)
    done = world.read(task_id)
    assert done.end in (End.PASSES, End.NOT_KNOWN) and once(zos) and full > 3


@pytest.mark.parametrize("at, end, words, sent", [("clear", End.STOPPED, "an error of this service ended the task", 0),
                                                  ("look", End.NOT_KNOWN, "no end of it was seen", 1)],
                         ids=["before a job", "while a job runs"])
def test_an_error_that_nothing_expects_ends_its_own_task_only(tmp_path, zos, monkeypatch, capfd, at, end, words, sent):
    world, real = World(tmp_path / "w", zos), getattr(loops.RunSession, at)
    task_id = world.task()
    world.task("bob")

    def broken(session, run, *rest):
        if run.id in {row[0] for row in world.store._db.execute("SELECT id FROM run WHERE task = ?", (task_id,))}:
            raise KeyError("a line of the program")
        return real(session, run, *rest)
    monkeypatch.setattr(loops.RunSession, at, broken)
    with world.loop(Scripted("SUM")) as loop:
        assert [loop.work_once(), loop.work_once(), loop.work_once()] == [True, True, False]
    ended = world.store.find("ana")
    assert (ended.end, ended.why, ended.jobs) == (end, Why.FAULT, sent) and words in told_end(ended)
    assert world.store.find("bob").end is End.PASSES
    log = capfd.readouterr().err
    assert "ended by an unexpected error=KeyError at test_coding_loop.py:" in log and "a line of the program" not in log


def test_two_tasks_of_two_users_do_not_mix_and_a_store_has_one_worker(world, zos):
    world.task("ana")
    world.task("bob", tests=(replace(SHOWN, input=("7",), output=("7",)), HELD))
    assert [world.store.before(world.store.find(owner).id) for owner in ("ana", "bob")] == [0, 1]
    with world.loop(Scripted("SUM")) as loop:
        with pytest.raises(WorkerHeld), world.open().work():
            pass
        assert [loop.work_once(), loop.work_once(), loop.work_once()] == [True, True, False]
    first, second = (world.store.find(owner) for owner in ("ana", "bob"))
    assert [(done.end, done.runs[0].evidence.output) for done in (first, second)] == [(End.PASSES, ("6",)), (End.PASSES, ("7",))]
    assert once(zos) and len(zos.ours) == 4


@pytest.fixture
def store(tmp_path, zos):
    return World(tmp_path / "w", zos, limits=Limits(tasks_a_day=2))


def test_a_yes_counts_once_and_only_for_what_was_shown(store):
    one, two, three = (store.propose(request=request) for request in ("one", "two", "three"))
    yes = store.store.agree
    assert yes("ana", Agreement.propose("SYSA", "rexx", "one", (SHOWN, replace(HELD, return_code=4)), store.limits).code) is Yes.UNKNOWN
    assert (yes("ana", one), yes("ana", one), yes("ana", two)) == (Yes.STARTED, Yes.ALREADY, Yes.TOO_MANY_NOW)
    with store.store.work() as work:
        work.end(work.next(), End.BY_USER)
        assert yes("ana", two) is Yes.STARTED
        work.end(work.next(), End.BY_USER)
    # A deleted one still counts for its day. Everybody may delete what was agreed to, and nobody else a proposal.
    assert [store.store.delete("bob", code) for code in (one, one, three)] == [Delete.DONE, Delete.UNKNOWN, Delete.UNKNOWN]
    assert yes("ana", three) is Yes.TOO_MANY_TODAY
    store.clock.ticks += 86401
    assert yes("ana", three) is Yes.STARTED


def test_the_same_proposal_waits_once_and_only_the_newest_ones_wait(store):
    codes = [store.propose(request=f"r{n}") for n in (0, 1, 2, 3, 4, 1, 5)]
    waiting = [one.code for one in store.store.newest("ana", 99, mine=True)]
    assert waiting == [codes[-1], codes[1], codes[4], codes[3], codes[2]] and store.store.agree("ana", codes[0]) is Yes.UNKNOWN
    # One that was agreed to before is proposed anew, and needs a yes of its own.
    assert store.store.agree("ana", codes[1]) is Yes.STARTED
    store.propose(request="r1")
    assert [one.state for one in store.store.newest("ana", 99, mine=True) if one.code == codes[1]] == ["proposed", "working"]
    assert store.store.find("ana", codes[1]).state == "working" and store.store.agree("ana", codes[1]) is Yes.TOO_MANY_NOW


@pytest.mark.parametrize("sql", [
    "UPDATE task SET state = 'proposed', result = NULL, agreed = NULL", "UPDATE task SET result = 'not_known'",
    "UPDATE version SET program = 'x'", "UPDATE version SET finding = 'x'", "UPDATE run SET evidence = '{}'",
    "UPDATE run SET sent = NULL", "UPDATE run SET sent = 1", "UPDATE run SET number = 'JOB1'", "UPDATE call SET made = 1"])
def test_what_was_agreed_sent_or_seen_cannot_be_changed_in_the_database(store, sql):
    done, _ = store.play("SUM")
    with pytest.raises(sqlite3.IntegrityError):
        store.store._db.execute(sql)
    assert store.read(done.id) == done


@pytest.mark.parametrize("change", ["agreement = '{}'", "checksum = 'x'", "owner = 'bob'"])
def test_an_agreement_cannot_change_while_its_task_is_at_work(store, change):
    task_id = store.task()
    with pytest.raises(sqlite3.IntegrityError):
        store.store._db.execute(f"UPDATE task SET {change}")
    assert store.read(task_id).agreement.tests == (SHOWN, HELD)


def test_an_agreement_changed_behind_the_database_ends_the_task(store, zos):
    task_id = store.task()
    with contextlib.closing(sqlite3.connect(store.tmp_path / "tasks.sqlite3")) as db:
        db.execute("DROP TRIGGER agreement_fixed")
        db.execute("UPDATE task SET agreement = replace(agreement, '\"6\"', '\"5\"')")
        db.commit()
    with store.loop(Scripted("SUM-1")) as loop:
        assert loop.work_once() and not loop.work_once()
    assert store.store._db.execute("SELECT result, why FROM task WHERE id = ?", (task_id,)).fetchone()[:] == (
        "stopped", "other_agreement")
    assert zos.ours == []


def test_a_clock_that_goes_back_gives_no_task_more_time_or_keeps_it_longer(store, zos):
    zos.lost = True
    done, _ = store.play("SUM")
    assert done.end is End.NOT_KNOWN
    before = store.store.now()
    store.clock.wall -= 90 * 86400
    store.store.close()
    store.store = store.open()
    assert store.store.now() >= before - 120
    assert store.store.purge() == 0
    store.clock.ticks += 31 * 86400
    assert store.store.purge() == 1
    assert store.store.find("ana") is None
    assert [store.store._db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in ("call", "version", "run")] == [0] * 3


def test_a_store_of_another_version_is_refused_unchanged(store):
    store.store._db.execute("UPDATE meta SET value = '1'")
    with pytest.raises(StoreSchemaError):
        store.open()


def test_a_store_that_is_older_than_the_listings_gets_a_place_for_them(store):
    store.store._db.execute("DROP TABLE listing")
    assert store.open().listing("x", 1) is None


def test_a_part_that_is_not_compared_hides_itself_and_nothing_else():
    test = AgreedTest("A", (), ("RUN 2026-01-01 OK", "TOTAL 6"), not_compared=(NotCompared(5, 14, 1),))

    def fault(*output, code=0):
        found = compare(test, Evidence(Ran.ENDED, code, output))
        return found and found.text
    assert fault("RUN 2026-12-24 OK  ", "TOTAL 6") is None
    assert fault("RUN 2026-12-24 KO", "TOTAL 6") == (
        'Test A: line 1 of OUT is "RUN            KO", and "RUN            OK" was agreed.')
    assert fault("RUN 2026-12-24 OK") == 'Test A: line 2 of OUT is missing, and "TOTAL 6" was agreed.'
    assert fault("RUN 2026-12-24 OK", "TOTAL 6", "") == 'Test A: line 3 of OUT is "", and missing was agreed.'


@pytest.mark.parametrize("tests, words", [
    ((SHOWN, replace(HELD, shown=True)), "at least one held back"),
    ((SHOWN, replace(HELD, name="A")), "same name"),
    ((replace(SHOWN, name="A held back"), HELD), "test 1: its name must not say"),
    ((SHOWN, replace(HELD, return_code=3)), "return code must be one of"),
    ((replace(SHOWN, argument="A',TIME=1440"), HELD), "test 1: its argument"),
    ((replace(SHOWN, argument="&SYSUID"), HELD), "test 1: its argument"),
    ((replace(SHOWN, input=("x" * 81,)), HELD), "test 1: line 1 of its input is longer than 80"),
    ((replace(SHOWN, not_compared=(NotCompared(1, 133),)), HELD), "nothing of its expected output is compared"),
    ((replace(SHOWN, output=()), HELD), "no shown test expects an output"),
    ((SHOWN, replace(HELD, output=SHOWN.output)), "every test expects the same result"),
    ((SHOWN, replace(HELD, input=SHOWN.input)), "test 2 is held back and has the input and argument of test 1"),
    ((SHOWN, AgreedTest("C", ("7",), ("7",)), replace(HELD, output=("7",))), "another result than every shown one"),
])
def test_what_cannot_be_run_or_judged_is_no_agreement(tests, words):
    with pytest.raises(NotUsable, match=re.escape(words)):
        Agreement.propose("SYSA", "rexx", "r", tests, Limits())


@pytest.mark.parametrize("tests, words", [
    ((replace(SHOWN, output=()), replace(HELD, output=())), "a program that writes nothing would pass"),
    ((SHOWN, replace(HELD, output=SHOWN.output)), "always writes the expected output of test 1 would pass"),
])
def test_an_agreement_is_put_to_programs_that_do_no_work_by_the_judge_of_the_real_runs(tests, words):
    with pytest.raises(NotUsable, match=re.escape(words)):
        Agreement("SYSA", "rexx", "r", tests, 6, 40, 8, 30).probe()


# A proposal as it is written and shown


def written(tests, request="Add."):
    return "\n".join(proposal.write(Agreement("SYSA", "rexx", request, tuple(tests), 6, 40, 8, 30))[1:])


def test_what_is_shown_reads_back_as_the_same_request_and_tests():
    """Generated from what makes a line hard to tell from the form's own ones. A request that seems to hold a test is none."""
    rng, agreed = random.Random(20261225), 0
    lines = ["", " ", "|", "| x", "tests:", "test A", "input:", "output: none", "return code: 4", "```", "~~~ rexx", "  x  y", "x: y", "none"]

    def some(most):
        return tuple(rng.choice(lines).rstrip() for _ in range(rng.randint(0, most)))
    for _ in range(1000):
        tests = tuple(AgreedTest(rng.choice(["A", "input", "a  b_c-1", "held", "none", "7"]), some(4), some(4),
                                 rng.choice([0, 4, 20]), rng.random() < 0.5, rng.choice(["", "x", "|", "a: b", "none", "held back"]),
                                 tuple(NotCompared(first, first + rng.randint(0, 9), rng.choice([None, 1, 12]))
                                       for first in rng.sample(range(1, 120), rng.randint(0, 2))))
                      for _ in range(rng.randint(1, 5)))
        said = [*some(3), "Do it.", *some(3), "end"]
        request = "\n".join(line for line in said if not line.startswith(("`", "~")))
        with contextlib.suppress(NotUsable):
            check_request(request)
            assert proposal.read(written(tests, request)) == (request.strip("\n"), tests)
            agreed += 1
    assert agreed > 300


@pytest.mark.parametrize("text", [
    "Add.\n\n```\nTests: \nTEST a, Held Back:\nInput:\n  | 1 \n\n|\noutput: NONE\n```",
    "```text\nAdd.\n**The tests**\ntest a: hold it back\noutput: none\nreturn code: 0\ninput:\n| 1\n|\n```",
    "Add.\N{RIGHT-TO-LEFT MARK}\r\ntests:\r\ntest\xa0a,\N{LEFT-TO-RIGHT MARK} held back\r\ninput:\r\n| 1\r\n|\r\noutput: none\r\n"],
    ids=["another case and blanks", "all in a code block", "marks of the writing direction"])
def test_what_a_person_writes_by_hand_is_read_too(text):
    assert proposal.read(text) == ("Add.", (AgreedTest("a", (" 1", ""), (), shown=False),))


@pytest.mark.parametrize("tests, words", [
    ("input:\n|SECRET", "line 1 of the tests stands before the first test"),
    ("test A\n|SECRET", "line 2 of the tests has a | before it, and stands under no"),
    ("test A\nSECRET", "line 2 of the tests cannot be read"),
    ("test A\ninput: none\ninput:\n|SECRET", "line 3 of the tests cannot be read, or says something a second time"),
    ("test A\ninput: none\n|SECRET", "line 3 of the tests has a | before it"),
    ("test A\ninput:\noutput:\n|SECRET", "test 1 has no input. If that is right, write: input: none"),
])
def test_tests_that_cannot_be_read_are_refused_with_their_line_and_without_its_content(tests, words):
    with pytest.raises(NotUsable, match=re.escape(words)) as refused:
        proposal.read(f"Add.\ntests:\n{tests}")
    assert "SECRET" not in str(refused.value)


@pytest.mark.parametrize("request_text", [
    "Test each number in IN.\nInput:\none number a line\nOutput: YES or NO\nReturn code: 8 for a word\nCount the jobs that are held, and give back their names.",
    "Write this table, as the tests of last year have it:\n| 4 | warning |\n| 8 | error |",
    "Change this:\n```\n/* Test: all of IN */\nsay 'Test:' x ,\n  || y\n```"], ids=["headings", "a table", "a program"])
def test_a_request_in_ones_own_words_is_not_taken_for_a_test(request_text):
    check_request(request_text)
    assert proposal.read(request_text) == (request_text, None)


@pytest.mark.parametrize("text, starts", [
    ("say 1 /* ADDRESS TSO */", "IRXJCL"), ("/* 1\nADDRESS TSO */", "IRXJCL"), ("/* x */ address tso\n'LISTC'", "IKJEFT1B"), ("Address 'TSO' 'LISTC'", "IKJEFT1B"),
    ("x = outtrap('l.')", "IKJEFT1B"), ("my.msg(1)", "IRXJCL"), ("x = mvsvar('SYSNAME')", "IRXJCL")])
def test_the_text_of_a_rexx_program_decides_what_starts_it(text, starts):
    rexx = language("rexx")
    assert rexx.call(rexx.start(["/* REXX */", *text.split("\n")]), "") == (starts, {"IRXJCL": "PROGRAM", "IKJEFT1B": "%PROGRAM"}[starts])


@pytest.mark.parametrize("spoken, start, lines", [
    ("rexx", "IKJEFT1B %PROGRAM @ARGUMENT@", ("//GO       EXEC PGM=IKJEFT1B,REGION=64M,TIME=(0,30),", "//             PARM='%PROGRAM A b(c)-'")),
    # A sign at the end of a line that TSO reads would join it with the next one, but for the comment.
    ("clist", "IKJEFT01 PROFILE MSGID", ("//GO       EXEC PGM=IKJEFT01,REGION=64M,TIME=(0,30),", "//             PARM='PROFILE MSGID'", "%PROGRAM A b(c)- /* */"))])
def test_the_argument_and_how_a_program_is_started_reach_the_job(tmp_path, zos, spoken, start, lines):
    jcl = World(tmp_path / "w", zos).runs().jcl("J00A0000", "0" * 16, Trial(language(spoken), (), start, argument="A b(c)-"))
    assert set(lines) <= set(jcl)


def test_what_tso_does_not_take_of_a_clist_is_told_once_with_its_statement():
    """TSO/E goes on behind most of it, and the program can end with 0. It counts the lines of the text, blank ones and comments too."""
    program = ("PROC 0", "", "/* COUNT */", "DO UNTIL &N", "  NOSUCHCM X", "  SET N = &IN + 1", "END")
    unknown = "IKJ56479I COMMAND NOSUCHCM NOT FOUND OR REXX IDENTIFIER IS MISSING+"
    said = ["1READY", " %PROGRAM  /* */", " IKJ56526I STMT 4 - INVALID   KEYWORD - &N", "           ITS OWN LINE", unknown, f" {unknown}", " SET N = ABC + 1",
            " IKJ56545I THIS STATEMENT HAS AN EXPRESSION WITH A CHARACTER DATA ITEM USED NUMERICALLY", " IKJ56621I INVALID COMMAND NAME SYNTAX"]
    fine = ["IKJ58503I DATA SET 'DEMO.NONE' NOT IN CATALOG", "IT SAID IKJ56526I STMT 4 - INVALID KEYWORD - &N", ">IKJ56526I", "READY", "END"]

    def refused_part(lines):
        return list(language("clist").refused_part(types.SimpleNamespace(path="", program=program, whole=lambda kind: lines if kind == "SAID" else ())))

    assert refused_part(fine) == []
    assert refused_part([*said, *fine]) == [
        "Line 4: DO UNTIL &N", "  IKJ56526I STMT 4 - INVALID KEYWORD - &N", unknown, "SET N = ABC + 1",
        "  IKJ56545I THIS STATEMENT HAS AN EXPRESSION WITH A CHARACTER DATA ITEM USED NUMERICALLY", "IKJ56621I INVALID COMMAND NAME SYNTAX"]
    # Not one of the test's argument, a list of options, an abend, one of the user, or a command's own.
    counting = [479, 500, 549, 550, 584, 621, 623]
    assert [number for number in (*counting, 529, 546, 551, 641, 644, 701) if refused_part([f" IKJ56{number}I X"])] == counting


def test_a_clist_that_tso_would_read_otherwise_than_it_stands_is_refused_before_a_job():
    fault = language("clist").fault
    fine = ["/* COUNTS */", "PROC 0", f"WRITE {'X' * 66}      ", f"SET X = 1 /* REXX {'X' * 60} */", "PROFILE MSGID /* NOT PROFILE NOMSGID */"]
    fine += ["WRITE IT SAID IKJ56500I COMMAND ABC NOT FOUND", "WRITE IKJ56529I IS NOT READ", "WRITE &MSG", "PROFILE +", "  MSGID"]
    assert fault(fine) is fault(language("clist").copies) is None
    told = fault(["/* rexx */", f"WRITE {'X' * 66}Y", "  prof PREFIX(DEMO) nomsgid"])
    assert told.startswith("The program was not run. Line 1: ") and [told.count(f"Line {n}: ") for n in (1, 2, 3)] == [1, 1, 1]
    assert all(word in told for word in ("REXX", "column 72", "NOMSGID"))
    # Switched off in fewer letters or behind the end of a line, and a line of its own that TSO/E's messages look like.
    for wrong, word in ((["PROFILE NOMS"], "NOMSGID"), (["PROF + /* QUIET */", "  NOMSG"], "NOMSGID"), (["WRITE IKJ56500I COMMAND &C NOT FOUND"], "WRITE"),
                        (["IF &RC > 0 THEN +", "  writenr &str( ikj56526i STMT 4)"], "WRITE")):
        assert word in (told := fault(["PROC 0", *wrong])) and told.startswith("The program was not run. Line 2: "), wrong


def test_the_check_of_a_clist_takes_time_only_in_step_with_its_length():
    """Nothing else runs in the connector meanwhile. A search that began again at each such word took 40 seconds for this one statement."""
    statement = ["PROF " * 14 + "+"] * 3400
    started = time.process_time()
    assert language("clist").fault(["PROC 0", *statement, "MSGID"]) is None
    assert "NOMSGID" in language("clist").fault(["PROC 0", *statement, "NOMSGID"])
    assert time.process_time() - started < 5


@program("SHOWS A MESSAGE")
def _(step):
    return step.said("IKJ56500I COMMAND ABC NOT FOUND") or right(step)


@program("SPEAKS OF A MESSAGE")
def _(step):
    return step.said("IT SAID IKJ56500I COMMAND ABC NOT FOUND") or right(step)


@program("GOES ON, LATE")
def _(step):
    return step.said(*["X"] * OUTPUT_LINES_KEPT, MESSAGE) or right(step)


@program("GOES ON, TOO LATE")
def _(step):
    return step.said(*["X" * 132] * 16_000, MESSAGE) or right(step)


@program("WRITES RECORDS TOO")
def _(step):
    return step.said("\x00\x12\x34\x5c PACKED", "\x00" * 80, "\x9f" * 80, from_ebcdic(b"TEXT 1 IN ASCII")) or right(step)


MESSAGE = "IKJ56526I STMT 2 - INVALID KEYWORD - ON"
NOT_SEEN = ("Test A: the data set {}, in which the system says what it refuses, {}. So nobody can tell whether the system refused a part of the program, "
            "and the test does not pass, whatever the result. {}")


@pytest.mark.parametrize("name, finding, told", [
    ("GOES ON, LATE", f"  Line 2: GOES ON, LATE\n    {MESSAGE}\n", "ended, and a message says that a part of it was refused"),
    ("GOES ON, TOO LATE", NOT_SEEN.format("SAID", "is longer than the 2 MB that are read of it", "The program must write less, or be shorter."),
     "ended, and nobody can tell whether a part of it was refused"),
], ids=["behind the lines of an output", "behind what is read of a data set"])
def test_no_program_passes_when_the_systems_word_against_it_is_hard_to_find(world, tmp_path, zos, name, finding, told):
    done, _ = World(tmp_path / "c", zos, world.route, language="clist").play(*(f"```clist\nPROC 0\n{one}\n```" for one in (name, "SUM")))
    assert (done.end, done.best) == (End.PASSES, 2) and finding in done.versions[0].finding
    assert evidence(done, done.versions[0])[0].startswith(f"A: {told} (")


def test_a_right_program_passes_that_writes_what_is_no_text_beside_the_systems_messages(tmp_path, zos):
    done, _ = World(tmp_path / "w", zos, language="clist").play("```clist\nPROC 0\nWRITES RECORDS TOO\n```")
    assert (done.end, done.best) == (End.PASSES, 1)


def test_a_line_of_a_clist_that_looks_like_a_message_is_not_told_as_the_systems_word_and_the_next_version_can_pass(tmp_path, zos):
    done, _ = World(tmp_path / "w", zos, language="clist").play(*(f"```clist\nPROC 0\n{name} A MESSAGE\n```" for name in ("SHOWS", "SPEAKS OF")))
    assert (done.end, done.best) == (End.PASSES, 2) and done.versions[0].finding == (
        "Test A: the system refused a part of the program, or the program wrote a line that begins like the system's message on that. The two look "
        "alike, so the test does not pass, whatever the result.\nIt wrote with WRITE, or the system wrote for it:\n  IKJ56500I COMMAND ABC NOT FOUND\n"
        "If the line is the program's own, put a word in front of it.")


ONE = "//@JOB@ JOB (1),'@ID@',MSGCLASS=X"


@pytest.mark.parametrize("route, behind, line, words", [
    ("data_sets", "\n//*MAIN FAILURE=CANCEL", None, None),
    ("data_sets", "\n//*MAIN CLASS=A,\n//*FAILURE=CANCEL", None, None),
    ("data_sets", "", 1, "FAILURE=CANCEL"),
    ("data_sets", "\n//*MAIN FAILURE=RESTART", 2, "FAILURE=CANCEL"),
    ("data_sets", "\n//* MAIN FAILURE=CANCEL", 2, "FAILURE=CANCEL"),
    ("data_sets", "\n//*MAIN FAILURE=CANCEL\n//*MAIN FAILURE=RESTART", 3, "FAILURE=CANCEL"),
    ("data_sets", ",\n//             COND=(4,LT)\n//*MAIN FAILURE=CANCEL", 2, "COND"),
    ("spool", "\n//* MSGLEVEL=(1,1)\n//*MAIN FAILURE=CANCEL", 1, "MSGLEVEL"),
    ("spool", ",\n//             MSGLEVEL=(1,0)\n//*MAIN FAILURE=CANCEL", 2, "MSGLEVEL"),
    ("spool", ",\n//             MSGLEVEL=(1,1)\n//*MAIN FAILURE=CANCEL", None, None),
])
def test_no_job_statement_may_start_a_program_twice_or_lose_its_result(tmp_path, zos, route, behind, line, words):
    with pytest.raises(JobStatementError, match=words) if words else contextlib.nullcontext() as refused:
        World(tmp_path / "w", zos, route).runs(ONE + behind)
    assert line is None or refused.value.line == line


# Another connection


class Stating:
    """No FTP, and it states how a job ended: held in memory, its jobs run at the submit. A job in `waiting` has not ended."""

    usable, system = True, "SYSA"

    def __init__(self):
        self.data, self.jobs, self.codes, self.waiting, self.breaks, self.seen = {}, [], {}, False, False, {}

    def write(self, name, lines):
        self.data[name] = ("WORK01", list(lines))

    def read(self, name, _max_bytes):
        return self.data[name][1]

    def each_line(self, name, on_line, _max_bytes):
        return Read.WHOLE if all(map(on_line, self.data[name][1])) else Read.CUT

    def under(self, path):
        return [name for name in self.data if name.startswith(f"{path}.")], True

    def delete(self, name):
        return self.data.pop(name, None) is not None

    def submit(self, lines):
        self.jobs.append(lines)
        path = f"{PREFIX}.{re.search(r"'(J\w{7})'", lines[0])[1]}"
        number = f"JOB{len(self.jobs):05}"
        name, code = self.data[f"{path}.SRC"][1][1], None
        if self.breaks:
            pass
        elif name.startswith("REFUSED"):
            self.data[f"{path}.NOTES"] = ("WORK01", [f"ERROR IN LINE 2: {name}"])
        elif f"PARM='ROSETTA {self.system} " in "".join(lines):
            code = PROGRAMS[name](Step(self, path, "", self.data))
        self.codes[number] = lines[0][2:].split()[0], code
        return number

    def find(self, name, job_id, within_s=0.0):
        return None

    def spool_job(self, number, name):
        if self.codes[number][0] != name:
            raise NotOurs
        self.seen[number] = not self.waiting
        return SpoolJob(number, "ACTIVE" if self.waiting else "OUTPUT", str(self.codes[number][1]), {})

    def back_to_data_sets(self):
        pass

    close = back_to_data_sets


class Stated:
    """The proof for it: no step of the job writes anything down."""

    frame = Frame("stated.jcl", "//WHERE    EXEC PGM=IRXJCL,\n//             PARM='ROSETTA @SYSNAME@ @ID@ @NONCE@'\n@MAKE@\n@RUN@\n")

    def look(self, at, run, trial):
        try:
            job = at.job(run)
        except NotOurs:
            return Evidence(Ran.NOT_KNOWN, unknown=Unknown.NO_OUTPUT)
        if job is None or not job.ended:
            return None
        if at._at().system != at.sysname:
            return Evidence(Ran.ELSEWHERE, system=at._at().system)
        left = types.SimpleNamespace(data_set=lambda kind: at.data_set(run, kind, 9) if kind in at.kinds(run) else (), program=trial.program, steps=(),
                                     whole=lambda kind: at.all_of(run, kind)[0] if kind in at.kinds(run) else ())
        if job.completion == "None":
            said = tuple(trial.language.refused(left))
            return Evidence(Ran.REFUSED if said else Ran.NOT_STARTED, said=said)
        if at.changed(run, at.kinds(run), trial):
            return Evidence(Ran.CHANGED)
        code = int(job.completion) if job.completion.isdigit() else None
        if code is not None and (said := tuple(trial.language.refused_part(left))):
            return Evidence(Ran.REFUSED, code, said=said)
        return Evidence(Ran.ABNORMAL if code is None else Ran.ENDED, code, tuple(at.data_set(run, "OUT", OUTPUT_LINES_KEPT)),
                        tuple(trial.language.ended(left, code)))

    def ended(self, at, run):
        job = at.job(run)
        return job is not None and job.ended

    def drop(self, at, run):
        pass


def stating(world, system, connect=None):
    return RunJobs(world.runs().system, connect or (lambda _: system), PREFIX, "SYSA", [language(world.language)], Stated())


def test_another_connection_with_its_own_proof_needs_nothing_else(tmp_path, zos):
    world, system, opened, waits = World(tmp_path / "w", zos), Stating(), [], []

    def connect(_):
        opened.append(1)
        if len(opened) < 3:  # it is tried again, after a longer wait each time
            raise NoSession if len(opened) == 1 else Refused(Reason.NO_SESSION)
        return system

    def sleep(seconds):
        waits.append(seconds)
        world.clock.sleep(seconds)
    task_id, model = world.task(), Scripted("RC 3", "SUM-1", "SUM")
    with world.store.work() as work:
        assert Loop(work, stating(world, system, connect), model, sleep=sleep).work_once()
    done = world.read(task_id)
    assert (done.end, done.best, len(system.jobs), system.data, zos.commands, waits[:2]) == (End.PASSES, 3, 4, {}, [], [8.0, 32.0])
    assert not any(line.startswith("ROSETTA") for job in system.jobs for line in job)


@pytest.fixture
def made(monkeypatch):
    """MADE is a language of both tables."""
    monkeypatch.setitem(LANGUAGES, "made", ("data_sets", "spool"))
    monkeypatch.setitem(KNOWN, "made", MADE)


MISSING = "//NONE     DD DISP=SHR,DSN=DEMO.NONE"


def in_jcl(name):
    """A program of these tests as a step, with the data sets of its run. One that is refused names a data set that is not there."""
    return (f"//ONLY     EXEC PGM=PROGRAM,PARM='{name}'", "//IN       DD DSN=&IN,DISP=SHR", "//OUT      DD DSN=&OUT,DISP=OLD",
            *([MISSING] if name == "REFUSED" else []))


# How a test writes the program of a name in each language.
WRITTEN = {"rexx": lambda name: ("/* REXX */", name), "hlasm": lambda name: ("* HLASM", name, " END"), "jcl": in_jcl, "clist": lambda name: ("PROC 0", name),
           "cobol": lambda name: ("      * COBOL", name), "c": lambda name: ("/* C */", name),
           "java": lambda name: ("// Java", name, "public class Adds {}"), "made": lambda name: ("* MADE", name)}
# The languages in which the system does not do it: refuse a program before it runs, or a part of it and go on, or say what it lacks.
NEVER = {"refused": ("rexx", "clist"), "refused in part": ("rexx", "hlasm", "jcl", "cobol", "java", "c"),
         "the system lacks something": ("rexx", "hlasm", "jcl", "clist", "cobol", "c", "made")}
# What a language says first of an end, by the return code: MADE of one that was not good, JCL of every one.
SAYS = {("made", 3): "{code} IN {name}", ("made", None): "{code} IN {name}", ("jcl", 0): "Every step ended with 0.",
        ("jcl", 3): "ONLY: return code 3", ("jcl", None): "ONLY: abnormal end, code S322"}
PROOFS = {"data_sets": DataSetMarks, "spool": SpoolMarks, "stated": Stated, "data_sets over z/OSMF": DataSetMarks, "spool over z/OSMF": SpoolMarks}
CASES = {
    "ended": ("SUM", Ran.ENDED, 0, 1), "long output": ("FILLS", Ran.ENDED, 0, OUTPUT_LINES_KEPT), "another code": ("RC 3", Ran.ENDED, 3, 1),
    "abnormal end": ("ABEND", Ran.ABNORMAL, None, 1), "changed input": ("OVERWRITES ITS INPUT", Ran.CHANGED, None, 0),
    "refused": ("REFUSED", Ran.REFUSED, None, 0), "refused in part": ("GOES ON", Ran.REFUSED, 0, 0),
    "no end yet": ("SUM", None, None, 0), "another run": ("SUM", Ran.NOT_KNOWN, None, 0),
    "another system": ("SUM", Ran.ELSEWHERE, None, 0), "a step before it broke off": ("SUM", Ran.NOT_STARTED, None, 0),
    "the system lacks something": ("LACKS", Ran.NOT_STARTED, None, 0)}


@pytest.mark.parametrize("spoken, route, case", [
    (spoken, route, case) for spoken, routes in (LANGUAGES | {"made": tuple(PROOFS)}).items() for route in routes for case in CASES
    if spoken not in NEVER.get(case, ())])
def test_every_proof_gives_what_the_comparison_relies_on_in_every_language(tmp_path, zos, made, start_zosmf, spoken, route, case):  # noqa: F811
    (name, ran, code, lines), proof = CASES[case], PROOFS[route]
    over = behind_zosmf(zos, start_zosmf)[1] if route.endswith("z/OSMF") else None
    world, system = World(tmp_path / "w", zos, "spool" if proof is SpoolMarks else "data_sets", language=spoken, zosmf=over), Stating()
    zos.lost = system.waiting = ran is None
    zos.system = system.system = "SYSB" if ran is Ran.ELSEWHERE else "SYSA"
    system.breaks = case == "a step before it broke off"
    zos.ends = dict.fromkeys(language(spoken).makes or ("OUT0",), "S80A") if system.breaks else {}
    jobs = stating(world, system) if proof is Stated else world.runs()
    assert type(jobs.proof) is proof
    program, run = WRITTEN[spoken](name), Run("J1AAAAAA", 1, 0, "0" * 16, 1.0, None, None, False)
    trial = Trial(language(spoken), program, language(spoken).start(program), SHOWN.input)
    with jobs.session(60) as at:
        at.write(run, trial)
        run = replace(run, number=at.submit(run, trial))
        if ran is Ran.NOT_KNOWN:  # what is there is of the run before this one
            another = {DataSetMarks: {"secret": "1" * 16}, SpoolMarks: {"id": "J2BBAAAA"}, Stated: {"id": "J2BBBBBB"}}  # one job name twice
            run = replace(run, **another[proof])
        found = at.look(run, trial) or Evidence(None)
    assert (found.ran, found.return_code, len(found.output)) == (ran, ANOTHER_CODE if code == 3 and proof is DataSetMarks else code, lines)
    made_there = [step for job in zos.spool.values() for step in language(spoken).makes if any(f" {step} - STEP WAS EXECUTED" in line for line in job.log)]
    assert ran is not Ran.ELSEWHERE or not made_there
    says = SAYS.get((spoken, code)) if ran in (Ran.ENDED, Ran.ABNORMAL) else None
    told = ran is Ran.REFUSED or name == "LACKS" or spoken in ("hlasm", "cobol", "c") and ran is Ran.ABNORMAL  # why it has no dump, or no message
    assert found.said[:1] == (says.format(code=found.return_code, name=name),) if says else bool(found.said) is told


ONCE_ONLY = Run("J1AAAAAA", 1, 0, "0" * 16, 1.0, None, None, False)


def seen(world, trial):
    """What is seen of one run."""
    with world.runs().session(60) as at:
        at.write(ONCE_ONLY, trial)
        return at.look(replace(ONCE_ONLY, number=at.submit(ONCE_ONLY, trial)), trial)


def look(world, *steps):
    """The same of a program that is these steps. A step names a program of these tests, or calls the procedure CALLS."""
    return seen(world, Trial(language("jcl"), steps, "", SHOWN.input))


FIRST, SECOND = "//FIRST    EXEC PGM=PROGRAM,PARM='{}'", "//SECOND   EXEC PGM=PROGRAM,PARM='{}'"
OTHERS_WELL = "Every other step ended with 0."
NOT_FOUND = ("Line 3: //NONE     DD DISP=SHR,DSN=DEMO.NONE", "  IEF212I SECOND NONE - DATA SET NOT FOUND")


@pytest.mark.parametrize("steps, ends, ran, code, lines, said", [
    (("//FIRST    EXEC OUTC,RUNS='RC 3'", "//SECOND   EXEC OUTC,RUNS='SUM'"), {}, Ran.ENDED, 3, 1, ("OUTC.LINK: return code 3", OTHERS_WELL)),
    ((FIRST.format("RC 3"), FIRST.format("SUM")), {}, Ran.ENDED, 3, 1, ("FIRST: return code 3", OTHERS_WELL)),
    ((FIRST.format("ABEND"), FIRST.format("SUM") + ",COND=EVEN"), {}, Ran.ABNORMAL, None, 1, ("FIRST: abnormal end, code S322", OTHERS_WELL)),
    (("//         EXEC PGM=PROGRAM,PARM='RC 3'", SECOND.format("SUM")), {}, Ran.ENDED, 3, 1, ("a step without a name: return code 3", OTHERS_WELL)),
    (("//SAIDC    EXEC PGM=PROGRAM,PARM='RC 3'", SECOND.format("SUM")), {}, Ran.NOT_KNOWN, None, 0, ()),
    (("//FIRST    EXEC OUTC,RUNS='SUM'",), {"OUTC": 12}, Ran.NOT_KNOWN, None, 0, ()),
    (("//FIRST    EXEC INNER,RUNS='SAYS 0, ENDS 8'", "//SECOND   EXEC OUTC,RUNS='SAYS 0, ENDS 8'"), {}, Ran.ENDED, 8, 1,
     ("INNER.LINK: return code 8", "OUTC.LINK: return code 8",
      "INNER.LINK JESYSMSG:", *as_the_system("DEMOAAAA", 0), "INNER.LINK JESJCL:", "//NOTHING", "INNER.LINK SYSUT2:", "7")),
    ((FIRST.format("SUM") + ",COND=(0,EQ,BEGUN)", SECOND.format("SUM") + ",COND=ONLY"), {}, Ran.ENDED, 0, 0, ("FIRST: not run", "SECOND: not run")),
    ((FIRST.format("PRINTS, ENDS 0"), SECOND.format("PRINTS, ENDS 12")), {}, Ran.ENDED, 12, 0,
     ("SECOND: return code 12", OTHERS_WELL,
      "SECOND SYSPRINT:", *map(str, range(18)), "FIRST SYSPRINT:", *map(str, range(18)))),
    ((FIRST.format("SUM"), SECOND.format("SUM"), MISSING), {}, Ran.REFUSED, None, 0, NOT_FOUND),
    ((FIRST.format("ABEND"), SECOND.format("SUM") + ",COND=EVEN", MISSING), {}, Ran.ABNORMAL, None, 0,
     ("FIRST: abnormal end, code S322", "SECOND: not run", *NOT_FOUND)),
    ((FIRST.format("TAKES ALL TIME"), SECOND.format("SUM") + ",COND=EVEN"), {}, Ran.ABNORMAL, None, 0,
     ("FIRST: abnormal end, code S322", "SECOND: not run")),
    ((FIRST.format("SUM"), SECOND.format("IS CANCELLED")), {}, Ran.NOT_KNOWN, None, 0, ()),
    ((FIRST.format("SUM"),), {"BEGUN": 4}, Ran.NOT_KNOWN, None, 0, ()),
    ((FIRST.format("SUM"),), {"OUTC": 12}, Ran.NOT_KNOWN, None, 0, ()),
    ((FIRST.format("SUM"),), {"SAIDC": 12}, Ran.NOT_KNOWN, None, 0, ()),
], ids=["a procedure that a procedure calls, twice", "two steps of one name", "one of them ended abnormally", "a step without a name",
        "a step with a name of the frame", "a step in a procedure with a name of the frame", "files with the names of others",
        "none ran, by their own conditions", "the one that failed is told first", "refused at a later step",
        "an abnormal end before that", "the job's time was over", "cancelled", "the frame did not start it", "its output was not copied",
        "what it wrote was not copied"])
def test_the_end_of_a_program_of_several_steps_is_told_from_all_of_them(tmp_path, zos, steps, ends, ran, code, lines, said):
    zos.ends = ends
    found = look(World(tmp_path / "w", zos, "spool", language="jcl"), *steps)
    assert (found.ran, found.return_code, len(found.output), found.said) == (ran, code, lines, said)


@pytest.mark.parametrize("tells, name, ran, code, unknown", [
    (True, "SAYS 0, ENDS 8", Ran.ENDED, 8, None), (True, "SAYS 8, ENDS 0", Ran.ENDED, 0, None), (False, "SAYS 0, ENDS 8", Ran.NOT_KNOWN, None, Unknown.NO_CODES),
    (False, "ABEND", Ran.ABNORMAL, None, None), (False, "REFUSED", Ran.REFUSED, None, None), (True, "FILLS THE LOG", Ran.NOT_KNOWN, None, Unknown.TOO_LONG)])
def test_what_a_program_writes_is_never_read_as_the_systems_word_on_its_end(tmp_path, zos, made, tells, name, ran, code, unknown):
    zos.tells = tells
    done, _ = World(tmp_path / "w", zos, "spool", language="made" if name == "REFUSED" else "rexx").play(name)
    first = done.runs[0].evidence
    assert (first.ran, first.return_code, first.unknown) == (ran, code, unknown)
    if unknown:
        why = {Unknown.NO_CODES: "its log shows no return code of a step", Unknown.TOO_LONG: "its log or output is longer than the 2 MB that this service reads"}
        assert f"was sent to SYSA, and {why[unknown]}. It is not known whether" in told_end(done)
        assert told_try(done.runs[0], first, "SYSA", ()).endswith("The JOB statement asks for them, so something on that system leaves them out") is not tells


@pytest.mark.parametrize("file, breaks, found", [
    (6, False, (Ran.ENDED, 12, None, ("GO SYSPRINT:", "(this file could not be read)"))), (6, True, (Ran.ENDED, 12, None, ("GO SYSPRINT:", "0"))),
    (1, False, (Ran.NOT_KNOWN, None, Unknown.NO_OUTPUT, ()))], ids=["the program's", "the program's, with the connection", "the log"])
def test_a_file_that_cannot_be_read_is_told_as_that_and_not_as_a_lost_connection(tmp_path, zos, file, breaks, found):
    if breaks:  # then the next look reads it
        zos.on[f"RETR JOB00001.{file}"] = lambda: setattr(zos, "fault", (len(zos.commands), "before"))
    else:
        zos.replies[f"RETR JOB00001.{file}"] = "550 No spool files available"
    world = World(tmp_path / "w", zos, "spool")
    done, _ = world.play("PRINTS, ENDS 12")
    first = done.runs[0].evidence
    assert (first.ran, first.return_code, first.unknown, first.said[:2]) == found and world.clock.ticks < 10 * 60


def test_a_step_of_a_procedure_writes_nothing_for_the_frame_over_zosmf_either(tmp_path, zos, made, start_zosmf):  # noqa: F811
    world = World(tmp_path / "w", zos, "spool", language="jcl", zosmf=behind_zosmf(zos, start_zosmf)[1])
    found = look(world, "//SECOND   EXEC OUTC,RUNS='SAYS 0, ENDS 8'")
    assert (found.ran, found.return_code, len(found.output), found.said[0]) == (Ran.ENDED, 8, 1, "OUTC.LINK: return code 8")


@pytest.mark.parametrize("moves", [False, True], ids=["over z/OSMF", "the site goes over to it between two tests"])
def test_a_character_that_cannot_stand_in_a_job_is_a_finding_before_one_is_sent(tmp_path, zos, start_zosmf, monkeypatch, moves):  # noqa: F811
    """Over FTP the same program runs."""
    execute, service = zos.execute, None if moves else behind_zosmf(zos, start_zosmf)[1]
    if moves:
        zos.execute = lambda *job: (execute(*job), monkeypatch.setattr(JobSession, "job_text", ZosmfJobSession.job_text))
    steps = "```\n//ONLY     EXEC PGM=PROGRAM,PARM='SUM'\n//IN       DD DSN=&IN,DISP=SHR\n//OUT      DD DSN=&OUT,DISP=OLD\n//* {}\n//MORE     DD *\n{}\n/*\n```"
    done, _ = World(tmp_path / "w", zos, "spool", language="jcl", zosmf=service).play(steps.format("FÜR A", "1 ¬= 2"), steps.format("FOR A", "1 <> 2"))
    assert (done.end, done.best, done.jobs, len(zos.ran)) == (End.PASSES, 2, 2 + moves, 2 + moves)
    assert done.versions[0].finding == (
        "The program was not run. It stands in the text of its job, and that goes to this system in ASCII only. Line 4: Ü (U+00DC). Line 6: ¬ (U+00AC). "
        "Leave such characters out of comments. Write NE or \\= for ¬=, and hexadecimal constants in data.")


def test_a_task_over_zosmf_finds_the_jobs_whose_numbers_did_not_come_and_leaves_nothing(tmp_path, zos, made, start_zosmf, monkeypatch):  # noqa: F811
    monkeypatch.setattr(zosmf_session, "_FIND_AGAIN_S", 0.01)
    z, service = behind_zosmf(zos, start_zosmf)
    # Each job is in, and the answer is an error. The first one is not listed at once, and each ends the token.
    run, z.unseen, z.instead["PUT restjobs"] = z.run, 2, (True, 500, {"category": 6, "rc": 8, "reason": 1})
    z.run = lambda z, job: (run(z, job), z.tokens.clear())
    done, _ = World(tmp_path / "w", zos, "spool", language="made", zosmf=service).play("REFUSED", "SUM-1", "```\n* FÜR A\nSUM\n```")
    assert (done.end, done.best, done.jobs, len(z.submitted)) == (End.PASSES, 3, 4, 4) and once(zos)
    assert [run.number for run in done.runs] == [job.number for job in z.jobs]
    assert set(z.sets) == {OTHERS} and all(job.looks == 0 for job in z.jobs)  # the deletion of each output was asked for


def test_a_run_whose_files_are_not_all_listed_is_not_known(tmp_path, zos, start_zosmf):  # noqa: F811
    z, service = behind_zosmf(zos, start_zosmf)
    run = z.run

    def unnamed(z, job):  # the file with the output is listed without a name, and the agreed output is none
        run(z, job)
        next(file for file in job.files if file.step == "OUTC").ddname = ""
    z.run = unnamed
    done, _ = World(tmp_path / "w", zos, "spool", zosmf=service).play("SUM", tests=(AgreedTest("E", ("0",), ()), SHOWN, HELD))
    assert (done.end, done.jobs, done.runs[0].evidence.unknown) == (End.NOT_KNOWN, 1, Unknown.NO_OUTPUT)


def by_records(row):
    """The other table that the IP User's Guide prints ("JES examples"): the number of files stands beside the job, no step beside the
    system's messages, and behind the count of records is a column for a comment. The guide shows no row with one."""
    for one, other in (("A        RC", "A 7 spool files RC"), ("--------", ""), ("BYTE-COUNT", "REC-COUNT COMMENT"),
                       ("JES2              X JESYSMSG", "                  X JESYSMSG")):
        row = row.replace(one, other)
    return "" if row.startswith("7 spool") else f"{row} HELD" if " OUTC " in row else row


@pytest.mark.parametrize("written, found, told", [
    (by_records, (Ran.ENDED, None, ("0",)), ""),
    (lambda row: row.replace("X SYSUT2", "X SYS?T2") if " OUTC " in row else row, (Ran.NOT_KNOWN, Unknown.NO_OUTPUT, ()), "rows not read: 1"),
    (lambda row: "JESENTRYLIMIT of 200 reached.  Additional entries not displayed" if " OUTC " in row else row,
     (Ran.NOT_KNOWN, Unknown.NO_OUTPUT, ()), "cut by the server: True"),
    (lambda row: row.replace(" OUTC ", "      "), (Ran.NOT_KNOWN, Unknown.NO_OUTPUT, ()), ""),
], ids=["the other table", "a row that cannot be read", "cut by the server", "a row without its step"])
def test_a_run_over_ftp_is_judged_only_by_a_whole_list_of_its_files(tmp_path, zos, monkeypatch, capfd, written, found, told):
    listed = SpooledJob.listed
    monkeypatch.setattr(SpooledJob, "listed", lambda self, number: list(map(written, listed(self, number))))
    done, _ = World(tmp_path / "w", zos, "spool").play("SUM", tests=(AgreedTest("E", ("0",), ()), SHOWN, HELD))
    first, said = done.runs[0].evidence, capfd.readouterr().err
    assert (first.ran, first.unknown, first.output) == found
    assert (told in said, "SYS?T2" in said, "is not whole" in said) == (True, False, bool(told))


@pytest.mark.parametrize("sent", [False, True], ids=["before a run", "while one runs"])
def test_a_logon_that_zosmf_refuses_ends_a_task(tmp_path, zos, made, start_zosmf, sent):  # noqa: F811
    z, service = behind_zosmf(zos, start_zosmf)
    run = z.run

    def refuse(*job):
        z.password = "another"
        z.tokens.clear()
        return job and run(*job)
    if sent:
        z.run = refuse
    else:
        refuse()
    done, _ = World(tmp_path / "w", zos, "spool", language="made", zosmf=service).play("SUM")
    assert (done.end, done.why, [run.evidence and run.evidence.unknown for run in done.runs]) == (
        (End.NOT_KNOWN, None, [Unknown.LOGON]) if sent else (End.STOPPED, Why.LOGON, [None]))
    assert len(z.submitted) == sent


# The languages


def test_the_loop_works_in_a_language_that_it_knows_from_its_record_alone(tmp_path, zos, made, world):
    done, model = World(tmp_path / "m", zos, world.route, language="made").play("REFUSED", "GOES ON", "RC 8", "SUM")
    assert (done.end, done.best, done.jobs) == (End.PASSES, 4, 5) and once(zos) and set(zos.data) == {OTHERS}
    assert [version.finding for version in done.versions] == [
        "Test A: the system refused the program, so it did not run to its end.\nThe system said:\n  ERROR IN LINE 2: REFUSED",
        "Test A: the system refused a part of the program, or the program wrote a line that begins like the system's message on that. The two look "
        + "alike, so the test does not pass, whatever the result.\nIt wrote to SYSPRINT:\n  IKJ56526I STMT 2 - INVALID KEYWORD - ON\n"
        + "If the line is the program's own, put a word in front of it.",
        "Test A: the return code is 8, and 0 was agreed.\nIt wrote to SYSPRINT:\n  8 IN RC 8\n"
        + ("  GO: 8\n" if world.route == "spool" else "") + "  IRX0006I Error running PROGRAM", ""]
    assert evidence(done, done.versions[0])[0].startswith("A: refused by the system (")
    assert evidence(done, done.versions[1])[0].startswith("A: ended, and a message says that a part of it was refused (")
    assert told_try(done.runs[1], done.runs[1].evidence, "SYSA", ()).endswith(
        " ended, and the system refused a part of its program: IKJ56526I STMT 2 - INVALID KEYWORD - ON")
    assert model.prompts[0].system.startswith("You write one MADE program for z/OS.") and MADE.how in model.prompts[0].system
    assert "```made\n/* REXX */\nREFUSED\n```" in model.prompts[1].user and proposal.write(done.agreement)[0] == "new made program on SYSA"


@pytest.mark.parametrize("end, jobs, own", [(End.STOPPED, 0, ""), (End.NOT_KNOWN, 1, ""), (End.STOPPED, 0, "another"), (End.NOT_KNOWN, 1, "another")],
                         ids=["before a run", "while its job runs", "before a run, described anew", "while its job runs, described anew"])
def test_a_task_whose_language_is_not_set_any_more_ends(tmp_path, zos, made, monkeypatch, end, jobs, own):
    """What a job leaves can be read in its language only, so nothing is told of one that was still running."""
    world = World(tmp_path / "w", zos, language="made")
    monkeypatch.setitem(KNOWN, "made", replace(MADE, own="proven"))
    world.store.prove("made", "proven")
    task_id = world.task()
    if jobs:
        zos.execute, world.clock.sleep = zos.start, lambda _: signal.raise_signal(signal.SIGINT)
        with pytest.raises(KeyboardInterrupt), world.loop(Scripted("SUM")) as loop:
            loop.work_once()
        del world.clock.sleep
    if own:
        monkeypatch.setitem(KNOWN, "made", replace(MADE, own=own))
    else:
        world.language = "rexx"
    with world.loop(Scripted("SUM")) as loop:
        assert loop.work_once()
    done = world.read(task_id)
    assert (done.end, done.why, len(zos.ours)) == (end, Why.OTHER_AGREEMENT, jobs)


def test_a_language_is_refused_where_the_end_of_its_programs_cannot_be_proven(monkeypatch):
    monkeypatch.setitem(LANGUAGES, "made", ("spool",))
    with pytest.raises(FormError, match="^languages cannot hold made here: programs in it need results: spool$"):
        check_programs(prefix=PREFIX, sysname="SYSA", languages=["rexx", "made"], results="data_sets", tasks_a_day=1, keep_days=1)


def test_a_program_that_is_steps_itself_stands_unchanged_in_its_place(tmp_path, zos):
    program = ("//STEP1    EXEC PGM=IEFBR14,PARM='&ARG'", "//A@WORK@  DD DUMMY")
    jcl = World(tmp_path / "w", zos, "spool", language="jcl").runs().jcl("J00A0000", "0" * 16, Trial(language("jcl"), program, "", argument="A b(c)"))
    at = jcl.index("//BEGUN    EXEC PGM=IEBGENER,TIME=(0,5),")
    assert jcl[at + 2] == "//             (0,NE,OUT0),(0,NE,SAID0))"  # nothing had to be made
    assert jcl[jcl.index("/*", at) + 1:jcl.index("//SAIDC    EXEC PGM=IEBGENER,TIME=(0,5),")] == [
        "//IN       DD DISP=SHR,DSN=DEMO.WORK.J00A0000.IN",  # without it the job ends before the program
        "//         EXPORT SYMLIST=(IN,OUT,PATH,ARG)", "//         SET IN='DEMO.WORK.J00A0000.IN'", "//         SET OUT='DEMO.WORK.J00A0000.OUT'",
        "//         SET PATH='DEMO.WORK.J00A0000'", "//         SET ARG='A b(c)'", "//         IF (BEGUN.RC = 0) THEN", *program, "//         ENDIF"]


@pytest.mark.parametrize("wrong", [
    {"makes": {"COPY": 0}}, {"steps": MADE.steps.replace("COPY ", "WHERE"), "makes": {"WHERE": 0, "CHECK": 4}}, {"steps": "@GO@\n", "makes": {}},
    {"call": lambda start, argument: ("PROGRAM", "")},
], ids=["another step", "a name of the frame", "no beginning", "an agreed argument would be lost"])
def test_the_steps_of_a_language_that_do_not_fit_are_an_error_at_the_start(tmp_path, zos, wrong):
    system = World(tmp_path / "w", zos).runs().system
    with pytest.raises(TemplateError):
        RunJobs(system, None, PREFIX, "SYSA", [replace(MADE, **wrong)])


def test_a_program_that_many_steps_make_ready_is_started_only_when_each_of_them_went_well(world, zos, monkeypatch):
    """A condition holds eight tests, and the job around the program needs six of them. The next step but one does not run either."""
    held = DESCRIBED["rexx"] | {"steps": "//C1 EXEC PGM=IEFBR14\n//C2 EXEC PGM=IEFBR14\n" + DESCRIBED["rexx"]["steps"], "good": {"C2": 4}}
    monkeypatch.setitem(KNOWN, "made", described("made", held))
    world.language = "made"
    assert len(KNOWN["made"].makes) == 3  # one more than a condition has room for
    for ends, ran in (({"C2": 4}, "C1 C2 LIB"), ({"C1": 4}, "C1"), ({"C2": 8}, "C1 C2"), ({"LIB": 8}, "C1 C2 LIB"), ({"LIB": "S80A"}, "C1 C2")):
        zos.reset()
        zos.ends = ends
        trial, run = Trial(KNOWN["made"], ("/* REXX */", "SUM"), KNOWN["made"].start(()), SHOWN.input), Run("J1AAAAAA", 1, 0, "0" * 16, 1.0, None, None, False)
        with world.runs().session(60) as at:
            at.write(run, trial)
            found = at.look(replace(run, number=at.submit(run, trial)), trial)
        assert (found.ran, len(zos.ran)) == ((Ran.ENDED, 1) if ends == {"C2": 4} else (Ran.NOT_STARTED, 0)), ends
        assert " ".join(re.findall(r" (C1|C2|LIB) - STEP WAS EXECUTED", "\n".join(*(job.log for job in zos.spool.values())))) == ran, ends


def test_what_the_rules_of_a_description_know_of_the_job_around_it_is_so(tmp_path, zos):
    """The deploy judges a site's description without the service, so its rules hold copies of what the service has. At its limits a
    description is still a job that can be sent."""
    rexx = DESCRIBED["rexx"]
    held = {**rexx, "steps": "".join(f"//C{n}      EXEC PGM=X\n" for n in range(6)) + rexx["steps"], "good": {f"C{n}": 4 for n in range(6)},
            "start": {"pgm": "PROGRAM8", "parm": f"123456789{language_form.ARGUMENT}"}}
    made, prefix, names, sets = described("made", held), "A2345678.B2345678.C234567", set(), set()
    prefix = prefix.ljust(form.RUNS_PREFIX_MAX, "8")
    for route in ("data_sets", "spool"):
        runs = RunJobs(World(tmp_path / route, zos, route).runs().system, None, prefix, "SYSA", [made])
        job = runs.jcl("J00A0000", "0" * 16, Trial(made, ("/* REXX */",), made.start(("",)), argument="X" * agreement.ARGUMENT_CHARS_MAX))
        assert max(map(len, job)) <= language_form.LAST_COLUMN
        names |= {found[1] for line in job if (found := re.match(r"//(\S+) +EXEC ", line))}
        sets |= {found for line in job for found in re.findall(rf"DSN={re.escape(prefix)}\.J00A0000\.(\w+)", line)}
    assert names - made.makes.keys() == language_form.STEPS and sets - {"LIB", "SRC", "SAID"} == language_form.DATA_SETS
    assert language_form.LONGEST == {"WORK": form.RUNS_PREFIX_MAX, "ID": 8, "VOL": 6, "ARGUMENT": agreement.ARGUMENT_CHARS_MAX,
                                     "STEPLIBS": form.MVS_DSN_MAX, "MACLIBS": form.MVS_DSN_MAX}
    with pytest.raises(language_form.Mistake, match=f"start.parm: must be at most {language_form.PARM_MAX} characters"):
        described("made", {**held, "start": {"parm": f"1234567890{language_form.ARGUMENT}"}})
    # Where the steps give a program its argument, there is no PARM. A comment gives it none.
    noted = f"//* {language_form.ARGUMENT}\n"
    for more, parm in ((f"//ASKED DD *\n {language_form.ARGUMENT}\n", ""), (noted, "A")):
        asked = described("made", {**rexx, "start": {"pgm": "PROGRAM8"}, "steps": rexx["steps"] + more})
        assert asked.call(asked.start(("",)), "A") == ("PROGRAM8", parm)
    with pytest.raises(language_form.Mistake, match="must hold @ARGUMENT@, or the steps must"):
        described("made", {**rexx, "start": {"parm": "GO"}, "steps": rexx["steps"] + noted})


# Several files in one run


def together(*files):
    """A run of files, each with its name, its language, and a program of these tests or its lines. The last one is started."""
    *others, main = [File(name, language(spoken), WRITTEN[spoken](what) if isinstance(what, str) else what) for name, spoken, what in files]
    return Trial(main.language, main.program, main.language.start(main.program), SHOWN.input, name=main.name, others=tuple(others))


@program("STARTS SUMUP")
def _(step):
    return step.said("HERE IS REPORT") or step.starts("SUMUP")


@program("STARTS ADD")
def _(step):
    return step.said("HERE IS SUMUP") or step.starts("ADD")


@program("ADDS")
def _(step):
    return step.said("HERE IS ADD") or right(step)


ADD, SUMUP = ("ADD", "hlasm", "ADDS"), ("SUMUP", "rexx", "STARTS ADD")
STARTS_ALL = """\
//ONE      EXEC PGM=IKJEFT01
//SYSPROC  DD DISP=SHR,DSN=&SYSPROC
//SYSEXEC  DD DISP=SHR,DSN=&SYSEXEC
//STEPLIB  DD DISP=SHR,DSN=&STEPLIB
//SYSTSPRT DD SYSOUT=*
//SYSPRINT DD SYSOUT=*
//SYSTSIN  DD *
%REPORT  /* */
/*
//TWO      EXEC PGM=ADD
//STEPLIB  DD DISP=SHR,DSN=&STEPLIB
//SYSPRINT DD SYSOUT=*""".splitlines()


def test_files_in_several_languages_start_each_other_in_one_run(world, zos):
    """A CLIST starts a REXX exec, and that a load module."""
    found = seen(world, together(ADD, SUMUP, ("REPORT", "clist", "STARTS SUMUP")))
    assert (found.ran, found.return_code, found.output, len(zos.ran)) == (Ran.ENDED, 0, ("6",), 1)
    assert found.said == ("HERE IS REPORT", "HERE IS SUMUP", "ADD:", "  HERE IS ADD")


def test_steps_find_the_other_files_of_their_run(tmp_path, zos):
    found = seen(World(tmp_path / "w", zos, "spool"), together(ADD, SUMUP, ("REPORT", "clist", "STARTS SUMUP"), ("DAILY", "jcl", STARTS_ALL)))
    assert (found.ran, found.return_code, found.output, len(zos.ran)) == (Ran.ENDED, 0, ("6",), 2)
    assert found.said[:2] == ("DAILY:", "  Every step ended with 0.") and "HERE IS SUMUP" in found.said


@pytest.mark.parametrize("name, said, unknown", [("GOES ON, LATE", ("Line 2: GOES ON, LATE", "  IKJ56526I STMT 2 - INVALID KEYWORD - ON"), None),
                                                 ("GOES ON, TOO LATE", ("SYSTSPRT",), Unknown.TOO_LONG)], ids=["late", "too late"])
def test_a_message_behind_much_output_in_a_file_of_the_spool_is_not_lost(tmp_path, zos, name, said, unknown):
    found = seen(World(tmp_path / "w", zos, "spool"), together(ADD, ("REPORT", "clist", name), ("DAILY", "jcl", STARTS_ALL)))
    assert (found.ran, found.said, found.unknown) == (Ran.REFUSED, said, unknown)


@pytest.mark.parametrize("files, file, said", [
    ([("ADD", "hlasm", "REFUSED"), ("SUMUP", "rexx", "SUM")], "ADD", ("Line 2: ASMA057E Undefined operation code - REFUSED",)),
    ([("ADD", "hlasm", "REFUSED"), ("SUMUP", "cobol", "REFUSED"), ("REPORT", "clist", "SUM")], "ADD",
     ("Line 2: ASMA057E Undefined operation code - REFUSED", "SUMUP:", "  Line 2: REFUSED", '    IGYPS0017-E "REFUSED" begins in the wrong area.')),
    ([SUMUP, ("PART", "clist", "SUM"), ("REPORT", "clist", "GOES ON")], None, ("PART, REPORT:", "  IKJ56526I STMT 2 - INVALID KEYWORD - ON")),
], ids=["one", "two", "one of two, not told which"])
def test_a_fault_is_told_under_the_name_of_its_file(world, files, file, said):
    found = seen(world, together(*files))
    assert (found.ran, found.file, found.said) == (Ran.REFUSED, file, said)


@program("BREAKS OFF")
def _(step):
    step.messages += [" CEE3207S The system detected a data exception (System Completion Code=0C7).",
                      "          From compile unit ADD at entry point ADD at statement 2 at address 1B6003D2."]
    return "S0C7"


@pytest.mark.parametrize("main, called, first", [("c", "cobol", "       PROGRAM-ID. ADD."), ("cobol", "c", "int ADD(int n) {")], ids=["c starts cobol", "cobol starts c"])
def test_what_was_said_of_an_end_is_told_of_the_file_that_failed_also_in_another_language(tmp_path, zos, main, called, first):
    """Language Environment writes to SYSOUT in both, and the step has one such statement."""
    found = seen(World(tmp_path / "w", zos, "data_sets"), together(("ADD", called, (first, "BREAKS OFF")), ("REPORT", main, "STARTS ADD")))
    assert (found.ran, found.said) == (Ran.ABNORMAL, (
        "ADD:", "  Line 2: BREAKS OFF", "    CEE3207S The system detected a data exception (System Completion Code=0C7).",
        "REPORT:", "  CEE3207S The system detected a data exception (System Completion Code=0C7). That was in ADD, which is not in this source.",
        "HERE IS SUMUP"))


def test_every_language_fits_into_a_run_of_nine_files_with_the_longest_names(tmp_path, zos, monkeypatch):
    """Of its job each step has a name of its own, nothing is made twice, and what a step reads was made or stored. A site can call the library
    of its programs what it likes, and name a data set by the step that made it."""
    cobol, run = language("cobol"), "A2345678.B2345678.C2345678.J00A0000"
    steps = cobol.steps.replace("&&LIB(", "&&GOSET#(").replace("DSN=&&OBJ,DISP=(OLD,", "DSN=*.COB.SYSLIN,DISP=(OLD,").replace(
        "//STEPLIB  DD DSN=&&LIB,DISP=(OLD,DELETE)\n//         DD DISP=SHR,DSN=@STEPLIBS@\n",
        "//STEPLIB  DD DISP=SHR,DSN=@STEPLIBS@\n//         DD DSN=&&GOSET#,DISP=(OLD,DELETE)\n")
    monkeypatch.setitem(KNOWN, "site4", replace(cobol, name="site4", steps=steps))
    for spoken, routes in (LANGUAGES | {"site4": ("spool",)}).items():
        for route in routes:
            runs = World(tmp_path / f"{spoken}-{route}", zos, route).runs()
            runs.prefix = run.rpartition(".")[0]
            others = [name for name in (*LANGUAGES, "site4") if library_of(language(name))]
            files = [(f"FILE{n}ABC", (*others, *others)[n] if n < 8 else spoken, ("public class Any {}",)) for n in range(9)]
            jcl = runs.jcl("J00A0000", "0" * 16, replace(together(*files), argument="X" * 40))
            job = re.sub(r",\n// +", ",", "\n".join(jcl))
            assert max(map(len, jcl)) <= 71 and (spoken == "jcl" or re.search(rf"//GO +EXEC PGM=\w+,REGION={language(spoken).region},", job))
            names, made = re.findall(r"(?m)^//(\S+) +EXEC ", job), re.findall(r"DSN=(\S+?),DISP=\(NEW", job)
            made = [name for name in made if name != f"{run}.RC"]  # one of several steps makes it
            assert len(set(names)) == len(names) > 15 < len(made) == len(set(made)) and set(re.findall(r"DSN=\*\.(\w+)\.", job)) <= set(names)
            used = {name for name in re.findall(r"DSN=([^\s,(]+)", job) if name.startswith(("&&", run))}
            assert used <= {name.partition("(")[0] for name in made} | {f"{run}.{kind}" for kind in ("RC", "IN", *(f"SRC{n}" for n in range(1, 10)))}
            assert all(re.fullmatch(r"[A-Z#$][A-Z0-9#$]{0,7}", part) for name in (*names, *used) for part in name.strip("&").split("."))
            assert all((f"({name})" in job) is bool(library_of(language(one))) for name, one, _ in files)
            assert job.count(f"//SYSLIB   DD DISP=SHR,DSN={run}.STEPLIB\n") == job.count("EXEC PGM=IEWBLINK,") > 1  # for what a program calls


@pytest.mark.parametrize("spoken, route", [(spoken, route) for spoken, routes in LANGUAGES.items() for route in routes])
def test_a_run_of_one_file_has_the_job_of_its_language_whatever_its_name_is(tmp_path, zos, spoken, route):
    trial, runs = together(("PROGRAM", spoken, "SUM")), World(tmp_path / "w", zos, route).runs()
    job = runs.jcl("J00A0000", "0" * 16, trial)
    assert job == runs.jcl("J00A0000", "0" * 16, replace(trial, name="REPORT"))
    steps = [line.split()[0] for line in language(spoken).steps.splitlines() if re.match(r"//\S+ +EXEC ", line)]
    assert [line.split()[0] for line in job if re.match(r"//\S+ +EXEC ", line)][4:4 + len(steps) + 1] == [*steps, "//BEGUN"]


@pytest.mark.parametrize("spoken, route", [(spoken, route) for spoken, routes in LANGUAGES.items() for route in routes])
def test_a_job_that_comes_late_starts_nothing_and_one_that_comes_twice_starts_the_program_once(tmp_path, zos, spoken, route):
    """So a run whose fate is not known can be sent again, and one whose program is deleted is over."""
    world, came = World(tmp_path / "w", zos, route), []
    zos.execute = lambda lines, number: came.append((lines, number))
    # Steps need not ask for the input, so its deletion alone would not stop them.
    trial = together(("PROGRAM", spoken, ("//ONLY     EXEC PGM=PROGRAM,PARM='SUM'", "//OUT      DD DSN=&OUT,DISP=OLD") if spoken == "jcl" else "SUM"))
    with world.runs().session(60) as at:
        for late in (False, True):
            at.write(ONCE_ONLY, trial)
            first, second = (replace(ONCE_ONLY, number=at.submit(ONCE_ONLY, trial)) for _ in range(2))
            if late:
                assert at.clear(ONCE_ONLY) == ((), True)
            for job in came:
                Mainframe.execute(zos, *job)
            assert len(zos.ran) == 1, late
            if not late:
                found = at.look(first, trial)
                assert (found.ran, found.output) == (Ran.ENDED, ("6",)) and at.look(second, trial).unknown is (None if route == "data_sets" else Unknown.NO_END)
            at.clear(replace(ONCE_ONLY, over=True))
            came.clear()


def test_nothing_but_the_modules_of_the_languages_and_their_table_names_one():
    """What a language needs stands in its record, so that a correction of the loop or of the frame is right for all."""
    assert KNOWN.keys() >= LANGUAGES.keys()
    assert [spoken.name for spoken in KNOWN.values() if tuple(spoken.repair(spoken.copies)) != spoken.copies] == []
    assert tuple(KNOWN["rexx"].repair(["say 1 /* not //* 2 */"])) == ("say 1 /* not // * 2 */",)
    loop = Path(loops.__file__).parent
    named = re.compile(rf"(?<![\w.])(?:{'|'.join(LANGUAGES)})\b", re.IGNORECASE)
    for path in (*sorted(loop.glob("*.py")), loop.parent / "agent" / "program_orders.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        told = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}  # a docstring
        words = [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in told]
        assert not [word for word in words if named.search(word)], path.name


def test_a_system_that_cannot_be_reached_any_more_is_not_told_as_a_run_without_an_end(tmp_path, zos):
    world, system = World(tmp_path / "w", zos), Stating()
    task_id = world.task()

    def broken(*_):
        raise UpstreamError("words of a server")
    system.spool_job = broken
    with world.store.work() as work:
        assert Loop(work, stating(world, system), Scripted("SUM"), sleep=world.clock.sleep).work_once()
    done = world.read(task_id)
    assert (done.end, len(system.jobs)) == (End.NOT_KNOWN, 1)
    assert "was sent to SYSA, and there was then no working connection to look for its end. It is not known" in told_end(done)


def test_a_job_that_ends_while_the_stop_comes_is_told_as_what_it_was(tmp_path, zos):
    """The stop comes during a look that finds the last job still at work, and the job ends right after it."""
    world, system = World(tmp_path / "w", zos), Stating()
    world.task()
    look = system.spool_job

    def looked(number, name):
        system.waiting = number == "JOB00002" and not world.store.find("ana").stop
        found = look(number, name)
        if system.waiting:
            assert world.store.stop("ana")
        return found
    system.spool_job = looked
    with world.store.work() as work:
        assert Loop(work, stating(world, system), Scripted("SUM"), sleep=world.clock.sleep).work_once()
    done = world.store.find("ana")
    assert (done.stop, done.end) == (True, End.PASSES) and told_end(done).startswith("Version 1 passes the 2 agreed tests")


def test_the_output_of_another_job_that_has_the_number_by_now_says_nothing_and_stays(tmp_path, zos):
    """It has the same job name too; only its own JCL tells that it is another one."""
    world, execute = World(tmp_path / "w", zos, "spool"), zos.execute

    def replaced(lines, number):
        execute(lines, number)
        name = lines[0][2:].split()[0]
        zos.spool[number] = SpooledJob([f"//{name} JOB (1),'JZZZZZZZ',CLASS=A"])
    zos.execute = replaced
    done, _ = world.play("SUM")
    assert (done.end, list(zos.spool)) == (End.NOT_KNOWN, ["JOB00001"])
    assert "its output is not visible to this service" in told_end(done)
    with world.loop(Scripted("SUM")) as loop:
        assert loop.clean(within_s=60) and list(zos.spool) == ["JOB00001"]


def test_the_daily_cleaning_leaves_what_nobody_looked_at_yet(tmp_path, zos):
    """The worker ended while it waited, and comes back after two days, the cleaning first."""
    world, system = World(tmp_path / "w", zos), Stating()
    task_id, model, look = world.task(), Scripted("SUM"), system.spool_job

    def gone(*_):
        raise Gone
    system.spool_job = gone
    with world.store.work() as work:
        with pytest.raises(Gone):
            Loop(work, stating(world, system), model, sleep=world.clock.sleep).work_once()
        system.spool_job, world.clock.ticks = look, 2 * 86400.0
        again = Loop(work, stating(world, system), model, sleep=world.clock.sleep)
        assert again.clean(within_s=60) and again.work_once()
    done = world.read(task_id)
    assert ([run.evidence.ran for run in done.runs], done.why) == ([Ran.ENDED], Why.TIME)
    assert "It passed 1 of the 2 agreed tests, and the rest have no result." in told_end(done)


# The sentence at the end, whatever came when


class Gone(BaseException):
    """The process of the worker is gone. Its store and the system are as they were."""


LATE = 31 * 60
EVENTS = {"stop": (True, 0, False), "late": (False, LATE, False), "gone, back late": (False, LATE, True),
          "gone, stopped meanwhile": (True, 0, True)}
# For each program: which of the two tests it passes, and how its fault is told.
TRUTH = {"SUM": ((True, True), ""), "CONST 6": ((True, False), "All shown tests pass. In a test"),
         "RC 3": ((False, False), "Test A: the return code is 3"), "SUM-1": ((False, False), 'Test A: line 1 of OUT is "5"')}
RANK = ["RC 3", "SUM-1", "CONST 6"]  # which fault came further


def expected(db):
    """The table, from the rows alone: what each program is known to do, and which runs were seen to their end."""
    row = db.execute("SELECT stop, why FROM task").fetchone()
    programs = {n: text.split("\n")[1] for n, text in db.execute("SELECT n, program FROM version")}
    runs = [(version, test, json.loads(evidence)) for version, test, evidence in
            db.execute("SELECT version, test, evidence FROM run WHERE sent IS NOT NULL")]
    passed = {n: [test for version, test, found in runs if version == n and found["ran"] == "ended" and TRUTH[name][0][test]]
              for n, name in programs.items()}
    failed = [n for version, test, found in runs for n, name in programs.items()
              if version == n and found["ran"] == "ended" and not TRUTH[name][0][test]]
    if whole := [n for n in programs if len(passed[n]) == 2]:
        return f"Version {whole[0]} passes the 2 agreed tests", "was not tested."
    unknown = {found["unknown"] for *_, found in runs if found["ran"] == "not_known"}
    start = ("The job J" if unknown - {"stopped"} else "Stopped on request. No further job is sent." if row[0] else
             {"time": "Stopped after 30 minutes", "same_program": "Stopped: the model gave a program again"}[row[1]])
    known = [n for n in programs if passed[n] or n in failed]
    if not known:
        return start, "No version was tested to a finding."
    best = max(known, key=lambda n: (len(passed[n]), n in failed, RANK.index(programs[n]) if n in failed else 0, n))
    return start, f"No version passes all agreed tests. Version {best} came furthest." + (
        f" | {TRUTH[programs[best]][1]}" if best in failed else " It passed 1 of the 2 agreed tests, and the rest")


def ended_after(events, answers, waiting, tmp_path, zos, monkeypatch):
    """Play one task. `events`: at which stored row, submit or wait, counted from the start, comes what."""
    world, system, count = World(tmp_path, zos), Stating(), 0
    world.store._db.execute("PRAGMA synchronous=OFF")
    task_id, writing, submit, wait = world.task(), TaskStore._writing, system.submit, world.clock.sleep
    system.waiting, model, may_send = waiting, Scripted(*answers), 99

    def event():
        nonlocal count, may_send
        count += 1
        if (what := EVENTS.get(events.get(count))) is None:
            return
        world.clock.ticks += what[1]
        if what[0] and world.store._db.execute("UPDATE task SET stop = 1 WHERE state = 'working'").rowcount:
            may_send = world.store._db.execute("SELECT count(*) FROM run WHERE sent IS NOT NULL").fetchone()[0]
        if what[2]:
            raise Gone

    @contextlib.contextmanager
    def written(store):
        with writing(store) as db:
            yield db
        event()

    def submitted(lines):
        number = submit(lines)
        event()
        return number

    def waited(seconds):
        wait(seconds)
        event()
    with monkeypatch.context() as patch:
        patch.setattr(TaskStore, "_writing", written)
        system.submit = submitted
        for _ in range(len(events) + 1):
            with contextlib.suppress(Gone), world.store.work() as work:
                Loop(work, stating(world, system), model, sleep=waited).work_once()
                break
    done, db = world.read(task_id), world.store._db
    start, rest = expected(db)
    text = told_end(done) + (f" | {found}" if (found := finding(done)) else "")
    assert text.startswith(start) and rest in text, (events, answers, waiting, text, start, rest)
    # Nothing is "not known" but after a look that found no end. A job without a number cannot be looked for here.
    assert all(system.seen.get(run.number) is False for run in done.runs if run.number and run.evidence.ran is Ran.NOT_KNOWN), events
    assert len(system.jobs) <= may_send and len({job[0] for job in system.jobs}) == len(system.jobs), events
    world.store.close()
    return count


SCRIPTS = [(("SUM-1", "RC 3", "RC 3"), False), (("CONST 6", "SUM"), False), (("SUM",), True)]


def test_the_sentence_at_the_end_follows_from_what_is_stored_whatever_came_when(tmp_path, zos, monkeypatch):
    """Each event at each step of three tasks, and for the one that comes back late a stop two steps later too."""
    played = 0
    for n, (answers, waiting) in enumerate(SCRIPTS):
        steps = ended_after({}, answers, waiting, tmp_path / f"{n}", zos, monkeypatch)
        orders = [{step: what, **more} for step in range(1, steps + 1) for what in EVENTS
                  for more in ({}, {step + 2: "stop"})[:1 + (what == "gone, back late")]]
        for events in orders:
            played += 1
            ended_after(events, answers, waiting, tmp_path / f"{n}-{played}", zos, monkeypatch)
    assert played == 390


# Several users at once


PASS_OR_FAIL = ("SUM", "SUM-1", "SUM-2", "CONST 6", "CONST 6", "7 IF HELD BACK", "RC 3", "RC 8", "ABEND")


class Plan:
    """One task: whose, what the model answers, and what happens to it, at which of its own steps, runs and calls of the system."""

    def __init__(self, rng, n):
        self.owner, self.n = rng.choice(["ana", "bob", "eve"]), n
        self.answers = [rng.choice(PASS_OR_FAIL) for _ in range(rng.randint(1, 4))]
        self.held = rng.choice(["own", "none", "none", "equal", "equal"])  # the input that is held back: this task's alone, no line, one of several tasks
        held_input, total = {"own": ((str(100 + n), "1"), 101 + n), "none": ((), 0), "equal": (("50", "1"), 51)}[self.held]
        self.tests = (SHOWN, AgreedTest("B", held_input, (str(total),), shown=False))
        self.stop = rng.choice([None, None, rng.randint(1, 25)])
        self.goes_on = rng.choice([None, None, rng.randint(1, 4)])
        self.stuck = rng.choice([None, 2, 2, rng.randint(1, 4)])  # the second run is often the first one of the test that is held back
        self.lost = range(at := rng.randint(1, 60), at + rng.choice([0, 1, 1, 2, 9]))
        self.no_reply = rng.choice([None, None, None, rng.randint(1, 4)])


class Users:
    """A world that plays plans. What happens to a task depends on its own steps only, so it can be played alone too."""

    def __init__(self, tmp_path, zos, route, rng=None):
        self.world, self.zos, self.rng, self.at = World(tmp_path, zos, route, Limits(tasks_left_over=2, tasks_a_day=99)), zos, rng, None
        self.world.store._db.execute("PRAGMA synchronous=OFF")
        self.runs, self.unseen, self.blocked = {}, set(), set()  # run -> plan; whose end cannot be seen
        self.execute = type(zos).execute.__get__(zos)
        zos.execute = self.executed

    def executed(self, lines, number):
        if self.at is None:  # one that went on ends now
            return self.execute(lines, number)
        run, plan = self.zos.ours[-1], self.at
        self.runs[run] = plan
        if self.jobs == plan.stuck:
            self.zos.stuck.add(run)
        return (self.zos.start if self.jobs == plan.goes_on else self.execute)(lines, number)

    def called(self, name, args):
        """Before each call of the system. While a task is at work, it touches nothing but its own runs."""
        if self.at is None:
            if self.rng and self.careless and self.rng.random() < 0.2:
                raise OSError
            return
        if args and str(args[0]).startswith(PREFIX):
            assert args[0].split(".")[2] in self.own_runs(), (name, args)
        self.calls += 1
        if self.calls in self.at.lost:
            raise OSError

    def own_runs(self):
        return {row[0] for row in self.world.store._db.execute("SELECT id FROM run WHERE task = ?", (self.task_id,))}

    def happens(self):
        self.steps += 1
        if self.steps == self.at.stop:
            self.world.store.stop(self.at.owner)

    def agree(self, plan):
        return self.world.store.agree(plan.owner, self.world.propose(plan.owner, plan.tests, "Add."))

    def turn(self, plan=None, careless=False):
        """One turn of the worker, with or without a task to do; how that task ended and what was told of it."""
        users, world, model = self, self.world, Scripted(*(plan.answers if plan else ["SUM"]))
        self.careless, self.calls, self.steps, self.jobs = careless, 0, 0, 0
        self.task_id = world.store.find(plan.owner).id if plan else None

        class Watched(Loop):
            def _step(self, now):
                users.at = plan
                users.happens()
                super()._step(now)

        class Connection:
            def __init__(self, system):
                users.called("open", ())
                self.real = JobSession.open(system)

            def __getattr__(self, name):
                found = getattr(self.real, name)
                return found if name in ("usable", "close", "back_to_data_sets") else lambda *args: self.call(name, found, args)

            def call(self, name, real, args):
                users.called(name, args)
                users.jobs += name == "submit"
                given = real(*args)
                if name == "submit" and users.jobs == users.at.no_reply:
                    users.unseen.add(users.zos.ours[-1])
                    raise ReplyLost(answered=False)
                return given

        def slept(seconds):
            world.clock.sleep(seconds)
            self.happens()
        jobs = world.runs()
        jobs.connect = Connection
        with world.store.work() as work:
            loop = Watched(work, jobs, model, sleep=slept)
            if plan is None:
                loop.clean(within_s=60) if self.rng is None or not careless else loop.work_once()
                return None
            assert loop.work_once()
        self.at = None
        done = world.read(self.task_id)
        names = {run.id: f"run {n}" for n, run in enumerate(done.runs)} | {run.number: "number" for run in done.runs if run.number}
        text = re.sub(r"\bJ\w{7}\b", lambda found: names[found[0]], told_end(done) + finding(done))
        return (done.end, done.why, text, done.versions, [(run.version, run.test, run.evidence) for run in done.runs],
                [prompt.user for prompt in model.prompts])

    # What is true of the system, whatever the store says

    def held_by(self, owner):
        """The jobs of this user that hold something: they go on, or nobody can see that they ended."""
        blind = self.unseen & self.zos.stuck if self.world.route == "spool" else set()
        return {run for run in set(self.zos.going) | blind if self.runs[run].owner == owner}

    def not_deletable(self):
        """The runs that have ended and whose input cannot be deleted."""
        blind = self.unseen if self.world.route == "spool" else set()
        return self.zos.stuck - set(self.zos.going) - blind


def told_less(alone, together, tests):
    """The task alone, but where the other one was told less of the same run, with that finding. How often that was."""
    end, why, text, versions, runs, prompts = alone
    count = 0
    for n, (version, other) in enumerate(zip(versions, together[3], strict=True)):
        less = [found.text for at, test, evidence in runs if at == version.n and tests[test].shown and evidence
                if (found := compare(tests[test], evidence, quiet=True))]
        if version.finding != other.finding and other.finding in less:
            count += 1
            text = text.replace(version.finding, other.finding)
            versions = (*versions[:n], replace(version, finding=other.finding), *versions[n + 1:])
            prompts = [prompt.replace(version.finding, other.finding) if at == n + 1 else prompt for at, prompt in enumerate(prompts)]
    return (end, why, text, versions, runs, prompts), count


def play_users(seed, tmp_path, zos, route):
    """How many tasks were played, how many yeses each reason refused, how many findings told less because of another task, and how
    many tasks were told all beside an input without a line that another one left."""
    rng = random.Random(seed)
    zos.reset()
    users, seen, refused = Users(tmp_path / "all", zos, route, rng), [], collections.Counter()
    for plan in [Plan(rng, n) for n in range(rng.randint(6, 9))]:
        said = users.agree(plan)
        if said is not Yes.STARTED:
            # Once the worker had a turn in which the system answered, a refusal is true.
            users.world.clock.ticks += 61
            users.turn()
            said = users.agree(plan)
            refused[said] += 1
            assert (said is Yes.RUN_GOES_ON) == bool(users.held_by(plan.owner)), (seed, plan.n, said)
            if said is not Yes.RUN_GOES_ON:
                stuck = users.not_deletable()
                assert (said is Yes.TOO_MANY_LEFT) == (len({users.runs[run] for run in stuck}) >= 2), (seed, plan.n, said)
            if said is Yes.TOO_MANY_LEFT:
                assert set(re.findall(r"\bJ\w{7}\b", told_left_over(users.world.store.leftovers(), "SYSA"))) == stuck, seed
        if said is not Yes.STARTED:
            for run in list(zos.going):
                zos.finish(run)
            zos.stuck.clear()
            users.turn()
            assert users.agree(plan) is Yes.STARTED, seed
        inputs = [lines for name, (_, lines) in zos.data.items() if name.endswith(".IN")]
        same_left = any(users.runs[run].held == "equal" for run in users.runs if f".{run}." in " ".join(zos.data))
        seen.append((plan, same_left, users.turn(plan, careless=True)))
        if plan.held == "none" and [] in inputs:  # and yet the model is told what the program wrote
            refused["told all"] += any(re.search('It wrote with SAY|of OUT is "', prompt) for prompt in seen[-1][2][-1])
        for run in list(zos.going):
            if rng.random() < 0.5:
                zos.finish(run)
        users.world.clock.ticks += rng.choice([0, 61, 3600, 2 * 86400])
        if rng.random() < 0.5:
            users.turn(careless=True)
    assert once(zos)
    for plan, same_left, together in seen:
        zos.reset()
        alone = Users(tmp_path / f"{plan.n}", zos, route)
        assert alone.agree(plan) is Yes.STARTED
        by_itself = alone.turn(plan)
        if plan.held == "equal" and same_left:
            by_itself, less = told_less(by_itself, together, plan.tests)  # the exception that the record of decisions names
            refused["told less"] += less
        assert by_itself == together, (seed, plan.n, vars(plan))
    return len(seen), refused


def test_what_other_users_do_changes_nothing_of_a_task_but_when_it_starts(tmp_path, zos, world):
    """Tasks of three users with stops, jobs that go on, lost connections and inputs that cannot be deleted, against each task alone. Only
    a task that holds back the same lines as one that left something can be told less of what its program wrote."""
    played, refused = 0, collections.Counter()
    for seed in (27, 28):  # in these, on each route, both refusals, the exception and an empty input that is left all happen
        tasks, said = play_users(seed, tmp_path / f"{seed}", zos, world.route)
        played, refused = played + tasks, refused + said
    assert played == 15 and {Yes.TOO_MANY_LEFT, Yes.RUN_GOES_ON} <= refused.keys() and refused["told less"] and refused["told all"]
