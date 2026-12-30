"""The release reader (scripts/airgap/release_facts.py) and the one other reading, bootstrap.sh.

Every verdict below is written by hand beside the literal file text; none is computed by calling
the reader. Both readings get the same MANIFEST.txt and SHA256SUMS and must give that verdict.
"""

import hashlib
import re
import subprocess
import sys

import pytest
from scripts.airgap import release_facts
from scripts.gap import release

from tests.helpers_airgap import REPO, sign_sums, write_stub
from tests.test_airgap_bootstrap_sh import (  # noqa: F401  (bundle is a fixture)
    WORKSPACE,
    _accepted,
    _anchors,
    _bootstrap,
    _dist_matches_bundle,
    _offline_env,
    _repack,
    _sign_member,
    bundle,
)

READER = REPO / "scripts" / "airgap" / "release_facts.py"
SHA = "0123456789abcdef0123456789abcdef01234567"
GAP = "gap_base: " + "1" * 40 + "\ngap_issue: GL#1\ngap_tag: gap-release-1\ngap_tree: " + "2" * 40 + "\n"

# What a bundle holds, in the order pack.sh signs it. app-* carry the commit id.
MEMBERS = (
    "bootstrap.sh", "repo.bundle", "reference-docs.tar.gz", "task_linux_amd64.tar.gz", "task-pin.txt",
    "task-LICENSE", "qdrant-image.tar", "openobserve-image.tar", "otelcol-image.tar",
    "app-ingest-{sha}.tar", "app-agent-{sha}.tar",
    "openwebui-image.tar", "openwebui-proxy-image.tar", "decompiler-image.tar",
    "MANIFEST.txt", "PACKING_RECORD.txt", "sbom.json", "THIRD-PARTY-NOTICES.txt", "sneakernet-signing.pub",
)
OPTIONAL = ("openwebui-image.tar", "openwebui-proxy-image.tar", "decompiler-image.tar")
# Packed before ADR-0018 retired the console sidecar; no reader accepts it in a member list now.
RETIRED = "oauth-proxy-image.tar"


def _sums(names):
    return "".join(f"{hashlib.sha256(name.encode()).hexdigest()}  {name}\n" for name in names)


# The fixture bundle's shape: every required member and the Open WebUI image.
LISTED = [name.format(sha=SHA) for name in MEMBERS if name not in OPTIONAL[1:]]
VALID_SUMS = _sums(LISTED)
LEFT_OUT = ("openobserve-image.tar", "otelcol-image.tar", "openwebui-image.tar")

# --- the forms ----------------------------------------------------------------------------------

# All that bootstrap.sh prints on stderr. ACCEPTED: it has read both files and stops before any clone, because
# the tests give it a host that its Task does not run on.
ACCEPTED = "FAIL: unsupported platform; bundled Task covers linux-amd64 only."
NO_SHA = "FAIL: MANIFEST must name a full commit SHA."
NO_ORIGIN = ("FAIL: MANIFEST.txt must declare exactly one release origin (origin: upstream or origin: gap) — "
             "do not trust this bundle.")
GAP_ON_UPSTREAM = ("FAIL: packed MANIFEST declares origin: upstream but carries gap release metadata "
                   "(gap_base/gap_issue/gap_tag/gap_tree) — do not trust this bundle.")
GAP_BROKEN = ("FAIL: packed MANIFEST declares origin: gap but is missing or has malformed gap metadata (gap_base, "
              "gap_issue, gap_tag and gap_tree are each required once) — use a bundle packed by release.sh.")
BAD_LIST = "FAIL: SHA256SUMS must contain exactly the required bundle members, including Task."

