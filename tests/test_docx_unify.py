"""docx_unify, one behaviour at a time: each extraction rule, the roles file, render and the word
check, refusals, settings, determinism, and the tool's boundaries. Every document here is written by
the test (tests/helpers_docx_gen.py); no site or vendor text. What render writes is read back by the
ingest reader and its chunker themselves."""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from rosetta.agent.cites import _GENERIC_STEM_LED_RE
from rosetta.ingest import run_ingest
from rosetta.ingest.chunk import make_chunks
from rosetta.ingest.classify import TABLE_ROW_START_RE
from rosetta.ingest.ibm_pdf import sanitize_keeping_tags
from rosetta.ingest.text_doc import markdown_lines, read_text_document, text_document
from rosetta.retrieve.query import format_citation
from rosetta.tools import text_to_pdf
from rosetta.tools.docx_unify import extract as ex
from rosetta.tools.docx_unify import numbering as nb
from rosetta.tools.docx_unify import structure, unified
from rosetta.tools.docx_unify.cli import main as cli
from tests.helpers_docx_gen import (
    FAMILIES,
    REL,
    XML,
    build,
    content_types,
    package,
    part,
    picture,
    styles_xml,
    table,
    textbox,
)
from tests.helpers_docx_oracle import run_pipeline
from tests.helpers_ingest_local import PointStore

SRC = Path(__file__).resolve().parents[1] / "src"
_HEADING, _TITLE = '<w:pStyle w:val="Heading1"/>', '<w:pStyle w:val="Title"/>'
_BR = "<w:r><w:br/></w:r>"
_TICKS, _HE, _BS = chr(96) * 3, "שלב", "\\"
_LS, _PS, _NEL = chr(0x2028), chr(0x2029), chr(0x85)
_ZW, _BOM, _RLI, _PDI, _LRE, _PDF, _DEL = (chr(c) for c in (0x200B, 0xFEFF, 0x2067, 0x2069, 0x202A, 0x202C, 0x7F))
_LRM, _RLM, _ALM = _KEPT_MARKS = chr(0x200E), chr(0x200F), chr(0x61C)


# ---- the XML of a document
def r(text: str, rpr: str = "") -> str:
    return f'<w:r>{f"<w:rPr>{rpr}</w:rPr>" if rpr else ""}<w:t xml:space="preserve">{text}</w:t></w:r>'


def p(inner: str, ppr: str = "") -> str:
    return f'<w:p>{f"<w:pPr>{ppr}</w:pPr>" if ppr else ""}{inner}</w:p>'


def ps(*texts_: str) -> str:
    return "".join(p(r(escape(x).replace("\r", "&#13;"))) for x in texts_)


def item(content: str, level: int = 0, nid: int = 1) -> str:
    """A list paragraph: a text, or runs."""
    return p(content if content.startswith("<w:") or not content else r(content),
             f'<w:numPr><w:ilvl w:val="{level}"/><w:numId w:val="{nid}"/></w:numPr>')


def lvl(level: int = 0, fmt: str = "decimal", text: str = "%1.", start: int = 1, extra: str = "") -> str:
    return (f'<w:lvl w:ilvl="{level}"><w:start w:val="{start}"/><w:numFmt w:val="{fmt}"/>{extra}'
            f'<w:lvlText w:val="{text}"/></w:lvl>')


def num(nid: int = 1, level: int = 0, override: str = "") -> str:
    """A list of the one abstract list, with what it overrides of a level."""
    inner = f'<w:lvlOverride w:ilvl="{level}">{override}</w:lvlOverride>' if override else ""
    return f'<w:num w:numId="{nid}"><w:abstractNumId w:val="0"/>{inner}</w:num>'


def start_at(value: int) -> str:
    return f'<w:startOverride w:val="{value}"/>'


def numbering(*nums: str, levels: str = lvl()) -> str:
    return part("numbering", f'<w:abstractNum w:abstractNumId="0">{levels}</w:abstractNum>' + "".join(nums or [num()]))


def notes(*bodies: str, tag: str = "footnote") -> str:
    return part(tag + "s", "".join(f'<w:{tag} w:id="{k}">{body}</w:{tag}>' for k, body in enumerate(bodies, 1)))


def refer(k: int = 1, tag: str = "footnote") -> str:
    return f'<w:r><w:{tag}Reference w:id="{k}"/></w:r>'


def props(*pairs: tuple[str, str]) -> dict[str, str | bytes]:
    """The custom properties part, as package() takes it: (name, a text or the XML of a value)."""
    return {"docProps/custom.xml": (
        XML + '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/custom-properties" '
        'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">' + "".join(
            f'<property fmtid="{{D5CDD505-2E9C-101B-9397-08002B2CF9AE}}" pid="{n}" name="{name}">'
            + (value if value.startswith("<vt:") else f"<vt:lpwstr>{escape(value)}</vt:lpwstr>") + "</property>"
            for n, (name, value) in enumerate(pairs, 2)) + "</Properties>")}


def core(**values: str) -> dict[str, str | bytes]:
    """The core properties part, as package() takes it."""
    return {"docProps/core.xml": (
        XML + '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Runbook</dc:title>' + "".join(
            f"<{tag}>{v}</{tag}>" for tag, v in ((("dc:" if k == "creator" else "cp:") + k, v) for k, v in values.items()))
        + "</cp:coreProperties>")}


def control(inner: str, properties: str) -> str:
    return f"<w:sdt><w:sdtPr>{properties}</w:sdtPr><w:sdtContent>{inner}</w:sdtContent></w:sdt>"


def _fld(kind: str, inner: str = "") -> str:
    return f'<w:r><w:fldChar w:fldCharType="{kind}">{inner}</w:fldChar></w:r>'


def _instr(text: str) -> str:
    return f'<w:r><w:instrText xml:space="preserve">{text}</w:instrText></w:r>'


def field(instruction: str, shown: str | None = None, data: str = "") -> str:
    """One complex field; its result runs, when it has a result."""
    return _fld("begin", data) + _instr(instruction) + (_fld("separate") + shown if shown is not None else "") + _fld("end")


def simple(instruction: str, shown: str = "") -> str:
    return f'<w:fldSimple w:instr="{instruction}">{r(shown) if shown else ""}</w:fldSimple>'


_IMAGE: dict[str, Any] = {"rels": [("rIdImg1", REL + "image", "media/image1.png")], "media": 1}
_PICTURE = picture(1, "rIdImg1", "Tk panel")
_SYMBOL = '<w:r><w:sym w:font="Wingdings" w:char="F0E0"/></w:r>'
_PLACEHOLDER = control(r("Click here to enter text."), "<w:showingPlcHdr/>")


# ---- the tool's steps
def extracted(tmp_path: Path, body: str, **parts: Any) -> dict[str, Any]:
    return ex.extract(package(tmp_path / "t.docx", body, **parts), chrome_patterns=[r"page\s*\d+"])


def texts(doc: dict[str, Any], *where: str) -> list[str]:
    return [x["text"] for x in doc["lines"] if x["where"] in (where or ("body",)) and x["kind"] == "p"]


def placed(doc: dict[str, Any]) -> list[tuple[str, str]]:
    return [(x["where"], x["text"]) for x in doc["lines"]]


def labels(tmp_path: Path, numbers: str, levels: list[int], lists: list[int] | None = None) -> str:
    """The label of each item, at these levels of these lists: as printed, or why it is not."""
    body = "".join(item("Tk item", level, nid) for level, nid in zip(levels, lists or [1] * len(levels), strict=True))
    return " ".join(f"{x['num_label']}{x['num_unrendered'] or ''}" for x in extracted(tmp_path, body, numbering=numbers)["lines"])


def _render(tmp_path: Path, body: str, **parts: Any) -> dict[str, Any]:
    """The four commands on in.docx, their files in out/."""
    return run_pipeline(package(tmp_path / "in.docx", body, **parts), tmp_path / "out", "SITE-TEST-01")


def _proposed(tmp_path: Path, docx: Path, *options: str) -> tuple[Path, Path]:
    """extract and propose; the lines file and the roles file."""
    lines, roles = tmp_path / f"{docx.stem}.lines.json", tmp_path / f"{docx.stem}.roles.txt"
    assert cli(["extract", str(docx), "--out", str(lines), "--replace", *options]) == 0
    assert cli(["propose", str(lines), "--out", str(roles), "--replace", *options]) == 0
    return lines, roles


def _argv(command: str, lines: Path, roles: Path, *more: str, doc_id: str = "SITE-TEST-01") -> list[str]:
    """render into, or check in, the folder of the lines file."""
    if command == "check":
        return ["check", str(lines.parent / f"{doc_id}.md"), "--lines", str(lines), "--roles", str(roles)]
    return ["render", str(lines), "--roles", str(roles), "--doc-id", doc_id, "--out-dir", str(lines.parent), *more]


def _receipt(capsys, argv: list[str], code: int = 0) -> dict[str, Any]:
    capsys.readouterr()
    assert cli(argv) == code
    return json.loads(capsys.readouterr().out)


def _refused(capsys, argv: list[str]) -> str:
    capsys.readouterr()
    assert cli(argv) == 2
    return capsys.readouterr().err


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _line(doc: dict[str, Any], text: str) -> dict[str, Any]:
    return next(x for x in doc["lines"] if x.get("text") == text)


def _correct(roles_file: Path, line: dict[str, Any], role: str) -> str:
    """A person gives a line that was proposed as plain text another role; the file's new text."""
    text, old = roles_file.read_text(encoding="utf-8"), f"{line['n']} {line['key']} TEXT explicit plain text"
    assert old in text
    text = text.replace(old, f"{line['n']} {line['key']} {role} explicit person")
    roles_file.write_text(text, encoding="utf-8")
    return text


def _roles_in(roles_file: Path, lines_file: Path) -> dict[int, Any]:
    return unified.parse_roles(roles_file.read_text(encoding="utf-8"), _load(lines_file), roles_file.name)


def by_person(doc: dict[str, Any], first: str, *rest: str) -> dict[int, Any]:
    """Roles a person set: the first body line's, then these in turn."""
    turn = itertools.chain([first], itertools.cycle(rest or [first]))
    return {x["n"]: ("TEXT" if x["where"] in ex.MARGINAL else next(turn), "person", True) for x in doc["lines"]}


def rendered(doc: dict[str, Any], roles: dict[int, Any], **fields: str) -> tuple[str, dict[str, Any]]:
    """The Markdown, which passes the word check, and the report."""
    markdown = unified.render(doc, roles, "SITE-TEST-01", fields)
    check = unified.word_check(markdown, "SITE-TEST-01.md", doc, roles)
    assert check["result"] == "pass", check
    return markdown, unified.report(doc, roles, "SITE-TEST-01", check, [])


# ---- the ingest reader
def _reads(markdown: str) -> list[tuple[str, str]]:
    """Each line as the reader stores it, and what it takes it for."""
    lines = sanitize_keeping_tags(markdown).splitlines()
    return [(text, "heading" if heading else "row" if TABLE_ROW_START_RE.match(line) else "line")
            for line, (text, heading) in zip(lines, markdown_lines(lines), strict=True)]


def _split_reads(markdown: str) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """The reads of the header block's optional lines and of the body, blank lines left out. The
    reader must see exactly the lines render wrote: no line end inside a line."""
    written, reads = markdown.rstrip("\n").split("\n"), _reads(markdown)
    assert len(reads) == len(written), "a character inside a line ends it for the reader"
    end = written.index("")
    return reads[7:end], [x for x in reads[end:] if x[0]]


def _header(markdown: str) -> dict[str, str]:
    """The header block's fields as ingest stores them."""
    return dict(text_document(markdown.encode(), Path("SITE-TEST-01.md")).parsed.header_fields)


def _stored(markdown: str) -> list[str]:
    """The lines ingest stores: the reader's pages through the chunker."""
    text = text_document(markdown.encode(), Path("SITE-TEST-01.md"))
    return [line for chunk in make_chunks(text.parsed, list(text.page_texts), None)
            for line in chunk.text.split("\n") if line.strip()]


# ---- extraction rules: no silent loss, nothing invented
def _styles(*more: tuple[str, str, str]) -> str:
    """The generator's styles and these: (style id, name, the rest)."""
    return styles_xml().replace("</w:styles>", "".join(
        f'<w:style w:type="paragraph" w:styleId="{sid}"><w:name w:val="{name}"/>{rest}</w:style>'
        for sid, name, rest in more) + "</w:styles>")


def test_runs_split_inside_words_join_into_one_line(tmp_path: Path) -> None:
    body = p(r("Rest") + '<w:proofErr w:type="spellStart"/>' + r("art the sche") + r("duler"))
    assert texts(extracted(tmp_path, body)) == ["Restart the scheduler"]


def test_heading_level_follows_the_based_on_chain_and_the_style_name_not_its_id(tmp_path: Path) -> None:
    styles = _styles(("ProcHead", "Proc Head", '<w:basedOn w:val="Heading2"/>'), ("1", "heading 1", ""))
    body = "".join(p(r("Tk heading"), f'<w:pStyle w:val="{sid}"/>') for sid in ("ProcHead", "1", "berschrift1"))
    got = [(x["heading_level"], x["heading_signal"]) for x in extracted(tmp_path, body, styles=styles)["lines"]]
    assert got == [(2, "based_on_style"), (1, "heading_style"), (1, "heading_style")]


def test_numbering_restarts_with_a_start_override_and_continues_without_one(tmp_path: Path) -> None:
    nums = numbering(num(1), num(2, override=start_at(1)), num(3))
    assert labels(tmp_path, nums, [0] * 5, [1, 1, 2, 2, 3]) == "1. 2. 1. 2. 3."


def test_numbering_inherited_from_the_paragraph_style(tmp_path: Path) -> None:
    styles = _styles(("Step", "Step", '<w:pPr><w:numPr><w:numId w:val="1"/></w:numPr></w:pPr>'))
    doc = extracted(tmp_path, p(r("one"), '<w:pStyle w:val="Step"/>') * 2, styles=styles, numbering=numbering())
    assert [(x["num_label"], x["num_from_style"]) for x in doc["lines"]] == [("1.", True), ("2.", True)]


def test_hebrew_numerals_print_only_the_values_the_standard_settles(tmp_path: Path) -> None:
    """hebrew1 (ECMA-376 17.18.59): 11 (an example writes it, tens letter then ones letter), 15
    and 16 (step 3) print; 12 to 14 (no example writes them) and 17 (the enumeration example writes
    it with the ones letter first, against the steps) are list items with no number, flagged."""
    out = "hebrew1_out_of_range"
    assert labels(tmp_path, numbering(levels=lvl(fmt="hebrew1", start=11)), [0] * 7).split(" ") == [
        "יא.", out, out, out, "טו.", "טז.", out]


