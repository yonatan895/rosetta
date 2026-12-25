"""tools/approved_scripts.py: the documents of approved scripts, from plain members
(docs/install_and_ops.md#approved-scripts). The members are original text."""

from __future__ import annotations

import asyncio
import io
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from qdrant_client import models

from rosetta.agent.script_places import SHELF_LABELS
from rosetta.ingest.chunk import make_chunks
from rosetta.ingest.embed import HashEmbedder
from rosetta.ingest.payload import point_payload
from rosetta.ingest.text_doc import read_text_document
from rosetta.tools import approved_scripts
from tests.test_answer_script_places import _MANUALS, _turn

_LIST = "approved-scripts.txt"
_DAY = "2026-12-25"

_JCL = """\
//COPYDATA JOB (ACCT),'COPY DATA',CLASS=A,NOTIFY=&SYSUID
//* COPIES THE RECORDS THAT STAND IN THE JOB
//COPY     EXEC PGM=IEBGENER
//SYSPRINT DD SYSOUT=*
//SYSIN    DD DUMMY
//SYSUT2   DD SYSOUT=*
//SYSUT1   DD DATA,DLM=@@
//* THIS LINE IS DATA; SO IS THE NEXT ONE
RECORD ONE                                                              20261225
/*
@@
//"""
_REXX = """\
/* REXX */
/* Counts the records of a data set.

   Its name is the argument. */
parse arg dsn .
if dsn ¬> '' then do; say 'Which data set?'; exit 8; end

address tso "ALLOC F(IN) DA('"dsn"') SHR REUSE"
"EXECIO * DISKR IN (STEM line. FINIS"
  say line.0 'records in' dsn;

exit 0"""
_REXX_SENT = """\
/* REXX */
/* Counts the records of a data set.
*
   Its name is the argument. */
parse arg dsn .
if dsn ¬> '' then do; say 'Which data set?'; exit 8; end
/* */
address tso "ALLOC F(IN) DA('"dsn"') SHR REUSE"
"EXECIO * DISKR IN (STEM line. FINIS"
  say line.0 'records in' dsn;
  /* */
exit 0"""
_HLASM = f"""\
COPYREC  CSECT
         STM   14,12,12(13)
         BALR  12,0
         USING *,12
         OPEN  (INFILE,(INPUT),{'X':>41}
               OUTFILE,(OUTPUT))
* THE RECORDS ARE COPIED BY THE CALLER
         LM    14,12,12(13)
         BR    14
         END"""
_C = f"""\
#include <stdio.h>
/* Prints the name of a step. */
int main(void)
{{
    const char *mark = "/* no comment";
    // it's text

    char name[9] = "STEP1";

    printf("%s {'x' * 200} %s\\n", mark, name);
    return 0;
}}"""
_C_SENT = _C.replace("\n\n    char", "\n    /* */\n    char").replace(";\n\n    printf", ";\n    /* */\n    printf")


def _document(title: str, purpose: str, language: str, code: str) -> str:
    return f"# {title}\n\n## {purpose}\n\n```{language}\n{code}\n```\n"


def _run(folder: Path, capsys, *options: str) -> tuple[int, dict[str, str]]:
    """The exit code, and the line of each member."""
    code = approved_scripts.main([str(folder), "--date", _DAY, *options])
    printed = capsys.readouterr()
    assert printed.err == ""
    return code, dict(line.split(": ", 1) for line in printed.out.splitlines()[:-1])


def _folder(tmp_path: Path, *rows: str, **members: str) -> Path:
    for name, text in members.items():
        (tmp_path / name).write_bytes(text.encode())
    (tmp_path / _LIST).write_text("\n".join(rows))
    return tmp_path