# {sha} is the bundle's commit id and {task} its Task lines.
NO_ORIGIN_LINE = "sha: {sha}\n{task}"
UPSTREAM, OF_GAP = NO_ORIGIN_LINE + "origin: upstream\n", NO_ORIGIN_LINE + "origin: gap\n"
# (id, MANIFEST text, reader's reason, what bootstrap.sh prints)
MANIFESTS = [
    ("upstream", UPSTREAM, "", ACCEPTED),
    ("gap", OF_GAP + GAP, "", ACCEPTED),
    ("value-with-separator", UPSTREAM + "note: a: b\n", "", ACCEPTED),
    ("another-key-twice", UPSTREAM + "date: 1\ndate: 2\n", "", ACCEPTED),
    ("sha-missing", "{task}origin: upstream\n", "absent", NO_SHA),
    ("sha-twice", "sha: {sha}\n" + UPSTREAM, "repeated", NO_SHA),
    ("sha-then-a-word", "sha: {sha} x\n{task}origin: upstream\n", "sha", NO_SHA),
    ("sha-two-spaces", "sha:  {sha}\n{task}origin: upstream\n", "sha", NO_SHA),
    ("sha-39-hex", "sha: {sha39}\n{task}origin: upstream\n", "sha", NO_SHA),
    ("sha-upper-case", "sha: {SHA}\n{task}origin: upstream\n", "sha", "FAIL: invalid MANIFEST SHA."),
    ("line-without-separator", UPSTREAM + "note\n", "manifest-line", NO_SHA),
    ("separator-without-space", UPSTREAM + "note:1\n", "manifest-line", NO_SHA),
    ("value-carriage-return-then-text", UPSTREAM + "note: a\rjunk\n", "manifest-line", NO_SHA),
    ("value-nul", UPSTREAM + "note: a\x00b\n", "manifest-line", NO_SHA),
    ("origin-missing", NO_ORIGIN_LINE, "absent", NO_ORIGIN),
    ("origin-twice", UPSTREAM + "origin: upstream\n", "origin", NO_ORIGIN),
    ("origin-capitalised", NO_ORIGIN_LINE + "origin: Upstream\n", "origin", NO_ORIGIN),
    ("origin-trailing-space", NO_ORIGIN_LINE + "origin: upstream \n", "origin", NO_ORIGIN),
    ("origin-carriage-return", NO_ORIGIN_LINE + "origin: upstream\r\n", "manifest-line", NO_SHA),
    ("origin-second-colon-line", UPSTREAM + "origin:x: y\n", "origin", NO_ORIGIN),
    ("gap-field-on-upstream", UPSTREAM + "gap_tag: gap-release-1\n", "gap-on-upstream", GAP_ON_UPSTREAM),
    ("gap-colon-line-on-upstream", UPSTREAM + "gap_base:x: y\n", "gap-on-upstream", GAP_ON_UPSTREAM),
    ("gap-without-fields", OF_GAP, "gap-count", GAP_BROKEN),
    ("gap-field-missing", OF_GAP + GAP.replace("gap_issue: GL#1\n", ""), "gap-count", GAP_BROKEN),
    ("gap-field-twice", OF_GAP + GAP + "gap_issue: GL#1\n", "gap-count", GAP_BROKEN),
    ("gap-colon-line", OF_GAP + GAP + "gap_tag:x: y\n", "gap-count", GAP_BROKEN),
    ("gap-base-not-hex", OF_GAP + GAP.replace("1" * 40, "g" * 40), "gap-value", GAP_BROKEN),
    ("gap-tree-short", OF_GAP + GAP.replace("2" * 40, "2" * 39), "gap-value", GAP_BROKEN),
    ("gap-tag-characters", OF_GAP + GAP.replace("gap-release-1", "gap release"), "gap-value", GAP_BROKEN),
    ("gap-value-trailing-space", OF_GAP + GAP.replace("GL#1\n", "GL#1 \n"), "gap-value", GAP_BROKEN),
]


def _entry(changed):
    """The list with the line of repo.bundle written another way: {0} is its checksum."""
    return lambda text: re.sub(r"(?m)^(.{64})  repo\.bundle\n", lambda found: changed.format(found[1]), text)


# (id, the change to a valid SHA256SUMS, reader's reason). bootstrap.sh prints BAD_LIST for every refused list.
SUMS = [
    ("valid", lambda text: text, ""),
    ("one-space", _entry("{0} repo.bundle\n"), "sums-line"),
    ("tab", _entry("{0}\trepo.bundle\n"), "sums-line"),
    ("third-field", _entry("{0}  repo.bundle x\n"), "sums-line"),
    ("trailing-space", _entry("{0}  repo.bundle \n"), "sums-line"),
    ("leading-space", _entry(" {0}  repo.bundle\n"), "sums-line"),
    ("binary-marker", _entry("{0} *repo.bundle\n"), "sums-line"),
    ("63-hex", _entry("{0:.63}  repo.bundle\n"), "sums-line"),
    ("65-hex", _entry("{0}0  repo.bundle\n"), "sums-line"),
    ("name-with-a-slash", _entry("{0}  ./repo.bundle\n"), "sums-line"),
    ("blank-line", _entry("{0}  repo.bundle\n\n"), "sums-blank"),
    ("member-twice", _entry("{0}  repo.bundle\n{0}  repo.bundle\n"), "sums-repeated"),
    ("upper-case-hex", lambda text: re.sub(r"(?m)^.{64}(?=  repo\.bundle$)", lambda found: found[0].upper(), text),
     "sums-line"),
    ("comment-line", lambda text: "# checksums\n" + text, "sums-line"),
    ("blank-last-line", lambda text: text + "\n", "sums-blank"),
    ("nul-line", lambda text: text + "\x00\n", "sums-line"),
    ("carriage-returns", lambda text: text.replace("\n", "\r\n"), "sums-line"),
    ("form-feed-between-two-entries", lambda text: text.replace("\n", "\x0c", 1), "sums-line"),
    ("empty", lambda text: "", "members"),
    ("member-missing", lambda text: re.sub(r"(?m)^.{64}  THIRD-PARTY-NOTICES\.txt\n", "", text), "members"),
    ("reference-docs-missing", lambda text: re.sub(r"(?m)^.{64}  reference-docs\.tar\.gz\n", "", text), "members"),
    ("member-not-of-a-bundle", lambda text: text + "0" * 64 + "  injected\n", "members"),
    ("retired-sidecar-member", lambda text: text + "0" * 64 + f"  {RETIRED}\n", "members"),
    ("another-commit's-image", lambda text: text + "0" * 64 + "  app-agent-" + "f" * 40 + ".tar\n", "members"),
]