def test_merged_and_nested_tables_keep_every_cell(tmp_path: Path) -> None:
    inner = table([[p(r("a")), p(r("b"))], [p(r("c")), p(r("d"))]])
    wide = table([[p(r("wide"))], [p(r("x")), p(r("y"))]])
    wide = wide.replace("<w:tcPr/>", '<w:tcPr><w:gridSpan w:val="2"/></w:tcPr>', 1)
    first, second = extracted(tmp_path, table([[p(r("Step")), p(r("Action"))], [p(r("1")), inner + p(r("after"))]]) + wide)["lines"]
    assert (first["rows"], first["nested"]) == ([["Step", "Action"], ["1", "a\nb\nc\nd\nafter"]], 1)
    assert (second["rows"], second["merged"]) == ([["wide"], ["x", "y"]], True)


def test_a_text_box_is_read_once_and_its_fallback_copy_is_counted(tmp_path: Path) -> None:
    doc = extracted(tmp_path, p(textbox(p(r("CAUTION: keep the door shut")))) + p(r("Body text")))
    assert placed(doc) == [("textbox", "CAUTION: keep the door shut"), ("body", "Body text")]
    assert doc["counts"]["dropped"]["fallback_copies"] == 1


def _change(kind: str, inner: str = "") -> str:
    return f'<w:{kind} w:id="1" w:author="x">{inner}</w:{kind}>'


_MARK_DELETED = f"<w:rPr>{_change('del')}</w:rPr>"


def test_tracked_changes_carry_the_accepted_state_and_are_counted(tmp_path: Path) -> None:
    """Pending tracked changes are never silently merged."""
    body = p(r("Mount the ") + _change("ins", r("spare ")) + _change("del", "<w:r><w:delText>OLDWORD </w:delText></w:r>") + r("volume"))
    body += p(_change("moveFrom", r("MOVEDAWAY"))) + p(_change("moveTo", r("Moved here")))
    doc = extracted(tmp_path, body + p(r("First half"), _MARK_DELETED) + p(r(" second half")))
    assert texts(doc) == ["Mount the spare volume", "Moved here", "First half second half"]
    counts = doc["counts"]
    assert counts["tracked_changes"] == {"deleted_paragraph_marks": 1, "deletions": 1, "insertions": 1, "moves": 1}
    assert counts["dropped"]["deleted_runs"] == counts["dropped"]["moved_from_runs"] == 1


def test_a_deleted_paragraph_mark_on_a_storys_last_paragraph_keeps_its_text(tmp_path: Path) -> None:
    cell = table([[p(r("first cell")) + p(r("last words of the cell"), _MARK_DELETED)]])
    doc = extracted(tmp_path, p(r("Before")) + cell + p(r("End of the story"), _MARK_DELETED))
    assert [x.get("rows") or x["text"] for x in doc["lines"]] == [
        "Before", [["first cell\nlast words of the cell"]], "End of the story"]
    assert doc["counts"]["census"]["balanced"]


def test_hidden_text_symbols_and_placeholders_are_dropped_and_counted(tmp_path: Path) -> None:
    doc = extracted(tmp_path, p(r("Visible ") + r("HIDDENWORD ", "<w:vanish/>") + _SYMBOL + r("text")) + p(_PLACEHOLDER))
    assert texts(doc) == ["Visible text"]
    dropped = doc["counts"]["dropped"]
    assert (dropped["hidden_runs"], dropped["symbol_characters"], dropped["placeholder_text"]) == (1, 1, 1)


def test_images_with_and_without_alternative_text_are_counted_and_kept_in_place(tmp_path: Path) -> None:
    """An image is never silently dropped."""
    doc = extracted(tmp_path, p(r("Compare") + _PICTURE) + p(picture(2, "rIdImg1", None)), **_IMAGE)
    assert [x["images"] for x in doc["lines"]] == [["Tk panel"], [None]]
    assert doc["counts"]["images"] == {"total": 2, "with_text": 1, "without_text": 1}


def test_header_and_footer_lines_are_carried_and_page_numbers_dropped(tmp_path: Path) -> None:
    footer = part("ftr", p(r("Page ") + simple(" PAGE ", "1")) + p(r("Owner: storage team")))
    doc = extracted(tmp_path, p(r("Body")), header=part("hdr", p(r("Tape pool runbook\tOPS-TAPE-0031"))), footer=footer,
                    extra={"word/footer2.xml": footer}, rels=[("rIdF2", REL + "footer", "footer2.xml")])
    assert placed(doc) == [("header", "Tape pool runbook"), ("header", "OPS-TAPE-0031"),
                           ("footer", "Owner: storage team"), ("body", "Body")]
    dropped = doc["counts"]["dropped"]
    assert (dropped["header_footer_pattern"], dropped["header_footer_repeats"]) == (2, 1)


def test_a_running_head_field_ends_at_every_line_end_and_cell_paragraph(tmp_path: Path) -> None:
    """A field of a running head is the text between tabs, line ends (a line break, a carriage
    return, U+0085, U+2028, U+2029) and the paragraphs of a cell: never two fields joined."""
    header = p(r(f"Tk a{_LS}Tk b&#13;Tk c") + _BR + r(" Tk d ")) + table([[ps("Tk e", "Tk f"), ps("Tk g")]])
    doc = extracted(tmp_path, p(r("Tk body")), header=part("hdr", header))
    assert texts(doc, "header") == [f"Tk {x}" for x in "abcdefg"]
    assert doc["counts"]["census"]["changed_blanks"] == {"header_value_edge_blanks_dropped": 1}


def test_running_heads_and_properties_are_written_collapsed_and_counted(tmp_path: Path) -> None:
    """The parts of a property of several parts stay apart."""
    several = '<vt:vector size="2" baseType="lpwstr"><vt:lpwstr>Tk one</vt:lpwstr><vt:lpwstr>Tk two</vt:lpwstr></vt:vector>'
    doc = extracted(tmp_path, p(r("Tk body")), header=part("hdr", p(r("Tk  head"))),
                    extra=props(("Tk prop", "Tk  a\xa0b"), ("Tk list", several)))
    assert texts(doc, "header", "property") == ["Tk a b", "Tk one Tk two", "Tk head"]
    assert doc["counts"]["census"]["changed_blanks"] == {"property_blanks_collapsed": 1, "running_head_blanks_collapsed": 1}


def test_footnote_bodies_follow_the_line_that_refers_to_them(tmp_path: Path) -> None:
    separator = '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
    parts = notes(p(r("Classes are in the storage register.")), p(r("Never referenced."))).replace("<w:footnote ", separator + "<w:footnote ", 1)
    doc = extracted(tmp_path, p(r("Release class B members") + refer(1)) + p(r("Next step")), footnotes=parts)
    assert [(x["where"], x["text"], x["notes"], x.get("note")) for x in doc["lines"]] == [
        ("body", "Release class B members", [1], None),
        ("footnote", "Classes are in the storage register.", [], 1), ("body", "Next step", [], None)]
    assert doc["counts"]["dropped"]["unreferenced_footnotes"] == 1


def test_comments_are_counted_and_never_merged(tmp_path: Path) -> None:
    doc = extracted(tmp_path, p(r("Step text") + refer(1, "comment")), comments=notes(p(r("COMMENTWORD check this")), tag="comment"))
    assert texts(doc) == ["Step text"]
    assert doc["counts"]["dropped"]["comments"] == 1
    assert "COMMENTWORD" not in json.dumps(doc)


# ---- render and the word check
def test_a_hebrew_line_with_identifiers_round_trips_exactly(tmp_path: Path) -> None:
    """Right-to-left text is never silently corrupted: the logical-order source text is the text
    of the line in the unified document, byte for byte."""
    pieces = ["הרץ את הפקודה ", "HX107 STOP HALDEN", " ובדוק שהתקבל קוד ", "0 (RC=0)", " בלוח ", "P107", "."]
    run = _render(tmp_path, p(r("נוהל גיבוי", "<w:rtl/>"), _HEADING + "<w:bidi/>")
                  + p("".join(r(x, "" if x.isascii() else "<w:rtl/>") for x in pieces), "<w:bidi/>"))
    assert run["codes"] == [0, 0, 0, 0]
    assert run["doc"]["lines"][1]["text"] == "".join(pieces)
    assert "".join(pieces) in run["markdown"].split("\n")
    assert run["report"]["right_to_left_lines"] == 2


def test_the_unified_form_is_the_documented_header_block_and_closed_scaffolding_only(tmp_path: Path, capsys) -> None:
    """docs/install_and_ops.md, the unified form: the title line; three lines of 'Label: value' fields
    joined by three blanks in a fixed order; the Version line; two English lines; the optional
    Property, Header and Footer lines; one blank line; the body. A field comes from an option or the
    settings, never from the document's text; one not given is 'not stated'; no value is escaped: one
    that cannot be written as it is, is refused."""
    docx = package(tmp_path / "in.docx",
                   p(r("Scheduler runbook"), _TITLE) + p(r("Restart the scheduler"), _HEADING)
                   + p(r("Warning: never twice. Owner: Shift Operations; review 2026-03-14")) + item("Open the console") + item(picture(1, "rIdImg1", None))
                   + table([[p(r("Step")), p(r("Check"))], [p(r("1")), p(r("Status is A|B"))]]),
                   numbering=numbering(), extra=props(("Tk prop", "Tk value")),
                   header=part("hdr", p(r("Tk head"))), footer=part("ftr", p(r("Tk foot"))), **_IMAGE)
    site = tmp_path / "s.json"
    site.write_text(json.dumps({"header_defaults": {"area": "batch"}}), encoding="utf-8")
    lines, roles = _proposed(tmp_path, docx)
    argv = [*_argv("render", lines, roles), "--settings", str(site), "--kind", "runbook", "--owner", "Tk owner, ops",
            "--status", "current", "--review-by", "2027-01-31"]
    assert cli(argv) == 0
    assert (tmp_path / "SITE-TEST-01.md").read_text(encoding="utf-8") == (
        "# Scheduler runbook\n"
        "Document: SITE-TEST-01   Kind: runbook   Area: batch\n"
        "Audience: not stated   Owner: Tk owner, ops   Status: current\n"
        "Reviewed: not stated   Review by: 2027-01-31   Source: in.docx, "
        f"sha256 {hashlib.sha256(docx.read_bytes()).hexdigest()}, migrated not stated\n"
        "Version: not stated\nEnglish title: not stated\nEnglish summary: not stated\n"
        "Property Tk prop: Tk value\nHeader: Tk head\nFooter: Tk foot\n\n"
        "## Restart the scheduler\n\nWarning: never twice. Owner: Shift Operations; review 2026-03-14\n\n1. Open the console\n\n"
        f"2. {unified.IMAGE_NO_TEXT}\n\n| Step | Check |\n\n| 1 | Status is A\\|B |\n")
    report = _load(tmp_path / "SITE-TEST-01.report.json")
    assert report["image_only_lines"] == [8] and "image_only_lines" in report["needs_person_because"]
    for option, value, reason in (("--status", "maybe", "field status"), ("--kind", "memo", "field kind"),
                                  ("--reviewed", "14/03/2026", "field reviewed"), ("--owner", "a   b", "field owner"),
                                  ("--doc-id", "SITE", "doc id must")):
        assert reason in _refused(capsys, [*argv, "--replace", option, value])


_VALUES = ["צוות RUN JOB1 עכשיו", f"\\# Tk | {_TICKS} ~~~ > x", "Tk: ops:", "x" * 200,
           f"צוות{_RLM} RUN{_LRM} x{_ALM} ops"]


def test_every_header_field_value_comes_back_as_it_was_given(tmp_path: Path) -> None:
    """Read back by the reader, or refused with a fixed message: never written differently."""
    doc = extracted(tmp_path, p(r("Tk Backup"), _TITLE) + p(r("Tk body")))
    names = ("area", "audience", "owner", "english_title", "english_summary")
    for values in (*(_VALUES[k:] + _VALUES[:k] for k in range(5)), ["Tk  ops"] * 5):
        for name, value in zip(names, values, strict=True):
            unified.check_field(name, value)
        fields = _header(rendered(doc, by_person(doc, "TITLE", "TEXT"), **dict(zip(names, values, strict=True)))[0])
        assert [fields["header_" + name] for name in names] == values


@pytest.mark.parametrize("value", ["Tk   ops", "x" * 201, "", " Tk", "Tk ", "Tk\xa0ops", f"Tk{_ZW}ops", _RLM + _LRM, _ALM])
def test_a_header_field_value_the_block_cannot_hold_as_it_is_is_refused(value: str) -> None:
    with pytest.raises(ex.Refused) as refusal:
        unified.check_field("owner", value)
    assert "header field owner" in str(refusal.value) and (not value.strip() or value not in str(refusal.value))


@pytest.mark.parametrize(("values", "written", "changed"), [
    ([*_VALUES, "y" * 513], [*_VALUES, "y" * 513], False),
    (["Tk  ops", "Tk\xa0\xa0a", "Tk   b"], ["Tk ops", "Tk a", "Tk b"], True),
    ([" Tk ", ""], ["Tk"], False),
], ids=["as written", "blanks inside", "blanks at the ends"])
def test_every_header_block_value_from_the_document_comes_back_or_is_flagged(
        values: list[str], written: list[str], changed: bool, tmp_path: Path) -> None:
    """A running head, running foot or document property is written as the document holds it and read
    back as written, or the document is flagged (blanks inside it changed): never a silently different
    value. Blanks at either end of a value are dropped and counted."""
    run = _render(tmp_path, p(r("Tk Backup"), _TITLE) + p(r("Tk body")), extra=props(*((f"Tk {k}", x) for k, x in enumerate(values))),
                  header=part("hdr", ps(*values)), footer=part("ftr", ps(*values)))
    assert run["codes"] == [0, 0, 0, 0]
    assert _split_reads(run["markdown"])[0] == [
        (label + x, "line") for form in ("Property Tk {}: ", "Header: ", "Footer: ")
        for label, x in ((form.format(k), x) for k, x in enumerate(written))]
    assert _header(run["markdown"])["header_owner"] == "not stated"
    assert ("header_block_value_changed" in run["report"]["needs_person_because"]) == changed
    assert run["report"]["changed_blanks"].get("header_value_edge_blanks_dropped", 0) == 3 * (" Tk " in values)


@pytest.mark.parametrize(("name", "refused"), [("Tk prop", False), (" Tk  prop", False), ("Tk: prop", True), ("Tk prop:", True)])
def test_a_property_name_the_block_cannot_write_as_a_label_is_refused(name: str, refused: bool, tmp_path: Path) -> None:
    doc = extracted(tmp_path, p(r("Tk body")), extra=props((name, "Tk value")))
    if not refused:
        assert _split_reads(rendered(doc, by_person(doc, "TEXT"))[0])[0] == [("Property Tk prop: Tk value", "line")]
        return
    with pytest.raises(ex.Refused, match="document property's name") as refusal:
        unified.render(doc, by_person(doc, "TEXT"), "SITE-TEST-01", {})
    assert "Tk" not in str(refusal.value)


