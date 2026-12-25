"""Synthetic .docx documents for the docx_unify tests (standard library only; original invented
content). 8 style families x 6 variants, each with a model-level oracle (the expect dict): a
family is consistent within itself and differs from the others in how headings, steps,
warnings and the title are made. Also a small package builder for one-rule cases."""

from __future__ import annotations

import base64
import random
import zipfile
from pathlib import Path
from typing import Any, NamedTuple
from xml.sax.saxutils import escape as esc

_OOXML, _MS = "http://schemas.openxmlformats.org", "http://schemas.microsoft.com"
NS = " ".join(f'xmlns:{prefix}="{uri}"' for prefix, uri in (
    ("w", f"{_OOXML}/wordprocessingml/2006/main"), ("r", f"{_OOXML}/officeDocument/2006/relationships"),
    ("wp", f"{_OOXML}/drawingml/2006/wordprocessingDrawing"), ("a", f"{_OOXML}/drawingml/2006/main"),
    ("pic", f"{_OOXML}/drawingml/2006/picture"), ("mc", f"{_OOXML}/markup-compatibility/2006"),
    ("wps", f"{_MS}/office/word/2010/wordprocessingShape"), ("v", "urn:schemas-microsoft-com:vml")))
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")
REL = f"{_OOXML}/officeDocument/2006/relationships/"
XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'


class Family(NamedTuple):
    """How it writes its headings (a style id by level, or their look), steps, warnings and title."""
    heading: str
    steps: str
    warn: str
    title: str
    sections: bool = False
    he: bool = False


