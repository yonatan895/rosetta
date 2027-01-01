"""Shared property tests: no secret survives a truncation cut.

Oracle: a canary the whole-text screen of the untruncated input redacts must not appear in a cut
result, whole or as any FRAGMENT-character slice. Strategies draw structural parameters so cuts
land near the key, separator and value, where a uniformly random cut almost never lands."""

from __future__ import annotations

import itertools
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.internal.conjecture import providers
from hypothesis.internal.constants_ast import Constants

# Canary letters that no key word, marker, frame line or filler uses, so a
# 6-character run of them in a result can only come from a planted secret.
CANARY_ALPHABET = "QXJZqxjz"
FRAGMENT = 6
E_ACUTE = b"\xc3\xa9"
EURO = b"\xe2\x82\xac"


# Hypothesis mixes numbers and words of every module of ours that is loaded into its examples, a few in a thousand. In a
# process of CI all are loaded: the first property test read 430 files for 5 to 10 seconds, and a change to any of them
# changed the examples of every test. Without them the examples follow from the test alone.
providers._get_local_constants = Constants


def property_settings(max_examples: int, deadline_ms: int | None = 5000) -> settings:
    return settings(
        max_examples=max_examples, derandomize=True, database=None, deadline=deadline_ms
    )


@dataclass(frozen=True)
class Family:
    """A secret shape; `{v}` is the canary and a newline a line end."""

    template: bytes
    spans_lines: bool


FAMILIES: dict[str, Family] = {
    "kv_same_line": Family(b"//S1 EXEC PGM=X,PASSWORD={v}", False),
    "kv_spaced": Family(b"db_password = {v}", False),
    "kv_colon": Family(b"API_KEY: {v}", False),
    "kv_export": Family(b"export AUTH_TOKEN={v}", False),
    "kv_next_line": Family(b"PASSWORD=\n{v}", True),
    "kv_chain": Family(b"PASSWORD=\nTOKEN=\nPW=\n{v}", True),
    "kv_chain_spaced": Family(b"PASSWORD =  \n  TOKEN :\n\tPW=   \n{v}", True),
    "zos_operand": Family(b"ALTUSER BOB PASSWORD({v}) NOOIDCARD", False),
    "zos_operand_next_line": Family(b"ALTUSER BOB PASSWORD(\n  {v})", True),
    "zos_phrase": Family(b"ALTUSER BOB PHRASE('{v} IS LONG') X", False),
    "zos_phrase_next_line": Family(b"ALTUSER BOB PHRASE(\n'{v} IS LONG')", True),
    "tso_logon": Family(b"LOGON BOB/{v}/NEWPW", False),
    "tso_logon_next_line": Family(b"LOGON\n  BOB/{v}", True),
    "space_form_next_line": Family(b"PASSPHRASE\n\n  {v}", True),
    "bearer": Family(b"Authorization: Bearer {v}", False),
    "bearer_next_line": Family(b"HDR Bearer\n  {v}", True),
    "ftp_input": Family(
        b"//T EXEC PGM=FTP,PARM='(EXIT'\n//INPUT DD *\nftp.example.test\nBOB\n{v}\nPUT A B\nQUIT\n/*", True
    ),
    "node_id_next_line": Family(b" SIGNON USERID=(BOB, -\n  {v})", True),
    "url_credentials": Family(b"git clone https://deploy:{v}@gitlab.example.test/x.git", False),
}
SAME_LINE = tuple(name for name, family in FAMILIES.items() if not family.spans_lines)
PEM_LABELS = (b"", b"RSA ", b"EC ", b"OPENSSH ", b"ENCRYPTED ")
# Lead-ins on the secret's line; X * 5000 is longer than the bridge's tail lookbehind.
LEADS = (b"", E_ACUTE + EURO + b" ", b"X" * 120 + b" ", b"X" * 5000 + b" ")
SHORT_LEADS = LEADS[:3]
LINE_ENDS = (b"\n", b"\r\n", b"\r")


def screen_coverage(screen: Callable[[bytes], str]) -> dict[str, str]:
    """Per key/value family, the line ends (`L` LF, `W` CRLF, `R` CR) under which `screen`
    redacts the value; a family no surface covers is vacuous in that surface's properties."""
    value = "QXJZqxjzQXJZ"
    out: dict[str, str] = {}
    for name, family in FAMILIES.items():
        raw = family.template.replace(b"{v}", value.encode())
        out[name] = "".join(
            tag for tag, eol in zip("LWR", LINE_ENDS, strict=True) if value not in screen(raw.replace(b"\n", eol))
        )
    return out


@dataclass(frozen=True)
class Secret:
    family: str
    raw: bytes  # as planted: line ends applied, no trailing line end
    canaries: tuple[str, ...]


