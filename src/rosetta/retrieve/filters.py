"""Identifier-aware filters. Filters go in prefetch, never after ANN.

Extracted identifiers (doc numbers, message IDs, members) plus product/version
from agent context become must-clauses on both dense and bm25 prefetches.
retrieval.md section 2.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from string import ascii_uppercase
from typing import Any

from pydantic import BaseModel, Field
from qdrant_client import models

from rosetta.regexes import (
    DOCNO_RE,
    WORD_END,
    WORD_START,
    find_members,
    find_message_ids,
    find_system_codes,
)
from rosetta.zos_names import names_apart

# Query-side member pattern (issue #133): case-insensitive twin of the
# shared MEMBER_RE, defined HERE — not in regexes.py — so ingest
# extraction (and extraction_rules_version) is untouched. Ingest must
# stay precise (payload pollution is permanent until re-ingest); the
# query side may over-match (a filter miss falls back to unfiltered,
# never to a wrong answer). Matches are folded to payload-canonical
# case by _fold_member_case before filtering. Same word boundaries as MEMBER_RE, so a
# member written straight after a Hebrew letter is read on both sides.
MEMBER_QUERY_RE = re.compile(WORD_START + r"([A-Za-z]{3,8}(?:[xX]{2}|\d{2}))" + WORD_END)


# A reason or return code is its own family (Appendix A of docs/retrieval.md), but the shared pattern
# reads any X'hhh' as a completion code. The question side leaves out an X'hhh' written as the value of
# one (after "reason codes", also the list that follows), unless an abend or completion phrase comes
# straight after it, or straight before a return code ("abended with return code X'0C4'"). Here and
# not in regexes.py: ingest extraction and extraction_rules_version stay. A bare code after "reason
# code" is read by neither side.
_REASON_VALUE = (
    r"X'[0-9A-F]{3}'(?![0-9A-F])"
    r"(?![\s-]*(?:(?:codes?|error|status|value|hex)\s+)?(?:abend|(?:system\s+)?completion|system\s+code))"
)
_REASON_CODE_RE = re.compile(
    WORD_START
    + r"(?P<abend>(?:abend\w*|(?:completion|system)\s+codes?)[\s(,:]+(?:with\s+(?:an?\s+|the\s+)?)?"
    r"(?:return\s+codes?|RC)\s*(?:is\s+|[:=]\s*)?X'[0-9A-F]{3}')|"
    + WORD_START
    + r"(?:(?:reason|return)\s+code(?P<many>s)?|RSN|RC)\s*(?:is\s+|[:=]\s*)?" + _REASON_VALUE
    + r"(?(many)(?:\s*(?:[,/]\s*(?:(?:and|or)\s+)?|(?:and|or)\s+)" + _REASON_VALUE + ")*)",
    re.IGNORECASE,
)


# How a dump and the job log write completion codes: "SYSTEM COMPLETION CODE=0C4", "COMPLETION CODE - SYSTEM=0C4
# USER=0000", "USER COMPLETION CODE=4038". The shared pattern reads a bare code only behind blanks. A plain
# "COMPLETION CODE=008" is as often the return code of a program, so it is not read.
_DUMP_CODE_RE = re.compile(
    r"(?<!\w)(?:user\s+completion\s+code\s*[=:]\s*(?P<user>\d{4})"
    r"|completion\s+code[\s:-]+system\s*=\s*(?P<system>[0-9A-F]{3})(?:[\s,]+user\s*=\s*(?P<beside>\d{4}))?"
    r"|(?:abend(?:\s+code)?|system\s+(?:completion\s+)?code)\s*[=:]\s*(?P<code>(?=[A-F]{0,2}\d)[0-9A-F]{3}))(?!\w)",
    re.IGNORECASE,
)
# What stands beside the code of an abend and names none: "ABEND=S0C4 U0000". Asked about alone, it is read.
_NO_ABEND = frozenset({"000", "U0000"})


def _dump_codes(match: re.Match[str]) -> str:
    system, user = match["system"] or match["code"], match["user"] or match["beside"]
    return (f" abend {system} " if system else "") + (f" U{user} " if user else "")


# Job steps are often numbered (S010, S020), and S010 also reads as completion code 010. What shows that
# such a name is a step's: its place in JCL or in a message of the system, or a word for a step before it.
# After a word only a name of digits: "it fails in the last step S0C4" names the code.
_S_NAME = r"S[0-9A-F]{3}" + WORD_END
_S_NAME_RE = re.compile(WORD_START + _S_NAME, re.IGNORECASE)
_NUMBERED_STEP = r"S\d{3}" + WORD_END
_STEP_NAMED_RE = re.compile(
    r"(?<![\w:/*])//" + _S_NAME  # //S010 EXEC PGM=SORT, //S010.SYSUT1 DD
    + r"|,(?:GT|GE|EQ|LT|LE|NE)," + _S_NAME + r"|(?<!\w)RESTART=\(?" + _S_NAME  # COND=(4,LT,S010)
    + r"|\." + _S_NAME + r"(?==)|" + WORD_START + _S_NAME + r"(?=\.(?:RC|RUN|ABEND(?:CC)?)(?!\w))"  # PARM.S010='A', S010.RC
    + r"|(?<!\w)IEF\d{3}[A-Z]\s+(?:[\w$#@]+\s+){2,4}(?:\+\s*\d+\s+)?-\s"  # IEF450I PAYJOB S010 - ABEND=S0C4
    + r"|(?<!\w)ALLOC\.[ \t]+FOR(?:[ \t]+[\w$#@]+){2,3}"  # IEF236I ALLOC. FOR PAYJOB S010
    + r"|(?<!\w)IEC\d{3}[A-Z]\s+\S+,"  # IEC141I 013-18,IGG0191B,PAYJOB,S010,SYSUT1
    + r"|(?:(?<!\w)step(?:\s?name(?:\s+is|\s*[:(])?|\s+named|\s+called)?|צעד|שלב|סטפ)[\s=/'\"]{1,2}(?:[\w$#@]+\.)?" + _NUMBERED_STEP
    + r"|(?<!\w)the\s+" + _NUMBERED_STEP + r"\s+step(?!\w)"
    + r"|(?:(?<!\w)steps|צעדים|שלבים|סטפים)\s+" + _NUMBERED_STEP
    + r"(?:(?:\s*[,/–-]\s*|\s+)(?:(?:and|or|to|through|עד)\s+|ו-?)?" + _NUMBERED_STEP + r")*",
    re.IGNORECASE,
)
# A data set name of three qualifiers or more, or a reference like one: PAY.S010.DATA, *.S010.SYSUT2.
_QUALIFIED_RE = re.compile(r"(?<![\w$#@.*])[A-Z0-9$#@*]+(?:\.[A-Z0-9$#@]+){2,}", re.IGNORECASE | re.ASCII)
_CODE_OR_NAME_RE = re.compile(
    r"(?<!\w)(?:abend\w*|(?:completion|system)\s+codes?)[\s:=(]*(?:(?:codes?|with|of)\s+)*" + _S_NAME
    + r"|" + WORD_START + r"(?P<name>" + _S_NAME + r")",
    re.IGNORECASE,
)


def without_step_names(text: str) -> str:
    """The text with "step", which is as long, for each name of the form S010 that is a job step's or a
    part of a data set name. A step's name goes wherever it stands, except straight after an abend phrase."""
    steps: set[str] = set()

    def step(match: re.Match[str]) -> str:
        steps.update(name.upper() for name in _S_NAME_RE.findall(match[0]))
        return _S_NAME_RE.sub("step", match[0])

    text = _QUALIFIED_RE.sub(lambda match: _S_NAME_RE.sub("step", match[0]), text)
    text = _STEP_NAMED_RE.sub(step, text)
    if not steps:
        return text
    return _CODE_OR_NAME_RE.sub(lambda m: "step" if (m["name"] or "").upper() in steps else m[0], text)


