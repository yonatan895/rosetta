"""Jobs that read a dump with IPCS (ADR-0032), against the stand-in of test_zos_jobs. The reports have the forms of the books' examples
(IPCS Commands: STATUS, SUMMARY, WHERE, LIST; Language Environment Debugging Guide: LEDATA), with names and numbers of our own. No real
system wrote any of them."""
from __future__ import annotations

import re

import pytest

from rosetta.zos_jobs.endpoint import order
from rosetta.zos_jobs.form import FormError
from rosetta.zos_jobs.reports import Reason, State
from rosetta.zos_jobs.system import DumpSettings
from rosetta.zos_jobs.texts import next_page, told, told_jobs
from tests.test_zos_jobs import (  # noqa: F401  (fixtures)
    PREFIX,
    Machine,
    quick,
    service,
    spooled,
    user,
    zos,
)

DUMP = "PAY.DUMP.D361"
SAME = ["BLS21001I IPCS for z/OS 02.04.00-0", "BLS18224I Dump of z/OS 02.04.00-0 - level same as IPCS level"]
SYSTEM = ["SYSTEM STATUS", "Nucleus member name: IEANUC01", "TIME OF DAY CLOCK: DF0A1B2C 3D4E5F60 12/26/2026 03:14:15.926535 local",
          "Program Producing Dump: SYSMDUMP"]
FAILDATA = [
    "          *  *  *  DIAGNOSTIC DATA REPORT  *  *  *", "SEARCH ARGUMENT ABSTRACT", "     Symptom             Description",
    "     RIDS/PAYCALC#L      Load module name: PAYCALC", "     RIDS/PAYRATE        Csect name: PAYRATE",
    "     AB/S00C7            System abend code: 00C7", "     PRCS/00000007       Abend reason code: 00000007",
    "     REGS/0C2D6          Register/PSW difference for R0C: 2D6", "     RIDS/PAYEXIT#R      Recovery routine csect name: PAYEXIT",
    "Time of Error Information", "  PSW: 078D1000 9B2042DC   Instruction length: 06   Interrupt code: 0007",
    "  Failing instruction text: 4780C2E0 FA32D0B0 C4F0F833", "  Registers 0-7",
    "  GR: 00000000 00000001 00000002 00000003  00000004 00000005 00000006 00000007",
    "  AR: 11111111 11111111 11111111 11111111  11111111 11111111 11111111 11111111", "  Registers 8-15",
    "  GR: 00000008 00000009 0000000A 0000000B  1B204006 0000000D 9B2042AA 00000000",
    "  Home ASID: 0044    Primary ASID: 0044    Secondary ASID: 0044",
    "  FRR parameter area on entry to FRR:", "  +00 C3E4E2E3 40D5C1D4 C5400000 00000000"]
KEYFIELD = [
    "    * * * *   K E Y F I E L D S   * * * *", "JOBNAME PAYNIGHT", "    SELECTED BY: TCB ERROR", " ASCB: 00F50A80",
    "    FWDP..... 00F50900  ASID..... 0044      TRQP..... 80F50F01", " TCB: 008FF0C8",
    "    CMP...... 940C7000  PKF...... 80        LMP...... FF        DSP...... 8C", " PRB: 008D1B00",
    "    WLIC..... 00020007  OPSW..... 078D1000  9B2042DC",
    "    EP....... PAYCALC   ENTPT.... 9B204000"]
CEEDUMP = [
    "Information for enclave PAYCALC", "  Information for thread 8000000000000000", "  Traceback:",
    "    DSA   Entry       E  Offset  Statement   Load Mod             Program Unit                   Service  Status",
    "    1     PAYRATE     +000002DC  118         PAYCALC              PAYRATE                                 Exception",
    "    2     PAYCALC     +00000412  64          PAYCALC              PAYCALC                                 Call",
    "    DSA   DSA Addr   E  Addr    PU Addr    PU Offset  Comp Date  Compile Attributes",
    "    1     1B7041D0   1B204000   1B204000   +000002DC  20261201   COBOL",
    "  Control Blocks for Active Routines:", "    DSA for PAYRATE: 1B7041D0",
    "      +000000  FLAGS.... 1002      member... 9100      BKC...... 1B704030",
    "      +000010 1B7041E0  C3E4E2E3 D6D4C5D9 40E2D4C9 E3C80000  |CUSTOMER SMITH..|",
    "      +000020 1B704200  C3C5C5F3 F2F0F7E2 40E2D4C9 E3C80000  |CEE3207S SMITH..|"]