def canaries(min_size: int = 12, max_size: int = 24) -> st.SearchStrategy[str]:
    return st.text(CANARY_ALPHABET, min_size=min_size, max_size=max_size)


@st.composite
def kv_secrets(
    draw: st.DrawFn, families: Sequence[str], eol: bytes, leads: Sequence[bytes] = LEADS
) -> Secret:
    name = draw(st.sampled_from(sorted(families)))
    value = draw(canaries())
    raw = draw(st.sampled_from(leads)) + FAMILIES[name].template.replace(b"{v}", value.encode())
    return Secret(name, raw.replace(b"\n", eol), (value,))


@st.composite
def pem_secrets(
    draw: st.DrawFn, eol: bytes, *, ansi: bool = False, max_lines: int = 20, open_end: bool = True
) -> Secret:
    """A PEM private key: any label, sometimes (`open_end`) no END line, and
    (`ansi`) colour escapes around the markers as a CI log writes them."""
    label = draw(st.sampled_from(PEM_LABELS))
    lines = draw(st.lists(canaries(16, 64), min_size=1, max_size=max_lines))
    begin = b"-----BEGIN " + label + b"PRIVATE KEY-----"
    end = b"-----END " + label + b"PRIVATE KEY-----"
    if ansi and draw(st.booleans()):
        begin = b"\x1b[0;32m" + begin + b"\x1b[0m"
        end = b"\x1b[31;1m" + end + b"\x1b[0K"
    parts = [begin, *(line.encode() for line in lines)]
    has_end = not open_end or draw(st.integers(0, 4)) > 0  # one key in five has no END line
    if has_end:
        parts.append(end)
    return Secret("pem" if has_end else "pem_no_end", eol.join(parts), tuple(lines))


@st.composite
def cut_offsets(draw: st.DrawFn, secret: Secret) -> int:
    """An offset into `secret.raw` (or just around it) where a cut lands:
    near its start or end, after a line end, or at a canary's edge."""
    raw = secret.raw
    points = {0, len(raw)}
    points.update(i + 1 for i, byte in enumerate(raw) if byte in b"\r\n")
    for canary in secret.canaries:
        at = raw.find(canary.encode())
        points.update((at, at + len(canary)))
    point = draw(st.sampled_from(sorted(points)))
    return point + draw(st.integers(-3, 3))


def filler(
    size: int, *, width: int = 40, eol: bytes = b"\n", multibyte: bool = False, tag: str = "log"
) -> bytes:
    """Exactly `size` bytes of numbered `width`-byte lines (the last may be cut short),
    optionally with multibyte edges; no canary letter appears in it."""
    first, last = (E_ACUTE, EURO) if multibyte else (b"", b"")
    out = bytearray()
    number = 0
    while len(out) < size:
        stem = first + f"{tag} {number:06d} ".encode()
        out += stem.ljust(max(len(stem), width - len(eol) - len(last)), b".") + last + eol
        number += 1
    return bytes(out[:size])


def assert_no_secret_survives(result: str, whole_screened: str, secret: Secret) -> int:
    """The oracle: every canary the whole-text screen redacts is absent from
    `result`, whole and as every FRAGMENT-character slice. Returns how many
    canaries were in scope (redacted by the whole-text screen)."""
    checked = 0
    for canary in secret.canaries:
        pieces = {canary[i : i + FRAGMENT] for i in range(len(canary) - FRAGMENT + 1)}
        if any(piece in whole_screened for piece in pieces):
            continue  # a pattern limit of the screen itself, not a cut
        checked += 1
        leaked = sorted(piece for piece in pieces if piece in result)
        if leaked:
            at = result.find(leaked[0])
            raise AssertionError(
                f"{secret.family}: a fragment of a secret that whole-text screening redacts survives "
                f"the cut: ...{result[max(0, at - 80) : at + 30]!r}..."
            )
    return checked


def _card(text: str, number: int) -> str:
    return f"{text.ljust(72)}{number:08d}\n"