def find_query_system_codes(text: str) -> list[str]:
    """Completion codes a question or a pasted message names, also as a dump writes them; its reason codes,
    return codes and the names of its job steps are left out."""
    text = _DUMP_CODE_RE.sub(_dump_codes, without_step_names(text))
    codes = find_system_codes(_REASON_CODE_RE.sub(lambda m: m["abend"] or " ; ", text))
    return [code for code in codes if code not in _NO_ABEND] or codes


# Names of the member shape that number something else, by what public z/OS naming calls them:
# SMF record types (SMF30), supervisor calls (SVC99), and releases written without their point (CICS56,
# IMS15, MVS38, ZOS31). Manuals spell these in words ("record type 30", "SVC 99", a product and its
# release), so a member filter would drop the chunks that explain them. The documented system members
# have other stems (SMFPRM00, IEASVC00) and stay members. So does a library's own member of such a
# name when the question writes it as one: NAME(CICS01), "member CICS01".
_NUMBERED_NAME_RE = re.compile(
    WORD_START + r"(?<![A-Za-z0-9#@$]\()(?<!\bmember )(?:SMF|SVC|CICS|IMS|MVS|ZOS)\d{2}" + WORD_END,
    re.IGNORECASE,
)


def names_a_number(text: str) -> bool:
    """Whether the text names a record type, supervisor call or release in the shape of a member."""
    return _NUMBERED_NAME_RE.search(text) is not None