def test_a_source_file_name_the_block_cannot_hold_is_refused(tmp_path: Path) -> None:
    doc = extracted(tmp_path, p(r("Tk body")))
    for name in ("a   b.docx", "a, sha256 b.docx", "a, migrated b.docx"):
        doc["source"]["name"] = name
        with pytest.raises(ex.Refused, match="source file name"):
            unified.render(doc, by_person(doc, "TEXT"), "SITE-TEST-01", {})


def test_render_again_gives_an_owner_only_document_and_report_the_shared_mode_and_reads_unchanged(
        tmp_path: Path, capsys) -> None:
    """A document and report an earlier version left owner-only: the next render with the same
    content changes no byte and leaves both readable by the ingest's user (umask 022: 0644); a
    render after that finds them right and does not write them."""
    lines, roles = _proposed(tmp_path, package(tmp_path / "in.docx", p(r("Restart the scheduler")), core_title="Runbook"))
    files = tmp_path / "SITE-TEST-01.md", tmp_path / "SITE-TEST-01.report.json"
    before = os.umask(0o022)
    try:
        assert cli(_argv("render", lines, roles)) == 0
        written = [f.read_bytes() for f in files]
        for f in files:
            f.chmod(0o600)
        assert _receipt(capsys, _argv("render", lines, roles))["state"] == "unchanged"
        assert [f.read_bytes() for f in files] == written
        assert [stat.S_IMODE(f.stat().st_mode) for f in files] == [0o644, 0o644]
        kept = [(f.stat().st_ino, f.stat().st_mtime_ns) for f in files]
        assert cli(_argv("render", lines, roles)) == 0  # a third render: the files are right and left untouched
    finally:
        os.umask(before)
    assert [(f.stat().st_ino, f.stat().st_mtime_ns) for f in files] == kept


_NONE = ("not stated", "none", None, None, 0)


@pytest.mark.parametrize(("custom", "values", "given", "options", "owner", "version"), [
    ([("Tk other", "Tk x"), ("בעלים", "צוות אחסון"), ("גרסה", "3.2")], {"version": "9"}, {}, [],
     ("צוות אחסון", "property", 3, "custom", 0), ("3.2", "property", 3, "custom", 0)),
    ([], {"creator": "Tk Author", "version": "9"}, {}, [], _NONE, ("9", "property", 5, "core", 0)),
    ([("Owner", "x" * 201)], {"lastModifiedBy": "Tk Saver"}, {"header_properties": {"owner": ["Owner", "core:lastModifiedBy"]}}, [],
     ("Tk Saver", "property", 2, "core", 1), _NONE),
    ([("OWNER", "Tk team")], {}, {"header_defaults": {"owner": "Tk default team"}}, [], ("Tk team", "property", 1, "custom", 0), _NONE),
    ([("OWNER", "Tk team")], {}, {}, ["--owner", "Tk option team"], ("Tk option team", "flag", 1, "custom", 0), _NONE),
], ids=["custom before core", "core", "an unusable value is passed over", "before the defaults", "after the option"])
def test_a_field_comes_from_the_first_mapped_property_the_document_holds_and_the_report_says_which(
        custom, values, given, options, owner, version, tmp_path: Path) -> None:
    """A property never overrides the option and overrides header_defaults. The report names the list
    position and kind, never the property's name; the author is not on the default list."""
    docx = package(tmp_path / "in.docx", p(r("Tk body")), extra={**core(**values), **(props(*custom) if custom else {})})
    site = tmp_path / "s.json"
    site.write_text(json.dumps(given), encoding="utf-8")
    lines, roles = _proposed(tmp_path, docx, "--settings", str(site))
    assert cli([*_argv("render", lines, roles), "--settings", str(site), *options]) == 0
    fields = _header((tmp_path / "SITE-TEST-01.md").read_text(encoding="utf-8"))
    came = _load(tmp_path / "SITE-TEST-01.report.json")["header_from"]
    assert [(fields["header_" + name], *(came[name][k] for k in ("from", "position", "kind", "unusable")))
            for name in ("owner", "version")] == [owner, version]


def test_the_lines_file_keeps_only_the_core_properties_the_mapping_names(tmp_path: Path) -> None:
    """Who made or last saved the file is a person's name: with the default mapping (core:version
    only) the lines file holds the version and neither name."""
    docx = package(tmp_path / "in.docx", p(r("Tk body")), extra=core(creator="Tk Author", lastModifiedBy="Tk Saver", version="9"))
    lines, _ = _proposed(tmp_path, docx)
    assert _load(lines)["core_properties"] == {"version": "9"}
    assert not re.search("Tk Author|Tk Saver", lines.read_text(encoding="utf-8"))


def test_the_check_names_missing_and_extra_words_by_line_number_only(tmp_path: Path, capsys) -> None:
    run = _render(tmp_path, ps("Alpha bravo charlie", "Delta echo foxtrot"), core_title="Phonetic test")
    argv = _argv("check", tmp_path / "out" / "in.lines.json", tmp_path / "out" / "in.roles.txt")
    md, original = Path(argv[1]), run["markdown"]
    for changed, missing_at, extra_at, block in (
        (original.replace("bravo ", ""), [2], [], []),
        (original.replace("Delta", "Delta golf"), [], [11], []),
        (original.replace("Alpha bravo charlie", "Alpha charlie").replace("Delta", "bravo Delta"), [2], [9], []),
        (original.replace("sha256 " + run["doc"]["source"]["sha256"], "sha256 " + "0" * 64), [], [], [4]),
    ):
        md.write_text(changed, encoding="utf-8")
        receipt = _receipt(capsys, argv, 1)
        assert (receipt["result"], receipt["missing_at_source_lines"], receipt["extra_at_markdown_lines"],
                receipt["header_block_problems_at_markdown_lines"]) == ("fail", missing_at, extra_at, block)
        assert not re.search("bravo|golf|Delta", json.dumps(receipt))


@pytest.mark.parametrize(("source", "edited"), [
    ("Edit SYS1.PARMLIB(IEASYS00) first", "Edit SYS1.PARMLIB(IEASYS01) first"),
    ("Edit SYS1.PARMLIB(IEASYS00) first", "Edit SYS1.PARMLIB.IEASYS00 first"),
    ("Expect RC=0 from the step", "Expect RC=4 from the step"),
    ("Expect RC=0 from the step", "Expect RC==0 from the step"),
    ("Run S HALDEN,PARM='X' now", "Run S HALDEN,PARM='Y' now"),
    ("Run S HALDEN,PARM='X' now", "Run S HALDEN.PARM='X' now"),
])
def test_a_changed_dataset_member_or_operand_fails_the_check(tmp_path: Path, source: str, edited: str) -> None:
    doc = extracted(tmp_path, p(r(source)))
    roles = by_person(doc, "TEXT")
    check = unified.word_check(rendered(doc, roles)[0].replace(source, edited), "SITE-TEST-01.md", doc, roles)
    assert (check["result"], check["missing"], check["extra"]) == ("fail", 1, 1)


# ---- every line render writes reads back through the ingest reader as its author's text
_LINE_END = "[\n\r" + _NEL + _LS + _PS + "]"
_AUTHORS = [case.replace("W", f"שלב RUN JOB1 עכשיו {k}").replace("V", "then בדוק RC=0") for k, case in enumerate([
    "# W", "#5 W", _TICKS + " W", "~~~ W", "> W", "| W | V", "\\# W", _BS + _TICKS + " W", "\\| W", "\\\\srv\\share W", "\\x W",
    "W #", "W ###", "W \\#", "W \\\\#", "W #" + _PDI, "W #" + _ZW, "W # " + _ZW, "W \\", "W |", "W # V",
    _ZW + "# W", _RLI + "# W" + _PDI, _ZW + " # W", _ZW + "\\# W", _BS + _ZW + "# W", _RLM + "# W",
    "W" + _LS + "# V", "W" + _PS + _TICKS + " V", "W" + _NEL + "\\# V", "W\r## V", "W " + _LS + " # V",
    "W   V", "W\tV", "W\xa0\xa0V", "//STEP1    EXEC PGM=IEFBR14   W"])]


def _carried(author: str) -> list[str]:
    """The lines the tool says it writes of an author's paragraph, as the reader keeps them: every line
    end ends a line, and a line loses its trailing blanks."""
    return [sanitize_keeping_tags(x.rstrip(" \t\xa0")) for x in re.split(_LINE_END, author)]


def _in_kind(kind: str) -> tuple[str, dict[str, Any], tuple[str, ...], list[tuple[str, str]]]:
    """A document that holds every author's line in each role of a kind: its body and other parts, the
    roles in turn, and what the reader must read."""
    lines = [_carried(a) for a in _AUTHORS]
    one = [" ".join(x) for x in lines]  # in a kind that holds one line
    match kind:
        case "paragraph":
            return ("".join(ps(*[a] * 4) for a in _AUTHORS), {}, ("TEXT", "STEP", "PRE", "WARN", "TEXT"),
                    [(x, "line") for ls in lines for x in ls * 4])
        case "sub-step":
            return ps(*_AUTHORS), {}, ("SUB",), [(("" if i else "   ") + x, "line") for ls in lines for i, x in enumerate(ls)]
        case "label":
            return ("".join(ps(a, a) for a in _AUTHORS), {}, ("STEP_LABEL", "PRE_LABEL", "STEP_LABEL"),
                    [("#### " + x, "line") for x in one for _ in range(2)])
        case "section":
            return ps(*_AUTHORS), {}, ("SECTION",), [(x.strip(" \t"), "heading") for x in one]
        case "procedure":
            return ps("Tk section", *_AUTHORS), {}, ("SECTION", "PROC"), [(x.strip(" \t"), "heading") for x in ["Tk section", *one]]
        case "row":
            return ("".join(table([[ps("Tk head"), ps("Tk value")], [ps(a), ps("Tk x")]]) * 2 for a in _AUTHORS), {},
                    ("T_DATA", "T_STEPS", "T_DATA"), [(x, "row") for a in one for x in ("| Tk head | Tk value |", f"| {a} | Tk x |") * 2])
        case "cell":
            return ("".join(table([[ps(a), ps("Tk x")]], borders=False) * 2 for a in _AUTHORS), {}, ("T_LAYOUT", "T_BOX", "T_LAYOUT"),
                    [(x, "line") for ls in lines for x in [*ls, "Tk x"] * 2])
        case "footnote" | "endnote":
            starts: tuple[list[str], ...] = [], ["Tk note"]  # the author's line first in the note, and under another
            text = notes(*(ps(*first, a) for a in _AUTHORS for first in starts), tag=kind)
            reads = [x for k, ls in enumerate(([*first, *ls] for ls in lines for first in starts), 1)
                     for x in (f"Tk anchor [^{k}]", f"[^{k}]: {ls[0]}", *ls[1:])]
            return ("".join(p(r("Tk anchor") + refer(k, kind)) for k in range(1, 2 * len(lines) + 1)),
                    {"footnotes": text} if kind == "footnote" else
                    {"extra": {"word/endnotes.xml": text}, "rels": [("rIdend", REL + "endnotes", "endnotes.xml")]},
                    ("TEXT",), [(x, "line") for x in reads])
    # the header block: a property of each, and both running heads (a repeated field is dropped, counted)
    fields = dict.fromkeys(" ".join(x.split()) for a in _AUTHORS for x in re.split("\t|" + _LINE_END, a))
    reads = [f"Property Tk {k}: {' '.join(a.split())}" for k, a in enumerate(_AUTHORS)]
    reads += [f"{label}: {x}" for label in ("Header", "Footer") for x in fields]
    return (ps("Tk body"), {"extra": props(*((f"Tk {k}", a) for k, a in enumerate(_AUTHORS))),
                            "header": part("hdr", ps(*_AUTHORS)), "footer": part("ftr", ps(*_AUTHORS))},
            ("TEXT",), [(sanitize_keeping_tags(x), "line") for x in reads])


@pytest.mark.parametrize("kind", ["paragraph", "sub-step", "label", "section", "procedure", "row", "cell", "footnote", "endnote",
                                  "header block"])
def test_every_line_kind_reads_back_as_the_authors_text(kind: str, tmp_path: Path) -> None:
    """Render, then the reader, gives the author's text less the characters the reader removes, and no
    structure the author did not write; a fence never opens."""
    body, parts, roles, want = _in_kind(kind)
    doc = extracted(tmp_path, body, **parts)
    assert _split_reads(rendered(doc, by_person(doc, *roles))[0])[kind != "header block"] == want


def test_a_line_led_by_a_list_label_reads_back(tmp_path: Path) -> None:
    """A level text can print a mark first: the label is part of the line the escape is decided on."""
    marks = "#", ">", "|", _TICKS, _BS
    levels = "".join(lvl(k, text=f"{escape(mark)}%{k + 1}") for k, mark in enumerate(marks))
    doc = extracted(tmp_path, "".join(item("Tk item", k) for k in range(len(marks))), numbering=numbering(levels=levels))
    assert _split_reads(rendered(doc, by_person(doc, "STEP"))[0])[1] == [(f"{mark}1 Tk item", "line") for mark in marks]


def test_the_title_reads_back(tmp_path: Path) -> None:
    """The author's title less the characters the reader removes (dropped and counted, never a reason to
    refuse), its blanks collapsed as a citation shows them, the heading-end escape exact. A comma and the
    direction marks the reader keeps stay."""
    for author in [*_AUTHORS, "Tk  night\xa0batch", "//TKJOB01 JOB (ACCT),'TK',CLASS=A", f"נוהל{_RLM} גיבוי", f"{_ZW}נוהל {_RLI}גיבוי{_PDI}"]:
        one = " ".join(_carried(author))
        title = " ".join(one.split())
        doc = extracted(tmp_path, ps(author).replace("<w:p>", f"<w:p><w:pPr>{_TITLE}</w:pPr>") + ps("Tk body"))
        markdown, report = rendered(doc, by_person(doc, "TITLE", "TEXT"))
        assert _reads(markdown)[0] == (title, "heading"), author
        counted = report["changed_blanks"]
        assert [counted.get(k, 0) for k in ("title_removed_characters", "title_blanks_collapsed", "line_ends_as_blank")] == [
            len(author) - len(sanitize_keeping_tags(author)), one != title, len(_carried(author)) - 1], author
        assert "title_not_from_an_author_signal" not in report["needs_person_because"]