FAMILIES = {
    "F1styled": Family("Heading{}", "numpr", "bold_label", "prop", sections=True),
    "F2custom": Family("Custom{}", "stylenum", "plain", "prop", sections=True),
    "F3local": Family("berschrift{}", "numpr", "box", "header"),
    "F4bold": Family("bold", "typed_dot", "bold_label", "first_bold"),
    "F5caps": Family("size", "typed_step", "box", "stale_prop", sections=True),
    "F6table": Family("bold", "table", "plain", "textbox"),
    "F7hebrew": Family("Heading{}", "numpr", "bold_label", "prop", he=True),
    "F8hebbold": Family("bold", "typed_dot", "plain", "header", he=True),
}
_WORDS = "Halden Corvin Merrow Tessel Ardent Lowen Pallas Quill Sable Brant Orrin Vesper"
WORDS = _WORDS.split()
_LETTERS = "א ב ג ד ה ו ז ח ט י יא יב יג יד טו טז יז יח יט כ כא כב כג כד כה כו כז כח כט ל"
HE_NUM = dict(enumerate(_LETTERS.split(), 1))
# The texts of a procedure, in English and (True) in Hebrew; {word}, {up} and {code} are its own.
TEXTS: dict[bool, dict[str, Any]] = {
    False: {
        "title": "{word} operations handbook part {part}", "owner": "Owner: operations team; review by {review}",
        "section": "Routine operations",
        "name": ["Restart the {word} batch scheduler", "Fail over the {word} tape pool", "Rotate the {word} print spooler",
                 "Drain the {word} message broker", "Restore the {word} backup catalog"],
        "approver": "The shift lead approves the {word} procedure before it starts",
        "decoy": ["Operators often skip this: ", "Read every step before you touch the console.", " It saves time later."],
        "before": "Before you start",
        "preconditions": ["The {word} system must be in standby state", "A change ticket of class C{code} is open"],
        "warnings": ["WARNING: Do not run this procedure during the nightly batch window of {word}",
                     "CAUTION: The next step disconnects users from {word} so tell them first"],
        "layout": ["Contact the operations desk on extension 4410.", "Keep this page beside the console."],
        "columns": ["Step", "Action", "Expected result"],
        "steps": ["Open the {word} console and select panel P{code}",
                  "Run the command HX{code} STOP {up} and check for return code 0",
                  "Set {word} to maintenance mode with switch M{code}",
                  "Run the command HX{code} START {up} and wait for message {up}{code}I",
                  "If error {up}{code}E appears go to the last step and report it",
                  "Check in report R{code} that every {word} component is active"],
        "any": ["Confirm that the job queue is empty", "Notify the operations desk by phone", "Record the time in the shift log",
                "Wait five minutes before you continue", "Check that no alert is open on the main board"],
        "counter": "Check counter K{code}-# on the {word} panel and record every deviation in the shift log as the general "
                   "site operating instructions require",
        "substeps": ["Tick box A{code}", "Tick box B{code}"],
        "old": " (old method)", "inserted": " twice", "deleted": " once",
        "note": "Note: steps after this point need the second operator.",
        "verify": "The procedure is complete when panel P{code} shows green status",
    },
    True: {
        "title": "נהלי תפעול {word} - מסמך {part}", "owner": "בעלים: צוות תפעול; תאריך סקירה {review}",
        "section": "תפעול שוטף",
        "name": ["הפעלה מחדש של מתזמן האצוות {word}", "העברה לאתר הגיבוי של מאגר הקלטות {word}", "החלפה של מנהל ההדפסות {word}",
                 "ריקון של מתווך ההודעות {word}", "שחזור של קטלוג הגיבויים {word}"],
        "approver": "ראש המשמרת מאשר את הנוהל של {word} לפני הביצוע",
        "decoy": ["מפעילים נוטים לדלג: ", "קרא את כל השלבים לפני שנוגעים במסוף.", " זה חוסך זמן."],
        "before": "לפני שמתחילים",
        "preconditions": ["המערכת {word} חייבת להיות במצב המתנה", "קיים כרטיס שינוי פתוח מסוג C{code}"],
        "warnings": ["אזהרה: אין לבצע נוהל זה בזמן חלון האצווה הלילי של {word}",
                     "זהירות: השלב הבא מנתק משתמשים מ-{word} ויש להודיע להם מראש"],
        "layout": ["פנה למוקד התפעול בשלוחה 4410.", "השאר דף זה ליד המסוף."],
        "columns": ["שלב", "פעולה", "תוצאה צפויה"],
        "steps": ["פתח את מסוף הבקרה של {word} ובחר בלוח P{code}", "הרץ את הפקודה HX{code} STOP {up} ובדוק שהתקבל קוד 0",
                  "העבר את {word} למצב תחזוקה בעזרת המתג M{code}", "הרץ את הפקודה HX{code} START {up} והמתן להודעה {up}{code}I",
                  "אם מתקבלת שגיאה {up}{code}E עבור לשלב האחרון ודווח", "בדוק בדוח R{code} שכל הרכיבים של {word} פעילים"],
        "any": ["ודא שתור העבודות ריק לפני שממשיכים", "הודע למוקד התפעול בטלפון", "רשום את השעה ביומן המשמרת",
                "המתן חמש דקות ואז בדוק את מצב המערכת", "בדוק שאין התראה פתוחה בלוח הראשי"],
        "counter": "בדוק את המונה K{code}-# בלוח של {word} ויש לתעד כל חריגה ביומן המשמרת בהתאם להנחיות התפעול הכלליות של האתר",
        "substeps": ["סמן את התיבה A{code}", "סמן את התיבה B{code}"],
        "old": " (שיטה ישנה)", "inserted": " פעמיים", "deleted": " פעם אחת",
        "note": "הערה: השלבים הבאים דורשים מפעיל שני.",
        "verify": "הנוהל הושלם כאשר לוח P{code} מציג מצב ירוק",
    },
}