def without_data_set_names(text: str) -> str:
    """The text without its data set names: HASP100 is no message in SYS1.HASP100.LOAD, CUST01 no member in PAY.CUST01.DATA."""
    return _QUALIFIED_RE.sub(" ", text)


def names_a_message(text: str) -> bool:
    """Whether the text names a message id as the shared pattern reads it, other than in a data set name."""
    return bool(find_message_ids(without_data_set_names(text)))


def member_text(text: str) -> str:
    """The text members are read from: such names and data set names left out."""
    return without_data_set_names(_NUMBERED_NAME_RE.sub(" ", text))


class QueryIdentifiers(BaseModel):
    doc_ids: list[str] = Field(default_factory=list)
    message_ids: list[str] = Field(default_factory=list)
    members: list[str] = Field(default_factory=list)
    system_codes: list[str] = Field(default_factory=list)

    @property
    def has_identifiers(self) -> bool:
        return bool(
            self.doc_ids or self.message_ids or self.members or self.system_codes
        )


# Edition space of a form number (issue #270). IBM doc ids carry a
# two-digit edition suffix (`SC23-6858-01`); a suffix-less or wildcard
# query means any edition, a partial tail (`-0`) means one leading digit.
# Enumerating the family keeps the filter exactly shaped (keyword
# MatchAny) without touching the shared DOCNO_RE — no rules_version bump,
# no re-ingest.
_WILDCARD_TAIL_RE = re.compile(r"^-[xX]{1,2}(?![\w-])")
_PARTIAL_TAIL_RE = re.compile(r"^-(\d)(?![\d-])")


def _doc_family(stem: str, prefix: str = "") -> list[str]:
    """The stem plus every edition id it resolves to. The stem stays in
    the list so an edition-less `doc_id` still matches."""
    width = 2 - len(prefix)
    return [stem] + [f"{stem}-{prefix}{n:0{width}d}" for n in range(10**width)]


def _find_doc_filter_ids(text: str) -> set[str]:
    """Doc ids usable as exact `doc_id` filters, edition-aware (issue #270).

    `DOCNO_RE` yields either a full id (`SC23-6858-01` — kept exactly
    unless a further dash makes it a compound reference) or a stem
    (`SC23-6858`). A stem with a wildcard (`-xx`) or partial (`-0`) tail
    expands to that part of the edition space; a bare stem expands to the
    full family (it may be edition-less, or any edition of the form
    number). An over-long tail (`SA22-7592-05-03`) maps to no `doc_id` and
    stays dropped. `DOCNO_RE` itself is untouched (shared with ingest;
    changing it would churn `rules_version` and force full re-ingest)."""
    out: set[str] = set()
    for m in DOCNO_RE.finditer(text):
        token = m.group(1)
        end = m.end()
        if token.count("-") == 1:  # stem: no edition in the match
            if end < len(text) and text[end] == "-":
                tail = text[end:]
                if _WILDCARD_TAIL_RE.match(tail):
                    out.update(_doc_family(token))
                else:
                    partial = _PARTIAL_TAIL_RE.match(tail)
                    if partial:
                        out.update(_doc_family(token, partial.group(1)))
                continue
            out.update(_doc_family(token))
        elif not (end < len(text) and text[end] == "-"):
            out.add(token)
    return out


def _fold_member_case(token: str) -> str:
    """Map a query-typed member to payload-canonical case. Ingest extracts
    with case-sensitive MEMBER_RE, so payloads only ever hold UPPERCASE
    stems with a lowercase `xx` suffix (`IEASYSxx`) or digit endings
    (`EYUPLX01`) — verified zero case variance over 435k real-corpus
    points / 16,686 distinct values (issue #133 scan), hence no ingest
    normalization and no re-ingest. Operators type lowercase, so fold:
    uppercase the token, then restore the lowercase `xx` suffix."""
    up = token.upper()
    if up.endswith("XX"):
        up = up[:-2] + "xx"
    return up


def find_members_folded(query: str) -> list[str]:
    """Exact members plus case-folded ones (issue #133). MEMBER_QUERY_RE
    matches operator-typed case (`ieasysxx`, `IEASYSXX`); every match is
    folded to payload-canonical case, so this only ADDS recall like the
    #130 union. Both the exact and the folded form are emitted."""
    exact = set(find_members(query))
    folded = {_fold_member_case(m) for m in MEMBER_QUERY_RE.findall(query)}
    return sorted(exact | folded)