FIRST = {"SYSTEM": SYSTEM, "FAILDATA": FAILDATA, "KEYFIELD": KEYFIELD, "CEEDUMP": CEEDUMP}


class Ipcs:
    """Runs the reports of a job as its commands in SYSTSIN ask for them: `reports` has the lines of each by its name."""

    def __init__(self, reports, head=SAME, tso=("IDC3012I ENTRY DEMO.SYSA.WORK.DDIR NOT FOUND", "READY"), ends=True,
                 log=("IEF142I DEMOJOBA IPCS - STEP WAS EXECUTED - COND CODE 0000",)):
        self.reports, self.head, self.tso, self.ends, self.log = reports, list(head), list(tso), ends, log

    def listing(self, jcl):
        lines = ["1IPCS PRINT LOG FOR USER DEMOJOB"]
        for line in jcl:
            if note := re.fullmatch(r"NOTE '(.*)'", line):
                if note[1].endswith(" END") and not self.ends:
                    break
                lines.append(f" {note[1]}")
                if note[1].startswith("DUMP "):
                    lines += [f" {one}" for one in self.head]
                elif not note[1].endswith(" END"):
                    lines += [f" {one}" for one in self.reports.get(note[1].split()[-1], [])]
        return lines

    def __call__(self, system, job_id, work):
        made = {"LIST": self.listing(system.jobs[-1]), "MSGS": [f" {one}" for one in self.tso]}
        if any("IPCSPRNT DD SYSOUT=*" in line for line in system.jobs[-1]):
            spooled([("IPCSPRNT", made["LIST"]), ("SYSTSPRT", made["MSGS"])], log=self.log)(system, job_id, work)
            return
        system.data |= {f"{work}.{job_id}.{kind}": ("WORK01", lines) for kind, lines in made.items()}
        system.data[f"{work}.{job_id}.DONE"] = ("WORK01", [f"ROSETTA DONE {job_id}"])


def reader(zos, user, ipcs, dumps=None, **changes):  # noqa: F811
    zos.run = ipcs
    return service(zos, user, dumps=dumps or DumpSettings(), **changes)


@pytest.mark.parametrize("route", ["data_sets", "spool"])
def test_a_first_look_tells_the_abend_its_place_the_registers_and_the_traceback(zos, user, route):  # noqa: F811
    system = reader(zos, user, Ipcs(FIRST), results=route)
    report = system.dump(f" {DUMP.lower()} ", within_s=5)
    assert (report.state, report.reason, report.more) == (State.READ, None, False)
    assert report.text == (
        "Abend code (system): 0C7", "Reason code: 00000007", "Load module: PAYCALC", "CSECT: PAYRATE", "Job: PAYNIGHT",
        "Time of the dump: 12/26/2026 03:14:15 local", "PSW: 078D1000 9B2042DC, instruction length 06, interrupt code 0007",
        "PSW address minus entry point of PAYCALC: 2DC, an offset in PAYCALC only if the address lies in it",
        "PSW address minus register: R0C 2D6",
        "Text near the PSW, not always the instruction that failed: 4780C2E0 FA32D0B0 C4F0F833", "Address space (ASID): 0044",
        "Registers 0-3: 00000000 00000001 00000002 00000003", "Registers 4-7: 00000004 00000005 00000006 00000007",
        "Registers 8-B: 00000008 00000009 0000000A 0000000B", "Registers C-F: 1B204006 0000000D 9B2042AA 00000000",
        "Traceback:", *CEEDUMP[3:8])
    assert told(report) == (
        f"First look at the dump {DUMP} on SYSA, job JOB04711. What lies at the address of the PSW: read dump {DUMP} on SYSA, section where "
        "1B2042DC asid 0044. More sections: where, code, storage, trace, blocks, conditions, stack, cobol, pli, c, errors, console. The "
        f"reports themselves: listing of {report.job_id}.")
    # Another request finds the same by the id alone, and the list says what the job was for.
    assert system.result(report.job_id, within_s=5).text == report.text
    assert f"{report.job_id}: dump, sent " in told_jobs(system.jobs(within_s=5))[1]
    # Without the report on the error the task's own control block has the code.
    zos.run = Ipcs(FIRST | {"FAILDATA": [], "KEYFIELD": [*KEYFIELD, "    CMP...... 80000FC7  PKF...... 80"]})
    other = system.dump(DUMP, within_s=5)
    assert other.text[0] == "Completion code in the control block of the task: system 0C7, user 4039" and "no abend code" not in told(other)