def test_the_tool_restates_the_characters_the_reader_removes_and_its_line_ends() -> None:
    """The tool decides each escape on the text the reader keeps; it never imports the reader, so its lists are its own."""
    every = [chr(c) for c in range(0x10000) if not 0xD800 <= c < 0xE000]
    tool, reader = ({ch for ch in every if view(ch + "x") == "x"} for view in (unified.reader_view, sanitize_keeping_tags))
    assert tool == reader == {chr(c) for a, b in unified.READER_REMOVED for c in range(a, b + 1)}
    assert unified.reader_view("\x1b[1;31m# x\x1b[0m") == sanitize_keeping_tags("\x1b[1;31m# x\x1b[0m") == "# x"
    ends = {ch for ch in every if len(f"x{ch}x".splitlines()) == 2 and len(sanitize_keeping_tags(f"x{ch}x").splitlines()) == 2}
    assert ends == set(unified.READER_LINE_ENDS)


def test_blanks_inside_a_line_are_kept_and_every_changed_blank_is_counted(tmp_path: Path) -> None:
    """Runs of blanks, tabs and no-break spaces inside a line are written as the author typed them (a JCL
    card keeps its columns), and so are the blanks a line starts with; a line end inside a paragraph
    starts a new Markdown line. Blanks at a line's end, and empty lines at either end of a paragraph, are
    dropped and counted."""
    jcl = "//STEP1    EXEC PGM=IEFBR14,REGION=0M"
    run = _render(tmp_path, p(r("Tk blanks"), _TITLE) + ps(jcl, "Tk\xa0\xa0two\tcols   x", "  Tk edge\t", "Tk a" + _LS + "Tk b")
                  + p(r("Tk c") + _BR + r("  Tk d  ") + _BR))
    assert run["codes"] == [0, 0, 0, 0]
    assert texts(run["doc"]) == ["Tk blanks", jcl, "Tk\xa0\xa0two\tcols   x", "  Tk edge", "Tk a\nTk b", "Tk c\n  Tk d"]
    # the indented paragraph is written right under the line before it, so the reader keeps its indent
    md = [jcl, "", "Tk\xa0\xa0two\tcols   x", "  Tk edge", "", "Tk a", "Tk b", "", "Tk c", "  Tk d", ""]
    assert run["markdown"].partition("\n\n")[2].split("\n") == md
    assert [x for x in _stored(run["markdown"]) if x in md] == [x for x in md if x]
    blanks = run["doc"]["counts"]["census"]["changed_blanks"]
    assert blanks == run["report"]["changed_blanks"] == {"edge_line_breaks_dropped": 1, "trailing_blanks_dropped": 2}
    assert not {"lines_joined", "leading_blanks_dropped"} & set(run["report"]["needs_person_because"])


_CARDS = [f"{card:72}000{n}0000" for n, card in enumerate([  # as an operator copies them, columns 73-80 numbered
    "//TKJOB01  JOB (ACCT),'TK',CLASS=A,MSGCLASS=X", "//STEP01   EXEC PGM=IEBGENER", "//SYSUT1   DD DSN=TK.INPUT.DATA,DISP=SHR,",
    "//            UNIT=SYSDA", "//SYSIN    DD *", "  GENERATE MAXFLDS=1", "/*"], 1)]
_TAB = "<w:r><w:tab/></w:r>"
_TYPINGS = {  # how an author types a sample, and the lines laid out
    "a paragraph per card": (ps(*_CARDS), _CARDS),
    "line breaks": (p(_BR.join(r(escape(c)) for c in _CARDS)), _CARDS),
    "a table cell": (table([[ps(*_CARDS)]], borders=False), _CARDS),
    "a table cell beside a note": (table([[ps(*_CARDS), ps("Tk note")]], borders=False), _CARDS),
    "a text box": (p(r("Tk anchor") + textbox(ps(*_CARDS))), _CARDS),
    "tabs": ("".join(p(_TAB.join(r(escape(x)) for x in re.split(" {2,}", c))) for c in _CARDS), [re.sub(" {2,}", "\t", c) for c in _CARDS]),
    "a font of equal widths": ("".join(p(r(escape(c), '<w:rFonts w:ascii="Courier New" w:hAnsi="Courier New"/>')) for c in _CARDS), _CARDS),
    "an indented card in prose": (ps("Tk then type the card", _CARDS[5], "Tk and save"), ["Tk then type the card", _CARDS[5]]),
}


@pytest.mark.parametrize("typing", _TYPINGS)
def test_a_jcl_sample_keeps_one_card_per_line_with_its_columns(typing: str, tmp_path: Path) -> None:
    """However the author typed the sample, each card is its own Markdown line with its columns and its
    indent, and the reader stores it so; nothing is joined, so nothing is counted or flagged."""
    body, cards = _TYPINGS[typing]
    run = _render(tmp_path, p(r("Tk Job sample"), _TITLE) + ps("Tk run this job") + body)
    assert run["codes"] == [0, 0, 0, 0]
    for lines in (run["markdown"].split("\n"), _stored(run["markdown"])):
        assert [x for x in lines[lines.index(cards[0]):] if x][:len(cards)] == cards
    assert not {"lines_joined", "leading_blanks_dropped", "inferred_headings"} & set(run["report"]["needs_person_because"])


def test_a_page_or_column_break_inside_a_paragraph_starts_a_new_line(tmp_path: Path) -> None:
    """It never joins the words on either side: it ends the line like a line break, and is counted. In a
    heading, which holds one line, it is one blank, counted and flagged; at a paragraph's edge (a page
    break before a heading) it is an empty line, dropped and counted."""
    page, column = (f'<w:r><w:br w:type="{kind}"/></w:r>' for kind in ("page", "column"))
    run = _render(tmp_path, p(r("Tk Breaks"), _TITLE) + p(r("Tk one.") + page + r("Tk two.") + column + r("Tk three."))
                  + p(page + r("Tk next part"), _HEADING) + p(r("Tk head a") + column + r("Tk head b"), _HEADING) + ps("Tk end"))
    assert run["codes"] == [0, 0, 0, 0]
    assert _split_reads(run["markdown"])[1] == [
        ("Tk one.", "line"), ("Tk two.", "line"), ("Tk three.", "line"), ("Tk next part", "heading"),
        ("Tk head a Tk head b", "heading"), ("Tk end", "line")]
    assert run["doc"]["counts"]["read"]["page_and_column_breaks"] == 4
    changed = run["report"]["changed_blanks"]
    assert (changed["line_ends_as_blank"], changed["edge_line_breaks_dropped"]) == (1, 1)
    assert "lines_joined" in run["report"]["needs_person_because"]


def _vml(style: str) -> str:
    return (f'<w:r><w:pict><v:shape style="{style}"><v:textbox><w:txbxContent>{ps("Tk vbox")}</w:txbxContent></v:textbox>'
            "</v:shape></w:pict></w:r>")


def test_an_element_word_shows_between_two_words_never_joins_them(tmp_path: Path) -> None:
    """What Word shows there and the lines do not carry leaves one blank in its place, counted, also next
    to punctuation or a Hebrew point; two side by side leave one, and next to a blank none is added."""
    shown = [_SYMBOL, _PICTURE, refer(), "<w:r><w:pgNum/></w:r>", "<w:r><w:yearLong/></w:r>", _PLACEHOLDER, field(" SYMBOL 183 "),
             field(" TKFIELD ", r("Tk shown")), "<w:r><w:object/></w:r>", "<w:r><w:pict><v:shape/></w:pict></w:r>",
             _vml("width:90pt;height:20pt"),
             '<m:oMath xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math"><m:r><m:t>x</m:t></m:r></m:oMath>']
    sides = [("Tkleft", "Tkright"), ("TKA,", "TKB"), ("לְךָ", "עוֹלָם"), ("צ׳", "TKB"), ("(TKA)", "TKB")]

    def between(*rows: tuple[str, str, str]) -> tuple[list[str], int]:
        doc = extracted(tmp_path, "".join(p(r(a) + x + r(b)) for a, x, b in rows), **_IMAGE, footnotes=notes(ps("Tk note")))
        return texts(doc), doc["counts"]["census"]["changed_blanks"].get("object_between_words_as_blank", 0)

    assert between(*((a, x, b) for x in shown for a, b in sides)) == ([f"{a} {b}" for _ in shown for a, b in sides], 60)
    for pair in (_SYMBOL * 2, _PICTURE + refer(), refer() * 2):
        assert between(("word", pair, "next")) == (["word next"], 1)
        assert between(("word ", pair, "next"), ("word", pair, " next")) == (["word next"] * 2, 0)
    assert between(("Press ", _SYMBOL, " Tab")) == (["Press  Tab"], 0)


def test_a_floating_shape_or_text_box_inside_a_word_leaves_the_word_whole(tmp_path: Path) -> None:
    """It stands beside the text: Word shows the word around its anchor unbroken, so no blank is written
    there; a box's text is its own line."""
    anchor = '<w:r><w:drawing><wp:anchor><wp:docPr id="7" name="Tk float"/></wp:anchor></w:drawing></w:r>'
    floating = anchor, textbox(ps("Tk box")), _vml("position:absolute;margin-left:0;width:90pt")
    doc = extracted(tmp_path, "".join(p(r("Com") + x + r("pare")) for x in floating))
    assert texts(doc) == ["Compare"] * 3 and texts(doc, "textbox") == ["Tk box", "Tk vbox"]
    assert "object_between_words_as_blank" not in doc["counts"]["census"]["changed_blanks"]


def _nested(depth: int, lines: list[str]) -> str:
    """A 2x2 table whose cells hold a paragraph, a paragraph with a line break and, above depth 1, another
    such table; every line it writes is added to lines."""
    rows: list[list[str]] = [[], []]
    for row in (0, 0, 1, 1):
        a, b, c = new = [f"Tk{len(lines) + k}" for k in range(3)]
        lines += new
        rows[row].append(ps(a) + p(r(b) + _BR + r(c)) + (_nested(depth - 1, lines) if depth > 1 else ""))
    return table(rows, borders=False)


@pytest.mark.parametrize("role", ["T_LAYOUT", "T_BOX", "T_DATA", "T_STEPS"])
def test_every_line_of_a_nested_table_cell_is_its_own_line_or_its_join_is_counted(role: str, tmp_path: Path) -> None:
    """A table inside a table cell never glues one inner cell's last line to the next one's first:
    unwrapped (layout, box) every inner line is a Markdown line and a stored line of its own; in a row
    (data, steps) the lines are joined by one blank, each join counted and flagged."""
    lines = ["Tk outer"]
    doc = extracted(tmp_path, p(r("Tk Nested"), _TITLE) + table([[ps("Tk outer") + _nested(2, lines), ps("Tk side")]]))
    markdown, report = rendered(doc, by_person(doc, "TITLE", role))
    body = [x for x, _ in _split_reads(markdown)[1]]
    if role in ("T_LAYOUT", "T_BOX"):
        assert body == [*lines, "Tk side"] == _stored(markdown)[-len(body):]
        assert "cell_lines_joined" not in report["changed_blanks"]
    else:
        assert body == [f"| {' '.join(lines)} | Tk side |"]
        assert report["changed_blanks"]["cell_lines_joined"] == len(lines) - 1
        assert "lines_joined" in report["needs_person_because"]


def test_the_check_fails_when_a_line_is_removed_joined_split_or_reordered(tmp_path: Path) -> None:
    """The word check compares lines as well as words, a card with no letter or digit included."""
    doc = extracted(tmp_path, p(r("Tk Job sample"), _TITLE) + p(_BR.join(r(escape(c)) for c in [*_CARDS[:6], "/*"])))
    roles = by_person(doc, "TITLE", "TEXT")
    md = rendered(doc, roles)[0].split("\n")
    k, end = md.index(_CARDS[1]), md.index("/*")
    for name, at, count, lines in (
            ("removed", k, 1, []), ("joined", k, 2, [f"{md[k]} {md[k + 1]}"]), ("split", k, 1, md[k].split("   ", 1)),
            ("reordered", k, 2, [md[k + 1], md[k]]), ("end card removed", end, 1, []),
            ("end card joined", end - 1, 2, [f"{md[end - 1]} {md[end]}"]), ("end card moved", end - 1, 2, [md[end], md[end - 1]])):
        got = unified.word_check("\n".join([*md[:at], *lines, *md[at + count:]]), "SITE-TEST-01.md", doc, roles)
        assert got["result"] == "fail" and got["missing"] + got["extra"] + got["lines_wrong"] >= 1, (name, got)
        if name in ("joined", "split"):
            assert got["missing"] == got["extra"] == 0, (name, got)


# ---- which lines are taken for headings
def _laid_out(a: str, b: str, rpr: str = "") -> list[str]:
    """Two words apart: by a tab, by two blanks, and by one after a leading blank."""
    return [p(r(a, rpr) + _TAB.replace("<w:tab/>", f"<w:rPr>{rpr}</w:rPr><w:tab/>") + r(b, rpr)), p(r(f"{a}  {b}", rpr)), p(r(f" {a} {b}", rpr))]


def test_an_unstyled_heading_laid_out_with_blanks_or_a_tab_is_an_inferred_heading_for_a_person(tmp_path: Path) -> None:
    """Bold or a larger size infer a heading from a line with no style, also when it is laid out with a
    tab, two blanks or a leading blank (a Hebrew chapter line, a numbered step): the heading is inferred
    and the document needs a person, never body text marked explicit."""
    heads = [x for rpr in ("<w:b/>", '<w:sz w:val="32"/>', '<w:b/><w:sz w:val="32"/>')
             for a, b in (("Step 1", "Prepare"), ("פרק 2", "הכנה"), ("BACKUP", "PROCEDURE"), ("Restore", "Steps")) for x in _laid_out(a, b, rpr)]
    plain = ps("Tk ordinary body text of a normal size that explains the step in a full sentence.")
    run = _render(tmp_path, p(r("Tk Heads"), _TITLE) + "".join(x + plain for x in heads))
    assert run["codes"] == [0, 0, 0, 0]
    assert run["report"]["headings"]["inferred_at_lines"] == list(range(2, 2 * len(heads) + 2, 2))
    assert "inferred_headings" in run["report"]["needs_person_because"]


def test_capitals_laid_out_in_columns_are_not_an_inferred_heading(tmp_path: Path) -> None:
    """All capitals infer a heading, but not of a line laid out in columns (a run of blanks or a tab inside
    it) or one that starts with a blank: a JCL card, a control card, a command or a listing stays text."""
    lines = [x for a, b in (("//STEP01", "EXEC PGM=IEBGENER"), ("GENERATE", "MAXFLDS=1"), ("F TKJOB,APPL=STATUS", "00010000"),
                            ("RESTART", "READER")) for x in _laid_out(a, b)]
    doc = extracted(tmp_path, p(r("Tk Cards"), _TITLE) + ps("RESTART THE READER", "Tk body text of the procedure, long enough to set the size.")
                    + "".join(lines) + ps(*_CARDS))
    roles = structure.propose(doc, structure.load_settings(None))
    assert [roles[x["n"]][0] for x in doc["lines"]] == ["TITLE", "SECTION", *["TEXT"] * (1 + len(lines) + len(_CARDS))]