def make_proc(k: int, j: int, he: bool, rng: random.Random) -> dict[str, Any]:
    """One invented procedure as a model, its texts and its steps: the oracle is this dict."""
    word = WORDS[k % len(WORDS)]
    own = {"word": word, "up": word.upper(), "code": 100 + 7 * k, "part": j + 1, "review": "2024-03-01" if j == 5 else "2026-09-01"}
    t = {key: [x.format(**own) for x in text] if isinstance(text, list) else text.format(**own) for key, text in TEXTS[he].items()}
    texts = [t["steps"][i // 2] if i % 2 == 0 and i < 12 else t["any"][(k + i // 2) % 5] if i < 10 else t["counter"].replace("#", str(i))
             for i in range(30 if j == 4 else rng.randint(5, 8))]
    steps = [{"text": x, "image_only": False, "substeps": [{"text": s} for s in t["substeps"]] if i == 1 else []} for i, x in enumerate(texts)]
    return t | {"name": t["name"][k % 5], "steps": steps, "warnings": [{"text": x} for x in t["warnings"]], "code": own["code"]}


class Doc:
    def __init__(self, family: Family) -> None:
        self.family = family
        self.body: list[str] = []
        self.lists: list[int] = []  # the abstract list of each list
        self.rels: list[tuple[str, str, str]] = []
        self.counted = 0  # the steps of the list a style numbers

    def run(self, text: str, bold: bool = False, size: int | None = None, caps: bool = False) -> str:
        he = self.family.he
        rpr = ("<w:b/>" + "<w:bCs/>" * he) * bold + (f'<w:sz w:val="{size}"/><w:szCs w:val="{size}"/>' if size else "")
        rpr += "<w:caps/>" * caps + "<w:rtl/>" * he
        # Word splits runs in the middle of words (spell-check, revision ids)
        cut = len(text) // 2 + 1 if len(text) > 6 else len(text)
        return '<w:proofErr w:type="spellStart"/>'.join(
            f'<w:r w:rsidRPr="00A1{i}F3C">{f"<w:rPr>{rpr}</w:rPr>" if rpr else ""}<w:t xml:space="preserve">{esc(piece)}</w:t></w:r>'
            for i, piece in enumerate((text[:cut], text[cut:])) if piece)

    def p(self, text: str = "", style: str | None = None, num: tuple[int, int] | None = None,
          inner: str | None = None, **look: Any) -> str:
        ppr = f'<w:pStyle w:val="{style}"/>' if style else ""
        ppr += f'<w:numPr><w:ilvl w:val="{num[1]}"/><w:numId w:val="{num[0]}"/></w:numPr>' if num else ""
        ppr += "<w:bidi/>" * self.family.he
        content = self.run(text, **look) if inner is None else inner
        return f'<w:p w:rsidR="00B20A11">{f"<w:pPr>{ppr}</w:pPr>" if ppr else ""}{content}</w:p>'

    def new_list(self, abstract: int) -> int:
        self.lists.append(abstract)
        return len(self.lists)

    def image(self, alt: str | None = None) -> str:
        number = len(self.rels) + 1
        self.rels.append((f"rIdImg{number}", REL + "image", f"media/image{number}.png"))
        return picture(number, f"rIdImg{number}", alt)

    def heading(self, text: str, level: int) -> str:
        look = self.family.heading
        if "{}" in look:
            return self.p(text, style=look.format(level))
        if look == "bold":
            return self.p(text, bold=True)
        return self.p(text, size=32 if level == 1 else 28, caps=level == 1, bold=level == 2)

    def warning(self, text: str) -> str:
        if self.family.warn == "box":
            return table([[self.p(text)]])
        label, _, rest = text.partition(":")
        return self.p(inner=self.run(label + ":", bold=True) + self.run(rest)) if self.family.warn == "bold_label" else self.p(text)


def picture(number: int, rid: str, alt: str | None) -> str:
    descr = f' descr="{esc(alt)}"' if alt else ""
    return ('<w:r><w:drawing><wp:inline distT="0" distB="0" distL="0" distR="0"><wp:extent cx="3000000" '
            f'cy="2000000"/><wp:docPr id="{number}" name="Picture {number}"{descr}/><a:graphic><a:graphicData '
            f'uri="{_OOXML}/drawingml/2006/picture"><pic:pic><pic:nvPicPr>'
            f'<pic:cNvPr id="{number}" name="image{number}.png"/><pic:cNvPicPr/></pic:nvPicPr><pic:blipFill>'
            f'<a:blip r:embed="{rid}"/></pic:blipFill><pic:spPr/></pic:pic></a:graphicData></a:graphic>'
            "</wp:inline></w:drawing></w:r>")


def textbox(inner: str) -> str:
    """A text box as Word writes it: the wps shape and a VML fallback copy of the same text."""
    held = f"<w:txbxContent>{inner}</w:txbxContent>"
    return ('<w:r><mc:AlternateContent><mc:Choice Requires="wps"><w:drawing><wp:anchor><wp:docPr id="90" '
            f'name="Text Box 2"/><a:graphic><a:graphicData uri="{_MS}/office/word/2010/wordprocessingShape">'
            f"<wps:wsp><wps:txbx>{held}</wps:txbx></wps:wsp></a:graphicData></a:graphic></wp:anchor></w:drawing></mc:Choice>"
            f"<mc:Fallback><w:pict><v:shape><v:textbox>{held}</v:textbox></v:shape></w:pict></mc:Fallback></mc:AlternateContent></w:r>")


def table(rows: list[list[str]], borders: bool = True) -> str:
    lines = '<w:tblBorders><w:top w:val="single"/></w:tblBorders>' * borders
    return f"<w:tbl><w:tblPr>{lines}</w:tblPr>" + "".join(
        "<w:tr>" + "".join(f"<w:tc><w:tcPr/>{cell}</w:tc>" for cell in row) + "</w:tr>" for row in rows) + "</w:tbl>"


def _deleted(number: int, text: str) -> str:
    return (f'<w:del w:id="{number}" w:author="A. Writer"><w:r><w:delText xml:space="preserve">{esc(text)}</w:delText>'
            "</w:r></w:del>")


def build(fam: str, j: int, k0: int, outdir: Path) -> tuple[Path, dict[str, Any]]:
    """One generated document and its oracle. Variant 0 is plain; 1 holds pictures; 2 tracked changes and a comment;
    3 a table of contents, a decoy heading and a layout table; 4 a long list; 5 is a stale near-duplicate of 0."""
    family = FAMILIES[fam]
    d, rng = Doc(family), random.Random(f"{fam}-{j % 5}")
    procs = [make_proc(k0 + j % 5 * 3 + i, j, family.he, rng) for i in range({1: 2, 2: 2, 3: 3}.get(j, 1))]
    title, owner = procs[0]["title"], procs[0]["owner"]
    exp: dict[str, Any] = {
        "language": "he" if family.he else "en", "title": title, "procedures": procs,
        "images": {"total": 2 * (j == 1), "without_any_text": int(j == 1)}, "must_appear": [owner],
        "must_not_appear": ["DELETEDMARK", "COMMENTMARK", "DELETEDPARA"] if j == 2 else [],
        "decoys_not_headings": [procs[0]["decoy"][1]] if j == 3 else [], "near_duplicate_of": f"SITE-{fam.upper()}-01" if j == 5 else None}
    if family.title == "textbox":
        d.body.append(d.p(inner=textbox(d.p(title, bold=True))))
    if family.title in ("first_bold", "stale_prop"):
        d.body.append(d.p(title, bold=True, size=36))
    d.body.append(d.p(owner))
    if j == 3 and "{}" in family.heading:  # a table of contents field with cached entries: never headings or steps
        begin, separate, end = (f'<w:r><w:fldChar w:fldCharType="{kind}"/></w:r>' for kind in ("begin", "separate", "end"))
        d.body.append(d.p(inner=begin + '<w:r><w:instrText xml:space="preserve"> TOC \\o "1-3" \\h </w:instrText></w:r>' + separate
                          + d.run(procs[0]["name"] + "\t2")) + d.p(inner=d.run(procs[1]["name"] + "\t3") + end))
    for i, pr in enumerate(procs):
        _procedure(d, exp, pr, i, j)
    page = ('<w:p><w:r><w:t xml:space="preserve">Page </w:t></w:r><w:fldSimple w:instr=" PAGE "><w:r><w:t>1</w:t>'
            "</w:r></w:fldSimple></w:p>")
    comment = '<w:comment w:id="1" w:author="R. Viewer"><w:p><w:r><w:t>COMMENTMARK is this still right?</w:t></w:r></w:p></w:comment>'
    docx = package(outdir / f"SITE-{fam.upper()}-{j + 1:02d}.docx", "".join(d.body),
                   core_title={"prop": title, "stale_prop": "Document1"}.get(family.title, ""),
                   header=part("hdr", (d.p(title) if family.title == "header" else "") + page),
                   comments=part("comments", comment * (j == 2)), numbering=numbering_xml(d.lists), rels=d.rels, media=len(d.rels))
    return docx, exp


def _procedure(d: Doc, exp: dict[str, Any], pr: dict[str, Any], pi: int, j: int) -> None:
    family, add = d.family, d.body.append
    if family.sections and pi == 0:
        add(d.heading(pr["section"], 1))
    add(d.heading(pr["name"], 2 if family.sections else 1))
    add(d.p(pr["approver"]))
    if j == 3 and pi == 0:
        before, decoy, after = pr["decoy"]
        add(d.p(inner=d.run(before) + d.run(decoy, bold=True) + d.run(after)))
    add(d.p(pr["before"] + ":") if family.heading == "bold" else d.p(pr["before"], bold=True))
    bullets, listed = d.new_list(1), d.new_list(2 if family.he else 0)
    for text in pr["preconditions"]:
        add(d.p(text, num=(bullets, 0)) if family.steps in ("numpr", "stylenum") else d.p("- " + text))
    add(d.warning(pr["warnings"][0]["text"]))
    if j == 3 and pi == 1:  # a layout table: two columns placing text beside text
        add(table([[d.p(text) for text in pr["layout"]]], borders=False))
        exp["must_appear"] += pr["layout"]
    rows = [[d.p(text, bold=True) for text in pr["columns"]]]
    for n, st in enumerate(pr["steps"], 1):
        if n == 4:
            caution = pr["warnings"][1]["text"]
            if family.steps == "table":
                rows.append([d.p(), d.p(caution), d.p()])
            else:
                add(d.warning(caution))
        if j == 5 and n == 3:
            st["text"] += pr["old"]
        st["label"] = {"numpr": HE_NUM[n] if family.he else str(n), "stylenum": str(d.counted + n), "table": str(n),
                       "typed_dot": f"{n}.", "typed_step": f"Step {n}:"}[family.steps]
        text, more = st["text"], ""
        if j == 1 and pi == 0 and n == 3:
            alt = f"Screenshot of panel P{pr['code']} with the Confirm button marked"
            more = d.image(alt)
            exp["must_appear"].append(alt)
        if j == 1 and pi == 0 and n == 5:
            more, text = d.image(), ""
            st.update(text="", image_only=True)
        if j == 2 and pi == 0 and n == 1:  # a tracked insertion and deletion inside a step, and a comment
            more = (f'<w:ins w:id="5" w:author="A. Writer">{d.run(pr["inserted"])}</w:ins>' + _deleted(6, pr["deleted"] + " DELETEDMARK")
                    + '<w:commentRangeStart w:id="1"/><w:commentRangeEnd w:id="1"/><w:r><w:commentReference w:id="1"/></w:r>')
            st["text"] += pr["inserted"]
        typed = family.steps.startswith("typed")
        content = d.run(f"{st['label']} {text}" if typed else text) + more
        subs = list(zip("ab", (sub["text"] for sub in st["substeps"]), strict=False))
        if family.steps == "table":
            rows.append([d.p(st["label"]), d.p(inner=content), d.p("" if n % 2 else "OK")])
            rows += [[d.p(f"{n}{mark}"), d.p(text), d.p()] for mark, text in subs]
        elif family.steps == "numpr":
            d.body += [d.p(style="ListParagraph", num=(listed, 0), inner=content),
                       *(d.p(text, style="ListParagraph", num=(listed, 1)) for _, text in subs)]
        else:
            d.body += [d.p(style=None if typed else "StepPara", inner=content), *(d.p(f"{mark}{'.' if typed else ')'} {text}") for mark, text in subs)]
        if j == 4 and n == 15 and family.steps != "table":  # a note interrupts the list, then it continues
            add(d.p(pr["note"]))
            exp["must_appear"].append(pr["note"])
    d.counted += len(pr["steps"])
    if family.steps == "table":
        add(table(rows))
    add(d.p(pr["verify"]))
    if j == 2 and pi == 1:  # a wholly deleted paragraph
        add('<w:p><w:pPr><w:rPr><w:del w:id="9" w:author="A. Writer"/></w:rPr></w:pPr>'
            + _deleted(10, "DELETEDPARA remove the old cabinet key step") + "</w:p>")
    add(d.p())


def styles_xml() -> str:
    level, look = '<w:outlineLvl w:val="{}"/>'.format, '<w:b/><w:sz w:val="{}"/>'.format
    return part("styles", '<w:docDefaults><w:rPrDefault><w:rPr><w:sz w:val="22"/></w:rPr></w:rPrDefault></w:docDefaults>'
                '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>' + "".join(
        f'<w:style w:type="paragraph" w:styleId="{sid}"><w:name w:val="{name}"/><w:basedOn w:val="{based}"/><w:pPr>{ppr}</w:pPr>'
        f"<w:rPr>{rpr}</w:rPr></w:style>" for sid, name, based, ppr, rpr in (
            ("Heading1", "heading 1", "Normal", level(0), look(32)), ("Heading2", "heading 2", "Normal", level(1), look(26)),
            ("Heading3", "heading 3", "Normal", level(2), "<w:b/>"), ("berschrift1", "heading 1", "Normal", level(0), look(32)),
            ("Custom1", "Section Head", "Normal", level(0), look(30)), ("Custom2", "Proc Title", "Heading2", "", ""),
            ("StepPara", "Step Para", "Normal", '<w:numPr><w:numId w:val="99"/></w:numPr>', ""),
            ("ListParagraph", "List Paragraph", "Normal", '<w:ind w:left="720"/>', ""), ("Title", "Title", "Normal", "", '<w:sz w:val="40"/>'))))


def numbering_xml(lists: list[int]) -> str:
    """The abstract lists (0 decimal, 1 bullets, 2 Hebrew letters, 3 the one a style numbers) and these lists, each starting at one."""
    letters = ("lowerLetter", "%2)")
    abstract = "".join(f'<w:abstractNum w:abstractNumId="{number}">' + "".join(
        f'<w:lvl w:ilvl="{i}"><w:start w:val="1"/><w:numFmt w:val="{fmt}"/><w:lvlText w:val="{text}"/></w:lvl>'
        for i, (fmt, text) in enumerate(levels)) + "</w:abstractNum>" for number, levels in enumerate((
            [("decimal", "%1."), letters], [("bullet", "")], [("hebrew1", "%1."), letters], [("decimal", "%1.")])))
    restart = '<w:lvlOverride w:ilvl="0"><w:startOverride w:val="1"/></w:lvlOverride>'
    # the style-inherited list never restarts (an author error the labels must follow)
    return part("numbering", abstract + "".join(
        f'<w:num w:numId="{number}"><w:abstractNumId w:val="{kind}"/>{restart}</w:num>' for number, kind in enumerate(lists, 1))
        + '<w:num w:numId="99"><w:abstractNumId w:val="3"/></w:num>')


def part(tag: str, inner: str) -> str:
    """The part whose root is this element: document, styles, numbering, hdr, ftr, comments, footnotes, endnotes."""
    return f"{XML}<w:{tag} {NS}>{inner}</w:{tag}>"


def relationships(items: list[tuple[str, str, str]]) -> str:
    return (f'{XML}<Relationships xmlns="{_OOXML}/package/2006/relationships">'
            + "".join(f'<Relationship Id="{i}" Type="{t}" Target="{g}"/>' for i, t, g in items) + "</Relationships>")


def content_types() -> str:
    return (f'{XML}<Types xmlns="{_OOXML}/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/><Default Extension="png" ContentType="image/png"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.'
            'wordprocessingml.document.main+xml"/></Types>')


def zip_parts(path: Path, parts: dict[str, str | bytes]) -> Path:
    """A package with fixed timestamps: same parts, same bytes."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in parts.items():
            info = zipfile.ZipInfo(name)
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, data)
    return path


def package(path: Path, body: str, *, core_title: str = "", header: str | None = None, footer: str | None = None,
            comments: str | None = None, numbering: str | None = None, styles: str | None = None,
            footnotes: str | None = None, rels: list[tuple[str, str, str]] | None = None, media: int = 0,
            extra: dict[str, str | bytes] | None = None) -> Path:
    """A .docx from a body fragment and optional parts (the one-rule test cases use this)."""
    held = [("styles", "styles.xml", styles or styles_xml()), ("header", "header1.xml", header), ("footer", "footer1.xml", footer),
            ("comments", "comments.xml", comments), ("numbering", "numbering.xml", numbering), ("footnotes", "footnotes.xml", footnotes)]
    held = [row for row in held if row[2] is not None]
    known = {target for _, _, target in rels or []}
    links = [*(rels or []), *((f"rId{kind}", REL + kind, name) for kind, name, _ in held if name not in known)]
    sect = '<w:sectPr><w:headerReference w:type="default" r:id="rIdheader"/></w:sectPr>' if header else ""
    core = (f'{XML}<cp:coreProperties xmlns:cp="{_OOXML}/package/2006/metadata/core-properties" xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f"<dc:title>{esc(core_title)}</dc:title><dc:creator>generator</dc:creator></cp:coreProperties>")
    return zip_parts(path, {
        "[Content_Types].xml": content_types(),
        "_rels/.rels": relationships([("rId1", REL + "officeDocument", "word/document.xml"),
                                      ("rId2", f"{_OOXML}/package/2006/relationships/metadata/core-properties", "docProps/core.xml")]),
        "word/document.xml": part("document", f"<w:body>{body}{sect}</w:body>"),
        "docProps/core.xml": core, "word/_rels/document.xml.rels": relationships(links),
        **{f"word/{name}": xml for _, name, xml in held}, **{f"word/media/image{i + 1}.png": PNG for i in range(media)}, **(extra or {})})


def generate(outdir: Path) -> dict[Path, dict[str, Any]]:
    """All 48 generated documents and their oracles."""
    return dict(build(fam, j, i * 20, outdir) for i, fam in enumerate(FAMILIES) for j in range(6))