# A message number as a question may write it, with or without its type letter. Wider than the
# shared pattern and here for the reason of MEMBER_QUERY_RE. What it reads is looked up and never
# filtered on or counted as an identifier: a word of this shape that numbers no message (SHA256,
# RFC1234) finds no entry, and then the search is what it was. The number of a job, which most pasted
# logs hold (JOB01234, STC, TSU), is not read. Two digits only behind five letters
# or more and without a letter: such a word is as often a member (IEASYS00), so of its forms only
# the ones with a usual type letter are looked for. Another letter is never a form: modules of one
# family differ in nothing else.
_MESSAGE_NUMBER_RE = re.compile(
    WORD_START + r"(?!(?:JOB|STC|TSU)[0-9])(?:([A-Z]{3,8}[0-9]{3,5})([A-Z]?)|([A-Z]{5,8}[0-9]{2}))" + WORD_END)
_USUAL_TYPE_LETTERS = "IEWADST"
# A number the shared pattern does not read: a prefix of five letters or more, and the type letter.
# It has nine characters or more, so no job, member, module or user name is taken for one.
LETTERED_NUMBER_RE = re.compile(WORD_START + r"([A-Z]{5,8}[0-9]{3,5}[A-Z])" + WORD_END)
# Numbers of one question whose forms are looked up: half the places of an answer's 16 hits.
MAX_MESSAGE_NUMBERS = 8


@dataclass(frozen=True)
class MessageNumber:
    """A message number of a question: as written there, and the forms a manual may print it in: that
    one, and the one without its type letter or, when it has none, the one with each letter."""

    asked: str
    forms: tuple[str, ...]

    def still_sought(self, opened: bool, filter_answered: bool) -> MessageNumber | None:
        """What is left to look for after the question's own search: `opened`, whether a passage it
        found opens with the number as asked; `filter_answered`, whether chunks carry what the
        question names. A word of a member's shape that some chunk carries is that member. An entry
        found with its type letter leaves nothing; without one, a line may begin with the number
        where a text only names the message, so its other forms are left."""
        if (opened and self.asked[-1].isalpha()) or (filter_answered and self.asked not in self.forms):
            return None
        return MessageNumber(self.asked, self.forms[1:]) if opened and self.asked in self.forms else self


def message_numbers(question: str) -> list[MessageNumber]:
    """The question's distinct message numbers in order, at most MAX_MESSAGE_NUMBERS."""
    numbers: dict[str, MessageNumber] = {}
    for match in _MESSAGE_NUMBER_RE.finditer(without_data_set_names(question).upper()):
        asked = match[0]
        if match[2]:
            forms = [asked, match[1]]
        elif match[1]:
            forms = [asked, *(asked + letter for letter in ascii_uppercase)]
        else:
            forms = [asked + letter for letter in _USUAL_TYPE_LETTERS]
        numbers[asked] = MessageNumber(asked, tuple(forms))
    return list(numbers.values())[:MAX_MESSAGE_NUMBERS]


def parse_query(query: str) -> QueryIdentifiers:
    # Issue #130: operators type lowercase. Message codes and doc numbers
    # are canonical-uppercase on both sides (ingest source text is
    # uppercase), so also extract from an uppercased copy and union.
    # Case change preserves word-char class, so upper-casing only ADDS
    # matches: pure-uppercase queries behave exactly as before. Match
    # spans are case-stable, so the truncation check below sees the same
    # `-` boundary in both variants.
    # Members fold to payload-canonical case via find_members_folded
    # (issue #133): the corpus scan proved payloads hold a single case
    # form, so both the exact and the folded form are emitted.
    # Hebrew written onto a book number is no part of it. The other patterns know that themselves.
    named, apart = without_data_set_names(query), names_apart(query)
    return QueryIdentifiers(
        doc_ids=sorted(_find_doc_filter_ids(apart) | _find_doc_filter_ids(apart.upper())),
        message_ids=sorted(set(find_message_ids(named)) | set(find_message_ids(named.upper()))),
        members=find_members_folded(member_text(query)),
        system_codes=find_query_system_codes(query),
    )


# A member as a system names it: a stem and two digits (IEASYS00). The manuals document it under
# its general form, the stem and xx (IEASYSxx).
_NUMBERED_MEMBER_RE = re.compile(r"([A-Z]{3,8})\d{2}")