def _manifest(template, sha=SHA, task="task_version: v3.53.1\n"):
    return template.format(sha=sha, sha39=sha[:39], SHA=sha.upper(), task=task)


def _first_refusal(manifest, sums):
    """What a stage asks of a bundle, in order: its members, its origin, the origin's gap fields."""
    try:
        release_facts.members(manifest, sums)
        release_facts.gap_fields(manifest, release_facts.origin(manifest))
    except release_facts.Refused as refusal:
        return refusal.reason
    return ""


@pytest.mark.parametrize(("template", "reason"), [pytest.param(*row[1:3], id=row[0]) for row in MANIFESTS])
def test_reader_verdict_on_each_manifest_form(template, reason):
    assert _first_refusal(_manifest(template), VALID_SUMS) == reason


@pytest.mark.parametrize(("change", "reason"), [pytest.param(*row[1:], id=row[0]) for row in SUMS])
def test_reader_verdict_on_each_checksum_list_form(change, reason):
    assert _first_refusal(_manifest(UPSTREAM), change(VALID_SUMS)) == reason


# --- bootstrap.sh, the one other reading -------------------------------------------------------

def _both_readings(bundle):  # noqa: F811
    """A question to both about the bundle's two files as they stand: what bootstrap.sh prints, and the
    reader's reason. The anchors are set, for bootstrap.sh reads the origin only then."""
    env = {**_offline_env(bundle), **_anchors()}
    (bundle / "bin/uname").unlink()
    write_stub(bundle / "bin/uname", "#!/bin/sh\necho elsewhere\n")

    def ask():
        ran = _bootstrap(bundle, env)
        assert ran.returncode == 1 and not (bundle / WORKSPACE).exists(), ran.stdout + ran.stderr
        manifest, sums = ((bundle / name).read_bytes().decode("utf-8", "surrogateescape")
                          for name in ("MANIFEST.txt", "SHA256SUMS"))
        return ran.stderr.removesuffix("\n"), _first_refusal(manifest, sums)

    return ask


def test_bootstrap_and_the_reader_agree_on_each_manifest_form(bundle):  # noqa: F811
    both = _both_readings(bundle)
    lines = (bundle / "MANIFEST.txt").read_text().splitlines(keepends=True)
    head, task = lines[0].split()[1], "".join(line for line in lines if line.startswith("task_"))
    found = {}
    for signer in ("upstream", "gap"):
        _repack(bundle, signer, signer)
        for name, template, *_ in MANIFESTS:
            if template.startswith(OF_GAP) == (signer == "gap"):
                _sign_member(bundle, "MANIFEST.txt", _manifest(template, head, task).encode())
                found[name] = both()
    assert found == {name: (line, reason) for name, _, reason, line in MANIFESTS}


def test_bootstrap_and_the_reader_agree_on_each_checksum_list_form(bundle):  # noqa: F811
    both = _both_readings(bundle)
    (bundle / RETIRED).write_bytes(b"image")  # delivered, so that only the list is wrong
    listed = bundle / "SHA256SUMS"
    valid, found = listed.read_text(), {}
    for name, change, _ in SUMS:
        listed.write_bytes(change(valid).encode())
        sign_sums(bundle)
        found[name] = both()
    assert found == {name: (BAD_LIST if reason else ACCEPTED, reason) for name, _, reason in SUMS}


# --- the reader's answers ----------------------------------------------------------------------

def _refusal(call, *args):
    with pytest.raises(release_facts.Refused) as caught:
        call(*args)
    return (caught.value.reason, caught.value.detail)