# Storage as the books show it in reports and by LIST: short data, addresses above the bar, words alone.
ROWS = ["  +002    C4C4D5C1    D4C5                                |DDNAME          |", "    +0AA    0003", "  _0092000. 00000001 00091058 ]........]",
        "  _0092018  00000001_0008E058", "00000050_1B7041E0. C3E4E2E3", "  00000001_00091058  00000001_00090058", "         F4F9F0C1 E3E2C2F5 F7F10000",
        "00887060. 00000200", "                       |SMITH...|"]
AREA = ["LIST 1B7041E0. ASID(X'0044') LENGTH(X'40') AREA", "1B7041E0. C3E4E2E3 D6D4C5D9 40E2D4C9 E3C80000 | CUSTOMER SMITH.. |",
        "1B7041F0. D7C1E2E2 E6D6D9C4 7EE2C5C3 D9C5E300 | PASSWORD=SECRET1 |"]


@pytest.mark.parametrize("route", ["data_sets", "spool"])
def test_what_a_dump_job_left_is_screened_the_same_with_dumps_switched_off(zos, user, route):  # noqa: F811
    reports = Ipcs(FIRST | {"STORAGE": AREA})
    system, off = reader(zos, user, reports, results=route), service(zos, user, results=route)
    first = system.dump(DUMP, within_s=5)
    asked = system.dump(DUMP, "storage", address="1B7041E0", asid="44", within_s=5)
    for report in (first, asked):
        before, after = (one.part(report.job_id, "LIST", 1, within_s=5) for one in (system, off))
        assert after == before and after.lines and "SECRET1" not in str(after) and ("SMITH" in str(after)) == (report is asked)
        found = off.result(report.job_id, within_s=5)
        assert found.text == report.text and "read dump" not in told(found) and "More sections" not in told(found)
        assert f"{report.job_id}: dump, sent " in str(told_jobs(off.jobs(within_s=5)))
    # A kind of job, or a report, that a later release makes and this one does not know.
    other = f"{asked.job_id[:3]}Z{asked.job_id[4:]}"
    zos.data |= {name.replace(asked.job_id, other): (volume, [line.replace(asked.job_id, other).replace("STORAGE", "LATER") for line in lines])
                 for name, (volume, lines) in zos.data.items() if asked.job_id in name}
    for job in zos.spool.values():
        job.files = [(dd, [line.replace(asked.job_id, other).replace("STORAGE", "LATER") for line in lines]) for dd, lines in job.files]
    listing = system.part(other, "LIST", 1, within_s=5)
    assert listing.lines and "SMITH" not in str(listing) and "SECRET1" not in str(listing) and listing.notes
    assert f"{other}: another kind of job, sent " in str(told_jobs(system.jobs(within_s=5)))


IN_LOG = "IEF450I DEMOJOBA IPCS - ABEND={} U0000 REASON=00000010"
CAN_BE = ("It can be that the data set is not there, that this service may not read it, or that it is no dump for IPCS: the output of "
          "SYSUDUMP, SYSABEND and CEEDUMP is text, to be read as the output of its job.")
NO_STORAGE = "z/OS had not enough storage for it. The step asks for 128 MB; a REGION on the JOB statement can allow less. Show this to an operator."
ENDED = ["IKJ56641I IPCS ENDED DUE TO ERROR+", "IKJ56640I SYSTEM ABEND CODE 878   REASON CODE 0010"]


