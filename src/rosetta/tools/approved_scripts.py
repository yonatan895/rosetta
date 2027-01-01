# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The documents of approved scripts, made from plain members (docs/install_and_ops.md#approved-scripts).

    python3 -m rosetta.tools.approved_scripts FOLDER [--language REXX] [--encoding cp1252] [--date 2026-12-25]
    tar -C FOLDER -cf - . | python3 -m rosetta.tools.approved_scripts - [the same options] | tar -C FOLDER -xf -

FOLDER holds the members as they were downloaded in text mode, one file each, with any extension or none, and
the list approved-scripts.txt, which the first run writes and a person fills: a title and a purpose for each
script and, where the tool asks for it, the language. Each script that is ready becomes one document under
FOLDER/ready, in the layout of the corpus. Each member gets one line: ready, or why not and what to do. With "-"
the folder comes and goes as a tar archive (oc exec -i): nothing is left in the pod, and the lines go to standard
error. No text of a member is printed, and no network is used.

The code is never changed. A document leaves out blanks at line ends (tabs too, JCL aside), empty lines before and after
the script, the end mark of a transfer (X'1A') and sequence numbers, these only when every line has eight digits in
columns 73 to 80. It adds a comment line in the place of an empty line where the index does not keep that one. Nothing else.

Whether a document is sent whole is asked of the product: ingest's checks, reader and splitter, the stored fields and
script_places.whole_script, which reads an approved script for a prompt. The code in the text it returns is then
compared with the bytes of the member.

Exit 0: every member is ready. Exit 1: one is not. Exit 2: refused (fixed message).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import os
import re
import sys
import tarfile
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from itertools import zip_longest
from pathlib import Path, PurePosixPath
from typing import IO, Final, cast

from qdrant_client import models

from rosetta.agent import script_places
from rosetta.agent.script_check import LANGUAGE_OF_TAG
from rosetta.agent.script_order import ScriptLanguage
from rosetta.agent.script_request import _CODE_FORMS
from rosetta.config import load_settings
from rosetta.ingest.chunk import _JCL_DD_DATA_RE, make_chunks
from rosetta.ingest.payload import point_payload
from rosetta.ingest.text_doc import read_text_document
from rosetta.retrieve.index_door import PassageReader
from rosetta.retrieve.query import (
    CITE_TITLE_MAX_CHARS,
    SearchHit,
    hit_from_payload,
    retrieve_payload_fields,
)
from rosetta.tools import text_check
from rosetta.tools.credential_lines import secret_lines
from rosetta.tools.text_to_pdf import _cite_drops

LIST_NAME: Final = "approved-scripts.txt"
READY: Final = "ready"
# A script has at most 12,000 characters, blanks at line ends aside: room for one, and for some thousands of them in the
# memory of a pod that serves.
MAX_MEMBER_BYTES: Final = 1024 * 1024
MAX_BYTES: Final = 32 * MAX_MEMBER_BYTES
LIST_HEAD: Final = """\
* One line for each script: member | title | purpose | language | read
* title: what the script does, in the words of a request for it. purpose: the same in other words.
* language: JCL, REXX, HLASM or C, only when the tool asks for it.
* read: the four characters that the tool gives for lines that may show a user id or a password. Write them only when
*   every user may read those lines. When one of the lines changes, the tool asks again.
"""
_ITS_LINE: Final = f"its line of {LIST_NAME}"
_END_MARK: Final = b"\x1a"
_NUMBERED_RE: Final = re.compile(r".{72}[0-9]{8}")
_CODE_AT: Final = 5  # the lines of a document before its code: title, empty, heading, empty, fence
_NATIONAL: Final = {"@": "-AT-", "#": "-HASH-", "$": "-DOLLAR-"}

# ---- lines for a person to read ---------------------------------------------------------------