def test_blanks_kept_in_the_lines_change_no_role(tmp_path: Path) -> None:
    """The rules read each run of blanks, tabs and no-break spaces as one blank: a line written with the
    author's blanks gets the role the same words with single blanks get."""
    def roles(gap: str) -> list[str]:
        bold = "<w:b/>"
        doc = extracted(tmp_path, p(r("Tk Backup"), _TITLE) + p(r("Tk Stopping the reader"), _HEADING) + p(r(f"Before{gap}you start:", bold))
                        + ps(f"Tk check{gap}the queue") + p(r("Steps:", bold))
                        + ps(f"1.{gap}Stop the job", f"2){gap}Drain{gap}the queue", f"a){gap}Tk sub", f"Warning:{gap}Tk hot")
                        + p(r(f"Do{gap}not touch", bold)) + p(r(f"Tk c{gap}") + simple(" XE zqindex ") + r(f"{gap}Tk d"))
                        + table([[ps(f"Step{gap}"), ps("Action")], [ps("1"), ps(f"Tk{gap}go")]]))
        proposed = structure.propose(doc, structure.load_settings(None))
        return [proposed[x["n"]][0] for x in doc["lines"]]

    want = roles(" ")
    assert {"PRE_LABEL", "PRE", "STEP_LABEL", "STEP", "SUB", "WARN", "T_STEPS"} <= set(want), want
    for gap in ("\t", "  ", "\xa0", " \xa0\t "):
        assert roles(gap) == want, repr(gap)


# ---- the line-start escape and its exact inverse (the ingest text reader applies the same rule)
_ROUND_TRIP = [  # (author's line, the Markdown line render writes for it)
    ("# not a heading", "\\# not a heading"),
    (_TICKS + " not a fence", "\\" + _TICKS + " not a fence"),
    ("~~~ not a fence", "\\~~~ not a fence"),
    ("> not a quote", "\\> not a quote"),
    ("| not a table", "\\| not a table"),
    *((_BS + mark + " the author's backslash", _BS * 2 + mark + " the author's backslash") for mark in ("#", _TICKS, "~~~", ">", "|")),
    ("\\\\ two backslashes", "\\\\\\ two backslashes"),
    ("\\ one backslash then a space", "\\ one backslash then a space"),
    ("\\x one backslash then a letter", "\\x one backslash then a letter"),
    ("# שלב 1 שלב", "\\# שלב 1 שלב"),
    ("\\> שלב HX107 STOP שלב", "\\\\> שלב HX107 STOP שלב"),
    ("\\\\שלב RC=0 שלב", "\\\\\\שלב RC=0 שלב"),
    (_RLM + "# שלב", _RLM + "# שלב"),
]


def test_every_line_start_escape_round_trips_through_render_and_check(tmp_path: Path) -> None:
    authors = [author for author, _ in _ROUND_TRIP]
    run = _render(tmp_path, ps(*authors))
    assert run["codes"] == [0, 0, 0, 0]
    assert texts(run["doc"]) == authors
    md = run["markdown"].split("\n")
    for author, line in _ROUND_TRIP:
        assert md.count(line) == 1, line
        assert unified._unescape(line) == author
        assert unified._unescape("   " + line) == "   " + author  # a sub-step line's indent


def test_a_table_row_unescapes_only_its_pipes(tmp_path: Path) -> None:
    run = _render(tmp_path, table([[ps("Field"), ps("Value")], [ps("\\| a|b"), ps("\\\\#")]]))
    assert run["codes"] == [0, 0, 0, 0]
    row = next(x for x in run["markdown"].split("\n") if "a\\|b" in x)
    assert unified._unescape(row) == "| \\| a|b | \\\\# |"


@settings(max_examples=250, deadline=None, derandomize=True)
@given(st.text(alphabet=["#", chr(96), "~", ">", "|", _BS, " ", "a", "1", "ש", _RLM], max_size=12))
def test_render_then_the_inverse_returns_every_generated_line(line: str) -> None:
    line = line.lstrip()  # extract never gives a line that starts with white space
    written = unified._escaped(line)
    assert written in (line, _BS + line)
    assert unified._unescape(written) == line
    assert unified._unescape("   " + written) == ("   " + line if line else "   ")


# ---- the roles file
def test_the_next_ordinary_run_after_a_corrected_roles_file_keeps_the_correction(tmp_path: Path) -> None:
    """A wrong inference is cheap to correct and the correction survives re-conversion."""
    docx, out = build("F4bold", 0, 60, tmp_path)[0], tmp_path / "out"
    stem = docx.stem
    first = run_pipeline(docx, out, stem)
    lines, roles = out / f"{stem}.lines.json", out / f"{stem}.roles.txt"
    target = next(x for x in first["doc"]["lines"] if first["roles"][x["n"]][0] == "TEXT" and x["where"] == "body")
    corrected = _correct(roles, target, "WARN")
    assert cli(_argv("render", lines, roles, doc_id=stem)) == 2  # the earlier document is never overwritten by accident
    assert cli(_argv("render", lines, roles, "--replace", doc_id=stem)) == 0
    after = (out / f"{stem}.md").read_bytes()
    assert _load(out / f"{stem}.report.json")["rules"]["explicit: person"] == 1
    # the next ordinary run: extract again, propose keeping the corrected file, render, check
    assert cli(["extract", str(docx), "--out", str(lines)]) == 0  # unchanged bytes, unchanged lines
    kept = out / "kept.roles.txt"
    assert cli(["propose", str(lines), "--out", str(kept), "--keep", str(roles)]) == 0
    assert kept.read_text(encoding="utf-8") == corrected
    assert cli(_argv("render", lines, kept, "--replace", doc_id=stem)) == 0
    assert (out / f"{stem}.md").read_bytes() == after
    assert cli(_argv("check", lines, kept, doc_id=stem)) == 0


def test_a_kept_role_follows_its_line_and_is_refused_when_copies_of_its_text_come_or_go(tmp_path: Path, capsys) -> None:
    """A correction moves with its line, and never to another copy of the line's text."""
    body = p(r("Restart"), _HEADING) + ps("Do this first", "Press Enter", "Check the log")
    old, old_roles = _proposed(tmp_path, package(tmp_path / "in.docx", body))
    line = _line(_load(old), "Press Enter")
    _correct(old_roles, line, "WARN")
    moved, _ = _proposed(tmp_path, package(tmp_path / "moved.docx", ps("New intro") + body))
    kept = tmp_path / "kept.roles.txt"
    assert cli(["propose", str(moved), "--out", str(kept), "--keep", str(old_roles)]) == 0
    at = _line(_load(moved), "Press Enter")
    assert (at["n"], at["key"]) == (line["n"] + 1, line["key"])
    assert f"\n{at['n']} {at['key']} WARN explicit person | Press Enter\n" in kept.read_text(encoding="utf-8")
    copy, _ = _proposed(tmp_path, package(tmp_path / "copy.docx", body + ps("Look first", "Press Enter")))
    err = _refused(capsys, ["propose", str(copy), "--out", str(kept), "--keep", str(old_roles)])
    assert f"lines {line['n']} hold text that occurs more than once" in err and "Press" not in err


def test_a_lines_file_of_an_earlier_version_is_refused_and_the_next_ordinary_run_keeps_the_roles(tmp_path: Path, capsys) -> None:
    """It says to extract again; extracting again and proposing with the earlier roles file keeps a
    person's role on a line whose blanks changed (the key reads blanks as one), and render and check pass."""
    def version(name: str, text: str) -> Path:
        return package(tmp_path / f"{name}.docx", p(r("Tk Backup"), _TITLE) + ps(text, "Tk body"))

    lines, roles = _proposed(tmp_path, version("v1", "Tk check  the queue"))
    target = _line(_load(lines), "Tk check  the queue")
    _correct(roles, target, "WARN")
    old = tmp_path / "old.lines.json"
    old.write_text(json.dumps(_load(lines) | {"format": "docx-unify-lines/3"}), encoding="utf-8")
    assert "extract the .docx again with this version" in _refused(capsys, ["propose", str(old), "--out", str(tmp_path / "o")])
    lines, _ = _proposed(tmp_path, version("v2", "Tk check the  queue"))
    kept = tmp_path / "kept.roles.txt"
    receipt = _receipt(capsys, ["propose", str(lines), "--out", str(kept), "--keep", str(roles)])
    assert (receipt["kept"], receipt["kept_lines_gone"]) == (3, 0)
    assert _roles_in(kept, lines)[target["n"]] == ("WARN", "person", True)
    assert cli(_argv("render", lines, kept)) == cli(_argv("check", lines, kept)) == 0


def test_a_roles_file_of_the_previous_lines_format_keeps_a_persons_roles_or_says_which_it_cannot(tmp_path: Path, capsys) -> None:
    """The keys below are the ones the previous version of the tool (lines format 3) wrote for
    these lines. propose --keep carries a person's role on each line whose earlier text can be told
    from the new one (a blank run, a line break, an indent, a cell's paragraphs, a tab); on the line
    that format joined at a page break it cannot, so it names that line and exits 1."""
    body = (p(r("Tk Backup"), _TITLE) + ps("Tk check  the queue") + p(r("Tk line one") + _BR + r("Tk line two")) + ps("   Tk indented card")
            + table([[ps("Tk cell a", "Tk cell b"), ps("Tk x")]], borders=False) + ps("Tk plain body line", "Tk trailing   ", "Tk\ttabbed")
            + p(r("Tk before") + '<w:r><w:br w:type="page"/></w:r>' + r("Tk after")))
    earlier = [("efd0383d6c5f", "TITLE"), ("b75899f20a3a", "WARN"), ("2116c6a22946", "WARN"), ("366a7112dce2", "WARN"),
               ("5c8941acbf8c", "T_LAYOUT"), ("617d35b48c53", "WARN"), ("01e857797192", "WARN"), ("2e07de24a21d", "WARN"),
               ("30811e4ac30b", "WARN")]
    old = tmp_path / "old.roles.txt"
    old.write_text("".join(f"{n} {key} {role} explicit person | Tk\n" for n, (key, role) in enumerate(earlier, 1)), encoding="utf-8")
    lines, _ = _proposed(tmp_path, package(tmp_path / "in.docx", body))
    kept = tmp_path / "kept.roles.txt"
    receipt = _receipt(capsys, ["propose", str(lines), "--out", str(kept), "--keep", str(old)], 1)
    assert (receipt["kept"], receipt["kept_lines_gone"], receipt["person_roles_not_kept_at_lines"]) == (8, 1, [9])
    roles = _roles_in(kept, lines)
    assert [roles[n] for n in range(1, 9)] == [(role, "person", True) for _, role in earlier[:8]]
    assert roles[9][1] != "person"


@pytest.mark.parametrize(("old", "new", "reason"), [
    (" TEXT explicit", " BANNER explicit", "role outside the closed list"),
    (" TEXT explicit", " T_DATA explicit", "a table role on paragraph line"),
    (r"\n2 ", "\n9 ", "line 9 does not exist"),
    (r"\n2 \S+", "\n2 000000000000", "key does not match line 2"),
    (r"\n2 .*", "", "no role for lines 2"),
    (r"(\n2 .*)", r"\1\1", "a second role for line 2"),
    (r"(\n3 \S+ TEXT explicit) plain text", r"\1  ", "the rule that gave the role is missing"),
    (r"(\n3 \S+ TEXT) explicit", r"\1", "not 'number key"),
    (r"(\n3 \S+) TEXT", r"\1 TITLE", "TITLE lines with different text"),
])
def test_a_wrong_roles_file_is_refused_not_ignored(old: str, new: str, reason: str, tmp_path: Path) -> None:
    doc = extracted(tmp_path, p(r("Restart the scheduler"), _HEADING) + ps("Open the console", "Close it"), core_title="Scheduler runbook")
    text = structure.roles_text(doc, structure.propose(doc, structure.load_settings(None)))
    with pytest.raises(ex.Refused) as refusal:
        unified.parse_roles(re.sub(old, new, text, count=1), doc, "in.roles.txt")
    assert reason in str(refusal.value) and not re.search("(?i)console|scheduler", str(refusal.value))


# ---- refusals: fixed messages naming file and line only
def test_a_doc_file_or_a_file_that_is_not_a_docx_package_is_refused(tmp_path: Path, capsys) -> None:
    (tmp_path / "old.docx").write_bytes(ex.OLE_MAGIC + b"\0" * 504)
    (tmp_path / "old.doc").write_bytes(b"anything")
    (tmp_path / "notes.docx").write_text("plain text", encoding="utf-8")
    package(tmp_path / "macro.docx", p(r("x")),
            extra={"[Content_Types].xml": content_types().replace("document.main+xml", "document.macroEnabled.main+xml")})
    for name, reason in (("old.docx", "a .doc or an encrypted Word file"), ("old.doc", "old.doc: a .doc file"),
                         ("notes.docx", "notes.docx: not a .docx package"), ("macro.docx", "macro.docx: not a .docx package")):
        assert reason in _refused(capsys, ["extract", str(tmp_path / name), "--out", str(tmp_path / "x.lines.json")])


@pytest.mark.parametrize("evil", [
    XML + "<!--" + "x" * 5000 + '--><!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>',
    '<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>'.encode("utf-16"),
], ids=["after a long comment", "UTF-16"])
def test_a_document_type_anywhere_in_a_part_is_refused(evil: str | bytes, tmp_path: Path, capsys) -> None:
    docx = package(tmp_path / "evil.docx", p(r("x")), extra={"word/numbering.xml": evil})
    assert "holds a document type declaration" in _refused(capsys, ["extract", str(docx), "--out", str(tmp_path / "y")])


def test_a_package_over_a_bound_is_refused_not_crashed(tmp_path: Path, capsys, monkeypatch) -> None:
    deep = package(tmp_path / "deep.docx", "<w:sdt><w:sdtContent>" * 400 + p(r("x")) + "</w:sdtContent></w:sdt>" * 400)
    many = package(tmp_path / "many.docx", p(r("Some text")) * 200)
    for docx, bound, value, reason in (
            (deep, "MAX_ELEMENTS", ex.MAX_ELEMENTS, "nested deeper than 200 elements"),
            (many, "MAX_PART_BYTES", 4096, "many.docx: part word/document.xml is over the size cap"),
            (many, "MAX_ELEMENTS", 100, "more than 100 elements"),
            (many, "MAX_XML_BYTES", 2000, "the XML parts are over the size cap")):
        with monkeypatch.context() as patch:
            patch.setattr(ex, bound, value)
            assert reason in _refused(capsys, ["extract", str(docx), "--out", str(tmp_path / "y")])