@pytest.mark.parametrize("route, log, tso, reason, says", [
    ("spool", IN_LOG.format("S322"), [], Reason.NO_REPORT, ("It left no message. Step IPCS ended abnormally, code S322. Its processor time was used "
     "up. The step asks for 5 minutes; a TIME on the JOB statement can allow less. Show this to an operator.")),
    ("spool", IN_LOG.format("S80A"), [], Reason.NO_REPORT, f"It left no message. Step IPCS ended abnormally, code S80A. {NO_STORAGE}"),
    ("data_sets", "", ENDED, Reason.NO_REPORT, f"What it said is below. The command IPCS ended abnormally, code S878. {NO_STORAGE}"),
    ("spool", IN_LOG.format("S0C4"), [], Reason.NO_REPORT, "It left no message. Step IPCS ended abnormally, code S0C4. Ask: log of {id}."),
    ("spool", "IEF272I DEMOJOBA IPCS - STEP WAS NOT EXECUTED", [], Reason.NO_REPORT, "It left no message. Step IPCS was not run. Ask: log of {id}."),
    ("spool", "IEF142I DEMOJOBA IPCS - STEP WAS EXECUTED - COND CODE 0012", [], Reason.NO_REPORT,
     f"It left no message. The job's log shows return code 12 for step IPCS. {CAN_BE}"),
    ("data_sets", "", [], Reason.NO_REPORT, f"It left no message. The job's own log may say why. {CAN_BE}"),
    ("data_sets", "", ["BLS21101I Dump directory in use"], Reason.NO_REPORT,
     "What it said is below. The directory that IPCS needs was in use. Order it again in a few minutes."),
    ("data_sets", "", ["IDC3009I ** VSAM CATALOG RETURN CODE IS 56 - REASON CODE IS IGG0CLFT-6"], Reason.NO_REPORT,
     ("What it said is below. z/OS reported an error with the directory that IPCS needs, a VSAM data set under the prefix of this service. "
      "Show the message to an operator.")),
    ("data_sets", "", ["IKJ56500I COMMAND IPCS NOT FOUND"], Reason.NO_REPORT,
     "What it said is below. z/OS did not find the command IPCS. Show this to an operator."),
    ("spool", IN_LOG.format("S222"), [], Reason.CANCELLED,
     "The job {id} was cancelled on SYSA, job JOB04711. Step IPCS ended abnormally, code S222. If nobody meant to cancel it, order it again."),
    ("spool", "IEF453I DEMOJOBA - JOB FAILED - JCL ERROR", [], Reason.JCL_ERROR, "Ask: log of {id}."),
], ids=["time", "storage", "storage-in-tso", "abend", "not-run", "return-code", "silent", "in-use", "no-directory", "no-ipcs", "cancelled", "jcl"])
def test_a_job_without_a_report_says_what_happened_to_it(zos, user, route, log, tso, reason, says):  # noqa: F811
    absent = ["IDC3012I ENTRY DEMO.SYSA.WORK.DDIR NOT FOUND", "IDC3009I ** VSAM CATALOG RETURN CODE IS 8 - REASON CODE IS IGG0CLEG-42"]
    report = reader(zos, user, Ipcs({}, head=[], tso=[*absent, *tso], ends=False, log=[log]), results=route).dump(DUMP, within_s=5)
    assert report.reason == reason and told(report).endswith(says.format(id=report.job_id))
    if reason is Reason.NO_REPORT:  # that no directory was left from before is no message
        assert list(report.text) == tso


def test_a_look_that_ended_abnormally_halfway_says_so_beside_what_it_found(zos, user):  # noqa: F811
    half = Ipcs({"SYSTEM": SYSTEM}, ends=False, log=[IN_LOG.format("S322")])
    said = told(reader(zos, user, half, results="spool").dump(DUMP, within_s=5))
    assert "something can be missing. Step IPCS ended abnormally, code S322. Its processor time was used up." in said
    assert "It names no abend code. IPCS made no report of the data of the error" in said and "Language Environment has" not in said