# A user id or a password as a literal. A symbol or a variable (&SYSUID, %s, <id>) is none.
_WHO: Final = (r"(?<![A-Z0-9@#$&%])(?:USER(?:_?ID|_?NAME)?|USR|UID|LOGON(?:ID)?|ACID|AUTHID|NOTIFY|OWNER"
               r"|PASS(?:WORD|WD|WRD|PHRASE)?|PHRASE|PWD|NEWPASS)")
_OPERAND_RE: Final = re.compile(_WHO + r"\s*[=:(]\s*['\"]?[A-Z0-9@#$]", re.IGNORECASE)
_LITERAL_RE: Final = re.compile(r"'[^'\n]*'|\"[^\"\n]*\"")
_ASSIGNED_RE: Final = re.compile(
    rf"(?:#\s*define\s+(?:\w+_)?{_WHO}\w*\s+|{_WHO}(?:\s+DC\s+|\s*[=:,(\[][\s=:,()\[\]\d]*))"
    r"(?:C(?:L\d+)?)?(?:'[\w@#$.!-]+'|\"[\w@#$.!-]+\")", re.IGNORECASE)
_COMMAND_RE: Final = re.compile(
    r"\s*(?:USER|PASS|LOGON)\s+(?!(?:ids?|names?|not|is|and|or)\b)[\w@#$]+(?:\s+\S+)?\s*", re.IGNORECASE)
_FTP_COMMAND_RE: Final = re.compile(
    r"\s*(?:ascii|bin|binary|type|mode|l?cd|cwd|pwd|dir|ls|m?get|m?put|append|delete|mkdir|rename|quote|site|locsite|sunique"
    r"|open|close|quit|prompt|stat|status|ebcdic|passive|;)\b", re.IGNORECASE)


def personal_lines(lines: Sequence[str], language: ScriptLanguage) -> list[int]:
    """The numbers of the lines that may show a user id or a password. In a program only a string is a literal; in JCL,
    its data included, every value is, and the first lines of an FTP step's data are read as a sign-on."""
    jcl = language == "JCL"
    found = set(secret_lines(lines))
    for number, line in enumerate(lines, 1):
        texts = [line] if jcl else [text[1:-1] for text in _LITERAL_RE.findall(line)]
        if _ASSIGNED_RE.search(line) or any(_OPERAND_RE.search(t) or _COMMAND_RE.fullmatch(t) for t in texts):
            found.add(number)
    ftp, left = False, 0
    for number, line in enumerate(lines if jcl else (), 1):
        if line.startswith("//"):
            if re.match(r"//\S*\s+EXEC\s", line):
                ftp = "PGM=FTP" in line
            left = 3 if ftp and _JCL_DD_DATA_RE.match(line) else 0
        elif left:
            left = 0 if line.startswith("/*") else left - 1
            if len(line.split()) in (1, 2) and not line.startswith("/*") and _FTP_COMMAND_RE.match(line) is None:
                found.add(number)
    return sorted(found)


# ---- the language, and the empty lines ---------------------------------------------------------

# Statements that only an assembler has, in the form of their operands.
_ASSEMBLER_RE: Final = re.compile(
    r"^(?:[A-Z@#$&.][\w@#$&]*)?[ \t]+(?:[CDR]SECT\b|LTORG\b|MEND\b|[AR]MODE[ \t]+[\dA]|USING[ \t]+\S+,|EQU[ \t]+[\w*(]"
    r"|D[CS][ \t]+[\d(]*[A-Z](?:L?\d|'|[ \t]|$))", re.IGNORECASE | re.MULTILINE)


