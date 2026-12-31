"""systems.yaml from the operator's file to one connector for each z/OS user (docs/deploy.md#systems-file):
what the file may say, the objects it renders, and the check before a deploy that no password z/OS has
refused is sent again by a new pod."""

from __future__ import annotations

import asyncio
import json
import re
import shlex
import stat
from pathlib import Path
from typing import Any

import pytest
import yaml
from scripts.airgap import check_app_ownership, model_config, models_file, systems_file
from starlette.testclient import TestClient

from rosetta import zos_systems
from rosetta.coding_loop.gateway import GatewayModel
from rosetta.coding_loop.prompt import Prompt
from rosetta.config import Settings
from rosetta.goals import service
from rosetta.goals.limits import Limits
from rosetta.mcp import __main__ as mcp_main
from tests.helpers_airgap import REPO, make_bin_tree, run_sh, system_path
from tests.helpers_helm import parsed
from tests.helpers_job_cleaning import no_cleaning_of_jobs  # noqa: F401  (fixture)
from tests.test_cross_process_contracts import _base_zos_env, _helm_render, _run_mapper

EXAMPLE = (REPO / "docs/systems.example.yaml").read_text(encoding="utf-8")


def _selected(folder: Path, text: str = EXAMPLE, **values: str) -> dict[str, str]:
    """What common.sh holds after it read the file."""
    (folder / "systems.yaml").write_text(text, encoding="utf-8")
    lines = systems_file.assignments(str(folder / "airgap.env"), "systems.yaml", values, ())
    return dict(word.partition("=")[::2] for line in lines.splitlines() for word in shlex.split(line) if "=" in word)


def test_the_example_is_a_file_that_is_taken(tmp_path):
    held = _selected(tmp_path)
    assert held["ZOS_TOOL_GROUPS"] == "zos-staff,docs-admins,zos-test"
    connectors = systems_file.connectors(held)
    assert [(one["id"], one["systems"], one["settings"]["ZOS_READ_SECRET"]) for one in connectors] == [
        ("prod", ["SYSA", "SYSB"], "zos-user-prod"), ("test", ["SYST"], "zos-user-test")]


@pytest.mark.parametrize(("old", "new", "says"), [
    ("user_secret: zos-user-test", "user_secret: zos-user-prod",
     "connectors.test.user_secret is the Secret of connectors.prod.user_secret: each z/OS user and each token has a Secret"),
    ("token_secret: zos-token-test", "token_secret: zos-token-prod", "is the Secret of connectors.prod.token_secret"),
    ("token_secret: zos-token-test", "token_secret: zos-user-prod", "is the Secret of connectors.prod.user_secret"),
    ("systems: [SYST]", "systems: [SYST, SYST]", "connectors.test.systems names a system twice"),
    ("    groups: [zos-test, docs-admins]\n", "", "connectors.test must set groups"),
    ("groups: [zos-test, docs-admins]", "groups: ['zos-test, docs-admins']", "must be one group name, without a comma"),
    ("default_system: SYSA", "default_system: SYSX", "default_system names a system that no connector speaks for"),
    ("    user_secret: zos-user-test", "    allowed_names: [A.B]\n    user_secret: zos-user-test",
     "takes no list of names: the security product's profile of the z/OS user alone decides what is read"),
    ("shared with SYST,", "</SITE_HINTS_DATA>", "must be one line without < > or a backquote"),
    ("shared with SYST,", "x" * 160, "connectors.prod.hints says"),
    ("passive_ports: 50000-50100\n      transport: ftps\n      ca_file: /work/settings/zos-ca.pem\n    # enabled", "password: secret-value\n    # enabled",
     "a field that connectors.test.ftp does not take"),
], ids=["one-user-secret", "one-token", "token-is-a-user-secret", "one-system", "no-groups", "one-group", "default", "a-list", "hint-form",
        "hint-length", "a-password"])
def test_a_file_that_would_mix_two_systems_is_refused_with_its_line_and_without_its_values(tmp_path, old, new, says):
    assert old in EXAMPLE
    with pytest.raises(ValueError, match=r"^systems\.yaml line \d+: ") as refused:
        _selected(tmp_path, EXAMPLE.replace(old, new))
    assert says in str(refused.value)
    assert not any(word in str(refused.value) for word in ("zos-user-prod", "zos-token-prod", "SYSX", "A.B", "secret-value", "xxxx"))


def test_the_file_and_the_single_system_keys_are_refused_together(tmp_path):
    lists = {"ZOS_READ_DATASET_ALLOWLIST", "ZOS_READ_JES_JOBNAME_PREFIXES", "ZOS_READ_LIBRARY_ALLOWLIST", "ZOS_READ_JES_OWNER_PREFIXES"}
    for key in lists | set(systems_file.REPLACED):
        with pytest.raises(ValueError, match="either in that file or with the single-system keys, not both") as refused:
            _selected(tmp_path, **{key: "some-value"})
        assert str(refused.value).startswith(f"{key} is set while ZOS_SYSTEMS_FILE selects systems.yaml")
    many = EXAMPLE.replace("groups: [zos-test, docs-admins]", "groups: [" + ", ".join(f"g{n}" for n in range(7)) + "]")
    with pytest.raises(ValueError, match="name 9 different groups, and all together may name at most 8"):
        _selected(tmp_path, many)


# The example's own commented block, switched on.
_BEFORE, _BLOCK = EXAMPLE.split("    # jobs:\n")
JOBS = _BEFORE + "    jobs:\n" + _BLOCK.replace("    #  ", "     ")


@pytest.mark.parametrize(("old", "new", "at", "says"), [
    ("enabled: true", "enabled: true\n      class: A", "class: A", "a field that connectors.test.jobs does not take (docs/deploy.md#zos-jobs"),
    ("      groups: [zos-test-jobs] ", "      # none ", "enabled: true", "connectors.test.jobs must set groups"),
    ("prefix: DEMO.WORK", "prefix: DEMO", "prefix: DEMO", "connectors.test.jobs.prefix must be a data set name of two or more qualifiers"),
    ("job_prefix: DEMO ", "job_prefix: LONGER ", "job_prefix", "must be the first one to four characters of a job name"),
    ("MACLIB, ", "MACLIB(X), ", "macro_libraries", "connectors.test.jobs.macro_libraries must hold data set names"),
    ("results: data_sets", "results: tape", "results", "connectors.test.jobs.results must be one of: data_sets, spool"),
    ("        // MSGLEVEL=(1,1),TIME=(1,0)", "        //STEP EXEC PGM=X", "//STEP EXEC", "connectors.test.jobs.job_card: job statement, line 2: "),
    ("[SYST]", "[SYST, SYSU]", "enabled: true", "must set system: this entry speaks for several, and jobs run on one of them"),
    ("enabled: true", "enabled: true\n      system: SYSA", "system: SYSA", "jobs.system must be one of the systems of this entry"),
], ids=["a-field", "nobody", "prefix", "job-prefix", "library", "results", "job-card", "which-system", "another-system"])
def test_a_jobs_block_is_judged_by_the_job_librarys_rules_and_the_line_is_named(tmp_path, old, new, at, says):
    _refused_at(tmp_path, JOBS, "jobs:", old, new, at, says)


def _refused_at(folder, text, block, old, new, at, says):
    """With `new` for `old` the file is refused, naming the line of the first `at` from `block` on."""
    assert old in text
    text = text.replace(old, new, 1)
    with pytest.raises(ValueError) as refused:
        _selected(folder, text)
    line = text[:text.index(at, text.index(f" {block}", text.index("\n  test:")))].count("\n") + 1
    assert str(refused.value).startswith(f"systems.yaml line {line}: ") and says in str(refused.value)


# The dumps block in it switched on too.
DUMPS = JOBS.replace("      # dumps: {enabled: true} ", "      dumps: {enabled: true, miglib: [LEVEL.MIGLIB]} ")


@pytest.mark.parametrize(("old", "new", "says"), [
    ("enabled: true, miglib", "enabled: true, tasklib", "a field that connectors.test.jobs.dumps does not take (docs/deploy.md#zos-dumps"),
    ("enabled: true, miglib", "miglib", "connectors.test.jobs.dumps must set enabled"),
    ("[LEVEL.MIGLIB]", "[LEVEL.MIGLIB(X)]", "connectors.test.jobs.dumps.miglib must hold data set names"),
], ids=["a-field", "neither-on-nor-off", "library"])
def test_a_dumps_block_is_judged_by_the_rules_of_what_reads_them(tmp_path, old, new, says):
    _refused_at(tmp_path, DUMPS, "dumps:", old, new, "dumps:", says)


def test_dumps_are_read_only_where_the_file_says_so_and_the_operator_is_told_who_sees_them(tmp_path):
    jobs = _objects(_values(tmp_path, JOBS))
    assert jobs == _objects(_values(tmp_path, DUMPS.replace("{enabled: true, m", "{enabled: false, m")))
    found = _objects(_values(tmp_path, DUMPS))
    assert {name for name in jobs if found[name] != jobs[name]} == {("Deployment", "rag-mcp-ftp-test"), ("Deployment", "rag-agent")}
    bridge, agent = _env(found["Deployment", "rag-mcp-ftp-test"]), _env(found["Deployment", "rag-agent"])
    assert json.loads(bridge["MCP_JOBS"].replace("$$", "$"))["dumps"] == {"miglib": ["LEVEL.MIGLIB"], "parmlib": []}
    assert zos_systems.load(agent["ZOS_SYSTEMS"].replace("$$", "$")).dumps == {"SYST"}
    assert "ZOS_SYSTEMS" in _env(jobs["Deployment", "rag-agent"]) and "dumps" not in _env(jobs["Deployment", "rag-agent"])["ZOS_SYSTEMS"]
    shown = "\n".join(systems_file.describe(_selected(tmp_path, DUMPS)))
    assert ("dumps read by IPCS: ON for the same groups, who can read the storage in every dump that the z/OS user may read; "
            "miglib LEVEL.MIGLIB") in shown