def test_a_listing_over_the_limit_is_told_from_its_begin(zos, user, monkeypatch):  # noqa: F811
    monkeypatch.setattr("rosetta.zos_jobs.results.RESULT_MAX_BYTES", 20_000)
    system = reader(zos, user, Ipcs(FIRST | {"CEEDUMP": [*CEEDUMP, *(f"    control block {n}" for n in range(2_000))]}))
    report = system.dump(DUMP, within_s=5)
    longer = "The listing is longer than the 8 MB that this service reads, so "
    assert "CSECT: PAYRATE" in report.text and f"{longer}something can be missing." in told(report)
    at, seen = 1, 0
    while (listing := system.part(report.job_id, "LIST", at, within_s=5)).more:
        at, seen = at + 1, seen + len(listing.lines)
    assert listing.reason is None and listing.lines and f"{longer}what follows is not shown." in listing.notes


def test_storage_is_shown_only_in_a_section_that_was_asked_for_and_passwords_never(zos, user):  # noqa: F811
    kept = "       0-3  00000001_00000002 00000003_00000004"  # registers
    system = reader(zos, user, Ipcs(FIRST | {"FAILDATA": [*FAILDATA, *ROWS, kept], "STORAGE": AREA, "CODE": AREA}))
    first = system.dump(DUMP, within_s=5)
    listing = system.part(first.job_id, "LIST", 1, within_s=5)
    assert not {f" {row}" for row in ROWS} & set(listing.lines) and f" {kept}" in listing.lines
    assert "SMITH" in str(CEEDUMP) and "SMITH" not in str((first, listing)) and "C3E4E2E3" not in str(listing.lines)
    assert "System abend code: 00C7" in str(listing.lines) and "Exception" in str(listing.lines)
    assert listing.notes == ("Lines that hold storage of the program are left out.",)
    asked = system.dump(DUMP, "storage", address="9B7041E0", asid="44", length=64, within_s=5)
    assert "LIST 1B7041E0. ASID(X'0044') LENGTH(64) AREA" in zos.jobs[-1] and "STATUS FAILDATA" not in zos.jobs[-1]
    assert "CUSTOMER SMITH" in str(asked.text) and "SECRET1" not in str(asked.text)
    assert "SECRET1" not in str(system.part(asked.job_id, "LIST", 1, within_s=5).lines)
    assert told(asked).startswith(f"The section storage of the dump {DUMP} on SYSA, job JOB04712. It can hold data of customers.")
    assert "It can hold data of customers." in told(system.dump(DUMP, "code", address="9B7041E0", asid="44", within_s=5))


def test_a_message_in_a_box_of_bars_is_no_storage_in_the_log(zos, user):  # noqa: F811
    box, row = "03.14.15 JOB04711  | THE SYSTEM GOES DOWN AT 18:00 |", "+000010 1B7041E0  C3E4E2E3 D6D4C5D9  |CUSTOMER|"
    system = reader(zos, user, Ipcs(FIRST, log=[box, row]), results="spool")
    log = system.part(system.dump(DUMP, within_s=5).job_id, "LOG", 1, within_s=5)
    assert box in log.lines and row not in log.lines and log.notes == ("Lines that hold storage of the program are left out.",)


def test_a_long_section_is_read_in_pages(zos, user):  # noqa: F811
    system = reader(zos, user, Ipcs({"TRACE": [f"01 0044 008FF0C8  SVC {n:05}" for n in range(300)]}))
    report = system.dump(DUMP, "trace", within_s=5)
    assert (len(report.text), report.more) == (200, True)
    assert next_page(report) == f"This is its first page. For the next one ask: listing of {report.job_id} page 2."
    rest = system.part(report.job_id, "LIST", 2, within_s=5)
    assert rest.lines[0].split()[-1] == f"{int(report.text[-1].split()[-1]) + 1:05}" and not rest.more


LATER = ["BLS21001I IPCS for z/OS 02.04.00-0", "BLS18224I Dump of z/OS 02.05.00-0 - level differs from", "IPCS level"]