def language_of(text: str) -> ScriptLanguage | None:
    """The language that the form shows, mostly by the product's own recognisers; None for no language and for more than
    one. A job may hold the other languages as its data, so its first statement decides."""
    first = next((line for line in text.split("\n") if line.strip() and not line.startswith("//*")), "")
    if _CODE_FORMS["JCL"].match(first):
        return "JCL"
    shown = {"JCL": _CODE_FORMS["JCL"].search(text), "REXX": script_places._REXX_HEADER_RE.match(text.lstrip()),
             "HLASM": _CODE_FORMS["HLASM"].search(text) or len(_ASSEMBLER_RE.findall(text)) > 2, "C": _CODE_FORMS["C"].search(text)}
    found = [language for language in script_places.SHELF_LABELS
             if shown[language] or script_places.is_whole_example(language, text)]
    return found[0] if len(found) == 1 else None


_OPENS_RE: Final = {
    "REXX": re.compile(r"/\*|'[^'\n]*'|\"[^\"\n]*\""),
    "C": re.compile(r"/\*|//(?:\\\n|[^\n])*|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'", re.DOTALL)}
_COMMENT_MARK_RE: Final = re.compile(r"/\*|\*/")
# What takes a program's own lines as data: the text of a comment in REXX, any line in HLASM. SOURCELINE(sigl) shows the
# line of an error and takes no data.
_OWN_LINES_RE: Final[dict[ScriptLanguage, re.Pattern[str]]] = {
    "REXX": re.compile(r"\bsourceline\b(?!\s*\(\s*sigl\b)", re.IGNORECASE), "HLASM": re.compile(r"\b(?:aread|repro)\b", re.IGNORECASE)}


def _inside_comments(text: str, language: ScriptLanguage) -> set[int]:
    """The places of the lines that begin inside a comment; one inside another counts in REXX only."""
    inside: set[int] = set()
    at = 0
    while opening := _OPENS_RE[language].search(text, at):
        at = opening.end()
        if opening[0] != "/*":  # a string, or a comment to the end of its line
            continue
        depth = 1
        while depth and (mark := _COMMENT_MARK_RE.search(text, at)):
            depth += -1 if mark[0] == "*/" else language == "REXX"
            at = mark.end()
        at = len(text) if depth else at
        inside.update(range(text.count("\n", 0, opening.start()) + 1, text.count("\n", 0, at) + 1))
    return inside


class _NotSent(Exception):
    """The product does not send the document: why, or else the place in the code of a line that comes back as `read`."""

    def __init__(self, why: str = "", place: int = 0, read: str = "") -> None:
        super().__init__(why)
        self.why, self.place, self.read = why, place, read


def comment_lines(language: ScriptLanguage, code: Sequence[str], first: int) -> dict[int, str]:
    """For each empty line, by its place, a comment line that means nothing there. It begins under the line above: the
    index puts a comment that begins elsewhere behind the semicolon above it."""
    empty = [place for place, line in enumerate(code) if not line]
    number = first + empty[0] + 1
    if language == "JCL":
        raise _NotSent(f"line {number} is empty: in JCL that is data, and the index does not keep it. Write //* there if it "
                       "stands between statements; in the data of a DD statement it cannot be kept, so leave the script out")
    text = "\n".join(code)
    inside = set(empty) if language == "HLASM" else _inside_comments(text, language)
    read = next((place for place in empty if place in inside), None)
    if read is not None and language in _OWN_LINES_RE and (word := _OWN_LINES_RE[language].search(text)):
        raise _NotSent(f"line {first + read + 1} is empty, and the script may read its own lines ({word[0].upper()}): with a comment "
                       "there it would read another text, so leave the script out")
    if language == "HLASM":
        for place in empty:
            if code[place - 1][71:72].strip():
                raise _NotSent(f"line {first + place + 1} is empty and continues the line above it (column 72): take it out")
        return dict.fromkeys(empty, "*")
    lines: dict[int, str] = {}
    for place in empty:
        above = lines.get(place - 1, code[place - 1])
        lines[place] = above[:len(above) - len(above.lstrip())] + ("*" if place in inside else "/* */")
    return lines


# ---- the product's own reading -----------------------------------------------------------------

_DIVIDE: Final = "Divide it into scripts of their own, or leave it out"