@pytest.mark.parametrize(("language", "member", "sent", "told"), [
    pytest.param("jcl", _JCL, _JCL, "columns 73 to 80 kept, a number stands there in 1 of 12 lines only", id="jcl-in-stream-data"),
    pytest.param("rexx", "".join(f"{line:<80}\r\n" for line in _REXX.split("\n")), _REXX_SENT, "3 empty lines are comment lines now",
                 id="rexx-comment-over-lines"),
    pytest.param("hlasm", "".join(f"{line:<72}{n:06}00\n" for n, line in enumerate(_HLASM.split("\n"), 1)), _HLASM,
                 "sequence numbers left out", id="hlasm-column-72"),
    pytest.param("c", f"{_C}\n", _C_SENT, "2 empty lines are comment lines now", id="c-long-line"),
])
def test_a_document_holds_the_code_of_its_member(tmp_path, capsys, language, member, sent, told):
    folder = _folder(tmp_path, "COPYIT | Copies the records of a data set | An original script for a copy")
    (folder / "COPYIT").write_bytes(member.encode("cp1252"))
    code, lines = _run(folder, capsys, "--encoding", "cp1252")
    path = f"ready/site/scripts-{language}/{_DAY}/SITE-{language.upper()}-COPYIT.md"
    assert lines == {"COPYIT": f"ready ({language.upper()} by its form; {told}): {path}"}
    assert (folder / path).read_text() == _document(
        "Copies the records of a data set", "An original script for a copy", language, sent)
    assert code == 0


def test_a_request_for_a_script_gets_the_document_that_was_called_ready(tmp_path):
    asked = "Write a REXX exec that counts the records of a data set."
    _, written = approved_scripts.prepare(
        {"COUNT": _REXX.encode(), _LIST: b"COUNT | Counts the records of a data set | How many lines a file has"}, day=_DAY)
    (name, document), = written.items()
    path = tmp_path / name
    path.parent.mkdir(parents=True)
    path.write_bytes(document)
    read = read_text_document(path, corpus_root=tmp_path / "ready")
    points = [models.PointStruct(id=chunk.chunk_id, vector={"dense": HashEmbedder().dense([asked])[0]},
                                 payload=point_payload(read.parsed, chunk, "rules"))
              for chunk in make_chunks(read.parsed, list(read.page_texts), None)]
    assert {point.payload["product"] for point in points} == {SHELF_LABELS["REXX"]}
    found = asyncio.run(_turn([*_MANUALS, *points], asked=asked))
    assert [hit.text for hit in found.hits if hit.doc_id == "SITE-REXX-COUNT"] == [document.decode().removesuffix("\n")]


def test_the_first_run_writes_the_list_and_a_later_one_keeps_what_a_person_wrote(tmp_path, capsys):
    folder = _folder(tmp_path, **{"COPYDATA.jcl": _JCL})
    (folder / _LIST).unlink()
    code, lines = _run(folder, capsys)
    assert code == 1 and lines == {"COPYDATA": f"not ready: no title or no purpose yet: write both in its line of {_LIST}"}
    assert (folder / _LIST).read_text().endswith("\nCOPYDATA |  |  |  |\n") and not (folder / "ready").exists()
    kept = "* a remark\ncopydata | Copies records, | Puts data of a job into a data set |  |"
    _folder(folder, kept, COUNT=_REXX)
    _, lines = _run(folder, capsys)
    assert lines["COPYDATA"] == "not ready: its title holds a comma, which separates the parts of a citation: write it without"
    assert (folder / _LIST).read_text() == f"{kept}\nCOUNT |  |  |  |\n"


@pytest.mark.parametrize(("member", "told"), [
    pytest.param(_JCL.replace("RECORD ONE", "\nRECORD ONE"), "line 9 is empty: in JCL that is data", id="jcl-data"),
    pytest.param(_HLASM.replace("X\n", "X\n\n"), "line 6 is empty and continues the line above it (column 72)", id="hlasm-column-72"),
    pytest.param(f"{_REXX}\nsay sourceline(3)", "line 3 is empty, and the script may read its own lines (SOURCELINE)", id="rexx-own-lines"),
])
def test_an_empty_line_that_means_something_is_never_replaced(tmp_path, capsys, member, told):
    folder = _folder(tmp_path, "COPYIT | Copies records | Data of a job", COPYIT=member)
    assert _run(folder, capsys)[1]["COPYIT"].startswith(f"not ready: {told}")