# The programs block in it switched on too.
PROGRAMS = JOBS.replace("      # programs: ", "      programs: ").replace("      #   ", "        ").replace(
    "\n    # enabled: false", "\n      max_sessions: 2\n    # enabled: false")
# And the worker that reaches goals with them.
GOALS = PROGRAMS.replace("\n# goals:", "\ngoals:").replace("\n#   enabled: true", "\n  enabled: true").replace("\n#   secret: rosetta-goals", "\n  secret: rosetta-goals")


def one_system_with_goals() -> str:
    """The same with one connector, for tests that run the scripts of a site: their cluster has one value for every token."""
    file = yaml.safe_load(GOALS.replace("ca_file: /work/settings/zos-ca.pem", f"ca_file: {REPO}/scripts/ci/chart-options/ca.pem"))
    file["connectors"] = {"test": file["connectors"]["test"]}
    file.pop("default_system", None)
    return json.dumps(file, default=str)


@pytest.mark.parametrize(("old", "new", "at", "says"), [
    ("tasks_a_day: 10", "rounds: 10", "rounds", "a field that connectors.test.jobs.programs does not take (docs/deploy.md#zos-programs"),
    ("        key_secret: zos-programs-key ", "        # none ", "enabled: true", "connectors.test.jobs.programs must set key_secret"),
    ("languages: [rexx] ", "languages: [rexx, basic] ", "languages", "jobs.programs.languages must be a list with one or more of: "),
    ("languages: [rexx] ", "languages: [rexx, java] ", "enabled: true", "jobs.programs.java_sdk must be a path in z/OS UNIX that begins with / and"),
    ("tasks_a_day: 10", "java_directory: /u/$USER", "java_directory", "jobs.programs.java_directory must be a path in z/OS UNIX"),
    ("sysname: SYST ", "sysname: syst.example ", "sysname", "jobs.programs.sysname must be the system's own name, 1 to 8 characters in upper case"),
    ("gateway_ip: 192.0.2.40", "gateway_ip: [192.0.2.40, 192.0.2.0/24]", "gateway_ip", "gateway_ip must be an IPv4 address without a prefix length, or a list of at most 4"),
    ("prefix: DEMO.RUNS", "prefix: DEMO.WORK.PROGRAMS.OF.USERS", "prefix: DEMO.WORK.P", "jobs.programs.prefix must be a data set name of two"),
    ("tasks_a_day: 10", "tasks_a_day: 0", "tasks_a_day", "jobs.programs.tasks_a_day must be a whole number from 1 to 1000"),
], ids=["a-field", "no-key", "language", "no-sdk", "directory", "system", "address", "prefix", "a-day"])
def test_a_programs_block_is_judged_by_the_rules_of_what_runs_them(tmp_path, old, new, at, says):
    _refused_at(tmp_path, PROGRAMS, "programs:", old, new, at, says)


# The language that only a site has, in the example.
LANGUAGE = "languages:\n" + re.sub("(?m)^# ?", "", EXAMPLE.partition("\n# languages:\n")[2])
_OWN = PROGRAMS.partition("\n# languages:\n")[0] + "\n" + LANGUAGE
_GO, _SAID = "      @GO@\n", "      //SYSPRINT DD DISP=OLD,DSN=@WORK@.@ID@.SAID\n"


@pytest.mark.parametrize(("old", "new", "at", "says"), [
    ("  site4:", "  Site4:", "title", "languages.Site4 the name of a language is 1 to 16 of a-z and 0-9"),
    ("  site4:", "  jcl:", "jcl", "languages.jcl cannot be described here: programs in it need code of Rosetta's own"),
    ("title: Site", "titel: Site", "titel", "languages.site4.titel: is no field here. There are: title, writes_with, form, steps, "),
    ("    writes_with: SHOW", "    #", "title", "languages.site4 must set writes_with"),
    (_GO, "", "//SYSIN", "languages.site4.steps: an EXEC statement or the line @GO@ must come first"),
    (_GO, "      //C EXEC PGM=X\n", "steps", "languages.site4.steps: the line @GO@ is missing. Before it stand the steps that make a program ready"),
    (_GO, "      //C EXEC SITEPROC\n" + _GO, "//C ", "this step calls a procedure. Write out its steps: the JESJCL of a job that calls it shows them"),
    (_GO, "      // IF (C.RC = 0) THEN\n" + _GO, "// IF", "only EXEC and DD statements stand here, their data, comments and the line @GO@"),
    (_GO, _GO + "      //C EXEC PGM=X\n", "//C ", "behind @GO@ stand DD statements only: they belong to the one step that runs the program"),
    (_GO, "      //C EXEC PGM=X,COND=(0,NE)\n" + _GO, "//C ", "leave COND out: each step gets one, so that none runs after one that failed"),
    (_GO, "      //M0 EXEC PGM=X\n" + _GO, "//M0 ", "a step needs a name of its own, of at most 7 characters, and these are taken: AB, BEGUN, "),
    (_GO, "".join(f"      //C{n} EXEC PGM=X\n" for n in range(8)) + _GO, "//C7 ", "at most 7 steps make a program ready"),
    (_GO, "      //C EXEC PGM=X,\n" + _GO, "//C ", "this line ends with a comma, so the next one must go on with it"),
    (_GO, "      //C EXEC PGM=X\n      //SYSLIN DD DSN=&&OBJECTS2,DISP=(,PASS)\n" + _GO, "//SYSLIN", "the name behind &&, has at most 7 characters"),
    (_GO, _GO + "      //IN DD DUMMY\n", "//IN ", "the program's step has IN, OUT, PATH already"),
    (_GO, _GO + "      //LOG DD SYSOUT=A\n", "//LOG ", "SYSOUT must be *, so that MSGCLASS of the JOB statement is the only output class"),
    (_GO, _GO + "      //LOG DD DISP=OLD,DSNAME='@WORK@.@ID@.RC'\n", "//LOG ", "the data sets BEGUN, DONE, IN, OUT, RC, WHERE of a run belong to the job"),
    (_GO, _GO + "      //LOG DD DSN=@USER@.LOG\n", "//LOG ", "an @ stands only around these names: WORK, ID, VOL, "),
    ("@ID@.SAID\n    start", "@ID@.SAID,UNIT=3390,VOL=SER=@VOL@\n    start", "//SYSPRINT", "with the longest names this line has 92 columns, and 71 are the most"),
    (_GO, f"      //MAKE     EXEC PGM=A,PARM='{'X' * 42}'\n{_GO}", "//MAKE", "with the longest names and the comma before its COND this line has 72 columns"),
    ("@WORK@.@ID@.SRC", "A.PROGRAM", "steps", "no DD statement reads the program, which stands in @WORK@.@ID@.SRC"),
    (_SAID, "      //SYSPRINT DD SYSOUT=*\n", "steps", "a DD statement must name @WORK@.@ID@.SAID, for what the program writes with SHOW"),
    ("languages:\n", 'languages:\n  cobol: {steps: "@GO@\\n//SYSIN DD DSN=@WORK@.@ID@.SRC\\n//LOG DD DSN=@WORK@.@ID@.SAID"}\n', "cobol:",
     "languages.cobol.good.COB: must be a step before @GO@, with the highest return code that is still good"),
    ("{pgm: SITE4}", "[{pgm: SITE4}, {pgm: SITE5}]", "start", "languages.site4.start.1: every way to start needs has, but the last one"),
    ("{pgm: SITE4}", "{pgm: SITE4, parm: GO}", "start", "languages.site4.start.parm: must hold @ARGUMENT@, or the steps must: else the argument of a test is"),
    ("      @TIME@\n", "", "tell: |", "must hold each of these once, on a line of its own: @ONCE@, @DATA@, @SAID@, @TIME@, @PATH@."),
    ("      @TIME@\n", "      @ALONE@\n      @TIME@\n", "@ALONE@", "behind @ALONE@ begins, with a hyphen, what holds only for a program without other files"),
    ("{beyond: 72", "{beyond: 72, has: X", "{beyond", "languages.site4.wrong.1: needs exactly one of: beyond, has, begins, first_line"),
    ("LINE @LINE@", "LINE", "{in: SAID", "languages.site4.refused.1.line: must hold @LINE@ once, where the number of the program's line stands"),
    ('"ST4???[ES]"', '"ST4???[ES"', "{in: SAID", "is no form of text: each [ needs its ], each { its }"),
    ('"ST4???[ES]"', '"{ST4*S,ST4*E}"', "{in: SAID", "is no form of text: each [ needs its ], each { its } with no * between them"),
    ("    wrong:", '    comment: {"*": lines}\n    wrong:', "comment", "must be the column in which such a comment begins, or any, and for /* also lines"),
    ("in: SAID", "in: LISTING", "{in: LISTING", "languages.site4.refused.1.in: must be the last part of a data set @WORK@.@ID@.NAME that the steps write"),
    (_GO, _GO + "      //LOG DD DISP=SHR,DSN=@WORK@.@ID@.SAID\n", "//SYSPRINT", "would take the place of the messages that refused looks for in SAID: write DISP=MOD"),
    (_GO, _GO + "      //ASKED DD *\n      @ARGUMENT@\n", "@ARGUMENT@", "@ARGUMENT@ cannot begin a line, because one that looks like JCL would end the data."),
    ("    refused:", "    run_time: LOG\n    refused:", "run_time", "must be the last part of a data set @WORK@.@ID@.NAME that is written behind @GO@"),
    ("    refused:", "    listing: SAID\n    refused:", "listing", "must be the last part of a data set @WORK@.@ID@.NAME that is written before @GO@"),
    (LANGUAGE[LANGUAGE.index("    faulty:"):], "", "title", "languages.site4 faulty and refused belong together"),
    ("      COPIES\n", f"      COPIES{'X' * 70}\n", "COPIESX", "copies: a rule of your own in wrong refuses this line: what stands behind column 72 is not read."),
])
def test_a_mistake_in_the_description_of_a_language_is_told_with_its_line_and_what_to_do(tmp_path, old, new, at, says):
    _refused_at(tmp_path, _OWN, "zosmf:", old, new, at, says)