class _Index:
    """The passages of one document, as the index returns them to script_places.whole_script."""

    def __init__(self, points: list[models.Record]) -> None:
        self.points, self.limit = points, 0

    async def scroll(self, collection_name: str, *, limit: int, with_payload: list[str], **_: object,
                     ) -> tuple[list[models.Record], int | None]:
        self.limit = limit
        found = [models.Record(id=point.id, payload={k: v for k, v in (point.payload or {}).items() if k in with_payload})
                 for point in self.points[:limit]]
        return found, limit if len(self.points) > limit else None


def sent_text(path: Path, root: Path) -> str:
    """The document at a path of the corpus as the product sends it to the model. Raises _NotSent."""
    written = path.read_text(encoding="utf-8").removesuffix("\n")
    over = len(written) - script_places.SHELF_MAX_CHARS
    if over > 0:
        raise _NotSent(f"too long: {len(written):,} characters with its title, {over:,} more than the "
                       f"{script_places.SHELF_MAX_CHARS:,} that are sent. {_DIVIDE}")
    receipt = text_check.plan(path)
    if receipt["result"] == "refused":
        raise _NotSent(f"ingest refuses its document ({receipt['refusal']}): give the file or the purpose another name")
    read = read_text_document(path, corpus_root=root)
    points = [models.Record(id=chunk.chunk_id, payload=json.loads(json.dumps(point_payload(read.parsed, chunk, ""))))
              for chunk in make_chunks(read.parsed, list(read.page_texts), None)]
    vendor = (points[0].payload or {})["vendor"]
    if vendor != "unknown":
        raise _NotSent(f"its name would file it under the vendor {vendor}: give the file another name")
    index, logged = _Index(points), script_places.log.disabled
    script_places.log.disabled = True  # its warning is for the agent's log; the reason is said below
    try:
        hit = asyncio.run(script_places.whole_script(
            cast(PassageReader, index), "", points[0], retrieve_payload_fields(load_settings()), 1.0))
    finally:
        script_places.log.disabled = logged
    if hit is not None:
        return hit.text
    if len(points) > index.limit:
        raise _NotSent(f"too long: the index cuts it into {len(points)} passages, and at most {index.limit} are sent. {_DIVIDE}")
    lines, stored = written.split("\n"), "\n".join(read.page_texts).split("\n")
    for place, (line, kept) in enumerate(zip_longest(lines[_CODE_AT:], stored[_CODE_AT:])):
        if line != kept:
            raise _NotSent("line {} holds a character that the index does not keep, such as a form feed: take it out", place)
    raise _first_changed(lines, [hit_from_payload(str(p.id), p.payload or {}, 1.0) for p in points])


def _first_changed(lines: list[str], passages: list[SearchHit]) -> _NotSent:
    """The first line that whole_script does not get back, in the texts in which it has put the lines together that the
    splitter breaks after a semicolon."""
    found = (0, "")
    for spaced in script_places._fewer_blank_lines(script_places._joined(passages)):
        read = script_places._file_lines(script_places._mended(spaced), passages)
        found = max(found, next(((n, b or "") for n, (a, b) in enumerate(zip_longest(lines, read)) if a != b), (0, "")))
    return _NotSent(place=found[0] - _CODE_AT, read=found[1])


def _advice(line: str, number: int, read: str) -> str:
    """What a person can do about the member's line of a number that comes back as `read`."""
    if line.endswith(";") and read.startswith(line):
        return (f"line {number + 1} comes back behind the semicolon of line {number}: begin it in the same column as line {number}, "
                "or leave the script out")
    if read.endswith(";") and line.startswith(read):
        return f"line {number} comes back as two lines: put what stands behind its semicolon on a line of its own, or leave the script out"
    return f"line {number} does not come back as it is: write it in another way, or leave the script out"