def test_a_line_with_a_user_id_or_a_password_waits_for_a_person(tmp_path, capsys):
    job = """\
//SENDIT   JOB (ACCT),'SEND',CLASS=A,NOTIFY=MYUSER1
//SEND     EXEC PGM=FTP,PARM='HOST.EXAMPLE'
//OUTPUT   DD SYSOUT=*
//INPUT    DD *
MYUSER1
my9secret
BINARY
/*
//LAST     EXEC PGM=IEFBR14"""
    exec_ = "/* REXX */\nuser = userid(); call notify 'done'\npassword = getpw(user)\n'LOGON MYUSER1'\nqueue 'pass my9secret'\nexit"
    row = "| Sends a file | Puts a file on a host |"
    folder = _folder(tmp_path, f"SENDIT {row}", f"SIGNON {row}", SENDIT=job, SIGNON=exec_)
    code, lines = _run(folder, capsys)
    assert code == 1 and lines["SENDIT"].startswith("not ready: lines 1, 5, 6 may show a user id or a password: take that out, or, ")
    assert lines["SIGNON"].startswith("not ready: lines 3, 4, 5 may show ")
    assert "secret" not in "".join(lines.values()) and not (folder / "ready").exists()
    decided = [f"{name} {row} | {line.split(', write ')[1][:4]}" for name, line in lines.items()]
    assert _run(_folder(folder, *decided), capsys)[0] == 0
    _, lines = _run(_folder(folder, *decided, SENDIT=job.replace("my9secret", "my8secret")), capsys)
    assert lines["SENDIT"].startswith("not ready: lines 1, 5, 6 may show ") and lines["SIGNON"].startswith("ready ")


def test_each_member_gets_one_line_that_says_what_to_do(tmp_path, capsys):
    done = "/* REXX */\nsay 'done'\nexit"
    data = "//SENDIT   JOB (ACCT)\n//SEND     EXEC PGM=IEBGENER\n//SYSUT1   DD *\nRECORD ONE\n\n\n"
    long = "/* REXX */\n" + "say 'an original line of a script that is far too long'\n" * 220 + "exit"
    size = len(_document("Says that a step is done", "One line of text", "rexx", long)) - 1
    files = {"IBMSAY": done, "NOTHING": " \r\n\x1a", "FORMFEED": f"{done}\n\f", "DATA": data, "TWICE.A": done, "TWICE.B": done,
             "MARKED": done, "LONG": long, "BROKEN": f"{done};  say 'and left'"}
    rows = [f"{name} | Says that a step is done | One line of text" for name in ("IBMSAY", "FORMFEED", "DATA", "BINARY", "GONE", "LONG", "BROKEN")]
    folder = _folder(tmp_path, *rows, "MARKED | Says that a step is done # | One line of text", **files)
    (folder / "BINARY").write_bytes(b"\x61\x5c\xd9\x15")
    assert _run(folder, capsys) == (1, {
        "BINARY": "not ready: line 1 is not utf-8 text: download the member as text, or name its encoding (--encoding cp1252 or latin-1)",
        "BROKEN": "not ready: line 3 comes back as two lines: put what stands behind its semicolon on a line of its own, or leave the script out",
        "DATA": "not ready: 2 empty lines at its end may be data of its last DD statement: take them out",
        "FORMFEED": "not ready: line 4 holds a character that the index does not keep, such as a form feed: take it out",
        "GONE": f"not ready: it has a line in {_LIST} and no file here",
        "IBMSAY": "not ready: its name would file it under the vendor IBM: give the file another name",
        "LONG": f"not ready: too long: {size:,} characters with its title, {size - 12_000:,} more than the 12,000 that are sent. "
                "Divide it into scripts of their own, or leave it out",
        "MARKED": "not ready: its title or its purpose does not come back as you wrote it: use letters, digits and blanks",
        "NOTHING": "not ready: it is empty",
        "TWICE": "not ready: 2 files have this name, their extensions aside: rename them",
    })
    with pytest.raises(SystemExit, match="2"):  # its line ends are not those of a text file
        approved_scripts.main([str(folder), "--encoding", "utf-16"])