@pytest.mark.parametrize(("old", "new", "at", "says"), [
    ("SYSTEM=SYST,FAILURE=CANCEL", "SYSTEM=SYST", "//*MAIN", "jobs.job_card: job statement, line 3: "),
    ("max_sessions: 2", "max_sessions: 1", "enabled: true", "needs ftp.max_sessions of 2 or more, or none"),
    ("key_secret: zos-programs-key", "key_secret: zos-user-prod", "", "is the Secret of connectors.prod.user_secret"),
], ids=["may-run-twice", "one-session", "a-users-secret"])
def test_programs_are_refused_where_they_could_run_twice_or_keep_all_others_out(tmp_path, old, new, at, says):
    if at:
        _refused_at(tmp_path, PROGRAMS, "jobs:", old, new, at, says)
    text = PROGRAMS.replace(old, new, 1)
    with pytest.raises(ValueError, match=re.escape(says)):
        _selected(tmp_path, text)
    # Off, none of it matters yet but the names of the Secrets.
    if at:
        _selected(tmp_path, text.replace("        enabled: true", "        enabled: false"))


@pytest.mark.parametrize(("text", "says"), [
    (GOALS.replace("  secret: rosetta-goals", "  token: rosetta-goals"), "a field that goals does not take"),
    (GOALS.partition("  secret: rosetta-goals")[0], "goals must set secret"),
    (GOALS.replace("secret: rosetta-goals", "secret: zos-programs-key"), "goals.secret is the Secret of connectors.test.jobs.programs.key_secret"),
    (GOALS.replace("        enabled: true", "        enabled: false"), "goals needs a connector whose jobs.programs is on"),
], ids=["a-field", "no-secret", "a-secret-with-two-uses", "nothing-to-test-on"])
def test_a_goals_block_that_could_not_work_is_refused(tmp_path, text, says):
    with pytest.raises(ValueError, match=rf"^systems\.yaml line \d+: {re.escape(says)}"):
        _selected(tmp_path, text)


# A second team on the test system: a copy of its entry, with a z/OS user, groups and paths of its own.
_TEST = GOALS[GOALS.index("  test:\n"):GOALS.index("\n# A worker that reaches")] + "\n"
_PAY = _TEST.replace("test:", "pay:").replace("-test", "-pay").replace("DEMO.", "PAY.")
TWO_TEAMS = GOALS.replace(_TEST, _TEST + _PAY)


def test_two_teams_may_each_have_an_entry_for_one_system_and_the_operator_is_told_who_is_asked(tmp_path):
    held = _selected(tmp_path, TWO_TEAMS)
    connectors = systems_file.connectors(held)
    assert [(one["id"], one["systems"]) for one in connectors] == [("prod", ["SYSA", "SYSB"]), ("test", ["SYST"]), ("pay", ["SYST"])]
    assert [one["jobs"]["programs"]["key_secret"] for one in connectors if "jobs" in one] == ["zos-programs-key"] * 2  # it may be shared
    notes = [line.strip() for line in systems_file.describe(held) if " NOTE: " in line]
    assert notes == [("NOTE: SYST is in the entries test, pay, each with a z/OS account of its own. A user in the groups of more than one of them is asked "
                      "which to use, and writes it as in SYST as test")]
    # On another system the same path can be right, which only the operator knows.
    noted = systems_file.describe(_selected(tmp_path, _pay_with(("PAY.", "DEMO."), *_NAME, _OWN_NAME, *_ADDRESS)))
    assert [line for line in noted if " NOTE: jobs of " in line] == [
        ("  NOTE: jobs of SYST, SYSU are all written under DEMO.WORK. If two of these systems share disks or a catalog, each "
         "lists, counts and deletes the jobs of the other: give each a prefix of its own")]


_NAME, _OWN_NAME = [("systems: [SYST]", "systems: [SYSU]")], ("sysname: SYST ", "sysname: SYSU ")
_ADDRESS = [("host: syst.", "host: sysu."), ("192.0.2.35", "192.0.2.36")]


def _pay_with(*changes: tuple[str, str]) -> str:
    pay = _PAY
    for old, new in changes:
        assert old in pay
        pay = pay.replace(old, new)
    return TWO_TEAMS.replace(_PAY, pay)


@pytest.mark.parametrize(("changes", "says"), [
    ([("PAY.WORK", "DEMO.WORK")], "pay.jobs.prefix and connectors.test.jobs.prefix"),
    ([("PAY.WORK", "DEMO.WORK.PAY")], "pay.jobs.prefix and connectors.test.jobs.prefix"),
    ([("PAY.RUNS", "DEMO.WORK.R")], "pay.jobs.programs.prefix and connectors.test.jobs.prefix"),
    ([("PAY.WORK", "DEMO.RUNS"), *_ADDRESS], "pay.jobs.prefix and connectors.test.jobs.programs.prefix"),
    ([("PAY.WORK", "DEMO.WORK"), *_NAME, _OWN_NAME], "pay.jobs.prefix and connectors.test.jobs.prefix"),
    ([("PAY.WORK", "DEMO.WORK"), *_NAME, *_ADDRESS], "pay.jobs.prefix and connectors.test.jobs.prefix"),
], ids=["one-path", "inside", "of-programs", "by-its-name", "by-its-address", "by-its-own-name"])
def test_two_accounts_that_write_under_one_path_of_a_system_are_refused(tmp_path, changes, says):
    with pytest.raises(ValueError) as refused:
        _selected(tmp_path, _pay_with(*changes))
    line = TWO_TEAMS[:TWO_TEAMS.index("  pay:")].count("\n") + 1
    assert str(refused.value).startswith(f"systems.yaml line {line}: connectors.{says} are the same path, or one lies inside the other, and both ")
    # An entry that does not run touches nothing.
    _selected(tmp_path, _pay_with(*changes, ("    # enabled: false", "    enabled: false")))


def test_the_path_of_a_later_entry_may_not_hold_that_of_an_earlier_one(tmp_path):
    with pytest.raises(ValueError, match="connectors.pay.jobs.prefix and connectors.test.jobs.prefix are the same path, or one lies inside"):
        _selected(tmp_path, _pay_with().replace("DEMO.WORK", "PAY.WORK.T"))


def test_programs_whose_results_are_on_the_spool_need_the_return_codes_in_the_log(tmp_path):
    text = PROGRAMS.replace("results: data_sets ", "results: spool ")
    _selected(tmp_path, text)
    _refused_at(tmp_path, text, "jobs:", "MSGLEVEL=(1,1)", "MSGLEVEL=(1,0)", "// MSGLEVEL", "jobs.job_card: job statement, line 2: ")


# --- the objects ------------------------------------------------------------------------------


def _values(tmp_path: Path, text: str = EXAMPLE, **over: str) -> dict[str, Any]:
    text = text.replace("ca_file: /work/settings/zos-ca.pem", f"ca_file: {REPO}/scripts/ci/chart-options/ca.pem")
    env = {key: value for key, value in _base_zos_env(tmp_path).items() if key not in systems_file.REPLACED}
    env |= {"ZOS_SYSTEMS_FILE": "systems.yaml", "OPENWEBUI_OIDC_ADMIN_ROLES": "docs-admins", **over} | _selected(tmp_path, text)
    out = tmp_path / "values.yaml"
    done = _run_mapper(env, out)
    assert done.returncode == 0, done.stderr
    return yaml.safe_load(out.read_text(encoding="utf-8"))


