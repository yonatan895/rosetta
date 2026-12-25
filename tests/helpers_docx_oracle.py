"""Scoring the docx_unify outputs against model-level oracles (the generator's expect dicts and
the hand-written expectation files). Structure is read from the tool's own files (lines.json +
roles.txt), text presence from the rendered Markdown."""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any

from rosetta.tools.docx_unify import unified
from rosetta.tools.docx_unify.cli import main as cli
from tests.helpers_docx_gen import zip_parts

_IMAGE_ONLY_TEXT = re.compile(r"^(?:(?:step|שלב)\s*)?\(?[\dA-Za-zא-ת]{1,3}\)?\s*[:.)-]?\s*$", re.IGNORECASE)


def pack(root: Path, docx: Path) -> Path:
    """The package from its hand-written parts: [Content_Types].xml, _rels/.rels, then the other
    parts sorted, deflated, fixed timestamps (the fixtures' README)."""
    first = ["[Content_Types].xml", "_rels/.rels"]
    others = sorted({p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()} - {*first})
    return zip_parts(docx, {part: (root / part).read_bytes() for part in first + others})


def norm(s: str | None, lower: bool = True) -> str:
    s = re.sub(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]", "", unicodedata.normalize("NFC", s or ""))
    s = " ".join(s.split())
    return s.lower() if lower else s


def _label(s: str | None) -> str:
    return re.sub(r"(?i)step|שלב|[^\w]", "", s or "").lower()


def run_pipeline(docx: Path, work: Path, doc_id: str, *extra: str) -> dict[str, Any]:
    """extract -> propose -> render -> check through the command line, as an operator runs it."""
    work.mkdir(parents=True, exist_ok=True)
    lines, roles = work / f"{docx.stem}.lines.json", work / f"{docx.stem}.roles.txt"
    md, report = work / f"{doc_id}.md", work / f"{doc_id}.report.json"
    codes = [cli(["extract", str(docx), "--out", str(lines), "--allow-secret-like", *extra]),
             cli(["propose", str(lines), "--out", str(roles)]),
             cli(["render", str(lines), "--roles", str(roles), "--doc-id", doc_id, "--out-dir", str(work)])]
    codes.append(cli(["check", str(md), "--lines", str(lines), "--roles", str(roles)]) if md.exists() else 2)
    doc = json.loads(lines.read_text(encoding="utf-8"))
    return {"codes": codes, "doc": doc, "roles": unified.parse_roles(roles.read_text(encoding="utf-8"), doc, roles.name),
            "markdown": md.read_text(encoding="utf-8") if md.exists() else "",
            "report": json.loads(report.read_text(encoding="utf-8")) if md.exists() else {}}


def model_of(doc: dict[str, Any], roles: dict[int, tuple[str, str, bool]]) -> dict[str, Any]:
    """The title, and the procedures with their items (label, text, role) as the roles file files them."""
    procs: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []  # of the procedure being read; what stands before the first one is of none
    for line in doc["lines"]:
        role = roles[line["n"]][0]
        if role == "TITLE" or line["where"] in ("property", "header", "footer"):
            continue
        if role in ("SECTION", "PROC"):
            items = []
            procs += [{"name": line["text"], "items": items}] if role == "PROC" else []
        elif line["kind"] == "tbl":
            steps = role == "T_STEPS"
            for cells, images in zip(line["rows"], line["cell_images"], strict=True):
                row = [(c + unified._images(i)).strip() for c, i in zip(cells, images, strict=True)]
                bare = "[image without text" in " ".join(row) and not re.sub(
                    r"\[image without text[^\]]*\]", "", " ".join(row[1:])).strip(" ok")
                items.append({"role": "STEP" if steps else role, "label": row[0] if row else "",
                              "text": " ".join(row[1:] if steps else row), "image_only": steps and bare})
        else:
            items.append({"role": role, "label": line["num_label"], "text": line["text"].replace("\n", " "),
                          "image_only": bool(line["images"]) and not _IMAGE_ONLY_TEXT.sub("", line["text"].strip())})
    return {"title": unified.title_of(doc, roles, "-")[0], "procedures": procs}


def structure_score(model: dict[str, Any], exp: dict[str, Any]) -> Counter[str]:
    """Procedures found, steps found under their procedure, image-only steps flagged, labels,
    warnings and preconditions inside their procedure, decoys taken as headings, title."""
    names = [norm(p["name"]) for p in model["procedures"]]
    r = Counter(procs=len(exp["procedures"]), title_ok=norm(model["title"]) == norm(exp.get("title")),
                decoys_as_heading=sum(any(norm(d) in n or n in norm(d) for n in names) for d in exp.get("decoys_not_headings", [])))
    for ep in exp["procedures"]:
        r.update(steps=len(ep["steps"]), warnings=len(ep["warnings"]), pre=len(ep["preconditions"]),
                 img_only=sum(bool(s.get("image_only")) for s in ep["steps"]))
        name = norm(ep["name"])
        items = next((p["items"] for p, n in zip(model["procedures"], names, strict=True)
                      if n == name or (len(name) > 8 and (name in n or n in name))), None)
        if items is None:
            continue
        r["procs_found"] += 1
        texts = [norm((it["label"] or "") + " " + it["text"]) for it in items]
        for st in ep["steps"]:
            if st.get("image_only"):
                shown = any(it["role"] == "STEP" and it["image_only"] and _label(it["label"] or it["text"]).startswith(_label(st["label"]))
                            for it in items)
                r.update(img_only_flagged=shown, steps_found=shown, labels_ok=shown)
                continue
            text = norm(st["text"])
            found = next(((it, x) for it, x in zip(items, texts, strict=True) if text in x and it["role"] in ("STEP", "SUB")), None)
            if found:
                it, x = found
                r.update(steps_found=1, labels_ok=it["role"] == "STEP" and _label(it["label"] or x[: x.find(text)]) == _label(st["label"]))
        r.update(warnings_in_proc=sum(any(norm(w["text"]) in x for x in texts) for w in ep["warnings"]),
                 pre_in_proc=sum(any(norm(p) in x for x in texts) for p in ep["preconditions"]))
    r["extra_procs"] = len(names) - r["procs_found"]
    return r


def text_presence(markdown: str, exp: dict[str, Any]) -> dict[str, int]:
    """Oracle phrases absent from the rendered document, and must-not-appear phrases present in
    it; case-sensitive, as the hand-written expectations specify."""
    phrases = [*exp.get("must_appear", [])]
    for ep in exp["procedures"]:
        phrases += [ep["name"], *ep["preconditions"], *(w["text"] for w in ep["warnings"])]
        phrases += [q["text"] for s in ep["steps"] for q in (s, *(s.get("substeps") or [])) if q["text"]]
    text = norm(markdown, lower=False)
    return {"phrases": len(phrases), "lost": sum(norm(p, lower=False) not in text for p in phrases),
            "leaked": sum(norm(p, lower=False) in text for p in exp.get("must_not_appear", []))}