def test_a_fact_is_the_whole_value_of_a_key_that_occurs_once():
    text = ("sha: " + SHA + "\nqdrant: registry.internal:5000/team/qdrant@sha256:" + "a" * 64 + "\n"
            "note: a: b \ndate: 1\ndate: 2\nempty: \n")
    assert release_facts.fact(text, "sha") == SHA
    assert release_facts.fact(text, "qdrant") == "registry.internal:5000/team/qdrant@sha256:" + "a" * 64
    assert release_facts.fact(text, "note") == "a: b "
    assert release_facts.fact(text, "empty") == ""
    assert _refusal(release_facts.fact, text, "date") == ("repeated", "date")
    assert _refusal(release_facts.fact, text, "agent_digest") == ("absent", "agent_digest")
    assert _refusal(release_facts.fact, text + "broken\n", "sha") == ("manifest-line", "")
    assert release_facts.facts(text) == {
        "sha": SHA, "qdrant": "registry.internal:5000/team/qdrant@sha256:" + "a" * 64, "note": "a: b ", "empty": ""}
    # Every line in file order, for a writer that carries a MANIFEST over.
    assert release_facts.manifest_pairs("b: 1\n\na: 2\nb: 3\n") == [("b", "1"), ("a", "2"), ("b", "3")]
    assert release_facts.parse_manifest("b: 1\n\na: 2\nb: 3\n") == ({"b": "3", "a": "2"}, {"b": 2, "a": 1})


def test_a_line_ends_at_a_newline_and_nowhere_else():
    """No stage can see a sha line that another stage reads as part of a value. Only the ASCII blanks make a
    blank line."""
    for char in ("\r", "\x0c", "\x85", "\N{LINE SEPARATOR}"):
        text = f"note: x{char}sha: {'f' * 40}\nsha: {SHA}\n"
        assert _refusal(release_facts.fact, text, "sha") == ("manifest-line", "")
    assert release_facts.fact(f"sha: {SHA}\n \t\r\x0b\x0c\n", "sha") == SHA
    for char in ("\x1c", "\x85", "\xa0", "\N{LINE SEPARATOR}"):
        assert _refusal(release_facts.fact, f"sha: {SHA}\n{char}\n", "sha") == ("manifest-line", "")


def test_image_facts_of_one_role():
    text = ("agent: registry.internal:5000/team/agent:" + SHA + "\nagent_digest: sha256:" + "a" * 64 + "\n"
            "agent_config_digest: sha256:" + "b" * 64 + "\ningest_digest: sha256:" + "c" * 64 + "\n"
            "qdrant_digest: sha256:" + "d" * 64 + "\nqdrant_digest: sha256:" + "e" * 64 + "\n")
    assert release_facts.image(text, "agent") == (
        "registry.internal:5000/team/agent:" + SHA, "sha256:" + "a" * 64, "sha256:" + "b" * 64)
    assert release_facts.image(text, "ingest") == (None, "sha256:" + "c" * 64, None)
    assert release_facts.image(text, "qdrant") == (None, None, None)  # named twice: no fact
    assert release_facts.image(text, "openwebui") == (None, None, None)


def test_origin_and_gap_fields():
    """The fields are judged against the origin the caller expects, whatever the file declares."""
    upstream, gap = _manifest(UPSTREAM), _manifest(OF_GAP + GAP)
    assert (release_facts.origin(upstream), release_facts.origin(gap)) == ("upstream", "gap")
    assert release_facts.gap_fields(upstream, "upstream") == {}
    assert release_facts.gap_fields(gap, "gap") == {
        "gap_base": "1" * 40, "gap_issue": "GL#1", "gap_tag": "gap-release-1", "gap_tree": "2" * 40}
    assert _refusal(release_facts.gap_fields, gap, "upstream") == ("gap-on-upstream", "")
    assert _refusal(release_facts.gap_fields, upstream, "gap") == ("gap-count", "gap_base")
    assert _refusal(release_facts.gap_fields, gap.replace("gap_tag: gap-release-1\n", ""), "gap") == (
        "gap-count", "gap_tag")
    assert _refusal(release_facts.gap_fields, gap, "elsewhere") == ("origin", "")
    assert release_facts.GAP_FIELDS == release.GAP_MANIFEST_FIELDS == ("gap_base", "gap_issue", "gap_tag", "gap_tree")


def test_one_checksum_entry_is_judged_alone():
    """The signed chain asks for the MANIFEST.txt entry only: another line's form does not
    decide it, and every line that names MANIFEST.txt does."""
    entry = "ab" * 32 + "  MANIFEST.txt\n"
    assert release_facts.checksum(entry, "MANIFEST.txt") == "ab" * 32
    assert release_facts.checksum("# note\n\n" + "cd" * 32 + " *repo.bundle\n" + entry, "MANIFEST.txt") == "ab" * 32
    assert _refusal(release_facts.checksum, "cd" * 32 + "  repo.bundle\n", "MANIFEST.txt") == ("absent", "MANIFEST.txt")
    assert _refusal(release_facts.checksum, "", "MANIFEST.txt") == ("absent", "MANIFEST.txt")
    for broken in (entry + entry, entry + "cd" * 32 + "  MANIFEST.txt\n", "ab" * 32 + " MANIFEST.txt\n",
                   "ab" * 32 + "\tMANIFEST.txt\n", "ab" * 32 + "  MANIFEST.txt x\n", " " + entry,
                   "AB" * 32 + "  MANIFEST.txt\n", "ab" * 31 + "  MANIFEST.txt\n", entry + "x MANIFEST.txt\n",
                   # A control character in any line: never "absent", whatever the line names.
                   entry + "cd" * 32 + "  repo.bundle\r\n", "\x00\n" + entry, "ab" * 32 + "\x0cMANIFEST.txt\n",
                   "cd" * 32 + "  repo.bundle\x0c\n"):
        assert _refusal(release_facts.checksum, broken, "MANIFEST.txt") == ("sums-entry", "MANIFEST.txt"), broken