def test_an_unexpected_failure_has_its_own_exit_code_and_a_fixed_message(tmp_path: Path, capsys, monkeypatch) -> None:
    def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("Hello there")

    monkeypatch.setattr("rosetta.tools.docx_unify.cli.extract", broken)
    capsys.readouterr()
    assert cli(["extract", str(tmp_path / "in.docx"), "--out", str(tmp_path / "x.lines.json")]) == 3
    assert capsys.readouterr().err == "docx_unify: internal error (RuntimeError)\n"


def test_a_literal_credential_is_refused_by_line_unless_reviewed(tmp_path: Path, capsys) -> None:
    """Secrets: refused before the corpus, the report names the location only."""
    docx = package(tmp_path / "c.docx", ps("Log on as operator", "user=oper1 PASSWORD=Example123", "password=&PW is a symbol"))
    argv = ["extract", str(docx), "--out", str(tmp_path / "c.lines.json")]
    err = _refused(capsys, argv)
    assert "possible literal credentials at c.docx line 2;" in err and "Example123" not in err
    assert cli([*argv, "--allow-secret-like"]) == 0


def test_a_refusal_prints_a_file_name_with_its_control_characters_escaped(tmp_path: Path, capsys) -> None:
    bad = tmp_path / "tk\x07bell\x1b[31mred.docx"
    bad.write_bytes(b"not a zip")
    err = _refused(capsys, ["extract", str(bad), "--out", str(tmp_path / "b.lines.json")])
    assert "tk\\x07bell\\x1b[31mred.docx: not a .docx package" in err and not {"\x07", "\x1b"} & set(err)
    site = tmp_path / "s.json"
    site.write_text(json.dumps({"style_roles": {"Tk": "BAD\x1b[31m"}}), encoding="utf-8")
    with pytest.raises(ex.Refused) as refusal:
        structure.load_settings(site)
    assert "BAD\\x1b[31m" in str(refusal.value) and "\x1b" not in str(refusal.value)


@pytest.mark.parametrize("doc_id", ["SITE", "site proc", "SITE-PRÜF-01", "SA22-7832-SITE", "SITE-sa22-7832", "ab12-3456-site",
                                    "SITE-GC28-1234-X", "SITE-" + "A" * 100, "-SITE-01", "SITE--01"])
def test_a_doc_id_outside_the_ascii_stem_shape_is_refused(doc_id: str) -> None:
    with pytest.raises(ex.Refused, match="doc id must"):
        unified.check_doc_id(doc_id)


def test_the_doc_id_check_takes_the_citations_stems_and_nothing_the_markdown_converter_refuses() -> None:
    assert unified.STEM_LED_RE.pattern == _GENERIC_STEM_LED_RE.pattern
    for stem in ("SITE-PROC-01", "HOUSE.backup_2026", "a-b", "X1-Y2.Z3", "SITE-PROC-" + "9" * 90):
        unified.check_doc_id(stem)
        text_to_pdf.check_stem(stem)


_FULLWIDTH = chr(0xFF0C)


@pytest.mark.parametrize("title", [
    "Runbook, part 2", "//TKJOB01 JOB (ACCT),'TK',CLASS=A", f"Runbook{_FULLWIDTH} part 2", f"Hebrew mark{_RLM} left{_LRM} Arabic{_ALM} x",
    "נוהל גיבוי יומי של בסיס הנתונים", "Owner’s guide – v2: steps 1-3 (weekly) for SYS1.PARMLIB"])
def test_a_title_that_passes_is_the_title_a_citation_shows(title: str) -> None:
    """Exactly, less the direction marks the reader keeps in the stored title and the citation drops
    (they are invisible)."""
    assert unified.title_problem(title) is None
    shown = "".join(ch for ch in title if ch not in _KEPT_MARKS)
    assert format_citation("SITE-PROC-01", title, "Tk heading", "") == f"SITE-PROC-01 {shown}, Tk heading"


@pytest.mark.parametrize("title", [
    "See p. 4", "Guide pp. 3-4", "Manual SA22-7832-00 notes", "Path A > B", "Double  space", " leading", "trailing ", "tab\there",
    "x" * 201, "!!!", "Runbook , part 2", "Runbook,, part 2", "Runbook, , part 2", ",Runbook", "Runbook,", f"Runbook {_FULLWIDTH}part 2",
    "zero" + chr(0x200C) + "width"])
def test_a_title_a_citation_would_change_is_refused(title: str) -> None:
    assert unified.title_problem(title) is not None


def test_a_title_the_citation_would_change_is_refused_by_line(tmp_path: Path, capsys) -> None:
    lines, roles = _proposed(tmp_path, package(tmp_path / "in.docx", p(r("Runbook , part 2"), _TITLE) + ps("Body")))
    err = _refused(capsys, _argv("render", lines, roles))
    assert "in.lines.json: the title (line 1) has a comma a citation rewrites" in err and "Runbook" not in err


def test_a_heading_with_no_letter_or_digit_is_not_proposed_and_refused_at_render(tmp_path: Path) -> None:
    """The reader reads a heading line without a letter or digit as text with its marks, so the
    tool never writes one: propose gives it no heading role and render refuses one a person set."""
    doc = extracted(tmp_path, p(r("* * *"), _HEADING) + ps("Tk body"))
    assert structure.propose(doc, structure.load_settings(None))[1][0] not in structure.HEADING_ROLES
    with pytest.raises(ex.Refused, match="line 1: a SECTION line has no letter or digit"):
        unified.render(doc, by_person(doc, "SECTION", "TEXT"), "SITE-TEST-01", {})


# ---- settings
@pytest.mark.parametrize(("given", "reason"), [
    ({"colour": True}, "unknown key 'colour'"),
    ({"infer_headings_from_bold": "yes"}, "wrong type or range"),
    ({"heading_max_chars": 0}, "wrong type or range"),
    ({"typed_step_patterns": ["^(\\d"]}, "does not compile"),
    ({"typed_step_patterns": ["^\\d+\\."]}, "no group for the number"),
    ({"style_roles": {"Proc Title": "T_DATA"}}, "outside the paragraph roles"),
    ({"header_defaults": {"colour": "red"}}, "unknown field"),
    ({"tracked_changes": "maybe"}, "wrong type or range"),
    ({"header_properties": {"status": ["Status"]}}, "no property may supply"),
    ({"header_properties": {"owner": ["core:author"]}}, "names a core property"),
])
def test_a_bad_settings_file_is_refused(given: dict[str, Any], reason: str, tmp_path: Path) -> None:
    (tmp_path / "s.json").write_text(json.dumps(given), encoding="utf-8")
    with pytest.raises(ex.Refused, match=reason):
        structure.load_settings(tmp_path / "s.json")


def test_settings_change_the_proposal_and_can_refuse_pending_changes(tmp_path: Path, capsys) -> None:
    docx = build("F4bold", 2, 60, tmp_path)[0]  # bold headings, a pending tracked change
    site = tmp_path / "s.json"
    site.write_text(json.dumps({"infer_headings_from_bold": False}), encoding="utf-8")
    counts = []
    for options in ([], ["--settings", str(site)]):
        _, roles = _proposed(tmp_path, docx, *options)
        counts.append(len(re.findall(r"(?m)^\d+ \S+ PROC ", roles.read_text(encoding="utf-8"))))
    assert counts == [2, 0]
    site.write_text(json.dumps({"tracked_changes": "refuse"}), encoding="utf-8")
    assert "pending tracked changes" in _refused(capsys, ["extract", str(docx), "--out", str(tmp_path / "z"), "--settings", str(site)])


# ---- determinism and text-free outputs
def test_same_input_and_settings_give_the_same_bytes(tmp_path: Path) -> None:
    docx = build("F7hebrew", 1, 140, tmp_path)[0]
    outputs = []
    for name in ("a", "b"):
        run_pipeline(docx, tmp_path / name, docx.stem)
        outputs.append({f.name: f.read_bytes() for f in (tmp_path / name).iterdir()})
    assert outputs[0] == outputs[1]
    assert set(outputs[0]) == {docx.stem + end for end in (".lines.json", ".roles.txt", ".md", ".report.json")}


def test_the_report_and_receipts_hold_no_document_text(tmp_path: Path, capsys) -> None:
    docx = build("F1styled", 3, 0, tmp_path)[0]
    capsys.readouterr()
    run = run_pipeline(docx, tmp_path / "out", docx.stem)
    told = capsys.readouterr().out + json.dumps(run["report"], ensure_ascii=False)
    held = [x for line in run["doc"]["lines"] for x in ([line["text"]] if line["kind"] == "p" else itertools.chain(*line["rows"]))]
    assert [x for x in held if len(x) >= 12 and x in told] == [] != held


def test_reports_receipts_and_messages_name_closed_codes_only(tmp_path: Path, capsys) -> None:
    body = p(r("Tk body line") + "<w:zqTk71name><w:t>zqtk72</w:t></w:zqTk71name>") + ps("Tk second line")
    run = _render(tmp_path, body)
    assert run["report"]["unknown_elements"] == {"w:other": 1}
    lines, roles = tmp_path / "out" / "in.lines.json", tmp_path / "out" / "in.roles.txt"
    roles.write_text(re.sub(r"(?m)^(\d+ \S+) (\S+) explicit .*", r"\1 \2 explicit Tk73 the rule I typed", roles.read_text(encoding="utf-8")),
                     encoding="utf-8")
    capsys.readouterr()
    assert cli(_argv("render", lines, roles, "--replace")) == 0
    told = "".join(capsys.readouterr()) + (tmp_path / "out" / "SITE-TEST-01.report.json").read_text(encoding="utf-8")
    assert '"explicit: other": 2' in told
    evil = package(tmp_path / "evil.docx", p(r("x")), rels=[("rIdh9", REL + "header", "zqTk75part.xml")],
                   extra={"word/zqTk75part.xml": '<!DOCTYPE x [<!ENTITY a "b">]><x/>'})
    err = _refused(capsys, ["extract", str(evil), "--out", str(tmp_path / "e.lines.json")])
    assert "holds a document type declaration" in err
    assert not re.search("Tk7[1-5]|zqtk72", told + err)


def test_every_rule_propose_writes_has_its_own_closed_code(tmp_path: Path) -> None:
    for i, family in enumerate(FAMILIES):
        doc = ex.extract(build(family, 2, 20 * i, tmp_path)[0], allow_secret_like=True)
        rules = {rule for _, rule, _ in structure.propose(doc, structure.load_settings(None)).values()}
        assert "other" not in {unified.rule_code(rule) for rule in rules}, rules
    # a rule naming a Word style, or sizes, is reported by its kind alone
    for rule, code in (("style map: Tk76 style", "style map"), ("heading_style: Tk76", "heading_style"),
                       ("based_on_style: Tk76", "based_on_style"), ("title_style: Tk76", "title_style"),
                       ("font size 14 pt against body 11 pt", "font size"), ("font size Tk76", "other"), ("Tk76: x", "other")):
        assert unified.rule_code(rule) == code, rule


# ---- the census: every text element and picture carried or counted by name
def test_the_census_balances_and_names_what_it_did_not_carry_by_kind_never_by_text(tmp_path: Path, capsys, monkeypatch) -> None:
    """A text element the reader neither carried nor counted fails the check, names the element kind
    and the count, and marks the document as needing a person."""
    body = ps("Keep this line") + p(_change("del", "<w:r><w:delText>gone words</w:delText></w:r>") + r("and this one"))
    run = _render(tmp_path, body)
    census = run["doc"]["counts"]["census"]
    assert census["balanced"] and census["text"] == {"total": 3, "carried": 2, "counted": {"deleted_text": 1}}
    assert run["codes"] == [0, 0, 0, 0]
    mark = ex.Census.mark
    monkeypatch.setattr(ex.Census, "mark", lambda self, el, reason: None if reason == "deleted_text" else mark(self, el, reason))
    run = run_pipeline(tmp_path / "in.docx", tmp_path / "broken", "SITE-TEST-01")
    assert run["codes"] == [0, 0, 1, 1]  # render writes the document for a person; check fails
    receipt = _receipt(capsys, _argv("check", tmp_path / "broken" / "in.lines.json", tmp_path / "broken" / "in.roles.txt"), 1)
    assert receipt["census_unaccounted"] == {"text: w:delText": 1}
    assert "census_unbalanced" in run["report"]["needs_person_because"]
    assert "gone" not in json.dumps([receipt, run["report"]])


def test_a_part_nothing_references_is_counted_and_flagged_not_read(tmp_path: Path) -> None:
    run = _render(tmp_path, p(r("Body line")), extra={"word/footer9.xml": part("ftr", p(r("Orphan footer words")))})
    census = run["doc"]["counts"]["census"]
    assert census["balanced"] and census["flagged"] == {"unknown_part_text": 1}
    assert "Orphan" not in run["markdown"]
    assert "text_not_carried" in run["report"]["needs_person_because"]


# ---- fields: the census reason of any text in or around a field comes from the field-kind table
_FFDATA = {
    "FORMTEXT": '<w:ffData><w:name w:val="F1"/><w:enabled/><w:textInput><w:default w:val="zqdefault"/></w:textInput></w:ffData>',
    "FORMDROPDOWN": ('<w:ffData><w:name w:val="F2"/><w:enabled/><w:ddList><w:result w:val="1"/><w:listEntry w:val="zqentry"/>'
                     '<w:listEntry w:val="zqchosen"/><w:listEntry w:val="zqother"/></w:ddList></w:ffData>'),
    "FORMCHECKBOX": '<w:ffData><w:name w:val="F3"/><w:enabled/><w:checkBox><w:sizeAuto/><w:checked/></w:checkBox></w:ffData>',
}
_POSITIONS: dict[str, Callable[[str, str], str]] = {  # of a field's head (begin, instruction) and tail (result, end)
    "own paragraph": lambda h, t: p(r("zqbefore")) + p(h + t) + p(r("zqafter")),
    "start of a heading": lambda h, t: p(r("zqbefore")) + p(h + t + r(" zqafter"), _HEADING),
    "mid paragraph": lambda h, t: p(r("zqbefore ") + h + t + r(" zqafter")),
    "in an instruction": lambda h, t: p(r("zqbefore ") + _fld("begin") + _instr(" IF ") + h + t + _instr(' = 1 "x" "y" ')
                                        + _fld("separate") + r(" zqouter") + _fld("end") + r(" zqafter")),
    "in a result": lambda h, t: p(r("zqbefore ") + field(" HYPERLINK zqtarget ", h + t) + r(" zqafter")),
    "spanning paragraphs": lambda h, t: p(r("zqbefore ") + h) + p(t + r(" zqafter"), _HEADING),
    "unterminated": lambda h, t: p(r("zqbefore ") + h + r(" zqafter")),
}
# One kind of each class of the table, every form field (each has its own rule), the formula (no letters), and an
# instruction without a kind. ADDIN is not among the definitions of ECMA-376 17.16.5; Word shows its result (where
# reference managers keep citations) and hides its data. DATA is not either: a kind the table does not know.
_CLASS_OF = {"ADDIN": "result", "=": "result", "TOC": "toc", "MACROBUTTON": "instruction", "FORMTEXT": "form",
             "FORMDROPDOWN": "form", "FORMCHECKBOX": "form", "LISTNUM": "computed", "XE": "hidden", "DATA": "unknown", "": "unknown"}