def documented_form_filter(
    identifiers: QueryIdentifiers, product: str | None = None, version: str | None = None,
) -> models.Filter | None:
    """The question's filter with every numbered member's documented xx form in place of its
    members, without the chunks that carry a member it names; None when it names no numbered one."""
    forms = {_NUMBERED_MEMBER_RE.sub(r"\1xx", member) for member in identifiers.members}
    forms -= set(identifiers.members)
    if not forms:
        return None
    flt = build_filter(identifiers.model_copy(update={"members": sorted(forms)}), product, version)
    named = models.FieldCondition(key="members", match=models.MatchAny(any=identifiers.members))
    return models.Filter(must=flt.must if flt else None, must_not=[named])


def carried_identifiers(payload: Mapping[str, Any], identifiers: QueryIdentifiers) -> frozenset[str]:
    """The question's identifiers a chunk's stored payload carries exactly as named. A form number
    is carried by its manual: under the number itself when the question names no edition."""
    carried = {
        value
        for field, named in (("message_ids", identifiers.message_ids), ("members", identifiers.members),
                             ("system_codes", identifiers.system_codes))
        for value in set(payload.get(field) or ()).intersection(named)
    }
    doc_id = payload.get("doc_id")
    if isinstance(doc_id, str) and doc_id in identifiers.doc_ids:
        stem = "-".join(doc_id.split("-")[:2])
        carried.add(stem if stem in identifiers.doc_ids else doc_id)
    return frozenset(carried)


def query_kind(identifiers: QueryIdentifiers) -> str:
    return "identifier" if identifiers.has_identifiers else "nl"


def build_filter(
    identifiers: QueryIdentifiers,
    product: str | None = None,
    version: str | None = None,
) -> models.Filter | None:
    must: list[models.Condition] = []
    if product:
        must.append(models.FieldCondition(key="product", match=models.MatchValue(value=product)))
    if version:
        must.append(models.FieldCondition(key="version", match=models.MatchValue(value=version)))
    if identifiers.doc_ids:
        must.append(
            models.FieldCondition(key="doc_id", match=models.MatchAny(any=identifiers.doc_ids))
        )
    if identifiers.message_ids:
        must.append(
            models.FieldCondition(
                key="message_ids", match=models.MatchAny(any=identifiers.message_ids)
            )
        )
    if identifiers.members:
        must.append(
            models.FieldCondition(key="members", match=models.MatchAny(any=identifiers.members))
        )
    if identifiers.system_codes:
        must.append(
            models.FieldCondition(
                key="system_codes", match=models.MatchAny(any=identifiers.system_codes)
            )
        )
    return models.Filter(must=must) if must else None


def build_scope_filter(
    product: str | None = None,
    version: str | None = None,
) -> models.Filter | None:
    """Build a scope-only filter without query identifiers (issue #405 D1).

    Preserves explicit caller scope constraints (product, version) during
    fallback when identifier clauses (doc_id, message_ids, members) are
    relaxed. Returns None when all scope constraints are None.
    """
    return build_filter(QueryIdentifiers(), product=product, version=version)


def build_alternative_filters(
    identifiers: QueryIdentifiers,
    product: str | None = None,
    version: str | None = None,
) -> tuple[models.Filter, ...]:
    """The filters for a question that names a message id and a completion code which no chunk carries
    together: one for each, as if it named that kind alone, so both reach their own entry. Empty for any
    other question. A name shaped like a member is as often a job step or data set of the pasted line
    (STEP01), and a manual's number says where to look: neither is asked for by itself."""
    if not (identifiers.message_ids and identifiers.system_codes):
        return ()
    named = (
        QueryIdentifiers(message_ids=identifiers.message_ids),
        QueryIdentifiers(system_codes=identifiers.system_codes),
    )
    return tuple(flt for one in named if (flt := build_filter(one, product, version)) is not None)


def build_fallback_filter(
    identifiers: QueryIdentifiers,
    *,
    scope: models.Filter | None = None,
) -> models.Filter | None:
    """Relax missing anchors without admitting annotated wrong-code siblings.

    Unannotated context remains eligible, as do chunks carrying any requested
    code within a field. Doc/member predicates relax as before; caller scope
    and message/system-code compatibility stay in both prefetch legs.
    """
    if not (identifiers.message_ids or identifiers.system_codes):
        return scope
    must: list[models.Condition] = [scope] if scope else []
    for field, values in (
        ("message_ids", identifiers.message_ids),
        ("system_codes", identifiers.system_codes),
    ):
        if values:
            must.append(models.Filter(should=[
                models.IsEmptyCondition(is_empty=models.PayloadField(key=field)),
                models.FieldCondition(key=field, match=models.MatchAny(any=values)),
            ]))
    return models.Filter(must=must) if must else None