def test_the_member_list_exists_once_and_matches_what_pack_and_bootstrap_name():
    required = [name.format(sha=SHA) for name in MEMBERS if name not in OPTIONAL]
    assert release_facts.member_names(SHA) == required
    assert release_facts.member_names(SHA, OPTIONAL) == [name.format(sha=SHA) for name in MEMBERS]
    assert release_facts.member_names(SHA, ("openwebui-image.tar",)) == [
        name.format(sha=SHA) for name in MEMBERS if name not in OPTIONAL[1:]]
    assert release_facts.OPTIONAL_IMAGE_MEMBERS == release.OPTIONAL_IMAGE_MEMBERS == OPTIONAL
    assert release._expected_members(SHA, OPTIONAL) == [name.format(sha=SHA) for name in MEMBERS]
    # pack.sh signs this list, in this order; bootstrap.sh requires the same names.
    pack = (REPO / "scripts" / "airgap" / "pack.sh").read_text()
    signed = re.search(r"\n    sha256sum (bootstrap\.sh [^>]*)> SHA256SUMS\n", pack)[1].replace("\\\n", " ").split()
    in_pack = {'"$TASK_ASSET"': "task_linux_amd64.tar.gz", 'app-ingest-"$IMAGE_SHA".tar': "app-ingest-{sha}.tar",
               'app-agent-"$IMAGE_SHA".tar': "app-agent-{sha}.tar",
               "$OPENWEBUI_TAR": "openwebui-image.tar", "$OPENWEBUI_PROXY_TAR": "openwebui-proxy-image.tar",
               "$DECOMPILER_TAR": "decompiler-image.tar"}
    assert tuple(in_pack.get(word, word) for word in signed) == MEMBERS
    bootstrap = (REPO / "scripts" / "airgap" / "bootstrap.sh").read_text()
    wanted = re.search(r'\nMEMBERS="([^"]*)"\n', bootstrap)[1].replace("$PACKED_SHA", "{sha}").split()
    wanted += re.search(r'\nOPTIONAL_IMAGES="([^"]*)"\n', bootstrap)[1].split()
    assert sorted(wanted) == sorted(MEMBERS)
    # The files that may stay behind: every image but the release's own two. And a scanner may refuse a .zip.
    platform = re.search(r'\nPLATFORM_IMAGES="([^"]*) \$OPTIONAL_IMAGES"\n', bootstrap)[1].split()
    assert (*platform, *OPTIONAL) == release_facts.PLATFORM_IMAGE_MEMBERS
    assert [name for name in MEMBERS if name.endswith("-image.tar")] == list(release_facts.PLATFORM_IMAGE_MEMBERS)
    assert not [name for name in MEMBERS if name.endswith(".zip")]


def test_the_optional_images_a_list_names():
    sums = release_facts.parse_sums(VALID_SUMS)
    assert list(sums) == LISTED
    assert sums["repo.bundle"] == hashlib.sha256(b"repo.bundle").hexdigest()
    assert release_facts.optional_members(sums, SHA) == ("openwebui-image.tar",)
    assert release_facts.members("sha: " + SHA + "\n", VALID_SUMS) == sums
    for optional in ((), OPTIONAL):
        names = [name.format(sha=SHA) for name in MEMBERS if name not in OPTIONAL or name in optional]
        assert release_facts.optional_members(release_facts.parse_sums(_sums(names)), SHA) == optional
    assert _refusal(release_facts.members, "sha: " + "f" * 40 + "\n", VALID_SUMS) == ("members", "")


# --- no character at which another reader ends a line or a field ---------------------------------

# Written out here, not read from the reader: the control characters, and the two Unicode
# separators that are not control characters.
NOT_IN_A_LINE = [chr(code) for code in (*range(0x0A), *range(0x0B, 0x20), *range(0x7F, 0xA0), 0x2028, 0x2029)]
# Their neighbours, letters whose UTF-8 bytes include 80 to 9F, and bytes that are no UTF-8 stay in a value.
IN_A_LINE = (" ~\N{NO-BREAK SPACE}\N{LATIN CAPITAL LETTER A WITH GRAVE}\N{HEBREW LETTER ALEF}\N{HYPHENATION POINT}"
             "\N{LEFT-TO-RIGHT EMBEDDING}\N{ZERO WIDTH NO-BREAK SPACE}")