def _field_expectation(kind: str, result: bool, position: str) -> tuple[set[str], set[str]]:
    """(tokens carried, flagged census reasons), by class, written from the field contract:
    ECMA-376 17.16.5 for what each kind shows, 17.16.18 for a field that never ends."""
    if position == "unterminated":
        return set(), {"unterminated_field_text"}
    if position == "in an instruction":  # inside an IF's instruction: never shown
        return {"zqouter"}, set()
    not_carried = {"field_shown_not_carried"}
    match _CLASS_OF[kind]:
        case "result":
            return {"zqresult"} if result else set(), set()
        case "computed":
            return {"zqresult"} if result else set(), not_carried
        case "unknown":
            return set(), {"unknown_field_text"}
        case "instruction":
            return (set(), not_carried) if result or position == "spanning paragraphs" else ({"zqshown"}, set())
        case "form":  # a text form shows its result, else its default (17.16.10)
            if kind == "FORMTEXT":
                return {"zqresult" if result else "zqdefault"}, set()
            return {"zqchosen" if kind == "FORMDROPDOWN" else "check box"}, not_carried if result else set()
    return set(), set()


@pytest.mark.parametrize("kind", _CLASS_OF)
def test_every_field_kind_in_every_position_carries_or_counts_each_word(kind: str, tmp_path: Path) -> None:
    """No word Word shows in or around a field is lost without a flag: words before and after the
    field are carried in every position (a heading that starts with a field mark too), and the
    field's own text is carried, counted, or counted and flagged as its kind's class says."""
    assert {*ex.FIELD_KINDS.values(), "unknown"} == {*_CLASS_OF.values()}
    head = _fld("begin", _FFDATA.get(kind, "")) + _instr(f" {kind} zqarg zqshown ")
    tokens = "zqarg", "zqshown", "zqresult", "zqdefault", "zqentry", "zqchosen", "zqother", "check box", "zqouter"
    for position, body in _POSITIONS.items():
        for result in (True, False):
            doc = extracted(tmp_path, body(head, (_fld("separate") + r("zqresult") if result else "") + _fld("end")))
            text, census = "\n".join(texts(doc)), doc["counts"]["census"]
            where = kind, position, result
            assert census["balanced"], (where, census["unaccounted"], census["counted_twice"])
            assert "zqbefore" in text and "zqafter" in text, where
            assert ({t for t in tokens if t in text}, {*census["flagged"]}) == _field_expectation(kind, result, position), where
            if position in ("start of a heading", "spanning paragraphs"):
                [heading] = [x["text"] for x in doc["lines"] if x["heading_level"] == 1]
                assert heading.endswith("zqafter"), where


def test_simple_fields_follow_the_same_table(tmp_path: Path) -> None:
    """w:fldSimple: the instruction is an attribute (a value unit of the census)."""
    doc = extracted(tmp_path, p(r("zqa ") + simple(" MACROBUTTON NoMacro zqbutton ") + r(" zqb"))
                    + p(r("zqc ") + simple(" GOTOBUTTON zqmark zqjump ", "zqcopy") + r(" zqd"))
                    + p(r("zqe ") + simple(" PAGE ", "zqpage") + simple(" XE zqindex ", "zqhidden") + simple(" ZQUNLISTED ", "zqodd"))
                    + p(r("zqf ") + simple(" FORMTEXT ", "zqtyped")))
    # blanks inside a line are kept as written: the two around the field not carried stay
    assert texts(doc) == ["zqa zqbutton zqb", "zqc  zqd", "zqe zqpage", "zqf zqtyped"]
    census = doc["counts"]["census"]
    assert census["balanced"] and census["value"]["total"] == 6 and census["value"]["carried"] == 1
    assert census["flagged"] == {"field_shown_not_carried": 2, "unknown_field_text": 2}


def test_form_fields_and_content_controls_show_their_values(tmp_path: Path) -> None:
    """Legacy form fields (ECMA-376 17.16.17): a drop-down list shows the entry its result (else
    default) names, a check box its state; the values not shown are counted. A content control
    shows its content; its list items, date and check box state are counted."""
    def form(kind: str, data: str) -> str:
        return field(f" {kind} ", data=f"<w:ffData>{data}</w:ffData>")

    entries = "".join(f'<w:listEntry w:val="{x}"/>' for x in ("zqone", "zqtwo", "zqthree"))
    items = "".join(f'<w:listItem w:displayText="{x}" w:value="1"/>' for x in ("zqitem", "zqpick"))
    doc = extracted(tmp_path, p(
        r("Pick ") + form("FORMDROPDOWN", f'<w:ddList><w:default w:val="2"/>{entries}</w:ddList>') + r(" then ")
        + form("FORMCHECKBOX", '<w:checkBox><w:default w:val="1"/><w:checked w:val="0"/></w:checkBox>') + r(" and ")
        + form("FORMCHECKBOX", "<w:checkBox><w:default/></w:checkBox>"))
        + p(control(r("zqpick "), f"<w:dropDownList>{items}</w:dropDownList>")
            + control(r("zqday"), '<w:date w:fullDate="2026-01-02T00:00:00Z"/>')))
    assert texts(doc) == ["Pick zqthree then [check box: not checked] and [check box: checked]", "zqpick zqday"]
    census = doc["counts"]["census"]
    assert census["balanced"] and not census["flagged"]
    assert census["value"]["counted"] == {"control_list_entries": 2, "control_values": 1, "form_list_entries": 2}


def test_a_text_form_fields_default_is_carried_only_when_its_result_is_empty(tmp_path: Path) -> None:
    """ECMA-376 17.16.10: the default 'shall be displayed ... if its current run contents are empty'.
    With a result, the result is shown and the default counted. A hidden result is still the field's
    result, which is not empty: Word shows neither, so neither is carried and both are counted."""
    vanish = "<w:vanish/>"
    whole_field_hidden = field(" FORMTEXT ", r("zqtyped"), _FFDATA["FORMTEXT"]).replace("<w:r>", f"<w:r><w:rPr>{vanish}</w:rPr>")
    fields = [field(" FORMTEXT ", shown, _FFDATA["FORMTEXT"]) for shown in (None, "", r("zqtyped"), r("zqtyped", vanish))]
    doc = extracted(tmp_path, "".join(p(r("zqa ") + x + r(" zqb")) for x in [*fields, whole_field_hidden]))
    assert texts(doc) == ["zqa zqdefault zqb", "zqa zqdefault zqb", "zqa zqtyped zqb", "zqa  zqb", "zqa  zqb"]
    census = doc["counts"]["census"]
    assert census["balanced"] and not census["flagged"] and not census["counted_twice"]
    assert census["value"]["counted"] == {"form_field_default": 3} and census["text"]["counted"]["hidden_text"] == 2


def test_a_table_of_contents_drops_its_cached_lines_and_keeps_the_heading_and_the_words_around_it(tmp_path: Path) -> None:
    """A text box anchored inside it is a story of its own: the open field does not reach it."""
    doc = extracted(tmp_path, p(r("Contents follow ") + textbox(p(r("zqboxword"))) + _fld("begin") + _instr(' TOC \\o "1-3" ')
                                + _fld("separate") + r("zqentry\t2")) + p(r("zqsecond\t3"))
                    + p(_fld("end") + r("Restart the scheduler"), _HEADING) + p(r("Step text")))
    assert placed(doc) == [("body", "Contents follow"), ("textbox", "zqboxword"), ("body", "Restart the scheduler"), ("body", "Step text")]
    assert [x["heading_level"] for x in doc["lines"]] == [None, None, 1, None]
    counted = doc["counts"]["census"]["text"]["counted"]
    assert (counted["field_codes"], counted["toc_cached_text"]) == (1, 2)
    assert doc["counts"]["dropped"]["toc_cached_paragraphs"] == 1


def test_field_data_and_picture_bullets_are_no_false_alarm(tmp_path: Path) -> None:
    bullet = '<w:numPicBullet w:numPicBulletId="0"><w:pict><v:shape><v:imagedata r:id="rIdB"/></v:shape></w:pict></w:numPicBullet>'
    doc = extracted(tmp_path, p(r("Total ") + field(" = 1+1 ", r("2"), "<w:fldData>AAECAwQ=</w:fldData>")), numbering=part("numbering", bullet))
    census = doc["counts"]["census"]
    assert texts(doc) == ["Total 2"] and census["balanced"] and not census["flagged"]
    assert doc["counts"]["dropped"]["field_codes"] == 1


# ---- numbering at every level: ECMA-376 17.9.10, 17.9.25, 17.9.26 with MS-OI29500 2.1.282, 2.1.292
def _nine(own: str = "%{0}.", restart: dict[int, int] | None = None) -> str:
    return "".join(lvl(k, text=own.format(k + 1), extra=f'<w:lvlRestart w:val="{restart[k]}"/>' if k in (restart or {}) else "")
                   for k in range(9))


_OVERRIDDEN = "restart_under_start_override"  # open between the editions of the standard: flagged from there on


@pytest.mark.parametrize(("level", "walk", "plain", "started", "redefined"), [
    (0, [0, 0, 1, 0], "1. 2. 1. 3.", "5. 6. 1. 7.", "A) B) 1. C)"),
    (1, [0, 1, 1, 0, 1, 2, 1], "1. 1. 2. 2. 1. 1. 2.", f"1. 5. 6. 2. {_OVERRIDDEN} 1. {_OVERRIDDEN}", "1. A) B) 2. A) 1. B)"),
    (8, [*range(9), 8, 7, 8, 8], "1. " * 9 + "2. 2. 1. 2.", "1. " * 8 + f"5. 6. 2. {_OVERRIDDEN} {_OVERRIDDEN}",
     "1. " * 8 + "A) B) 2. A) B)"),
])
def test_every_level_counts_restarts_and_takes_its_overrides(
        level: int, walk: list[int], plain: str, started: str, redefined: str, tmp_path: Path) -> None:
    """Down to the level, the level again, its parent, the level (a restart), a deeper level, the level
    (not restarted by a deeper one). On a restart under a start override the editions disagree (1st ed.
    2.9.28: the override; 5th ed. 17.9.26 with 17.9.10 and 17.9.25: the level's start), so those items
    are flagged, unless the override equals the start. A start written in a level override is ignored
    by Word (MS-OI29500 2.1.292 b): not settled."""
    def got(override: str = "") -> str:
        return labels(tmp_path, numbering(num(1, level, override), levels=_nine()), walk)

    assert got() == got(start_at(1)) == plain
    assert got(start_at(5)) == started
    assert got(lvl(level, "upperLetter", f"%{level + 1})")) == redefined
    moved = got(lvl(level, "upperLetter", f"%{level + 1})", start=3)).split(" ")
    assert {label for label, at in zip(moved, walk, strict=True) if at == level} == {"override_level_start"}


@pytest.mark.parametrize(("rule", "want"), [
    (0, "1. 1. 1. 1. 2. 2. 3. 2. 4. 2. 5."), (1, "1. 1. 1. 1. 2. 2. 3. 2. 4. 2. 1."),
    (2, "1. 1. 1. 1. 2. 2. 3. 2. 1. 2. 1."), (3, "1. 1. 1. 1. 2. 2. 1. 2. 1. 2. 1."),
])
def test_level_restart_names_the_level_that_restarts_it(rule: int, want: str, tmp_path: Path) -> None:
    """17.9.10 with MS-OI29500 2.1.282 c: lvlRestart r restarts the level whenever a level up to
    r - 1 is used; 0 never; no element: any higher level."""
    assert labels(tmp_path, numbering(levels=_nine(restart={3: rule})), [0, 1, 2, 3, 3, 2, 3, 1, 3, 0, 3]) == want


def test_a_restart_rule_naming_a_level_not_higher_is_flagged(tmp_path: Path) -> None:
    got = labels(tmp_path, numbering(levels=_nine(restart={3: 4, 8: 8})), [0, 1, 2, 3, 3, 2, 8])
    assert got == "1. 1. 1. level_restart_rule level_restart_rule 2. level_restart_rule"


def test_lists_that_share_a_count_take_their_own_overrides_and_a_redefined_level_is_flagged(tmp_path: Path) -> None:
    path = "".join(lvl(k, text=".".join(f"%{j + 1}" for j in range(k + 1)) + ".") for k in range(9))
    continued = numbering(num(1), num(2, 2, start_at(7)), levels=path)
    assert labels(tmp_path, continued, [0, 1, 2, 2, 2, 1, 2, 2], [1, 1, 1, 2, 2, 2, 2, 1]) == (
        f"1. 1.1. 1.1.1. 1.1.7. 1.1.8. 1.2. {_OVERRIDDEN} {_OVERRIDDEN}")
    redefined = numbering(num(1), num(2, 0, lvl(0, "upperRoman")), levels=_nine())
    assert labels(tmp_path, redefined, [0, 0, 0], [1, 1, 2]) == "1. 2. override_shared_count"


def test_an_empty_numbered_item_takes_its_number_and_is_flagged_an_empty_bullet_is_not(tmp_path: Path) -> None:
    body = item("one") + item("") + item("three") + item("", 1) + item("four")
    doc = extracted(tmp_path, body, numbering=numbering(levels=lvl() + lvl(1, "bullet", "o")))
    assert [(x["num_label"], x["text"]) for x in doc["lines"]] == [("1.", "one"), ("3.", "three"), ("4.", "four")]
    assert doc["counts"]["empty_numbered_items"] == 1


_IN_A_BOX = p(r("zqanchor") + textbox(item("zqbox")))