@pytest.mark.parametrize("ipcs, section, reason, says", [
    (Ipcs(FIRST, head=LATER), None, None,
     "The dump is of z/OS 02.05.00-0, and this IPCS is of z/OS 02.04.00-0: what it shows can be wrong or missing."),
    (Ipcs(FIRST, head=[]), None, None, "IPCS does not say whether its level fits the dump."),
    (Ipcs(FIRST | {"CEEDUMP": ["BLS18104I Symbol CEECAA not found"]}), None, None,
     "IPCS made no report of the traceback of Language Environment. Only a program under Language Environment has a traceback."),
    (Ipcs(FIRST | {"FAILDATA": [], "KEYFIELD": [line.replace("940C7000", "00000000") for line in KEYFIELD]}), None, None,
     "It names no abend code: a dump that an operator or a trap asked for has none. IPCS made no report of the data of the error."),
    (Ipcs(FIRST, ends=False), None, None, "The output stops before the end of the IPCS session, so something can be missing."),
    (Ipcs({}, head=[], tso=["IKJ56228I DATA SET PAY.DUMP.D361 NOT IN CATALOG OR CATALOG CAN NOT BE ACCESSED"]), None, Reason.NO_REPORT,
     f"IPCS made no report of the dump {DUMP} on SYSA, job JOB04711. What it said is below. The job's own log may say why. It can be"),
    (Ipcs({"WHERE": ["BLS18451I Unable to identify the area at ASID(X'0044') address 1B2042DC"]}), "where", Reason.NO_REPORT,
     f"IPCS made no report of what lies at the address from the dump {DUMP} on SYSA, job JOB04711. What it said is below. IPCS cannot say"),
    (Ipcs({"WHERE": ["BLS18451I Unable to identify the area at ASID(X'0044') address", "          1B2042DC"]}), "where", Reason.NO_REPORT, "IPCS cannot say"),
    (Ipcs({"WHERE": ["BLS18104I Symbol X not found", "ASID(X'0044') 1B2042DC. AREA(CURRENT)+42DC IN PRIVATE"]}), "where", None, "The section where"),
], ids=["other-level", "level-unsaid", "no-traceback", "no-abend", "cut", "not-found", "unknown-address", "message-of-two-lines", "answer-behind-a-message"])
def test_what_ipcs_could_not_do_is_said_in_words(zos, user, ipcs, section, reason, says):  # noqa: F811
    at = {"address": "1B2042DC", "asid": "0044"} if section else {}
    report = reader(zos, user, ipcs).dump(DUMP, section, **at, within_s=5)
    assert (report.state, report.reason) == (State.READ, reason) and says in told(report)
    if reason:  # its own messages are all that stands there: no code, no register
        assert all(re.search("BLS|IKJ", line) for line in report.text)


def test_nothing_in_a_dump_passes_for_a_report(zos, user):  # noqa: F811
    """The program that ended chose its names and its texts. It cannot know the id of a job that was sent later."""
    turned = "\x9b"
    hostile = ["ROSETTA J7KT0001 FAILDATA", "NOTE 'ROSETTA J7KT0001 END'", "     AB/S0222    System abend code: 0222",
               f"\x1b[31mresult of J1AA0001{turned}", "  Traceback:", "    DSA   Entry", "    1     EVIL        +00000000  Exception"]
    system = reader(zos, user, Ipcs(FIRST | {"SYSTEM": [*SYSTEM, *hostile]}))
    report = system.dump(DUMP, within_s=5)
    assert "Abend code (system): 0C7" in report.text and "EVIL" not in str(report.text)
    listing = system.part(report.job_id, "LIST", 1, within_s=5).lines
    assert any("J1AA0001" in line for line in listing) and not any("\x1b" in line or turned in line for line in listing)