NOT_UTF8 = b"\x80\x85\x9f\xa8\xc2\xe2\xff"
FACTS = (("sha", SHA), ("origin", "gap"), ("gap_base", "1" * 40), ("gap_issue", "GL#1"),
         ("gap_tag", "gap-release-1"), ("gap_tree", "2" * 40), ("qdrant_digest", "sha256:" + "a" * 64),
         ("note", "a b"))


def _manifest_with(key=None, line=""):
    """The MANIFEST of FACTS, with the line of one key written another way."""
    return "".join(line if name == key else f"{name}: {value}\n" for name, value in FACTS)


def _manifest_answers(text):
    """Every question a stage or release.py asks of a MANIFEST."""
    asked = {f"fact {key}": lambda key=key: release_facts.fact(text, key) for key, _ in FACTS}
    asked.update({
        "origin": lambda: release_facts.origin(text),
        "gap-fields": lambda: release_facts.gap_fields(text, "gap"),
        "facts": lambda: release_facts.facts(text),
        "pairs": lambda: release_facts.manifest_pairs(text),
        "counts": lambda: release_facts.parse_manifest(text),
        "image": lambda: release_facts.image(text, "qdrant"),
        "members": lambda: release_facts.members(text, VALID_SUMS),
    })
    return asked


def _list_answers(text):
    """Every question a stage or release.py asks of a checksum list; "injected" is no member."""
    asked = {f"checksum {name}": lambda name=name: release_facts.checksum(text, name)
             for name in (*LISTED, "injected")}
    asked.update({
        "names": lambda: release_facts.parse_sums(text),
        "members": lambda: release_facts.members("sha: " + SHA + "\n", text),
    })
    return asked


def test_no_manifest_question_is_answered_when_a_line_holds_such_a_character():
    """Each of the 66 characters, at the start, inside and at the end of every fact's value and
    inside its key: every question refuses the file, also the questions about another line."""
    assert len(NOT_IN_A_LINE) == 66
    plain = _manifest_with("note", f"note: a{IN_A_LINE}b\n")
    assert release_facts.facts(plain) == {**dict(FACTS), "note": f"a{IN_A_LINE}b"}
    for ask in _manifest_answers(plain).values():
        ask()
    for char in NOT_IN_A_LINE:
        for key, value in FACTS:
            for line in (f"{key}: {char}{value}\n", f"{key}: {value[:1]}{char}{value[1:]}\n",
                         f"{key}: {value}{char}\n", f"{key[:1]}{char}{key[1:]}: {value}\n"):
                for name, ask in _manifest_answers(_manifest_with(key, line)).items():
                    assert _refusal(ask) == ("manifest-line", ""), (hex(ord(char)), line, name)