@pytest.mark.parametrize(("body", "parts"), [
    (item("zqone"), {"header": part("hdr", item("zqmargin"))}),
    (item("zqone"), {"footer": part("ftr", item("zqmargin"))}),
    (item("zqone") + _IN_A_BOX, {}),
    (_IN_A_BOX * 2, {}),
    (item("zqone") + p(r("zqanchor") + refer()), {"footnotes": notes(item("zqnote"))}),
    (item("zqone") + p(r("zqanchor") + refer(1, "comment")), {"comments": notes(item("zqcomment"), tag="comment")}),
], ids=["header", "footer", "text box", "two text boxes", "footnote", "comment"])
def test_a_list_used_in_more_than_one_story_prints_no_number_and_is_flagged(body: str, parts: dict[str, str], tmp_path: Path) -> None:
    """ECMA-376 17.9 does not say how a count runs across stories (header, footer, note, text box,
    comment): every item of a list used in more than one is carried with no number and flagged. A
    conservative reading, awaiting a check in Word."""
    doc = extracted(tmp_path, body, numbering=numbering(), **parts)
    items = [x for x in doc["lines"] if x["num_level"] is not None and x["where"] not in ("header", "footer")]
    assert items and all((x["num_label"], x["num_unrendered"]) == ("", "list_in_several_stories") for x in items)
    assert doc["counts"]["unrendered_numbering"]["list_in_several_stories"] >= len(items)


# ---- the label check reads the labels the Markdown prints, apart from the formatter
def test_the_label_decoder_reads_back_every_value_the_formatter_prints() -> None:
    hebrew1 = [*range(1, 12), 15, 16, *range(20, 100, 10), 100, 200, 300, 400, 123]
    for fmt, values in (("decimal", range(500)), ("decimalZero", range(1, 500)), ("lowerLetter", range(1, 781)),
                        ("upperLetter", range(1, 781)), ("lowerRoman", range(1, 4000)), ("upperRoman", range(1, 4000)),
                        ("hebrew1", hebrew1), ("hebrew2", [*range(1, 23), 123])):
        assert [n for n in values if unified.decode_number(nb.format_number(n, fmt) or "", fmt) != n] == [], fmt
    assert {(fmt, n) for fmt, n in (("lowerLetter", 781), ("upperRoman", 4000), ("upperRoman", 0), ("decimalZero", 0),
                                    ("hebrew1", 12), ("hebrew1", 17), ("hebrew1", 21), ("hebrew1", 101), ("hebrew2", 23),
                                    ("ordinal", 1)) if nb.format_number(n, fmt) is not None} == set()
    # the general formatting switch examples (ECMA-376 17.16.4.3), in reading order
    assert nb.format_number(123, "hebrew1") == "".join(map(chr, (0x5E7, 0x5DB, 0x5D2)))
    assert nb.format_number(123, "hebrew2") == chr(0x200F) + chr(0x5EA) * 5 + chr(0x5DE)


def _numbered(tmp_path: Path) -> dict[str, Any]:
    levels = lvl(0, "upperRoman", "Step %1:") + lvl(1, "lowerLetter", "%1.%2)")
    cell = table([[ps("Who"), ps("What")], [ps("Operator"), item("Halt the reader", 1)]])
    return _render(tmp_path, item("Stop") + item("Drain", 1) + item("Start") + cell, numbering=numbering(levels=levels))


def test_the_label_check_reads_the_printed_label_not_the_record(tmp_path: Path, capsys) -> None:
    run = _numbered(tmp_path)
    assert run["codes"] == [0, 0, 0, 0]
    argv = _argv("check", tmp_path / "out" / "in.lines.json", tmp_path / "out" / "in.roles.txt")
    md, lines = Path(argv[1]), Path(argv[3])

    def told(doc: dict[str, Any], code: int) -> tuple[int, ...]:
        lines.write_text(json.dumps(doc), encoding="utf-8")
        receipt = _receipt(capsys, argv, code)
        return tuple(receipt[k] for k in ("missing", "extra", "labels_checked", "labels_mismatched"))

    assert told(run["doc"], 0) == (0, 0, 4, 0)
    run["doc"]["numbering"][2]["values"] = [5]  # the third item counted wrong
    assert told(run["doc"], 1) == (0, 0, 4, 1)
    run["doc"]["numbering"][2]["values"] = [2]
    # a label changed the same way in the lines file and the Markdown, its record untouched
    _line(run["doc"], "Drain")["num_label"] = "I.b)"
    rows = run["doc"]["lines"][-1]["rows"]
    rows[1][1] = rows[1][1].replace("II.a)", "II.b)")
    md.write_text(run["markdown"].replace("I.a)", "I.b)"), encoding="utf-8")  # II.a) too
    assert told(run["doc"], 1) == (0, 0, 4, 2)


def test_a_formatter_wrong_the_same_way_everywhere_fails_render(tmp_path: Path, monkeypatch) -> None:
    real = nb.format_number
    monkeypatch.setattr(nb, "format_number", lambda n, fmt: "III" if (fmt, n) == ("upperRoman", 2) else real(n, fmt))
    run = _numbered(tmp_path)
    assert run["codes"][2] != 0 and run["report"] == {}


# ---- bounded time
def test_many_vml_pictures_in_one_drawing_take_linear_time(tmp_path: Path) -> None:
    def seconds(n: int) -> float:
        shapes = "".join(f'<v:shape alt="p{i}"><v:imagedata r:id="rId1"/></v:shape>' for i in range(n))
        path = package(tmp_path / f"v{n}.docx", p(f"<w:r><w:pict>{shapes}</w:pict></w:r>"))
        best = float("inf")
        for _ in range(2):
            start = time.perf_counter()
            doc = ex.extract(path)
            best = min(best, time.perf_counter() - start)
        assert doc["counts"]["images"]["total"] == n
        return best

    small, large = seconds(500), seconds(4000)
    assert large / small < 20  # linear: about 8; the quadratic lookup it replaces: about 64


# ---- boundaries
def test_the_tool_loads_the_standard_library_and_no_ingest_retrieve_or_agent_module() -> None:
    """The launch boundary: no PDF or model library, no module of the service."""
    probe = ("import importlib, json, sys\n"
             "importlib.import_module('rosetta.tools.docx_unify.cli')\n"
             "own = {m.split('.')[1] for m in sys.modules if m.startswith('rosetta.')}\n"
             "print(json.dumps([sorted({m.split('.')[0] for m in sys.modules if not m.startswith('_')} - set(sys.stdlib_module_names)),"
             " sorted(own & {'agent', 'ingest', 'retrieve'})]))\n")
    done = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=False,
                          env={"PYTHONPATH": str(SRC), "PATH": "/usr/bin:/bin"})
    assert done.returncode == 0, done.stderr[-800:]
    assert json.loads(done.stdout.strip().splitlines()[-1]) == [["rosetta"], []]


def test_nothing_in_ingest_retrieve_or_agent_imports_the_tool() -> None:
    offenders = [str(path.relative_to(SRC)) for area in ("ingest", "retrieve", "agent")
                 for path in (SRC / "rosetta" / area).rglob("*.py")
                 if "docx_unify" in path.read_text(encoding="utf-8")]
    assert offenders == []


def test_an_english_unified_document_converts_with_the_markdown_converter(tmp_path: Path, capsys) -> None:
    """For a document in printable Latin-1 the existing converter is the next step; Hebrew waits."""
    argv = {}
    for family, start in (("F1styled", 0), ("F7hebrew", 140)):
        docx = build(family, 1, start, tmp_path)[0]
        assert run_pipeline(docx, tmp_path / "md", docx.stem)["codes"] == [0, 0, 0, 0]
        argv[family] = ["markdown", "--src", str(tmp_path / "md" / f"{docx.stem}.md"), "--out-dir", str(tmp_path / "pdf")]
    capsys.readouterr()
    assert text_to_pdf.main(argv["F1styled"]) == 0
    assert json.loads(capsys.readouterr().out)["bookmarks"] == 3
    assert text_to_pdf.main(argv["F7hebrew"]) == 2
    assert "printable Latin-1 only" in capsys.readouterr().err


# ---- the transported form end to end: Word, the tool, ingest, the stored points
_RT_SOURCE = "Tk, gibui v2.docx"  # a comma and a blank in the file name: Source is split from the right
_RT_HEADER = {"kind": "procedure", "area": "גיבוי לילה", "audience": "Tk operators", "owner": "צוות" + _RLM + " RUN",
              "status": "current", "reviewed": "2026-11-02", "review_by": "2027-05-02", "migrated": "2026-11-30",
              "version": "2.1", "english_title": "Tk nightly backup, part 2: restore", "english_summary": "Tk restores the night's copy."}


def _rt_document(tmp_path: Path, doc_id: str, body: str, force: dict[str, str], header: dict[str, str], **parts: Any) -> dict[str, Any]:
    """The four commands on a document of its own folder, these roles set by a person; the Markdown goes into the corpus."""
    work = tmp_path / doc_id
    work.mkdir()
    docx = package(work / _RT_SOURCE, body, **parts)
    lines, roles = _proposed(work, docx)
    doc = _load(lines)
    role_map = _roles_in(roles, lines) | {x["n"]: (force[x["text"]], "person", True) for x in doc["lines"] if x.get("text") in force}
    roles.write_text(structure.roles_text(doc, role_map), encoding="utf-8")
    options = [x for key, value in header.items() for x in ("--" + key.replace("_", "-"), value)]
    assert cli(_argv("render", lines, roles, *options, doc_id=doc_id)) == cli(_argv("check", lines, roles, doc_id=doc_id)) == 0
    (tmp_path / "corpus").mkdir(exist_ok=True)
    (tmp_path / "corpus" / f"{doc_id}.md").write_bytes((work / f"{doc_id}.md").read_bytes())
    return {"sha256": hashlib.sha256(docx.read_bytes()).hexdigest(), "report": _load(work / f"{doc_id}.report.json"),
            "guessed": [x["text"] for x in doc["lines"] if not role_map[x["n"]][2]]}


class _Store(PointStore):
    def update_collection_aliases(self, ops: list[Any]) -> bool:
        """A first publication only names its collection."""
        self.aliases.update({op.create_alias.alias_name: op.create_alias.collection_name for op in ops})
        return True


def _rt_ingest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, list[dict[str, Any]]]:
    """The payloads the ingest command publishes from the corpus folder, by document."""
    for key in list(os.environ):
        if key.startswith(("INGEST_", "QDRANT_", "EMBED_", "DENSE_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.setenv("ALLOW_HASH_MODE", "true")
    monkeypatch.setattr(run_ingest, "ProcessPoolExecutor", lambda max_workers, mp_context, **_: ThreadPoolExecutor(max_workers=max_workers))
    store = _Store(exists=False)
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: store)
    assert run_ingest.main(["--src", str(tmp_path / "corpus"), "--progress", str(tmp_path / "inventory.jsonl"), "--workers", "1"]) == 0
    by_doc: dict[str, list[dict[str, Any]]] = {}
    for point in store.points_for("mainframe_manuals"):
        by_doc.setdefault(point.payload["doc_id"], []).append(dict(point.payload))
    return by_doc


def test_the_tools_markdown_is_stored_by_the_real_reader_as_the_author_wrote_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """What an author typed in Word is what ingest stores, the outline is the author's headings, every
    header field arrives under its key with its exact value, and each change the contract allows is
    counted in the tool's report, never silent."""
    authors, big = [author for author, _ in _ROUND_TRIP], '<w:b/><w:sz w:val="32"/>'
    typed = _rt_document(
        tmp_path, "SITE-RT-LINES", p(r("Tk lines"), _TITLE) + p(r("Tk marks"), _HEADING) + ps(*authors) + p(r("Tk cards"), _HEADING)
        + ps(*_CARDS, "Tk a\tb  c   ") + table([[ps("Field"), ps("Value")], [ps("a|b"), ps("one", "two")]]), {}, {})
    procedure = _rt_document(
        tmp_path, "SITE-RT-PROC", p(r("נוהל גיבוי"), _TITLE) + p(r("פרק א"), _HEADING) + ps("Tk restore") + item("Tk first step")
        + item("Tk sub item", 1) + item("Tk second step") + _laid_out("Step 1", "Prepare", big)[0]
        + ps("Tk body text of the procedure, a sentence of ordinary words."),
        {"פרק א": "SECTION", "Tk restore": "PROC"}, _RT_HEADER, numbering=numbering(levels=lvl() + lvl(1, "lowerLetter", "%2)")))
    stored = _rt_ingest(tmp_path, monkeypatch)
    assert sorted(stored) == ["SITE-RT-LINES", "SITE-RT-PROC"]
    got = {doc_id: [line for point in points for line in point["text"].split("\n")] for doc_id, points in stored.items()}

    # every mark and card as typed, one card per line; the line's trailing blanks dropped and a wrapped
    # cell's two paragraphs joined by one blank, each counted; a cell's bar as typed
    lines = got["SITE-RT-LINES"]
    assert [x for x in [*authors, *_CARDS, "Tk a\tb  c", "| Field | Value |", "| a|b | one two |"] if lines.count(x) != 1] == []
    assert lines[lines.index(_CARDS[0]):][:len(_CARDS)] == _CARDS
    assert typed["report"]["changed_blanks"] == {"trailing_blanks_dropped": 1, "cell_lines_joined": 1}
    assert "lines_joined" in typed["report"]["needs_person_because"]

    # the outline: the author's headings and levels; the unstyled heading inferred and flagged. A sub-item's
    # indent is Markdown structure: the chunker drops a paragraph's leading blanks
    assert [x for x in ("1. Tk first step", "a) Tk sub item", "2. Tk second step", "Step 1\tPrepare",
                        "Tk body text of the procedure, a sentence of ordinary words.") if got["SITE-RT-PROC"].count(x) != 1] == []
    toc = [entry[:2] for entry in read_text_document(tmp_path / "corpus" / "SITE-RT-PROC.md").parsed.toc]
    assert toc == [(2, "פרק א"), (3, "Tk restore"), (2, "Step 1 Prepare")]  # the leading # line is the title
    assert {"פרק א > Tk restore", "Step 1 Prepare"} <= {point["heading_path"] for point in stored["SITE-RT-PROC"]}
    assert procedure["guessed"] == ["Step 1\tPrepare"] and procedure["report"]["headings"]["inferred"] == 1
    assert "inferred_headings" in procedure["report"]["needs_person_because"] and procedure["report"]["changed_blanks"] == {}

    # every header field the tool writes, on every chunk, under its key with its exact value
    for doc_id, run, values in (("SITE-RT-LINES", typed, dict.fromkeys(_RT_HEADER, "not stated")), ("SITE-RT-PROC", procedure, _RT_HEADER)):
        want = {f"header_{key}": value for key, value in values.items()} | {
            "header_source": f"{_RT_SOURCE}, sha256 {run['sha256']}, migrated {values['migrated']}", "header_source_file": _RT_SOURCE,
            "header_source_sha256": run["sha256"]}
        for point in stored[doc_id]:
            assert {k: v for k, v in point.items() if k.startswith("header_")} == want, doc_id
            assert point["text_kind"] == "markdown"
    assert {point["title"] for point in stored["SITE-RT-PROC"]} == {"נוהל גיבוי"}