def _objects(values: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    done = _helm_render(values)
    assert done.returncode == 0, done.stderr
    return parsed(done.stdout)


def _env(workload: dict[str, Any]) -> dict[str, Any]:
    return {one["name"]: one.get("value", one.get("valueFrom")) for one in workload["spec"]["template"]["spec"]["containers"][0]["env"]}


def test_each_connector_holds_one_password_and_reaches_one_host(tmp_path):
    found = _objects(_values(tmp_path, EXAMPLE.replace("host_ip: 192.0.2.35\n", "host_ip: 192.0.2.35\n      port: 2121\n")))
    bridges = {name: one for (kind, name), one in found.items() if kind == "Deployment" and name.startswith("rag-mcp-ftp")}
    assert set(bridges) == {"rag-mcp-ftp-prod", "rag-mcp-ftp-test"}
    for name, systems, host, port in (("prod", "SYSA,SYSB", "192.0.2.34/32", "21"), ("test", "SYST", "192.0.2.35/32", "2121")):
        bridge = bridges[f"rag-mcp-ftp-{name}"]
        assert bridge["spec"]["replicas"] == 1 and bridge["spec"]["strategy"] == {"type": "Recreate"}
        env = _env(bridge)
        assert env["MCP_SYSTEMS"] == systems and env["MCP_SECURITY_PRODUCT_DECIDES"] == "datasets,jobs"
        assert env["MCP_FTP_PORT"] == port, "what an entry says goes before the default"
        assert not env.get("MCP_DATASET_ALLOWLIST") and not env.get("MCP_JES_JOBNAME_PREFIXES")
        # Every Secret the pod names is its own.
        named = {one["secretKeyRef"]["name"] for one in env.values() if isinstance(one, dict) and "secretKeyRef" in one}
        assert named == {f"zos-user-{name}", f"zos-token-{name}"} and env["MCP_FTP_SECRET_NAME"] == f"zos-user-{name}"
        # Its label is on its pod, its Service and its rule, and on no other connector's.
        labels = bridge["spec"]["template"]["metadata"]["labels"]
        assert labels["app"] == "rag-mcp-ftp" and labels["zos-connector"] == name  # refuse_stopped_logons finds it so
        own = found["Service", f"rag-mcp-ftp-{name}"]["spec"]["selector"]
        rule = found["NetworkPolicy", f"rag-mcp-ftp-{name}"]["spec"]
        assert own.items() <= labels.items() and rule["podSelector"]["matchLabels"] == own and len(own) == 2
        blocks = [to["ipBlock"]["cidr"] for egress in rule["egress"] for to in egress.get("to", ()) if "ipBlock" in to]
        assert blocks == [host], "the rule admits one host"
    webui = found["Deployment", "rag-openwebui"]["spec"]["template"]["spec"]["containers"]
    assert {"name": "RAG_ZOS_SYSTEMS", "value": "true"} in [entry for one in webui for entry in one.get("env", ())]
    agent = _env(found["Deployment", "rag-agent"])
    assert "ZOWE_MCP_BASE_URL" not in agent and "ZOWE_MCP_AUTH_TOKEN" not in agent
    systems = zos_systems.load(agent["ZOS_SYSTEMS"].replace("$$", "$"))
    assert systems.default == "SYSA" and tuple(systems.permitted(["zos-test"])) == ("SYST",)
    for one in systems.connectors:
        assert ("Service", one.url.removeprefix("http://").removesuffix(":8081")) in found
        assert agent[one.token_variable]["secretKeyRef"]["name"] == f"zos-token-{one.id}"
    # No name of a z/OS user's Secret reaches the agent.
    assert "zos-user-" not in json.dumps(found["Deployment", "rag-agent"])


def test_a_connector_left_out_leaves_the_others_as_they_were(tmp_path):
    both, one = _objects(_values(tmp_path)), _objects(_values(tmp_path, EXAMPLE.replace("    # enabled: false ", "    enabled: false ")))
    prod = {key: value for key, value in both.items() if "mcp-ftp-prod" in key[1]}
    assert prod and all(one[key] == value for key, value in prod.items())
    assert not any("mcp-ftp-test" in name for _, name in one)
    assert "SYST" not in _env(one["Deployment", "rag-agent"])["ZOS_SYSTEMS"].replace("shared with SYST", "")


def test_the_output_of_programs_is_opened_for_one_connector_and_the_deploy_names_who_reads_it(tmp_path):
    text = EXAMPLE.replace("    # spool_dds: ", "    spool_dds: ")
    without, found = _objects(_values(tmp_path)), _objects(_values(tmp_path, text))
    assert {key for key in found if found[key] != without.get(key)} == {("Deployment", "rag-mcp-ftp-test"), ("Deployment", "rag-agent")}
    assert _env(found["Deployment", "rag-mcp-ftp-test"])["MCP_SPOOL_DDS"] == "CEEDUMP,SYSUDUMP,SYSOUT"
    systems = zos_systems.load(_env(found["Deployment", "rag-agent"])["ZOS_SYSTEMS"].replace("$$", "$"))
    assert [one.spool_dds for one in systems.connectors] == [(), ("CEEDUMP", "SYSUDUMP", "SYSOUT")]
    assert ("    output of programs, which can hold customer data: everybody in the groups zos-test,docs-admins can read CEEDUMP,SYSUDUMP,"
            "SYSOUT of each job that the z/OS user may read, once ZOS_READ_ENABLED_TOOLS names jes_spool_read") in systems_file.describe(
                _selected(tmp_path, text))


@pytest.mark.parametrize(("field", "variable", "kind", "what"), [
    ("program_reader", "MCP_PROGRAM_READER", "programs", "load modules"),
    ("java_reader", "MCP_JAVA_READER", "Java classes", "Java classes and jars in z/OS UNIX")])
def test_programs_are_opened_for_one_connector_and_the_deploy_names_who_reads_them(tmp_path, field, variable, kind, what):
    text = EXAMPLE.replace(f"    # {field}: ", f"    {field}: ")
    without, found = _objects(_values(tmp_path)), _objects(_values(tmp_path, text))
    assert {key for key in found if found[key] != without.get(key)} == {("Deployment", "rag-mcp-ftp-test"), ("Deployment", "rag-agent")}
    assert _env(found["Deployment", "rag-mcp-ftp-test"])[variable] == "true"
    systems = zos_systems.load(_env(found["Deployment", "rag-agent"])["ZOS_SYSTEMS"].replace("$$", "$"))
    assert [getattr(one, field) for one in systems.connectors] == [False, True]
    line = (f"    {kind}: everybody in the groups zos-test,docs-admins can read as text, with the constants in them, the {what} that the "
            "z/OS user may read")
    later = f"{line}, once tool research is on with at least one tool in TOOL_RESEARCH_TOOLS"
    for on, tools, expected in (("", "", later), ("true", " , ", later), ("", "dataset_read", later), ("true", "dataset_read", line)):
        given = _selected(tmp_path, text) | {"TOOL_RESEARCH_ENABLED": on, "TOOL_RESEARCH_TOOLS": tools}
        assert expected in systems_file.describe(given)


def test_the_connectors_share_one_decompiler_and_only_one_that_reads_programs_reaches_it(tmp_path):
    text = EXAMPLE.replace("    # program_reader: ", "    program_reader: ")
    on = {"DECOMPILER_ENABLED": "true", "DECOMPILER_SECRET": "decompiler"}
    without, found = _objects(_values(tmp_path, text)), _objects(_values(tmp_path, text, **on))
    assert set(found) - set(without) == {(kind, "rag-decompiler") for kind in ("Deployment", "Service", "NetworkPolicy")}
    assert {key for key in without if found[key] != without[key]} == {
        ("Deployment", "rag-mcp-ftp-test"), ("NetworkPolicy", "rag-mcp-ftp-test"), ("Deployment", "rag-agent")}
    given = _env(found["Deployment", "rag-mcp-ftp-test"])
    assert (given["MCP_DECOMPILER_URL"], given["MCP_DECOMPILER_TOKEN"]) == (
        "http://rag-decompiler:8080", {"secretKeyRef": {"name": "decompiler", "key": "decompiler-token"}})
    assert _env(found["Deployment", "rag-agent"])["ZOWE_MCP_PROGRAM_C"] == "true"
    rule = {"to": [{"podSelector": {"matchLabels": {"app": "rag-decompiler"}}}], "ports": [{"protocol": "TCP", "port": 8080}]}
    ways = [found["NetworkPolicy", "rag-mcp-ftp-test"]["spec"]["egress"], without["NetworkPolicy", "rag-mcp-ftp-test"]["spec"]["egress"]]
    assert ways[0] == [*ways[1], rule]
    with pytest.raises(AssertionError, match="needs program_reader: true in an enabled entry"):
        _values(tmp_path, **on)


def test_the_call_map_is_opened_for_one_connector(tmp_path):
    text = EXAMPLE.replace("    # program_reader: ", "    program_reader: ").replace("    # program_map: ", "    program_map: ")
    found = _objects(_values(tmp_path, text))
    assert _env(found["Deployment", "rag-mcp-ftp-test"])["MCP_PROGRAM_MAP"] == "true"
    assert zos_systems.load(_env(found["Deployment", "rag-agent"])["ZOS_SYSTEMS"].replace("$$", "$")).maps_read == ("SYST",)


def test_only_a_system_with_a_jobs_block_gets_jobs_and_everything_else_stays_as_it_was(tmp_path):
    without, off = _objects(_values(tmp_path)), _objects(_values(tmp_path, JOBS.replace("enabled: true", "enabled: false")))
    assert without == off
    jobs = JOBS.replace("prefix: DEMO.WORK", "prefix: DEMO.$WORK")
    values = _values(tmp_path, jobs)
    found = _objects(values)
    changed = {key: _env(found[key]) for key in without if found[key] != without[key]}
    assert set(found) == set(without) and set(changed) == {
        ("Deployment", "rag-mcp-ftp-test"), ("Deployment", "rag-agent"), ("Deployment", "rag-openwebui")}
    held = changed["Deployment", "rag-mcp-ftp-test"].pop("MCP_JOBS")
    assert changed["Deployment", "rag-mcp-ftp-test"] == _env(without["Deployment", "rag-mcp-ftp-test"])
    settings = json.loads(held.replace("$$", "$"))
    assert "groups" not in settings and settings.pop("job_card").startswith("//@JOB@ JOB (ACCT),'@ID@',CLASS=T")
    assert (settings["system"], settings["prefix"], settings["max_kept"]) == ("SYST", "DEMO.$WORK", 20)
    systems = zos_systems.load(changed["Deployment", "rag-agent"]["ZOS_SYSTEMS"].replace("$$", "$"))
    # Reading is no permission for jobs, and jobs none for reading.
    assert not systems.job_systems(["zos-test", "docs-admins"]) and tuple(systems.job_systems(["zos-test-jobs"])) == ("SYST",)
    assert not systems.permitted(["zos-test-jobs"])
    webui = json.dumps(found["Deployment", "rag-openwebui"])
    assert json.dumps({"name": "RAG_ZOS_JOBS", "value": "true"}) in webui and "RAG_ZOS_JOBS" not in json.dumps(without["Deployment", "rag-openwebui"])
    shown = "\n".join(systems_file.describe(_selected(tmp_path, jobs)))
    assert "    jobs on SYST: ON for groups zos-test-jobs, who see each other's jobs; written under DEMO.$WORK, job names DEMO*" in shown
    assert "NOTE" not in shown and "jobs on SYSA" not in shown and "jobs on" not in "\n".join(systems_file.describe(_selected(tmp_path)))
    values["zosRead"]["connectors"][1]["jobs"]["system"] = "SYSA"
    done = _helm_render(values)
    assert done.returncode != 0 and "jobs.system must be one of the systems of its entry" in done.stderr


_GATEWAY = {"LLM_BASE_URL": "https://models.example.invalid:4000/v1", "LLM_MODEL_REASONING": "writer", "GATEWAY_API_KEY_SECRET": "model-keys",
            "GATEWAY_CA_CONFIGMAP": "gateway-ca", "LLM_EXTRA_BODY": '{"top_k":5}', "LLM_EFFORT_TRANSPORT": "chat_template",
            "LLM_REASONING_EFFORTS": "medium,high", "LLM_REASONING_EFFORT_COMPLEX": "high",
            "LLM_THINKING_RESERVE_TOKENS_COMPLEX": "9000", "LLM_MAX_MODEL_LEN": "60000"}


def test_a_system_with_programs_gets_a_store_a_key_and_one_way_to_the_model_in_its_one_pod(tmp_path):
    off = PROGRAMS.replace("        enabled: true", "        enabled: false")
    without = _objects(_values(tmp_path, off, **_GATEWAY))
    assert without == _objects(_values(tmp_path, off.partition("      programs: ")[0], **_GATEWAY))
    values = _values(tmp_path, PROGRAMS, **_GATEWAY)
    found, name = _objects(values), "rag-mcp-ftp-test"
    assert set(found) - set(without) == {("PersistentVolumeClaim", name)} and {key for key in without if found[key] != without[key]} == {
        ("Deployment", name), ("NetworkPolicy", name), ("Deployment", "rag-agent")}
    # One process has the password of the z/OS user, and it alone has the key of the programs, not the agent's.
    for secret in ("zos-user-test", "zos-programs-key"):
        assert [key for key, one in found.items() if secret in json.dumps(one)] == [("Deployment", name)]
    pod = found["Deployment", name]
    assert "model-keys" not in json.dumps(pod) and "model-keys" in json.dumps(found["Deployment", "rag-agent"])
    assert pod["spec"]["replicas"] == 1 and pod["spec"]["strategy"] == {"type": "Recreate"}
    assert len(pod["spec"]["template"]["spec"]["containers"]) == 1
    env, before = _env(pod), _env(without["Deployment", name])
    held = json.loads(env["MCP_JOBS"].replace("$$", "$"))
    assert held.pop("programs") == {
        "path": "/data/programs.sqlite3", "languages": ["rexx"], "described": {"rexx": systems_file.ours("rexx")}, "own": [],
        "sysname": "SYST", "prefix": "DEMO.RUNS", "tasks_a_day": 10, "keep_days": 30}
    assert held == json.loads(before["MCP_JOBS"].replace("$$", "$"))
    # The store is on a claim that no deploy deletes, and the one new way out is the gateway's address.
    mounts = {one["mountPath"]: one["name"] for one in pod["spec"]["template"]["spec"]["containers"][0]["volumeMounts"]}
    volumes = {one["name"]: one for one in pod["spec"]["template"]["spec"]["volumes"]}
    assert volumes[mounts["/data"]]["persistentVolumeClaim"] == {"claimName": name}
    assert volumes[mounts["/etc/gateway-ca"]]["configMap"]["name"] == "gateway-ca"
    claim = found["PersistentVolumeClaim", name]
    assert claim["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep" and claim["spec"]["accessModes"] == ["ReadWriteOnce"]
    check_app_ownership.check(claim, claim["metadata"]["namespace"])  # else the next deploy is refused
    ways, new = without["NetworkPolicy", name]["spec"]["egress"], found["NetworkPolicy", name]["spec"]["egress"]
    assert new == [*ways, {"to": [{"ipBlock": {"cidr": "192.0.2.40/32"}}], "ports": [{"protocol": "TCP", "port": 4000}]}]
    two = _objects(_values(tmp_path, PROGRAMS.replace("gateway_ip: 192.0.2.40", "gateway_ip: [192.0.2.40, 192.0.2.41]"), **_GATEWAY))
    assert [one["ipBlock"]["cidr"] for one in two["NetworkPolicy", name]["spec"]["egress"][-1]["to"]] == ["192.0.2.40/32", "192.0.2.41/32"]
    # The model is called as the agent calls it, but for the key.
    values["tunables"]["agent"]["LLM_TEMPERATURE"] = 0.7  # as a models file sets it
    warm, asked = _objects(values), []
    for one in (_env(warm["Deployment", name]), _env(warm["Deployment", "rag-agent"])):
        given = {key.lower(): value for key, value in one.items() if isinstance(value, str) and key.lower() in Settings.model_fields}
        model = GatewayModel(Settings(_env_file=None, **given | {"llm_api_key": "k"}))
        asked.append((model.url, model.body(Prompt("s", "u"))))
    assert asked[0] == asked[1] and (asked[0][1]["top_k"], asked[0][1]["temperature"]) == (5, 0.7)
    assert env["SSL_CERT_FILE"] == "/etc/gateway-ca/ca-bundle.crt"
    systems = zos_systems.load(_env(found["Deployment", "rag-agent"])["ZOS_SYSTEMS"].replace("$$", "$"))
    assert systems.programs == {"SYST": ("rexx",)} and "programs" not in _env(without["Deployment", "rag-agent"])["ZOS_SYSTEMS"]
    assert ("    programs that a model writes: ON in rexx for the same groups, who see, stop and delete each other's; at most 10 a day for each user, kept 30 days; "
            "run on SYST under DEMO.RUNS; model key from Secret zos-programs-key") in systems_file.describe(_selected(tmp_path, PROGRAMS))
    # In a dry run no program goes on.
    dry = _objects(_values(tmp_path, PROGRAMS, **_GATEWAY, ZOS_READ_DRY_RUN="true"))
    assert "zos-programs-key" not in json.dumps(list(dry.values())) and ("PersistentVolumeClaim", name) not in dry


def test_the_worker_of_the_goals_reads_as_the_agent_does_and_takes_orders_from_it_alone(tmp_path, monkeypatch):
    over = {**_GATEWAY, "TOOL_RESEARCH_ENABLED": "true", "TOOL_RESEARCH_TOOLS": "dataset_read,member_list", "TOOL_RESEARCH_PIPE_SECRET": "tools-pipe",
            "ZOS_READ_ENABLED_TOOLS": "dataset_read,member_list", "SITE_TOOLS_ENABLED": "true", "SITE_TOOL_GROUPS": "ops", "SITE_TOOL_AUTHOR_GROUPS": "ops"}
    without, found = (_objects(_values(tmp_path, text, **over)) for text in (TWO_TEAMS.partition("\ngoals:")[0], TWO_TEAMS))
    new = {("PersistentVolumeClaim", "rag-goals-data"), ("Deployment", "rag-goals"), ("Service", "rag-goals"), ("NetworkPolicy", "rag-goals")}
    bridges = {("NetworkPolicy", f"rag-mcp-ftp-{name}") for name in ("prod", "test", "pay")}
    assert set(found) - set(without) == new and {key for key in without if found[key] != without[key]} == {
        ("Deployment", "rag-agent"), ("Deployment", "rag-openwebui"), ("ConfigMap", "rag-openwebui-pipe"), *bridges}
    switch = json.dumps({"name": "RAG_GOALS", "value": "true"})  # so the docs Pipe passes /context on for a task
    assert [switch in json.dumps(one["Deployment", "rag-openwebui"]) for one in (without, found)] == [False, True]
    # Who may reach it, and that it may reach the connectors beside the agent.
    agent, worker = ({"podSelector": {"matchLabels": {"app": name}}} for name in ("rag-agent", "rag-goals"))
    assert found["NetworkPolicy", "rag-goals"]["spec"]["ingress"] == [{"from": [agent], "ports": [{"protocol": "TCP", "port": 8080}]}]
    assert [found[key]["spec"]["ingress"][0]["from"] for key in sorted(bridges)] == [[agent, worker]] * 3
    # Of the secrets it has the bearers of the sources and its own; of the docs Pipe's, the agent's key and the z/OS users none.
    pod, env = found["Deployment", "rag-goals"], _env(found["Deployment", "rag-goals"])
    assert {name: one["secretKeyRef"]["name"] for name, one in env.items() if isinstance(one, dict)} == {
        "ZOWE_MCP_AUTH_TOKEN_PROD": "zos-token-prod", "ZOWE_MCP_AUTH_TOKEN_TEST": "zos-token-test", "ZOWE_MCP_AUTH_TOKEN_PAY": "zos-token-pay",
        "GOALS_TOKEN": "rosetta-goals", "LLM_API_KEY": "rosetta-goals"}
    asked = _env(found["Deployment", "rag-agent"])
    assert asked["GOALS_TOKEN"] == env["GOALS_TOKEN"] and asked["GOALS_URL"] == "http://rag-goals:8080" and "GOALS_URL" not in env
    for_answers = {"SITE_TOOLS_URL", "SITE_TOOL_GROUPS", "SITE_TOOL_AUTHOR_GROUPS"}
    assert for_answers <= set(asked) and not for_answers & set(env)
    assert pod["spec"]["replicas"] == 1 and pod["spec"]["strategy"] == {"type": "Recreate"}
    assert pod["spec"]["template"]["spec"]["volumes"][1]["persistentVolumeClaim"] == {"claimName": "rag-goals-data"}
    assert found["PersistentVolumeClaim", "rag-goals-data"]["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"
    for key in new:
        check_app_ownership.check(found[key], found[key]["metadata"]["namespace"])  # else the next deploy is refused
    # The process starts with this environment, and offers what the agent's live tools offer.
    given = {name.lower(): value.replace("$$", "$") for name, value in env.items() if isinstance(value, str) and name.lower() in Settings.model_fields}
    settings = Settings(_env_file=None, **given, llm_api_key="k", goals_token="t" * 32, goals_store_path=str(tmp_path / "goals.db"))
    for name in ("PROD", "TEST", "PAY"):
        monkeypatch.setenv(f"ZOWE_MCP_AUTH_TOKEN_{name}", name * 9)
    apps = service.create_app(lambda: service.working(settings), settings.goals_token)
    with TestClient(apps) as client:
        assert client.get("/healthz").json() == {"status": "ok", "live_tools": {"tools": 0, "listed": 2, "late": ["zos"]}}  # no connector runs here
        assert apps.state.worker.sources.settings.tool_research_tool_names() == ("dataset_read", "member_list")
        # Of two teams on one system each has its programs run by its own connector, which knows the system by the name alone.
        systems = zos_systems.load(asked["ZOS_SYSTEMS"].replace("$$", "$"))
        for team in ("test", "pay"):
            [(shown, name)] = systems.job_systems([f"zos-{team}-jobs"]).items()
            place = apps.state.worker._place_of(name)
            assert (shown, place.system, place._url) == ("SYST", "SYST", f"http://rag-mcp-ftp-{team}:8081")
            assert place._headers == {"Authorization": f"Bearer {team.upper() * 9}"}
    assert ("  goals: ON: the worker rag-goals reads with the rights of the user who gave a goal, writes programs and tests them on every system above with "
            "programs, for the same groups; token and model key from Secret rosetta-goals") in systems_file.describe(
        _selected(tmp_path, GOALS) | {"ZOS_READ_ENABLED": "true"})
    assert not new & set(_objects(_values(tmp_path, GOALS, **over, ZOS_READ_DRY_RUN="yes")))


MODELS = """models:
  large:
    label: Large
    model: big
    window: 1000000
  small:
    label: Small
    model: flash
    window: 300000
    reasoning: {reserve: {complex: 9000}}
    task_window: 280000
  spare:
    label: Spare
    model: old
    window: 262144
    enabled: false
levels:
  low: {model: small}
"""


def test_a_goals_block_may_keep_reads_and_name_a_served_model_whose_window_then_counts(tmp_path, monkeypatch):
    """Without the new fields the pod is as it was, with the first model. What does not fit is refused before the deploy with the highest value that does,
    and by the worker itself."""
    def env_of(models=MODELS):
        env = {key: value for key, value in _GATEWAY.items() if not key.startswith("LLM_") or key == "LLM_BASE_URL"}
        (tmp_path / "models.yaml").write_text(models, encoding="utf-8")
        lines = models_file.assignments(str(tmp_path / "airgap.env"), "models.yaml", env, ())
        return env | dict(word.partition("=")[::2] for one in lines.splitlines() for word in shlex.split(one) if "=" in word)

    more = f"{GOALS.partition(chr(10) + '  secret: rosetta-goals')[0]}\n  secret: rosetta-goals\n  keep_reads: true\n  model: small\n"
    plain, found = (_env(_objects(_values(tmp_path, text, **env_of()))["Deployment", "rag-goals"]) for text in (GOALS, more))
    assert {name: value for name, value in found.items() if name not in plain} == {"GOALS_KEEP_READS": "true", "GOALS_MODEL": "small"} and plain.items() <= found.items()
    said = "\n".join(systems_file.describe(_selected(tmp_path, more) | {"ZOS_READ_ENABLED": "true"}))
    assert "Secret rosetta-goals; keeps what it reads of a file with the task; the model is small" in said
    for named in ("spare", "nobody"):
        with pytest.raises(AssertionError, match="goals.model must be the id of an enabled model of LLM_MODELS_FILE: large, small"):
            _values(tmp_path, more.replace("model: small", f"model: {named}"), **env_of())
    with pytest.raises(AssertionError, match="goals.model must be .*: no such file is set"):
        _values(tmp_path, more, **_GATEWAY)
    model_config.require_every_model_starts(_base_zos_env(tmp_path) | env_of())
    with pytest.raises(ValueError, match="models.small: LLM_GOAL_WINDOW_TOKENS must be at most 300000, which is LLM_MAX_MODEL_LEN"):
        model_config.require_every_model_starts(_base_zos_env(tmp_path) | env_of(MODELS.replace("task_window: 280000", "task_window: 300001")))
    most = 280_000 - 41_000 - 31_456 - 17_000 - 1_000
    with pytest.raises(ValueError, match=f"models.small: LLM_GOAL_COMPACT_AT_TOKENS must be at most {most}"):
        model_config.require_every_model_starts(_base_zos_env(tmp_path) | env_of(MODELS.replace("task_window: 280000", f"task_window: 280000\n    task_compact_at: {most + 1}")))

    def settings(env, **over):
        held = {name.lower(): value.replace("$$", "$") for name, value in env.items() if isinstance(value, str) and name.lower() in Settings.model_fields}
        return Settings(_env_file=None, **{**held, "llm_api_key": "k", "goals_store_path": str(tmp_path / "goals.db"), **over})
    with pytest.raises(ValueError, match="LLM_GOAL_WINDOW_TOKENS must be 0 or from 65536 to 262144, which is LLM_MAX_MODEL_LEN"):
        Settings(_env_file=None, llm_goal_window_tokens=262_145)
    with pytest.raises(RuntimeError, match=f"LLM_GOAL_COMPACT_AT_TOKENS must be 0 or from 32768 to {most}"):
        service.limits_for(service.its_model(settings(found)).model_copy(update={"llm_goal_compact_at_tokens": most + 1}))
    with pytest.raises(RuntimeError, match="names none of the served models"):
        service.its_model(settings(found, goals_model="spare"))
    for name in ("PROD", "TEST"):
        monkeypatch.setenv(f"ZOWE_MCP_AUTH_TOKEN_{name}", name * 9)

    async def works(env):
        async with service.working(settings(env)) as worker:
            return worker.limits, worker.model._name, worker.model._answer
    (now, first, _), (limits, second, answer) = (asyncio.run(works(env)) for env in (plain, found))
    assert (now.window, first, now.compact_at) == (262_144, "big", 0) and (limits.window, second, answer) == (280_000, "flash", 41_000)
    own = _env(_objects(_values(tmp_path, GOALS, **env_of(MODELS.replace("window: 1000000", "window: 1000000\n    task_window: 400000"))))["Deployment", "rag-goals"])
    assert asyncio.run(works(own))[0].window == 400_000, "and the first model has its own as well"
    assert limits.conversation == limits.fits == most and limits.one_result == now.one_result == 39_321


@pytest.mark.parametrize(("window", "thinking"), [(65_536, 8_192), (262_144, 8_192), (400_000, 0), (1_000_000, 65_536)])
def test_the_bastion_and_the_worker_agree_on_the_highest_trigger(window, thinking):
    limits = Limits(window=window, thinking=thinking)
    assert model_config.task_compact_most(window, thinking) == limits.fits
    settings = Settings(_env_file=None, llm_base_url="http://model/v1", llm_api_key="k", llm_model_reasoning="m", llm_max_model_len=1_048_576,
                        llm_goal_window_tokens=window, llm_thinking_reserve_tokens_complex=thinking)
    assert service.GoalModel(settings, None)._answer == limits.answer, "in a smaller window the answers are shorter too"


def test_a_language_of_the_site_reaches_the_pod_and_of_one_of_ours_the_file_says_what_differs(tmp_path):
    text = _OWN.replace("languages: [rexx]", "languages: [clist, hlasm, rexx, site4]") + "  rexx: {title: Rexx}\n"
    found = _objects(_values(tmp_path, text, **_GATEWAY))
    held = json.loads(_env(found["Deployment", "rag-mcp-ftp-test"])["MCP_JOBS"].replace("$$", "$"))["programs"]
    assert held["described"] == {"clist": systems_file.ours("clist"), "rexx": {**systems_file.ours("rexx"), "title": "Rexx"},
                                 "site4": yaml.safe_load(LANGUAGE)["languages"]["site4"]} and held["own"] == ["rexx", "site4"]
    systems = zos_systems.load(_env(found["Deployment", "rag-agent"])["ZOS_SYSTEMS"].replace("$$", "$"))
    assert systems.programs == {"SYST": ("clist", "hlasm", "rexx", "site4")}
    assert ("    NOTE: this file describes rexx, site4. No program is written in them before the self-test has passed with these descriptions"
            ) in systems_file.describe(_selected(tmp_path, text))


def test_the_paths_that_java_needs_reach_the_service_and_are_shown_to_the_operator(tmp_path):
    paths = {"java_sdk": "/usr/lpp/java/J8.0_64", "java_directory": "/u/" + "x" * 57}
    names = ["rexx", "clist", "cobol", "hlasm", "java", "c"]
    text = PROGRAMS.replace("languages: [rexx] ", f"languages: [{', '.join(names)}] ").replace("tasks_a_day: 10", "\n        ".join(f"{name}: {path}" for name, path in paths.items()))
    held = json.loads(_env(_objects(_values(tmp_path, text, **_GATEWAY))["Deployment", "rag-mcp-ftp-test"])["MCP_JOBS"].replace("$$", "$"))["programs"]
    assert held["languages"] == names and held.items() >= paths.items()
    assert held["described"]["cobol"] == systems_file.ours("cobol")  # with the signs of its comments, such as *, as keys
    told = f"zos-programs-key; java_sdk /usr/lpp/java/J8.0_64; java_directory {paths['java_directory']}"
    assert told in "\n".join(systems_file.describe(_selected(tmp_path, text)))


def test_an_operator_whose_programs_could_come_to_any_system_is_told(tmp_path):
    another = "NOTE: SYSTEM= in job_card says {}, and these jobs are for {}. If that is not the same system, they run on the wrong one"
    for text, told in ((PROGRAMS, []), (PROGRAMS.replace("SYSTEM=SYST,", ""), ["NOTE: job_card names no system. If another one than SYST can"]),
                       (JOBS, []), (JOBS.replace("SYSTEM=SYST,", ""), []),
                       # A block copied from the next system, and a name for the users that is not the system's own.
                       (JOBS.replace("SYSTEM=SYST,", "SYSTEM=SYSA,"), [another.format("SYSA", "SYST")]),
                       (PROGRAMS.replace("sysname: SYST ", "sysname: TST1 "), [another.format("SYST", "TST1")]),
                       (PROGRAMS.replace("sysname: SYST ", "sysname: TST1 ").replace("SYSTEM=SYST,", "SYSTEM=(TST1,TST2),"), [])):
        notes = [line.strip() for line in systems_file.describe(_selected(tmp_path, text)) if " job_card " in line]
        assert len(notes) == len(told) and all(note.startswith(start) for note, start in zip(notes, told, strict=True))


@pytest.mark.parametrize(("text", "over", "says"), [
    (PROGRAMS.replace("        gateway_ip: ", "        # "), {}, "test: jobs.programs must set gateway_ip, each IPv4 address behind the host name in LLM_BASE_URL"),
    (PROGRAMS, {"LLM_BASE_URL": "http://192.0.2.41:4000/v1"}, "test: jobs.programs.gateway_ip lacks the address in LLM_BASE_URL"),
    (PROGRAMS, {"GATEWAY_API_KEY_SECRET": "zos-programs-key"}, "test: jobs.programs.key_secret is the Secret of GATEWAY_API_KEY_SECRET: it must have its own"),
    (PROGRAMS, {"LLM_BASE_URL": "", "LLM_MODEL_REASONING": ""}, "test: jobs.programs needs LLM_BASE_URL"),
    (EXAMPLE, {"GATEWAY_API_KEY_SECRET": "zos-user-prod"}, "prod: user_secret is the Secret of GATEWAY_API_KEY_SECRET: it must have its own"),
    (EXAMPLE, {"GATEWAY_API_KEY_SECRET": "zos-token-test"}, "test: token_secret is the Secret of GATEWAY_API_KEY_SECRET: it must have its own"),
], ids=["no-address", "another-address", "the-agents-key", "no-model", "a-users-secret", "a-tokens-secret"])
def test_an_entry_that_would_not_reach_its_model_or_shares_a_secret_with_another_service_is_refused(tmp_path, text, over, says):
    with pytest.raises(AssertionError, match=re.escape(f"systems.yaml: connectors.{says}")):
        _values(tmp_path, text, **_GATEWAY | over)


@pytest.mark.parametrize("path", [("secretName",), ("bridgeToken", "secretName")], ids="-".join)
def test_the_chart_itself_refuses_two_connectors_with_one_secret(tmp_path, path):
    values = _values(tmp_path)
    first, second = values["zosRead"]["connectors"]
    for key in path[:-1]:
        first, second = first[key], second[key]
    second[path[-1]] = first[path[-1]]
    done = _helm_render(values)
    assert done.returncode != 0 and "a name or a Secret stands twice" in done.stderr


_ZOSMF = """    connection: zosmf
    zosmf:
      host: syst.example.invalid
      host_ip: 192.0.2.35
      ca_file: /work/settings/zos-ca.pem
      code_page: IBM-1047
"""


def _over_zosmf(text: str = EXAMPLE, block: str = _ZOSMF) -> str:
    """The example with its test system read over z/OSMF; its ftp block stays, for the way back."""
    return text.replace("    token_secret: zos-token-test\n", "    token_secret: zos-token-test\n" + block)


def test_a_connector_over_zosmf_reaches_one_port_of_a_server_it_verifies(tmp_path, monkeypatch):
    before, found = _objects(_values(tmp_path)), _objects(_values(tmp_path, _over_zosmf()))
    # Its own Deployment, rule and authority differ. No other object does, so the way back is the word alone.
    assert set(found) == set(before)
    assert {key for key in found if found[key] != before[key]} == {
        ("Deployment", "rag-mcp-ftp-test"), ("NetworkPolicy", "rag-mcp-ftp-test")}
    egress = found["NetworkPolicy", "rag-mcp-ftp-test"]["spec"]["egress"]
    assert [rule for rule in egress if "ipBlock" in rule["to"][0]] == [
        {"to": [{"ipBlock": {"cidr": "192.0.2.35/32"}}], "ports": [{"protocol": "TCP", "port": 443}]}]
    bridge, ftp = found["Deployment", "rag-mcp-ftp-test"], before["Deployment", "rag-mcp-ftp-test"]
    assert bridge["spec"]["template"]["metadata"] == ftp["spec"]["template"]["metadata"]
    env = _env(bridge)
    kept = {name: value for name, value in _env(ftp).items()
            if name not in ("MCP_FTP_HOST", "MCP_FTP_PORT", "MCP_FTP_TRANSPORT_MODE", "MCP_FTP_CA_FILE", "MCP_FTP_ENCODING")}
    assert all(env[name] == value for name, value in kept.items())
    assert set(env) - set(kept) == {"MCP_ZOS_BACKEND", "MCP_ZOSMF_HOST", "MCP_ZOSMF_PORT", "MCP_ZOSMF_CA_FILE", "MCP_ZOSMF_CODE_PAGE"}
    # What the pod's process makes of it.
    for name, value in env.items():
        monkeypatch.setenv(name, value if isinstance(value, str) else "x")
    config = mcp_main._config_from_env()
    assert (config.backend, config.host, config.port, config.code_page) == ("zosmf", "syst.example.invalid", 443, "IBM-1047")
    mounts = bridge["spec"]["template"]["spec"]["containers"][0]["volumeMounts"]
    assert config.ca_file in [f"{one['mountPath']}/ca-bundle.crt" for one in mounts]
    assert "BEGIN CERTIFICATE" in found["ConfigMap", "rag-mcp-ftp-test"]["data"]["ca-bundle.crt"]
    assert systems_file.describe(_selected(tmp_path, _over_zosmf()))[2] == (
        "  test: systems SYST; groups zos-test,docs-admins; syst.example.invalid port 443, z/OSMF; Secrets zos-user-test, "
        "zos-token-test; 0 hints")


def test_the_pod_of_a_connector_over_zosmf_starts_with_its_jobs_block(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="jobs run on one of them, the one that zosmf.host reaches"):
        _selected(tmp_path, _over_zosmf(JOBS.replace("[SYST]", "[SYST, SYSU]")))
    # A run that is waited for holds no session there, so one is enough for programs too.
    programs = _over_zosmf(PROGRAMS.replace("max_sessions: 2", "max_sessions: 1"))
    assert "programs that a model writes: ON" in str(systems_file.describe(_selected(tmp_path, programs)))
    bridge = _env(_objects(_values(tmp_path, _over_zosmf(JOBS)))["Deployment", "rag-mcp-ftp-test"])
    assert bridge["MCP_ZOS_BACKEND"] == "zosmf"
    for name, value in (bridge | {"MCP_ZOSMF_CA_FILE": f"{REPO}/scripts/ci/chart-options/ca.pem"}).items():
        monkeypatch.setenv(name, value if isinstance(value, str) else "x")
    apps = []
    monkeypatch.setattr(mcp_main, "serve_http", lambda app, *_args: apps.append(app))
    assert mcp_main.main(["--transport", "http"]) == 0
    assert "/jobs" in {route.path for route in apps[0].routes}


@pytest.mark.parametrize(("old", "new", "says"), [
    ("connection: zosmf", "connection: https", "connectors.test.connection must be one of ftp, zosmf"),
    ("      host: syst.example.invalid\n", "", "connectors.test must set zosmf.host"),
    ("      code_page: IBM-1047\n", "      verify: false\n", "a field that connectors.test.zosmf does not take"),
    ("      ca_file: /work/settings/zos-ca.pem\n", "", "connectors.test: ZOS_READ_ENABLED=true but required inputs are missing: zosmf.ca_file"),
    ("      host_ip: 192.0.2.35\n", "", "required inputs are missing: zosmf.host_ip"),
    ("code_page: IBM-1047", "code_page: cp1047", "zosmf.code_page must be written as IBM-1047 is"),
    # Named by no connection, and its shape is still checked.
    ("connection: zosmf\n    zosmf:\n      host: syst.example.invalid", "zosmf:\n      host: https://syst", "zosmf.host must be a host name"),
], ids=["connection", "host", "no-switch", "authority", "address", "code-page", "unused-block"])
def test_a_zosmf_entry_that_would_not_reach_one_verified_server_is_refused(tmp_path, old, new, says):
    assert old in _ZOSMF
    text = _over_zosmf(block=_ZOSMF.replace(old, new)).replace("ca_file: /work/settings/zos-ca.pem", f"ca_file: {REPO}/scripts/ci/chart-options/ca.pem")
    env = {key: value for key, value in _base_zos_env(tmp_path).items() if key not in systems_file.REPLACED}
    try:
        env |= {"ZOS_SYSTEMS_FILE": "systems.yaml", "OPENWEBUI_OIDC_ADMIN_ROLES": "docs-admins"} | _selected(tmp_path, text)
    except ValueError as refused:
        assert says in str(refused)
        return
    done = _run_mapper(env, tmp_path / "values.yaml")
    assert done.returncode != 0 and says in done.stderr


@pytest.mark.parametrize(("given", "says"), [
    ({"caBundle": ""}, "required inputs are missing: zosRead.connectors[].zosmf.caBundle"),
    ({"port": None}, "zosRead.connectors[].zosmf.port must not be empty or null"),
], ids=["authority", "port"])
def test_the_chart_itself_refuses_a_zosmf_entry_without_authority_or_port(tmp_path, given, says):
    values = _values(tmp_path, _over_zosmf())
    values["zosRead"]["connectors"][1]["zosmf"].update(given)
    done = _helm_render(values, skip_schema=True)
    assert done.returncode != 0 and says in done.stderr


# --- before a deploy --------------------------------------------------------------------------

def _pods(secret: str = "zos-user-test", connector: str = "test") -> dict:
    """One running pod of a connector of a systems file, or with no `connector` the bridge of the single keys."""
    labels = {"app": "rag-mcp-ftp", **({"zos-connector": connector} if connector else {})}
    return {"items": [{
        "metadata": {"name": f"rag-mcp-ftp-{connector or 'only'}-1", "labels": labels},
        "status": {"phase": "Running", "startTime": "2026-12-24T10:00:00Z"},
        "spec": {"containers": [{"name": "bridge", "env": [
            {"name": "MCP_FTP_PASSWORD", "valueFrom": {"secretKeyRef": {"name": secret, "key": "ftp-password"}}}]}]}}]}


_FILE = "ZOS_SYSTEMS_FILE=systems.yaml\nNAMESPACE=ns\n"
_SINGLE = "NAMESPACE=ns\nZOS_READ_SECRET={}\n"


def _preflight(tmp_path: Path, breaker: str, written: str = "2026-12-24T09:00:00Z", pods: object = _pods(), text: str = EXAMPLE,
               check: str = "refuse_stopped_logons", env: str = _FILE, reads: str = "true", missing: str = "no-key-is",
               user_and_password: str = "dQ== c2FtZQ=="):
    """The real check over a scripted kubectl, which keeps the one ConfigMap it is given. The Secrets zos-user-test
    and zos-user-copy hold one password."""
    make_bin_tree(tmp_path, ["common.sh", "preflight.sh", "systems_file.py", "models_file.py", "logon_stops.py"])
    (tmp_path / "systems.yaml").unlink(missing_ok=True)
    if "ZOS_SYSTEMS_FILE" in env:
        (tmp_path / "systems.yaml").write_text(text, encoding="utf-8")
    (tmp_path / "airgap.env").write_text(env, encoding="utf-8")
    (tmp_path / "pods.json").write_text(json.dumps(pods) if pods is not None else "", encoding="utf-8")
    kubectl = tmp_path / "bin" / "kubectl"
    kubectl.write_text(f"""#!/bin/sh
printf '%s\\n' "$*" >> {tmp_path}/calls.log
case "$*" in
  *go-template*{missing}*) ;;
  *go-template*) printf present ;;
  *"get pods -l app=rag-mcp-ftp --"*) cat {tmp_path}/pods.json ;;
  *" exec "*) {f"echo {breaker}" if breaker else "exit 1"} ;;
  *managedFields*) {f'echo "{written}"' if written else "exit 1"} ;;
  *"get configmap rag-zos-logon-stops"*) [ ! -e {tmp_path}/kept.json ] || cat {tmp_path}/kept.json ;;
  *"delete configmap rag-zos-logon-stops"*) rm -f {tmp_path}/kept.json ;;
  *" apply "*) cat > {tmp_path}/kept.json ;;
  *zos-token-*) printf %s {"YWFh" * 12} ;;
  *zos-user-test*|*zos-user-copy*) printf %s '{user_and_password} ' ;;
  *) printf %s 'dQ== b3RoZXI= ' ;;
esac
""", encoding="utf-8")
    kubectl.chmod(kubectl.stat().st_mode | stat.S_IXUSR)
    probe = tmp_path / "scripts/airgap/probe.sh"
    probe.write_text('. "$(dirname -- "$0")/common.sh"\n. "$(dirname -- "$0")/preflight.sh"\n'
                     f"ZOS_READ_ENABLED={reads}\nKC=kubectl\n{check}\necho went-on\n", encoding="utf-8")
    return run_sh(probe, {"PATH": system_path(tmp_path / "bin"), "AIRGAP_ENV": str(tmp_path / "airgap.env")}, tmp_path)


_STOPPED = ("E_ZOS_LOGON_STOPPED: pod rag-mcp-ftp-{}-1 stopped its z/OS logons, and Secret zos-user-test was not changed since that "
            "pod started, so {} would send a password again that z/OS may have refused. Nothing was changed.")
_OF_FILE, _OF_KEYS = "test of systems.yaml", "the z/OS bridge (ZOS_READ_SECRET={})"


@pytest.mark.parametrize(("before", "env", "who"), [
    ("test", _FILE, _OF_FILE),
    ("old", _FILE, _OF_FILE),
    ("test", _SINGLE.format("zos-user-test"), _OF_KEYS.format("zos-user-test")),
    ("test", _SINGLE.format("zos-user-copy"), _OF_KEYS.format("zos-user-copy")),
    ("", _FILE, _OF_FILE),
    ("zosmf", _FILE, _OF_FILE),
], ids=["file-to-file", "renamed-entry", "file-to-single-keys", "rollback-with-another-secret-of-one-password", "single-keys-to-file",
        "to-the-other-connection"])
def test_a_deploy_stops_before_a_new_pod_sends_a_refused_password_again(tmp_path, before, env, who):
    """Every way a running pod is replaced. Reads off and on again is the test below."""
    text, before = (_over_zosmf(), "test") if before == "zosmf" else (EXAMPLE, before)
    done = _preflight(tmp_path, "True", pods=_pods(connector=before), env=env, text=text)
    assert done.returncode != 0 and "went-on" not in done.stdout
    assert _STOPPED.format(before or "only", who) in done.stderr
    assert "c2FtZQ" not in done.stdout + done.stderr


_KEEP = "refuse_stopped_logons\nkeep_stopped_logons"


@pytest.mark.parametrize(("off", "before"), [
    ({"reads": "false"}, "test"), ({"reads": "false", "env": _SINGLE.format("zos-user-test")}, ""),
    ({"text": EXAMPLE.replace("    # enabled: false ", "    enabled: false ")}, "test"),
], ids=["reads-off", "reads-off-single-keys", "enabled-false"])
def test_a_refused_password_is_still_known_when_its_pod_is_gone(tmp_path, off, before):
    done = _preflight(tmp_path, "True", check=_KEEP, pods=_pods(connector=before), **off)
    assert done.returncode == 0 and "went-on" in done.stdout, done.stderr
    # The deploy after it, and one more: no pod runs now.
    for _ in range(2):
        assert _preflight(tmp_path, "", check=_KEEP, pods={"items": []}, **off).returncode == 0
    on = _preflight(tmp_path, "", check=_KEEP, pods={"items": []})
    assert on.returncode != 0 and "went-on" not in on.stdout
    assert ("E_ZOS_LOGON_STOPPED: a connector that is gone had stopped its z/OS logons, and its Secret zos-user-test was not changed "
            "since, so test of systems.yaml would send a password again that z/OS may have refused. Nothing was changed.") in on.stderr
    assert "c2FtZQ" not in (tmp_path / "kept.json").read_text(encoding="utf-8") + on.stderr
    # Corrected: the deploy goes on and the record goes.
    good = _preflight(tmp_path, "", check=_KEEP, pods={"items": []}, written="2026-12-24T11:00:00Z")
    assert good.returncode == 0 and not (tmp_path / "kept.json").exists(), good.stderr


def test_a_record_that_cannot_be_read_is_said_and_stays(tmp_path):
    (tmp_path / "kept.json").write_text("no JSON", encoding="utf-8")
    done = _preflight(tmp_path, "", check=_KEEP, pods={"items": []})
    assert done.returncode == 0 and (tmp_path / "kept.json").exists(), done.stderr
    assert "==> Notice: ConfigMap rag-zos-logon-stops could not be read, so whether z/OS refused a logon of a connector" in done.stdout


def test_a_site_that_never_had_the_file_is_told_and_goes_on(tmp_path):
    env = _SINGLE.format("zos-user-test")
    done = _preflight(tmp_path, "True", pods=_pods(connector=""), env=env)
    assert done.returncode == 0 and "went-on" in done.stdout, done.stderr
    assert ("==> Notice: z/OS refused the logons of the bridge, and Secret zos-user-test was not changed since: a new bridge pod "
            "sends that password once more.") in done.stdout
    assert "Notice" not in _preflight(tmp_path, "False", pods=_pods(connector=""), env=env).stdout


def test_a_deploy_stops_where_the_programs_have_no_key_for_the_model(tmp_path):
    for text, key, stops in ((PROGRAMS, "llm-api-key", True), (JOBS, "llm-api-key", False), (GOALS, "goals-token", True)):
        done = _preflight(tmp_path, "False", check="export ZOS_READ_ENABLED\nrequire_zos_connector_secrets", text=text, missing=key)
        assert (f"required Secret key is missing or empty: {key}" in done.stderr) is stops, done.stderr


def test_a_deploy_knows_from_the_operator_file_whether_a_worker_for_goals_runs(tmp_path):
    for more, secret in (("", "rosetta-goals"), *((f"ZOS_READ_DRY_RUN={on}\n", "") for on in ("true", "1", "yes"))):
        done = _preflight(tmp_path, "", check='export ZOS_READ_ENABLED\necho "Secret: $(goals_secret)."', text=GOALS, env=_FILE + more)
        assert f"Secret: {secret}." in done.stdout, done.stderr


@pytest.mark.parametrize(("env", "user_and_password", "key"), [
    (_FILE, "dQ== c2FtZQo=", "ftp-password"), (_SINGLE.format("zos-user-test"), "dQ0= c2FtZQ==", "ftp-user")], ids=["file", "single-keys"])
def test_a_z_os_user_or_password_with_a_line_end_is_refused_before_a_bridge_starts_with_it(tmp_path, env, user_and_password, key):
    done = _preflight(tmp_path, "False", check="require_zos_read_secrets", env=env, user_and_password=user_and_password)
    assert done.returncode != 0 and "went-on" not in done.stdout
    assert f"E_ZOS_LINE_END: Secret zos-user-test key {key} holds a line end" in done.stderr
    assert not any(value in done.stdout + done.stderr for value in ("same", *user_and_password.split()))


def test_two_secrets_that_hold_one_token_are_refused_without_showing_it(tmp_path):
    done = _preflight(tmp_path, "False", check="require_zos_connector_secrets")
    assert done.returncode != 0 and "went-on" not in done.stdout
    assert "E_ZOS_SHARED_SECRET: rag-mcp-ftp-prod and rag-mcp-ftp-test hold the same bridge-token" in done.stderr
    assert "YWFh" not in done.stdout + done.stderr and "aaaa" not in done.stdout + done.stderr


@pytest.mark.parametrize(("change", "says"), [
    ({"breaker": "False"}, ""),
    ({"breaker": "True", "written": "2026-12-24T11:00:00Z"}, ""),  # the Secret was corrected since
    ({"breaker": "True", "text": EXAMPLE.replace("    # enabled: false ", "    enabled: false ")}, ""),  # it is not deployed
    ({"breaker": ""}, "Notice: connector pod rag-mcp-ftp-test-1 did not answer, so whether z/OS refused its logon could not be checked"),
    ({"breaker": "True", "written": ""}, "Notice: connector pod rag-mcp-ftp-test-1 stopped its z/OS logons, and Secret zos-user-test could not be read"),
    ({"breaker": "True", "pods": None}, "Notice: the running z/OS connectors could not be listed"),
], ids=["good", "corrected", "left-out", "no-answer", "secret-unreadable", "no-list"])
def test_what_cannot_be_checked_is_said_and_stops_no_deploy(tmp_path, change, says):
    done = _preflight(tmp_path, **change)
    assert done.returncode == 0 and "went-on" in done.stdout, done.stderr
    assert says in done.stdout and (bool(says) or "Notice" not in done.stdout)