# Password operands with more than one value or over more than one card, each with what a
# screen may leave of it: one mark for each line, and the neighbours.
VALUES_OVER_CARDS: tuple[tuple[str, str], ...] = (
    ("//J JOB (A),BOB,PASSWORD=(QXJZ1,QXJZ2),CLASS=A", "//J JOB (A),BOB,PASSWORD=[REDACTED],CLASS=A"),
    ("//J JOB (A),BOB,PASSWORD=(QXJZ1,\n//             QXJZ2),CLASS=A",
     "//J JOB (A),BOB,PASSWORD=[REDACTED]\n//             [REDACTED]),CLASS=A"),
    ("ALU BOB PHRASE('QXJZ words -\n  and QXJZ') RESUME", "ALU BOB PHRASE([REDACTED]\n  [REDACTED]) RESUME"),
    ("ALU BOB +\n PASSWORD(QXJZ1 -\n QXJZ2) -\n NAME('B')",
     "ALU BOB +\n PASSWORD([REDACTED]\n [REDACTED]) -\n NAME('B')"),
    (_card("ALU BOB PASSWORD( +", 10000) + _card("  QXJZ1 +", 20000) + "  QXJZ2) RESUME",
     "ALU BOB PASSWORD( [REDACTED]\n  [REDACTED]\n  [REDACTED]) RESUME"),
    # A quoted PARM goes on where its card is full, a statement without a mark does not.
    ("//S EXEC PGM=X,\n" + ("// PARM='ALU BOB PHRASE(''" + "QXJZ" * 20)[:71] + "\n//             QXJZ words'') RESUME'",
     "//S EXEC PGM=X,\n// PARM='ALU BOB PHRASE([REDACTED]\n//             [REDACTED]) RESUME'"),
    ("ALU BOB PASSWORD(QXJZ1\n//S EXEC PGM=X", "ALU BOB PASSWORD([REDACTED]\n//S EXEC PGM=X"),
)


# Values that go on over line ends, as every screen leaves them (~), and next lines without one.
VALUES_OVER_LINES = tuple(tuple(part.replace("~", "[REDACTED]") for part in pair) for pair in (
    ("SET TOKEN = +\n QXJZ1-\nQXJZ2 X", "SET TOKEN = +\n ~\n~ X"),
    ("my.token=\\\n  QXJZ1+ 00000100\n  QXJZ2", "my.token=\\\n  ~\n  ~"),
    ("TOKEN='QXJZ1 -\n QXJZ2' X\nTOKEN=\"QXJZ1 \\\n QXJZ2\"", "TOKEN=~\n ~ X\nTOKEN=~\n ~"),
    ("Bearer\\\n  abcdefgh\\\n  ijkl X", "Bearer\\\n  ~\n  ~ X"),
    ("Basic -\nabcdefghijkl+\n my.id:X\nBasic -\n applications:X", "Basic -\n~\n my.id:X\nBasic -\n applications:X"),
    ("TOKEN=QXJZ1-\n RESUME TOKEN=QXJZ2+\n USER(BOB)", "TOKEN=~\n RESUME TOKEN=~\n USER(BOB)"),
    ("TOKEN: ----\nX\nTOKEN=~\\\n  run", "TOKEN: ~\nX\nTOKEN=~\n  run"),
))


# What another rule than the one for a key hides, each opened by a word of its own.
OF_OTHER_RULES = (
    "Bearer QXJZ1QXJZ2", "Basic QXJZ1QXJZ2", "password QXJZ1", "x.password= QXJZ1", "x.password='a QXJZ1'", "curl -u BOB:QXJZ1 h",
    "sshpass -p QXJZ1 ssh h", "ldapadd -w QXJZ1 -v", "LOGON BOB/QXJZ1", ".LOGON t/BOB,QXJZ1;", "CONNECT TO D USER B USING QXJZ1",
    "SNODEID=(BOB,QXJZ1)", "PHRASE('a QXJZ1')", "QUOTE PASS QXJZ1", "https://BOB:a,QXJZ1@h",
)


def rule_order_forms() -> list[str]:
    """Texts where one key stands beside another, so that a rule can take away what a later
    rule finds its secret by. Each secret is one of the words of `SECRET_WORD`."""
    keys = ("PASSWORD", '"token"', "pass", "PW", "PHRASE", "TOKEN", "LOGON", "USER", "machine h login a password", "Authorization: Basic")
    joins = ("=", " = ", ":", " ", "(", " (", "=(", "='", "\n", " -\n")
    ends = ("", "' QXJZB3QXJZ")
    return [
        f"{start}{one}{join}QXJZA1QXJZ{then}{two}{other}QXJZB2QXJZ{end}"
        for start in ("", "ALU BOB ")
        for one, join, then in itertools.product(keys, joins, (" ", "\n"))
        for two, other in itertools.product(keys, joins)
        for end in ends
    ] + [
        f"{one}{join}{two}{other}QXJZA1QXJZ{end}"
        for one, join, two, other, end in itertools.product(keys, joins, keys, joins, ends)
    ]


SECRET_WORD = re.compile(r"QXJZ[AB]\dQXJZ")


def only_shown_by(new: Callable[[str], str], old: Callable[[str], str], texts: Sequence[str]) -> list[str]:
    """The texts of which `new` shows a secret that `old` hides."""
    return [t for t in texts if set(SECRET_WORD.findall(new(t))) - set(SECRET_WORD.findall(old(t)))]