def first_difference(raw: bytes, encoding: str, first: int, code: Sequence[str], added: Mapping[int, str],
                     numbered: bool, blanks: bytes = b" ") -> int | None:
    """The number of the first line of the member that the code is not equal to, or None. A line is equal when its bytes are
    those of the code line and, behind them, nothing but blanks or, in a numbered member, the number in columns 73 to 80.
    A line that was added stands for an empty one."""
    rows = [row.removesuffix(b"\r") for row in raw.removesuffix(_END_MARK).split(b"\n")]
    for number, row in enumerate(rows):
        place = number - first
        line = code[place] if 0 <= place < len(code) else ""
        kept = b"" if line and line == added.get(place) else line.encode(encoding)
        rest = row[len(kept):].strip(blanks)
        if not row.startswith(kept) or (rest and not (
                numbered and re.fullmatch(rb"[0-9]{8}", rest) and len(row.rstrip(b" ").decode(encoding)) == 80)):
            return number + 1
    return None if first + len(code) <= len(rows) else len(rows)


# ---- one member --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Entry:
    """What a person wrote about a script in the list."""

    title: str = ""
    purpose: str = ""
    language: ScriptLanguage | None = None
    read: str = ""  # _seen of the lines that every user may read


@dataclass
class Script:
    """What became of a member: what stands against it, or its document."""

    name: str
    against: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    path: str = ""
    document: bytes = b""

    def __str__(self) -> str:
        if self.against:
            return f"{self.name}: not ready: {'; '.join(self.against)}"
        return f"{self.name}: ready ({'; '.join(self.notes)}): {self.path}"


def _seen(lines: Iterable[str]) -> str:
    """Four characters that change with the lines, so that what a person decided holds for these lines and no others."""
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()[:4]


def _count(number: int, thing: str) -> str:
    return f"{number} {thing}{'' if number == 1 else 's'}"


def _language(text: str, entry: Entry, given: ScriptLanguage | None, script: Script) -> ScriptLanguage | None:
    found = language_of(text)
    if entry.language is not None:
        script.notes.append(f"{entry.language} by the list" + (
            f", though its form is that of {found}" if found not in (None, entry.language) else ""))
        return entry.language
    if given is not None and found in (None, given):
        script.notes.append(f"{given} by --language")
        return given
    if given is None and found is not None:
        script.notes.append(f"{found} by its form")
        return found
    script.against.append(("its language is not clear from its form" if found is None else f"its form is that of {found}, not {given}")
                          + f": write JCL, REXX, HLASM or C in {_ITS_LINE}")
    return None


def _document(title: str, purpose: str, language: ScriptLanguage, code: Sequence[str]) -> str:
    fence = "`" * max(3, 1 + max((len(run) for run in re.findall("`+", "\n".join(code))), default=0))
    return "\n".join((f"# {title}", "", f"## {purpose}", "", f"{fence}{language.lower()}", *code, fence, ""))