@pytest.mark.parametrize(("name", "row", "told"), [
    pytest.param("LINK", "", "LINK: the folder holds members only, no links and no folder but ready", id="a-link-to-another-file"),
    pytest.param("COPYNEW", "COPYNEW | Copies records | Data of a job | PL1", f"{_LIST} line 1 is not member | title | purpose | ", id="the-list"),
])
def test_a_refused_folder_is_left_as_it_is(tmp_path, capsys, name, row, told):
    (tmp_path / "outside").write_text(_JCL)
    (tmp_path / "members").mkdir()
    folder = _folder(tmp_path / "members", row, COPYDATA=_JCL)
    (folder / name).symlink_to(tmp_path / "outside") if name == "LINK" else (folder / name).write_text(_JCL)
    before = sorted(folder.rglob("*"))
    assert approved_scripts.main([str(folder)]) == 2
    assert capsys.readouterr().err.startswith(f"approved_scripts: refused: {told}") and sorted(folder.rglob("*")) == before


def test_a_language_is_never_guessed_in_silence(tmp_path, capsys):
    row = "| Prints a report | An original program"
    both = '/* called from REXX: */ /* rexx */\n#include <stdio.h>\nint main(void) { return puts("x"); }'
    folder = _folder(tmp_path, f"BOTH {row}", f"JOB1 {row}", BOTH=both, JOB1=_JCL)
    _, lines = _run(folder, capsys, "--language", "c")
    assert lines["BOTH"].startswith("ready (C by --language)")
    assert lines["JOB1"] == f"not ready: its form is that of JCL, not C: write JCL, REXX, HLASM or C in its line of {_LIST}"
    _, lines = _run(folder, capsys)
    assert lines["BOTH"] == f"not ready: its language is not clear from its form: write JCL, REXX, HLASM or C in its line of {_LIST}"


def test_a_later_run_keeps_the_date_folder_and_names_what_is_no_longer_ready(tmp_path, capsys):
    folder = _folder(tmp_path, "COPYDATA | Copies records | Data of a job", COPYDATA=_JCL)
    _run(folder, capsys)
    (folder / "COPYDATA").rename(folder / "COPYNEW")
    (folder / _LIST).write_text("COPYNEW | Copies records | Data of a job")
    assert approved_scripts.main([str(folder)]) == 1
    new, old, _ = capsys.readouterr().out.splitlines()
    assert new.endswith(f"ready/site/scripts-jcl/{_DAY}/SITE-JCL-COPYNEW.md")
    assert old.startswith(f"ready/site/scripts-jcl/{_DAY}/SITE-JCL-COPYDATA.md: not ready: it is from an earlier run")
    assert approved_scripts.main([str(folder), "--date", "2026-12-26"]) == 2


def test_an_archive_gives_the_same_files_as_the_folder(tmp_path, capsysbinary, monkeypatch):
    folder = _folder(tmp_path, "COPYDATA | Copies records | Data of a job", COPYDATA=_JCL)
    sent = io.BytesIO()
    with tarfile.open(fileobj=sent, mode="w") as archive:
        archive.add(folder, ".")
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(sent.getvalue())))
    assert approved_scripts.main(["-", "--date", _DAY]) == 0
    printed = capsysbinary.readouterr()
    assert printed.err.startswith(b"COPYDATA: ready (JCL by its form")
    with tarfile.open(fileobj=io.BytesIO(printed.out)) as archive:
        got = {item.name: archive.extractfile(item).read() for item in archive}
    assert approved_scripts.main([str(folder), "--date", _DAY]) == 0
    assert got == {name: (folder / name).read_bytes() for name in got} and len(got) == 1
    capsysbinary.readouterr()
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"no archive")))
    assert approved_scripts.main(["-"]) == 2
    with tarfile.open(fileobj=io.BytesIO(capsysbinary.readouterr().out)) as archive:
        assert archive.getnames() == []  # the tar that reads it reports no error of its own


def test_the_proof_finds_a_changed_character_a_lost_line_and_a_removed_number():
    raw = f"say 'a'  \r\n{'say 1':<72}20261225\n\nexit\n".encode()
    whole = ["say 'a'", f"{'say 1':<72}20261225", "/* */", "exit"]

    def _first(code: list[str], numbered: bool = False) -> int | None:
        return approved_scripts.first_difference(raw, "utf-8", 0, code, {2: "/* */"}, numbered)

    assert _first(whole) is None
    assert _first(["say 'b'", *whole[1:]]) == 1
    assert _first(whole[:3]) == 4
    assert _first([*whole, "", "say 2"]) == 5
    assert _first([whole[0], "say 1", *whole[2:]]) == 2
    assert _first([whole[0], "say 1", *whole[2:]], numbered=True) is None