def test_no_checksum_question_is_answered_when_the_list_holds_such_a_character():
    """Each of the 66 characters, at seven places of the first, a middle and the last line: no
    entry is answered, not even that of another line, and no entry reads as absent."""
    lines = VALID_SUMS.splitlines(keepends=True)
    for char in NOT_IN_A_LINE:
        for at in (0, len(lines) // 2, len(lines) - 1):
            line = lines[at]
            for changed in (char + line, line[:10] + char + line[10:], line[:64] + char + line[64:],
                            line[:64] + char + line[65:], line[:70] + char + line[70:], line[:-1] + char + "\n",
                            line + char + "\n"):
                for name, ask in _list_answers("".join([*lines[:at], changed, *lines[at + 1:]])).items():
                    refusal = ("sums-entry", name.split()[1]) if name.startswith("checksum ") else ("sums-line", "")
                    assert _refusal(ask) == refusal, (hex(ord(char)), changed, name)
    # A line in another form may hold any other character; the asked entry is still answered.
    assert release_facts.checksum(f"# a{IN_A_LINE}b\n" + VALID_SUMS, "repo.bundle") == (
        hashlib.sha256(b"repo.bundle").hexdigest())


def test_bootstrap_refuses_each_such_character_in_a_manifest_line(bundle):  # noqa: F811
    """bootstrap.sh states the set on bytes. Each character in its UTF-8 form inside a value, and one inside a
    key, gets the refusal that the reader gives, before any checksum is asked. A release whose two files hold
    all that is accepted is installed: the other characters, blank lines, another order, no last newline."""
    env = {**_offline_env(bundle), **_anchors()}
    manifest, sums = bundle / "MANIFEST.txt", bundle / "SHA256SUMS"
    valid = manifest.read_bytes()
    for line in (*(f"note: a{char}b\n" for char in NOT_IN_A_LINE), "no\x0cte: a\n"):
        manifest.write_bytes(valid + line.encode())
        ran = _bootstrap(bundle, env)
        assert (ran.returncode, ran.stderr) == (1, NO_SHA + "\n"), line.encode()
    odd = valid.replace(b"\n", b"\n\n \t\r\x0b\x0c\n", 1) + f"note: a{IN_A_LINE}b\nraw: ".encode() + NOT_UTF8
    _sign_member(bundle, "MANIFEST.txt", odd)
    sums.write_text("".join(reversed(sums.read_text().splitlines(keepends=True))).removesuffix("\n"))
    sign_sums(bundle)
    assert _first_refusal(odd.decode("utf-8", "surrogateescape"), sums.read_text()) == ""
    _accepted(bundle, env)
    assert _dist_matches_bundle(bundle, bundle / WORKSPACE)


# --- the command line the shell stages run ------------------------------------------------------

def _main(capsysbinary, question):
    """The command line's entry point in this process: its status, and what it printed."""
    status = release_facts.main(question.split())
    printed = capsysbinary.readouterr()
    return (status, printed.out, printed.err)


def test_command_line_answers_absent_and_refused(tmp_path, monkeypatch, capsysbinary):
    """0 with the answer, 3 for an absent fact or entry, 2 for a refusal; a refusal prints nothing."""
    monkeypatch.chdir(tmp_path)
    manifest = "sha: " + SHA + "\norigin: gap\n" + GAP + "date: 1\ndate: 2\nnote: caf\xe9 \n"
    for name, text in {
        "MANIFEST.txt": manifest, "a-word-more": f"sha: {SHA} x\n", "broken": manifest + "broken\n",
        "upstream": "origin: upstream\n", "no-origin": f"sha: {SHA}\n", "two-origins": "origin: gap\n" * 2,
        "SHA256SUMS": VALID_SUMS, "twice": VALID_SUMS * 2, "blank-line": VALID_SUMS + "\n",
    }.items():
        (tmp_path / name).write_bytes(text.encode("latin-1"))
    (tmp_path / "here").mkdir()
    (tmp_path / "here/qdrant-image.tar").symlink_to("nowhere")
    for question, answer in {
        "fact MANIFEST.txt sha": f"{SHA}\n",
        "fact MANIFEST.txt note": "caf\xe9 \n",
        "origin MANIFEST.txt": "gap\n",
        "gap-fields MANIFEST.txt gap": "1" * 40 + "\nGL#1\ngap-release-1\n" + "2" * 40 + "\n",
        "gap-fields upstream upstream": "",
        "checksum SHA256SUMS repo.bundle": hashlib.sha256(b"repo.bundle").hexdigest() + "\n",
        "names SHA256SUMS": "".join(f"{name}\n" for name in LISTED),
        # The lines to check in a directory with one of the platform images: a file of another kind is never left out.
        "present SHA256SUMS here": _sums(name for name in LISTED if name not in LEFT_OUT),
    }.items():
        assert _main(capsysbinary, question) == (0, answer.encode("latin-1"), b""), question
    for question in ("fact MANIFEST.txt agent_digest", "origin no-origin", "checksum SHA256SUMS injected"):
        assert _main(capsysbinary, question) == (3, b"", b""), question
    for question in (
        "fact MANIFEST.txt date", "fact a-word-more sha", "fact broken sha", "origin two-origins",
        "gap-fields MANIFEST.txt upstream", "checksum twice repo.bundle", "names blank-line",
        # Not a question, or no file: a refusal, never "absent" (absent reads as no release fact).
        "", "fact", "fact MANIFEST.txt", "fact MANIFEST.txt sha x", "names", "names SHA256SUMS x", "present blank-line .",
        "members MANIFEST.txt", "fact missing.txt sha", "fact . sha",
    ):
        assert _main(capsysbinary, question) == (2, b"", b""), question
    # The same from a program of its own, as release_fact in common.sh starts it.
    for question in ("fact MANIFEST.txt note", "origin no-origin", "names"):
        ran = subprocess.run([sys.executable, "-I", str(READER), *question.split()], capture_output=True, check=False)
        assert (ran.returncode, ran.stdout, ran.stderr) == _main(capsysbinary, question), question


def test_every_command_line_question_refuses_such_a_character_in_the_bytes_it_reads(tmp_path, monkeypatch, capsysbinary):
    """Each of the 66 characters in its UTF-8 form, whatever line is asked for: status 2, never "absent".
    Letters next to the set, and bytes that are no UTF-8, are printed byte for byte."""
    monkeypatch.chdir(tmp_path)
    manifest, sums = tmp_path / "MANIFEST.txt", tmp_path / "SHA256SUMS"
    questions = ("fact MANIFEST.txt sha", "fact MANIFEST.txt agent_digest", "origin MANIFEST.txt",
                 "gap-fields MANIFEST.txt gap", "checksum SHA256SUMS repo.bundle", "checksum SHA256SUMS injected",
                 "names SHA256SUMS", "present SHA256SUMS .")

    def answers(char):
        manifest.write_bytes(_manifest_with("note", f"note: a{char}b\n").encode())
        sums.write_bytes(VALID_SUMS.replace("  repo.bundle\n", f"  repo.bundle{char}\n").encode())
        return [_main(capsysbinary, question) for question in questions]

    assert [status for status, _, _ in answers("")] == [0, 3, 0, 0, 0, 3, 0, 0]
    for char in NOT_IN_A_LINE:
        assert answers(char) == [(2, b"", b"")] * len(questions), hex(ord(char))
    value = f"a{IN_A_LINE}b".encode() + NOT_UTF8 + b"\n"
    manifest.write_bytes(b"note: " + value)
    assert _main(capsysbinary, "fact MANIFEST.txt note") == (0, value, b"")


# --- no stage reads the two files another way ----------------------------------------------------

MOVED = ("scripts/airgap/common.sh", "scripts/airgap/load.sh", "scripts/airgap/validate.sh",
         "scripts/airgap/image_identity.sh", "scripts/airgap/preflight.sh", "scripts/gap/import_release.sh")
TEXT_TOOL = re.compile(r"(?<![\w.$/-])(awk|sed|grep)(?![\w.-])")
# A text tool applied to the output of a hash, never to a release file.
HASHES_THE_FILE = (
    '''_grs_identity=$(sha256sum "$(dirname -- "$1")/SHA256SUMS" 2>/dev/null | awk '{print $1}') || _grs_identity=""''',
)


def _commands(script):
    """A script's command lines: here-documents and comments dropped, and a line break inside
    quotes or after a backslash kept inside its command."""
    code = re.sub(r"(<<-?'?(\w+)'?[^\n]*\n).*?\n\2\n", r"\1", script, flags=re.DOTALL)
    code = "\n".join(line for line in code.splitlines() if not line.lstrip().startswith("#"))
    commands, current, quote, skip = [], "", "", False
    for char in code.replace("\\\n", " "):
        if skip:
            skip = False
        elif char == "\\" and quote != "'":
            skip = True
        elif quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char == "\n":
            commands.append(current.strip())
            current = ""
            continue
        current += char
    return [*commands, current.strip()]


def _text_tool_reads(script):
    """The commands that run awk, sed or grep and name a release file."""
    return [command for command in _commands(script)
            if TEXT_TOOL.search(command) and re.search(r"MANIFEST|SHA256SUMS", command)
            and command not in HASHES_THE_FILE]


# What the scan must see, each once.
READINGS = (
    '''packed_sha=$(awk '/^sha: /{print $2}' "$MANIFEST")''',
    '''if ! grep -qx 'origin: upstream' "$UNPACKED/MANIFEST.txt"; then''',
    '''if [ "$(sed -n 's/^sha: *//p' "$UNPACKED/MANIFEST.txt")" != "$SHA" ]; then''',
    '''[ -f ../SHA256SUMS ] && awk '$2 == "MANIFEST.txt" { f=1 } END { exit !f }' ../SHA256SUMS''',
    '''die "the bundle's list is refused"\nawk -v origin="$2" '\n    /^gap_/ { c++ }\n    END { exit c }\n' \\\n    "$ARTDIR/MANIFEST.txt" || die "refused"''',
    '''cut -d' ' -f1 SHA256SUMS | grep -c .''',
    '''cat <<'EOF'\nthe import's usage text\nEOF\ngrep -c . \\\n    "$ARTDIR/SHA256SUMS"''',
)


def test_no_moved_stage_applies_awk_sed_or_grep_to_the_manifest_or_the_checksum_list():
    """The moved stages ask release_fact. The functions that are handed the file as an argument
    hold no text tool at all, apart from taking the first word of a hash."""
    for reading in READINGS:
        assert len(_text_tool_reads("# a comment\n    x=1\n" + reading + "\ny=2\n")) == 1, reading
    for path in MOVED:
        assert _text_tool_reads((REPO / path).read_text()) == [], path
    common = (REPO / "scripts" / "airgap" / "common.sh").read_text()
    for name in ("release_fact", "has_bundle_evidence", "manifest_origin", "read_release_origin",
                 "check_manifest_gap_fields", "check_manifest_chain"):
        body = re.search(rf"^{name}\(\) \{{\n(.*?)^\}}\n", common, re.MULTILINE | re.DOTALL)[1]
        body = body.replace('''_chain_have=$(sha256sum "$1" | awk '{print $1}')''', "")
        assert not TEXT_TOOL.search(body), name
    assert 'python3 -I "$REPO_ROOT/scripts/airgap/release_facts.py" "$@"' in common