def _prepare(script: Script, raw: bytes, entry: Entry, given: ScriptLanguage | None, encoding: str, day: str, root: Path) -> None:
    """Fill in what becomes of one member. Everything that stands against it is said at once."""
    if len(raw) > MAX_MEMBER_BYTES:
        script.against.append(f"too long: {len(raw):,} bytes, and at most {script_places.SHELF_MAX_CHARS:,} characters are sent. {_DIVIDE}")
        return
    body = raw.removesuffix(_END_MARK)
    try:
        rows = [row.removesuffix("\r").rstrip(" ") for row in body.decode(encoding).split("\n")]
    except UnicodeDecodeError as exc:
        script.against.append(f"line {body.count(b'\n', 0, exc.start) + 1} is not {encoding} text: download the member as text, "
                              "or name its encoding (--encoding cp1252 or latin-1)")
        return
    filled = sum(1 for row in rows if row)
    numbers = sum(1 for row in rows if _NUMBERED_RE.fullmatch(row))
    numbered = 0 < numbers == filled
    if numbered:
        rows = [row[:72] for row in rows]
    if not "".join(rows).strip():
        script.against.append("it is empty")
        return
    language = _language("\n".join(rows), entry, given, script)
    blanks = " " if language == "JCL" else " \t"  # a tab at the end of a line of JCL can be data
    rows = [row.rstrip(blanks) for row in rows]
    held = [place for place, row in enumerate(rows) if row]
    if numbered:
        script.notes.append("sequence numbers left out")
    elif numbers:
        script.notes.append(f"columns 73 to 80 kept, a number stands there in {numbers} of {_count(filled, 'line')} only")
    if not entry.title or not entry.purpose:
        script.against.append(f"no title or no purpose yet: write both in {_ITS_LINE}")
    elif entry.title.casefold() == entry.purpose.casefold():
        script.against.append("its purpose repeats its title: say it in other words")
    if language is None:
        return
    if (personal := personal_lines(rows, language)) and entry.read != (seen := _seen(rows[n - 1] for n in personal)):
        lines, them = ("line", "it") if len(personal) == 1 else ("lines", "them")
        script.against.append(f"{lines} {', '.join(map(str, personal))} may show a user id or a password: take that out, or, if every user "
                              f"may read {them}, write {seen} in the last column of {_ITS_LINE}")
    word = "".join(_NATIONAL.get(char, char) for char in script.name)
    stem = re.sub(r"-{2,}", "-", f"SITE-{language}-{word}").strip("-")
    for what, words in (("title", entry.title), ("purpose", entry.purpose)):
        if what == "title" and "," in words:
            script.against.append("its title holds a comma, which separates the parts of a citation: write it without")
        elif _cite_drops(words, stem):
            script.against.append(f"its {what} would change in a citation: leave out page marks (p. 1), IBM form numbers and double blanks, "
                                  f"and keep to {CITE_TITLE_MAX_CHARS} characters")
    first, last = held[0], held[-1]
    code, empty = rows[first:last + 1], last + 1 - first - len(held)
    outside = first + len(rows) - last - 1 - body.endswith(b"\n")
    if outside and language == "JCL" and not code[-1].startswith(("//", "/*")):
        script.against.append(f"{_count(outside, 'empty line')} at its end may be data of its last DD statement: take them out")
    elif outside:
        script.notes.append(f"{_count(outside, 'empty line')} before or after it left out")
    folder = f"site/{script_places.SHELF_LABELS[language]}/{day}"
    path = root / folder / f"{stem}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    added: dict[int, str] = {}

    def _sent(lines: Sequence[str]) -> list[str]:
        path.write_text(_document(entry.title or script.name, entry.purpose or "Its purpose", language, lines),
                        encoding="utf-8", newline="")
        return sent_text(path, root).split("\n")[_CODE_AT:-1]

    try:
        try:
            sent = _sent(code)
        except _NotSent as exc:
            if exc.why or not empty:
                raise
            added = comment_lines(language, code, first)
            sent = _sent([added.get(place, line) for place, line in enumerate(code)])
    except _NotSent as exc:
        number = first + exc.place + 1
        if not exc.why and exc.place < 0:
            script.against.append("its title or its purpose does not come back as you wrote it: use letters, digits and blanks")
        else:
            script.against.append(exc.why.replace("{}", str(number)) or _advice("".join(code[exc.place:exc.place + 1]), number, exc.read))
        return
    if empty and not added:
        script.notes.append(f"{_count(empty, 'empty line')} kept")
    elif empty:
        script.notes.append("1 empty line is a comment line now" if empty == 1 else f"{empty} empty lines are comment lines now")
    changed = first_difference(raw, encoding, first, sent, added, numbered, blanks.encode())
    if changed is not None:
        script.against.append(f"line {changed} would not be sent as it was downloaded: leave the script out and report this")
    script.path, script.document = f"{READY}/{folder}/{stem}.md", path.read_bytes()