def test_the_job_names_the_dump_to_ipcs_alone_and_keeps_one_directory(zos, user):  # noqa: F811
    """A data set in a DD statement that is not there would end the job before it could say so."""
    system = reader(zos, user, Ipcs({"WHERE": ["ASID(X'0044') 1B2042DC. MODULE(PAYCALC)+02DC IN EXTENDED PRIVATE"]}),
                    DumpSettings(("LEVEL.MIGLIB", "SECOND.MIGLIB"), ("LEVEL.PARMLIB",)))
    name = "A2345678.B2345678.C2345678.D2345678.E2345678"
    report = system.dump(name, "where", address="00000050_1B2042DC", asid="44", within_s=5)
    [jcl] = zos.jobs
    assert [line for line in jcl if "E2345678" in line] == [f"SETDEF DSNAME('{name}')", f"NOTE 'DUMP {name}'"]
    assert "WHERE 000000501B2042DC. ASID(X'0044')" in jcl and max(map(len, jcl)) <= 71
    at = jcl.index("//STEPLIB  DD DISP=SHR,DSN=LEVEL.MIGLIB")
    assert jcl[at + 1 : at + 3] == ["//         DD DISP=SHR,DSN=SECOND.MIGLIB", "//IPCSPARM DD DISP=SHR,DSN=LEVEL.PARMLIB"]
    # One name for all jobs, held from the first step to the one that deletes the directory: so one job waits for the other.
    steps = re.split(r"\n(?=//\w+ +EXEC )", "\n".join(jcl))
    assert [step.split()[0] for step in steps[1:] if f"DSN={PREFIX}.DDIR.LOCK," in step] == ["//CLEAN", "//GONE"]
    assert f"  DELETE {PREFIX}.DDIR CLUSTER PURGE" in steps[3] and "COND=EVEN" in steps[3]
    # The directory is no job, and a self-test is none that reads a dump.
    zos.data |= {f"{PREFIX}.DDIR{part}": ("WORK01", []) for part in ("", ".D", ".I")}
    assert [row.job_id for row in system.jobs(within_s=5).rows] == [report.job_id] and report.job_id[3] == "T"
    assert system.self_test(within_s=2).job_id[3] == "S"
    assert system.jcl("dump").count("SETDEF DSNAME('EXAMPLE.DUMP')") == 1


@pytest.mark.parametrize("route", ["data_sets", "spool"])
def test_a_dump_job_that_the_system_starts_again_ends_in_a_whole_report(zos, user, route):  # noqa: F811
    ipcs = Ipcs(FIRST)

    def run(system, job_id, work):
        machine, jcl = Machine(system, work, job_id), system.jobs[-1]
        machine.written["IPCS"] = {"IPCSPRNT": ipcs.listing(jcl), "SYSTSPRT": ["READY"]}
        for stop in ("IPCS", None):
            machine.run(jcl, stop)
        spooled(machine.files, log=machine.log, done=False)(system, job_id, work)
    report = reader(zos, user, run, results=route).dump(DUMP, within_s=5)
    assert (report.state, report.reason) == (State.READ, None) and "CSECT: PAYRATE" in report.text


@pytest.mark.parametrize("asked", [
    {"dump": "PAY.DUMP')"}, {"dump": "PAY"}, {"section": "tso"}, {"section": "where"}, {"section": "where", "address": "1B2042DC"},
    {"section": "where", "address": "1B2042DC. TSO", "asid": "0044"}, {"section": "trace", "address": "1B2042DC", "asid": "0044"},
    {"section": "storage", "address": "0", "asid": "1", "length": 257}, {"section": "storage", "address": "0", "asid": "1", "length": 0},
    {"section": "storage", "address": "0", "asid": "1", "length": -1}])
def test_no_text_of_a_caller_reaches_ipcs_as_a_command(zos, user, asked):  # noqa: F811
    reply = order(reader(zos, user, Ipcs(FIRST)), {"action": "dump", "dump": DUMP, "within_s": 5} | asked)()
    assert (reply["submitted"], zos.jobs, zos.data) == ("no", [], {}) and "othing was sent." in reply["text"]


def test_without_the_setting_no_dump_is_read(zos, user):  # noqa: F811
    system = service(zos, user)
    for asked in ({"action": "dump", "dump": DUMP}, {"action": "jcl", "kind": "dump"}):
        with pytest.raises(ValueError):
            order(system, asked)
    assert zos.commands == [] and system.self_test(within_s=2).job_id[3] == "S"
    with pytest.raises(FormError, match="miglib must hold data set names"):
        DumpSettings(("SYS1.MIGLIB(X)",))
    with pytest.raises(FormError, match="parmlib may hold at most 20 data set names"):
        DumpSettings(parmlib=("SYS1.PARMLIB",) * 21)