# ---- the folder --------------------------------------------------------------------------------


class Refused(Exception):
    """The run stops before anything is written; a fixed message."""


def read_list(text: str) -> dict[str, Entry]:
    """The entries of the list by member name. A line that begins with * is a remark."""
    entries: dict[str, Entry] = {}
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.startswith("*"):
            continue
        member, title, purpose, language, read, *more = [*(part.strip() for part in line.split("|")), "", "", "", ""]
        known = LANGUAGE_OF_TAG.get(language.casefold())
        if not member or any(more) or (language and known is None) or not re.fullmatch(r"(?:[0-9a-fA-F]{4})?", read):
            raise Refused(f"{LIST_NAME} line {number} is not member | title | purpose | JCL, REXX, HLASM or C | four characters")
        if member.upper() in entries:
            raise Refused(f"{LIST_NAME} line {number} is a second line for the same member")
        entries[member.upper()] = Entry(title, purpose, known, read.lower())
    return entries


def prepare(files: Mapping[str, bytes], *, language: ScriptLanguage | None = None, encoding: str = "utf-8",
            day: str | None = None) -> tuple[list[Script], dict[str, bytes]]:
    """What becomes of each member of a folder, and the files to write into it, by name. An earlier document that this run
    does not write again is named, never deleted."""
    earlier = {name for name in files if name.startswith(f"{READY}/")}
    days = {name.split("/")[3] for name in earlier if name.count("/") == 4} | ({day} if day else set())
    if len(days) > 1:
        raise Refused(f"the folder {READY} holds documents of another date ({', '.join(sorted(days))}): "
                      "leave --date out, or delete that folder first")
    try:
        text = files.get(LIST_NAME, b"").decode("utf-8-sig") or LIST_HEAD
    except UnicodeDecodeError:
        raise Refused(f"{LIST_NAME} is not UTF-8 text") from None
    entries = read_list(text)
    members: dict[str, list[str]] = {}
    for name in sorted(files.keys() - earlier - {LIST_NAME}):
        members.setdefault(PurePosixPath(name).stem.upper(), []).append(name)
    if not members:
        raise Refused("the folder holds no member")
    written: dict[str, bytes] = {}
    if new := members.keys() - entries.keys():
        text += "" if text.endswith("\n") else "\n"
        written[LIST_NAME] = (text + "".join(f"{member} |  |  |  |\n" for member in sorted(new))).encode()
    scripts = [Script(member) for member in members]
    with tempfile.TemporaryDirectory(prefix="approved-scripts-") as root:
        for script in scripts:
            names = members[script.name]
            if len(names) > 1:
                script.against.append(f"{len(names)} files have this name, their extensions aside: rename them")
                continue
            _prepare(script, files[names[0]], entries.get(script.name, Entry()), language, encoding,
                     day or next(iter(days), datetime.now(UTC).date().isoformat()), Path(root))
            if not script.against and script.path in written:
                script.against.append("another member gives a document of the same name: rename one")
            if not script.against:
                written[script.path] = script.document
    scripts += [Script(member, [f"it has a line in {LIST_NAME} and no file here"])
                for member in sorted(entries.keys() - members.keys())]
    scripts += [Script(name, ["it is from an earlier run, and no member is ready for it now: delete it here and in the corpus"])
                for name in sorted(earlier - written.keys())]
    return scripts, written


def _files(found: Iterable[tuple[str, int, bool, Callable[[], bytes]]]) -> dict[str, bytes]:
    """The files of a folder by name; of an earlier document the name alone. Names that begin with a dot are skipped."""
    files: dict[str, bytes] = {}
    size = 0
    for name, length, plain, read in found:
        if any(part.startswith(".") for part in name.split("/")):
            continue
        if name.startswith(f"{READY}/"):
            files[name] = b""
            continue
        if "/" in name or not plain:
            raise Refused(f"{name}: the folder holds members only, no links and no folder but {READY}")
        size += length
        if size > MAX_BYTES:
            raise Refused(f"the members are larger than {MAX_BYTES // MAX_MEMBER_BYTES} MiB: take only the scripts you approve")
        files[name] = read()
    return files


def _in_folder(folder: Path) -> Iterator[tuple[str, int, bool, Callable[[], bytes]]]:
    if not folder.is_dir():
        raise Refused("the folder does not exist")
    for path in folder.rglob("*"):
        if path.is_symlink() or not path.is_dir():
            yield (path.relative_to(folder).as_posix(), path.lstat().st_size, path.is_file() and not path.is_symlink(),
                   path.read_bytes)


def _in_archive(stream: IO[bytes]) -> Iterator[tuple[str, int, bool, Callable[[], bytes]]]:
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for item in archive:
            content = archive.extractfile(item) if item.isreg() else None
            if not item.isdir():
                yield item.name.removeprefix("./"), item.size, item.isreg(), content.read if content else bytes


def _save(folder: Path, files: Mapping[str, bytes]) -> None:
    for name, content in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_name(f".{path.name}.part")
        part.write_bytes(content)
        os.replace(part, path)


def _archive(files: Mapping[str, bytes], stream: IO[bytes]) -> None:
    with tarfile.open(fileobj=stream, mode="w|") as archive:
        for name, content in files.items():
            item = tarfile.TarInfo(name)
            item.size, item.mtime = len(content), int(time.time())
            archive.addfile(item, io.BytesIO(content))


def main(argv: Sequence[str] | None = None) -> int:
    def day(value: str) -> str:
        return date.fromisoformat(value).isoformat()

    def encoding(value: str) -> str:
        try:
            if b"\n ".decode(value) == "\n ":
                return value
        except (LookupError, UnicodeError):
            pass
        raise argparse.ArgumentTypeError(f"no encoding of a text file: {value}")

    parser = argparse.ArgumentParser(
        prog="python -m rosetta.tools.approved_scripts",
        description="Make the documents of approved scripts from plain members. The code is never changed.")
    parser.add_argument("folder", help='the folder of the members, or "-": a tar archive of it on standard input')
    parser.add_argument("--language", choices=tuple(script_places.SHELF_LABELS), type=str.upper,
                        help="the language of every member that the list gives none")
    parser.add_argument("--encoding", type=encoding, default="utf-8", help="of the members (default: utf-8)")
    parser.add_argument("--date", type=day, help="the date folder of the documents (default: that of the earlier run, or today)")
    args = parser.parse_args(argv)
    archive = args.folder == "-"
    out = sys.stderr if archive else sys.stdout
    scripts: list[Script] = []
    written: dict[str, bytes] = {}
    try:
        files = _files(_in_archive(sys.stdin.buffer) if archive else _in_folder(Path(args.folder)))
        scripts, written = prepare(files, language=args.language, encoding=args.encoding, day=args.date)
    except tarfile.TarError:
        print("approved_scripts: refused: standard input is not a whole tar archive", file=sys.stderr)
    except Refused as exc:
        print(f"approved_scripts: refused: {exc}", file=sys.stderr)
    if archive:
        _archive(written, sys.stdout.buffer)  # an empty archive for a refusal: the tar that reads it has no error of its own
    else:
        _save(Path(args.folder), written)
    if not scripts:
        return 2
    for script in scripts:
        print(script, file=out)
    ready = sum(1 for script in scripts if not script.against)
    print(f"{ready} of {len(scripts)} ready. " + (
        f"Copy {READY}/site into the corpus root and run an ordinary ingest." if ready == len(scripts)
        else f"Do what the other lines say, in {LIST_NAME} or in the member, and run this again."), file=out)
    return 0 if ready == len(scripts) else 1


if __name__ == "__main__":
    raise SystemExit(main())
